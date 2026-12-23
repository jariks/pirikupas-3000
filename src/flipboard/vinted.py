"""Vinted for the board: search and item details through the Vinted MCP, chats through the logged-in browser.

- Search, item details and sending go through the Vinted MCP server (the same one nanobot uses), started as a stdio
  subprocess per batch of calls. Its `send_message` opens the item's conversation in the shared, logged-in Chrome and
  makes one attempt; it never touches offer, purchase or acceptance buttons.
- Reading conversations uses Vinted's own JSON endpoints from a page in that browser (`/api/v2/inbox`,
  `/api/v2/conversations/<id>`), which say who wrote each message. Nothing is written that way.

Vinted handles payment, the delivery address and shipping itself, so messages never ask the seller about them.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from skelbiu_mcp.bargain import norm
from skelbiu_mcp.client import SkelbiuError
from skelbiu_mcp.messaging import Messaging

COUNTRY = os.environ.get("FLIPBOARD_VINTED_COUNTRY", "lt")
ORIGIN = f"https://www.vinted.{COUNTRY}"
MCP_COMMAND = os.environ.get("FLIPBOARD_VINTED_MCP", "/opt/vinted-mcp/source/dist/bundle.js")
MCP_TIMEOUT = 180  # browser authentication refresh alone can take 80 seconds
ITEM_RX = re.compile(r"vinted\.[a-z.]+/items/(\d+)")
# New inbox addresses use a UUID; the API also accepts it and returns the numeric conversation id.
CONV_RX = re.compile(r"/inbox/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[1-9]\d*)(?:[/?#]|$)", re.I)
# Costs of buying on Vinted besides the price: buyer protection (0.70 € + 5 %) and typical shipping.
BUYER_FEE_FIXED, BUYER_FEE_PCT, SHIPPING = 0.70, 0.05, 6.0
# A seller who wants to be paid outside Vinted's checkout takes away the buyer protection: a classic scam setup.
# Matched on normalized (lowercase, no diacritics) text, in Lithuanian and English.
OFF_PLATFORM_PAYMENT_RX = re.compile(
    r"\b(paypal|revolut|western union|moneygram|paysera|kripto\w*|crypto\w*|bitcoin|btc|usdt|"
    r"whats ?app|telegram|viber|"
    r"pavedim\w*|perved\w*|banko saskait\w*|i saskait\w*|bank transfer|iban|"
    r"grynais|grynuos\w*|cash|"
    r"ne per vinted|ne vinted|be vinted|apeinant vinted|uz vinted ribu|"
    r"outside (of )?vinted|not (through|via|on) vinted|off vinted|without vinted)\b"
)
_PAYMENT_NEG = re.compile(r"\b(no|not|never|without|don'?t|jokiu|jokio|nepriimu|nepriimam|neimu)\s+$")


def off_platform_payment(text: str | None) -> str | None:
    """The phrase where the seller asks to pay or arrange the deal outside Vinted, if any ('no PayPal' is fine)."""
    t = norm(text)
    for m in OFF_PLATFORM_PAYMENT_RX.finditer(t):
        if not _PAYMENT_NEG.search(t[max(0, m.start() - 15) : m.start()]):
            return m.group(0)
    return None


class VintedError(SkelbiuError):
    """Same base as Skelbiu errors so the chat code treats both platforms alike."""


class BrowserDisconnected(VintedError):
    pass


def is_vinted(url: str | None) -> bool:
    return bool(url and ITEM_RX.search(url))


def item_id(url: str | None) -> int | None:
    m = ITEM_RX.search(url or "")
    return int(m.group(1)) if m else None


def _conv_token(chat_id: int | str) -> str:
    token = str(chat_id)
    if not CONV_RX.search(f"/inbox/{token}"):
        raise VintedError("invalid Vinted conversation id")
    return token


def buyer_costs(price: float) -> float:
    return round(BUYER_FEE_FIXED + price * BUYER_FEE_PCT + SHIPPING, 2)


def _price(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*EUR", str(value or ""))
    return float(m.group(1).replace(",", ".")) if m else None


def _country_hint(price: Any) -> str | None:
    cur = re.search(r"[A-Z]{3}", str(price or ""))
    return {"PLN": "Lenkija", "CZK": "Čekija", "HUF": "Vengrija", "RON": "Rumunija", "SEK": "Švedija",
            "DKK": "Danija", "GBP": "JK"}.get(cur.group(0)) if cur else None  # fmt: skip


# --- MCP client ----------------------------------------------------------------------------------------------------


@asynccontextmanager
async def mcp_session():  # type: ignore[no-untyped-def]
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**os.environ, "VINTED_CDP_ENDPOINT": os.environ.get("SKELBIU_CDP_ENDPOINT", "http://127.0.0.1:9222"),
           "VINTED_PROFILE_DIR": os.environ.get("VINTED_PROFILE_DIR", "/var/lib/flipboard/vinted-mcp")}
    params = StdioServerParameters(command="node", args=[MCP_COMMAND], env=env)
    try:
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            try:
                await asyncio.wait_for(session.initialize(), timeout=MCP_TIMEOUT)
            except TimeoutError:
                raise VintedError(f"Vinted MCP initialization timed out after {MCP_TIMEOUT:g}s") from None
            yield session
    except BaseExceptionGroup as group:  # the MCP client's task group hides the real error; show it
        leaf: BaseException = group
        while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
            leaf = leaf.exceptions[0]
        raise leaf from None


async def call(session: Any, tool: str, args: dict[str, Any]) -> Any:
    try:
        res = await asyncio.wait_for(session.call_tool(tool, args), timeout=MCP_TIMEOUT)
    except TimeoutError:
        raise VintedError(f"Vinted MCP {tool} timed out after {MCP_TIMEOUT:g}s") from None
    text = "".join(getattr(c, "text", "") for c in res.content)
    if getattr(res, "is_error", False) or getattr(res, "isError", False) or text.startswith("Error"):
        raise VintedError(text[:300] or f"{tool} failed")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def to_listing(item: dict[str, Any]) -> dict[str, Any]:
    """A Vinted search result in the shape the board uses for listings."""
    return {
        "id": int(item["id"]),
        "url": item.get("url") or f"{ORIGIN}/items/{item['id']}",
        "title": item.get("title"),
        "price": _price(item.get("price")),
        "location": item.get("location") or item.get("city"),
        "image": (item.get("photo") or {}).get("url") if isinstance(item.get("photo"), dict) else item.get("photo"),
        "platform": "vinted",
        "seller_login": item.get("seller"),
    }


async def search(params: dict[str, Any], limit: int = 60) -> list[dict[str, Any]]:
    args: dict[str, Any] = {"query": params.get("keywords") or "", "country": COUNTRY, "limit": min(limit, 100),
                            "sortBy": "newest_first"}  # fmt: skip
    if params.get("price_min"):
        args["priceMin"] = params["price_min"]
    if params.get("price_max"):
        args["priceMax"] = params["price_max"]
    async with mcp_session() as s:
        data = await call(s, "search_items", args)
    items = data.get("items", []) if isinstance(data, dict) else []
    return [x for x in (to_listing(i) for i in items) if x["price"]]


async def get_item(url: str) -> dict[str, Any]:
    """Item details in the shape of skelbiu's parse_detail, enough for evaluation and the seller profile."""
    async with mcp_session() as s:
        d = await call(s, "get_item", {"url": url.split("?")[0], "country": COUNTRY})
    if not isinstance(d, dict):
        raise VintedError(f"unexpected item response: {str(d)[:200]}")
    seller = d.get("seller") if isinstance(d.get("seller"), dict) else {}
    closed = bool(d.get("isSold") or d.get("isClosed") or d.get("isReserved")
                  or str(d.get("status", "")).lower() in ("sold", "closed", "reserved"))  # fmt: skip
    return {
        "title": d.get("title"),
        "price": _price(d.get("price")),  # only EUR prices; others keep the search price
        "description": d.get("description") or "",
        "photos": d.get("photos") or [],
        "params": [x for x in (d.get("brand"), d.get("condition"), d.get("category")) if x],
        # Vinted does not show the seller's town on the item; the currency hints at the country.
        "location": seller.get("city") or d.get("location") or _country_hint(d.get("price")),
        "status": "sold" if closed else "active",
        "seller": {
            "name": seller.get("username") or seller.get("login"),
            "registered": None,
            "ads_posted": seller.get("itemCount"),
            "verified": False,
            "reviews": seller.get("ratingCount"),
            "rating": seller.get("rating"),
            "profile_url": seller.get("profileUrl"),
        },
        "views": d.get("viewCount"),
        "bookmarks": d.get("favourites"),
    }


