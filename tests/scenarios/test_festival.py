"""Spoil Festival (2026-09-29):
  1. a GROUP (the three Judges of Splendor / Fire / Light, always together) gets the festival on engage;
  2. MID-FIGHT: a lone mob spoiled with plain Spoil, then two social adds run in and hit us ->
     the festival covers them (it used to look at the group only when the fight started);
  3. each skill has its OWN reuse: a festival's 10 s does not hold the next single Spoil.
Virtual clock. Run: python test_festival.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_HOSTILE

ME = 42
SPOIL, FEST, SWEEP = 254, 302, 42
REUSE = {SPOIL: 3000, FEST: 10000}
JUDGES = {21544: "Judge of Splendor", 21545: "Judge of Fire", 21546: "Judge of Light"}


class Clock:
    t = 1000.0


class GroupFrame:
    """Mobs as {obj: [x, y, npc, hp]}. Our swings hit the target; `hitters` hit us every second."""

    def __init__(self, mobs):
        self.mobs = mobs
        self.calls = []
        self.target_obj = 0
        self.aggro = []
        self.hitters = set()
        self.reuse_until = {}
        self._seq = 0
        self._last = (0, 0)
        self.hold_until = 0.0
        self._hit_at = 0.0

    def step(self):
        if Clock.t - self._hit_at >= 1.0:
            self._hit_at = Clock.t
            for o in self.hitters:
                if o in self.mobs:
                    self.aggro.append((o, ME, 0))

    def read(self):
        s = Snapshot()
        s.level = 61; s.cur_hp = s.max_hp = 3000; s.cur_mp = s.max_mp = 1000; s.cur_cp = s.max_cp = 500
        s.char_name = "dwarf"; s.alive = True
        s.target_obj = self.target_obj
        s.target_max_hp = s.target_cur_hp = 0; s.target_hostile = 0; s.target_name = ""; s.target_npc_id = 0
        m = self.mobs.get(self.target_obj)
        if m:
            s.target_npc_id = m[2]; s.target_level = 61; s.target_max_hp = 50000; s.target_cur_hp = m[3]
            s.target_hostile = 1; s.target_name = JUDGES.get(m[2], "mob")
        return s

    def read_radar(self):
        b = [Blip(o, m[0], m[1], BLIP_HOSTILE, False, z=0, type_id=m[2], name="mob") for o, m in self.mobs.items()]
        return Radar(0, 0, b, z=0)

    def read_pet(self): return None
    def read_buffs(self): return []
    def read_aggro(self, since): return (self.aggro[since:], len(self.aggro), ME)
    def read_sys(self, since): return ([], 0)
    def read_skills(self): return [{"id": SPOIL, "level": 9}, {"id": FEST, "level": 9}, {"id": SWEEP, "level": 1}]
    def cast_seq(self): return self._seq
    def cast_time_ms(self): return 400
    def cast_info(self): return self._last
    def hold_cast(self, seconds, exact=False):
        self.hold_until = Clock.t + seconds if exact else max(self.hold_until, Clock.t + seconds)
    def is_casting(self, now=None): return Clock.t < self.hold_until

    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid))
        self.hold_cast(0.5 if hold is None else hold)
        if self.reuse_until.get(sid, 0) > Clock.t or self.target_obj not in self.mobs:
            return                                        # refused: no MagicSkillUse
        self.reuse_until[sid] = Clock.t + REUSE.get(sid, 0) / 1000.0
        self._seq += 2
        self._last = (sid, REUSE.get(sid, 0))

    def attack(self):
        self.calls.append((Clock.t, "attack", None))
        m = self.mobs.get(self.target_obj)
        if m:
            m[3] = max(1, m[3] - 50)                      # a long fight: nobody dies in these tests

    def target_object(self, o):
        self.calls.append((Clock.t, "target_object", o))
        self.target_obj = o if o in self.mobs else 0

    def untarget(self): self.calls.append((Clock.t, "untarget", None)); self.target_obj = 0

    def __getattr__(self, name):
        def stub(*a, **k): self.calls.append((Clock.t, name, a))
        return stub


def run(f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(mobs, **over):
    global brain
    kw = dict(enabled=True, mode="farm", loot=False, spoil_id=SPOIL, spoil_festival_id=FEST,
              spoil_festival_min=2, sweep_id=SWEEP, auto_sweep=True, use_melee=True, player_attack=True,
              jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), spoil_range=100, min_skill_period=1.0)
    kw.update(over)
    f = GroupFrame(mobs); brain = FarmBrain(f, FarmConfig(**kw)); brain._geo = None
    return f


def casts(f, sid): return [t for t, m, a in f.calls if m == "use_skill" and a == sid]


def test_the_judges_group_gets_the_festival():
    f = setup({100: [40, 0, 21544, 50000], 101: [120, 40, 21545, 50000], 102: [110, -60, 21546, 50000]},
              spoil_npc_ids=list(JUDGES))
    run(f, 4.0)
    assert casts(f, FEST), f"no festival on a group of three: {f.calls[:12]}"
    assert not casts(f, SPOIL), "a single Spoil went first on a group"
    print("PASS: the Judges' group of three gets Spoil Festival on engage")


def test_the_judges_are_skipped_when_not_whitelisted():
    f = setup({100: [40, 0, 21544, 50000], 101: [120, 40, 21545, 50000], 102: [110, -60, 21546, 50000]},
              spoil_npc_ids=[21534, 21531])
    run(f, 4.0)
    assert not casts(f, FEST) and not casts(f, SPOIL)
    print("PASS: (the live cause) a whitelist without the Judges spoils none of them")


def test_social_adds_get_a_mid_fight_festival():
    f = setup({100: [40, 0, 21531, 50000]})               # alone at first
    run(f, 3.0)
    assert casts(f, SPOIL) and not casts(f, FEST), "a lone mob should get a plain Spoil"
    f.mobs[200] = [90, 50, 21532, 50000]                  # two social adds arrive and hit us
    f.mobs[201] = [80, -70, 21532, 50000]
    f.hitters = {200, 201}
    run(f, 4.0)
    assert casts(f, FEST), "the adds never got the festival"
    assert brain._engaged_obj == 100, "the festival should not drop the current target"
    print("PASS: two social adds mid-fight -> Spoil Festival round the target")


def test_one_add_is_left_to_a_single_spoil():
    f = setup({100: [40, 0, 21531, 50000]})
    run(f, 3.0)
    f.mobs[200] = [90, 50, 21532, 50000]; f.hitters = {200}
    run(f, 4.0)
    assert not casts(f, FEST), "one add is below festival_min (2)"
    print("PASS: a single add does not waste a festival")


def test_the_festival_reuse_does_not_hold_spoil():
    f = setup({100: [40, 0, 21544, 50000], 101: [120, 40, 21545, 50000]})
    run(f, 3.0)
    assert casts(f, FEST)
    t_fest = casts(f, FEST)[0]
    # the group is gone; a lone mob appears
    f.mobs.clear(); f.mobs[300] = [40, 0, 21531, 50000]; f.target_obj = 0
    run(f, 4.0)
    sp = [t for t in casts(f, SPOIL) if t > t_fest]
    assert sp and sp[0] - t_fest < 10.0, f"single Spoil waited out the festival's reuse: {sp}"
    print("PASS: a single Spoil %.1f s after a festival (no shared 10 s clock)" % (sp[0] - t_fest))


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_the_judges_group_gets_the_festival, test_the_judges_are_skipped_when_not_whitelisted,
                  test_social_adds_get_a_mid_fight_festival, test_one_add_is_left_to_a_single_spoil,
                  test_the_festival_reuse_does_not_hold_spoil):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
