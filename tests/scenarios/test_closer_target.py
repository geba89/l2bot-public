"""Two ways a bot wasted a farm area (2026-11-04, measured on the live bots). "Strictly the nearest"
held at the pick, then a long run went past mobs that had come along since: it looks again now, but
never leaves a fight it started. And a big area's far side was out of Max target range, so the bot
stood in the middle: the area is the limit now, and it walks at far mobs, giving up on walled ones.
Virtual clock. Run: python test_closer_target.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
import test_festival as tf
from test_festival import Clock, GroupFrame

FULL = 50000                                     # GroupFrame's target_max_hp
NPC, PRIO = 20001, 21299
AREA = [[-5000, -5000], [5000, -5000], [5000, 5000], [-5000, 5000]]


def setup(mobs, **over):
    """A bot whose swings do no damage, so a run stays a run."""
    kw = dict(strict_nearest=True, max_range=3000)
    kw.update(over)
    f = tf.setup(mobs, **kw)
    f.attack = lambda: None
    return f, tf.brain


def engaged_run(mobs, far=1, **over):
    """A bot already running to mob `far`, which it chose itself."""
    f, b = setup(mobs, **over)
    tf.run(f, 0.6)
    assert b._engaged_obj == far, b._engaged_obj
    return f, b


def appears(f, obj, x, npc=NPC, hp=FULL):
    f.mobs[obj] = [x, 0, npc, hp]


def test_a_nearer_mob_on_the_way_is_taken():
    f, b = engaged_run({1: [900, 0, NPC, FULL]})
    appears(f, 2, 400)
    tf.run(f, 1.5)
    assert b._engaged_obj == 2 and f.target_obj == 2, "ran past the nearer mob"
    print("PASS: a nearer mob on the way becomes the target")


def test_the_setting_decides():
    f, b = engaged_run({1: [900, 0, NPC, FULL]}, strict_nearest=False)
    appears(f, 2, 400)
    tf.run(f, 3.0)
    assert b._engaged_obj == 1
    print("PASS: with the co-pilot's varied pick the run is left alone")


def test_much_the_same_distance_is_no_reason_to_turn():
    f, b = engaged_run({1: [900, 0, NPC, FULL]})
    appears(f, 2, 800)
    tf.run(f, 3.0)
    assert b._engaged_obj == 1
    print("PASS: a mob only slightly nearer does not turn the character")


def test_the_end_of_a_run_is_finished():
    f, b = engaged_run({1: [280, 0, NPC, FULL]})
    appears(f, 2, 50)
    tf.run(f, 3.0)
    assert b._engaged_obj == 1
    print("PASS: the last stretch of a run is not worth a change of mind")


def test_a_started_fight_is_never_left():
    f, b = engaged_run({1: [900, 0, NPC, FULL]})
    f.mobs[1][3] = FULL - 100                    # it has been hit
    appears(f, 2, 400)
    tf.run(f, 3.0)
    assert b._engaged_obj == 1
    print("PASS: a mob that has taken damage is finished first")


def test_only_the_hunts_own_targets_change():
    f, b = engaged_run({1: [900, 0, NPC, FULL]})
    b._seek_obj = 0                              # as for a defend / assist / beast target
    appears(f, 2, 400)
    tf.run(f, 3.0)
    assert b._engaged_obj == 1
    print("PASS: a target that came from defend, assist or a beast is left alone")


def test_under_fire_the_run_is_not_second_guessed():
    f, b = engaged_run({1: [900, 0, NPC, FULL]})
    appears(f, 2, 400)
    b._radar = f.read_radar()
    snap = f.read()
    assert b._closer_target(snap, Clock.t + 5, False, True) is None
    assert b._closer_target(snap, Clock.t + 5, True, False) is None, "changed target during a cast"
    assert b._closer_target(snap, Clock.t + 5, False, False).obj == 2, "control: free to change, it does"
    print("PASS: nothing changes while under fire or casting")


def test_priority_outranks_distance_on_the_run_too():
    f, b = engaged_run({1: [900, 0, PRIO, FULL]}, priority_npc_ids=[PRIO])
    appears(f, 2, 400)
    tf.run(f, 3.0)
    assert b._engaged_obj == 1, "left a priority target for a plain one"
    appears(f, 3, 400, npc=PRIO)
    tf.run(f, 1.5)
    assert b._engaged_obj == 3, "a nearer priority mob is the better target"
    print("PASS: a priority target is only left for a nearer priority one")


def test_a_caster_in_reach_is_not_running():
    f, b = engaged_run({1: [500, 0, NPC, FULL]}, use_melee=False)
    appears(f, 2, 100)
    b._radar = f.read_radar()
    assert b._closer_target(f.read(), Clock.t + 5, False, False) is None
    f.mobs[1][0] = 900                           # control: beyond its reach it is running
    b._radar = f.read_radar()
    assert b._closer_target(f.read(), Clock.t + 10, False, False).obj == 2
    print("PASS: a caster already in reach stays on its target")


def test_the_area_is_the_limit_not_the_range():
    mobs = {1: [2500, 0, NPC, FULL]}
    f, b = setup(mobs, max_range=1200, hunt_zones=[AREA])
    b._radar = f.read_radar()
    assert b._nearest_hostile().obj == 1, "a mob inside the area was out of range"
    assert b._nearest_hostile(ignore_farm=True) is None, "defend must keep the range"
    f, b = setup(mobs, max_range=1200)
    b._radar = f.read_radar()
    assert b._nearest_hostile() is None, "with no area the range still applies"
    print("PASS: inside a drawn area the range no longer limits the hunt; elsewhere it does")


class Walled:
    """Geodata in which nothing can be reached."""
    available = True
    last_search = "exhausted"

    def can_move(self, *a):
        return False

    def find_path(self, *a, **k):
        return None


def walled_idle(mobs):
    """An idle bot in an area whose mobs all fail the reachability check. Walks are recorded."""
    f, b = setup(mobs, hunt_zones=[AREA])
    b._geo = Walled()
    b._radar = tf.Radar(10, 10, f.read_radar().blips, z=0)     # (0, 0) reads as "position unknown"
    walks = []
    b._walk_toward = lambda x, y, **k: walks.append((x, y))
    b._walk_due = lambda now: True
    return f, b, walks


def test_a_far_mob_is_walked_at_instead_of_standing():
    f, b, walks = walled_idle({1: [2500, 0, NPC, FULL]})
    b._recenter_or_hold(Clock.t)
    assert walks == [(2500, 0)] and b.state == "seek", walks
    print("PASS: mobs in the area but none targetable -> walks at the nearest")


def test_progress_keeps_the_walk_going():
    f, b, walks = walled_idle({1: [2500, 0, NPC, FULL]})
    for i in range(6):
        f.mobs[1][0] -= 300                      # we are getting there
        b._radar = f.read_radar()
        Clock.t += 3
        assert b._seek_far_mob(Clock.t)
    assert 1 not in b._blacklist and len(walks) == 6
    print("PASS: while the mob gets nearer the walk goes on")


def test_a_walled_mob_is_given_up():
    f, b, walks = walled_idle({1: [2500, 0, NPC, FULL]})
    assert b._seek_far_mob(Clock.t)
    Clock.t += 9                                 # the distance has not changed
    assert b._seek_far_mob(Clock.t)
    assert 1 in b._blacklist
    assert not b._seek_far_mob(Clock.t), "nothing left to walk at"
    print("PASS: a mob the bot cannot get nearer to is given up")


def test_an_empty_area_still_goes_to_the_middle():
    f, b, walks = walled_idle({})
    assert not b._seek_far_mob(Clock.t)
    print("PASS: with no mobs in the area nothing changes")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t          # the brain paces itself by this: without it, one tick
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for name, fn in sorted(globals().copy().items()):
            if name.startswith("test_"):
                Clock.t = 1000.0
                fn()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
