"""Resting at a safe spot (2026-10-27): a spellsinger + elven elder run dry where no herbs drop.
The farmer walks to cfg.rest_spot when its own MP (no recharger with MP) or the elder's is under
rest_mp_at, sits until both are back at rest_mp_to, walks back; the elder (party mode) sits while
its leader rests and stands up the moment someone needs a heal. Virtual clock.
Run: python test_rest_spot.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_PLAYER
import test_festival as tf
from test_festival import GroupFrame, Clock, ME

ELDER, SINGER = 7001, 7003
START, SPOT = (10000, 5000), (12000, 5000)       # (0, 0) reads as "position unknown"


class TripFrame(GroupFrame):
    """Walks at 150 units/s to the last move_to; MP comes back only while sitting (fast, for the
    test); the elder stands 60 units behind us with its own MP."""

    def __init__(self):
        super().__init__({})
        self.x, self.y = START
        self.dest = None
        self.mp = 1000
        self.sitting = False
        self.elder_mp = 2800
        self.elder_hp = 1300

    def step(self):
        super().step()
        if self.dest is not None:
            dx, dy = self.dest[0] - self.x, self.dest[1] - self.y
            d = (dx * dx + dy * dy) ** 0.5
            if d <= 15:
                self.x, self.y = self.dest; self.dest = None
            else:
                self.x += dx / d * 15; self.y += dy / d * 15
        if self.sitting:
            self.mp = min(1000, self.mp + 5)               # 50 MP/s sitting
            self.elder_mp = min(2800, self.elder_mp + 14)

    def read(self):
        s = super().read()
        s.cur_mp = self.mp
        return s

    def read_radar(self):
        return Radar(int(self.x), int(self.y),
                     [Blip(ELDER, int(self.x) - 60, int(self.y), BLIP_PLAYER, False, z=0, name="bob")], z=0)

    def read_party(self):
        return {"leader": ME, "loot": 0, "members": [
            {"obj": ELDER, "name": "bob", "level": 61, "cls": 30, "race": 1, "hp": self.elder_hp, "max_hp": 1300,
             "mp": self.elder_mp, "max_mp": 2800, "cp": 0, "max_cp": 600, "target": 0, "effects": []}]}

    def move_to(self, x, y):
        self.calls.append((Clock.t, "move_to", (x, y))); self.dest = (x, y)

    def sit(self):
        self.calls.append((Clock.t, "sit", None)); self.sitting = not self.sitting


def setup(**over):
    f = TripFrame()
    kw = dict(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
              use_melee=False, rest_mp_at=0.3, rest_mp_to=0.9, rest_spot=list(SPOT))
    kw.update(over)
    b = FarmBrain(f, FarmConfig(**kw)); b._geo = None
    b.party = PartyController(f, PartyConfig(protect=False), brain=b, log=lambda m: None)
    tf.brain = b
    return f, b


def dist(f, p): return ((f.x - p[0]) ** 2 + (f.y - p[1]) ** 2) ** 0.5


def test_elder_dry_walk_sit_back():
    f, b = setup()
    f.elder_mp = 300                                      # 11 %: the elder has nothing left to heal with
    tf.run(f, 20.0)
    assert dist(f, SPOT) <= fb.FarmBrain.REST_ARRIVE, f"not at the rest spot: ({f.x:.0f}, {f.y:.0f})"
    assert f.sitting, "arrived but did not sit"
    tf.run(f, 240.0)                                      # MP back for both, then the walk home
    assert not f.sitting, "never stood up"
    assert f.elder_mp >= 0.9 * 2800, "stood up before the elder was rested"
    assert dist(f, START) <= 200, f"did not walk back: ({f.x:.0f}, {f.y:.0f})"
    assert b._rest_trip is None
    print("PASS: elder dry -> walk to the spot, sit until both are rested, walk back")


def test_own_mp_low_but_elder_has_mp_waits_for_the_recharge():
    f, b = setup()
    f.mp = 150                                            # we are low, the elder is full
    tf.run(f, 8.0)
    assert b._rest_trip is None and dist(f, START) < 50, "walked off although the elder can recharge us"
    assert b.state == "wait-mp", b.state
    f.elder_mp = 500                                      # now the elder is dry too
    tf.run(f, 20.0)
    assert dist(f, SPOT) <= fb.FarmBrain.REST_ARRIVE and f.sitting
    print("PASS: own MP low + elder with MP = the standing wait; elder dry too = the rest trip")


def test_no_spot_keeps_sitting_in_place():
    f, b = setup(rest_spot=[], rest_mp_party=False)
    f.mp = 150
    tf.run(f, 5.0)
    assert f.sitting and dist(f, START) < 50, "without a rest spot the old sit-in-place must stay"
    print("PASS: no rest spot = sit where we are, as before")


class FakeLink:
    def __init__(self): self.resting = True
    def get(self, name): return {"name": "singer", "resting": self.resting} if name == "singer" else None
    def names(self): return ["singer"]


class SupportFrame(TripFrame):
    """The ELDER's view: the spellsinger is the party leader, 60 units away."""
    def read(self):
        s = super().read()
        s.char_name = "bob"; s.cur_mp = self.mp; s.max_mp = 1000
        return s
    def read_radar(self):
        return Radar(int(self.x), int(self.y),
                     [Blip(SINGER, int(self.x) + 60, int(self.y), BLIP_PLAYER, False, z=0, name="singer")], z=0)
    def read_party(self):
        return {"leader": SINGER, "loot": 0, "members": [
            {"obj": SINGER, "name": "singer", "level": 61, "cls": 27, "race": 1, "hp": self.elder_hp, "max_hp": 1300,
             "mp": 100, "max_mp": 2000, "cp": 0, "max_cp": 600, "target": 0, "effects": []}]}
    def target_object(self, o):
        super().target_object(o)
        if o == SINGER:
            self.target_obj = o                           # the leader can be selected (for a recharge)


