"""Skelbiu and Vinted chat for the board: deliver messages, read replies, classify them, apply the stage rules.

Outgoing messages are either text you approved (Send / Approve & send in the board), or, on cards where you switched
auto-negotiation on, replies code decided (prices) and the model worded (see negotiate.py), limited per card. The
worker delivers each message once and then looks for it in the conversation. It never retries an uncertain send;
you choose "Send again" (still deduplicated against the conversation) or "Mark sent".

Replies are classified by the decider and the transition table decides what that means for the card. Reply texts
the board suggests are drafts: templates for prices, Codex for answers to buyer questions.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any, Protocol

from skelbiu_mcp.client import NotFoundError, SkelbiuError
from skelbiu_mcp.messaging import CLOCK_SLACK_MS, listing_id
from skelbiu_mcp.parser import parse_detail

from .board import Board, content_hash
from .codex import TRANSIENT, CodexError, CodexRunner
from .db import now
from .decide import CONVERSATION_QUESTIONS, BudgetExceeded
from .stages import Forbidden

log = logging.getLogger(__name__)

CHAT_KINDS = ("seller_first_message", "chat_reply")
POLL_MINUTES = float(os.environ.get("FLIPBOARD_CHAT_POLL_MINUTES", "10"))
LISTING_CHECK_HOURS = float(os.environ.get("FLIPBOARD_LISTING_CHECK_HOURS", "6"))
VERIFY_CHECKS = 3  # read-only checks of an uncertain send before it waits for you
BUY_STAGES = ("approved", "contacted", "negotiating", "agreed")
CLASSIFY_BUY = ("contacted", "negotiating")
SELL_STAGES = ("listed", "liquidate", "reserved")
INTENT_P, ACCEPT_P = 0.80, 0.90


class Messenger(Protocol):
    async def inbox(self) -> list[dict[str, Any]]: ...
    async def read_chat(self, chat_id: int) -> dict[str, Any]: ...
    async def send_to_listing(
        self, listing: str, message: str, expect_chat_id: int | None = None, dedupe_since_ms: float | None = None
    ) -> dict[str, Any]: ...
    async def send_to_chat(self, chat_id: int, message: str, dedupe_since_ms: float | None = None) -> dict[str, Any]: ...


# --- money in message text ---------------------------------------------------------------------------------------

_FOREIGN = r"z[łl](?:ot\w*)?|pln|usd|dollars?|gbp|rub|czk|kč|chf|sek|nok|dkk|uah|byn|[$£₽¥₴]"
_AMOUNT = re.compile(
    rf"(?<![\w.,])(?:(?P<foreign_prefix>{_FOREIGN})\s*)?"
    r"(?P<whole>\d{1,3}(?:[.,\u00a0\u202f ]\d{3})+|\d+)(?:[.,](?P<cents>\d{1,2}))?(?!\d)\s*"
    rf"(?:(?P<eur>€|eur(?:ų|ai|as|o)?\b|e\b)|(?P<foreign_suffix>{_FOREIGN})(?![^\W\d_]))?",
    re.IGNORECASE,
)
_UNIT = re.compile(r"\s*(gb|tb|mb|mah|%|val|min|h\b|d\b|cm|mm|kg|vnt\b|g\b|w\b|hz|m\.|met|pro\b|max\b|plus|mini|serij)",
                   re.I)  # fmt: skip
_LINK = re.compile(r"https?://|www\.|\b[\w-]+\.(?:lt|com|net|org|link|site|info|xyz|online)/\S*", re.I)


def _scan(text: str) -> list[tuple[int, int, float, str]]:
    """(start, end, value, currency) for money candidates, excluding units and bare years."""
    out = []
    for m in _AMOUNT.finditer(text):
        whole, cents = m.group("whole", "cents")
        value = float(re.sub(r"[.,\u00a0\u202f ]", "", whole) + ("." + cents if cents else ""))
        kind = "foreign" if m.group("foreign_prefix") or m.group("foreign_suffix") else "eur" if m.group("eur") else "bare"
        if kind == "bare" and (_UNIT.match(text, m.end()) or (1990 <= value <= 2035 and not cents)):
            continue
        out.append((m.start(), m.end(), value, kind))
    return out


def amounts(text: str, lo: float | None = None, hi: float | None = None, every: bool = False) -> list[float]:
    """Euro prices, or plausible bare numbers. `every` includes bare and foreign amounts alongside euro prices
    for limit checks; foreign amounts never become euro prices."""
    with_cur, bare = [], []
    for _, _, value, kind in _scan(text):
        if kind == "eur":
            with_cur.append(value)
        elif (kind == "bare" or every) and (lo is None or value >= lo) and (hi is None or value <= hi):
            bare.append(value)
    return with_cur + bare if every else with_cur or bare


def foreign_currency(text: str) -> bool:
    return any(kind == "foreign" for _, _, _, kind in _scan(text))


def price_in(text: str, reference: float | None) -> float | None:
    """The last plausible price in a message, judged against the listing's price."""
    lo, hi = (reference * 0.3, reference * 2.5) if reference else (10, 20000)
    values = [v for _, _, v, k in _scan(text) if k == "eur"] if foreign_currency(text) else amounts(text, lo, hi)
    found = [a for a in values if lo <= a <= hi]
    return found[-1] if found else None


