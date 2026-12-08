"""Avoid areas found in the GEODATA itself (2026-11-02) -- the obstacles the Map picture shows.

The Map paints walls, rocks, houses and cliffs from the server's geodata; until now the user still
had to draw avoid areas round them by hand. `obstacles()` finds them:

  1. FLOOD-FILL the walkable ground from where the character stands, with the pathfinder's own
     step rule (the cell's NSWE flags, at most MAX_CLIMB up or down per 16-unit step) -- so
     "walkable" here means exactly what GeoData.find_path can walk.
  2. Every cell WITH geodata that the fill never reached is an obstacle: a rock or house (cells
     closed on all sides), a cliff or ledge on another floor, a pocket walled off from us.
     So is a cell the fill DID reach that has a wall on any side (WALLED_BAD): a steep slope is
     drawn as cross-hatched walls -- each cell shut uphill/downhill but open sideways -- so the
     fill creeps in along the contour and the first version left every slope and small hatched
     rock out (user's screenshots 2026-11-03: "there are more obstacles there").
     Cells with no geodata at all are unknown, not obstacles, and are left alone.
  3. Cells -> BLOCK x BLOCK blocks (64 units), a block counts when most of its cells are blocked;
     8-connected blocks are one obstacle. Small ones (a tree, a pillar) are dropped: the A*
     already walks round those, and an avoid area for each would only slow the corner router.
  4. Each obstacle -> its convex hull. When the hull would cover too much WALKABLE ground (an
     L-shaped cliff, a ring of rocks), the obstacle is cut in two along its longer side and each
     half is tried again -- so an outline never hides farmable ground behind it.

Thin walls (a fence = closed EDGES between two walkable cells) are NOT areas: there is no ground to
cover, and the pathfinder handles them. Nothing is applied here: like spotsuggest, the console
shows the result dashed for the user to Accept / Discard.

Pure Python over GeoData's cell reader; run from the web thread (seconds for a big area), never
from the brain tick.
"""
from __future__ import annotations

import collections
import time

from . import zonepath
from .spotsuggest import _hull
from .geodata import GeoData, NSWE_ALL, NSWE_EAST, NSWE_NORTH, NSWE_SOUTH, NSWE_WEST, WORLD_MIN_X, WORLD_MIN_Y

MAX_CLIMB = 64            # same as GeoData.find_path / can_move: more than this per step is a wall
BLOCK = 4                 # geodata cells per block side (4 x 16 = 64 world units)
BLOCK_FULL = 0.25         # a block is an obstacle when at least this share of its geo cells is (0.5 missed
                          # a 64-unit rock lying across four blocks: a quarter of it in each)
HOLE_MAX = 25             # open ground walled in on every side by obstacle blocks, at most this many
                          # blocks (320x320), is part of the obstacle: a hollow ring of rock has an
                          # open inside the fill reaches through a gap -- the area covers it whole
MIN_BLOCKS = 2            # an obstacle smaller than this many blocks (one 64x64 block: a tree) is left to
                          # the A* alone; 4 dropped the 128x128 rocks the user counts as obstacles
WALLED_BAD = True         # a reached cell walled on any side counts as obstacle ground (see 2. above)
HIDE_MAX = 0              # an outline may cover NO walkable block (2 left a wedge of farm ground in an
HIDE_SHARE = 0.0          # L-cliff's elbow; strict costs ~4 more areas on a real farm area), else it is split
MAX_DEPTH = 7             # ... at most this many times (then that piece is dropped)
ZONE_GROW = 64            # with farm areas drawn, only ground inside them (grown by this) is judged:
                          # the bot never pulls outside a farm area anyway, so a cliff out there
                          # would only add corners to the router
MAX_AREAS = 80            # the biggest this many are proposed (each one adds corners to the router;
                          # 69 on a real rocky farm area routed in p95 ~30 ms after the lazy router)
FILL_MARGIN = 800         # the fill runs this far beyond the area judged, so ground reached only
                          # round the outside of the box is not taken for an obstacle
