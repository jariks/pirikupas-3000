import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from flipboard import vinted
from flipboard.board import Board
from flipboard.chat import ChatSync, queue_message
from flipboard.vinted import call as mcp_call

URL = "https://www.vinted.lt/items/777-iphone"
TEXT = "Hi, would you accept 150 €?"


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    board = Board(tmp_path / "v.db")
    card, _ = board.create_card("tech", {"id": 777, "url": URL, "title": "iPhone 13", "price": 200,
                                       "platform": "vinted"})
    board.db.execute("UPDATE cards SET stage='approved', offer_cap=180, total_cap=190 WHERE id=?", (card["id"],))
    state = {"sent": [], "failure": None, "messages": [], "conversation": "https://www.vinted.lt/inbox/123"}
    messenger = vinted.VintedMessenger()

    @asynccontextmanager
    async def session():
        yield object()
        if (state["failure"] == "teardown" and state["sent"]) or state["failure"] == "dedupe_teardown":
            raise RuntimeError("session teardown failed")

    async def call(session, tool, args):
        if tool == "prepare_message":
            return {"draftId": "draft", "conversationUrl": state["conversation"]}
        assert tool == "send_message"
        state["sent"].append(TEXT)
        state["messages"].append({"mine": True, "text": TEXT, "time_ms": time.time() * 1000})
        if state["failure"] == "send":
            raise vinted.VintedError("Browser operation failed; inspect the conversation manually. No automatic retry.")
        return {"status": "submitted_unverified", "conversationUrl": state["conversation"]}

    async def read(chat_id):
        if state["failure"] == "new_thread" and not state["sent"]:
            raise vinted.VintedError("Vinted returned 404 for /api/v2/conversations/123")
        if state["failure"] == "preflight" or (state["failure"] in ("read", "send", "teardown") and state["sent"]):
            raise vinted.VintedError("Vinted API 502")
        messenger.item_of_chat[123] = 777
        return {"chat_id": 123, "messages": list(state["messages"])}

    monkeypatch.setattr(vinted, "mcp_session", session)
    monkeypatch.setattr(vinted, "call", call)
    monkeypatch.setattr(messenger, "read_chat", read)
    yield board, card["id"], messenger, state
    board.db.close()


@pytest.mark.parametrize("failure", ["read", "send", "teardown"])
async def test_post_submission_failure_stays_uncertain_and_only_verifies(delivery, failure):
    board, cid, messenger, state = delivery
    state["failure"] = failure
    oid = queue_message(board, cid, TEXT, None, "human")
    sync = ChatSync(board, vinted.RoutedMessenger(None, messenger), None)
    for _ in range(2):
        await sync.deliver()
    row = board.db.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
    assert row["status"] == "uncertain"
    assert state["sent"] == [TEXT]
    state["failure"] = None
    assert await sync.deliver() == 1
    assert board.db.execute("SELECT status FROM outbox WHERE id=?", (oid,)).fetchone()[0] == "sent"
    assert state["sent"] == [TEXT]


async def test_human_send_again_deduplicates_vinted(delivery):
    board, cid, messenger, state = delivery
    state["failure"] = "read"
    oid = queue_message(board, cid, TEXT, None, "human")
    sync = ChatSync(board, vinted.RoutedMessenger(None, messenger), None)
    await sync.deliver()
    state["failure"] = None
    assert queue_message(board, cid, TEXT, None, "human") == oid
    await sync.deliver()
    assert state["sent"] == [TEXT]


@pytest.mark.parametrize("mine,age_ms,send", [(True, 60_000, False), (True, 600_000, True), (False, 0, True)])
async def test_vinted_dedupe_checks_author_time_and_whitespace(delivery, mine, age_ms, send):
    _, _, messenger, state = delivery
    since = time.time() * 1000
    state["messages"] = [{"mine": mine, "text": TEXT.replace(" ", "  "), "time_ms": since - age_ms}]
    result = await messenger.send_to_listing(URL, TEXT, expect_chat_id=123, dedupe_since_ms=since)
    assert result["status"] == ("delivered" if send else "already_sent")
    assert len(state["sent"]) == int(send)


