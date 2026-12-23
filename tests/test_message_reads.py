from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from skelbiu_mcp import messaging


@pytest.mark.parametrize("phase", ["load", "extract"])
async def test_failed_message_read_raises_typed_error(phase):
    page = AsyncMock()
    page.locator = lambda selector: page
    page.first = page
    if phase == "load":
        page.wait_for.side_effect = TimeoutError("message load timed out")
    else:
        page.eval_on_selector_all.side_effect = RuntimeError("page disconnected")
    with pytest.raises(messaging.SkelbiuError, match="messages.*read") as error:
        await messaging.Messaging()._messages(page)
    assert type(error.value).__name__ == "ChatReadError"


async def test_new_conversation_can_send_without_an_existing_message(monkeypatch):
    messenger, page = messaging.Messaging(), object()

    @asynccontextmanager
    async def fake_page():
        yield page

    monkeypatch.setattr(messenger, "_page", fake_page)
    monkeypatch.setattr(messenger, "_open_listing_chat", AsyncMock(return_value=None))
    monkeypatch.setattr(messenger, "_messages", AsyncMock(side_effect=AssertionError("new chat has no history")))
    monkeypatch.setattr(messenger, "_submit", AsyncMock(return_value="submitted_unverified"))
    monkeypatch.setattr(messenger, "_panel", AsyncMock(return_value=(123, None)))
    monkeypatch.setattr(messenger, "_verify", AsyncMock(return_value=True))
    result = await messenger.send_to_listing("777", "Hello")
    assert result["status"] == "delivered" and result["chat_id"] == 123
    messenger._submit.assert_awaited_once_with(page, "Hello")
