import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from flipboard import resale
from flipboard.board import Board
from flipboard.db import dumps
from flipboard.stages import Forbidden
from flipboard.web.app import create_app
from skelbiu_mcp.publishing import Publisher, normalize, valid_live_url, vinted_gallery


@pytest.fixture
def owned(tmp_path):
    board = Board(tmp_path / "board.db")
    card, _ = board.create_card("tech", {"id": 123, "title": "iPhone 14 Plus", "price": 200})
    # A purchased fixture, with its original title/description and all photos already observed.
    board.db.execute("UPDATE cards SET stage='bought' WHERE id=?", (card["id"],))
    board.update(card["id"], {"real_cost": 191, "target_price": 294.25, "floor_price": 266.75,
        "description": "Original description: scratches on the body; screen is intact.",
        "photos": ["https://images1.vinted.net/first.webp", "https://images1.vinted.net/second.webp"],
        "facts": {"model": "iPhone 14 Plus", "condition": "worn"}}, "code")
    return board, card["id"]


def ready(board, cid):
    resale.create_draft(board, cid)
    folder = resale.media_root(board) / str(cid)
    folder.mkdir(parents=True, exist_ok=True)
    photo = folder / "00.image"
    photo.write_bytes(b"\xff\xd8\xff" + b"actual fixture image bytes")
    media = [{"path": str(photo), "sha256": hashlib.sha256(photo.read_bytes()).hexdigest()}]
    payload = resale.get_draft(board, cid)["payload"]
    payload['photo_indices'] = [0]
    for p in resale.PLATFORMS:
        payload["platforms"][p].update(category=["Mobile phones"], condition="Good", parcel_size="Small", account="me (#1)")
    payload["platforms"]["vinted"]["description"] = "Reworded: the body is scratched, the screen has no damage."
    payload["vinted_text"] = {"status": "ready"}
    board.db.execute("UPDATE resale_drafts SET status='ready',media=?,payload=? WHERE card_id=?", (dumps(media), dumps(payload), cid))
    return resale.get_draft(board, cid)


def test_bought_draft_preserves_original_text_and_15_percent_price(owned):
    board, cid = owned
    resale.create_draft(board, cid)
    draft = resale.get_draft(board, cid)
    assert draft["payload"]["description"] == board.get(cid)["description"]
    assert draft["payload"]["price"] == 250
    assert draft["payload"]["platforms"]["vinted"]["condition"] == "Satisfactory"
    resale.create_draft(board, cid)
    assert resale.get_draft(board, cid)["revision"] == 1
    assert board.db.execute("SELECT COUNT(*) FROM resale_publications").fetchone()[0] == 0


def test_original_snapshot_preserves_attributes_and_excludes_seller_avatar(owned):
    board, cid = owned
    board.update(cid, {'platform': 'vinted', 'source_details': {
        'photos': ['https://images1.vinted.net/first.webp'],
        'attributes': {'Brand': 'Apple', 'Model': 'iPhone 14 Plus', 'Storage capacity': '256 GB',
                       'Condition': 'Satisfactory', 'SIM lock': 'Unlocked', 'Colour': 'Black'}}}, 'code')
    payload = resale.suggested_payload(board.get(cid))
    assert payload['photo_indices'] == [0]
    assert payload['platforms']['vinted']['attributes']['internal_memory_capacity'] == '256 GB'
    assert payload['platforms']['vinted']['condition'] == 'Satisfactory'


def test_gallery_parser_binds_to_item_array_and_never_collects_avatar_or_recommendations():
    raw = json.dumps({'item_id': '123', 'photos': [{'url': 'https://images1.vinted.net/device1'},
                     {'url': 'https://images1.vinted.net/device2'}],
                     'seller': {'photo': {'url': 'https://images1.vinted.net/avatar'}},
                     'recommendations': [{'photos': [{'url': 'https://images1.vinted.net/other'}]}]})
    html = '<script>self.__next_f.push(' + json.dumps([1, raw[:30]]) + ');</script>'
    html += '<script>self.__next_f.push(' + json.dumps([1, raw[30:]]) + ');</script>'
    assert vinted_gallery(html, 'https://images1.vinted.net/device1') == [
        'https://images1.vinted.net/device1', 'https://images1.vinted.net/device2']
    with pytest.raises(ValueError, match='complete item gallery'):
        vinted_gallery(html, 'https://images1.vinted.net/avatar')


