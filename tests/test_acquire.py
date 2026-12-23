import pytest

import flipboard.acquire as acquire_mod
from flipboard.acquire import Acquirer
from flipboard.board import Board
from flipboard.decide import CachedDecider, StaticDecider
from flipboard.sections import get_section
from flipboard.valuation import clean_prices, match_comparables, value
from skelbiu_mcp.store import Store


class FakeClient:
    def __init__(self):
        self.urls = []

    async def get(self, url):
        self.urls.append(url)

        class P:
            html = "<html></html>"

        return P()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    board = Board(path)
    store = Store(path)
    # 10 comparable iPhone 13 128GB asks around 400 €, plus noise that must not match.
    for i, price in enumerate([380, 390, 395, 400, 400, 405, 410, 420, 430, 440]):
        store.upsert_listing({"id": 1000 + i, "url": f"u{i}", "title": "iPhone 13 128GB", "price": price})
    store.upsert_listing({"id": 2000, "url": "x", "title": "iPhone 13 128GB dalims, neveikia", "price": 90})
    store.upsert_listing({"id": 2001, "url": "x", "title": "iPhone 13 Pro 128GB", "price": 600})
    store.upsert_listing({"id": 2002, "url": "x", "title": "iPhone 13 256GB", "price": 480})
    detail = {"status": "active", "title": "iPhone 13 128GB", "price": 300, "description": "Baterija 88%. Veikia.",
              "params": {}, "photos": ["p1"], "location": "Vilnius"}  # fmt: skip
    monkeypatch.setattr(acquire_mod, "parse_detail", lambda html, url: dict(detail))

    def make(answers=None):
        dec = StaticDecider({"model": ("iPhone 13", 0.97), **(answers or {})})
        acq = Acquirer(board, FakeClient(), CachedDecider(dec, board.db), store)
        return acq, dec

    return board, store, make, detail


def add_card(board, store, price=300, title="iPhone 13 128GB", lid=1):
    item = {"id": lid, "url": f"https://www.skelbiu.lt/skelbimai/{lid}.html", "title": title, "price": price}
    store.upsert_listing(item)
    return board.create_card("tech", item)[0]["id"]


def test_unknown_storage_assumes_cheapest_variant():
    from flipboard.valuation import match_comparables

    s = get_section("tech")
    listings = [{"id": i, "title": f"iPhone 13 {gb}GB", "price": p} for i, (gb, p) in
                enumerate([(128, 200), (128, 210), (256, 260), (256, 270)])]  # fmt: skip
    listings.append({"id": 9, "title": "Dėklas iPhone 13", "price": 15})
    listings.append({"id": 10, "title": "iPhone 13 128GB baterija 88% + 5 dėkliukai", "price": 205})
    comps = match_comparables(s, {"model": "iPhone 13", "storage_gb": None}, listings)
    assert sorted(c["price"] for c in comps) == [200, 205, 210]


def test_valuation_percentiles():
    s = get_section("tech")
    v = value(s, {"model": "iPhone 13"}, 300, [380, 390, 395, 400, 400, 405, 410, 420, 430, 440])
    assert v["comps_n"] == 10
    assert 395 <= v["target_price"] <= 400  # P35
    assert v["quick_sale_price"] < v["target_price"]
    assert v["profit_est"] == round(v["target_price"] - 300 - v["costs_est"], 2)
    assert clean_prices([1, 400, 410, 420, 5000]) == [400, 410, 420]


async def test_good_deal_becomes_candidate(setup):
    board, store, make, _ = setup
    acq, dec = make()
    cid = add_card(board, store)
    out = await acq.evaluate(cid)
    card = board.get(cid)
    assert out.startswith("candidate"), out
    assert card["stage"] == "candidate"
    assert card["comps_n"] == 10  # broken / Pro / 256GB listings excluded
    assert card["facts"]["battery_pct"] == 88
    assert card["profit_est"] > 20
    # Re-evaluating identical content hits the cache, not the model.
    board.move(cid, "archived", "human")
    cid2 = add_card(board, store, lid=2)
    await acq.evaluate(cid2)
    assert dec.calls == 1


