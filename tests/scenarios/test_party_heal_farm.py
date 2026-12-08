"""A FARMING summoner heals its bladedancer (party.heal_in_farm, 2026-10-27): the dances pull the
mobs onto the dancer, the summoner selects it, heals, and goes straight back to its own mob (the
summon is never sent at a friend). Off by default. Virtual clock. Run: python test_party_heal_farm.py"""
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

DANCER, MOB, HEAL = 7002, 100, 1011


class DancerFrame(GroupFrame):
    def __init__(self, mobs):
        super().__init__(mobs)
        self.dancer_hp = 2400
    def read_party(self):
        return {"leader": ME, "loot": 0, "members": [
            {"obj": DANCER, "name": "Dancer", "level": 60, "cls": 34, "race": 1, "hp": self.dancer_hp,
             "max_hp": 2400, "mp": 900, "max_mp": 900, "cp": 0, "max_cp": 600, "target": 0, "effects": []}]}
    def read_radar(self):
        r = super().read_radar()
        r.blips.append(Blip(DANCER, -80, 0, BLIP_PLAYER, False, z=0, name="Dancer"))
        return r
    def read_skills(self):
        return [{"id": HEAL, "level": 10, "passive": False, "disabled": False}]   # the summoner knows the heal
    def target_object(self, o):
        super().target_object(o)
        if o == DANCER:
            self.target_obj = o                           # a friend can be selected too


def setup(**over):
    f = DancerFrame({MOB: [60, 0, 21531, 50000]})
    kw = dict(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
              use_melee=True, player_attack=True, min_skill_period=1.0)
    b = FarmBrain(f, FarmConfig(**kw)); b._geo = None
    b.party = PartyController(f, PartyConfig(protect=False, heal_skill_id=HEAL, heal_at=0.6, **over),
                              brain=b, log=lambda m: None)
    tf.brain = b
    return f, b


def test_heals_the_dancer_then_back_to_the_mob():
    f, b = setup(heal_in_farm=True)
    tf.run(f, 3.0)
    assert b._engaged_obj == MOB
    f.calls.clear()
    f.dancer_hp = 900                                     # 37 %: the mobs went for the dancer
    tf.run(f, 3.0)
    seq = [(k, c) for _, k, c in f.calls if k in ("target_object", "use_skill")]
    i = seq.index(("target_object", DANCER))
    assert seq[i + 1] == ("use_skill", HEAL), seq
    assert ("target_object", MOB) in seq[i + 2:], f"never went back to the mob: {seq}"
    print("PASS: dancer selected, healed, and the mob re-selected right after")


def test_off_by_default_and_not_above_the_line():
    f, b = setup()
    tf.run(f, 2.0)
    f.dancer_hp = 900
    tf.run(f, 3.0)
    assert not [c for c in f.calls if c[1] == "use_skill" and c[2] == HEAL], "healed with heal_in_farm off"
    f, b = setup(heal_in_farm=True)
    f.dancer_hp = 2000                                    # 83 %: above the 60 % line
    tf.run(f, 4.0)
    assert not [c for c in f.calls if c[1] == "use_skill" and c[2] == HEAL]
    print("PASS: off by default; a member above the heal line is left alone")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_heals_the_dancer_then_back_to_the_mob, test_off_by_default_and_not_above_the_line):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
