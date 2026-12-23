import pytest
from test_web import HDR, post
from test_web import client as client  # noqa: PLC0414 (pytest fixture)


@pytest.mark.parametrize("endpoint", ["api/card/99999", "card/99999"])
def test_unknown_card_get_is_404_without_health_error(client, endpoint):
    c, board = client
    r = c.get(f"/{endpoint}", headers=HDR)
    assert r.status_code == 404
    assert not board.db.execute("SELECT 1 FROM health_events WHERE kind='web'").fetchone()


@pytest.mark.parametrize("action", ["auto", "note", "reevaluate", "profile", "update", "move", "approve", "send",
                                     "resale/prepare", "resale/save"])
def test_unknown_card_post_is_404_without_health_error(client, action):
    c, board = client
    r = post(c, f"/card/99999/{action}", {"text": "note", "to": "approved"})
    assert r.status_code == 404, r.text
    assert not board.db.execute("SELECT 1 FROM health_events WHERE kind='web'").fetchone()
