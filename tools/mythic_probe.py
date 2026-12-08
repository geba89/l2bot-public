"""Verify the MythicLand no-crypt proxy is publishing world state.

Creates the shared section ourselves (MythicLand runs no CEF host), holds it so
the in-client proxy maps and publishes into it, and prints vitals / target /
radar as they change. Run this AFTER the client is in-world.

    python tools/mythic_probe.py
"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.shareframe import open_frame, FrameError


def main() -> int:
    try:
        f = open_frame(create=True)
    except FrameError as e:
        print(f"cannot create/open the frame: {e}")
        return 1
    print(f"section held for pid {f.pid}. Watching for the proxy to publish...")
    print("Move, target a mob, take damage. Ctrl-C to stop.\n")

    last = None
    seen_vitals = False
    try:
        for i in range(600):
            time.sleep(0.5)
            s = f.read()
            if not seen_vitals and s.max_hp:
                seen_vitals = True
                print(f"\n*** PUBLISHING: {s.char_name!r} lv{s.level} "
                      f"HP {s.cur_hp}/{s.max_hp} MP {s.cur_mp}/{s.max_mp} "
                      f"CP {s.cur_cp}/{s.max_cp} ***\n")
            key = (s.cur_hp, s.max_hp, s.cur_mp, s.target_obj, s.target_cur_hp)
            if key != last:
                last = key
                tgt = f"target obj={s.target_obj} '{s.target_name}' " \
                      f"hp={s.target_cur_hp}/{s.target_max_hp} npc={s.target_npc_id}" \
                      if s.has_target else "no target"
                print(f"  t={i*0.5:5.1f}s  HP {s.cur_hp}/{s.max_hp}  "
                      f"MP {s.cur_mp}/{s.max_mp}  |  {tgt}")
            # radar sample every ~5s
            if i % 10 == 9:
                r = f.read_radar()
                if r is not None:
                    live = [b for b in r.blips if not b.dead]
                    print(f"    radar: {len(r.blips)} blips, {len(live)} alive, "
                          f"nearest hostile dist "
                          f"{min((r.dist(b) for b in live if b.hostile), default=-1):.0f}")
    except KeyboardInterrupt:
        pass
    finally:
        f.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
