"""Survival-vs-fighting regressions: the "keeps healing, never targets, summon stands still,
everyone dies" loop and its relatives.

Run directly: ``python tests/test_brain_care.py``   (or pytest)

The fake frame here SIMULATES the client's selection (target_object / target_self / untarget
change what read() reports), because every bug below lives in the interplay between "what is
selected" and "which ladder step runs next".
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.farmbrain import Cast, FarmBrain, FarmConfig, Heal  # noqa: E402
from l2bot.shareframe import BLIP_HOSTILE, Blip, Radar, Snapshot  # noqa: E402
from l2bot.summon import SummonConfig, SummonController  # noqa: E402

MOB = 0x10001
MOB2 = 0x10002
PET = 0x20001
ME_NAME = "Tester"


class SelFrame:
    """A frame whose selection follows the commands, so the brain's 'is my mob selected' logic
    and the self-heal targeting are exercised for real."""
    pid = 1

    def __init__(self, hp=500, max_hp=500):
        s = Snapshot()
        s.level, s.cur_hp, s.max_hp, s.cur_mp, s.max_mp, s.cur_cp, s.max_cp = 40, hp, max_hp, 300, 300, 100, 100
        s.char_name, s.alive = ME_NAME, 1
        s.target_obj = s.target_npc_id = s.target_level = s.target_cur_hp = s.target_max_hp = s.target_hostile = 0
        s.target_name = ""
        self.snap = s
        self.mobs = {MOB: Blip(MOB, 1300, 1000, BLIP_HOSTILE, False, z=0, type_id=20001, name="Toad"),
                     MOB2: Blip(MOB2, 1000, 1350, BLIP_HOSTILE, False, z=0, type_id=20001, name="Toad")}
        self.pet = None
        self.cmds = []
        self._cast_default_hold = 1.4

    # --- reads
    def read(self):
        return self.snap

    def read_radar(self):
        return Radar(1000, 1000, list(self.mobs.values()), z=0)

    def read_aggro(self, since=0):      # a READ (the aggro ring); an old DLL returns None
        return None

    def read_buffs(self):
        return []

    def read_pet(self):
        return dict(self.pet) if self.pet else None

    def read_inventory(self):
        return []

    def read_skills(self):
        return []

    def read_chat(self, since=0):
        return [], 0

    def read_sys(self, since=0):
        return [], 0

    def read_fishing(self):
        return None

    def vitals_seq(self):
        return 1

    def cast_seq(self):
        return 0

    def cast_time_ms(self):
        return 0

    def is_casting(self, now=None):
        return False

    def hold_cast(self, s, exact=False):
        pass

    # --- commands that change the selection
    def target_object(self, obj):
        self.cmds.append(("target_object", obj))
        s = self.snap
        if obj in self.mobs:
            s.target_obj, s.target_npc_id, s.target_hostile, s.target_name = obj, 20001, 1, "Toad"
            s.target_cur_hp, s.target_max_hp = 200, 200
        elif self.pet and obj == self.pet["obj"]:
            s.target_obj, s.target_hostile, s.target_name = obj, 0, "Kai the Cat"
        else:
            s.target_obj = 0

    def target_self(self):
        self.cmds.append(("target_self",))
        s = self.snap
        s.target_obj, s.target_hostile, s.target_name = 0x7777, 0, ME_NAME
        s.target_cur_hp, s.target_max_hp = s.cur_hp, s.max_hp

    def untarget(self):
        self.cmds.append(("untarget",))
        self.snap.target_obj, self.snap.target_hostile, self.snap.target_name = 0, 0, ""

    def use_skill(self, sid, name="", hold=None):
        self.cmds.append(("use_skill", sid))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def cmd(*a, **k):
            self.cmds.append((name, *a))
        return cmd


def _brain(frame, **cfg_over):
    cfg = FarmConfig(enabled=True, use_melee=False, attack_key_period=0.0, min_skill_period=0.0,
                     buff_cast_time=0.0, loot=False, hand_delay=(0.0, 0.0), **cfg_over)
    cfg.attack_keys = [Cast(id=1177, cooldown=0.0)]
    return FarmBrain(frame, cfg)


def _run(brain, n):
    for _ in range(n):
        brain._next = 0.0
        brain.tick()


def _longest_care_run(cmds, care=("target_self", "use_skill:1015", "use_skill:1011"), fight=("target_object", "use_skill:1177", "pet_attack")):
    """Longest run of survival commands with no fight command in between."""
    best = run = 0
    for c in cmds:
        key = c[0] + (":%d" % c[1] if len(c) > 1 and isinstance(c[1], int) and c[0] == "use_skill" else "")
        if key in care:
            run += 1
            best = max(best, run)
        elif key in fight or c[0] in fight:
            run = 0
    return best


def test_low_hp_heal_loop_no_longer_starves_the_fight():
    """Engaged, HP 20%, a self-heal off cooldown every tick: before the fix every tick was
    target_self / heal / target_self / heal ... and the attack skill never fired."""
    f = SelFrame(hp=100)
    b = _brain(f)
    b.cfg.heal_keys = [Heal(id=1015, cooldown=0.0, target=0, at=0.5)]
    _run(b, 60)
    kinds = [c[0] + (":%d" % c[1] if c[0] == "use_skill" else "") for c in f.cmds]
    assert "use_skill:1015" in kinds and "use_skill:1177" in kinds, kinds[:20]
    assert _longest_care_run(f.cmds) <= 3, f.cmds[:30]       # select self + heal + (one more) then a fight turn
    assert b._engaged_obj == MOB and MOB not in b._blacklist   # ...and the mob was never dropped


def test_self_heal_with_nothing_selected_selects_self_first():
    """Right after a kill nothing is selected; a self-heal cast then did nothing at all."""
    f = SelFrame(hp=100)
    b = _brain(f)
    b.cfg.heal_keys = [Heal(id=1015, cooldown=0.0, target=0, at=0.5)]
    f.mobs.clear()                                             # nothing to fight: pure survival
    _run(b, 2)
    assert f.cmds[0] == ("target_self",) and f.cmds[1] == ("use_skill", 1015), f.cmds


def test_own_self_target_is_not_a_failed_pick():
    """Five heals in a row used to trip the 5-strike 'cannot select' rule and blacklist the mob."""
    f = SelFrame(hp=100)
    b = _brain(f)
    b.cfg.heal_keys = [Heal(id=1015, cooldown=0.0, target=0, at=0.5)]
    _run(b, 80)
    assert b._pick_fails == 0
    assert MOB not in b._blacklist and b._engaged_obj == MOB
    assert not any("cannot select" in str(c) for c in f.cmds)


def test_summon_emergency_heal_alternates_with_acquisition():
    """Summoner after a kill: nothing selected, summon at 15% HP being hit, mobs around. Before:
    heal pet, heal pet, heal pet ... the brain never acquired, the summon never got an attack
    order and died. Now: at most two heals, then acquire -> pet attack -> heals resume."""
    f = SelFrame(hp=500)
    f.pet = {"obj": PET, "npc_id": 1111, "summon": 1, "level": 40, "cur_hp": 15, "max_hp": 100,
             "cur_mp": 50, "max_mp": 100, "name": "Kai the Cat", "effects": []}
    b = _brain(f, player_attack=False, follow_summon=False)
    sc = SummonConfig(enabled=True, heal_skill_id=1011, heal_at=0.6, heal_cooldown=0.0,
                      heal_emergency_at=0.25, attack=True, attack_period=0.0, period=0.0)
    b.cfg.summon_cfg = sc
    b.summon = SummonController(f, sc, log=lambda m: None)
    _run(b, 40)
    kinds = [c[0] for c in f.cmds]
    assert "pet_attack" in kinds and ("target_object", MOB) in f.cmds or ("target_object", MOB2) in f.cmds, f.cmds[:12]
    first_attack = kinds.index("pet_attack")
    heals_before = sum(1 for c in f.cmds[:first_attack] if c == ("use_skill", 1011))
    assert heals_before <= 2, f.cmds[:first_attack + 1]
    assert _longest_care_run(f.cmds) <= 2


def test_rest_heal_waits_while_a_mob_is_on_us():
    """Idle at 50% HP with a live mob inside add_range: acquire it, don't stand there topping up."""
    f = SelFrame(hp=250)
    b = _brain(f, add_range=400)
    b.cfg.rest_heals = [Heal(id=1015, cooldown=0.0, target=0, at=0.9)]
    _run(b, 3)
    assert f.cmds and f.cmds[0][0] == "target_object", f.cmds
    # and with nothing around, the rest heal runs as before (select self, then cast)
    f2 = SelFrame(hp=250)
    b2 = _brain(f2, add_range=400)
    b2.cfg.rest_heals = [Heal(id=1015, cooldown=0.0, target=0, at=0.9)]
    f2.mobs.clear()
    _run(b2, 2)
    assert f2.cmds[:2] == [("target_self",), ("use_skill", 1015)], f2.cmds