_CHARGE = re.compile(r"\b(?:siunt\w*|pristat\w*|kurjer\w*|paštomat\w*|pastomat\w*|shipping|delivery|postage|dostaw\w*|wysy\w*)",
                     re.IGNORECASE)  # fmt: skip


def agreement_in(text: str, last_offer: float | None) -> tuple[float | None, float | None]:
    """Item price and total for a simple acceptance; unresolved amounts require review."""
    tokens = _scan(text)
    prices, charges = [], []
    prev = 0
    for i, (start, end, value, _) in enumerate(tokens):
        before = re.split(r"[,;.!?\n]", text[prev:start])[-1]
        after = text[end:tokens[i + 1][0] if i + 1 < len(tokens) else len(text)]
        suffix = re.split(r"[,;.!?\n]", after)
        prefix_charge = before.rstrip().endswith("+") or _CHARGE.search(before)
        suffix_charge = _CHARGE.match(after.lstrip())
        if suffix_charge and i < len(tokens) - 1 and len(suffix) == 1 and not prefix_charge:
            raise ValueError("acceptance has an ambiguous shipping charge")
        charge = prefix_charge or suffix_charge
        (charges if charge else prices).append(value)
        prev = end
    extra = r"\+|\b(?:plius|plus|papildomai|extra)\b"
    alternatives = len(tokens) > 1 and re.search(r"\b(?:arba|or|lub|albo)\b", text, re.IGNORECASE)
    unpriced = re.search(extra, text[prev:], re.IGNORECASE) or (re.search(extra, text, re.IGNORECASE) and not charges)
    if len(prices) > 1 or alternatives or unpriced:
        raise ValueError("acceptance amounts or additional charges need review")
    price = prices[0] if prices else last_offer
    return price, round(price + sum(charges), 2) if price is not None else None


def check_outgoing(card: dict[str, Any], side: str, text: str) -> list[str]:
    """Deterministic limits on what you can send: never offer above your cap, never ask below your floor."""
    reasons = []
    if not text.strip():
        return ["message is empty"]
    if len(text) > 2000:
        reasons.append("message is longer than 2000 characters")
    if _LINK.search(text):
        reasons.append("message contains a link")
    if side == "buy":
        cap = card.get("offer_cap")
        if cap is None:
            reasons.append("offer_cap is not set")
        else:
            above = [a for a in amounts(text, 10, None, every=True) if a > cap]
            if above:
                reasons.append(f"message mentions {above[0]:.0f} €, above your offer cap {cap:.0f} €")
    else:
        floor = card.get("quick_sale_price") if card["stage"] == "liquidate" else card.get("floor_price")
        ref = card.get("list_price") or floor
        if floor and not card.get("price_override"):
            below = [a for a in amounts(text, (ref or floor) * 0.3, None, every=True) if a < floor]
            if below:
                reasons.append(f"message mentions {below[0]:.0f} €, below your floor {floor:.0f} €")
    return reasons


def _round5(x: float) -> float:
    return float(round(x / 5) * 5)


def buy_draft(card: dict[str, Any], seller_price: float | None) -> str | None:
    cap = card.get("offer_cap")
    if not cap or seller_price is None:
        return None
    if seller_price <= cap:
        return f"Gerai, {seller_price:.0f} € tinka. Kada ir kur galėčiau atsiimti?"
    last = card.get("last_offer") or _round5(cap * 0.9)
    offer = min(cap, _round5((last + seller_price) / 2))
    return f"Ačiū. Galėčiau pasiūlyti {offer:.0f} €, atsiimčiau greitai ir sumokėčiau iškart."


def sell_draft(card: dict[str, Any], intent: str, price: float | None) -> str | None:
    floor = (card.get("quick_sale_price") if card["stage"] == "liquidate" else card.get("floor_price")) or 0
    list_price = card.get("list_price") or floor
    if intent == "lowball":
        counter = max(floor, _round5(list_price * 0.95))
        return f"Ačiū už pasiūlymą, bet už tiek neparduosiu. Galiu atiduoti už {counter:.0f} €."
    if intent == "offer" and price is not None:
        return f"Gerai, {price:.0f} € tinka. Kada galėtumėte atsiimti?"
    if intent == "ready_to_buy":
        return "Taip, dar turiu. Kada galėtumėte atsiimti?"
    return None


# --- queueing (board side) ---------------------------------------------------------------------------------------


def card_chats(board: Board, card_id: int) -> list[dict[str, Any]]:
    chats = [dict(r) for r in board.db.execute("SELECT * FROM chats WHERE card_id=? ORDER BY updated_at DESC",
                                                (card_id,))]  # fmt: skip
    for c in chats:
        c["messages"] = [dict(r) for r in board.db.execute(
            "SELECT * FROM chat_messages WHERE chat_id=? ORDER BY time_ms DESC LIMIT 12", (c["chat_id"],))][::-1]
    return chats


