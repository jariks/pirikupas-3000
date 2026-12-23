import time

import pytest
from fastapi.testclient import TestClient

from flipboard.board import Board
from flipboard.web.app import create_app

LOGIN = "me@example.com"
HDR = {"Tailscale-User-Login": LOGIN}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_ALLOWED_LOGINS", LOGIN)
    monkeypatch.delenv("FLIPBOARD_DEV", raising=False)
    monkeypatch.setenv("FLIPBOARD_SECRET_KEY_FILE", str(tmp_path / "secret.key"))
    app = create_app(tmp_path / "w.db")
    c = TestClient(app, base_url="https://testserver")
    c.get("/", headers=HDR)  # sets the csrf cookie
    return c, app.state.board


def post(c, url, data=None, headers=None):
    return c.post(url, data=data or {}, headers={**HDR, "X-CSRF-Token": c.cookies.get("csrf"), **(headers or {})})


def test_requires_allowed_tailscale_login(client):
    c, _ = client
    assert c.get("/").status_code == 403
    assert c.get("/", headers={"Tailscale-User-Login": "someone@else.com"}).status_code == 403
    assert c.get("/", headers=HDR).status_code == 200


def test_fails_closed_without_config(tmp_path, monkeypatch):
    monkeypatch.delenv("FLIPBOARD_ALLOWED_LOGINS", raising=False)
    monkeypatch.delenv("FLIPBOARD_DEV", raising=False)
    c = TestClient(create_app(tmp_path / "x.db"))
    assert c.get("/", headers=HDR).status_code == 403


def board_of(c):
    return c.app.state.board


def _tab(board, section):
    return next(t["id"] for t in board.tabs() if t["section"] == section)


def test_post_requires_csrf(client):
    c, _ = client
    assert c.post("/search", data={"keywords": "iphone"}, headers=HDR).status_code == 403
    tab = _tab(board_of(c), "tech")
    r = post(c, "/search", {"keywords": "iphone 13", "price_max": "300", "only_new": "on", "tab_id": tab})
    assert r.status_code == 200 and r.json()["ok"]


def test_drag_to_approved_fills_default_caps(client):
    c, board = client
    card, _ = board.create_card("tech", {"id": 7, "url": "u", "title": "iPhone 13 128GB", "price": 300})
    board.move(card["id"], "candidate", "code", {
        "facts": {"model": "iPhone 13"}, "facts_confidence": 0.95, "flags": [], "comps_n": 9,
        "target_price": 420, "costs_est": 7, "profit_est": 113,
    })  # fmt: skip
    r = post(c, f"/card/{card['id']}/move", {"to": "approved"})
    assert r.json()["ok"], r.json()
    after = board.get(card["id"])
    assert after["stage"] == "approved" and after["offer_cap"] == 300 and after["total_cap"] == 310
    assert after["first_message"] and after["auto_negotiate"] is False
    # The card panel renders for every stage reached so far.
    assert c.get(f"/card/{card['id']}", headers=HDR).status_code == 200
    # Computed fields cannot be set through the form.
    r = post(c, f"/card/{card['id']}/update", {"profit_est": "999"})
    assert r.status_code == 409
    # And back to candidate by hand.
    assert post(c, f"/card/{card['id']}/move", {"to": "candidate"}).json()["ok"]