# --- chats -----------------------------------------------------------------------------------------------------------

_FETCH = """async (u) => { const r = await fetch(u, {credentials: 'include', headers: {accept: 'application/json'}});
  return [r.status, await r.text()]; }"""


def _ms(ts: str | None) -> int:
    if not ts:
        return 0
    try:
        return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


class VintedLoggedOut(VintedError):
    """Vinted positively shows the logged-out state (login prompt / sign-up redirect)."""


class VintedAuthUnknown(VintedError):
    """The login check could not decide (redirect, challenge, timeout, wrong browser): not a logout."""


# Evidence on vinted.lt (checked 2026-10-25): logged in → the header links to /inbox and /api/v2/users/current
# returns the account; an expired access token → Vinted's own same-origin /session-refresh?ref_url=… page, which
# renews it from the session and returns; logged out → /inbox redirects to /member/register… or /member/login…,
# the header shows the login button, and the API answers 401/403.
SESSION_REFRESH = "/session-refresh"
LOGIN_PATHS = ("/member/register", "/member/login", "/member/signup")
SEL_AUTHENTICATED = 'header a[href="/inbox"], [data-testid="header-conversations-button"], [data-testid="user-menu-button"]'
SEL_LOGIN = '[data-testid="header--login-button"], [data-testid="login-form"], input[type="password"]'
SEL_CHALLENGE = 'iframe[src*="captcha-delivery.com"], iframe[src*="hcaptcha"], iframe[src*="recaptcha"]'
# Login form (vinted.lt, 2026-10-25): /member/login/email with #username, #password and a submit button.
LOGIN_URL = ORIGIN + "/member/login/email?ref_url=%2Finbox"
SEL_USERNAME, SEL_PASSWORD = "input#username", "input#password"
SEL_SUBMIT = 'form:has(input#password) button[type="submit"]'
SEL_VERIFY = ('input[autocomplete="one-time-code"], input[name*="code" i], input[name*="verification" i], '
              '[data-testid*="verification" i], [data-testid*="two-factor" i]')
