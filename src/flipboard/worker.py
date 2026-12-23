"""The worker: one loop, small deterministic steps, all state in the database.

Each tick: queue due saved searches, run one search job, evaluate a few `found` cards, advance code-owned
transitions (drafts, liquidation, done), propose repricing, deliver approved chat messages and read replies (when
FLIPBOARD_MESSAGING=1), dispatch Discord notifications, and record a heartbeat.
A failing step is logged as a health event and never stops the loop.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import signal
import socket
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from skelbiu_mcp.client import BlockedError, SkelbiuClient
from skelbiu_mcp.store import Store

from . import settings, status
from .acquire import Acquirer
from .board import Board
from .chat import ChatSync
from .codex import CodexError, CodexRunner, RateLimited
from .market.scan import Market
from .db import default_db_path, now
from .decide import CachedDecider, CodexDecider
from .notify import Discord
from .resale import Resale
from .sections import get_section, load_sections
from .stages import Forbidden
from .writer import list_price, write_draft

log = logging.getLogger("flipboard.worker")

TICK_SECONDS = float(os.environ.get("FLIPBOARD_TICK_SECONDS", "20"))
STUCK_JOB_AFTER = timedelta(minutes=30)
EVALS_PER_TICK = int(os.environ.get("FLIPBOARD_EVALS_PER_TICK", "5"))


def _sd_notify(message: str) -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address)
    except OSError:
        log.exception("systemd notification failed")


class _Stopping(Exception):
    pass


class Worker:
    def __init__(
        self, board: Board, acquirer: Acquirer, runner: CodexRunner, discord: Discord, chat: ChatSync | None = None
    ):
        self.board = board
        self.acq = acquirer
        self.runner = runner
        self.discord = discord
        self.chat = chat
        self.stopping = asyncio.Event()
        self.blocked_streak = 0
        self.backoff_until = datetime.min
        self.last_heartbeat = datetime.min
        self.reported_fallback: str | None = None
        self.status = status.StatusChecker(board, runner, chat)
        self.resale = Resale(board, runner)
        self.market: Market | None = None  # set by from_env; tests leave it off so nothing touches the network
        self._lock_file: Any = None

    @contextmanager
    def singleton(self):  # type: ignore[no-untyped-def]
        """One worker per database, including one-off ticks and the loop's idle time."""
        if self._lock_file is not None:
            yield
            return
        database = self.board.db.execute("PRAGMA database_list").fetchone()["file"]
        if not database:  # an in-memory database cannot be shared by another process
            yield
            return
        path = Path(database).resolve()
        with Path(str(path) + ".worker.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError(f"Cannot start: another worker is already running for {path}.") from None
            self._lock_file = handle
            try:
                yield
            finally:
                self._lock_file = None
                fcntl.flock(handle, fcntl.LOCK_UN)

    @classmethod
    def from_env(cls) -> "Worker":
        path = default_db_path()
        board = Board(path)
        runner = CodexRunner(db=board.db)
        decider = CachedDecider(CodexDecider(runner), board.db)
        client = SkelbiuClient()
        acq = Acquirer(board, client, decider, Store(path))
        chat = None
        if os.environ.get("FLIPBOARD_MESSAGING") == "1":  # needs the logged-in browser (SKELBIU_CDP_ENDPOINT)
            from skelbiu_mcp.messaging import Messaging

            from .vinted import MCP_COMMAND, RoutedMessenger, VintedMessenger

            vinted = VintedMessenger() if os.path.exists(MCP_COMMAND) else None
            chat = ChatSync(board, RoutedMessenger(Messaging(), vinted), decider, runner, client)
        w = cls(board, acq, runner, Discord(), chat)
        if os.environ.get("FLIPBOARD_MARKET", "1") != "0":  # market research panel, read-only scans
            w.market = Market(board.db, client)
        return w

    async def _step(self, name: str, coro: Any) -> Any:
        if self.stopping.is_set():
            coro.close()
            raise _Stopping
        try:
            return await coro
        except BlockedError as e:
            self.blocked_streak += 1
            self.backoff_until = datetime.now() + timedelta(minutes=min(60, 2**self.blocked_streak))
            level = "alert" if self.blocked_streak >= 3 else "error"
            self.board.health("scan", level, f"Cloudflare block #{self.blocked_streak}: {e}")
        except RateLimited as e:
            self.board.health("decision", "alert", f"Codex rate limit, pausing model calls: {e}")
        except Exception as e:
            log.exception("step %s failed", name)
            self.board.health(name, "error", f"{type(e).__name__}: {e}")
        return None

    def recover_stuck_jobs(self) -> None:
        """A job left 'running' (crash, lost task) must not keep its saved search busy forever."""
        cutoff = (datetime.now() - STUCK_JOB_AFTER).isoformat(timespec="seconds")
        for j in self.board.db.execute(
            "SELECT id FROM search_jobs WHERE status='running' AND COALESCE(started_at, created_at) < ?", (cutoff,)
        ).fetchall():
            self.board.db.execute(
                "UPDATE search_jobs SET status='failed', finished_at=?, error='abandoned while running' WHERE id=?",
                (now(), j["id"]),
            )
            self.board.health("scan", "error", f"search job {j['id']} was stuck running and was abandoned")

    def queue_saved_searches(self) -> None:
        self.recover_stuck_jobs()
        for s in self.board.db.execute("SELECT * FROM saved_searches WHERE enabled=1").fetchall():
            due = not s["last_queued_at"] or datetime.fromisoformat(s["last_queued_at"]) <= datetime.now() - timedelta(
                minutes=s["every_minutes"]
            )
            busy = self.board.db.execute(
                "SELECT 1 FROM search_jobs WHERE saved_search_id=? AND status IN ('queued','running')", (s["id"],)
            ).fetchone()
            if due and not busy:
                self.board.db.execute(
                    "INSERT INTO search_jobs (section, params, saved_search_id, tab_id, created_at) VALUES (?,?,?,?,?)",
                    (s["section"], s["params"], s["id"], s["tab_id"], now()),
                )
                self.board.db.execute("UPDATE saved_searches SET last_queued_at=? WHERE id=?", (now(), s["id"]))

    async def run_one_job(self) -> None:
        if datetime.now() < self.backoff_until:
            return
        job = self.board.db.execute("SELECT id FROM search_jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
        if job:
            row = self.board.db.execute("SELECT params FROM search_jobs WHERE id=?", (job["id"],)).fetchone()
            p = json.loads(row["params"])
            where = "Vinted" if p.get("platform") == "vinted" else "Skelbiu"
            status.activity(self.board.db, f"Searching {where} for “{p.get('keywords') or p.get('category')}”")
            await self.acq.run_job(job["id"])
            self.blocked_streak = 0

    async def market_step(self) -> None:
        if self.market is None or datetime.now() < self.backoff_until:
            return
        if (prod := self.market.next_scan()) is not None:
            status.activity(self.board.db, f"Market scan: {prod.name}")
        await self.market.step()
        self.blocked_streak = 0

    async def evaluate_some(self) -> None:
        if datetime.now() < self.backoff_until:
            return
        enabled = [name for name, s in load_sections().items() if s.enabled]
        if not enabled:
            return
        rows = self.board.db.execute(
            f"SELECT id FROM cards WHERE stage='found' AND eval_status='pending'"
            f" AND (eval_retry_at IS NULL OR eval_retry_at <= ?)"
            f" AND section IN ({','.join('?' * len(enabled))}) ORDER BY id DESC LIMIT ?",  # newest deals first
            (now(), *enabled, EVALS_PER_TICK),
        ).fetchall()
        for r in rows:
            card = self.board.get(r["id"])
            status.activity(self.board.db, f"Evaluating #{r['id']} {(card.get('title') or '')[:40]} ({self.runner.version})",
                            r["id"])  # fmt: skip
            out = await self.acq.evaluate(r["id"])
            log.info("card %s: %s", r["id"], out)
            if out == "paused: budget":
                break

    async def draft_prepared(self) -> None:
        for card in self.board.list(stage="prepared"):
            if card["needs_review"]:  # a failed draft waits for you to clear the flag
                continue
            section = get_section(card["section"])
            try:
                draft = await write_draft(self.runner, section, card)
            except (CodexError, ValueError) as e:
                self.board.update(card["id"], {"needs_review": True, "review_reason": f"draft failed: {e}"[:300]},
                                  "code")  # fmt: skip
                continue
            try:
                self.board.move(card["id"], "drafted", "code", {"draft": draft, "list_price": list_price(section, card)})
            except Forbidden as e:
                self.board.update(card["id"], {"needs_review": True, "review_reason": "; ".join(e.reasons)}, "code")

    def advance(self) -> None:
        """Code-owned transitions that only need the database."""
        for card in self.board.list(stage="listed"):
            if not self.board.can_move(card["id"], "liquidate", "code"):
                self.board.move(card["id"], "liquidate", "code")
        for card in self.board.list(stage="handed_over"):
            if not self.board.can_move(card["id"], "done", "code"):
                self.board.move(card["id"], "done", "code")

    def purge_stale(self) -> int:
        """Discard found/candidate cards nobody acted on within `stale_deal_hours`: good deals sell within hours, so
        these are most likely gone, and they would only bury new deals (and wait for model calls)."""
        hours = int(settings.get(self.board.db, "stale_deal_hours") or 0)
        if hours <= 0:
            return 0
        cutoff = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
        rows = self.board.db.execute(
            "SELECT id FROM cards WHERE stage IN ('found','candidate') AND created_at < ? ORDER BY id", (cutoff,)
        ).fetchall()
        purged = 0
        for r in rows:
            try:
                self.board.move(r["id"], "discarded", "code",
                                {"discard_reason": f"stale: not acted on within {hours} h", "eval_status": "done"})
                purged += 1
            except Forbidden as e:
                log.warning("card %s not purged: %s", r["id"], "; ".join(e.reasons))
        return purged

    def propose_repricing(self) -> None:
        """No sale after N days at a price → propose a lower price (never below the floor). You apply it."""
        for card in self.board.list(stage="listed"):
            section = get_section(card["section"])
            last = self.board.db.execute(
                "SELECT MAX(at) FROM card_events WHERE card_id=? AND (kind='move' AND to_stage='listed'"
                " OR kind='update' AND data LIKE '%list_price%' OR kind='proposal' AND data LIKE '%set_price%')",
                (card["id"],),
            ).fetchone()[0]
            last = max(filter(None, (last, card.get("last_inquiry_at"))), default=None)  # serious buyer → wait
            if not last or datetime.fromisoformat(last) > datetime.now() - timedelta(days=section.reprice_after_days):
                continue
            price, floor = card.get("list_price") or 0, card.get("floor_price") or 0
            new = max(round(price * (1 - section.reprice_pct)), round(floor))
            if new < price:
                self.board.propose(card["id"], "set_price", {"list_price": new},
                                   f"no sale in {section.reprice_after_days} days; floor {floor:.0f} €",
                                   source="code")  # fmt: skip

    def digest(self) -> None:
        cutoff = (datetime.now() - timedelta(days=14)).isoformat(timespec="seconds")
        self.board.db.execute("DELETE FROM decisions_cache WHERE created_at < ?", (cutoff,))
        if datetime.now().hour < 9:
            return
        since = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
        new_candidates = self.board.db.execute(
            "SELECT COUNT(*) FROM card_events WHERE kind='move' AND to_stage='candidate' AND at>=?", (since,)
        ).fetchone()[0]
        stats = self.board.stats()
        self.board.enqueue(
            "digest",
            {"new_candidates_24h": new_candidates, "counts": stats["counts"],
             "money_tied_up": stats["money_tied_up"], "profit_month": stats["realised_profit_this_month"]},
            key=f"digest:{date.today()}",
        )  # fmt: skip

    def report_model(self) -> None:
        """Show the model in use on the board, and alert once when the fallback takes over."""
        settings.put(self.board.db, "codex_active", self.runner.version)
        reason = self.runner.fallback_reason if self.runner.using_fallback else None
        if reason and reason != self.reported_fallback:
            self.board.health("decision", "alert", f"using fallback model: {reason}")
        self.reported_fallback = reason

    async def heartbeat(self) -> None:
        """Liveness, not health: failed steps already alert through the status bar. The systemd watchdog only
        restarts a loop that stopped completing ticks, and must not depend on the external monitor being up."""
        _sd_notify("WATCHDOG=1")
        self.report_model()
        if datetime.now() - self.last_heartbeat >= timedelta(minutes=10):
            url = os.environ.get("HEALTHCHECK_URL")
            if url:
                async with httpx.AsyncClient(timeout=10) as c:
                    (await c.get(url)).raise_for_status()
            self.board.health("worker", "ok", "tick")
            self.last_heartbeat = datetime.now()

    async def tick(self) -> None:
        with self.singleton():
            await self._tick()

    async def _tick(self) -> None:
        await self._step("resale", self.resale.prepare())
        await self._step("resale", self.resale.publish())
        await self._step("resale", self.resale.paraphrase())
        await self._step("worker", asyncio.to_thread(self.queue_saved_searches))
        await self._step("scan", self.run_one_job())
        await self._step("market", self.market_step())
        await self._step("decision", self.evaluate_some())
        await self._step("draft", self.draft_prepared())
        await self._step("advance", asyncio.to_thread(self.advance))
        await self._step("advance", asyncio.to_thread(self.propose_repricing))
        await self._step("advance", asyncio.to_thread(self.purge_stale))
        await self._step("worker", asyncio.to_thread(self.digest))
        if self.chat is not None:
            if self.board.db.execute("SELECT 1 FROM outbox WHERE status='pending' AND kind IN"
                                     " ('seller_first_message','chat_reply') LIMIT 1").fetchone():  # fmt: skip
                status.activity(self.board.db, "Sending approved messages")
            await self._step("chat", self.chat.deliver())
            if self.chat.poll_due():
                status.activity(self.board.db, "Reading Skelbiu and Vinted chats")
            await self._step("chat", self.chat.poll())
            await self._step("chat", self.chat.check_listings())
        await self._step("status", self.status.run())
        await self._step("outbox", self.discord.dispatch(self.board))
        status.activity(self.board.db, "Idle")
        await self._step("worker", self.heartbeat())

    async def run_forever(self) -> None:
        with self.singleton():
            await self._run_forever()

    async def _run_forever(self) -> None:
        # Jobs left 'running' by a crash are re-queued.
        self.board.db.execute("UPDATE search_jobs SET status='queued' WHERE status='running'")
        log.info("worker started, db=%s", default_db_path())
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        _sd_notify("READY=1")
        try:
            while not self.stopping.is_set():
                try:
                    await self.tick()
                except _Stopping:
                    break
                try:
                    await asyncio.wait_for(self.stopping.wait(), TICK_SECONDS)
                except TimeoutError:
                    pass
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)
            log.info("worker stopped after the in-flight step")
