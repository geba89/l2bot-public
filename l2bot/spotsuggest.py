"""Auto-suggest farm areas, avoid areas and a patrol route from what the bot SAW while farming
(2026-10-27). No AI: plain geometry over recorded data, so it is free, offline and exact.

While the brain farms, `SpotLog` records three things:
  - sightings: every few seconds, each live hostile on the radar adds 1 to its 200-unit cell
    (where the monsters spawn and wander -- the thing a map picture cannot show);
  - kills: where each mob we killed died (where farming actually WORKS);
  - trouble: where we gave a mob up (walled, casts refused, unreachable) or got stuck.

`suggest()` turns that into a proposal the console draws dashed for the user to Accept / Discard:
  1. trouble points grouped -> small avoid squares, unless the spot also pays (many kills there);
  2. heat per cell = sightings + KILL_WEIGHT x kills around where we stand, minus avoided cells;
  3. hot cells (>= HOT_FRACTION of the hottest) joined into 8-connected clusters, the best few kept;
  4. each cluster -> its convex hull grown by AREA_MARGIN = a farm area;
  5. patrol points = the hottest cells, spread >= WP_SPACING apart, snapped to walkable ground,
     ordered nearest-first + 2-opt, a point dropped when geodata finds no route to it.
Nothing is applied here: the console sends the accepted proposal through the normal map_edit."""
from __future__ import annotations

import collections
import math
import time

from . import zonepath

CELL = 200                # world units per heat cell
SAMPLE_EVERY = 3.0        # seconds between radar sightings samples
KILL_WEIGHT = 4.0         # a kill says 'farming works here' far more than a sighting does
HOT_FRACTION = 0.22       # a cell this hot relative to the hottest belongs to a farm area
MAX_AREAS = 3
AREA_MIN_SHARE = 0.15     # a cluster with less than this share of the best one's heat is dropped
AREA_MARGIN = 150.0       # farm area = cluster hull grown by this (mobs wander off their cell)
WP_SPACING = 600.0        # patrol points at least this far apart
MAX_WPS = 6
TROUBLE_JOIN = 300.0      # trouble events this close are one place
AVOID_HALF = 175.0        # suggested avoid square: 350 x 350
MIN_SAMPLES = 40          # ~2 minutes of sightings ...
MIN_KILLS = 5             # ... and a few kills before a suggestion means anything


class SpotLog:
    """What the bot saw while farming. In memory, bounded; reset with forget()."""

    def __init__(self):
        self.forget()

    def forget(self) -> None:
        self.sight = collections.Counter()           # (cx, cy) -> sightings
        self.kills = collections.deque(maxlen=3000)  # (x, y)
        self.trouble = collections.deque(maxlen=600)  # (x, y, kind)
        self.samples = 0
        self.since = time.time()
        self._next = 0.0

    @staticmethod
    def cell(x: float, y: float):
        return int(math.floor(x / CELL)), int(math.floor(y / CELL))

    def sample(self, radar, now: float) -> None:
        """Count the live hostiles on the radar into their cells, every SAMPLE_EVERY seconds."""
        if radar is None or now < self._next or not (radar.x or radar.y):
            return
        self._next = now + SAMPLE_EVERY
        self.samples += 1
        for b in radar.blips:
            if getattr(b, "kind", None) == 1 and not getattr(b, "dead", False):   # BLIP_HOSTILE
                self.sight[self.cell(b.x, b.y)] += 1

    def kill(self, x: float, y: float) -> None:
        if x or y:
            self.kills.append((float(x), float(y)))

    def note_trouble(self, x: float, y: float, kind: str) -> None:
        if x or y:
            self.trouble.append((float(x), float(y), kind))

    def stats(self) -> dict:
        return {"samples": self.samples, "kills": len(self.kills), "trouble": len(self.trouble),
                "minutes": round((time.time() - self.since) / 60.0, 1)}


def _hull(pts):
    """Convex hull (monotone chain), counter-clockwise."""
    pts = sorted(set(pts))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _walkable(geo, x: float, y: float, z: int) -> bool:
    if geo is None or not getattr(geo, "available", False):
        return True
    gx, gy = geo.geoX(int(x)), geo.geoY(int(y))
    if geo._region(gx, gy) is None:
        return False
    nswe, _ = geo._cell_geo(gx, gy, z)
    return nswe != 0