SEL_FORM_ERROR = 'form:has(input#password) [role="alert"], form:has(input#password) [class*="error" i]'


def classify_auth(*, contexts: int, url: str, api_status: int | None, api_user: bool, authenticated_ui: bool,
                  login_ui: bool, challenge: bool, origin: str = ORIGIN) -> dict[str, Any]:  # fmt: skip
    """Decide the login state from evidence. Only positive evidence gives logged_in or logged_out."""
    from urllib.parse import urlsplit

    def out(state: str, reason: str, **extra: Any) -> dict[str, Any]:
        return {"browser_connected": True, "login_status": state, "reason": reason, **extra}

    if contexts != 1:
        return out("unknown", f"expected one browser context, found {contexts}")
    u, want = urlsplit(url), urlsplit(origin)
    if u.scheme != "https" or u.hostname not in (want.hostname, (want.hostname or "").removeprefix("www.")):
        return out("unknown", f"the check ended on {u.hostname or url!r}, not {want.hostname} (other site or country)")
    if challenge:
        return out("unknown", "Vinted shows a CAPTCHA/challenge: solve it in the server's Chrome", needs_user=True)
    if api_status == 200 and api_user:
        return out("logged_in", "account verified (/api/v2/users/current)")
    if u.path.startswith(SESSION_REFRESH):
        return out("unknown", "Vinted's session refresh did not finish")
    if api_status in (401, 403) and not authenticated_ui and (login_ui or u.path.startswith(LOGIN_PATHS)):
        return out("logged_out", "Vinted shows the login prompt")
    detail = f"API answered {api_status}" if api_status is not None else "the API probe failed"
    return out("unknown", f"{detail}; no clear logged-in or logged-out evidence")


# Vinted's session-refresh page waits up to 60 s for another tab that claims to be refreshing (localStorage
# "session_refresh_status".isPending) before refreshing itself; a tab closed mid-refresh leaves that flag set. So wait
# past 60 s and never close the page early, or the probe itself keeps the session from refreshing.
SESSION_REFRESH_WAIT_MS = 80000


