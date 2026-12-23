"""The board: FastAPI + Jinja + htmx. Only humans use this app; the agent has its own server (agent.py).

Access: the app listens on a unix socket or 127.0.0.1 and is published to your laptop by `tailscale serve`, which
adds the `Tailscale-User-Login` header. Requests without an allowed login are refused (fail closed).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware

from .. import approval, negotiate, resale, settings, status
from ..acquire import queue_search, seller_profile
from ..board import Board, NotFound
from ..chat import attention, card_chats, card_outbox, dismiss_banner, mark_sent
from ..db import default_db_path
from ..market import load_catalog
from ..market.metrics import report as market_report
from ..market.store import ensure as ensure_market
from ..market.store import listings as market_listings
from ..sections import get_section, load_sections
from ..stages import COLLAPSED, LABEL, LANE, STAGES, Forbidden, human_targets

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

# Fields offered in the card panel for each human target stage.
FORM_FIELDS: dict[str, list[tuple[str, str, str]]] = {
    "approved": [("offer_cap", "Offer cap €", "number"), ("total_cap", "Total cap € (incl. delivery)", "number")],
    "agreed": [("agreed_price", "Agreed price €", "number"), ("agreed_total", "Agreed total €", "number")],
    "bought": [("real_cost", "Real cost € (all-in)", "number")],
    "reserved": [("buyer", "Buyer", "text"), ("sold_price", "Price €", "number"), ("sold_channel", "Channel", "text"),
                 ("price_override", "Allow below floor", "checkbox")],  # fmt: skip
    "handed_over": [("payment_confirmed", "Payment received in bank", "checkbox"), ("sale_fees", "Fees €", "number"),
                    ("shipping_cost", "Shipping €", "number")],  # fmt: skip
    "discarded": [("discard_reason", "Reason", "text")],
}
NUMBER_FIELDS = {"offer_cap", "total_cap", "agreed_price", "agreed_total", "real_cost", "sold_price", "sale_fees",
                 "shipping_cost", "list_price"}  # fmt: skip
BOOL_FIELDS = {"price_override", "payment_confirmed", "needs_review"}
LANES = [("acquire", "Acquire"), ("prepare", "Prepare"), ("sell", "Sell")]
PLATFORMS = {"skelbiu.lt": ("skelbiu", "Skelbiu"), "vinted.": ("vinted", "Vinted")}


def platform(url: str | None) -> dict[str, str]:
    """Which marketplace a listing URL belongs to, for the badge on each card."""
    for host, (key, title) in PLATFORMS.items():
        if url and host in url:
            return {"key": key, "title": title, "icon": f"/static/platforms/{key}.ico"}
    return {"key": "other", "title": "Other", "icon": ""}


templates.env.globals["platform"] = platform


def ago(ts: str | None) -> str:
    """'5 min', '3 h', '2 d': how long ago a card was found, so fresh deals stand out."""
    if not ts:
        return ""
    try:
        secs = (datetime.now() - datetime.fromisoformat(ts)).total_seconds()
    except ValueError:
        return ""
    if secs < 3600:
        return f"{max(1, int(secs // 60))} min"
    return f"{int(secs // 3600)} h" if secs < 86400 else f"{int(secs // 86400)} d"


templates.env.filters["ago"] = ago
# Cache-busting token for static files, so a deploy never pairs new pages with an old stylesheet.
templates.env.globals["asset_v"] = str(int(max(f.stat().st_mtime for f in (HERE / "static").rglob("*") if f.is_file())))


_QUERY_VALUE = re.compile(r"([?&])([^=&\s\"]+)=([^&\s\"]*)")
_SECRET_KEY = re.compile(r"(?:pass(?:word|wd)?|pwd|token|secret|csrf)$", re.IGNORECASE)


def _redact_query(text: str) -> str:
    def redact(match: re.Match[str]) -> str:
        if _SECRET_KEY.search(unquote_plus(match[2])):
            return f"{match[1]}{match[2]}=[redacted]"
        return match[0]

    return _QUERY_VALUE.sub(redact, text)


class _RedactQuery(logging.Filter):
    """Remove secret query values before Uvicorn's access formatter sees them."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_query(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _redact_query(record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactQuery())


COLLAPSED_ROWS = 100


