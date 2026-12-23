"""SQLite persistence: watches, every listing ever observed, and price history.

Accumulating observations over time is what makes bargain detection work: the
more listings we have seen in a watch/category, the better the price baseline.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    title TEXT,
    price REAL,
    location TEXT,
    category_url TEXT,
    snippet TEXT,
    params TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_listings_category ON listings(category_url);

CREATE TABLE IF NOT EXISTS price_history (
    listing_id INTEGER NOT NULL,
    price REAL,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_history ON price_history(listing_id);

CREATE TABLE IF NOT EXISTS watches (
    name TEXT PRIMARY KEY,
    query TEXT NOT NULL,
    notes TEXT,
    created_at TEXT NOT NULL,
    last_scan TEXT
);

CREATE TABLE IF NOT EXISTS watch_listings (
    watch TEXT NOT NULL,
    listing_id INTEGER NOT NULL,
    first_seen TEXT NOT NULL,
    PRIMARY KEY (watch, listing_id)
);
"""


def default_db_path() -> Path:
    env = os.environ.get("SKELBIU_DB")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "skelbiu-mcp" / "skelbiu.db"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else default_db_path()
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # --- listings -------------------------------------------------------

    def upsert_listing(self, item: dict[str, Any], category_url: str | None = None) -> dict[str, Any]:
        """Record an observation. Returns {'is_new': bool, 'previous_price': float|None}."""
        lid = item.get("id")
        if not isinstance(lid, int):
            return {"is_new": False, "previous_price": None}
        now = _now()
        row = self.db.execute("SELECT price, category_url FROM listings WHERE id=?", (lid,)).fetchone()
        params = item.get("params")
        params_json = json.dumps(params, ensure_ascii=False) if params else None
        price = item.get("price")
        if row is None:
            self.db.execute(
                "INSERT INTO listings (id,url,title,price,location,category_url,snippet,params,first_seen,last_seen)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    lid,
                    item.get("url"),
                    item.get("title"),
                    price,
                    item.get("location"),
                    category_url or item.get("category_url"),
                    item.get("snippet") or (item.get("description") or "")[:300] or None,
                    params_json,
                    now,
                    now,
                ),
            )
            self.db.execute("INSERT INTO price_history VALUES (?,?,?)", (lid, price, now))
            self.db.commit()
            return {"is_new": True, "previous_price": None}

        prev = row["price"]
        self.db.execute(
            "UPDATE listings SET url=?, title=?, price=?, location=COALESCE(?,location),"
            " category_url=COALESCE(?,category_url), snippet=COALESCE(?,snippet),"
            " params=COALESCE(?,params), last_seen=? WHERE id=?",
            (
                item.get("url"),
                item.get("title"),
                price,
                item.get("location"),
                category_url or item.get("category_url"),
                item.get("snippet"),
                params_json,
                now,
                lid,
            ),
        )
        if price != prev:
            self.db.execute("INSERT INTO price_history VALUES (?,?,?)", (lid, price, now))
        self.db.commit()
        return {"is_new": False, "previous_price": prev}

    def price_history(self, listing_id: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT price, observed_at FROM price_history WHERE listing_id=? ORDER BY observed_at", (listing_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def get_listing(self, listing_id: int) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM listings WHERE id=?", (listing_id,)).fetchone()
        return dict(row) if row else None

    def listings_in_category(self, category_url: str, max_age_days: int = 60) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT * FROM listings WHERE category_url=? AND last_seen >= datetime('now', 'localtime', ?)",
            (category_url, f"-{max_age_days} days"),
        ).fetchall()
        return [dict(r) for r in rows]

    def listings_for_watch(self, watch: str, max_age_days: int = 60) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT l.* FROM listings l JOIN watch_listings w ON w.listing_id=l.id"
            " WHERE w.watch=? AND l.last_seen >= datetime('now', 'localtime', ?)",
            (watch, f"-{max_age_days} days"),
        ).fetchall()
        return [dict(r) for r in rows]

    # --- watches --------------------------------------------------------

    def add_watch(self, name: str, query: dict[str, Any], notes: str | None) -> None:
        self.db.execute(
            "INSERT INTO watches (name, query, notes, created_at) VALUES (?,?,?,?)"
            " ON CONFLICT(name) DO UPDATE SET query=excluded.query, notes=excluded.notes",
            (name, json.dumps(query, ensure_ascii=False), notes, _now()),
        )
        self.db.commit()

    def remove_watch(self, name: str) -> bool:
        cur = self.db.execute("DELETE FROM watches WHERE name=?", (name,))
        self.db.execute("DELETE FROM watch_listings WHERE watch=?", (name,))
        self.db.commit()
        return cur.rowcount > 0

    def get_watch(self, name: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT * FROM watches WHERE name=?", (name,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["query"] = json.loads(d["query"])
        d["tracked_listings"] = self.db.execute(
            "SELECT COUNT(*) FROM watch_listings WHERE watch=?", (name,)
        ).fetchone()[0]
        return d

    def list_watches(self) -> list[dict[str, Any]]:
        names = [r[0] for r in self.db.execute("SELECT name FROM watches ORDER BY name")]
        return [w for n in names if (w := self.get_watch(n))]

    def mark_watch_listing(self, watch: str, listing_id: int) -> bool:
        """Returns True if this listing is new for the watch."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO watch_listings (watch, listing_id, first_seen) VALUES (?,?,?)",
            (watch, listing_id, _now()),
        )
        self.db.commit()
        return cur.rowcount > 0

    def touch_watch(self, name: str) -> None:
        self.db.execute("UPDATE watches SET last_scan=? WHERE name=?", (_now(), name))
        self.db.commit()
