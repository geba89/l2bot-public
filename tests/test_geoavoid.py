"""geoavoid: avoid areas found in the geodata (rocks, cliffs, walled-off pockets), and the router
skipping detour corners the character cannot stand on. Synthetic geodata, no client needed.
Run: python -m pytest tests/test_geoavoid.py -q"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from l2bot import geoavoid, zonepath
from l2bot.geodata import GeoData, NSWE_ALL

N = 120                                   # the world: N x N geodata cells (1920 x 1920 units)
GX0, GY0 = GeoData.geoX(0), GeoData.geoY(0)


def wx(i):
    """World x of cell column i (its centre)."""
    return GeoData.worldX(GX0 + i)


def wy(j):
    return GeoData.worldY(GY0 + j)


class FakeGeo:
    """Flat ground at z 0 with raised blocks (rock / cliff: z far above one step). Cells outside
    the N x N box have no geodata."""
    available = True

    def __init__(self, raised, walls=None):
        self.raised = raised              # {(i, j): z}
        self.walls = walls or {}          # {(i, j): nswe} -- a cell open only on some sides

    def _inside(self, gx, gy):
        return 0 <= gx - GX0 < N and 0 <= gy - GY0 < N

    def _region(self, gx, gy):
        return True if self._inside(gx, gy) else None

    def _cell_geo(self, gx, gy, z):
        k = (gx - GX0, gy - GY0)
        return self.walls.get(k, NSWE_ALL), self.raised.get(k, 0)

    def has_geo(self, x, y):
        return self._inside(GeoData.geoX(x), GeoData.geoY(y))

    def nswe(self, x, y, z):
        return NSWE_ALL

    def nearest_z(self, x, y, z):
        return self._cell_geo(GeoData.geoX(x), GeoData.geoY(y), z)[1]

    def can_move(self, x, y, z, tx, ty, max_climb=64):
        steps = int(max(abs(tx - x), abs(ty - y)) / 8) + 1
        prev = self.nearest_z(x, y, z)
        for k in range(1, steps + 1):
            cz = self.nearest_z(int(x + (tx - x) * k / steps), int(y + (ty - y) * k / steps), z)
            if abs(cz - prev) > max_climb:
                return False
            prev = cz
        return True


def box(i0, j0, i1, j1, z):
    return {(i, j): z for i in range(i0, i1) for j in range(j0, j1)}


ROCK = box(20, 20, 30, 30, 300)                                 # 160 x 160 rock
L_CLIFF = {**box(60, 10, 110, 18, 500), **box(102, 10, 110, 60, 500)}   # an L: top arm + right arm
PILLAR = box(50, 80, 52, 82, 300)                               # 32 x 32: the A* walks round it
ME = (wx(10), wy(100), 0)


def world():
    return FakeGeo({**ROCK, **L_CLIFF, **PILLAR})


def covered(polys, i, j):
    return any(zonepath._in_poly(wx(i), wy(j), p) for p in polys)


def test_rock_and_cliff_found_pillar_left_to_the_pathfinder():
    r = geoavoid.obstacles(world(), ME, radius=2000)
    assert r["ok"], r
    polys = r["avoid"]
    assert covered(polys, 25, 25), "the rock is not covered"
    assert covered(polys, 80, 14) and covered(polys, 106, 40), "the L-shaped cliff is not covered"
    assert not covered(polys, 51, 81), "a 2x2 pillar got its own area (the A* handles those)"
    # a proposal for the map ONLY ever carries avoid areas: no key that would replace the farm
    # areas or the patrol route when accepted
    assert "hunt" not in r and "wps" not in r


def test_outlines_hide_no_walkable_ground():
    """The first version took the convex hull of the whole L -- a triangle over the open ground in
    its elbow. Every outline must now hug its obstacle."""
    polys = geoavoid.obstacles(world(), ME, radius=2000)["avoid"]
    assert covered(polys, 80, 14) and covered(polys, 106, 40), "nothing found -- the test would pass vacuously"
    g = world()
    slop = geoavoid.BLOCK - 1                     # a half-rock 4x4 block counts whole: <= 3 cells over

    def near_obstacle(i, j):
        return any((i + di, j + dj) in g.raised for di in range(-slop, slop + 1) for dj in range(-slop, slop + 1))
    far = [(i, j) for i in range(N) for j in range(N)
           if (i, j) not in g.raised and covered(polys, i, j) and not near_obstacle(i, j)]
    assert not covered(polys, 85, 35), "the open ground inside the L's elbow is hidden"
    assert not far, "%d walkable cells hidden more than a block from any obstacle: %s" % (len(far), far[:10])


def test_only_inside_the_farm_area():
    # a farm area round the L only: the rock lies outside it -> not judged (never farmed anyway)
    zone = [[wx(55), wy(5)], [wx(115), wy(5)], [wx(115), wy(65)], [wx(55), wy(65)]]
    polys = geoavoid.obstacles(world(), (wx(70), wy(40), 0), zones=[zone])["avoid"]
    assert not covered(polys, 25, 25), "the rock outside the farm area was proposed"
    assert covered(polys, 80, 14), "the cliff inside the farm area was not"


def test_already_drawn_is_not_proposed_again():
    drawn = [[wx(18), wy(18)], [wx(32), wy(18)], [wx(32), wy(32)], [wx(18), wy(32)]]
    polys = geoavoid.obstacles(world(), ME, avoid=[drawn], radius=2000)["avoid"]
    assert covered(polys, 80, 14), "nothing found -- the test would pass vacuously"
    assert not any(zonepath._in_poly(wx(25), wy(25), p) for p in polys), "the drawn rock area came back"


def test_never_boxes_in_where_we_stand():
    me_on_rock = (wx(25), wy(25), 300)          # (stood on the rock top: everything else is "below")
    polys = geoavoid.obstacles(world(), me_on_rock, radius=2000).get("avoid", [])
    assert not covered(polys, 25, 25)


def test_no_geodata_is_a_clear_error():
    class NoGeo:
        available = False
    r = geoavoid.obstacles(NoGeo(), ME)
    assert not r["ok"] and "geodata" in r["error"]


def test_detour_skips_corners_we_cannot_stand_on():
    sq = [(0, 0), (400, 0), (400, 400), (0, 400)]
    a, b = (200, -300), (200, 700)                       # straight through the square
    free = zonepath.detour(a[0], a[1], b[0], b[1], [sq], margin=100)
    assert free, "no detour round a square in the way"
    # the west side's corners are inside a rock: the way round must go east
    east = zonepath.detour(a[0], a[1], b[0], b[1], [sq], margin=100, node_ok=lambda x, y: x > 200)
    assert east and all(x > 200 for x, _ in east), east
    # no corner usable at all -> no detour (the caller's geodata walk takes over)
    assert zonepath.detour(a[0], a[1], b[0], b[1], [sq], margin=100, node_ok=lambda x, y: False) is None


def test_hatched_slope_is_an_obstacle():
    """A steep slope is drawn as cross-hatched walls: every cell shut north/south, open east/west.
    The fill walks INTO it along the contour, so 'not reached' alone missed every slope (user's
    screenshot 2026-11-03). A reached cell with a wall on any side now counts as obstacle ground."""
    from l2bot.geodata import NSWE_EAST, NSWE_WEST
    slope = {(i, j): NSWE_EAST | NSWE_WEST for i in range(40, 70) for j in range(40, 52)}
    polys = geoavoid.obstacles(FakeGeo({}, slope), ME, radius=2000)["avoid"]
    assert covered(polys, 55, 46), "the hatched slope got no area"
    assert not covered(polys, 55, 60) and not covered(polys, 30, 46), "open ground beside it was covered"


def test_hollow_ring_of_rock_is_covered_whole():
    """A ring of rock with a gap: the fill reaches its open inside through the gap, so the inside
    is 'walkable' -- but it is a pocket in a rock, not farm ground. Small walled-in holes are filled."""
    ring = {}
    for i in range(40, 56):
        for j in range(40, 56):
            if (i in (40, 41, 54, 55) or j in (40, 41, 54, 55)) and not (j == 47 and i in (54, 55)):
                ring[(i, j)] = 300                       # 2 cells thick, a 1-cell gap on the east side
    polys = geoavoid.obstacles(FakeGeo(ring), ME, radius=2000)["avoid"]
    assert covered(polys, 41, 41), "the ring itself got no area"
    assert covered(polys, 48, 48), "the hollow inside the ring was left open"


def test_lazy_router_finds_the_same_shortest_way():
    """detour() tests segments and corners only when the A* reaches them. Check its route length
    against a plain eager Dijkstra over the same visibility graph, with corners vetoed too."""
    import heapq, math, random
    rnd = random.Random(7)
    polys = []
    for _ in range(25):
        x, y, w, h = rnd.uniform(0, 4000), rnd.uniform(0, 4000), rnd.uniform(60, 300), rnd.uniform(60, 300)
        polys.append([(x, y), (x + w, y), (x + w, y + h), (x, y + h)])

    def veto(x, y):
        return int(x / 97) % 5 != 0                     # an arbitrary ~20 % of corners unusable

    def eager(ux, uy, tx, ty):
        obs = [p for p in polys if not zonepath._in_poly(ux, uy, p) and not zonepath._in_poly(tx, ty, p)]
        if not any(zonepath.crosses(ux, uy, tx, ty, p) for p in obs):
            return None
        nodes = [c for p in obs for c in zonepath.grow(p, 120.0)
                 if not any(zonepath._in_poly(c[0], c[1], q) for q in obs) and veto(*c)]
        pts = [(ux, uy)] + nodes + [(tx, ty)]
        dist, heap = {0: 0.0}, [(0.0, 0)]
        while heap:
            d, i = heapq.heappop(heap)
            if d > dist.get(i, math.inf):
                continue
            for j in range(1, len(pts)):
                nd = d + math.dist(pts[i], pts[j])
                if nd < dist.get(j, math.inf) and not any(
                        zonepath.crosses(*pts[i], *pts[j], p) for p in obs):
                    dist[j] = nd
                    heapq.heappush(heap, (nd, j))
        return dist.get(len(pts) - 1)

    checked = 0
    for _ in range(150):
        u = (rnd.uniform(0, 4000), rnd.uniform(0, 4000))
        t = (rnd.uniform(0, 4000), rnd.uniform(0, 4000))
        want = eager(*u, *t)
        got = zonepath.detour(*u, *t, polys, node_ok=veto)
        if want is None or got is None:
            assert (want is None) == (got is None), (u, t, want, got)
            continue
        way = [u] + got + [t]
        assert abs(sum(math.dist(way[k], way[k + 1]) for k in range(len(way) - 1)) - want) < 1e-6, (u, t)
        checked += 1
    assert checked > 20, "too few detours to mean anything: %d" % checked