def card_outbox(board: Board, card_id: int) -> list[dict[str, Any]]:
    rows = board.db.execute(
        f"SELECT * FROM outbox WHERE card_id=? AND kind IN ({','.join('?' * len(CHAT_KINDS))}) ORDER BY id DESC"
        " LIMIT 10", (card_id, *CHAT_KINDS)).fetchall()  # fmt: skip
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def queue_message(board: Board, card_id: int, text: str, chat_id: int | None, actor: str) -> int:
    """Approve one message for delivery. The Send button calls this; it is the authorization for this exact text.

    actor "auto": a negotiation reply on a card where you switched auto-negotiation on (buy side, while
    contacted/negotiating, within the per-card limit)."""
    text = text.strip()
    card = board.get(card_id)
    if actor == "auto":
        from . import settings

        limit = int(settings.get(board.db, "max_auto_messages") or 6)
        if not card.get("auto_negotiate"):
            raise Forbidden(["auto-negotiation is off for this card"])
        if card["stage"] not in CLASSIFY_BUY:
            raise Forbidden([f"auto-negotiation only replies while contacted/negotiating, card is {card['stage']}"])
        if (card.get("auto_messages") or 0) >= limit:
            raise Forbidden([f"auto-negotiation limit of {limit} messages reached"])
    elif actor != "human":
        raise Forbidden(["only you can approve a message to a seller or buyer"])
    if chat_id is None:
        if card["stage"] not in ("approved", "contacted", "negotiating"):
            raise Forbidden([f"cannot message the seller from stage {card['stage']}"])
        side, target = "buy", {"listing_url": card["source_url"]}
    else:
        chat = board.db.execute("SELECT * FROM chats WHERE chat_id=? AND card_id=?", (chat_id, card_id)).fetchone()
        if chat is None:
            raise Forbidden(["this conversation does not belong to the card"])
        side, target = chat["side"], {"chat_id": chat_id}
        ok = BUY_STAGES if side == "buy" else SELL_STAGES
        if card["stage"] not in ok:
            raise Forbidden([f"cannot message from stage {card['stage']}"])
    if reasons := check_outgoing(card, side, text):
        raise Forbidden(reasons)
    kind = "seller_first_message" if card["stage"] == "approved" else "chat_reply"
    key = f"chat:{card_id}:{chat_id or 'listing'}:{content_hash(text)}"
    with board.tx():
        row = board.db.execute("SELECT * FROM outbox WHERE idempotency_key=?", (key,)).fetchone()
        if row is not None:
            if row["status"] == "sent":
                raise Forbidden(["this exact message was already sent"])
            stale = row["status"] == "sending" and row["attempts"] > VERIFY_CHECKS  # left by a crash
            if row["status"] in ("failed", "uncertain") or stale:  # "Send again": still deduplicated against the chat
                board.db.execute("UPDATE outbox SET status='pending', last_error=NULL, attempts=0 WHERE id=?",
                                 (row["id"],))
            return int(row["id"])
        board.enqueue(kind, {**target, "text": text, "side": side, "card_id": card_id}, key=key, card_id=card_id)
        board.event(card_id, "code" if actor == "auto" else actor, "message_approved",
                    {"text": text, "auto": actor == "auto", **target})  # fmt: skip
        if actor == "auto":
            board.db.execute("UPDATE cards SET auto_messages=COALESCE(auto_messages,0)+1 WHERE id=?", (card_id,))
        return int(board.db.execute("SELECT id FROM outbox WHERE idempotency_key=?", (key,)).fetchone()[0])


def mark_sent(board: Board, outbox_id: int, actor: str) -> None:
    """You checked the conversation and the message is there."""
    if actor != "human":
        raise Forbidden(["only you can confirm a delivery"])
    row = board.db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
    if row is None or row["kind"] not in CHAT_KINDS or row["status"] not in ("uncertain", "failed", "sending"):
        raise Forbidden(["only an uncertain or failed message can be marked sent"])
    _delivered(board, dict(row), json.loads(row["payload"]), None, actor)


def _delivered(board: Board, row: dict[str, Any], p: dict[str, Any], chat_id: int | None, actor: str) -> None:
    with board.tx():
        board.db.execute("UPDATE outbox SET status='sent', sent_at=?, last_error=NULL WHERE id=?", (now(), row["id"]))
        card = board.get(p["card_id"])
        chat_id = chat_id or p.get("chat_id") or card.get("chat_id")
        fields: dict[str, Any] = {}
        if p["side"] == "buy":
            if chat_id and not card.get("chat_id"):
                fields["chat_id"] = chat_id
            # Only a plausible price counts as an offer ("iPhone 13" must not become an offer of 13 €).
            offered = price_in(p["text"], card.get("ask_price"))
            if offered is not None and offered <= (card.get("offer_cap") or 0):
                fields["last_offer"] = offered
        if chat_id:
            board.db.execute(
                "INSERT INTO chats (chat_id, card_id, side, listing_id, platform, updated_at) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(chat_id) DO UPDATE SET card_id=excluded.card_id, draft=NULL, updated_at=excluded.updated_at",
                (chat_id, card["id"], p["side"], card.get("source_listing_id") if p["side"] == "buy" else None,
                 card.get("platform") or "skelbiu", now()),
            )  # fmt: skip
        board.event(card["id"], actor, "message_sent", {"text": p["text"], "chat_id": chat_id})
        if row["kind"] == "seller_first_message" and card["stage"] == "approved":
            board.move(card["id"], "contacted", "code", fields)
        elif fields:
            board.update(card["id"], fields, "code")


