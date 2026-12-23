import sqlite3

import pytest

from flipboard.board import Board
from flipboard.db import connect


@pytest.mark.parametrize("platform", ["vinted", " VINTED "])
def test_same_listing_id_is_distinct_per_platform(tmp_path, platform):
    board = Board(tmp_path / "cards.db")
    listing = {"id": 111, "title": "iPhone 13", "url": "test", "price": 100}
    skelbiu, _ = board.create_card("tech", listing)
    vinted, created = board.create_card("tech", {**listing, "platform": platform})
    assert created and vinted["id"] != skelbiu["id"] and vinted["platform"] == "vinted"
    again, created = board.create_card("tech", {**listing, "platform": "vinted"})
    assert not created and again["id"] == vinted["id"]
    board.db.execute("UPDATE cards SET platform=NULL WHERE id=?", (skelbiu["id"],))
    again, created = board.create_card("tech", {**listing, "platform": " SKELBIU "})
    assert not created and again["id"] == skelbiu["id"]
    with pytest.raises(sqlite3.IntegrityError):
        board.db.execute("UPDATE cards SET platform='skelbiu' WHERE id=?", (vinted["id"],))


def test_legacy_platform_migration_preserves_schema_data_and_references(tmp_path):
    path = tmp_path / "legacy.db"
    db = sqlite3.connect(path, isolation_level=None)
    db.executescript("""
        CREATE TABLE cards (
            id INTEGER PRIMARY KEY, section TEXT NOT NULL, stage TEXT NOT NULL,
            source_listing_id INTEGER, platform TEXT, title TEXT DEFAULT 'untitled',
            UNIQUE(section, source_listing_id)
        );
        CREATE INDEX custom_title ON cards(title);
        CREATE TABLE dependent (card_id INTEGER REFERENCES cards(id) ON DELETE CASCADE);
        CREATE TABLE changes (card_id INTEGER);
        CREATE TRIGGER track_card AFTER UPDATE OF title ON cards
            BEGIN INSERT INTO changes VALUES (NEW.id); END;
        INSERT INTO cards VALUES (7, 'tech', 'found', 111, NULL, 'legacy');
        INSERT INTO dependent VALUES (7);
    """)
    db.close()
    db = connect(path)
    assert db.execute("SELECT title, platform FROM cards WHERE id=7").fetchone()[:] == ("legacy", None)
    assert db.execute("SELECT card_id FROM dependent").fetchone()[0] == 7
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.execute("INSERT INTO cards(section,stage,source_listing_id,platform) VALUES ('tech','found',111,'vinted')")
    assert db.execute("SELECT title FROM cards WHERE platform='vinted'").fetchone()[0] == "untitled"
    for platform in [None, "skelbiu", " SKELBIU ", ""]:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO cards(section,stage,source_listing_id,platform) VALUES ('tech','found',111,?)",
                       (platform,))
    db.execute("UPDATE cards SET title='changed' WHERE id=7")
    assert db.execute("SELECT card_id FROM changes").fetchone()[0] == 7
    assert "custom_title" in {r["name"] for r in db.execute("PRAGMA index_list(cards)")}
    schema = db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    version = db.execute("PRAGMA schema_version").fetchone()[0]
    db.close()
    db = connect(path)
    assert db.total_changes == 0
    assert db.execute("PRAGMA schema_version").fetchone()[0] == version
    assert db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall() == schema
    assert db.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 2


def test_failed_platform_migration_rolls_back_and_restores_foreign_keys():
    from flipboard.db import _migrate_card_keys

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO _cards_platform"):
                raise sqlite3.OperationalError("injected copy failure")
            return super().execute(sql, *args)

    db = sqlite3.connect(":memory:", isolation_level=None, factory=FailingConnection)
    db.row_factory = sqlite3.Row
    db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE cards(id INTEGER PRIMARY KEY, section TEXT, source_listing_id INTEGER, platform TEXT,
                           UNIQUE(section, source_listing_id));
        INSERT INTO cards VALUES (7,'tech',111,NULL);
    """)
    with pytest.raises(sqlite3.OperationalError, match="injected copy failure"):
        _migrate_card_keys(db)
    assert not db.in_transaction and db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("SELECT * FROM cards").fetchone()[:] == (7, "tech", 111, None)
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='_cards_platform'").fetchone()
    assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO cards VALUES (8,'tech',111,'vinted')")
