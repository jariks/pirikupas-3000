"""HTML parsing for skelbiu.lt search result and listing pages."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from .client import BASE_URL

_LT_MONTHS = {
    "sausio": 1,
    "vasario": 2,
    "kovo": 3,
    "balandžio": 4,
    "gegužės": 5,
    "birželio": 6,
    "liepos": 7,
    "rugpjūčio": 8,
    "rugsėjo": 9,
    "spalio": 10,
    "lapkričio": 11,
    "gruodžio": 12,
}

_REL_UNITS = {
    "sek": timedelta(seconds=1),
    "min": timedelta(minutes=1),
    "val": timedelta(hours=1),
    "d": timedelta(days=1),
    "sav": timedelta(weeks=1),
    "mėn": timedelta(days=30),
    "m": timedelta(days=365),
}


def _text(el: Tag | None) -> str:
    if el is None:
        return ""
    return re.sub(r"[ \t\r\f\v]+", " ", el.get_text(" ", strip=True)).strip()


def parse_price(text: str | None) -> float | None:
    """'1 559 €' -> 1559.0, '12,50 €' -> 12.5, 'Sutartinė' -> None."""
    if not text:
        return None
    t = text.replace("\xa0", " ").replace("€", "").replace("&euro;", "").strip()
    m = re.search(r"\d[\d ]*(?:[.,]\d+)?", t)
    if not m:
        return None
    num = m.group(0).replace(" ", "").replace(",", ".")
    try:
        return float(num)
    except ValueError:
        return None


def parse_age(text: str, now: datetime | None = None) -> datetime | None:
    """Parse 'prieš 2 val.', 'prieš 3 d.', 'spalio 11 d.', 'vakar', '2025-09-01' into an approximate datetime."""
    now = now or datetime.now()
    t = text.strip().lower()
    m = re.match(r"prieš\s+(\d+)\s*(sek|min|val|d|sav|mėn|m)\b", t)
    if m:
        return now - int(m.group(1)) * _REL_UNITS[m.group(2)]
    if t.startswith(("ką tik", "šiandien")):
        return now
    if t.startswith("vakar"):
        return now - timedelta(days=1)
    m = re.match(r"(\d{4})[-.](\d{1,2})[-.](\d{1,2})", t)
    if m:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.match(r"(?:(\d{4})\s*m\.\s*)?([a-ząčęėįšųūž]+)\s+(\d{1,2})\s*d", t)
    if m and m.group(2) in _LT_MONTHS:
        year = int(m.group(1)) if m.group(1) else now.year
        dt = datetime(year, _LT_MONTHS[m.group(2)], int(m.group(3)))
        if not m.group(1) and dt > now + timedelta(days=1):
            dt = dt.replace(year=year - 1)
        return dt
    return None


def parse_sold_after(text: str | None) -> float | None:
    """'Parduota per 1 val.' -> 1.0 hours, 'Parduota per 3 d.' -> 72.0. None when not a sold-in-time status."""
    t = (text or "").strip().lower()
    m = re.search(r"parduota\s+per\s+(\d+)\s*(sek|min|val|d|sav|mėn|m)\b", t)
    if not m:
        return None
    return round(int(m.group(1)) * _REL_UNITS[m.group(2)].total_seconds() / 3600, 2)


def _split_location_age(text: str) -> tuple[str, str]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) == 1:
        return ("", parts[0]) if parse_age(parts[0]) else (parts[0], "")
    return ", ".join(parts[:-1]), parts[-1]


def _parse_card(a: Tag, now: datetime) -> dict[str, Any]:
    item_id = a.get("data-item-id")
    href = a.get("href", "")
    classes = a.get("class", [])
    ext = a.select_one(".extended-info") or a

    title = _text(ext.select_one(".content-block .title")) or _text(a.select_one(".title"))
    price_el = ext.select_one(".price-line .price") or a.select_one(".price")
    price_text = _text(price_el)

    change_pct = None
    change_el = ext.select_one(".price-line .price-change") or a.select_one(".price-change")
    if change_el is not None:
        pct = parse_price(_text(change_el))
        if pct is not None:
            direction = "down" if change_el.select_one(".down") else "up" if change_el.select_one(".up") else None
            change_pct = -pct if direction == "down" else pct

    loc_age = _text(ext.select_one(".second-dataline")) or _text(a.select_one(".second-line"))
    location, age_text = _split_location_age(loc_age)
    listed = parse_age(age_text, now) if age_text else None

    img = ext.select_one(".img-block img")
    star = ext.select_one(".star span")
    return {
        "id": int(item_id) if item_id and str(item_id).isdigit() else item_id,
        "url": urljoin(BASE_URL, href),
        "title": title,
        "price": parse_price(price_text),
        "price_text": price_text or None,
        "price_change_pct": change_pct,
        "location": location or None,
        "age_text": age_text or None,
        "listed_at_approx": listed.isoformat(timespec="minutes") if listed else None,
        "snippet": _text(ext.select_one(".first-dataline")) or None,
        "params": [_text(p) for p in ext.select(".item-params .param")],
        "image": img.get("src") if img else None,
        "highlighted": "bold" in classes,
        "promotion_level": int(star.get_text(strip=True)) if star and star.get_text(strip=True).isdigit() else None,
        "buy_now": ext.select_one(".buy-now-chip") is not None,
    }


def parse_search(html: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now()
    soup = BeautifulSoup(html, "lxml")
    listings = [_parse_card(a, now) for a in soup.select("a.standard-list-item[data-item-id]")]

    total = None
    total_el = soup.select_one(".user-types-sort-container li.active span")
    if total_el is not None:
        digits = re.sub(r"\D", "", total_el.get_text())
        total = int(digits) if digits else None

    categories = []
    for item in soup.select(".popular_categories_item"):
        parent = " > ".join(_text(x) for x in item.select("a"))
        nxt = item.find_next_sibling()
        while nxt is not None and "popular_categories_link" in (nxt.get("class") or []):
            count_el = nxt.select_one(".popular_categories_count")
            count = int(re.sub(r"\D", "", count_el.get_text()) or 0) if count_el else None
            name = _text(nxt)
            if count_el is not None:
                name = name.replace(_text(count_el), "").strip()
            cid = re.search(r"category_id=(\d+)", nxt.get("href", ""))
            categories.append(
                {
                    "name": f"{parent} > {name}" if parent else name,
                    "category_id": int(cid.group(1)) if cid else None,
                    "count": count,
                }
            )
            nxt = nxt.find_next_sibling()

    return {
        "total": total,
        "listings": listings,
        "has_next": soup.select_one('#pagination a[rel="next"]') is not None,
        "categories": categories,
    }


def parse_detail(html: str, url: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now()
    soup = BeautifulSoup(html, "lxml")
    # Sold/expired pages embed "similar listings" whose prices must not be mistaken for this one.
    for el in soup.select(".similar-items-container, .similar-category"):
        el.decompose()

    status_el = soup.select_one(".ad-status")
    status_classes = set(status_el.get("class", [])) - {"ad-status"} if status_el else set()
    status = "active"
    if status_el is not None:
        status = next(iter(sorted(status_classes)), None) or "inactive"

    id_text = _text(soup.select_one(".block.id"))
    m = re.search(r"\d+", id_text) or re.search(r"-(\d+)\.html", url)
    listing_id = int(m.group(1) if m.lastindex else m.group(0)) if m else None

    desc_el = soup.select_one(".item-description .description")
    description = None
    if desc_el is not None:
        for br in desc_el.find_all("br"):
            br.replace_with("\n")
        description = re.sub(r"\n{3,}", "\n\n", desc_el.get_text()).strip()

    params = {}
    for row in soup.select(".details-row"):
        label = _text(row.select_one("label")).rstrip(":")
        if label:
            params[label] = _text(row.select_one("span"))

    breadcrumbs = [
        {"name": _text(a), "url": urljoin(BASE_URL, a.get("href", ""))}
        for a in soup.select(".categories-path a, ol li a")
        if a.get("href", "").startswith("/skelbimai/")
        and "#" not in a.get("href", "")
        and a.get("href") != "/skelbimai/"
    ]
    seen = set()
    breadcrumbs = [b for b in breadcrumbs if not (b["url"] in seen or seen.add(b["url"]))]

    def _count(sel: str) -> int | None:
        el = soup.select_one(sel)
        digits = re.sub(r"\D", "", el.get_text()) if el else ""
        return int(digits) if digits else None

    renewed_text = _text(soup.select_one(".block.renewed"))
    renewed_rel = re.sub(r"^atnaujintas\s*", "", renewed_text, flags=re.IGNORECASE)
    renewed = parse_age(renewed_rel, now) if renewed_rel else None

    photos = []
    for img in soup.select(".gallery-thumb img"):
        src = img.get("src")
        if src and src not in photos:
            photos.append(src)

    price_el = soup.select_one(".price-amounts .price, .sticky-contact-bar__prices .price, .price")
    price_text = _text(price_el)
    fee_m = re.search(r"saugus pirkimas\s*([\d\s.,]+)", _text(soup.select_one(".price-extras")))

    seller_info = _text(soup.select_one(".profile-info-line"))
    ads_m = re.search(r"Įdėjo skelbimų:\s*(\d+)", seller_info)
    reg_m = re.search(r"Užsiregistravo\s+([^.]+)", seller_info)
    seller = {
        "name": _text(soup.select_one(".profile-data-owner-name")) or None,
        "registered": reg_m.group(1).strip() if reg_m else None,
        "ads_posted": int(ads_m.group(1)) if ads_m else None,
        "verified": soup.select_one(".icon-user-verified") is not None,
    }

    return {
        "id": listing_id,
        "url": url,
        "status": status,
        "status_text": _text(status_el) or None,
        "sold_after_hours": parse_sold_after(_text(status_el)) if status == "sold" else None,
        "title": _text(soup.select_one("h1")),
        "price": parse_price(price_text),
        "price_text": price_text or None,
        "buyer_protection_fee": parse_price(fee_m.group(1)) if fee_m else None,
        "location": _text(soup.select_one(".cities-location")) or None,
        "description": description,
        "params": params,
        "category_path": breadcrumbs,
        "category_url": breadcrumbs[-1]["url"] if breadcrumbs else None,
        "views": _count(".block.showed span"),
        "bookmarks": _count("#ad-bookmarks-count"),
        "renewed_text": renewed_rel or None,
        "renewed_at_approx": renewed.isoformat(timespec="minutes") if renewed else None,
        "photos": photos,
        "photo_count": len(photos),
        "seller": seller,
    }
