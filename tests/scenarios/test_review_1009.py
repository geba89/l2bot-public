"""2026-10-09 batch:
  1. priority monsters are ONE rank: the nearest listed mob, not the first id in the list;
  2. assist: a sweep that interrupted a fight goes back to it (selects the attacker AND attacks);
  3. cures: an effect counted down to 0 s is over; a debuff that survives 3 cures waits 30 s;
  4. unlearned skills are skipped (knows);
  5. a NEW profile starts from defaults / a template and is loaded; teams load + link.
Virtual clock. Run: python test_review_1009.py"""
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cure
from l2bot.shareframe import Radar, Blip, Buff, BLIP_HOSTILE
import test_assist as ta
from test_assist import AssistFrame, Clock, ME, MOB, C1


def test_priority_is_nearest_of_the_listed():
    f = AssistFrame()
    far, near = Blip(501, 900, 0, BLIP_HOSTILE, False, z=0, type_id=1111, name="first id"), \
        Blip(502, 150, 0, BLIP_HOSTILE, False, z=0, type_id=2222, name="second id")
    plain = Blip(503, 60, 0, BLIP_HOSTILE, False, z=0, type_id=3333, name="not listed")
    f.read_radar = lambda: Radar(0, 0, [far, near, plain], z=0)
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", priority_npc_ids=[1111, 2222], farm_range=0, jitter=0.0))
    b._geo = None
    b._radar = f.read_radar()
    got = b._nearest_hostile()
    assert got.obj == 502, "picked obj %d -- want the NEAREST listed mob (502), not the first id's" % got.obj
    b.cfg.priority_npc_ids = []
    assert b._nearest_hostile().obj == 503
    print("PASS: priority = the nearest of the listed mobs (list order does not matter); unlisted after")


def test_assist_returns_to_the_fight_after_a_sweep():
    f = ta.setup()
    f.corpses = {C1: (40, 0, True)}
    f.target_obj = C1                                     # the player's mob died in the AoE
    ta.brain._assist_fight_at = Clock.t                   # ... a second ago they were fighting
    for _ in range(40):                                   # MOB keeps hitting us
        f.aggro.append((MOB, ME, 0)); f.total += 1
        ta.run(f, 0.25)
        if any(c[1] == "attack" for c in f.calls):
            break
    sweeps = [c for c in f.calls if c[1] == "use_skill" and c[2] == 42]
    assert sweeps, "the corpse was not swept"
    att = [c for c in f.calls if c[1] == "attack"]
    assert att and f.target_obj == MOB, "did not go back to the fight: target %s, calls %s" % (f.target_obj, f.calls[-6:])
    assert att[0][0] > sweeps[0][0]
    print("PASS: assist sweep mid-fight -> back to the attacker with an attack click")


def test_assist_no_attack_when_no_fight():
    f = ta.setup()
    f.corpses = {C1: (40, 0, True)}
    f.target_obj = 0
    ta.brain._assist_fight_at = 0.0
    ta.run(f, 6.0)
    assert not [c for c in f.calls if c[1] == "attack"], "attacked without having interrupted a fight"
    print("PASS: a calm sweep never clicks attack")


class CureFrame(AssistFrame):
    def __init__(self):
        super().__init__()
        self.buffs = []
    def read_buffs(self): return list(self.buffs)
    def read_skills(self): return [{"id": 1012, "level": 3}, {"id": 42, "level": 1}]


def _cure_brain(f):
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", jitter=0.0, hand_delay=(0.0, 0.0),
                                cures=[Cure(effect_id=0, category="poison", kind="self", id=1012, cooldown=5.0)]))
    b._geo = None
    return b


def _cure_loop(f, b, seconds):
    end = Clock.t + seconds
    while Clock.t < end:
        b._buffs_tick = None
        b._cures(f.read(), Clock.t)
        Clock.t = round(Clock.t + 0.5, 3)
    return [c for c in f.calls if c[1] == "use_skill" and c[2] == 1012]


