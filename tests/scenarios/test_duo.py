"""Duo setup (2026-10-01): one call configures each side from the LEARNED skills, keeps what the
user already tuned, fixes an upside-down heal pair, and a teammate is never 'a player nearby'.
Run: python test_duo.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot import duo
from l2bot.party import PartyConfig, PartyBuff
import test_party_care as care
import test_party as tp
from test_party import Clock


def fresh(**over):
    f = care.setup(**over)
    b = tp.brain
    b.cfg.mode = "farm"
    return f, b


def test_support_side_from_learned_skills():
    f, b = fresh(heal_skill_id=0, recharge_skill_id=0, buffs=[])
    b.cfg.on_death, b.cfg.stop_on = "stop", ["dead"]
    ch = duo.setup(b, "support", "alice")
    pc = b.party.cfg
    assert b.cfg.mode == "party" and pc.follow == "alice", (b.cfg.mode, pc.follow)
    assert pc.heal_skill_id == care.GH and pc.crit_heal_skill_id == tp.HEAL, (pc.heal_skill_id, pc.crit_heal_skill_id)
    assert pc.crit_heal_at < pc.heal_at
    assert pc.res_skill_id == care.RES and pc.recharge_skill_id == tp.RECHARGE and pc.recharge_who == "alice"
    assert {x.skill_id for x in pc.buffs} == {tp.WIND_WALK, tp.SHIELD}, [x.skill_id for x in pc.buffs]
    assert "alice" in pc.accept_from and "alice" in pc.companions
    assert b.cfg.on_death == "village" and "dead" not in b.cfg.stop_on
    assert b.cfg.party_cfg is pc, "the saved config and the live controller hold different objects"
    print("PASS: support side set from learned skills (%d changes)" % len(ch))


def test_tuned_fields_are_kept_and_the_pair_is_turned_right_way_up():
    mine = [PartyBuff(1035, 30, "me", 8.0)]
    f, b = fresh(heal_skill_id=tp.HEAL, heal_at=0.4, crit_heal_skill_id=care.GH, crit_heal_at=0.6, buffs=mine)
    duo.setup(b, "support", "alice")
    pc = b.party.cfg
    assert pc.heal_skill_id == tp.HEAL and pc.crit_heal_skill_id == care.GH, "tuned heals were replaced"
    assert [x.skill_id for x in pc.buffs] == [1035], "a tuned buff list was replaced"
    assert pc.crit_heal_at < pc.heal_at, (pc.crit_heal_at, pc.heal_at)
    duo.setup(b, "support", "alice", overwrite=True)
    assert {x.skill_id for x in b.party.cfg.buffs} == {tp.WIND_WALK, tp.SHIELD}
    print("PASS: tuned fields kept (replaced only with overwrite); critical line put under the normal one")


def test_leader_side():
    f, b = fresh(protect=False)
    b.cfg.rest_mp_party = False
    duo.setup(b, "leader", "bob")
    pc = b.party.cfg
    assert pc.protect and b.cfg.rest_mp_party and "bob" in pc.accept_from and "bob" in pc.companions
    assert b.cfg.mode == "farm", "the farmer must not be switched into support mode"
    print("PASS: leader side: protect, wait for the recharge, linked, resurrections accepted")


def test_teammate_is_not_a_player_nearby():
    f, b = fresh(companions=["bob"])
    assert b._is_teammate("bob") and b._is_teammate("Spoiler")       # companion / party member
    assert not b._is_teammate("SomeoneElse")
    print("PASS: party members and companions are teammates; strangers are not")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    try:
        for t in (test_support_side_from_learned_skills, test_tuned_fields_are_kept_and_the_pair_is_turned_right_way_up,
                  test_leader_side, test_teammate_is_not_a_player_nearby):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
