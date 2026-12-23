"""Market research: catalog matching, the scan/follow panel, survival estimates and the report page."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from flipboard.board import Board
from flipboard.market import CATALOG, _product, load_catalog
from flipboard.market import scan as scan_mod
from flipboard.market.metrics import kaplan_meier, median_time, product_metrics, report, survival_at
from flipboard.market.scan import Market
from flipboard.market.store import ensure, listings, product_row
from flipboard.web.app import create_app
from skelbiu_mcp.parser import parse_detail, parse_sold_after

FIX = Path(__file__).parent / "fixtures"

IPHONE = _product({"key": "iphone-13", "name": "iPhone 13", "query": "iphone 13", "match": ["iphone 13"],
                   "exclude": ["pro", "mini", "max"], "price_min": 150, "price_max": 550})  # fmt: skip


def item(lid, title="iPhone 13 128gb", price=300.0, listed=None):
    return {"id": lid, "title": title, "price": price, "url": f"https://www.skelbiu.lt/skelbimai/x-{lid}.html",
            "listed_at_approx": listed}  # fmt: skip


def ts(days_ago: float) -> str:
    return (datetime.now() - timedelta(days=days_ago)).isoformat(timespec="seconds")


@pytest.fixture
def board(tmp_path):
    return Board(tmp_path / "m.db")


# --- catalog -------------------------------------------------------------------------------------------------


def test_builtin_catalog_loads_and_stays_in_scope():
    cat = load_catalog(str(CATALOG))
    assert len(cat) >= 60
    assert all(p.price_max is None or p.price_max <= 1000 for p in cat.values())
    assert {"Phones", "Gaming", "Watches", "Audio"} <= {p.group for p in cat.values()}


@pytest.mark.parametrize("title,price,ok", [
    ("iPhone 13 128gb", 300, True),
    ("Apple iPhone 13, 256 GB, juodas", 320, True),
    ("iPhone 13 Pro Max 256gb", 400, False),       # a different model
    ("iPhone 13pro 256gb", 300, False),            # glued suffix is still a different model
    ("iPhone 13mini 128gb", 200, False),
    ("iPhone 13 dėklas", 10, False),                # accessory, and below the band
    ("Dėklas iPhone 13", 160, False),               # accessory inside the band
    ("Perku iPhone 13", 300, False),                # wanted ad
    ("iPhone 13 128gb", 900, False),                # above the band
])  # fmt: skip
def test_product_matching(title, price, ok):
    assert IPHONE.matches(item(1, title, price)) is ok


def test_glued_variants_match_their_own_product():
    pro = _product({"key": "p", "query": "iphone 13 pro", "match": ["iphone 13 pro"], "price_min": 100})
    assert pro.matches(item(1, "iPhone 13pro 256gb", 300))
    gpu = _product({"key": "g", "query": "rtx 3060", "match": ["3060"], "price_min": 100})
    assert gpu.matches(item(2, "Gigabyte RTX 3060ti 8gb", 250))


# --- parser ----------------------------------------------------------------------------------------------------


def test_sold_page_gives_time_to_sale():
    d = parse_detail((FIX / "detail_sold_buynow.html").read_text(), "https://www.skelbiu.lt/skelbimai/x.html")
    assert d["status"] == "sold" and d["sold_after_hours"] == 1.0
    assert parse_sold_after("Parduota per 3 d.") == 72.0
    assert parse_sold_after("Parduota per 2 sav.") == 336.0
    assert parse_sold_after("Neaktyvus") is None


# --- panel -----------------------------------------------------------------------------------------------------


async def test_complete_scan_follows_everything_and_detects_sales(board):
    pages = [[item(1), item(2), item(3, "iPhone 13 Pro 128gb")], [item(1)]]
    checks = {2: {"status": "sold", "sold_after_hours": 48, "price": 280, "views": 90, "bookmarks": 3}}

    async def search(prod, platform, known):
        return {"listings": pages.pop(0), "total": 3, "pages": 1, "complete": True}

    async def check(row):
        return checks[row["listing_id"]]

    m = Market(board.db, catalog={"iphone-13": IPHONE}, search=search, check=check)
    first = await m.scan(IPHONE)
    assert first["skelbiu"] == {"matched": 2, "read": 3, "new": 2, "gone": 0, "complete": True, "total": 3}
    second = await m.scan(IPHONE)
    assert second["skelbiu"]["gone"] == 1
    assert await m.check_listings(limit=5) == 1
    rows = {r["listing_id"]: r for r in listings(board.db, "iphone-13")}
    assert rows[1]["status"] == "active" and rows[1]["followed"] == 1 and rows[1]["baseline"] == 1
    assert rows[2]["status"] == "sold" and rows[2]["sold_after_hours"] == 48 and rows[2]["price"] == 280
    assert rows[2]["views"] == 90
    assert product_row(board.db, "iphone-13")["last_complete"] == 1


async def test_big_market_follows_a_sample_and_never_marks_unseen_listings_gone(board, monkeypatch):
    monkeypatch.setattr(scan_mod, "FOLLOW_BASELINE", 3)
    monkeypatch.setattr(scan_mod, "FOLLOW_NEW_PER_SCAN", 1)
    scans = [[item(i) for i in range(1, 21)], [item(i) for i in range(21, 26)]]

    async def search(prod, platform, known):
        return {"listings": scans.pop(0), "total": 700, "pages": 12, "complete": False}

    m = Market(board.db, catalog={"iphone-13": IPHONE}, search=search, check=None)
    await m.scan(IPHONE)
    await m.scan(IPHONE)
    rows = listings(board.db, "iphone-13")
    assert all(r["status"] == "active" for r in rows)  # 1–20 were not seen again, but the scan was partial
    assert sum(r["followed"] for r in rows if r["baseline"]) == 3
    assert sum(r["followed"] for r in rows if not r["baseline"]) == 1
    met = product_metrics(IPHONE, product_row(board.db, "iphone-13"), rows)
    assert met["supply_estimated"] and met["supply"] == 700  # every read result matched
    assert met["demand_estimated"]


async def test_followed_listing_still_up_stays_active_and_removed_is_not_a_sale(board):
    async def search(prod, platform, known):
        return {"listings": [item(1), item(2)], "total": 2, "pages": 1, "complete": True}

    results = {1: {"status": "active", "price": 250, "views": 10}, 2: {"status": "removed"}}

    async def check(row):
        return results[row["listing_id"]]

    m = Market(board.db, catalog={"iphone-13": IPHONE}, search=search, check=check)
    await m.scan(IPHONE)
    old = ts(4)
    board.db.execute("UPDATE market_listings SET first_seen=?, last_seen=?", (old, old))
    assert await m.check_listings(limit=5) == 2
    rows = {r["listing_id"]: r for r in listings(board.db, "iphone-13")}
    assert rows[1]["status"] == "active" and rows[1]["price"] == 250 and rows[1]["min_price"] == 250
    assert rows[2]["status"] == "removed" and rows[2]["exit_at"] > old
    assert await m.check_listings(limit=5) == 0  # nothing due again for FOLLOW_DAYS


async def test_failed_check_is_retried_later_then_given_up(board):
    async def search(prod, platform, known):
        return {"listings": [item(1)], "total": 1, "pages": 1, "complete": True}

    async def check(row):
        raise RuntimeError("network")

    m = Market(board.db, catalog={"iphone-13": IPHONE}, search=search, check=check)
    await m.scan(IPHONE)
    board.db.execute("UPDATE market_listings SET status='gone', last_seen=?", (ts(1),))
    assert await m.check_listings() == 0
    assert listings(board.db, "iphone-13")[0]["status"] == "gone"
    board.db.execute("UPDATE market_listings SET checked_at=?, last_seen=?", (ts(2), ts(10)))
    assert await m.check_listings() == 1
    assert listings(board.db, "iphone-13")[0]["status"] == "removed"


def test_due_picks_never_scanned_then_oldest(board):
    other = _product({"key": "bravo", "query": "bravo", "price_min": 1})
    m = Market(board.db, catalog={"iphone-13": IPHONE, "bravo": other}, search=None, check=None)
    board.db.execute("INSERT INTO market_products (key, last_scan_at) VALUES ('iphone-13', ?)", (ts(2),))
    assert m.due().key == "bravo"
    board.db.execute("INSERT INTO market_products (key, last_scan_at) VALUES ('bravo', ?)", (ts(0.1),))
    assert m.due().key == "iphone-13"
    board.db.execute("UPDATE market_products SET last_scan_at=?", (ts(0.1),))
    assert m.due() is None


async def test_live_search_stops_on_a_page_with_nothing_new(board):
    html = (FIX / "search_newest.html").read_text()

    class Client:
        calls = 0

        async def get(self, url):
            Client.calls += 1
            return type("P", (), {"html": html, "url": url})()

    from skelbiu_mcp.parser import parse_search

    ids = {i["id"] for i in parse_search(html)["listings"]}
    anything = _product({"key": "any", "query": "phone", "max_pages": 10})
    m = Market(board.db, client=Client(), catalog={"any": anything})
    res = await m._search_live(anything, "skelbiu", ids)
    assert res["complete"] is (not parse_search(html)["has_next"])
    assert Client.calls <= scan_mod.MIN_PAGES


# --- statistics ------------------------------------------------------------------------------------------------


def test_kaplan_meier_counts_unsold_listings():
    # Two sold at day 2 and 4, two still up at day 10: half sell by day 4, never 100 %.
    curve = kaplan_meier([(0, 2, True), (0, 4, True), (0, 10, False), (0, 10, False)])
    assert median_time(curve) == 4
    assert survival_at(curve, 3) == pytest.approx(0.75)
    assert survival_at(curve, 30) == pytest.approx(0.5)


def test_kaplan_meier_delayed_entry():
    # A listing first seen at age 20 cannot have sold before day 20, so it is not at risk at day 2.
    curve = kaplan_meier([(0, 2, True), (20, 25, False)])
    assert survival_at(curve, 2) == 0.0


def test_metrics_and_ranking(board):
    now = datetime.now()
    ensure(board.db)
    first = ts(20)
    for key in ("iphone-13",):
        board.db.execute("INSERT INTO market_products (key, first_scan_at, last_scan_at, last_complete_at,"
                         " last_complete, scans) VALUES (?,?,?,?,1,20)", (key, first, ts(0), ts(0)))  # fmt: skip
    rows = []
    for i in range(10):  # sold after i+1 days at 300 €, posted after the first scan
        rows.append(("skelbiu", i, "iphone-13", "u", "t", 300.0, 320.0, 300.0, ts(15), ts(15), ts(14 - i), 0, 1,
                     "sold", ts(14 - i), (i + 1) * 24.0))
    for i in range(10, 15):  # still up, asking 200–240
        p = 200.0 + (i - 10) * 10
        rows.append(("skelbiu", i, "iphone-13", "u", "t", p, p, p, ts(10), ts(10), ts(0), 0, 1, "active", None, None))
    board.db.executemany(
        "INSERT INTO market_listings (platform, listing_id, product, url, title, price, first_price, min_price,"
        " listed_at, first_seen, last_seen, baseline, followed, status, exit_at, sold_after_hours)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)  # fmt: skip
    other = _product({"key": "empty", "query": "empty", "price_min": 1})
    out = report(board.db, {"empty": other, "iphone-13": IPHONE}, at=now)
    assert [r["key"] for r in out] == ["iphone-13", "empty"]
    m = out[0]
    assert m["confidence"] == "ok" and m["supply"] == 5 and not m["supply_estimated"]
    assert m["sold_n"] == 10 and m["demand_per_week"] == pytest.approx(10 / (20 / 7), abs=0.1)
    assert m["sold_median"] == 300 and m["ask_median"] == 220
    assert m["p_sold_7d"] is not None and 0 < m["p_sold_7d"] < 1
    assert m["margin"] == pytest.approx(300 * 0.95 - m["buy_p20"] - 7, abs=0.01)
    assert m["price_cut_share"] == pytest.approx(10 / 15, abs=0.01)
    assert out[1]["confidence"] == "no data"


# --- web -------------------------------------------------------------------------------------------------------


def test_market_pages_render(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_ALLOWED_LOGINS", "me@example.com")
    monkeypatch.delenv("FLIPBOARD_DEV", raising=False)
    monkeypatch.setenv("FLIPBOARD_SECRET_KEY_FILE", str(tmp_path / "secret.key"))
    c = TestClient(create_app(tmp_path / "w.db"), base_url="https://testserver")
    hdr = {"Tailscale-User-Login": "me@example.com"}
    r = c.get("/market", headers=hdr)
    assert r.status_code == 200 and "iPhone 13" in r.text and "Days to sell" in r.text
    assert c.get("/market/iphone-13", headers=hdr).status_code == 200
    assert c.get("/market/nope", headers=hdr).status_code == 404
    assert c.get("/api/market", headers=hdr).json()[0]["confidence"] == "no data"
    assert c.get("/market", headers={"Tailscale-User-Login": "x@y.z"}).status_code == 403
