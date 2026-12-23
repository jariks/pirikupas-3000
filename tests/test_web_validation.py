import pytest
from test_engine import candidate
from test_web import HDR, post
from test_web import client as client  # noqa: PLC0414 (pytest fixture)

from flipboard import settings
from flipboard.chat import queue_message


@pytest.mark.parametrize("endpoint", ["approve", "update", "move"])
@pytest.mark.parametrize("amount", ["nan", "inf", "-1", "0"])
def test_web_rejects_invalid_caps(client, endpoint, amount):
    c, board = client
    card_id = candidate(board)
    before = board.get(card_id)
    response = post(c, f"/card/{card_id}/{endpoint}", {"offer_cap": amount, "total_cap": "290", "to": "approved"})
    assert response.status_code in (400, 409) and response.json()["reasons"]
    assert board.get(card_id) == before


@pytest.mark.parametrize("endpoint", ["approve", "update", "move"])
def test_edit_approved_caps_cannot_bypass_guard(client, endpoint):
    c, board = client
    card_id = candidate(board)
    board.move(card_id, "approved", "human", {"offer_cap": 280, "total_cap": 290})
    r = post(c, f"/card/{card_id}/{endpoint}", {"offer_cap": "9999", "total_cap": "1", "to": "contacted"})
    assert r.status_code == 409 and r.json()["reasons"]
    assert board.get(card_id)["offer_cap"] == 280


@pytest.mark.parametrize("field", ["agreed_price", "agreed_total", "real_cost", "sold_price", "list_price"])
@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0"])
def test_invalid_money_cannot_be_saved(client, field, value):
    c, board = client
    card_id = candidate(board)
    r = post(c, f"/card/{card_id}/update", {field: value})
    assert r.status_code == 400 and r.json()["reasons"]
    assert board.get(card_id)[field] is None


@pytest.mark.parametrize("field", ["shipping_cost", "sale_fees"])
def test_zero_costs_are_valid_but_negative_costs_are_not(client, field):
    c, board = client
    card_id = candidate(board)
    assert post(c, f"/card/{card_id}/update", {field: "0"}).status_code == 200
    assert post(c, f"/card/{card_id}/update", {field: "-1"}).status_code == 400


@pytest.mark.parametrize("value", ["6.0", "1e1", "abc", "nan", "inf", "-1", "0", "21"])
def test_invalid_numeric_setting_rejected_before_any_save(client, value):
    c, board = client
    r = post(c, "/settings", {"home_city": "Kaunas", "max_auto_messages": value})
    assert r.status_code == 400 and r.json()["reasons"]
    assert settings.get(board.db, "max_auto_messages") == "6"
    assert settings.get(board.db, "home_city") == "Vilnius"


@pytest.mark.parametrize("value", ["6.0", "1e1", "abc", "nan", "inf", "-1", "0", "21"])
def test_bad_stored_or_environment_setting_uses_default(client, monkeypatch, value):
    c, board = client
    settings.put(board.db, "max_auto_messages", value)
    monkeypatch.setenv("FLIPBOARD_MAX_AUTO_MESSAGES", value)
    assert settings.get(board.db, "max_auto_messages") == "6"
    card_id = candidate(board)
    assert c.get(f"/card/{card_id}", headers=HDR).status_code == 200
    board.db.execute("UPDATE cards SET stage='contacted', auto_negotiate=1, offer_cap=280 WHERE id=?", (card_id,))
    assert queue_message(board, card_id, "Labas", None, "auto")


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "501", "abc"])
def test_invalid_markup_setting_rejected(client, value):
    c, _ = client
    assert post(c, "/settings", {"deal_alert_markup": value}).status_code == 400


@pytest.mark.parametrize("fields", [
    {"price_min": "500", "price_max": "100"}, {"price_min": "nan"}, {"price_max": "inf"},
    {"price_min": "-1"}, {"pages": "0"}, {"pages": "11"}, {"pages": "abc"},
    {"save_as_watch": "on", "every_minutes": "0"}, {"save_as_watch": "on", "every_minutes": "14"},
    {"save_as_watch": "on", "every_minutes": "10081"}, {"save_as_watch": "on", "every_minutes": "abc"},
    {"platform": "ebay"}, {"keywords": ""},
])
def test_bad_search_never_queues_work(client, fields):
    c, board = client
    tab = next(t["id"] for t in board.tabs() if t["section"] == "tech")
    r = post(c, "/search", {"tab_id": tab, "keywords": "iphone", **fields})
    assert r.status_code == 400 and r.json()["reasons"]
    assert not board.db.execute("SELECT 1 FROM search_jobs").fetchone()
    assert not board.watches(tab)


def test_search_accepts_valid_bounds_and_comma_prices(client):
    c, board = client
    tab = next(t["id"] for t in board.tabs() if t["section"] == "tech")
    r = post(c, "/search", {"tab_id": tab, "keywords": "iphone", "platform": "both", "pages": "10",
                              "price_min": "0", "price_max": "100,50", "save_as_watch": "on", "every_minutes": "15"})
    assert r.status_code == 200 and len(board.watches(tab)) == 2




@pytest.mark.parametrize("replies,markup", [("1", "0"), ("20", "500")])
def test_valid_numeric_settings_still_save(client, replies, markup):
    c, board = client
    assert post(c, "/settings", {"max_auto_messages": replies, "deal_alert_markup": markup}).status_code == 200
    assert settings.get(board.db, "max_auto_messages") == replies
    assert settings.get(board.db, "deal_alert_markup") == markup


@pytest.mark.parametrize("value", ["nan", "inf", "abc", "-1"])
def test_bad_stored_markup_uses_default(client, value):
    _, board = client
    settings.put(board.db, "deal_alert_markup", value)
    assert settings.get(board.db, "deal_alert_markup") == "25"
