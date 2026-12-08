"""Walking ROUND the avoid areas drawn on the Map tab (2026-10-27, swamp of screams).

Avoid areas only decided what the bot pulls and loots; every walk was still a straight line (plus
geodata A* round walls), so a mob on the far side of a pit was approached straight through it.
This plans the way round with a tiny visibility graph: each avoid polygon is grown by `margin`,
its grown corners are the graph nodes, two nodes are linked when the segment between them crosses
no avoid area, and Dijkstra finds the shortest start -> target chain. The areas are a handful of
hand-drawn polygons with 4-8 corners each, so a full graph per walk costs well under a millisecond.

The geodata router still runs on every leg (`FarmBrain._walk_toward`): this module only picks the
next corner to head for, the walls between here and that corner are geodata's job."""
import heapq
import math


def _orient(ax, ay, bx, by, cx, cy) -> float:
    """> 0 if a->b->c turns left, < 0 right, 0 collinear."""
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _in_poly(x: float, y: float, pts) -> bool:
    """Point in polygon by ray casting (same rule as FarmBrain._in_poly)."""
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def crosses(ax: float, ay: float, bx: float, by: float, pts) -> bool:
    """Does the segment a-b pass through the polygon? A proper crossing of any edge, or the
    midpoint inside (a segment lying wholly inside crosses no edge). Touching a corner does not
    count -- the graph nodes sit `margin` outside anyway."""
    n = len(pts)
    for i in range(n):
        px, py = pts[i]
        qx, qy = pts[(i + 1) % n]
        d1 = _orient(ax, ay, bx, by, px, py)
        d2 = _orient(ax, ay, bx, by, qx, qy)
        d3 = _orient(px, py, qx, qy, ax, ay)
        d4 = _orient(px, py, qx, qy, bx, by)
        if ((d1 > 0) != (d2 > 0)) and d1 != 0 and d2 != 0 and ((d3 > 0) != (d4 > 0)) and d3 != 0 and d4 != 0:
            return True
    return _in_poly((ax + bx) / 2, (ay + by) / 2, pts)


def dist_to_poly(x: float, y: float, pts) -> float:
    """0 inside the polygon, else the distance to its nearest edge."""
    if _in_poly(x, y, pts):
        return 0.0
    best = math.inf
    n = len(pts)
    for i in range(n):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        ll = dx * dx + dy * dy
        t = 0.0 if ll == 0 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / ll))
        best = min(best, math.hypot(x - (ax + t * dx), y - (ay + t * dy)))
    return best


def grow(pts, margin: float) -> list:
    """Each corner pushed `margin` outward along its bisector, so a walk round the area keeps that
    much clearance (the user draws the edge of the pit; the character is not a point). Works for
    either winding and for concave corners; very sharp corners are capped at 3x margin so a spike
    drawn by a slipped click does not send the bot 2,000 units away."""
    n = len(pts)
    area2 = sum(pts[i][0] * pts[(i + 1) % n][1] - pts[(i + 1) % n][0] * pts[i][1] for i in range(n))
    sign = 1.0 if area2 > 0 else -1.0                 # CCW: outward normal of edge (dx,dy) is (dy,-dx)
    out = []
    for i in range(n):
        px, py = pts[i - 1]
        cx, cy = pts[i]
        nx_, ny_ = pts[(i + 1) % n]
        normals = []
        for (ax, ay), (bx, by) in (((px, py), (cx, cy)), ((cx, cy), (nx_, ny_))):
            dx, dy = bx - ax, by - ay
            ln = math.hypot(dx, dy) or 1.0
            normals.append((sign * dy / ln, -sign * dx / ln))
        bx_, by_ = normals[0][0] + normals[1][0], normals[0][1] + normals[1][1]
        bl = math.hypot(bx_, by_)
        if bl < 1e-6:                                 # a 180-degree spike: push along one normal
            bx_, by_, bl = normals[0][0], normals[0][1], 1.0
        bx_, by_ = bx_ / bl, by_ / bl
        cos_half = max(1.0 / 3.0, bx_ * normals[0][0] + by_ * normals[0][1])
        k = margin / cos_half
        out.append((cx + bx_ * k, cy + by_ * k))
    return out


_CORNER_CACHE: dict = {}


def _corners(polys, margin):
    """Every area's grown corners as (area index, (x, y), frozenset of the area indices the corner
    lies inside). The areas only change when the user edits the map, but testing every corner
    against every area on every walk was ~70 % of the router's time with the ~70 areas a geodata
    scan proposes (2026-11-03) -- so it is worked out once per set of areas. Which areas count as
    obstacles differs per walk (not the one we stand in), hence the index sets, not a yes/no."""
    key = (tuple(tuple((float(x), float(y)) for x, y in p) for p in polys), float(margin))
    hit = _CORNER_CACHE.get(key)
    if hit is None:
        boxes = [(min(x for x, _ in p), min(y for _, y in p), max(x for x, _ in p), max(y for _, y in p))
                 for p in polys]
        hit = []
        for k, p in enumerate(polys):
            for c in grow(p, margin):
                inside = frozenset(q for q, (x0, y0, x1, y1) in enumerate(boxes)
                                   if x0 <= c[0] <= x1 and y0 <= c[1] <= y1 and _in_poly(c[0], c[1], polys[q]))
                hit.append((k, c, inside))
        if len(_CORNER_CACHE) > 8:                    # a few map edits' worth; never grows unbounded
            _CORNER_CACHE.clear()
        _CORNER_CACHE[key] = hit
    return hit


