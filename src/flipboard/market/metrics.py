"""Supply, demand, time to sell and margin per product, computed from the market panel.

Definitions (window = last `window_days`, rates per week of actual observation):
- supply: listings up now. When a scan reads the whole result list it is a count; for big markets it is the site's
  total × the share of read results that really are this product (`supply_estimated`).
- `new_per_week`: listings that appeared after the first scan (always counted: scans read newest-first).
- fates come from *followed* listings (all of them in a fully visible market, a sample otherwise), whose pages are
  re-checked until they sell or disappear.
- demand (`demand_per_week`): confirmed sales per week in a fully visible market; for big markets new per week ×
  the chance to sell within 30 days (`demand_estimated`), the steady-state sales flow. Deletions are not sales.
- `days_of_supply`: supply ÷ sales per day: how long today's stock lasts at the current sales rate. Low = demand
  outruns supply.
- `sell_through`: sold ÷ followed listings in the window.
- time to sell: Kaplan–Meier on days from posting to sale. Listings still up, removed or out of our search count as
  "not sold yet" up to when we last saw them, and listings already up at the first scan enter at their age, so slow
  sellers do not vanish from the estimate. `median_days` is when half have sold, `p_sold_7d` / `p_sold_30d` the
  chance to sell within 7 / 30 days.
- prices: `ask_median` of active listings; `sold_median` the last ask of sold listings (the deal itself is often
  5–10 % lower); `buy_p20` the 20th percentile of first asks, what a patient buyer can find.
- `margin`: sold_median × (1 − haggle) − buy_p20 − costs. `opportunity_per_week` = margin × sales per week, the flip
  profit that flows through this market each week; the ranking uses it, but only for products with enough sales.
"""

from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime
from typing import Any

from skelbiu_mcp.bargain import _quantile, robust_stats

from . import Product
from .store import ensure, listings, product_row

WINDOW_DAYS = 30
COSTS = 7.0  # transport and packaging per flip, €
HAGGLE = 0.05  # sold listings' last ask is above the agreed price by about this much
MIN_SOLD = 5  # below this, rates and margins are shown but not ranked
MIN_DAYS = 7
FIELDS = ("observed_days", "supply", "new_per_week", "demand_per_week", "followed", "sold_n", "removed_n",
          "days_of_supply", "sell_through", "median_days", "observed_median_days", "p_sold_7d", "p_sold_30d",
          "ask_median", "sold_median", "buy_p20", "margin", "margin_pct", "opportunity_per_week", "price_cut_share",
          "views_per_day")