MAX_SPAN = 7000           # the area judged is at most this wide (a farm area, not a whole map)


def _bounds(me, zones, radius):
    """World box to judge: the farm areas' bounding box (+300), else `radius` round us."""
    pts = [p for z in (zones or []) for p in z]
    if pts:
        x0 = min(p[0] for p in pts) - 300
        x1 = max(p[0] for p in pts) + 300
        y0 = min(p[1] for p in pts) - 300
        y1 = max(p[1] for p in pts) + 300
    else:
        x0, x1, y0, y1 = me[0] - radius, me[0] + radius, me[1] - radius, me[1] + radius
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2                   # never more than MAX_SPAN across
    hw, hh = min(MAX_SPAN, x1 - x0) / 2, min(MAX_SPAN, y1 - y0) / 2
    return cx - hw, cy - hh, cx + hw, cy + hh


def _fill(geo, gx0, gy0, z0, lo_x, lo_y, hi_x, hi_y, deadline):
    """BFS over walkable cells from (gx0, gy0) inside the cell box. Returns ({cell: z reached at},
    complete) -- the z picks the right floor when the wall flags are read for a multi-layer cell."""
    seen = {(gx0, gy0)}
    zof = {(gx0, gy0): z0}
    q = collections.deque([(gx0, gy0)])
    steps = ((1, 0, NSWE_EAST), (-1, 0, NSWE_WEST), (0, 1, NSWE_SOUTH), (0, -1, NSWE_NORTH))
    cell = geo._cell_geo
    n = 0
    while q:
        cx, cy = q.popleft()
        n += 1
        if (n & 1023) == 0 and time.perf_counter() > deadline:
            return zof, False
        cz = zof[(cx, cy)]
        nswe = cell(cx, cy, cz)[0]
        for dx, dy, need in steps:
            if not nswe & need:
                continue
            nx, ny = cx + dx, cy + dy
            if (nx, ny) in seen or nx < lo_x or nx > hi_x or ny < lo_y or ny > hi_y:
                continue
            if geo._region(nx, ny) is None:
                continue                                     # no geodata: not ground we know
            nz = cell(nx, ny, cz)[1]
            if abs(nz - cz) > MAX_CLIMB:
                continue
            seen.add((nx, ny))
            zof[(nx, ny)] = nz
            q.append((nx, ny))
    return zof, True


def _components(blocks):
    """8-connected groups of a set of (bx, by)."""
    out, seen = [], set()
    for b in blocks:
        if b in seen:
            continue
        comp, stack = [], [b]
        seen.add(b)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    nb = (cur[0] + dx, cur[1] + dy)
                    if nb in blocks and nb not in seen:
                        seen.add(nb)
                        stack.append(nb)
        out.append(comp)
    return out


def _holes(blocked, bx0, by0, bx1, by1):
    """Groups of non-obstacle blocks that cannot reach the box's edge without crossing an obstacle
    block (4-connected: a diagonal gap between two rock blocks is no way out at this scale)."""
    out = set()
    q = collections.deque()
    for bx in range(bx0, bx1 + 1):
        for by in (by0, by1):
            if (bx, by) not in blocked and (bx, by) not in out:
                out.add((bx, by)); q.append((bx, by))
    for by in range(by0, by1 + 1):
        for bx in (bx0, bx1):
            if (bx, by) not in blocked and (bx, by) not in out:
                out.add((bx, by)); q.append((bx, by))
    while q:
        cx, cy = q.popleft()
        for nx, ny in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
            if bx0 <= nx <= bx1 and by0 <= ny <= by1 and (nx, ny) not in blocked and (nx, ny) not in out:
                out.add((nx, ny)); q.append((nx, ny))
    inner = {(bx, by) for bx in range(bx0, bx1 + 1) for by in range(by0, by1 + 1)
             if (bx, by) not in blocked and (bx, by) not in out}
    groups = []
    while inner:
        b = inner.pop()
        g, stack = {b}, [b]
        while stack:
            cx, cy = stack.pop()
            for nb in ((cx + 1, cy), (cx - 1, cy), (cx, cy + 1), (cx, cy - 1)):
                if nb in inner:
                    inner.discard(nb); g.add(nb); stack.append(nb)
        groups.append(g)
    return groups


