"""Patrol: back and forth (1 2 3 2 1) or loop (1 2 3 1), a point is really reached before the next
is taken, and a fight on the way does not count as "no progress". Virtual clock.
Run: python test_patrol.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar
import test_assist as ta
from test_assist import Clock

ROUTE = [[10000, 5000], [10600, 5000], [11200, 5000]]   # (0, 0) reads as "position unknown"


class WalkFrame(ta.AssistFrame):
    """Walks straight to the last move_to at 150 units/s; the radar shows where we are."""

    def __init__(self):
        super().__init__()
        self.x, self.y = ROUTE[0]
        self.dest = None

    def step(self, dt=0.1):
        if self.dest is None:
            return
        dx, dy = self.dest[0] - self.x, self.dest[1] - self.y
        d = (dx * dx + dy * dy) ** 0.5
        hop = 15.0 * dt / 0.1
        if d <= hop:
            self.x, self.y = self.dest; self.dest = None
        else:
            self.x += dx / d * hop; self.y += dy / d * hop

    def move_to(self, x, y):
        self.calls.append((Clock.t, "move_to", (x, y))); self.dest = (x, y)

    def read_radar(self): return Radar(int(self.x), int(self.y), [], z=0)


def setup(mode):
    f = WalkFrame()
    cfg = FarmConfig(enabled=True, mode="farm", patrol=True, patrol_mode=mode, waypoints=[list(p) for p in ROUTE],
                     farm_range=900, jitter=0.0, hand_delay=(0.0, 0.0))
    b = FarmBrain(f, cfg); b._geo = None
    b._wp = 0; b._anchor = tuple(ROUTE[0])
    return f, b


def walk(f, b, seconds, log=None):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= b._next:
            b._radar = f.read_radar()
            b._pos = (b._radar.x, b._radar.y)
            before = b._wp
            b._patrol_step(Clock.t)
            if log is not None and b._wp != before:
                log.append((before, round(f.x), round(f.y)))
        Clock.t = round(Clock.t + 0.1, 3)


def test_back_and_forth_and_really_reached():
    f, b = setup("pingpong")
    seen = []
    walk(f, b, 60.0, seen)
    order = [w for w, _, _ in seen]
    assert order[:6] == [0, 1, 2, 1, 0, 1], order
    for w, x, y in seen:                         # every point was reached before the next one
        px, py = ROUTE[w]
        assert ((x - px) ** 2 + (y - py) ** 2) ** 0.5 <= fb.FarmBrain.PATROL_ARRIVE, (w, x, y)
    print("PASS: back and forth 1-2-3-2-1, each point reached before the next")


def test_loop():
    f, b = setup("loop")
    seen = []
    walk(f, b, 40.0, seen)
    assert [w for w, _, _ in seen][:4] == [0, 1, 2, 0], seen
    print("PASS: loop 1-2-3-1")


def test_fight_on_the_way_is_not_no_progress():
    f, b = setup("pingpong")
    b._wp = 2; b._anchor = tuple(ROUTE[2])        # heading for point 3, 1200 away
    walk(f, b, 2.0)
    f.dest = None                                 # a FIGHT: 30 s of not walking the route
    Clock.t += 30.0
    walk(f, b, 2.0)
    assert b._wp == 2, "skipped the point because of the fight"
    print("PASS: a fight on the way does not count against the point")


def test_mobs_behind_are_left_for_the_way_back():
    from l2bot.shareframe import Blip, BLIP_HOSTILE
    f, b = setup("pingpong")
    b._wp = 2; b._anchor = tuple(ROUTE[2])           # walking east, toward point 3
    x, y = 10600, 5000
    behind = Blip(1, x - 500, y, BLIP_HOSTILE, False, z=0, type_id=20001, name="")
    near_behind = Blip(2, x - 200, y + 100, BLIP_HOSTILE, False, z=0, type_id=20001, name="")
    side = Blip(3, x + 50, y + 450, BLIP_HOSTILE, False, z=0, type_id=20001, name="")
    b._radar = Radar(x, y, [behind, side], z=0)
    assert b._nearest_hostile().obj == 3, "turned round for a mob behind"
    b._radar = Radar(x, y, [behind, near_behind, side], z=0)
    assert b._nearest_hostile().obj == 2, "a close mob behind should still be fought"
    b._radar = Radar(x, y, [behind], z=0)
    assert b._nearest_hostile() is None
    assert b._nearest_hostile(ignore_farm=True).obj == 1, "defend must still see it"
    print("PASS: mobs far behind on a leg are left for the way back; close ones and attackers are not")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_back_and_forth_and_really_reached, test_loop, test_fight_on_the_way_is_not_no_progress,
                  test_mobs_behind_are_left_for_the_way_back):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