def _dt(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def _days(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds() / 86400


def kaplan_meier(obs: list[tuple[float, float, bool]]) -> list[tuple[float, float]]:
    """Survival curve [(t, S(t))] from (entry, exit, sold) in days since posting, with delayed entry."""
    curve: list[tuple[float, float]] = []
    s = 1.0
    for t in sorted({x for _, x, ev in obs if ev}):
        at_risk = sum(1 for e, x, _ in obs if e < t <= x)
        events = sum(1 for _, x, ev in obs if ev and x == t)
        if at_risk:
            s *= 1 - events / at_risk
            curve.append((t, s))
    return curve


def survival_at(curve: list[tuple[float, float]], t: float) -> float:
    s = 1.0
    for x, v in curve:
        if x > t:
            break
        s = v
    return s


def median_time(curve: list[tuple[float, float]]) -> float | None:
    return next((t for t, v in curve if v <= 0.5), None)


def durations(rows: list[dict[str, Any]], at: datetime) -> list[tuple[float, float, bool]]:
    obs = []
    for r in rows:
        posted = _dt(r["listed_at"]) or _dt(r["first_seen"])
        first = _dt(r["first_seen"])
        assert posted and first
        sold = r["status"] == "sold"
        if sold and r["sold_after_hours"] is not None:
            end = r["sold_after_hours"] / 24
        elif r["status"] == "active":  # still up when we last saw it (search or its own page)
            end = _days(posted, _dt(max(r["last_seen"], r["checked_at"] or "")) or at)
        else:
            end = _days(posted, _dt(r["exit_at"]) or _dt(r["last_seen"]) or at)
        end = max(end, 1 / 24)
        entry = max(0.0, _days(posted, first)) if r["baseline"] else 0.0
        if entry >= end:  # posting date was a renewal, or the site counts from elsewhere
            entry = 0.0
        obs.append((entry, end, sold))
    return obs


def product_metrics(product: Product, prow: dict[str, Any], rows: list[dict[str, Any]],
                    at: datetime | None = None, window_days: int = WINDOW_DAYS) -> dict[str, Any]:  # fmt: skip
    at = at or datetime.now()
    first_scan = _dt(prow.get("first_scan_at"))
    complete = bool(prow.get("last_complete"))
    base: dict[str, Any] = {"key": product.key, "name": product.name, "group": product.group,
                            "scans": prow.get("scans") or 0, "last_scan_at": prow.get("last_scan_at"),
                            "last_error": prow.get("last_error"), "complete": complete,
                            "last_total": prow.get("last_total")}  # fmt: skip
    if first_scan is None:
        return base | dict.fromkeys(FIELDS) | {"confidence": "no data", "supply_estimated": False,
                                               "demand_estimated": False}  # fmt: skip
    obs_days = max(min(window_days, _days(first_scan, at)), 1 / 24)
    weeks = obs_days / 7
    since = at.timestamp() - window_days * 86400

    def in_window(s: str | None) -> bool:
        d = _dt(s)
        return bool(d and d.timestamp() >= since)

    recent = [r for r in rows if r["status"] == "active" or in_window(r["exit_at"] or r["last_seen"])]
    active = [r for r in rows if r["status"] == "active"]
    new = [r for r in rows if not r["baseline"] and in_window(r["first_seen"])]
    new_pw = len(new) / weeks
    # Fates are known only for followed listings (all of them in a fully visible market, a sample otherwise).
    tracked = [r for r in recent if r["followed"]]
    sold = [r for r in tracked if r["status"] == "sold"]
    removed = [r for r in tracked if r["status"] == "removed"]
    curve = kaplan_meier(durations(tracked, at))
    p30 = 1 - survival_at(curve, 30) if curve else None

    if complete:
        supply, supply_est = len(active), False
    else:
        read, matched = prow.get("last_read") or 0, prow.get("last_matched") or 0
        supply = round((prow.get("last_total") or 0) * matched / read) if read else len(active)
        supply = max(supply, matched)
        supply_est = True
    if complete:
        demand, demand_est = len(sold) / weeks, False
    else:
        demand, demand_est = (new_pw * p30 if p30 is not None else None), True

    sold_days = sorted(r["sold_after_hours"] / 24 for r in sold if r["sold_after_hours"] is not None)
    ask = robust_stats([r["price"] for r in active if r["price"]])
    sold_stats = robust_stats([r["price"] for r in sold if r["price"]])
    first_asks = sorted(r["first_price"] for r in recent if r["first_price"])
    buy_p20 = round(_quantile(first_asks, 0.2), 2) if first_asks else None
    margin = None
    if sold_stats and buy_p20 is not None:
        margin = round(sold_stats["median"] * (1 - HAGGLE) - buy_p20 - COSTS, 2)
    viewed = [(r["views"], _days(_dt(r["listed_at"]) or at, _dt(r["exit_at"]) or at)) for r in tracked
              if r["views"] is not None]  # fmt: skip
    views_per_day = statistics.median(v / max(d, 1) for v, d in viewed) if viewed else None
    cut = [r for r in recent if r["first_price"] and r["min_price"] and r["min_price"] < r["first_price"]]

    if len(sold) >= 3 * MIN_SOLD and obs_days >= 14:
        confidence = "good"
    elif len(sold) >= MIN_SOLD and obs_days >= MIN_DAYS:
        confidence = "ok"
    else:
        confidence = "low"
    return base | {
        "confidence": confidence,
        "observed_days": round(obs_days, 1),
        "supply": supply,
        "supply_estimated": supply_est,
        "new_per_week": round(new_pw, 1),
        "demand_per_week": round(demand, 1) if demand is not None else None,
        "demand_estimated": demand_est,
        "followed": len(tracked),
        "sold_n": len(sold),
        "removed_n": len(removed),
        "days_of_supply": round(supply / (demand / 7), 1) if demand else None,
        "sell_through": round(len(sold) / len(tracked), 3) if tracked else None,
        "median_days": round(m, 1) if (m := median_time(curve)) is not None else None,
        "observed_median_days": round(statistics.median(sold_days), 1) if sold_days else None,
        "p_sold_7d": round(1 - survival_at(curve, 7), 2) if curve else None,
        "p_sold_30d": round(p30, 2) if p30 is not None else None,
        "ask_median": ask["median"] if ask else None,
        "sold_median": sold_stats["median"] if sold_stats else None,
        "buy_p20": buy_p20,
        "margin": margin,
        "margin_pct": round(margin / buy_p20, 3) if margin is not None and buy_p20 else None,
        "opportunity_per_week": round(margin * demand, 1) if margin is not None and demand else None,
        "price_cut_share": round(len(cut) / len(recent), 2) if recent else None,
        "views_per_day": round(views_per_day, 1) if views_per_day is not None else None,
    }


def report(db: sqlite3.Connection, catalog: dict[str, Product], at: datetime | None = None,
           window_days: int = WINDOW_DAYS) -> list[dict[str, Any]]:  # fmt: skip
    """All products, best opportunities first; products without enough sales follow, then those without data."""
    ensure(db)
    out = [product_metrics(p, product_row(db, k), listings(db, k), at, window_days) for k, p in catalog.items()]
    rank = {"good": 0, "ok": 0, "low": 1, "no data": 2}

    def key(m: dict[str, Any]) -> tuple[int, float]:
        return rank[m["confidence"]], -(m.get("opportunity_per_week") or float("-inf"))

    return sorted(out, key=key)
