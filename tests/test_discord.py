import asyncio
import json
import threading
from time import monotonic

import httpx
import pytest

from flipboard import approval, discord_bot, notify, settings
from flipboard.board import Board
from flipboard.chat import CHAT_KINDS
from flipboard.discord_bot import DiscordBot
from flipboard.notify import MAX_ATTEMPTS, Discord


@pytest.fixture
def board(tmp_path):
    b = Board(tmp_path / "discord.db")
    yield b
    b.db.close()


@pytest.fixture
def clock(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(notify, "time", lambda: clock[0], raising=False)
    return clock


@pytest.fixture
def rest(monkeypatch):
    real = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(notify.httpx, "AsyncClient",
                            lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    return install


def row(board, key="alert"):
    return dict(board.db.execute("SELECT * FROM outbox WHERE idempotency_key=?", (key,)).fetchone())


@pytest.mark.parametrize("headers,body,wait", [
    ({}, {"retry_after": 60.5}, 60.5),
    ({"X-RateLimit-Reset-After": "80"}, {}, 80),
    ({"Retry-After": "70"}, {}, 70),
    ({"X-RateLimit-Reset-After": "80"}, {"retry_after": 60.5}, 80),
])
async def test_rate_limit_waits_without_spending_attempts(board, rest, clock, headers, body, wait):
    board.enqueue("digest", {}, "alert")
    calls = []
    status = [429]

    def respond(request):
        calls.append(request)
        return httpx.Response(status[0], headers=headers, json=body)

    rest(respond)
    discord = Discord("fake", "channel", "https://board")
    for _ in range(MAX_ATTEMPTS + 2):
        assert await discord.dispatch(board) == 0
        assert row(board)["attempts"] == 0
        clock[0] += wait
    status[0] = 200
    # The rate-limit deadline also survives a worker restart.
    restarted = Discord("fake", "channel", "https://board")
    clock[0] -= 0.1
    assert await restarted.dispatch(board) == 0
    assert len(calls) == MAX_ATTEMPTS + 2
    clock[0] += 0.1
    assert await restarted.dispatch(board) == 1
    assert row(board)["status"] == "sent" and row(board)["last_error"] is None


async def test_rate_limit_pauses_other_discord_alerts(board, rest, clock):
    board.enqueue("digest", {}, "alert")
    board.enqueue("digest", {}, "later")
    calls = []
    rest(lambda r: calls.append(r) or httpx.Response(429, json={"retry_after": 60}))
    discord = Discord("fake", "channel")
    await discord.dispatch(board)
    clock[0] += 20
    await Discord("fake", "channel").dispatch(board)
    assert len(calls) == 1
    assert row(board, "later")["attempts"] == 0


@pytest.mark.parametrize("failure", ["server", "network"])
async def test_transient_errors_back_off_and_eventually_fail(board, rest, clock, failure):
    board.enqueue("digest", {}, "alert")
    calls = []

    def respond(request):
        calls.append(request)
        if failure == "network":
            raise httpx.ReadTimeout("Discord timed out", request=request)
        return httpx.Response(503, json={})

    rest(respond)
    discord = Discord("fake", "channel")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        await discord.dispatch(board)
        assert row(board)["attempts"] == attempt
        if attempt < MAX_ATTEMPTS:
            assert row(board)["status"] == ("uncertain" if failure == "network" else "pending")
            before = len(calls)
            clock[0] += 20 * 2 ** (attempt - 1) - 0.1
            assert await discord.dispatch(board) == 0
            assert len(calls) == before
            clock[0] += 0.1
    assert row(board)["status"] == "failed" and row(board)["last_error"]
    clock[0] += 10000
    await discord.dispatch(board)
    assert len(calls) == MAX_ATTEMPTS


async def test_uncertain_discord_delivery_is_verified_before_retry(board, rest, clock):
    board.enqueue("digest", {}, "alert")
    calls = []

    def respond(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("may have posted", request=request)
        return httpx.Response(200, json=[{"nonce": notify._nonce("alert")}])

    rest(respond)
    discord = Discord("fake", "channel")
    await discord.dispatch(board)
    clock[0] += 20
    await discord.dispatch(board)
    assert row(board)["status"] == "sent" and calls == ["POST", "GET"]


async def test_old_exhausted_discord_rows_fail_but_seller_rows_are_untouched(board, rest, clock):
    for kind in ("digest", *CHAT_KINDS):
        for status in ("pending", "uncertain"):
            key = f"{kind}:{status}"
            board.enqueue(kind, {}, key)
            board.db.execute("UPDATE outbox SET attempts=?, status=? WHERE idempotency_key=?",
                             (MAX_ATTEMPTS, status, key))
    calls = []
    rest(lambda r: calls.append(r) or httpx.Response(200, json={}))
    await Discord("fake", "channel").dispatch(board)
    for kind in CHAT_KINDS:
        for status in ("pending", "uncertain"):
            assert row(board, f"{kind}:{status}")["status"] == status
            assert row(board, f"{kind}:{status}")["attempts"] == MAX_ATTEMPTS
        board.enqueue(kind, {}, f"{kind}:fresh")
    await Discord("fake", "channel").dispatch(board)
    assert not calls
    assert all(row(board, f"digest:{s}")["status"] == "failed" for s in ("pending", "uncertain"))
    assert all(row(board, f"{k}:fresh")["attempts"] == 0 for k in CHAT_KINDS)


async def test_permanent_discord_http_error_is_visible(board, rest, clock):
    board.enqueue("digest", {}, "alert")
    rest(lambda r: httpx.Response(403, json={"message": "Missing Permissions"}))
    await Discord("fake", "channel").dispatch(board)
    assert row(board)["status"] == "failed" and "403" in row(board)["last_error"]



@pytest.mark.parametrize("payload", [
    {"card_id": 1, "title": "Phone", "price": None, "intent": "offer", "floor": None},
    "invalid JSON",
])
async def test_render_failure_fails_only_that_row(board, rest, payload):
    board.enqueue("buyer_offer", {}, "alert")
    board.db.execute("UPDATE outbox SET payload=? WHERE idempotency_key='alert'",
                     (json.dumps(payload) if isinstance(payload, dict) else payload,))
    board.enqueue("digest", {}, "later")
    posted = []
    rest(lambda r: posted.append(json.loads(r.content)) or httpx.Response(200, json={}))
    assert await Discord("fake", "channel").dispatch(board) == 1
    assert row(board)["status"] == "failed"
    assert ("TypeError" if isinstance(payload, dict) else "JSONDecodeError") in row(board)["last_error"]
    assert row(board, "later")["status"] == "sent" and len(posted) == 1


def candidate_alert(board):
    card, _ = board.create_card("tech", {"id": 111, "url": "https://www.skelbiu.lt/skelbimai/phone-111.html",
                                         "title": "iPhone 13", "price": 300})
    card = board.move(card["id"], "candidate", "code", {
        "facts": {"model": "iPhone 13"}, "facts_confidence": 0.95, "flags": [], "comps_n": 9,
        "target_price": 420, "costs_est": 7, "profit_est": 113,
    })
    defaults = approval.defaults(board, card)
    shown = {k: defaults.get(k, card.get(k)) for k in ("offer_cap", "total_cap", "first_message", "auto_negotiate")}
    board.enqueue("hot_deal", {"card_id": card["id"], "ask_price": card["ask_price"], "approve": shown},
                  f"hot_deal:{card['id']}", card["id"])
    return card["id"], shown


@pytest.fixture
async def bot(board, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    b = DiscordBot(board, "fake", "https://board")
    b.owners = {"1"}
    yield b
    await b.http.aclose()


def click(card_id, action="approve"):
    return {"type": 3, "id": "interaction", "token": "fake-token", "application_id": "app",
            "member": {"user": {"id": "1"}}, "data": {"custom_id": f"fb:{action}:{card_id}"},
            "message": {"content": "Original alert", "components": [{"type": 1, "components": []}]}}


@pytest.mark.parametrize("changed", [
    {"offer_cap": 120}, {"total_cap": 120}, {"first_message": "An edited message"},
    {"auto_negotiate": True}, {"ask_price": 290}, {"stage": "discarded"},
])
async def test_stale_discord_approval_refuses_without_any_changes(board, bot, changed):
    cid, _ = candidate_alert(board)
    if "stage" in changed:
        board.move(cid, changed["stage"], "human", {"discard_reason": "owner dismissed"})
    else:
        board.update(cid, changed, "code" if "ask_price" in changed else "human")
    before = list(board.db.iterdump())
    assert "Card changed since this alert" in bot.act("approve", cid, "1")
    assert list(board.db.iterdump()) == before


async def test_stale_discord_approval_is_ephemeral(board, bot):
    cid, _ = candidate_alert(board)
    board.update(cid, {"offer_cap": 120, "total_cap": 120}, "human")
    replies = []
    await bot.http.aclose()
    bot.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: replies.append(json.loads(r.content)) or httpx.Response(204)))
    await bot.handle(click(cid))
    assert replies == [{"type": 6}, {"content": "⚠️ Card changed since this alert — open the card.",
                                    "flags": 64, "allowed_mentions": {"parse": []}}]
    assert board.get(cid)["stage"] == "candidate" and board.get(cid)["offer_cap"] == 120


async def test_current_discord_approval_queues_the_shown_message_once(board, bot):
    cid, shown = candidate_alert(board)
    assert bot.act("approve", cid, "1").startswith("✅ Approved")
    assert board.get(cid)["offer_cap"] == shown["offer_cap"]
    assert "Card changed since this alert" in bot.act("approve", cid, "1")
    messages = board.db.execute("SELECT * FROM outbox WHERE kind='seller_first_message'").fetchall()
    assert len(messages) == 1 and json.loads(messages[0]["payload"])["text"] == shown["first_message"]


async def test_discord_approval_rechecks_after_waiting_for_a_writer(board, bot, tmp_path):
    cid, _ = candidate_alert(board)
    other = Board(tmp_path / "discord.db")
    waiting = threading.Event()
    board.db.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
    other.db.execute("BEGIN IMMEDIATE")
    other.db.execute("UPDATE cards SET offer_cap=120, total_cap=120 WHERE id=?", (cid,))
    action = asyncio.create_task(asyncio.to_thread(bot.act, "approve", cid, "1"))
    try:
        assert await asyncio.to_thread(waiting.wait, 2)
    finally:
        other.db.execute("COMMIT")
        other.db.close()
    assert "Card changed since this alert" in await action
    assert board.get(cid)["offer_cap"] == 120 and board.get(cid)["stage"] == "candidate"
    assert not board.db.execute("SELECT 1 FROM outbox WHERE kind='seller_first_message'").fetchone()


async def test_interaction_is_deferred_before_a_slow_database_write(board, bot, tmp_path):
    cid, _ = candidate_alert(board)
    other = Board(tmp_path / "discord.db")
    assert board.db.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    other.db.execute("BEGIN IMMEDIATE")
    calls = []
    await bot.http.aclose()
    bot.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: calls.append((monotonic(), r.method, r.url.path, json.loads(r.content))) or httpx.Response(204)))
    started = monotonic()
    task = asyncio.create_task(bot.handle(click(cid, "dismiss")))
    try:
        await asyncio.sleep(3.1)
        assert not task.done()  # the real SQLite lock wait exceeds Discord's 3-second acknowledgement window
        assert calls and calls[0][0] - started < 3
        assert calls[0][1:] == ("POST", "/api/v10/interactions/interaction/fake-token/callback", {"type": 6})
    finally:
        other.db.execute("ROLLBACK")
        other.db.close()
        await task
    assert board.get(cid)["stage"] == "discarded"
    assert calls[-1][1:3] == ("PATCH", "/api/v10/webhooks/app/fake-token/messages/@original")
    assert "Dismissed" in calls[-1][3]["content"]


