"""Bought items become reviewable resale drafts. Only a human can queue publication.

Publication records hold immutable approved snapshots. Interrupted submissions are never
automatically retried; successes on one marketplace survive failures on the other.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from . import writer
from .board import Board
from .codex import TRANSIENT, CodexRunner
from .db import dumps, now
from .stages import Forbidden

OWNED = {"bought", "inspected", "prepared", "drafted"}
# Still yours and for sale: the resale editor, paraphrase and publishing work in all of these. Reserved and later are sold.
FOR_SALE = OWNED | {"listed", "liquidate"}
PLATFORMS = ("skelbiu", "vinted")


def media_root(board: Board) -> Path:
    dbfile = board.db.execute("PRAGMA database_list").fetchone()[2]
    return Path(os.environ.get("FLIPBOARD_MEDIA_DIR", str(Path(dbfile).parent / "media"))).resolve()


MAX_UPLOADS = 30


def platform_text(payload: dict[str, Any], platform: str) -> str:
    """Skelbiu keeps the shared (original) body; Vinted gets its own so it is not flagged as a duplicate."""
    config = payload["platforms"][platform]
    if "description" in config:
        return config["description"]
    return payload.get("description", "") if platform == "skelbiu" else ""


def platform_photos(payload: dict[str, Any], platform: str, count: int) -> list[int]:
    """Indices into the saved media, in publication order. Older drafts share one selection."""
    indices = payload["platforms"][platform].get("photo_indices")
    return list(indices if indices is not None else payload.get("photo_indices", range(count)))


def get_draft(board: Board, card_id: int) -> dict[str, Any] | None:
    row = board.db.execute("SELECT * FROM resale_drafts WHERE card_id=?", (card_id,)).fetchone()
    if not row:
        return None
    payload, media = json.loads(row["payload"]), json.loads(row["media"])
    return {**dict(row), "payload": payload, "media": media,
            "texts": {p: platform_text(payload, p) for p in PLATFORMS},
            "photo_order": {p: platform_photos(payload, p, len(media)) for p in PLATFORMS},
            "publications": [dict(r) for r in board.db.execute(
                "SELECT platform,status,url,error FROM resale_publications WHERE card_id=? ORDER BY platform", (card_id,))]}


def suggested_payload(card: dict[str, Any]) -> dict[str, Any]:
    target = card.get("target_price")
    price = float(round(target * .85)) if target and math.isfinite(target) else None
    payload = {"title": card.get("title") or "", "description": card.get("description") or "",
            "price": price, "market_price": target, "discount_pct": 15,
            "platforms": {p: {"category": [], "condition": "", "attributes": {},
                               "parcel_size": "", "account": ""} for p in PLATFORMS}}
    facts = card.get("facts") or {}
    model = facts.get("model") or ""
    if model.lower().startswith("iphone"):
        payload["platforms"]["skelbiu"]["category"] = ["Komunikacijos", "Mobilieji telefonai", "Apple", model]
        payload["platforms"]["vinted"]["category"] = ["Mobile phones"]
        payload["platforms"]["vinted"]["attributes"]["brand"] = "Apple"
        if facts.get("storage_gb"):
            payload["platforms"]["vinted"]["attributes"]["internal_memory_capacity"] = f"{facts['storage_gb']} GB"
    if facts.get("condition"):
        payload["platforms"]["skelbiu"]["condition"] = "Nauja" if facts["condition"] == "new" else "Naudota"
        payload["platforms"]["vinted"]["condition"] = {
            "new": "New without tags", "like_new": "Very good", "good": "Good", "worn": "Satisfactory",
            "for_parts": "Not fully functional"}.get(facts["condition"], "")
    payload["photo_indices"] = list(range(len(card.get("photos") or [])))
    payload["platforms"]["vinted"]["description"] = ""  # filled by the worker's paraphrase or by you
    payload["vinted_text"] = {"status": "pending"}
    return enrich_payload(payload, card)


def enrich_payload(payload: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    snapshot = card.get('source_details') or {}
    if card.get('platform') != 'vinted' and snapshot.get('category_path'):
        payload['platforms']['skelbiu']['category'] = [c['name'] for c in snapshot['category_path']]
    if card.get('platform') == 'vinted' and snapshot:
        attributes = snapshot.get('attributes') or {}
        config = payload['platforms']['vinted']
        for label, field in [('Brand', 'brand'), ('Model', 'model'), ('Storage capacity', 'internal_memory_capacity'),
                             ('SIM lock', 'sim_lock'), ('Colour', 'color')]:
            if attributes.get(label):
                config['attributes'][field] = attributes[label]
        if attributes.get('Condition'):
            config['condition'] = attributes['Condition']
        gallery = {u.split('?')[0] for u in snapshot.get('photos', [])}
        if gallery:
            payload['photo_indices'] = [i for i, u in enumerate(card.get('photos') or []) if u.split('?')[0] in gallery]
    return payload


def create_draft(board: Board, card_id: int) -> None:
    card = board.get(card_id)
    if card["stage"] not in FOR_SALE:
        raise Forbidden(["resale drafts require an item you own and still sell"])
    board.db.execute(
        "INSERT OR IGNORE INTO resale_drafts(card_id,payload,created_at,updated_at) VALUES(?,?,?,?)",
        (card_id, dumps(suggested_payload(card)), now(), now()))


def _photo_url(url: str) -> str:
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme != "https" or not any(
        host == d or host.endswith("." + d) for d in ("vinted.net", "dgn.lt", "skelbiu.lt")
    ):
        raise ValueError("photo must come from a marketplace image host over HTTPS")
    return url


async def archive_photos(board: Board, card_id: int) -> None:
    card = board.get(card_id)
    paths = card.get("photos") or []
    if not paths:
        raise ValueError("no original photos were saved on this card")
    folder = media_root(board) / str(card_id)
    folder.mkdir(parents=True, exist_ok=True)
    media = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for i, source in enumerate(paths):
            url = _photo_url(source)
            path = folder / f"{i:02d}.image"
            if not path.exists():
                content = bytearray()
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    if response.headers.get("content-type", "").split(";")[0] not in (
                        "image/jpeg", "image/png", "image/webp"
                    ):
                        raise ValueError(f"photo {i + 1} is not a supported image")
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 20 * 1024 * 1024:
                            raise ValueError("photo exceeds 20 MB")
                if not content:
                    raise ValueError("empty photo")
                tmp = path.with_suffix(".part")
                tmp.write_bytes(content)
                tmp.replace(path)
            media.append({"path": str(path), "source": source,
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    draft = get_draft(board, card_id)
    media += [m for m in (draft["media"] if draft else []) if m.get("source") == "upload"]  # keep your own photos
    board.db.execute("UPDATE resale_drafts SET media=?,status='ready',error=NULL,updated_at=? WHERE card_id=?",
                     (dumps(media), now(), card_id))


def validate(payload: dict[str, Any], media: list[dict[str, Any]], platforms: list[str]) -> None:
    reasons = []
    if not 3 <= len(payload.get("title", "").strip()) <= 80:
        reasons.append("title must contain 3–80 characters")
    price = payload.get("price")
    if not isinstance(price, (float, int)) or not math.isfinite(price) or price <= 0:
        reasons.append("enter a positive price")
    if not media:
        reasons.append("original photos must finish downloading")
    if not platforms or set(platforms) - set(PLATFORMS):
        reasons.append("select Skelbiu and/or Vinted")
    for p in platforms:
        text = platform_text(payload, p).strip()
        if not text and p == "vinted":
            reasons.append("vinted: the paraphrased description is not ready; wait for it or paste your own")
        elif not 10 <= len(text) <= 5000:
            reasons.append(f"{p}: description must contain 10–5000 characters")
        indices = platform_photos(payload, p, len(media))
        if not 1 <= len(indices) <= 20 or len(set(indices)) != len(indices) or any(
            not isinstance(i, int) or isinstance(i, bool) or i < 0 or i >= len(media) for i in indices
        ):
            reasons.append(f"{p}: select 1–20 saved photos")
        config = payload.get("platforms", {}).get(p) or {}
        if not config.get("category"):
            reasons.append(f"{p}: select the category path")
        if not config.get("condition"):
            reasons.append(f"{p}: select the actual condition")
        if not config.get("account"):
            reasons.append(f"{p}: account has not been checked; check listing forms first")
        if p == "vinted" and not config.get("parcel_size"):
            reasons.append("vinted: choose the packed parcel size")
    if reasons:
        raise Forbidden(reasons)


def save(board: Board, card_id: int, revision: int, payload: dict[str, Any]) -> None:
    with board.tx():
        draft = get_draft(board, card_id)
        if not draft or draft["revision"] != revision:
            raise Forbidden(["the draft changed; reopen the card before saving"])
        if board.get(card_id)["stage"] not in FOR_SALE:
            raise Forbidden(["this item is no longer awaiting resale"])
        if any(p['status'] not in ('blocked', 'live') for p in draft['publications']):
            raise Forbidden(["publication already approved; resolve its results before changing this draft"])
        live = {p['platform'] for p in draft['publications'] if p['status'] == 'live'}
        if live:
            # Skelbiu publishes the shared description/photo selection; Vinted has its own copies.
            frozen = ('title', 'price') + (('description', 'photo_indices') if 'skelbiu' in live else ())
            if any(payload.get(k) != draft['payload'].get(k) for k in frozen):
                raise Forbidden(['the shared title and price (and the Skelbiu text and photos once live) can no longer change'])
            for p in draft['publications']:
                if p['status'] == 'live' and payload['platforms'][p['platform']] != draft['payload']['platforms'][p['platform']]:
                    raise Forbidden(['details of a live publication cannot be edited here'])
        board.db.execute("DELETE FROM resale_publications WHERE card_id=? AND status='blocked'", (card_id,))
        board.db.execute("UPDATE resale_drafts SET payload=?,revision=revision+1,updated_at=? WHERE card_id=?",
                         (dumps(payload), now(), card_id))
        board.event(card_id, "human", "resale_edited", {"revision": revision + 1})


def approve(board: Board, card_id: int, revision: int, platforms: list[str], below_floor: bool,
            actor: str, user: str) -> None:
    if actor != "human":
        raise Forbidden(["only you can approve resale publication"])
    with board.tx():
        card, draft = board.get(card_id), get_draft(board, card_id)
        if card["stage"] not in FOR_SALE:
            raise Forbidden(["this item is no longer awaiting resale"])
        if not draft or draft["revision"] != revision or draft["status"] != "ready":
            raise Forbidden(["draft changed or photos are not ready; reopen the card"])
        payload = draft["payload"]
        validate(payload, draft["media"], platforms)
        if payload["price"] < (card.get("floor_price") or 0) and not below_floor:
            raise Forbidden([f"price is below the {card['floor_price']:.2f} € floor; explicitly approve this price"])
        for platform in dict.fromkeys(platforms):
            selected_media = [draft["media"][i] for i in platform_photos(payload, platform, len(draft["media"]))]
            for photo in selected_media:
                if hashlib.sha256(Path(photo["path"]).read_bytes()).hexdigest() != photo["sha256"]:
                    raise Forbidden(["a saved photo changed; prepare the draft again"])
            snapshot = {"title": payload["title"], "price": payload["price"]}
            snapshot.update({k: v for k, v in payload["platforms"][platform].items()
                             if k not in ("form", "description", "photo_indices")})
            snapshot.update(description=platform_text(payload, platform), photos=selected_media,
                            currency="EUR", request_id=f"resale:{card_id}:{platform}")
            board.db.execute(
                "INSERT INTO resale_publications(card_id,platform,revision,payload,approved_by,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?) ON CONFLICT(card_id,platform) DO UPDATE SET status='pending',payload=excluded.payload,"
                "revision=excluded.revision,approved_by=excluded.approved_by,error=NULL,updated_at=excluded.updated_at"
                " WHERE resale_publications.status='blocked'", (card_id, platform, revision, dumps(snapshot), user, now(), now()))
        board.event(card_id, "human", "resale_approved", {"revision": revision, "platforms": platforms,
                                                         "price": payload["price"], "below_floor": below_floor, "by": user})


async def mcp_call(platform: str, tool: str, args: dict[str, Any]) -> Any:
    from . import vinted
    if platform == "vinted":
        async with vinted.mcp_session() as session:
            return await vinted.call(session, tool, args)
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    params = StdioServerParameters(command=sys.executable, args=["-m", "skelbiu_mcp.server"], env=dict(os.environ))
    try:
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            return await vinted.call(session, tool, args)
    except BaseExceptionGroup as group:
        leaf = group
        while isinstance(leaf, BaseExceptionGroup):
            leaf = leaf.exceptions[0]
        raise leaf from None


def clean_photo(raw: bytes) -> bytes:
    """Re-encode an uploaded photo as JPEG: upright, at most 2560 px, and without EXIF (phone GPS, serials)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in ("JPEG", "PNG", "WEBP"):
                raise ValueError("upload JPEG, PNG or WebP photos (export HEIC photos as JPEG first)")
            image = ImageOps.exif_transpose(image).convert("RGB")
            image.thumbnail((2560, 2560))
            out = io.BytesIO()
            image.save(out, "JPEG", quality=90, optimize=True)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError):
        raise ValueError("upload JPEG, PNG or WebP photos (export HEIC photos as JPEG first)") from None
    return out.getvalue()


