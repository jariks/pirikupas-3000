"""Tables for the market panel. They live in the board database, so backups cover them."""

from __future__ import annotations

import sqlite3
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS market_products (
    key TEXT PRIMARY KEY,
    first_scan_at TEXT,          -- listings seen in this first scan were already on the market (baseline)
    last_scan_at TEXT,
    last_complete_at TEXT,       -- last scan that reached the final page, the only kind that can detect exits
    last_total INTEGER,          -- results the site reported for the search
    last_matched INTEGER,        -- of the listings read, those that are really this product
    last_read INTEGER,           -- listings read (25 a page); total × matched ÷ read estimates real supply
    last_pages INTEGER,
    last_complete INTEGER,
    last_error TEXT,
    scans INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS market_listings (
    platform TEXT NOT NULL,
    listing_id INTEGER NOT NULL,
    product TEXT NOT NULL,
    url TEXT,
    title TEXT,
    price REAL,                  -- latest ask
    first_price REAL,
    min_price REAL,
    listed_at TEXT,              -- posting time from the site (approximate), else first_seen
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    baseline INTEGER NOT NULL DEFAULT 0,
    -- followed: its page is re-checked every few days until it sells or disappears, so its fate is known.
    -- Every listing of a product whose scans read the whole result list is followed; otherwise a sample.
    followed INTEGER NOT NULL DEFAULT 0,
    -- active: in the latest scan · gone: missed by a complete scan, page not checked yet ·
    -- sold · removed (deleted/expired) · unlisted (still up but left our search, e.g. price moved out of the band)
    status TEXT NOT NULL DEFAULT 'active',
    exit_at TEXT,
    sold_after_hours REAL,       -- Skelbiu "Parduota per …": time from posting to sale
    views INTEGER,
    bookmarks INTEGER,
    checked_at TEXT,
    PRIMARY KEY (platform, listing_id, product)
);
CREATE INDEX IF NOT EXISTS idx_market_listings_product ON market_listings(product, status);

CREATE TABLE IF NOT EXISTS market_snapshots (
    product TEXT NOT NULL,
    platform TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    total INTEGER,
    matched INTEGER,
    complete INTEGER,
    median_price REAL
);
CREATE INDEX IF NOT EXISTS idx_market_snapshots ON market_snapshots(product, observed_at);
"""


def ensure(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)


def product_row(db: sqlite3.Connection, key: str) -> dict[str, Any]:
    row = db.execute("SELECT * FROM market_products WHERE key=?", (key,)).fetchone()
    return dict(row) if row else {"key": key, "scans": 0}


def listings(db: sqlite3.Connection, key: str) -> list[dict[str, Any]]:
    return [dict(r) for r in db.execute("SELECT * FROM market_listings WHERE product=?", (key,))]
