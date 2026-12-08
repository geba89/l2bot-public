"""Build the TEAM PROFILES (2026-10-09): ten character profiles + five team files.

Each profile starts from one of your own tuned profiles if present (profiles/spoil.yaml,
spellsinger.yaml, buffer.yaml), else from the defaults, and only the duo-specific settings are changed. SUPPORT
profiles leave heal / critical heal / resurrect / recharge EMPTY where the class differs: loading
the team fills them from the skills that character has actually learned (duo.py), so one Elven
Elder profile works at any level. Nothing existing is overwritten (use --force to rebuild).

Run: python tools/make_team_profiles.py [--force]
"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import yaml                                                       # noqa: E402
from l2bot import config_io                                       # noqa: E402
from l2bot.duo import BUFF_WHO                                    # noqa: E402

PROF = Path(__file__).resolve().parents[1] / "profiles"
TEAMS = PROF / "teams"
FORCE = "--force" in sys.argv


def base(name: str) -> dict:
    """A user profile as a full document (missing keys at their defaults), or the defaults."""
    doc = config_io.default_document()
    f = PROF / (name + ".yaml")
    if name and f.is_file():
        raw = yaml.safe_load(f.read_text()) or {}
        doc = config_io.config_to_dict(config_io.config_from_raw(raw))
    return copy.deepcopy(doc)


def duo_common(d: dict) -> dict:
    """Both sides of any duo: wait for a resurrection, never stop on death; no character names
    (the team load links the actual partners)."""
    d["on_death"], d["death_wait"] = "village", 120.0
    d["stop_on"] = [k for k in (d.get("stop_on") or []) if k != "dead"]
    p = d["party"]
    p["accept_from"], p["companions"] = [], []
    p["hold_dead"], p["hold_dead_max"] = True, 300.0
    return d


def farmer(d: dict, rest_at=0.30, protect_at=0.70) -> dict:
    """The fighting side: waits standing for the recharge, protects the support, stops pulling
    while the support is dead."""
    duo_common(d)
    d["mode"] = "farm"
    d["rest_mp_at"], d["rest_mp_to"], d["rest_mp_party"] = rest_at, 0.80, True
    p = d["party"]
    p["enabled"], p["protect"], p["protect_at"] = False, True, protect_at
    d["farm_range"] = min(int(d.get("farm_range") or 1500), 1500)     # don't outrun the healer
    return d


def support(d: dict, heal_at=0.70, crit_at=0.45, rech=(0.40, 0.85), keep_skills=False) -> dict:
    """The support side: party mode, follows the farmer (linked at team load), heals / cures /
    recharges / resurrects / buffs. keep_skills=False empties the class-specific slots so the
    team load fills them from LEARNED skills."""
    duo_common(d)
    d["mode"] = "party"
    p = d["party"]
    p.update({"enabled": True, "follow": "leader", "follow_distance": 150, "cast_range": 550,
              "heal_at": heal_at, "heal_cooldown": 1.0, "crit_heal_at": crit_at, "crit_heal_cooldown": 1.0,
              "recharge_at": rech[0], "recharge_to": rech[1], "recharge_who": "all", "recharge_cooldown": 4.0,
              "cures": True, "protect": False, "assist": "off", "attack": False, "res_wait": 20.0})
    if keep_skills:
        # the user's own buff list, but each buff to the RIGHT people (class-aware)
        for b in p.get("buffs") or []:
            b["who"] = BUFF_WHO.get(int(b.get("skill") or 0), b.get("who") or "all")
    else:
        p.update({"heal_skill_id": 0, "crit_heal_skill_id": 0, "res_skill_id": 0, "recharge_skill_id": 0, "buffs": []})
    # the self heal key duplicates the party heals (they cover us too) -- off
    for h in (d.get("keys") or {}).get("heal") or []:
        h["enabled"] = False
    return d


def spoiler_aoe(d: dict) -> dict:
    """Spear AoE spoiler: polearm positioning, festival on groups of 2+, Whirlwind on."""
    d["pole_mode"], d["pole_min_targets"] = True, 2
    d["spoil_mode"], d["spoil_festival_min"] = "auto", 2
    for k in (d.get("keys") or {}).get("attack") or []:
        if int(k.get("id") or 0) == 36:                       # Whirlwind
            k["enabled"] = True
    d["rest_mp_at"] = 0.35                                    # AoE spends MP faster
    return d


def spoiler(d: dict) -> dict:
    d["spoil_mode"], d["spoil_festival_min"] = "auto", 2
    return d


def crafter(d: dict) -> dict:
    """The crafter stands and crafts (driven from the console's craft page): assist mode with every
    automatic action off -- it only survives, accepts the party and takes the recharges."""
    duo_common(d)
    d["mode"] = "assist"
    for k in ("assist_sweep", "assist_loot", "assist_buffs", "assist_summon"):
        d[k] = False
    d["assist_cures"] = True
    d["loot"] = False
    d["party"]["protect"] = False
    return d


def recharger(d: dict) -> dict:
    """Recharge ONLY: no heals, no buffs, no resurrection -- keeps the crafter's MP up."""
    support(d, rech=(0.70, 0.98))
    p = d["party"]
    p.update({"heal_skill_id": 0, "crit_heal_skill_id": 0, "res_skill_id": 0, "buffs": [],
              "recharge_skill_id": 1013, "recharge_cooldown": 3.0, "cures": False})
    return d


PROFILES = {
    # name: (base profile, builder)
    "crafter - recharge team":        ("", crafter),
    "recharger - craft team":         ("", recharger),
    "spoiler - with SE":              ("spoil", lambda d: spoiler(farmer(d))),
    "shillien elder - with spoiler":  ("buffer", lambda d: support(d, keep_skills=True)),
    "spoiler - with EE":              ("spoil", lambda d: spoiler(farmer(d))),
    "elven elder - with spoiler":     ("buffer", lambda d: support(d)),
    "spellsinger - with EE":          ("spellsinger", lambda d: farmer(d)),
    "elven elder - with spellsinger": ("buffer", lambda d: support(d, rech=(0.45, 0.90))),
    "spoiler AOE - with SE":          ("spoil", lambda d: spoiler_aoe(farmer(d, rest_at=0.35, protect_at=0.75))),
    "shillien elder - with AOE spoiler": ("buffer", lambda d: support(d, heal_at=0.80, crit_at=0.50,
                                                                      rech=(0.50, 0.90), keep_skills=True)),
}

TEAM_FILES = [
    ("Crafter + Recharger", "the crafter crafts, the recharger keeps its MP up (recharge only)",
     [("farmer", "crafter - recharge team", "Crafter", True), ("support", "recharger - craft team", "Recharger", False)]),
    ("Spoiler + Shillien Elder", "single pulls; the elder heals, recharges, resurrects, buffs",
     [("farmer", "spoiler - with SE", "Spoiler", True), ("support", "shillien elder - with spoiler", "Shillien Elder", True)]),
    ("Spoiler + Elven Elder", "the elder's skills are filled from what it has learned",
     [("farmer", "spoiler - with EE", "Spoiler", True), ("support", "elven elder - with spoiler", "Elven Elder", True)]),
    ("Spellsinger + Elven Elder", "nuker waits for the recharge, elder keeps it topped up",
     [("farmer", "spellsinger - with EE", "Spellsinger", True), ("support", "elven elder - with spellsinger", "Elven Elder", True)]),
    ("Spoiler + Shillien Elder AOE", "spear AoE groups: polearm positioning, festival on 2+, earlier heals",
     [("farmer", "spoiler AOE - with SE", "Spoiler (AoE)", True), ("support", "shillien elder - with AOE spoiler", "Shillien Elder", True)]),
]


def main() -> None:
    for name, (src, build) in PROFILES.items():
        f = PROF / (name + ".yaml")
        if f.exists() and not FORCE:
            print("keep   ", f.name)
            continue
        config_io.write_document(f, build(base(src)))
        print("wrote  ", f.name, "(from %s)" % (src or "defaults"))
    TEAMS.mkdir(parents=True, exist_ok=True)
    for tname, note, members in TEAM_FILES:
        f = TEAMS / (tname + ".json")
        if f.exists() and not FORCE:
            print("keep   ", "teams/" + f.name)
            continue
        f.write_text(json.dumps({"name": tname, "note": note, "members": [
            {"role": r, "profile": p, "label": lab, "fill": fill} for r, p, lab, fill in members]}, indent=1), encoding="utf-8")
        print("wrote  ", "teams/" + f.name)


if __name__ == "__main__":
    main()
