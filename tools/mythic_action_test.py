"""Prove the bot can ACT on MythicLand: target the nearest mob, then attack it.

Hands-off. Watch your character in-game -- it should select a nearby monster and
start attacking with no input from you. Confirms the injected (plaintext) Action
and Attack packets are accepted by the server.

    python tools/mythic_action_test.py

Ctrl-C to stop. This does ONE target + a short burst of attacks, then holds.
"""
import sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.shareframe import open_frame, FrameError


def nearest_hostile(f):
    r = f.read_radar()
    if r is None:
        return None, None
    best, bd = None, 1e9
    for b in r.blips:
        if b.hostile and not b.dead:
            d = r.dist(b)
            if d < bd:
                best, bd = b, d
    return best, (bd if best else None)


def main() -> int:
    try:
        f = open_frame(create=True)
    except FrameError as e:
        print(f"cannot create/open the frame: {e}")
        return 1
    print(f"section held for pid {f.pid}. Waiting for vitals...")
    for _ in range(40):
        if f.read().max_hp:
            break
        time.sleep(0.5)
    s = f.read()
    print(f"vitals: {s.char_name!r} HP {s.cur_hp}/{s.max_hp} MP {s.cur_mp}/{s.max_mp}")

    mob, dist = nearest_hostile(f)
    if mob is None:
        print("no live hostile on the radar -- stand near some monsters and re-run.")
        f.close(); return 1
    print(f"\nTARGETING nearest hostile: obj={mob.obj} dist={dist:.0f}")
    f.target_object(mob.obj)

    # did the game accept the target?
    got = False
    for _ in range(12):
        time.sleep(0.25)
        s = f.read()
        if s.target_obj == mob.obj:
            got = True
            print(f"  -> TARGET ACQUIRED: obj={s.target_obj} hp={s.target_cur_hp}/{s.target_max_hp} npc={s.target_npc_id}")
            break
    if not got:
        print("  -> target did NOT change. Injection may not be reaching the server; will still try attack.")

    print("\nATTACKING for ~10s (watch the mob's HP fall)...")
    start_hp = f.read().target_cur_hp
    for i in range(20):
        f.attack()
        time.sleep(0.5)
        s = f.read()
        if i % 2 == 0:
            print(f"  t={i*0.5:4.1f}s  target hp={s.target_cur_hp}/{s.target_max_hp}  my HP {s.cur_hp}/{s.max_hp}")
        if s.target_max_hp and s.target_cur_hp <= 0:
            print("  -> MOB DEAD. Attack injection works!")
            break

    end = f.read()
    print(f"\nresult: target hp {start_hp} -> {end.target_cur_hp}")
    if end.target_cur_hp < start_hp or (end.target_max_hp and end.target_cur_hp <= 0):
        print("*** ACTIONS WORK ON MYTHICLAND -- the bot can target and attack. ***")
    else:
        print("target HP did not drop -- attack may not be landing (or the mob was out of range).")
    print("holding the section; Ctrl-C to exit.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        f.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
