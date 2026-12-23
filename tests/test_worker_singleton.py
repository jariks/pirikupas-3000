import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from flipboard.board import Board
from flipboard.worker import Worker


def worker(board):
    w = Worker(board, None, SimpleNamespace(version="fake", using_fallback=False), AsyncMock())
    w.resale, w.status = AsyncMock(), AsyncMock()
    return w


async def test_overlapping_worker_ticks_are_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("HEALTHCHECK_URL", raising=False)
    path = tmp_path / "worker.db"
    first, second = Board(path), Board(path)
    w1, w2 = worker(first), worker(second)
    entered, release = asyncio.Event(), asyncio.Event()

    async def pause():
        entered.set()
        await asyncio.wait_for(release.wait(), 2)

    w1.resale.prepare.side_effect = pause
    task = asyncio.create_task(w1.tick())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(RuntimeError, match="another worker"):
            await w2.tick()
    finally:
        release.set()
        await task
        first.db.close()
        second.db.close()


@pytest.mark.parametrize("once", [True, False])
def test_worker_cli_refuses_another_process(tmp_path, once):
    path = tmp_path / "worker.db"
    board = Board(path)
    code = """
import sys
from flipboard.board import Board
from flipboard.cli import main
from flipboard.worker import Worker
Worker.from_env = classmethod(lambda cls: cls(Board(sys.argv[1]), None, None, None))
main(['worker', *sys.argv[2:]])
"""
    try:
        with worker(board).singleton():
            result = subprocess.run([sys.executable, "-c", code, str(path), *(["--once"] if once else [])],
                                    capture_output=True, text=True, timeout=10, check=False,
                                    env={**os.environ, "PYTHONPATH": os.path.abspath("src")})
        assert result.returncode != 0
        assert "another worker" in result.stderr
    finally:
        board.db.close()


async def test_worker_loop_holds_lock_between_ticks_and_releases_on_cancel(tmp_path, monkeypatch):
    board = Board(tmp_path / "worker.db")
    first, second = worker(board), worker(board)
    idle = asyncio.Event()
    first.tick = AsyncMock(side_effect=lambda: idle.set())  # after the first tick the loop idles, holding the lock
    task = asyncio.create_task(first.run_forever())
    try:
        await asyncio.wait_for(idle.wait(), 2)
        with pytest.raises(RuntimeError, match="another worker"), second.singleton():
            pass
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    try:
        with second.singleton():
            pass
    finally:
        board.db.close()