async def test_vinted_refuses_changed_conversation(delivery):
    _, _, messenger, state = delivery
    with pytest.raises(vinted.VintedError, match="Conversation changed"):
        await messenger.send_to_listing(URL, TEXT, expect_chat_id=456)
    assert not state["sent"]


async def test_vinted_send_to_chat_deduplicates(delivery):
    _, _, messenger, state = delivery
    state["messages"] = [{"mine": True, "text": TEXT, "time_ms": time.time() * 1000}]
    assert (await messenger.send_to_chat(123, TEXT, dedupe_since_ms=0))["status"] == "already_sent"
    assert not state["sent"]


async def test_verified_duplicate_survives_session_teardown_failure(delivery):
    _, _, messenger, state = delivery
    state["messages"] = [{"mine": True, "text": TEXT, "time_ms": time.time() * 1000}]
    state["failure"] = "dedupe_teardown"
    assert (await messenger.send_to_listing(URL, TEXT))["status"] == "already_sent"
    assert not state["sent"]


async def test_vinted_failed_preflight_never_submits(delivery):
    _, _, messenger, state = delivery
    state["failure"] = "preflight"
    with pytest.raises(vinted.VintedError, match="API 502"):
        await messenger.send_to_listing(URL, TEXT)
    assert not state["sent"]


async def test_vinted_missing_conversation_never_submits(delivery):
    _, _, messenger, state = delivery
    state["conversation"] = ""
    with pytest.raises(vinted.VintedError, match="conversation"):
        await messenger.send_to_listing(URL, TEXT)
    assert not state["sent"]


@pytest.mark.parametrize("tool", ["prepare_message", "send_message"])
async def test_hung_mcp_call_is_bounded_and_send_is_never_retried(delivery, monkeypatch, tool):
    board, cid, messenger, state = delivery
    state["failure"] = "read"
    calls, cancelled = [], []

    async def call_tool(name, args):
        calls.append(name)
        if name == "send_message":
            state["sent"].append(TEXT)  # the remote side may accept the message before the tool hangs
        if name == tool:
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(name)
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(
            {"draftId": "draft", "conversationUrl": state["conversation"]}))], isError=False)

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(call_tool=call_tool)

    monkeypatch.setattr(vinted, "MCP_TIMEOUT", 0.01, raising=False)
    monkeypatch.setattr(vinted, "call", mcp_call)
    monkeypatch.setattr(vinted, "mcp_session", session)
    oid = queue_message(board, cid, TEXT, None, "human")
    sync = ChatSync(board, vinted.RoutedMessenger(None, messenger), None)
    for _ in range(5):
        await asyncio.wait_for(sync.deliver(), 0.5)
    row = board.db.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
    assert row["status"] == ("failed" if tool == "prepare_message" else "uncertain")
    assert "timed out" in row["last_error"]
    assert cancelled == [tool]
    assert calls.count(tool) == 1
    assert len(state["sent"]) == int(tool == "send_message")


async def test_first_message_to_a_thread_vinted_has_not_stored_is_sent_once(delivery):
    """A 404 before the first message means no earlier copy can exist; a reply into a known chat still refuses."""
    board, cid, messenger, state = delivery
    state["failure"] = "new_thread"
    r = await messenger.send_to_listing(URL, TEXT, dedupe_since_ms=time.time() * 1000)
    assert r["status"] == "delivered" and r["chat_id"] == 123 and state["sent"] == [TEXT]
    state["sent"].clear()
    with pytest.raises(vinted.VintedError, match="404"):
        await messenger.send_to_listing(URL, TEXT, expect_chat_id=123)
    assert state["sent"] == []