def _allowed_logins() -> set[str]:
    return {x.strip() for x in os.environ.get("FLIPBOARD_ALLOWED_LOGINS", "").split(",") if x.strip()}


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if request.url.path.startswith("/static/"):
            return await call_next(request)
        hosts = {h.strip() for h in os.environ.get("FLIPBOARD_ALLOWED_HOSTS", "").split(",") if h.strip()}
        if hosts and request.headers.get("host", "").split(":")[0] not in hosts:
            return Response("bad host", status_code=400)
        login = request.headers.get("tailscale-user-login")
        allowed = _allowed_logins()
        if allowed:
            if login not in allowed:
                return Response("forbidden", status_code=403)
        elif os.environ.get("FLIPBOARD_DEV") == "1":
            login = login or "dev"
        else:
            return Response("forbidden: set FLIPBOARD_ALLOWED_LOGINS (or FLIPBOARD_DEV=1 locally)", status_code=403)
        request.state.user = login
        if request.method not in ("GET", "HEAD"):
            cookie = request.cookies.get("csrf")
            if not cookie or not secrets.compare_digest(cookie, request.headers.get("x-csrf-token", "")):
                return Response("csrf check failed", status_code=403)
        response = await call_next(request)
        if not request.cookies.get("csrf"):
            response.set_cookie("csrf", secrets.token_urlsafe(24), httponly=False, samesite="strict",
                                secure=os.environ.get("FLIPBOARD_DEV") != "1")  # fmt: skip
        return response


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
}


class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response