def test_support_sits_with_the_leader_and_stands_to_heal():
    f = SupportFrame()
    f.mp = 200
    b = FarmBrain(f, FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0))); b._geo = None
    b.party = PartyController(f, PartyConfig(follow="leader", heal_at=0.7), brain=b, log=lambda m: None)
    b.party.link = link = FakeLink()
    tf.brain = b
    tf.run(f, 3.0)
    assert f.sitting, "the leader rests next to us -- the elder should sit too"
    f.elder_hp = 600                                      # the leader is being hit: 46 %
    tf.run(f, 2.0)
    assert not f.sitting, "stayed sitting while the leader needed a heal"
    f.elder_hp = 1300
    tf.run(f, 3.0)
    assert f.sitting, "did not sit again once nobody needed it"
    link.resting = False                                  # the leader stood up
    tf.run(f, 2.0)
    assert not f.sitting, "stayed sitting after the leader got up"
    print("PASS: the elder sits while its leader rests, stands to heal and when the leader is up")


def test_moved_off_the_spot_walks_back_before_sitting():
    f, b = setup()
    f.elder_mp = 300
    tf.run(f, 20.0)
    assert f.sitting and dist(f, SPOT) <= fb.FarmBrain.REST_ARRIVE
    f.x, f.y = START; f.sitting = False                   # moved away by hand (standing up)
    tf.run(f, 20.0)
    assert dist(f, SPOT) <= fb.FarmBrain.REST_ARRIVE, f"sat down off the spot: ({f.x:.0f}, {f.y:.0f})"
    assert f.sitting
    print("PASS: moved off the rest spot -> walks back to it before sitting again")


def test_elder_without_mp_to_give_is_not_waited_for():
    f, b = setup()
    f.mp = 150                                            # we are low ...
    f.elder_mp = 900                                      # ... and the elder at 32 %: over rest_mp_at, but
    tf.run(f, 20.0)                                       # under its recharge reserve -- no recharge comes
    assert b.state != "wait-mp", "waited standing for a recharge the elder cannot give"
    assert dist(f, SPOT) <= fb.FarmBrain.REST_ARRIVE and f.sitting
    print("PASS: an elder with no MP to give is not waited for -- off to the rest spot")


def test_support_keeps_its_reserve():
    f = SupportFrame()
    f.read_skills = lambda: [{"id": 1013, "level": 10, "passive": False, "disabled": False}]
    b = FarmBrain(f, FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0))); b._geo = None
    b.party = PartyController(f, PartyConfig(follow="off", recharge_skill_id=1013, recharge_at=0.5, recharge_to=0.9),
                              brain=b, log=lambda m: None)
    tf.brain = b
    f.mp = 250                                            # 25 %: under the 30 % reserve
    tf.run(f, 6.0)
    assert not [c for c in f.calls if c[1] == "use_skill" and c[2] == 1013], "recharged out of the heal reserve"
    f.mp = 600
    tf.run(f, 6.0)
    assert [c for c in f.calls if c[1] == "use_skill" and c[2] == 1013], "60 % own MP: should recharge"
    print("PASS: the support never recharges with its own MP under the reserve")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_elder_dry_walk_sit_back, test_own_mp_low_but_elder_has_mp_waits_for_the_recharge,
                  test_no_spot_keeps_sitting_in_place, test_support_sits_with_the_leader_and_stands_to_heal,
                  test_moved_off_the_spot_walks_back_before_sitting, test_elder_without_mp_to_give_is_not_waited_for,
                  test_support_keeps_its_reserve):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
