"""Stages and the transition table. A move that is not listed here is forbidden.

Each transition names the actors allowed to perform it and a guard: a function returning the list of reasons the
move is not allowed (empty list = allowed). Guards only read the card and the section config, so they are pure and
easy to test. Side effects live in `board.py`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from .sections import Section

Actor = Literal["code", "human", "agent"]

# (stage, lane, entered by, label)
STAGES: list[tuple[str, str, str, str]] = [
    ("found", "acquire", "code", "Found"),
    ("candidate", "acquire", "code", "Candidate"),
    ("discarded", "acquire", "code", "Discarded"),
    ("approved", "acquire", "human", "Approved"),
    ("contacted", "acquire", "code", "Contacted"),
    ("negotiating", "acquire", "code", "Negotiating"),
    ("agreed", "acquire", "code", "Agreed"),
    ("lost", "acquire", "code", "Lost"),
    ("bought", "acquire", "human", "Bought"),
    ("inspected", "prepare", "human", "Inspected"),
    ("prepared", "prepare", "human", "Prepared"),
    ("drafted", "prepare", "code", "Drafted"),
    ("listed", "sell", "human", "Listed"),
    ("liquidate", "sell", "code", "Liquidate"),
    ("reserved", "sell", "human", "Reserved"),
    ("handed_over", "sell", "human", "Handed over"),
    ("done", "sell", "code", "Done"),
    ("archived", "any", "human", "Archived"),
]
STAGE_NAMES = [s[0] for s in STAGES]
LANE = {s[0]: s[1] for s in STAGES}
LABEL = {s[0]: s[3] for s in STAGES}
# Columns hidden from the main board (collapsed lists instead).
COLLAPSED = {"discarded", "lost", "archived", "done"}
TERMINAL = {"discarded", "lost", "done", "archived"}

Guard = Callable[[dict[str, Any], Section, Actor], list[str]]


@dataclass(frozen=True)
class Transition:
    src: frozenset[str]
    dst: str
    actors: frozenset[str]
    guard: Guard
    note: str = ""


class Forbidden(Exception):
    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("; ".join(reasons))


# --- guard helpers ---------------------------------------------------------------------------------------------


def _missing(card: dict[str, Any], *fields: str) -> list[str]:
    return [f"{f} is not set" for f in fields if card.get(f) in (None, "")]


def _unticked(card: dict[str, Any], checks: tuple[str, ...]) -> list[str]:
    ticked = card.get("inspection") or {}
    return [f"'{c}' is not ticked" for c in checks if ticked.get(c) is not True]


def days_held(card: dict[str, Any], today: datetime | None = None) -> int | None:
    if not card.get("bought_at"):
        return None
    return ((today or datetime.now()) - datetime.fromisoformat(card["bought_at"])).days


def meets_profit(card: dict[str, Any], section: Section) -> list[str]:
    profit, ask = card.get("profit_est"), card.get("ask_price")
    if profit is None or ask is None:
        return ["no profit estimate"]
    need = section.min_profit(ask + (card.get("costs_est") or 0))
    return [] if profit >= need else [f"profit {profit:.0f} € below threshold {need:.0f} €"]


# Scam signals block a candidate in every section.
SCAM_FLAGS = frozenset({"too_good_to_be_true", "off_platform_payment"})


def hard_flags(card: dict[str, Any], section: Section) -> list[str]:
    return sorted(set(card.get("flags") or []) & (section.hard_flags | SCAM_FLAGS))


# --- guards ----------------------------------------------------------------------------------------------------


def g_candidate(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    reasons = []
    if not card.get("facts"):
        reasons.append("no valid extraction")
    if actor == "code":
        if (card.get("facts_confidence") or 0) < s.min_identity_p:
            reasons.append(f"identity confidence below {s.min_identity_p}")
        if (card.get("comps_n") or 0) < s.min_comps:
            reasons.append(f"fewer than {s.min_comps} comparables")
        if card.get("needs_review"):
            reasons.append("card needs review")
    if flags := hard_flags(card, s):
        reasons.append("hard flags: " + ", ".join(flags))
    if actor == "code":
        reasons += meets_profit(card, s)
    elif card.get("target_price") is None:
        reasons.append("no valuation")
    return reasons


def g_discard(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return [] if card.get("discard_reason") else ["discard_reason is not set"]


def g_approve(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    reasons = _missing(card, "offer_cap", "total_cap")
    if reasons:
        return reasons
    if card.get("target_price") is None:
        return ["no valuation"]
    max_cap = card["target_price"] - (card.get("costs_est") or 0) - s.min_profit(card["offer_cap"])
    if card["offer_cap"] > max_cap:
        reasons.append(f"offer cap {card['offer_cap']:.0f} € above max {max_cap:.0f} € for the minimum profit")
    if card["total_cap"] < card["offer_cap"]:
        reasons.append("total cap is below offer cap")
    return reasons


def g_contacted(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    # Either you sent it yourself and mark it, or the worker delivered the text you approved (verified in chat).
    if actor == "human" or card.get("_outbox_delivered"):
        return []
    return ["first message not confirmed as delivered"]


def g_negotiating(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    if actor == "human":
        return []
    if card.get("last_seller_intent") in ("counter", "question") and (card.get("intent_p") or 0) >= 0.80:
        return []
    return ["no confident counter/question reply"]


def g_agreed(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    reasons = []
    # You can record an agreement yourself (e.g. a phone call); the caps still apply.
    if actor == "code" and (card.get("last_seller_intent") != "accepted" or (card.get("intent_p") or 0) < 0.90):
        reasons.append("no confident acceptance (needs intent=accepted, P ≥ 0.90)")
    reasons += _missing(card, "agreed_price", "offer_cap", "total_cap")
    if reasons:
        return reasons
    if card["agreed_price"] > card["offer_cap"]:
        reasons.append("agreed price above offer cap")
    total = card.get("agreed_total")
    if total is None:
        total = card["agreed_price"]
    if total < card["agreed_price"]:
        reasons.append("agreed total below item price")
    if total > card["total_cap"]:
        reasons.append("agreed total above total cap")
    return reasons


def g_lost(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    if actor == "human" or card.get("listing_gone"):
        return []
    if card.get("last_seller_intent") in ("refused", "unavailable") and (card.get("intent_p") or 0) >= 0.90:
        return []
    return ["no confident refusal and the listing is still up"]


def g_bought(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return _missing(card, "real_cost") + _unticked(card, s.buy_checks)


def g_inspected(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return _unticked(card, s.inspection_checklist)


def g_prepared(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    reasons = _unticked(card, s.prepare_checks)
    photos = (card.get("inspection") or {}).get("photos_taken") or 0
    if photos < s.min_photos:
        reasons.append(f"{photos} photos taken, need {s.min_photos}")
    return reasons


def g_drafted(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    draft = card.get("draft") or {}
    reasons = [f"draft {k} missing" for k in ("title", "description") if not draft.get(k)]
    reasons += _missing(card, "list_price", "floor_price")
    if not reasons and card["list_price"] < card["floor_price"]:
        reasons.append("list price below floor")
    return reasons


def g_listed(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    if actor == "code" and not card.get("_resale_published"):
        return ["no approved resale publication confirmed live"]
    live = [c for c in card.get("channels") or [] if c.get("url")]
    return [] if live else ["no channel URL recorded"]


def g_reserved(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    reasons = _missing(card, "buyer", "sold_price")
    if reasons:
        return reasons
    floor = card.get("quick_sale_price") if card.get("stage") == "liquidate" else card.get("floor_price")
    if floor is not None and card["sold_price"] < floor and not card.get("price_override"):
        reasons.append(f"price {card['sold_price']:.0f} € below floor {floor:.0f} € (tick override to allow)")
    return reasons


def g_unreserve(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return []


def g_handed_over(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return [] if card.get("payment_confirmed") else ["payment not confirmed as received in the bank"]


def g_done(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    if card.get("_open_delist_tasks"):
        return [f"{card['_open_delist_tasks']} delist task(s) not confirmed"]
    return []


def g_liquidate(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    if actor == "human":
        return []  # you can decide to sell at the quick-sale price any time
    held = days_held(card)
    if held is None or held <= s.max_days_held:
        return [f"held {held} days, max is {s.max_days_held}"]
    return []


def g_always(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return []


def g_reopen(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return [] if card.get("target_price") is not None else ["no valuation"]


def g_reevaluate(card: dict[str, Any], s: Section, actor: Actor) -> list[str]:
    return []


def _t(src: str | set[str], dst: str, actors: set[str], guard: Guard, note: str = "") -> Transition:
    return Transition(frozenset({src} if isinstance(src, str) else src), dst, frozenset(actors), guard, note)


TRANSITIONS: list[Transition] = [
    _t("found", "candidate", {"code", "human"}, g_candidate, "evaluated, profit above threshold"),
    _t({"found", "candidate"}, "discarded", {"code", "human"}, g_discard, "below threshold or hard flag"),
    _t("discarded", "found", {"human"}, g_reevaluate, "re-evaluate"),
    _t("candidate", "approved", {"human"}, g_approve, "offer cap set"),
    _t("approved", "contacted", {"human", "code"}, g_contacted, "first message sent"),
    # Code moves these from classified replies; you can also record an outcome yourself (e.g. after a call).
    _t({"contacted", "negotiating", "approved"}, "negotiating", {"code", "human"}, g_negotiating,
       "counter or question"),
    _t({"contacted", "negotiating", "approved"}, "agreed", {"code", "human"}, g_agreed, "seller accepted within cap"),
    # Undo and reopen, by hand only.
    _t({"approved", "lost"}, "candidate", {"human"}, g_reopen, "back to candidate"),
    _t({"contacted", "negotiating", "approved"}, "lost", {"code", "human"}, g_lost, "refused, unavailable or gone"),
    _t("agreed", "bought", {"human"}, g_bought, "paid; real cost entered"),
    _t("bought", "inspected", {"human"}, g_inspected, "checklist done"),
    _t("inspected", "prepared", {"human"}, g_prepared, "cleaned, reset, photographed"),
    _t("prepared", "drafted", {"code", "human"}, g_drafted, "listing text and price generated"),
    _t("drafted", "listed", {"human", "code"}, g_listed, "published"),
    _t({"bought", "inspected", "prepared"}, "listed", {"code"}, g_listed, "approved resale published"),
    _t({"listed", "liquidate"}, "reserved", {"human"}, g_reserved, "buyer accepted"),
    _t("reserved", "listed", {"human"}, g_unreserve, "buyer fell through"),
    _t("reserved", "handed_over", {"human"}, g_handed_over, "payment confirmed, goods handed over"),
    _t("handed_over", "done", {"code", "human"}, g_done, "all delist tasks confirmed"),
    _t("listed", "liquidate", {"code", "human"}, g_liquidate, "past max days held"),
    _t(set(STAGE_NAMES) - {"archived", "done"}, "archived", {"human"}, g_always, "dropped manually"),
]


def find_transition(src: str, dst: str) -> Transition | None:
    return next((t for t in TRANSITIONS if src in t.src and t.dst == dst), None)


def check(card: dict[str, Any], dst: str, actor: Actor, section: Section) -> Transition:
    """Return the transition if allowed, else raise Forbidden with every reason."""
    src = card["stage"]
    if dst not in STAGE_NAMES:
        raise Forbidden([f"unknown stage {dst!r}"])
    t = find_transition(src, dst)
    if t is None:
        raise Forbidden([f"{src} → {dst} is not an allowed transition"])
    if actor == "agent":
        raise Forbidden(["the agent can only create proposals, not move cards"])
    if actor not in t.actors:
        who = " or ".join(sorted(t.actors))
        raise Forbidden([f"{src} → {dst} can only be done by {who}"])
    reasons = t.guard(card, section, actor)
    if reasons:
        raise Forbidden(reasons)
    return t


def human_targets(src: str) -> list[str]:
    """Stages a human may try to drag a card to from `src`."""
    return [t.dst for t in TRANSITIONS if src in t.src and "human" in t.actors]
