import io
import logging
from pathlib import Path

import pytest
import uvicorn
from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from test_engine import candidate
from test_web import HDR
from test_web import client as client  # noqa: PLC0414 (pytest fixture)

from flipboard.web.app import HERE


def _launch(browser_type):
    if not Path(browser_type.executable_path).exists():
        pytest.skip(f"Optional browser tests need playwright install {browser_type.name}")
    try:
        return browser_type.launch()
    except PlaywrightError as exc:
        if "missing dependencies" in str(exc) or "error while loading shared libraries" in str(exc):
            pytest.skip(f"Optional {browser_type.name} test needs browser system libraries")
        raise


def test_all_template_forms_post_to_an_endpoint():
    import re

    for path in (HERE / "templates").glob("*.html"):
        for form in re.findall(r"<form\b[^>]*>", path.read_text()):
            assert 'method="post"' in form, (path.name, form)
            assert 'action="/' in form, (path.name, form)


@pytest.mark.parametrize("browser_name", ["chromium", "webkit"])
def test_enter_never_sends_but_click_still_sends(client, monkeypatch, browser_name):
    monkeypatch.setenv("FLIPBOARD_MESSAGING", "1")
    c, board = client
    card_id = candidate(board)
    html = c.get(f"/card/{card_id}", headers=HDR).text
    form = str(BeautifulSoup(html, "html.parser").select_one("form.approve"))
    with sync_playwright() as pw:
        browser_type = getattr(pw, browser_name)
        browser = _launch(browser_type)
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content(form)
        page.add_script_tag(content=(HERE / "static" / "board.js").read_text())
        page.evaluate("""() => {
          window.requests = [];
          post = async (url, body) => { requests.push(Object.fromEntries(body)); return {ok: true}; };
          afterWrite = () => {}; toast = () => {};
        }""")
        for field in ("offer_cap", "total_cap"):
            page.locator(f"[name={field}]").press("Enter")
            assert page.evaluate("requests.length") > 0
            assert not page.evaluate("requests.at(-1).send")
        page.locator("button[name=send]").click()
        assert page.evaluate("requests.at(-1).send") == "1"
        # An old send click must not remain the submitter when the browser synthesizes the next click.
        page.locator("[name=offer_cap]").press("Enter")
        assert not page.evaluate("requests.at(-1).send")
        # Approved cards use the same safe default; textarea Enter must remain a newline.
        board.move(card_id, "approved", "human", {"offer_cap": 280, "total_cap": 290})
        html = c.get(f"/card/{card_id}", headers=HDR).text
        form = str(BeautifulSoup(html, "html.parser").select_one("form.approve"))
        page.set_content(form)
        page.locator("textarea").press("Enter")
        assert not page.evaluate("requests.at(-1).send")
        browser.close()


def test_access_logger_after_cli_uvicorn_configuration(client):
    c, _ = client
    logger = logging.getLogger("uvicorn.access")
    old_handlers, old_level, old_propagate = logger.handlers[:], logger.level, logger.propagate
    output = io.StringIO()
    try:
        # cli._web constructs both configs after importing the web app.
        uvicorn.Config(c.app, proxy_headers=False, log_level="info")
        uvicorn.Config(c.app, host="127.0.0.1", port=8001, log_level="info")
        handler = logging.StreamHandler(output)
        handler.setFormatter(uvicorn.logging.AccessFormatter('%(request_line)s %(status_code)s', use_colors=False))
        logger.handlers = [handler]
        logger.propagate = False
        path = "/settings?password=secret-a&pass=secret-b&TOKEN=secret-c&pass%77ord=secret-d&access_token=secret-e&x=visible"
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:1234", "GET", path, "1.1", 200)
        logged = output.getvalue()
        assert all(f"secret-{x}" not in logged for x in "abcde")
        assert "x=visible" in logged and logged.count("[redacted]") == 5
    finally:
        logger.handlers, logger.level, logger.propagate = old_handlers, old_level, old_propagate


def test_password_form_without_javascript_uses_post(client):
    c, _ = client
    html = c.get("/settings", headers=HDR).text
    with sync_playwright() as pw:
        browser = _launch(pw.chromium)
        page = browser.new_page(java_script_enabled=False)
        submitted = []

        def intercept(route):
            request = route.request
            if request.is_navigation_request() and (request.method == "POST" or "?" in request.url):
                submitted.append((request.method, request.url, request.post_data))
                route.fulfill(status=403, body="csrf check failed")
            else:
                route.fulfill(body=html, content_type="text/html")

        page.route("**/*", intercept)
        page.goto("https://board.test/settings")
        form = page.locator("form.login").first
        form.locator("[name=username]").fill("test-user")
        form.locator("[name=password]").fill("test-password")
        with page.expect_navigation():
            form.locator("button").click()
        assert len(submitted) == 1
        method, url, body = submitted[0]
        assert method == "POST"
        assert url == "https://board.test/settings/login/skelbiu"
        assert "password=test-password" in body
        browser.close()
