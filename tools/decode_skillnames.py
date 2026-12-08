"""Decode the client's skillname-e.dat into a skill_id -> name JSON map for the console dropdowns.

Same Lineage2Ver413 container as l2.ini / npcname-e.dat (RSA-block + zlib), so we reuse
tools/client_ini.decrypt_bytes. After decrypt the body is:

    count : uint32
    record[count]:
        id    : uint32
        level : uint32
        5 strings, each: <len:1 byte, INCLUDING the trailing NUL><bytes>
        (string[0] = name; the rest are description / params / "none")

We keep string[0] for the FIRST level we see of each id -> names/skillnames.json.

    python tools/decode_skillnames.py                      # names/skillname-e.dat + client system dir
    python tools/decode_skillnames.py <dat> <system_dir>
"""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))   # for client_ini
import client_ini as ci                                    # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DAT = ROOT / "names" / "skillname-e.dat"
OUT = ROOT / "names" / "skillnames.json"

def _valid_name(buf: bytes, off: int) -> str | None:
    """If `off` points at a 1-byte-length name string (len 1..48, printable, NUL-terminated),
    return the name; else None. Used to confirm a candidate record header."""
    if off >= len(buf):
        return None
    n = buf[off]
    if not (1 <= n <= 48) or off + 1 + n > len(buf):
        return None
    s = buf[off + 1: off + 1 + n]
    if s[-1] != 0:                      # the length includes the trailing NUL
        return None
    body = s[:-1]
    if not body or any(c < 0x20 or c > 0x7E for c in body):
        return None
    return body.decode("latin1")


def parse(raw: bytes) -> dict:
    """Scan for record headers `id(u32) level(u32)` immediately followed by a valid name string.
    Records have a VARIABLE number of trailing description/param strings, so instead of a fixed
    layout we lock onto the dense, well-formed headers and read only the name -- exactly what the
    dropdowns need. Dedupe by id (keep the first/lowest level)."""
    names: dict[str, str] = {}
    off, end = 4, len(raw)
    while off + 9 <= end:
        sid, lvl = struct.unpack_from("<II", raw, off)
        name = _valid_name(raw, off + 8) if (0 < sid < 60000 and 1 <= lvl <= 200) else None
        if name is not None:
            if str(sid) not in names and name.lower() != "none":
                names[str(sid)] = name
            off += 8 + 1 + raw[off + 8]     # jump past header + name; resume scanning after it
        else:
            off += 1                        # not a header here -- slide forward
    return names


def main() -> int:
    dat = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DAT
    from clientpath import client_system        # tools/ is on sys.path (above)
    sysdir = client_system(sys.argv[2] if len(sys.argv) > 2 else None)
    if not dat.is_file():
        print(f"skillname dat not found at {dat}")
        return 1
    mod = ci.find_modulus(sysdir)
    names = parse(ci.decrypt_bytes(dat, mod))
    OUT.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    print(f"skillnames: {len(names)} unique ids -> {OUT}")
    # a few samples so the run is self-checking
    for sid in ("3", "1177", "246", "42", "1172", "1015"):
        if sid in names:
            print(f"  {sid}: {names[sid]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