async def settle_session_refresh(page: Any, origin: str = ORIGIN, timeout_ms: int = SESSION_REFRESH_WAIT_MS) -> None:
    """Let Vinted's own /session-refresh page renew the access token and return. Only waits for that same-origin
    redirect; never navigates to its ref_url or anywhere else, and never touches the site's storage."""
    from urllib.parse import urlsplit

    def done(url: Any) -> bool:
        u = urlsplit(str(url))
        return f"{u.scheme}://{u.netloc}" != origin or not u.path.startswith(SESSION_REFRESH)

    if not done(page.url):
        try:
            await page.wait_for_url(done, timeout=timeout_ms, wait_until="domcontentloaded")
        except Exception:
            pass  # still refreshing: classify_auth reports it as unknown


def login_outcome(*, url: str, logged_in: bool, challenge: bool, verification: bool, form_error: str,
                  still_on_form: bool) -> dict[str, str]:  # fmt: skip
    """What happened after submitting the login form."""
    if logged_in:
        return {"result": "signed_in", "detail": "Vinted session verified after sign-in"}
    if challenge:
        return {"result": "captcha", "detail": "Vinted shows a CAPTCHA"}
    if verification or any(k in url for k in ("verification", "two_factor", "two-factor", "2fa")):
        return {"result": "verification", "detail": "Vinted asks for a verification code (email/SMS)"}
    if still_on_form and form_error:
        return {"result": "rejected", "detail": f"Vinted rejected the login: {form_error[:120]}"}
    return {"result": "unknown", "detail": "no clear result after submitting the form"}


