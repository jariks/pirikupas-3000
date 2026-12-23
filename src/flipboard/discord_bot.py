"""Discord buttons: a minimal gateway client that answers clicks on deal alerts (`flipboard discord-bot`).

The connection is outbound only (no public endpoint). It subscribes to no events (intents 0); Discord still delivers
INTERACTION_CREATE for buttons on the bot's own messages. Only allowed users may click: the Discord user ID in
Settings and the bot application's owner. Approve does exactly what the board's "Approve & send" does, with the
caps and message text shown in the alert. Another click after the card moved on changes nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from time import monotonic
from typing import Any

import httpx
import websockets

from . import approval, settings
from .board import Board, NotFound
from .notify import API
from .stages import Forbidden

log = logging.getLogger("flipboard.discord")
GATEWAY = "wss://gateway.discord.gg/?v=10&encoding=json"
EPHEMERAL = 64
CARD_CHANGED = "⚠️ Card changed since this alert — open the card."
STABLE_SESSION_SECONDS = 60


class DiscordBot:
    def __init__(self, board: Board, token: str | None = None, board_url: str | None = None):
        self.board = board
        self.token = token or os.environ.get("DISCORD_BOT_TOKEN") or ""
        self.board_url = (board_url or os.environ.get("FLIPBOARD_URL", "")).rstrip("/")
        self.owners: set[str] = set()
        self._ready_at: float | None = None
        self._invalid_session = False
        self.http = httpx.AsyncClient(timeout=10, headers={"User-Agent": "flipboard (self-hosted, 0.1)"})

    # --- who may click -------------------------------------------------------------------------------------------

    async def load_owners(self) -> None:
        r = await self.http.get(f"{API}/oauth2/applications/@me", headers={"Authorization": f"Bot {self.token}"})
        r.raise_for_status()
        app = r.json()
        team = app.get("team") or {}
        self.owners = {m["user"]["id"] for m in team.get("members", [])} or {app["owner"]["id"]}

    def allowed(self, user_id: str) -> bool:
        ping = (settings.get(self.board.db, "discord_ping_user_id") or "").strip()
        return user_id in self.owners or (ping.isdigit() and user_id == ping)

    # --- actions -------------------------------------------------------------------------------------------------

    def act(self, action: str, card_id: int, user_id: str) -> str:
        """Run one button action; returns the line appended to the alert."""
        by = f"discord:{user_id}"
        try:
            card = self.board.get(card_id)
        except NotFound:
            return "⚠️ This card no longer exists."
        if card["stage"] != "candidate" and action != "approve":
            return f"ℹ️ Nothing changed: the card is already **{card['stage']}**."
        try:
            if action == "dismiss":
                self.board.move(card_id, "discarded", "human", {"discard_reason": "not interested (Discord)"},
                                data={"by": by})  # fmt: skip
                return "❌ Dismissed."
            if action == "approve":
                with self.board.tx():
                    card = self.board.get(card_id)  # check after acquiring the write lock
                    row = self.board.db.execute(
                        "SELECT payload FROM outbox WHERE idempotency_key=?", (f"hot_deal:{card_id}",)
                    ).fetchone()
                    payload = json.loads(row["payload"]) if row else {}
                    shown = payload.get("approve") or {}
                    if shown.get("offer_cap") is None:
                        return "⚠️ No caps in this alert: approve on the board."
                    current = {**approval.defaults(self.board, card),
                               **{k: card[k] for k in shown if card.get(k) is not None}}
                    if (card["stage"] != "candidate" or card.get("ask_price") != payload.get("ask_price")
                            or any(current.get(k) != shown.get(k) for k in
                                   ("offer_cap", "total_cap", "first_message", "auto_negotiate"))):
                        return CARD_CHANGED
                    fields = {k: v for k, v in shown.items() if v is not None}
                    fields["auto_negotiate"] = bool(shown.get("auto_negotiate"))
                    note = approval.approve(self.board, card_id, fields, bool(fields.get("first_message")), by)
                if note:
                    return f"✅ Approved at {shown['offer_cap']:.0f} € ({note})."
                if fields.get("first_message"):
                    return f"✅ Approved at {shown['offer_cap']:.0f} €. The message goes out on the worker's next tick."
                return f"✅ Approved at {shown['offer_cap']:.0f} €. No message drafted: write it on the board."
        except Forbidden as e:
            return "⚠️ Not done: " + "; ".join(e.reasons) + ". Open the card to fix it."
        return "⚠️ Unknown button."

    async def handle(self, i: dict[str, Any]) -> None:
        if i.get("type") != 3:  # message component
            return
        parts = str((i.get("data") or {}).get("custom_id", "")).split(":")
        user_id = str(((i.get("member") or {}).get("user") or i.get("user") or {}).get("id", ""))
        callback = f"{API}/interactions/{i['id']}/{i['token']}/callback"
        if len(parts) != 3 or parts[0] != "fb" or not parts[2].isdigit():
            return
        if not self.allowed(user_id):
            await self.http.post(callback, json={"type": 4, "data": {
                "content": "Only the board owner can use these buttons.", "flags": EPHEMERAL}})  # fmt: skip
            return
        r = await self.http.post(callback, json={"type": 6})
        r.raise_for_status()  # acknowledge before a database write can wait for the worker
        webhook = f"{API}/webhooks/{i['application_id']}/{i['token']}"
        result = await asyncio.to_thread(self.act, parts[1], int(parts[2]), user_id)
        log.info("button %s on card %s by %s: %s", parts[1], parts[2], user_id, result)
        if result == CARD_CHANGED:
            r = await self.http.post(webhook, json={"content": result, "flags": EPHEMERAL,
                                                   "allowed_mentions": {"parse": []}})
            r.raise_for_status()
            return
        original = (i.get("message") or {}).get("content", "")
        card_link = f"{self.board_url}/card/{parts[2]}" if self.board_url else ""
        original = original.removesuffix(card_link).rstrip() if card_link else original
        suffix = (f"\n{card_link}" if card_link else "") + f"\n\n{result}"
        content = original[:max(0, 1990 - len(suffix))] + suffix
        if result.startswith("⚠️"):  # keep the buttons so it can be tried again after a fix on the board
            buttons = (i.get("message") or {}).get("components") or []
        else:
            link = {"type": 2, "style": 5, "label": "Open card", "url": f"{self.board_url}/card/{parts[2]}"}
            buttons = [{"type": 1, "components": [link]}] if self.board_url else []
        r = await self.http.patch(f"{webhook}/messages/@original", json={"content": content, "components": buttons,
                                                                      "allowed_mentions": {"parse": []}})  # fmt: skip
        if r.is_error:
            log.warning("interaction reply failed: %s %s", r.status_code, r.text[:300])

    # --- gateway -------------------------------------------------------------------------------------------------

    async def session(self) -> None:
        async with websockets.connect(GATEWAY, max_size=2**23) as ws:
            hello = json.loads(await ws.recv())
            interval = hello["d"]["heartbeat_interval"] / 1000
            seq: list[int | None] = [None]

            async def beat() -> None:
                await asyncio.sleep(interval * random.random())
                while True:
                    await ws.send(json.dumps({"op": 1, "d": seq[0]}))
                    await asyncio.sleep(interval)

            hb = asyncio.create_task(beat())
            try:
                await ws.send(json.dumps({"op": 2, "d": {"token": self.token, "intents": 0, "properties": {
                    "os": "linux", "browser": "flipboard", "device": "flipboard"}}}))  # fmt: skip
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("s") is not None:
                        seq[0] = msg["s"]
                    op, t = msg.get("op"), msg.get("t")
                    if op == 0 and t == "READY":
                        self._ready_at = monotonic()
                        log.info("connected as %s", msg["d"]["user"]["username"])
                    elif op == 0 and t == "INTERACTION_CREATE":
                        try:
                            await self.handle(msg["d"])
                        except Exception:
                            log.exception("button click failed")
                    elif op == 1:
                        await ws.send(json.dumps({"op": 1, "d": seq[0]}))
                    elif op in (7, 9):  # reconnect / invalid session: start a fresh session
                        self._invalid_session = op == 9
                        return
            finally:
                hb.cancel()
                await asyncio.gather(hb, return_exceptions=True)

    async def run_forever(self) -> None:
        if not self.token:
            raise SystemExit("DISCORD_BOT_TOKEN is not set")
        await self.load_owners()
        log.info("buttons accepted from %s (+ the user ID in Settings)", ", ".join(sorted(self.owners)))
        delay = 1.0
        while True:
            self._ready_at = None
            self._invalid_session = False
            try:
                await self.session()
            except (OSError, websockets.WebSocketException) as e:
                if isinstance(e, websockets.ConnectionClosed) and e.rcvd and e.rcvd.code in (4004, 4013, 4014):
                    raise SystemExit(f"Discord refused the bot: {e.rcvd.code} {e.rcvd.reason}") from e
                log.warning("gateway connection lost: %s", e)
            if self._ready_at is not None and monotonic() - self._ready_at >= STABLE_SESSION_SECONDS:
                delay = 1.0
            wait = delay + random.random()
            if self._invalid_session:
                wait = max(wait, random.uniform(1, 5))
            await asyncio.sleep(wait)
            delay = min(delay * 2, 300)
