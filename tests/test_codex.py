import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

from flipboard import codex, status
from flipboard.board import Board


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


async def ready(pidfile):
    for _ in range(200):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text())
        await asyncio.sleep(0.01)
    raise AssertionError("fake subprocess did not start")


async def test_reap_descendant_after_parent_exits(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "KILL_GRACE", 0.1)
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "fake.py"
    script.write_text(
        "import signal, subprocess, time\n"
        "signal.signal(signal.SIGTERM, lambda *_: exit(0))\n"
        "child = subprocess.Popen(['sleep', '60'], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_IGN))\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    proc = await asyncio.create_subprocess_exec(sys.executable, str(script), stdout=asyncio.subprocess.PIPE,
                                                start_new_session=True)
    child = await ready(pidfile)
    try:
        with pytest.raises(TimeoutError):
            await codex.communicate_reaped(proc, None, 0.1)
        assert proc.returncode is not None
        for _ in range(30):
            if not alive(child):
                break
            await asyncio.sleep(0.01)
        assert not alive(child)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()


@pytest.mark.parametrize("cancel", [False, True])
async def test_codex_status_reaps_on_timeout_and_cancel(tmp_path, monkeypatch, cancel):
    pidfile = tmp_path / "child.pid"
    fake = tmp_path / "codex"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pidfile}\nwait\n")
    fake.chmod(0o700)
    spawn = asyncio.create_subprocess_exec
    processes = []

    async def fake_spawn(*args, **kwargs):
        assert args == ("codex", "login", "status")
        assert kwargs["start_new_session"]
        proc = await spawn(str(fake), **kwargs)
        processes.append(proc)
        return proc

    async def short_communicate(proc, data, timeout):
        return await codex.communicate_reaped(proc, data, 5 if cancel else 0.1)

    monkeypatch.setattr(status.shutil, "which", lambda _: str(fake))
    monkeypatch.setattr(status.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(status, "communicate_reaped", short_communicate)
    checker = status.StatusChecker(Board(tmp_path / "test.db"))
    task = asyncio.create_task(checker.codex())
    child = await ready(pidfile)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert result["status"] == "down" and "timed out" in result["detail"]
    assert processes[0].returncode is not None
    assert not alive(child)
