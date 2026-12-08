"""Verify the opcode table against a real capture.

The opcodes in ``opcodes.py`` are the values stock Interlude uses. Private
servers do move them. Rather than trust the table, this replays a captured
session and checks whether each packet *decodes to something plausible* under
the meaning we assigned it -- coordinates inside the world bounds, npc ids in a
sane range, HP not exceeding max HP, and so on.

A high pass rate is strong evidence the opcode is what we think it is; a low
one means the bot would be acting on garbage, and the report says so instead of
letting the farm loop discover it the hard way.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

from . import packets as pk
from .opcodes import NEEDS_VERIFICATION, C, S

# Interlude's world is roughly +/-200k on X/Y and +/-16k on Z.
X_BOUND = 300_000
Z_BOUND = 32_000


def _coords_ok(x: int, y: int, z: int) -> bool:
    return abs(x) < X_BOUND and abs(y) < X_BOUND and abs(z) < Z_BOUND


def _check_npc_info(body: bytes) -> bool:
    n = pk.parse_npc_info(body)
    return (
        0 < n.npc_id < 100_000
        and n.object_id > 0
        and _coords_ok(n.x, n.y, n.z)
    )


def _check_char_info(body: bytes) -> bool:
    c = pk.parse_char_info(body)
    return c.object_id > 0 and _coords_ok(c.x, c.y, c.z) and c.name.isprintable()


def _check_user_info(body: bytes) -> bool:
    u = pk.parse_user_info(body)
    return u.object_id > 0 and _coords_ok(u.x, u.y, u.z) and bool(u.name)


def _check_status_update(body: bytes) -> bool:
    su = pk.parse_status_update(body)
    return (
        su.object_id > 0
        and 0 < len(su.attrs) <= 40
        and all(0 < a < 0x40 for a in su.attrs)
    )


def _check_move(body: bytes) -> bool:
    m = pk.parse_move_to_location(body)
    return (
        m.object_id > 0
        and _coords_ok(m.dest_x, m.dest_y, m.dest_z)
        and _coords_ok(m.cur_x, m.cur_y, m.cur_z)
    )


def _check_object_id_only(body: bytes) -> bool:
    return len(body) >= 5 and pk.parse_delete_object(body) > 0


def _check_drop_item(body: bytes) -> bool:
    g = pk.parse_drop_item(body)
    return g.object_id > 0 and 0 < g.item_id < 100_000 and _coords_ok(g.x, g.y, g.z)


def _check_spawn_item(body: bytes) -> bool:
    g = pk.parse_spawn_item(body)
    return g.object_id > 0 and 0 < g.item_id < 100_000 and _coords_ok(g.x, g.y, g.z)


def _check_validate_position(body: bytes) -> bool:
    from .buffer import Reader

    r = Reader(body, pos=1)
    return _coords_ok(r.d(), r.d(), r.d())


SERVER_CHECKS = {
    S.NPC_INFO: ("NpcInfo", _check_npc_info),
    S.CHAR_INFO: ("CharInfo", _check_char_info),
    S.USER_INFO: ("UserInfo", _check_user_info),
    S.STATUS_UPDATE: ("StatusUpdate", _check_status_update),
    S.MOVE_TO_LOCATION: ("MoveToLocation", _check_move),
    S.DELETE_OBJECT: ("DeleteObject", _check_object_id_only),
    S.DIE: ("Die", _check_object_id_only),
    S.TARGET_SELECTED: ("TargetSelected", _check_object_id_only),
    S.DROP_ITEM: ("DropItem", _check_drop_item),
    S.SPAWN_ITEM: ("SpawnItem", _check_spawn_item),
}

CLIENT_CHECKS = {
    C.VALIDATE_POSITION: ("ValidatePosition", _check_validate_position),
}


def analyse(log_path: str | Path) -> str:
    path = Path(log_path)
    if not path.exists():
        return f"no capture at {path} -- run `python run.py sniff` and play for a minute first"

    seen: dict[tuple[str, int], int] = defaultdict(int)
    passed: dict[tuple[str, int], int] = defaultdict(int)
    failed: dict[tuple[str, int], int] = defaultdict(int)
    samples: dict[tuple[str, int], bytes] = {}

    with path.open(encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("link") != "game" or not rec.get("decrypted", True):
                continue
            direction = rec["dir"]
            if direction not in ("S->C", "C->S"):
                continue
            op = rec["op"]
            key = (direction, op)
            seen[key] += 1
            samples.setdefault(key, bytes.fromhex(rec["body"]))

            checks = SERVER_CHECKS if direction == "S->C" else CLIENT_CHECKS
            entry = checks.get(op)
            if entry is None:
                continue
            _, check = entry
            try:
                ok = check(bytes.fromhex(rec["body"]))
            except Exception:
                # Any decode failure is itself the signal: this packet is not
                # what the opcode table claims it is.
                ok = False
            if ok:
                passed[key] += 1
            else:
                failed[key] += 1

    if not seen:
        return (
            f"{path} has no decrypted game packets. If the file exists but is "
            f"empty, the handshake never completed -- check the proxy log for "
            f"a crypt error."
        )

    out = ["=== opcode verification ===", ""]
    out.append(f"{'dir':<6} {'op':<6} {'assumed':<16} {'seen':>7} {'ok':>7} {'verdict'}")
    out.append("-" * 68)

    for direction, checks in (("S->C", SERVER_CHECKS), ("C->S", CLIENT_CHECKS)):
        for op, (label, _) in checks.items():
            key = (direction, int(op))
            n = seen.get(key, 0)
            good, bad = passed.get(key, 0), failed.get(key, 0)
            if n == 0:
                verdict = "NOT SEEN (play longer / do the thing that triggers it)"
            else:
                rate = good / max(1, good + bad)
                if rate >= 0.95:
                    verdict = "CONFIRMED"
                elif rate >= 0.5:
                    verdict = f"SUSPECT ({rate:.0%} parse)"
                else:
                    verdict = f"WRONG ({rate:.0%} parse) -- remap this opcode"
            flag = " *" if op in NEEDS_VERIFICATION else ""
            out.append(f"{direction:<6} 0x{int(op):02X}   {label:<16} {n:>7} {good:>7} {verdict}{flag}")

    out.append("")
    out.append("* = value was least certain to begin with")
    out.append("")
    out.append("=== unmapped traffic (busiest first) ===")
    out.append("If something above says NOT SEEN, its real opcode is likely here.")
    out.append("")
    unmapped = [
        (n, d, op)
        for (d, op), n in seen.items()
        if not (
            (d == "S->C" and op in SERVER_CHECKS)
            or (d == "C->S" and op in CLIENT_CHECKS)
        )
    ]
    for n, d, op in sorted(unmapped, reverse=True)[:25]:
        body = samples[(d, op)]
        out.append(f"{d:<6} 0x{op:02X}   {n:>7} packets   {len(body)}B  {body[:24].hex()}")

    return "\n".join(out)
