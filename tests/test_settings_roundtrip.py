"""Settings are never silently lost (code review 2026-09-26): an Apply of the page's whole view,
a save and a reload keep every field -- the heal cooldown, min_target_hp, F-key rows, cast_hold,
the legacy buff list; rules and party buffs keep their cooldown clocks; the mode switches resolve
to the one the user turned on; a profile load takes every field."""
import dataclasses
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from l2bot.config_io import config_to_dict, _party_from_raw
from l2bot.farmbrain import FarmConfig, Cast, Heal, Rule, Skill, VK_F1
from l2bot.party import PartyConfig, PartyBuff
from l2bot.webserver import BotWebServer


class _Brain:
    def __init__(self, cfg):
        self.cfg = cfg; self.summon = None; self.party = None; self.frame = None


def _server(cfg):
    srv = BotWebServer.__new__(BotWebServer)
    srv.brain = _Brain(cfg); srv.instance = ""; srv.copilot = None; srv.save_cb = None
    return srv


def _cfg():
    cfg = FarmConfig()
    cfg.party_cfg = PartyConfig(buffs=[PartyBuff(1204, 30, "all", 8.0)])
    cfg.attack_keys = [Cast(id=1177, cooldown=1.0, min_target_hp=0.3), Cast(vk=VK_F1 + 1, cooldown=2.0)]
    cfg.heal_keys = [Heal(id=1011, cooldown=1.0, at=0.5, target=0)]
    cfg.cast_hold = 2.5
    cfg.buffs = [Skill(id=1068, name="Might", cooldown=300.0)]
    cfg.rules = [Rule(enabled=True, when=[], kind="item", id=1539, cmd="", cooldown=30.0)]
    return cfg


def test_an_apply_of_the_whole_page_loses_nothing():
    cfg = _cfg()
    cfg.rules[0]._last = 123.0
    cfg.party_cfg.buffs[0]._last = 456.0
    cfg.attack_keys[0]._last = 789.0
    srv = _server(cfg)
    srv._config_apply({"data": srv._cfg_to_design(cfg)})     # what every Apply sends
    assert cfg.heal_keys[0].cooldown == 1.0, "the heal cooldown was reset"
    a = cfg.attack_keys
    assert any(c.id == 1177 and c.min_target_hp == 0.3 for c in a), "min_target_hp was dropped"
    assert any(not c.id and c.vk == VK_F1 + 1 for c in a), "the F-key row was dropped"
    assert next(c for c in a if c.id == 1177)._last == 789.0, "a skill's cooldown clock was reset"
    assert cfg.rules[0]._last == 123.0, "a rule's cooldown clock was reset (an item rule re-fires)"
    assert cfg.party_cfg.buffs[0]._last == 456.0, "a party buff's clock was reset"


def test_save_writes_every_field():
    cfg = _cfg()
    d = config_to_dict(cfg)
    assert d.get("cast_hold") == 2.5, "cast_hold is not saved"
    assert d.get("buffs") and d["buffs"][0]["id"] == 1068, "the legacy buff list is not saved"
    assert any(e.get("min_target_hp") == 0.3 for e in d["keys"]["attack"]), "min_target_hp is not saved"
    missing = [f.name for f in dataclasses.fields(cfg) if not f.name.startswith("_")
               and f.name not in d and f.name not in ("attack_keys", "debuff_keys", "buff_keys", "toggle_keys", "heal_keys",
                                                       "rest_heals", "summon_cfg", "party_cfg")]
    assert not missing, f"fields never saved: {missing}"


def test_toggles_survive_an_apply_a_save_and_a_reload():
    from l2bot.config_io import config_from_raw
    cond = [{"s": "my_mp", "op": "gt", "v": 30}]
    cfg = _cfg()
    cfg.toggle_keys = [Cast(id=1001, name="Soul Cry", conditions=cond), Cast(id=312, name="Vicious Stance", enabled=False)]
    cfg.toggle_keys[0]._last = 321.0
    srv = _server(cfg)
    srv._config_apply({"data": srv._cfg_to_design(cfg)})     # what every Apply sends
    a, b = cfg.toggle_keys
    assert (a.id, a.conditions, a.enabled, b.id, b.enabled) == (1001, cond, True, 312, False), "an Apply changed a toggle"
    assert a._last == 321.0, "an Apply reset a toggle's press clock: it could be pressed twice in a row"
    back = config_from_raw(config_to_dict(cfg)).toggle_keys
    assert [(k.id, k.enabled, k.conditions) for k in back] == [(1001, True, cond), (312, False, [])], back


def test_mode_switches_resolve_to_what_changed():
    for cur, send, want in (
        ("fish", {"party": True, "assist": False, "fish": True}, "party"),     # fish -> party (was undone)
        ("assist", {"party": False, "assist": True, "fish": True}, "fish"),    # assist -> fish
        ("party", {"party": True, "assist": True, "fish": False}, "assist"),   # party -> assist
        ("party", {"party": False, "assist": False, "fish": False}, "farm"),   # party off -> farm
        ("farm", {"party": False, "assist": False, "fish": False}, "farm"),
    ):
        cfg = _cfg(); cfg.mode = cur
        srv = _server(cfg)
        srv._config_apply({"data": {"party": {"on": send["party"]}, "assist": {"on": send["assist"]},
                                    "fish": {"on": send["fish"]}}})
        assert cfg.mode == want, f"{cur} with {send} -> {cfg.mode}, want {want}"


def test_a_profile_load_takes_every_field():
    cfg = _cfg(); cfg.tick = 0.1; cfg.hand_delay = (0.4, 0.7)
    fresh = _cfg(); fresh.tick = 0.25; fresh.hand_delay = (0.9, 1.1); fresh.cast_hold = 3.3
    fresh.party_cfg = PartyConfig(heal_skill_id=1217)
    srv = _server(cfg)
    live_party = cfg.party_cfg
    srv._load_into_live(fresh)
    assert cfg.tick == 0.25 and tuple(cfg.hand_delay) == (0.9, 1.1) and cfg.cast_hold == 3.3
    assert cfg.party_cfg is live_party and cfg.party_cfg.heal_skill_id == 1217, "the party block was replaced, not updated in place"


def test_map_drawings_are_saved_and_reloaded():
    """Areas and patrol points drawn on the Map tab (map_edit) survive a save and a reload."""
    from l2bot.config_io import config_from_raw
    cfg = _cfg()
    srv = _server(cfg)
    srv.brain._anchor = (1, 1)
    area = [[100, 100], [400, 100], [400, 400]]
    srv._command({"type": "map_edit", "hunt": [area, [[0, 0], [1, 1]]], "avoid": [area], "wps": [[5, 5], [9, 9]]})
    assert cfg.hunt_zones == [area], "a two-point 'area' must be dropped"
    assert cfg.avoid_zones == [area] and cfg.waypoints == [[5, 5], [9, 9]] and cfg.patrol
    back = config_from_raw(config_to_dict(cfg))
    assert back.hunt_zones == [area] and back.avoid_zones == [area] and back.waypoints == [[5, 5], [9, 9]]
    srv._command({"type": "map_edit", "wps": []})
    assert cfg.waypoints == [] and not cfg.patrol, "clearing the points ends the patrol"
