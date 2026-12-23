import pytest

from flipboard.codex import CodexError
from flipboard.decide import CodexDecider


class Runner:
    version = "codex:test:test"

    def __init__(self, raw):
        self.raw = raw

    async def run(self, prompt, schema):
        return self.raw


@pytest.mark.parametrize("raw", [
    [], "text", None, 1, True, {}, {"q": None}, {"q": []}, {"q": "yes"},
    {"q": {"choice": [], "probability": 0.5}},
    *({"q": {"choice": "yes", "probability": p}} for p in [True, None, "0.5", float("nan"),
                                                            float("inf"), -float("inf"), -0.1, 1.1, 10**400]),
    {"q": {"choice": "yes", "probability": 0.5, "extra": 1}},
    {"q": {"choice": "yes", "probability": 0.5}, "extra": {}},
])
async def test_invalid_response_shape_is_codex_error(raw):
    with pytest.raises(CodexError):
        await CodexDecider(Runner(raw)).choose_many({}, {"q": ["yes", "no"]})


@pytest.mark.parametrize("p", [0, 0.5, 1])
async def test_valid_response_probability(p):
    result = await CodexDecider(Runner({"q": {"choice": "yes", "probability": p}})).choose_many(
        {}, {"q": ["yes", "no"]}
    )
    assert result["q"].choice == "yes" and result["q"].confidence == p


async def test_cache_uses_digest_of_canonical_key(tmp_path):
    import hashlib
    import json

    from flipboard.db import connect
    from flipboard.decide import CachedDecider, StaticDecider

    db = connect(tmp_path / "cache.db")
    inner = StaticDecider({})
    cached = CachedDecider(inner, db)
    questions = {"q": ["yes", "no"], "r": ["a", "b"]}
    first = await cached.choose_many({}, questions, content_hash="listing")
    second = await cached.choose_many({}, dict(reversed(list(questions.items()))), content_hash="listing")
    assert first == second and inner.calls == 1
    key = db.execute("SELECT key FROM decisions_cache").fetchone()[0]
    canonical = json.dumps(["listing", questions, inner.version], sort_keys=True)
    assert key == hashlib.sha256(canonical.encode()).hexdigest()
    assert len(key) == 64
    await cached.choose_many({}, questions, content_hash="changed")
    await cached.choose_many({}, {"q": ["no", "yes"], "r": ["a", "b"]}, content_hash="listing")
    inner.version = "static-v2"
    await cached.choose_many({}, questions, content_hash="listing")
    assert inner.calls == 4


def test_periodic_digest_prunes_only_expired_cache_rows(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from flipboard import worker
    from flipboard.board import Board

    class Clock(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 10, 25, 8)

    monkeypatch.setattr(worker, "datetime", Clock)
    board = Board(tmp_path / "cache.db")
    for key, age in [("expired", timedelta(days=14, seconds=1)), ("boundary", timedelta(days=14)),
                     ("recent", timedelta(days=1))]:
        board.db.execute("INSERT INTO decisions_cache VALUES (?, '{}', ?)",
                         (key, (Clock.now() - age).isoformat(timespec="seconds")))
    w = worker.Worker(board, None, SimpleNamespace(version="test"), None)
    w.digest()  # maintenance also runs before the digest's 9am reporting window
    w.digest()
    assert {r[0] for r in board.db.execute("SELECT key FROM decisions_cache")} == {"boundary", "recent"}