def _snap(geo, x: float, y: float, z: int, reach: int = 240):
    """The nearest walkable point to (x, y) within `reach`, or None."""
    if _walkable(geo, x, y, z):
        return x, y
    for r in range(32, reach + 1, 32):
        for k in range(16):
            a = k / 16 * 2 * math.pi
            px, py = x + r * math.cos(a), y + r * math.sin(a)
            if _walkable(geo, px, py, z):
                return px, py
    return None


def _order(start, pts):
    """Open route through pts: nearest-first from start, then 2-opt to untangle crossings."""
    left, route, cur = list(pts), [], start
    while left:
        nxt = min(left, key=lambda p: math.hypot(p[0] - cur[0], p[1] - cur[1]))
        left.remove(nxt)
        route.append(nxt)
        cur = nxt
    d = lambda a, b: math.hypot(a[0] - b[0], a[1] - b[1])
    improved = True
    while improved:
        improved = False
        for i in range(len(route) - 2):
            for j in range(i + 2, len(route)):
                a, b = route[i], route[i + 1]
                c = route[j]
                nd = route[j + 1] if j + 1 < len(route) else None
                old = d(a, b) + (d(c, nd) if nd else 0)
                new = d(a, c) + (d(b, nd) if nd else 0)
                if new < old - 1:
                    route[i + 1:j + 1] = reversed(route[i + 1:j + 1])
                    improved = True
    return route


