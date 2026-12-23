"""The board engine: cards, moves, events, proposals, outbox and health.

Every write goes through this class. `move()` is the only way to change a card's stage; it applies the optional
field updates, checks the transition table, writes the result and its side effects in one transaction, and appends
an event. A failed guard rolls everything back.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from . import db as dbm
from .db import dumps, now, row_to_card
from .sections import get_section, load_sections
from .stages import COLLAPSED, Actor, Forbidden, check, days_held

# Fields a human may edit directly (through the board or a move). Everything else is computed by code.
HUMAN_FIELDS = {
    "offer_cap", "total_cap", "allowed_followups", "agreed_price", "agreed_total", "real_cost", "bought_at", "inspection", "draft", "channels",
    "list_price", "buyer", "sold_channel", "sold_price", "price_override", "payment_confirmed", "sale_fees",
    "shipping_cost", "needs_review", "review_reason", "discard_reason", "title", "first_message", "auto_negotiate",
}  # fmt: skip
CARD_COLUMNS: set[str] = set()


class NotFound(Exception):
    pass


def content_hash(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Board:
    def __init__(self, path: Path | str | None = None, conn: sqlite3.Connection | None = None):
        self.db = conn or dbm.connect(path)
        if not CARD_COLUMNS:
            CARD_COLUMNS.update(r["name"] for r in self.db.execute("PRAGMA table_info(cards)"))

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        if self.db.in_transaction:  # nested: join the outer transaction
            yield self.db
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    # --- reading -------------------------------------------------------------------------------------------------

    def get(self, card_id: int) -> dict[str, Any]:
        card = row_to_card(self.db.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone())
        if card is None:
            raise NotFound(f"card {card_id} not found")
        card["days_held"] = days_held(card)
        return card

    def list(
        self, section: str | None = None, stage: str | None = None, include_collapsed: bool = False, limit: int = 500,
        tab_id: int | None = None,
    ) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM cards WHERE 1=1", []
        if section:
            sql += " AND section=?"
            args.append(section)
        if tab_id is not None:
            sql += " AND tab_id=?"
            args.append(tab_id)
        if stage:
            sql += " AND stage=?"
            args.append(stage)
        elif not include_collapsed:
            sql += f" AND stage NOT IN ({','.join('?' * len(COLLAPSED))})"
            args += sorted(COLLAPSED)
        sql += " ORDER BY COALESCE(profit_est, -1e9) DESC, id DESC LIMIT ?"
        args.append(limit)
        cards = [row_to_card(r) for r in self.db.execute(sql, args)]
        for c in cards:
            c["days_held"] = days_held(c)
        return cards  # type: ignore[return-value]

    def events(self, card_id: int, limit: int = 100) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM card_events WHERE card_id=? ORDER BY id DESC LIMIT ?", (card_id, limit)
        ).fetchall()
        return [{**dict(r), "data": json.loads(r["data"]) if r["data"] else None} for r in rows]

    def counts(self, section: str | None = None, tab_id: int | None = None) -> dict[str, int]:
        where, args = _scope(section, tab_id)
        sql = "SELECT stage, COUNT(*) n FROM cards WHERE 1=1" + where + " GROUP BY stage"
        return {r["stage"]: r["n"] for r in self.db.execute(sql, args)}

    # --- writing -------------------------------------------------------------------------------------------------

    def event(
        self, card_id: int, actor: str, kind: str, data: Any = None, from_stage: str | None = None,
        to_stage: str | None = None,
    ) -> None:  # fmt: skip
        self.db.execute(
            "INSERT INTO card_events (card_id, at, actor, kind, from_stage, to_stage, data) VALUES (?,?,?,?,?,?,?)",
            (card_id, now(), actor, kind, from_stage, to_stage, dumps(data)),
        )

    def create_card(
        self, section: str, listing: dict[str, Any], actor: Actor = "code", tab_id: int | None = None
    ) -> tuple[dict[str, Any], bool]:
        """Create a `found` card for a listing. Idempotent per (section, platform, listing id)."""
        get_section(section)
        with self.tx():
            platform = (listing.get("platform") or "skelbiu").strip().lower() or "skelbiu"
            row = self.db.execute(
                "SELECT id FROM cards WHERE section=? AND source_listing_id=?"
                " AND COALESCE(NULLIF(lower(trim(platform)),''),'skelbiu')=?",
                (section, listing.get("id"), platform),
            ).fetchone()
            if row:
                if tab_id is not None:  # a card orphaned by a deleted tab comes back with the search that finds it
                    self.db.execute("UPDATE cards SET tab_id=? WHERE id=? AND tab_id IS NULL", (tab_id, row["id"]))
                return self.get(row["id"]), False
            ts = now()
            cur = self.db.execute(
                "INSERT INTO cards (section, tab_id, platform, stage, source_listing_id, source_url, title, photos,"
                " ask_price, location, stage_changed_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    section, tab_id, platform, "found", listing.get("id"), listing.get("url"), listing.get("title"),
                    dumps([listing["image"]] if listing.get("image") else []), listing.get("price"),
                    listing.get("location"), ts, ts, ts,
                ),
            )  # fmt: skip
            card_id = cur.lastrowid
            assert card_id is not None
            self.event(card_id, actor, "create", {"listing_id": listing.get("id")}, to_stage="found")
        return self.get(card_id), True

    def _check_fields(self, fields: dict[str, Any], actor: Actor) -> None:
        unknown = set(fields) - CARD_COLUMNS
        if unknown:
            raise Forbidden([f"unknown field(s): {', '.join(sorted(unknown))}"])
        if "stage" in fields:
            raise Forbidden(["use move() to change the stage"])
        if actor == "agent":
            raise Forbidden(["the agent cannot edit cards; create a proposal instead"])
        if actor == "human" and (bad := set(fields) - HUMAN_FIELDS):
            raise Forbidden([f"computed field(s) cannot be edited: {', '.join(sorted(bad))}"])

    @staticmethod
    def _merge(card: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(card)  # effects mutate nested values; `card` must stay the 'before' state
        for k, v in fields.items():
            if k == "inspection" and isinstance(v, dict):
                merged[k] = {**(card.get("inspection") or {}), **v}
            else:
                merged[k] = v
        return merged

    def _write(self, card_id: int, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        changed = {
            k: after[k] for k in CARD_COLUMNS if k in after and after.get(k) != before.get(k) and k not in ("id",)
        }
        if changed:
            changed["updated_at"] = now()
            cols = ", ".join(f"{k}=?" for k in changed)
            vals = [dumps(v) if k in dbm.JSON_FIELDS else v for k, v in changed.items()]
            self.db.execute(f"UPDATE cards SET {cols} WHERE id=?", (*vals, card_id))
        return changed

    def update(self, card_id: int, fields: dict[str, Any], actor: Actor, reason: str | None = None) -> dict[str, Any]:
        self._check_fields(fields, actor)
        with self.tx():
            card = self.get(card_id)
            after = self._merge(card, fields)
            changed = self._write(card_id, card, after)
            changed.pop("updated_at", None)
            if changed:
                self.event(card_id, actor, "update", {"fields": changed, "reason": reason})
        return self.get(card_id)

    def _context(self, card: dict[str, Any]) -> dict[str, Any]:
        """Derived values the guards need that are not card columns."""
        ctx = dict(card)
        ctx["_open_delist_tasks"] = self.db.execute(
            "SELECT COUNT(*) FROM delist_tasks WHERE card_id=? AND status='pending'", (card["id"],)
        ).fetchone()[0]
        ctx["_outbox_delivered"] = bool(
            self.db.execute(
                "SELECT 1 FROM outbox WHERE card_id=? AND kind='seller_first_message' AND status='sent'", (card["id"],)
            ).fetchone()
        )
        ctx["_resale_published"] = bool(self.db.execute(
            "SELECT 1 FROM resale_publications WHERE card_id=? AND status='live' AND url IS NOT NULL",
            (card["id"],)).fetchone())
        return ctx

    def can_move(self, card_id: int, to: str, actor: Actor, updates: dict[str, Any] | None = None) -> list[str]:
        """Dry run: the reasons a move would be refused (empty = allowed)."""
        card = self.get(card_id)
        try:
            if updates:
                self._check_fields(updates, actor)
            check(self._context(self._merge(card, updates or {})), to, actor, get_section(card["section"]))
        except Forbidden as e:
            return e.reasons
        return []

    def move(
        self, card_id: int, to: str, actor: Actor, updates: dict[str, Any] | None = None, data: Any = None
    ) -> dict[str, Any]:
        """Apply `updates` and move the card to `to`, or raise Forbidden and change nothing."""
        updates = updates or {}
        self._check_fields(updates, actor)
        with self.tx():
            card = self.get(card_id)
            section = get_section(card["section"])
            after = self._merge(card, updates)
            check(self._context(after), to, actor, section)
            src = card["stage"]
            after["stage"] = to
            after["stage_changed_at"] = now()
            if src == "found":  # leaving evaluation resolves any review flag
                after.update(needs_review=False, review_reason=None)
            if to == "found":  # re-evaluate from scratch
                after.update(eval_status="pending", discard_reason=None, needs_review=False, review_reason=None,
                             eval_attempts=0, eval_retry_at=None)
            self._effects(src, to, after, section, actor)
            changed = self._write(card_id, card, after)
            changed.pop("updated_at", None)
            changed.pop("stage_changed_at", None)
            changed.pop("stage", None)
            self.event(card_id, actor, "move", {"fields": changed, **({"data": data} if data else {})}, src, to)
        return self.get(card_id)

    def _effects(self, src: str, to: str, card: dict[str, Any], section: Any, actor: Actor) -> None:
        cid = card["id"]
        if to == "bought":
            card["bought_at"] = card.get("bought_at") or now()
        elif to == "inspected":
            # Re-value with the real cost.
            cost = card["real_cost"]
            if card.get("target_price") is not None:
                card["costs_est"] = section.costs(card["target_price"])
                card["profit_est"] = round(card["target_price"] - cost - card["costs_est"], 2)
                card["floor_price"] = round(
                    max(cost + card["costs_est"] + section.min_profit(cost + card["costs_est"]),
                        card.get("quick_sale_price") or 0), 2,
                )  # fmt: skip
                need = section.min_profit(cost + card["costs_est"])
                if card["profit_est"] < need:
                    card["needs_review"] = True
                    card["review_reason"] = f"profit after inspection {card['profit_est']:.0f} € < {need:.0f} €"
        elif to == "reserved":
            channels = card.get("channels") or []
            for ch in channels:
                if ch.get("url") and ch.get("name") != card.get("sold_channel") and ch.get("status") != "removed":
                    self.db.execute(
                        "INSERT INTO delist_tasks (card_id, channel, url, created_at) VALUES (?,?,?,?)",
                        (cid, ch["name"], ch["url"], now()),
                    )
                    ch["status"] = "delist_pending"
            card["channels"] = channels
        elif src == "reserved" and to == "listed":
            self.db.execute(
                "UPDATE delist_tasks SET status='cancelled' WHERE card_id=? AND status='pending'", (cid,)
            )
            for ch in card.get("channels") or []:
                if ch.get("status") == "delist_pending":
                    ch["status"] = "live"
            card.update(buyer=None, sold_channel=None, sold_price=None, price_override=False)
        elif to == "done":
            card["sold_at"] = card.get("sold_at") or now()
            if card.get("sold_price") is not None and card.get("real_cost") is not None:
                card["profit_real"] = round(
                    card["sold_price"] - card["real_cost"] - (card.get("sale_fees") or 0)
                    - (card.get("shipping_cost") or 0), 2,
                )  # fmt: skip
        elif to == "liquidate":
            if card.get("quick_sale_price"):
                card["list_price"] = card["quick_sale_price"]
        if to in ("agreed", "lost", "liquidate"):
            self.enqueue(
                f"stage_{to}",
                {"card_id": cid, "title": card.get("title"), "stage": to, "url": card.get("source_url"),
                 "agreed_price": card.get("agreed_price"), "list_price": card.get("list_price"),
                 "reason": card.get("last_seller_intent") or card.get("discard_reason")},
                key=f"stage:{cid}:{to}:{card['stage_changed_at']}",
                card_id=cid,
            )  # fmt: skip

    # --- delist tasks ----------------------------------------------------------------------------------------------

    def delist_tasks(self, card_id: int | None = None, status: str | None = "pending") -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM delist_tasks WHERE 1=1", []
        if card_id is not None:
            sql += " AND card_id=?"
            args.append(card_id)
        if status:
            sql += " AND status=?"
            args.append(status)
        return [dict(r) for r in self.db.execute(sql + " ORDER BY id", args)]

    def confirm_delist(self, task_id: int, actor: Actor) -> None:
        if actor != "human":
            raise Forbidden(["only you can confirm a listing was removed"])
        with self.tx():
            task = self.db.execute("SELECT * FROM delist_tasks WHERE id=?", (task_id,)).fetchone()
            if task is None or task["status"] != "pending":
                raise NotFound(f"no pending delist task {task_id}")
            self.db.execute("UPDATE delist_tasks SET status='confirmed', confirmed_at=? WHERE id=?", (now(), task_id))
            card = self.get(task["card_id"])
            channels = copy.deepcopy(card.get("channels") or [])
            for ch in channels:
                if ch.get("name") == task["channel"] and ch.get("status") == "delist_pending":
                    ch["status"] = "removed"
            self._write(card["id"], card, {**card, "channels": channels})
            self.event(card["id"], actor, "delist_confirmed", {"channel": task["channel"]})

    # --- notes and proposals ------------------------------------------------------------------------------------

    def add_note(self, card_id: int, text: str, actor: Actor) -> None:
        self.get(card_id)
        with self.tx():
            self.event(card_id, actor, "note", {"text": text[:2000]})

    def propose(
        self, card_id: int | None, action: str, params: dict[str, Any] | None, reason: str, source: str = "agent"
    ) -> int:
        if card_id is not None:
            self.get(card_id)
        with self.tx():
            cur = self.db.execute(
                "INSERT INTO proposals (card_id, action, params, reason, source, created_at) VALUES (?,?,?,?,?,?)",
                (card_id, action, dumps(params or {}), reason[:2000], source, now()),
            )
            if card_id is not None:
                self.event(card_id, source, "proposal", {"action": action, "params": params, "reason": reason})
        assert cur.lastrowid is not None
        return cur.lastrowid

    def proposals(self, status: str = "pending") -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM proposals WHERE status=? ORDER BY id DESC", (status,)).fetchall()
        return [{**dict(r), "params": json.loads(r["params"] or "{}")} for r in rows]

    def decide_proposal(self, proposal_id: int, accept: bool, actor: Actor) -> dict[str, Any]:
        """Accepting a `move` proposal performs the move as you, so its guard still applies."""
        if actor != "human":
            raise Forbidden(["only you can accept or reject proposals"])
        row = self.db.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None or row["status"] != "pending":
            raise NotFound(f"no pending proposal {proposal_id}")
        params = json.loads(row["params"] or "{}")
        if accept and row["card_id"] is not None:
            if row["action"] == "move":
                self.move(row["card_id"], params["to"], "human", params.get("updates"), data={"proposal": proposal_id})
            elif row["action"] == "set_price":
                self.update(row["card_id"], {"list_price": params["list_price"]}, "human", f"proposal {proposal_id}")
        with self.tx():
            self.db.execute(
                "UPDATE proposals SET status=?, decided_at=? WHERE id=?",
                ("accepted" if accept else "rejected", now(), proposal_id),
            )
        return {**dict(row), "params": params, "status": "accepted" if accept else "rejected"}

    # --- outbox and health ---------------------------------------------------------------------------------------

    def enqueue(self, kind: str, payload: dict[str, Any], key: str, card_id: int | None = None) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO outbox (card_id, kind, idempotency_key, payload, created_at) VALUES (?,?,?,?,?)",
            (card_id, kind, key, dumps(payload), now()),
        )
        return cur.rowcount > 0

    def health(self, kind: str, level: str, message: str) -> None:
        self.db.execute(
            "INSERT INTO health_events (at, kind, level, message) VALUES (?,?,?,?)", (now(), kind, level, message[:2000])
        )
        if level == "alert":
            self.enqueue(
                "health_alert", {"kind": kind, "message": message[:1500]}, key=f"health:{kind}:{date.today()}"
            )

    def last_health(self, kind: str, level: str | None = None) -> dict[str, Any] | None:
        sql = "SELECT * FROM health_events WHERE kind=?" + (" AND level=?" if level else "") + " ORDER BY id DESC"
        row = self.db.execute(sql, (kind, level) if level else (kind,)).fetchone()
        return dict(row) if row else None

    def health_summary(self) -> dict[str, Any]:
        since = (datetime.fromisoformat(now()) - timedelta(days=1)).isoformat(timespec="seconds")

        def last(kind: str, level: str = "ok") -> str | None:
            h = self.last_health(kind, level)
            return h["at"] if h else None

        def count(level: str, kinds: tuple[str, ...]) -> int:
            q = f"SELECT COUNT(*) FROM health_events WHERE level=? AND kind IN ({','.join('?' * len(kinds))})"
            return self.db.execute(q + " AND at >= ?", (level, *kinds, since)).fetchone()[0]

        spend = {
            r["provider"]: {"calls": r["calls"], "failures": r["failures"]}
            for r in self.db.execute("SELECT * FROM model_spend WHERE day=?", (date.today().isoformat(),))
        }
        alerts = [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM health_events WHERE level='alert' AND at >= ? ORDER BY id DESC LIMIT 5", (since,)
            )
        ]
        return {
            "last_scan": last("scan"),
            "last_worker_tick": last("worker"),
            "last_chat_check": last("chat"),
            "parse_errors_24h": count("error", ("scan", "parse")),
            "decision_failures_24h": count("error", ("decision",)),
            "outbox_backlog": self.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE status IN ('pending','uncertain')"
            ).fetchone()[0],
            "model_calls_today": spend,
            "alerts_24h": alerts,
        }

    # --- tabs ----------------------------------------------------------------------------------------------------

    def tabs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.execute("SELECT * FROM tabs ORDER BY position, id")]

    def tab(self, tab_id: int) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM tabs WHERE id=?", (tab_id,)).fetchone()
        if row is None:
            raise NotFound(f"tab {tab_id}")
        return dict(row)

    def create_tab(self, name: str, section: str) -> int:
        get_section(section)
        name = name.strip()
        if not name:
            raise ValueError("tab name is empty")
        pos = self.db.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM tabs").fetchone()[0]
        cur = self.db.execute(
            "INSERT INTO tabs (name, section, position, created_at) VALUES (?,?,?,?)", (name, section, pos, now())
        )
        assert cur.lastrowid is not None
        return cur.lastrowid

    def rename_tab(self, tab_id: int, name: str) -> None:
        self.tab(tab_id)
        if not name.strip():
            raise ValueError("tab name is empty")
        self.db.execute("UPDATE tabs SET name=? WHERE id=?", (name.strip(), tab_id))

    def delete_tab(self, tab_id: int) -> None:
        """Delete a tab and its watches. Refused while it holds cards you have acted on (approved and later)."""
        with self.tx():
            tab = self.tab(tab_id)
            busy = self.db.execute(
                "SELECT COUNT(*) FROM cards WHERE tab_id=? AND stage NOT IN ('found','candidate','discarded','lost','archived')",
                (tab_id,),
            ).fetchone()[0]
            if busy:
                raise Forbidden([f"{busy} card(s) in this tab are approved or further along; archive or finish them first"])
            heir = self.db.execute("SELECT id FROM tabs WHERE section=? AND id!=? ORDER BY position, id",
                                   (tab["section"], tab_id)).fetchone()
            live = self.db.execute("SELECT COUNT(*) FROM cards WHERE tab_id=? AND stage IN ('found','candidate')",
                                   (tab_id,)).fetchone()[0]
            if live and not heir:  # they would vanish from every tab
                raise Forbidden([f"{live} found/candidate card(s) would be hidden: discard them or keep a tab for this section"])
            self.db.execute("DELETE FROM saved_searches WHERE tab_id=?", (tab_id,))
            self.db.execute("UPDATE search_jobs SET status='cancelled' WHERE tab_id=? AND status='queued'", (tab_id,))
            self.db.execute("UPDATE cards SET tab_id=? WHERE tab_id=?", (heir["id"] if heir else None, tab_id))
            self.db.execute("DELETE FROM tabs WHERE id=?", (tab_id,))

    def ensure_tabs(self) -> None:
        """First run with tabs: one tab per section that has cards or watches; existing rows move into it."""
        if self.db.execute("SELECT 1 FROM tabs LIMIT 1").fetchone():
            return
        used = {r[0] for r in self.db.execute("SELECT section FROM cards UNION SELECT section FROM saved_searches")}
        for name, sec in load_sections().items():
            if not (sec.enabled or name in used):
                continue
            tab_id = self.create_tab(sec.title, name)
            for table in ("cards", "saved_searches", "search_jobs"):
                self.db.execute(f"UPDATE {table} SET tab_id=? WHERE section=? AND tab_id IS NULL", (tab_id, name))

    def watches(self, tab_id: int) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT * FROM saved_searches WHERE tab_id=? ORDER BY id", (tab_id,)).fetchall()
        return [{**dict(r), "params": json.loads(r["params"])} for r in rows]

    def delete_watch(self, watch_id: int) -> None:
        self.db.execute("DELETE FROM saved_searches WHERE id=?", (watch_id,))

    # --- stats ---------------------------------------------------------------------------------------------------

    def stats(self, section: str | None = None, tab_id: int | None = None) -> dict[str, Any]:
        where, args = _scope(section, tab_id)
        tied = self.db.execute(
            "SELECT COALESCE(SUM(real_cost),0) FROM cards WHERE stage IN"
            " ('bought','inspected','prepared','drafted','listed','liquidate','reserved','handed_over')" + where,
            args,
        ).fetchone()[0]
        month = date.today().strftime("%Y-%m")
        done = self.db.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(profit_real),0) profit, COALESCE(SUM(real_cost),0) cost,"
            " AVG(julianday(sold_at) - julianday(bought_at)) days, AVG(profit_real - profit_est) gap"
            " FROM cards WHERE stage='done' AND substr(sold_at,1,7)=?" + where,
            (month, *args),
        ).fetchone()
        return {
            "money_tied_up": round(tied, 2),
            "sold_this_month": done["n"],
            "realised_profit_this_month": round(done["profit"], 2),
            "roi_this_month": round(done["profit"] / done["cost"], 3) if done["cost"] else None,
            "avg_days_held": round(done["days"], 1) if done["days"] is not None else None,
            "avg_profit_gap": round(done["gap"], 2) if done["gap"] is not None else None,
            "counts": self.counts(section, tab_id),
        }


def _scope(section: str | None, tab_id: int | None) -> tuple[str, tuple[Any, ...]]:
    where, args = "", []
    if section:
        where += " AND section=?"
        args.append(section)
    if tab_id is not None:
        where += " AND tab_id=?"
        args.append(tab_id)
    return where, tuple(args)