def add_photos(board: Board, card_id: int, revision: int, blobs: list[bytes]) -> int:
    """Add your own photos to the draft. Vinted switches to them, since the original photos mark a duplicate."""
    if not blobs:
        raise Forbidden(["choose at least one photo"])
    if any(len(b) > 20 * 1024 * 1024 for b in blobs):
        raise Forbidden(["a photo exceeds 20 MB"])
    cleaned = [clean_photo(b) for b in blobs]
    folder = media_root(board) / str(card_id)
    folder.mkdir(parents=True, exist_ok=True)
    with board.tx():
        draft = get_draft(board, card_id)
        if not draft or draft["revision"] != revision or draft["status"] != "ready":
            raise Forbidden(["the draft changed or its original photos are not saved yet; reopen the card"])
        if board.get(card_id)["stage"] not in FOR_SALE:
            raise Forbidden(["this item is no longer awaiting resale"])
        if any(p["status"] not in ("blocked", "live") for p in draft["publications"]):
            raise Forbidden(["publication already approved; resolve its results before adding photos"])
        media, payload = draft["media"], draft["payload"]
        if sum(m.get("source") == "upload" for m in media) + len(cleaned) > MAX_UPLOADS:
            raise Forbidden([f"at most {MAX_UPLOADS} own photos per item"])
        added = []
        for content in cleaned:
            path = folder / f"upload-{uuid.uuid4().hex}.image"
            tmp = path.with_suffix(".part")
            tmp.write_bytes(content)
            tmp.replace(path)
            added.append(len(media))
            media.append({"path": str(path), "source": "upload", "sha256": hashlib.sha256(content).hexdigest()})
        live = {p["platform"] for p in draft["publications"] if p["status"] == "live"}
        for p in PLATFORMS:
            if p not in live:  # pin the current order so the shared fallback cannot shift underneath it
                payload["platforms"][p]["photo_indices"] = draft["photo_order"][p]
        if "vinted" not in live:
            current = [i for i in draft["photo_order"]["vinted"] if media[i].get("source") == "upload"]
            payload["platforms"]["vinted"]["photo_indices"] = (current + added)[:20]
        board.db.execute("UPDATE resale_drafts SET media=?,payload=?,revision=revision+1,updated_at=? WHERE card_id=?",
                         (dumps(media), dumps(payload), now(), card_id))
        board.event(card_id, "human", "resale_photos_added", {"count": len(added), "revision": revision + 1})
    return len(added)


