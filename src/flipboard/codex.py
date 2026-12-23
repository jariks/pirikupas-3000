"""One-shot, schema-constrained LLM calls through the Codex CLI (ChatGPT login).

Each call runs `codex exec --ephemeral` in an empty temp directory with a read-only sandbox, so it has no session,
no repo context and no tools worth using. The JSON schema is enforced by Codex and the result is validated again by
the caller. Calls are serialised through a semaphore because the subscription is rate limited.

The model comes from the board's settings when a database is given (primary, e.g. gpt-6-luna at max effort). If
Codex says the primary model is not available, the call is repeated once with the fallback model, and the fallback
is used for the next 6 hours.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import tempfile
import time
from pathlib import Path
from typing import Any


class CodexError(Exception):
    pass


class RateLimited(CodexError):
    def __init__(self, message: str = "", until: float = 0.0):
        super().__init__(message)
        self.until = until  # epoch seconds the runner stays paused until


_RATE_RX = re.compile(r"rate.?limit|usage limit|429|too many requests|quota", re.IGNORECASE)
_NO_MODEL_RX = re.compile(
    r"model\W.{0,60}(not found|not supported|does not exist|unavailable|not available|not allowed|no access)"
    r"|(unknown|invalid|unsupported) model",
    re.IGNORECASE,
)
FALLBACK_HOURS = 6


class ModelUnavailable(CodexError):
    pass


class CodexTimeout(CodexError):
    pass


TRANSIENT = (RateLimited, ModelUnavailable, CodexTimeout)  # worth retrying later, unlike invalid output


KILL_GRACE = 3.0  # seconds between SIGTERM and SIGKILL


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)  # the child leads its own process group, so grandchildren go too
    except (ProcessLookupError, PermissionError):
        pass


async def _reap_group(proc: asyncio.subprocess.Process) -> None:
    _signal_group(proc, signal.SIGTERM)
    drain = asyncio.create_task(proc.communicate())
    try:
        await asyncio.wait_for(asyncio.shield(drain), KILL_GRACE)
    except TimeoutError:
        pass
    finally:
        # The leader may exit before a descendant that ignores SIGTERM and has closed its pipes.
        _signal_group(proc, signal.SIGKILL)
    await drain


async def communicate_reaped(
    proc: asyncio.subprocess.Process, data: bytes | None, timeout: float
) -> tuple[bytes, int | None]:
    """Communicate with a new-session subprocess, reaping its group on timeout or cancellation."""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout)
        return out, proc.returncode
    except BaseException:
        cleanup = asyncio.create_task(_reap_group(proc))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                pass  # repeated cancellation must not interrupt cleanup
        cleanup.result()
        raise


class CodexRunner:
    def __init__(
        self,
        model: str | None = None,
        effort: str | None = None,
        concurrency: int | None = None,
        timeout: float | None = None,
        binary: str = "codex",
        db: Any = None,
    ):
        self._model, self._effort = model, effort  # fixed choice (tests, CLI); otherwise read from settings
        self.db = db
        self._timeout = timeout
        self.binary = binary
        self._sem = asyncio.Semaphore(concurrency or int(os.environ.get("FLIPBOARD_CODEX_CONCURRENCY", "1")))
        self.paused_until = 0.0
        self.fallback_until = 0.0
        self.fallback_reason: str | None = None

    def _setting(self, key: str) -> str:
        from . import settings

        if self.db is not None:
            return settings.get(self.db, key) or settings.DEFAULTS[key]
        return os.environ.get(f"FLIPBOARD_{key.upper()}") or settings.DEFAULTS[key]

    def _choice(self, fallback: bool) -> tuple[str, str]:
        if fallback:
            return self._setting("codex_fallback_model"), self._setting("codex_fallback_effort")
        return self._model or self._setting("codex_model"), self._effort or self._setting("codex_effort")

    @property
    def using_fallback(self) -> bool:
        return self._model is None and time.time() < self.fallback_until

    @property
    def model(self) -> str:
        return self._choice(self.using_fallback)[0]

    @property
    def effort(self) -> str:
        return self._choice(self.using_fallback)[1]

    @property
    def version(self) -> str:
        return f"codex:{self.model}:{self.effort}"

    async def run(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        if time.time() < self.paused_until:
            raise RateLimited(f"paused after a rate limit until {time.ctime(self.paused_until)}", self.paused_until)
        model, effort = self.model, self.effort
        try:
            return await self._run(prompt, schema, model, effort)
        except ModelUnavailable as e:
            if self._model is not None or self.using_fallback:
                raise
            self.fallback_until = time.time() + FALLBACK_HOURS * 3600
            self.fallback_reason = f"{model} unavailable: {str(e)[-200:]}"
            return await self._run(prompt, schema, self.model, self.effort)

    async def _run(self, prompt: str, schema: dict[str, Any], model: str, effort: str) -> dict[str, Any]:
        timeout = self._timeout or (600 if effort in ("xhigh", "max", "ultra") else 240)
        async with self._sem:
            with tempfile.TemporaryDirectory(prefix="flipboard-codex-") as tmp:
                d = Path(tmp)
                (d / "schema.json").write_text(json.dumps(schema))
                out = d / "result.json"
                proc = await asyncio.create_subprocess_exec(
                    self.binary, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                    "-C", str(d), "-m", model, "-c", f"model_reasoning_effort={effort}",
                    "--output-schema", str(d / "schema.json"), "-o", str(out), "-",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    cwd=d, start_new_session=True,
                )  # fmt: skip
                try:
                    stdout, returncode = await communicate_reaped(proc, prompt.encode(), timeout)
                except TimeoutError:
                    raise CodexTimeout(f"codex timed out after {timeout}s") from None
                log = stdout.decode(errors="replace")
                if returncode != 0 or not out.exists():
                    if _RATE_RX.search(log):
                        self.paused_until = time.time() + 30 * 60
                        raise RateLimited(log[-500:], self.paused_until)
                    if _NO_MODEL_RX.search(log):
                        raise ModelUnavailable(log[-500:])
                    raise CodexError(f"codex exited {returncode}: {log[-500:]}")
                text = out.read_text().strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise CodexError(f"codex returned invalid JSON: {text[:300]}") from e
