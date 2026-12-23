"""Valuation from matched comparables. Pure functions; every number on a card can be recomputed from its inputs.

    target  = P35 of matched comparables × condition factor, capped at ceiling_factor × new retail
    quick   = P15 of matched comparables × condition factor − selling fees      (what it sells for fast)
    costs   = transport + packaging + selling fees on the target price
    profit  = target − ask − costs
    floor   = max(ask + costs + min profit, quick)
"""

from __future__ import annotations

import re
import statistics
from typing import Any

from skelbiu_mcp.bargain import ACCESSORY_RX, _quantile, classify, is_comparable_candidate

from .extract import _toks, extract_identity, model_text
from .sections import Section

# Regex flags that make a listing useless as a price reference for a working item.
_BAD_COMP_FLAGS = {"for_parts_or_broken", "locked", "replica", "price_is_from", "multi_variant"}


def clean_prices(prices: list[float]) -> list[float]:
    """Drop placeholder prices far below the bulk, then apply an IQR fence (same rules as bargain.robust_stats)."""
    vals = sorted(p for p in prices if p is not None and p > 1)
    if not vals:
        return []
    med = statistics.median(vals)
    vals = [v for v in vals if v >= med * 0.2]
    if len(vals) < 4:
        return vals
    q1, q3 = _quantile(vals, 0.25), _quantile(vals, 0.75)
    iqr = q3 - q1
    return [v for v in vals if q1 - 1.5 * iqr <= v <= q3 + 1.5 * iqr] or vals


def match_comparables(
    section: Section, facts: dict[str, Any], listings: list[dict[str, Any]], exclude_id: int | None = None
) -> list[dict[str, Any]]:
    """Listings with the same comparable key (e.g. model + storage), excluding broken/locked/ambiguous ones.

    `comparable_max_keys` (e.g. laptop RAM) keep comparables with an equal or lower value, so the estimate errs low.

    If a key such as storage is unknown for the target, assume the cheapest variant: only comparables with the
    lowest value of that key are kept.
    """
    out = []
    for item in listings:
        if item.get("id") == exclude_id or not is_comparable_candidate(item) or is_accessory(section, item.get("title")):
            continue
        ident = extract_identity(section, item.get("title"), item.get("snippet"))
        if ident["model"] is None or ident["multi_variant"]:
            continue
        if any(facts.get(k) is not None and ident.get(k) != facts.get(k) for k in section.comparable_keys):
            continue
        if any((facts.get(k) or 0) < (ident.get(k) or 0) for k in section.comparable_max_keys):
            continue  # a better-specced comparable would overvalue the target
        if any(f in _BAD_COMP_FLAGS for f in classify(f"{item.get('title')} {item.get('snippet') or ''}")["red_flags"]):
            continue
        out.append({"id": item["id"], "price": item["price"], "title": item.get("title"),
                    **{k: ident.get(k) for k in section.comparable_keys}})  # fmt: skip
    for k in section.comparable_keys:
        if facts.get(k) is None:
            known = [c[k] for c in out if isinstance(c.get(k), (int, float))]
            if known:
                out = [c for c in out if c.get(k) == min(known)]
    return out


# Words that describe a phone's own parts in normal sale titles ("baterija 88%", "ekranas sveikas").
_PART_WORDS = re.compile(r"^(baterij\w*|akumuliator\w*|ekran\w*|korpus\w*)$")


def is_accessory(section: Section, title: str | None) -> bool:
    """'Dėklas iPhone 13', 'Apsauginis stiklas iPhone 14': an accessory word comes before the device name.
    'iPhone 13 + 5 dėkliukai' is a phone with extras."""
    words = re.findall(r"[a-z0-9]+", model_text(title))
    heads = {next(iter(_toks(model_text(a).split()[0])), "") for m in section.models for a in m.aliases}
    first_device = next((i for i, w in enumerate(words) if w in heads), None)
    for i, w in enumerate(words):
        if first_device is not None and i >= first_device:
            break
        if ACCESSORY_RX.match(w) and not _PART_WORDS.match(w):
            return True
    return False


def value(
    section: Section,
    facts: dict[str, Any],
    ask: float,
    comp_prices: list[float],
    condition: str | None = None,
    extra_costs: float = 0.0,
) -> dict[str, Any]:
    """`extra_costs`: buying costs on top of the section's defaults, e.g. Vinted's buyer fee and shipping."""
    prices = clean_prices(comp_prices)
    n = len(prices)
    result: dict[str, Any] = {"comps_n": n, "ask_price": ask}
    if n == 0:
        return result
    factor = section.condition_factors.get(condition or "", 1.0) if condition else 1.0
    target = _quantile(prices, section.target_percentile) * factor
    ceiling = None
    model = section.model(facts.get("model") or "")
    if model and model.retail:
        ceiling = model.retail * section.ceiling_factor
        target = min(target, ceiling)
    quick = _quantile(prices, section.quick_sale_percentile) * factor * (1 - section.fee_pct)
    costs = section.costs(target) + extra_costs
    profit = target - ask - costs
    floor = max(ask + costs + section.min_profit(ask + costs), quick)
    spread = (_quantile(prices, 0.75) - _quantile(prices, 0.25)) / statistics.median(prices)
    confidence = min(1.0, n / 15) * max(0.0, 1 - spread)
    result.update(
        target_price=round(target, 2),
        quick_sale_price=round(quick, 2),
        ceiling_price=round(ceiling, 2) if ceiling else None,
        costs_est=round(costs, 2),
        profit_est=round(profit, 2),
        floor_price=round(floor, 2),
        valuation_confidence=round(confidence, 2),
        median=round(statistics.median(prices), 2),
    )
    return result


def profit_threshold(section: Section, ask: float, costs: float) -> float:
    return section.min_profit(ask + costs)