def test_expired_poison_is_not_cured():
    f = CureFrame(); b = _cure_brain(f)
    f.buffs = [Buff(4035, 1, 0)]                          # a poison our countdown took to 0 s
    assert not _cure_loop(f, b, 6.0), "cured an effect that is already over"
    print("PASS: an effect counted down to 0 s is not cured")


def test_uncurable_poison_backs_off():
    f = CureFrame(); b = _cure_brain(f)
    f.buffs = [Buff(4035, 1, 600)]                        # a poison Cure Poison cannot remove
    casts = _cure_loop(f, b, 25.0)
    assert len(casts) == fb.FarmBrain.CURE_TRIES, "cast %d times in 25 s -- want %d, then wait" % (len(casts), fb.FarmBrain.CURE_TRIES)
    f.buffs = []                                          # it wears off ...
    _cure_loop(f, b, 1.0)
    f.buffs = [Buff(4035, 1, 600)]                        # ... and a NEW poison is cured at once
    assert len(_cure_loop(f, b, 3.0)) > len(casts)
    print("PASS: a poison that survives 3 cures is left 30 s; a new one is cured again")


def test_unlearned_skills_are_skipped():
    f = CureFrame(); b = _cure_brain(f)
    assert b.knows(1012) and not b.knows(1218)
    f2 = AssistFrame(); f2.read_skills = lambda: []
    assert FarmBrain(f2, FarmConfig()).knows(1218), "an unknown skill list must not block anything"
    print("PASS: knows() -- learned skills only, and nothing blocked while the list is unknown")


def test_new_profile_and_team_load():
    from l2bot.webserver import BotWebServer
    from l2bot import team, config_io
    import yaml
    tmp = Path(tempfile.mkdtemp())
    (tmp / "profiles").mkdir()
    cfgp = tmp / "farm.yaml"
    f = AssistFrame()
    b = FarmBrain(f, FarmConfig(enabled=False, mode="party", spoil_id=254))
    srv = BotWebServer(b, port=0, save_cb=lambda c: None, load_cb=lambda: config_io.config_from_raw(yaml.safe_load(cfgp.read_text())))
    srv.profiles_dir, srv.cfg_path = tmp / "profiles", cfgp
    res = srv._profiles_action({"action": "new", "name": "fresh"})
    assert res.get("ok"), res
    doc = yaml.safe_load((tmp / "profiles" / "fresh.yaml").read_text())
    assert doc["mode"] == "farm" and doc["spoil_id"] == 0, "the new profile is not at the defaults"
    assert srv._profiles_action({"action": "new", "name": "fresh"})["ok"] is False, "overwrote an existing profile"
    assert srv._profiles_action({"action": "new", "name": "copy", "from": "fresh"})["ok"]
    # TEAM: load two bots, then link (the HTTP calls are captured)
    calls = []
    team.bots = lambda: [{"port": 8777, "name": "dwarf"}, {"port": 8778, "name": "bob"}]
    team._post = lambda port, path, body, timeout=8.0: (calls.append((port, path, body)), {"ok": True})[1]
    team.save_team(tmp / "teams", "Duo", [{"role": "farmer", "profile": "a"}, {"role": "support", "profile": "b"}])
    rep = team.load_team(tmp / "teams", "Duo", {"8777": 0, "8778": 1})
    loads = [(p, b["name"]) for p, path, b in calls if path == "/api/profiles"]
    duos = [(p, b["role"], b["partner"], b["link_only"]) for p, path, b in calls if path == "/api/duo"]
    assert loads == [(8777, "a"), (8778, "b")], loads
    assert (8778, "support", "dwarf", False) in duos and (8777, "leader", "bob", False) in duos, duos
    print("PASS: New profile = defaults (or a copy), never overwrites; a team loads each profile and links the pair")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_priority_is_nearest_of_the_listed, test_assist_returns_to_the_fight_after_a_sweep,
                  test_assist_no_attack_when_no_fight, test_expired_poison_is_not_cured,
                  test_uncurable_poison_backs_off, test_unlearned_skills_are_skipped,
                  test_new_profile_and_team_load):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
