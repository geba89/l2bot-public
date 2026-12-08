"""Areas drawn on the Map tab (2026-10-27, swamp of screams): with a farm area only the mobs inside
it are pulled -- the nearer one outside is left -- nothing inside an avoid area is pulled or looted,
an idle bot outside the area walks back into it, and a mob already hitting us is fought anyway.
Walks go ROUND avoid areas, and a drop across one is not clicked (the server walks a pickup straight).
Virtual clock. Run: python test_zones.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot import zonepath
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Blip, BLIP_ITEM
import test_festival as tf
import test_rest_spot as tr
from test_festival import GroupFrame, Clock

SQUARE = [[300, -300], [900, -300], [900, 300], [300, 300]]          # a farm area east of us
PIT = [[-500, -500], [-100, -500], [-100, 500], [-500, 500]]          # an avoid area west of us


def brain(mobs, **over):
    f = GroupFrame(mobs)
    kw = dict(enabled=True, mode="farm", loot=True, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
              use_melee=True, player_attack=True, max_range=2000)
    kw.update(over)
    b = FarmBrain(f, FarmConfig(**kw)); b._geo = None
    b._radar = f.read_radar()
    tf.brain = b
    return f, b


def test_polygon_math():
    assert FarmBrain._in_poly(500, 0, [tuple(p) for p in SQUARE])
    assert not FarmBrain._in_poly(100, 0, [tuple(p) for p in SQUARE])
    assert FarmBrain._polys([[[0, 0], [1, 1]]]) == [], "two points is no area"
    print("PASS: point-in-area and area validation")


def test_only_inside_the_farm_area_and_never_in_the_pit():
    mobs = {1: [150, 0, 20001, 3000],          # nearest, but outside the farm area
            2: [600, 0, 20001, 3000],          # inside the farm area
            3: [-300, 0, 20001, 3000]}         # inside the avoid area
    f, b = brain(mobs, hunt_zones=[SQUARE], avoid_zones=[PIT])
    assert b._nearest_hostile().obj == 2
    f, b = brain(mobs, avoid_zones=[PIT])      # avoid only: anything but the pit
    assert b._nearest_hostile().obj == 1
    del mobs[1], mobs[2]
    f, b = brain(mobs, avoid_zones=[PIT])
    assert b._nearest_hostile() is None, "pulled a mob from the avoid area"
    assert b._nearest_hostile(ignore_farm=True).obj == 3, "a mob hitting us from the pit must be fought"
    print("PASS: farm area only, never the avoid area -- but DEFEND still sees everything")


def test_drop_in_the_pit_is_left():
    f, b = brain({}, avoid_zones=[PIT])
    f.read_radar = lambda: tf.Radar(0, 0, [Blip(77, -300, 0, BLIP_ITEM, False, z=0, type_id=57, name=""),
                                           Blip(78, 200, 0, BLIP_ITEM, False, z=0, type_id=57, name="")], z=0)
    b._radar = f.read_radar()
    for _ in range(4):
        b._loot_step(); Clock.t += 1.0
    clicked = [c[2] for c in f.calls if c[1] == "target_object"]
    assert 78 in clicked and 77 not in clicked, clicked
    print("PASS: a drop inside the avoid area is left where it is")


def test_idle_outside_walks_back_into_the_area():
    f = tr.TripFrame()                                   # walks; starts at START, no mobs
    sx, sy = tr.START
    area = [[sx + 1500, sy - 400], [sx + 2500, sy - 400], [sx + 2500, sy + 400], [sx + 1500, sy + 400]]
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0,
                                hand_delay=(0.0, 0.0), use_melee=False, hunt_zones=[area])); b._geo = None
    tf.brain = b
    tf.run(f, 25.0)
    assert FarmBrain._in_poly(f.x, f.y, [tuple(p) for p in area]), f"still outside: ({f.x:.0f}, {f.y:.0f})"
    print("PASS: idle outside the farm area -> walks back into it")


def test_detour_geometry():
    box = [(-200.0, -200.0), (200.0, -200.0), (200.0, 200.0), (-200.0, 200.0)]
    assert zonepath.detour(-1000, 500, 1000, 500, [box]) is None, "a clear line needs no detour"
    chain = zonepath.detour(-1000, 0, 1000, 0, [box], margin=100)
    assert chain, "a line through the box must go round it"
    pts = [(-1000, 0)] + chain + [(1000, 0)]
    for a, b in zip(pts, pts[1:]):
        assert not zonepath.crosses(a[0], a[1], b[0], b[1], box), (a, b)
    assert all(abs(c[1]) >= 280 for c in chain), f"corners keep the margin: {chain}"
    # concave (an L) drawn clockwise: still a clean way round
    ell = [(0, 0), (0, 600), (200, 600), (200, 200), (600, 200), (600, 0)]
    chain = zonepath.detour(300, -300, 100, 900, [ell], margin=80)
    pts = [(300, -300)] + chain + [(100, 900)]
    for a, b in zip(pts, pts[1:]):
        assert not zonepath.crosses(a[0], a[1], b[0], b[1], ell), (a, b)
    # standing inside one / heading into one on purpose: no obstacle for that walk
    assert zonepath.detour(0, 0, 1000, 0, [box]) is None
    assert zonepath.detour(-1000, 0, 0, 0, [box]) is None
    print("PASS: the way round a box and an L keeps clear; inside start / target is free")


class TrackFrame(tr.TripFrame):
    """TripFrame that remembers every position it walked through."""
    def __init__(self):
        super().__init__()
        self.path = []

    def step(self):
        super().step()
        self.path.append((self.x, self.y))


def test_walk_back_into_the_area_goes_round_the_pit():
    f = TrackFrame()
    sx, sy = tr.START
    area = [[sx + 1500, sy - 400], [sx + 2500, sy - 400], [sx + 2500, sy + 400], [sx + 1500, sy + 400]]
    pit = [[sx + 500, sy - 300], [sx + 1000, sy - 300], [sx + 1000, sy + 300], [sx + 500, sy + 300]]
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0,
                                hand_delay=(0.0, 0.0), use_melee=False, hunt_zones=[area],
                                avoid_zones=[pit])); b._geo = None
    tf.brain = b
    tf.run(f, 40.0)
    poly = [tuple(p) for p in pit]
    inside = [p for p in f.path if FarmBrain._in_poly(p[0], p[1], poly)]
    assert not inside, f"walked through the pit at {inside[0]}"
    assert FarmBrain._in_poly(f.x, f.y, [tuple(p) for p in area]), f"never arrived: ({f.x:.0f}, {f.y:.0f})"
    print("PASS: the walk back into the farm area goes round the avoid area, not through it")


def test_drop_beyond_the_pit_is_left():
    f, b = brain({}, avoid_zones=[PIT])
    f.read_radar = lambda: tf.Radar(0, 0, [Blip(77, -700, 0, BLIP_ITEM, False, z=0, type_id=57, name=""),
                                           Blip(78, 200, 0, BLIP_ITEM, False, z=0, type_id=57, name="")], z=0)
    b._radar = f.read_radar()
    for _ in range(4):
        b._loot_step(); Clock.t += 1.0
    clicked = [c[2] for c in f.calls if c[1] == "target_object"]
    assert 78 in clicked and 77 not in clicked, clicked
    print("PASS: a drop on the far side of an avoid area is not clicked (no straight walk across)")


def test_patrol_route_from_another_spot_is_ignored():
    sx, sy = tr.START
    area = [[sx + 1500, sy - 400], [sx + 2500, sy - 400], [sx + 2500, sy + 400], [sx + 1500, sy + 400]]
    old = [[sx + 9000, sy + 3000], [sx + 9500, sy + 3500], [sx + 9800, sy + 2800]]   # the old spot
    f = tr.TripFrame()
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0,
                                hand_delay=(0.0, 0.0), use_melee=False, hunt_zones=[area],
                                waypoints=old, patrol=True)); b._geo = None
    tf.brain = b
    tf.run(f, 25.0)
    assert b._patrol_off and not b._patrolling(), "walked the old route"
    assert FarmBrain._in_poly(f.x, f.y, [tuple(p) for p in area]), f"not in the new area: ({f.x:.0f}, {f.y:.0f})"
    # the same check without farm areas: the nearest point 8,000+ away at START
    f = tr.TripFrame()
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0,
                                hand_delay=(0.0, 0.0), use_melee=False, waypoints=old, patrol=True)); b._geo = None
    tf.brain = b
    tf.run(f, 3.0)
    assert "away" in b._patrol_off, b._patrol_off
    # a route drawn IN the farm area is walked
    here = [[sx + 1600, sy - 300], [sx + 2400, sy - 300], [sx + 2400, sy + 300]]
    f = tr.TripFrame()
    b = FarmBrain(f, FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0,
                                hand_delay=(0.0, 0.0), use_melee=False, hunt_zones=[area],
                                waypoints=here, patrol=True)); b._geo = None
    tf.brain = b
    tf.run(f, 3.0)
    assert not b._patrol_off and b._patrolling()
    print("PASS: a patrol route saved at another spot is ignored; one in the farm area is walked")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_polygon_math, test_only_inside_the_farm_area_and_never_in_the_pit,
                  test_drop_in_the_pit_is_left, test_idle_outside_walks_back_into_the_area,
                  test_detour_geometry, test_walk_back_into_the_area_goes_round_the_pit,
                  test_drop_beyond_the_pit_is_left, test_patrol_route_from_another_spot_is_ignored):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
