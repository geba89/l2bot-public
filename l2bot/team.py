"""TEAM -- one page for every bot on this PC, and TEAM PROFILES (several characters set up at once).

Each bot keeps its own console (port 8777, 8778, ...). Any one of them serves /team.html, which
talks to this module through /api/team:

  status  -- every running bot (name, class, HP/MP, state, active profile), found by probing the
             console ports, so a bot started later just appears
  cmd     -- START / STOP a bot by port (its own /api/command)
  load    -- a TEAM: give each chosen bot its profile, then LINK the partners (follow, accept
             invitations and resurrections, help without a party -- duo.py with link_only), so a
             template profile carrying no character names works for any pair
  save    -- remember which profile each bot runs right now, with its role, as a team

A team file (profiles/teams/<name>.json):
  {"name": "...", "note": "...", "members": [{"role": "farmer", "profile": "...", "label": "Spoiler"},
                                             {"role": "support", "profile": "...", "label": "Shillien Elder"}]}
Roles: farmer (the one who fights / crafts) and support (heals, buffs, recharges the farmer).
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("l2bot.team")

PORTS = range(8777, 8791)
ROLES = ("farmer", "support")


def _get(port: int, path: str, timeout: float = 1.5):
    with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=timeout) as r:
        return json.loads(r.read())


def _post(port: int, path: str, body: dict, timeout: float = 8.0):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method="POST",
                                 data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _summary(port: int):
    """One bot's card, or None when nothing listens on `port`."""
    try:
        s = _get(port, "/api/state")
    except Exception:
        return None
    ch = s.get("char") or {}
    hp, mp = s.get("hp") or {}, s.get("mp") or {}
    tgt = s.get("target") or {}
    return {"port": port, "name": ch.get("name") or "", "level": ch.get("level"), "cls": ch.get("cls") or "",
            "running": bool(s.get("running")), "state": s.get("state") or "", "profile": s.get("profile") or "",
            "hp": [hp.get("c", 0), hp.get("m", 0)], "mp": [mp.get("c", 0), mp.get("m", 0)],
            "target": tgt.get("name") if tgt.get("has") else "", "kills": s.get("kills", 0),
            "alerts": len(s.get("alerts") or [])}


def bots() -> list:
    """Every console on this PC, probed in parallel (a closed port costs ~0.5 s on Windows)."""
    with ThreadPoolExecutor(max_workers=len(PORTS)) as ex:
        return [b for b in ex.map(_summary, PORTS) if b is not None]


# ------------------------------------------------------------------ team files
def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9 _+-]", "", name or "").strip()


def teams(teams_dir: Path) -> list:
    out = []
    if teams_dir.is_dir():
        for f in sorted(teams_dir.glob("*.json")):
            try:
                doc = json.loads(f.read_text(encoding="utf-8"))
                doc.setdefault("name", f.stem)
                out.append(doc)
            except Exception as e:
                log.warning("team file %s unreadable: %s", f.name, e)
    return out


def save_team(teams_dir: Path, name: str, members: list, note: str = "") -> dict:
    safe = _safe(name)
    if not safe:
        raise ValueError("empty team name")
    mem = [{"role": m.get("role") if m.get("role") in ROLES else "farmer", "profile": str(m.get("profile") or ""),
            "label": str(m.get("label") or ""), "fill": m.get("fill", True) is not False}
           for m in members if m.get("profile")]
    if not mem:
        raise ValueError("a team needs at least one member with a profile")
    teams_dir.mkdir(parents=True, exist_ok=True)
    doc = {"name": safe, "note": note, "members": mem}
    (teams_dir / (safe + ".json")).write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return doc


def load_team(teams_dir: Path, name: str, assign: dict) -> list:
    """Load team `name`. `assign` maps a console PORT -> the member index it plays. Each bot loads
    its member's profile; then every support is linked to the farmer (and the farmer back).
    Returns what happened, line by line."""
    team = next((t for t in teams(teams_dir) if t.get("name") == name), None)
    if team is None:
        raise ValueError("no such team: %s" % name)
    members = team.get("members") or []
    report, placed = [], {}                       # port -> (role, char name)
    live = {b["port"]: b for b in bots()}
    for port_s, idx in (assign or {}).items():
        port, idx = int(port_s), int(idx)
        if idx < 0 or idx >= len(members):
            continue
        m, b = members[idx], live.get(int(port_s))
        if b is None:
            report.append("port %d: no bot running there" % port)
            continue
        try:
            res = _post(port, "/api/profiles", {"action": "load", "name": m["profile"]})
            if not res.get("ok"):
                report.append("%s: profile %s NOT loaded (%s)" % (b["name"], m["profile"], res.get("error")))
                continue
        except Exception as e:
            report.append("%s: could not load %s (%s)" % (b["name"], m["profile"], e))
            continue
        placed[port] = (m.get("role", "farmer"), b["name"], m.get("fill", True) is not False)
        report.append("%s: profile %s loaded (%s)" % (b["name"], m["profile"], m.get("role", "farmer")))
    farmers = [(p, n) for p, (r, n, f) in placed.items() if r == "farmer" and n]
    supports = [(p, n, f) for p, (r, n, f) in placed.items() if r == "support" and n]
    # LINK: each support follows / helps the first farmer; the farmer knows every support. A
    # support's EMPTY skill slots are filled from what that character has learned (duo.py, never
    # overwriting) unless its member says fill: false (the recharger stays recharge-only).
    if farmers:
        fport, fname = farmers[0]
        for sport, sname, fill in supports:
            for port, role, partner, who, only in ((sport, "support", fname, sname, not fill),
                                                   (fport, "leader", sname, fname, False)):
                try:
                    res = _post(port, "/api/duo", {"role": role, "partner": partner, "link_only": only,
                                                   "both": False, "save": True})
                    report.append("%s linked with %s (%s)" % (who, partner, role) if res.get("ok")
                                  else "%s: link failed (%s)" % (who, res.get("error")))
                except Exception as e:
                    report.append("%s: link failed (%s)" % (who, e))
    return report


def command(port: int, kind: str) -> dict:
    """START / STOP one bot."""
    if kind not in ("start", "stop"):
        raise ValueError("start or stop")
    return _post(int(port), "/api/command", {"type": kind})