def create_app(db_path: Path | str | None = None) -> FastAPI:
    app = FastAPI(title="Pirikupas 3000", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(AuthMiddleware)
    app.add_middleware(SecurityHeaders)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    board = Board(db_path or default_db_path())
    ensure_market(board.db)
    app.state.board = board

    @app.exception_handler(NotFound)
    async def not_found(request: Request, exc: NotFound) -> Response:
        return JSONResponse({"ok": False, "reasons": [str(exc)]}, status_code=404)  # a bad id is not a server error

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception) -> Response:
        """Any crash becomes a visible error in the board, never a silent failure."""
        board.health("web", "error", f"{request.method} {request.url.path}: {type(exc).__name__}: {exc}")
        return JSONResponse({"ok": False, "reasons": [f"server error: {type(exc).__name__}: {exc}"]},
                            status_code=500, headers=SECURITY_HEADERS)

    def status_data() -> dict[str, Any]:
        results = status.with_staleness(status.load(board.db))
        return {"activity": status.current_activity(board.db), "queues": status.queues(board.db),
                "checks": [(name, label, results.get(name, {"status": "unknown", "detail": "not checked yet"}))
                           for name, (label, _, _) in status.CHECKS.items()],
                "banners": status.banners(results)}  # fmt: skip

    def status_ctx(request: Request) -> dict[str, Any]:
        return ctx(request, **status_data())

    @app.get("/status-bar", response_class=HTMLResponse)
    async def status_bar(request: Request) -> Response:
        return templates.TemplateResponse(request, "_status.html", status_ctx(request))

    @app.get("/api/status")
    async def api_status() -> Any:
        return {"activity": status.current_activity(board.db), "queues": status.queues(board.db),
                "checks": status.with_staleness(status.load(board.db))}  # fmt: skip

    @app.post("/status/check")
    async def status_check(request: Request) -> Response:
        settings.put(board.db, "status_check_requested", "1")
        return JSONResponse({"ok": True, "note": "Checking connections: results appear within a minute"})

    def ctx(request: Request, **extra: Any) -> dict[str, Any]:
        return {"request": request, "csrf": request.cookies.get("csrf", ""), "LABEL": LABEL, **extra}

    def approval_defaults(card: dict[str, Any]) -> dict[str, Any]:
        return approval.defaults(board, card)

    def current_tab(tab: int | None) -> dict[str, Any] | None:
        board.ensure_tabs()
        tabs = board.tabs()
        return next((t for t in tabs if t["id"] == tab), tabs[0] if tabs else None)

    def board_ctx(request: Request, tab: dict[str, Any] | None) -> dict[str, Any]:
        sections = load_sections()
        tab_id = tab["id"] if tab else -1
        cards = board.list(tab_id=tab_id, limit=-1)
        resale_rows = {r['card_id']: r for r in board.db.execute(
            "SELECT d.card_id,d.status,group_concat(p.status) publications FROM resale_drafts d"
            " LEFT JOIN resale_publications p ON p.card_id=d.card_id GROUP BY d.card_id")}
        for card in cards:
            state = resale_rows.get(card['id'])
            if state:
                publications = (state['publications'] or '').split(',')
                card['resale_note'] = ('Resale needs attention' if state['status'] == 'blocked' or any(
                    s in publications for s in ('blocked', 'uncertain')) else 'Publishing resale…' if any(
                    s in publications for s in ('pending', 'publishing')) else 'Resale published' if 'live' in publications
                    else 'Approve resale listing' if state['status'] == 'ready' else 'Saving resale photos…')
        by_stage: dict[str, list[dict[str, Any]]] = {s[0]: [] for s in STAGES}
        for c in cards:
            by_stage[c["stage"]].append(c)
        by_stage["found"].sort(key=lambda c: (not c["needs_review"], c["eval_status"] != "pending", -c["id"]))
        # Highest estimated profit first; newest breaks ties (fresh deals are the ones still for sale)
        by_stage["candidate"].sort(key=lambda c: (c["profit_est"] is None, -(c["profit_est"] or 0), -c["id"]))
        # Collapsed stages only grow (hundreds of discards a day) and the board refreshes every 30 s: render the first
        # COLLAPSED_ROWS; "Show all" fetches the rest from /board/rows.
        collapsed = {st: board.list(tab_id=tab_id, stage=st, limit=COLLAPSED_ROWS) for st in sorted(COLLAPSED)}
        lanes = [
            (key, title, [s[0] for s in STAGES if s[1] == key and s[0] not in COLLAPSED]) for key, title in LANES
        ]
        return ctx(
            request, tab=tab, tabs=board.tabs(), sections=sections, lanes=lanes, by_stage=by_stage,
            collapsed=collapsed, counts=board.counts(tab_id=tab_id), health=board.health_summary(),
            stats=board.stats(tab_id=tab_id), proposals=board.proposals(), jobs=_recent_jobs(board, tab_id),
            human_stages={s[0] for s in STAGES if s[2] == "human"}, delist=board.delist_tasks(),
            chat_attention=attention(board), watches=board.watches(tab_id) if tab else [],
            model=settings.get(board.db, "codex_active") or "",
            badges=_badges(board, cards), busy_card=status.current_activity(board.db).get("card_id"),
            **status_data(),
        )  # fmt: skip

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, tab: int | None = None) -> Response:
        t = current_tab(tab)
        if tab is not None and (t is None or t["id"] != tab):
            return RedirectResponse("/")
        return templates.TemplateResponse(request, "board.html", board_ctx(request, t))

    @app.get("/board", response_class=HTMLResponse)
    async def board_partial(request: Request, tab: int | None = None) -> Response:
        t = current_tab(tab)
        if tab is not None and (t is None or t["id"] != tab):
            return Response(headers={"HX-Redirect": "/"})
        return templates.TemplateResponse(request, "_board.html", board_ctx(request, t))

    @app.get("/board/rows/{stage}", response_class=HTMLResponse)
    async def board_rows(request: Request, stage: str, tab: int | None = None) -> Response:
        t = current_tab(tab)
        if stage not in COLLAPSED or t is None or (tab is not None and t["id"] != tab):
            return Response("not found", status_code=404)
        cards = board.list(tab_id=t["id"], stage=stage, limit=-1)
        return templates.TemplateResponse(request, "_rows.html", {"cards": cards})

    # --- tabs and watches ----------------------------------------------------------------------------------------

    @app.post("/tabs")
    async def tab_create(request: Request) -> Response:
        form = dict(await request.form())
        try:
            tab_id = board.create_tab(str(form.get("name") or ""), str(form.get("section") or ""))
        except (KeyError, ValueError) as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True, "tab_id": tab_id})

    @app.post("/tabs/{tab_id}/rename")
    async def tab_rename(request: Request, tab_id: int) -> Response:
        form = dict(await request.form())
        try:
            board.rename_tab(tab_id, str(form.get("name") or ""))
        except (NotFound, ValueError) as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True})

    @app.post("/tabs/{tab_id}/delete")
    async def tab_delete(request: Request, tab_id: int) -> Response:
        try:
            board.delete_tab(tab_id)
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except NotFound as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=404)
        return JSONResponse({"ok": True})

    @app.post("/watch/{watch_id}/delete")
    async def watch_delete(request: Request, watch_id: int) -> Response:
        board.delete_watch(watch_id)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    # --- settings ------------------------------------------------------------------------------------------------

    @app.get("/market", response_class=HTMLResponse)
    async def market_page(request: Request, window: int = 30) -> Response:
        window = min(max(window, 7), 180)
        rows = market_report(board.db, load_catalog(), window_days=window)
        groups = sorted({r["group"] for r in rows})
        return templates.TemplateResponse(request, "market.html", ctx(
            request, tabs=board.tabs(), rows=rows, groups=groups, window=window,
            scanned=sum(1 for r in rows if r["scans"]), total=len(rows),
        ))  # fmt: skip

    @app.get("/market/{key}", response_class=HTMLResponse)
    async def market_product(request: Request, key: str, window: int = 30) -> Response:
        catalog = load_catalog()
        if key not in catalog:
            raise NotFound(f"unknown market product {key}")
        window = min(max(window, 7), 180)
        prod = catalog[key]
        m = market_report(board.db, {key: prod}, window_days=window)[0]
        rows = sorted(market_listings(board.db, key), key=lambda r: r["exit_at"] or r["last_seen"], reverse=True)
        snaps = [dict(r) for r in board.db.execute(
            "SELECT * FROM market_snapshots WHERE product=? ORDER BY observed_at DESC LIMIT 60", (key,))]  # fmt: skip
        return templates.TemplateResponse(request, "market_product.html", ctx(
            request, tabs=board.tabs(), product=prod, m=m, window=window, snaps=snaps,
            sold=[r for r in rows if r["status"] == "sold"][:50],
            active=sorted((r for r in rows if r["status"] == "active"), key=lambda r: r["price"] or 0)[:80],
            exits=[r for r in rows if r["status"] in ("removed", "unlisted", "gone")][:30],
        ))  # fmt: skip

    @app.get("/api/market")
    async def market_api(window: int = 30) -> Response:
        return JSONResponse(market_report(board.db, load_catalog(), window_days=min(max(window, 7), 180)))

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, saved: str | None = None) -> Response:
        values = {k: settings.get(board.db, k) for k in settings.DEFAULTS}
        return templates.TemplateResponse(request, "settings.html", ctx(
            request, tabs=board.tabs(), tab=None, values=values, logins=settings.login_summary(board.db),
            active=settings.get(board.db, "codex_active"), saved=saved, platforms=settings.PLATFORMS,
            autologin=status.StatusChecker(board).autologin_state(),
        ))  # fmt: skip

    @app.post("/settings")
    async def settings_save(request: Request) -> Response:
        form = dict(await request.form())
        values = {k: str(form[k]).strip() or None for k in settings.DEFAULTS if k in form}
        try:
            for k, v in values.items():
                settings.validate(k, v)
        except ValueError as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        for k, v in values.items():
            settings.put(board.db, k, v)
        return JSONResponse({"ok": True})

    @app.post("/settings/login/{platform_name}")
    async def login_save(request: Request, platform_name: str) -> Response:
        form = dict(await request.form())
        try:
            if form.get("delete"):
                settings.delete_login(board.db, platform_name)
            else:
                settings.save_login(board.db, platform_name, str(form.get("username") or "").strip(),
                                    str(form.get("password") or ""))  # fmt: skip
        except (ValueError, OSError) as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True})

    @app.get("/card/{card_id}", response_class=HTMLResponse)
    async def card_panel(request: Request, card_id: int, want: str | None = None, error: str | None = None) -> Response:
        try:
            card = board.get(card_id)
        except NotFound:
            return Response("not found", status_code=404)
        section = get_section(card["section"])
        targets = human_targets(card["stage"])
        blockers = {t: board.can_move(card_id, t, "human") for t in targets}
        return templates.TemplateResponse(request, "card.html", ctx(
            request, card=card, section=section, targets=targets, blockers=blockers, events=board.events(card_id),
            FORM_FIELDS=FORM_FIELDS, want=want, error=error, delist=board.delist_tasks(card_id),
            message=_first_message(card, settings.get(board.db, "home_city") or ""), chats=card_chats(board, card_id),
            defaults=approval_defaults(card) if card["stage"] in ("candidate", "approved") else {},
            auto_default=settings.get(board.db, "auto_negotiate_default") == "on",
            max_auto=int(settings.get(board.db, "max_auto_messages") or 6),
            delivery_address=settings.get(board.db, "delivery_address") or "",
            outbox=card_outbox(board, card_id), messaging=os.environ.get("FLIPBOARD_MESSAGING") == "1",
            same_seller=_same_seller(board, card), tab=board.tab(card["tab_id"]) if card.get("tab_id") else None,
            resale=resale.get_draft(board, card_id),
        ))  # fmt: skip

    @app.get("/card/{card_id}/resale/photo/{index}")
    async def resale_photo(card_id: int, index: int) -> Response:
        draft = resale.get_draft(board, card_id)
        if not draft or index < 0 or index >= len(draft["media"]):
            return Response(status_code=404)
        path = Path(draft["media"][index]["path"]).resolve()
        if not path.is_relative_to(resale.media_root(board) / str(card_id)) or not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, media_type="image/" + ("png" if path.read_bytes().startswith(b"\x89PNG")
                            else "webp" if path.read_bytes()[8:12] == b"WEBP" else "jpeg"))

    @app.post("/card/{card_id}/resale/{action}")
    async def resale_action(request: Request, card_id: int, action: str) -> Response:
        raw_form = await request.form()
        form = dict(raw_form)
        try:
            card = board.get(card_id)
            if action == "prepare":
                resale.create_draft(board, card_id)
                board.db.execute("UPDATE resale_drafts SET status='preparing',error=NULL WHERE card_id=?", (card_id,))
                return JSONResponse({"ok": True, "note": "Saving the original photos; reopen this card shortly"})
            draft = resale.get_draft(board, card_id)
            if not draft:
                raise ValueError("resale draft is not ready yet")
            if action == "upload":
                files = [f for f in raw_form.getlist("photos") if not isinstance(f, str) and f.filename]
                count = resale.add_photos(board, card_id, int(form["revision"]), [await f.read() for f in files])
                return JSONResponse({"ok": True, "note": f"Added {count} photo{'s' if count != 1 else ''}; Vinted now uses your photos"},
                                    headers={"HX-Trigger": "board-changed"})
            if action == "paraphrase":
                payload = dict(draft["payload"])
                payload["platforms"]["vinted"]["description"] = ""
                payload["vinted_text"] = {"status": "pending"}
                resale.save(board, card_id, int(form["revision"]), payload)
                return JSONResponse({"ok": True, "note": "Paraphrasing again on the next worker tick"},
                                    headers={"HX-Trigger": "board-changed"})
            if action == "save":
                payload = dict(draft["payload"])
                payload.update(title=str(form.get("title", "")), description=str(form.get("description", payload.get("description", ""))),
                               price=float(str(form.get("price", "")).replace(",", ".")))
                live_platforms = {p['platform'] for p in draft['publications'] if p['status'] == 'live'}

                def order(p: str) -> list[int]:
                    if f"{p}:photos" not in form:
                        return draft["photo_order"][p]
                    return [int(i) for i in str(form[f"{p}:photos"]).split(",") if i.strip()]

                if "vinted" not in live_platforms and "vinted:description" in form:
                    text = str(form["vinted:description"]).strip()
                    if text != draft["texts"]["vinted"].strip():
                        payload["vinted_text"] = {"status": "manual" if text else "pending"}  # emptied: paraphrase again
                    payload["platforms"]["vinted"]["description"] = text
                payload["platforms"] = {p: payload['platforms'][p] if p in live_platforms else {**payload["platforms"][p],
                    "photo_indices": order(p),
                    "category": [v.strip() for v in str(form.get(f"{p}:category", "")).split(">") if v.strip()],
                    "condition": str(form.get(f"{p}:condition", "")).strip(),
                    "parcel_size": str(form.get(f"{p}:parcel_size", "")).strip(),
                    "attributes": {**payload["platforms"][p].get("attributes", {}), **{
                        key.split(":attr:", 1)[1]: str(value) for key, value in form.items()
                        if key.startswith(f"{p}:attr:") and str(value).strip()}}} for p in resale.PLATFORMS}
                resale.save(board, card_id, int(form["revision"]), payload)
            elif action == "check":
                # Read the actual account, category-specific fields and choices. Never saves a platform draft.
                if any(pub['status'] not in ('blocked', 'live') for pub in draft["publications"]):
                    raise ValueError("publication is already approved")
                payload = draft["payload"]
                errors = []
                for p in resale.PLATFORMS:
                    if any(pub['platform'] == p and pub['status'] == 'live' for pub in draft['publications']):
                        continue
                    try:
                        info = await resale.mcp_call(p, "inspect_listing_form", {
                            "title": payload["title"], "category": payload["platforms"][p]["category"],
                            "attributes": payload["platforms"][p].get("attributes", {})})
                        payload["platforms"][p].update(account=info.get("account", ""), form=info)
                    except Exception as e:
                        payload["platforms"][p]["form"] = {"error": str(e)[:400]}
                        errors.append(f"{p}: {e}")
                resale.save(board, card_id, int(form["revision"]), payload)
                return JSONResponse({"ok": True, "note": "Forms checked. Review the results on the card."})
            elif action == "approve":
                selected = [p for p in resale.PLATFORMS if form.get(p) == "on"]
                resale.approve(board, card_id, int(form["revision"]), selected,
                               form.get("below_floor") == "on", "human", request.state.user)
            elif action == "retry":
                p = str(form.get("platform", ""))
                board.db.execute("UPDATE resale_publications SET status='pending',error=NULL WHERE card_id=?"
                                 " AND platform=? AND status='blocked'", (card_id, p))
            elif action == "not_published":
                if form.get("checked") != "on":
                    raise ValueError("confirm that you checked your listings on the marketplace")
                resale.mark_not_published(board, card_id, str(form.get("platform", "")), request.state.user)
            elif action == "resolve":
                from skelbiu_mcp.publishing import valid_live_url
                p, url = str(form.get("platform", "")), str(form.get("url", "")).strip()
                if not valid_live_url(p, url):
                    raise ValueError("enter the real listing URL from this marketplace")
                row = board.db.execute("SELECT * FROM resale_publications WHERE card_id=? AND platform=?"
                                       " AND status IN ('uncertain','live')", (card_id, p)).fetchone()
                if not row or card["stage"] not in resale.FOR_SALE:
                    raise ValueError("no unresolved publication for this item")
                with board.tx():
                    board.db.execute("UPDATE resale_publications SET status='live',url=?,error=NULL WHERE id=?", (url, row["id"]))
                    resale.Resale(board).record_live(card_id, p, url, json.loads(row["payload"]))
                    board.event(card_id, "human", "resale_resolved", {"platform": p, "url": url, "by": request.state.user})
            else:
                raise ValueError("unknown resale action")
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except (ValueError, KeyError, OSError) as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/profile")
    async def load_profile(request: Request, card_id: int) -> Response:
        """Fetch the listing now for the seller profile (cards discarded early were never opened)."""
        from skelbiu_mcp.client import NotFoundError, SkelbiuClient
        from skelbiu_mcp.parser import parse_detail

        from .. import vinted

        card = board.get(card_id)
        client = None
        try:
            if card.get("platform") == "vinted":
                detail = await vinted.get_item(card["source_url"])
            else:
                client = SkelbiuClient()
                detail = parse_detail((await client.get(card["source_url"])).html, card["source_url"])
        except NotFoundError:
            return JSONResponse({"ok": False, "reasons": ["the listing is gone"]}, status_code=404)
        except Exception as e:
            return JSONResponse({"ok": False, "reasons": [f"could not load the listing: {e}"]}, status_code=502)
        finally:
            if client is not None:
                await client.close()
        fields: dict[str, Any] = {"seller": seller_profile(detail), "location": detail.get("location") or card.get("location")}
        if detail.get("description") and not card.get("description"):
            fields["description"] = detail["description"][:5000]
        board.update(card_id, fields, "code", reason=f"seller profile loaded by {request.state.user}")
        return JSONResponse({"ok": True})

    def _parse_fields(form: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        inspection: dict[str, Any] = {}
        channels: list[dict[str, Any]] = []
        for k, v in form.items():
            if k in ("to", "csrf"):
                continue
            if k.startswith("check:"):
                inspection[k[6:]] = v in ("on", "true", "1")
            elif k == "photos_taken":
                inspection["photos_taken"] = int(v or 0)
            elif k.startswith("channel:"):
                if v.strip():
                    channels.append({"name": k[8:], "url": v.strip(), "status": "live"})
            elif k in NUMBER_FIELDS:
                if str(v).strip() != "":
                    fields[k] = _money(k, v)
            elif k in BOOL_FIELDS:
                fields[k] = v in ("on", "true", "1")
            elif k.startswith("draft:"):
                fields.setdefault("draft", {})[k[6:]] = v
            else:
                fields[k] = v
        for k in form.get("_checks", "").split(","):
            if k and k not in inspection:
                inspection[k] = False
        for k in BOOL_FIELDS & set(form.get("_bools", "").split(",")):
            fields.setdefault(k, False)
        fields.pop("_checks", None)
        fields.pop("_bools", None)
        if inspection:
            fields["inspection"] = inspection
        if channels:
            fields["channels"] = channels
        return fields

    @app.post("/card/{card_id}/move")
    async def move(request: Request, card_id: int) -> Response:
        form = dict(await request.form())
        to = form.get("to", "")
        try:
            card = board.get(card_id)
            fields = _parse_fields(form)
            if "draft" in fields:
                fields["draft"] = {**(card.get("draft") or {}), **fields["draft"]}
            if to == "approved":
                fields = {**approval_defaults(card), **fields}
            if to == "approved" or (card["stage"] == "approved" and {"offer_cap", "total_cap"} & fields.keys()):
                approval.check_caps(card, fields)
            board.move(card_id, str(to), "human", fields, data={"by": request.state.user})
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except ValueError as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/discard")
    async def discard(request: Request, card_id: int) -> Response:
        """One-click discard from the board (found or candidate); undo with re-evaluate."""
        form = dict(await request.form())
        reason = str(form.get("reason") or "").strip()[:300] or f"discarded by {request.state.user}"
        try:
            board.move(card_id, "discarded", "human", {"discard_reason": reason}, data={"by": request.state.user})
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except NotFound as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=404)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/update")
    async def update(request: Request, card_id: int) -> Response:
        form = dict(await request.form())
        try:
            card = board.get(card_id)
            fields = _parse_fields(form)
            if "draft" in fields:
                fields["draft"] = {**(card.get("draft") or {}), **fields["draft"]}
            if card["stage"] == "approved" and {"offer_cap", "total_cap"} & fields.keys():
                approval.check_caps(card, fields)
            board.update(card_id, fields, "human", reason=f"edited by {request.state.user}")
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except ValueError as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/approve")
    async def approve(request: Request, card_id: int) -> Response:
        """Approve with caps and the first message; "send" also hands the message to the worker (your approval of
        this exact text). Auto-negotiation on: later replies within the caps are written and sent by the worker."""
        form = dict(await request.form())
        try:
            card = board.get(card_id)
            fields = {**approval_defaults(card), **_parse_fields({k: v for k, v in form.items() if k not in ("send", "noop")})}
            fields["auto_negotiate"] = form.get("auto_negotiate") in ("on", "true", "1")
            note = approval.approve(board, card_id, fields, bool(form.get("send")), request.state.user)
            if note:
                return JSONResponse({"ok": True, "note": note}, headers={"HX-Trigger": "board-changed"})
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except ValueError as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/auto")
    async def toggle_auto(request: Request, card_id: int) -> Response:
        form = dict(await request.form())
        on = form.get("on") in ("on", "true", "1")
        fields: dict[str, Any] = {"auto_negotiate": on}
        if on and board.get(card_id).get("review_reason", "") and \
                str(board.get(card_id).get("review_reason")).startswith("auto-negotiation paused"):
            fields.update(needs_review=False, review_reason=None)
        board.update(card_id, fields, "human", reason=f"auto-negotiation {'on' if on else 'off'} by {request.state.user}")
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/note")
    async def note(request: Request, card_id: int, text: str = Form(...)) -> Response:
        board.add_note(card_id, text, "human")
        return JSONResponse({"ok": True})

    @app.post("/card/{card_id}/send")
    async def send(request: Request, card_id: int) -> Response:
        """Approve this exact text for delivery by the worker (once, verified in the chat)."""
        form = dict(await request.form())
        chat_id = int(form["chat_id"]) if str(form.get("chat_id") or "").isdigit() else None
        try:
            approval.queue_message(board, card_id, str(form.get("text") or ""), chat_id, "human")
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except NotFound as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=404)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/outbox/{outbox_id}/mark-sent")
    async def outbox_mark_sent(request: Request, outbox_id: int) -> Response:
        try:
            mark_sent(board, outbox_id, "human")
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/card/{card_id}/reevaluate")
    async def reevaluate(request: Request, card_id: int) -> Response:
        card = board.get(card_id)
        if card["stage"] == "discarded":
            board.move(card_id, "found", "human")
        elif card["stage"] == "found":
            board.update(card_id, {"needs_review": False, "review_reason": None}, "human")
            board.db.execute("UPDATE cards SET eval_status='pending' WHERE id=?", (card_id,))
            board.event(card_id, "human", "reevaluate")
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/attention/{key}/dismiss")
    async def dismiss_attention(request: Request, key: str) -> Response:
        dismiss_banner(board, key)
        return JSONResponse({"ok": True})

    @app.post("/delist/{task_id}/confirm")
    async def confirm_delist(request: Request, task_id: int) -> Response:
        try:
            board.confirm_delist(task_id, "human")
        except (Forbidden, NotFound) as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=409)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/proposal/{proposal_id}/{decision}")
    async def decide(request: Request, proposal_id: int, decision: str) -> Response:
        if decision not in ("accept", "reject"):
            return JSONResponse({"ok": False, "reasons": ["unknown decision"]}, status_code=404)
        try:
            if decision == "accept":
                row = board.db.execute("SELECT * FROM proposals WHERE id=? AND status='pending'", (proposal_id,)).fetchone()
                if row is None:
                    raise NotFound(f"no pending proposal {proposal_id}")
                params = json.loads(row["params"] or "{}")
                if row["card_id"] is None or not isinstance(params, dict):
                    raise Forbidden(["proposal has no card or valid parameters"])
                if row["action"] == "set_price":
                    price = params.get("list_price")
                    if (isinstance(price, bool) or not isinstance(price, (int, float))
                            or not math.isfinite(price) or price <= 0):
                        raise Forbidden(["price proposal needs a positive finite list_price; reject it and set the price yourself"])
                elif row["action"] == "move":
                    if not isinstance(params.get("to"), str) or not isinstance(params.get("updates", {}), dict):
                        raise Forbidden(["move proposal needs a target stage and valid updates"])
                else:
                    raise Forbidden([f"unknown proposal action: {row['action']}; reject it or act on the advice yourself"])
            board.decide_proposal(proposal_id, decision == "accept", "human")
        except Forbidden as e:
            return JSONResponse({"ok": False, "reasons": e.reasons}, status_code=409)
        except NotFound as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=404)
        return JSONResponse({"ok": True}, headers={"HX-Trigger": "board-changed"})

    @app.post("/search")
    async def search(request: Request) -> Response:
        form = dict(await request.form())
        try:
            params = search_params(form)
            every = int(form.get("every_minutes") or 30) if form.get("save_as_watch") else None
            if form.get("platform", "skelbiu") not in ("skelbiu", "vinted", "both"):
                raise ValueError("choose Skelbiu, Vinted or both")
            if every is not None and not 15 <= every <= 10080:
                raise ValueError("every_minutes must be between 15 and 10080")
        except ValueError as e:
            return JSONResponse({"ok": False, "reasons": [str(e)]}, status_code=400)
        try:
            tab = board.tab(int(form.get("tab_id") or 0))
        except (NotFound, ValueError):
            return JSONResponse({"ok": False, "reasons": ["pick a tab first"]}, status_code=400)
        platforms = ["skelbiu", "vinted"] if form.get("platform") == "both" else [str(form.get("platform") or "skelbiu")]
        job_id = 0
        for pf in platforms:
            job_id = queue_search(board, tab["section"], {**params, "platform": pf}, every, tab_id=tab["id"])
        return JSONResponse({"ok": True, "job_id": job_id}, headers={"HX-Trigger": "board-changed"})

    @app.get("/api/board")
    async def api_board(section: str | None = None, stage: str | None = None) -> Any:
        return board.list(section=section, stage=stage)

    @app.get("/api/card/{card_id}")
    async def api_card(card_id: int) -> Any:
        return {**board.get(card_id), "events": board.events(card_id)}

    @app.get("/api/health")
    async def api_health() -> Any:
        return board.health_summary()

    return app