def test_approve_with_edited_message_queues_it(client, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    c, board = client
    card, _ = board.create_card("tech", {"id": 21, "url": "https://www.vinted.lt/items/21-iphone", "title": "iPhone 13",
                                         "price": 300, "platform": "vinted"})  # fmt: skip
    board.move(card["id"], "candidate", "code", {"facts": {"model": "iPhone 13"}, "facts_confidence": 0.95, "flags": [],
                                                 "comps_n": 9, "target_price": 420, "costs_est": 20, "profit_est": 100})
    panel = c.get(f"/card/{card['id']}", headers=HDR).text
    assert "Approve &amp; send via Vinted" in panel and "never asks about address" in panel
    r = post(c, f"/card/{card['id']}/approve", {"offer_cap": "290", "total_cap": "290", "send": "1",
                                               "first_message": "Labas, gal 250 €?", "auto_negotiate": "on"})
    assert r.json()["ok"], r.json()
    after = board.get(card["id"])
    assert after["stage"] == "approved" and after["auto_negotiate"] and after["first_message"] == "Labas, gal 250 €?"
    row = board.db.execute("SELECT payload FROM outbox WHERE card_id=?", (card["id"],)).fetchone()
    assert "Labas, gal 250 €?" in row[0]
    # The cap still applies to what you type.
    card2, _ = board.create_card("tech", {"id": 22, "url": "u2", "title": "iPhone 13", "price": 300})
    board.move(card2["id"], "candidate", "code", {"facts": {"model": "iPhone 13"}, "facts_confidence": 0.95,
                                                  "flags": [], "comps_n": 9, "target_price": 420, "costs_est": 7,
                                                  "profit_est": 113})  # fmt: skip
    r = post(c, f"/card/{card2['id']}/approve", {"offer_cap": "280", "total_cap": "290", "send": "1",
                                                "first_message": "Gal 295 €?"})
    assert r.status_code == 409 and "above your offer cap" in r.json()["reasons"][0]


def test_board_renders_with_cards(client):
    c, board = client
    tab = _tab(board, "tech")
    board.create_card("tech", {"id": 8, "url": "https://www.skelbiu.lt/skelbimai/ps5-8.html", "title": "PS5 Slim",
                               "price": 300, "location": "Kaunas"}, tab_id=tab)  # fmt: skip
    r = c.get(f"/?tab={tab}", headers=HDR)
    assert r.status_code == 200 and "PS5 Slim" in r.text and "+ New search" in r.text
    assert "Kaunas" in r.text and "/static/platforms/skelbiu.ico" in r.text


def test_board_includes_cards_beyond_render_and_query_limits(client):
    from bs4 import BeautifulSoup

    c, board = client
    tab = _tab(board, "tech")
    board.db.executemany(
        "INSERT INTO cards (section,tab_id,stage,title,created_at,updated_at,stage_changed_at) VALUES (?,?,?,?,?,?,?)",
        [("tech", tab, "candidate", f"Candidate {i}", "x", "x", "x") for i in range(2001)] +
        [("tech", tab, "discarded", f"Discarded {i}", "x", "x", "x") for i in range(101)],
    )
    html = BeautifulSoup(c.get(f"/board?tab={tab}", headers=HDR).text, "html.parser")
    assert len(html.select('.column[data-stage="candidate"] .card')) == 2001
    discarded = html.select_one('.collapsed details[data-stage="discarded"]')
    assert len(discarded.select("tr")) == 100  # the 30 s refresh must not grow with every discard
    assert "Showing 100 of 101" in discarded.get_text(" ", strip=True)
    rows = BeautifulSoup(c.get(f"/board/rows/discarded?tab={tab}", headers=HDR).text, "html.parser")
    assert len(rows.select("tr")) == 101
    assert c.get(f"/board/rows/candidate?tab={tab}", headers=HDR).status_code == 404


def test_deleted_tab_partial_requests_a_full_redirect(client):
    c, board = client
    tab = board.create_tab("Removed tab", "tech")
    board.delete_tab(tab)
    response = c.get(f"/board?tab={tab}", headers={**HDR, "HX-Request": "true"})
    assert response.status_code == 200
    assert response.headers.get("HX-Redirect") == "/"
    assert "class=\"card" not in response.text


def test_agent_app_needs_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_DB", str(tmp_path / "a.db"))
    monkeypatch.setenv("FLIPBOARD_AGENT_TOKEN_FILE", str(tmp_path / "agent.token"))
    from flipboard.agent import create_agent_app, load_or_create_token

    app = create_agent_app()
    token = load_or_create_token()
    assert oct((tmp_path / "agent.token").stat().st_mode)[-3:] == "600"
    with TestClient(app, base_url="http://127.0.0.1:8001") as c:
        assert c.post("/mcp", json={}).status_code == 401
        r = c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                             "clientInfo": {"name": "t", "version": "1"}}},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        )  # fmt: skip
        assert r.status_code == 200


