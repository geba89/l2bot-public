"""Assist mode: the player drives, the bot fills the pauses. Virtual clock. Run: python test_assist.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_HOSTILE, BLIP_ITEM
from l2bot.summon import SummonController, SummonConfig

ME, MOB, C1, C2, C3, ITEM, PET = 42, 100, 201, 202, 203, 300, 77


class Clock:
    t = 1000.0


class AssistFrame:
    def __init__(self):
        self.calls = []; self.x, self.y = 5, 5; self.target_obj = 0; self.target_dead = False
        self.hp = 3000; self.mob_hp = 3000
        self.corpses = {}                 # obj -> (x, y, sweepable)
        self.items = []
        self.aggro = []; self.total = 0
        self.hold_until = 0.0; self._seq = 0; self._pending = 0; self._cast_default_hold = 1.4
        self.hk = [0, 0, 0]; self.watched = None; self.act_ms = 0
        self.pet = None
        self.dest = None; self.arrive_at = None

    def step(self):
        if self.arrive_at is not None and Clock.t >= self.arrive_at:
            self.x, self.y = self.dest; self.arrive_at = None

    def read(self):
        s = Snapshot()
        s.level = 51; s.cur_hp = self.hp; s.max_hp = 3000; s.cur_mp = s.max_mp = 700; s.cur_cp = s.max_cp = 1500
        s.char_name = "dwarf"; s.alive = True; s.target_obj = self.target_obj
        s.target_max_hp = s.target_cur_hp = 0; s.target_hostile = 0; s.target_name = ""; s.target_npc_id = 0
        if self.target_obj == MOB:
            s.target_npc_id = 21245; s.target_level = 52; s.target_max_hp = 3000; s.target_cur_hp = self.mob_hp
            s.target_hostile = 1; s.target_name = "mob"
        elif self.target_obj in self.corpses:
            s.target_npc_id = 21245; s.target_max_hp = 3000; s.target_cur_hp = 0; s.target_hostile = 1
        elif self.target_obj == ME:
            s.target_name = "dwarf"; s.target_hostile = 0; s.target_max_hp = s.target_cur_hp = 3000; s.target_npc_id = 0
        elif self.target_obj:                                     # any other object: a live hostile
            s.target_npc_id = 21245; s.target_level = 52; s.target_max_hp = s.target_cur_hp = 3000
            s.target_hostile = 1; s.target_name = "mob"
        return s

    def read_radar(self):
        blips = [Blip(MOB, 200, 0, BLIP_HOSTILE, False, z=0, type_id=21245, name="mob")]
        for o, (x, y, sw) in self.corpses.items():
            b = Blip(o, x, y, BLIP_HOSTILE, True, z=0, type_id=21245, name="mob", sweepable=sw); blips.append(b)
        for o in self.items:
            blips.append(Blip(o, 30, 30, BLIP_ITEM, False, z=0, type_id=57, name="Adena"))
        return Radar(self.x, self.y, blips, z=0)

    def read_pet(self): return self.pet
    def read_buffs(self): return []
    def read_aggro(self, since): new = self.aggro[since:]; return (new, self.total, ME)
    def read_skills(self): return [{"id": 42, "level": 1, "passive": False, "disabled": False}]
    def read_inventory(self): return []
    def cast_seq(self):
        if self._pending: self._seq += 1; self._pending = 0
        return self._seq
    def cast_time_ms(self): return 500
    def hold_cast(self, seconds, exact=False): self.hold_until = Clock.t + seconds if exact else max(self.hold_until, Clock.t + seconds)
    def is_casting(self, now=None): return Clock.t < self.hold_until
    # hotkeys / player input
    def hotkeys_available(self): return True
    def watch_hotkeys(self, vks): self.watched = tuple(vks)
    def read_hotkey(self): return tuple(self.hk)
    def player_act_ms(self): return self.act_ms
    # commands
    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid)); self.hold_cast(self._cast_default_hold if hold is None else hold); self._pending = 1
        if sid == 42 and self.target_obj in self.corpses:
            x, y, _ = self.corpses[self.target_obj]; self.corpses[self.target_obj] = (x, y, False)   # swept: no glow
    def target_object(self, o): self.calls.append((Clock.t, "target_object", o)); self.target_obj = o
    def target_self(self): self.calls.append((Clock.t, "target_self", None)); self.target_obj = ME
    def untarget(self): self.calls.append((Clock.t, "untarget", None)); self.target_obj = 0
    def attack(self): self.calls.append((Clock.t, "attack", None))
    def pet_attack(self): self.calls.append((Clock.t, "pet_attack", None))
    def use_item(self, i, name=""): self.calls.append((Clock.t, "use_item", i))
    def pickup(self): self.calls.append((Clock.t, "pickup", None)); self.items.clear()
    def move_to(self, x, y):
        self.calls.append((Clock.t, "move_to", (x, y)))
        d = ((x - self.x) ** 2 + (y - self.y) ** 2) ** 0.5
        self.dest, self.arrive_at = (x, y), Clock.t + d / 120.0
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
    cfg = FarmConfig(enabled=True, mode="assist", loot=True, loot_range=900, sweep_id=42, spoil_id=254, use_melee=True,
                     player_attack=True, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), hp_potion_id=1061,
                     hp_potion_at=0.5, hp_potion_on=True, **over)
    f = AssistFrame(); brain = FarmBrain(f, cfg); brain._geo = None
    return f


def kinds(f, *names): return [c for c in f.calls if c[1] in names]


def test_nothing_while_fighting_but_potions():
    f = setup()
    f.corpses = {C1: (40, 0, True)}
    f.target_obj = MOB; f.mob_hp = 2500
    brain._swing_at = Clock.t                                 # we are fighting it (a swing just landed)
    run(f, 1.0)
    f.aggro.append((ME, MOB, 0)); f.total += 1                # another swing
    run(f, 2.0)
    assert not kinds(f, "target_object", "use_skill", "move_to", "pickup"), f.calls
    assert not kinds(f, "attack"), "assist must never click attack"
    f.hp = 1200                                               # 40%: a potion is allowed mid-fight
    run(f, 1.0)
    assert ("use_item", 1061) in [(c[1], c[2]) for c in f.calls], f.calls
    print("PASS: fighting -> the bot touches nothing but the potion")


def test_sweep_sequence_then_restore():
    f = setup()
    f.corpses = {C1: (40, 0, True), C2: (80, 20, True), C3: (150, 100, False)}   # C3 not spoiled
    f.target_obj = MOB; f.mob_hp = 3000                        # a live mob selected but nothing happening
    brain._swing_at = brain._dmg_at = brain._atk_sent_at = 0.0
    run(f, 8.0)
    sweeps = [c for c in f.calls if c[1] == "use_skill" and c[2] == 42]
    sel = [c[2] for c in f.calls if c[1] == "target_object"]
    assert len(sweeps) == 2, f"swept {len(sweeps)} corpses, want 2 (C3 is not spoiled): {f.calls}"
    assert sel[:2] == [C1, C2], f"order should be nearest first: {sel}"
    assert sel[-1] == MOB and f.target_obj == MOB, f"the player's selection was not restored: {sel}, now {f.target_obj}"
    assert not kinds(f, "attack"), "no attack clicks in assist"
    print("PASS: two spoiled corpses swept nearest-first, the unspoiled one ignored, selection restored")


def test_sweep_walks_within_range_only():
    f = setup(assist_sweep_range=300)
    f.corpses = {C1: (250, 0, True), C2: (900, 0, True)}
    f.target_obj = 0
    run(f, 8.0)
    moves = [c for c in f.calls if c[1] == "move_to"]
    sweeps = [c for c in f.calls if c[1] == "use_skill" and c[2] == 42]
    assert moves and len(sweeps) == 1, (moves, sweeps)
    assert not any(c[2] == C2 for c in f.calls if c[1] == "target_object"), "walked to a corpse beyond the range"
    print("PASS: walks to the corpse in range, leaves the far one")


def test_hotkeys_toggle_and_sweep_now():
    f = setup()
    run(f, 0.5)
    assert f.watched == (0x78, 0x79, 0x7A), f.watched                 # F9, F10, F11 (rebuff)
    f.hk = [1, 0x78, 0]; run(f, 0.5)
    assert brain._assist_on is False and brain.state == "assist-off"
    f.corpses = {C1: (40, 0, True)}
    run(f, 2.0)
    assert not kinds(f, "target_object"), "acted while assist was off"
    f.hk = [2, 0x78, 0]; run(f, 0.5)
    assert brain._assist_on is True
    # sweep now while 'fighting' (a live mob selected, recent swing): the idle rule is waived
    f.target_obj = MOB; brain._swing_at = Clock.t; f.hk = [3, 0x79, 0]
    run(f, 3.0)
    assert [c for c in f.calls if c[1] == "use_skill" and c[2] == 42], "sweep now did not sweep"
    print("PASS: F9 toggles assist, F10 sweeps at once")


def test_summon_follows_my_target():
    f = setup()
    f.pet = {"obj": PET, "npc_id": 14212, "summon": 1, "level": 60, "cur_hp": 900, "max_hp": 1000, "cur_mp": 100, "max_mp": 100, "name": "Kai", "effects": []}
    brain.summon = SummonController(f, SummonConfig(enabled=True, attack=True, period=1000.0), log=lambda m: None)
    f.target_obj = MOB; f.mob_hp = 3000; brain._swing_at = Clock.t   # I engage a mob
    run(f, 1.5)
    assert kinds(f, "pet_attack"), "the summon was not sent at my target"
    assert not kinds(f, "target_object", "use_skill"), "touched my target while fighting"
    print("PASS: the summon attacks what I attack, nothing else happens mid-fight")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_nothing_while_fighting_but_potions, test_sweep_sequence_then_restore,
                  test_sweep_walks_within_range_only, test_hotkeys_toggle_and_sweep_now, test_summon_follows_my_target):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
