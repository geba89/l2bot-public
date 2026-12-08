"""Live system-message + chat dumper -- a discovery aid for mapping MythicLand's message ids.

WHY THIS EXISTS. On MythicLand the bag (ItemList) is only sent at login, so drops/adena come from
the server's "You have obtained ..." SYSTEM MESSAGES instead. Those carry a numeric message id plus
typed arguments, but not the words -- so to know WHICH id means "you picked up adena" or "not enough
$s1 (potions)", we watch them arrive while doing the matching action in game and read the id off.

HOW TO USE. With the client in-world and the web console running (it creates the shared section),
double-click "Dump messages.bat" (or run `python tools/sysmsg_dump.py`). Then, in game:
  * pick up some ADENA            -> note the id on the line whose NUMBER matches the amount
  * pick up an ITEM              -> the line shows ITEM=<id> (its name is resolved for you)
  * try to drink a potion you do NOT have -> that's the "not enough" id for the out-of-X alert
Every new line is printed AND appended to logs/sysmsg_dump.log. Ctrl+C to stop. Reading is passive --
it never sends anything and cannot affect the game or the bot.
"""
from __future__ import annotations

import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from l2bot import names
from l2bot.shareframe import open_frame, CHAT_NAMES

# SystemMessage argument types (shareframe.h L2CHILL_SYSARG_*).
ARG = {0: "TEXT", 1: "NUM", 2: "NPC", 3: "ITEM", 4: "SKILL", 7: "ZONE"}
ADENA = 57

LOG = ROOT / "logs" / "sysmsg_dump.log"


def fmt_arg(a: dict) -> str:
    """One argument, human-readable: resolve item/npc ids to names so a pickup line is legible."""
    t = ARG.get(a["type"], str(a["type"]))
    if a["type"] == 3:                                   # ITEM
        nm = names.item_name(a["a"]) or "?"
        tag = " (ADENA)" if a["a"] == ADENA else ""
        return f"ITEM={a['a']}<{nm}>{tag}"
    if a["type"] == 2:                                   # NPC
        return f"NPC={a['a']}<{names.npc_name(a['a']) or '?'}>"
    if a["type"] == 0:                                   # TEXT
        return f'TEXT="{a["text"]}"'
    if a["type"] == 4:                                   # SKILL id+level
        return f"SKILL={a['a']}/{a['b']}"
    return f"{t}={a['a']}"


def classify(e: dict) -> str:
    """A short hint so the interesting lines stand out while scrolling."""
    types = [a["type"] for a in e["args"]]
    if any(a["type"] == 3 and a["a"] == ADENA for a in e["args"]):
        return "  <== ADENA?"
    if 3 in types:
        return "  <== ITEM PICKUP?"
    if types == [1]:                                      # a lone number: adena amount / "not enough"?
        return "  <== single number (adena / not-enough?)"
    return ""


def main() -> int:
    try:
        frame = open_frame(create=False)
    except Exception as exc:
        print(f"Could not attach to the client's shared section: {exc}")
        print("Start the client (in-world) and the web console (Project Helper.bat) first.")
        return 1

    # Confirm the v49 notify locator is present -- without the reinstalled DLL, chat/sys never fill.
    coff, soff = frame._locate_notify()
    if not coff:
        print("No chat/system-message locator in the frame yet.")
        print("Make sure the v49 proxy is installed (Project Helper.bat will reinstall it) and you are")
        print("in-world, then try again.")
        return 1

    LOG.parent.mkdir(exist_ok=True)
    out = LOG.open("a", encoding="utf-8")
    banner = f"==== sysmsg dump started {datetime.now():%Y-%m-%d %H:%M:%S} ===="
    print(banner + "\nWatching. Now in game: pick up adena, pick up an item, and try an empty potion.\n")
    out.write("\n" + banner + "\n"); out.flush()

    # Prime to the current totals so we only show what arrives from NOW on (not the backlog).
    _, sys_seen = frame.read_sys(0)
    _, chat_seen = frame.read_chat(0)

    def emit(line: str) -> None:
        print(line)
        out.write(line + "\n"); out.flush()

    try:
        while True:
            events, sys_seen = frame.read_sys(sys_seen)
            for e in events:
                args = " ".join(fmt_arg(a) for a in e["args"]) or "(no args)"
                emit(f"[{datetime.now():%H:%M:%S}] SYS  id={e['msg']:<5} {args}{classify(e)}")
            chat, chat_seen = frame.read_chat(chat_seen)
            for c in chat:
                chan = CHAT_NAMES.get(c["type"], f"ch{c['type']}")
                emit(f"[{datetime.now():%H:%M:%S}] CHAT [{chan}] {c['name']}: {c['text']}")
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\nstopped. Log saved to:", LOG)
    finally:
        out.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
