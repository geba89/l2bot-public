"""Render a session's movement onto the geodata as a PNG -- the offline twin of the console's
Map tab, for a session that is already over.

    python tools\\geomap.py sessions\\2026-09-16_08-52-17.jsonl            # around where it spent most time
    python tools\\geomap.py sessions\\x.jsonl --center 171094 9689 --z -2723 --radius 1500 --out map.png
    python tools\\geomap.py sessions\\x.jsonl --last                        # around the last position

Draws: every position sample (yellow), every walk leg the bot issued (blue straight, pink routed,
red escape), the last position (white ring). Needs Geodata.zip under 'game files' (or geodata_source)."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from l2bot.geodata import GeoData          # noqa: E402
from l2bot import geomap                    # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("session", help="a sessions/*.jsonl file")
    ap.add_argument("--center", nargs=2, type=int, metavar=("X", "Y"))
    ap.add_argument("--z", type=int)
    ap.add_argument("--radius", type=int, default=1500)
    ap.add_argument("--last", action="store_true", help="centre on the last position instead of the busiest spot")
    ap.add_argument("--out")
    ap.add_argument("--source", help="geodata source (folder / zip); default: game files/Geodata.zip")
    a = ap.parse_args()

    ev = [json.loads(l) for l in open(a.session, encoding="utf-8")]
    pos = [e for e in ev if e["event"] == "pos"]
    if not pos and not a.center:
        print("no positions in that session")
        return 1
    if a.center:
        cx, cy = a.center
    elif a.last:
        cx, cy = pos[-1]["x"], pos[-1]["y"]
    else:
        # the busiest 512-unit square: where the session actually happened
        sq = Counter((p["x"] // 512, p["y"] // 512) for p in pos).most_common(1)[0][0]
        here = [p for p in pos if (p["x"] // 512, p["y"] // 512) == sq]
        cx = sum(p["x"] for p in here) // len(here)
        cy = sum(p["y"] for p in here) // len(here)
    cz = a.z if a.z is not None else (min(pos, key=lambda p: (p["x"] - cx) ** 2 + (p["y"] - cy) ** 2)["z"] if pos else 0)

    geo = GeoData(a.source or None)
    if not geo.available:
        print("geodata not available -- put Geodata.zip in 'game files' or pass --source")
    r = geomap.render(geo, cx, cy, cz, radius=a.radius)
    geomap.draw_trail(r, [e for e in ev if e["event"] in ("pos", "walk")])
    if pos:
        r.ring(pos[-1]["x"], pos[-1]["y"], geomap.COL_ME, 6)
    out = Path(a.out) if a.out else Path(a.session).with_suffix(".map.png")
    out.write_bytes(r.png())
    walks = [e for e in ev if e["event"] == "walk"]
    print(f"{out}  centre {cx},{cy} z {cz}  radius {a.radius}  {len(pos)} positions, {len(walks)} walk legs "
          f"({sum(1 for w in walks if w.get('routed'))} routed, {sum(1 for w in walks if w.get('escape'))} escapes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
