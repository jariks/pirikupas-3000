import sqlite3
import tarfile
import threading
from datetime import datetime, timedelta

import pytest

from flipboard.backup import backup


def make_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE pairs (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER)')
    db.execute('INSERT INTO pairs VALUES (1, 0, 0)')
    return db


def test_backup_online_wal_with_concurrent_writer(tmp_path):
    data = tmp_path / 'data'
    db = make_db(data / 'flipboard.db')
    legacy = tmp_path / 'legacy/drafts.sqlite3'
    make_db(legacy).close()
    make_db(data / 'publishing.sqlite3').close()
    (data / 'media').mkdir()
    (data / 'media/photo.jpg').write_bytes(b'photo')
    config = tmp_path / 'config'
    config.mkdir()
    (config / 'secret.key').write_text('key')
    stop = threading.Event()
    writing = threading.Event()

    def writer():
        conn = sqlite3.connect(data / 'flipboard.db', isolation_level=None)
        try:
            while not stop.is_set():
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('UPDATE pairs SET a=a+1')
                conn.execute('UPDATE pairs SET b=b+1')
                conn.execute('COMMIT')
                writing.set()
        finally:
            conn.close()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert writing.wait(5)
        archive = backup(data / 'flipboard.db', tmp_path / 'backups', legacy_db=legacy, config_dir=config)
    finally:
        stop.set()
        thread.join(5)
        db.close()
    assert not thread.is_alive()
    with tarfile.open(archive) as tar:
        tar.extractall(tmp_path / 'restore', filter='data')
    for source in (data / 'flipboard.db', data / 'publishing.sqlite3', legacy):
        copy = tmp_path / 'restore' / source.relative_to('/')
        with sqlite3.connect(copy) as conn:
            assert conn.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
            a, b = conn.execute('SELECT a,b FROM pairs').fetchone()
            assert a == b
    assert (tmp_path / 'restore' / (data / 'media/photo.jpg').relative_to('/')).read_bytes() == b'photo'
    assert (tmp_path / 'restore' / (config / 'secret.key').relative_to('/')).read_text() == 'key'
    assert archive.stat().st_mode & 0o077 == 0


def test_backup_rotation_keeps_daily_and_weekly_generations(tmp_path):
    path = tmp_path / 'data/flipboard.db'
    make_db(path).close()
    dest = tmp_path / 'backups'
    for day in range(80):
        backup(path, dest, legacy_db=tmp_path / 'absent', config_dir=tmp_path / 'absent',
               at=datetime(2026, 1, 1) + timedelta(days=day))
    assert len(list((dest / 'daily').glob('*.tar.gz'))) == 14
    assert len(list((dest / 'weekly').glob('*.tar.gz'))) == 8
    assert (dest / 'daily/flipboard-2026-03-21.tar.gz').exists()
    # Re-running in the same day does not consume another retention slot.
    backup(path, dest, legacy_db=tmp_path / 'absent', config_dir=tmp_path / 'absent', at=datetime(2026, 3, 21))
    assert len(list((dest / 'daily').glob('*.tar.gz'))) == 14


def test_backup_failure_keeps_previous_archive(tmp_path):
    path = tmp_path / 'data/flipboard.db'
    make_db(path).close()
    dest = tmp_path / 'backups'
    archive = backup(path, dest, legacy_db=tmp_path / 'absent', config_dir=tmp_path / 'absent')
    original = archive.read_bytes()
    path.write_bytes(b'not sqlite')
    with pytest.raises(sqlite3.DatabaseError):
        backup(path, dest, legacy_db=tmp_path / 'absent', config_dir=tmp_path / 'absent')
    assert archive.read_bytes() == original
    assert not list(dest.glob('.backup-*'))
