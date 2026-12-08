"""No sweep: say WHY (2026-11-08). A corpse is sweepable only when the server rolled spoil items
for it, so a spoil the server CONFIRMED ('Spoil was successful', 612) can still leave a plain
corpse. The log said "spoil resisted" for those -- 3 of 7 confirmed spoils in a live watch -- and
read as "the spoiler is not sweeping". Now:
  1. confirmed spoil + plain corpse  -> "it was spoiled, but no spoil drop this time", no Sweeper;
  2. no confirmation + plain corpse  -> "the spoil did not land", no Sweeper;
  3. confirmed spoil + sweepable     -> Sweeper is cast (unchanged).
Virtual clock. Run: python test_sweep_verdict.py"""
import logging
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_festival as tf
from l2bot.shareframe import Radar, Blip, BLIP_HOSTILE

SPOIL, SWEEP = tf.SPOIL, tf.SWEEP


class DieFrame(tf.GroupFrame):
    """mobs: {obj: [x, y, npc, hp, dead]}. Our swing takes 600 HP; at 0 the mob dies, sweepable only
    when `rolled` (the server's spoil-drop roll). `confirm` = the server answers Spoil with 612."""

    def __init__(self, mobs, rolled, confirm):
        super().__init__(mobs)
        self.rolled, self.confirm, self.sys = rolled, confirm, []

    def use_skill(self, sid, name="", hold=None):
        super().use_skill(sid, name, hold)
        if sid == SPOIL and self.confirm:
            self.sys.append({"id": len(self.sys) + 1, "msg": 612, "args": []})

    def read_sys(self, since):
        return [m for m in self.sys if m["id"] > since], len(self.sys)

    def attack(self):
        self.calls.append((tf.Clock.t, "attack", None))
        m = self.mobs.get(self.target_obj)
        if m and not m[4]:
            m[3] = max(0, m[3] - 600)
            m[4] = m[3] == 0

    def read(self):
        s = super().read()
        if self.mobs.get(self.target_obj):
            s.target_max_hp = 3000
        return s

    def read_radar(self):
        b = [Blip(o, m[0], m[1], BLIP_HOSTILE, m[4], z=0, type_id=m[2], name="mob",
                  sweepable=m[4] and self.rolled) for o, m in self.mobs.items()]
        return Radar(0, 0, b, z=0)


class Grab(logging.Handler):
    def __init__(self):
        super().__init__(); self.lines = []
    def emit(self, r): self.lines.append(r.getMessage())


def fight(rolled, confirm):
    f = DieFrame({100: [40, 0, 21302, 3000, False]}, rolled, confirm)
    brain = tf.FarmBrain(f, tf.FarmConfig(enabled=True, mode="farm", loot=False, spoil_id=SPOIL,
                                          spoil_festival_id=0, sweep_id=SWEEP, auto_sweep=True, use_melee=True,
                                          player_attack=True, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                                          spoil_range=100, min_skill_period=1.0))
    brain._geo = None
    tf.brain = brain
    lg = logging.getLogger("l2bot.farm")
    g, old = Grab(), lg.level
    lg.addHandler(g); lg.setLevel(logging.INFO)       # unconfigured, INFO is dropped before any handler
    try:
        tf.run(f, 25.0)
    finally:
        lg.removeHandler(g); lg.setLevel(old)
    assert f.mobs[100][4], "the mob never died -- the scene is broken"
    assert tf.casts(f, SPOIL), "no Spoil was cast -- the scene is broken"
    return f, [l for l in g.lines if "sweep" in l]


def test_confirmed_spoil_without_drop_says_so():
    f, lines = fight(rolled=False, confirm=True)
    assert not tf.casts(f, SWEEP), "Sweeper cast on a corpse with nothing to sweep"
    assert any("it was spoiled, but no spoil drop" in l for l in lines), lines
    print("PASS: a confirmed spoil on a plain corpse says 'spoiled, but no spoil drop'")


def test_unconfirmed_spoil_says_it_did_not_land():
    f, lines = fight(rolled=False, confirm=False)
    assert not tf.casts(f, SWEEP), "Sweeper cast on a corpse with nothing to sweep"
    assert any("the spoil did not land" in l for l in lines), lines
    print("PASS: no 612 and a plain corpse says 'the spoil did not land'")


def test_sweepable_corpse_is_swept():
    f, lines = fight(rolled=True, confirm=True)
    assert tf.casts(f, SWEEP), f"a sweepable corpse was not swept: {lines}"
    assert not any("no sweep" in l for l in lines), lines
    print("PASS: a sweepable corpse still gets Sweeper")


if __name__ == "__main__":
    real = tf.fb.time.monotonic
    tf.fb.time.monotonic = lambda: tf.Clock.t
    tf.fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_confirmed_spoil_without_drop_says_so, test_unconfirmed_spoil_says_it_did_not_land,
                  test_sweepable_corpse_is_swept):
            tf.Clock.t = 1000.0
            t()
    finally:
        tf.fb.time.monotonic = real
    print("\nALL PASS")
