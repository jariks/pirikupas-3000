"""Online SQLite snapshots and private, rotating recovery archives."""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import subprocess
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)


def backup(
    db_path: Path, directory: Path, *, legacy_db: Path | None = None, media: Path | None = None,
    config_dir: Path = Path('/etc/flipboard'), daily: int = 14, weekly: int = 8, at: datetime | None = None,
) -> Path:
    """Snapshot each database separately; publish an archive only after all copies pass integrity_check."""
    if daily < 1 or weekly < 1:
        raise ValueError('backup retention counts must be positive')
    db_path, directory = db_path.absolute(), directory.absolute()
    legacy_db = legacy_db or Path.home() / '.local/share/marketplace-publishing/drafts.sqlite3'
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    with (directory / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _backup(db_path, directory, legacy_db, media, config_dir, daily, weekly, at or datetime.now())


def _backup(db_path, directory, legacy_db, media, config_dir, daily, weekly, at) -> Path:
    for folder in ('daily', 'weekly'):
        (directory / folder).mkdir(mode=0o700, exist_ok=True)
    result = directory / 'daily' / f'flipboard-{at:%Y-%m-%d}.tar.gz'
    with tempfile.TemporaryDirectory(prefix='.backup-', dir=directory) as tmp:
        staging = Path(tmp)
        databases = [db_path, db_path.parent / 'publishing.sqlite3', legacy_db]
        if override := os.environ.get('MARKETPLACE_PUBLISH_DB'):
            databases.append(Path(override))
        with tarfile.open(staging / 'archive.tar.gz', 'w:gz') as archive:
            for source in dict.fromkeys(p.absolute() for p in databases):
                if not source.exists() and source != db_path:
                    log.info('optional database absent: %s', source)
                    continue
                copy = staging / 'snapshot.db'
                with (
                    closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=30)) as src,
                    closing(sqlite3.connect(copy)) as dst,
                ):
                    src.backup(dst, pages=256)
                    if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                        raise sqlite3.DatabaseError(f'backup integrity check failed: {source}')
                copy.chmod(0o600)
                archive.add(copy, arcname=str(source.relative_to('/')))
                copy.unlink()
            files = [media or db_path.parent / 'media', config_dir / 'env', config_dir / 'secret.key',
                     db_path.parent / 'agent.token']
            for source in files:
                source = source.absolute()
                if source.exists():
                    archive.add(source, arcname=str(source.relative_to('/')))
        (staging / 'archive.tar.gz').chmod(0o600)
        os.replace(staging / 'archive.tar.gz', result)
        year, week, _ = at.isocalendar()
        weekly_path = directory / 'weekly' / f'flipboard-{year}-W{week:02}.tar.gz'
        if not weekly_path.exists():
            os.link(result, weekly_path)
    for folder, count in (('daily', daily), ('weekly', weekly)):
        for old in sorted((directory / folder).glob('flipboard-*.tar.gz'), reverse=True)[count:]:
            old.unlink()
    if target := os.environ.get('BACKUP_RSYNC_TARGET'):
        subprocess.run(['rsync', '-a', '--', str(directory) + '/', target], check=True, timeout=600)
    return result
