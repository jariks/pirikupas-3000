"""SQLite schema and connection for Flipboard.

The skelbiu_mcp observation tables (listings, price_history, watches) live in the same file, so comparables
collected by any search are available to valuation.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id INTEGER PRIMARY KEY,
    section TEXT NOT NULL,
    stage TEXT NOT NULL,
    source_listing_id INTEGER,
    source_url TEXT,
    title TEXT,
    photos TEXT,
    description TEXT,
    content_hash TEXT,
    eval_status TEXT NOT NULL DEFAULT 'pending',
    -- extraction
    facts TEXT,
    facts_confidence REAL,
    flags TEXT,
    -- valuation
    ask_price REAL,
    target_price REAL,
    floor_price REAL,
    quick_sale_price REAL,
    ceiling_price REAL,
    costs_est REAL,
    profit_est REAL,
    comps_n INTEGER,
    comps_ids TEXT,
    valuation_confidence REAL,
    valued_at TEXT,
    -- buying
    offer_cap REAL,
    total_cap REAL,
    allowed_followups INTEGER,
    last_seller_reply TEXT,
    last_seller_intent TEXT,
    intent_p REAL,
    agreed_price REAL,
    agreed_total REAL,
    listing_gone INTEGER NOT NULL DEFAULT 0,
    chat_check_status TEXT,
    chat_checked_at TEXT,
    chat_id INTEGER,
    last_offer REAL,
    seller_price REAL,
    listing_checked_at TEXT,
    last_inquiry_at TEXT,
    -- owning
    real_cost REAL,
    bought_at TEXT,
    inspection TEXT,
    -- selling
    draft TEXT,
    channels TEXT,
    list_price REAL,
    buyer TEXT,
    sold_channel TEXT,
    sold_price REAL,
    price_override INTEGER NOT NULL DEFAULT 0,
    payment_confirmed INTEGER NOT NULL DEFAULT 0,
    sale_fees REAL,
    shipping_cost REAL,
    sold_at TEXT,
    profit_real REAL,
    -- meta
    needs_review INTEGER NOT NULL DEFAULT 0,
    review_reason TEXT,
    discard_reason TEXT,
    stage_changed_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cards_stage ON cards(section, stage);

CREATE TABLE IF NOT EXISTS resale_drafts (
    card_id INTEGER PRIMARY KEY REFERENCES cards(id),
    revision INTEGER NOT NULL DEFAULT 1,
    payload TEXT NOT NULL,
    media TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'preparing',
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resale_publications (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL REFERENCES cards(id),
    platform TEXT NOT NULL,
    revision INTEGER NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    remote_draft TEXT,
    approval_hash TEXT,
    url TEXT,
    error TEXT,
    approved_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(card_id, platform)
);

CREATE TABLE IF NOT EXISTS card_events (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_stage TEXT,
    to_stage TEXT,
    data TEXT
);
CREATE INDEX IF NOT EXISTS idx_card_events ON card_events(card_id);

CREATE TABLE IF NOT EXISTS search_jobs (
    id INTEGER PRIMARY KEY,
    section TEXT NOT NULL,
    params TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    saved_search_id INTEGER,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    found INTEGER,
    new INTEGER,
    error TEXT
);

CREATE TABLE IF NOT EXISTS saved_searches (
    id INTEGER PRIMARY KEY,
    section TEXT NOT NULL,
    params TEXT NOT NULL,
    every_minutes INTEGER NOT NULL DEFAULT 60,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_queued_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tabs (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    section TEXT NOT NULL,          -- rule profile (sections/<name>.toml)
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dismissed_banners (
    key TEXT PRIMARY KEY,
    dismissed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comps_searches (
    key TEXT PRIMARY KEY,
    searched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delist_tasks (
    id INTEGER PRIMARY KEY,
    card_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    url TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    confirmed_at TEXT
);

CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    card_id INTEGER,
    action TEXT NOT NULL,
    params TEXT,
    reason TEXT,
    source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    card_id INTEGER,
    kind TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE TABLE IF NOT EXISTS decisions_cache (
    key TEXT PRIMARY KEY,
    decision TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_spend (
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, provider)
);

CREATE TABLE IF NOT EXISTS health_events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    kind TEXT NOT NULL,
    level TEXT NOT NULL,
    message TEXT
);
CREATE INDEX IF NOT EXISTS idx_health ON health_events(kind, at);

-- Skelbiu conversations linked to cards. side: buy (you contacted a seller) or sell (a buyer contacted you).
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    card_id INTEGER,
    side TEXT NOT NULL,
    listing_id INTEGER,
    title TEXT,
    last_time INTEGER,
    read_time INTEGER,
    processed_ms INTEGER NOT NULL DEFAULT 0,
    intent TEXT,
    intent_p REAL,
    price REAL,
    flag TEXT,
    draft TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chats_card ON chats(card_id);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    time_ms INTEGER NOT NULL,
    mine INTEGER NOT NULL,
    text TEXT NOT NULL,
    UNIQUE (chat_id, time_ms, mine, text)
);
"""

