"""Build l2bot/data/skills.json from the server's skill XMLs (the L2J Orion datapack under
`game files/`): per skill id, the MP cost (initial + on hit) and HP cost PER LEVEL, the cast time
and the reuse delay. The brain checks MP BEFORE casting: on this server a cast refused for lack of
MP still replaces the attack intention (L2Character.doCast rejects after the AI switched to CAST),
so the character stops swinging and stands there -- "waiting for MP" mid-fight.

    python tools\\gen_skills.py            # rewrites l2bot/data/skills.json, prints a summary

The datapack is not part of the repo; the generated JSON is."""
import json
import re
import sys
try:                                   # the datapack is local and ours, but a hardened parser is free
    import defusedxml.ElementTree as ET
except ImportError:
    import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
XML_DIRS = [p for p in (ROOT / "game files").glob("*/Orion/dataPack/game/data/xml/skills")] + \
           [p for p in (ROOT / "game files").glob("**/data/xml/skills")]
OUT = ROOT / "l2bot" / "data" / "skills.json"


def per_level(skill, key, levels, tables):
    """A <set name=key val=...> value expanded to one number per level: a plain number repeats,
    a '#table' reference is read from the skill's tables (padded with its last value)."""
    node = next((s for s in skill.findall("set") if s.get("name") == key), None)
    if node is None:
        return None
    val = node.get("val", "")
    if val.startswith("#"):
        vals = tables.get(val[1:], [])
        if not vals:
            return None
        vals = vals + [vals[-1]] * (levels - len(vals))
        return [int(float(v)) for v in vals[:levels]]
    try:
        return [int(float(val))] * levels
    except ValueError:
        return None


def main() -> int:
    dirs = [d for d in XML_DIRS if d.is_dir()]
    if not dirs:
        print("no skill XML directory found under 'game files' (unpack the datapack first)")
        return 1
    files = sorted({f for d in dirs for f in d.glob("*.xml")})
    out = {}
    for f in files:
        try:
            tree = ET.parse(f)
        except ET.ParseError as e:
            txt = f.read_text(encoding="utf-8", errors="replace")
            print(f"warning: {f.name}: {e} -- using a lenient parse")
            blocks = re.findall(r"<skill .*?</skill>", txt, re.S)
            tree = ET.ElementTree(ET.fromstring("<list>" + "".join(blocks) + "</list>"))
        for skill in tree.getroot().iter("skill"):
            sid = int(skill.get("id", 0))
            if not sid:
                continue
            levels = max(1, int(skill.get("levels", 1)))
            tables = {t.get("name", "").lstrip("#"): t.text.split() for t in skill.findall("table") if t.text}
            rec = {"n": skill.get("name", "")}
            for key, short in (("mpConsume", "mp"), ("mpInitialConsume", "mp0"), ("hpConsume", "hp")):
                v = per_level(skill, key, levels, tables)
                if v and any(v):
                    rec[short] = v if len(set(v)) > 1 else v[0]      # a constant collapses to one number
            for key, short in (("hitTime", "hit"), ("reuseDelay", "reuse")):
                v = per_level(skill, key, levels, tables)
                if v and any(v):
                    rec[short] = v[0]
            tgt = next((s.get("val", "") for s in skill.findall("set") if s.get("name") == "target"), "")
            if tgt:
                rec["tgt"] = tgt.replace("TARGET_", "")      # SELF / ONE / PET / CORPSE_MOB / AURA / ...
            # the effects' stack types: two effects of one type share a slot (Might and Herb of Power
            # are both "pAtk"), so a member carrying the herb counts as covered for the buff
            stacks = sorted({e.get("stackType") for e in skill.iter("effect") if e.get("stackType")})
            if stacks:
                rec["stack"] = stacks
            out[str(sid)] = rec
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    with_mp = sum(1 for r in out.values() if "mp" in r or "mp0" in r)
    print(f"scanned {len(out)} skills from {len(files)} files -> {OUT} ({OUT.stat().st_size // 1024} KB); {with_mp} with an MP cost")
    for sid in ("254", "42", "1015", "1128"):
        print(f"  {sid}: {out.get(sid)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