class VintedMessenger:
    """The chat interface (see chat.Messenger) for Vinted."""

    def __init__(self) -> None:
        self._me: int | None = None
        self.item_of_chat: dict[int, int] = {}
        self.side_of_chat: dict[int, str] = {}

    @asynccontextmanager
    async def _browser(self):  # type: ignore[no-untyped-def]
        from playwright.async_api import async_playwright

        endpoint = os.environ.get("SKELBIU_CDP_ENDPOINT", "http://127.0.0.1:9222")
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.connect_over_cdp(endpoint)
            except Exception:
                raise BrowserDisconnected(f"Cannot connect to the logged-in browser at {endpoint}.") from None
            yield browser

    @asynccontextmanager
    async def _page(self):  # type: ignore[no-untyped-def]
        async with self._browser() as browser:
            if len(browser.contexts) != 1:
                raise VintedAuthUnknown(f"expected one browser context, found {len(browser.contexts)}")
            page = await browser.contexts[0].new_page()
            try:
                await page.goto(ORIGIN + "/inbox", wait_until="domcontentloaded")
                await settle_session_refresh(page)
                yield page
            finally:
                await page.close()  # never close the shared browser or its context

    async def _evidence(self, page: Any, contexts: int = 1) -> dict[str, Any]:
        try:
            status, text = await page.evaluate(_FETCH, "/api/v2/users/current")
        except Exception:
            status, text = None, ""
        try:
            user = bool(json.loads(text).get("user", {}).get("id")) if status == 200 else False
        except (json.JSONDecodeError, AttributeError):
            user = False
        count = lambda sel: page.locator(sel).count()  # noqa: E731
        try:
            authenticated, login, challenge = await count(SEL_AUTHENTICATED), await count(SEL_LOGIN), await count(
                SEL_CHALLENGE)
        except Exception:
            authenticated = login = challenge = 0
        return classify_auth(contexts=contexts, url=page.url, api_status=status, api_user=user,
                             authenticated_ui=bool(authenticated), login_ui=bool(login), challenge=bool(challenge))  # fmt: skip

    async def _get(self, page: Any, path: str, retried: bool = False) -> dict[str, Any]:
        status, text = await page.evaluate(_FETCH, path)
        if status in (401, 403):
            if not retried:  # usually an expired access token: reload our own inbox to let Vinted refresh it
                await page.goto(ORIGIN + "/inbox", wait_until="domcontentloaded")
                await settle_session_refresh(page)
                return await self._get(page, path, retried=True)
            ev = await self._evidence(page)
            if ev["login_status"] == "logged_out":
                raise VintedLoggedOut("Log in to Vinted in the connected browser first (Vinted shows the login prompt).")
            raise VintedAuthUnknown(f"Vinted login check failed: {ev['reason']}")
        if status != 200:
            raise VintedError(f"Vinted returned {status} for {path.split('?')[0]}")
        return json.loads(text)

    async def _whoami(self, page: Any) -> int:
        if self._me is None:
            self._me = int((await self._get(page, "/api/v2/users/current"))["user"]["id"])
        return self._me

    async def status(self) -> dict[str, Any]:
        """Structured login state; never raises. login_status is logged_in, logged_out or unknown."""
        from .db import now

        try:
            async with self._browser() as browser:
                contexts = len(browser.contexts)
                if contexts != 1:
                    result = classify_auth(contexts=contexts, url=ORIGIN, api_status=None, api_user=False,
                                           authenticated_ui=False, login_ui=False, challenge=False)  # fmt: skip
                else:
                    page = await browser.contexts[0].new_page()
                    try:
                        await page.goto(ORIGIN + "/inbox", wait_until="domcontentloaded", timeout=30000)
                        await settle_session_refresh(page)
                        result = await self._evidence(page, contexts)
                    finally:
                        await page.close()
        except BrowserDisconnected as e:
            result = {"browser_connected": False, "login_status": "unknown", "reason": str(e)}
        except Exception as e:  # timeouts, navigation errors: a failed probe is not a logout
            result = {"browser_connected": True, "login_status": "unknown",
                      "reason": f"login check failed: {type(e).__name__}"}  # fmt: skip
        return {**result, "checked_at": now()}

    async def login(self, username: str, password: str) -> dict[str, Any]:
        """One sign-in attempt in the shared, real (Xvfb) Chrome, typed like a person. Never retried here.

        On a CAPTCHA or a verification step the tab is left open at that step, so you can finish it over the SSH
        tunnel (chrome://inspect or VNC). The password is never logged or returned."""
        import random

        async with self._browser() as browser:
            if len(browser.contexts) != 1:
                return {"result": "unknown", "detail": f"expected one browser context, found {len(browser.contexts)}"}
            page = await browser.contexts[0].new_page()
            keep_open = False
            try:
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
                await settle_session_refresh(page)
                if (await self._evidence(page))["login_status"] == "logged_in":
                    return {"result": "already", "detail": "already logged in"}
                if await page.locator(SEL_CHALLENGE).count():
                    keep_open = True
                    return {"result": "captcha", "detail": "Vinted shows a CAPTCHA before the login form"}
                try:
                    await page.locator(SEL_USERNAME).wait_for(state="visible", timeout=15000)
                except Exception:
                    return {"result": "unknown", "detail": "the Vinted login form was not found (page changed?)"}
                pause = lambda a, b: page.wait_for_timeout(random.randint(a, b))  # noqa: E731
                await page.locator(SEL_USERNAME).click()
                await pause(300, 800)
                await page.keyboard.type(username, delay=random.randint(60, 140))
                await pause(400, 1000)
                await page.locator(SEL_PASSWORD).click()
                await pause(300, 700)
                await page.keyboard.type(password, delay=random.randint(60, 140))
                await pause(600, 1500)
                await page.locator(SEL_SUBMIT).first.click()
                for _ in range(25):  # up to ~25 s for Vinted to answer
                    await page.wait_for_timeout(1000)
                    if "/member/login" not in page.url or await page.locator(SEL_CHALLENGE).count() \
                            or await page.locator(SEL_VERIFY).count():
                        break
                await settle_session_refresh(page)
                ev = await self._evidence(page)
                errors = [t.strip() for t in await page.locator(SEL_FORM_ERROR).all_inner_texts() if t.strip()]
                outcome = login_outcome(
                    url=page.url, logged_in=ev["login_status"] == "logged_in",
                    challenge=bool(await page.locator(SEL_CHALLENGE).count()),
                    verification=bool(await page.locator(SEL_VERIFY).count()),
                    form_error=" ".join(errors), still_on_form=bool(await page.locator(SEL_PASSWORD).count()),
                )  # fmt: skip
                keep_open = outcome["result"] in ("captcha", "verification")
                return outcome
            except Exception as e:
                return {"result": "unknown", "detail": f"sign-in failed: {type(e).__name__}"}
            finally:
                if not keep_open:
                    await page.close()

    async def inbox(self) -> list[dict[str, Any]]:
        """Recent conversations. The list does not name the item, so each changed one is opened (read-only)."""
        out = []
        async with self._page() as page:
            await self._whoami(page)
            data = await self._get(page, "/api/v2/inbox?page=1&per_page=30")
            for c in data.get("conversations", []):
                cid = int(c["id"])
                if cid not in self.item_of_chat:
                    conv = (await self._get(page, f"/api/v2/conversations/{cid}")).get("conversation", {})
                    tx = conv.get("transaction") or {}
                    if tx.get("item_id"):
                        self.item_of_chat[cid] = int(tx["item_id"])
                        self.side_of_chat[cid] = "sell" if tx.get("current_user_side") == "seller" else "buy"
                lid = self.item_of_chat.get(cid)
                out.append({"chat_id": cid, "listing_id": lid, "platform": "vinted",
                            "side": self.side_of_chat.get(cid, "buy"), "title": c.get("description"),
                            "last_time": c.get("updated_at")})  # fmt: skip
        return out

    async def read_chat(self, chat_id: int | str) -> dict[str, Any]:
        """chat_id: Vinted's numeric conversation id, or the UUID the new inbox shows in its address bar."""
        async with self._page() as page:
            me = await self._whoami(page)
            conv = (await self._get(page, f"/api/v2/conversations/{_conv_token(chat_id)}")).get("conversation", {})
        if conv.get("id"):
            chat_id = int(conv["id"])
        msgs = []
        for m in conv.get("messages", []):
            e = m.get("entity") or {}
            if m.get("entity_type") != "message" or not e.get("body"):
                continue  # offers, status events and system notes are not chat text
            msgs.append({"time_ms": _ms(m.get("created_at_ts")), "mine": e.get("user_id") == me, "text": e["body"]})
        tx = conv.get("transaction") or {}
        if tx.get("item_id"):
            self.item_of_chat[int(chat_id)] = int(tx["item_id"])
        return {"chat_id": int(chat_id), "messages": msgs, "item_closed": bool(tx.get("item_is_closed"))}

    async def _send(self, item: int, message: str, expect_chat_id: int | None = None,
                    dedupe_since_ms: float | None = None) -> dict[str, Any]:  # fmt: skip
        since = Messaging._since(dedupe_since_ms)
        submitted = False
        status = "delivery_unknown"
        chat_id: int | None = None
        try:
            async with mcp_session() as s:
                draft = await call(s, "prepare_message", {"itemId": str(item), "country": COUNTRY, "message": message})
                m = CONV_RX.search(draft.get("conversationUrl") or "")
                if m is None:
                    raise VintedError("Cannot identify the Vinted conversation; nothing was sent.")
                try:
                    chat = await self.read_chat(m.group(1))
                except VintedError as e:
                    # A thread Vinted hasn't stored yet holds no earlier copy of this message: nothing to dedupe.
                    if expect_chat_id is not None or not str(e).startswith("Vinted returned 404"):
                        raise
                    chat = None
                if chat is not None:
                    chat_id = chat["chat_id"]
                    if expect_chat_id is not None and chat_id != expect_chat_id:
                        raise VintedError("Conversation changed since preview; nothing was sent.")
                    self.item_of_chat[chat_id] = item
                    if Messaging._find_own(chat["messages"], message, since):
                        submitted, status = True, "already_sent"  # a teardown failure cannot undo delivery evidence
                        return {"status": "already_sent", "chat_id": chat_id}
                # The MCP may fail after its click. From this point, only read-only verification is safe.
                submitted = True
                result = await call(s, "send_message", {"draftId": draft["draftId"]})
                status = "delivery_unknown" if result.get("status") == "delivery_unknown" else "submitted_unverified"
            chat = await self.read_chat(chat_id or m.group(1))
            chat_id = chat["chat_id"]
            self.item_of_chat[chat_id] = item
            if Messaging._find_own(chat["messages"], message, since):
                return {"status": "delivered", "chat_id": chat_id}
        except Exception as e:
            if not submitted:
                raise
            return {"status": status, "chat_id": chat_id, "error": str(e)[:500]}
        return {"status": status, "chat_id": chat_id}

    async def send_to_listing(self, listing: str, message: str, expect_chat_id: int | None = None,
                              dedupe_since_ms: float | None = None) -> dict[str, Any]:  # fmt: skip
        item = item_id(listing)
        if item is None:
            raise VintedError("not a Vinted item URL")
        return await self._send(item, message, expect_chat_id, dedupe_since_ms)

    async def send_to_chat(self, chat_id: int, message: str, dedupe_since_ms: float | None = None) -> dict[str, Any]:
        item = self.item_of_chat.get(int(chat_id))
        if item is None:
            await self.read_chat(chat_id)
            item = self.item_of_chat.get(int(chat_id))
        if item is None:
            raise VintedError("cannot tell which item this Vinted chat belongs to")
        return await self._send(item, message, chat_id, dedupe_since_ms)