async def test_failed_interaction_deferral_does_not_apply_the_action(board, bot):
    cid, _ = candidate_alert(board)
    await bot.http.aclose()
    bot.http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404, json={})))
    with pytest.raises(httpx.HTTPStatusError):
        await bot.handle(click(cid, "dismiss"))
    assert board.get(cid)["stage"] == "candidate"


@pytest.mark.parametrize("long_field", ["title", "first_message"])
async def test_long_alert_truncates_body_and_keeps_board_link(board, rest, long_field):
    payload = {"card_id": 123, "title": "Phone", "ask_price": 200, "buy_price": 200,
               "approve": {"offer_cap": 200, "total_cap": 210, "first_message": "Hello"}}
    if long_field == "title":
        payload["title"] = "x" * 2500
    else:
        payload["approve"]["first_message"] = "x" * 2500
    link = "https://board/card/123"
    text = notify.render("hot_deal", payload, "https://board")
    assert len(text) <= 1900 and text.endswith(link)
    settings.put(board.db, "discord_ping_user_id", "123456789012345678")
    board.enqueue("hot_deal", payload, "alert")
    posted = []
    rest(lambda r: posted.append(json.loads(r.content)) or httpx.Response(200, json={}))
    assert await Discord("fake", "channel", "https://board").dispatch(board) == 1
    assert len(posted[0]["content"]) <= 2000 and posted[0]["content"].endswith(link)
    buttons = posted[0]["components"][0]["components"]
    assert all(b.get("custom_id") != "fb:approve:123" for b in buttons)  # no approval of hidden text
    assert buttons[-1]["url"] == link