def mark_not_published(board: Board, card_id: int, platform: str, user: str) -> None:
    """You checked the marketplace: an uncertain attempt did not create a listing. Unblock editing and approval."""
    from skelbiu_mcp.publishing import Publisher

    with board.tx():
        if board.get(card_id)["stage"] not in FOR_SALE:
            raise Forbidden(["this item is no longer for sale"])
        row = board.db.execute("SELECT id FROM resale_publications WHERE card_id=? AND platform=? AND status='uncertain'",
                               (card_id, platform)).fetchone()
        if not row:
            raise Forbidden(["no uncertain publication for this item"])
        # The publishing registry would otherwise refuse every new attempt for this physical item.
        Publisher(platform).forget_attempt(f"resale:{card_id}:{platform}")
        board.db.execute("UPDATE resale_publications SET status='blocked',error=?,updated_at=? WHERE id=?",
                         ("You confirmed it was not published; edit and approve again", now(), row["id"]))
        board.event(card_id, "human", "resale_not_published", {"platform": platform, "by": user})


def needs_paraphrase(draft: dict[str, Any]) -> bool:
    payload = draft["payload"]
    return ((payload.get("vinted_text") or {}).get("status", "pending") == "pending"
            and not platform_text(payload, "vinted").strip()
            # An uncertain attempt still gets text ready, in case you confirm it was not published.
            and not any(p["platform"] == "vinted" and p["status"] in ("live", "pending", "publishing")
                        for p in draft["publications"]))