def _area(poly) -> float:
    s = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _hidden(hull, comp, free, to_world) -> int:
    """How many WALKABLE blocks (`free`) the outline would cover -- ground the bot could farm."""
    xs = [b[0] for b in comp]
    ys = [b[1] for b in comp]
    n = 0
    for bx in range(min(xs), max(xs) + 1):
        for by in range(min(ys), max(ys) + 1):
            if (bx, by) in free:
                cx, cy = to_world(bx + 0.5, by + 0.5)
                if zonepath._in_poly(cx, cy, hull):
                    n += 1
    return n


def _outline(comp, to_world, free, depth=0):
    """Convex outlines covering `comp` (a list of blocks), split until each one hides (almost) no
    walkable ground: at most HIDE_MAX blocks, or HIDE_SHARE of the obstacle's own size. A share of
    the HULL's area was tried first and was wrong for big cliffs -- a quarter of a big triangle
    is a lot of farm ground (seen on the user's real farm area, 2026-11-02).
    MIN_BLOCKS judges the whole OBSTACLE (depth 0) only: a piece cut off a big one is kept however
    small -- dropping those lost a walled-off rock that needed one split to fit tightly."""
    if depth == 0 and len(comp) < MIN_BLOCKS:
        return []
    corners = [to_world(bx + i, by + j) for bx, by in comp for i in (0, 1) for j in (0, 1)]
    hull = _hull(corners)                                  # convex hull (monotone chain)
    ok = _hidden(hull, comp, free, to_world) <= max(HIDE_MAX, HIDE_SHARE * len(comp))
    if ok or depth >= MAX_DEPTH:
        return [hull] if ok else []
    xs = [b[0] for b in comp]
    ys = [b[1] for b in comp]
    if max(xs) - min(xs) >= max(ys) - min(ys):              # cut across the longer side
        mid = (min(xs) + max(xs)) / 2
        halves = ([b for b in comp if b[0] <= mid], [b for b in comp if b[0] > mid])
    else:
        mid = (min(ys) + max(ys)) / 2
        halves = ([b for b in comp if b[1] <= mid], [b for b in comp if b[1] > mid])
    out = []
    for h in halves:
        for part in _components(set(h)):
            out += _outline(part, to_world, free, depth + 1)
    return out



