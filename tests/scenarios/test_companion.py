"""Party support WITHOUT a party: the nuker is known to the elder only through the companion link
(its own bot's document). Heal, recharge, buffs (none when already buffed), follow; and on the
farmer's side, 'a party member near' counts a companion. Virtual clock. Run: python test_companion.py"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig, PartyBuff
from l2bot.companion import CompanionLink
from l2bot.shareframe import Buff
from test_party import PartyFrame, Clock, LEADER, HEAL, RECHARGE, WIND_WALK, SHIELD, run as _run
import test_party

NUKER = "Spoiler"            # the fixture's player blip at LEADER carries this name


class SoloFrame(PartyFrame):
    """No party: the roster is empty. The nuker's own bot publishes its document via the link."""
    def __init__(self, link):
        super().__init__()
        self.roster = {"leader": 0, "loot": 0, "members": []}
        self.link = link
        self.doc = {"v": 1, "name": NUKER, "level": 54, "cls_id": 27, "hp": 3000, "max_hp": 3000,
                    "mp": 2000, "max_mp": 2000, "cp": 800, "max_cp": 800, "buffs": [], "target_obj": 0,
                    "obj": LEADER, "x": 0, "y": 0, "t": time.time()}
    def step(self):
        super().step()
        self.doc["t"] = time.time(); self.link.feed(self.doc)
    def _use_skill(self, sid, name="", hold=None):
        test_party.AssistFrame.use_skill(self, sid, name, hold)
        if self.target_obj != LEADER:
            return
        if sid == HEAL: self.doc["hp"] = self.doc["max_hp"]
        elif sid == RECHARGE: self.doc["mp"] = min(self.doc["max_mp"], self.doc["mp"] + self.doc["max_mp"] // 4)
        else: self.doc["buffs"] = [b for b in self.doc["buffs"] if b[0] != sid] + [[sid, 1, 1200]]


def setup(**pc_over):
    link = CompanionLink(own_port=0)                 # not started: fed directly
    kw = dict(enabled=True, follow="leader", follow_distance=180, cast_range=550, heal_skill_id=HEAL, heal_at=0.7,
              heal_cooldown=1.0, recharge_skill_id=RECHARGE, recharge_at=0.4, recharge_to=0.85, recharge_cooldown=1.0,
              recharge_who=NUKER, buffs=[PartyBuff(WIND_WALK, 30, "all", 1.0)], companions=[NUKER])
    kw.update(pc_over)
    pc = PartyConfig(**kw)
    cfg = FarmConfig(enabled=True, mode="party", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0))
    f = SoloFrame(link)
    test_party.brain = brain = FarmBrain(f, cfg); brain._geo = None
    brain.party = PartyController(f, pc, brain=brain, log=lambda m: None)
    brain.party.link = link
    f.my_buffs = [Buff(WIND_WALK, 1, 900)]           # the elder itself is buffed
    return f, brain


def casts(f): return [s for _, m, s in [(c[0], c[1], c[2]) for c in f.calls] if m == "use_skill"]


def test_buffs_a_companion_without_a_party():
    f, b = setup()
    _run(f, 6.0)
    assert casts(f) == [WIND_WALK], casts(f)
    assert [s for s in f.doc["buffs"] if s[0] == WIND_WALK], "the buff never reached the companion"
    f.calls.clear(); _run(f, 6.0)
    assert not casts(f), f"recast a buff the companion already has: {casts(f)}"
    print("PASS: no party -- buffs the companion from its own bot's buff list, no recast while it lasts")


def test_heals_and_recharges_a_companion():
    f, b = setup(buffs=[])
    f.doc["hp"] = 1200                                 # 40 %
    _run(f, 3.0)
    assert HEAL in casts(f) and f.doc["hp"] == 3000, (casts(f), f.doc["hp"])
    f.doc["mp"] = 600; f.calls.clear()                 # 30 %: under 40 -> recharge up to 85
    _run(f, 8.0)
    assert RECHARGE in casts(f) and f.doc["mp"] >= 0.85 * 2000, (casts(f), f.doc["mp"])
    print("PASS: no party -- heals and recharges the companion (up to the stop level)")


def test_follows_the_companion():
    f, b = setup(buffs=[])
    f.lx, f.ly = 900, 0
    _run(f, 6.0)
    assert f.following == LEADER, f"did not follow the companion (following={f.following}): {f.calls[:6]}"
    print("PASS: no party -- follows the companion with the game's own follow")


def test_stale_link_is_ignored():
    f, b = setup(buffs=[])
    f.doc["hp"] = 1200
    real_step = f.step
    f.step = lambda: test_party.AssistFrame.step(f)   # the nuker's bot stopped: no fresh documents
    b.party.link._docs.clear()
    _run(f, 3.0)
    assert HEAL not in casts(f), "acted on a companion with no fresh document"
    print("PASS: a stopped companion bot (stale link) is ignored")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_buffs_a_companion_without_a_party, test_heals_and_recharges_a_companion,
                  test_follows_the_companion, test_stale_link_is_ignored):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
