import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from flipboard.board import Board
from flipboard.chat import ChatSync, queue_message
from flipboard.vinted import RoutedMessenger
from skelbiu_mcp.client import SkelbiuError
from skelbiu_mcp.messaging import Messaging


def card(board, platform="vinted", listing_id=777):
    url = (f"https://www.vinted.lt/items/{listing_id}-iphone" if platform == "vinted" else
           f"https://www.skelbiu.lt/skelbimai/iphone-{listing_id}.html")
    c, _ = board.create_card("tech", {"id": listing_id, "url": url, "title": "iPhone 13", "price": 300,
                                    "platform": platform})
    board.db.execute("UPDATE cards SET stage='contacted', offer_cap=280, total_cap=290 WHERE id=?", (c["id"],))
    return c["id"]


@pytest.mark.parametrize("persisted", ["chat", "card", "outbox"])
async def test_restarted_verification_restores_platform(tmp_path, persisted):
    board = Board(tmp_path / "route.db")
    try:
        cid = card(board)
        if persisted == "chat":
            board.db.execute("INSERT INTO chats(chat_id,card_id,side,platform,updated_at)"
                             " VALUES(123,?,'buy','vinted','2026-10-25')", (cid,))
        elif persisted == "card":
            board.db.execute("UPDATE cards SET chat_id=123 WHERE id=?", (cid,))
        oid = queue_message(board, cid, "Gal 250 €?", 123 if persisted == "chat" else None, "human")
        board.db.execute("UPDATE outbox SET status='sending', attempts=1 WHERE id=?", (oid,))
        if persisted == "outbox":
            board.db.execute("UPDATE outbox SET payload=json_set(payload,'$.chat_id_seen',123) WHERE id=?", (oid,))
        skelbiu, vinted = AsyncMock(), AsyncMock()
        vinted.read_chat.return_value = {"messages": [{"mine": True, "text": "Gal 250 €?",
                                                      "time_ms": time.time() * 1000}]}
        # A fresh router has no inbox cache, just like a restarted worker before its first poll.
        sync = ChatSync(board, RoutedMessenger(skelbiu, vinted), None)
        assert await sync.deliver() == 1
        vinted.read_chat.assert_awaited_once_with(123)
        skelbiu.read_chat.assert_not_awaited()
        assert board.db.execute("SELECT status FROM outbox WHERE id=?", (oid,)).fetchone()[0] == "sent"
    finally:
        board.db.close()


async def test_unknown_chat_never_guesses_marketplace():
    skelbiu, vinted = AsyncMock(), AsyncMock()
    router = RoutedMessenger(skelbiu, vinted)
    with pytest.raises(SkelbiuError, match="platform.*unknown"):
        await router.read_chat(999)
    with pytest.raises(SkelbiuError, match="platform.*unknown"):
        await router.send_to_chat(999, "Hello")
    skelbiu.read_chat.assert_not_awaited()
    skelbiu.send_to_chat.assert_not_awaited()
    vinted.read_chat.assert_not_awaited()
    vinted.send_to_chat.assert_not_awaited()


class FlakyPage:
    def __init__(self):
        self.failed = True

    def locator(self, selector):
        return self

    @property
    def first(self):
        return self

    async def wait_for(self, **kw):
        if self.failed:
            raise TimeoutError("conversation messages did not load")

    async def eval_on_selector_all(self, *args):
        return [{"time_ms": 1_800_000_000_000, "mine": False, "text": "Hello"}]


async def test_message_load_timeout_preserves_checkpoint_and_recovers(tmp_path):
    board = Board(tmp_path / "read.db")
    try:
        cid = card(board, "skelbiu")
        # An agreed card stores replies without invoking a model.
        board.db.execute("UPDATE cards SET stage='agreed' WHERE id=?", (cid,))
        page, parser = FlakyPage(), Messaging()
        messenger = AsyncMock()
        messenger.inbox.return_value = [{"chat_id": 91, "listing_id": 777, "side": "buy", "last_time": 12345}]

        async def read(chat_id):
            return {"messages": await parser._messages(page)}

        messenger.read_chat.side_effect = read
        sync = ChatSync(board, messenger, None)
        assert await sync.poll(force=True) == 0
        row = board.db.execute("SELECT * FROM chats WHERE chat_id=91").fetchone()
        assert row["read_time"] is None and row["processed_ms"] == 0
        assert board.get(cid)["chat_check_status"] == "unchecked"
        assert board.last_health("chat", "error")
        page.failed = False
        assert await sync.poll(force=True) == 1
        row = board.db.execute("SELECT * FROM chats WHERE chat_id=91").fetchone()
        assert row["read_time"] == 12345 and row["processed_ms"] == 1_800_000_000_000
        assert board.db.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 1
        assert messenger.read_chat.await_count == 2
        assert board.get(cid)["chat_check_status"] == "ok"
    finally:
        board.db.close()


