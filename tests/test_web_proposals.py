import pytest
from test_engine import candidate
from test_web import client as client  # noqa: PLC0414 (pytest fixture)
from test_web import post


@pytest.mark.parametrize("action,params", [("set_price", {}), ("recheck_price", {}), ("move", {}),
                                         ("set_price", {"list_price": "abc"}), ("set_price", {"list_price": -1}),
                                         ("set_price", {"list_price": float("inf")})])
def test_invalid_proposals_rejected_clearly_and_remain_pending(client, action, params):
    c, board = client
    card_id = candidate(board)
    proposal = board.propose(card_id, action, params, "test")
    r = post(c, f"/proposal/{proposal}/accept")
    assert r.status_code in (400, 409) and r.json()["reasons"]
    assert board.proposals()[0]["id"] == proposal
    assert not board.db.execute("SELECT 1 FROM health_events WHERE kind='web'").fetchone()
    assert post(c, f"/proposal/{proposal}/reject").status_code == 200
    assert not board.proposals()


def test_valid_price_and_move_proposals_still_apply(client):
    c, board = client
    card_id = candidate(board)
    price = board.propose(card_id, "set_price", {"list_price": 350}, "test")
    assert post(c, f"/proposal/{price}/accept").status_code == 200
    assert board.get(card_id)["list_price"] == 350
    move = board.propose(card_id, "move", {"to": "approved", "updates": {"offer_cap": 280, "total_cap": 290}}, "test")
    assert post(c, f"/proposal/{move}/accept").status_code == 200
    assert board.get(card_id)["stage"] == "approved"
