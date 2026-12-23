"""Phone layout: additive markup and CSS only, so the desktop board stays as it was.

The browser checks are opt-in (FLIPBOARD_MOBILE_UI=1): they start a disposable board on a temp DB and drive Chromium.
PLAYWRIGHT_CHROMIUM can point at a Chromium binary when the bundled one is missing.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flipboard.board import Board
from flipboard.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "flipboard" / "web" / "static"
HDR = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_ALLOWED_LOGINS", HDR["Tailscale-User-Login"])
    monkeypatch.delenv("FLIPBOARD_DEV", raising=False)
    monkeypatch.setenv("FLIPBOARD_SECRET_KEY_FILE", str(tmp_path / "secret.key"))
    return TestClient(create_app(tmp_path / "m.db"), base_url="https://testserver")


def test_pages_load_the_phone_layer(client):
    for path in ("/", "/settings"):
        html = client.get(path, headers=HDR).text
        assert "/static/mobile.css?v=" in html and "/static/mobile.js?v=" in html
        assert 'class="m-nav m-only"' in html and 'rel="manifest"' in html
    board = client.get("/", headers=HDR).text
    assert 'id="m-stages"' in board and 'data-m-sheet=".new-search"' in board


def test_phone_assets_are_public_static_files(client):
    for name in ("mobile.css", "mobile.js", "manifest.webmanifest", "icon-192.png", "icon-512.png"):
        assert client.get(f"/static/{name}").status_code == 200
    manifest = json.loads((STATIC / "manifest.webmanifest").read_text())
    assert manifest["start_url"] == "/" and all((STATIC / Path(i["src"]).name).exists() for i in manifest["icons"])


def test_mobile_css_only_styles_phones():
    """Outside the phone media query the stylesheet may only hide the phone-only elements."""
    css = re.sub(r"/\*.*?\*/", "", (STATIC / "mobile.css").read_text(), flags=re.DOTALL)
    start = css.index("@media (max-width: 760px)")
    depth, end = 0, css.index("{", start)
    for end in range(end, len(css)):  # noqa: B020 (scan on from the opening brace)
        depth += {"{": 1, "}": -1}.get(css[end], 0)
        if depth == 0:
            break
    outside = (css[:start] + css[end + 1 :]).split()
    assert " ".join(outside) == ".m-only { display: none; }"


def test_mobile_js_only_acts_on_phones():
    js = (STATIC / "mobile.js").read_text()
    assert 'matchMedia("(max-width: 760px)")' in js
    assert "fetch(" not in js and "post(" not in js  # no new writes: actions stay in board.js


# --- browser checks ------------------------------------------------------------------------------------------

browser = pytest.mark.skipif(os.environ.get("FLIPBOARD_MOBILE_UI") != "1", reason="set FLIPBOARD_MOBILE_UI=1")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    db = tmp_path_factory.mktemp("mobile") / "board.db"
    b = Board(db)
    tab = b.create_tab("Phones", "tech")
    stages = ["found"] * 2 + ["candidate"] * 5 + ["negotiating", "listed"] + ["discarded"] * 3
    for i, st in enumerate(stages):
        card, _ = b.create_card(
            "tech",
            {"id": 7000 + i, "url": "https://example.invalid/x", "title": f"Phone card {i}", "price": 100 + i},
            tab_id=tab,
        )
        b.db.execute(
            "UPDATE cards SET stage=?, eval_status='done', discard_reason=? WHERE id=?",
            (st, "overpriced" if st == "discarded" else None, card["id"]),
        )
    b.db.close()
    port = _free_port()
    env = {**os.environ, "FLIPBOARD_DEV": "1", "FLIPBOARD_DB": str(db)}
    env.pop("FLIPBOARD_ALLOWED_LOGINS", None)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from flipboard.cli import main; main()",
            "web",
            "--port",
            str(port),
            "--agent-port",
            "0",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/static/mobile.css", timeout=1)
            break
        except OSError:
            time.sleep(0.1)
    yield {"url": f"{url}/?tab={tab}"}
    proc.terminate()
    proc.wait(10)


@pytest.fixture(scope="module")
def chromium():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        exe = os.environ.get("PLAYWRIGHT_CHROMIUM")
        b = pw.chromium.launch(**({"executable_path": exe} if exe else {}))
        yield b
        b.close()


def _open(chromium, server, width, **kw):
    ctx = chromium.new_context(viewport={"width": width, "height": 800}, **kw)
    page = ctx.new_page()
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda e: errors.append(e))
    page.goto(server["url"])
    page.wait_for_function("typeof openCard === 'function'")
    return page, errors


def _visible_columns(page):
    return page.locator(".lane .column:visible").evaluate_all("els => els.map(e => e.dataset.stage)")


@browser
def test_phone_shows_one_stage_and_switches(chromium, server):
    page, errors = _open(chromium, server, 390, is_mobile=True, has_touch=True)
    assert _visible_columns(page) == ["candidate"]  # the busiest decision stage comes first
    pill = page.locator('#m-stages button[data-stage="candidate"]')
    assert pill.get_attribute("aria-pressed") == "true" and pill.locator("b").inner_text() == "5"
    page.locator('#m-stages button[data-stage="found"]').click()
    assert _visible_columns(page) == ["found"]
    assert page.locator(".column.m-active .card:visible").count() == 2
    page.evaluate("refreshBoard()")  # the 30 s refresh keeps the chosen stage
    page.wait_for_timeout(600)
    assert _visible_columns(page) == ["found"]
    assert page.evaluate("document.scrollingElement.scrollWidth") <= 390
    assert page.locator(".m-nav").is_visible()
    assert not errors


@browser
def test_phone_swipe_moves_between_stages(chromium, server):
    page, _ = _open(chromium, server, 390, is_mobile=True, has_touch=True)
    swipe = """dx => { const el = document.querySelector('.lanes');
      const t = (x) => new Touch({ identifier: 1, target: el, clientX: x, clientY: 300 });
      el.dispatchEvent(new TouchEvent('touchstart', { touches: [t(300)], changedTouches: [t(300)], bubbles: true }));
      el.dispatchEvent(new TouchEvent('touchend', { touches: [], changedTouches: [t(300 + dx)], bubbles: true })); }"""
    page.evaluate(swipe, -150)
    assert _visible_columns(page) == ["approved"]
    page.evaluate(swipe, 150)
    page.evaluate(swipe, 150)
    assert _visible_columns(page) == ["found"]


@browser
def test_phone_back_button_closes_card_and_drag_is_off(chromium, server):
    page, _ = _open(chromium, server, 390, is_mobile=True, has_touch=True)
    assert page.evaluate("[...document.querySelectorAll('.col-body')].every(el => Sortable.get(el).option('disabled'))")
    page.locator(".column.m-active .card").first.click()
    page.wait_for_selector("#panel:not(.hidden) .panel-head")
    assert page.evaluate("document.documentElement.classList.contains('m-locked')")
    page.go_back()
    page.wait_for_selector("#panel.hidden", state="attached")
    assert not page.evaluate("document.documentElement.classList.contains('m-locked')")
    assert page.url.endswith(server["url"].split("/", 3)[3])


@browser
def test_phone_search_opens_as_a_sheet(chromium, server):
    page, _ = _open(chromium, server, 390, is_mobile=True, has_touch=True)
    page.locator('[data-m-sheet=".new-search"]').click()
    sheet = page.locator(".search-popover")
    assert sheet.is_visible() and page.locator("#m-backdrop").is_visible()
    box = sheet.bounding_box()
    assert box["x"] == 0 and box["width"] == 390
    page.locator("#m-backdrop").click(position={"x": 10, "y": 10})
    assert not sheet.is_visible() and not page.locator("#m-backdrop").is_visible()


@browser
def test_desktop_board_is_unchanged(chromium, server):
    page, errors = _open(chromium, server, 1440)
    assert len(_visible_columns(page)) > 5
    for sel in (".m-nav", "#m-stages", "#m-backdrop", ".m-sheet-title"):
        assert not page.locator(sel).first.is_visible()
    assert page.evaluate("!document.documentElement.classList.contains('m-staged')")
    assert not page.evaluate(
        "[...document.querySelectorAll('.col-body')].some(el => Sortable.get(el).option('disabled'))"
    )
    assert page.locator(".new-search > summary").is_visible() and page.locator("header .settings-link").is_visible()
    page.locator(".column[data-stage='candidate'] .card").first.click()
    page.wait_for_selector("#panel:not(.hidden) .panel-head")
    assert page.locator("#panel").bounding_box()["width"] == 520
    assert not errors
