"""Market research: which products are worth flipping, measured from how listings come and go.

Marketplaces do not publish sales, so the tracker builds its own panel. Each catalog product is searched about once
a day, newest first, and every matching listing is remembered. A listing that drops out of a complete scan is
checked once on its own page: Skelbiu marks sold listings "Parduota per <time>" (sold within that time after it was
posted), Vinted marks them sold. From that panel `metrics` derives supply (active listings, new per week), demand
(sold per week), time to sell (Kaplan–Meier, counting listings that are still up), prices and a margin estimate.

Nothing here buys, messages or changes anything on a marketplace; it only reads public pages at a low rate.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from skelbiu_mcp.bargain import accessory_terms, is_comparable_candidate, norm, tokens

# "13pro", "15promax", "s23ultra" -> "13 pro", "15 pro max", "s23 ultra"; sizes like "128gb" stay together.
_GLUED = re.compile(r"(\d)(pro|max|mini|plus|ultra|lite|oled|slim|se|fe|ti|xt)(?=max|\b)")
_GLUED_MAX = re.compile(r"\bpromax\b")


def title_tokens(title: str | None) -> set[str]:
    t = _GLUED_MAX.sub("pro max", _GLUED.sub(r"\1 \2 ", norm(title)))
    return set(tokens(t))


CATALOG = Path(__file__).with_name("catalog.toml")


@dataclass(frozen=True)
class Product:
    key: str
    name: str
    group: str
    query: str
    match: tuple[frozenset[str], ...]  # alternatives; every token of one alternative must be in the title
    exclude: frozenset[str]
    price_min: float | None
    price_max: float | None
    category: str | None = None
    platforms: tuple[str, ...] = ("skelbiu",)
    max_pages: int = 12

    def matches(self, listing: dict[str, Any]) -> bool:
        """A real sale listing of this product: right title, price in the band, not wanted/service/accessory."""
        price = listing.get("price")
        if not is_comparable_candidate(listing) or price is None:
            return False
        if (self.price_min is not None and price < self.price_min) or (
            self.price_max is not None and price > self.price_max
        ):
            return False
        toks = title_tokens(listing.get("title"))
        if toks & self.exclude or accessory_terms(toks):
            return False
        return any(alt <= toks for alt in self.match)


def _product(d: dict[str, Any]) -> Product:
    match = tuple(frozenset(title_tokens(m)) for m in d.get("match") or [d["query"]])
    if not all(match):
        raise ValueError(f"market product {d.get('key')}: a match phrase has no usable tokens")
    return Product(
        key=d["key"],
        name=d.get("name") or d["key"],
        group=d.get("group") or "Other",
        query=d["query"],
        match=match,
        exclude=frozenset(t for e in d.get("exclude", []) for t in title_tokens(e)),
        price_min=d.get("price_min"),
        price_max=d.get("price_max"),
        category=d.get("category"),
        platforms=tuple(d.get("platforms") or ("skelbiu",)),
        max_pages=int(d.get("max_pages", 12)),
    )


@cache
def load_catalog(path: str | None = None) -> dict[str, Product]:
    """The catalog file (FLIPBOARD_MARKET_CATALOG overrides the built-in one), keyed by product key."""
    p = Path(path or os.environ.get("FLIPBOARD_MARKET_CATALOG") or CATALOG)
    data = tomllib.loads(p.read_text())
    out: dict[str, Product] = {}
    for d in data.get("products", []):
        prod = _product(d)
        if prod.key in out:
            raise ValueError(f"market product {prod.key} is defined twice")
        out[prod.key] = prod
    return out
