from datetime import datetime, timedelta

import pytest

from flipboard.board import Board
from flipboard.sections import get_section, load_sections
from flipboard.stages import STAGE_NAMES, TRANSITIONS, Forbidden, human_targets


@pytest.fixture
def board(tmp_path):
    return Board(tmp_path / "t.db")


LISTING = {"id": 111, "url": "https://www.skelbiu.lt/skelbimai/111.html", "title": "iPhone 13 128GB", "price": 300}


def candidate(board: Board, **extra) -> int:
    card, _ = board.create_card("tech", LISTING)
    fields = dict(
        facts={"model": "iPhone 13", "storage_gb": 128}, facts_confidence=0.95, flags=[], comps_n=8,
        target_price=400, quick_sale_price=340, floor_price=340, costs_est=7, profit_est=93, eval_status="done",
    )  # fmt: skip
    fields.update(extra)
    board.move(card["id"], "candidate", "code", fields)
    return card["id"]


def test_sections_load():
    s = load_sections()
    assert {"tech", "shoes", "lego"} <= set(s)
    assert s["tech"].enabled and not s["lego"].enabled
    assert get_section("tech").model("iPhone 13 Pro Max") is not None


def test_transition_table_only_uses_known_stages():
    for t in TRANSITIONS:
        assert t.dst in STAGE_NAMES
        assert t.src <= set(STAGE_NAMES)


def test_create_card_is_idempotent(board):
    a, created_a = board.create_card("tech", LISTING)
    b, created_b = board.create_card("tech", LISTING)
    assert created_a and not created_b and a["id"] == b["id"]
    assert a["stage"] == "found"
    assert [e["kind"] for e in board.events(a["id"])] == ["create"]


def test_code_cannot_promote_low_confidence_or_unprofitable(board):
    card, _ = board.create_card("tech", LISTING)
    base = dict(facts={"model": "iPhone 13"}, flags=[], comps_n=8, target_price=400, costs_est=7)
    with pytest.raises(Forbidden, match="identity confidence"):
        board.move(card["id"], "candidate", "code", {**base, "facts_confidence": 0.5, "profit_est": 93})
    with pytest.raises(Forbidden, match="below threshold"):
        board.move(card["id"], "candidate", "code", {**base, "facts_confidence": 0.95, "profit_est": 5})
    with pytest.raises(Forbidden, match="hard flags: locked"):
        board.move(card["id"], "candidate", "code", {**base, "facts_confidence": 0.95, "profit_est": 93,
                                                     "flags": ["locked"]})  # fmt: skip
    # Nothing was written by the failed moves.
    after = board.get(card["id"])
    assert after["stage"] == "found" and after["facts"] is None


def test_agent_cannot_move_or_edit(board):
    cid = candidate(board)
    with pytest.raises(Forbidden, match="proposal"):
        board.move(cid, "archived", "agent")
    with pytest.raises(Forbidden):
        board.update(cid, {"offer_cap": 1}, "agent")
    pid = board.propose(cid, "move", {"to": "archived"}, "looks like a scam", source="agent")
    assert board.proposals()[0]["id"] == pid
    board.decide_proposal(pid, accept=True, actor="human")
    assert board.get(cid)["stage"] == "archived"


def test_human_cannot_edit_computed_fields(board):
    cid = candidate(board)
    with pytest.raises(Forbidden, match="computed"):
        board.update(cid, {"profit_est": 1000}, "human")


def test_human_cannot_do_code_transitions(board):
    cid = candidate(board)
    board.move(cid, "approved", "human", {"offer_cap": 300, "total_cap": 310})
    board.move(cid, "contacted", "human")
    with pytest.raises(Forbidden, match="not an allowed transition"):
        board.move(cid, "done", "human")
    # You may record an agreement yourself, but the caps still apply.
    with pytest.raises(Forbidden, match="above offer cap"):
        board.move(cid, "agreed", "human", {"agreed_price": 305})


def test_approve_requires_cap_within_profit(board):
    cid = candidate(board)
    with pytest.raises(Forbidden, match="offer_cap is not set"):
        board.move(cid, "approved", "human")
    with pytest.raises(Forbidden, match="above max"):
        board.move(cid, "approved", "human", {"offer_cap": 390, "total_cap": 395})
    board.move(cid, "approved", "human", {"offer_cap": 330, "total_cap": 340})
    assert board.get(cid)["stage"] == "approved"


def test_unlisted_transition_is_forbidden(board):
    cid = candidate(board)
    with pytest.raises(Forbidden, match="not an allowed transition"):
        board.move(cid, "listed", "human")
    assert "approved" in human_targets("candidate")