async def test_download_all_photos_in_order_and_keep_them_after_source_disappears(owned, monkeypatch):
    board, cid = owned
    resale.create_draft(board, cid)
    urls = []
    def respond(request):
        urls.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "image/webp"}, content=b"RIFF0000WEBP" + str(request.url).encode())
    original = httpx.AsyncClient
    monkeypatch.setattr(resale.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    await resale.archive_photos(board, cid)
    draft = resale.get_draft(board, cid)
    assert [m["source"] for m in draft["media"]] == board.get(cid)["photos"] == urls
    await resale.archive_photos(board, cid)
    assert len(urls) == 2  # Later processing uses the cached bytes.


@pytest.mark.parametrize("url", ["http://images1.vinted.net/a", "https://evil.test/a", "https://vinted.net.evil.test/a", "http://127.0.0.1/a"])
def test_photo_download_rejects_arbitrary_hosts(url):
    with pytest.raises(ValueError):
        resale._photo_url(url)


def test_approval_requires_human_current_revision_complete_media_and_floor_override(owned):
    board, cid = owned
    draft = ready(board, cid)
    with pytest.raises(Forbidden, match="only you"):
        resale.approve(board, cid, 1, ["skelbiu"], True, "agent", "me")
    with pytest.raises(Forbidden, match="changed"):
        resale.approve(board, cid, 0, ["skelbiu"], True, "human", "me")
    with pytest.raises(Forbidden, match="below"):
        resale.approve(board, cid, 1, ["skelbiu"], False, "human", "me")
    Path(draft["media"][0]["path"]).write_bytes(b"changed")
    with pytest.raises(Forbidden, match="photo changed"):
        resale.approve(board, cid, 1, ["skelbiu"], True, "human", "me")
    assert board.db.execute("SELECT COUNT(*) FROM resale_publications").fetchone()[0] == 0


def test_approval_freezes_shared_payloads_with_own_vinted_text_and_double_click_is_idempotent(owned):
    board, cid = owned
    ready(board, cid)
    for _ in range(2):
        resale.approve(board, cid, 1, list(resale.PLATFORMS), True, "human", "me")
    rows = board.db.execute("SELECT * FROM resale_publications ORDER BY platform").fetchall()
    assert len(rows) == 2
    first, second = [json.loads(r["payload"]) for r in rows]
    for key in ("title", "price", "photos"):
        assert first[key] == second[key]
    assert first["description"] == "Original description: scratches on the body; screen is intact."
    assert second["description"] == "Reworded: the body is scratched, the screen has no damage."
    assert "photo_indices" not in second
    board.update(cid, {"description": "Changed source after approval", "list_price": 999}, "code")
    assert json.loads(rows[0]["payload"])["price"] == 250
    with pytest.raises(Forbidden, match="already approved"):
        resale.save(board, cid, 1, resale.get_draft(board, cid)["payload"])


async def test_one_marketplace_succeeds_other_unknown_never_resubmitted(owned, monkeypatch):
    board, cid = owned
    ready(board, cid)
    resale.approve(board, cid, 1, list(resale.PLATFORMS), True, "human", "me")
    calls = []
    async def call(platform, tool, args):
        calls.append((platform, tool))
        if tool == "prepare_listing":
            return {"draft_id": platform, "approval_hash": "approved"}
        if platform == "vinted":
            raise TimeoutError("disconnected after submission")
        return {"status": "live", "url": "https://www.skelbiu.lt/skelbimai/iphone-1234.html"}
    monkeypatch.setattr(resale, "mcp_call", call)
    worker = resale.Resale(board)
    await worker.publish()
    await worker.publish()
    assert calls == [(p, t) for p in resale.PLATFORMS for t in ("prepare_listing", "publish_listing")]
    assert board.get(cid)["stage"] == "listed"
    assert len(board.get(cid)["channels"]) == 1
    assert [(r["platform"], r["status"]) for r in board.db.execute("SELECT * FROM resale_publications ORDER BY platform")] == [("skelbiu", "live"), ("vinted", "uncertain")]


def test_edit_blocked_platform_preserves_live_platform_and_requires_new_approval(owned):
    board, cid = owned
    draft = ready(board, cid)
    resale.approve(board, cid, 1, list(resale.PLATFORMS), True, 'human', 'me')
    board.db.execute("UPDATE resale_publications SET status='live',url='https://www.skelbiu.lt/skelbimai/iphone-1234.html' WHERE platform='skelbiu'")
    resale.Resale(board).record_live(cid, 'skelbiu', 'https://www.skelbiu.lt/skelbimai/iphone-1234.html', draft['payload'])
    board.db.execute("UPDATE resale_publications SET status='blocked' WHERE platform='vinted'")
    payload = json.loads(json.dumps(draft['payload']))
    payload['platforms']['vinted']['attributes']['sim_lock'] = 'Unlocked'
    resale.save(board, cid, 1, payload)
    assert resale.get_draft(board, cid)['publications'][0]['platform'] == 'skelbiu'
    assert len(resale.get_draft(board, cid)['publications']) == 1
    resale.approve(board, cid, 2, ['vinted'], True, 'human', 'me')
    assert [r['status'] for r in board.db.execute('SELECT * FROM resale_publications ORDER BY platform')] == ['live', 'pending']
    payload['price'] = 999
    with pytest.raises(Forbidden):
        resale.save(board, cid, 2, payload)


async def test_interrupted_publication_does_not_retry(owned, monkeypatch):
    board, cid = owned
    ready(board, cid)
    resale.approve(board, cid, 1, ["vinted"], True, "human", "me")
    board.db.execute("UPDATE resale_publications SET status='publishing'")
    async def fail(*args):
        pytest.fail("must not call an external tool after an interrupted attempt")
    monkeypatch.setattr(resale, "mcp_call", fail)
    await resale.Resale(board).publish()
    assert resale.get_draft(board, cid)["publications"][0]["status"] == "uncertain"


def tool_payload(tmp_path):
    path = tmp_path / "test.jpg"
    path.write_bytes(b"\xff\xd8\xfffixture")
    return {"title": "iPhone 14 Plus", "description": "Original description with wear.", "price": 250,
        "currency": "EUR", "category": ["Mobile phones"], "condition": "Good", "attributes": {},
        "account": "me (#1)", "parcel_size": "Small", "request_id": "physical-device-1",
        "photos": [{"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]}


def test_tool_preview_survives_process_restart_and_detects_changed_photo(tmp_path):
    item = tool_payload(tmp_path)
    first = Publisher("vinted", tmp_path / "tools.db").prepare(item)
    second = Publisher("vinted", tmp_path / "tools.db").prepare(item)
    assert first["draft_id"] == second["draft_id"]
    Path(item["photos"][0]["path"]).write_bytes(b"\xff\xd8\xffdifferent")
    with pytest.raises(ValueError, match="changed"):
        normalize(item)


def test_new_request_id_cannot_bypass_same_photo_duplicate_protection(tmp_path):
    pub = Publisher('vinted', tmp_path / 'tools.db')
    item = tool_payload(tmp_path)
    pub.prepare(item)
    pub.db.execute("UPDATE listings SET status='uncertain'")
    item['request_id'] = 'a-different-card-for-the-same-device'
    with pytest.raises(ValueError, match='same photos'):
        pub.prepare(item)


async def test_tool_mismatched_approval_cannot_submit(tmp_path):
    pub = Publisher("vinted", tmp_path / "tools.db")
    preview = pub.prepare(tool_payload(tmp_path))
    with pytest.raises(ValueError, match="hash"):
        await pub.publish(preview["draft_id"], "wrong")


async def test_tool_after_submission_timeout_never_clicks_again_across_restart(tmp_path, monkeypatch):
    pub = Publisher("vinted", tmp_path / "tools.db")
    preview = pub.prepare(tool_payload(tmp_path))
    clicks = []
    class Button:
        async def click(self):
            clicks.append(1)
    class Page:
        async def wait_for_url(self, *args, **kw):
            raise TimeoutError()
    @asynccontextmanager
    async def page():
        yield Page()
    async def fill(*args):
        return Button()
    monkeypatch.setattr(pub, "page", page)
    monkeypatch.setattr(pub, "fill", fill)
    assert (await pub.publish(preview["draft_id"], preview["approval_hash"]))["status"] == "uncertain"
    restarted = Publisher("vinted", tmp_path / "tools.db")
    assert (await restarted.publish(preview["draft_id"], preview["approval_hash"]))["status"] == "uncertain"
    assert clicks == [1]


async def test_tool_concurrent_processes_only_one_claims_submission(tmp_path, monkeypatch):
    pub = Publisher("vinted", tmp_path / "tools.db")
    other = Publisher("vinted", tmp_path / "tools.db")
    preview = pub.prepare(tool_payload(tmp_path))
    entered, release = asyncio.Event(), asyncio.Event()
    @asynccontextmanager
    async def page():
        entered.set()
        await release.wait()
        raise ValueError("stop before publishing")
        yield
    monkeypatch.setattr(pub, "page", page)
    task = asyncio.create_task(pub.publish(preview["draft_id"], preview["approval_hash"]))
    await entered.wait()
    assert (await other.publish(preview["draft_id"], preview["approval_hash"]))["status"] == "uncertain"
    release.set()
    assert (await task)["status"] == "blocked"


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://www.vinted.lt/items/new", "https://www.vinted.lt.evil.test/items/123", "https://www.vinted.lt/items/123?x=1"])
def test_invalid_success_urls_rejected(url):
    assert not valid_live_url("vinted", url)


def test_resale_web_requires_csrf_and_shows_original_saved_review(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_DEV", "1")
    monkeypatch.delenv("FLIPBOARD_ALLOWED_LOGINS", raising=False)
    app = create_app(tmp_path / "web.db")
    board = app.state.board
    card, _ = board.create_card("tech", {"id": 3, "title": "iPhone 14 Plus"})
    cid = card["id"]
    board.db.execute("UPDATE cards SET stage='bought',description='Original worn body description',target_price=300 WHERE id=?", (cid,))
    ready(board, cid)
    client = TestClient(app)
    response = client.get(f"/card/{cid}")
    assert response.status_code == 200
    assert "Original worn body description" in response.text
    assert "Approve &amp; publish saved details" in response.text
    assert client.post(f"/card/{cid}/resale/approve").status_code == 403
    response = client.post(f"/card/{cid}/resale/approve", data={"revision": 1, "vinted": "on"},
                           headers={"X-CSRF-Token": client.cookies["csrf"]})
    assert response.status_code == 200
    assert resale.get_draft(board, cid)["publications"][0]["status"] == "pending"


def png_bytes(color="red"):
    import io
    from PIL import Image
    image = Image.new("RGB", (40, 30), color)
    exif = Image.Exif()
    exif[0x8825] = {2: (54.0, 41.0, 0.0)}  # GPS latitude
    out = io.BytesIO()
    image.save(out, "PNG", exif=exif)
    return out.getvalue()


def test_new_draft_waits_for_vinted_paraphrase_before_approval(owned):
    board, cid = owned
    resale.create_draft(board, cid)
    draft = resale.get_draft(board, cid)
    assert draft["texts"] == {"skelbiu": "Original description: scratches on the body; screen is intact.", "vinted": ""}
    assert resale.needs_paraphrase(draft)
    with pytest.raises(Forbidden, match="paraphrased description is not ready"):
        resale.validate(draft["payload"], [{"path": "x"}], ["vinted"])


class FakeRunner:
    version = "codex:test:low"

    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    async def run(self, prompt, schema):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"description": self.reply}


async def test_worker_paraphrases_only_owned_items_once(owned):
    board, cid = owned
    ready(board, cid)
    payload = resale.get_draft(board, cid)["payload"]
    payload["platforms"]["vinted"]["description"] = ""
    payload["vinted_text"] = {"status": "pending"}
    board.db.execute("UPDATE resale_drafts SET payload=? WHERE card_id=?", (dumps(payload), cid))
    runner = FakeRunner("Kėbulas subraižytas, bet ekranas nepažeistas, viskas veikia.")
    board.db.execute("UPDATE cards SET stage='candidate' WHERE id=?", (cid,))
    await resale.Resale(board, runner).paraphrase()
    assert runner.prompts == []  # not bought: no model call
    board.db.execute("UPDATE cards SET stage='bought' WHERE id=?", (cid,))
    await resale.Resale(board, runner).paraphrase()
    await resale.Resale(board, runner).paraphrase()
    draft = resale.get_draft(board, cid)
    assert len(runner.prompts) == 1 and "scratches on the body" in runner.prompts[0]
    assert draft["texts"]["vinted"].startswith("Kėbulas")
    assert draft["payload"]["vinted_text"]["status"] == "ready" and draft["revision"] == 2
    resale.approve(board, cid, 2, ["vinted"], True, "human", "me")
    published = json.loads(board.db.execute("SELECT payload FROM resale_publications").fetchone()["payload"])
    assert published["description"].startswith("Kėbulas")


async def test_paraphrase_failures_are_shown_and_rate_limits_retry_later(owned):
    from flipboard.codex import RateLimited
    board, cid = owned
    resale.create_draft(board, cid)
    await resale.Resale(board, FakeRunner(RateLimited("slow down"))).paraphrase()
    assert resale.get_draft(board, cid)["payload"]["vinted_text"]["status"] == "pending"
    await resale.Resale(board, FakeRunner("Original description: scratches on the body; screen is intact.")).paraphrase()
    draft = resale.get_draft(board, cid)
    assert draft["payload"]["vinted_text"]["status"] == "error" and "identical" in draft["payload"]["vinted_text"]["error"]
    runner = FakeRunner("Another wording entirely, with the same facts.")
    await resale.Resale(board, runner).paraphrase()
    assert runner.prompts == []  # errors wait for you: paste text or paraphrase again


async def test_own_text_is_never_overwritten_by_a_late_paraphrase(owned):
    board, cid = owned
    resale.create_draft(board, cid)
    runner = FakeRunner("A paraphrase that arrived too late for this draft.")

    async def slow(prompt, schema):
        draft = resale.get_draft(board, cid)
        payload = draft["payload"]
        payload["platforms"]["vinted"]["description"] = "My own pasted Vinted text."
        payload["vinted_text"] = {"status": "manual"}
        resale.save(board, cid, draft["revision"], payload)
        return {"description": runner.reply}

    runner.run = slow
    await resale.Resale(board, runner).paraphrase()
    assert resale.get_draft(board, cid)["texts"]["vinted"] == "My own pasted Vinted text."


def test_own_photos_are_cleaned_and_become_vinteds_ordered_selection(owned):
    board, cid = owned
    ready(board, cid)
    added = resale.add_photos(board, cid, 1, [png_bytes("red"), png_bytes("blue")])
    draft = resale.get_draft(board, cid)
    assert added == 2 and draft["revision"] == 2
    assert draft["photo_order"] == {"skelbiu": [0], "vinted": [1, 2]}
    from PIL import Image
    with Image.open(draft["media"][1]["path"]) as image:
        assert image.format == "JPEG" and not image.getexif()  # GPS removed
    with pytest.raises(Forbidden, match="changed"):
        resale.add_photos(board, cid, 1, [png_bytes()])
    with pytest.raises(ValueError, match="JPEG, PNG or WebP"):
        resale.add_photos(board, cid, 2, [b"not an image"])
    payload = draft["payload"]
    payload["platforms"]["vinted"]["photo_indices"] = [2, 1]
    resale.save(board, cid, 2, payload)
    resale.approve(board, cid, 3, list(resale.PLATFORMS), True, "human", "me")
    rows = {r["platform"]: json.loads(r["payload"]) for r in board.db.execute("SELECT * FROM resale_publications")}
    assert [p["path"] for p in rows["vinted"]["photos"]] == [draft["media"][2]["path"], draft["media"][1]["path"]]
    assert [p["path"] for p in rows["skelbiu"]["photos"]] == [draft["media"][0]["path"]]


async def test_saving_original_photos_again_keeps_own_uploads(owned, monkeypatch):
    board, cid = owned
    ready(board, cid)
    resale.add_photos(board, cid, 1, [png_bytes()])

    class Client:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        @asynccontextmanager
        async def stream(self, method, url):
            class R:
                headers = {"content-type": "image/jpeg"}
                def raise_for_status(self): pass
                async def aiter_bytes(self): yield b"\xff\xd8\xff" + url.encode()
            yield R()

    monkeypatch.setattr(resale.httpx, "AsyncClient", Client)
    await resale.archive_photos(board, cid)
    media = resale.get_draft(board, cid)["media"]
    assert [m.get("source") == "upload" for m in media] == [False, False, True]


def test_resale_web_upload_save_order_and_vinted_text(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_DEV", "1")
    monkeypatch.delenv("FLIPBOARD_ALLOWED_LOGINS", raising=False)
    app = create_app(tmp_path / "web.db")
    board = app.state.board
    card, _ = board.create_card("tech", {"id": 3, "title": "iPhone 14 Plus"})
    cid = card["id"]
    board.db.execute("UPDATE cards SET stage='bought',description='Original worn body description',target_price=300 WHERE id=?", (cid,))
    ready(board, cid)
    client = TestClient(app)
    page = client.get(f"/card/{cid}").text
    assert "Description on Vinted" in page and "Reworded: the body is scratched" in page
    headers = {"X-CSRF-Token": client.cookies["csrf"]}
    response = client.post(f"/card/{cid}/resale/upload", data={"revision": 1}, headers=headers,
                           files=[("photos", ("a.png", png_bytes(), "image/png")), ("photos", ("b.png", png_bytes("blue"), "image/png"))])
    assert response.status_code == 200, response.text
    assert resale.get_draft(board, cid)["photo_order"]["vinted"] == [1, 2]
    form = {"revision": 2, "title": "iPhone 14 Plus", "price": 250, "description": "Original worn body description",
            "vinted:description": "My own Vinted text about the worn body.", "vinted:photos": "2,0", "skelbiu:photos": "0"}
    for p in resale.PLATFORMS:
        form |= {f"{p}:category": "Mobile phones", f"{p}:condition": "Good", f"{p}:parcel_size": "Small"}
    assert client.post(f"/card/{cid}/resale/save", data=form, headers=headers).status_code == 200
    draft = resale.get_draft(board, cid)
    assert draft["photo_order"] == {"skelbiu": [0], "vinted": [2, 0]}
    assert draft["texts"]["vinted"] == "My own Vinted text about the worn body."
    assert draft["payload"]["vinted_text"]["status"] == "manual"
    assert client.post(f"/card/{cid}/resale/paraphrase", data={"revision": 3}, headers=headers).status_code == 200
    draft = resale.get_draft(board, cid)
    assert draft["texts"]["vinted"] == "" and resale.needs_paraphrase(draft)


async def test_listed_item_with_uncertain_vinted_gets_text_and_can_be_retried(owned, tmp_path, monkeypatch):
    monkeypatch.setenv("MARKETPLACE_PUBLISH_DB", str(tmp_path / "registry.sqlite3"))
    board, cid = owned
    draft = ready(board, cid)
    resale.approve(board, cid, 1, list(resale.PLATFORMS), True, "human", "me")
    # Legacy draft, approved before Vinted had its own text.
    payload = draft["payload"]
    del payload["platforms"]["vinted"]["description"], payload["vinted_text"]
    board.db.execute("UPDATE resale_drafts SET payload=? WHERE card_id=?", (dumps(payload), cid))
    url = "https://www.skelbiu.lt/skelbimai/iphone-1234.html"
    board.db.execute("UPDATE resale_publications SET status='live',url=? WHERE platform='skelbiu'", (url,))
    resale.Resale(board).record_live(cid, "skelbiu", url, payload)
    board.db.execute("UPDATE resale_publications SET status='uncertain' WHERE platform='vinted'")
    assert board.get(cid)["stage"] == "listed"
    # The registry also remembers the interrupted Vinted attempt and refuses a new one.
    vinted_payload = json.loads(board.db.execute("SELECT payload FROM resale_publications WHERE platform='vinted'").fetchone()[0])
    registry = Publisher("vinted")
    registry.prepare(vinted_payload)
    registry.db.execute("UPDATE listings SET status='uncertain'")

    runner = FakeRunner("Kėbulas subraižytas, bet ekranas nepažeistas.")
    await resale.Resale(board, runner).paraphrase()
    assert resale.get_draft(board, cid)["texts"]["vinted"].startswith("Kėbulas")

    with pytest.raises(Forbidden, match="no uncertain"):
        resale.mark_not_published(board, cid, "skelbiu", "me")
    resale.mark_not_published(board, cid, "vinted", "me")
    draft = resale.get_draft(board, cid)
    assert [(p["platform"], p["status"]) for p in draft["publications"]] == [("skelbiu", "live"), ("vinted", "blocked")]
    resale.add_photos(board, cid, draft["revision"], [png_bytes()])
    draft = resale.get_draft(board, cid)
    resale.approve(board, cid, draft["revision"], ["vinted"], True, "human", "me")
    new_payload = json.loads(board.db.execute("SELECT payload FROM resale_publications WHERE platform='vinted'").fetchone()[0])
    assert new_payload["description"].startswith("Kėbulas") and len(new_payload["photos"]) == 1
    assert Publisher("vinted").prepare(new_payload)["draft_id"]  # registry accepts the new attempt


def test_sold_items_get_no_resale_draft(owned):
    board, cid = owned
    board.db.execute("UPDATE cards SET stage='reserved' WHERE id=?", (cid,))
    with pytest.raises(Forbidden):
        resale.create_draft(board, cid)
    board.db.execute("UPDATE cards SET stage='liquidate' WHERE id=?", (cid,))
    resale.create_draft(board, cid)


def test_not_published_needs_your_confirmation_on_the_card(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIPBOARD_DEV", "1")
    monkeypatch.setenv("MARKETPLACE_PUBLISH_DB", str(tmp_path / "registry.sqlite3"))
    monkeypatch.delenv("FLIPBOARD_ALLOWED_LOGINS", raising=False)
    app = create_app(tmp_path / "web.db")
    board = app.state.board
    card, _ = board.create_card("tech", {"id": 3, "title": "iPhone 14 Plus"})
    cid = card["id"]
    board.db.execute("UPDATE cards SET stage='listed',description='Original worn body description',target_price=300 WHERE id=?", (cid,))
    ready(board, cid)
    resale.approve(board, cid, 1, ["vinted"], True, "human", "me")
    board.db.execute("UPDATE resale_publications SET status='uncertain'")
    client = TestClient(app)
    assert "It was not published" in client.get(f"/card/{cid}").text
    headers = {"X-CSRF-Token": client.cookies["csrf"]}
    assert client.post(f"/card/{cid}/resale/not_published", data={"platform": "vinted"}, headers=headers).status_code == 400
    assert client.post(f"/card/{cid}/resale/not_published", data={"platform": "vinted", "checked": "on"}, headers=headers).status_code == 200
    page = client.get(f"/card/{cid}").text
    assert "Description on Vinted" in page and "Add your own photos" in page
