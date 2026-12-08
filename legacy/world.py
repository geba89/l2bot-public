"""World state assembled from the packet stream.

The server never sends a "here is the world" snapshot -- it sends spawn,
update, and despawn events, and the client accumulates them. This module does
the same accumulation so the bot can answer questions like "what is the nearest
live monster" without touching the game client at all.

Position deserves a note. The server does not stream our own coordinates
continuously; it tells us where we are on login and then trusts the client.
The client, however, sends a ValidatePosition packet roughly once a second, and
because the proxy sees client->server traffic too, that packet is by far the
best position source available. It is accepted only when the coordinates are a
plausible distance from the last known position, which doubles as a guard
against the opcode being wrong on a non-standard server.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

from . import packets as pk
from .buffer import ReadError, Reader
from .opcodes import C, S

# Reject a ValidatePosition further than this from the last known position.
# A running character covers well under 1000 units between two updates.
MAX_POSITION_JUMP = 6000

# Drop entities we have not heard about in this long. Guards against leaking
# objects whose DeleteObject we missed.
STALE_AFTER = 120.0


@dataclass(slots=True)
class Entity:
    object_id: int
    kind: str  # "npc" | "player" | "item"
    x: int = 0
    y: int = 0
    z: int = 0
    npc_id: int = 0
    item_id: int = 0
    name: str = ""
    count: int = 1
    attackable: bool = False
    dead: bool = False
    cur_hp: int = 0
    max_hp: int = 0
    last_seen: float = field(default_factory=time.monotonic)

    @property
    def hp_ratio(self) -> float:
        return self.cur_hp / self.max_hp if self.max_hp else 1.0


@dataclass(slots=True)
class Me:
    object_id: int = 0
    name: str = ""
    x: int = 0
    y: int = 0
    z: int = 0
    heading: int = 0
    level: int = 0
    cur_hp: int = 0
    max_hp: int = 0
    cur_mp: int = 0
    max_mp: int = 0
    cur_cp: int = 0
    max_cp: int = 0
    target_id: int = 0
    dead: bool = False
    in_combat: bool = False
    position_known: bool = False

    @property
    def hp_ratio(self) -> float:
        return self.cur_hp / self.max_hp if self.max_hp else 1.0

    @property
    def mp_ratio(self) -> float:
        return self.cur_mp / self.max_mp if self.max_mp else 1.0

    @property
    def cp_ratio(self) -> float:
        return self.cur_cp / self.max_cp if self.max_cp else 1.0


def distance(ax: int, ay: int, az: int, bx: int, by: int, bz: int) -> float:
    """3D distance, but with Z weighted down -- L2 range checks are effectively
    horizontal and a monster on a ledge 200 units up is still in range."""
    dz = (az - bz) * 0.3
    return math.sqrt((ax - bx) ** 2 + (ay - by) ** 2 + dz * dz)


class World:
    """Accumulates state. ``feed_server`` / ``feed_client`` take decrypted bodies."""

    def __init__(self, validate_position_opcode: int = C.VALIDATE_POSITION) -> None:
        self.me = Me()
        self.objects: dict[int, Entity] = {}
        self.validate_position_opcode = validate_position_opcode
        self.entered_world = False
        # Counts of packets we understood, for the health check.
        self.stats: dict[str, int] = {}
        self._last_prune = time.monotonic()

    # --- queries --------------------------------------------------------

    def monsters(self) -> list[Entity]:
        return [
            e
            for e in self.objects.values()
            if e.kind == "npc" and e.attackable and not e.dead
        ]

    def ground_items(self) -> list[Entity]:
        return [e for e in self.objects.values() if e.kind == "item"]

    def players(self) -> list[Entity]:
        return [e for e in self.objects.values() if e.kind == "player"]

    def dist_to(self, e: Entity) -> float:
        return distance(self.me.x, self.me.y, self.me.z, e.x, e.y, e.z)

    def target(self) -> Entity | None:
        return self.objects.get(self.me.target_id)

    # --- ingestion ------------------------------------------------------

    def feed_server(self, body: bytes) -> None:
        if not body:
            return
        try:
            self._feed_server(body)
        except ReadError:
            # A packet whose layout differs from stock Interlude. Ignoring it is
            # correct -- the alternative is corrupt state.
            self._bump("unparsed")
        self._maybe_prune()

    def _feed_server(self, body: bytes) -> None:
        op = body[0]

        if op == S.USER_INFO:
            snap = pk.parse_user_info(body)
            me = self.me
            me.object_id = snap.object_id
            me.name = snap.name
            me.x, me.y, me.z, me.heading = snap.x, snap.y, snap.z, snap.heading
            me.position_known = True
            if snap.trustworthy:
                me.level = snap.level
                me.cur_hp, me.max_hp = snap.cur_hp, snap.max_hp
                me.cur_mp, me.max_mp = snap.cur_mp, snap.max_mp
                self._bump("user_info")
            else:
                # Position is still valid; the stats past the name string are not.
                self._bump("user_info_partial")

        elif op == S.STATUS_UPDATE:
            su = pk.parse_status_update(body)
            self._apply_status(su)
            self._bump("status_update")

        elif op == S.NPC_INFO:
            n = pk.parse_npc_info(body)
            e = self.objects.get(n.object_id)
            if e is None:
                e = Entity(n.object_id, "npc")
                self.objects[n.object_id] = e
            e.npc_id, e.attackable = n.npc_id, n.attackable
            e.x, e.y, e.z = n.x, n.y, n.z
            e.dead = False
            e.last_seen = time.monotonic()
            self._bump("npc_info")

        elif op == S.CHAR_INFO:
            c = pk.parse_char_info(body)
            e = self.objects.get(c.object_id)
            if e is None:
                e = Entity(c.object_id, "player")
                self.objects[c.object_id] = e
            e.x, e.y, e.z, e.name = c.x, c.y, c.z, c.name
            e.last_seen = time.monotonic()
            self._bump("char_info")

        elif op in (S.SPAWN_ITEM, S.DROP_ITEM):
            g = pk.parse_spawn_item(body) if op == S.SPAWN_ITEM else pk.parse_drop_item(body)
            self.objects[g.object_id] = Entity(
                g.object_id, "item", g.x, g.y, g.z,
                item_id=g.item_id, count=g.count,
            )
            self._bump("item")

        elif op == S.MOVE_TO_LOCATION:
            m = pk.parse_move_to_location(body)
            if m.object_id == self.me.object_id:
                self.me.x, self.me.y, self.me.z = m.cur_x, m.cur_y, m.cur_z
                self.me.position_known = True
            else:
                e = self.objects.get(m.object_id)
                if e is not None:
                    e.x, e.y, e.z = m.cur_x, m.cur_y, m.cur_z
                    e.last_seen = time.monotonic()
            self._bump("move")

        elif op == S.DELETE_OBJECT:
            oid = pk.parse_delete_object(body)
            self.objects.pop(oid, None)
            if oid == self.me.target_id:
                self.me.target_id = 0
            self._bump("delete")

        elif op == S.DIE:
            oid = pk.parse_die(body)
            if oid == self.me.object_id:
                self.me.dead = True
            else:
                e = self.objects.get(oid)
                if e is not None:
                    e.dead = True
                if oid == self.me.target_id:
                    self.me.target_id = 0
            self._bump("die")

        elif op == S.TARGET_SELECTED:
            actor, target = pk.parse_target_selected(body)
            if actor == self.me.object_id:
                self.me.target_id = target
            self._bump("target")

        elif op == S.TARGET_UNSELECTED:
            if pk.parse_delete_object(body) == self.me.object_id:
                self.me.target_id = 0
            self._bump("target")

        elif op == S.AUTO_ATTACK_START:
            if pk.parse_delete_object(body) == self.me.object_id:
                self.me.in_combat = True

        elif op == S.AUTO_ATTACK_STOP:
            if pk.parse_delete_object(body) == self.me.object_id:
                self.me.in_combat = False

    def _apply_status(self, su: pk.StatusUpdate) -> None:
        if su.object_id == self.me.object_id:
            me = self.me
            for attr, val in su.attrs.items():
                if attr == pk.SU_CUR_HP:
                    me.cur_hp = val
                elif attr == pk.SU_MAX_HP:
                    me.max_hp = val
                elif attr == pk.SU_CUR_MP:
                    me.cur_mp = val
                elif attr == pk.SU_MAX_MP:
                    me.max_mp = val
                elif attr == pk.SU_CUR_CP:
                    me.cur_cp = val
                elif attr == pk.SU_MAX_CP:
                    me.max_cp = val
                elif attr == pk.SU_LEVEL:
                    me.level = val
            if me.cur_hp > 0:
                me.dead = False
        else:
            e = self.objects.get(su.object_id)
            if e is None:
                return
            for attr, val in su.attrs.items():
                if attr == pk.SU_CUR_HP:
                    e.cur_hp = val
                elif attr == pk.SU_MAX_HP:
                    e.max_hp = val
            if e.cur_hp > 0:
                e.dead = False

    def feed_client(self, body: bytes) -> None:
        """Watch our own client's traffic -- mainly for exact position."""
        if not body:
            return
        op = body[0]
        if op == self.validate_position_opcode:
            try:
                r = Reader(body, pos=1)
                x, y, z = r.d(), r.d(), r.d()
            except ReadError:
                return
            if self.me.position_known:
                moved = distance(self.me.x, self.me.y, self.me.z, x, y, z)
                if moved > MAX_POSITION_JUMP:
                    # Either a teleport or -- more likely -- this opcode is not
                    # ValidatePosition on this server. Ignore rather than
                    # corrupt our position.
                    self._bump("position_rejected")
                    return
            self.me.x, self.me.y, self.me.z = x, y, z
            self.me.position_known = True
            self._bump("position")
        elif op == C.ENTER_WORLD:
            self.entered_world = True

    # --- housekeeping ---------------------------------------------------

    def _bump(self, key: str) -> None:
        self.stats[key] = self.stats.get(key, 0) + 1

    def _maybe_prune(self) -> None:
        now = time.monotonic()
        if now - self._last_prune < 30.0:
            return
        self._last_prune = now
        cutoff = now - STALE_AFTER
        stale = [k for k, e in self.objects.items() if e.last_seen < cutoff]
        for k in stale:
            del self.objects[k]

    def health(self) -> str:
        """Human-readable check that parsing is actually working."""
        me = self.me
        return (
            f"me={me.name or '?'} oid={me.object_id} lvl={me.level} "
            f"hp={me.cur_hp}/{me.max_hp} mp={me.cur_mp}/{me.max_mp} "
            f"pos=({me.x},{me.y},{me.z}) known={me.position_known} "
            f"objects={len(self.objects)} monsters={len(self.monsters())} "
            f"stats={self.stats}"
        )
