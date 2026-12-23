"""Deterministic extraction of identity fields (model, storage, RAM, battery) from listing text.

Models answer categorical questions; numbers and model names come from here first. The decider is asked the model
question too, and a disagreement sends the card to review instead of guessing.
"""

from __future__ import annotations

import re
from typing import Any

from skelbiu_mcp.bargain import norm

from .sections import Section

STORAGE_SIZES = {16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192}
_RAM_RX = re.compile(r"\b(\d{1,2})gb\s*(ram|operatyv\w*|unified)|\bram\s*:?\s*(\d{1,2})gb")
_SIZE_RX = re.compile(r"\b(\d+)(gb|tb)\b")
_SLASH_RX = re.compile(r"\b(\d+)\s*[/-]\s*(\d+)(gb|tb)\b")  # "128/256gb", "128-256gb" list two variants
_BATTERY_RX = re.compile(
    r"(?:baterij\w*|akumuliator\w*|battery|bat\.?|batt)\D{0,25}?(\d{2,3})\s*%|(\d{2,3})\s*%\s*(?:baterij\w*|bat\w*)"
)


def model_text(text: str | None) -> str:
    t = norm(text)
    t = re.sub(r"\b(iphone|ipad|airpods)(\d)", r"\1 \2", t)  # iphone13 -> iphone 13
    t = re.sub(r"\b(\d+)(pro|max|mini|plus)\b", r"\1 \2", t)  # 13pro -> 13 pro
    # Laptop generations: "gen2", "gen. 2", "2nd gen", "t14 g2" -> "gen 2"
    t = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\s*(?:gen\w*|kartos)\b", r"gen \1", t)
    t = re.sub(r"\bgen(?:eration)?\.?\s*(\d{1,2})\b", r"gen \1", t)
    t = re.sub(r"\b([a-z]\d{1,2}[a-z]?)\s*g(\d{1,2})\b", r"\1 gen \2", t)
    t = re.sub(r"\bthink\s*pad\b|\bthinpad\b", "thinkpad", t)
    return t


def _toks(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text))


def match_models(section: Section, text: str | None) -> list[str]:
    """Models whose alias tokens all occur in the text, minus models that are less specific than another match."""
    toks = _toks(model_text(text))
    best: dict[str, frozenset[str]] = {}
    for m in section.models:
        for alias in m.aliases:
            a = frozenset(_toks(model_text(alias)))
            if a and a <= toks and len(a) > len(best.get(m.name, frozenset())):
                best[m.name] = a
    return [name for name, a in best.items() if not any(a < other for other in best.values())]


def storage_gb(text: str | None, ram_max: int | None = None) -> tuple[int | None, bool]:
    """Return (storage, ambiguous). RAM-labelled sizes are ignored; several sizes mean a multi-variant ad.
    With `ram_max` (laptops), unlabelled sizes up to it are RAM, not storage."""
    t = norm(text)
    ram = {int(a or b) for a, _, b in _RAM_RX.findall(t)}
    smallest = 128 if ram_max else 32
    sizes = set()
    for num, unit in _SIZE_RX.findall(t):
        gb = int(num) * (1024 if unit == "tb" else 1)
        if gb in STORAGE_SIZES and gb >= smallest and not (gb in ram and unit == "gb"):
            sizes.add(gb)
    for a, b, unit in _SLASH_RX.findall(t):
        if int(a) >= smallest and int(b) >= smallest:  # "8/256gb" is RAM/storage, "128/256gb" is two storage variants
            sizes |= {int(a) * (1024 if unit == "tb" else 1), int(b) * (1024 if unit == "tb" else 1)}
    if len(sizes) > 1:
        return None, True
    return (sizes.pop() if sizes else None), False


RAM_SIZES = {4, 8, 12, 16, 20, 24, 32, 40, 48, 64}


def ram_gb(text: str | None, ram_max: int | None = None) -> int | None:
    """RAM from a labelled size ("16gb ram"). With `ram_max` (laptops, where titles read "i5 16gb 512gb"), the
    smallest unlabelled size up to `ram_max` counts too."""
    t = norm(text)
    m = _RAM_RX.search(t)
    if m:
        return int(m.group(1) or m.group(3))
    if ram_max:
        sizes = [int(n) for n, unit in _SIZE_RX.findall(t) if unit == "gb" and int(n) in RAM_SIZES and int(n) <= ram_max]
        return min(sizes) if sizes else None
    return None


def battery_pct(text: str | None) -> int | None:
    m = _BATTERY_RX.search(norm(text))
    if not m:
        return None
    val = int(m.group(1) or m.group(2))
    return val if 50 <= val <= 100 else None


def extract_identity(section: Section, title: str | None, body: str | None = None) -> dict[str, Any]:
    """Identity from the title (where the model is stated) plus details from the body."""
    models = match_models(section, title)
    full = f"{title or ''}\n{body or ''}"
    storage, multi = storage_gb(title, section.ram_max_gb)
    if storage is None and not multi:
        storage, multi = storage_gb(full, section.ram_max_gb)
    facts: dict[str, Any] = {
        "model": models[0] if len(models) == 1 else None,
        "model_candidates": models,
        "storage_gb": storage,
        "multi_variant": multi,
    }
    if "ram_gb" in section.identity_fields:
        facts["ram_gb"] = ram_gb(title, section.ram_max_gb) or ram_gb(full, section.ram_max_gb)
    if body is not None:
        facts["battery_pct"] = battery_pct(full)
    return facts


def comparable_key(section: Section, facts: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(facts.get(k) for k in section.comparable_keys)
