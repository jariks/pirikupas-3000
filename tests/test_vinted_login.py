"""Guarded automatic Vinted sign-in: one attempt, human-like, stops on CAPTCHA / verification / rejection."""

import asyncio
import json
from contextlib import asynccontextmanager

from flipboard import settings, status, vinted
from flipboard.board import Board
from flipboard.vinted import VintedMessenger, login_outcome

O = "https://www.vinted.lt"


class Loc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel

    @property
    def first(self):
        return self

    async def count(self):
        return self.page.counts(self.sel)

    async def wait_for(self, **kw):
        if not self.page.counts(self.sel):
            raise TimeoutError("not found")

    async def click(self):
        self.page.clicks.append(self.sel)
        if self.sel == vinted.SEL_SUBMIT:
            self.page.submit()

    async def all_inner_texts(self):
        return [self.page.error] if self.sel == vinted.SEL_FORM_ERROR and self.page.error else []


class Keyboard:
    def __init__(self, page):
        self.page = page

    async def type(self, text, delay=0):
        assert delay >= 60  # typed like a person, not pasted
        self.page.typed.append(text)


class LoginPage:
    """outcome: 'ok' | 'captcha' | 'verify' | 'reject' | 'already'"""

    def __init__(self, outcome):
        self.outcome, self.url = outcome, "about:blank"
        self.clicks, self.typed, self.closed, self.submitted = [], [], False, False
        self.keyboard, self.error = Keyboard(self), ""

    async def goto(self, url, **kw):
        self.url = O + "/inbox" if self.outcome == "already" else url

    async def wait_for_url(self, *a, **kw):
        pass

    async def wait_for_timeout(self, ms):
        pass

    def submit(self):
        self.submitted = True
        if self.outcome == "ok":
            self.url = O + "/inbox"
        elif self.outcome == "reject":
            self.error = "Neteisingas el. paštas arba slaptažodis"

    def logged_in(self):
        return self.outcome == "already" or (self.outcome == "ok" and self.submitted)

    def counts(self, sel):
        on_form = "/member/login" in self.url
        return {
            vinted.SEL_USERNAME: on_form, vinted.SEL_PASSWORD: on_form, vinted.SEL_SUBMIT: on_form,
            vinted.SEL_CHALLENGE: self.outcome == "captcha" and self.submitted,
            vinted.SEL_VERIFY: self.outcome == "verify" and self.submitted,
            vinted.SEL_AUTHENTICATED: self.logged_in(), vinted.SEL_LOGIN: on_form, vinted.SEL_FORM_ERROR: bool(self.error),
        }.get(sel, 0)  # fmt: skip

    def locator(self, sel):
        return Loc(self, sel)

    async def evaluate(self, js, path):
        return [200, '{"user": {"id": 5}}'] if self.logged_in() else [401, "{}"]

    async def close(self):
        self.closed = True


def run_login(outcome):
    page = LoginPage(outcome)
    m = VintedMessenger()

    @asynccontextmanager
    async def _browser():
        class Ctx:
            async def new_page(self):
                return page

        class B:
            contexts = [Ctx()]

        yield B()

    m._browser = _browser
    return asyncio.run(m.login("me@example.com", "s3cret-pw")), page


def test_successful_sign_in_types_like_a_person_and_closes_the_tab():
    out, page = run_login("ok")
    assert out["result"] == "signed_in" and page.closed
    assert page.typed == ["me@example.com", "s3cret-pw"] and page.clicks[-1] == vinted.SEL_SUBMIT
    assert "s3cret-pw" not in json.dumps(out)


def test_captcha_and_verification_stop_and_leave_the_tab_open_for_you():
    for outcome, result in (("captcha", "captcha"), ("verify", "verification")):
        out, page = run_login(outcome)
        assert out["result"] == result and not page.closed


def test_rejected_password_is_reported():
    out, page = run_login("reject")
    assert out["result"] == "rejected" and "Neteisingas" in out["detail"] and page.closed


