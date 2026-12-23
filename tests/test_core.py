from datetime import datetime
from pathlib import Path

import pytest

from skelbiu_mcp import bargain
from skelbiu_mcp.client import build_search_url, listing_url, normalize_category
from skelbiu_mcp.parser import parse_age, parse_detail, parse_price, parse_search
from skelbiu_mcp.store import Store

FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 10, 15, 23, 0)


def load(name: str) -> str:
    return (FIX / name).read_text()


# --- client helpers -----------------------------------------------------------


def test_build_search_url():
    url = build_search_url("iphone 15", "komunikacijos/mobilus-telefonai/", 100, 900.0, "newest", 2)
    assert url == (
        "https://www.skelbiu.lt/skelbimai/komunikacijos/mobilus-telefonai/2"
        "?keywords=iphone+15&orderBy=1&cost_min=100&cost_max=900"
    )
    assert build_search_url(sort="relevance") == "https://www.skelbiu.lt/skelbimai/?orderBy=2"
    with pytest.raises(ValueError):
        build_search_url(sort="cheapest")


def test_normalize_category_and_listing_url():
    assert normalize_category("https://www.skelbiu.lt/skelbimai/a/b/c/3?x=1") == "a/b/c"
    assert normalize_category("/skelbimai/a/b/") == "a/b"
    assert normalize_category(None) == ""
    assert listing_url("87647412") == "https://www.skelbiu.lt/skelbimai/87647412.html"
    assert listing_url("/skelbimai/x-1.html") == "https://www.skelbiu.lt/skelbimai/x-1.html"


# --- parsing ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [("600 &euro;", 600.0), ("1 559 €", 1559.0), ("12,50 €", 12.5), ("Sutartinė", None), ("", None)],
)
def test_parse_price(text, expected):
    assert parse_price(text) == expected


def test_parse_age():
    assert parse_age("prieš 2 val.", NOW) == datetime(2026, 10, 15, 21, 0)
    assert parse_age("prieš 3 d.", NOW) == datetime(2026, 10, 12, 23, 0)
    assert parse_age("spalio 11 d.", NOW) == datetime(2026, 10, 11)
    assert parse_age("gruodžio 24 d.", NOW) == datetime(2025, 12, 24)  # future date -> last year
    assert parse_age("nesąmonė", NOW) is None


def test_parse_search_newest():
    res = parse_search(load("search_newest.html"), NOW)
    assert len(res["listings"]) == 24
    first = res["listings"][0]
    assert first["id"] == 87647412
    assert first["price"] == 500.0
    assert first["location"] == "Vilnius"
    assert first["url"].endswith("-87647412.html")
    assert first["title"].lower().startswith("iphone 15 pro max")
    assert all(x["price"] for x in res["listings"])


def test_parse_search_price_change_and_categories():
    res = parse_search(load("search_relevance.html"), NOW)
    assert res["total"] == 4956
    assert res["has_next"]
    changed = [x for x in res["listings"] if x["price_change_pct"] is not None]
    assert changed and changed[0]["price_change_pct"] == -15.4
    assert any(c["category_id"] == 38661 for c in res["categories"])
    assert res["listings"][0]["promotion_level"] == 7


def test_parse_detail():
    d = parse_detail(load("detail.html"), "https://www.skelbiu.lt/skelbimai/iphone-15-pro-max-256gb-87647412.html", NOW)
    assert d["id"] == 87647412
    assert d["price"] == 500.0
    assert d["params"]["Modelis"] == "iPhone 15 Pro Max"
    assert d["category_url"].endswith("/apple/iphone-15-pro-max/")
    assert [b["name"] for b in d["category_path"]][0] == "Komunikacijos"
    assert d["photo_count"] == 8
    assert d["seller"]["ads_posted"] == 473
    assert "\n" in d["description"]


# --- bargain logic ----------------------------------------------------------------


def test_tokens_and_similarity():
    a = bargain.tokens("Parduodu iPhone 15 Pro Max 256 GB")
    assert a == ["iphone", "15", "pro", "max", "256gb"]
    same = bargain.similarity(a, bargain.tokens("iphone 15 pro max 256gb"))
    other = bargain.similarity(a, bargain.tokens("iPhone 15 128gb"))
    assert same == 1.0 and other < 0.45