async def test_overpriced_is_discarded_without_model_call(setup):
    board, store, make, _ = setup
    acq, dec = make()
    cid = add_card(board, store, price=420)
    out = await acq.evaluate(cid)
    assert out.startswith("discarded: profit"), out
    assert dec.calls == 0 and acq.client.urls == []


async def test_hard_flag_discards(setup):
    board, store, make, _ = setup
    acq, _ = make({"lock_status": ("locked", 0.93)})
    cid = add_card(board, store)
    out = await acq.evaluate(cid)
    assert "hard flag: locked" in out
    assert board.get(cid)["stage"] == "discarded"


async def test_uncertain_answer_goes_to_review(setup):
    board, store, make, _ = setup
    acq, _ = make({"lock_status": ("unlocked", 0.55)})
    cid = add_card(board, store)
    out = await acq.evaluate(cid)
    card = board.get(cid)
    assert out.startswith("needs review") and card["stage"] == "found" and card["needs_review"]
    assert "lock_status uncertain" in card["review_reason"]


async def test_model_mismatch_goes_to_review(setup):
    board, store, make, _ = setup
    acq, _ = make({"model": ("iPhone 13 Pro", 0.9)})
    cid = add_card(board, store)
    out = await acq.evaluate(cid)
    assert "model mismatch" in out


async def test_not_in_model_list_and_wanted_ads(setup):
    board, store, make, _ = setup
    acq, _ = make()
    c = add_card(board, store, title="Dėklas iPhone 13 Pro", lid=7)
    assert "accessory" in await acq.evaluate(c)
    a = add_card(board, store, title="Samsung Galaxy S21", lid=5)
    b = add_card(board, store, title="Perku iPhone 13", lid=6)
    assert "not a Tech model" in await acq.evaluate(a)
    assert "wanted" in await acq.evaluate(b)


def test_thinkpad_identity():
    from flipboard.extract import extract_identity

    s = get_section("thinkpad")
    f = extract_identity(s, "Lenovo Thinkpad T14 Gen2 I5 16gb 256ssd 14 Fh")
    assert (f["model"], f["ram_gb"]) == ("ThinkPad T14 Gen 2", 16)
    f = extract_identity(s, "Lenovo T14 g3 32GB 1TB")
    assert (f["model"], f["ram_gb"], f["storage_gb"]) == ("ThinkPad T14 Gen 3", 32, 1024)
    assert extract_identity(s, "Lenovo Carbon X1 6th i7 16gb 512gb")["model"] == "ThinkPad X1 Carbon Gen 6"
    assert extract_identity(s, "Lenovo thinkpad T490s i7-8/32gb/512nvme")["ram_gb"] == 32
    # No generation in the title: every generation is a candidate and the decider chooses.
    f = extract_identity(s, "Lenovo T14 i5 8gb")
    assert f["model"] is None and "ThinkPad T14 Gen 1" in f["model_candidates"]
    assert "ThinkPad T14s Gen 1" not in f["model_candidates"]


def test_thinkpad_comparables_never_have_more_ram():
    s = get_section("thinkpad")
    listings = [
        {"id": 1, "price": 250.0, "title": "Lenovo Thinkpad T14 Gen 2 i5 8gb 256gb"},
        {"id": 2, "price": 300.0, "title": "Lenovo Thinkpad T14 Gen 2 i5 16gb 512gb"},
        {"id": 3, "price": 380.0, "title": "Lenovo Thinkpad T14 Gen 2 i7 32gb 1tb"},
        {"id": 4, "price": 200.0, "title": "Lenovo Thinkpad T14 Gen 1 i5 16gb 256gb"},
    ]
    comps = match_comparables(s, {"model": "ThinkPad T14 Gen 2", "ram_gb": 16}, listings)
    assert sorted(c["id"] for c in comps) == [1, 2]


