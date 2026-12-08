"""Fight cadence for a melee char (spoiler): select -> spoil after a hand's delay (0.4-0.7 s) ->
attack the moment the spoil lands -> then NO attack re-clicks while our own swings keep coming
(the client auto-attacks; a person clicks once) -> an immediate click when a stun/sleep on us
ends -> a fast re-click (<=1.5 s) when swings stop while something is hitting us -> a lazy one
(~3 s) when calm. Older DLL (no own swings published): the target's HP dropping is the signal.
Virtual clock. Run: python test_attack_clicks.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, Snapshot, Buff, BLIP_HOSTILE

ME, MOB, MOB2, MOB3 = 42, 100, 101, 102
SPOIL, STUN = 254, 4072          # 4072 = monster Shock (debuffs.json: stun)


class Clock:
    t = 1000.0


class FightFrame:
    def __init__(self, publish_swings=True):
        self.calls = []
        self.target_obj = 0
        self.mob_hp = 3000
        self.effects = []
        self.auto_attacking = False       # the client's auto-attack loop is running
        self.publish_swings = publish_swings
        self._next_swing = 0.0
        self.aggro = []; self.total = 0
        self.hold_until = 0.0; self._seq = 0; self._pending = 0
        self._cast_default_hold = 1.4
        self.hitters = []                 # mobs hitting ME right now

    # --- world simulation, advanced by run()
    def step(self):
        if self.auto_attacking and Clock.t >= self._next_swing:
            self._next_swing = Clock.t + 1.5
            self.mob_hp = max(1, self.mob_hp - 80)
            if self.publish_swings:
                self.aggro.append((ME, MOB, 0)); self.total += 1
        for h in self.hitters:
            self.aggro.append((h, ME, 0)); self.total += 1

    # --- reads
    def read(self):
        s = Snapshot()
        s.level = 51; s.cur_hp = s.max_hp = 3000; s.cur_mp = s.max_mp = 700; s.cur_cp = s.max_cp = 1500
        s.char_name = "dwarf"; s.alive = True
        s.target_obj = self.target_obj
        s.target_max_hp = s.target_cur_hp = 0; s.target_hostile = 0; s.target_name = ""; s.target_npc_id = 0
        if self.target_obj == MOB:
            s.target_npc_id = 21245; s.target_level = 52; s.target_max_hp = 3000; s.target_cur_hp = self.mob_hp
            s.target_hostile = 1; s.target_name = "mob"
        return s

    def read_radar(self):
        blips = [Blip(MOB, 40, 0, BLIP_HOSTILE, False, z=0, type_id=21245, name="mob"),
                 Blip(MOB2, 60, 30, BLIP_HOSTILE, False, z=0, type_id=21245, name="mob"),
                 Blip(MOB3, 60, -30, BLIP_HOSTILE, False, z=0, type_id=21245, name="mob")]
        return Radar(0, 0, blips, z=0)

    def read_pet(self): return None
    def read_buffs(self): return list(self.effects)
    def read_aggro(self, since):
        new = self.aggro[since:]; return (new, self.total, ME)
    def cast_seq(self):
        if self._pending: self._seq += 1; self._pending = 0
        return self._seq
    def cast_time_ms(self): return 1200
    def hold_cast(self, seconds, exact=False):
        self.hold_until = Clock.t + seconds if exact else max(self.hold_until, Clock.t + seconds)
    def is_casting(self, now=None): return Clock.t < self.hold_until

    # --- commands
    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid)); self.hold_cast(self._cast_default_hold if hold is None else hold)
        self._pending = 1
    def target_object(self, o): self.calls.append((Clock.t, "target_object", o)); self.target_obj = o
    def attack(self):
        self.calls.append((Clock.t, "attack", None))
        if not any(b.skill_id == STUN for b in self.effects):
            self.auto_attacking = True; self._next_swing = Clock.t + 0.3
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


def setup(publish_swings=True):
    global brain
    cfg = FarmConfig(enabled=True, loot=False, spoil_id=SPOIL, use_melee=True, player_attack=True,
                     min_skill_period=2.0, attack_key_period=2.0, jitter=0.0, farm_range=0, spoil_range=100)
    f = FightFrame(publish_swings)
    brain = FarmBrain(f, cfg)
    return f


def attacks(f, t0, t1):
    return [t for t, m, a in f.calls if m == "attack" and t0 <= t < t1]


def test_open_fight_then_no_spam():
    f = setup()
    run(f, 12.0)
    tgt = next(t for t, m, a in f.calls if m == "target_object")
    spoil = next(t for t, m, a in f.calls if m == "use_skill" and a == SPOIL)
    first = attacks(f, 0, 1e9)[0]
    print(f"  select -> spoil {spoil - tgt:.2f}s, spoil -> attack {first - spoil:.2f}s")
    assert 0.4 <= spoil - tgt <= 1.0, f"spoil {spoil - tgt:.2f}s after the selection (want a hand's 0.4-0.7 s)"
    assert 1.2 <= first - spoil <= 1.9, f"attack {first - spoil:.2f}s after the spoil (cast 1.2 s + margin; was 2 s+)"
    later = attacks(f, first + 0.01, 1e9)
    assert not later, f"{len(later)} attack re-clicks while our swings kept landing: {later}"
    print("PASS: one attack click per engage while the auto-attack is running")


def test_stun_then_click():
    f = setup()
    run(f, 6.0)
    n0 = len(attacks(f, 0, 1e9))
    f.effects = [Buff(STUN, 1, 4)]; f.auto_attacking = False       # stunned: swings stop
    t_stun = Clock.t; run(f, 4.0)
    during = attacks(f, t_stun, Clock.t)
    assert len(during) <= 1, f"{len(during)} clicks during the stun"
    f.effects = []; t_end = Clock.t
    run(f, 2.0)
    after = attacks(f, t_end, Clock.t)
    assert after and after[0] - t_end <= 0.35, f"first click {after[0] - t_end if after else None}s after the stun ended"
    print("PASS: no clicking into a stun, an immediate click when it ends")


def test_pressed_reclick_fast_calm_reclick_lazy():
    f = setup()
    run(f, 6.0)
    # swings stop (knocked back / target out of reach) while TWO mobs hit us -> fast re-click
    f.auto_attacking = False; f.hitters = [MOB2, MOB3]; t0 = Clock.t
    run(f, 3.0)
    a = attacks(f, t0, Clock.t)
    assert a and a[0] - t0 <= 1.7, f"under attack: re-click after {a[0] - t0 if a else None}s (want <= 1.5 s)"
    # calm: swings stop, nothing hits us -> lazy re-click, but not immediate
    f.hitters = []; brain._dmg_at = 0.0; brain._hits_on.clear()
    run(f, 8.0)                            # let the fast rule drain and swings resume
    f.auto_attacking = False; t1 = Clock.t
    run(f, 4.5)
    b = attacks(f, t1 + 0.01, Clock.t)
    assert b and 2.4 <= b[0] - t1 <= 3.5, f"calm: re-click after {b[0] - t1 if b else None}s (want ~3 s)"
    print("PASS: swings stop -> re-click within 1.5 s under attack, ~3 s when calm")


def test_old_dll_hp_fallback():
    f = setup(publish_swings=False)        # no own-swing entries: the target's HP is the signal
    run(f, 12.0)
    first = attacks(f, 0, 1e9)[0]
    assert not attacks(f, first + 0.01, 1e9), "HP was dropping -> no re-click expected"
    f.auto_attacking = False; t0 = Clock.t
    run(f, 4.5)
    a = attacks(f, t0, Clock.t)
    assert a and 2.4 <= a[0] - t0 <= 3.5, f"HP stuck: re-click after {a[0] - t0 if a else None}s"
    print("PASS: without own-swing data the target's HP standing still triggers the re-click")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2       # deterministic 'human' spread
    try:
        for t in (test_open_fight_then_no_spam, test_stun_then_click,
                  test_pressed_reclick_fast_calm_reclick_lazy, test_old_dll_hp_fallback):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
