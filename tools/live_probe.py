"""Attach to the running bot's shared frame and print what it holds for buffs / inventory / skills.

Tells apart the two ways the dropdowns can stay on the full-list fallback:
  * item_count / skill_count == 0  -> the packet was never captured (SkillList & ItemList are pushed
    at LOGIN; if the section was created AFTER you entered the world, the DLL had nowhere to write
    them). Fix: start run_web --create at char-select, THEN enter world.
  * counts are huge / garbage      -> a struct-offset mismatch (shouldn't happen: buffs line up).

Run it WHILE the client is in-world and run_web (or run_farm) is running:
    python tools/live_probe.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from l2bot.shareframe import open_frame   # noqa: E402


def main() -> int:
    try:
        f = open_frame(create=False)       # attach to the section run_web/run_farm created
    except Exception as e:
        print(f"cannot attach to the shared frame: {e}")
        print("is the client in-world AND run_web/run_farm running?")
        return 1

    hdr = f._hdr
    s = f.read()
    print(f"frame magic 0x{hdr.magic:08X}  version {hdr.version}  (expect 48)")
    print(f"char: {s.char_name!r}  lv {s.level}  hp {s.cur_hp}/{s.max_hp}")
    print(f"buff_count  = {hdr.buff_count}")
    print(f"item_count  = {hdr.item_count}   item_dropped = {hdr.item_dropped}")
    print(f"skill_count = {hdr.skill_count}")

    inv = f.read_inventory()
    print(f"\nread_inventory() -> {len(inv)} items")
    for it in inv[:8]:
        print(f"   item {it['item_id']}  x{it['count']}  obj {it['obj']}")

    sk = f.read_skills()
    print(f"\nread_skills() -> {len(sk)} skills")
    for e in sk[:8]:
        print(f"   skill {e['id']}  lv {e['level']}  passive={e['passive']}")

    if hdr.item_count == 0 and hdr.skill_count == 0:
        print("\nDIAGNOSIS: both are 0 -> the login-time ItemList/SkillList were not captured.")
        print("Fix: close run_web, get to char-select, start `python run_web.py --create`, THEN enter world.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
