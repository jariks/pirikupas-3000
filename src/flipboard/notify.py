"""Outbox dispatch to Discord (REST, outbound only). Reuses the existing bot token and offers channel.

Each message carries the outbox idempotency key as a Discord nonce with `enforce_nonce`, so a retry within Discord's
dedup window cannot post twice. A send that may or may not have gone out is marked `uncertain` and checked against
the channel history before it is retried.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
from time import time
from typing import Any

import httpx

from . import settings
from .board import Board
from .chat import CHAT_KINDS
from .db import now

log = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
MAX_ATTEMPTS = 5
PING_KINDS = {"hot_deal"}  # mention you (when a user ID is set) so the phone buzzes


def _nonce(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:25]


def _retry_after(response: httpx.Response) -> float:
    try:
        body = response.json()
    except ValueError:
        body = {}
    values = [response.headers.get("Retry-After"), response.headers.get("X-RateLimit-Reset-After")]
    if isinstance(body, dict):
        values.append(body.get("retry_after"))
    seconds = [1.0]
    for value in values:
        try:
            n = float(value)
            if math.isfinite(n) and n >= 0:
                seconds.append(n)
        except (TypeError, ValueError):
            pass
    return max(seconds)


def render(kind: str, p: dict[str, Any], board_url: str, limit: int | None = 1900) -> str:
    link = f"{board_url}/card/{p['card_id']}" if p.get("card_id") and board_url else ""
    title = p.get("title") or ""
    if kind == "stage_agreed":
        text = f"✅ Agreed: **{title}** for {p.get('agreed_price')} €. Pay and mark it Bought on the board."
    elif kind == "stage_lost":
        text = f"❌ Lost: **{title}** ({p.get('reason') or 'refused/unavailable'})."
    elif kind == "stage_liquidate":
        text = f"⏳ Liquidate: **{title}** is past max days held. Reprice to {p.get('list_price')} €."
    elif kind == "candidate":
        text = (f"💡 Candidate: **{title}** ask {p.get('ask_price')} €, target {p.get('target_price')} €, "
                f"profit ≈ {p.get('profit_est')} € ({p.get('comps_n')} comps)")  # fmt: skip
    elif kind == "hot_deal":
        where = "Vinted" if p.get("platform") == "vinted" else "Skelbiu"
        fee = f" ({p.get('buy_price')} € with buyer costs)" if p.get("buy_price") != p.get("ask_price") else ""
        text = (f"🔥 Hot deal on {where}: **{title}** for {p.get('ask_price')} €{fee}, resells ≈ {p.get('target_price')} € "
                f"(+{p.get('markup_pct')} %, profit ≈ {p.get('profit_est')} €, {p.get('comps_n')} comps). "
                f"Good deals go fast: check it and approve on the board.")  # fmt: skip
        if p.get("url"):
            text += f"\nListing: <{p['url']}>"
        a = p.get("approve") or {}
        if a.get("offer_cap") is not None:
            text += (f"\n**Approve** = offer cap {a['offer_cap']:.0f} € (total {a.get('total_cap') or a['offer_cap']:.0f} €), "
                     f"AI negotiates: {'on' if a.get('auto_negotiate') else 'off'}")  # fmt: skip
            if a.get("first_message"):
                text += f", and this message goes to the seller:\n> {a['first_message']}"
    elif kind == "digest":
        counts = p.get("counts") or {}
        text = (f"📋 Daily: {p.get('new_candidates_24h')} new candidates · {counts.get('candidate', 0)} open · "
                f"{sum(counts.get(s, 0) for s in ('bought', 'inspected', 'prepared', 'drafted', 'listed'))} in stock · "
                f"{p.get('money_tied_up')} € tied up · {p.get('profit_month')} € profit this month")  # fmt: skip
    elif kind == "scam_alert":
        text = f"🚩 Possible scam on **{title}** ({p.get('signal')}). Don't click links; no reply drafted."
    elif kind == "buyer_offer":
        price = f"{p.get('price'):.0f} €" if p.get("price") is not None else "asking price"
        text = f"💬 Buyer for **{title}**: {p.get('intent')} at {price} (floor {p.get('floor'):.0f} €). Reply on the board."
    elif kind == "health_alert":
        text = f"⚠️ Pirikupas 3000 health: {p.get('kind')}: {p.get('message')}"
    else:
        text = f"{kind}: {json.dumps(p, ensure_ascii=False)[:1500]}"
    suffix = f"\n{link}" if link else ""
    if limit is not None and len(text) + len(suffix) > limit:
        text = text[:max(0, limit - len(suffix) - 1)] + "…"
    return f"{text}{suffix}".strip()


def components(kind: str, p: dict[str, Any], board_url: str) -> list[dict[str, Any]]:
    """Buttons under a deal alert. Approve/Dismiss clicks reach `flipboard discord-bot` over the gateway."""
    if kind != "hot_deal" or not p.get("card_id"):
        return []
    cid = p["card_id"]
    buttons: list[dict[str, Any]] = []
    if ((p.get("approve") or {}).get("offer_cap") is not None
            and len(render(kind, p, board_url, limit=None)) <= 1900):
        buttons.append({"type": 2, "style": 3, "label": "Approve & send", "custom_id": f"fb:approve:{cid}"})
    buttons.append({"type": 2, "style": 4, "label": "Not interested", "custom_id": f"fb:dismiss:{cid}"})
    if board_url:
        buttons.append({"type": 2, "style": 5, "label": "Open card", "url": f"{board_url}/card/{cid}"})
    return [{"type": 1, "components": buttons}]


class Discord:
    def __init__(self, token: str | None = None, channel_id: str | None = None, board_url: str | None = None):
        self.token = token or os.environ.get("DISCORD_BOT_TOKEN")
        self.channel_id = channel_id or os.environ.get("DISCORD_CHANNEL_ID")
        self.board_url = (board_url or os.environ.get("FLIPBOARD_URL", "")).rstrip("/")
        self._rate_limited_until = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.token and self.channel_id)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bot {self.token}", "User-Agent": "flipboard (self-hosted, 0.1)"}

    async def _already_posted(self, client: httpx.AsyncClient, nonce: str) -> bool:
        r = await client.get(f"{API}/channels/{self.channel_id}/messages", params={"limit": 50}, headers=self._headers())
        r.raise_for_status()
        return any(m.get("nonce") == nonce for m in r.json())

    async def dispatch(self, board: Board, limit: int = 10) -> int:
        if not self.configured:
            return 0
        kinds = ",".join("?" * len(CHAT_KINDS))
        board.db.execute(
            f"UPDATE outbox SET status='failed', last_error=COALESCE(last_error, 'Discord attempts exhausted')"
            f" WHERE status IN ('pending','uncertain') AND attempts >= ? AND kind NOT IN ({kinds})",
            (MAX_ATTEMPTS, *CHAT_KINDS),
        )
        blocked_until = board.db.execute(
            "SELECT MAX(CASE WHEN json_valid(payload) THEN json_extract(payload, '$._discord_retry_at') END)"
            f" FROM outbox WHERE status IN ('pending','uncertain') AND kind NOT IN ({kinds})"
            " AND last_error='rate limited'", CHAT_KINDS,
        ).fetchone()[0]
        self._rate_limited_until = max(self._rate_limited_until, blocked_until or 0)
        if time() < self._rate_limited_until:
            return 0
        rows = board.db.execute(
            f"SELECT * FROM outbox WHERE status IN ('pending','uncertain') AND attempts < ?"
            f" AND kind NOT IN ({kinds}) AND CASE WHEN json_valid(payload)"
            " THEN COALESCE(json_extract(payload, '$._discord_retry_at'), 0) ELSE 0 END <= ? ORDER BY id LIMIT ?",
            (MAX_ATTEMPTS, *CHAT_KINDS, time(), limit),  # seller messages have their own dispatcher
        ).fetchall()
        sent = 0
        async with httpx.AsyncClient(timeout=20) as client:
            for row in rows:
                try:
                    payload = json.loads(row["payload"])
                    content = render(row["kind"], payload, self.board_url)
                    buttons = components(row["kind"], payload, self.board_url)
                except Exception as e:
                    log.exception("cannot render Discord alert %s", row["id"])
                    board.db.execute("UPDATE outbox SET status='failed', last_error=? WHERE id=?",
                                     (f"{type(e).__name__}: {e}"[:500], row["id"]))
                    continue
                nonce = _nonce(row["idempotency_key"])
                attempts = row["attempts"] + 1
                board.db.execute("UPDATE outbox SET attempts=attempts+1 WHERE id=?", (row["id"],))
                try:
                    if row["status"] == "uncertain" and await self._already_posted(client, nonce):
                        board.db.execute("UPDATE outbox SET status='sent', sent_at=?, last_error=NULL WHERE id=?",
                                         (now(), row["id"]))
                        continue
                    mentions: dict[str, Any] = {"parse": []}
                    ping = (settings.get(board.db, "discord_ping_user_id") or "").strip()
                    if row["kind"] in PING_KINDS and ping.isdigit():
                        content = f"<@{ping}> {content}"
                        mentions["users"] = [ping]
                    body = {"content": content, "nonce": nonce, "enforce_nonce": True, "allowed_mentions": mentions,
                            "components": buttons}
                    r = await client.post(
                        f"{API}/channels/{self.channel_id}/messages", json=body, headers=self._headers()
                    )
                    r.raise_for_status()
                    board.db.execute("UPDATE outbox SET status='sent', sent_at=?, last_error=NULL WHERE id=?",
                                     (now(), row["id"]))
                    sent += 1
                except httpx.HTTPError as e:
                    code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                    if code == 429:
                        self._rate_limited_until = time() + _retry_after(e.response)
                        board.db.execute(
                            "UPDATE outbox SET attempts=attempts-1, last_error='rate limited',"
                            " payload=json_set(payload, '$._discord_retry_at', ?) WHERE id=?",
                            (self._rate_limited_until, row["id"]),
                        )
                        break
                    # A network failure may have reached Discord: verify before retrying.
                    uncertain = isinstance(e, (httpx.TimeoutException, httpx.NetworkError)) or row["status"] == "uncertain"
                    status = "uncertain" if uncertain else "pending"
                    if attempts >= MAX_ATTEMPTS or (code is not None and 400 <= code < 500):
                        status = "failed"
                    board.db.execute(
                        "UPDATE outbox SET status=?, last_error=?,"
                        " payload=json_set(payload, '$._discord_retry_at', ?) WHERE id=?",
                        (status, str(e)[:500], time() + min(20 * 2 ** (attempts - 1), 300), row["id"]),
                    )
        return sent
