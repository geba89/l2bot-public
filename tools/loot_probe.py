"""Diagnose why drops are not being picked up.

Run this WHILE the client is in-world, then go kill a mob so a drop lands on the
ground. It prints, once a second, how many radar blips there are of each kind and
-- crucially -- every ITEM blip with its distance from you. That tells us which of
two things is wrong:

  * ITEM blips DO appear after a kill  -> the drop is on the radar; the problem is
    the pickup action or the loot range (compare the printed distance to loot_range).
  * ITEM blips NEVER appear            -> the proxy isn't caching MythicLand's drop
    packet; the fix is DLL-side (dump the SpawnItem/DropItem bytes), not config.

Safe to run at the same time as the bot -- it only reads the shared frame.

    python tools/loot_probe.py
"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.shareframe import open_frame, FrameError, BLIP_NPC, BLIP_HOSTILE, BLIP_PLAYER, BLIP_ITEM

KIND_NAME = {BLIP_NPC: "npc", BLIP_HOSTILE: "hostile", BLIP_PLAYER: "player", BLIP_ITEM: "ITEM"}


def main() -> int:
    try:
        f = open_frame(create=True)
    except FrameError as e:
        print(f"cannot create/open the frame: {e}")
        return 1
    print(f"section held for pid {f.pid}. Go kill a mob so a drop appears. Ctrl-C to stop.\n")

    ever_item = False
    try:
        for i in range(1200):
            time.sleep(1.0)
            r = f.read_radar()
            if r is None:
                if i % 5 == 0:
                    print("  (no radar yet -- is the client in-world and publishing?)")
                continue
            counts = {}
            items = []
            for b in r.blips:
                counts[b.kind] = counts.get(b.kind, 0) + 1
                if b.is_item:
                    items.append(b)
            summary = ", ".join(f"{KIND_NAME.get(k, k)}={counts[k]}" for k in sorted(counts))
            # OUR position -- WALK AROUND and watch this: if (x,y) stays frozen while the character
            # is clearly moving in-game, the proxy isn't tracking our position, which breaks every
            # distance the bot computes (loot range, add detection, "stuck", safe spot, floor filter).
            line = f"  t={i:4d}s  you@({r.x},{r.y})  {len(r.blips):2d} blips [{summary or 'none'}]"
            if items:
                ever_item = True
                near = min(r.dist(b) for b in items)
                line += f"  <-- {len(items)} ITEM(s), nearest {near:.0f} away"
            print(line)
            for b in items:
                zd = r.zdist(b)
                zpart = f", dz={zd:.0f}" if zd is not None else ""
                print(f"        item obj={b.obj} at ({b.x},{b.y})  dist={r.dist(b):.0f}{zpart}")
    except KeyboardInterrupt:
        pass
    finally:
        f.close()
    if not ever_item:
        print("\nNO item blips were ever seen. If you definitely had drops on the ground,")
        print("the proxy is not caching MythicLand's drop packet -> DLL-side fix needed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
