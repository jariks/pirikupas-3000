"""Offline messaging tests. All pages are a local synthetic messenger, never real seller chats."""

import json
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from skelbiu_mcp.client import SkelbiuError
from skelbiu_mcp.messaging import Draft, Messaging, listing_id, safe_listing


@pytest.mark.parametrize("value", ["12345678", "https://www.skelbiu.lt/skelbimai/test-12345678.html",
                                   "/skelbimai/test-12345678.html"])
def test_safe_listing(value):
    assert safe_listing(value).endswith("12345678.html")
    assert listing_id(safe_listing(value)) == 12345678


@pytest.mark.parametrize("value", ["https://evil.test/skelbimai/123.html", "//evil.test/skelbimai/123.html",
                                   "https://www.skelbiu.lt/users/signin", "javascript:alert(1)",
                                   "https://www.skelbiu.lt/skelbimai/123.html?redirect=evil",
                                   "https://www.skelbiu.lt/skelbimai/123.html#x"])
def test_reject_bad_listing(value):
    with pytest.raises(SkelbiuError):
        safe_listing(value)


async def test_disabled(monkeypatch):
    monkeypatch.setenv("SKELBIU_CDP_ENDPOINT", "")
    with pytest.raises(SkelbiuError, match="disabled"):
        await Messaging().status()


async def test_invalid_and_expired_drafts():
    m = Messaging()
    with pytest.raises(SkelbiuError, match="expired"):
        await m.send("missing")
    m._drafts["old"] = Draft("123", 1, "hello", time.monotonic() - 601)
    with pytest.raises(SkelbiuError, match="expired"):
        await m.send("old")
    for text in (" ", "x" * 4001):
        with pytest.raises(SkelbiuError, match="characters"):
            await m.prepare("12345678", text)


# A tiny stand-in for the skelbiu messenger panel: same selectors, state kept in Python.
APP = """
<div id="m"></div>
<script>
const S = __STATE__;
function esc(t) { const d = document.createElement('div'); d.textContent = t; return d.innerHTML; }
function panel(id) {
  const c = S.chats[id];
  const msgs = c.messages.map(m => `<div class="messenger__conversation-message ${m.mine ? '' : 'messenger__conversation-message_notme'}"
      data-time="${m.t}"><div class="messenger__conversation-text">${esc(m.text)}</div></div>`).join('');
  const extra = S.duplicate ? '<textarea id="messenger__conversation_textarea"></textarea>' : '';
  document.getElementById('m').innerHTML = `<div class="messenger__conversation" data-chat-id="${id}">
    <div class="messenger__conversation-advert_link"><a href="${S.wrong_listing ? '/skelbimai/other-999.html' : c.path}">ad</a></div>
    ${msgs}<textarea id="messenger__conversation_textarea"></textarea>${extra}
    <span class="messenger__conversation-input-button_send" style="cursor: not-allowed;">&gt;</span></div>`;
  const t = document.querySelector('#messenger__conversation_textarea');
  const b = document.querySelector('.messenger__conversation-input-button_send');
  t.addEventListener('input', () => { b.style.cursor = t.value ? 'pointer' : 'not-allowed'; });
  b.addEventListener('click', () => {
    if (!t.value) return;
    fetch('/test-submit', {method: 'POST', body: JSON.stringify({id, text: t.value})});
    t.value = '';
  });
}
function openList() {
  fetch('https://msg.tuk.lt/rest/users/1/chats?offset=0&started_by=&answers=&isSaved=0').then(r => r.json()).then(list => {
    document.getElementById('m').innerHTML = list.map(c =>
      `<div class="messenger__chatlist-chatrow" data-id="${c.id}" onclick="panel(${c.id})">${c.id}</div>`).join('');
  });
}
</script>
"""


