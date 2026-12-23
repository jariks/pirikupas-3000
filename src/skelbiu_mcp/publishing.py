"""Browser-only marketplace publishing, shared by the Skelbiu and Vinted MCP tools.

The durable registry prevents another submission after a crash, timeout, or MCP
restart. Preparing a draft never publishes. Publishing binds exact fields and photo
bytes to a hash, checks the account, fills the normal form and clicks submit once.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from playwright.async_api import async_playwright

ORIGINS = {"skelbiu": "https://www.skelbiu.lt", "vinted": "https://www.vinted.lt"}


class PossibleDuplicate(ValueError):
    pass


def ordered_attributes(attributes: dict[str, Any]):
    # Brand creates the model field; choosing the model can narrow later choices.
    return sorted(attributes.items(), key=lambda pair: ({'brand': 0, 'model': 1}.get(pair[0], 2), pair[0]))


def valid_live_url(platform: str, value: str) -> bool:
    try:
        u = urlparse(value)
        return (u.scheme == "https" and u.netloc == urlparse(ORIGINS[platform]).netloc
                and not u.query and not u.fragment and bool(re.fullmatch(
                    r"/items/[1-9]\d*(?:-[\w-]+)?/?" if platform == "vinted"
                    else r"/skelbimai/(?:[\w-]+-)?[1-9]\d*\.html", u.path)))
    except (ValueError, KeyError, TypeError):
        return False


def photo_type(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    raise ValueError("unsupported photo file; use JPEG, PNG or WebP")


def vinted_gallery(html: str, anchor: str) -> list[str]:
    """Read only the item's photos array, excluding profile/recommendation images.

    Next embeds the array in escaped JSON strings. JSON decoding preserves quoted
    text and array boundaries instead of collecting unrelated image URLs.
    """
    decoder = json.JSONDecoder()
    chunks = []
    for m in re.finditer(r'self\.__next_f\.push\(', html):
        try:
            data, _ = decoder.raw_decode(html[m.end():])
            if len(data) == 2 and data[0] == 1 and isinstance(data[1], str):
                chunks.append(data[1])
        except (ValueError, TypeError, IndexError):
            continue
    raw = ''.join(chunks)
    for m in re.finditer(r'"photos"\s*:\s*(?=\[)', raw):
        try:
            photos, _ = decoder.raw_decode(raw[m.end():])
            urls = [p['url'] for p in photos if isinstance(p, dict) and isinstance(p.get('url'), str)]
            if urls and any(u.split('?')[0] == anchor.split('?')[0] for u in urls):
                return list(dict.fromkeys(urls))
        except (ValueError, KeyError, TypeError):
            continue
    raise ValueError('could not verify the complete item gallery; keep the saved photos for review')


def normalize(listing: dict[str, Any]) -> dict[str, Any]:
    item = json.loads(json.dumps(listing, allow_nan=False))
    for name, minimum, maximum in (("title", 3, 50), ("description", 10, 5000), ("request_id", 3, 200), ("account", 1, 200)):
        if not isinstance(item.get(name), str) or not minimum <= len(item[name].strip()) <= maximum:
            raise ValueError(f"invalid {name}")
    price = item.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise ValueError("price must be positive and finite")
    if item.get("currency") != "EUR":
        raise ValueError("only EUR listings are supported")
    if not isinstance(item.get("category"), list) or not item["category"] or not all(
        isinstance(x, str) and 0 < len(x) <= 100 for x in item["category"]
    ):
        raise ValueError("category must be a path of visible category names")
    if not item.get("condition") or not isinstance(item.get("attributes", {}), dict):
        raise ValueError("condition and category attributes are required")
    photos = item.get("photos")
    if not isinstance(photos, list) or not 1 <= len(photos) <= 20:
        raise ValueError("provide 1–20 photos")
    for photo in photos:
        path = Path(photo["path"]).resolve(strict=True)
        raw = path.read_bytes()
        if len(raw) > 20 * 1024 * 1024:
            raise ValueError("photo exceeds 20 MB")
        photo_type(raw)
        digest = hashlib.sha256(raw).hexdigest()
        if digest != photo.get("sha256"):
            raise ValueError("photo bytes changed after approval")
        photo["path"] = str(path)
    return item


FIELDS_JS = r"""() => [...document.querySelectorAll('input:not([type=hidden]),textarea,select')]
 .filter(e=>e.getClientRects().length && e.id && !['search_text','lng-input','footer-lng-input'].includes(e.id)
   && !['password','file','submit'].includes(e.type))
 .map(e=>({id:e.id,name:e.name,type:e.type,readonly:e.readOnly,required:e.required,
  label:(document.querySelector('label[for="'+CSS.escape(e.id)+'"]')?.innerText||e.closest('.step2ChooseArea')?.querySelector('.step2Text')?.innerText||e.placeholder||e.name||e.id).trim(),
  current:e.tagName==='SELECT'?e.selectedOptions[0]?.textContent.trim():e.value,
  options:e.tagName==='SELECT'?[...e.options].filter(o=>o.value).map(o=>o.textContent.trim()):[]}))"""


class Publisher:
    def __init__(self, platform: str, db_path: str | Path | None = None):
        if platform not in ORIGINS:
            raise ValueError("unsupported marketplace")
        self.platform, self.origin = platform, ORIGINS[platform]
        default_registry = (Path(os.environ['FLIPBOARD_DB']).parent / 'publishing.sqlite3'
                            if os.environ.get('FLIPBOARD_DB') else Path.home() / '.local/share/marketplace-publishing/drafts.sqlite3')
        path = Path(db_path or os.environ.get("MARKETPLACE_PUBLISH_DB", str(default_registry)))
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("CREATE TABLE IF NOT EXISTS listings (id TEXT PRIMARY KEY,platform TEXT,request_id TEXT,"
                        "payload TEXT,approval_hash TEXT,status TEXT,url TEXT,error TEXT,UNIQUE(platform,request_id))")

    def prepare(self, listing: dict[str, Any]) -> dict[str, Any]:
        item = normalize(listing)
        payload = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode()).hexdigest()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT * FROM listings WHERE platform=? AND request_id=?",
                                  (self.platform, item["request_id"])).fetchone()
            photo_hashes = {p['sha256'] for p in item['photos']}
            for previous in self.db.execute("SELECT payload FROM listings WHERE platform=? AND request_id!=?"
                                            " AND status NOT IN ('prepared','blocked')", (self.platform, item['request_id'])):
                old = json.loads(previous['payload'])
                if photo_hashes == {p['sha256'] for p in old['photos']}:
                    raise ValueError('these same photos already belong to another attempted publication; reconcile it first')
            if row and row["approval_hash"] != digest and row["status"] not in ("prepared", "blocked"):
                raise ValueError("this physical item already has an attempted publication; reconcile it first")
            if row and row["approval_hash"] == digest:
                token = row["id"]
            else:
                token = str(uuid.uuid4())
                self.db.execute("DELETE FROM listings WHERE platform=? AND request_id=?",
                                (self.platform, item["request_id"]))
                self.db.execute("INSERT INTO listings VALUES(?,?,?,?,?,'prepared',NULL,NULL)",
                                (token, self.platform, item["request_id"], payload, digest))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        return {"draft_id": token, "approval_hash": digest, "listing": item,
                "note": "Nothing published. Publish only after the user approves these exact details and photos."}

    def forget_attempt(self, request_id: str) -> None:
        """Only after the user checked the marketplace and found no listing: allow a new approved attempt."""
        self.db.execute("UPDATE listings SET status='blocked',error='user confirmed nothing was published'"
                        " WHERE platform=? AND request_id=? AND status IN ('uncertain','submitting','preparing')",
                        (self.platform, request_id))

    @asynccontextmanager
    async def page(self):
        endpoint = os.environ.get("VINTED_CDP_ENDPOINT" if self.platform == "vinted" else "SKELBIU_CDP_ENDPOINT",
                                  "http://127.0.0.1:9222")
        if not endpoint:
            raise ValueError("browser publishing is disabled")
        async with async_playwright() as pw:
            browser = await pw.chromium.connect_over_cdp(endpoint)
            if len(browser.contexts) != 1:
                raise ValueError("expected one authenticated browser context")
            page = await browser.contexts[0].new_page()
            page.set_default_timeout(20000)
            try:
                yield page
            finally:
                await page.close()  # Never close the shared browser or context.

    async def _guard(self, page: Any) -> None:
        if not page.url.startswith(self.origin + "/"):
            raise ValueError("marketplace redirected to an unexpected site")
        text = await page.locator("body").inner_text()
        if re.search(r"verify you are human|captcha|unusual traffic|access denied", text, re.I):
            raise ValueError("marketplace verification required; resolve it in the browser")
        if await page.locator('input[type="password"]:visible, a[href^="/users/signin"]:visible').count() or \
                re.search(r"/member/(?:register|login)|/users/signin", page.url):
            raise ValueError("log in to this marketplace in the server browser")

    async def snapshot(self, url: str) -> dict[str, Any]:
        if not valid_live_url(self.platform, url):
            raise ValueError('use a listing URL from this marketplace')
        async with self.page() as page:
            await page.goto(url, wait_until='domcontentloaded')
            await self._guard(page)
            pattern = r'/items/([1-9]\d*)' if self.platform == 'vinted' else r'([1-9]\d*)\.html$'
            expected, actual = re.search(pattern, url), re.search(pattern, page.url)
            if not actual or not expected or actual[1] != expected[1]:
                raise ValueError('the source page redirected to a different item')
            if self.platform == 'skelbiu':
                from .parser import parse_detail
                detail = parse_detail(await page.content(), page.url)
                return {k: detail.get(k) for k in ('title', 'description', 'photos', 'params')}
            await page.locator('[data-testid="item-page-summary-plugin"] h1').wait_for()
            first = page.locator('img[data-testid="item-photo-1--img"]')
            await first.wait_for()
            photos = vinted_gallery(await page.content(), await first.get_attribute('src'))
            attributes = await page.locator('.details-list__item').evaluate_all('''es=>Object.fromEntries(es.map(e=>{
                const values=e.querySelectorAll('.details-list__item-value');
                return values.length>=2?[values[0].innerText.trim(),values[1].innerText.trim()]:['',''];
            }).filter(([key,value])=>key&&value))''')
            return {'title': await page.locator('[data-testid="item-page-summary-plugin"] h1').inner_text(),
                    'photos': photos, 'attributes': attributes}

    async def account(self, page: Any) -> str:
        await self._guard(page)
        if self.platform == "vinted":
            # This page can render normally while JSON endpoints get an HTML
            # challenge. The profile menu is positive account evidence in the UI.
            menu = page.locator('#user-menu-button')
            await menu.wait_for()
            await menu.click()
            profile = page.get_by_role('link', name=re.compile(r'^(Profile|Profilis)$'))
            try:
                await profile.wait_for()
                if await profile.count() != 1:
                    raise ValueError("cannot verify a unique Vinted account")
                href = await profile.get_attribute('href')
                match = re.search(r'/member/([1-9]\d*)', href or '')
                if not match:
                    raise ValueError("cannot verify the Vinted account")
                return 'Vinted #' + match[1]
            finally:
                await menu.click()
        # The listing form displays the authenticated account's own contact phone.
        identity = page.locator('#user_id')
        if await identity.count() == 1 and (value := await identity.input_value()):
            return "Skelbiu #" + value
        for selector in ('[name="phone"]', 'input[name="phone1"]', '#phone', '#phone-input'):
            field = page.locator(selector)
            if await field.count() == 1 and (value := await field.input_value()):
                return "Skelbiu " + value
        # Header account controls carry an account id in the rendered DOM.
        identity = await page.evaluate("""() => {
            const e=document.querySelector('[data-user-id]');return e?.getAttribute('data-user-id')||null;
        }""")
        if identity:
            return "Skelbiu #" + str(identity)
        raise ValueError("cannot verify the Skelbiu account on this form")

    async def _choose(self, page: Any, field: Any, value: str) -> None:
        tag = await field.evaluate("e=>e.tagName")
        if tag == "DIV":
            option = field.locator('.option').filter(has_text=re.compile(r"^" + re.escape(value) + r"$"))
            if await option.count() != 1:
                raise ValueError(f"cannot identify a unique choice: {value}")
            await option.click()
        elif tag == "SELECT":
            await field.select_option(label=value)
        elif await field.get_attribute("readonly") is not None:
            await self.ready(page, field)
            await field.click()
            option = page.get_by_text(value, exact=True).filter(visible=True)
            await option.first.wait_for(state='visible')
            if await option.count() != 1:
                # Dropdown titles can be exact but contain a separate explanatory line.
                option = page.get_by_role("radio").filter(has_text=re.compile(r"^" + re.escape(value) + r"(?:\s|$)"))
            if await option.count() != 1:
                raise ValueError(f"cannot identify a unique choice: {value}")
            await option.click()
            await page.locator('#title').click()  # Close multi-select menus before the next field.
            await page.wait_for_function('({element,value})=>element.value.split(",").map(x=>x.trim()).includes(value)',
                                         arg={'element': await field.element_handle(), 'value': value})
        else:
            await field.fill(value)

    async def ready(self, page: Any, field: Any) -> None:
        if self.platform == 'vinted':
            handle = await field.element_handle()
            await page.wait_for_function('''e => Object.keys(e).some(k=>k.startsWith('__reactProps$')
                && typeof e[k]?.onClick==='function')''', arg=handle)

    async def open_form(self, page: Any, title: str, category: list[str]) -> None:
        await page.goto(self.origin + ("/items/new" if self.platform == "vinted" else "/naujas-skelbimas/"),
                        wait_until="domcontentloaded")
        await self._guard(page)
        if self.platform == "vinted":
            await page.locator("#title").wait_for()
            if not category:
                return
            await self.ready(page, page.locator('#category'))
            await page.locator("#category").click()
            await page.locator("#catalog-search-input").fill(category[-1])
            option = page.get_by_role("radio").filter(has=page.get_by_text(category[-1], exact=True))
            await option.first.wait_for()
            if await option.count() != 1:
                raise ValueError("category is ambiguous; use its full path")
            if len(category) > 1:
                text = await option.inner_text()
                if not all(part in text for part in category[:-1]):
                    raise ValueError("category path does not match the selected result")
            await option.click()
            await page.wait_for_function('(value)=>document.querySelector("#category")?.value===value', arg=category[-1])
            if category[-1] == 'Mobile phones':
                await page.locator('#condition').wait_for()
            return
        await page.locator("#adsName").fill(title)
        await page.locator("#categoryId").click()
        await page.locator("#list_1 li").first.wait_for()
        if not category:
            return
        # A suggested leaf category includes its complete breadcrumb, and opens the actual form.
        suggested = page.locator(".suggested-items li").filter(has_text=category[-1])
        if await suggested.count() == 1:
            suggested_path = await suggested.inner_text()
            if not all(part in suggested_path for part in category):
                raise ValueError('the suggested category does not match the approved path')
            await suggested.click()
        else:
            for level, part in enumerate(category, 1):
                choice = page.locator(f"#list_{level} li").filter(has=page.get_by_text(part, exact=True))
                await choice.first.wait_for()
                if await choice.count() != 1:
                    raise ValueError(f"category is ambiguous: {part}")
                await choice.click()
        await page.locator('textarea[name="description_default_body"]').wait_for()
        await page.wait_for_function("""() => [...document.querySelectorAll('.js-simple-radio-init')]
            .every(e=>e.querySelector('.option'))""")
        await self._guard(page)

    async def inspect(self, title: str = "", category: list[str] | None = None,
                      attributes: dict[str, str] | None = None) -> dict[str, Any]:
        async with self.page() as page:
            await self.open_form(page, title, category or [])
            account = await self.account(page)
            for name, value in ordered_attributes(attributes or {}):
                if not re.fullmatch(r"[\w:-]+", name):
                    raise ValueError('invalid category attribute')
                field = page.locator(f'id={name}')
                await field.first.wait_for()
                await self._choose(page, field, value)
            fields = await page.evaluate(FIELDS_JS)
            if self.platform == 'skelbiu':
                fields += await page.locator('.simple-radio-element').evaluate_all('''es=>es.map(e=>({
                    id:e.id,name:e.querySelector('input')?.name,type:'choice',
                    current:e.querySelector('.option.selected')?.innerText.trim(),
                    label:e.closest('.step2ChooseArea')?.querySelector('.step2Text')?.innerText.trim()||e.id,
                    options:[...e.querySelectorAll('.option')].map(o=>o.innerText.trim())
                }))''')
            for field in fields:
                if self.platform == "vinted" and field["readonly"] and field["id"] != "category":
                    await page.locator(f'id={field["id"]}').click()
                    await page.locator('[role="radio"]:visible, [role="option"]:visible, [role="checkbox"]:visible').first.wait_for()
                    # Read visible choices; never choose a condition or attribute during inspection.
                    field["options"] = await page.locator('[role="radio"]:visible, [role="option"]:visible, [role="checkbox"]:visible').evaluate_all(
                        "es=>es.map(e=>e.innerText.trim().split('\\n')[0]).filter(Boolean)")
                    await page.locator('#title').click()  # Clicking a dropdown input opens it again.
            try:
                account = await self.account(page)
            except ValueError as e:
                account = ""
                return {"account": account, "fields": fields, "error": str(e)}
            return {"account": account, "fields": fields, "category": category or []}

    async def fill(self, page: Any, item: dict[str, Any]) -> Any:
        await self.open_form(page, item["title"], item["category"])
        if await self.account(page) != item["account"]:
            raise ValueError("marketplace account changed since review; check the form again")
        await self.check_existing(page, item)
        await self.open_form(page, item['title'], item['category'])
        if await self.account(page) != item['account']:
            raise ValueError('marketplace account changed before filling the listing')
        if self.platform == 'skelbiu':
            if await page.locator('#ad_id').input_value() != '0':
                raise ValueError('this is an existing ad, not a new listing; nothing changed')
            if await page.locator('.uploader-picture-img').count():
                raise ValueError('Skelbiu restored photos from an unsaved form. Clear those temporary uploads in the browser before retrying; nothing submitted')
        if self.platform == "vinted":
            title, description, price, photos = "#title", "#description", "#price", 'input[type="file"][name="photos"]'
            submit = '[data-testid="upload-form-save-button"]'
        else:
            title, description, price, photos = ('input[name="description_default_heading"]',
                'textarea[name="description_default_body"]', 'input[name="price"]', 'input[type="file"]')
            submit = '#orderService'
        for selector, value in ((title, item["title"]), (description, item["description"]), (price, f"{item['price']:.2f}")):
            field = page.locator(selector)
            if await field.count() != 1:
                raise ValueError(f"listing form changed: cannot identify {selector}")
            await field.fill(value)
            actual = await field.input_value()
            matches = (float(actual.replace(',', '.')) == item['price']) if selector == price else actual == value
            if not matches:
                raise ValueError("listing form did not retain the exact approved text or price")
        attributes = dict(item.get("attributes", {}))
        condition_id = "condition" if self.platform == "vinted" else "radio-condition"
        attributes[condition_id] = item["condition"]
        for name, value in ordered_attributes(attributes):
            if not re.fullmatch(r"[\w:-]+", name):
                raise ValueError("invalid category attribute")
            field = page.locator(f'id={name}')
            if self.platform == 'vinted':
                await field.first.wait_for()
            if await field.count() != 1:
                field = page.locator(f'[name="{name}"]')
            if await field.count() != 1:
                raise ValueError(f"cannot identify category field: {name}")
            await self._choose(page, field, str(value))
        if self.platform == "vinted":
            sizes = {"Small": 1, "Medium": 2, "Large": 3}
            if item.get("parcel_size") not in sizes:
                raise ValueError("choose the packed parcel size: Small, Medium or Large")
            await page.locator(f'#package_type_selector_{sizes[item["parcel_size"]]}').check()
        else:
            await page.locator('#agree-rules-checkbox').check()
        files = []
        for index, photo in enumerate(item["photos"]):
            data = Path(photo["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != photo["sha256"]:
                raise ValueError("photo changed after approval")
            kind = photo_type(data)
            files.append({"name": f"device-{index + 1:02d}.{kind}", "mimeType": "image/" + kind, "buffer": data})
        if await page.locator(photos).count() != 1:
            raise ValueError("cannot identify photo upload control")
        await page.locator(photos).set_input_files(files)
        await self.verify_photos(page, len(files))
        # Check all filled attribute values and exact main fields again after upload/rerenders.
        for name, value in attributes.items():
            field = page.locator(f'id={name}')
            if await field.count() != 1:
                field = page.locator(f'[name="{name}"]')
            selected = await field.evaluate("e=>e.tagName==='SELECT'?e.selectedOptions[0]?.textContent.trim():e.tagName==='DIV'?e.querySelector('.option.selected')?.innerText:e.value")
            if str(value) not in (selected or ""):
                raise ValueError(f"form did not retain approved {name}")
        for selector, value in ((title, item["title"]), (description, item["description"])):
            if await page.locator(selector).input_value() != value:
                raise ValueError("approved text changed while filling the form")
        field_price = await page.locator(price).input_value()
        if float(re.sub(r"[^\d,.]", "", field_price).replace(",", ".")) != item["price"]:
            raise ValueError("approved price changed while filling the form")
        await self._guard(page)
        if await self.account(page) != item['account']:
            raise ValueError('marketplace account changed while filling the listing')
        button = page.locator(submit)
        if await button.count() != 1 or not await button.is_enabled():
            raise ValueError("publish button unavailable; review required fields on the marketplace")
        # Free publication only. Paid promotions and checkout are outside the approved action.
        if re.search(r"mokėti|apmokėti|pay now|purchase promotion", await button.inner_text(), re.I):
            raise ValueError("marketplace requires payment; no listing was submitted")
        if self.platform == 'skelbiu' and '€' in await page.locator('#orderButton').inner_text():
            raise ValueError('paid listing requires separate approval; no listing was submitted')
        return button

    async def check_existing(self, page: Any, item: dict[str, Any]) -> None:
        if self.platform == 'vinted':
            match = re.fullmatch(r'Vinted #([1-9]\d*)', item['account'])
            if not match:
                raise ValueError('unverified Vinted account identity')
            own_url = self.origin + '/member/' + match[1]
        else:
            own_url = self.origin + '/mano-skelbimai/'
        await page.goto(own_url, wait_until='domcontentloaded')
        await self._guard(page)
        await page.locator('body').wait_for()
        candidates = await page.locator('a[href]').evaluate_all('''(es,title)=>es.filter(e=>e.innerText.toLowerCase().includes(title.toLowerCase()))
            .map(e=>e.href)''', item['title'])
        for url in dict.fromkeys(candidates):
            url = url.split('?')[0].split('#')[0]
            if not valid_live_url(self.platform, url):
                continue
            await page.goto(url, wait_until='domcontentloaded')
            await self._guard(page)
            text = ' '.join((await page.locator('body').inner_text()).split())
            if ' '.join(item['description'].split()) in text:
                raise PossibleDuplicate('A matching listing already exists in your own listings: ' + url + '. Confirm it before creating another.')

    async def verify_photos(self, page: Any, count: int) -> None:
        selector = 'div[data-testid^="media-select-photo-"]' if self.platform == "vinted" else '.uploader-picture-img'
        try:
            await page.wait_for_function("""({selector,count}) => {
                const es=[...document.querySelectorAll(selector)];
                return es.length===count && es.every(e=>{const i=e.querySelector('img');return i?.complete&&i.naturalWidth>0});
            }""", arg={"selector": selector, "count": count}, timeout=45000)
        except Exception:
            actual = await page.locator(selector).count()
            raise ValueError(f'photo upload did not finish: {actual} thumbnails, expected {count}; nothing submitted') from None

    async def publish(self, draft_id: str, approval_hash: str) -> dict[str, Any]:
        row = self.db.execute("SELECT * FROM listings WHERE id=? AND platform=?", (draft_id, self.platform)).fetchone()
        if not row or row["approval_hash"] != approval_hash:
            raise ValueError("draft or approval hash does not match")
        if row["status"] in ("live", "uncertain", "submitting", "preparing"):
            return {"status": "live" if row["status"] == "live" else "uncertain", "url": row["url"],
                    "error": row["error"] or "Publication already attempted; inspect your listings before resolving"}
        # Claim before browser work. Another MCP process cannot fill/submit the same item.
        claimed = self.db.execute("UPDATE listings SET status='preparing' WHERE id=? AND status IN ('prepared','blocked')", (draft_id,))
        if not claimed.rowcount:
            return {"status": "uncertain", "error": "Another publisher already claimed this item"}
        submitted = False
        try:
            item = normalize(json.loads(row["payload"]))
            async with self.page() as page:
                button = await self.fill(page, item)
                self.db.execute("UPDATE listings SET status='submitting',error=NULL WHERE id=?", (draft_id,))
                submitted = True
                await button.click()  # Exactly one external submission attempt.
                await page.wait_for_url(lambda u: valid_live_url(self.platform, str(u)), timeout=45000)
                await self._guard(page)
                # Verify the primary item, not recommendation text elsewhere on the page.
                if self.platform == 'vinted':
                    heading = page.locator('[data-testid="item-page-summary-plugin"] h1')
                    await heading.wait_for()
                    price_text = await page.locator('[data-testid="item-price"] p').first.inner_text()
                    actual = {'title': await heading.inner_text(),
                              'price': float(re.sub(r'[^\d,.]', '', price_text).replace(',', '.'))}
                else:
                    from .parser import parse_detail
                    actual = parse_detail(await page.content(), page.url)
                if (' '.join(str(actual.get('title', '')).split()).casefold() != ' '.join(item['title'].split()).casefold()
                        or actual.get('price') != item['price']):
                    raise ValueError("published page could not be verified against the approved item")
                if ' '.join(item['description'].split()) not in ' '.join((await page.locator('body').inner_text()).split()):
                    raise ValueError('published description could not be verified against the approved text')
                url = page.url
                self.db.execute("UPDATE listings SET status='live',url=?,error=NULL WHERE id=?", (url, draft_id))
                return {"status": "live", "url": url}
        except Exception as e:
            state = "uncertain" if submitted or isinstance(e, PossibleDuplicate) else "blocked"
            # Never include Playwright call logs or arbitrary page data in errors.
            message = str(e)[:400] if isinstance(e, ValueError) else f"{type(e).__name__}: browser operation failed; inspect the listing form"
            self.db.execute("UPDATE listings SET status=?,error=? WHERE id=?", (state, message, draft_id))
            return {"status": state, "error": message}


async def cli() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", choices=list(ORIGINS), required=True)
    parser.add_argument("action", choices=["get_listing_snapshot", "inspect_listing_form", "prepare_listing", "publish_listing"])
    args = parser.parse_args()
    payload = json.load(sys.stdin)
    publisher = Publisher(args.platform)
    if args.action == "get_listing_snapshot":
        result = await publisher.snapshot(**payload)
    elif args.action == "inspect_listing_form":
        result = await publisher.inspect(**payload)
    elif args.action == "prepare_listing":
        result = publisher.prepare(payload["listing"])
    else:
        result = await publisher.publish(**payload)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(cli())