# Columns added after the first release: (table, column, type). Applied on connect when missing.
MIGRATIONS = [
    ("cards", "source_details", "TEXT"),
    ("cards", "chat_id", "INTEGER"),
    ("cards", "last_offer", "REAL"),
    ("cards", "seller_price", "REAL"),
    ("cards", "listing_checked_at", "TEXT"),
    ("cards", "last_inquiry_at", "TEXT"),
    ("cards", "location", "TEXT"),
    ("cards", "seller", "TEXT"),
    ("cards", "tab_id", "INTEGER"),
    ("saved_searches", "tab_id", "INTEGER"),
    ("search_jobs", "tab_id", "INTEGER"),
    ("cards", "platform", "TEXT"),
    ("cards", "first_message", "TEXT"),
    ("cards", "auto_negotiate", "INTEGER"),
    ("cards", "auto_messages", "INTEGER"),
    ("chats", "platform", "TEXT"),
    ("cards", "eval_attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("cards", "eval_retry_at", "TEXT"),
]

JSON_FIELDS = {"photos", "facts", "flags", "comps_ids", "inspection", "draft", "channels", "seller", "source_details"}


def default_db_path() -> Path:
    env = os.environ.get("FLIPBOARD_DB")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "flipboard" / "flipboard.db"


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(path) if path else default_db_path()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA foreign_keys=ON")
    _migrate(db)
    db.executescript(SCHEMA)
    _migrate(db)  # tables just created by SCHEMA get the later columns too
    _migrate_card_keys(db)
    return db


def _migrate(db: sqlite3.Connection) -> None:
    for table, column, typ in MIGRATIONS:
        if db.execute(f"SELECT 1 FROM pragma_table_info('{table}') WHERE name=?", (column,)).fetchone() is None:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {typ}")


def _migrate_card_keys(db: sqlite3.Connection) -> None:
    """Replace the legacy listing constraint without changing card IDs or dependent rows."""
    legacy = r",\s*UNIQUE\s*\(\s*section\s*,\s*source_listing_id\s*\)"
    index = ("CREATE UNIQUE INDEX IF NOT EXISTS idx_cards_listing ON cards"
             "(section, COALESCE(NULLIF(lower(trim(platform)),''),'skelbiu'), source_listing_id)")
    sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='cards'").fetchone()[0]
    if not re.search(legacy, sql, re.IGNORECASE):
        db.execute(index)
        return
    foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()[0]
    db.execute("PRAGMA foreign_keys=OFF")  # DROP must not cascade into resale/publication records
    db.execute("BEGIN IMMEDIATE")
    try:
        sql = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='cards'").fetchone()[0]
        sql, removed = re.subn(legacy, "", sql, flags=re.IGNORECASE)
        if removed:  # another connection may already have migrated while this one waited for the lock
            objects = db.execute("SELECT sql FROM sqlite_master WHERE tbl_name='cards'"
                                 " AND type IN ('index','trigger') AND sql IS NOT NULL").fetchall()
            columns = ','.join('"' + r['name'].replace('"', '""') + '"'
                               for r in db.execute("PRAGMA table_info(cards)"))
            db.execute("CREATE TABLE _cards_platform " + sql[sql.index("("):])
            db.execute(f"INSERT INTO _cards_platform ({columns}) SELECT {columns} FROM cards")
            db.execute("DROP TABLE cards")
            db.execute("ALTER TABLE _cards_platform RENAME TO cards")
            for obj in objects:
                db.execute(obj[0])
        db.execute(index)
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    finally:
        db.execute(f"PRAGMA foreign_keys={foreign_keys}")


def dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def row_to_card(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    card = dict(row)
    for f in JSON_FIELDS:
        if card.get(f) is not None:
            card[f] = json.loads(card[f])
    for f in ("needs_review", "listing_gone", "price_override", "payment_confirmed", "auto_negotiate"):
        if f != "auto_negotiate" or card.get(f) is not None:  # NULL means no approval choice yet
            card[f] = bool(card.get(f))
    return card
