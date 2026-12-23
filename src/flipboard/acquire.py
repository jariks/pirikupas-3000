"""Acquire lane: search jobs create `found` cards; evaluation moves them to candidate, discarded or review.

Evaluation order keeps model calls rare. Cheap code checks (price, wanted ads, model list, comparables, profit with
the best possible condition) run first and discard most listings. Only listings that could still be profitable get
their detail page fetched and the decider's questions asked.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

from skelbiu_mcp.bargain import classify
from skelbiu_mcp.client import BASE_URL, NotFoundError, SkelbiuClient, build_search_url, normalize_category
from skelbiu_mcp.parser import parse_detail, parse_search
from skelbiu_mcp.store import Store

from . import approval, settings, vinted
from .board import Board, content_hash
from .codex import TRANSIENT, CodexError
from .db import dumps, now
from .decide import BudgetExceeded, CachedDecider, Decision
from .extract import extract_identity
from .sections import Section, get_section
from .stages import Forbidden
from .valuation import is_accessory, match_comparables, value

log = logging.getLogger(__name__)

SALE_P = 0.80  # minimum probability to act on a categorical answer
FLAG_P = 0.80  # a hard flag needs this probability to discard; "no" below this sends to review
COMPS_REFRESH = timedelta(hours=24)
EVAL_ATTEMPTS = 5  # transient model failures per card before it goes to review
EVAL_BACKOFF = 300  # seconds, doubled per attempt


def queue_search(
    board: Board, section: str, params: dict[str, Any], save_every_minutes: int | None = None,
    tab_id: int | None = None,
) -> int:
    """Queue a search job for the worker; optionally save it to repeat every N minutes. Cards land in `tab_id`."""
    get_section(section)
    saved_id = None
    if save_every_minutes:
        cur = board.db.execute(
            "INSERT INTO saved_searches (section, tab_id, params, every_minutes, last_queued_at, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (section, tab_id, dumps(params), save_every_minutes, now(), now()),
        )
        saved_id = cur.lastrowid
    cur = board.db.execute(
        "INSERT INTO search_jobs (section, tab_id, params, saved_search_id, created_at) VALUES (?,?,?,?,?)",
        (section, tab_id, dumps(params), saved_id, now()),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


class Acquirer:
    def __init__(self, board: Board, client: SkelbiuClient, decider: CachedDecider, store: Store):
        self.board = board
        self.client = client
        self.decider = decider
        self.store = store

    # --- search jobs ---------------------------------------------------------------------------------------------

    async def _fetch_search(self, params: dict[str, Any], pages: int) -> list[dict[str, Any]]:
        listings, seen = [], set()
        for page in range(1, pages + 1):
            url = build_search_url(
                params.get("keywords"), params.get("category"), params.get("price_min"), params.get("price_max"),
                "newest", page,
            )  # fmt: skip
            try:
                res = parse_search((await self.client.get(url)).html)
            except NotFoundError:
                break
            for item in res["listings"]:
                if item["id"] not in seen:
                    seen.add(item["id"])
                    listings.append(item)
            if not res["has_next"]:
                break
        return listings

    def _category_url(self, category: str | None) -> str | None:
        cat = normalize_category(category)
        return f"{BASE_URL}/skelbimai/{cat}/" if cat else None

    async def run_job(self, job_id: int) -> dict[str, Any]:
        job = self.board.db.execute("SELECT * FROM search_jobs WHERE id=?", (job_id,)).fetchone()
        self.board.db.execute("UPDATE search_jobs SET status='running', started_at=? WHERE id=?", (now(), job_id))
        try:
            return await self._run_job(job, json.loads(job["params"]))
        except Exception as e:
            self.store.db.rollback()  # a partial observation write may still hold SQLite's write lock
            self.board.db.rollback()
            self.board.db.execute(
                "UPDATE search_jobs SET status='failed', finished_at=?, error=? WHERE id=?",
                (now(), f"{type(e).__name__}: {e}"[:500], job_id),
            )
            self.board.health("scan", "error", f"search job {job_id} failed: {e}")
            raise

    async def _run_job(self, job: Any, params: dict[str, Any]) -> dict[str, Any]:
        job_id = job["id"]
        if params.get("platform") == "vinted":
            listings = await vinted.search(params, limit=30 * int(params.get("pages") or 2))
        else:
            listings = await self._fetch_search(params, int(params.get("pages") or 3))
        if not listings and params.get("keywords") and not params.get("price_max"):
            # A broad search that returns nothing usually means the page layout changed, not an empty market.
            self.board.health("parse", "error", f"search job {job_id} returned 0 listings for {params}")
        created = 0
        for item in listings:
            if item.get("platform") != "vinted":  # comparables stay the local resale market (Skelbiu)
                obs = self.store.upsert_listing(item, category_url=self._category_url(params.get("category")))
                if params.get("only_new") and not obs["is_new"]:
                    continue
            if classify(item.get("title") or "")["is_wanted_ad"]:
                continue
            _, is_new_card = self.board.create_card(job["section"], item, tab_id=job["tab_id"])
            created += is_new_card
        self.board.db.execute(
            "UPDATE search_jobs SET status='done', finished_at=?, found=?, new=? WHERE id=?",
            (now(), len(listings), created, job_id),
        )
        self.board.health("scan", "ok", f"job {job_id}: {len(listings)} listings, {created} new cards")
        return {"found": len(listings), "new_cards": created}

    # --- comparables ---------------------------------------------------------------------------------------------

    def _candidate_listings(self, model_name: str) -> list[dict[str, Any]]:
        word = model_name.split()[0].lower()
        rows = self.store.db.execute(
            "SELECT id, title, price, snippet, url FROM listings WHERE lower(title) LIKE ?"
            " AND last_seen >= datetime('now','localtime','-60 days')",
            (f"%{word}%",),
        ).fetchall()
        return [dict(r) for r in rows]

    def comparables(self, section: Section, facts: dict[str, Any], exclude_id: int | None) -> list[dict[str, Any]]:
        return match_comparables(section, facts, self._candidate_listings(facts["model"]), exclude_id)

    async def refresh_comparables(self, section: Section, facts: dict[str, Any]) -> bool:
        """Search the model once a day without a price filter so comparables are not limited to one search."""
        key = json.dumps([section.name, *(facts.get(k) for k in section.comparable_keys)])
        row = self.board.db.execute("SELECT searched_at FROM comps_searches WHERE key=?", (key,)).fetchone()
        if row and datetime.fromisoformat(row["searched_at"]) > datetime.now() - COMPS_REFRESH:
            return False
        storage = facts.get("storage_gb") if "storage_gb" in section.comparable_keys else None
        model = re.sub(r"\s+Gen \d+$", "", facts["model"])  # sellers write "Gen2", "G2", "2nd gen" or nothing
        keywords = model + (f" {storage}gb" if storage else "")
        listings = await self._fetch_search({"keywords": keywords}, pages=3)
        for item in listings:
            self.store.upsert_listing(item)
        self.board.db.execute(
            "INSERT OR REPLACE INTO comps_searches (key, searched_at) VALUES (?,?)", (key, now())
        )
        return True

    # --- evaluation ----------------------------------------------------------------------------------------------

    def _discard(self, card_id: int, reason: str, fields: dict[str, Any] | None = None) -> str:
        self.board.move(card_id, "discarded", "code", {**(fields or {}), "discard_reason": reason, "eval_status": "done"})
        return f"discarded: {reason}"

    def _review(self, card_id: int, reason: str, fields: dict[str, Any] | None = None) -> str:
        self.board.update(
            card_id, {**(fields or {}), "needs_review": True, "review_reason": reason, "eval_status": "review"}, "code",
            reason=reason,
        )  # fmt: skip
        return f"needs review: {reason}"

    def _retry_later(self, card_id: int, err: Exception, fields: dict[str, Any]) -> str:
        """A rate limit, timeout or unavailable model says nothing about the card: leave it pending for a retry."""
        self.board.health("decision", "error", f"card {card_id}: {err}")
        attempts = self.board.get(card_id)["eval_attempts"] + 1
        if attempts >= EVAL_ATTEMPTS:
            return self._review(card_id, f"decision unavailable after {attempts} attempts: {str(err)[:150]}",
                                {**fields, "eval_attempts": attempts, "eval_retry_at": None})
        wait = max(EVAL_BACKOFF * 2 ** (attempts - 1), getattr(err, "until", 0.0) - time.time())
        retry_at = (datetime.now() + timedelta(seconds=wait)).isoformat(timespec="seconds")
        self.board.db.execute(
            "UPDATE cards SET eval_attempts=?, eval_retry_at=? WHERE id=?", (attempts, retry_at, card_id)
        )
        return f"retry later: {type(err).__name__}"

    async def evaluate(self, card_id: int) -> str:
        """Evaluate one `found` card. Returns a short outcome string; all details are on the card and its events."""
        card = self.board.get(card_id)
        if card["stage"] != "found":
            return f"skipped: stage is {card['stage']}"
        section = get_section(card["section"])
        ask = card.get("ask_price")
        listing = self.store.get_listing(card["source_listing_id"]) or {}

        # 1. Cheap code checks on the search card.
        if ask is None or ask <= 1:
            return self._discard(card_id, "no usable price")
        title_cls = classify(card.get("title") or "")
        if title_cls["is_wanted_ad"] or title_cls["is_service_ad"]:
            return self._discard(card_id, "wanted or service ad")
        if is_accessory(section, card.get("title")):
            return self._discard(card_id, "accessory or part, not the device")
        facts = extract_identity(section, card.get("title"), listing.get("snippet"))
        if not facts["model_candidates"]:
            return self._discard(card_id, f"not a {section.title} model on the list")
        if facts["multi_variant"]:
            return self._discard(card_id, "several variants in one ad; price is ambiguous", {"facts": facts})
        model_for_comps = facts["model"] or facts["model_candidates"][0]
        comp_facts = {**facts, "model": model_for_comps}

        # 2. Comparables and an optimistic profit check (best condition factor): a discard here is decisive.
        comps = self.comparables(section, comp_facts, card["source_listing_id"])
        if len(comps) < section.min_comps:
            try:
                if await self.refresh_comparables(section, comp_facts):
                    comps = self.comparables(section, comp_facts, card["source_listing_id"])
            except Exception as e:  # network trouble is not a reason to discard
                self.board.health("scan", "error", f"comparables search failed: {e}")
        if len(comps) < section.min_comps:
            return self._review(card_id, f"only {len(comps)} comparables", {"facts": facts, "comps_n": len(comps)})
        best = max(section.condition_factors.values(), default=1.0)
        prices = [c["price"] for c in comps]
        extra = vinted.buyer_costs(ask) if card.get("platform") == "vinted" else 0.0
        optimistic = value(section, comp_facts, ask, [p * best for p in prices], extra_costs=extra)
        need = section.min_profit(ask + optimistic["costs_est"])
        if optimistic["profit_est"] < need:
            v = value(section, comp_facts, ask, prices, extra_costs=extra)
            return self._discard(
                card_id,
                f"profit {v.get('profit_est', 0):.0f} € < {need:.0f} € (target {v.get('target_price', 0):.0f} € "
                f"from {v['comps_n']} comps)",
                {"facts": facts, **_valuation_fields(v, comps)},
            )

        # 3. Promising: fetch the full listing.
        try:
            if card.get("platform") == "vinted":
                detail = await vinted.get_item(card["source_url"])
            else:
                detail = parse_detail((await self.client.get(card["source_url"])).html, card["source_url"])
        except NotFoundError:
            return self._discard(card_id, "listing removed")
        except vinted.VintedError as e:
            return self._review(card_id, f"could not open the Vinted item: {e}")
        if detail.get("status") != "active":
            return self._discard(card_id, f"listing {detail.get('status')}")
        if detail.get("price") is not None:
            ask = detail["price"]
        description = detail.get("description") or ""
        facts = extract_identity(section, detail.get("title") or card.get("title"), description)
        chash = content_hash(detail.get("title"), ask, description, detail.get("params"))
        fields: dict[str, Any] = {
            "title": detail.get("title") or card["title"],
            "location": detail.get("location") or card.get("location"),
            "seller": seller_profile(detail),
            "description": description[:5000],
            "photos": detail.get("photos")[:12] if detail.get("photos") else card.get("photos"),
            "source_details": {k: detail.get(k) for k in ('category_path', 'category_url', 'params', 'attributes')
                               if detail.get(k)},
            "ask_price": ask,
            "content_hash": chash,
        }

        # 4. Ask the decider.
        questions = {q: list(opts) for q, opts in section.questions.items()}
        questions["model"] = [m.name for m in section.models] + ["other"]
        if card.get("platform") == "vinted":
            questions["off_platform_payment"] = ["no", "yes"]
        state = {
            "title": fields["title"], "price_eur": ask, "description": description[:3000],
            "params": detail.get("params"), "location": detail.get("location"),
        }  # fmt: skip
        try:
            decisions = await self.decider.choose_many(state, questions, content_hash=chash)
        except BudgetExceeded as e:
            self.board.health("decision", "alert", str(e))
            return "paused: budget"
        except TRANSIENT as e:
            return self._retry_later(card_id, e, {**fields, "facts": facts})
        except (CodexError, ValueError) as e:
            self.board.health("decision", "error", f"card {card_id}: {e}")
            return self._review(card_id, "decision failed (invalid model output)", {**fields, "facts": facts})
        self.board.event(card_id, "code", "decision", {q: d.model_dump() for q, d in decisions.items()})
        return self._apply_decisions(card_id, section, facts, fields, decisions, comps)

    def _apply_decisions(
        self, card_id: int, section: Section, facts: dict[str, Any], fields: dict[str, Any],
        d: dict[str, Decision], comps: list[dict[str, Any]],
    ) -> str:  # fmt: skip
        def sure(q: str, choice: str, p: float = SALE_P) -> bool:
            return q in d and d[q].choice == choice and d[q].confidence >= p

        def maybe(q: str, choice: str) -> bool:
            """The answer is `choice`, or the opposite answer is not confident enough."""
            return q in d and (d[q].choice == choice or d[q].confidence < FLAG_P)

        # Identity: regex and decider must agree.
        dm = d["model"]
        if dm.choice == "other" and dm.confidence >= SALE_P:
            return self._discard(card_id, "not a supported model (accessory, part or other)", {**fields, "facts": facts})
        if facts["model"] and dm.choice != facts["model"]:
            return self._review(card_id, f"model mismatch: title says {facts['model']}, model says {dm.choice}",
                                {**fields, "facts": facts})  # fmt: skip
        if not facts["model"]:
            facts["model"] = dm.choice if dm.choice in facts["model_candidates"] else None
            if not facts["model"]:
                return self._review(card_id, f"model unclear ({', '.join(facts['model_candidates'])})",
                                    {**fields, "facts": facts})  # fmt: skip
        identity_p = dm.confidence

        if "is_sale" in d and d["is_sale"].choice != "sale":
            if d["is_sale"].confidence >= SALE_P:
                return self._discard(card_id, f"not a sale ({d['is_sale'].choice})", {**fields, "facts": facts})
            return self._review(card_id, "unclear whether this is a sale", {**fields, "facts": facts})

        condition = d["condition"].choice if "condition" in d else None
        facts["condition"] = condition
        flags: list[str] = []
        review: list[str] = []
        flag_rules = [
            ("lock_status", "locked", "locked"),
            ("condition", "for_parts", "for_parts"),
            ("is_replica", "yes", "replica"),
            ("stolen_risk", "high", "stolen_risk"),
            ("fake_risk", "high", "fake_risk"),
            ("prepayment_only", "yes", "prepayment"),
            ("multiple_items", "yes", "multiple_items"),
            ("off_platform_payment", "yes", "off_platform_payment"),
        ]
        for q, bad, flag in flag_rules:
            if q not in d:
                continue
            if sure(q, bad, FLAG_P):
                flags.append(flag)
            elif maybe(q, bad):
                review.append(f"{q} uncertain ({d[q].choice}, P={d[q].confidence:.2f})")
        if "condition" in d and d["condition"].confidence < SALE_P:
            review.append(f"condition uncertain ({condition}, P={d['condition'].confidence:.2f})")
        text = f"{fields['title']} {fields.get('description') or ''}"
        for f in classify(text)["red_flags"]:
            flags.append(f"text:{f}")  # soft hints from regex, shown on the card

        platform = card_platform(self.board, card_id)
        scam: list[str] = []
        if platform == "vinted":
            phrase = vinted.off_platform_payment(text)
            if phrase and "off_platform_payment" not in flags:
                flags.append("off_platform_payment")
            if "off_platform_payment" in flags:
                scam.append(f"asks to pay outside Vinted ({phrase!r})" if phrase else "asks to pay outside Vinted")

        extra = vinted.buyer_costs(fields["ask_price"]) if platform == "vinted" else 0.0
        v = value(section, facts, fields["ask_price"], [c["price"] for c in comps], condition, extra_costs=extra)
        margin = too_good_margin(self.board, v.get("profit_est"), fields["ask_price"] + extra)
        if margin is not None:
            scam.append(f"profit margin {margin:.0f} % is too good to be true")
            flags.append("too_good_to_be_true")
        update = {**fields, "facts": facts, "facts_confidence": identity_p, "flags": flags, **_valuation_fields(v, comps)}

        if scam:
            return self._discard(card_id, "possible scam: " + "; ".join(scam), update)
        hard = sorted(set(flags) & section.hard_flags)
        if hard:
            return self._discard(card_id, "hard flag: " + ", ".join(hard), update)
        if "multiple_items" in flags:
            review.append("several items in one ad")
        need = section.min_profit(fields["ask_price"] + v["costs_est"])
        if v["profit_est"] < need:
            return self._discard(card_id, f"profit {v['profit_est']:.0f} € < {need:.0f} € after checks", update)
        if review:
            return self._review(card_id, "; ".join(review), update)
        try:
            self.board.move(card_id, "candidate", "code", {**update, "eval_status": "done", "needs_review": False})
        except Forbidden as e:
            return self._review(card_id, "; ".join(e.reasons), update)
        self._alert_hot_deal(card_id, fields, v, fields["ask_price"] + extra)
        return f"candidate: profit {v['profit_est']:.0f} €"

    def _alert_hot_deal(self, card_id: int, fields: dict[str, Any], v: dict[str, Any], buy_price: float) -> None:
        """Ping Discord once when the expected resale price is at least `deal_alert_markup` % above what it costs."""
        markup = float(settings.get(self.board.db, "deal_alert_markup") or 0)
        target = v.get("target_price")
        if markup <= 0 or not target or buy_price <= 0 or target < buy_price * (1 + markup / 100):
            return
        card = self.board.get(card_id)
        approve = approval.defaults(self.board, card)  # what the Discord Approve button approves, shown verbatim
        self.board.enqueue("hot_deal", {
            "card_id": card_id, "title": fields.get("title"), "ask_price": fields.get("ask_price"),
            "buy_price": round(buy_price, 2), "target_price": target, "profit_est": v.get("profit_est"),
            "markup_pct": round((target / buy_price - 1) * 100), "comps_n": v.get("comps_n"),
            "platform": card_platform(self.board, card_id), "url": card.get("source_url"),
            "approve": {k: approve.get(k, card.get(k)) for k in ("offer_cap", "total_cap", "first_message",
                                                                  "auto_negotiate")},
        }, key=f"hot_deal:{card_id}", card_id=card_id)  # fmt: skip


def too_good_margin(board: Board, profit: float | None, buy_price: float) -> float | None:
    """The profit margin (% of what buying costs) when it reaches the `scam_margin_pct` setting, else None."""
    limit = float(settings.get(board.db, "scam_margin_pct") or 0)
    if limit <= 0 or profit is None or buy_price <= 0:
        return None
    margin = profit / buy_price * 100
    return margin if margin >= limit else None


def card_platform(board: Board, card_id: int) -> str:
    row = board.db.execute("SELECT platform FROM cards WHERE id=?", (card_id,)).fetchone()
    return (row["platform"] if row else None) or "skelbiu"


def seller_profile(detail: dict[str, Any]) -> dict[str, Any]:
    """Seller facts plus the listing's own signals (views, bookmarks, renewals) for the card's profile overview."""
    return {
        **(detail.get("seller") or {}),
        "views": detail.get("views"),
        "bookmarks": detail.get("bookmarks"),
        "renewed": detail.get("renewed_text"),
        "params": detail.get("params"),
        "fetched_at": now(),
    }


def _valuation_fields(v: dict[str, Any], comps: list[dict[str, Any]]) -> dict[str, Any]:
    keys = ("target_price", "quick_sale_price", "ceiling_price", "costs_est", "profit_est", "floor_price",
            "valuation_confidence", "comps_n")  # fmt: skip
    out = {k: v.get(k) for k in keys}
    out["comps_ids"] = [c["id"] for c in comps][:40]
    out["valued_at"] = now()
    return out