# --- the worker side ---------------------------------------------------------------------------------------------


class ChatSync:
    def __init__(self, board: Board, messenger: Messenger, decider: Any, runner: CodexRunner | None = None,
                 client: Any = None):  # fmt: skip
        self.board = board
        self.m = messenger
        self.decider = decider
        self.runner = runner
        self.client = client
        self.last_poll = datetime.min
        self.last_login_attempt = datetime.min
        from .vinted import RoutedMessenger

        if isinstance(messenger, RoutedMessenger):
            messenger.restore_routes(board.db)

    async def relogin(self, error: Exception) -> bool:
        """Sign in again with the Skelbiu login saved in Settings. At most once every 6 hours, so a wrong
        password or a CAPTCHA never turns into repeated attempts."""
        from . import settings

        if "log in to skelbiu" not in str(error).lower() or not hasattr(self.m, "login"):
            return False
        if datetime.now() - self.last_login_attempt < timedelta(hours=6):
            return False
        login = settings.load_login(self.board.db, "skelbiu")
        if not login or not login.get("username") or not login.get("password"):
            return False
        self.last_login_attempt = datetime.now()
        try:
            result = await self.m.login(login["username"], login["password"])
        except SkelbiuError as e:
            self.board.health("chat", "alert", f"Skelbiu sign-in with the saved login failed: {e}")
            return False
        self.board.health("chat", "ok", f"Skelbiu session restored ({result.get('action')})")
        return True

    # outgoing

    async def deliver(self) -> int:
        """Deliver approved messages (one attempt each) and re-check uncertain ones by reading the chat."""
        db = self.board.db
        kinds = ",".join("?" * len(CHAT_KINDS))
        done = 0
        for row in db.execute(f"SELECT * FROM outbox WHERE kind IN ({kinds}) AND status='pending' ORDER BY id LIMIT 3",
                              CHAT_KINDS).fetchall():  # fmt: skip
            row, p = dict(row), json.loads(row["payload"])
            # A cached batch can be stale after an await: only the worker that claims this row may send it.
            claimed = db.execute("UPDATE outbox SET status='sending', attempts=attempts+1"
                                 " WHERE id=? AND status='pending'", (row["id"],))
            if claimed.rowcount != 1:
                continue
            # The card may have moved, or its caps changed, since you pressed Send.
            card = self.board.get(p["card_id"])
            allowed = (("approved",) if row["kind"] == "seller_first_message" else
                       BUY_STAGES if p["side"] == "buy" else SELL_STAGES)  # fmt: skip
            reasons = ([] if card["stage"] in allowed else [f"card is now {card['stage']}"]) + check_outgoing(
                card, p["side"], p["text"])
            if reasons:
                db.execute("UPDATE outbox SET status='failed', last_error=? WHERE id=?",
                           ("not sent: " + "; ".join(reasons), row["id"]))  # fmt: skip
                continue
            since = datetime.fromisoformat(row["created_at"]).timestamp() * 1000
            try:
                if p["side"] == "sell":
                    r = await self.m.send_to_chat(p["chat_id"], p["text"], dedupe_since_ms=since)
                else:  # via the listing: works for old chats too, and checks it is this listing's chat
                    r = await self.m.send_to_listing(card["source_url"], p["text"], expect_chat_id=p.get("chat_id"),
                                                     dedupe_since_ms=since)  # fmt: skip
            except Exception as e:  # raised before the click: nothing was sent
                db.execute("UPDATE outbox SET status='failed', last_error=? WHERE id=?", (str(e)[:500], row["id"]))
                self.board.health("chat", "alert" if "Log in" in str(e) else "error", f"message not sent: {e}")
                continue
            if r["status"] in ("delivered", "already_sent"):
                _delivered(self.board, row, p, r.get("chat_id"), "code")
                done += 1
            else:
                db.execute("UPDATE outbox SET status='uncertain', last_error=? WHERE id=?",
                           (r.get("error") or r["status"], row["id"]))
                if r.get("error"):
                    self.board.health("chat", "error", f"message delivery uncertain: {r['error']}")
                if r.get("chat_id") and not p.get("chat_id"):
                    p["chat_id_seen"] = r["chat_id"]
                    db.execute("UPDATE outbox SET payload=? WHERE id=?", (json.dumps(p, ensure_ascii=False), row["id"]))
        for row in db.execute(f"SELECT * FROM outbox WHERE kind IN ({kinds}) AND status IN ('uncertain','sending')"
                              " AND attempts <= ? ORDER BY id LIMIT 3", (*CHAT_KINDS, VERIFY_CHECKS)).fetchall():
            row, p = dict(row), json.loads(row["payload"])
            db.execute("UPDATE outbox SET attempts=attempts+1 WHERE id=?", (row["id"],))
            try:
                chat_id = (p.get("chat_id") or p.get("chat_id_seen") or
                           self.board.get(p["card_id"]).get("chat_id") or await self._find_chat(p))
                if chat_id is None:
                    continue
                msgs = (await self.m.read_chat(chat_id))["messages"]
            except SkelbiuError as e:
                self.board.health("chat", "error", f"message verification failed: {e}")
                continue
            since = datetime.fromisoformat(row["created_at"]).timestamp() * 1000 - CLOCK_SLACK_MS
            want = " ".join(p["text"].split())
            if any(x["mine"] and " ".join(x["text"].split()) == want and (x["time_ms"] or 0) >= since for x in msgs):
                _delivered(self.board, row, p, chat_id, "code")
                done += 1
        return done

    async def _find_chat(self, p: dict[str, Any]) -> int | None:
        from .vinted import InboxReadError, is_vinted, item_id

        lid = listing_id(p.get("listing_url")) or item_id(p.get("listing_url"))
        platform = "vinted" if is_vinted(p.get("listing_url")) else "skelbiu"
        try:
            inbox = await self.m.inbox()
        except InboxReadError as e:
            inbox = e.chats
            self.board.health("chat", "error", f"chat discovery partially failed: {e}")
        return next((c["chat_id"] for c in inbox if c["listing_id"] == lid and lid and
                     (c.get("platform") or "skelbiu") == platform), None)

    # incoming

    def _cards(self) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
        buy, sell = {}, {}
        for stage in BUY_STAGES:
            for c in self.board.list(stage=stage):
                if c.get("source_listing_id"):
                    buy[int(c["source_listing_id"])] = c
        for stage in SELL_STAGES:
            for c in self.board.list(stage=stage):
                for ch in c.get("channels") or []:
                    if "skelbiu" in (ch.get("name") or "").lower() or "skelbiu.lt" in (ch.get("url") or ""):
                        if lid := listing_id(ch.get("url")):
                            sell[lid] = c
        return buy, sell

    def poll_due(self) -> bool:
        return datetime.now() - self.last_poll >= timedelta(minutes=POLL_MINUTES)

    async def poll(self, force: bool = False) -> int:
        """Read the chat list; open conversations with something new; classify and apply. Returns chats processed."""
        from .vinted import InboxReadError

        if not force and datetime.now() - self.last_poll < timedelta(minutes=POLL_MINUTES):
            return 0
        buy, sell = self._cards()
        if not buy and not sell:
            return 0
        self.last_poll = datetime.now()
        inbox_errors = {}
        try:
            try:
                inbox = await self.m.inbox()
            except SkelbiuError as e:
                if not await self.relogin(e):
                    raise
                inbox = await self.m.inbox()
        except InboxReadError as e:
            inbox, inbox_errors = e.chats, e.errors
        except SkelbiuError as e:
            self.board.health("chat", "alert", f"chat check failed: {e}")
            self._chat_status([c["id"] for c in (*buy.values(), *sell.values())], "unchecked")
            return 0
        for platform, error in inbox_errors.items():
            self.board.health("chat", "error", f"{platform} chat check failed: {error}")
        processed = 0
        failed_cards = {c["id"] for c in buy.values() if
                        (c.get("platform") or "skelbiu") in inbox_errors}
        if "skelbiu" in inbox_errors:  # resale conversations are matched through Skelbiu channels
            failed_cards.update(c["id"] for c in sell.values())
        for chat in inbox:
            lid = chat.get("listing_id")
            card = (buy if chat["side"] == "buy" else sell).get(lid) if lid else None
            if card is None:
                continue
            if chat["side"] == "buy" and (card.get("platform") or "skelbiu") != (chat.get("platform") or "skelbiu"):
                continue
            row = self.board.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat["chat_id"],)).fetchone()
            self.board.db.execute(
                "INSERT INTO chats (chat_id, card_id, side, listing_id, platform, title, last_time, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET card_id=excluded.card_id,"
                " title=excluded.title, last_time=excluded.last_time, updated_at=excluded.updated_at",
                (chat["chat_id"], card["id"], chat["side"], lid, chat.get("platform") or "skelbiu", chat.get("title"),
                 chat.get("last_time"), now()),
            )  # fmt: skip
            if row is not None and row["read_time"] == chat.get("last_time"):
                continue
            try:
                if not await self._read_and_apply(card, chat["chat_id"], chat["side"], chat.get("last_time")):
                    failed_cards.add(card["id"])
                    continue
            except SkelbiuError as e:
                failed_cards.add(card["id"])
                self.board.health("chat", "error", f"chat {chat['chat_id']} read failed: {e}")
                continue
            processed += 1
        self._chat_status([c["id"] for c in (*buy.values(), *sell.values()) if c["id"] not in failed_cards], "ok")
        self._chat_status(list(failed_cards), "unchecked")
        if not failed_cards and not inbox_errors:
            self.board.health("chat", "ok", f"{len(inbox)} chats, {processed} read")
        return processed

    def _chat_status(self, card_ids: list[int], status: str) -> None:
        # Routine bookkeeping: written directly so the card history only shows real changes.
        for cid in card_ids:
            self.board.db.execute("UPDATE cards SET chat_check_status=?, chat_checked_at=? WHERE id=?",
                                  (status, now(), cid))  # fmt: skip

    async def _read_and_apply(self, card: dict[str, Any], chat_id: int, side: str, last_time: Any) -> bool:
        """False when a seller reply could not be classified: it stays unread and is retried next poll."""
        msgs = (await self.m.read_chat(chat_id))["messages"]
        db = self.board.db
        for x in msgs:
            db.execute("INSERT OR IGNORE INTO chat_messages (chat_id, time_ms, mine, text) VALUES (?,?,?,?)",
                       (chat_id, int(x["time_ms"] or 0), int(bool(x["mine"])), x["text"][:4000]))  # fmt: skip
        processed = db.execute("SELECT processed_ms FROM chats WHERE chat_id=?", (chat_id,)).fetchone()[0]
        new = [x for x in msgs if not x["mine"] and (x["time_ms"] or 0) > processed]
        if new:
            try:
                if side == "buy":
                    await self._apply_buy(self.board.get(card["id"]), chat_id, msgs, new)
                else:
                    await self._apply_sell(self.board.get(card["id"]), chat_id, msgs, new)
            except (BudgetExceeded, CodexError) as e:
                self.board.health("decision", "error", f"reply classification paused: {e}")
                if not isinstance(e, (BudgetExceeded, *TRANSIENT)):  # invalid output won't fix itself on retry
                    self.board.update(card["id"], {"needs_review": True,
                                                   "review_reason": "could not classify the seller's reply"}, "code")
                return False  # leave read_time/processed_ms unchanged so it is retried
            db.execute("UPDATE chats SET processed_ms=? WHERE chat_id=?", (max(x["time_ms"] or 0 for x in new), chat_id))
        db.execute("UPDATE chats SET read_time=? WHERE chat_id=?", (last_time, chat_id))
        return True

    @staticmethod
    def _conversation(msgs: list[dict[str, Any]], new: list[dict[str, Any]], other: str) -> list[dict[str, Any]]:
        return [{"from": "me" if x["mine"] else other, "text": x["text"][:1000], "new": x in new} for x in msgs[-12:]]

    async def _ask(self, state: dict[str, Any], questions: list[str], key: Any) -> dict[str, Any]:
        qs = {q: CONVERSATION_QUESTIONS[q] for q in questions}
        return await self.decider.choose_many(state, qs, content_hash=content_hash(key))

    async def _apply_buy(self, card: dict[str, Any], chat_id: int, msgs: list[dict[str, Any]],
                         new: list[dict[str, Any]]) -> None:  # fmt: skip
        if card["stage"] not in CLASSIFY_BUY:
            return  # agreed: messages are stored for you to read; nothing to decide
        state = {"conversation": self._conversation(msgs, new, "seller"), "item": card.get("title"),
                 "asking_price": card.get("ask_price"), "our_last_offer": card.get("last_offer")}  # fmt: skip
        d = (await self._ask(state, ["seller_intent"], ("buy", chat_id, new[-1]["time_ms"], new[-1]["text"])))[
            "seller_intent"]
        text = "\n".join(x["text"] for x in new)
        foreign = foreign_currency(text)
        price = None if foreign else price_in(text, card.get("ask_price"))
        fields: dict[str, Any] = {
            "last_seller_reply": text[-500:], "last_seller_intent": d.choice, "intent_p": d.confidence,
            "seller_price": price if price is not None else card.get("seller_price"), "chat_id": chat_id,
            "chat_check_status": "ok", "chat_checked_at": now(), "needs_review": False, "review_reason": None,
        }  # fmt: skip
        self.board.event(card["id"], "code", "decision", {"seller_intent": d.model_dump()})
        draft = None
        try:
            if foreign:
                self.board.update(card["id"], {**fields, "needs_review": True,
                                               "review_reason": "seller named a price in a foreign currency"}, "code")
            elif d.choice == "accepted" and d.confidence >= ACCEPT_P:
                try:
                    agreed, total = agreement_in(text, card.get("last_offer"))
                except ValueError as e:
                    raise Forbidden([str(e)]) from e
                price = agreed
                fields["seller_price"] = agreed
                self.board.move(card["id"], "agreed", "code", {**fields, "agreed_price": agreed, "agreed_total": total})
            elif d.choice in ("counter", "question") and d.confidence >= INTENT_P:
                draft = buy_draft({**card, **fields}, price) if d.choice == "counter" else None
                if card["stage"] == "contacted":
                    self.board.move(card["id"], "negotiating", "code", fields)
                else:
                    self.board.update(card["id"], fields, "code")
            elif d.choice in ("refused", "unavailable") and d.confidence >= ACCEPT_P:
                self.board.move(card["id"], "lost", "code", fields)
            else:
                self.board.update(card["id"], {**fields, "needs_review": True,
                                               "review_reason": f"seller reply unclear ({d.choice}, P {d.confidence:.2f})"},
                                  "code")  # fmt: skip
        except Forbidden as e:
            self.board.update(card["id"], {**fields, "needs_review": True,
                                           "review_reason": f"seller said {d.choice}: " + "; ".join(e.reasons)},
                              "code")  # fmt: skip
            draft = buy_draft({**card, **fields}, price)
        self.board.db.execute("UPDATE chats SET intent=?, intent_p=?, price=?, draft=?, updated_at=? WHERE chat_id=?",
                              (d.choice, d.confidence, price, draft, now(), chat_id))  # fmt: skip
        after = self.board.get(card["id"])
        if after.get("auto_negotiate") and after["stage"] in CLASSIFY_BUY and d.choice in ("counter", "question") \
                and d.confidence >= INTENT_P and not foreign:
            await self._auto_reply(after, chat_id, msgs, new, d.choice, price)

    async def _auto_reply(self, card: dict[str, Any], chat_id: int, msgs: list[dict[str, Any]],
                          new: list[dict[str, Any]], intent: str, price: float | None) -> None:  # fmt: skip
        from . import negotiate, settings

        home = settings.get(self.board.db, "home_city") or ""
        text, why = await negotiate.auto_reply(self.runner, card, self._conversation(msgs, new, "seller"), msgs,
                                               intent, price, home)  # fmt: skip
        if text is None:
            if why:
                self.board.update(card["id"], {"needs_review": True, "review_reason": f"auto-negotiation paused: {why}"},
                                  "code")  # fmt: skip
            return
        try:
            queue_message(self.board, card["id"], text, None, "auto")
        except Forbidden as e:
            self.board.update(card["id"], {"needs_review": True,
                                           "review_reason": "auto-negotiation paused: " + "; ".join(e.reasons)},
                              "code")  # fmt: skip
            return
        self.board.db.execute("UPDATE chats SET draft=NULL WHERE chat_id=?", (chat_id,))

    async def _apply_sell(self, card: dict[str, Any], chat_id: int, msgs: list[dict[str, Any]],
                          new: list[dict[str, Any]]) -> None:  # fmt: skip
        state = {"conversation": self._conversation(msgs, new, "buyer"), "item": card.get("title"),
                 "list_price": card.get("list_price")}  # fmt: skip
        ds = await self._ask(state, ["buyer_intent", "scam_signals"],
                             ("sell", chat_id, new[-1]["time_ms"], new[-1]["text"]))  # fmt: skip
        intent, p = ds["buyer_intent"].choice, ds["buyer_intent"].confidence
        signal = ds["scam_signals"]
        text = "\n".join(x["text"] for x in new)
        foreign = foreign_currency(text)
        price = None if foreign else price_in(text, card.get("list_price"))
        floor = (card.get("quick_sale_price") if card["stage"] == "liquidate" else card.get("floor_price")) or 0
        scam = (intent == "scam" and p >= INTENT_P) or (signal.choice != "none" and signal.confidence >= INTENT_P) \
            or bool(_LINK.search(text))
        flag, draft, serious = None, None, False
        if scam:
            flag, intent = "scam", "scam"
            self.board.enqueue("scam_alert", {"card_id": card["id"], "title": card.get("title"),
                                              "signal": signal.choice, "text": text[:300]},
                               key=f"scam:{chat_id}", card_id=card["id"])  # fmt: skip
        elif foreign:
            self.board.update(card["id"], {"needs_review": True,
                                           "review_reason": "buyer named a price in a foreign currency"}, "code")
        elif price is not None and intent in ("offer", "lowball", "ready_to_buy", "question", "unclear"):
            # Numbers decide, not the model: below the floor is a lowball whatever the wording.
            intent = "lowball" if price < floor else "offer"
            serious = intent == "offer"
        elif intent == "ready_to_buy" and p >= INTENT_P:
            serious = True
        if serious:
            self.board.enqueue("buyer_offer", {"card_id": card["id"], "title": card.get("title"), "price": price,
                                               "intent": intent, "floor": floor},
                               key=f"offer:{chat_id}:{new[-1]['time_ms']}", card_id=card["id"])  # fmt: skip
            self.board.update(card["id"], {"last_inquiry_at": now()}, "code")
        if not scam and not foreign:
            draft = sell_draft(card, intent, price)
            if draft is None and intent == "question" and self.runner is not None:
                try:
                    from .writer import write_reply

                    draft = await write_reply(self.runner, card, self._conversation(msgs, new, "buyer"))
                except (CodexError, ValueError) as e:
                    log.info("no reply draft for card %s: %s", card["id"], e)
        self.board.event(card["id"], "code", "inquiry", {"chat_id": chat_id, "intent": intent, "p": p, "price": price,
                                                         "scam_signal": signal.choice, "flag": flag})  # fmt: skip
        self.board.db.execute(
            "UPDATE chats SET intent=?, intent_p=?, price=?, flag=COALESCE(?, flag), draft=?, updated_at=?"
            " WHERE chat_id=?", (intent, p, price, flag, draft, now(), chat_id))  # fmt: skip

    # listings you are negotiating for

    async def check_listings(self) -> int:
        """A listing that disappears or is marked sold while you negotiate → lost."""
        if self.client is None:
            return 0
        cutoff = (datetime.now() - timedelta(hours=LISTING_CHECK_HOURS)).isoformat(timespec="seconds")
        gone = 0
        for stage in ("approved", *CLASSIFY_BUY):
            for card in self.board.list(stage=stage):
                if card.get("listing_checked_at") and card["listing_checked_at"] > cutoff:
                    continue
                try:
                    if card.get("platform") == "vinted":
                        from .vinted import get_item

                        status = (await get_item(card["source_url"])).get("status")
                    else:
                        status = parse_detail((await self.client.get(card["source_url"])).html,
                                              card["source_url"]).get("status")  # fmt: skip
                except NotFoundError:
                    status = "removed"
                self.board.db.execute("UPDATE cards SET listing_checked_at=? WHERE id=?", (now(), card["id"]))
                if status != "active":
                    try:
                        self.board.move(card["id"], "lost", "code", {"listing_gone": True})
                        gone += 1
                        continue
                    except Forbidden:
                        pass
                return gone  # one listing per tick keeps the request rate low
        return gone