def test_classify_negation_and_flags():
    assert not bargain.classify("Telefonas be defektų, defektų nėra")["red_flags"]
    flags = bargain.classify("iPhone dalims, neveikia ekranas, iCloud užrakintas")["red_flags"]
    assert {"for_parts_or_broken", "locked"} <= flags.keys()
    assert bargain.classify("Brangiai perku iPhone")["is_wanted_ad"]
    assert bargain.classify("iPhone ekranų keitimas")["is_service_ad"]
    assert "urgent_sale" in bargain.classify("Parduodu skubiai")["positive_signals"]


def _cands(prices, title="iPhone 15 Pro Max 256gb", start=1000):
    return [{"id": i, "title": title, "price": p} for i, p in enumerate(prices, start=start)]


def test_evaluate_verdicts():
    market = _cands([600, 610, 590, 620, 580, 600, 605, 595, 615, 2])  # 2 € placeholder is ignored
    target = {"id": 1, "title": "iPhone 15 Pro Max 256 GB", "price": 420}
    r = bargain.evaluate(target, market)
    assert r["verdict"] == "strong_bargain"
    assert r["estimated_market_price"] == 600
    assert r["score"] > 80
    assert (
        bargain.evaluate({**target, "title": "iPhone 15 Pro Max dėklas", "price": 10}, market)["verdict"]
        == "insufficient_data"
    )  # no case comparables

    assert bargain.evaluate({**target, "price": 600}, market)["verdict"] == "fair_price"
    assert bargain.evaluate({**target, "price": 800}, market)["verdict"] == "overpriced"
    risky = bargain.evaluate({**target, "description": "Parduodu dalims, neįsijungia"}, market)
    assert risky["verdict"] == "cheap_but_risky"
    assert bargain.evaluate({**target, "title": "Perku iPhone 15"}, market)["verdict"] == "not_a_sale"
    assert bargain.evaluate(target, market[:2])["verdict"] == "insufficient_data"


def test_evaluate_ignores_dissimilar_models():
    market = _cands([600] * 6) + _cands([150] * 20, title="iPhone 15 Pro Max dėklas", start=2000)
    r = bargain.evaluate({"id": 1, "title": "iPhone 15 Pro Max 256gb", "price": 590}, market)
    assert r["estimated_market_price"] == 600


def test_evaluate_on_real_fixture():
    cands = parse_search(load("category_page2.html"), NOW)["listings"]
    d = parse_detail(load("detail.html"), "https://www.skelbiu.lt/skelbimai/x-87647412.html", NOW)
    r = bargain.evaluate(d, cands)
    assert r["comparables_stats"]["n"] >= 10
    assert r["verdict"] in {"good_deal", "strong_bargain"}
    assert not r["red_flags"]


# --- store --------------------------------------------------------------------------


def test_store_watch_and_price_history(tmp_path):
    s = Store(tmp_path / "t.db")
    s.add_watch("w", {"keywords": "iphone"}, "notes")
    item = {"id": 5, "url": "u", "title": "t", "price": 100.0}
    assert s.upsert_listing(item)["is_new"]
    assert s.mark_watch_listing("w", 5)
    assert not s.mark_watch_listing("w", 5)
    obs = s.upsert_listing({**item, "price": 80.0})
    assert obs == {"is_new": False, "previous_price": 100.0}
    assert [p["price"] for p in s.price_history(5)] == [100.0, 80.0]
    assert s.get_watch("w")["tracked_listings"] == 1
    assert len(s.listings_for_watch("w")) == 1
    assert s.remove_watch("w") and s.get_watch("w") is None


def test_parse_detail_sold_buy_now():
    d = parse_detail(load("detail_sold_buynow.html"), "https://www.skelbiu.lt/skelbimai/x-87645144.html", NOW)
    assert d["status"] == "sold"
    assert d["status_text"] == "Parduota per 1 val."
    assert d["price"] == 450.0  # not the 550 € of a "similar listings" card
    assert d["buyer_protection_fee"] == 23.2
    assert d["category_url"].endswith("/iphone-15-pro-max/")
    assert parse_detail(load("detail.html"), "u", NOW)["status"] == "active"
