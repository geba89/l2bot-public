"""Mana herbs, support first (2026-10-27): a spellsinger + elven elder where herbs drop. The
farmer leaves the Herbs of Mana -- in its loot and its herb step -- to the elder while the elder
needs MP; the elder (party mode) walks over and picks them up, never while someone needs a heal.
Virtual clock. Run: python test_herbs.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig
from l2bot.shareframe import Blip, BLIP_ITEM
import test_festival as tf
import test_rest_spot as tr
from test_festival import Clock

MANA, LIFE, ADENA = 8603, 8600, 57
H_MANA, H_LIFE, H_ADENA = 501, 502, 503


def items(f, spec):
    """Ground items {obj: (type_id, dx)} beside the frame's position."""
    base = f.read_radar

    def radar():
        r = base()
        for o, (tid, dx) in spec.items():
            r.blips.append(Blip(o, int(f.x) + dx, int(f.y), BLIP_ITEM, False, z=0, type_id=tid, name=""))
        return r
    f.read_radar = radar


class SupportLink:
    """The elder's bot says it is the support (mode party)."""
    def get(self, name): return {"name": "bob", "mode": "party", "resting": False} if name == "bob" else None
    def names(self): return ["bob"]


def farmer():
    f = tr.TripFrame()
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", loot=True, loot_range=900, jitter=0.0, farm_range=0,
                                hand_delay=(0.0, 0.0), use_melee=False)); b._geo = None
    b.party = PartyController(f, PartyConfig(protect=False), brain=b, log=lambda m: None)
    b.party.link = SupportLink()
    tf.brain = b
    return f, b


def clicked(f, o): return any(c[1] == "target_object" and c[2] == o for c in f.calls)


def test_farmer_leaves_mana_herbs_to_the_elder():
    f, b = farmer()
    items(f, {H_MANA: (MANA, 80), H_ADENA: (ADENA, 120)})
    f.elder_mp = 700                                      # 25 %: the elder needs it
    b._radar = f.read_radar()
    for _ in range(6):
        b._radar = f.read_radar(); b._next = 0
        b._loot_step()
        Clock.t += 1.0
    assert clicked(f, H_ADENA), "the other drops are still looted"
    assert not clicked(f, H_MANA), "took the mana herb the elder needs"
    f.elder_mp = 2700                                     # the elder is full again
    b._herb_left_at = 0.0
    b._loot_ignore = set(); b._loot_tries = 0
    for _ in range(4):
        b._radar = f.read_radar()
        b._loot_step()
        Clock.t += 1.0
    assert clicked(f, H_MANA), "elder full: the farmer should take the herb as before"
    print("PASS: the farmer leaves mana herbs to a dry elder, takes them once the elder is full")


def test_elder_picks_mana_herb_unless_someone_needs_a_heal():
    f = tr.SupportFrame()
    f.mp = 250                                            # 25 % MP
    items(f, {H_MANA: (MANA, 400), H_LIFE: (LIFE, 150)})
    b = FarmBrain(f, FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0))); b._geo = None
    b.party = PartyController(f, PartyConfig(follow="leader", heal_at=0.7), brain=b, log=lambda m: None)
    tf.brain = b
    f.elder_hp = 500                                      # the leader is at 38 %: heal first
    tf.run(f, 3.0)
    assert not clicked(f, H_MANA), "walked off for a herb while the leader needed a heal"
    f.elder_hp = 1300
    tf.run(f, 3.0)
    assert clicked(f, H_MANA), "a support at 25 % MP did not pick up the mana herb 400 away"
    assert not clicked(f, H_LIFE), "took a Herb of Life at full HP"
    print("PASS: the elder walks to a mana herb when low -- but heals first")


def test_farmer_own_mp_low_takes_it_when_elder_is_fine():
    f, b = farmer()
    f.mp = 200                                            # we are at 20 %, the elder is full
    items(f, {H_MANA: (MANA, 120)})
    b._radar = f.read_radar()
    assert b._herb_step(f.read(), Clock.t), "a farmer low on MP with a full elder should take the herb"
    assert clicked(f, H_MANA)
    print("PASS: farmer low on MP, elder full -> the farmer picks the mana herb")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_farmer_leaves_mana_herbs_to_the_elder, test_elder_picks_mana_herb_unless_someone_needs_a_heal,
                  test_farmer_own_mp_low_takes_it_when_elder_is_fine):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
