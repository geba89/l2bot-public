"""Resolve npc / item ids to display names for the radar window.

The names come from the client's own data files, decoded once by tools/decode_names.py into
l2bot/names/*.json. Loaded lazily and cached. Missing files or ids are not errors -- the caller
falls back to showing the numeric id, so the radar still works before the maps are generated.
"""
from __future__ import annotations

import json
import re
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_DIR = os.path.join(os.path.dirname(_HERE), "names")

_npc: dict | None = None
_item: dict | None = None
_skill: dict | None = None
_kinds: dict | None = None


def _load(filename: str) -> dict:
    try:
        with open(os.path.join(_DIR, filename), encoding="utf-8") as fh:
            # JSON keys are strings; normalise to int ids for lookup.
            return {int(k): v for k, v in json.load(fh).items()}
    except (OSError, ValueError):
        return {}


def npc_name(npc_id: int) -> str:
    """Monster name for a template id, or '' if unknown (run tools/decode_names.py to populate)."""
    global _npc
    if _npc is None:
        _npc = _load("npcnames.json")
    return _npc.get(npc_id, "")


def item_name(item_id: int) -> str:
    """Item name for a template id, or '' if unknown."""
    global _item
    if _item is None:
        _item = _load("itemnames.json")
    return _item.get(item_id, "")


def item_kind(item_id: int) -> str:
    """'weapon', 'armor', 'jewelry', or '' for anything else (run tools/decode_item_kinds.py)."""
    global _kinds
    if _kinds is None:
        _kinds = _load("itemkinds.json")
    return _kinds.get(item_id, "")


def have_item_kinds() -> bool:
    item_kind(0)
    return bool(_kinds)


def skill_name(skill_id: int) -> str:
    """Skill name for a skill id, or '' if unknown (run tools/decode_skillnames.py to populate)."""
    global _skill
    if _skill is None:
        _skill = _load("skillnames.json")
    return _skill.get(skill_id, "")


def all_skills() -> list[dict]:
    """Every known skill as [{'id', 'n'}] sorted by name -- the console's skill dropdown source."""
    global _skill
    if _skill is None:
        _skill = _load("skillnames.json")
    return sorted(({"id": k, "n": v} for k, v in _skill.items()), key=lambda e: e["n"].lower())


def all_items() -> list[dict]:
    """Every known item as [{'id', 'n'}] sorted by name -- the console's item dropdown source."""
    global _item
    if _item is None:
        _item = _load("itemnames.json")
    return sorted(({"id": k, "n": v} for k, v in _item.items()), key=lambda e: e["n"].lower())


def all_npcs() -> list[dict]:
    """Every known npc as [{'id', 'n'}] sorted by name -- the console's exclude-monster dropdown."""
    global _npc
    if _npc is None:
        _npc = _load("npcnames.json")
    return sorted(({"id": k, "n": v} for k, v in _npc.items()), key=lambda e: e["n"].lower())


def have_names() -> bool:
    """True if at least one map loaded -- lets the UI hint that decode_names.py hasn't run yet."""
    npc_name(0)          # force the lazy load
    item_name(0)
    return bool(_npc or _item)


_STAGE = re.compile(r"^(.*?)(?: - Stage (\d+))?$")
_families = None


def item_family(item_id: int) -> list[int]:
    """Every id of a STAGED item family ('Red Soul Crystal', '... - Stage 1', '... - Stage 2' ...),
    lowest stage first -- [] when the item is not staged. Built from the item names once."""
    global _item, _families
    if _item is None:
        _item = _load("itemnames.json")
    if _families is None:
        groups: dict = {}
        for iid, n in _item.items():
            m = _STAGE.match(n or "")
            if not m:
                continue
            groups.setdefault(m.group(1), []).append((int(m.group(2) or 0), int(iid)))
        _families = {}
        for base, members in groups.items():
            if len({st for st, _ in members}) < 2:      # a real staged family, not two items sharing a name
                continue
            ids = [i for _, i in sorted(members)]
            for i in ids:
                _families[i] = ids
    return list(_families.get(int(item_id), []))
