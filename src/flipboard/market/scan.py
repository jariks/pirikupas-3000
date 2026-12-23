"""Collect the market panel: scan catalog products newest-first and follow a sample of listings to their end.

Two kinds of requests, both to public pages:
- Scans (one product per worker tick, at least FLIPBOARD_MARKET_GAP_SECONDS apart, about once a day each) read
  search results newest-first. They give supply, new listings and asking prices. A scan stops at the last page
  (then it is *complete*: every listing of the product is visible, and one that disappears is checked at once) or,
  for big markets, as soon as a page brings nothing new, since older listings were read on earlier days.
- Follow-up checks open one followed listing's page every FOLLOW_DAYS. Skelbiu says "Parduota per <time>" on a sold
  listing, the exact time from posting to sale, so checking rarely costs only latency, not accuracy. Big markets are
  followed through a sample (FOLLOW_NEW_PER_SCAN new listings a scan, FOLLOW_BASELINE of the stock seen first).

With the default catalog this is a few hundred requests a day, spread evenly, through the shared rate-limited client.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import statistics
import zlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from skelbiu_mcp.client import NotFoundError, SkelbiuClient, build_search_url, listing_url
from skelbiu_mcp.parser import parse_detail, parse_search

from ..db import now
from . import Product, load_catalog
from .store import ensure

log = logging.getLogger(__name__)

SCAN_HOURS = float(os.environ.get("FLIPBOARD_MARKET_SCAN_HOURS", "24"))
GAP_SECONDS = float(os.environ.get("FLIPBOARD_MARKET_GAP_SECONDS", "120"))
CHECK_GAP_SECONDS = float(os.environ.get("FLIPBOARD_MARKET_CHECK_GAP_SECONDS", "30"))
FOLLOW_DAYS = float(os.environ.get("FLIPBOARD_MARKET_FOLLOW_DAYS", "3"))
FOLLOW_NEW_PER_SCAN = 3
FOLLOW_BASELINE = 12
FOLLOW_MAX_DAYS = 90  # stop following a listing that is still up after this; it counts as unsold so far
GONE_RETRY_HOURS = 24  # a gone listing whose page could not be read is tried again after this
GIVE_UP_DAYS = 7  # … and counted as removed once it has been gone this long
MIN_PAGES = 2  # a big market's scan reads at least this many pages before stopping on a page with nothing new

Search = Callable[[Product, str, set[int]], Awaitable[dict[str, Any]]]
Check = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def vinted_enabled() -> bool:
    return os.environ.get("FLIPBOARD_MARKET_VINTED") == "1"


def _sample_key(listing_id: int) -> int:
    """A fixed pseudo-random order, so the sample does not favour cheap, early or late listings."""
    return zlib.crc32(str(listing_id).encode())


class Market:
    def __init__(self, db: sqlite3.Connection, client: SkelbiuClient | None = None,
                 catalog: dict[str, Product] | None = None, search: Search | None = None,
                 check: Check | None = None):  # fmt: skip
        ensure(db)
        self.db = db
        self.client = client or SkelbiuClient()
        self.catalog = catalog if catalog is not None else load_catalog()
        self._search = search or self._search_live
        self._check = check or self._check_live
        self.last_scan = datetime.min
        self.last_check = datetime.min

    # --- scheduling ---------------------------------------------------------------------------------------------

    def platforms(self, product: Product) -> list[str]:
        return [p for p in product.platforms if p == "skelbiu" or (p == "vinted" and vinted_enabled())]

    def due(self, at: datetime | None = None, hours: float = SCAN_HOURS) -> Product | None:
        """The product scanned longest ago (never scanned first), if it is older than `hours`."""
        at = at or datetime.now()
        rows = {r["key"]: r["last_scan_at"] for r in self.db.execute("SELECT key, last_scan_at FROM market_products")}
        best: tuple[str, Product] | None = None
        for key, prod in self.catalog.items():
            last = rows.get(key) or ""
            if last and datetime.fromisoformat(last) > at - timedelta(hours=hours):
                continue
            if best is None or last < best[0]:
                best = (last, prod)
        return best[1] if best else None

    def next_scan(self) -> Product | None:
        """The product this tick should scan, keeping GAP_SECONDS between product scans."""
        if (datetime.now() - self.last_scan).total_seconds() < GAP_SECONDS:
            return None
        return self.due()

    async def step(self) -> dict[str, Any] | None:
        """One worker tick: scan the most overdue product (spaced out), then at most one listing check."""
        result = None
        if prod := self.next_scan():
            self.last_scan = datetime.now()
            result = await self.scan(prod)
        if (datetime.now() - self.last_check).total_seconds() >= CHECK_GAP_SECONDS:
            self.last_check = datetime.now()
            await self.check_listings(limit=1)
        return result

    # --- scanning -----------------------------------------------------------------------------------------------

    def _known(self, product: Product, platform: str) -> set[int]:
        return {r[0] for r in self.db.execute(
            "SELECT listing_id FROM market_listings WHERE platform=? AND product=?", (platform, product.key))}  # fmt: skip

    async def scan(self, product: Product) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for platform in self.platforms(product):
            try:
                res = await self._search(product, platform, self._known(product, platform))
            except Exception as e:
                self.db.execute(
                    "INSERT INTO market_products (key, last_scan_at, last_error) VALUES (?,?,?) ON CONFLICT(key)"
                    " DO UPDATE SET last_scan_at=excluded.last_scan_at, last_error=excluded.last_error",
                    (product.key, now(), f"{platform}: {type(e).__name__}: {e}"[:500]),
                )
                raise
            out[platform] = self.observe(product, platform, res["listings"], res.get("total"),
                                         res.get("pages", 1), bool(res.get("complete")))  # fmt: skip
        return out

    def observe(self, product: Product, platform: str, items: list[dict[str, Any]], total: int | None,
                pages: int, complete: bool, at: str | None = None) -> dict[str, Any]:  # fmt: skip
        """Record one scan. Only a complete scan (it reached the last page) may mark missing listings as gone."""
        at = at or now()
        # Listings in a platform's first scan were already on the market: their age is only partly observed.
        seen_before = self.db.execute("SELECT 1 FROM market_snapshots WHERE product=? AND platform=? LIMIT 1",
                                      (product.key, platform)).fetchone()  # fmt: skip
        baseline = 0 if seen_before else 1
        read = {int(i["id"]): i for i in items if isinstance(i.get("id"), int)}
        matched = {lid: i for lid, i in read.items() if product.matches(i)}
        new_ids: list[int] = []
        for lid, item in matched.items():
            price = item.get("price")
            listed = item.get("listed_at_approx")
            listed = min(listed, at) if listed else at
            cur = self.db.execute(
                "UPDATE market_listings SET price=?, min_price=MIN(COALESCE(min_price, ?), ?), title=?, url=?,"
                " last_seen=?, status='active', exit_at=NULL WHERE platform=? AND listing_id=? AND product=?",
                (price, price, price, item.get("title"), item.get("url"), at, platform, lid, product.key),
            )
            if cur.rowcount == 0:
                new_ids.append(lid)
                self.db.execute(
                    "INSERT INTO market_listings (platform, listing_id, product, url, title, price, first_price,"
                    " min_price, listed_at, first_seen, last_seen, baseline) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (platform, lid, product.key, item.get("url"), item.get("title"), price, price, price,
                     listed, at, at, baseline),
                )  # fmt: skip
        # Whose fate to follow: everything when the whole market is visible, otherwise a fixed-size sample.
        if complete:
            follow = new_ids
        else:
            follow = sorted(new_ids, key=_sample_key)[: FOLLOW_BASELINE if baseline else FOLLOW_NEW_PER_SCAN]
        for lid in follow:
            self.db.execute("UPDATE market_listings SET followed=1 WHERE platform=? AND listing_id=? AND product=?",
                            (platform, lid, product.key))  # fmt: skip
        gone = 0
        if complete:
            self.db.execute("UPDATE market_listings SET followed=1 WHERE platform=? AND product=? AND status='active'",
                            (platform, product.key))  # fmt: skip
            for (lid,) in self.db.execute(
                "SELECT listing_id FROM market_listings WHERE platform=? AND product=? AND status='active'",
                (platform, product.key),
            ).fetchall():
                if lid not in matched:
                    gone += 1
                    self.db.execute(
                        "UPDATE market_listings SET status='gone' WHERE platform=? AND listing_id=? AND product=?",
                        (platform, lid, product.key),
                    )
        prices = [i["price"] for i in matched.values() if i.get("price")]
        self.db.execute(
            "INSERT INTO market_snapshots (product, platform, observed_at, total, matched, complete, median_price)"
            " VALUES (?,?,?,?,?,?,?)",
            (product.key, platform, at, total, len(matched), int(complete),
             statistics.median(prices) if prices else None),
        )  # fmt: skip
        self.db.execute(
            "INSERT INTO market_products (key, first_scan_at, last_scan_at, last_complete_at, last_total,"
            " last_matched, last_read, last_pages, last_complete, last_error, scans)"
            " VALUES (?,?,?,?,?,?,?,?,?,NULL,1)"
            " ON CONFLICT(key) DO UPDATE SET first_scan_at=COALESCE(first_scan_at, excluded.first_scan_at),"
            " last_scan_at=excluded.last_scan_at,"
            " last_complete_at=COALESCE(excluded.last_complete_at, last_complete_at),"
            " last_total=excluded.last_total, last_matched=excluded.last_matched, last_read=excluded.last_read,"
            " last_pages=excluded.last_pages, last_complete=excluded.last_complete, last_error=NULL, scans=scans+1",
            (product.key, at, at, at if complete else None, total, len(matched), len(read), pages, int(complete)),
        )
        log.info("market %s/%s: %d of %d match (%d new, %d gone), complete=%s", product.key, platform,
                 len(matched), len(read), len(new_ids), gone, complete)  # fmt: skip
        return {"matched": len(matched), "read": len(read), "new": len(new_ids), "gone": gone,
                "complete": complete, "total": total}  # fmt: skip

    async def _search_live(self, product: Product, platform: str, known: set[int]) -> dict[str, Any]:
        if platform == "vinted":
            from .. import vinted

            limit = 100
            items = await vinted.search({"keywords": product.query, "price_min": product.price_min,
                                         "price_max": product.price_max}, limit=limit)  # fmt: skip
            return {"listings": items, "total": None, "pages": 1, "complete": len(items) < limit}
        items: list[dict[str, Any]] = []
        total, page, complete = None, 0, False
        while page < product.max_pages:
            page += 1
            url = build_search_url(keywords=product.query, category=product.category, price_min=product.price_min,
                                   price_max=product.price_max, sort="newest", page=page)  # fmt: skip
            res = parse_search((await self.client.get(url)).html)
            total = res["total"] if page == 1 else total
            items += res["listings"]
            if not res["has_next"] or not res["listings"]:
                complete = True
                break
            # A big market was read further on earlier days: stop once a page brings nothing new.
            fresh = [i for i in res["listings"] if i.get("id") not in known and product.matches(i)]
            if known and page >= MIN_PAGES and not fresh:
                break
        return {"listings": items, "total": total, "pages": page, "complete": complete}

    # --- follow-up checks ---------------------------------------------------------------------------------------

    def _check_queue(self, limit: int) -> list[dict[str, Any]]:
        """Gone listings first (their fate decides a complete market's exits), then the followed ones most overdue."""
        at = datetime.now()
        gone_before = (at - timedelta(hours=GONE_RETRY_HOURS)).isoformat(timespec="seconds")
        follow_before = (at - timedelta(days=FOLLOW_DAYS)).isoformat(timespec="seconds")
        followed_since = (at - timedelta(days=FOLLOW_MAX_DAYS)).isoformat(timespec="seconds")
        rows = self.db.execute(
            "SELECT * FROM market_listings WHERE status='gone' AND (checked_at IS NULL OR checked_at < ?)"
            " ORDER BY checked_at IS NOT NULL, checked_at, last_seen LIMIT ?",
            (gone_before, limit),
        ).fetchall()
        if len(rows) < limit:
            rows += self.db.execute(
                "SELECT * FROM market_listings WHERE status='active' AND followed=1 AND first_seen >= ?"
                " AND MAX(COALESCE(checked_at, first_seen), last_seen) < ?"
                " ORDER BY MAX(COALESCE(checked_at, first_seen), last_seen) LIMIT ?",
                (followed_since, follow_before, limit - len(rows)),
            ).fetchall()
        return [dict(r) for r in rows]

    async def check_listings(self, limit: int = 1) -> int:
        """Open listing pages to learn whether they sold (and how fast), were removed, or are still up."""
        done = 0
        for row in self._check_queue(limit):
            key = (row["platform"], row["listing_id"], row["product"])
            self.db.execute("UPDATE market_listings SET checked_at=? WHERE platform=? AND listing_id=? AND product=?",
                            (now(), *key))  # fmt: skip
            try:
                res = await self._check(row)
            except NotFoundError:
                res = {"status": "removed"}
            except Exception as e:
                log.warning("market check %s/%s failed: %s", row["platform"], row["listing_id"], e)
                if datetime.fromisoformat(row["last_seen"]) >= datetime.now() - timedelta(days=GIVE_UP_DAYS):
                    continue
                res = {"status": "removed"}
            self._record_check(row, res)
            done += 1
        return done

    def _record_check(self, row: dict[str, Any], res: dict[str, Any]) -> None:
        key = (row["platform"], row["listing_id"], row["product"])
        if res.get("status") == "active":
            # Still up. A followed listing stays active (the check confirms it); one that only left our search
            # (title or price changed) is out of the panel from here on.
            status = "active" if row["followed"] else "unlisted"
            self.db.execute(
                "UPDATE market_listings SET status=?, exit_at=?, price=COALESCE(?, price),"
                " min_price=MIN(COALESCE(min_price, ?), COALESCE(?, min_price)), views=COALESCE(?, views),"
                " bookmarks=COALESCE(?, bookmarks) WHERE platform=? AND listing_id=? AND product=?",
                (status, None if status == "active" else now(), res.get("price"), res.get("price"), res.get("price"),
                 res.get("views"), res.get("bookmarks"), *key),
            )  # fmt: skip
            return
        status = "sold" if res.get("status") == "sold" else "removed"
        hours = res.get("sold_after_hours") if status == "sold" else None
        # Without the site's own duration, the exit happened between the last sighting and now: take the midpoint.
        last = max(row["last_seen"], row["checked_at"] or row["last_seen"])
        mid = datetime.fromisoformat(last) + (datetime.now() - datetime.fromisoformat(last)) / 2
        exit_at = mid.isoformat(timespec="seconds")
        if hours is not None and row.get("listed_at"):
            exit_at = (datetime.fromisoformat(row["listed_at"]) + timedelta(hours=hours)).isoformat(timespec="seconds")
            exit_at = max(min(exit_at, now()), row["first_seen"])
        self.db.execute(
            "UPDATE market_listings SET status=?, exit_at=?, sold_after_hours=?, price=COALESCE(?, price),"
            " views=COALESCE(?, views), bookmarks=COALESCE(?, bookmarks)"
            " WHERE platform=? AND listing_id=? AND product=?",
            (status, exit_at, hours, res.get("price") if status == "sold" else None, res.get("views"),
             res.get("bookmarks"), *key),
        )  # fmt: skip

    async def _check_live(self, row: dict[str, Any]) -> dict[str, Any]:
        if row["platform"] == "vinted":
            from .. import vinted

            d = await vinted.get_item(row["url"])
            return {"status": d.get("status"), "views": d.get("views"), "bookmarks": d.get("bookmarks"),
                    "price": d.get("price")}  # fmt: skip
        page = await self.client.get(row["url"] or listing_url(row["listing_id"]))
        d = parse_detail(page.html, page.url)
        if d.get("id") != row["listing_id"]:  # a deleted listing redirects elsewhere
            return {"status": "removed"}
        return {"status": d["status"], "sold_after_hours": d.get("sold_after_hours"), "price": d.get("price"),
                "views": d.get("views"), "bookmarks": d.get("bookmarks")}  # fmt: skip
