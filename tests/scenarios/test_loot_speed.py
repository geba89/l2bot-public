"""Loot after a train: the pile is walked drop to drop by object id, an unpickable drop at our feet
is given up after three quick clicks (under 2.5 s), and assist mode gets a fresh budget for every new pile.
Virtual clock. Run: python test_loot_speed.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, BLIP_ITEM
import test_assist as ta
from test_assist import Clock


class LootFrame(ta.AssistFrame):
    """The frame's own position NEVER refreshes mid-run (as on MythicLand); a click on a drop
    walks there (120 units/s) and lifts it unless it belongs to someone else."""

    def __init__(self):
        super().__init__()
        self.drops = {}            # obj -> (x, y)
        self.foreign = set()       # drops the server refuses to give us
        self.walk = None           # (obj, done_at)
        self.picked = []
        self.stand = (0, 0)       # where the last pickup left us

    def step(self):
        super().step()
        if self.walk and Clock.t >= self.walk[1]:
            o = self.walk[0]; self.walk = None
            if o in self.drops and o not in self.foreign:
                self.picked.append(o); del self.drops[o]

    def read_radar(self):
        blips = [Blip(o, x, y, BLIP_ITEM, False, z=0, type_id=57, name="") for o, (x, y) in self.drops.items()]
        return Radar(0, 0, blips, z=0)               # stale position: always the pile's start

    def target_object(self, o):
        super().target_object(o)
        if o in self.drops:
            x, y = self.drops[o]
            # walk from where the last pickup left us (the server knows; the frame does not)
            px, py = self.stand
            d = ((x - px) ** 2 + (y - py) ** 2) ** 0.5
            self.walk = (o, Clock.t + d / 120.0 + 0.3)
            if o not in self.foreign:
                self.stand = (x, y)


def make(mode="farm"):
    f = LootFrame()
    cfg = FarmConfig(enabled=True, mode=mode, loot=True, loot_range=900, loot_item_tries=5,
                     jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0))
    b = FarmBrain(f, cfg); b._geo = None
    ta.brain = b
    return f, b


def loot_until_done(f, b, seconds):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= b._next:
            b._radar = f.read_radar()
            if not b._loot_step():
                b._wait(0.3)
        Clock.t = round(Clock.t + 0.05, 3)


def test_pile_walked_nearest_neighbour_by_object():
    f, b = make()
    # a line of drops going away from the start, plus one back near the start: from the far end
    # the nearest-from-start rule would zig-zag back; the walked route goes out and comes back once
    f.drops = {1: (40, 0), 2: (100, 0), 3: (160, 0), 4: (220, 0), 5: (280, 0), 6: (20, 30)}
    loot_until_done(f, b, 15.0)
    assert not f.drops, f"left {f.drops}"
    assert not [c for c in f.calls if c[1] == "pickup"], "used the DLL's own nearest pickup"
    assert f.picked == [6, 1, 2, 3, 4, 5], f.picked
    print("PASS: the pile is walked drop to drop, every click on the chosen drop's object")


def test_foreign_drop_at_feet_given_up_fast():
    f, b = make()
    f.drops = {1: (30, 0), 2: (60, 10)}
    f.foreign = {1}
    loot_until_done(f, b, 8.0)
    clicks = [c for c in f.calls if c[1] == "target_object" and c[2] == 1]
    # 3 clicks since 2026-11-01, but re-sent after ~0.6 s instead of ~1.7: the goal is the TIME
    # lost on a drop that will never lift (was 2 clicks, ~3.4 s; 3 x 1.7 = 5 s before that)
    assert len(clicks) == 3, clicks
    assert clicks[-1][0] - clicks[0][0] <= 2.5, f"{clicks[-1][0] - clicks[0][0]:.1f} s spent on a drop that is not ours"
    assert 2 in f.picked
    # ... and it stays left after the next kill (a ghost after a relog was walked to after EVERY kill)
    b._loot_ignore = set(); b._loot_tries = 0; b._loot_seen = 0      # what a kill resets
    n = len(clicks)
    loot_until_done(f, b, 6.0)
    assert len([c for c in f.calls if c[1] == "target_object" and c[2] == 1]) == n, "clicked the ghost again"
    print("PASS: a drop at our feet that three quick clicks did not lift is left -- also after the next kill")


def test_assist_budget_refreshes_per_pile():
    f, b = make("assist")
    for pile in range(4):                       # four trains in a row, 8 drops each
        f.drops = {100 * pile + i + 1: (20 + 25 * i, 0) for i in range(8)}
        loot_until_done(f, b, 20.0)
        assert not f.drops, f"pile {pile}: left {sorted(f.drops)} (budget spent?)"
    print("PASS: assist mode loots every new pile, the budget comes back once a pile is done")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_pile_walked_nearest_neighbour_by_object, test_foreign_drop_at_feet_given_up_fast,
                  test_assist_budget_refreshes_per_pile):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
