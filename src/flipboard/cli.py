"""`flipboard` command line: web, worker, discord-bot, search, evaluate, eval, market, token, agent-bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any


def _web(args: argparse.Namespace) -> None:
    import uvicorn

    from .agent import create_agent_app, token_path
    from .web.app import create_app

    async def serve() -> None:
        human = uvicorn.Config(
            create_app(), uds=args.uds, host=args.host, port=args.port, proxy_headers=False, log_level="info"
        )
        servers = [uvicorn.Server(human)]
        if args.agent_port:
            agent = uvicorn.Config(create_agent_app(), host="127.0.0.1", port=args.agent_port, log_level="info")
            servers.append(uvicorn.Server(agent))
            print(f"agent MCP on http://127.0.0.1:{args.agent_port}/mcp, token in {token_path()}", file=sys.stderr)
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(serve())


def _worker(args: argparse.Namespace) -> None:
    from .worker import Worker

    w = Worker.from_env()
    asyncio.run(w.tick() if args.once else w.run_forever())


def _discord_bot(args: argparse.Namespace) -> None:
    import os

    from .board import Board
    from .discord_bot import DiscordBot

    if not os.environ.get("DISCORD_BOT_TOKEN"):
        print("DISCORD_BOT_TOKEN is not set; Discord buttons are off", file=sys.stderr)
        return  # exit 0: systemd does not restart it
    asyncio.run(DiscordBot(Board()).run_forever())


def _search(args: argparse.Namespace) -> None:
    from .acquire import queue_search
    from .board import Board

    params = {"keywords": args.keywords, "category": args.category, "price_min": args.min, "price_max": args.max,
              "only_new": args.only_new, "pages": args.pages}  # fmt: skip
    job = queue_search(Board(), args.section, params, args.every)
    print(f"queued search job {job}; the worker runs it on its next tick")


def _evaluate(args: argparse.Namespace) -> None:
    from .worker import Worker

    w = Worker.from_env()
    print(asyncio.run(w.acq.evaluate(args.card_id)))


def _eval(args: argparse.Namespace) -> None:
    """Run the decider on hand-labelled examples and report accuracy and calibration per question."""
    from .codex import CodexRunner
    from .decide import CodexDecider
    from .sections import get_section

    decider = CodexDecider(CodexRunner())
    rows: list[dict[str, Any]] = []
    for path in sorted(Path(args.dir).glob("*.jsonl")):
        rows += [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if not rows:
        sys.exit(f"no labelled examples in {args.dir}/*.jsonl")
    results: list[tuple[str, bool, float]] = []
    t0 = time.time()

    async def run() -> None:
        for i, row in enumerate(rows):
            section = get_section(row.get("section", "tech"))
            labels: dict[str, str] = row["labels"]
            questions = {q: list(section.questions.get(q, ())) for q in labels if q in section.questions}
            if "model" in labels:
                questions["model"] = [m.name for m in section.models] + ["other"]
            out = await decider.choose_many(row["state"], questions)
            for q, d in out.items():
                results.append((q, d.choice == labels[q], d.confidence))
            print(f"{i + 1}/{len(rows)}", file=sys.stderr, end="\r")

    asyncio.run(run())
    print(f"\n{len(rows)} examples, {len(results)} answers, {time.time() - t0:.0f}s, provider {decider.version}")
    for q in sorted({r[0] for r in results}):
        rs = [r for r in results if r[0] == q]
        print(f"{q:18} accuracy {sum(r[1] for r in rs) / len(rs):.0%}  (n={len(rs)})")
    print("\ncalibration: stated probability vs. observed accuracy")
    for lo, hi in ((0, 0.6), (0.6, 0.8), (0.8, 0.9), (0.9, 0.97), (0.97, 1.01)):
        rs = [r for r in results if lo <= r[2] < hi]
        if rs:
            print(f"  P {lo:.2f}-{min(hi, 1):.2f}: {sum(r[1] for r in rs) / len(rs):.0%} right (n={len(rs)})")


def _market(args: argparse.Namespace) -> None:
    from .board import Board
    from .market import load_catalog
    from .market.metrics import report
    from .market.scan import Market

    catalog = load_catalog()
    if args.action == "catalog":
        for p in catalog.values():
            band = f"{p.price_min or 0:g}–{p.price_max or '∞'} €"
            print(f"{p.key:22} {p.group:18} {band:12} {p.name}")
        return
    board = Board()
    if args.action == "report":
        rows = report(board.db, catalog, window_days=args.window)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        cols = ["confidence", "supply", "new_per_week", "demand_per_week", "days_of_supply", "median_days",
                "p_sold_7d", "ask_median", "sold_median", "buy_p20", "margin", "opportunity_per_week"]
        print(f"{'product':22} " + " ".join(f"{c[:11]:>11}" for c in cols))
        for r in rows:
            print(f"{r['key']:22} " + " ".join(f"{str(r.get(c) if r.get(c) is not None else '–')[:11]:>11}"
                                               for c in cols))
        return
    market = Market(board.db)

    async def run() -> None:
        try:
            if args.action == "check":
                print(f"checked {await market.check_listings(limit=args.limit)} listings")
                return
            todo = [catalog[k] for k in args.products] or (list(catalog.values()) if args.all else [])
            if not todo and (prod := market.due()):
                todo = [prod]
            for prod in todo:
                if args.dry_run:
                    for platform in market.platforms(prod):
                        res = await market._search(prod, platform, set())
                        for item in res["listings"]:
                            mark = "+" if prod.matches(item) else " "
                            print(f"{mark} {item.get('price')!s:>7} {item.get('title')}")
                        n = sum(1 for i in res["listings"] if prod.matches(i))
                        print(f"{prod.key}/{platform}: {n}/{len(res['listings'])} match, total={res.get('total')},"
                              f" pages={res.get('pages')}, complete={res.get('complete')}")
                else:
                    print(prod.key, await market.scan(prod))
        finally:
            await market.client.close()

    asyncio.run(run())


def _token(args: argparse.Namespace) -> None:
    from .agent import load_or_create_token, token_path

    load_or_create_token()
    print(token_path())


def _bridge(args: argparse.Namespace) -> None:
    from .bridge import main as bridge

    bridge(args.url)


def _backup(args: argparse.Namespace) -> None:
    import os

    from .backup import backup
    from .db import default_db_path

    db = default_db_path()
    archive = backup(db, Path(args.directory or os.environ.get("BACKUP_DIR", str(db.parent / "backups"))),
                     media=Path(os.environ["FLIPBOARD_MEDIA_DIR"]) if os.environ.get("FLIPBOARD_MEDIA_DIR") else None,
                     daily=int(os.environ.get("BACKUP_DAILY_COUNT", "14")),
                     weekly=int(os.environ.get("BACKUP_WEEKLY_COUNT", "8")))
    print(archive)


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="flipboard")
    sub = p.add_subparsers(required=True)

    w = sub.add_parser("web", help="run the board (human) and the agent MCP server")
    w.add_argument("--uds", help="listen on this unix socket instead of host:port")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8000)
    w.add_argument("--agent-port", type=int, default=8001, help="0 disables the agent MCP server")
    w.set_defaults(fn=_web)

    k = sub.add_parser("worker", help="run the worker loop")
    k.add_argument("--once", action="store_true", help="run a single tick and exit")
    k.set_defaults(fn=_worker)

    d = sub.add_parser("discord-bot", help="answer Approve/Dismiss clicks on Discord deal alerts")
    d.set_defaults(fn=_discord_bot)

    s = sub.add_parser("search", help="queue a search job")
    s.add_argument("keywords")
    s.add_argument("--section", default="tech")
    s.add_argument("--category")
    s.add_argument("--min", type=float)
    s.add_argument("--max", type=float)
    s.add_argument("--only-new", action="store_true")
    s.add_argument("--pages", type=int, default=3)
    s.add_argument("--every", type=int, help="repeat every N minutes")
    s.set_defaults(fn=_search)

    e = sub.add_parser("evaluate", help="evaluate one found card now")
    e.add_argument("card_id", type=int)
    e.set_defaults(fn=_evaluate)

    v = sub.add_parser("eval", help="check decider accuracy and calibration on labelled examples")
    v.add_argument("--dir", default="tests/labelled")
    v.set_defaults(fn=_eval)

    m = sub.add_parser("market", help="market research: scan products, check exits, print the report")
    m.add_argument("action", choices=["scan", "check", "report", "catalog"])
    m.add_argument("products", nargs="*", help="scan: product keys (default: the most overdue one)")
    m.add_argument("--all", action="store_true", help="scan: every catalog product (many requests)")
    m.add_argument("--dry-run", action="store_true", help="scan: print matched titles without storing")
    m.add_argument("--limit", type=int, default=20, help="check: listing pages to open")
    m.add_argument("--window", type=int, default=30, help="report: days")
    m.add_argument("--json", action="store_true")
    m.set_defaults(fn=_market)

    t = sub.add_parser("token", help="create the agent token if needed and print its path")
    t.set_defaults(fn=_token)

    b = sub.add_parser("agent-bridge", help="stdio MCP bridge to the agent server (for nanobot)")
    b.add_argument("--url", default="http://127.0.0.1:8001/mcp")
    b.set_defaults(fn=_bridge)

    a = sub.add_parser("backup", help="snapshot databases and media into a rotating gzip archive")
    a.add_argument("--directory", help="archive directory (default BACKUP_DIR or <database directory>/backups)")
    a.set_defaults(fn=_backup)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
