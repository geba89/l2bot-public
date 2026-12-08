"""Build l2bot/data/debuffs.json from the server's skill XMLs (the L2J Orion datapack under
`game files/`): which skill ids are POISON, BLEED, PARALYSIS, ROOT, SLOW, ATTACK-SPEED SLOW,
CANCEL, STUN, SLEEP, SILENCE, FEAR. The bot uses it so a cure / an interrupt can be configured
by CATEGORY ("poison") instead of by hunting for effect ids -- the effect id on the buff bar IS
the debuff's skill id, and a monster's Poison (4035) and a player's Poison (129) both count.

    python tools\\gen_debuffs.py            # rewrites l2bot/data/debuffs.json, prints a summary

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
OUT = ROOT / "l2bot" / "data" / "debuffs.json"

# category -> (skillTypes, effect names, stackTypes, stat-lowered)
RULES = {
    "poison":    ({"POISON"}, {"Poison"}, {"Poison"}, ()),
    "bleed":     ({"BLEED"}, {"Bleed"}, {"Bleed"}, ()),
    "paralysis": ({"PARALYZE"}, {"Paralyze"}, {"Paralyze"}, ()),
    "root":      ({"ROOT"}, {"Root"}, {"Root"}, ()),
    "slow":      ({"SLOW"}, set(), {"RunSpeedDown", "SpeedDown", "Slow"}, ("runSpd",)),
    "atk_speed": (set(), set(), {"pAtkSpdDown", "mAtkSpdDown", "AttackSpeedDown", "atkSpdDown"}, ("pAtkSpd", "mAtkSpd")),
    "cancel":    ({"CANCEL"}, {"Cancel"}, set(), ()),
    "stun":      ({"STUN"}, {"Stun"}, {"Stun"}, ()),
    "sleep":     ({"SLEEP"}, {"Sleep"}, {"Sleep"}, ()),
    "silence":   ({"MUTE"}, {"Mute", "Silence", "SilenceMagicPhysical"}, {"silence", "Silence"}, ()),
    "fear":      ({"FEAR"}, {"Fear"}, {"Fear"}, ()),
}


def classify(skill) -> set:
    sid = int(skill.get("id", 0))
    name = skill.get("name", "")
    sets = {s.get("name"): s.get("val", "") for s in skill.findall("set")}
    stype = (sets.get("skillType") or "").upper()
    is_debuff = (sets.get("isDebuff") or "").lower() == "true"
    is_offensive = (sets.get("isOffensive") or "").lower() == "true"
    effect_names, stack_types, lowered = set(), set(), set()
    for eff in skill.iter("effect"):
        effect_names.add(eff.get("name", ""))
        st = eff.get("stackType", "")
        if st:
            stack_types.add(st)
        for m in eff:                                   # <mul stat="runSpd" val="0.7"/> etc.
            if m.tag in ("mul", "sub", "div") and m.get("stat"):
                v = m.get("val", "")
                try:
                    fv = float(v)
                except ValueError:
                    fv = 0.9 if v.startswith("#") else 1.0   # a table: the debuff's values are < 1
                if (m.tag == "mul" and fv < 1.0) or m.tag in ("sub", "div"):
                    lowered.add(m.get("stat"))
    cats = set()
    for cat, (types, effs, stacks, stats) in RULES.items():
        if stype in types or (effect_names & effs) or (stack_types & stacks):
            cats.add(cat)
        elif stats and (stype in ("DEBUFF", "SLOW", "WEAKNESS") or is_debuff or is_offensive) and (lowered & set(stats)):
            cats.add(cat)
    # a buff never counts (a self-buff can lower a stat too, e.g. a stance) -- only hostile skills
    if stype in ("BUFF", "PASSIVE", "HEAL", "HOT", "SUMMON", "CREATE_ITEM", "RECALL") and not is_debuff:
        return set()
    return cats


def main() -> int:
    dirs = [d for d in XML_DIRS if d.is_dir()]
    if not dirs:
        print("no skill XML directory found under 'game files' (unpack the datapack first)")
        return 1
    files = sorted({f for d in dirs for f in d.glob("*.xml")})
    out = {cat: {} for cat in RULES}
    names = {}
    for f in files:
        try:
            tree = ET.parse(f)
        except ET.ParseError as e:
            txt = f.read_text(encoding="utf-8", errors="replace")
            # some files carry stray characters; try a lenient re-parse of just the <skill> blocks
            print(f"warning: {f.name}: {e} -- using a lenient parse")
            blocks = re.findall(r"<skill .*?</skill>", txt, re.S)
            tree = ET.ElementTree(ET.fromstring("<list>" + "".join(blocks) + "</list>"))
        for skill in tree.getroot().iter("skill"):
            sid = int(skill.get("id", 0))
            if not sid:
                continue
            names[sid] = skill.get("name", "")
            for cat in classify(skill):
                out[cat][sid] = skill.get("name", "")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    data = {"categories": {cat: sorted(ids) for cat, ids in out.items()},
            "names": {str(k): v for cat in out for k, v in out[cat].items()},
            "source": "L2J Orion datapack skill XMLs (Interlude)", "skills_scanned": len(names)}
    OUT.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(f"scanned {len(names)} skills from {len(files)} files -> {OUT}")
    for cat, ids in out.items():
        sample = ", ".join(f"{sid} {n}" for sid, n in sorted(ids.items())[:6])
        print(f"  {cat:10s} {len(ids):4d}  e.g. {sample}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
