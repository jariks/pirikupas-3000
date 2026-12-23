from datetime import datetime, timedelta

import pytest

import flipboard.board as board_module
from flipboard import status
from flipboard.board import Board


@pytest.fixture
def clock_board(tmp_path, monkeypatch):
    fixed = datetime(2026, 10, 25, 21)
    monkeypatch.setattr(board_module, "now", lambda: fixed.isoformat(timespec="seconds"))
    monkeypatch.setattr(status, "now", lambda: fixed.isoformat(timespec="seconds"))
    board = Board(tmp_path / "health.db")

    def sql_datetime(*args):
        assert args[:2] == ("now", "localtime")
        delta = {"-1 day": timedelta(days=1), "-1 hour": timedelta(hours=1)}[args[2]]
        return (fixed - delta).isoformat(sep=" ", timespec="seconds")

    board.db.create_function("datetime", -1, sql_datetime)
    return board, fixed


def test_health_summary_uses_exact_24_hour_window(clock_board):
    board, fixed = clock_board
    for age in [timedelta(hours=44), timedelta(days=1, seconds=1), timedelta(days=1), timedelta(minutes=10)]:
        at = (fixed - age).isoformat(timespec="seconds")
        for kind, level in [("scan", "error"), ("parse", "error"), ("decision", "error"), ("worker", "alert")]:
            board.db.execute("INSERT INTO health_events(at, kind, level, message) VALUES (?,?,?,?)",
                             (at, kind, level, str(age)))
    summary = board.health_summary()
    assert summary["parse_errors_24h"] == 4
    assert summary["decision_failures_24h"] == 2
    assert len(summary["alerts_24h"]) == 2


@pytest.mark.parametrize("recent,expected", [(2, "ok"), (3, "warn")])
async def test_codex_status_uses_exact_hour_window(clock_board, monkeypatch, recent, expected):
    board, fixed = clock_board
    for age in [timedelta(hours=20), timedelta(hours=2), timedelta(hours=1, seconds=1),
                *([timedelta(hours=1)] * recent)]:
        board.db.execute("INSERT INTO health_events(at,kind,level) VALUES (?,'decision','error')",
                         ((fixed - age).isoformat(timespec="seconds"),))

    async def spawn(*args, **kwargs):
        return object()

    async def logged_in(*args):
        return b"Logged in", 0

    monkeypatch.setattr(status.shutil, "which", lambda _: "codex")
    monkeypatch.setattr(status.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(status, "communicate_reaped", logged_in)
    result = await status.StatusChecker(board).codex()
    assert result["status"] == expected
    if recent == 3:
        assert "3 failed calls" in result["detail"]