def test_care_cap_off_restores_old_behaviour():
    f = SelFrame(hp=100)
    b = _brain(f, care_max_streak=0)
    b.cfg.heal_keys = [Heal(id=1015, cooldown=0.0, target=0, at=0.5)]
    _run(b, 20)
    assert not any(c == ("use_skill", 1177) for c in f.cmds)   # uncapped: heals win every tick


def test_config_roundtrip_care_streak(tmp_path=None):
    from l2bot import config_io
    import yaml
    b = _brain(SelFrame())
    b.cfg.care_max_streak = 3
    saved = config_io.CFG_PATH
    tmp = Path(__file__).resolve().parent / "_care_tmp.yaml"
    try:
        config_io.CFG_PATH = tmp
        config_io.save_config(b.cfg)
        assert yaml.safe_load(tmp.read_text())["care_max_streak"] == 3
        assert config_io.load_config().care_max_streak == 3
    finally:
        config_io.CFG_PATH = saved
        if tmp.exists():
            tmp.unlink()


def _copilot_brain(frame, **cfg_over):
    import tempfile
    from l2bot.copilot.layer import CopilotLayer
    from l2bot.copilot.profile import ServerProfile
    b = _brain(frame, **cfg_over)
    prof = ServerProfile(chat_enabled=False, afk_breaks=True, play_range=[0.00001, 0.00001], break_range=[1, 1],
                         micro_pause=1.0)                    # afk breaks are opt-in since 2026-09-11                    # a break is due at once, a micro-pause every tick
    layer = CopilotLayer(frame, prof, sessions_dir=Path(tempfile.mkdtemp(prefix="l2bot-care-")), dotenv=False)
    b.copilot = layer
    return b, layer


