"""Partner down (2026-10-01): while the healer is dead the farmer pulls nothing new, still defends,
and farms on once they are back up (or after hold_dead_max). Virtual clock.
Run: python test_partner_down.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig
from l2bot.shareframe import Blip, BLIP_PLAYER
import test_festival as tf
from test_festival import GroupFrame, Clock, ME

ELDER = 7001


class DuoFrame(GroupFrame):
    def __init__(self, mobs):
        super().__init__(mobs)
        self.elder_hp = 0                                 # dead
    def read_party(self):
        return {"leader": ME, "loot": 0, "members": [
            {"obj": ELDER, "name": "bob", "level": 61, "cls": 30, "race": 2, "hp": self.elder_hp, "max_hp": 1300,
             "mp": 0, "max_mp": 2800, "cp": 0, "max_cp": 600, "target": 0, "effects": []}]}
    def read_radar(self):
        r = super().read_radar()
        r.blips.append(Blip(ELDER, -60, 0, BLIP_PLAYER, self.elder_hp <= 0, z=0, name="bob"))
        return r


def setup(**over):
    f = DuoFrame({100: [400, 0, 21531, 50000]})          # one passive mob 400 away
    kw = dict(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
              use_melee=True, player_attack=True, min_skill_period=1.0)
    b = FarmBrain(f, FarmConfig(**kw)); b._geo = None
    b.party = PartyController(f, PartyConfig(protect=True, **over), brain=b, log=lambda m: None)
    tf.brain = b
    return f, b


def picks(f): return [c[2] for c in f.calls if c[1] == "target_object" and c[2] in f.mobs]


def test_no_pull_while_the_healer_is_dead():
    f, b = setup()
    tf.run(f, 5.0)
    assert not picks(f), "pulled a new mob with the healer dead: %s" % picks(f)
    assert b.state == "wait-partner", b.state
    f.elder_hp = 900                                      # resurrected
    tf.run(f, 3.0)
    assert 100 in picks(f), "did not farm on after the healer got up"
    print("PASS: no pulls while the healer is dead; farming resumes when they are back up")


def test_still_defends():
    f, b = setup()
    tf.run(f, 2.0)
    f.hitters = {100}; f.mobs[100][0] = 40                # the mob walks in and hits us
    tf.run(f, 3.0)
    assert 100 in picks(f), "did not defend while holding for the partner"
    print("PASS: a mob hitting us is still fought during the hold")


def test_off_and_timeout():
    f, b = setup(hold_dead=False)
    tf.run(f, 3.0)
    assert 100 in picks(f), "hold_dead off must farm on"
    f, b = setup(hold_dead_max=4.0)
    tf.run(f, 3.0)
    assert not picks(f)
    tf.run(f, 3.0)
    assert 100 in picks(f), "did not farm on after hold_dead_max"
    print("PASS: switch off = farm on; the hold ends after hold_dead_max")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_no_pull_while_the_healer_is_dead, test_still_defends, test_off_and_timeout):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
