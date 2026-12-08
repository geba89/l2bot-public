"""Debuff categories from the server's skill XMLs (l2bot/data/debuffs.json, built by
tools/gen_debuffs.py). The effect id on the buff bar is the debuff's skill id, so a cure or an
interrupt can be configured by CATEGORY ("poison", "cancel") instead of by hunting for ids."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "debuffs.json"

# the categories the console offers, in display order, with a human label
CATEGORIES = [("poison", "Poison"), ("bleed", "Bleed"), ("paralysis", "Paralysis"), ("root", "Root / hold"),
              ("slow", "Slow (run speed)"), ("atk_speed", "Attack speed down"), ("stun", "Stun"),
              ("sleep", "Sleep"), ("silence", "Silence"), ("fear", "Fear"), ("cancel", "Cancel (buff removal)")]


@lru_cache(maxsize=1)
def _load() -> dict:
    try:
        return json.loads(DATA.read_text(encoding="utf-8"))
    except Exception:
        return {"categories": {}, "names": {}}


def ids_for(category: str) -> frozenset:
    """Every skill id in `category` (empty when unknown)."""
    return frozenset(_load().get("categories", {}).get(category, ()))


def categories_of(skill_id: int) -> list:
    return [c for c, ids in _load().get("categories", {}).items() if skill_id in ids]


def name_of(skill_id: int) -> str:
    return _load().get("names", {}).get(str(skill_id), "")


def available() -> bool:
    return bool(_load().get("categories"))
