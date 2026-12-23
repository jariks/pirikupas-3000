import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

import flipboard.worker as worker_mod
from flipboard.board import Board
from flipboard.worker import Worker


@pytest.fixture
def worker(tmp_path, monkeypatch):
    board = Board(tmp_path / 'board.db')
    runner = SimpleNamespace(version='fake', using_fallback=False, fallback_reason=None)
    w = Worker(board, None, runner, SimpleNamespace(dispatch=AsyncMock()))
    w.resale = SimpleNamespace(prepare=AsyncMock(), publish=AsyncMock(), paraphrase=AsyncMock())
    w.status = SimpleNamespace(run=AsyncMock())
    for name in ('queue_saved_searches', 'advance', 'propose_repricing', 'digest'):
        monkeypatch.setattr(w, name, lambda: None)
    for name in ('run_one_job', 'evaluate_some', 'draft_prepared'):
        monkeypatch.setattr(w, name, AsyncMock())
    monkeypatch.delenv('HEALTHCHECK_URL', raising=False)
    monkeypatch.delenv('NOTIFY_SOCKET', raising=False)
    yield w
    board.db.close()


async def test_failed_step_still_pings_monitor_and_watchdog(worker, monkeypatch, tmp_path):
    """A failing integration (Chrome, Vinted, Codex) is alerted on the board; restarting the worker can't fix it."""
    pings = []
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: pings.append(request) or httpx.Response(200))
    monkeypatch.setattr(worker_mod.httpx, 'AsyncClient', lambda **kw: real_client(transport=transport, **kw))
    monkeypatch.setenv('HEALTHCHECK_URL', 'https://monitor.invalid/ping')
    path = str(tmp_path / 'notify.sock')
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind(path)
        listener.settimeout(0.05)
        monkeypatch.setenv('NOTIFY_SOCKET', path)
        worker.run_one_job.side_effect = RuntimeError('failed scan')
        await worker.tick()
        assert listener.recv(128) == b'WATCHDOG=1'
        assert len(pings) == 1
        # The HTTP heartbeat is throttled to 10 minutes; the watchdog is fed every completed tick.
        await worker.tick()
        assert listener.recv(128) == b'WATCHDOG=1'
        assert len(pings) == 1


async def test_watchdog_does_not_depend_on_external_monitor(worker, monkeypatch, tmp_path):
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    monkeypatch.setattr(worker_mod.httpx, 'AsyncClient', lambda **kw: real_client(transport=transport, **kw))
    monkeypatch.setenv('HEALTHCHECK_URL', 'https://monitor.invalid/ping')
    path = str(tmp_path / 'notify.sock')
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
        listener.bind(path)
        listener.settimeout(0.05)
        monkeypatch.setenv('NOTIFY_SOCKET', path)
        await worker.tick()
        assert listener.recv(128) == b'WATCHDOG=1'


async def test_http_heartbeat_failure_is_retried_on_next_tick(worker, monkeypatch):
    real_client = httpx.AsyncClient
    codes = iter((503, 200))
    monkeypatch.setenv('HEALTHCHECK_URL', 'https://monitor.invalid/ping')
    transport = httpx.MockTransport(lambda request: httpx.Response(next(codes)))
    monkeypatch.setattr(worker_mod.httpx, 'AsyncClient', lambda **kw: real_client(transport=transport, **kw))
    await worker.tick()
    assert worker.last_heartbeat == worker_mod.datetime.min
    await worker.tick()
    assert worker.last_heartbeat != worker_mod.datetime.min


async def test_sigterm_finishes_current_step_without_starting_send(worker, monkeypatch):
    import asyncio
    import signal

    handlers = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, 'add_signal_handler', lambda sig, callback: handlers.update({sig: callback}))
    monkeypatch.setattr(loop, 'remove_signal_handler', lambda sig: handlers.pop(sig, None))
    finished = []

    async def prepare():
        handlers[signal.SIGTERM]()
        await asyncio.sleep(0)
        finished.append(True)

    worker.resale.prepare.side_effect = prepare
    await asyncio.wait_for(worker.run_forever(), 1)
    assert finished == [True]
    worker.resale.publish.assert_not_awaited()
    worker.discord.dispatch.assert_not_awaited()
    assert handlers == {}


async def test_stop_wakes_idle_worker(worker, monkeypatch):
    import asyncio
    import signal

    handlers = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, 'add_signal_handler', lambda sig, callback: handlers.update({sig: callback}))
    monkeypatch.setattr(loop, 'remove_signal_handler', lambda sig: handlers.pop(sig, None))
    monkeypatch.setattr(worker_mod, 'TICK_SECONDS', 1000)
    tick_done = asyncio.Event()

    async def tick():
        tick_done.set()

    monkeypatch.setattr(worker, 'tick', tick)
    task = asyncio.create_task(worker.run_forever())
    await tick_done.wait()
    handlers[signal.SIGTERM]()
    await asyncio.wait_for(task, 1)


def test_worker_once_runs_one_tick_without_loop(monkeypatch):
    from flipboard.cli import main

    w = SimpleNamespace(tick=AsyncMock(), run_forever=AsyncMock())
    monkeypatch.setattr(Worker, 'from_env', lambda: w)
    main(['worker', '--once'])
    w.tick.assert_awaited_once()
    w.run_forever.assert_not_awaited()