@pytest.fixture
async def ui():
    chrome = "/opt/google/chrome/chrome"
    if not Path(chrome).exists():
        pytest.skip("Optional browser integration tests need system Chrome")
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=chrome, headless=True, args=["--no-sandbox"])
        context = await browser.new_context()
        state = {
            "logged_in": True, "duplicate": False, "wrong_listing": False, "drop": False, "posted": 0,
            "close_fails": False,
            "chats": {
                "501": {"listing_id": 12345678, "path": "/skelbimai/iphone-12345678.html", "owner": 77, "user": 77,
                        "messages": [{"t": 1_000, "mine": True, "text": "Sveiki, ar dar aktualu?"},
                                     {"t": 2_000, "mine": False, "text": "Taip, 300 €"}]},
                "502": {"listing_id": 555, "path": "/skelbimai/mano-555.html", "owner": 1, "user": 88,
                        "messages": [{"t": 3_000, "mine": False, "text": "Ar galima pigiau?"}]},
            },
        }

        async def route(route):
            url = route.request.url
            if url.startswith("https://msg.tuk.lt/rest/"):
                body = [{"id": int(k), "advert": {"id": str(c["listing_id"]), "title": "t", "path_url": c["path"],
                                                  "owner_id": c["owner"]},
                         "user": {"id": c["user"]},
                         "messages": {"last": {"body": c["messages"][-1]["text"], "sent_time": 5}, "new": {"count": 1}}}
                        for k, c in state["chats"].items()]
                await route.fulfill(status=200, content_type="application/json", body=json.dumps(body),
                                    headers={"Access-Control-Allow-Origin": "*"})
                return
            path = url.split("www.skelbiu.lt", 1)[-1]
            if path.startswith("/test-submit"):
                state["posted"] += 1
                sent = json.loads(route.request.post_data)
                if not state["drop"]:
                    state["chats"][str(sent["id"])]["messages"].append(
                        {"t": int(time.time() * 1000), "mine": True, "text": sent["text"]})
                await route.fulfill(status=200, body="ok")
                return
            html = APP.replace("__STATE__", json.dumps(state))
            html += "" if state["logged_in"] else '<a href="/users/signin">Prisijungti</a>'
            html += '<button class="messenger__display-button" onclick="openList()">chat</button>'
            for k, c in state["chats"].items():
                if listing_id(path.split("?")[0]) == c["listing_id"]:
                    html += f'<button class="js-start-chat-button" onclick="panel({k})">Rašyti</button>'
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)

        await context.route("**/*", route)
        m = Messaging()

        @asynccontextmanager
        async def fake_page():
            page = await context.new_page()
            page.set_default_timeout(2000)
            try:
                yield page
            finally:
                await page.close()
            if state["close_fails"]:
                raise RuntimeError("browser went away")

        m._page = fake_page
        yield m, state
        await context.close()
        await browser.close()


async def test_inbox_sides(ui):
    m, _ = ui
    chats = {c["chat_id"]: c for c in await m.inbox()}
    assert chats[501]["side"] == "buy" and chats[501]["listing_id"] == 12345678
    assert chats[502]["side"] == "sell"
    assert chats[501]["listing_url"] == "https://www.skelbiu.lt/skelbimai/iphone-12345678.html"


async def test_read_chat(ui):
    m, _ = ui
    out = await m.read_chat(501)
    assert [(x["mine"], x["text"]) for x in out["messages"]] == [(True, "Sveiki, ar dar aktualu?"), (False, "Taip, 300 €")]
    assert out["listing_url"].endswith("iphone-12345678.html")
    with pytest.raises(SkelbiuError, match="not in the recent chat list"):
        await m.read_chat(999)


async def test_send_to_listing_verifies_and_never_duplicates(ui):
    m, state = ui
    r = await m.send_to_listing("12345678", "Galėčiau pasiūlyti 250 €")
    assert r["status"] == "delivered" and r["chat_id"] == 501 and state["posted"] == 1
    again = await m.send_to_listing("12345678", "Galėčiau pasiūlyti 250 €")
    assert again["status"] == "already_sent" and state["posted"] == 1


async def test_send_to_chat_and_unverified(ui):
    m, state = ui
    assert (await m.send_to_chat(502, "Ne, kaina galutinė."))["status"] == "delivered"
    state["drop"] = True
    r = await m.send_to_chat(502, "Ar dar domina?")
    assert r["status"] == "submitted_unverified" and state["posted"] == 2


async def test_refuses_before_sending(ui):
    m, state = ui
    state["wrong_listing"] = True
    with pytest.raises(SkelbiuError, match="different listing"):
        await m.send_to_listing("12345678", "Labas")
    state["wrong_listing"], state["duplicate"] = False, True
    with pytest.raises(SkelbiuError, match="unique chat composer"):
        await m.send_to_chat(501, "Labas")
    state["duplicate"], state["logged_in"] = False, False
    with pytest.raises(SkelbiuError, match="Log in"):
        await m.send_to_listing("12345678", "Labas")
    assert state["posted"] == 0


async def test_preview_then_single_send(ui):
    m, state = ui
    draft = await m.prepare("12345678", "Sveiki, ar parduotumėte už 270 €?")
    assert state["posted"] == 0 and draft["chat_id"] == 501
    assert (await m.prepare("12345678", draft["message"]))["draft_id"] == draft["draft_id"]
    result = await m.send(draft["draft_id"])
    assert result["status"] == "delivered" and state["posted"] == 1
    assert (await m.send(draft["draft_id"]))["retried"] is False
    assert state["posted"] == 1


async def test_error_after_click_is_not_reported_as_not_sent(ui):
    m, state = ui
    state["close_fails"] = True
    r = await m.send_to_chat(502, "Ar dar domina?")
    assert state["posted"] == 1 and r["status"] == "submitted_unverified"  # attempted; never "nothing sent"
    state["close_fails"] = False
    assert (await m.send_to_chat(502, "Ar dar domina?", dedupe_since_ms=0))["status"] == "already_sent"
    assert state["posted"] == 1
