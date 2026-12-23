import pytest
from bs4 import BeautifulSoup
from test_engine import candidate
from test_web import HDR, post
from test_web import client as client  # noqa: PLC0414 (pytest fixture)

from flipboard import approval, settings


@pytest.mark.parametrize("stored,expected", [(None, True), (0, False), (1, True)])
def test_auto_default_only_applies_when_never_decided(client, stored, expected):
    c, board = client
    settings.put(board.db, "auto_negotiate_default", "on")
    card_id = candidate(board)
    board.db.execute("UPDATE cards SET auto_negotiate=? WHERE id=?", (stored, card_id))
    defaults = approval.defaults(board, board.get(card_id))
    assert defaults.get("auto_negotiate", bool(stored)) is expected
    panel = c.get(f"/card/{card_id}", headers=HDR).text
    checkbox = BeautifulSoup(panel, "html.parser").select_one("[name=auto_negotiate]")
    assert checkbox.has_attr("checked") is expected
    assert post(c, f"/card/{card_id}/move", {"to": "approved"}).status_code == 200
    assert board.get(card_id)["auto_negotiate"] is expected


def test_unchecked_checkbox_overrides_configured_auto_default(client):
    c, board = client
    settings.put(board.db, "auto_negotiate_default", "on")
    card_id = candidate(board)
    assert post(c, f"/card/{card_id}/approve").status_code == 200
    assert board.get(card_id)["auto_negotiate"] is False
    stored = board.db.execute("SELECT auto_negotiate FROM cards WHERE id=?", (card_id,)).fetchone()[0]
    assert stored == 0  # an explicit opt-out must survive a later reopen or a changed default
    assert post(c, f"/card/{card_id}/move", {"to": "candidate"}).status_code == 200
    assert "auto_negotiate" not in approval.defaults(board, board.get(card_id))
