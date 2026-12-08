"""Prove the geodata matches THIS client, in THIS zone, using the character as ground truth.

WHY THIS EXISTS. Every spot the character actually stands on is walkable by definition, and two
consecutive positions were joined by a real walk. So a recorded trail is a free, unarguable test of
the geodata: if the map says a hop you just walked was blocked, or puts the ground 1,700 units
away from your feet, the geodata is wrong for this zone -- no map knowledge needed. This is how the
2026-09-09 investigation settled the block/cell axis order (a transposed reading scored 10/19 hops
and a 1,761-unit height error; the L2J reading scored 19/19 and 9 units), and how a half-broken pack
(77 regions refusing to parse over 2-5 trailing bytes) was caught.

HOW TO USE. With the client in-world and the console running, double-click "Validate geodata.bat"
(or `python tools/geo_validate.py [seconds]`), then WALK AROUND for the duration -- streets, past
walls, up a slope, inside a catacomb. Read the verdict. Passive: reads only, sends nothing.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from l2bot.shareframe import open_frame
from l2bot.geodata import GeoData


def main() -> int:
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 60.0
    try:
        frame = open_frame(create=False)
    except Exception as exc:
        print(f"could not attach to the client: {exc}")
        return 1
    geo = GeoData(None)
    if not geo.available:
        print("no geodata source (game files/Geodata.zip) -- nothing to validate")
        return 1

    print(f"recording your trail for {secs:.0f}s -- WALK AROUND (streets, walls, slopes) ...")
    trail, last, t0 = [], None, time.time()
    while time.time() - t0 < secs:
        r = frame.read_radar()
        if r and (r.x or r.y):
            p = (r.x, r.y, r.z if r.z is not None else 0)
            if p != last:
                trail.append(p)
                last = p
        time.sleep(0.4)
    if len(trail) < 4:
        print(f"only {len(trail)} positions seen -- you need to move for this to judge anything")
        return 1

    # Region presence: a missing region means "can't judge" (everything allowed), which is the
    # failure mode that hid the trailing-bytes bug for months.
    regions = {(geo.geoX(x) // 2048, geo.geoY(y) // 2048) for x, y, _ in trail}
    missing = [f"{rx}_{ry}" for rx, ry in regions if geo._region(rx * 2048, ry * 2048) is None]

    # Height: the geodata's ground under your feet vs your real z. Unambiguous -- open/closed
    # intuition doesn't enter into it.
    zerr = sorted(abs(geo.nearest_z(x, y, z) - z) for x, y, z in trail)
    med_z = zerr[len(zerr) // 2]

    # Walked hops: each one is a proven-clear walk. Short hops only; a teleport is not a walk.
    hops = [(a, b) for a, b in zip(trail, trail[1:])
            if 8 < ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5 < 700]
    clear = sum(geo.can_move(a[0], a[1], a[2], b[0], b[1]) for a, b in hops)

    # Cells you stood on that the map calls fully walled in (a closed SIDE is fine -- you can stand
    # by a wall; but a cell with NO open side is not somewhere you could have been).
    boxed = sum(geo.nswe(x, y, z) == 0 for x, y, z in trail)

    print(f"\n{len(trail)} positions, {len(hops)} walked hops, regions {sorted(regions)}")
    print(f"  regions loaded     : {'ALL' if not missing else 'MISSING ' + ', '.join(missing)}")
    print(f"  height error       : median {med_z} units   (good: < ~40)")
    print(f"  walked hops clear  : {clear}/{len(hops)} = {100 * clear / max(1, len(hops)):.0f}%   (good: ~100%)")
    print(f"  stood in a boxed-in cell: {boxed}/{len(trail)}   (good: 0)")

    ok = not missing and med_z < 40 and clear >= 0.9 * len(hops) and boxed == 0
    print("\nVERDICT:", "geodata MATCHES this client here -- targeting/pathing can trust it"
          if ok else "geodata does NOT match here -- do not trust the reachability gate in this zone")
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