def obstacles(geo, me, zones=None, avoid=None, radius: float = 1600.0, budget: float = 8.0) -> dict:
    """Avoid areas for the obstacles round the farm area (or `radius` round `me` = (x, y, z) when
    no farm area is drawn): {ok, avoid: [[[x, y], ...], ...], notes} or {ok: False, error}.
    `avoid` = the areas already drawn: an obstacle mostly inside one is not proposed again."""
    if geo is None or not getattr(geo, "available", False):
        return {"ok": False, "error": "no geodata loaded -- set geodata_source (Advanced) to the server's geodata folder"}
    mx, my = float(me[0]), float(me[1])
    mz = int(me[2]) if len(me) > 2 and me[2] is not None else 0
    gx0, gy0 = GeoData.geoX(int(mx)), GeoData.geoY(int(my))
    if geo._region(gx0, gy0) is None:
        return {"ok": False, "error": "no geodata where the character stands"}
    t0 = time.perf_counter()
    x0, y0, x1, y1 = _bounds((mx, my), zones, radius)
    # the judged box in cells, aligned to whole blocks; the fill box is FILL_MARGIN bigger
    bx0, by0 = GeoData.geoX(int(x0)) // BLOCK, GeoData.geoY(int(y0)) // BLOCK
    bx1, by1 = GeoData.geoX(int(x1)) // BLOCK, GeoData.geoY(int(y1)) // BLOCK
    m = FILL_MARGIN // 16
    lo_x = min(bx0 * BLOCK, gx0) - m
    lo_y = min(by0 * BLOCK, gy0) - m
    hi_x = max((bx1 + 1) * BLOCK, gx0) + m
    hi_y = max((by1 + 1) * BLOCK, gy0) + m
    z0 = geo._cell_geo(gx0, gy0, mz)[1]
    reached, complete = _fill(geo, gx0, gy0, z0, lo_x, lo_y, hi_x, hi_y, t0 + budget)
    if not complete:
        return {"ok": False, "error": "the area is too big to judge in %.0f s -- draw a smaller farm area" % budget}

    def to_world(bx, by):
        """Block coordinates (fractions allowed: +0.5 = the block's centre) -> world units. A geo
        cell's west/north edge is cell * 16 + WORLD_MIN (GeoData.worldX gives its centre, +8)."""
        return bx * BLOCK * 16 + WORLD_MIN_X, by * BLOCK * 16 + WORLD_MIN_Y

    farm = [zonepath.grow([(float(p[0]), float(p[1])) for p in z], ZONE_GROW)
            for z in (zones or []) if len(z) >= 3]
    blocked, free = set(), set()
    for by in range(by0, by1 + 1):
        for bx in range(bx0, bx1 + 1):
            if farm:
                wx, wy = to_world(bx + 0.5, by + 0.5)
                if not any(zonepath._in_poly(wx, wy, z) for z in farm):
                    continue                                 # outside every farm area: not judged
            known = bad = 0
            for gy in range(by * BLOCK, by * BLOCK + BLOCK):
                for gx in range(bx * BLOCK, bx * BLOCK + BLOCK):
                    if geo._region(gx, gy) is None:
                        continue                             # no geodata: unknown, not blocked
                    known += 1
                    rz = reached.get((gx, gy))
                    if rz is None:
                        bad += 1                             # never reached: rock / cliff / pocket
                    elif WALLED_BAD and geo._cell_geo(gx, gy, rz)[0] != NSWE_ALL:
                        bad += 1                             # reached, but a wall on some side: slope
            if known and bad >= BLOCK_FULL * BLOCK * BLOCK:
                blocked.add((bx, by))
            elif known:
                free.add((bx, by))

    for hole in _holes(blocked, bx0, by0, bx1, by1):
        if len(hole) <= HOLE_MAX and (gx0 // BLOCK, gy0 // BLOCK) not in hole:
            blocked.update(hole)                             # the inside of a ring of rock
            free.difference_update(hole)

    have = [[(float(p[0]), float(p[1])) for p in a] for a in (avoid or []) if len(a) >= 3]
    polys = []
    for comp in _components(blocked):
        for hull in _outline(comp, to_world, free):
            if zonepath._in_poly(mx, my, hull):
                continue                                     # never box in where we stand
            cx = sum(p[0] for p in hull) / len(hull)
            cy = sum(p[1] for p in hull) / len(hull)
            if any(zonepath._in_poly(cx, cy, a) for a in have):
                continue                                     # already drawn by the user
            polys.append(hull)
    polys.sort(key=lambda h: -_area(h))
    dropped = max(0, len(polys) - MAX_AREAS)
    polys = polys[:MAX_AREAS]
    out = [[[int(round(x)), int(round(y))] for x, y in h] for h in polys]
    notes = ["%d obstacle area(s) from geodata%s (%.1f s)" % (
        len(out), "" if not dropped else ", %d smaller ones left to the pathfinder" % dropped,
        time.perf_counter() - t0)]
    if not out:
        notes = ["no obstacles worth an avoid area here -- the pathfinder handles the small ones"]
    # ONLY avoid: no "hunt" / "wps" keys at all -- a key sent to map_edit REPLACES that list, and the
    # farm areas / patrol route must stay exactly as the user drew them
    return {"ok": True, "avoid": out, "notes": notes, "kind": "obstacles"}
