"""Section profiles. A section is configuration only; engine, stages and rules are shared."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

BUILTIN_DIR = Path(__file__).parent


@dataclass(frozen=True)
class Model:
    name: str
    aliases: tuple[str, ...]
    retail: float | None = None  # new retail price, used as the valuation ceiling


@dataclass(frozen=True)
class Section:
    name: str
    title: str
    enabled: bool
    # acquisition
    default_category: str | None
    models: tuple[Model, ...]
    identity_fields: tuple[str, ...]
    comparable_keys: tuple[str, ...]
    comparable_max_keys: tuple[str, ...]  # comparables may have this value lower than the target, never higher
    conditions: tuple[str, ...]
    hard_flags: frozenset[str]
    ram_max_gb: int | None  # laptops: unlabelled sizes up to this are RAM ("i5 16gb 512gb")
    # thresholds
    min_profit_abs: float
    min_profit_pct: float
    min_comps: int
    min_identity_p: float
    target_percentile: float
    quick_sale_percentile: float
    ceiling_factor: float
    # costs
    transport: float
    packaging: float
    fee_pct: float
    # selling
    list_markup: float
    reprice_after_days: int
    reprice_pct: float
    max_days_held: int
    channels: tuple[str, ...]
    # gates
    buy_checks: tuple[str, ...]  # must be ticked in `inspection` before agreed -> bought
    inspection_checklist: tuple[str, ...]  # bought -> inspected
    prepare_checks: tuple[str, ...]  # inspected -> prepared
    min_photos: int
    questions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    condition_factors: dict[str, float] = field(default_factory=dict)

    def costs(self, price: float) -> float:
        """Expected costs of a flip besides the purchase price: transport, packaging, selling fees."""
        return round(self.transport + self.packaging + price * self.fee_pct, 2)

    def min_profit(self, cost: float) -> float:
        return max(self.min_profit_abs, cost * self.min_profit_pct)

    def model(self, name: str) -> Model | None:
        return next((m for m in self.models if m.name == name), None)


def _section_from_dict(name: str, d: dict[str, Any]) -> Section:
    th, costs, sell, gates = d.get("thresholds", {}), d.get("costs", {}), d.get("selling", {}), d.get("gates", {})
    models = tuple(
        Model(name=m["name"], aliases=tuple(a.lower() for a in m.get("aliases", [])), retail=m.get("retail"))
        for m in d.get("models", [])
    )
    return Section(
        name=name,
        title=d.get("title", name.title()),
        enabled=d.get("enabled", True),
        default_category=d.get("default_category"),
        models=models,
        identity_fields=tuple(d.get("identity_fields", ["model"])),
        comparable_keys=tuple(d.get("comparable_keys", ["model"])),
        comparable_max_keys=tuple(d.get("comparable_max_keys", [])),
        conditions=tuple(d.get("conditions", ["new", "like_new", "good", "worn", "for_parts"])),
        hard_flags=frozenset(d.get("hard_flags", [])),
        ram_max_gb=d.get("ram_max_gb"),
        min_profit_abs=float(th.get("min_profit_abs", 10)),
        min_profit_pct=float(th.get("min_profit_pct", 0)),
        min_comps=int(th.get("min_comps", 5)),
        min_identity_p=float(th.get("min_identity_p", 0.8)),
        target_percentile=float(th.get("target_percentile", 0.35)),
        quick_sale_percentile=float(th.get("quick_sale_percentile", 0.15)),
        ceiling_factor=float(th.get("ceiling_factor", 0.85)),
        transport=float(costs.get("transport", 0)),
        packaging=float(costs.get("packaging", 0)),
        fee_pct=float(costs.get("fee_pct", 0)),
        list_markup=float(sell.get("list_markup", 1.05)),
        reprice_after_days=int(sell.get("reprice_after_days", 7)),
        reprice_pct=float(sell.get("reprice_pct", 0.05)),
        max_days_held=int(sell.get("max_days_held", 30)),
        channels=tuple(sell.get("channels", ["skelbiu.lt"])),
        buy_checks=tuple(gates.get("buy_checks", [])),
        inspection_checklist=tuple(gates.get("inspection_checklist", [])),
        prepare_checks=tuple(gates.get("prepare_checks", [])),
        min_photos=int(gates.get("min_photos", 4)),
        questions={k: tuple(v) for k, v in d.get("questions", {}).items()},
        condition_factors={k: float(v) for k, v in d.get("condition_factors", {}).items()},
    )


def section_dirs() -> list[Path]:
    dirs = [BUILTIN_DIR]
    extra = os.environ.get("FLIPBOARD_SECTIONS_DIR")
    if extra:
        dirs.append(Path(extra).expanduser())  # later dirs override built-ins by file name
    return dirs


@cache
def load_sections() -> dict[str, Section]:
    found: dict[str, Path] = {}
    for d in section_dirs():
        for p in sorted(d.glob("*.toml")):
            found[p.stem] = p
    return {name: _section_from_dict(name, tomllib.loads(p.read_text())) for name, p in found.items()}


def get_section(name: str) -> Section:
    sections = load_sections()
    if name not in sections:
        raise KeyError(f"unknown section {name!r}; known: {sorted(sections)}")
    return sections[name]