def test_full_cycle(board):
    cid = candidate(board)
    board.move(cid, "approved", "human", {"offer_cap": 320, "total_cap": 330})
    board.move(cid, "contacted", "human")
    # Low-confidence acceptance does not move the card.
    with pytest.raises(Forbidden, match="no confident acceptance"):
        board.move(cid, "agreed", "code", {"last_seller_intent": "accepted", "intent_p": 0.7, "agreed_price": 300})
    with pytest.raises(Forbidden, match="above offer cap"):
        board.move(cid, "agreed", "code", {"last_seller_intent": "accepted", "intent_p": 0.95, "agreed_price": 325})
    board.move(cid, "agreed", "code", {"last_seller_intent": "accepted", "intent_p": 0.95, "agreed_price": 300})
    outbox = board.db.execute("SELECT kind FROM outbox WHERE card_id=?", (cid,)).fetchall()
    assert [r["kind"] for r in outbox] == ["stage_agreed"]

    with pytest.raises(Forbidden, match="real_cost"):
        board.move(cid, "bought", "human")
    board.move(cid, "bought", "human", {"real_cost": 300})
    assert board.get(cid)["bought_at"]

    with pytest.raises(Forbidden, match="powers_on"):
        board.move(cid, "inspected", "human")
    checks = {c: True for c in get_section("tech").inspection_checklist}
    board.move(cid, "inspected", "human", {"inspection": checks})
    card = board.get(cid)
    assert card["profit_est"] == 400 - 300 - 7
    assert card["floor_price"] == 340  # max(cost + costs + min profit = 337, quick sale 340)

    with pytest.raises(Forbidden, match="photos"):
        board.move(cid, "prepared", "human", {"inspection": {c: True for c in get_section("tech").prepare_checks}})
    board.move(cid, "prepared", "human",
               {"inspection": {**{c: True for c in get_section("tech").prepare_checks}, "photos_taken": 5}})  # fmt: skip
    board.move(cid, "drafted", "code", {"draft": {"title": "iPhone 13", "description": "..."}, "list_price": 420})
    with pytest.raises(Forbidden, match="channel URL"):
        board.move(cid, "listed", "human")
    board.move(cid, "listed", "human", {"channels": [
        {"name": "skelbiu.lt", "url": "https://skelbiu.lt/x", "status": "live"},
        {"name": "FB Marketplace", "url": "https://fb.com/x", "status": "live"},
    ]})  # fmt: skip

    with pytest.raises(Forbidden, match="below floor"):
        board.move(cid, "reserved", "human", {"buyer": "Jonas", "sold_price": 300, "sold_channel": "skelbiu.lt"})
    board.move(cid, "reserved", "human", {"buyer": "Jonas", "sold_price": 410, "sold_channel": "skelbiu.lt"})
    tasks = board.delist_tasks(cid)
    assert [t["channel"] for t in tasks] == ["FB Marketplace"]

    with pytest.raises(Forbidden, match="payment"):
        board.move(cid, "handed_over", "human")
    board.move(cid, "handed_over", "human", {"payment_confirmed": True})
    with pytest.raises(Forbidden, match="delist task"):
        board.move(cid, "done", "code")
    board.confirm_delist(tasks[0]["id"], "human")
    board.move(cid, "done", "code")
    card = board.get(cid)
    assert card["stage"] == "done" and card["profit_real"] == 110
    assert {c["name"]: c["status"] for c in card["channels"]}["FB Marketplace"] == "removed"
    moves = [(e["from_stage"], e["to_stage"]) for e in reversed(board.events(cid)) if e["kind"] == "move"]
    assert moves[0] == ("found", "candidate") and moves[-1] == ("handed_over", "done")
    assert board.stats("tech")["realised_profit_this_month"] == 110


def test_reservation_falls_through(board):
    cid = candidate(board)
    board.db.execute(
        "UPDATE cards SET stage='listed', real_cost=300, floor_price=340, channels=? WHERE id=?",
        ('[{"name": "skelbiu.lt", "url": "u1", "status": "live"}, {"name": "ss.lv", "url": "u2", "status": "live"}]',
         cid),
    )  # fmt: skip
    board.move(cid, "reserved", "human", {"buyer": "A", "sold_price": 400})
    assert len(board.delist_tasks(cid)) == 2  # no sold_channel: delist everywhere
    board.move(cid, "listed", "human")
    card = board.get(cid)
    assert card["buyer"] is None and all(c["status"] == "live" for c in card["channels"])
    assert board.delist_tasks(cid) == []


def test_liquidate_after_max_days(board):
    cid = candidate(board)
    recent = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
    board.db.execute("UPDATE cards SET stage='listed', bought_at=?, list_price=420 WHERE id=?", (recent, cid))
    with pytest.raises(Forbidden, match="held 3 days"):
        board.move(cid, "liquidate", "code")
    old = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
    board.db.execute("UPDATE cards SET bought_at=? WHERE id=?", (old, cid))
    card = board.move(cid, "liquidate", "code")
    assert card["list_price"] == 340
    # In liquidation the quick-sale price is the floor for accepting a buyer.
    board.move(cid, "reserved", "human", {"buyer": "B", "sold_price": 340})


def test_discard_and_reevaluate(board):
    card, _ = board.create_card("tech", LISTING)
    with pytest.raises(Forbidden, match="discard_reason"):
        board.move(card["id"], "discarded", "code")
    board.move(card["id"], "discarded", "code", {"discard_reason": "below threshold", "eval_status": "done"})
    card = board.move(card["id"], "found", "human")
    assert card["eval_status"] == "pending" and card["discard_reason"] is None


@pytest.mark.parametrize("total", [0, 250])
def test_agreement_total_cannot_be_below_item_price(board, total):
    cid = candidate(board)
    board.move(cid, "approved", "human", {"offer_cap": 300, "total_cap": 310})
    board.move(cid, "contacted", "human")
    with pytest.raises(Forbidden, match="total below"):
        board.move(cid, "agreed", "human", {"agreed_price": 300, "agreed_total": total})