class Resale:
    def __init__(self, board: Board, runner: CodexRunner | None = None):
        self.board = board
        self.runner = runner

    async def paraphrase(self) -> None:
        """Word one item's Vinted description differently from the original. Only items you own and still sell."""
        if self.runner is None:
            return
        board = self.board
        for row in board.db.execute("SELECT card_id FROM resale_drafts d JOIN cards c ON c.id=d.card_id"
                                    " WHERE c.stage IN ('bought','inspected','prepared','drafted','listed','liquidate')"
                                    " ORDER BY card_id").fetchall():
            draft = get_draft(board, row["card_id"])
            if draft and needs_paraphrase(draft):
                break
        else:
            return
        card_id, payload = row["card_id"], draft["payload"]
        source = payload.get("description") or board.get(card_id).get("description") or ""
        try:
            if len(source.strip()) < 10:
                raise ValueError("the original description is too short to paraphrase")
            text, outcome = await writer.paraphrase(self.runner, payload["title"], source), None
        except TRANSIENT:
            return  # stays pending for a later tick
        except Exception as e:
            text, outcome = "", f"{e}"[:300]
        with board.tx():
            draft = get_draft(board, card_id)
            if not draft or not needs_paraphrase(draft):
                return  # you wrote your own text meanwhile
            payload = draft["payload"]
            payload["platforms"]["vinted"]["description"] = text
            payload["vinted_text"] = ({"status": "error", "error": outcome} if outcome else
                                      {"status": "ready", "model": self.runner.version})
            board.db.execute("UPDATE resale_drafts SET payload=?,revision=revision+1,updated_at=? WHERE card_id=?",
                             (dumps(payload), now(), card_id))
            board.event(card_id, "code", "resale_paraphrased", {"ok": not outcome, "error": outcome})

    async def prepare(self) -> None:
        board = self.board
        for row in board.db.execute("SELECT id FROM cards WHERE stage IN ('bought','inspected','prepared','drafted','listed','liquidate')"
                                    " AND NOT EXISTS(SELECT 1 FROM resale_drafts WHERE card_id=cards.id) LIMIT 20").fetchall():
            create_draft(board, row['id'])
        row = board.db.execute("SELECT card_id FROM resale_drafts WHERE status='preparing' ORDER BY card_id LIMIT 1").fetchone()
        if not row:
            return
        card = board.get(row['card_id'])
        if card.get('platform') == 'vinted' and not (card.get('source_details') or {}).get('attributes'):
            try:
                snapshot = await mcp_call('vinted', 'get_listing_snapshot', {'url': card['source_url']})
                board.update(card['id'], {'source_details': snapshot}, 'code', reason='original listing details preserved for resale')
                draft = get_draft(board, card['id'])
                if draft['revision'] == 1:
                    payload = enrich_payload(draft['payload'], board.get(card['id']))
                    board.db.execute('UPDATE resale_drafts SET payload=? WHERE card_id=? AND revision=1', (dumps(payload), card['id']))
            except Exception as e:
                board.health('resale', 'error', f"Original details for #{card['id']} unavailable: {str(e)[:300]}")
        try:
            await archive_photos(board, row["card_id"])
        except Exception as e:
            board.db.execute("UPDATE resale_drafts SET status='blocked',error=?,updated_at=? WHERE card_id=?",
                             (str(e)[:500], now(), row["card_id"]))
            return
        draft = get_draft(board, row['card_id'])
        payload = draft['payload']
        for p in PLATFORMS:
            config = payload['platforms'][p]
            if config.get('category'):
                try:
                    info = await mcp_call(p, 'inspect_listing_form', {
                        'title': payload['title'], 'category': config['category'], 'attributes': config['attributes']})
                    config.update(account=info.get('account', ''), form=info)
                    for field in info.get('fields', []):
                        if field.get('id') in ('mainCity', 'ad-type', 'user-type') and field.get('current'):
                            config['attributes'].setdefault(field['id'], field['current'])
                except Exception as e:
                    config['form'] = {'error': str(e)[:400]}
        board.db.execute('UPDATE resale_drafts SET payload=?,revision=revision+1,updated_at=? WHERE card_id=? AND revision=?'
                         ' AND NOT EXISTS(SELECT 1 FROM resale_publications WHERE card_id=?)',
                         (dumps(payload), now(), row['card_id'], draft['revision'], row['card_id']))

    async def publish(self) -> None:
        board = self.board
        # A process dying after an external submission must never cause a second click.
        board.db.execute("UPDATE resale_publications SET status='uncertain',error='Worker interrupted; inspect the marketplace before resolving'"
                         " WHERE status='publishing'")
        rows = board.db.execute("SELECT * FROM resale_publications WHERE status='pending' ORDER BY id LIMIT 2").fetchall()
        for row in rows:
            if board.get(row["card_id"])["stage"] not in FOR_SALE:
                board.db.execute("UPDATE resale_publications SET status='blocked',error='Item is no longer for sale' WHERE id=?", (row["id"],))
                continue
            try:
                # Prepare only fills a durable local tool draft; no external submission.
                prepared = await mcp_call(row["platform"], "prepare_listing", {"listing": json.loads(row["payload"])})
                board.db.execute("UPDATE resale_publications SET status='publishing',remote_draft=?,approval_hash=?,updated_at=? WHERE id=?",
                                 (prepared["draft_id"], prepared["approval_hash"], now(), row["id"]))
                result = await mcp_call(row["platform"], "publish_listing", {
                    "draft_id": prepared["draft_id"], "approval_hash": prepared["approval_hash"]})
                state = result.get("status", "uncertain")
                if state not in ("live", "blocked", "uncertain"):
                    state = "uncertain"
                url = result.get("url") if state == "live" else None
                if state == "live" and not url:
                    state = "uncertain"
                with board.tx():
                    board.db.execute("UPDATE resale_publications SET status=?,url=?,error=?,updated_at=? WHERE id=?",
                                     (state, url, result.get("error"), now(), row["id"]))
                    if state == "live":
                        self.record_live(row["card_id"], row["platform"], url, json.loads(row["payload"]))
            except Exception as e:
                current = board.db.execute("SELECT status FROM resale_publications WHERE id=?", (row["id"],)).fetchone()[0]
                state = "uncertain" if current == "publishing" else "blocked"
                board.db.execute("UPDATE resale_publications SET status=?,error=?,updated_at=? WHERE id=?",
                                 (state, str(e)[:500], now(), row["id"]))

    def record_live(self, card_id: int, platform: str, url: str, payload: dict[str, Any]) -> None:
        from skelbiu_mcp.publishing import valid_live_url
        if not valid_live_url(platform, url):
            raise ValueError("publisher returned an invalid listing URL")
        with self.board.tx():
            card = self.board.get(card_id)
            channels = [ch for ch in card.get("channels") or [] if ch.get("name") != platform]
            channels.append({"name": platform, "url": url, "status": "live"})
            fields = {"channels": channels, "list_price": payload["price"]}
            if card["stage"] in OWNED:
                self.board.move(card_id, "listed", "code", fields)
            else:
                self.board.update(card_id, fields, "code")
            self.board.event(card_id, "code", "resale_published", {"platform": platform, "url": url})