def test_codex_falls_back_when_model_unavailable(tmp_path):
    import asyncio
    import stat

    from flipboard.codex import CodexRunner

    fake = tmp_path / "codex"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in *gpt-6-luna*) echo "error: model gpt-6-luna is not available for your plan"; exit 1;; esac\n'
        'while [ "$1" != "-o" ]; do shift; done; echo \'{"ok": true}\' > "$2"\n'
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    r = CodexRunner(binary=str(fake))
    assert r.version == "codex:gpt-6-luna:max"
    assert asyncio.run(r.run("hi", {})) == {"ok": True}
    assert r.using_fallback and r.version == "codex:gpt-6.1-sol:low"


async def test_hot_deal_pings_discord_once(setup, monkeypatch):
    import json

    import httpx

    import flipboard.notify as notify_mod
    from flipboard import settings
    from flipboard.notify import Discord

    board, store, make, _ = setup
    acq, _ = make()
    cid = add_card(board, store)  # 300 € vs 420 € resale: +40 %
    await acq.evaluate(cid)
    rows = board.db.execute("SELECT * FROM outbox WHERE kind='hot_deal'").fetchall()
    assert len(rows) == 1 and rows[0]["card_id"] == cid
    p = json.loads(rows[0]["payload"])
    assert p["markup_pct"] >= 25 and p["url"].endswith("/1.html")

    settings.put(board.db, "discord_ping_user_id", "123456789")
    posted = []

    def handler(request):
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(notify_mod.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert await Discord("t", "c", "https://board").dispatch(board) == 1
    body = posted[0]
    assert body["content"].startswith("<@123456789> 🔥 Hot deal on Skelbiu")
    assert "https://board/card/" in body["content"] and body["allowed_mentions"]["users"] == ["123456789"]
    assert await Discord("t", "c", "https://board").dispatch(board) == 0  # sent once


async def test_hot_deal_respects_markup_setting(setup):
    from flipboard import settings

    board, store, make, _ = setup
    acq, _ = make()
    settings.put(board.db, "deal_alert_markup", "50")
    cid = add_card(board, store)  # candidate (+40 %), but below a 50 % bar
    assert (await acq.evaluate(cid)).startswith("candidate")
    assert board.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='hot_deal'").fetchone()[0] == 0


async def test_discord_buttons_approve_and_dismiss(setup, monkeypatch):
    import json

    import httpx

    from flipboard import settings
    from flipboard.discord_bot import DiscordBot
    from flipboard.notify import components

    board, store, make, _ = setup
    acq, _ = make()
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    cid = add_card(board, store)
    await acq.evaluate(cid)
    payload = json.loads(board.db.execute("SELECT payload FROM outbox WHERE kind='hot_deal'").fetchone()[0])
    shown = payload["approve"]
    assert shown["offer_cap"] and shown["first_message"]
    ids = [b.get("custom_id") for b in components("hot_deal", payload, "https://board")[0]["components"]]
    assert ids == [f"fb:approve:{cid}", f"fb:dismiss:{cid}", None]

    replies = []
    bot = DiscordBot(board, "t", "https://board")
    bot.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: replies.append(json.loads(r.content)) or httpx.Response(204)))
    bot.owners = {"1"}

    def click(action, user, card=cid):
        return {"type": 3, "id": "9", "token": "tok", "application_id": "app",
                "data": {"custom_id": f"fb:{action}:{card}"},
                "member": {"user": {"id": user}}, "message": {"content": "🔥 deal", "components": []}}

    await bot.handle(click("approve", "666"))  # a stranger changes nothing
    assert replies[-1]["data"]["flags"] == 64 and board.get(cid)["stage"] == "candidate"

    settings.put(board.db, "discord_ping_user_id", "42")
    await bot.handle(click("approve", "42"))
    card = board.get(cid)
    assert card["stage"] == "approved" and card["offer_cap"] == shown["offer_cap"]
    sent = board.db.execute("SELECT payload FROM outbox WHERE kind='seller_first_message'").fetchone()
    assert json.loads(sent[0])["text"] == shown["first_message"]  # exactly the text shown in Discord
    assert replies[-2]["type"] == 6 and "✅ Approved" in replies[-1]["content"]
    assert replies[-1]["components"][0]["components"][0]["style"] == 5  # only the link is left

    await bot.handle(click("dismiss", "1"))  # card moved on: no change
    assert board.get(cid)["stage"] == "approved" and "already **approved**" in replies[-1]["content"]

    cid2 = add_card(board, store, lid=2)
    await acq.evaluate(cid2)
    await bot.handle(click("dismiss", "1", cid2))  # the app owner may click too
    assert board.get(cid2)["stage"] == "discarded"


