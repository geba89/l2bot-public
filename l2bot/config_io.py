"""Config I/O for the farm bot: farm.yaml load/save, the text<->object parsers for every
skill role, and DryFrame.

SPLIT OUT OF run_farm.py so the web console (run_web.py) can read and write the same farm.yaml
WITHOUT importing run_farm -- which imports Tkinter at module level for its legacy control panel.
The web console never draws a Tk widget, so pulling in Tk was both pointless and a hard failure on
a Python build without it. Both entry points now share exactly one implementation of the config
format, which is the part that actually has to agree between them.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml

from l2bot.farmbrain import FarmConfig, Skill, Cast, Heal, BuffItem, EmergencyItem, Cure, Rule, waypoint_xy
from l2bot.shareframe import SharedFrame, FKEYS, VK_F1
from l2bot.summon import SummonConfig, PetSkill

# This module lives in l2bot/, so the repo root (where farm.yaml sits) is one level up.
ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = ROOT / "farm.yaml"


def _vk(name) -> int:
    """Accept 'F1'..'F12' (case-insensitive) or a raw VK integer."""
    if isinstance(name, int):
        return name
    key = str(name).strip().upper()
    if key in FKEYS:
        return FKEYS[key]
    raise ValueError(f"unknown hotkey {name!r} (use F1..F12)")


def _frac(v) -> float:
    """A HP/MP fraction. People type '30' for 30%, so treat anything > 1 as a percent."""
    v = float(v)
    return v / 100.0 if v > 1 else v


def _one_cast(e, default_cooldown: float) -> Cast:
    """Parse one role entry into a Cast. Accepts:
        {id: 1177, cooldown: 1.0}          -> packet (RequestMagicSkillUse)
        {id: 1177, finish_below: 0.3}      -> FINISHER: only cast when target HP <= 30%
        {key: F1, cooldown: 0.5}           -> hotkey (legacy)
        "F1"                               -> hotkey
        1177  or  "1177"                   -> skill id (packet)
    """
    if isinstance(e, dict):
        below = _frac(e["finish_below"]) if e.get("finish_below") else 0.0
        en = bool(e.get("enabled", True))
        if "id" in e:
            return Cast(id=int(e["id"]), name=str(e.get("name", "")),
                        cooldown=float(e.get("cooldown", default_cooldown)),
                        min_target_hp=_frac(e.get("min_target_hp", 0.0)),
                        finish_below=below, enabled=en, conditions=list(e.get("conditions", [])))
        return Cast(vk=_vk(e.get("key", e.get("f", e.get("vk")))), name=str(e.get("name", "")),
                    cooldown=float(e.get("cooldown", default_cooldown)),
                    min_target_hp=_frac(e.get("min_target_hp", 0.0)),
                    finish_below=below, enabled=en, conditions=list(e.get("conditions", [])))
    s = str(e).strip()
    if s.upper() in FKEYS:
        return Cast(vk=_vk(s), cooldown=default_cooldown)
    return Cast(id=int(float(s)), cooldown=default_cooldown)


def _casts(entries, default_cooldown: float) -> list:
    # drop placeholders (id 0 / no key) so an unfilled example never misfires
    return [c for c in (_one_cast(e, default_cooldown) for e in (entries or [])) if c.id or c.vk]


def _cast_token(c: Cast) -> str:
    return f"#{c.id}" if c.id else f"F{c.vk - VK_F1 + 1}"


def _keys_field_text(casts) -> str:
    """Render a role for the Settings box: '#1177:1' or 'F1:0.5'. A finisher shows its
    HP trigger as a third field: '#1177:1:0.3' = cast only when target HP <= 30%."""
    def one(c):
        t = f"{_cast_token(c)}:{c.cooldown:g}"
        if c.finish_below:
            t += f":{c.finish_below:g}"
        return t
    return ", ".join(one(c) for c in casts)


def _parse_keys_field(text: str, default_cd: float) -> list:
    """Parse '#1177:1, F2:0.5, 1169:1:0.3' -> [Cast,...]. '#id' or a bare number = skill id;
    F# = hotkey. Each entry is tok[:cooldown[:finish_below]], where finish_below (0-1 or a
    percent) makes it a FINISHER cast only when target HP is at/under that. Entries may be
    separated by commas, semicolons, or spaces."""
    out = []
    for part in re.split(r"[,;\s]+", text or ""):
        part = part.strip()
        if not part:
            continue
        bits = [b.strip() for b in part.split(":")]
        tok = bits[0]
        cooldown = float(bits[1]) if len(bits) > 1 and bits[1] else default_cd
        below = _frac(bits[2]) if len(bits) > 2 and bits[2] else 0.0
        if tok.upper() in FKEYS:
            out.append(Cast(vk=_vk(tok), cooldown=cooldown, finish_below=below))
        else:
            out.append(Cast(id=int(float(tok.lstrip("#"))), cooldown=cooldown, finish_below=below))
    return out


def _one_heal(e, dflt_cd: float, dflt_target: int, dflt_at: float) -> Heal:
    """Parse one heal entry (#16). Dict {id|key, cooldown, target, at} or string
    '#id:cooldown:target:hp%'. Missing fields fall back to the config-wide defaults."""
    if isinstance(e, dict):
        if "id" in e:
            base = Heal(id=int(e["id"]))
        else:
            base = Heal(vk=_vk(e.get("key", e.get("f", e.get("vk")))))
        base.name = str(e.get("name", ""))
        base.cooldown = float(e.get("cooldown", dflt_cd))
        t = int(e.get("target", dflt_target))
        base.target = t if t in (0, 1, 2) else 0          # 0=self 1=enemy 2=none; clamp bad values
        base.at = _frac(e.get("at", dflt_at))
        base.enabled = bool(e.get("enabled", True))
        base.conditions = list(e.get("conditions", []))
        return base
    bits = [b.strip() for b in str(e).strip().split(":")]
    tok = bits[0]
    cd = float(bits[1]) if len(bits) > 1 and bits[1] else dflt_cd
    tgt = int(bits[2]) if len(bits) > 2 and bits[2] else dflt_target
    tgt = tgt if tgt in (0, 1, 2) else 0                  # clamp a mis-typed target to self
    at = _frac(bits[3]) if len(bits) > 3 and bits[3] else dflt_at
    if tok.upper() in FKEYS:
        return Heal(vk=_vk(tok), cooldown=cd, target=tgt, at=at)
    return Heal(id=int(float(tok.lstrip("#"))), cooldown=cd, target=tgt, at=at)


def _heals(entries, dflt_cd: float, dflt_target: int, dflt_at: float) -> list:
    return [h for h in (_one_heal(e, dflt_cd, dflt_target, dflt_at) for e in (entries or []))
            if h.id or h.vk]


def _heal_field_text(heals) -> str:
    """Render heals for the Settings box as '#1147:1:1:50' = id:cooldown:target:hp%."""
    def one(h):
        tok = f"#{h.id}" if h.id else f"F{h.vk - VK_F1 + 1}"
        return f"{tok}:{h.cooldown:g}:{h.target}:{h.at * 100:g}"
    return ", ".join(one(h) for h in heals)


def _parse_heal_field(text: str, dflt_cd: float, dflt_target: int, dflt_at: float) -> list:
    out = []
    for part in re.split(r"[,;\s]+", text or ""):
        part = part.strip()
        if part:
            out.append(_one_heal(part, dflt_cd, dflt_target, dflt_at))
    return out


def _one_buff(e, dflt_cd: float) -> Cast:
    """Parse one buff entry (#1). Dict {id|key, target, cooldown} or string '#id:target[:cooldown]'.
    target 0 = self, 1 = summon."""
    if isinstance(e, dict):
        c = Cast(id=int(e["id"])) if "id" in e else Cast(vk=_vk(e.get("key", e.get("f", e.get("vk")))))
        c.name = str(e.get("name", ""))
        c.target = int(e.get("target", 0))
        c.cooldown = float(e.get("cooldown", dflt_cd))
        c.enabled = bool(e.get("enabled", True))
        c.conditions = list(e.get("conditions", []))
        return c
    bits = [b.strip() for b in str(e).strip().split(":")]
    tok = bits[0]
    tgt = int(bits[1]) if len(bits) > 1 and bits[1] else 0
    cd = float(bits[2]) if len(bits) > 2 and bits[2] else dflt_cd
    if tok.upper() in FKEYS:
        return Cast(vk=_vk(tok), target=tgt, cooldown=cd)
    return Cast(id=int(float(tok.lstrip("#"))), target=tgt, cooldown=cd)


def _buffs(entries, dflt_cd: float) -> list:
    return [c for c in (_one_buff(e, dflt_cd) for e in (entries or [])) if c.id or c.vk]


def _buff_field_text(casts) -> str:
    """Render buffs for the Settings box as '#1068:0' = id:target (0 self, 1 summon)."""
    def one(c):
        tok = f"#{c.id}" if c.id else f"F{c.vk - VK_F1 + 1}"
        return f"{tok}:{c.target}"
    return ", ".join(one(c) for c in casts)


def _parse_buff_field(text: str, dflt_cd: float) -> list:
    out = []
    for part in re.split(r"[,;\s]+", text or ""):
        if part.strip():
            out.append(_one_buff(part.strip(), dflt_cd))
    return out


def save_config(cfg: FarmConfig) -> None:
    """Write the live settings back to farm.yaml (GUI-managed; comments are dropped)."""
    header = "# farm.yaml -- managed by the Project Helper console (edits here are fine too).\n"
    CFG_PATH.write_text(header + yaml.safe_dump(config_to_dict(cfg), sort_keys=False))


def config_to_dict(cfg: FarmConfig) -> dict:
    """The live settings as the farm.yaml document (what save_config writes; also the console's
    'Export YAML')."""
    def role(casts):
        out = []
        for c in casts:
            d = {"id": c.id} if c.id else {"key": f"F{c.vk - VK_F1 + 1}"}
            d["cooldown"] = c.cooldown
            if c.finish_below:
                d["finish_below"] = c.finish_below
            if c.min_target_hp:
                d["min_target_hp"] = c.min_target_hp
            if c.name:
                d["name"] = c.name
            if not c.enabled:
                d["enabled"] = False
            if c.conditions:
                d["conditions"] = c.conditions
            out.append(d)
        return out

    def buff_role(casts):
        out = []
        for c in casts:
            d = {"id": c.id} if c.id else {"key": f"F{c.vk - VK_F1 + 1}"}
            d["target"] = c.target
            d["cooldown"] = c.cooldown
            if c.name:
                d["name"] = c.name
            if not c.enabled:
                d["enabled"] = False
            if c.conditions:
                d["conditions"] = c.conditions
            out.append(d)
        return out

    def heal_role(heals):
        out = []
        for h in heals:
            d = {"id": h.id} if h.id else {"key": f"F{h.vk - VK_F1 + 1}"}
            d["cooldown"] = h.cooldown
            d["target"] = h.target
            d["at"] = h.at
            if h.name:
                d["name"] = h.name
            if not h.enabled:
                d["enabled"] = False
            if h.conditions:
                d["conditions"] = h.conditions
            out.append(d)
        return out
    data = {
        "enabled": False,
        "hp_potion_id": cfg.hp_potion_id, "hp_potion_at": cfg.hp_potion_at,
        "mp_potion_id": cfg.mp_potion_id, "mp_potion_at": cfg.mp_potion_at,
        "cp_potion_id": cfg.cp_potion_id, "cp_potion_at": cfg.cp_potion_at,
        "potion_cooldown": cfg.potion_cooldown,
        "hp_potion_on": cfg.hp_potion_on, "mp_potion_on": cfg.mp_potion_on, "cp_potion_on": cfg.cp_potion_on,
        # Item ids for soulshots/spiritshots — used only by the "out of shots" alert,
        # not by the brain (the game auto-consumes shots itself on MythicLand).
        "soulshot_ids": list(cfg.soulshot_ids),
        # System-message ids that count as a pickup for the drop tally (empty = any item-naming msg).
        "pickup_msg_ids": list(cfg.pickup_msg_ids),
        # "you have EARNED <item>" = quest item (MythicLand: 54), tallied apart from real drops (30).
        "quest_msg_ids": list(cfg.quest_msg_ids),
        # Ids of the "you do not have enough <item>" message, and which conditions stop the farm.
        "out_of_item_msg_ids": list(cfg.out_of_item_msg_ids),
        "stop_on": list(cfg.stop_on),
        # death handler / session limits / player watch / target priority (see FarmConfig)
        "on_death": cfg.on_death, "death_wait": cfg.death_wait,
        "session_minutes": cfg.session_minutes, "stop_at_level": cfg.stop_at_level,
        "after_stop": cfg.after_stop, "after_stop_delay": cfg.after_stop_delay,
        "break_every_min": cfg.break_every_min, "break_minutes": cfg.break_minutes,
        "player_watch": cfg.player_watch, "player_names": list(cfg.player_names),
        "player_range": cfg.player_range, "player_action": cfg.player_action,
        "escape_item_id": cfg.escape_item_id,
        "priority_npc_ids": list(cfg.priority_npc_ids), "strict_nearest": cfg.strict_nearest,
        # Patrol route: [[x, y], ...] captured from the console, walked as a loop when `patrol`.
        "waypoints": [waypoint_xy(p) for p in cfg.waypoints],
        "patrol": cfg.patrol,
        "buff_items": [{"id": b.id, "interval": b.interval, "enabled": b.enabled}
                       for b in cfg.buff_items],
        "emergency_items": [{"id": e.id, "at": e.at, "cooldown": e.cooldown, "stop": getattr(e, "stop", False)}
                            for e in cfg.emergency_items],
        "cures": [{"effect_id": c.effect_id, "category": getattr(c, "category", ""), "kind": c.kind, "id": c.id,
                   "who": c.who, "cooldown": c.cooldown, "enabled": c.enabled} for c in cfg.cures],
        "interrupt_on": dict(cfg.interrupt_on),
        "rules": [{"on": r.enabled, "when": r.when, "kind": r.kind, "id": r.id, "cmd": r.cmd,
                   "cd": r.cooldown} for r in cfg.rules],
        "keys": {"attack": role(cfg.attack_keys), "debuff": role(cfg.debuff_keys),
                 "buff": buff_role(cfg.buff_keys), "toggle": role(cfg.toggle_keys), "heal": heal_role(cfg.heal_keys),
                 "rest_heal": heal_role(cfg.rest_heals)},
        "use_melee": cfg.use_melee, "player_attack": cfg.player_attack,
        "pole_mode": bool(getattr(cfg, "pole_mode", False)), "pole_radius": cfg.pole_radius,
        "pole_angle": cfg.pole_angle, "pole_min_targets": cfg.pole_min_targets,
        "pole_backstep": cfg.pole_backstep, "pole_gather_s": cfg.pole_gather_s,
        "pole_step_every": cfg.pole_step_every,
        "attack_key_period": cfg.attack_key_period,
        "min_skill_period": cfg.min_skill_period,
        "hand_delay": [float(x) for x in cfg.hand_delay],
        "debug_map": bool(getattr(cfg, "debug_map", False)),
        "herbs": cfg.herbs, "herb_range": cfg.herb_range, "rest_mp_at": cfg.rest_mp_at, "rest_mp_to": cfg.rest_mp_to,
        "rest_mp_party": bool(getattr(cfg, "rest_mp_party", True)),
        "spoil_festival_id": cfg.spoil_festival_id, "spoil_festival_min": cfg.spoil_festival_min,
        "sweep_all": cfg.sweep_all, "sweep_all_range": cfg.sweep_all_range, "sweep_each": cfg.sweep_each,
        "spoil_mode": cfg.spoil_mode,
        "assist_sweep": cfg.assist_sweep, "assist_sweep_walk": cfg.assist_sweep_walk,
        "assist_sweep_range": cfg.assist_sweep_range, "assist_loot": cfg.assist_loot,
        "assist_buffs": cfg.assist_buffs, "assist_summon": cfg.assist_summon, "assist_cures": cfg.assist_cures,
        "assist_idle_after": cfg.assist_idle_after, "assist_key_toggle": cfg.assist_key_toggle,
        "assist_key_sweep": cfg.assist_key_sweep,
        "attack_only_hostile": cfg.attack_only_hostile,
        "avoid_raidbosses": cfg.avoid_raidbosses, "avoid_chests": cfg.avoid_chests,
        "exclude_npc_ids": list(cfg.exclude_npc_ids),
        "loot_skip_ids": [int(x) for x in (getattr(cfg, "loot_skip_ids", None) or [])],
        "defend_excluded": cfg.defend_excluded,
        # spoiler / corpse skills
        "spoil_id": cfg.spoil_id, "spoil_npc_ids": list(cfg.spoil_npc_ids),
        "spoil_range": cfg.spoil_range,
        "auto_sweep": cfg.auto_sweep, "sweep_id": cfg.sweep_id,
        "corpse_skills": list(cfg.corpse_skills), "corpse_timeout": cfg.corpse_timeout,
        "corpse_conditions": {int(k): list(v) for k, v in (cfg.corpse_conditions or {}).items() if v},
        "loot": cfg.loot, "loot_range": cfg.loot_range, "loot_item_tries": cfg.loot_item_tries,
        "loot_grace": cfg.loot_grace,
        "max_range": cfg.max_range, "farm_range": cfg.farm_range,
        "recenter_seconds": cfg.recenter_seconds, "stuck_seconds": cfg.stuck_seconds,
        "summon_stuck_seconds": cfg.summon_stuck_seconds,
        "combat_hold": cfg.combat_hold, "add_range": cfg.add_range, "approach": cfg.approach,
        "follow_summon": cfg.follow_summon, "follow_distance": cfg.follow_distance,
        "follow_engage_range": cfg.follow_engage_range,
        "max_z_diff": cfg.max_z_diff,
        "use_geodata": cfg.use_geodata, "geodata_source": cfg.geodata_source,
        # fishing mode (see FarmConfig): stand at the water with rod + bait, play the minigame,
        # defend against what bites back, resume
        "mode": cfg.mode, "fish_skill_id": cfg.fish_skill_id, "pump_skill_id": cfg.pump_skill_id,
        "reel_skill_id": cfg.reel_skill_id, "fish_engage_range": cfg.fish_engage_range,
        "fish_recast_delay": cfg.fish_recast_delay, "fish_shot_id": cfg.fish_shot_id,
        "fish_react_ms": cfg.fish_react_ms, "fish_mistake_pct": cfg.fish_mistake_pct,
        "heal_at": cfg.heal_at, "heal_self": cfg.heal_self,
        "buff_interval": cfg.buff_interval, "buff_refresh_at": cfg.buff_refresh_at,
        "buff_cast_time": cfg.buff_cast_time, "buff_min_mp": cfg.buff_min_mp,
        "tick": cfg.tick, "jitter": cfg.jitter,
        # max consecutive survival actions (potions/heals/items/upkeep/summon heal) before the fight
        # loop must get a turn -- the heal-loop death fix. 0 = uncapped (old behaviour).
        "care_max_streak": cfg.care_max_streak,
        # summon subsystem (its own block; empty dict if the cfg carries no summon config)
        "summon": _summon_to_dict(getattr(cfg, "summon_cfg", None)),
        "party": _party_to_dict(getattr(cfg, "party_cfg", None)),
    }
    # EVERY FIELD SURVIVES A SAVE. Whatever the explicit mapping above does not write (a field
    # added later, a legacy one) is written as plain data: a field that is loaded but never saved is
    # silently reset by the next Apply -- cast_hold and the legacy buff list were (review 2026-09-26).
    import dataclasses as _dc

    def plain(v):
        if _dc.is_dataclass(v) and not isinstance(v, type):
            return {f.name: plain(getattr(v, f.name)) for f in _dc.fields(v) if not f.name.startswith("_")}
        if isinstance(v, (list, tuple)):
            return [plain(x) for x in v]
        if isinstance(v, dict):
            return {k: plain(x) for k, x in v.items()}
        return v

    written_elsewhere = {"attack_keys", "debuff_keys", "buff_keys", "toggle_keys", "heal_keys", "rest_heals",
                         "summon_cfg", "party_cfg"}
    for f in _dc.fields(cfg):
        if f.name not in data and f.name not in written_elsewhere and not f.name.startswith("_"):
            data[f.name] = plain(getattr(cfg, f.name))
    return data


def _fmt_dur(seconds: int) -> str:
    """Human duration for the buff/effect readout. L2 buffs last many minutes (e.g. 1200s = 20m),
    so show minutes as the headline and keep seconds only for sub-minute precision near expiry:
    <0 -> 'perm', <60s -> 'Ns', else -> 'Mm SSs'."""
    if seconds < 0:
        return "perm"
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m{seconds % 60:02d}s"


def load_config() -> FarmConfig:
    raw = {}
    if CFG_PATH.exists():
        raw = yaml.safe_load(CFG_PATH.read_text()) or {}
    return config_from_raw(raw)


def default_document() -> dict:
    """A complete farm.yaml document with every setting at its DEFAULT -- what a New profile
    starts from (a 'Save as' copied the current character's whole setup instead)."""
    return config_to_dict(config_from_raw({}))


def write_document(path, doc: dict) -> None:
    """Write a farm.yaml-shaped document to `path` (a profile file)."""
    header = "# farm.yaml -- managed by the Project Helper console (edits here are fine too).\n"
    Path(path).write_text(header + yaml.safe_dump(doc, sort_keys=False))


def config_from_raw(raw: dict) -> FarmConfig:
    """Parse a farm.yaml document (dict) into the live FarmConfig (+ summon / party configs)."""
    raw = dict(raw or {})
    skills =[Skill(**s) for s in raw.pop("skills", []) or []]
    buffs = [Skill(**b) for b in raw.pop("buffs", []) or []]

    # hotkey-bar roles: keys: {attack: [...], debuff: [...], buff: [...], heal: [...]}
    keys = raw.pop("keys", {}) or {}
    buff_interval = float(raw.get("buff_interval", 180.0))
    attack_keys = _casts(keys.get("attack"), default_cooldown=0.0)
    debuff_keys = _casts(keys.get("debuff"), default_cooldown=0.0)
    buff_keys = _buffs(keys.get("buff"), buff_interval)
    toggle_keys = _casts(keys.get("toggle"), default_cooldown=0.0)
    # heals carry their own target mode + HP tier (#16); defaults come from the config-wide
    # heal_self / heal_at for any entry that omits them.
    heal_self = bool(raw.get("heal_self", True))
    heal_at = _frac(raw.get("heal_at", 0.5))
    heal_keys = _heals(keys.get("heal"), 3.0, 0 if heal_self else 1, heal_at)
    rest_heals = _heals(keys.get("rest_heal"), 3.0, 0, heal_at)

    # The summon subsystem lives in its own farm.yaml `summon:` block and its own config object,
    # attached to cfg so the one settings object still round-trips the whole file. It is a plain
    # runtime attribute (not a FarmConfig field) on purpose -- keeps the brain module decoupled
    # from l2bot.summon.
    summon_raw = raw.pop("summon", {}) or {}
    party_raw = raw.pop("party", {}) or {}
    buff_items = _buff_items_from_raw(raw.pop("buff_items", []))
    emergency_items = _emergency_from_raw(raw.pop("emergency_items", []))
    cures = _cures_from_raw(raw.pop("cures", []))
    rules = _rules_from_raw(raw.pop("rules", []))

    known = set(FarmConfig.__dataclass_fields__)
    cfg = FarmConfig(
        **{k: v for k, v in raw.items() if k in known},
        skills=skills, buffs=buffs,
        attack_keys=attack_keys, debuff_keys=debuff_keys,
        buff_keys=buff_keys, toggle_keys=toggle_keys, heal_keys=heal_keys, rest_heals=rest_heals,
        buff_items=buff_items, emergency_items=emergency_items, rules=rules, cures=cures,
    )
    cfg.summon_cfg = _summon_from_raw(summon_raw)
    cfg.party_cfg = _party_from_raw(party_raw)
    if getattr(cfg, "mode", "farm") == "party":
        cfg.party_cfg.enabled = True       # the mode is the switch; the flag only mirrors it
    # normalise patrol points here, once, so the brain / design / save never meet the dict form
    cfg.waypoints = [waypoint_xy(p) for p in (cfg.waypoints or [])]
    cfg.player_names = [str(x) for x in (cfg.player_names or []) if str(x).strip()]
    cfg.priority_npc_ids = [int(x) for x in (cfg.priority_npc_ids or [])]
    return cfg


def _buff_items_from_raw(spec) -> list:
    """Parse farm.yaml `buff_items` -> list[BuffItem]. Each entry is an int (item id, default
    interval) or {id: N, interval: seconds, name: str}. Entries with no id are dropped."""
    out = []
    for s in spec or []:
        if isinstance(s, dict):
            out.append(BuffItem(int(s.get("id", 0) or 0), float(s.get("interval", 3300.0)),
                                str(s.get("name", "")), bool(s.get("enabled", True))))
        else:
            out.append(BuffItem(int(s)))
    return [b for b in out if b.id]


def _rules_from_raw(spec) -> list:
    """Parse farm.yaml `rules` -> list[Rule]. Each: {on, when:[conds], kind, id, cmd, cd}."""
    out = []
    for r in spec or []:
        if not isinstance(r, dict):
            continue
        out.append(Rule(enabled=bool(r.get("on", r.get("enabled", True))),
                        when=list(r.get("when", [])), kind=str(r.get("kind", "skill")),
                        id=int(r.get("id", 0) or 0), cmd=str(r.get("cmd", "")),
                        cooldown=float(r.get("cd", r.get("cooldown", 2.0)))))
    return out


def _cures_from_raw(spec) -> list:
    """Parse farm.yaml `cures` -> list[Cure]: {effect_id, kind, id, who, cooldown, enabled, name}."""
    out = []
    for s in spec or []:
        if isinstance(s, dict):
            out.append(Cure(int(s.get("effect_id", 0) or 0), str(s.get("kind", "self")), int(s.get("id", 0) or 0),
                            str(s.get("who", "me")), float(s.get("cooldown", 5.0)), str(s.get("name", "")),
                            bool(s.get("enabled", True)), str(s.get("category", "") or "")))
    return [c for c in out if c.effect_id or c.category]


def _emergency_from_raw(spec) -> list:
    """Parse farm.yaml `emergency_items` -> list[EmergencyItem]. Each entry: {id, at, cooldown, name}
    (at = HP fraction 0-1, percents accepted). Entries with no id are dropped."""
    out = []
    for s in spec or []:
        if isinstance(s, dict):
            iid = int(s.get("id", 0) or 0)
            stop = s.get("stop")
            if stop is None:                     # older farm.yaml: an escape scroll stops by default
                try:
                    from l2bot import names
                    stop = "escape" in (names.item_name(iid) or str(s.get("name", ""))).lower()
                except Exception:
                    stop = False
            out.append(EmergencyItem(iid, _frac(s.get("at", 0.3)),
                                     float(s.get("cooldown", 10.0)), str(s.get("name", "")), bool(stop)))
    return [e for e in out if e.id]


def _buff_items_text(lst) -> str:
    """Render buff items for the Settings box as 'id:intervalSeconds, ...'."""
    return ", ".join(f"{b.id}:{b.interval:g}" for b in lst)


def _parse_buff_items(text: str) -> list:
    """Parse the Settings text 'id:intervalSeconds, ...' -> list[BuffItem] (interval default 3300)."""
    out = []
    for tok in (text or "").replace(",", " ").split():
        parts = tok.split(":")
        iid = int(float(parts[0]))
        iv = float(parts[1]) if len(parts) > 1 else 3300.0
        if iid:
            out.append(BuffItem(iid, iv))
    return out


def _pet_skills(spec) -> list:
    """Parse a list of summon-cast skills. Each entry is either an int (an action id, default
    cooldown) or {action: N, cooldown: S, target: 0|1}. `target` (buffs only) 0 = auto-apply,
    1 = select the summon first. Entries with no action id are dropped."""
    out = []
    for s in spec or []:
        if isinstance(s, dict):
            out.append(PetSkill(int(s.get("action", 0) or 0), float(s.get("cooldown", 5.0)),
                                int(s.get("target", 0) or 0)))
        else:
            out.append(PetSkill(int(s), 5.0))
    return [p for p in out if p.action_id]


def _summon_from_raw(raw: dict) -> SummonConfig:
    """Build a SummonConfig from the farm.yaml `summon:` dict (all keys optional, defaults OFF)."""
    raw = raw or {}
    return SummonConfig(
        enabled=bool(raw.get("enabled", False)),
        summon_skill_id=int(raw.get("summon_skill_id", 0) or 0),
        resummon=bool(raw.get("resummon", True)),
        resummon_cooldown=float(raw.get("resummon_cooldown", 8.0)),
        resummon_cast_hold=float(raw.get("resummon_cast_hold", 4.0)),
        attack=bool(raw.get("attack", True)),
        attack_period=float(raw.get("attack_period", 3.0)),
        heal_skill_id=int(raw.get("heal_skill_id", 0) or 0),
        heal_at=_frac(raw.get("heal_at", 0.6)),
        heal_cooldown=float(raw.get("heal_cooldown", 3.0)),
        heal_emergency_at=_frac(raw.get("heal_emergency_at", 0.25)),
        recharge_action_id=int(raw.get("recharge_action_id", 0) or 0),
        recharge_at=_frac(raw.get("recharge_at", 0.5)),
        recharge_cooldown=float(raw.get("recharge_cooldown", 5.0)),
        buffs=_pet_skills(raw.get("buffs")),
        skills=_pet_skills(raw.get("skills")),
        period=float(raw.get("period", 1.0)),
    )


def _party_from_raw(raw: dict):
    from .party import PartyConfig, PartyBuff
    raw = raw or {}
    buffs = []
    for b in raw.get("buffs") or []:
        try:
            buffs.append(PartyBuff(skill_id=int(b.get("skill", 0) or 0), refresh_at=float(b.get("refresh", 30.0)),
                                   who=str(b.get("who", "all") or "all"), cooldown=float(b.get("cooldown", 8.0)),
                                   enabled=bool(b.get("on", True))))
        except (AttributeError, ValueError, TypeError):
            continue
    return PartyConfig(
        enabled=bool(raw.get("enabled", False)),
        follow=str(raw.get("follow", "leader") or "off"),
        follow_distance=int(raw.get("follow_distance", 180)),
        cast_range=int(raw.get("cast_range", 550)),
        heal_skill_id=int(raw.get("heal_skill_id", 0) or 0), heal_at=_frac(raw.get("heal_at", 0.7)),
        heal_cooldown=float(raw.get("heal_cooldown", 3.0)),
        crit_heal_skill_id=int(raw.get("crit_heal_skill_id", 0) or 0), crit_heal_at=_frac(raw.get("crit_heal_at", 0.4)),
        crit_heal_cooldown=float(raw.get("crit_heal_cooldown", 2.0)),
        res_skill_id=int(raw.get("res_skill_id", 0) or 0), res_wait=float(raw.get("res_wait", 20.0) or 20.0),
        recharge_skill_id=int(raw.get("recharge_skill_id", 0) or 0), recharge_at=_frac(raw.get("recharge_at", 0.55)),
        recharge_to=_frac(raw.get("recharge_to", 0.9)),
        recharge_who=str(raw.get("recharge_who", "all") or "all"), recharge_cooldown=float(raw.get("recharge_cooldown", 4.0)),
        buffs=[b for b in buffs if b.skill_id], cures=bool(raw.get("cures", True)),
        buff_rounds=bool(raw.get("buff_rounds", True)), round_top_up=_frac(raw.get("round_top_up", 0.5)),
        heal_in_farm=bool(raw.get("heal_in_farm", False)), recharge_keep=_frac(raw.get("recharge_keep", 0.3)),
        assist=str(raw.get("assist", "off") or "off"), assist_range=int(raw.get("assist_range", 700)),
        attack=bool(raw.get("attack", False)),
        protect=bool(raw.get("protect", True)), protect_at=_frac(raw.get("protect_at", 0.6)),
        hold_dead=bool(raw.get("hold_dead", True)), hold_dead_max=float(raw.get("hold_dead_max", 300.0) or 300.0),
        accept_from=[str(x) for x in (raw.get("accept_from") or [])],
        companions=[str(x) for x in (raw.get("companions") or [])],
    )


def _party_to_dict(pc) -> dict:
    if pc is None:
        return {}
    return {"enabled": pc.enabled, "follow": pc.follow, "follow_distance": pc.follow_distance,
            "cast_range": pc.cast_range, "heal_skill_id": pc.heal_skill_id, "heal_at": pc.heal_at,
            "heal_cooldown": pc.heal_cooldown, "recharge_skill_id": pc.recharge_skill_id, "recharge_at": pc.recharge_at,
            "crit_heal_skill_id": pc.crit_heal_skill_id, "crit_heal_at": pc.crit_heal_at,
            "crit_heal_cooldown": pc.crit_heal_cooldown,
            "res_skill_id": pc.res_skill_id, "res_wait": pc.res_wait,
            "recharge_to": pc.recharge_to,
            "recharge_who": pc.recharge_who, "recharge_cooldown": pc.recharge_cooldown,
            "buffs": [{"skill": b.skill_id, "refresh": b.refresh_at, "who": b.who, "cooldown": b.cooldown, "on": b.enabled} for b in pc.buffs],
            "buff_rounds": pc.buff_rounds, "round_top_up": pc.round_top_up, "heal_in_farm": pc.heal_in_farm, "recharge_keep": pc.recharge_keep,
            "cures": pc.cures, "assist": pc.assist, "assist_range": pc.assist_range, "attack": pc.attack,
            "protect": pc.protect, "protect_at": pc.protect_at,
            "hold_dead": pc.hold_dead, "hold_dead_max": pc.hold_dead_max,
            "accept_from": list(pc.accept_from), "companions": list(getattr(pc, "companions", []) or [])}


def _summon_to_dict(sc: SummonConfig) -> dict:
    """Serialise a SummonConfig back to the farm.yaml `summon:` shape."""
    if sc is None:
        return {}
    def sk(lst):
        return [{"action": p.action_id, "cooldown": p.cooldown, "target": p.target} for p in lst]
    return {
        "enabled": sc.enabled,
        "summon_skill_id": sc.summon_skill_id,
        "resummon": sc.resummon, "resummon_cooldown": sc.resummon_cooldown,
        "resummon_cast_hold": sc.resummon_cast_hold,
        "attack": sc.attack, "attack_period": sc.attack_period,
        "heal_skill_id": sc.heal_skill_id, "heal_at": sc.heal_at, "heal_cooldown": sc.heal_cooldown,
        "heal_emergency_at": sc.heal_emergency_at,
        "recharge_action_id": sc.recharge_action_id, "recharge_at": sc.recharge_at,
        "recharge_cooldown": sc.recharge_cooldown,
        "buffs": sk(sc.buffs), "skills": sk(sc.skills), "period": sc.period,
    }


def _pet_field_text(lst) -> str:
    """Render a PetSkill list as the Settings text 'id:cd' (or 'id:cd:target' when target is set)."""
    return ", ".join(f"{p.action_id}:{p.cooldown:g}" + (f":{p.target}" if p.target else "")
                     for p in lst)


def _parse_pet_skills(text: str) -> list:
    """Parse the Settings text 'id:cd:target, ...' back to PetSkills (cd default 5s, target default 0).
    target (buffs only): 0 = auto-apply to the summon, 1 = select the summon first (e.g. Might)."""
    out = []
    for tok in (text or "").replace(",", " ").split():
        parts = tok.split(":")
        aid = int(float(parts[0]))
        cd = float(parts[1]) if len(parts) > 1 else 5.0
        tgt = int(float(parts[2])) if len(parts) > 2 else 0
        if aid:
            out.append(PetSkill(aid, cd, tgt))
    return out


class DryFrame:
    """Wraps a SharedFrame: reads for real, logs commands instead of sending."""

    def __init__(self, real: SharedFrame):
        self._r = real
        self.pid = real.pid

    def read(self):
        return self._r.read()

    def read_radar(self):           # a read, not a command -- must be real
        return self._r.read_radar()

    def read_buffs(self):           # reads too -- pass through, don't stub
        return self._r.read_buffs()

    def read_pet(self):
        return self._r.read_pet()

    def read_inventory(self):       # reads too -- pass through
        return self._r.read_inventory()

    def read_skills(self):
        return self._r.read_skills()

    def read_chat(self, since=0):   # reads -- pass through so alerts/stats work in --dry too
        return self._r.read_chat(since)

    def read_sys(self, since=0):
        return self._r.read_sys(since)

    def read_fishing(self):         # a read -- pass through (the fishing minigame needs live state)
        return self._r.read_fishing()

    def vitals_seq(self):           # a read -- pass through (break re-entry detection)
        return self._r.vitals_seq()

    def read_aggro(self, since=0):   # a read -- pass through (who hits us / the summon)
        return self._r.read_aggro(since)

    def read_party(self):            # reads pass through; party_accept / assist are commands (stubbed)
        return self._r.read_party()

    def read_ask(self):
        return self._r.read_ask()

    def read_ask_full(self):
        return self._r.read_ask_full()

    # hotkeys (assist mode): reads pass through; the watch list is a harmless write, so it does too
    def hotkeys_available(self):
        return self._r.hotkeys_available()

    def read_hotkey(self):
        return self._r.read_hotkey()

    def player_act_ms(self):
        return self._r.player_act_ms()

    def watch_hotkeys(self, vks):
        return self._r.watch_hotkeys(vks)

    def cast_seq(self):
        return self._r.cast_seq()

    def cast_time_ms(self):         # a read -- pass through so the brain's cast-hold works in --dry
        return self._r.cast_time_ms()

    def __getattr__(self, name):
        def stub(*a, **k):
            logging.getLogger("l2bot.dry").info("WOULD %s%s", name, a)
        return stub