async def test_long_interaction_update_preserves_link_and_result(board, bot):
    cid, _ = candidate_alert(board)
    interaction = click(cid, "dismiss")
    link = f"https://board/card/{cid}"
    interaction["message"]["content"] = "x" * 1970 + "\n" + link
    replies = []
    await bot.http.aclose()
    bot.http = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: replies.append(json.loads(r.content)) or httpx.Response(204)))
    await bot.handle(interaction)
    assert len(replies[-1]["content"]) <= 2000
    assert replies[-1]["content"].endswith(link + "\n\n❌ Dismissed.")


class StopGateway(Exception):
    pass


@pytest.fixture
def gateway(monkeypatch):
    clock = [1000.0]
    waits, sent = [], []
    sessions = []
    real_sleep = asyncio.sleep

    class Socket:
        def __init__(self):
            self.events = iter(sessions.pop(0))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def recv(self):
            return json.dumps({"op": 10, "d": {"heartbeat_interval": 60000}})

        async def send(self, raw):
            sent.append(json.loads(raw))

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                elapsed, event = next(self.events)
            except StopIteration:
                raise StopAsyncIteration from None
            clock[0] += elapsed
            if isinstance(event, Exception):
                raise event
            return json.dumps(event)

    async def sleep(seconds):
        if asyncio.current_task().get_name() == "gateway-test":
            waits.append(seconds)
            clock[0] += seconds
            if not sessions:
                raise StopGateway
        else:
            await real_sleep(3600)  # cancelled heartbeat; never use the network or wall-clock waits

    monkeypatch.setattr(discord_bot.websockets, "connect", lambda *a, **kw: Socket())
    monkeypatch.setattr(discord_bot, "monotonic", lambda: clock[0], raising=False)
    monkeypatch.setattr(discord_bot.asyncio, "sleep", sleep)
    monkeypatch.setattr(discord_bot.random, "random", lambda: 0)
    monkeypatch.setattr(discord_bot.random, "uniform", lambda a, b: 3)
    return sessions, waits, sent


