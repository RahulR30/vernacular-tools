"""Corpus loading and synthetic order generation.

A corpus item is one call: positional args, keyword args, an optional group
(jurisdiction, state, plan, ...) used for the breakdown, and an optional label.
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any


@dataclass
class CorpusItem:
    args: list = field(default_factory=list)
    kwargs: dict = field(default_factory=dict)
    group: str | None = None
    label: str | None = None


def json_default(value: Any) -> dict:
    if isinstance(value, Decimal):
        return {"__type__": "Decimal", "value": str(value)}
    raise TypeError(f"corpus values must be JSON or Decimal, not {type(value).__name__}")


def _group_of(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("jurisdiction", "state", "group", "region", "plan"):
            if isinstance(value.get(key), str):
                return value[key]
    return None


def load_corpus(path: str | Path) -> list[CorpusItem]:
    """Load a JSON corpus.

    Format: a list of items. Each item is either
    ``{"args": [...], "kwargs": {...}, "group": "CA", "label": "..."}``
    or a bare value, treated as a single positional argument (the group is
    then read from a jurisdiction/state/group field when present).
    ``{"__type__": "Decimal", "value": "10.00"}`` anywhere is passed as a Decimal.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("corpus file must contain a JSON list")
    return [_item(raw, i) for i, raw in enumerate(data)]


def _item(raw: Any, index: int) -> CorpusItem:
    if not (isinstance(raw, dict) and ("args" in raw or "kwargs" in raw)):
        return CorpusItem([raw], {}, _group_of(raw), None)
    args, kwargs = raw.get("args", []), raw.get("kwargs", {})
    if not isinstance(args, list):
        raise ValueError(f"item {index}: args must be a list, got {type(args).__name__}")
    if not isinstance(kwargs, dict):
        raise ValueError(f"item {index}: kwargs must be an object, got {type(kwargs).__name__}")
    if unknown := raw.keys() - {"args", "kwargs", "group", "label"}:
        raise ValueError(f"item {index}: unknown keys {', '.join(sorted(unknown))}")
    group, label = raw.get("group"), raw.get("label")
    for name, value in (("group", group), ("label", label)):
        if isinstance(value, (bool, list, dict)):
            raise ValueError(f"item {index}: {name} must be text or a number")
    return CorpusItem(args, kwargs,
                      _group_of(args[0] if args else kwargs) if group in (None, "") else str(group),
                      None if label is None else str(label))


JURISDICTIONS = ["CA", "NY", "TX", "WA", "OR", "NV", "FL", "IL", "CO", "AZ"]
CUSTOMER_TYPES = ["retail", "retail", "retail", "business", "exempt", "nonprofit"]


def _order(rng: random.Random, jurisdiction: str, subtotal: float,
           customer_type: str = "retail", n_items: int = 1) -> dict:
    # Split the subtotal across items; item prices are what per-item
    # rounding bugs feed on.
    if n_items <= 1:
        items = [{"sku": "A-1", "price": subtotal, "qty": 1}]
    else:
        each = round(subtotal / n_items, 2)
        items = [{"sku": f"A-{i + 1}", "price": each, "qty": 1} for i in range(n_items)]
        items[-1]["price"] = round(subtotal - each * (n_items - 1), 2)
    return {
        "jurisdiction": jurisdiction,
        "subtotal": subtotal,
        "items": items,
        "customer_type": customer_type,
        "customer_id": f"C-{rng.randrange(10 ** 6):06d}",
    }


def synthetic_orders(count: int = 10000, seed: int = 0) -> list[CorpusItem]:
    """Deterministic synthetic orders: edge cases first, then seeded randoms.

    Edge cases: zero, one cent, half-cent rounding boundaries, large orders,
    exempt/nonprofit customers, many-item orders, every jurisdiction.
    """
    rng = random.Random(seed)
    items: list[CorpusItem] = []

    def add(order: dict, label: str | None = None):
        items.append(CorpusItem([order], {}, order["jurisdiction"], label))

    for j in JURISDICTIONS:
        add(_order(rng, j, 0.0), "zero subtotal")
        add(_order(rng, j, 0.01), "one cent")
        add(_order(rng, j, 10.005), "half-cent boundary")
        add(_order(rng, j, 99.995), "half-cent boundary")
        add(_order(rng, j, 9999.99), "large order")
        add(_order(rng, j, 250.00, "exempt"), "exempt customer")
        add(_order(rng, j, 250.00, "nonprofit"), "nonprofit customer")
        add(_order(rng, j, 33.33, n_items=3), "three items, repeating cents")
        add(_order(rng, j, 100.00, n_items=7), "seven items")

    while len(items) < count:
        j = rng.choice(JURISDICTIONS)
        # Mix of round, cent-level, and half-cent subtotals.
        kind = rng.random()
        if kind < 0.5:
            subtotal = round(rng.uniform(1, 500), 2)
        elif kind < 0.8:
            subtotal = float(rng.randrange(1, 1000))
        else:
            subtotal = round(rng.uniform(1, 500), 2) + 0.005
        add(_order(rng, j, subtotal, rng.choice(CUSTOMER_TYPES),
                   rng.choice([1, 1, 1, 2, 3, 5])))
    return items[:count]
