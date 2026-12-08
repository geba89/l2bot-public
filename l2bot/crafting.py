"""Crafting planner: can I craft this recipe with what I carry, and what is missing?

Expands a recipe down to raw materials through the intermediate recipes of the server's own
table (l2bot/data/recipes.json, built by tools/gen_recipes.py from recipes.csv): a material that
is not in the bag but has a recipe of its own is planned as a craft of that recipe, materials
first -- so 3 Coarse Bone Powder in the bag plus 25 Animal Bone cover a need of 5 powders, with
5 bones left over, and the plan says "craft 2x Coarse Bone Powder" before the main recipe.

Finished goods in the bag always count first, then raw materials are spent on the rest; what is
still short is reported in raw terms. `max_copies` is how many times the recipe could be made
from the bag as it is."""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

from . import names

DATA = Path(__file__).resolve().parent / "data" / "recipes.json"
MAX_DEPTH = 8


@lru_cache(maxsize=1)
def _load() -> list:
    try:
        return json.loads(DATA.read_text(encoding="utf-8"))
    except Exception:
        return []


@lru_cache(maxsize=1)
def _index():
    by_id = {r["id"]: r for r in _load()}
    by_product: dict = {}
    for r in _load():
        by_product.setdefault(r["product"], []).append(r)
    return by_id, by_product


def available() -> bool:
    return bool(_load())


def recipes() -> list:
    """[{id, label, type, level, product, count}] sorted by name -- the console's picker source."""
    return sorted(({"id": r["id"], "label": r["label"], "type": r["type"], "level": r["level"],
                    "product": r["product"], "count": r["count"]} for r in _load()),
                  key=lambda r: (r["label"].lower(), r["level"]))


@lru_cache(maxsize=1)
def material_uses() -> dict:
    """{item_id: number of recipes that take it as a material} -- the inventory CSV's planning
    column: a high number is a material worth keeping, 0 is safe to sell."""
    uses: dict = {}
    for r in _load():
        for iid in {m[0] for m in r.get("mats", [])}:     # a recipe naming an item twice counts once
            uses[iid] = uses.get(iid, 0) + 1
    return uses


def craftable(item_id: int) -> bool:
    """Is there a recipe that makes this item?"""
    return item_id in _index()[1]


def _intermediate(item_id: int, prefer_type: str):
    """The recipe to craft `item_id` as a sub-step: same craft type as the main recipe if there is
    one, else any. None when the item has no recipe (a raw material / a drop)."""
    opts = _index()[1].get(item_id) or []
    if not opts:
        return None
    for r in opts:
        if r["type"] == prefer_type:
            return r
    return opts[0]


def plan(recipe_id: int, bag: dict, copies: int = 1) -> dict:
    """The plan for `copies` runs of recipe `recipe_id` against `bag` ({item_id: count}).

    Returns {recipe, copies, ok, steps, consume, short, max_copies, mp} where steps are the
    crafts in the order to perform them (materials first), consume = what gets used from the bag,
    short = raw materials still missing (item_id -> count), max_copies = how many runs the bag
    can afford (0 when even one is short)."""
    by_id, _ = _index()
    r = by_id.get(int(recipe_id))
    if r is None:
        return {"error": "unknown recipe %s" % recipe_id}

    def simulate(n: int):
        left = {int(k): int(v) for k, v in bag.items()}
        consume: dict = {}
        short: dict = {}
        steps: list = []
        mp = [0]

        def need(item: int, qty: int, depth: int) -> None:
            take = min(qty, left.get(item, 0))
            if take:
                left[item] -= take
                consume[item] = consume.get(item, 0) + take
            rem = qty - take
            if rem <= 0:
                return
            sub = _intermediate(item, r["type"]) if depth < MAX_DEPTH else None
            if sub is None or sub["id"] == r["id"]:
                short[item] = short.get(item, 0) + rem
                return
            runs = math.ceil(rem / sub["count"])
            for m, c in sub["mats"]:
                need(m, c * runs, depth + 1)
            made = runs * sub["count"]
            left[item] = left.get(item, 0) + (made - rem)        # surplus stays available
            mp[0] += sub["mp"] * runs
            # merge with an earlier step of the same recipe (a material needed by two branches)
            for st in steps:
                if st["recipe"] == sub["id"]:
                    st["runs"] += runs
                    st["makes"] += made
                    break
            else:
                steps.append({"recipe": sub["id"], "label": sub["label"], "runs": runs, "makes": made,
                              "item": item, "mats": [[m, c * runs] for m, c in sub["mats"]], "rate": sub["rate"]})

        for m, c in r["mats"]:
            need(m, c * n, 0)
        mp[0] += r["mp"] * n
        steps.append({"recipe": r["id"], "label": r["label"], "runs": n, "makes": n * r["count"],
                      "item": r["product"], "mats": [[m, c * n] for m, c in r["mats"]], "rate": r["rate"]})
        return consume, short, steps, mp[0]

    consume, short, steps, mp = simulate(max(1, int(copies)))
    # how many runs would the bag afford? (a run needs nothing short) -- doubling then bisection
    lo, hi = 0, 1
    while hi <= 4096 and not simulate(hi)[1]:
        lo, hi = hi, hi * 2
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if simulate(mid)[1]:
            hi = mid
        else:
            lo = mid
    label = lambda i: names.item_name(i) or ("#%d" % i)
    return {
        "recipe": {"id": r["id"], "label": r["label"], "type": r["type"], "level": r["level"],
                   "product": r["product"], "count": r["count"], "rate": r["rate"], "mp": r["mp"]},
        "copies": max(1, int(copies)), "ok": not short,
        "steps": [dict(s, mats=[[m, c, label(m)] for m, c in s["mats"]]) for s in steps],
        "consume": [[i, c, label(i), int(bag.get(i, 0))] for i, c in sorted(consume.items(), key=lambda kv: label(kv[0]))],
        "short": [[i, c, label(i), int(bag.get(i, 0))] for i, c in sorted(short.items(), key=lambda kv: label(kv[0]))],
        "max_copies": lo, "mp": mp,
    }
