"""LOOT SPEED (2026-11-01): a pile at our feet took 0.51 s per item (median of 8,000 pickups) --
a fixed 0.3 s pause after each click, 0.15 s radar polls, and the run loop's ~0.15 s heartbeat --
while the server answers at once (the fastest tenth took 0.32 s). A player with the Pick Up key
is about twice as fast. Now a short pause, fast polls, the loop waking when a decision is due, and
an ignored click re-sent after 0.6 s. Virtual clock, a fine 20 ms loop like the real one.
Run: python test_loot_fast.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.shareframe import Radar, Blip, BLIP_ITEM
import test_festival as tf
import test_rest_spot as tr
from test_festival import Clock

RTT = 0.05                                               # click -> the drop gone from the radar


def pile(n, ignore_first_of=None):
    f, b = tr.setup(loot=True, loot_range=600, rest_mp_at=0.0)
    items = {9300 + i: Blip(9300 + i, int(f.x) + 10 + 3 * i, int(f.y) + 5, BLIP_ITEM, False, z=0, type_id=57)
             for i in range(n)}
    gone_at, clicks, ignored = {}, [], set()
    orig_radar, orig_target = f.read_radar, f.target_object
    f.read_radar = lambda: Radar(int(f.x), int(f.y), orig_radar().blips +
                                 [bl for o, bl in items.items() if gone_at.get(o, 1e18) > Clock.t], z=0)
    def click(o):
        orig_target(o)
        if o in items:
            clicks.append((Clock.t, o))
            if o == ignore_first_of and o not in ignored:
                ignored.add(o)                            # the server ignores this one click
                return
            gone_at.setdefault(o, Clock.t + RTT)
    f.target_object = click
    return f, b, items, gone_at, clicks


def run_fine(f, seconds):
    tf.run(f, seconds, step=0.02)                         # the real loop wakes when a decision is due


def test_pile_at_the_feet_is_fast():
    f, b, items, gone_at, clicks = pile(10)
    run_fine(f, 8.0)
    assert len(gone_at) == 10, f"only {len(gone_at)} of 10 picked up"
    t = sorted(gone_at.values())
    per_item = (t[-1] - t[0]) / (len(t) - 1)
    assert per_item <= 0.30, f"{per_item:.2f} s per item (was 0.51)"
    print("PASS: a pile of 10 at the feet -- %.2f s per item (was 0.51 s live)" % per_item)


def test_ignored_click_is_resent_soon():
    f, b, items, gone_at, clicks = pile(3, ignore_first_of=9300)
    run_fine(f, 6.0)
    assert len(gone_at) == 3, "a drop was left after one ignored click"
    c = [t for t, o in clicks if o == 9300]
    assert len(c) >= 2 and c[1] - c[0] <= 0.9, f"re-click after {c[1] - c[0]:.2f} s (was ~1.5)"
    assert 9300 not in b._loot_refused, "written off as 'not mine' after a single ignored click"
    print("PASS: an ignored click is re-sent after %.2f s (was ~1.5 s)" % (c[1] - c[0]))


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_pile_at_the_feet_is_fast, test_ignored_click_is_resent_soon):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
