"""Run the board with made-up data: no accounts, no network requests, nothing sent.

    uv run python scripts/demo.py            # http://127.0.0.1:8000
    uv run python scripts/demo.py --port 9000

Every listing, seller, chat and price here is invented. The database is rebuilt in a temporary directory on each run.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

NOW = datetime.now().replace(microsecond=0)

SHAPES = {
    "phone": '<rect x="118" y="30" width="84" height="164" rx="14" fill="{c}"/>'
             '<rect x="126" y="38" width="32" height="34" rx="8" fill="#0003"/><circle cx="136" cy="49" r="6" fill="#0008"/>'
             '<circle cx="148" cy="61" r="6" fill="#0008"/>',
    "laptop": '<rect x="80" y="54" width="160" height="104" rx="8" fill="{c}"/><rect x="88" y="62" width="144" height="88" fill="#0006"/>'
              '<path d="M58 160h204l12 14H46z" fill="{c}"/>',
    "console": '<rect x="66" y="78" width="188" height="78" rx="16" fill="{c}"/><rect x="100" y="86" width="120" height="62" fill="#0007"/>'
               '<circle cx="83" cy="100" r="8" fill="#0008"/><circle cx="237" cy="132" r="8" fill="#0008"/>',
    "buds": '<rect x="112" y="66" width="96" height="92" rx="30" fill="{c}"/><path d="M112 102h96" stroke="#0004" stroke-width="3"/>'
            '<circle cx="160" cy="118" r="4" fill="#0006"/>',
}  # fmt: skip


def picture(shape: str, colour: str, bg: str) -> str:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 224"><rect width="320" height="224" fill="{bg}"/>'
           f'<ellipse cx="160" cy="196" rx="96" ry="9" fill="#0002"/>{SHAPES[shape].format(c=colour)}</svg>')  # fmt: skip
    return "data:image/svg+xml," + quote(svg)


def ts(**ago: float) -> str:
    return (NOW - timedelta(**ago)).isoformat()


# stage, platform, title, shape, colour, facts, ask, target, comps, city, minutes ago, extra columns
S, V = "skelbiu", "vinted"
CARDS: list[tuple] = [
    ("found", S, "iPhone 14 128GB Midnight", "phone", "#2b3140", {}, 330, None, None, "Kaunas", 4, {}),
    ("found", V, "AirPods Pro 2 USB-C", "buds", "#f4f4f2", {}, 95, None, None, None, 7, {}),
    ("found", S, "MacBook Air M1, žr. aprašymą", "laptop", "#c9ccd1", {"model": "MacBook Air M1"}, 410, None, 3, "Klaipėda", 38,
     {"eval_status": "done", "needs_review": 1, "review_reason": "only 3 comparables (need 5)"}),
    ("candidate", S, "iPhone 13 Pro 256GB Sierra Blue", "phone", "#9db8d1",
     {"model": "iPhone 13 Pro", "storage_gb": 256, "condition": "good", "battery_pct": 88}, 310, 405, 23, "Vilnius", 12, {}),
    ("candidate", V, "Nintendo Switch OLED White", "console", "#e9e9ec",
     {"model": "Nintendo Switch OLED", "condition": "like_new"}, 170, 232, 14, None, 26, {}),
    ("candidate", S, "MacBook Air M2 16GB 256GB", "laptop", "#39424f",
     {"model": "MacBook Air M2", "ram_gb": 16, "storage_gb": 256, "condition": "good", "battery_pct": 93}, 590, 700, 11, "Vilnius", 55, {}),
    ("approved", S, "Steam Deck OLED 512GB", "console", "#30343c",
     {"model": "Steam Deck OLED", "storage_gb": 512, "condition": "like_new"}, 390, 480, 9, "Kaunas", 95,
     {"offer_cap": 380, "total_cap": 390, "auto_negotiate": 1}),
    ("contacted", V, "iPhone 12 mini 128GB Green", "phone", "#a9cdb0",
     {"model": "iPhone 12 mini", "storage_gb": 128, "condition": "good", "battery_pct": 84}, 135, 185, 16, None, 190,
     {"offer_cap": 130, "total_cap": 145, "last_offer": 120}),
    ("negotiating", S, "iPhone 15 128GB Black", "phone", "#33373d",
     {"model": "iPhone 15", "storage_gb": 128, "condition": "like_new", "battery_pct": 95}, 420, 510, 28, "Vilnius", 300,
     {"offer_cap": 410, "total_cap": 415, "last_offer": 380, "seller_price": 400, "last_seller_intent": "counter",
      "intent_p": 0.96, "auto_negotiate": 1, "auto_messages": 1}),
    ("agreed", S, "PlayStation 5 Slim 1TB", "console", "#f1f2f5",
     {"model": "PlayStation 5 Slim", "storage_gb": 1000, "condition": "like_new"}, 330, 405, 19, "Vilnius", 900,
     {"offer_cap": 320, "total_cap": 325, "agreed_price": 315, "agreed_total": 315}),
    ("bought", S, "iPad Air 5 64GB Blue", "phone", "#8fb0d6",
     {"model": "iPad Air 5", "storage_gb": 64, "condition": "good"}, 280, 350, 12, "Vilnius", 2900, {"real_cost": 270}),
    ("prepared", V, "iPhone 13 128GB Pink", "phone", "#f0c9cf",
     {"model": "iPhone 13", "storage_gb": 128, "condition": "good", "battery_pct": 86}, 225, 295, 31, None, 5800, {"real_cost": 228}),
    ("listed", S, "MacBook Air M1 8GB 256GB", "laptop", "#d9c7b4",
     {"model": "MacBook Air M1", "ram_gb": 8, "storage_gb": 256, "condition": "good"}, 360, 450, 17, "Kaunas", 12000,
     {"real_cost": 355, "list_price": 445, "floor_price": 395}),
    ("reserved", S, "iPhone 14 Pro 128GB Purple", "phone", "#6d6080",
     {"model": "iPhone 14 Pro", "storage_gb": 128, "condition": "like_new", "battery_pct": 91}, 410, 520, 24, "Vilnius", 15000,
     {"real_cost": 405, "list_price": 515, "floor_price": 450, "sold_price": 510, "sold_channel": "vinted.lt"}),
    ("done", V, "AirPods Max Silver", "buds", "#dfe2e6", {"model": "AirPods Max", "condition": "good"}, 230, 300, 10, None, 20000,
     {"real_cost": 235, "sold_price": 300, "profit_real": 58}),
    ("done", S, "iPhone 12 64GB Blue", "phone", "#3d5a80", {"model": "iPhone 12", "storage_gb": 64}, 140, 190, 22, "Vilnius", 26000,
     {"real_cost": 140, "sold_price": 185, "profit_real": 45}),
    ("discarded", S, "iPhone 13 Pro, iCloud locked", "phone", "#888", {"model": "iPhone 13 Pro"}, 120, None, None, "Kaunas", 70,
     {"discard_reason": "hard flag: locked"}),
    ("discarded", V, "Nintendo Switch Lite", "console", "#e8d44d", {"model": "Nintendo Switch Lite"}, 110, 118, 15, None, 80,
     {"discard_reason": "profit 1 € < 20 €"}),
]  # fmt: skip

DESCRIPTION = ("Parduodu tvarkingą telefoną. Viskas veikia, baterija originali. Pridedu dėžutę ir laidą. "
               "Galima apžiūrėti Vilniuje.")  # fmt: skip
CHAT = [  # (ours, text): the buy-side conversation on the negotiating card
    (1, "Sveiki, ar prekė dar aktuali? Ar tiktų 380 €?"),
    (0, "Sveiki, taip, aktuali. 380 per mažai, galėčiau už 400 €."),
]


def seed_board(board) -> None:
    from flipboard.db import dumps

    db = board.db
    phones = board.create_tab("Tech deals", "tech")
    board.create_tab("ThinkPad", "thinkpad")
    ids = {}
    for n, (stage, platform, title, shape, colour, facts, ask, target, comps, city, mins, extra) in enumerate(CARDS):
        host = "www.skelbiu.lt/skelbimai/demo" if platform == S else "www.vinted.lt/items/demo"
        bg = ("#e7edf3", "#f0ebe3", "#e6efe8", "#eee8f0")[n % 4]
        card, _ = board.create_card("tech", {
            "id": 900000 + n, "platform": platform, "title": title, "price": ask, "location": city,
            "url": f"https://{host}-{n}", "image": picture(shape, colour, bg)}, tab_id=phones)  # fmt: skip
        cols = {"stage": stage, "facts": dumps(facts), "created_at": ts(minutes=mins), "stage_changed_at": ts(minutes=mins / 2),
                "comps_n": comps, "description": DESCRIPTION if shape == "phone" else None}  # fmt: skip
        if target:
            cost = extra.get("real_cost") or ask
            cols |= {"target_price": target, "costs_est": 7, "profit_est": target - cost - 7, "facts_confidence": 0.97,
                     "quick_sale_price": round(target * 0.88), "floor_price": round(cost + 7 + max(20, cost * 0.1)),
                     "valuation_confidence": 0.8, "eval_status": "done"}  # fmt: skip
        if extra.get("real_cost"):
            cols["bought_at"] = ts(minutes=mins)
        if stage == "done":
            cols["sold_at"] = NOW.isoformat()
        cols |= extra
        db.execute(f"UPDATE cards SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?", (*cols.values(), card["id"]))
        ids[stage] = ids.get(stage) or card["id"]
        if target:
            board.event(card["id"], "code", "decision", {
                "condition": {"choice": facts.get("condition", "good"), "confidence": 0.94},
                "lock_status": {"choice": "unlocked", "confidence": 0.91},
                "is_replica": {"choice": "no", "confidence": 0.98}})  # fmt: skip

    top = ids["candidate"]
    db.execute("UPDATE cards SET seller=? WHERE id=?", (dumps({
        "name": "Demo seller", "registered": "2021", "ads_posted": 6, "verified": True, "views": 41, "bookmarks": 3,
        "fetched_at": ts(minutes=10)}), top))  # fmt: skip

    db.execute("INSERT INTO chats (chat_id,card_id,side,title,intent,intent_p,price,draft,updated_at)"
               " VALUES (1,?,'buy','demo','counter',0.96,400,?,?)",
               (ids["negotiating"], "Suprantu. Susitikime per vidurį: 390 €?", ts(minutes=9)))  # fmt: skip
    for i, (mine, text) in enumerate(CHAT):
        at = (NOW - timedelta(minutes=30 - 20 * i)).timestamp() * 1000
        db.execute("INSERT INTO chat_messages (chat_id,time_ms,mine,text) VALUES (1,?,?,?)", (int(at), mine, text))
    for key in ("contacted", "negotiating"):
        db.execute("INSERT INTO outbox (card_id,kind,idempotency_key,payload,status,created_at,sent_at)"
                   " VALUES (?,'seller_first_message',?,?,'sent',?,?)",
                   (ids[key], f"demo-{key}", json.dumps({"text": CHAT[0][1]}), ts(hours=1), ts(hours=1)))  # fmt: skip
    db.execute("INSERT INTO delist_tasks (card_id,channel,url,created_at) VALUES (?,'skelbiu.lt','https://www.skelbiu.lt/',?)",
               (ids["reserved"], ts(hours=2)))  # fmt: skip
    board.propose(top, "add_note", {"text": "Same model sold in 2 days last week"}, "Fast mover, worth a quick offer", "agent")

    for words, found, new in (("iphone 13 pro", 48, 3), ("switch oled", 31, 1), ("macbook air", 57, 2)):
        db.execute("INSERT INTO search_jobs (section,tab_id,params,status,created_at,finished_at,found,new)"
                   " VALUES ('tech',?,?,'done',?,?,?,?)",
                   (phones, json.dumps({"keywords": words}), ts(minutes=9), ts(minutes=8), found, new))  # fmt: skip
    db.execute("INSERT INTO model_spend (day,provider,calls) VALUES (?,'codex',42)", (date.today().isoformat(),))
    for kind in ("scan", "chat", "worker"):
        board.health(kind, "ok", "demo")


def seed_status(board) -> None:
    from flipboard import settings, status

    far = (NOW + timedelta(days=1)).isoformat()  # keep the demo's checks from going stale
    settings.put(board.db, "integrations", json.dumps(
        {name: {"status": "ok", "detail": "demo", "checked_at": far, "since": ts(days=2)} for name in status.CHECKS}))
    settings.put(board.db, "worker_activity", json.dumps({"text": "Demo data: nothing is sent", "at": far}))


def seed_market(board, seed: int = 7) -> None:
    """Simulated listings: each product has a typical price and speed of sale; the page computes the rest."""
    from flipboard.market import load_catalog
    from flipboard.market.store import ensure

    rnd, db = random.Random(seed), board.db
    ensure(db)
    lid = 1_000_000
    for key, p in load_catalog().items():
        low, high = p.price_min or 40, p.price_max or 600
        price, speed, count = rnd.uniform(low * 1.3, (low + high) / 2), rnd.uniform(4, 40), rnd.randint(18, 60)
        active = 0
        for i in range(count):
            lid += 1
            baseline = i < count // 3
            age = rnd.uniform(30, 45) if baseline else rnd.uniform(0.2, 29)
            first_seen = min(age, 30)
            ask = round(price * rnd.gauss(1, 0.12))
            sells = rnd.expovariate(1 / speed)
            gone = rnd.expovariate(1 / 90)
            state, end = ("sold", sells) if sells < min(age, gone) else ("removed", gone) if gone < age else ("active", None)
            if end is not None and age - end > first_seen:  # left the market before the first scan
                continue
            active += state == "active"
            out = ts(days=age - end) if end is not None else None
            db.execute(
                "INSERT INTO market_listings (platform,listing_id,product,url,title,price,first_price,min_price,listed_at,"
                "first_seen,last_seen,baseline,followed,status,exit_at,sold_after_hours,views,checked_at)"
                " VALUES ('skelbiu',?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
                (lid, key, f"https://www.skelbiu.lt/skelbimai/demo-{lid}.html", f"{p.name} (demo)", ask,
                 round(ask * rnd.choice((1, 1, 1.08))), ask, ts(days=age), ts(days=first_seen), out or NOW.isoformat(),
                 int(baseline), state, out, round(end * 24, 1) if state == "sold" else None,
                 int(rnd.uniform(5, 25) * (end or age)), out or NOW.isoformat()))  # fmt: skip
        db.execute("INSERT INTO market_products (key,first_scan_at,last_scan_at,last_complete_at,last_total,last_matched,"
                   "last_read,last_pages,last_complete,scans) VALUES (?,?,?,?,?,?,?,2,1,30)",
                   (key, ts(days=30), ts(hours=3), ts(hours=3), active, active, active))  # fmt: skip
        for d in range(0, 30, 3):
            db.execute("INSERT INTO market_snapshots VALUES (?,'skelbiu',?,?,?,1,?)",
                       (key, ts(days=d), active, active, round(price * rnd.gauss(1, 0.02))))  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the board with made-up data")
    parser.add_argument("--port", type=int, default=8000)
    port = parser.parse_args().port
    with tempfile.TemporaryDirectory(prefix="pirikupas-demo-") as tmp:
        os.environ.update(FLIPBOARD_DEV="1", FLIPBOARD_MESSAGING="1", FLIPBOARD_DB=str(Path(tmp) / "demo.db"),
                          FLIPBOARD_SECRET_KEY_FILE=str(Path(tmp) / "secret.key"),
                          FLIPBOARD_ALLOWED_LOGINS="", FLIPBOARD_ALLOWED_HOSTS="")  # fmt: skip
        import uvicorn

        from flipboard.web.app import create_app

        app = create_app()
        board = app.state.board
        board.db.execute("PRAGMA synchronous=OFF")  # throwaway data: don't wait for the disk on every insert
        seed_board(board)
        seed_status(board)
        seed_market(board)
        print(f"Demo board: http://127.0.0.1:{port}  (Ctrl+C stops it and deletes the data)")
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
