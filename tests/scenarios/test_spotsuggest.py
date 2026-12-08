"""AUTO-SUGGEST (Map tab '🪄 suggest', 2026-10-27): from recorded sightings, kills and trouble the
bot proposes farm areas round the hot spots, avoid squares where trouble repeats without paying,
and a patrol route over the hottest cells. Synthetic recordings, no geodata. Run:
python test_spotsuggest.py"""
import random
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from l2bot import spotsuggest as ss
from l2bot.zonepath import _in_poly

ME = (10000, 10000, 0)
HOT_A = (10600, 10000)       # the best spot
HOT_B = (9000, 11000)        # a second, decent one
COLD = (11500, 8500)         # a mob now and then
WALL = (10000, 9000)         # mobs behind a wall: seen, refused, never killed


class R:                     # a radar stand-in
    def __init__(self, blips): self.x, self.y, self.blips = ME[0], ME[1], blips


class B:
    def __init__(self, x, y): self.x, self.y, self.kind, self.dead = x, y, 1, False


def recorded():
    random.seed(7)
    log = ss.SpotLog()
    t = 0.0
    for _ in range(80):                                   # 4 minutes of sightings
        blips = [B(HOT_A[0] + random.uniform(-200, 200), HOT_A[1] + random.uniform(-200, 200)) for _ in range(4)]
        blips += [B(HOT_B[0] + random.uniform(-150, 150), HOT_B[1] + random.uniform(-150, 150)) for _ in range(2)]
        blips += [B(WALL[0] + random.uniform(-60, 60), WALL[1] + random.uniform(-60, 60))]
        if random.random() < 0.1:
            blips.append(B(*COLD))
        log.sample(R(blips), t)
        t += ss.SAMPLE_EVERY
    for _ in range(30):
        log.kill(HOT_A[0] + random.uniform(-200, 200), HOT_A[1] + random.uniform(-200, 200))
    for _ in range(10):
        log.kill(HOT_B[0] + random.uniform(-150, 150), HOT_B[1] + random.uniform(-150, 150))
    for _ in range(3):
        log.note_trouble(WALL[0] + random.uniform(-80, 80), WALL[1] + random.uniform(-80, 80), "refused")
    return log


def inside_any(p, polys): return any(_in_poly(p[0], p[1], [tuple(q) for q in z]) for z in polys)


def test_areas_route_and_avoid():
    r = ss.suggest(recorded(), ME)
    assert r["ok"], r
    assert inside_any(HOT_A, r["hunt"]) and inside_any(HOT_B, r["hunt"]), r["hunt"]
    assert not inside_any(COLD, r["hunt"]), "a cold corner became a farm area"
    assert len(r["avoid"]) == 1 and inside_any(WALL, r["avoid"]), r["avoid"]
    assert not inside_any(ME[:2], r["avoid"]), "boxed in where we stand"
    assert len(r["wps"]) >= 2, r["wps"]
    for p in r["wps"]:
        assert inside_any(p, r["hunt"]), f"patrol point {p} outside the suggested areas"
    print("PASS: farm areas round both hot spots, an avoid square on the wall, %d patrol points (%s)"
          % (len(r["wps"]), r["notes"][0]))


def test_trouble_that_pays_is_kept():
    log = recorded()
    for _ in range(12):                                   # the wall spot turns out to pay well
        log.kill(WALL[0] + random.uniform(-80, 80), WALL[1] + random.uniform(-80, 80))
    r = ss.suggest(log, ME)
    assert not r["avoid"], "avoided a spot that pays"
    print("PASS: trouble where the kills come anyway is not avoided")


def test_drawn_avoid_area_is_respected():
    pit = [[HOT_B[0] - 400, HOT_B[1] - 400], [HOT_B[0] + 400, HOT_B[1] - 400],
           [HOT_B[0] + 400, HOT_B[1] + 400], [HOT_B[0] - 400, HOT_B[1] + 400]]
    r = ss.suggest(recorded(), ME, avoid=[pit])
    assert r["ok"] and not inside_any(HOT_B, r["hunt"]), "farmed inside an area the user marked to avoid"
    print("PASS: nothing is proposed inside an avoid area already drawn")


def test_not_enough_data():
    log = ss.SpotLog()
    log.sample(R([B(*HOT_A)]), 0.0)
    r = ss.suggest(log, ME)
    assert not r["ok"] and "not enough data" in r["error"], r
    print("PASS: too little data -> a clear 'farm a few more minutes' instead of a guess")


if __name__ == "__main__":
    for t in (test_areas_route_and_avoid, test_trouble_that_pays_is_kept, test_drawn_avoid_area_is_respected,
              test_not_enough_data):
        t()
    print("\nALL PASS")
