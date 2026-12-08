"""Decode which items are weapons, armor and jewelry from the client's own tables.

The names table cannot tell a Silver Arrow from a sword, but the client keeps gear in separate
files, so the answer is exact. Writes names/itemkinds.json: {item id: "weapon"|"armor"|"jewelry"}.
Reads the client's system folder only (arg 1, default: the installed client). Output is untracked player-client data, like the other name tables.

    python tools/decode_item_kinds.py [system_dir]

Re-run if the server adds items. Stops rather than writes if the records do not add up: a
half-read table would silently miss gear.
"""
import json
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import client_ini as ci  # noqa: E402

OUT = ROOT / "names" / "itemkinds.json"
TABLES = (("weapongrp", 0), ("armorgrp", 1), ("etcitemgrp", 2))    # file, the tag its records open with
JEWELRY_NAME = re.compile(r"\b(ring|earring|necklace)\b", re.I)
MAX_ITEM_ID = 100000
MESH_MIN, MESH_MAX = 2, 400                                        # bytes of UTF-16


def record_ids(blob: bytes, tag: int) -> set:
    """The item ids in one decrypted table. Records vary in length, so there is no stride to walk:
    each opens with its tag, the id, five small fields, a zero, a byte length and a mesh path in
    UTF-16. Matching that whole shape is what tells a record from the same numbers inside one (the
    mesh's first word alone does not: weapons start LineageWeapons, armor dropitems)."""
    head = re.compile(b"(?=" + re.escape(struct.pack("<I", tag)) + b".{20}\0\0\0\0)", re.S)
    ids = set()
    for m in head.finditer(blob):
        p = m.start()
        if p + 32 > len(blob):
            continue
        item, size = struct.unpack_from("<I", blob, p + 4)[0], struct.unpack_from("<I", blob, p + 28)[0]
        if not 0 < item < MAX_ITEM_ID or size % 2 or not MESH_MIN <= size <= MESH_MAX:
            continue
        try:
            mesh = blob[p + 32:p + 32 + size].decode("utf-16-le").rstrip("\0")
        except UnicodeDecodeError:
            continue
        if "." in mesh and mesh.isascii() and mesh.isprintable():
            ids.add(item)
    return ids


def main() -> int:
    from clientpath import client_system        # tools/ is on sys.path (above)
    system = client_system(sys.argv[1] if len(sys.argv) > 1 else None)
    modulus = ci.find_modulus(system)
    names = {int(k): v for k, v in json.loads((ROOT / "names" / "itemnames.json").read_text(encoding="utf-8")).items()}
    found, declared = {}, 0
    for table, tag in TABLES:
        blob = ci.decrypt_bytes(system / f"{table}.dat", modulus)
        declared += struct.unpack_from("<I", blob, 0)[0]
        found[table] = record_ids(blob, tag)

    # Every record the headers declare must be found, or be one of the named items in no table:
    # the races' bare fists and the like, which have no ground model and so no mesh to match.
    every = set().union(*found.values())
    if sum(map(len, found.values())) != len(every):
        raise SystemExit("an item is in two tables. Nothing written.")
    unmatched = set(names) - every
    if declared != len(every) + len(unmatched):
        raise SystemExit(f"headers declare {declared}, found {len(every)} + {len(unmatched)} unmatched. Nothing written.")

    kinds = {i: "weapon" for i in found["weapongrp"]}
    for i in found["armorgrp"]:
        # the client files jewelry with armor; its name is the only plain marker left
        kinds[i] = "jewelry" if JEWELRY_NAME.search(names.get(i, "")) else "armor"
    OUT.write_text(json.dumps(kinds, separators=(",", ":")), encoding="utf-8")
    print(f"{len(kinds)} items -> {OUT} (not gear: {len(found['etcitemgrp'])}; no record: {sorted(names[i] for i in unmatched)})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
