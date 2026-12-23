"""Approving a candidate: shared by the board's Approve button and the Discord deal buttons."""

from __future__ import annotations

import json
import math
import os
from typing import Any

from . import negotiate, settings
from .board import Board
from .chat import check_outgoing
from .chat import queue_message as queue_chat_message
from .sections import get_section
from .stages import Forbidden, g_approve


def defaults(board: Board, card: dict[str, Any]) -> dict[str, Any]:
    """Caps that keep the section's minimum profit, the template first message, and the auto setting."""
    out: dict[str, Any] = {}
    if card.get("offer_cap") is None and card.get("target_price") is not None:
        out["offer_cap"], out["total_cap"] = negotiate.default_caps(card, get_section(card["section"]),
                                                                    card.get("platform") or "skelbiu")  # fmt: skip
    if not card.get("first_message"):
        msg = negotiate.first_message({**card, **out}, settings.get(board.db, "home_city") or "")
        if msg:
            out["first_message"] = msg
    if card.get("auto_negotiate") is None:
        out["auto_negotiate"] = settings.get(board.db, "auto_negotiate_default") == "on"
    return out


def check_caps(card: dict[str, Any], fields: dict[str, Any]) -> None:
    """Apply the approval guard to cap edits as well as the initial approval."""
    merged = {**card, **fields}
    for key in ("offer_cap", "total_cap"):
        value = merged.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise Forbidden([f"{key} must be a positive finite number"])
    if reasons := g_approve(merged, get_section(card["section"]), "human"):
        raise Forbidden(reasons)


def queue_message(board: Board, card_id: int, text: str, chat_id: int | None, actor: str) -> int:
    """Refuse a different first message until the existing delivery is resolved."""
    with board.tx():
        card = board.get(card_id)
        if card["stage"] == "approved":
            pending = board.db.execute(
                "SELECT payload FROM outbox WHERE card_id=? AND kind='seller_first_message'"
                " AND status IN ('pending','sending','uncertain')", (card_id,)).fetchall()
            if any(json.loads(row["payload"]).get("text") != text.strip() for row in pending):
                raise Forbidden(["a first message is already waiting to be sent; resolve it before sending another"])
        return queue_chat_message(board, card_id, text, chat_id, actor)


def approve(board: Board, card_id: int, fields: dict[str, Any], send: bool, by: str) -> str | None:
    """Save caps and approve the exact message together. Return a note when messaging is off."""
    text = str(fields.get("first_message") or "")
    queueing = send and os.environ.get("FLIPBOARD_MESSAGING") == "1"
    with board.tx():
        card = board.get(card_id)
        if card["stage"] not in ("candidate", "approved"):
            raise Forbidden([f"cannot approve a card from stage {card['stage']}"])
        check_caps(card, fields)
        if queueing and (reasons := check_outgoing({**card, **fields}, "buy", text.strip())):
            raise Forbidden(reasons)
        if card["stage"] == "candidate":
            board.move(card_id, "approved", "human", fields, data={"by": by})
        else:
            board.update(card_id, fields, "human", reason=f"edited by {by}")
        if queueing:
            queue_message(board, card_id, text, None, "human")
    if send and text and not queueing:
        return "approved; messaging is off, send the message yourself"
    return None