async def run_gateway(bot, gateway):
    async def load_owners():
        bot.owners = {"1"}

    bot.load_owners = load_owners
    with pytest.raises(StopGateway):
        await asyncio.create_task(bot.run_forever(), name="gateway-test")


@pytest.mark.parametrize("op,expected", [(7, [1, 2, 4, 8]), (9, [3, 3, 4, 8])])
async def test_gateway_reconnects_keep_backoff_and_invalid_sessions_wait(bot, gateway, op, expected):
    sessions, waits, sent = gateway
    sessions.extend([[(0, {"op": op, "d": False})] for _ in range(4)])
    await run_gateway(bot, gateway)
    assert waits == expected
    assert [m["op"] for m in sent] == [2, 2, 2, 2]


async def test_gateway_backoff_resets_only_after_a_stable_ready(bot, gateway):
    sessions, waits, _ = gateway
    ready = {"op": 0, "t": "READY", "s": 1, "d": {"user": {"username": "fake-bot"}}}
    reconnect = {"op": 7}
    sessions.extend([
        [(0, OSError("disconnected"))],
        [(0, ready), (0.1, reconnect)],
        [(0, ready), (61, reconnect)],
        [(0, reconnect)],
    ])
    await run_gateway(bot, gateway)
    assert waits == [1, 2, 1, 2]


async def test_gateway_repeated_short_ready_sessions_do_not_reset_backoff(bot, gateway):
    sessions, waits, _ = gateway
    ready = {"op": 0, "t": "READY", "s": 1, "d": {"user": {"username": "fake-bot"}}}
    sessions.extend([[(0, ready), (0.1, {"op": 7})] for _ in range(11)])
    await run_gateway(bot, gateway)
    assert waits == [1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300]
