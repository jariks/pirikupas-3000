"""What the board shows about the machinery: connection checks and what the worker is doing right now.

The worker runs the checks every few minutes (or when you press "Check now") and stores the results in settings, so
the web app only reads them. A check that turns red raises one health alert (Discord) and a banner that says what is
paused and how to fix it.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from datetime import datetime, timedelta
from typing import Any

import httpx

from . import settings
from .board import Board
from .codex import communicate_reaped
from .db import now

CHECK_EVERY = 300  # seconds
AUTOLOGIN_EVERY = 12 * 3600  # at most one automatic Vinted sign-in attempt per 12 hours
TUNNEL_HELP = ("Over SSH: ssh -N -L 9223:127.0.0.1:9222 remote, then chrome://inspect → Configure localhost:9223 → "
               "inspect the Vinted tab and finish it there.")

# name -> (label, what stops working when it is down, how to fix it)
CHECKS: dict[str, tuple[str, str, str]] = {
    "browser": ("Chrome", "Skelbiu and Vinted chats, sending and sign-in",
                "Start nanobot's Chrome on the server (remote debugging on 127.0.0.1:9222)."),
    "skelbiu_login": ("Skelbiu login", "Skelbiu chats and sending",
                      "Log in to Skelbiu in the server's Chrome, or save your login in Settings."),
    "vinted_mcp": ("Vinted MCP", "Vinted search, item checks and sending",
                   "Re-run deploy/setup.sh so /opt/vinted-mcp is installed, and check that node works."),
    "vinted_login": ("Vinted login", "Vinted chats and sending (search still works)",
                     "The worker tries your saved login once per 12 h; if Vinted wants a CAPTCHA or code, log in over "
                     "SSH: ssh -N -L 9223:127.0.0.1:9222 remote, then chrome://inspect → localhost:9223."),
    "vinted_search": ("Vinted search", "new Vinted listings", "See the error; Vinted may be rate limiting."),
    "codex": ("Codex", "listing checks, drafts and AI replies",
              "On the server: sudo -u flipboard HOME=/home/flipboard codex login --device-auth"),
    "discord": ("Discord", "deal alerts", "Set DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID in /etc/flipboard/env."),
}  # fmt: skip


def load(db: Any) -> dict[str, dict[str, Any]]:
    try:
        return json.loads(settings.get(db, "integrations") or "{}")
    except json.JSONDecodeError:
        return {}


def activity(db: Any, text: str, card_id: int | None = None) -> None:
    """What the worker is doing now; the status bar shows it with a spinner until the next update."""
    settings.put(db, "worker_activity", json.dumps({"text": text, "card_id": card_id, "at": now()}))


def current_activity(db: Any) -> dict[str, Any]:
    try:
        a = json.loads(settings.get(db, "worker_activity") or "{}")
    except json.JSONDecodeError:
        a = {}
    age = (datetime.now() - datetime.fromisoformat(a["at"])).total_seconds() if a.get("at") else None
    return {**a, "age_s": age, "alive": age is not None and age < 900}


def queues(db: Any) -> dict[str, int]:
    one = lambda sql: db.execute(sql).fetchone()[0]  # noqa: E731
    return {
        "searches": one("SELECT COUNT(*) FROM search_jobs WHERE status IN ('queued','running')"),
        "evaluations": one("SELECT COUNT(*) FROM cards WHERE stage='found' AND eval_status='pending'"),
        "messages": one("SELECT COUNT(*) FROM outbox WHERE kind IN ('seller_first_message','chat_reply')"
                        " AND status IN ('pending','sending')"),  # fmt: skip
        "uncertain": one("SELECT COUNT(*) FROM outbox WHERE status IN ('uncertain','failed')"
                         " AND kind IN ('seller_first_message','chat_reply')"),  # fmt: skip
    }


STALE_AFTER = 2 * CHECK_EVERY + 60  # seconds


def with_staleness(results: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Mark results whose last check is too old to show as current."""
    out = {}
    for name, r in results.items():
        at = r.get("checked_at")
        age = (datetime.now() - datetime.fromisoformat(at)).total_seconds() if at else None
        out[name] = {**r, "age_s": age, "stale": age is None or age > STALE_AFTER}
    return out


def banners(results: dict[str, dict[str, Any]]) -> list[dict[str, str]]:
    out = []
    for name, r in results.items():
        if r.get("status") == "down" and name in CHECKS and not r.get("stale"):
            label, affects, fix = CHECKS[name]
            out.append({"name": name, "text": f"{label} is down: {r.get('detail') or 'no detail'}",
                        "affects": affects, "fix": fix})  # fmt: skip
    return out


def _r(status: str, detail: str = "") -> dict[str, Any]:
    return {"status": status, "detail": detail[:300]}


