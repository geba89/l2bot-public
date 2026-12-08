"""A TRANSFORMING mob (Alliance of Splendor): hit it and it vanishes, a new object with a new npc
id takes its place. Spoil is on its reuse at that moment, the server refuses the cast -- the mob
must still be spoiled once the reuse ends, not booked as spoiled and abandoned.
Virtual clock. Run: python test_spoil_transform.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_HOSTILE

ME, FIRST, SECOND = 42, 100, 101       # the mob before and after the transform
SPOIL, SWEEP = 254, 42
REUSE_MS = 10000                        # Spoil's reuse on this server


class Clock:
    t = 1000.0


class TransformFrame:
    """The mob at (200,0). Its FIRST form transforms into the SECOND one when it first takes damage:
    the old object goes off the radar, a new object appears in its place."""

    def __init__(self):
        self.calls = []
        self.target_obj = 0
        self.obj = FIRST
        self.npc = 20952
        self.hp = 3000
        self.transformed = False
        self.spoiled = set()            # objects the SERVER accepted a Spoil on
        self.reuse_until = 0.0
        self.sys = []
        self.hold_until = 0.0
        self._seq = 0
        self.cast = None                # (skill, at) in flight

    # --- world
    def step(self):
        if self.cast is not None and Clock.t >= self.cast[1]:
            sid, _ = self.cast; self.cast = None
            if sid == SPOIL:
                self.spoiled.add(self.obj)
        if not self.transformed and self.hp < 3000:
            self.transformed = True     # first hit: it changes shape
            self.obj, self.npc, self.hp = SECOND, 20953, 3000
            if self.target_obj == FIRST:
                self.target_obj = 0     # the client loses the selection with the old object

    # --- reads
    def read(self):
        s = Snapshot()
        s.level = 58; s.cur_hp = s.max_hp = 3000; s.cur_mp = s.max_mp = 900; s.cur_cp = s.max_cp = 500
        s.char_name = "dwarf"; s.alive = True
        s.target_obj = self.target_obj
        s.target_max_hp = s.target_cur_hp = 0; s.target_hostile = 0; s.target_name = ""; s.target_npc_id = 0
        if self.target_obj == self.obj:
            s.target_npc_id = self.npc; s.target_level = 58; s.target_max_hp = 3000; s.target_cur_hp = self.hp
            s.target_hostile = 1; s.target_name = "Alliance of Splendor"
        return s

    def read_radar(self):
        b = [Blip(self.obj, 200, 0, BLIP_HOSTILE, False, z=0, type_id=self.npc, name="Alliance of Splendor")]
        return Radar(180, 0, b, z=0)

    def read_pet(self): return None
    def read_buffs(self): return []
    def read_aggro(self, since): return ([], 0, ME)
    def read_sys(self, since): return ([{"id": since + k + 1, "msg": i} for k, i in enumerate(self.sys[since:])], len(self.sys))
    def read_skills(self): return [{"id": SPOIL, "level": 6}, {"id": SWEEP, "level": 1}]
    def cast_seq(self): return self._seq
    def cast_time_ms(self): return 400
    def cast_info(self): return (SPOIL, REUSE_MS) if self._seq else (0, 0)
    def hold_cast(self, seconds, exact=False):
        self.hold_until = Clock.t + seconds if exact else max(self.hold_until, Clock.t + seconds)
    def is_casting(self, now=None): return Clock.t < self.hold_until

    # --- commands
    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid))
        self.hold_cast(0.7 if hold is None else hold)
        if sid != SPOIL:
            return
        if self.target_obj != self.obj:
            self.sys.append(144); return                  # incorrect target
        if self.reuse_until > Clock.t:
            self.sys.append(48); return                   # "S1 is being prepared for reuse" -> REFUSED
        self.reuse_until = Clock.t + REUSE_MS / 1000.0
        self._seq += 1                                    # the server took it: MagicSkillUse
        self.cast = (sid, Clock.t + 0.4)

    def attack(self):
        self.calls.append((Clock.t, "attack", None))
        if self.target_obj == self.obj:
            self.hp = max(1, self.hp - 300)               # our swings: the first one transforms it
    def target_object(self, o):
        self.calls.append((Clock.t, "target_object", o))
        self.target_obj = o if o == self.obj else 0      # a gone object cannot be selected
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


def setup(**over):
    global brain
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, spoil_id=SPOIL, sweep_id=SWEEP, auto_sweep=True,
                     use_melee=True, player_attack=True, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                     spoil_range=100, min_skill_period=1.0, **over)
    f = TransformFrame(); brain = FarmBrain(f, cfg); brain._geo = None
    return f


def spoils(f): return [t for t, m, a in f.calls if m == "use_skill" and a == SPOIL]


def test_the_second_form_is_spoiled_after_the_reuse():
    f = setup()
    run(f, 6.0)
    assert f.transformed, "the mob never transformed"
    assert FIRST in f.spoiled, "the first form was not spoiled"
    assert SECOND not in f.spoiled, "the fixture let the refused cast through"
    assert brain._spoiled is False, "the refused spoil left the mob booked as spoiled"
    run(f, 10.0)                                          # the reuse (10 s) runs out
    assert SECOND in f.spoiled, f"the transformed mob was never spoiled: casts at {spoils(f)}"
    print("PASS: the transformed mob is spoiled once the reuse ends (%d spoil casts)" % len(spoils(f)))


def test_a_refused_spoil_does_not_spam():
    f = setup()
    run(f, 16.0)
    cs = spoils(f)
    gaps = [round(b - a, 1) for a, b in zip(cs, cs[1:])]
    assert len(cs) <= 4, f"{len(cs)} spoil casts in 16 s: {cs}"
    assert all(g >= 1.5 for g in gaps), f"retried immediately: {gaps}"
    print("PASS: a refused spoil is retried, not hammered (casts %s)" % cs)


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_the_second_form_is_spoiled_after_the_reuse, test_a_refused_spoil_does_not_spam):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