def _alive(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with open(f"/proc/{pid}/stat") as f:
        return f.read().rsplit(")", 1)[1].split()[0] != "Z"


async def test_codex_timeout_reaps_process_group(tmp_path, monkeypatch):
    import asyncio
    import stat

    import flipboard.codex as codex_mod
    from flipboard.codex import CodexRunner, CodexTimeout

    monkeypatch.setattr(codex_mod, "KILL_GRACE", 0.3)
    pidfile = tmp_path / "child.pid"
    fake = tmp_path / "codex"
    # a child that ignores SIGTERM and has its own grandchild, like a wedged node process
    fake.write_text(f"#!/bin/sh\ntrap '' TERM\n(trap '' TERM; sleep 60) &\necho $! > {pidfile}\nsleep 60\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    with pytest.raises(CodexTimeout):
        await CodexRunner(binary=str(fake), timeout=0.5).run("hi", {})
    await asyncio.sleep(0.1)
    assert not _alive(int(pidfile.read_text()))


async def test_codex_cancellation_reaps_process_group(tmp_path):
    import asyncio
    import stat

    from flipboard.codex import CodexRunner

    pidfile = tmp_path / "child.pid"
    fake = tmp_path / "codex"
    fake.write_text(f"#!/bin/sh\nsleep 60 &\necho $! > {pidfile}\nwait\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    task = asyncio.ensure_future(CodexRunner(binary=str(fake), timeout=30).run("hi", {}))
    for _ in range(50):
        await asyncio.sleep(0.1)
        if pidfile.exists() and pidfile.read_text().strip():
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert not _alive(int(pidfile.read_text()))


@pytest.mark.parametrize("raw", [[], "x", None, {"model": []}, {"model": {"choice": ["a"], "probability": 0.9}},
                                 {"model": {"choice": "iPhone 13", "probability": "high"}}])  # fmt: skip
async def test_wrong_shape_model_output_goes_to_review(setup, raw):
    from flipboard.decide import CodexDecider

    board, store, make, _ = setup

    class Runner:
        version = "codex:x:y"

        async def run(self, prompt, schema):
            return raw

    acq, _ = make()
    acq.decider = CachedDecider(CodexDecider(Runner()), board.db)
    cid = add_card(board, store)
    out = await acq.evaluate(cid)
    card = board.get(cid)
    assert out.startswith("needs review") and card["needs_review"] and card["eval_status"] == "review"


class FlakyDecider(StaticDecider):
    def __init__(self, err, fails=99):
        super().__init__({"model": ("iPhone 13", 0.97)})
        self.err, self.fails = err, fails

    async def choose_many(self, state, questions):
        if self.fails > 0:
            self.fails -= 1
            raise self.err
        return await super().choose_many(state, questions)


@pytest.mark.parametrize("err_name", ["RateLimited", "CodexTimeout", "ModelUnavailable"])
async def test_transient_codex_failure_leaves_card_pending(setup, err_name):
    from datetime import datetime

    import flipboard.codex as codex_mod

    board, store, make, _ = setup
    acq, _ = make()
    acq.decider = CachedDecider(FlakyDecider(getattr(codex_mod, err_name)("boom"), fails=1), board.db)
    cid = add_card(board, store)
    assert (await acq.evaluate(cid)).startswith("retry later")
    card = board.get(cid)
    assert card["eval_status"] == "pending" and not card["needs_review"] and card["eval_attempts"] == 1
    assert datetime.fromisoformat(card["eval_retry_at"]) > datetime.now()
    assert (await acq.evaluate(cid)).startswith("candidate")  # recovers


async def test_rate_limit_retry_waits_for_the_pause(setup):
    import time
    from datetime import datetime

    from flipboard.codex import RateLimited

    board, store, make, _ = setup
    acq, _ = make()
    acq.decider = CachedDecider(FlakyDecider(RateLimited("x", time.time() + 1800)), board.db)
    cid = add_card(board, store)
    await acq.evaluate(cid)
    assert (datetime.fromisoformat(board.get(cid)["eval_retry_at"]) - datetime.now()).total_seconds() > 1700


async def test_transient_failures_are_bounded(setup):
    from flipboard.codex import CodexTimeout

    board, store, make, _ = setup
    acq, _ = make()
    acq.decider = CachedDecider(FlakyDecider(CodexTimeout("slow")), board.db)
    cid = add_card(board, store)
    for _ in range(acquire_mod.EVAL_ATTEMPTS - 1):
        assert (await acq.evaluate(cid)).startswith("retry later")
    assert (await acq.evaluate(cid)).startswith("needs review")
    assert board.get(cid)["eval_status"] == "review"
    assert board.get(cid)["eval_attempts"] == acquire_mod.EVAL_ATTEMPTS
    assert board.get(cid)["eval_retry_at"] is None


async def test_evaluation_budget_pause_does_not_consume_retry_attempts(setup):
    board, store, make, _ = setup
    acq, dec = make()
    acq.decider = CachedDecider(dec, board.db, daily_budget=1)
    cid = add_card(board, store)
    await acq.evaluate(cid)
    # A second distinct listing content misses the cache after the daily budget was consumed.
    cid = add_card(board, store, lid=9)
    board.db.execute("DELETE FROM decisions_cache")
    before = board.get(cid)
    assert await acq.evaluate(cid) == "paused: budget"
    after = board.get(cid)
    assert after["eval_status"] == "pending" and not after["needs_review"]
    assert (after["eval_attempts"], after["eval_retry_at"]) == (before["eval_attempts"], before["eval_retry_at"])
    assert dec.calls == 1


async def test_transient_retry_backoff_is_exponential_and_worker_recovers(setup, monkeypatch):
    from datetime import datetime, timedelta
    from types import SimpleNamespace

    from flipboard import worker
    from flipboard.codex import CodexTimeout

    class Clock(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 10, 25, 21)

    monkeypatch.setattr(acquire_mod, "datetime", Clock)
    board, store, make, _ = setup
    acq, _ = make()
    inner = FlakyDecider(CodexTimeout("slow"), fails=2)
    acq.decider = CachedDecider(inner, board.db)
    cid = add_card(board, store)
    for attempt in [1, 2]:
        assert (await acq.evaluate(cid)).startswith("retry later")
        card = board.get(cid)
        expected = Clock.now() + timedelta(seconds=acquire_mod.EVAL_BACKOFF * 2 ** (attempt - 1))
        assert card["eval_retry_at"] == expected.isoformat(timespec="seconds")
    monkeypatch.setattr(worker, "now", lambda: card["eval_retry_at"])
    await worker.Worker(board, acq, SimpleNamespace(version="test"), None).evaluate_some()
    assert board.get(cid)["stage"] == "candidate" and inner.calls == 1


async def test_worker_skips_cards_waiting_for_retry(setup):
    from flipboard.codex import CodexTimeout
    from flipboard.worker import Worker

    board, store, make, _ = setup
    acq, _ = make()
    acq.decider = CachedDecider(FlakyDecider(CodexTimeout("slow")), board.db)
    cid = add_card(board, store)
    from types import SimpleNamespace

    w = Worker(board, acq, SimpleNamespace(version="codex:x:y"), None)
    await w.evaluate_some()
    await w.evaluate_some()  # still backing off: not evaluated again
    assert board.get(cid)["eval_attempts"] == 1


@pytest.mark.parametrize("point", ["fetch", "observation", "card", "event", "completion", "params"])
async def test_search_job_failure_persists_cause_and_releases_locks(setup, monkeypatch, point):
    import sqlite3
    from types import SimpleNamespace

    from flipboard.acquire import queue_search
    from flipboard.worker import Worker

    board, store, make, _ = setup
    acq, _ = make()
    jid = queue_search(board, "tech", {"keywords": "iphone 13"}, save_every_minutes=1)

    async def fetch(params, pages):
        if point == "fetch":
            raise sqlite3.OperationalError("injected fetch failure")
        return [{"id": 5, "url": "u", "title": "iPhone 13", "price": 100}]

    def observation(*args, **kwargs):
        store.db.execute("INSERT INTO price_history VALUES (5,100,'2026-01-01T00:00:00')")
        raise sqlite3.OperationalError("injected observation failure")

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError(f"injected {point} failure")

    monkeypatch.setattr(acq, "_fetch_search", fetch)
    if point == "observation":
        monkeypatch.setattr(store, "upsert_listing", observation)
        board.db.execute("PRAGMA busy_timeout=50")
    elif point == "card":
        monkeypatch.setattr(board, "create_card", fail)
    elif point == "event":
        monkeypatch.setattr(board, "event", fail)
    elif point == "completion":
        board.db.execute("CREATE TRIGGER fail_done BEFORE UPDATE ON search_jobs WHEN NEW.status='done'"
                         " BEGIN SELECT RAISE(ABORT, 'injected completion failure'); END")
    elif point == "params":
        board.db.execute("UPDATE search_jobs SET params='[' WHERE id=?", (jid,))
    with pytest.raises((sqlite3.Error, ValueError)):
        await acq.run_job(jid)
    job = board.db.execute("SELECT * FROM search_jobs WHERE id=?", (jid,)).fetchone()
    assert job["status"] == "failed" and job["finished_at"]
    assert ("JSONDecodeError" if point == "params" else f"injected {point} failure") in job["error"]
    assert not store.db.in_transaction and not board.db.in_transaction
    assert board.last_health("scan", "error") is not None
    board.db.execute("UPDATE saved_searches SET last_queued_at=NULL")
    Worker(board, acq, SimpleNamespace(version="test"), None).queue_saved_searches()
    assert board.db.execute("SELECT COUNT(*) FROM search_jobs WHERE status='queued'").fetchone()[0] == 1


@pytest.mark.parametrize("started,created,recover", [
    ("2026-10-25T20:00:00", "2026-10-25T19:00:00", True),
    (None, "2026-10-25T19:00:00", True),
    ("2026-10-25T20:50:00", "2026-10-25T19:00:00", False),
])
def test_saved_search_scheduler_recovers_abandoned_running_jobs(setup, monkeypatch, started, created, recover):
    from datetime import datetime
    from types import SimpleNamespace

    from flipboard import worker
    from flipboard.acquire import queue_search

    class Clock(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 10, 25, 21)

    monkeypatch.setattr(worker, "datetime", Clock)
    monkeypatch.setattr(worker, "now", lambda: Clock.now().isoformat(timespec="seconds"))
    board, _, make, _ = setup
    acq, _ = make()
    jid = queue_search(board, "tech", {"keywords": "iphone"}, save_every_minutes=1)
    board.db.execute("UPDATE saved_searches SET last_queued_at=NULL")
    board.db.execute("UPDATE search_jobs SET status='running', started_at=?, created_at=? WHERE id=?",
                     (started, created, jid))
    w = worker.Worker(board, acq, SimpleNamespace(version="test"), None)
    w.queue_saved_searches()
    w.queue_saved_searches()  # recovery and watch scheduling are idempotent
    job = board.db.execute("SELECT * FROM search_jobs WHERE id=?", (jid,)).fetchone()
    assert job["status"] == ("failed" if recover else "running")
    assert bool(job["finished_at"]) == recover
    if recover:
        assert "abandoned" in job["error"]
    assert board.db.execute("SELECT COUNT(*) FROM search_jobs WHERE status='queued'").fetchone()[0] == int(recover)


def add_vinted_card(board, store, monkeypatch, detail, price=300, lid=7):
    item = {"id": lid, "url": f"https://www.vinted.lt/items/{lid}-iphone", "title": "iPhone 13 128GB", "price": price,
            "platform": "vinted"}  # fmt: skip
    store.upsert_listing(item)

    async def get_item(url):
        return {**detail, "price": price}

    monkeypatch.setattr(acquire_mod.vinted, "get_item", get_item)
    return board.create_card("tech", item)[0]["id"]


async def test_too_good_to_be_true_margin_is_discarded(setup):
    board, store, make, detail = setup
    acq, _ = make()
    detail["price"] = 120  # ~400 € resale: profit is well over 150 % of the price
    cid = add_card(board, store, price=120)
    out = await acq.evaluate(cid)
    card = board.get(cid)
    assert card["stage"] == "discarded", out
    assert "possible scam" in card["discard_reason"] and "too good to be true" in card["discard_reason"]
    assert "too_good_to_be_true" in card["flags"]
    assert board.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='hot_deal'").fetchone()[0] == 0


async def test_too_good_to_be_true_respects_setting(setup):
    from flipboard import settings

    board, store, make, detail = setup
    acq, _ = make()
    settings.put(board.db, "scam_margin_pct", "0")
    detail["price"] = 120
    cid = add_card(board, store, price=120)
    assert (await acq.evaluate(cid)).startswith("candidate")


async def test_human_cannot_promote_a_scam_flagged_card(setup):
    from flipboard.stages import g_candidate

    board, store, make, detail = setup
    acq, _ = make()
    detail["price"] = 120
    cid = add_card(board, store, price=120)
    await acq.evaluate(cid)
    card = board.get(cid)  # e.g. after "re-evaluate" puts it back in found with its flags
    assert "hard flags: too_good_to_be_true" in g_candidate(card, get_section("tech"), "human")


async def test_vinted_off_platform_payment_is_discarded(setup, monkeypatch):
    board, store, make, detail = setup
    acq, dec = make()
    detail["description"] = "Veikia puikiai. Mokėjimas tik pavedimu, rašykit į WhatsApp."
    cid = add_vinted_card(board, store, monkeypatch, detail, price=250)
    out = await acq.evaluate(cid)
    card = board.get(cid)
    assert card["stage"] == "discarded", out
    assert "asks to pay outside Vinted" in card["discard_reason"]
    assert "off_platform_payment" in card["flags"]


async def test_vinted_decider_catches_off_platform_payment(setup, monkeypatch):
    board, store, make, detail = setup
    acq, _ = make({"off_platform_payment": ("yes", 0.9)})
    cid = add_vinted_card(board, store, monkeypatch, detail, price=250)
    out = await acq.evaluate(cid)
    assert board.get(cid)["stage"] == "discarded", out
    assert "asks to pay outside Vinted" in board.get(cid)["discard_reason"]


async def test_vinted_clean_listing_still_becomes_candidate(setup, monkeypatch):
    board, store, make, detail = setup
    acq, _ = make()
    cid = add_vinted_card(board, store, monkeypatch, detail, price=250)
    assert (await acq.evaluate(cid)).startswith("candidate")


@pytest.mark.parametrize("text, hit", [
    ("Mokėjimas tik pavedimu į sąskaitą", "pavedimu"),
    ("Pay via PayPal friends and family", "paypal"),
    ("Rašykite WhatsApp +370 600 00000", "whatsapp"),
    ("Galiu parduoti ne per Vinted, pigiau", "ne per vinted"),
    ("Atsiskaitymas grynais susitikus", "grynais"),
    ("Only through Vinted, no PayPal", None),
    ("Jokių pavedimų, tik per Vinted", None),
    ("iPhone 13, baterija 88%, siunčiu per Vinted", None),
])  # fmt: skip
def test_off_platform_payment_phrases(text, hit):
    from flipboard.vinted import off_platform_payment

    assert off_platform_payment(text) == hit
