"""Bargain evaluation: compare a listing's price against similar listings.

Everything here is deterministic and explainable. The output is meant to be
evidence for an agent's final judgement, not a black-box verdict.
"""

from __future__ import annotations

import re
import statistics
import unicodedata
from collections.abc import Iterable
from typing import Any

# --- text normalisation -------------------------------------------------------


def deaccent(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def norm(text: str | None) -> str:
    t = deaccent((text or "").lower())
    # "256 gb" -> "256gb", "1 tb" -> "1tb", "13 pro" stays two tokens
    t = re.sub(r"(\d+)\s*(gb|tb|mb|mah|hz|w|kw|cm|mm|l|ml|kg|g|zoll|inch|col)\b", r"\1\2", t)
    return t


STOPWORDS = set(
    """
    parduodu parduodamas parduodama parduodami parduodame parduoda pardavimui
    naujas nauja nauji naujos naudotas naudota naudoti naudotos
    labai geros gera geras gerai bukles bukle tvarkingas tvarkinga tvarkingi idealios ideali idealus
    su ir be kaip ar is i be bei arba nuo iki tik dar jau
    puikios puiki puikus kaina eur euru skubiai greitai pigiai
    the a an and with for of in new used
    """.split()
)

# Tokens that distinguish models/variants; weigh them heavily in similarity.
QUALIFIERS = set(
    """
    pro max plus mini ultra air lite se fe neo slim xl xxl s fold flip note edge
    """.split()
)


# Words that mark accessories/spare parts. A candidate containing one that the target
# lacks is a different product (a phone case is not a phone).
ACCESSORY_RX = re.compile(
    r"^(dekl\w*|stikl\w*|apsaug\w*|plevel\w*|kroviklis|kroviklio|pakrovej\w*|laidas|laidai|adapter\w*|"
    r"korpus\w*|ekranas|ekrano|ekranai|baterija|baterijos|akumuliator\w*|dalis|dalys|detal\w*|"
    r"stoval?\w*|laikikl\w*|dirzel\w*|apyrank\w*|krepsys|kuprine|uzvalkal\w*|pultel\w*|"
    r"case|cover|charger|cable|protector|strap|band|holder|mount|skin)$"
)


def accessory_terms(toks: Iterable[str]) -> set[str]:
    return {t for t in toks if ACCESSORY_RX.match(t)}


def tokens(text: str | None) -> list[str]:
    out = []
    for tok in re.findall(r"[a-z0-9]+", norm(text)):
        if tok in STOPWORDS:
            continue
        if len(tok) == 1 and not tok.isdigit() and tok not in QUALIFIERS:
            continue
        out.append(tok)
    return out


def _weight(tok: str) -> float:
    if any(ch.isdigit() for ch in tok):
        return 3.0
    if tok in QUALIFIERS:
        return 3.0
    return 1.0


def similarity(a: Iterable[str], b: Iterable[str]) -> float:
    """Weighted Jaccard over token sets; model numbers and variant words weigh 3x."""
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    inter = sum(_weight(t) for t in sa & sb)
    union = sum(_weight(t) for t in sa | sb)
    return inter / union if union else 0.0


# --- ad classification ---------------------------------------------------------

_WANTED = re.compile(
    r"\b(perku|superku|superkame|supirk\w*|nupirk\w*|ieskau|ieskome|pirksiu|brangiai\s+(perku|moku)|"
    r"moku\s+gera\s+kaina|isipirk\w*)\b"
)
_SERVICE = re.compile(
    r"\b(remont\w*|taisom\w*|taisymas|taisau|keitimas|servis\w*|paslaug\w*|nuoma|nuomoj\w*|isnuom\w*|"
    r"montavim\w*|diagnostik\w*)\b"
)

RED_FLAGS: dict[str, tuple[re.Pattern[str], str]] = {
    "for_parts_or_broken": (
        re.compile(
            r"\b(dalim\w*|dalims|neveik\w*|sugedes|sugedus\w*|nepasilei\w*|defekt\w*|sudauzyt\w*|"
            r"iskil\w*|skilus\w*|broken|for parts|neisijungia|nesikrauna|be ekrano)\b"
        ),
        "Listed for parts / broken / defective — not comparable to working items.",
    ),
    "locked": (
        re.compile(r"\b(icloud|uzrakint\w*|blokuot\w*|locked|activation lock|mdm|uzblokuot\w*)\b"),
        "Possibly account/carrier locked.",
    ),
    "replica": (
        re.compile(r"\b(kopija|kopijos|replik\w*|copy|aaa\+?|analogas|klonas|fake|netikr\w*)\b"),
        "Possibly a replica/copy.",
    ),
    "prepayment": (
        re.compile(r"\b(avans\w*|isankstin\w*|tik siuntimu|tik pervedimu|western union|paysera|crypto|kripto)\b"),
        "Seller wants prepayment / remote-only deal — common scam pattern.",
    ),
    "swap_only": (
        re.compile(r"\b(keiciu|mainau|mainais|keistis|keisciau)\b"),
        "Mentions swaps; listed price may not be a cash price.",
    ),
    "price_is_from": (
        re.compile(r"(^|\s)nuo\s+\d+\s*(€|eur)|kaina\s+nuo\b"),
        "Price appears to be a 'from' price for the cheapest variant.",
    ),
    "multi_variant": (
        re.compile(r"\d+\s*/\s*\d+\s*(gb|tb)|\d+gb\s*[-/]\s*\d+gb|visu spalvu|likuciai|keli vienetai|turime"),
        "Multiple variants/stock in one ad; price likely refers to the cheapest.",
    ),
}

POSITIVE_SIGNALS: dict[str, tuple[re.Pattern[str], str]] = {
    "urgent_sale": (
        re.compile(r"\b(skubiai|skubus|skubiam|greitai|isvykstu|emigruoju|kraustausi|kraustomes)\b"),
        "Seller signals urgency — room to negotiate.",
    ),
    "warranty": (re.compile(r"\b(garantij\w*|warranty)\b"), "Mentions warranty."),
    "sealed_new": (
        re.compile(r"\b(neispakuot\w*|neatpakuot\w*|sealed|uzplombuot\w*|nauj\w* dezut\w*)\b"),
        "Claims new/sealed.",
    ),
    "receipt": (re.compile(r"\b(cekis|cekiu|saskait\w*\s+faktur\w*|pvm sf|sf)\b"), "Has receipt/invoice."),
}


_NEG_BEFORE = re.compile(r"\b(be|nera|neturi|jokiu|nebuvo|neturejo|nei)\s+(jokiu\s+|jokio\s+)?$")
_NEG_AFTER = re.compile(r"^\w*\s*(nera|neturi|nebuvo|neturejo|nerasta)\b")


def _has_unnegated(rx: re.Pattern[str], text: str) -> bool:
    """True if `rx` matches somewhere that is not negated, e.g. ignores 'be defektu' / 'defektu nera'."""
    for m in rx.finditer(text):
        before = text[max(0, m.start() - 20) : m.start()]
        after = text[m.end() : m.end() + 20]
        if _NEG_BEFORE.search(before) or _NEG_AFTER.search(after):
            continue
        return True
    return False


def classify(text: str) -> dict[str, Any]:
    t = norm(text)
    return {
        "is_wanted_ad": bool(_WANTED.search(t)),
        "is_service_ad": bool(_SERVICE.search(t)),
        "red_flags": {k: msg for k, (rx, msg) in RED_FLAGS.items() if _has_unnegated(rx, t)},
        "positive_signals": {k: msg for k, (rx, msg) in POSITIVE_SIGNALS.items() if rx.search(t)},
    }


def is_comparable_candidate(item: dict[str, Any]) -> bool:
    price = item.get("price")
    if price is None or price <= 1:
        return False
    title = norm(item.get("title"))
    if _WANTED.search(title) or _SERVICE.search(title):
        return False
    return True


# --- statistics ----------------------------------------------------------------


def _quantile(sorted_vals: list[float], q: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def robust_stats(prices: list[float]) -> dict[str, Any] | None:
    vals = sorted(p for p in prices if p is not None and p > 1)
    if not vals:
        return None
    # Drop placeholder prices (e.g. 1 €, 123 €) far below the bulk, then IQR fence.
    med0 = statistics.median(vals)
    vals = [v for v in vals if v >= med0 * 0.2]
    q1, q3 = _quantile(vals, 0.25), _quantile(vals, 0.75)
    iqr = q3 - q1
    kept = [v for v in vals if q1 - 1.5 * iqr <= v <= q3 + 1.5 * iqr] if len(vals) >= 4 else vals
    kept = kept or vals
    med = statistics.median(kept)
    return {
        "n": len(kept),
        "n_outliers_removed": len(prices) - len(kept),
        "median": round(med, 2),
        "p25": round(_quantile(kept, 0.25), 2),
        "p75": round(_quantile(kept, 0.75), 2),
        "min": kept[0],
        "max": kept[-1],
        "mean": round(statistics.fmean(kept), 2),
        "spread": round((_quantile(kept, 0.75) - _quantile(kept, 0.25)) / med, 3) if med else None,
    }


def percentile_rank(value: float, values: list[float]) -> float:
    if not values:
        return 0.5
    below = sum(1 for v in values if v < value)
    equal = sum(1 for v in values if v == value)
    return round((below + 0.5 * equal) / len(values), 3)


# --- evaluation ----------------------------------------------------------------


def find_comparables(
    target: dict[str, Any],
    candidates: Iterable[dict[str, Any]],
    min_similarity: float = 0.45,
    limit: int = 60,
) -> list[dict[str, Any]]:
    target_tokens = tokens(target.get("title"))
    target_acc = accessory_terms(target_tokens)
    seen: set[Any] = {target.get("id")}
    scored = []
    for c in candidates:
        cid = c.get("id")
        if cid in seen or not is_comparable_candidate(c):
            continue
        seen.add(cid)
        cand_tokens = tokens(c.get("title"))
        cand_acc = accessory_terms(cand_tokens)
        if (cand_acc - target_acc) or (target_acc and not cand_acc):
            continue
        sim = similarity(target_tokens, cand_tokens)
        if sim >= min_similarity:
            scored.append((sim, c))
    scored.sort(key=lambda x: -x[0])
    return [
        {
            "id": c.get("id"),
            "title": c.get("title"),
            "price": c.get("price"),
            "url": c.get("url"),
            "similarity": round(s, 3),
        }
        for s, c in scored[:limit]
    ]


def evaluate(
    target: dict[str, Any],
    candidates: list[dict[str, Any]],
    min_similarity: float = 0.45,
    price_history: list[dict[str, Any]] | None = None,
    include_comparables: int = 8,
) -> dict[str, Any]:
    """Score how good a deal `target` is relative to `candidates`.

    `target` needs at least title and price; description/snippet/params improve
    red-flag detection. Candidates need title and price.
    """
    price = target.get("price")
    params = target.get("params") or {}
    params_text = " ".join(f"{k} {v}" for k, v in params.items()) if isinstance(params, dict) else " ".join(params)
    text = " ".join(
        str(x) for x in (target.get("title"), target.get("description") or target.get("snippet"), params_text) if x
    )
    cls = classify(text)
    # Only the title decides whether this is a "wanted" ad: sale descriptions often
    # contain phrases like "superku" in unrelated boilerplate.
    title_cls = classify(target.get("title") or "")

    comps = find_comparables(target, candidates, min_similarity=min_similarity)
    comp_prices = [c["price"] for c in comps]
    stats = robust_stats(comp_prices)

    # Category-wide baseline as context when title matching is too narrow.
    broad_stats = robust_stats([c.get("price") for c in candidates if is_comparable_candidate(c)])

    result: dict[str, Any] = {
        "listing": {k: target.get(k) for k in ("id", "title", "price", "url", "location") if k in target},
        "comparables_stats": stats,
        "category_wide_stats": broad_stats,
        "red_flags": cls["red_flags"],
        "positive_signals": cls["positive_signals"],
        "top_comparables": comps[:include_comparables],
    }

    if title_cls["is_wanted_ad"] or title_cls["is_service_ad"]:
        result.update(
            verdict="not_a_sale",
            score=0,
            confidence="high",
            explanation="This looks like a 'wanted'/buying or service ad, not an item for sale.",
        )
        return result
    if price is None or price <= 1:
        result.update(
            verdict="no_price",
            score=None,
            confidence="low",
            explanation="No usable price (negotiable or placeholder). Compare manually against comparables.",
        )
        return result

    if not stats or stats["n"] < 4:
        result.update(
            verdict="insufficient_data",
            score=None,
            confidence="low",
            explanation=(
                f"Only {stats['n'] if stats else 0} similar listings found. "
                "Try evaluate_deal with broader keywords, more pages, or a lower min_similarity."
            ),
        )
        if stats:
            result["discount_vs_median_pct"] = round((stats["median"] - price) / stats["median"] * 100, 1)
        return result

    median = stats["median"]
    discount = (median - price) / median
    rank = percentile_rank(price, sorted(comp_prices))

    breakdown: dict[str, float] = {"price_vs_median": round(max(-50, min(50, discount * 150)), 1)}
    flags = cls["red_flags"]
    if "for_parts_or_broken" in flags:
        breakdown["for_parts_or_broken"] = -30
    if "locked" in flags:
        breakdown["locked"] = -30
    if "replica" in flags:
        breakdown["replica"] = -30
    if "prepayment" in flags:
        breakdown["prepayment"] = -15
    if "price_is_from" in flags or "multi_variant" in flags:
        breakdown["ambiguous_price"] = -10

    drop = target.get("price_change_pct")
    if drop is None and price_history and len(price_history) >= 2:
        first = next((p["price"] for p in price_history if p["price"]), None)
        if first:
            drop = round((price - first) / first * 100, 1)
    if drop is not None and drop < 0:
        breakdown["recent_price_drop"] = min(8, round(-drop / 2, 1))
        result["price_change_pct"] = drop
    if "urgent_sale" in cls["positive_signals"]:
        breakdown["urgent_sale"] = 3

    score = max(0, min(100, round(50 + sum(breakdown.values()))))

    if stats["n"] >= 15 and (stats["spread"] or 1) < 0.35:
        confidence = "high"
    elif stats["n"] >= 6:
        confidence = "medium"
    else:
        confidence = "low"

    if discount >= 0.25:
        verdict = "strong_bargain"
    elif discount >= 0.12:
        verdict = "good_deal"
    elif discount >= -0.08:
        verdict = "fair_price"
    else:
        verdict = "overpriced"

    serious = {"for_parts_or_broken", "locked", "replica", "prepayment"} & flags.keys()
    notes = []
    if discount >= 0.5:
        notes.append(
            "Price is less than half the median — verify carefully: possible scam, defect or mislabelled item."
        )
    if serious and discount > 0:
        notes.append("Low price is likely explained by red flags: " + ", ".join(sorted(serious)) + ".")
        if verdict in ("strong_bargain", "good_deal"):
            verdict = "cheap_but_risky"
    if confidence == "low":
        notes.append("Few comparables; treat the verdict as a rough signal.")

    result.update(
        verdict=verdict,
        score=score,
        score_breakdown=breakdown,
        confidence=confidence,
        discount_vs_median_pct=round(discount * 100, 1),
        price_percentile=rank,
        estimated_market_price=median,
        potential_saving_eur=round(median - price, 2),
        explanation=(
            f"Asking {price:g} € vs median {median:g} € across {stats['n']} similar listings "
            f"(middle 50%: {stats['p25']:g}–{stats['p75']:g} €). "
            f"{abs(round(discount * 100, 1))}% {'below' if discount >= 0 else 'above'} median."
        )
        + (" " + " ".join(notes) if notes else ""),
    )
    return result
