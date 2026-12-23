import json

import pytest
from test_engine import candidate
from test_web import client as client  # noqa: PLC0414 (pytest fixture)
from test_web import post

from flipboard import approval
from flipboard.board import Board
from flipboard.stages import Forbidden


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    return Board(tmp_path / "approval.db")


@pytest.mark.parametrize("text", ["Gal 295 €?", "https://example.com", "x" * 2001, " "])
def test_approval_message_refusal_leaves_card_and_events_unchanged(board, text):
    card_id = candidate(board)
    before, events = board.get(card_id), board.events(card_id)
    with pytest.raises(Forbidden):
        approval.approve(board, card_id, {"offer_cap": 280, "total_cap": 290, "first_message": text}, True, "test")
    assert board.get(card_id) == before
    assert board.events(card_id) == events
    assert not board.db.execute("SELECT 1 FROM outbox").fetchone()


def test_late_queue_failure_rolls_back_approval(board, monkeypatch):
    card_id = candidate(board)
    before, events = board.get(card_id), board.events(card_id)

    def refuse(*args, **kwargs):
        raise Forbidden(["queue refused"])

    monkeypatch.setattr(approval, "queue_message", refuse)
    with pytest.raises(Forbidden, match="queue refused"):
        approval.approve(board, card_id, {"offer_cap": 280, "total_cap": 290, "first_message": "Labas"}, True, "test")
    assert board.get(card_id) == before and board.events(card_id) == events


@pytest.mark.parametrize("stage", ["candidate", "approved"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, 0, True])
def test_shared_approval_rejects_invalid_caps(board, stage, value):
    card_id = candidate(board)
    if stage == "approved":
        board.move(card_id, stage, "human", {"offer_cap": 280, "total_cap": 290})
    before = board.get(card_id)
    with pytest.raises(Forbidden):
        approval.approve(board, card_id, {"offer_cap": value, "total_cap": 290}, False, "test")
    assert board.get(card_id) == before


def test_edit_approved_caps_still_runs_guard(board):
    card_id = candidate(board)
    board.move(card_id, "approved", "human", {"offer_cap": 280, "total_cap": 290})
    with pytest.raises(Forbidden):
        approval.approve(board, card_id, {"offer_cap": 9999, "total_cap": 1}, False, "test")
    assert board.get(card_id)["offer_cap"] == 280


def test_cannot_approve_other_stages(board):
    card_id = candidate(board)
    board.move(card_id, "archived", "human")
    with pytest.raises(Forbidden, match="cannot approve"):
        approval.approve(board, card_id, {"offer_cap": 280, "total_cap": 290}, False, "test")


@pytest.mark.parametrize("status", ["pending", "sending", "uncertain"])
def test_shared_approval_refuses_different_first_message(board, status):
    card_id = candidate(board)
    fields = {"offer_cap": 280, "total_cap": 290, "first_message": "Gal 270 €?"}
    approval.approve(board, card_id, fields, True, "test")
    board.db.execute("UPDATE outbox SET status=?", (status,))
    before, events = board.get(card_id), board.events(card_id)
    with pytest.raises(Forbidden, match="first message"):
        approval.approve(board, card_id, {**fields, "first_message": "Gal 260 €?"}, True, "test")
    assert board.get(card_id) == before and board.events(card_id) == events
    assert board.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_exact_same_first_message_is_idempotent(board):
    card_id = candidate(board)
    fields = {"offer_cap": 280, "total_cap": 290, "first_message": "Gal 270 €?"}
    approval.approve(board, card_id, fields, True, "test")
    approval.approve(board, card_id, {**fields, "first_message": "  Gal 270 €?  "}, True, "test")
    rows = board.db.execute("SELECT payload FROM outbox").fetchall()
    assert len(rows) == 1 and json.loads(rows[0][0])["text"] == "Gal 270 €?"


def test_discord_approve_message_refusal_is_atomic(board):
    from flipboard.discord_bot import DiscordBot

    card_id = candidate(board)
    # A current alert (the card is unchanged since it was posted) whose message is above the cap it shows.
    board.db.execute("UPDATE cards SET offer_cap=280, total_cap=290, first_message='Gal 295 €?' WHERE id=?",
                     (card_id,))
    card = board.get(card_id)
    shown = {**approval.defaults(board, card), "offer_cap": 280, "total_cap": 290, "first_message": "Gal 295 €?"}
    board.enqueue("hot_deal", {"approve": shown, "ask_price": card["ask_price"]}, f"hot_deal:{card_id}", card_id)
    before, events = board.get(card_id), board.events(card_id)
    # act() only needs the Board: bypass the constructor so no Discord client is created.
    bot = object.__new__(DiscordBot)
    bot.board = board
    result = bot.act("approve", card_id, "test-owner")
    assert "Not done" in result and "above your offer cap" in result
    assert board.get(card_id) == before and board.events(card_id) == events
    assert not board.db.execute("SELECT 1 FROM outbox WHERE kind='seller_first_message'").fetchone()


@pytest.mark.parametrize("status", ["pending", "sending", "uncertain"])
def test_send_refuses_second_first_message(client, monkeypatch, status):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    c, board = client
    card_id = candidate(board)
    board.move(card_id, "approved", "human", {"offer_cap": 280, "total_cap": 290})
    assert post(c, f"/card/{card_id}/send", {"text": "Gal 270 €?"}).status_code == 200
    board.db.execute("UPDATE outbox SET status=?", (status,))
    r = post(c, f"/card/{card_id}/send", {"text": "Gal 260 €?"})
    assert r.status_code == 409 and "first message" in r.json()["reasons"][0]
    assert board.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 1


def test_web_approval_message_refusal_is_atomic(client, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    c, board = client
    card_id = candidate(board)
    before, events = board.get(card_id), board.events(card_id)
    r = post(c, f"/card/{card_id}/approve", {"offer_cap": "280", "total_cap": "290", "first_message": "Gal 295 €?",
                                              "send": "1"})
    assert r.status_code == 409
    assert board.get(card_id) == before and board.events(card_id) == events
    assert not board.db.execute("SELECT 1 FROM outbox").fetchone()