def test_send_message_from_card(client, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    c, board = client
    card, _ = board.create_card("tech", {"id": 9, "url": "https://www.skelbiu.lt/skelbimai/x-9.html",
                                         "title": "iPhone 13 128GB", "price": 300, "location": "Vilnius"})  # fmt: skip
    board.move(card["id"], "candidate", "code", {
        "facts": {"model": "iPhone 13"}, "facts_confidence": 0.95, "flags": [], "comps_n": 9,
        "target_price": 420, "costs_est": 7, "profit_est": 113,
    })  # fmt: skip
    board.move(card["id"], "approved", "human", {"offer_cap": 280, "total_cap": 290})
    panel = c.get(f"/card/{card['id']}", headers=HDR).text
    assert "Send via Skelbiu" in panel and "265 €" in panel  # opens below the cap
    r = post(c, f"/card/{card['id']}/send", {"text": "Siūlau 350 €"})
    assert r.status_code == 409 and "above your offer cap" in r.json()["reasons"][0]
    assert post(c, f"/card/{card['id']}/send", {"text": "Siūlau 270 €"}).json()["ok"]
    assert "waiting to be sent" in c.get(f"/card/{card['id']}", headers=HDR).text
    board.db.execute("INSERT INTO chats (chat_id, card_id, side, updated_at, draft, intent) VALUES (7, ?, 'buy', 'x',"
                     " 'Gerai, 290 € tinka.', 'counter')", (card["id"],))  # fmt: skip
    board.db.execute("INSERT INTO chat_messages (chat_id, time_ms, mine, text) VALUES (7, ?, 0, 'Gal 290?')",
                     (int(time.time() * 1000),))  # fmt: skip
    panel = c.get(f"/card/{card['id']}", headers=HDR).text
    assert "Gal 290?" in panel and "Gerai, 290 € tinka." in panel
    page = c.get("/?section=tech", headers=HDR).text
    assert "Reply waiting" in page and "dismissBanner('chat-7-" in page
    key = page.split("dismissBanner('", 1)[1].split("'", 1)[0]
    assert post(c, f"/attention/{key}/dismiss", {}).json()["ok"]
    assert "Reply waiting" not in c.get("/?section=tech", headers=HDR).text


def test_agent_bridge_forwards_stdio(tmp_path, monkeypatch):
    import io
    import json

    monkeypatch.setenv("FLIPBOARD_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("FLIPBOARD_AGENT_TOKEN_FILE", str(tmp_path / "agent.token"))
    from flipboard.agent import create_agent_app, load_or_create_token
    from flipboard.bridge import run

    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_board", "arguments": {}}},
    ]  # fmt: skip
    stdin = io.StringIO("".join(json.dumps(m) + "\n" for m in msgs))
    out = io.StringIO()
    with TestClient(create_agent_app(), base_url="http://127.0.0.1:8001") as c:
        run("http://127.0.0.1:8001/mcp", load_or_create_token(), stdin, out, client=c)
        bad = io.StringIO()
        run("http://127.0.0.1:8001/mcp", "wrong", io.StringIO(json.dumps(msgs[0]) + "\n"), bad, client=c)
    replies = {r["id"]: r for r in map(json.loads, out.getvalue().splitlines())}
    assert set(replies) == {1, 2, 3}
    assert "propose" in {t["name"] for t in replies[2]["result"]["tools"]}
    assert not replies[3]["result"].get("isError")
    assert "unavailable" in json.loads(bad.getvalue())["error"]["message"]


def test_tabs_can_be_added_renamed_and_deleted(client):
    c, board = client
    r = post(c, "/tabs", {"name": "Nintendo", "section": "tech"})
    tab = r.json()["tab_id"]
    assert post(c, f"/tabs/{tab}/rename", {"name": "Switch"}).json()["ok"]
    assert board.tab(tab)["name"] == "Switch"
    post(c, "/search", {"keywords": "nintendo switch", "tab_id": tab, "save_as_watch": "on", "every_minutes": "30"})
    assert len(board.watches(tab)) == 1
    assert "nintendo switch" in c.get(f"/?tab={tab}", headers=HDR).text
    # A tab holding a card you acted on cannot be deleted.
    card, _ = board.create_card("tech", {"id": 11, "url": "u", "title": "Nintendo Switch OLED", "price": 200}, tab_id=tab)
    board.move(card["id"], "candidate", "code", {"facts": {"model": "Nintendo Switch OLED"}, "facts_confidence": 0.95,
                                                 "flags": [], "comps_n": 9, "target_price": 300, "costs_est": 7,
                                                 "profit_est": 93})  # fmt: skip
    board.move(card["id"], "approved", "human", {"offer_cap": 220, "total_cap": 230})
    assert post(c, f"/tabs/{tab}/delete").status_code == 409
    board.move(card["id"], "archived", "human")
    assert post(c, f"/tabs/{tab}/delete").json()["ok"]
    assert all(t["id"] != tab for t in board.tabs()) and board.watches(tab) == []


def test_logins_are_encrypted_and_never_shown(client, tmp_path):
    c, board = client
    assert post(c, "/settings/login/skelbiu", {"username": "me@x.lt", "password": "hunter2"}).json()["ok"]
    raw = board.db.execute("SELECT value FROM settings WHERE key='login:skelbiu'").fetchone()[0]
    assert "hunter2" not in raw and "me@x.lt" not in raw
    page = c.get("/settings", headers=HDR).text
    assert "me@x.lt" in page and "hunter2" not in page and "saved" in page
    # An empty password keeps the saved one.
    post(c, "/settings/login/skelbiu", {"username": "me2@x.lt", "password": ""})
    from flipboard import settings

    assert settings.load_login(board.db, "skelbiu") == {"username": "me2@x.lt", "password": "hunter2"}
    assert oct((tmp_path / "secret.key").stat().st_mode)[-3:] == "600"
    post(c, "/settings/login/skelbiu", {"delete": "1"})
    assert settings.load_login(board.db, "skelbiu") is None


def test_first_message_outside_home_city_only_asks_availability():
    from flipboard.negotiate import first_message

    card = {"stage": "approved", "ask_price": 300, "offer_cap": 250, "location": "Kaunas"}
    msg = first_message(card, "Vilnius")
    assert "aktuali" in msg and "išsiųsti" in msg and "€" not in msg
    assert "€" in first_message({**card, "location": "Vilnius"}, "Vilnius")
    # Vinted never asks about delivery, and writes in the listing's language.
    pl = first_message({**card, "platform": "vinted", "title": "Laptop", "description": "Witam, stan bardzo dobry"})
    assert pl.startswith("Dzień dobry") and "235 €" in pl and "wysył" not in pl


def test_status_bar_shows_activity_queues_and_down_connections(client):
    import json

    from flipboard import settings, status

    c, board = client
    status.activity(board.db, "Evaluating #5 iPhone 13 (codex:gpt-6-luna:max)", 5)
    checker = status.StatusChecker(board)
    checker.save({"vinted_login": {"status": "down", "detail": "not logged in to vinted.lt in the browser"},
                  "codex": {"status": "ok", "detail": "codex:gpt-6-luna:max"}})  # fmt: skip
    html = c.get("/status-bar", headers=HDR).text
    assert "Evaluating #5" in html and "spinner" in html
    assert "Vinted login is down" in html and "Vinted chats and sending" in html and "chip down" in html
    # Turning red raised one alert (Discord); staying red does not raise another.
    alerts = board.db.execute("SELECT COUNT(*) FROM health_events WHERE kind='status:vinted_login' AND level='alert'")
    assert alerts.fetchone()[0] == 1
    checker.save({"vinted_login": {"status": "down", "detail": "still"}})
    assert board.db.execute("SELECT COUNT(*) FROM health_events WHERE kind='status:vinted_login' AND level='alert'"
                            ).fetchone()[0] == 1  # fmt: skip
    assert json.loads(settings.get(board.db, "integrations"))["vinted_login"]["since"]
    assert post(c, "/status/check").json()["ok"] and settings.get(board.db, "status_check_requested") == "1"


def test_server_errors_come_back_as_readable_json(client, monkeypatch):
    c, board = client

    def boom(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(board, "add_note", boom)
    card, _ = board.create_card("tech", {"id": 51, "url": "u", "title": "x", "price": 10})
    with TestClient(c.app, raise_server_exceptions=False) as c2:
        c2.cookies.set("csrf", c.cookies.get("csrf"))
        r = c2.post(f"/card/{card['id']}/note", data={"text": "hi"},
                    headers={**HDR, "X-CSRF-Token": c.cookies.get("csrf")})  # fmt: skip
    assert r.status_code == 500 and "disk on fire" in r.json()["reasons"][0]


def test_forms_never_fall_back_to_a_native_submit(client):
    # Async handlers return a Promise, so `return handler()` does not cancel the browser's own submit (page reload).
    import re
    from pathlib import Path

    for f in Path("src/flipboard/web/templates").glob("*.html"):
        for handler in re.findall(r'onsubmit="([^"]*)"', f.read_text()):
            assert handler == "return false" or handler.startswith("event.preventDefault();"), (f.name, handler)


def test_unknown_vinted_login_is_amber_without_banner_and_stale_results_are_marked(client):
    from flipboard import status

    c, board = client
    checker = status.StatusChecker(board)
    checker.save({"vinted_login": {"status": "warn", "short": "Vinted: login check failed", "login_status": "unknown",
                                   "detail": "Browser connected · login check failed: API answered 401"},
                  "browser": {"status": "ok", "detail": "Chrome"}})  # fmt: skip
    html = c.get("/status-bar", headers=HDR).text
    assert "Vinted: login check failed" in html and "Browser connected" in html and "chip warn" in html
    assert "is down" not in html  # no "log in" banner for a failed check
    assert not board.db.execute("SELECT 1 FROM health_events WHERE level='alert'").fetchone()
    # A logout result from long ago is shown as stale, not as current, and raises no banner.
    import json

    from flipboard import settings

    old = {"vinted_login": {"status": "down", "short": "Vinted: logged out", "detail": "login prompt",
                            "checked_at": "2026-01-01T10:00:00"}}  # fmt: skip
    settings.put(board.db, "integrations", json.dumps(old))
    html = c.get("/status-bar", headers=HDR).text
    assert "stale 10:00" in html and "chip down stale" in html and "is down" not in html
    api = c.get("/api/status", headers=HDR).json()["checks"]["vinted_login"]
    assert api["stale"] is True


def test_every_form_posts_and_never_defaults_to_send():
    import re
    from pathlib import Path

    tdir = Path(__import__("flipboard.web.app", fromlist=["HERE"]).HERE) / "templates"
    for f in tdir.glob("*.html"):
        for tag in re.findall(r"<form\b[^>]*>", f.read_text()):
            assert 'method="post"' in tag, (f.name, tag)
    card = (tdir / "card.html").read_text()
    for form in re.findall(r'<form class="approve".*?</form>', card, re.S):
        first = re.search(r"<button\b[^>]*>", form).group(0)
        assert 'name="noop"' in first and 'name="send"' not in first


def test_access_log_redacts_password_query(client, caplog):
    import logging

    c, _ = client
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4", "GET", "/settings?username=a&password=hunter2&x=1", "1.1", 200), None)
    for flt in logging.getLogger("uvicorn.access").filters:
        flt.filter(rec)
    assert "hunter2" not in rec.getMessage() and "password=[redacted]&x=1" in rec.getMessage()
    r = c.get("/settings?username=a&password=hunter2", headers=HDR)
    assert r.status_code == 200 and "hunter2" not in r.text
