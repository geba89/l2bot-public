"""Locate the player BUFF list and the PET block in the shared frame -- live validation for
Phase 4 (buff-aware rebuff #17) and Phase 6 (summon control #7/#28).

The proxy DLL publishes both once opcodes 0x7F/0xB1/0xB5/0xEE are whitelisted (they were skipped
before). This scans the section for anything shaped like a buff list or a pet block and prints the
decoded values, so you can match them to what's actually on your character. Safe -- read only.

    python tools/frame_probe_buffs.py

If it still finds nothing while you clearly have buffs, the loaded DLL is probably the OLD one --
run `python install_proxy.py status` and make sure the installed ddraw.dll is the freshly built
162 KB one, with the client CLOSED during install.
"""
import struct
import sys
import time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ctypes
from l2bot.shareframe import open_frame, FrameError

SCAN_LO = 0x400
SCAN_HI = 16 * 1024 * 1024   # the WHOLE section -- the buff/pet fields turned out to sit deeper
                             # than 2 MB, so scan everything once (buffs persist, no watch loop)
BUFF_MAX = 40             # L2CHILL_BUFF_MAX
BUFF_STRIDE = 12          # struct l2chill_buff in the FRAME: skill_id(u32) level(i32) seconds(i32)


def scan_bufflist(raw: bytes, o: int):
    """o is a candidate buff_count offset. Return decoded entries if the whole block looks like a
    real buff list, else None. Loose on level (custom servers vary), strict that EVERY entry is a
    sane skill id + duration, which is what keeps random memory from matching."""
    if o + 4 > len(raw):
        return None
    count = struct.unpack_from("<I", raw, o)[0]
    if not (2 <= count <= BUFF_MAX):
        return None
    if o + 4 + count * BUFF_STRIDE > len(raw):
        return None
    entries = []
    for j in range(count):
        sid, lvl, sec = struct.unpack_from("<Iii", raw, o + 4 + j * BUFF_STRIDE)
        if not (1 <= sid <= 65535):
            return None
        if not (sec == -1 or 0 <= sec <= 604800):
            return None
        entries.append((sid, lvl, sec))
    return entries


def scan_pet(raw: bytes, o: int):
    """o is a candidate pet_obj offset (pet_seq, pet_show_seq precede it). Layout after pet_obj:
    pet_npc_id(u32), pet_summon(i32 0/1), pet_level(i32). Distinctive enough to spot the block."""
    if o + 16 > len(raw):
        return None
    obj, npc, summon, level = struct.unpack_from("<IIii", raw, o)
    if obj <= 0x1000:
        return None
    if not (1 <= npc <= 200000):
        return None
    if summon not in (0, 1):
        return None
    if not (1 <= level <= 90):
        return None
    return obj, npc, summon, level


def main() -> int:
    try:
        f = open_frame(create=True)
    except FrameError as e:
        print(f"cannot open the frame: {e}")
        return 1
    print(f"section held for pid {f.pid}.")

    s = None
    for _ in range(50):
        s = f.read()
        if s.max_hp:
            break
        time.sleep(0.1)
    if not s or not s.max_hp:
        print("frame EMPTY (no vitals after 5s) -- client not in-world / proxy not loaded.")
        f.close()
        return 1
    print(f"live: {s.char_name or '?'} lv{s.level}  HP {s.cur_hp}/{s.max_hp}  MP {s.cur_mp}/{s.max_mp}")
    print(f"radar at 0x{f._locate_radar():X}")
    print(f"scanning the whole section (0x{SCAN_LO:X}..0x{SCAN_HI:X}) once -- the log confirms buffs")
    print("ARE written, so they're here somewhere; finding exactly where.\n")

    raw = ctypes.string_at(f._view + SCAN_LO, SCAN_HI - SCAN_LO)

    # (A) proper buff-BLOCK scan (count + entries), full section
    print("=== BUFF-LIST blocks ===")
    n_buff = 0
    for o in range(0, len(raw) - 4, 4):
        e = scan_bufflist(raw, o)
        if e is not None and len(e) >= 2:
            n_buff += 1
            ids = " ".join(str(sid) for sid, _, _ in e)
            print(f"  @0x{o + SCAN_LO:X}  {len(e)} buffs: {ids}")
            if n_buff >= 40:
                print("  ... (stopping at 40)")
                break

    # (B) direct hunt for likely buff ids (standard Interlude buffs are ~1000-1400), and dump the
    # raw u32 context around each so we can read buff_count + the entry layout by eye.
    print("\n=== direct id hits (common buff ids) + context ===")
    wanted = (1040, 1068, 1204, 1045, 1048, 1062, 1077, 1059, 1085, 1078, 1032, 1035, 1036)
    hits = sorted({o for o in range(0, len(raw) - 4, 4)
                   if struct.unpack_from("<I", raw, o)[0] in wanted})
    for o in hits[:6]:
        base = max(0, o - 0x20)
        print(f"  around 0x{o + SCAN_LO:X}:")
        for k in range(base, min(len(raw) - 4, o + 0x40), 4):
            v = struct.unpack_from("<I", raw, k)[0]
            mark = " <== id" if k == o else ""
            print(f"      0x{k + SCAN_LO:X}: {v:>10}  (0x{v:08X}){mark}")
        print()

    # (C) full u32 dump of the region that holds the 1068 hit, to see buff_count and entries
    print("=== u32 dump 0x1D00..0x2000 (buff/pet neighbourhood) ===")
    for k in range(0x1D00 - SCAN_LO, 0x2000 - SCAN_LO, 4):
        if 0 <= k < len(raw) - 4:
            v = struct.unpack_from("<I", raw, k)[0]
            print(f"  0x{k + SCAN_LO:X}: {v:>10}  (0x{v:08X})")

    # (C) pet block, full section
    print("\n=== PET blocks ===")
    for o in range(0, len(raw) - 16, 4):
        p = scan_pet(raw, o)
        if p is not None:
            obj, npc, summon, level = p
            print(f"  @0x{o + SCAN_LO:X}  obj {obj}  npc {npc}  "
                  f"{'servitor' if summon == 1 else 'pet'}  lv {level}")

    print("\nPaste this. The buff block whose ids match your bar tells me the real offset; I'll widen")
    print("the reader's scan range to reach it (buffs sit deeper in the section than I assumed).")
    f.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
