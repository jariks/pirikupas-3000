"""Vinted login detection: only positive evidence decides; failed or ambiguous probes are 'unknown'."""

import asyncio
from contextlib import asynccontextmanager

import pytest

from flipboard import vinted
from flipboard.vinted import BrowserDisconnected, VintedMessenger, classify_auth, settle_session_refresh

O = "https://www.vinted.lt"


class FakeLocator:
    def __init__(self, n):
        self.n = n

    async def count(self):
        return self.n


class FakePage:
    """A page with a URL, a scripted /api/v2/users/current answer and header elements."""

    def __init__(self, url, api=(200, '{"user": {"id": 1}}'), authenticated=1, login=0, challenge=0,
                 refresh_to=None, api_after_refresh=None, evaluate_error=None):  # fmt: skip
        self.url, self.api, self.refresh_to, self.api_after_refresh = url, api, refresh_to, api_after_refresh
        self.ui = {"auth": authenticated, "login": login, "challenge": challenge}
        self.evaluate_error, self.gotos, self.closed = evaluate_error, [], False

    async def goto(self, url, **kw):
        self.gotos.append(url)
        if self.refresh_to is not None:  # Vinted's expired-token detour
            self.url = O + "/session-refresh?ref_url=%2Finbox"
        else:
            self.url = url

    async def wait_for_url(self, predicate, **kw):
        if self.refresh_to is None:
            raise TimeoutError("still on the session refresh page")
        self.url = self.refresh_to
        if self.api_after_refresh:
            self.api = self.api_after_refresh
        assert predicate(self.url)

    async def evaluate(self, js, path):
        if self.evaluate_error:
            raise self.evaluate_error
        return list(self.api)

    def locator(self, sel):
        if sel == vinted.SEL_AUTHENTICATED:
            return FakeLocator(self.ui["auth"])
        if sel == vinted.SEL_LOGIN:
            return FakeLocator(self.ui["login"])
        return FakeLocator(self.ui["challenge"])

    async def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


class FakeBrowser:
    def __init__(self, page, contexts=1):
        self.contexts = [FakeContext(page) for _ in range(contexts)]


def messenger(browser=None, error=None):
    m = VintedMessenger()

    @asynccontextmanager
    async def _browser():
        if error:
            raise error
        yield browser

    m._browser = _browser
    return m


def status_of(page, contexts=1):
    return asyncio.run(messenger(FakeBrowser(page, contexts)).status())


def test_authenticated_browser_with_accessible_inbox():
    st = status_of(FakePage(O + "/inbox"))
    assert st["login_status"] == "logged_in" and st["browser_connected"] and st["checked_at"]


def test_genuine_logged_out_session():
    page = FakePage(O + "/member/register/select_type?ref_url=%2Finbox",
                    api=(403, '{"code":106,"message_code":"access_denied"}'), authenticated=0, login=1)
    page.goto = lambda url, **kw: asyncio.sleep(0)  # Vinted already redirected to sign-up
    st = status_of(page)
    assert st["login_status"] == "logged_out"


def test_authenticated_session_with_legitimate_session_refresh_redirect():
    page = FakePage(O + "/inbox", api=(401, '{"code":"UNAUTHORIZED"}'), refresh_to=O + "/inbox",
                    api_after_refresh=(200, '{"user": {"id": 7}}'))
    st = status_of(page)
    assert st["login_status"] == "logged_in", st
    assert page.gotos == [O + "/inbox"]  # waited for Vinted's own redirect; never navigated to its ref_url


def test_session_refresh_that_never_finishes_is_unknown_not_logged_out():
    page = FakePage(O + "/inbox", api=(401, "{}"), authenticated=0)
    page.goto = lambda url, **kw: setattr(page, "url", O + "/session-refresh?ref_url=%2Finbox") or asyncio.sleep(0)
    assert status_of(page)["login_status"] == "unknown"


@pytest.mark.parametrize("url", ["https://accounts.google.com/o/oauth2", "https://www.vinted.pl/inbox",
                                 "https://evil.example/vinted.lt/inbox", "http://www.vinted.lt/inbox"])
def test_unexpected_redirects_and_country_mismatch_are_unknown(url):
    page = FakePage(url, api=(200, '{"user": {"id": 1}}'))
    page.goto = lambda u, **kw: asyncio.sleep(0)
    st = status_of(page)
    assert st["login_status"] == "unknown" and "not www.vinted.lt" in st["reason"]


def test_probe_failure_and_timeouts_are_unknown():
    assert status_of(FakePage(O + "/inbox", evaluate_error=RuntimeError("boom"), authenticated=0))[
        "login_status"] == "unknown"

    page = FakePage(O + "/inbox")

    async def slow(url, **kw):
        raise TimeoutError("navigation timeout")

    page.goto = slow
    st = status_of(page)
    assert st["login_status"] == "unknown" and st["browser_connected"] and "TimeoutError" in st["reason"]


def test_api_401_without_a_login_prompt_is_unknown():
    st = status_of(FakePage(O + "/inbox", api=(401, "{}"), authenticated=0, login=0))
    assert st["login_status"] == "unknown"


def test_challenge_is_unknown_and_asks_for_the_user():
    st = status_of(FakePage(O + "/inbox", api=(403, "{}"), authenticated=0, challenge=1))
    assert st["login_status"] == "unknown" and st.get("needs_user")