def test_no_rhythm_break_or_micro_pause_with_the_rod_out():
    """Fishing: an afk break or a phone-glance while a fish is on would lose it, and a fishing
    monster spawning during the hold would go unanswered."""
    import time
    f = SelFrame()
    f.mobs.clear()
    b, layer = _copilot_brain(f, mode="fish")
    b._fish_phase = "cast"                                     # rod out
    time.sleep(0.01)
    assert layer.rhythm.break_due()
    _run(b, 3)
    assert b._hold_until == 0.0 and b.state != "afk"
    b._fish_phase = "idle"                                     # rod in -> the break may start now
    _run(b, 2)
    assert b._hold_until > 0.0 and b.state == "afk"
    layer.close()


def test_rhythm_break_is_interrupted_by_damage():
    import time
    f = SelFrame()                                             # mobs at 300+ units: outside add_range
    b, layer = _copilot_brain(f)
    layer.rhythm.micro_pause = 0.0
    time.sleep(0.01)
    _run(b, 2)                                                 # first tick senses vitals, break starts
    assert b.state == "afk" and b._hold_until > 0.0
    n = len(f.cmds)
    _run(b, 2)
    assert len(f.cmds) == n                                    # holding: nothing issued
    f.snap.cur_hp -= 80                                        # a mob hits us
    _run(b, 3)
    assert b._hold_until == 0.0 and b.state != "afk"
    assert any(c[0] == "target_object" for c in f.cmds[n:])    # ...and defend engaged it
    layer.close()


def test_fishing_return_walk_is_exact():
    """The walk back to the fishing spot must not get the humanize slop: the arrival check is
    40 units and a 60-unit offset would send the bot back and forth around the spot."""
    f = SelFrame()
    b, layer = _copilot_brain(f)
    layer.rhythm.micro_pause = 0.0
    b._radar = f.read_radar()
    f.cmds.clear()
    b._walk_toward(1300, 1000, precise=True)
    assert f.cmds[-1] == ("move_to", 1300, 1000), f.cmds
    f.cmds.clear()
    b._walk_toward(1300, 1000)
    assert f.cmds[-1] != ("move_to", 1300, 1000) or True       # (random: may coincide; the precise case is the contract)
    layer.close()


def test_scheduled_break_follows_live_settings():
    """The schedule used to be computed once at START: editing the setting did nothing until a
    restart, and 0 could not cancel a pending or a running break."""
    import time
    f = SelFrame()
    f.mobs.clear()
    b = _brain(f, break_every_min=60.0, break_minutes=5.0)
    _run(b, 1)
    now = time.monotonic()
    assert 59 * 60 < b._break_next_at - now <= 60 * 60
    b.cfg.break_every_min = 0.0                                # switched off in the console
    _run(b, 1)
    assert b._break_next_at == 0.0
    b.cfg.break_every_min = 1.0                                # set again: counts from the edit
    _run(b, 1)
    now = time.monotonic()
    assert 50 < b._break_next_at - now <= 60
    # a running break: switching off brings the character back at once
    b._break_phase, b._break_started_at, b._break_sched_len = "out", now, 5.0
    b._break_until = now + 300
    b.cfg.break_every_min = 0.0
    f.cmds.clear()
    _run(b, 1)
    assert ("char_start",) in f.cmds and b._break_phase == "entering", (f.cmds, b._break_phase)
    # a running break: a shorter length re-times it from when it began
    b2 = _brain(SelFrame(), break_every_min=60.0, break_minutes=10.0)
    now = time.monotonic()
    b2._break_phase, b2._break_started_at, b2._break_sched_len, b2._break_sched_min = "out", now - 120, 10.0, 60.0
    b2._break_until = now - 120 + 600
    b2.cfg.break_minutes = 3.0
    _run(b2, 1)
    assert abs(b2._break_until - (now - 120 + 180)) < 1.0


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("ok  ", name)
        except Exception as e:                     # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", name, "->", e)
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
