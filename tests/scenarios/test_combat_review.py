"""Combat fixes from the code review (2026-09-26): a fight stands us up; a new target's approach does
not wait out the previous walk; a finisher never fires on a mob whose HP is not known yet; 10a lets
go of a mob that left view while we had ourselves selected; a shortened legacy buff list; percents
in hand-edited YAML. Virtual clock. Run: python test_combat_review.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast, Skill
from l2bot.shareframe import Blip, BLIP_HOSTILE
from test_defend import DefendFrame, Clock, ME, NUKE, FAR, BLADE

FINISHER = 1265


def run(f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(**over):
    global brain
    kw = dict(enabled=True, mode="farm", loot=False, use_melee=False, player_attack=True, approach=900,
              jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=200, max_range=3000,
              min_skill_period=1.0, attack_key_period=1.0)
    kw.update(over)
    cfg = FarmConfig(**kw)
    cfg.attack_keys = [Cast(id=NUKE, cooldown=1.0, name="Hydro Blast")]
    f = DefendFrame(); brain = FarmBrain(f, cfg); brain._geo = None
    return f


def test_a_fight_stands_us_up():
    f = setup()
    brain._sitting = brain._sit_sent = True               # seated: wanted AND pressed (see _want_sit)
    b = next(x for x in f.read_radar().blips if x.obj == BLADE)
    brain._begin_engage(b, Clock.t)
    assert not brain._sitting and [c for c in f.calls if c[1] == "sit"], "engaged while seated"
    print("PASS: any fight stands us up (seated, the server refuses everything)")


def test_new_target_does_not_wait_for_the_old_walk():
    f = setup()
    brain._move_eta = Clock.t + 8.0                      # an 8 s leg in progress ...
    brain._move_from, brain._move_dest = (1000, 1000), (1000, 200)
    b = next(x for x in f.read_radar().blips if x.obj == FAR)
    brain._begin_engage(b, Clock.t)
    assert brain._move_eta == 0.0 and brain._move_dest is None, "the old leg still gates the new approach"
    print("PASS: a new target's approach does not wait out the previous walk")


def test_no_finisher_on_unknown_hp():
    f = setup()
    brain.cfg.attack_keys = [Cast(id=FINISHER, cooldown=1.0, finish_below=0.3), Cast(id=NUKE, cooldown=1.0)]
    s = f.read(); s.target_max_hp = 0; s.target_cur_hp = 0     # no StatusUpdate yet
    pick = brain._pick_attack_key(s, Clock.t)
    assert pick is not None and pick[0].id == NUKE, f"picked {pick} on a mob with unknown HP"
    print("PASS: unknown target HP counts as full -- no finisher on a fresh mob")


def test_10a_lets_go_of_a_mob_out_of_view():
    f = setup()
    b = next(x for x in f.read_radar().blips if x.obj == FAR)
    brain._begin_engage(b, Clock.t)
    f.mobs.pop(FAR); f.hp.pop(FAR)                       # it left view (no Die packet) ...
    f.target_obj = ME                                    # ... while we had ourselves selected
    real = f.read
    def read():
        s = real(); s.target_obj = ME; s.target_hostile = 0; s.target_max_hp = s.target_cur_hp = 3000; return s
    f.read = read
    run(f, 4.0)
    assert brain._engaged_obj != FAR, "10a kept re-selecting a mob that left view"
    print("PASS: 10a lets go of a mob that left view while we had ourselves selected")


def test_shortened_legacy_buff_list():
    f = setup()
    brain.cfg.buffs = [Skill(id=1068, name="Might", cooldown=300.0)]
    brain._buff_idx = 3                                 # a cycle in progress when the list was shortened
    s = f.read()
    brain._maybe_buff(s)                                # must not raise IndexError
    print("PASS: a shortened legacy buff list does not crash the tick")


def test_yaml_percents_normalized():
    cfg = FarmConfig(rest_mp_at=30, rest_mp_to=80)
    cfg.normalize()
    assert abs(cfg.rest_mp_at - 0.30) < 1e-9 and abs(cfg.rest_mp_to - 0.80) < 1e-9, (cfg.rest_mp_at, cfg.rest_mp_to)
    print("PASS: rest_mp percents in hand-edited YAML become fractions")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_a_fight_stands_us_up, test_new_target_does_not_wait_for_the_old_walk, test_no_finisher_on_unknown_hp,
                  test_10a_lets_go_of_a_mob_out_of_view, test_shortened_legacy_buff_list, test_yaml_percents_normalized):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
