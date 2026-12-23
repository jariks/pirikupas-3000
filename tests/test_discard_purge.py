"""Quick discard from the board, stale-deal purges and newest-first evaluation."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from flipboard import settings
from flipboard.web.app import ago
from flipboard.worker import Worker
from test_web import client, post  # noqa: F401  (fixture)


def card(board, lid, stage="found", hours_old=0.0):
    cid = board.create_card("tech", {"id": lid, "url": f"https://www.skelbiu.lt/skelbimai/{lid}.html",
                                     "title": "iPhone 13 128GB", "price": 300})[0]["id"]  # fmt: skip
    created = (datetime.now() - timedelta(hours=hours_old)).isoformat(timespec="seconds")
    board.ensure_tabs()
    tab = next((t["id"] for t in board.tabs() if t["section"] == "tech"), None)
    board.db.execute("UPDATE cards SET stage=?, created_at=?, tab_id=? WHERE id=?", (stage, created, tab, cid))
    return cid


def test_discard_button_discards_and_undo_brings_it_back(client):  # noqa: F811
    c, board = client
    cid = card(board, 1)
    r = post(c, f"/card/{cid}/discard")
    assert r.status_code == 200 and r.json()["ok"]
    got = board.get(cid)
    assert got["stage"] == "discarded" and got["discard_reason"] == "discarded by me@example.com"
    assert post(c, f"/card/{cid}/reevaluate").status_code == 200
    assert board.get(cid)["stage"] == "found" and board.get(cid)["eval_status"] == "pending"


def test_discard_keeps_a_given_reason_and_refuses_later_stages(client):  # noqa: F811
    c, board = client
    cid = card(board, 1, stage="candidate")
    assert post(c, f"/card/{cid}/discard", {"reason": "already sold"}).status_code == 200
    assert board.get(cid)["discard_reason"] == "already sold"
    busy = card(board, 2, stage="bought")
    assert post(c, f"/card/{busy}/discard").status_code == 409
    assert board.get(busy)["stage"] == "bought"
    assert post(c, "/card/999/discard").status_code == 404


def test_board_shows_discard_button_only_where_it_works(client):  # noqa: F811
    c, board = client
    card(board, 1, stage="candidate")
    card(board, 2, stage="bought")
    tab = board.get(1)["tab_id"]
    html = c.get(f"/?tab={tab}", headers=HDR).text
    assert html.count('class="icon discard"') == 1


def test_purge_discards_stale_found_and_candidate_only(tmp_path):
    from flipboard.board import Board

    board = Board(tmp_path / "p.db")
    old_found, old_cand = card(board, 1, hours_old=60), card(board, 2, "candidate", hours_old=60)
    fresh, old_bought = card(board, 3, hours_old=2), card(board, 4, "bought", hours_old=200)
    w = Worker(board, SimpleNamespace(), SimpleNamespace(version="t"), None)
    assert w.purge_stale() == 2
    for cid in (old_found, old_cand):
        assert board.get(cid)["stage"] == "discarded"
        assert board.get(cid)["discard_reason"] == "stale: not acted on within 48 h"
    assert board.get(fresh)["stage"] == "found" and board.get(old_bought)["stage"] == "bought"

    settings.put(board.db, "stale_deal_hours", "0")
    card(board, 5, hours_old=500)
    assert w.purge_stale() == 0


async def test_newest_cards_are_evaluated_first(tmp_path, monkeypatch):
    import flipboard.worker as worker_mod
    from flipboard.board import Board

    board = Board(tmp_path / "e.db")
    ids = [card(board, i) for i in range(1, 5)]
    seen = []

    async def evaluate(cid):
        seen.append(cid)
        return "ok"

    monkeypatch.setattr(worker_mod, "EVALS_PER_TICK", 2)
    await Worker(board, SimpleNamespace(evaluate=evaluate), SimpleNamespace(version="t"), None).evaluate_some()
    assert seen == [ids[3], ids[2]]


def test_ago():
    def at(**kw):
        return (datetime.now() - timedelta(**kw)).isoformat(timespec="seconds")

    assert ago(at(minutes=5)) == "5 min" and ago(at(hours=3)) == "3 h" and ago(at(days=2)) == "2 d"
    assert ago(None) == "" and ago("garbage") == ""


HDR = {"Tailscale-User-Login": "me@example.com"}
