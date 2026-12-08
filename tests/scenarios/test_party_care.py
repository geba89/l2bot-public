"""Party care (2026-10-01), the elder's bad afternoon:
  1. the two heals learn the SERVER reuse and cover for each other (Greater Heal on its 10 s reuse,
     Battle Heal ready: the elder must not die requesting Greater Heal every 2 s);
  2. a dead member gets no heal / buff, gets a RESURRECTION (selected first, not spammed);
  3. a resurrection offer from a member is accepted, a stranger's is not;
  4. buff items (cocktails) are used in party mode;
  5. protect: the member's own bot names its attacker -- a caster far from the member is engaged.
Virtual clock. Run: python test_party_care.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import BuffItem
from l2bot.party import PartyController, PartyConfig
from l2bot.shareframe import Radar, Blip, BLIP_PLAYER, BLIP_HOSTILE, ASK_CONFIRM, MSG_RESURRECT
import test_party as tp
from test_party import PartyFrame, Clock, LEADER, MAGE, HEAL

GH, RES = 1217, 1016


class CareFrame(PartyFrame):
    def __init__(self):
        super().__init__()
        self.ask_full = (0, 0, 0, 0, "")
        self.answers = []
    def read_skills(self): return super().read_skills() + [{"id": GH, "level": 1}, {"id": RES, "level": 1}]
    def read_ask_full(self): return self.ask_full
    def dlg_answer(self, msg_id, yes, req=0): self.answers.append((msg_id, yes, req))
    def use_item(self, item_id): self.calls.append((Clock.t, "use_item", item_id))


def setup(**over):
    f0 = tp.setup(**over)                  # builds tp.brain on a PartyFrame; rebuild it on ours
    f = CareFrame(); f.my_buffs = f0.my_buffs
    b = fb.FarmBrain(f, tp.brain.cfg); b._geo = None
    b.party = PartyController(f, tp.brain.party.cfg, brain=b, log=lambda m: None)
    tp.brain = b
    for m in f.roster["members"]:
        m["effects"] = [fb.Buff(1204, 1, 900), fb.Buff(1040, 1, 900)] if hasattr(fb, "Buff") else m["effects"]
    return f


def run(f, seconds): tp.run(f, seconds)
def casts(f): return [(c[0], c[2]) for c in f.calls if c[1] == "use_skill"]


def quiet(f):
    """Everyone fully buffed so only heals / resurrection act."""
    from l2bot.shareframe import Buff
    for m in f.roster["members"]:
        m["effects"] = [Buff(1204, 1, 900), Buff(1040, 1, 900)]


def test_heals_cover_for_each_other():
    # the user's live setup: critical = Greater Heal under 60 %, heal = Battle Heal under 40 %
    f = setup(crit_heal_skill_id=GH, crit_heal_at=0.6, crit_heal_cooldown=1.0, heal_at=0.4)
    quiet(f)
    f.roster["members"][1]["hp"] = 1000                      # the mage at 50 %
    run(f, 2.0)
    assert [s for _, s in casts(f)][:1] == [GH], casts(f)
    tp.brain.party.note_reuse(GH, Clock.t + 10.0)            # the server: Greater Heal reuse 10 s
    f.roster["members"][1]["hp"] = 1000                      # still 50 %: GH cooling, Battle Heal covers
    f.calls.clear(); run(f, 3.0)
    cs = [s for _, s in casts(f)]
    assert GH not in cs, "Greater Heal requested during its reuse: %s" % cs
    assert HEAL in cs, "Battle Heal never covered while Greater Heal was cooling: %s" % cs
    print("PASS: Greater Heal on its reuse -> Battle Heal covers its band (no refused requests)")


def test_dead_member_is_resurrected_not_healed():
    f = setup(crit_heal_skill_id=GH, crit_heal_at=0.6, res_skill_id=RES, res_wait=20.0)
    quiet(f)
    f.roster["members"][1]["hp"] = 0                         # the mage died
    f.roster["members"][1]["effects"] = []                   # (death strips buffs)
    run(f, 3.0)
    cs = casts(f)
    assert [s for _, s in cs] == [RES], "expected exactly one resurrection: %s" % cs
    sel = [c[2] for c in f.calls if c[1] == "target_object"]
    assert MAGE in sel, "the corpse was not selected before the resurrection"
    f.calls.clear(); run(f, 10.0)                            # they have not accepted yet: no spam
    assert RES not in [s for _, s in casts(f)], casts(f)
    print("PASS: a dead member gets one resurrection (selected first) and no heals / buffs")


def test_resurrection_offer_is_accepted_from_a_member_only():
    f = setup()
    tp.brain.party.maybe_accept(Clock.t)                     # first read primes the seq
    f.ask_full = (2, ASK_CONFIRM, 777, MSG_RESURRECT, "Summoner")
    assert tp.brain.party.maybe_accept(Clock.t) and f.answers == [(MSG_RESURRECT, True, 777)], f.answers
    f.ask_full = (4, ASK_CONFIRM, 778, MSG_RESURRECT, "Stranger")
    assert not tp.brain.party.maybe_accept(Clock.t) and len(f.answers) == 1, f.answers
    f.ask_full = (6, ASK_CONFIRM, 779, 1842, "Summoner")    # some other question: left to the player
    assert not tp.brain.party.maybe_accept(Clock.t) and len(f.answers) == 1
    print("PASS: a member's resurrection offer is accepted; a stranger's and other questions are not")


def test_buff_items_in_party_mode():
    f = setup()
    quiet(f)
    tp.brain.cfg.buff_items = [BuffItem(id=9383, interval=600.0, name="cocktail", enabled=True)]
    run(f, 3.0)
    used = [c for c in f.calls if c[1] == "use_item"]
    assert used, "the buff item was never used in party mode"
    print("PASS: buff items are used in party mode")


def test_protect_engages_the_attacker_the_member_names():
    pc = PartyController(None, PartyConfig(protect=True), brain=None)

    class FakeLink:
        def get(self, name): return {"name": "bob", "attackers": [900]} if name == "bob" else None
        def names(self): return ["bob"]

    class FakeBrain:
        _radar = Radar(0, 0, [Blip(321, 100, 0, BLIP_PLAYER, False, z=0, name="bob"),
                              Blip(900, 100, 700, BLIP_HOSTILE, False, z=0, name="caster"),   # 700 from the elder
                              Blip(901, 140, 0, BLIP_HOSTILE, False, z=0, name="bystander")], z=0)
    pc.brain = FakeBrain()
    pc.link = FakeLink()
    pc._read = lambda: None
    pc.party = {"leader": 0, "members": [{"obj": 321, "name": "bob", "hp": 1000, "max_hp": 1000}]}
    pc._companions = []
    m, atk, frac = pc.threat(Clock.t)
    assert atk.obj == 900, "engaged %d, not the caster the bob's bot named" % atk.obj
    print("PASS: protect engages the attacker the member's own bot names (a caster 700 away)")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_heals_cover_for_each_other, test_dead_member_is_resurrected_not_healed,
                  test_resurrection_offer_is_accepted_from_a_member_only, test_buff_items_in_party_mode,
                  test_protect_engages_the_attacker_the_member_names):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