def test_already_logged_in_types_nothing():
    out, page = run_login("already")
    assert out["result"] == "already" and page.typed == []


def test_login_outcome_unknown_without_evidence():
    assert login_outcome(url=O + "/member/login/email", logged_in=False, challenge=False, verification=False,
                         form_error="", still_on_form=True)["result"] == "unknown"  # fmt: skip


def checker(tmp_path, monkeypatch, outcome="signed_in"):
    monkeypatch.setenv("FLIPBOARD_SECRET_KEY_FILE", str(tmp_path / "k"))
    board = Board(tmp_path / "s.db")
    c = status.StatusChecker(board)
    calls = []

    async def fake_login(self, user, pw):
        calls.append(user)
        return {"result": outcome, "detail": outcome}

    async def fake_check():
        return {"status": "ok", "login_status": "logged_in", "detail": "account verified"}

    monkeypatch.setattr(VintedMessenger, "login", fake_login)
    monkeypatch.setattr(c, "vinted_login", fake_check)
    return board, c, calls


DOWN = {"status": "down", "login_status": "logged_out", "detail": "Vinted shows the login prompt"}


def test_auto_sign_in_only_with_saved_login_and_once_per_12_hours(tmp_path, monkeypatch):
    board, c, calls = checker(tmp_path, monkeypatch)
    assert "no Vinted login" in asyncio.run(c.vinted_autologin(DOWN))["detail"] and calls == []
    settings.save_login(board.db, "vinted", "me@example.com", "pw")
    assert asyncio.run(c.vinted_autologin(DOWN))["status"] == "ok" and calls == ["me@example.com"]
    again = asyncio.run(c.vinted_autologin(DOWN))
    assert "next one after 12 h" in again["detail"] and len(calls) == 1


def test_rejected_login_blocks_until_the_login_is_updated(tmp_path, monkeypatch):
    board, c, calls = checker(tmp_path, monkeypatch, outcome="rejected")
    settings.save_login(board.db, "vinted", "me@example.com", "wrong")
    asyncio.run(c.vinted_autologin(DOWN))
    alert = board.db.execute("SELECT message FROM health_events WHERE kind='status:vinted_autologin' AND level='alert'")
    assert "Update the Vinted login" in alert.fetchone()[0]
    state = json.loads(settings.get(board.db, "vinted_autologin_state"))
    settings.put(board.db, "vinted_autologin_state", json.dumps({**state, "at": "2000-01-01T00:00:00"}))  # 12 h passed
    assert "rejected the saved login" in c.autologin_blocked()
    board.db.execute("UPDATE settings SET updated_at='2099-01-01T00:00:00' WHERE key='login:vinted'")  # you fixed it
    assert c.autologin_blocked() is None


def test_captcha_alerts_with_ssh_steps_and_unknown_never_triggers_sign_in(tmp_path, monkeypatch):
    board, c, calls = checker(tmp_path, monkeypatch, outcome="captcha")
    settings.save_login(board.db, "vinted", "me@example.com", "pw")
    out = asyncio.run(c.vinted_autologin(DOWN))
    assert out["autologin"] == "captcha" and out["status"] == "down"
    msg = board.db.execute("SELECT message FROM health_events WHERE kind='status:vinted_autologin'").fetchone()[0]
    assert "chrome://inspect" in msg and "tab is open" in msg

    # A failed check (unknown) must not start a sign-in: run() only calls it for a confirmed logout.
    async def unknown_check():
        return {"status": "warn", "login_status": "unknown", "detail": "check failed"}

    board2, c2, calls2 = checker(tmp_path / "b", monkeypatch)
    settings.save_login(board2.db, "vinted", "me@example.com", "pw")
    monkeypatch.setattr(c2, "vinted_login", unknown_check)
    for name in ("browser", "skelbiu_login", "vinted_mcp", "codex"):
        async def ok():
            return {"status": "ok", "detail": ""}
        monkeypatch.setattr(c2, name, ok)
    asyncio.run(c2.run(force=True))
    assert calls2 == []
