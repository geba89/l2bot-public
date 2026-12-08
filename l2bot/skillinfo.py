"""Skill costs from the server's skill XMLs (l2bot/data/skills.json, built by tools/gen_skills.py):
MP / HP cost per level, cast time, reuse. The brain checks the MP cost BEFORE a cast -- on this
server a cast refused for lack of MP still cancels the attack intention (the AI switches to CAST
before doCast rejects it), which is why a fighter used to stop swinging and stand "waiting for MP"."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data" / "skills.json"


@lru_cache(maxsize=1)
def _load() -> dict:
    try:
        return json.loads(DATA.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _at(v, level: int) -> int:
    if v is None:
        return 0
    if isinstance(v, list):
        if not v:
            return 0
        return int(v[min(max(level, 1), len(v)) - 1])
    return int(v)


def mp_cost(skill_id: int, level: int = 1) -> int:
    """Total MP a cast needs (initial + on-hit) at `level`; 0 when unknown (no table, no cost)."""
    rec = _load().get(str(skill_id))
    if not rec:
        return 0
    return _at(rec.get("mp"), level) + _at(rec.get("mp0"), level)


def hp_cost(skill_id: int, level: int = 1) -> int:
    rec = _load().get(str(skill_id))
    return _at(rec.get("hp"), level) if rec else 0


def hit_time_ms(skill_id: int) -> int:
    rec = _load().get(str(skill_id))
    return int(rec.get("hit", 0)) if rec else 0


def target_type(skill_id: int) -> str:
    """The skill's target type from the XML, without the TARGET_ prefix ('' when unknown)."""
    rec = _load().get(str(skill_id))
    return rec.get("tgt", "") if rec else ""


TARGETLESS = {"SELF", "AURA", "FRONT_AURA", "BEHIND_AURA", "NONE", "PARTY", "CLAN", "ALLY", "PARTY_MEMBER_WITHOUT_PET",
              "OWNER_PET", "AREA_SUMMON", "SIGNET", "SIGNET_GROUND", "GROUND"}


def is_targetless(skill_id: int) -> bool:
    """True when the cast does not depend on what is selected (a self-buff, an aura): safe to
    fire in the middle of the player's own fight without touching their target."""
    return target_type(skill_id) in TARGETLESS


def stack_types(skill_id: int) -> frozenset:
    """The effect stack types of a skill (Might: {'pAtk'}); empty when unknown. Two effects with a
    common type occupy one slot: a Herb of Power on a member REPLACES their Might for its two
    minutes, and a recast is rejected -- so a member carrying a same-slot effect is 'covered'."""
    rec = _load().get(str(skill_id))
    return frozenset(rec.get("stack", ())) if rec else frozenset()


def same_slot(skill_id: int, other_id: int) -> bool:
    """Do the two skills' effects share a stack slot?"""
    a = stack_types(skill_id)
    return bool(a) and bool(a & stack_types(other_id))


def name_of(skill_id: int) -> str:
    rec = _load().get(str(skill_id))
    return rec.get("n", "") if rec else ""


def available() -> bool:
    return bool(_load())