POSITIVE = {"offer_cap", "total_cap", "agreed_price", "agreed_total", "real_cost", "sold_price", "list_price"}


def _money(key: str, v: Any) -> float:
    n = float(str(v).replace(",", "."))
    if not math.isfinite(n) or n < 0 or (n == 0 and key in POSITIVE):
        raise ValueError(f"{key} must be a {'positive' if key in POSITIVE else 'non-negative'} number")
    return n


def search_params(form: dict[str, Any]) -> dict[str, Any]:
    def num(k: str) -> float | None:
        v = str(form.get(k) or "").strip()
        return _money(k, v) if v else None

    params = {
        "keywords": str(form.get("keywords") or "").strip() or None,
        "category": str(form.get("category") or "").strip() or None,
        "price_min": num("price_min"),
        "price_max": num("price_max"),
        "only_new": bool(form.get("only_new")) and form.get("only_new") not in ("false", "0"),
        "pages": int(form.get("pages") or 3),
    }
    if not params["keywords"] and not params["category"]:
        raise ValueError("enter keywords or a category")
    if params["price_min"] is not None and params["price_max"] is not None and params["price_min"] > params["price_max"]:
        raise ValueError("price_min is above price_max")
    if not 1 <= params["pages"] <= 10:
        raise ValueError("pages must be between 1 and 10")
    return params


