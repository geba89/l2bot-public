"""Decode the client's npcname-e.dat / itemname-e.dat into id->name JSON maps for the radar window.

The radar knows WHICH monster/item it sees (NpcInfo carries the template id, DropItem the item id)
but not what it's called -- standard names live in these client .dat files, not on the wire. The
L2jChill client toolkit already decrypts and parses them, so we reuse it and write plain JSON the
bot loads (l2bot/names/npcnames.json, itemnames.json).

    python tools/decode_names.py <system_dir> <tools_dir>

<tools_dir> must provide `l2dat`, `l2npcname` and `l2itemname` (a .dat decrypt/parse toolkit;
the author used the one from their own client project, which is not part of this repo). The
names are OPTIONAL: without them the console shows npc/item ids instead of names.

Re-run whenever the server changes item/npc names. Output is untracked player-client data.
"""
import json
import os
import sys

OUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "names")


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 1
    sysdir, toolsdir = sys.argv[1], sys.argv[2]
    if not os.path.isdir(toolsdir):
        print(f"decode tools not found at {toolsdir}")
        return 1
    sys.path.insert(0, toolsdir)
    import l2dat            # noqa: E402  (path set above)
    import l2npcname        # noqa: E402
    import l2itemname       # noqa: E402

    os.makedirs(OUT_DIR, exist_ok=True)

    # NPC names: parse() already returns {npc_id: name}.
    npc = l2npcname.parse(l2dat.decrypt(os.path.join(sysdir, "npcname-e.dat")))
    with open(os.path.join(OUT_DIR, "npcnames.json"), "w", encoding="utf-8") as fh:
        json.dump(npc, fh, ensure_ascii=False)
    print(f"npcnames: {len(npc)} -> names/npcnames.json")

    # Item names: parse() returns (records, footer); fold the grade suffix (add_name) like the panel.
    recs, _footer = l2itemname.parse(l2dat.decrypt(os.path.join(sysdir, "itemname-e.dat")))
    items = {}
    for r in recs:
        name = (r.get("name") or "").strip()
        add = (r.get("add_name") or "").strip()
        if name:
            items[str(r["id"])] = (name + (" " + add if add else "")).strip()
    with open(os.path.join(OUT_DIR, "itemnames.json"), "w", encoding="utf-8") as fh:
        json.dump(items, fh, ensure_ascii=False)
    print(f"itemnames: {len(items)} -> names/itemnames.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