def test_browser_disconnected():
    st = asyncio.run(messenger(error=BrowserDisconnected("Cannot connect")).status())
    assert st == {**st, "browser_connected": False, "login_status": "unknown"}


def test_wrong_number_of_browser_contexts_is_unknown():
    st = status_of(FakePage(O + "/inbox"), contexts=2)
    assert st["login_status"] == "unknown" and "context" in st["reason"]


def test_api_call_retries_once_through_session_refresh():
    page = FakePage(O + "/inbox", api=(401, "{}"), refresh_to=O + "/inbox", api_after_refresh=(200, '{"user": {"id": 3}}'))
    assert asyncio.run(VintedMessenger()._get(page, "/api/v2/users/current"))["user"]["id"] == 3


def test_api_call_on_real_logout_raises_logged_out_and_on_doubt_unknown():
    out = FakePage(O + "/member/login", api=(403, "{}"), authenticated=0, login=1)
    out.goto = lambda u, **kw: asyncio.sleep(0)
    with pytest.raises(vinted.VintedLoggedOut):
        asyncio.run(VintedMessenger()._get(out, "/api/v2/inbox"))
    doubt = FakePage(O + "/inbox", api=(401, "{}"), authenticated=1)
    doubt.goto = lambda u, **kw: asyncio.sleep(0)
    with pytest.raises(vinted.VintedAuthUnknown):
        asyncio.run(VintedMessenger()._get(doubt, "/api/v2/inbox"))


def test_classify_auth_requires_positive_evidence():
    base = dict(contexts=1, url=O + "/inbox", api_status=200, api_user=False, authenticated_ui=True, login_ui=False,
                challenge=False)
    assert classify_auth(**base)["login_status"] == "unknown"  # HTTP 200 without the account is not proof
    assert classify_auth(**{**base, "api_user": True})["login_status"] == "logged_in"
    assert classify_auth(**{**base, "api_status": 403, "login_ui": True})["login_status"] == "unknown"  # header says in
    asyncio.run(settle_session_refresh(FakePage(O + "/inbox")))  # nothing to wait for


def test_mcp_errors_are_not_hidden_behind_task_groups(monkeypatch):
    import contextlib

    @contextlib.asynccontextmanager
    async def fake_stdio(params):
        try:
            yield (None, None)
        except BaseException as e:
            raise BaseExceptionGroup("unhandled errors in a TaskGroup", [e]) from None

    class FakeSession:
        def __init__(self, r, w):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def initialize(self):
            pass

    import mcp.client.stdio

    monkeypatch.setattr(mcp.client.stdio, "stdio_client", fake_stdio)
    monkeypatch.setattr("mcp.ClientSession", FakeSession)

    async def go():
        async with vinted.mcp_session():
            raise vinted.VintedError("Listing redirected outside the supported listing; nothing was sent.")

    with pytest.raises(vinted.VintedError, match="nothing was sent"):
        asyncio.run(go())


async def test_mcp_initialization_timeout_is_bounded(monkeypatch):
    import contextlib
    from unittest.mock import AsyncMock

    import mcp.client.stdio

    cancelled = []

    async def initialize():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    @contextlib.asynccontextmanager
    async def fake_stdio(params):
        yield None, None

    session = AsyncMock()
    session.__aenter__.return_value = session
    session.initialize.side_effect = initialize
    monkeypatch.setattr(mcp.client.stdio, "stdio_client", fake_stdio)
    monkeypatch.setattr("mcp.ClientSession", lambda *args: session)
    monkeypatch.setattr(vinted, "MCP_TIMEOUT", 0.01)
    with pytest.raises(vinted.VintedError, match="initialization timed out"):
        async with vinted.mcp_session():
            pytest.fail("a session that never initialized was exposed")
    assert cancelled == [True]


def test_send_confirms_delivery_for_uuid_conversations(monkeypatch):
    import contextlib

    m = VintedMessenger()
    seen = []

    async def fake_read_chat(chat_id):
        import time

        seen.append(chat_id)
        msgs = [] if len(seen) == 1 else [{"time_ms": time.time() * 1000, "mine": True, "text": "Labas, gal 150 €?"}]
        return {"chat_id": 25813025172, "messages": msgs}

    @contextlib.asynccontextmanager
    async def fake_session():
        yield object()

    async def fake_call(session, tool, args):
        if tool == "prepare_message":
            return {"draftId": "d1", "conversationUrl": "https://www.vinted.lt/inbox/01a1722b-a2b8-7980-b83c-68ba249dc2fb"}
        return {"status": "submitted_unverified", "conversationUrl": "https://www.vinted.lt/inbox/01a1722b-a2b8-7980-b83c-68ba249dc2fb"}

    monkeypatch.setattr(vinted, "mcp_session", fake_session)
    monkeypatch.setattr(vinted, "call", fake_call)
    monkeypatch.setattr(m, "read_chat", fake_read_chat)
    r = asyncio.run(m.send_to_listing("https://www.vinted.lt/items/10495534206-iphone", "Labas, gal 150 €?"))
    assert r == {"status": "delivered", "chat_id": 25813025172}
    assert seen == ["01a1722b-a2b8-7980-b83c-68ba249dc2fb", 25813025172]
    assert m.item_of_chat[25813025172] == 10495534206
    with pytest.raises(vinted.VintedError):
        vinted._conv_token("../items/1")