def detour(ux: float, uy: float, tx: float, ty: float, polys, margin: float = 120.0,
           min_leg: float = 40.0, node_ok=None):
    """The way round the avoid areas from (ux,uy) to (tx,ty).

    Returns None when the straight line is clear (walk straight), else the list of corner
    waypoints to walk through before the target (first one first). An area we STAND in (defending
    a mob that dragged us in) or whose inside is the TARGET (a waypoint drawn in it on purpose) is
    no obstacle for this walk: leaving / entering it is the whole point. When there is no way round
    at all (the target is boxed in) it returns None too and the caller walks straight, exactly as
    before this module existed -- never worse than without it.

    `node_ok(x, y)` (optional) vetoes a corner the character cannot stand on. A corner is the
    area's corner pushed `margin` OUTWARD, and for an area along a cliff or a wall "outward" on one
    side is inside the rock: the router sent the bot there and it got STUCK (2026-11-02 17:44,
    "could not reach (154538,-20999) after 4 escapes"). Without walkable corners there is no
    detour, and the caller's geodata walk takes over."""
    keep = {k for k, p in enumerate(polys) if not _in_poly(ux, uy, p) and not _in_poly(tx, ty, p)}
    obs = [polys[k] for k in sorted(keep)]
    if not obs or not any(crosses(ux, uy, tx, ty, p) for p in obs):
        return None
    nodes = []
    for owner, c, inside in _corners(polys, margin):
        if owner not in keep or not inside.isdisjoint(keep):
            continue                                             # its area is no obstacle this walk,
                                                                 # or the corner is inside another one
        nodes.append(c)                                          # node_ok: checked lazily, see below
    pts = [(ux, uy)] + nodes + [(tx, ty)]
    goal = len(pts) - 1
    # each area's bounding box: a segment whose own box misses it cannot cross it. Exact, and with
    # the ~20 small areas a geodata scan proposes it cut the slowest detours from ~90 ms (on the
    # brain thread) to a few ms -- most corner pairs are nowhere near most areas.
    boxes = [(min(x for x, _ in p), min(y for _, y in p), max(x for x, _ in p), max(y for _, y in p), p)
             for p in obs]

    def clear(i, j):
        (ax, ay), (bx, by) = pts[i], pts[j]
        lx, hx = (ax, bx) if ax <= bx else (bx, ax)
        ly, hy = (ay, by) if ay <= by else (by, ay)
        return not any(crosses(ax, ay, bx, by, p) for x0, y0, x1, y1, p in boxes
                       if hx >= x0 and lx <= x1 and hy >= y0 and ly <= y1)

    # A* over the implicit complete graph with LAZY edges: a corner is queued through every expanded
    # corner WITHOUT testing the segment, and the (costly) crossing test runs only when that entry
    # is popped. Entries leave the heap in f = g + h order and h is the same for every entry of one
    # corner, so the first entry of a corner that passes the test has the smallest g of all its
    # clear edges -- the same shortest way as testing up front. Testing up front cost one crossing
    # test per corner per expansion: with the ~70 areas (~290 corners) a geodata scan proposes
    # (2026-11-03) the slowest walks took 150-380 ms on the brain thread.
    gx_, gy_ = pts[goal]

    def h(k):
        return math.hypot(gx_ - pts[k][0], gy_ - pts[k][1])
    # NO pruning by the best g queued so far: that entry's edge is unchecked and may turn out to
    # cross an area, and the longer entry pruned for it could be the only clear way in
    prev = {}
    heap = [(h(0), 0.0, 0, -1)]         # (f, g, corner, the corner it was reached from)
    done = set()
    while heap:
        _, dcur, i, frm = heapq.heappop(heap)
        if i in done:
            continue
        if frm >= 0 and not clear(frm, i):
            continue                    # this edge crosses an area: another entry may still reach i
        if node_ok is not None and 0 < i < goal and not node_ok(*pts[i]):
            done.add(i)                 # inside a rock / off a cliff: never stood on, never expanded.
            continue                    # Checked only for corners the search reaches -- node_ok runs
                                        # geodata line traces, ~0.8 s for all ~290 corners up front
        done.add(i)
        if frm >= 0:
            prev[i] = frm
        if i == goal:
            break
        for j in range(1, len(pts)):
            if j in done or j == i:
                continue
            nd = dcur + math.hypot(pts[j][0] - pts[i][0], pts[j][1] - pts[i][1])
            heapq.heappush(heap, (nd + h(j), nd, j, i))
    if goal not in prev:
        return None
    chain = []
    k = goal
    while k != 0:
        chain.append(pts[k])
        k = prev[k]
    chain.reverse()
    # drop corners we already stand on (we walked to one; the next call plans from there)
    while len(chain) > 1 and math.hypot(chain[0][0] - ux, chain[0][1] - uy) < min_leg:
        chain.pop(0)
    return chain[:-1] or None
