"""HTTP access to skelbiu.lt.

The site sits behind Cloudflare, which rejects ordinary HTTP clients with a
managed challenge. curl_cffi impersonates a real browser's TLS/HTTP2
fingerprint, which is enough to get regular pages served.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urljoin, urlparse

from curl_cffi.requests import AsyncSession
from mcp.server.mcpserver.exceptions import ToolError

BASE_URL = "https://www.skelbiu.lt"

SORT_ORDERS = {
    "newest": 1,  # "Naujausi viršuje"
    "relevance": 2,  # "Tinkamiausi viršuje"
    "renewed": 0,  # "Atnaujinti viršuje"
}

_IMPERSONATE_TARGETS = ("chrome", "safari", "firefox")


class SkelbiuError(ToolError):
    """Expected failure; its message is shown to the calling agent."""


class BlockedError(SkelbiuError):
    """Cloudflare served a challenge page instead of content."""


class NotFoundError(SkelbiuError):
    pass


@dataclass
class Page:
    url: str
    status: int
    html: str


class SkelbiuClient:
    def __init__(self, min_interval: float | None = None, timeout: float = 25.0):
        # Be polite: never hit the site more often than this.
        self.min_interval = (
            min_interval if min_interval is not None else float(os.environ.get("SKELBIU_MIN_INTERVAL", "1.5"))
        )
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._target_idx = 0
        self._session: AsyncSession | None = None

    async def _get_session(self) -> AsyncSession:
        if self._session is None:
            self._session = AsyncSession(
                impersonate=_IMPERSONATE_TARGETS[self._target_idx],
                timeout=self.timeout,
                headers={"Accept-Language": "lt-LT,lt;q=0.9,en;q=0.8"},
            )
        return self._session

    async def _rotate_session(self) -> None:
        if self._session is not None:
            await self._session.close()
        self._session = None
        self._target_idx = (self._target_idx + 1) % len(_IMPERSONATE_TARGETS)

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def get(self, url: str) -> Page:
        url = urljoin(BASE_URL, url)
        last_exc: Exception | None = None
        for attempt in range(len(_IMPERSONATE_TARGETS)):
            async with self._lock:
                wait = self.min_interval - (time.monotonic() - self._last_request)
                if wait > 0:
                    await asyncio.sleep(wait)
                session = await self._get_session()
                try:
                    resp = await session.get(url, allow_redirects=True)
                except Exception as exc:  # network errors
                    last_exc = exc
                    self._last_request = time.monotonic()
                    await self._rotate_session()
                    continue
                self._last_request = time.monotonic()

            text = resp.text
            if resp.status_code in (403, 503) and "_cf_chl_opt" in text:
                last_exc = BlockedError(
                    f"Cloudflare challenge served for {url} (attempt {attempt + 1}); "
                    "try again later or increase SKELBIU_MIN_INTERVAL."
                )
                await self._rotate_session()
                continue
            if resp.status_code in (404, 410):
                raise NotFoundError(f"{url} not found (HTTP {resp.status_code}); the listing may have been removed")
            if resp.status_code >= 400:
                raise SkelbiuError(f"{url} returned HTTP {resp.status_code}")
            return Page(url=str(resp.url), status=resp.status_code, html=text)
        raise last_exc or SkelbiuError(f"Failed to fetch {url}")


def normalize_category(category: str | None) -> str:
    """Turn a category URL/path into the bare path, e.g. 'komunikacijos/mobilus-telefonai/apple'."""
    if not category:
        return ""
    path = urlparse(category).path if "://" in category else category
    path = path.strip("/")
    if path.startswith("skelbimai/"):
        path = path[len("skelbimai/") :]
    elif path == "skelbimai":
        path = ""
    # Drop a trailing page number if someone pasted a paginated URL.
    path = re.sub(r"/\d+$", "", path)
    return path


def build_search_url(
    keywords: str | None = None,
    category: str | None = None,
    price_min: float | None = None,
    price_max: float | None = None,
    sort: str = "newest",
    page: int = 1,
    category_id: int | None = None,
    extra_params: dict[str, str | int] | None = None,
) -> str:
    if sort not in SORT_ORDERS:
        raise ValueError(f"sort must be one of {sorted(SORT_ORDERS)}")
    cat = normalize_category(category)
    path = "/skelbimai/" + (cat + "/" if cat else "")
    if page > 1:
        path += str(page)
    params: dict[str, str | int] = {}
    if keywords:
        params["keywords"] = keywords
    params["orderBy"] = SORT_ORDERS[sort]
    if price_min is not None:
        params["cost_min"] = _fmt_num(price_min)
    if price_max is not None:
        params["cost_max"] = _fmt_num(price_max)
    if category_id:
        params["category_id"] = category_id
    if extra_params:
        params.update(extra_params)
    return BASE_URL + path + "?" + urlencode(params)


def listing_url(listing: str | int) -> str:
    """Accept an id, a relative path or a full URL and return a fetchable URL."""
    s = str(listing).strip()
    if s.isdigit():
        return f"{BASE_URL}/skelbimai/{s}.html"
    return urljoin(BASE_URL, s)


def _fmt_num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else str(x)