def _recent_jobs(board: Board, tab_id: int) -> list[dict[str, Any]]:
    rows = board.db.execute("SELECT * FROM search_jobs WHERE tab_id=? ORDER BY id DESC LIMIT 8", (tab_id,)).fetchall()
    return [{**dict(r), "params": json.loads(r["params"])} for r in rows]


def _badges(board: Board, cards: list[dict[str, Any]]) -> dict[int, list[tuple[str, str, str]]]:
    """Small status labels per card: (css class, text, tooltip)."""
    ids = [c["id"] for c in cards]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    out: dict[int, list[tuple[str, str, str]]] = {i: [] for i in ids}
    msg = {}
    for r in board.db.execute(
        f"SELECT card_id, status, last_error FROM outbox WHERE card_id IN ({marks}) AND kind IN"
        f" ('seller_first_message','chat_reply') ORDER BY id", ids):  # fmt: skip
        msg[r["card_id"]] = (r["status"], r["last_error"])
    last_mine = {r["card_id"]: r["mine"] for r in board.db.execute(
        f"SELECT ch.card_id, m.mine FROM chats ch JOIN chat_messages m ON m.chat_id = ch.chat_id"
        f" WHERE ch.card_id IN ({marks}) ORDER BY m.time_ms", ids)}  # fmt: skip
    pending = [r[0] for r in board.db.execute(
        "SELECT id FROM cards WHERE stage='found' AND eval_status='pending' ORDER BY id")]
    for c in cards:
        b = out[c["id"]]
        if c["stage"] == "found" and c.get("eval_status") == "pending":
            pos = pending.index(c["id"]) + 1 if c["id"] in pending else 0
            b.append(("wait", f"⏳ queued #{pos}", "waiting for the worker to evaluate it"))
        if c["id"] in msg:
            st, err = msg[c["id"]]
            label = {"pending": ("wait", "✉ queued", "the worker sends it on its next tick"),
                     "sending": ("busy", "✉ sending…", "being sent now"),
                     "sent": ("ok", "✉ sent ✓", "delivered and seen in the chat"),
                     "uncertain": ("bad", "✉ unverified", "sent but not yet seen in the chat: check it"),
                     "failed": ("bad", "✉ failed", err or "not sent")}.get(st)  # fmt: skip
            if label and not (st == "sent" and c["stage"] not in ("contacted", "negotiating")):
                b.append(label)
        if c.get("auto_negotiate") and c["stage"] in ("approved", "contacted", "negotiating"):
            b.append(("ai", "🤖 AI", f"AI negotiates within the cap ({c.get('auto_messages') or 0} replies sent)"))
        if c["stage"] in ("contacted", "negotiating") and last_mine.get(c["id"]) == 1:
            b.append(("wait", "⌛ seller", "waiting for the seller to reply"))
        if c.get("needs_review"):
            b.append(("bad", "⚠ review", c.get("review_reason") or "needs your attention"))
    return out


def _same_seller(board: Board, card: dict[str, Any]) -> list[dict[str, Any]]:
    """Other cards from a seller with the same name (Skelbiu shows no seller id on the listing page)."""
    name = (card.get("seller") or {}).get("name")
    if not name:
        return []
    rows = board.db.execute(
        "SELECT id, title, ask_price, stage FROM cards WHERE id != ? AND json_extract(seller, '$.name') = ?"
        " ORDER BY id DESC LIMIT 10",
        (card["id"], name),
    ).fetchall()
    return [dict(r) for r in rows]


def _first_message(card: dict[str, Any], home_city: str = "Vilnius") -> str | None:
    """The first message shown on candidate/approved cards: the one you saved, else the template."""
    if card["stage"] not in ("candidate", "approved"):
        return None
    return card.get("first_message") or negotiate.first_message(card, home_city)
