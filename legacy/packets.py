"""Parsers for the server packets the bot needs, and builders for the ones it sends.

Design note: every parser reads only the *leading* fields it needs and then
stops. Interlude packets are append-only in practice -- private servers bolt
extra fields onto the end of UserInfo or NpcInfo, but nobody reorders the head.
Reading a 32-byte prefix of a 400-byte packet is therefore far more robust than
decoding the whole structure, and it means an unknown trailing field can never
break the farm loop.

The one packet that resists this is UserInfo, where HP sits well past a
variable-length name string. It is parsed best-effort and sanity-checked; the
authoritative HP source during combat is StatusUpdate, which is a simple
attribute-ID/value list and cannot drift.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .buffer import ReadError, Reader, Writer
from .opcodes import C

# --- StatusUpdate attribute IDs -------------------------------------------

SU_LEVEL = 0x01
SU_EXP = 0x02
SU_STR = 0x03
SU_DEX = 0x04
SU_CON = 0x05
SU_INT = 0x06
SU_WIT = 0x07
SU_MEN = 0x08
SU_CUR_HP = 0x09
SU_MAX_HP = 0x0A
SU_CUR_MP = 0x0B
SU_MAX_MP = 0x0C
SU_SP = 0x0D
SU_CUR_LOAD = 0x0E
SU_MAX_LOAD = 0x0F
SU_P_ATK = 0x11
SU_ATK_SPD = 0x12
SU_P_DEF = 0x13
SU_EVASION = 0x14
SU_ACCURACY = 0x15
SU_CRITICAL = 0x16
SU_M_ATK = 0x17
SU_CAST_SPD = 0x18
SU_M_DEF = 0x19
SU_PVP_FLAG = 0x1A
SU_KARMA = 0x1B
SU_CUR_CP = 0x21
SU_MAX_CP = 0x22

SU_NAMES = {
    SU_CUR_HP: "cur_hp", SU_MAX_HP: "max_hp",
    SU_CUR_MP: "cur_mp", SU_MAX_MP: "max_mp",
    SU_CUR_CP: "cur_cp", SU_MAX_CP: "max_cp",
    SU_LEVEL: "level", SU_PVP_FLAG: "pvp_flag", SU_KARMA: "karma",
}

# NpcInfo encodes the template id offset by this constant.
NPC_ID_OFFSET = 1_000_000


# --- parsed shapes --------------------------------------------------------


@dataclass(slots=True)
class NpcSpawn:
    object_id: int
    npc_id: int
    attackable: bool
    x: int
    y: int
    z: int
    heading: int


@dataclass(slots=True)
class CharSpawn:
    object_id: int
    x: int
    y: int
    z: int
    name: str = ""


@dataclass(slots=True)
class MoveTo:
    object_id: int
    dest_x: int
    dest_y: int
    dest_z: int
    cur_x: int
    cur_y: int
    cur_z: int


@dataclass(slots=True)
class GroundItem:
    object_id: int
    item_id: int
    x: int
    y: int
    z: int
    count: int
    dropped_by: int = 0


@dataclass(slots=True)
class StatusUpdate:
    object_id: int
    attrs: dict[int, int] = field(default_factory=dict)

    def named(self) -> dict[str, int]:
        return {SU_NAMES[k]: v for k, v in self.attrs.items() if k in SU_NAMES}


@dataclass(slots=True)
class UserSnapshot:
    object_id: int
    name: str
    x: int
    y: int
    z: int
    heading: int
    level: int = 0
    cur_hp: int = 0
    max_hp: int = 0
    cur_mp: int = 0
    max_mp: int = 0
    trustworthy: bool = True


# --- parsers --------------------------------------------------------------
#
# Each takes the decrypted body *including* the opcode byte.


def parse_npc_info(body: bytes) -> NpcSpawn:
    r = Reader(body, pos=1)
    object_id = r.ud()
    npc_id = r.d() - NPC_ID_OFFSET
    attackable = r.d() != 0
    x, y, z, heading = r.d(), r.d(), r.d(), r.d()
    return NpcSpawn(object_id, npc_id, attackable, x, y, z, heading)


def parse_char_info(body: bytes) -> CharSpawn:
    r = Reader(body, pos=1)
    x, y, z = r.d(), r.d(), r.d()
    r.d()  # heading
    object_id = r.ud()
    name = r.s()
    return CharSpawn(object_id, x, y, z, name)


def parse_move_to_location(body: bytes) -> MoveTo:
    r = Reader(body, pos=1)
    object_id = r.ud()
    return MoveTo(object_id, r.d(), r.d(), r.d(), r.d(), r.d(), r.d())


def parse_delete_object(body: bytes) -> int:
    return Reader(body, pos=1).ud()


def parse_die(body: bytes) -> int:
    return Reader(body, pos=1).ud()


def parse_target_selected(body: bytes) -> tuple[int, int]:
    """Returns ``(actor_object_id, target_object_id)``."""
    r = Reader(body, pos=1)
    return r.ud(), r.ud()


def parse_spawn_item(body: bytes) -> GroundItem:
    r = Reader(body, pos=1)
    object_id = r.ud()
    item_id = r.d()
    x, y, z = r.d(), r.d(), r.d()
    stackable = r.d()
    count = r.d() if stackable else 1
    return GroundItem(object_id, item_id, x, y, z, count)


def parse_drop_item(body: bytes) -> GroundItem:
    r = Reader(body, pos=1)
    dropped_by = r.ud()
    object_id = r.ud()
    item_id = r.d()
    x, y, z = r.d(), r.d(), r.d()
    stackable = r.d()
    count = r.d() if stackable else 1
    return GroundItem(object_id, item_id, x, y, z, count, dropped_by)


def parse_status_update(body: bytes) -> StatusUpdate:
    r = Reader(body, pos=1)
    object_id = r.ud()
    count = r.d()
    attrs: dict[int, int] = {}
    # Guard against a bogus count on a malformed/unexpected packet.
    for _ in range(min(count, r.remaining // 8)):
        # Read into locals: `attrs[r.d()] = r.d()` would evaluate the value
        # before the key and silently swap every pair.
        attr_id = r.d()
        value = r.d()
        attrs[attr_id] = value
    return StatusUpdate(object_id, attrs)


def parse_user_info(body: bytes) -> UserSnapshot:
    """Best-effort decode of our own character's full state.

    Field order past the name string varies between server builds, so the
    result is sanity-checked and flagged via ``trustworthy``. Callers should
    always take position and object id (which sit before the variable part and
    are safe), and treat HP/MP as a starting estimate that StatusUpdate will
    correct.
    """
    r = Reader(body, pos=1)
    x, y, z, heading = r.d(), r.d(), r.d(), r.d()
    object_id = r.ud()
    name = r.s()
    snap = UserSnapshot(object_id, name, x, y, z, heading)
    try:
        r.d()  # race
        r.d()  # sex
        r.d()  # class id
        snap.level = r.d()
        r.q()  # exp
        r.skip(6 * 4)  # STR DEX CON INT WIT MEN
        snap.max_hp = r.d()
        snap.cur_hp = r.d()
        snap.max_mp = r.d()
        snap.cur_mp = r.d()
    except ReadError:
        snap.trustworthy = False
        return snap

    plausible = (
        0 < snap.max_hp <= 1_000_000
        and 0 <= snap.cur_hp <= snap.max_hp
        and 0 <= snap.max_mp <= 1_000_000
        and 0 <= snap.cur_mp <= snap.max_mp
        and 1 <= snap.level <= 99
    )
    snap.trustworthy = plausible
    return snap


# --- builders -------------------------------------------------------------
#
# Each returns a decrypted body ready to hand to the proxy for encryption.


def build_action(object_id: int, x: int, y: int, z: int, shift: bool = False) -> bytes:
    """Click an object: attacks a monster, talks to an NPC, picks up an item."""
    return (
        Writer().c(C.ACTION).d(object_id).d(x).d(y).d(z).c(1 if shift else 0).bytes()
    )


def build_move_to(
    dest_x: int, dest_y: int, dest_z: int, cur_x: int, cur_y: int, cur_z: int
) -> bytes:
    """Walk to a point. Movement type 0 is a mouse click, which is what the
    client sends for normal ground movement."""
    return (
        Writer()
        .c(C.MOVE_BACKWARD_TO_LOCATION)
        .d(dest_x).d(dest_y).d(dest_z)
        .d(cur_x).d(cur_y).d(cur_z)
        .d(0)
        .bytes()
    )


def build_use_skill(skill_id: int, ctrl: bool = False, shift: bool = False) -> bytes:
    """Cast a skill on the current target. Ctrl forces the cast on a
    non-hostile target; shift casts without walking into range."""
    return (
        Writer()
        .c(C.REQUEST_MAGIC_SKILL_USE)
        .d(skill_id)
        .d(1 if ctrl else 0)
        .c(1 if shift else 0)
        .bytes()
    )


def build_use_item(item_object_id: int, ctrl: bool = False) -> bytes:
    """Use an inventory item by its *object* id (not its item template id)."""
    return Writer().c(C.USE_ITEM).d(item_object_id).d(1 if ctrl else 0).bytes()


def build_say(text: str, say_type: int = 0, target: str = "") -> bytes:
    w = Writer().c(C.SAY2).s(text).d(say_type)
    if say_type == 2:  # whisper carries a recipient name
        w.s(target)
    return w.bytes()


def build_request_item_list() -> bytes:
    return Writer().c(C.REQUEST_ITEM_LIST).bytes()
