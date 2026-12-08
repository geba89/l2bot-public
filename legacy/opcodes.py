"""Interlude (protocol 746) opcode tables.

Two things live here and they carry very different risk:

* ``SERVER_NAMES`` / ``CLIENT_NAMES`` are **cosmetic** -- they only make the
  packet log readable. A wrong or missing name costs nothing.

* ``S`` and ``C`` are the opcodes the bot actually keys behaviour off. These
  must be right. Interlude was never officially documented, private servers do
  reorder opcodes, and the values below are the widely-used defaults rather
  than something read off *your* server. Run ``python run.py discover`` to
  confirm them against real traffic before trusting the farm loop -- it plays
  back a capture and tells you which of these match observed packet shapes.

Everything the bot needs is in ``S`` and ``C``: about a dozen opcodes total.
"""

from __future__ import annotations

from enum import IntEnum


class S(IntEnum):
    """Server -> client opcodes the bot reacts to."""

    KEY_PACKET = 0x00        # carries the XOR seed; sent in the clear
    MOVE_TO_LOCATION = 0x01  # something started moving
    CHAR_INFO = 0x03         # another player appeared
    USER_INFO = 0x04         # our own character: HP/MP/position/level
    ATTACK = 0x05
    DIE = 0x06
    SPAWN_ITEM = 0x0B        # item already on the ground
    DROP_ITEM = 0x0C         # item just dropped -- loot trigger
    GET_ITEM = 0x0D
    STATUS_UPDATE = 0x0E     # HP/MP deltas for any object
    DELETE_OBJECT = 0x12     # despawn -- drop it from world state
    NPC_INFO = 0x16          # a monster/NPC appeared
    ITEM_LIST = 0x1B
    INVENTORY_UPDATE = 0x21
    TARGET_SELECTED = 0x23
    TARGET_UNSELECTED = 0x24
    AUTO_ATTACK_START = 0x25
    AUTO_ATTACK_STOP = 0x26
    MAGIC_SKILL_USE = 0x48
    CREATURE_SAY = 0x4A
    SYSTEM_MESSAGE = 0x64


class C(IntEnum):
    """Client -> server opcodes the bot sends."""

    PROTOCOL_VERSION = 0x00
    MOVE_BACKWARD_TO_LOCATION = 0x01
    ENTER_WORLD = 0x03
    ACTION = 0x04            # click an object: attack / talk / pick up
    LOGOUT = 0x09
    REQUEST_ITEM_LIST = 0x0F
    USE_ITEM = 0x14          # potions, soulshots
    REQUEST_MAGIC_SKILL_USE = 0x2F
    SAY2 = 0x38
    RESTART = 0x46
    VALIDATE_POSITION = 0x48  # client heartbeat carrying exact coordinates


# Opcodes whose numbering is least certain on non-standard servers. The
# discovery tool reports these first.
NEEDS_VERIFICATION = frozenset(
    {
        S.MAGIC_SKILL_USE,
        S.SYSTEM_MESSAGE,
        S.CREATURE_SAY,
        C.REQUEST_MAGIC_SKILL_USE,
        C.USE_ITEM,
        C.RESTART,
        C.VALIDATE_POSITION,
    }
)


# --- Login server ---------------------------------------------------------


class LS(IntEnum):
    """Login server -> client."""

    INIT = 0x00
    LOGIN_FAIL = 0x01
    ACCOUNT_KICKED = 0x02
    LOGIN_OK = 0x03
    SERVER_LIST = 0x04       # the packet the proxy has to rewrite
    PLAY_FAIL = 0x06
    PLAY_OK = 0x07
    GG_AUTH = 0x0B


class LC(IntEnum):
    """Client -> login server."""

    REQUEST_AUTH_LOGIN = 0x00
    REQUEST_SERVER_LOGIN = 0x02
    REQUEST_SERVER_LIST = 0x05
    REQUEST_GG_AUTH = 0x07


# --- Cosmetic name tables (packet log only) -------------------------------

SERVER_NAMES: dict[int, str] = {int(op): op.name for op in S}
CLIENT_NAMES: dict[int, str] = {int(op): op.name for op in C}
LOGIN_SERVER_NAMES: dict[int, str] = {int(op): op.name for op in LS}
LOGIN_CLIENT_NAMES: dict[int, str] = {int(op): op.name for op in LC}


def name_of(table: dict[int, str], opcode: int) -> str:
    return table.get(opcode, f"Unknown_0x{opcode:02X}")