class StatusChecker:
    def __init__(self, board: Board, runner: Any = None, chat: Any = None):
        self.board, self.runner, self.chat = board, runner, chat
        self.last = 0.0

    def due(self) -> bool:
        requested = settings.get(self.board.db, "status_check_requested")
        return time.time() - self.last >= CHECK_EVERY or bool(requested)

    async def run(self, force: bool = False) -> dict[str, dict[str, Any]]:
        if not force and not self.due():
            return load(self.board.db)
        self.last = time.time()
        settings.put(self.board.db, "status_check_requested", None)
        activity(self.board.db, "Checking connections")
        checks = {
            "browser": self.browser(), "skelbiu_login": self.skelbiu_login(), "vinted_mcp": self.vinted_mcp(),
            "vinted_login": self.vinted_login(), "codex": self.codex(),
        }  # fmt: skip
        results: dict[str, dict[str, Any]] = {}
        for name, coro in checks.items():
            try:
                results[name] = await asyncio.wait_for(coro, 120 if name == "vinted_login" else 60)
            except Exception as e:  # a check must never break the worker
                results[name] = _r("down", f"{type(e).__name__}: {e}")
        if results.get("vinted_login", {}).get("login_status") == "logged_out":
            results["vinted_login"] = await self.vinted_autologin(results["vinted_login"])
        results["vinted_search"] = self.vinted_search()
        results["discord"] = self.discord()
        self.save(results)
        return results

    def save(self, results: dict[str, dict[str, Any]]) -> None:
        old = load(self.board.db)
        stamp = now()
        for name, r in results.items():
            prev = old.get(name, {})
            r["checked_at"] = stamp
            r["since"] = prev.get("since") if prev.get("status") == r["status"] else stamp
            if r["status"] == "down" and prev.get("status") != "down" and name in CHECKS:
                label, affects, fix = CHECKS[name]
                self.board.health(f"status:{name}", "alert", f"{label} is down ({r['detail']}). Paused: {affects}. "
                                                             f"Fix: {fix}")  # fmt: skip
            elif r["status"] == "ok" and prev.get("status") == "down":
                self.board.health(f"status:{name}", "ok", f"{CHECKS.get(name, (name,))[0]} is back")
        settings.put(self.board.db, "integrations", json.dumps(results))

    # --- individual checks ---------------------------------------------------------------------------------------

    @staticmethod
    def _messaging() -> bool:
        return os.environ.get("FLIPBOARD_MESSAGING") == "1"

    async def browser(self) -> dict[str, Any]:
        if not self._messaging():
            return _r("off", "messaging is off (FLIPBOARD_MESSAGING)")
        endpoint = os.environ.get("SKELBIU_CDP_ENDPOINT", "http://127.0.0.1:9222")
        async with httpx.AsyncClient(timeout=5) as c:
            try:
                r = await c.get(endpoint.rstrip("/") + "/json/version")
                r.raise_for_status()
            except httpx.HTTPError as e:
                return _r("down", f"cannot reach {endpoint}: {type(e).__name__}")
        return _r("ok", r.json().get("Browser", "connected"))

    async def skelbiu_login(self) -> dict[str, Any]:
        if not self._messaging():
            return _r("off", "messaging is off")
        from skelbiu_mcp.messaging import Messaging

        st = (await Messaging().status()).get("login_status")
        if st == "logged_in":
            return _r("ok", "logged in")
        if st == "logged_out" and self.chat is not None and settings.load_login(self.board.db, "skelbiu"):
            return _r("warn", "logged out; the worker signs in again with your saved login on the next chat check")
        return _r("down" if st == "logged_out" else "warn", f"login status: {st}")

    async def vinted_mcp(self) -> dict[str, Any]:
        from . import vinted

        if not os.path.exists(vinted.MCP_COMMAND):
            return _r("down", f"not installed at {vinted.MCP_COMMAND}")
        if shutil.which("node") is None:
            return _r("down", "node is not installed")
        async with vinted.mcp_session() as s:
            tools = await s.list_tools()
        names = {t.name for t in tools.tools}
        missing = {"search_items", "get_item", "prepare_message", "send_message"} - names
        return _r("down", f"missing tools: {', '.join(sorted(missing))}") if missing else _r("ok", f"{len(names)} tools")

    async def vinted_login(self) -> dict[str, Any]:
        """Three separate facts: browser reachable, and Vinted logged_in / logged_out / unknown. Only a confirmed
        logout is red; a failed check is amber ("login check failed") and never asks you to log in."""
        if not self._messaging():
            return _r("off", "messaging is off")
        from .vinted import VintedMessenger

        st = await VintedMessenger().status()
        login = st.get("login_status", "unknown")
        extra = {"login_status": login, "browser_connected": st.get("browser_connected"), "reason": st.get("reason")}
        if login == "logged_in":
            return {**_r("ok", st.get("reason") or "logged in"), **extra, "short": "Vinted: logged in"}
        if login == "logged_out":
            return {**_r("down", st.get("reason") or "logged out"), **extra, "short": "Vinted: logged out"}
        where = "Browser connected · " if st.get("browser_connected") else "Browser not connected · "
        return {**_r("warn", f"{where}login check failed: {st.get('reason') or 'unknown'}"), **extra,
                "short": "Vinted: login check failed"}

    def autologin_state(self) -> dict[str, Any]:
        try:
            return json.loads(settings.get(self.board.db, "vinted_autologin_state") or "{}")
        except json.JSONDecodeError:
            return {}

    def autologin_blocked(self) -> str | None:
        """Why no automatic sign-in may be tried now (None = allowed)."""
        db = self.board.db
        if settings.get(db, "vinted_autologin") != "on":
            return "automatic sign-in is off in Settings"
        login = settings.load_login(db, "vinted")
        if not login or not login.get("username") or not login.get("password"):
            return "no Vinted login saved in Settings"
        state = self.autologin_state()
        if state.get("result") == "rejected" and state.get("login_updated_at") == settings.login_updated_at(db, "vinted"):
            return "Vinted rejected the saved login; update it in Settings"
        if state.get("at") and time.time() - datetime.fromisoformat(state["at"]).timestamp() < AUTOLOGIN_EVERY:
            return f"last automatic attempt at {state['at'][11:16]} ({state.get('result')}); next one after 12 h"
        return None

    async def vinted_autologin(self, current: dict[str, Any]) -> dict[str, Any]:
        """After a confirmed logout: one guarded sign-in with the saved login, then re-check."""
        blocked = self.autologin_blocked()
        if blocked:
            return {**current, "detail": f"{current.get('detail')} · auto sign-in: {blocked}"}
        from .vinted import VintedMessenger

        db = self.board.db
        login = settings.load_login(db, "vinted") or {}
        activity(db, "Signing in to Vinted with your saved login")
        out = await VintedMessenger().login(login["username"], login["password"])
        settings.put(db, "vinted_autologin_state", json.dumps({
            "at": now(), "result": out["result"], "detail": out["detail"],
            "login_updated_at": settings.login_updated_at(db, "vinted"),
        }))  # fmt: skip
        if out["result"] in ("signed_in", "already"):
            self.board.health("status:vinted_login", "ok", "Vinted signed in again automatically")
            return await self.vinted_login()
        if out["result"] in ("captcha", "verification"):
            msg = f"Vinted sign-in needs you: {out['detail']}. The tab is open at that step. {TUNNEL_HELP}"
        elif out["result"] == "rejected":
            msg = f"{out['detail']}. Update the Vinted login in Settings; no more attempts until then."
        else:
            msg = f"Automatic Vinted sign-in did not complete: {out['detail']}. {TUNNEL_HELP}"
        self.board.health("status:vinted_autologin", "alert", msg)
        return {**current, "detail": f"logged out · auto sign-in: {out['detail']}", "autologin": out["result"]}

    def vinted_search(self) -> dict[str, Any]:
        row = self.board.db.execute(
            "SELECT status, error, finished_at, found FROM search_jobs WHERE json_extract(params,'$.platform')='vinted'"
            " AND status IN ('done','failed') ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return _r("off", "no Vinted watches yet")
        if row["status"] == "failed":
            return _r("down", f"last search failed: {row['error'] or 'unknown error'}")
        return _r("ok", f"last search {row['finished_at']}: {row['found']} listings")

    async def codex(self) -> dict[str, Any]:
        if shutil.which("codex") is None:
            return _r("down", "codex CLI is not installed")
        proc = await asyncio.create_subprocess_exec("codex", "login", "status", stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT,
                                                    start_new_session=True)  # fmt: skip
        try:
            out, returncode = await communicate_reaped(proc, None, 30)
        except TimeoutError:
            return _r("down", "codex login status timed out")
        text = out.decode(errors="replace").strip()
        if returncode != 0 or "not logged in" in text.lower():
            return _r("down", text[-200:] or "not logged in")
        r = self.runner
        if r is not None and time.time() < r.paused_until:
            return _r("warn", f"rate limited, paused until {time.strftime('%H:%M', time.localtime(r.paused_until))}")
        if r is not None and r.using_fallback:
            return _r("warn", f"using fallback model {r.version}: {r.fallback_reason or ''}")
        failures = self.board.db.execute(
            "SELECT COUNT(*) FROM health_events WHERE kind='decision' AND level='error'"
            " AND at >= ?", ((datetime.fromisoformat(now()) - timedelta(hours=1)).isoformat(timespec="seconds"),)
        ).fetchone()[0]
        model = r.version if r is not None else "codex"
        return _r("warn", f"{model}: {failures} failed calls in the last hour") if failures >= 3 else _r("ok", model)

    def discord(self) -> dict[str, Any]:
        if not (os.environ.get("DISCORD_BOT_TOKEN") and os.environ.get("DISCORD_CHANNEL_ID")):
            return _r("off", "not configured")
        bad = self.board.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE kind NOT IN ('seller_first_message','chat_reply')"
            " AND status IN ('failed','uncertain')"
        ).fetchone()[0]
        return _r("warn", f"{bad} alert(s) not delivered") if bad else _r("ok", "configured")
