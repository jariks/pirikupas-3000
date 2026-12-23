import pytest
from test_engine import LISTING, candidate

from flipboard.board import Board
from flipboard.stages import Forbidden


@pytest.fixture
def board(tmp_path):
    return Board(tmp_path / "tabs.db")


@pytest.mark.parametrize("stage", ["found", "candidate"])
def test_delete_last_section_tab_refuses_to_hide_live_cards(board, stage):
    tab = board.create_tab("Only", "tech")
    card_id = candidate(board)
    board.db.execute("UPDATE cards SET tab_id=?, stage=? WHERE id=?", (tab, stage, card_id))
    before = board.get(card_id)
    with pytest.raises(Forbidden, match="hidden"):
        board.delete_tab(tab)
    assert board.tab(tab) and board.get(card_id) == before


@pytest.mark.parametrize("stage", ["found", "candidate", "discarded", "archived"])
def test_delete_moves_cards_to_same_section_sibling(board, stage):
    tab = board.create_tab("Old", "tech")
    board.create_tab("Shoes", "shoes")
    sibling = board.create_tab("Tech", "tech")
    card_id = candidate(board)
    board.db.execute("UPDATE cards SET tab_id=?, stage=? WHERE id=?", (tab, stage, card_id))
    board.delete_tab(tab)
    assert board.get(card_id)["tab_id"] == sibling
    assert board.list(tab_id=sibling, stage=stage)[0]["id"] == card_id


def test_approved_card_prevents_tab_deletion_even_with_sibling(board):
    tab = board.create_tab("Old", "tech")
    board.create_tab("New", "tech")
    card_id = candidate(board)
    board.db.execute("UPDATE cards SET tab_id=? WHERE id=?", (tab, card_id))
    board.move(card_id, "approved", "human", {"offer_cap": 280, "total_cap": 290})
    with pytest.raises(Forbidden):
        board.delete_tab(tab)
    assert board.get(card_id)["tab_id"] == tab


def test_rediscovery_adopts_orphan_but_does_not_steal_assigned_card(board):
    original, _ = board.create_card("tech", LISTING)
    tab = board.create_tab("New", "tech")
    card, created = board.create_card("tech", LISTING, tab_id=tab)
    assert not created and card["id"] == original["id"] and card["tab_id"] == tab
    another = board.create_tab("Other", "tech")
    card, _ = board.create_card("tech", LISTING, tab_id=another)
    assert card["tab_id"] == tab