BANNER_HOURS = 1  # chat banners hide on their own after this long; the ✕ hides one sooner


def attention(board: Board) -> list[dict[str, Any]]:
    """Board banners: conversations waiting for your reply, suspected scams, messages that need a decision.

    Each banner has a key that changes when there is news (a new message, another outbox status), so a dismissed or
    expired banner comes back only when something happens."""
    cutoff = datetime.now() - timedelta(hours=BANNER_HOURS)
    dismissed = {r[0] for r in board.db.execute("SELECT key FROM dismissed_banners")}
    out = []
    for c in board.db.execute(
        "SELECT ch.*, c.title AS card_title, c.stage FROM chats ch JOIN cards c ON c.id = ch.card_id"
        " WHERE c.stage NOT IN ('lost','done','archived','discarded') ORDER BY ch.updated_at DESC LIMIT 50"
    ).fetchall():
        last = board.db.execute("SELECT mine, time_ms FROM chat_messages WHERE chat_id=? ORDER BY time_ms DESC LIMIT 1",
                                (c["chat_id"],)).fetchone()  # fmt: skip
        if last is None or datetime.fromtimestamp(last["time_ms"] / 1000) < cutoff:
            continue
        key = f"chat-{c['chat_id']}-{last['time_ms']}"
        if c["flag"] == "scam":
            out.append({"key": key, "card_id": c["card_id"], "level": "red",
                        "text": f"Possible scam message on {c['card_title']}"})  # fmt: skip
        elif not last["mine"] and c["intent"] not in ("spam", None):
            price = f" {c['price']:.0f} €" if c["price"] is not None else ""
            out.append({"key": key, "card_id": c["card_id"], "level": "", "text": f"Reply waiting on {c['card_title']}: "
                        f"{c['side']} side, {c['intent']}{price}"})  # fmt: skip
    for r in board.db.execute(
        f"SELECT o.*, c.title FROM outbox o JOIN cards c ON c.id = o.card_id WHERE o.kind IN"
        f" ({','.join('?' * len(CHAT_KINDS))}) AND c.stage NOT IN ('lost','done','archived','discarded')"
        f" AND (o.status='failed' OR o.status IN ('uncertain','sending') AND o.attempts > ?) AND o.created_at >= ?",
        (*CHAT_KINDS, VERIFY_CHECKS, cutoff.isoformat(timespec="seconds"))).fetchall():  # fmt: skip
        what = "not sent" if r["status"] == "failed" else "delivery unknown"
        out.append({"key": f"outbox-{r['id']}-{r['status']}", "card_id": r["card_id"], "level": "red",
                    "text": f"Message {what} on {r['title']}: check the chat"})  # fmt: skip
    return [x for x in out if x["key"] not in dismissed]


def dismiss_banner(board: Board, key: str) -> None:
    """Hide one banner; keys older than a day can't match a live banner any more and are dropped."""
    board.db.execute("DELETE FROM dismissed_banners WHERE dismissed_at < ?",
                     ((datetime.now() - timedelta(days=1)).isoformat(timespec="seconds"),))  # fmt: skip
    board.db.execute("INSERT OR REPLACE INTO dismissed_banners (key, dismissed_at) VALUES (?, ?)", (key, now()))
