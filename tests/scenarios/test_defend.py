"""Defend correctness (the 2026-09-26 incident): a mob standing on us and hitting us must win over
the far mob we are nuking, over the next pick after a kill, and over an old 'cannot select' ban;
a party member's Recharge on us is not an attack. Virtual clock. Run: python test_defend.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_HOSTILE, BLIP_PLAYER

ME, FAR, BLADE, NEXT, ELDER = 42, 100, 200, 300, 900
NUKE, RECHARGE = 1235, 1013


class Clock:
    t = 1000.0


class DefendFrame:
    def __init__(self):
        self.calls = []
        self.me = (1000, 1000)
        self.mobs = {FAR: [1000, 1363], NEXT: [1000, 1954], BLADE: [1040, 1000]}   # BLADE stands on us
        self.hp = {o: 3000 for o in self.mobs}
        self.target_obj = 0
        self.aggro = []
        self.blade_hits = False
        self.elder_recharges = False
        self.hold_until = 0.0
        self._seq = 0
        self._pending = 0
        self.my_hp = 3000
        self.next_hit = 0.0
        self.hit_every = 1.8

    def step(self):
        if self.blade_hits and self.hp.get(BLADE, 0) > 0 and Clock.t >= self.next_hit:
            self.next_hit = Clock.t + self.hit_every  # the real Blade: a hit every ~1.8 s
            self.aggro.append((BLADE, ME, 0)); self.my_hp -= 100
        if self.elder_recharges:
            self.aggro.append((ELDER, ME, RECHARGE))

    def read(self):
        s = Snapshot()
        s.level = 50; s.cur_hp = self.my_hp; s.max_hp = 3000; s.cur_mp = s.max_mp = 1000; s.cur_cp = s.max_cp = 500
        s.char_name = "alice"; s.alive = True
        s.target_obj = self.target_obj
        s.target_max_hp = s.target_cur_hp = 0; s.target_hostile = 0; s.target_name = ""; s.target_npc_id = 0
        if self.target_obj in self.mobs:
            s.target_npc_id = 21524; s.target_level = 50; s.target_max_hp = 3000
            s.target_cur_hp = self.hp[self.target_obj]; s.target_hostile = 1; s.target_name = "mob"
        return s

    def read_radar(self):
        b = [Blip(o, p[0], p[1], BLIP_HOSTILE, self.hp[o] <= 0, z=0, type_id=21524, name="mob")
             for o, p in self.mobs.items()]
        b.append(Blip(ELDER, 1100, 1000, BLIP_PLAYER, False, z=0, name="bob"))
        return Radar(self.me[0], self.me[1], b, z=0)

    def read_pet(self): return None
    def read_buffs(self): return []
    def read_aggro(self, since): return (self.aggro[since:], len(self.aggro), ME)
    def read_sys(self, since): return ([], 0)
    def read_skills(self): return [{"id": NUKE, "level": 3}]
    def cast_seq(self):
        if self._pending: self._seq += 1; self._pending = 0
        return self._seq
    def cast_time_ms(self): return 800
    def cast_info(self): return (NUKE, 2000) if self._seq else (0, 0)
    def hold_cast(self, seconds, exact=False):
        self.hold_until = Clock.t + seconds if exact else max(self.hold_until, Clock.t + seconds)
    def is_casting(self, now=None): return Clock.t < self.hold_until

    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid)); self.hold_cast(0.9 if hold is None else hold)
        if self.target_obj in self.mobs and self.hp[self.target_obj] > 0:
            self._pending = 1
            self.hp[self.target_obj] = max(0, self.hp[self.target_obj] - 700)
    def target_object(self, o): self.calls.append((Clock.t, "target_object", o)); self.target_obj = o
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


def setup():
    global brain
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, use_melee=False, player_attack=True, approach=900,
                     jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=200, max_range=3000,
                     min_skill_period=1.0, attack_key_period=1.0)
    cfg.attack_keys = [Cast(id=NUKE, cooldown=1.0, name="Hydro Blast")]
    f = DefendFrame(); brain = FarmBrain(f, cfg); brain._geo = None
    return f


def selects(f): return [(round(t - 1000, 1), o) for t, m, o in f.calls if m == "target_object"]


def test_switches_from_a_far_mob_to_the_one_hitting_us():
    f = setup()
    f.mobs.pop(BLADE); f.hp.pop(BLADE)             # first only the far mob
    run(f, 2.5)
    assert brain._engaged_obj == FAR, selects(f)
    f.mobs[BLADE] = [1040, 1000]; f.hp[BLADE] = 3000; f.blade_hits = True
    t0 = Clock.t; run(f, 4.0)
    to_blade = [t for t, o in selects(f) if o == BLADE]
    assert to_blade, f"never turned to the mob standing on us and hitting: {selects(f)}"
    print("PASS: a mob standing on us beats the far mob we were nuking (switched %.1f s after it started)" % (to_blade[0] - (t0 - 1000)))


def test_after_a_kill_the_attacker_beats_the_next_pick():
    """The incident's timing: we are nuking FAR; the blade lands its first hit just BEFORE FAR dies;
    its next hit comes seconds later. The pick after the kill must be the blade (it also carries an
    old 'cannot select' ban), not the next far mob."""
    f = setup()
    f.hp[FAR] = 1400                               # two nukes
    brain._blacklist[BLADE] = Clock.t + 600
    run(f, 2.2)                                    # the first nuke has landed
    assert brain._engaged_obj == FAR and f.hp[FAR] == 700, (brain._engaged_obj, f.hp[FAR])
    f.blade_hits = True; f.hit_every = 5.0         # the first hit now, the next one only in 5 s
    run(f, 4.0)
    assert f.hp[FAR] == 0, "did not finish the far mob"
    picks = [o for _, o in selects(f)][1:]         # after the opening select of FAR
    assert picks and picks[0] == BLADE, f"after the kill it picked {picks} instead of the attacker"
    print("PASS: after a kill the living attacker wins over the next pick and over an old ban: %s" % picks)


def test_the_elders_recharge_is_not_an_attack():
    f = setup()
    f.mobs.pop(BLADE); f.hp.pop(BLADE)
    f.elder_recharges = True
    run(f, 4.0)
    assert brain._hit_at == 0.0, f"a party member's Recharge counted as a hit (_hit_at {brain._hit_at})"
    assert brain._engaged_obj in (FAR, NEXT)
    print("PASS: a party member's Recharge on us is not counted as being hit")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_switches_from_a_far_mob_to_the_one_hitting_us, test_after_a_kill_the_attacker_beats_the_next_pick,
                  test_the_elders_recharge_is_not_an_attack):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