class InboxReadError(SkelbiuError):
    def __init__(self, errors: dict[str, Exception], chats: list[dict[str, Any]]):
        self.errors, self.chats = errors, chats
        super().__init__("; ".join(f"{platform}: {error}" for platform, error in errors.items()))


class RoutedMessenger:
    """One chat interface over Skelbiu and Vinted: picks the platform from the listing URL or the chat."""

    def __init__(self, skelbiu: Any | None, vinted: VintedMessenger | None):
        self.skelbiu, self.vinted = skelbiu, vinted
        self.platform_of_chat: dict[int, str] = {}

    def restore_routes(self, db: Any) -> None:
        for row in db.execute("SELECT chat_id, platform FROM cards WHERE chat_id IS NOT NULL"):
            self.platform_of_chat[int(row["chat_id"])] = row["platform"] or "skelbiu"
        for row in db.execute("SELECT ch.chat_id, COALESCE(ch.platform,c.platform,'skelbiu') AS platform"
                              " FROM chats ch JOIN cards c ON c.id=ch.card_id"):
            self.platform_of_chat[int(row["chat_id"])] = row["platform"]
        for row in db.execute("SELECT o.payload, c.platform FROM outbox o JOIN cards c ON c.id=o.card_id"
                              " WHERE o.kind IN ('seller_first_message','chat_reply')"
                              " AND o.status IN ('pending','sending','uncertain')"):
            p = json.loads(row["payload"])
            if chat_id := p.get("chat_id") or p.get("chat_id_seen"):
                self.platform_of_chat.setdefault(int(chat_id), row["platform"] or "skelbiu")

    def _for_url(self, url: str) -> Any:
        m = self.vinted if is_vinted(url) else self.skelbiu
        if m is None:
            raise SkelbiuError("messaging for this platform is not enabled")
        return m

    def _for_chat(self, chat_id: int) -> Any:
        platform = self.platform_of_chat.get(int(chat_id))
        if platform not in ("vinted", "skelbiu"):
            raise SkelbiuError(f"The platform for chat {chat_id} is unknown; refusing to guess.")
        m = self.vinted if platform == "vinted" else self.skelbiu
        if m is None:
            raise SkelbiuError("messaging for this platform is not enabled")
        return m

    async def inbox(self) -> list[dict[str, Any]]:
        out, errors = [], {}
        for name, m in (("skelbiu", self.skelbiu), ("vinted", self.vinted)):
            if m is None:
                continue
            try:
                chats = await m.inbox()
            except Exception as e:  # noqa: BLE001 -- preserve the other platform after a browser/transport failure
                errors[name] = e
                continue
            for c in chats:
                c.setdefault("platform", name)
                self.platform_of_chat[int(c["chat_id"])] = name
            out += chats
        if errors:
            raise InboxReadError(errors, out)
        return out

    async def read_chat(self, chat_id: int) -> dict[str, Any]:
        return await self._for_chat(chat_id).read_chat(chat_id)

    async def send_to_listing(self, listing: str, message: str, expect_chat_id: int | None = None,
                              dedupe_since_ms: float | None = None) -> dict[str, Any]:  # fmt: skip
        r = await self._for_url(listing).send_to_listing(listing, message, expect_chat_id=expect_chat_id,
                                                         dedupe_since_ms=dedupe_since_ms)  # fmt: skip
        if r.get("chat_id"):
            self.platform_of_chat[int(r["chat_id"])] = "vinted" if is_vinted(listing) else "skelbiu"
        return r

    async def send_to_chat(self, chat_id: int, message: str, dedupe_since_ms: float | None = None) -> dict[str, Any]:
        return await self._for_chat(chat_id).send_to_chat(chat_id, message, dedupe_since_ms=dedupe_since_ms)

    async def login(self, username: str, password: str) -> dict[str, Any]:
        if self.skelbiu is None or not hasattr(self.skelbiu, "login"):
            raise SkelbiuError("Skelbiu messaging is not enabled")
        return await self.skelbiu.login(username, password)