def suggest(log: SpotLog, me, avoid=None, geo=None, radius: float = 2500.0) -> dict:
    """The proposal around `me` = (x, y, z): {ok, hunt, avoid, wps, heat, notes} -- or {ok: False,
    error} when there is not enough data yet. `avoid` = the avoid areas already drawn (their cells
    are not farmed, their trouble is already handled)."""
    mx, my = float(me[0]), float(me[1])
    mz = int(me[2]) if len(me) > 2 and me[2] is not None else 0
    avoid = [[(float(p[0]), float(p[1])) for p in a] for a in (avoid or []) if len(a) >= 3]

    def near(x, y):
        return math.hypot(x - mx, y - my) <= radius
    kills = [k for k in log.kills if near(*k)]
    if log.samples < MIN_SAMPLES or len(kills) < MIN_KILLS:
        return {"ok": False, "error": "not enough data yet: %d samples (need %d, ~2 min) and %d kills here "
                "(need %d) -- farm the spot a few more minutes, then ask again"
                % (log.samples, MIN_SAMPLES, len(kills), MIN_KILLS)}

    # 1. avoid squares where trouble keeps happening (and farming does not pay) -- FIRST, so no
    #    cell ends up both farmed and avoided
    groups = []
    for x, y, kind in log.trouble:
        if not near(x, y) or any(zonepath._in_poly(x, y, a) for a in avoid):
            continue
        for g in groups:
            if math.hypot(g["x"] - x, g["y"] - y) <= TROUBLE_JOIN:
                g["n"] += 1
                g["x"] += (x - g["x"]) / g["n"]
                g["y"] += (y - g["y"]) / g["n"]
                g["kinds"].add(kind)
                break
        else:
            groups.append({"x": x, "y": y, "n": 1, "kinds": {kind}})
    new_avoid, notes = [], []
    for g in groups:
        if g["n"] < 2 and "stuck" not in g["kinds"]:
            continue                              # one give-up is bad luck, not a place to avoid
        if math.hypot(g["x"] - mx, g["y"] - my) <= AVOID_HALF * 1.5:
            continue                              # never box in where we stand
        paid = sum(1 for k in kills if math.hypot(k[0] - g["x"], k[1] - g["y"]) <= TROUBLE_JOIN)
        if paid >= 2 * g["n"]:
            continue                              # trouble, but it pays: keep farming it
        x0, y0 = g["x"] - AVOID_HALF, g["y"] - AVOID_HALF
        x1, y1 = g["x"] + AVOID_HALF, g["y"] + AVOID_HALF
        new_avoid.append([[int(x0), int(y0)], [int(x1), int(y0)], [int(x1), int(y1)], [int(x0), int(y1)]])
        notes.append("avoid (%d,%d): %d x %s" % (g["x"], g["y"], g["n"], "/".join(sorted(g["kinds"]))))

    # 2. heat
    heat = collections.Counter()
    for c, n in log.sight.items():
        cx, cy = (c[0] + 0.5) * CELL, (c[1] + 0.5) * CELL
        if near(cx, cy):
            heat[c] += n
    kcell = collections.Counter(SpotLog.cell(*k) for k in kills)
    for c, n in kcell.items():
        heat[c] += KILL_WEIGHT * n
    for c in list(heat):                      # nothing inside a drawn avoid area is farmed
        cx, cy = (c[0] + 0.5) * CELL, (c[1] + 0.5) * CELL
        if any(zonepath._in_poly(cx, cy, a) for a in avoid + new_avoid):
            del heat[c]
    if not heat:
        return {"ok": False, "error": "no monsters seen around here yet"}
    top = max(heat.values())
    hot = {c for c, h in heat.items() if h >= HOT_FRACTION * top}

    # 3. clusters (8-connected)
    clusters, seen = [], set()
    for c in sorted(hot, key=lambda c: -heat[c]):
        if c in seen:
            continue
        comp, stack = [], [c]
        seen.add(c)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    n = (cur[0] + dx, cur[1] + dy)
                    if n in hot and n not in seen:
                        seen.add(n)
                        stack.append(n)
        clusters.append((sum(heat[k] for k in comp), comp))
    clusters.sort(key=lambda t: -t[0])
    best = clusters[0][0]
    clusters = [t for t in clusters[:MAX_AREAS] if t[0] >= AREA_MIN_SHARE * best]

    # 4. farm areas
    hunt = []
    for _, comp in clusters:
        corners = [((c[0] + i) * CELL, (c[1] + j) * CELL) for c in comp for i in (0, 1) for j in (0, 1)]
        h = _hull(corners)
        hunt.append([[int(p[0]), int(p[1])] for p in zonepath.grow(h, AREA_MARGIN)])

    # 5. patrol route over the hottest cells
    picks = []
    for c in sorted((c for _, comp in clusters for c in comp), key=lambda c: -heat[c]):
        x, y = (c[0] + 0.5) * CELL, (c[1] + 0.5) * CELL
        if all(math.hypot(x - p[0], y - p[1]) >= WP_SPACING for p in picks):
            picks.append((x, y))
        if len(picks) >= MAX_WPS:
            break
    snapped = [s for s in (_snap(geo, x, y, mz) for x, y in picks) if s is not None]
    route = _order((mx, my), snapped)
    wps, prev = [], (mx, my)
    geo_on = geo is not None and getattr(geo, "available", False)
    for p in route:
        ok = True
        if geo_on:
            try:
                ok = bool(geo.can_move(int(prev[0]), int(prev[1]), mz, int(p[0]), int(p[1]))
                          or geo.find_path(int(prev[0]), int(prev[1]), mz, int(p[0]), int(p[1]),
                                           max_nodes=30000, deadline=0.4))
            except Exception:
                ok = True                          # a geodata hiccup must not empty the route
        if ok:
            wps.append([int(p[0]), int(p[1])])
            prev = p
        else:
            notes.append("patrol point (%d,%d) dropped: no route to it" % p)
    if len(wps) < 2:
        notes.append("one hot spot -- no patrol needed, the farm area does it")
        wps = []

    notes.insert(0, "%d farm area(s) from %d samples / %d kills; %d patrol point(s); %d avoid area(s)"
                 % (len(hunt), log.samples, len(kills), len(wps), len(new_avoid)))
    cells = [[int((c[0] + 0.5) * CELL), int((c[1] + 0.5) * CELL), round(h / top, 2)]
             for c, h in heat.items() if h >= 0.05 * top]
    return {"ok": True, "hunt": hunt, "avoid": new_avoid, "wps": wps, "heat": cells,
            "cell": CELL, "notes": notes}