@pytest.mark.parametrize("failed", ["skelbiu", "vinted"])
@pytest.mark.parametrize("good_inbox", ["matching", "unrelated", "empty"])
async def test_partial_inbox_keeps_good_results_and_records_failed_platform(tmp_path, failed, good_inbox):
    board = Board(tmp_path / "partial.db")
    try:
        cards = {p: card(board, p, lid) for p, lid in (("skelbiu", 777), ("vinted", 888))}
        messengers = {p: AsyncMock() for p in cards}
        good = "vinted" if failed == "skelbiu" else "skelbiu"
        messengers[failed].inbox.side_effect = SkelbiuError(f"{failed} chat transport failed")
        lid = 999 if good_inbox == "unrelated" else 777 if good == "skelbiu" else 888
        messengers[good].inbox.return_value = ([] if good_inbox == "empty" else
                                             [{"chat_id": 555, "listing_id": lid, "side": "buy", "last_time": 100}])
        messengers[good].read_chat.return_value = {"messages": []}
        sync = ChatSync(board, RoutedMessenger(messengers["skelbiu"], messengers["vinted"]), None)
        assert await sync.poll(force=True) == int(good_inbox == "matching")
        assert board.get(cards[failed])["chat_check_status"] == "unchecked"
        assert board.get(cards[good])["chat_check_status"] == "ok"
        health = board.last_health("chat")
        assert health["level"] in ("error", "alert") and failed in health["message"]
        messengers[failed].read_chat.assert_not_awaited()
        if good_inbox == "matching":
            messengers[good].read_chat.assert_awaited_once_with(555)
    finally:
        board.db.close()


async def test_partial_inbox_can_still_verify_delivery(tmp_path):
    board = Board(tmp_path / "partial-verify.db")
    try:
        cid = card(board)
        oid = queue_message(board, cid, "Hello", None, "human")
        board.db.execute("UPDATE outbox SET status='sending',attempts=1 WHERE id=?", (oid,))
        skelbiu, vinted = AsyncMock(), AsyncMock()
        skelbiu.inbox.side_effect = SkelbiuError("Skelbiu unavailable")
        vinted.inbox.return_value = [{"chat_id": 123, "listing_id": 777, "side": "buy"}]
        vinted.read_chat.return_value = {"messages": [{"mine": True, "text": "Hello", "time_ms": time.time() * 1000}]}
        assert await ChatSync(board, RoutedMessenger(skelbiu, vinted), None).deliver() == 1
        skelbiu.read_chat.assert_not_awaited()
    finally:
        board.db.close()


async def test_concurrent_deliveries_claim_pending_rows_before_sending(tmp_path):
    path = tmp_path / "claim.db"
    first, second = Board(path), Board(path)
    try:
        cid = card(first, "skelbiu")
        for text in ("Gal 250 €?", "Gal 260 €?"):
            queue_message(first, cid, text, None, "human")
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []
        messenger = AsyncMock()
        messenger.inbox.return_value = []
        messenger.read_chat.return_value = {"messages": []}

        async def send(listing, text, **kw):
            if text == "Gal 250 €?":
                entered.set()
                await asyncio.wait_for(release.wait(), 2)
            sent.append(text)
            return {"status": "delivered", "chat_id": 123}

        messenger.send_to_listing.side_effect = send
        task = asyncio.create_task(ChatSync(first, messenger, None).deliver())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await ChatSync(second, messenger, None).deliver()
        finally:
            release.set()
            await task
        assert sorted(sent) == ["Gal 250 €?", "Gal 260 €?"]
        assert first.db.execute("SELECT COUNT(*) FROM outbox WHERE kind='chat_reply' AND status='sent'").fetchone()[0] == 2
    finally:
        first.db.close()
        second.db.close()
