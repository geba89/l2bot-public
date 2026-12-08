"""Python view of the L2jChill proxy's shared-memory frame.

The in-client DLL publishes the whole world into a named section
(`Local\\l2chill_cef_frame_<L2.exe pid>`, created by l2chill_cef.exe): vitals,
the target, and a command channel back to the client. This maps that section
and exposes exactly the fields a farm loop needs, reading them under the DLL's
seqlocks and writing commands the DLL executes by synthesising input.

The struct is transcribed field-for-field from `shareframe.h`
(`struct l2chill_frame_header`, version 46) up to the target block. Every field
before it is 4-byte aligned with no padding, so ctypes' natural layout matches
MSVC's. If the proxy's frame version changes, re-check the layout.
"""

from __future__ import annotations

import ctypes
import logging
import struct
import threading
from pathlib import Path
import time
from collections import namedtuple
from ctypes import wintypes

log = logging.getLogger("l2bot.frame")

# One active buff/effect, as published from MagicEffectIcons (0x7f).
Buff = namedtuple("Buff", "skill_id level seconds")

FRAME_MAGIC = 0x4632434C
# v49 appends a notify locator (chat/sys ring offsets) so we can read chat + system messages
# without transcribing the clan/party/quest span before them. v48 added type_id + name[28] to each
# radar blip; v47 added z per blip + radar_z. Transcribed early fields are unchanged across all three.
FRAME_VERSION = 51
AGGRO_CHASE = 0xFFFFFFFF     # an aggro entry's 'skill' for a CHASE: the mob is running at the target (MoveToPawn)


def _tick_ms() -> int:
    """GetTickCount(): the same clock the DLL stamps party effects with (same machine)."""
    return ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF


def _left(seconds: int, gone: float) -> int:
    """A buff's seconds left, `gone` seconds after the packet that said `seconds`. -1 (and other
    negatives: permanent / toggles) is left alone; a finite one never goes below 0."""
    if seconds is None or seconds < 0:
        return seconds
    return max(0, int(seconds - gone))
PREFIX = "Local\\l2chill_cef_frame_"

# --- notify locator + chat/sys layout (shareframe.h) ----------------------
FISH_MAGIC = 0x48534946      # "FISH": locator of the fishing block (ddraw.dll built 2026-09-10+)
AGGRO_MAGIC = 0x32524741     # "AGR2": locator of the aggro ring (attacker, target, skill; 2026-09-14+)
_AGGRO_MAX = 32
HOTKEY_MAGIC = 0x4B544F48    # "HOTK": hotkey block (keys we watch, presses, the player's last own action)
PARTY_MAGIC = 0x59545250     # "PRTY": party block (party_seq, leader, loot, count, members[9])
_PARTY_MAX = 9
_PARTY_EFFECT_MAX = 24
# struct l2chill_party_member: obj u32, level i32, class i32, race i32, cur_hp max_hp cur_mp max_mp
# cur_cp max_cp (6 x i32), name[32], effect_count u32, effects[24] x (skill u32, level i32, seconds i32), target u32
_PARTY_MEMBER_FMT = "<I" + "i" * 9 + "32sI" + "Iii" * _PARTY_EFFECT_MAX + "II"   # ... target, effects_at (v51)
_PARTY_MEMBER_SIZE = struct.calcsize(_PARTY_MEMBER_FMT)
CMD_ASSIST = 21              # take a party member's target (Action on what they have selected)
DO_PARTY_ACCEPT = 21         # RequestAnswerJoinParty 0x2A, 1
DO_PARTY_DECLINE = 22        # ... 0
DO_PARTY_LEAVE = 20          # RequestWithDrawalParty 0x2B
_HOTKEY_MAX = 4
# block layout: hk_watch[4], hk_seq, hk_last, hk_mods, player_act_ms  (9 x u32), then magic, off
NOTIFY_MAGIC = 0x4E4F5459        # scanned for; the two u32s after it are chat_seq / sys_seq offsets

# chat channels (Say2). We alert on TELL (whisper) and ALL (general) by default.
CHAT_ALL = 0
CHAT_SHOUT = 1
CHAT_TELL = 2
CHAT_PARTY = 3
CHAT_CLAN = 4
CHAT_TRADE = 8
CHAT_ALLIANCE = 9
CHAT_HERO = 17
CHAT_NAMES = {CHAT_ALL: "General", CHAT_SHOUT: "Shout", CHAT_TELL: "Whisper", CHAT_PARTY: "Party",
              CHAT_CLAN: "Clan", CHAT_TRADE: "Trade", CHAT_ALLIANCE: "Alliance", CHAT_HERO: "Hero"}

# struct l2chill_chat_line: id(u32) type(i32) name[36] text[160]  -> stride 204
_CHAT_STRIDE = 4 + 4 + 36 + 160
_CHAT_MAX = 96
SYSARG_NUMBER = 1
SYSARG_ITEM = 3
# struct l2chill_sysmsg: id(u32) msg(u32) argc(i32) args[3]; arg: type(i32) a(i32) b(i32) text[32]
_SYSARG_STRIDE = 4 + 4 + 4 + 32          # 44
_SYSMSG_STRIDE = 4 + 4 + 4 + 3 * _SYSARG_STRIDE   # 144
_SYSMSG_MAX = 48
_SYSMSG_ARGS = 3
# The CHAT SENT block (say_type / say_text[160] / say_to[36], read by CMD_SAY2) sits a fixed
# distance past sys_seq in shareframe.h: sys_seq+sys_total, sys[48], the crest block (seq/id/len +
# 256), set_crest (len + 256), the html block (seq/obj/len + 16384), bypass[256] and the ask block
# (seq/kind/obj/extra + name[36]). Every field is a u32 or a char array whose size is a multiple of
# 4, so there is no padding to account for. Validated at first use (see _locate_say).
_CREST_BYTES, _HTML_MAX, _BYPASS_MAX = 256, 16384, 256
_SAY_FROM_SYS_SEQ = (8 + _SYSMSG_MAX * _SYSMSG_STRIDE + (12 + _CREST_BYTES) + (4 + _CREST_BYTES)
                     + (12 + _HTML_MAX) + _BYPASS_MAX + (16 + 36))          # = 24152
_SAY_TEXT_MAX, _SAY_NAME_MAX = 160, 36
_SAY_LINE_CHARS, _SAY_TO_CHARS = 100, 16   # the DLL's queue_say limits (client line / name length)

# --- command vocabulary (shareframe.h) ------------------------------------
CMD_NONE = 0
CMD_TARGET_SELF = 1
CMD_USE_SKILL = 2
CMD_USE_ITEM = 3
CMD_PET_SKILL = 7            # summon casts a skill: cmd_num = RequestActionUse (0x45) action id
CMD_AUTO_SHOT = 4
CMD_DO_ACTION = 5
CMD_SAY = 15
CMD_SEND_KEY = 16            # press a hotkey (cmd_num = VK; cmd_arg = "a"/"c"/"s" modifiers)
CMD_SAY2 = 22                # Say2 packet from the frame's say_type/say_text/say_to block (whispers)
CMD_TARGET_OBJ = 19          # target a specific object id (cmd_num = obj)
CMD_MOVE = 32                # walk to a point (cmd_arg = "x,y"; DLL fills origin/z)
CMD_CHAR_START = 33          # press Start on the character-select screen (scheduled break re-entry)
CMD_DLG_ANSWER = 27          # DlgAnswer (0xC5) to a ConfirmDlg: cmd_num = message id, cmd_arg = "answer|requestId"
ASK_CONFIRM = 6              # read_ask kind: a ConfirmDlg (extra = its message id, obj = the requester)
MSG_RESURRECT = 1510         # ConfirmDlg message id: "$s1 is making an attempt to resurrect you ..."

# Virtual-key codes for the hotkey bar. F1..F12 = 0x70..0x7B.
VK_F1 = 0x70
FKEYS = {f"F{i}": VK_F1 + (i - 1) for i in range(1, 13)}

# radar blip kinds
BLIP_NPC = 0
BLIP_HOSTILE = 1
BLIP_PLAYER = 2
BLIP_ITEM = 3

# actions issued via CMD_DO_ACTION with cmd_num = one of these
DO_ATTACK = 1
DO_SIT = 2
DO_RUN = 3
DO_UNTARGET = 5
DO_SELF = 6
DO_NEXT_TARGET = 11
DO_PICKUP = 12
DO_PET_ATTACK = 7            # summon attacks our current target (0x45 action 16)
DO_PET_STOP = 8             # summon stops / cancels its action (0x45 action 17)
DO_PET_FOLLOW = 9          # TOGGLE follow<->stay (0x45 action 15)
DO_PET_UNSUMMON = 10       # dismiss the summon (0x45 action 19 pet / 52 servitor)
DO_PET_PICKUP = 13         # summon grabs the nearest ground item (0x8f RequestPetGetItem)
DO_PET_GOTO = 14           # summon walks to the owner (0x45 action 53)
DO_UNSTUCK = 37            # /unstuck (0xAA user command 52): the game's own escape -- teleports to the
                           # nearest town after the server's delay. Last resort; leaves the farm spot.
DO_RESTART = 38            # RequestRestart 0x46: leave the world to the character-select screen
DO_LOGOUT = 39             # Logout 0x09: quit to the login screen
DO_TO_VILLAGE = 63         # RequestRestartPoint 0x6D, 0 = nearest village -- the "To Village" button
DO_ITEM_LIST = 64          # RequestItemList 0x0F: the server re-sends the whole bag (refresh)
                           # on the death dialog (v50 DLL; an older DLL ignores the unknown id)

ACT_MAX = 20
CMD_ARG_MAX = 48


class Bind(ctypes.Structure):
    _fields_ = [("vk", ctypes.c_uint16), ("mods", ctypes.c_uint16)]


class Blip:
    __slots__ = ("obj", "x", "y", "z", "kind", "dead", "sweepable", "type_id", "name")

    def __init__(self, obj, x, y, kind, dead, z=None, type_id=0, name="", sweepable=False):
        self.obj, self.x, self.y, self.kind, self.dead = obj, x, y, kind, dead
        self.sweepable = sweepable  # corpse is spoiled/sweepable (DLL encodes dead==2 -> blue glow)
        self.z = z              # world height; None when the DLL is pre-v47 (no z published)
        self.type_id = type_id  # npc_id (mob) / item_id (ground item) / 0 (player) -- v48
        self.name = name        # player name, or a mob's server-name/title; "" for items -- v48

    @property
    def hostile(self) -> bool:
        return self.kind == BLIP_HOSTILE

    @property
    def is_item(self) -> bool:
        return self.kind == BLIP_ITEM


class Radar:
    __slots__ = ("x", "y", "z", "blips")

    def __init__(self, x, y, blips, z=None):
        self.x, self.y, self.blips, self.z = x, y, blips, z   # z = our world height (v47+)

    def dist(self, b: Blip) -> float:
        return ((b.x - self.x) ** 2 + (b.y - self.y) ** 2) ** 0.5

    def zdist(self, b: Blip):
        """Absolute height difference to a blip, or None if either z is unknown (pre-v47 DLL)."""
        if self.z is None or b.z is None:
            return None
        return abs(b.z - self.z)

    def nearest_hostile(self, exclude: set[int] = frozenset()) -> Blip | None:
        best, bd = None, float("inf")
        for b in self.blips:
            if b.hostile and not b.dead and b.obj not in exclude:
                d = self.dist(b)
                if d < bd:
                    best, bd = b, d
        return best

    def nearest_item(self) -> Blip | None:
        best, bd = None, float("inf")
        for b in self.blips:
            if b.is_item:
                d = self.dist(b)
                if d < bd:
                    best, bd = b, d
        return best


class BuffC(ctypes.Structure):
    """struct l2chill_buff -- one active effect (12 bytes)."""
    _fields_ = [("skill_id", ctypes.c_uint), ("level", ctypes.c_int), ("seconds", ctypes.c_int)]


class ItemC(ctypes.Structure):
    """struct l2chill_item -- one inventory slot (28 bytes). Mirrors shareframe.h exactly so the
    items[] array lands at the right offset when appended to FrameHeader."""
    _fields_ = [("obj_id", ctypes.c_uint), ("item_id", ctypes.c_uint), ("count", ctypes.c_int),
                ("enchant", ctypes.c_int), ("equipped", ctypes.c_int), ("body_part", ctypes.c_uint),
                ("mana", ctypes.c_int)]


class SkillC(ctypes.Structure):
    """struct l2chill_skill -- one learned skill (16 bytes)."""
    _fields_ = [("id", ctypes.c_uint), ("level", ctypes.c_int),
                ("passive", ctypes.c_int), ("disabled", ctypes.c_int)]


# The summon/servitor block, mapped from the located pet_obj offset. Mirrors struct l2chill_frame_
# header from `pet_obj` onward (pet_seq/pet_show_seq precede it and are read separately for the
# seqlock). Modelled as a struct rather than hand offsets so pet_effects[] (the summon's buffs,
# 724 bytes in) is reached without arithmetic that drifts if a field is ever added.
L2CHILL_PET_ITEM_MAX = 24
L2CHILL_PET_EFFECT_MAX = 24


class PetItemC(ctypes.Structure):
    """struct l2chill_pet_item (24 bytes) -- one item in the summon's inventory."""
    _fields_ = [("obj_id", ctypes.c_uint), ("item_id", ctypes.c_uint), ("count", ctypes.c_int),
                ("enchant", ctypes.c_int), ("equipped", ctypes.c_int), ("body_part", ctypes.c_uint)]


class PetBlockC(ctypes.Structure):
    """struct l2chill_frame_header, the pet slice starting at pet_obj. All members are 4-byte, so
    native alignment matches the C header exactly (the transcribed FrameHeader relies on the same)."""
    _fields_ = [
        ("pet_obj", ctypes.c_uint), ("pet_npc_id", ctypes.c_uint),
        ("pet_summon", ctypes.c_int), ("pet_level", ctypes.c_int),
        ("pet_cur_hp", ctypes.c_int), ("pet_max_hp", ctypes.c_int),
        ("pet_cur_mp", ctypes.c_int), ("pet_max_mp", ctypes.c_int),
        ("pet_fed", ctypes.c_int), ("pet_max_fed", ctypes.c_int),
        ("pet_exp_lo", ctypes.c_uint), ("pet_exp_hi", ctypes.c_uint),
        ("pet_expthis_lo", ctypes.c_uint), ("pet_expthis_hi", ctypes.c_uint),
        ("pet_expnext_lo", ctypes.c_uint), ("pet_expnext_hi", ctypes.c_uint),
        ("pet_weight", ctypes.c_int), ("pet_max_weight", ctypes.c_int),
        ("pet_p_atk", ctypes.c_int), ("pet_p_def", ctypes.c_int),
        ("pet_m_atk", ctypes.c_int), ("pet_m_def", ctypes.c_int),
        ("pet_acc", ctypes.c_int), ("pet_eva", ctypes.c_int),
        ("pet_crit", ctypes.c_int), ("pet_speed", ctypes.c_int),
        ("pet_atk_spd", ctypes.c_int), ("pet_cast_spd", ctypes.c_int),
        ("pet_name", ctypes.c_char * 32),
        ("pet_item_count", ctypes.c_uint),
        ("pet_items", PetItemC * L2CHILL_PET_ITEM_MAX),
        ("pet_effect_count", ctypes.c_uint),
        ("pet_effects", BuffC * L2CHILL_PET_EFFECT_MAX),
    ]


BUFF_MAX = 40    # L2CHILL_BUFF_MAX
ITEM_MAX = 120   # L2CHILL_ITEM_MAX
SKILL_MAX = 160  # L2CHILL_SKILL_MAX


class FrameHeader(ctypes.Structure):
    """Faithful layout through the BUFF block; later fields (items/skills/pet/radar) are ignored
    here and reached separately. The buffs sit just past the target block -- six small fields on."""
    _fields_ = [
        ("magic", ctypes.c_uint),
        ("version", ctypes.c_uint),
        ("seq", ctypes.c_uint),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("pitch", ctypes.c_int),
        ("alive", ctypes.c_uint),
        ("cast_time", ctypes.c_uint),   # reused former `reserved`: ms cast time of our last confirmed
                                        # cast (MagicSkillUser hitTime). 0 on a DLL that doesn't set it.
        ("dirty_x", ctypes.c_uint),
        ("dirty_y", ctypes.c_uint),
        ("dirty_w", ctypes.c_uint),
        ("dirty_h", ctypes.c_uint),
        ("frame_id", ctypes.c_uint),
        ("in_head", ctypes.c_uint),
        ("in_tail", ctypes.c_uint),
        ("session_seq", ctypes.c_uint),
        ("play_key1", ctypes.c_int),
        ("play_key2", ctypes.c_int),
        ("login_key1", ctypes.c_int),
        ("login_key2", ctypes.c_int),
        ("account", ctypes.c_char * 48),
        ("cmd_seq", ctypes.c_uint),
        ("cmd_type", ctypes.c_uint),
        ("cmd_arg", ctypes.c_char * CMD_ARG_MAX),
        ("cmd_num", ctypes.c_uint),
        ("cast_seq", ctypes.c_uint),
        ("cast_skill", ctypes.c_uint),
        ("cast_reuse", ctypes.c_uint),
        ("binds", Bind * ACT_MAX),
        ("bar_slot", ctypes.c_uint * 12),
        ("hotkey_seq", ctypes.c_uint),
        ("hotkey", ctypes.c_uint),
        # vitals
        ("vitals_seq", ctypes.c_uint),
        ("level", ctypes.c_int),
        ("cur_hp", ctypes.c_int),
        ("max_hp", ctypes.c_int),
        ("cur_mp", ctypes.c_int),
        ("max_mp", ctypes.c_int),
        ("cur_cp", ctypes.c_int),
        ("max_cp", ctypes.c_int),
        ("class_id", ctypes.c_int),
        ("race_id", ctypes.c_int),
        ("exp_lo", ctypes.c_uint),
        ("exp_hi", ctypes.c_uint),
        # character sheet
        ("str_", ctypes.c_int), ("dex_", ctypes.c_int), ("con_", ctypes.c_int),
        ("int_", ctypes.c_int), ("wit_", ctypes.c_int), ("men_", ctypes.c_int),
        ("sp", ctypes.c_int),
        ("cur_load", ctypes.c_int), ("max_load", ctypes.c_int),
        ("p_atk", ctypes.c_int), ("p_def", ctypes.c_int),
        ("m_atk", ctypes.c_int), ("m_def", ctypes.c_int),
        ("accuracy", ctypes.c_int), ("evasion", ctypes.c_int), ("critical", ctypes.c_int),
        ("atk_spd", ctypes.c_int), ("cast_spd", ctypes.c_int), ("speed", ctypes.c_int),
        ("karma", ctypes.c_int), ("pk_kills", ctypes.c_int), ("pvp_kills", ctypes.c_int),
        ("recom_have", ctypes.c_int), ("recom_left", ctypes.c_int),
        ("dye_str", ctypes.c_int), ("dye_dex", ctypes.c_int), ("dye_con", ctypes.c_int),
        ("dye_int", ctypes.c_int), ("dye_wit", ctypes.c_int), ("dye_men", ctypes.c_int),
        ("dye_count", ctypes.c_int),
        ("char_name", ctypes.c_char * 32),
        # target
        ("target_seq", ctypes.c_uint),
        ("target_obj", ctypes.c_uint),
        ("target_npc_id", ctypes.c_uint),
        ("target_level", ctypes.c_int),
        ("target_cur_hp", ctypes.c_int),
        ("target_max_hp", ctypes.c_int),
        ("target_hostile", ctypes.c_int),
        ("target_name", ctypes.c_char * 32),
        # --- past the target block, up to and including the buff list ---
        ("capture_all", ctypes.c_uint),
        ("kbd_want", ctypes.c_uint),
        ("want_w", ctypes.c_uint),
        ("want_h", ctypes.c_uint),
        ("buffs_seq", ctypes.c_uint),
        ("buff_count", ctypes.c_uint),
        ("buffs", BuffC * BUFF_MAX),
        # --- inventory + learned skills (immediately follow the buff block in shareframe.h) ---
        ("items_seq", ctypes.c_uint),
        ("item_count", ctypes.c_uint),
        ("item_dropped", ctypes.c_uint),
        ("items", ItemC * ITEM_MAX),
        ("skills_seq", ctypes.c_uint),
        ("skill_count", ctypes.c_uint),
        ("skills", SkillC * SKILL_MAX),
    ]


FILE_MAP_READ = 0x0004
FILE_MAP_WRITE = 0x0002

PAGE_READWRITE = 0x04
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1)
ERROR_ALREADY_EXISTS = 183
# The shared section is normally created by l2chill_cef.exe. MythicLand runs no CEF host, so
# we create it ourselves (create=True) and hold the handle for the process lifetime -- big
# enough to cover the whole header (radar + command channel sit ~88 KB in). 16 MB matches what
# the CEF host would allocate for a frame buffer and is safely larger than the header.
SECTION_BYTES = 16 * 1024 * 1024

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.OpenFileMappingW.restype = wintypes.HANDLE
k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
k32.CreateFileMappingW.restype = wintypes.HANDLE
k32.CreateFileMappingW.argtypes = [
    wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
    wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR,
]
k32.MapViewOfFile.restype = ctypes.c_void_p
k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]


class FrameError(Exception):
    pass


class Snapshot:
    """A coherent copy of the fields we care about, taken under the seqlocks."""

    __slots__ = (
        "level", "cur_hp", "max_hp", "cur_mp", "max_mp", "cur_cp", "max_cp",
        "char_name", "target_obj", "target_npc_id", "target_level",
        "target_cur_hp", "target_max_hp", "target_hostile", "target_name",
        "alive", "class_id",
    )

    @property
    def hp_ratio(self) -> float:
        return self.cur_hp / self.max_hp if self.max_hp else 1.0

    @property
    def mp_ratio(self) -> float:
        return self.cur_mp / self.max_mp if self.max_mp else 1.0

    @property
    def cp_ratio(self) -> float:
        return self.cur_cp / self.max_cp if self.max_cp else 1.0

    @property
    def has_target(self) -> bool:
        return self.target_obj != 0

    @property
    def target_dead(self) -> bool:
        return self.has_target and self.target_max_hp > 0 and self.target_cur_hp <= 0

    @property
    def target_hp_ratio(self) -> float:
        return self.target_cur_hp / self.target_max_hp if self.target_max_hp else 0.0


class SharedFrame:
    def __init__(self, pid: int, create: bool = False) -> None:
        self.pid = pid
        name = f"{PREFIX}{pid}"
        created_new = False
        if create:
            # We own the section: the in-client proxy only OpenFileMapping's it and
            # retries every frame, so it maps ours as soon as we exist. Holding the
            # handle for our lifetime keeps the section alive for the proxy.
            self._h = k32.CreateFileMappingW(
                INVALID_HANDLE_VALUE, None, PAGE_READWRITE, 0, SECTION_BYTES, name
            )
            created_new = ctypes.get_last_error() != ERROR_ALREADY_EXISTS
            if not self._h:
                raise FrameError(f"CreateFileMapping {name!r} failed (err {ctypes.get_last_error()})")
        else:
            self._h = k32.OpenFileMappingW(FILE_MAP_READ | FILE_MAP_WRITE, False, name)
            if not self._h:
                raise FrameError(
                    f"no shared section {name!r} (err {ctypes.get_last_error()}). "
                    f"Is the client running in-world (and, on MythicLand, is the host created)?"
                )
        # Map the whole section (0 = to end): the radar block lives well past
        # the header fields we transcribed, so a header-sized view would not
        # reach it.
        self._view = k32.MapViewOfFile(self._h, FILE_MAP_READ | FILE_MAP_WRITE, 0, 0, 0)
        if not self._view:
            raise FrameError(f"MapViewOfFile failed (err {ctypes.get_last_error()})")
        self._hdr = FrameHeader.from_address(self._view)
        if created_new:
            # Lay down the header the proxy validates before it will publish: magic,
            # version, and a nominal surface size (nonzero so the proxy is happy; we
            # never draw, so the exact values do not matter). alive=1.
            self._hdr.magic = FRAME_MAGIC
            self._hdr.version = FRAME_VERSION
            self._hdr.width = 1024
            self._hdr.height = 768
            self._hdr.pitch = 1024 * 4
            self._hdr.alive = 1
        if self._hdr.magic != FRAME_MAGIC:
            raise FrameError(f"bad magic 0x{self._hdr.magic:08X}")
        if self._hdr.version != FRAME_VERSION:
            raise FrameError(
                f"frame version {self._hdr.version}, this reader expects "
                f"{FRAME_VERSION}; re-check the struct layout in shareframe.py"
            )
        self._radar_off = 0   # located lazily from its signature, then cached
        self._buffs_off = 0   # buff_count offset (buffs_seq precedes it); located lazily
        self._pet_off = 0     # pet_obj offset (pet_seq precedes it by 8); located lazily
        self._notify_chat_off = 0   # chat_seq offset, from the notify locator (magic scan); cached
        self._notify_sys_off = 0    # sys_seq offset; 0 until located (or -1 = scanned, not found)
        self._say_off = 0           # say_type offset (derived from sys_seq); 0 = not yet, -1 = absent
        self._fish_off = 0          # fish_seq offset (fish locator); 0 = not yet, -1 = absent (old DLL)
        self._aggro_off = 0         # aggro_seq offset (aggro locator); 0 = not yet, -1 = absent
        # A locator MISS is remembered too (see _locate_radar): a full signature scan costs ~370 ms,
        # and before the fix every read while the block was unpopulated re-ran it -- brain tick plus
        # the 5 Hz console poll -> ~4.5 s of CPU demanded per second, a whole core on a 2-core box,
        # the GIL monopolised so the console could not even serve its config page.
        self._radar_miss_at = 0.0
        self._pet_miss_at = 0.0

        # Cast guard: monotonic deadline until which a PLAYER cast is assumed in flight. On this
        # server, CHANGING or DROPPING the target mid-cast CANCELS the cast, so the brain must not
        # retarget while this is in the future. Stamped by use_skill() below (so every player cast --
        # brain heals/buffs/nukes AND summon-controller resummon/heal/buff -- is covered, since both
        # share this one frame instance). See is_casting()/hold_cast().
        self.cast_hold_until = 0.0
        self._cast_default_hold = 1.4   # a normal Interlude spell cast; brief enough not to stall defend

    # --- reading --------------------------------------------------------

    def _read_seqlocked(self, seq_field: str, copy) -> int:
        """Copy fields while a seqlock reads even and stable (odd = mid-write). Returns the seq the
        copy is consistent with (callers that time a packet's arrival key on it)."""
        hdr = self._hdr
        s1 = 0
        for _ in range(8):
            s1 = getattr(hdr, seq_field)
            if s1 & 1:
                continue
            copy()
            s2 = getattr(hdr, seq_field)
            if s1 == s2:
                return s1
        # Give up gracefully: use whatever we last copied.

    def read(self) -> Snapshot:
        hdr = self._hdr
        snap = Snapshot()
        snap.alive = hdr.alive
        snap.class_id = int(getattr(hdr, "class_id", -1))

        def copy_vitals():
            snap.level = hdr.level
            snap.cur_hp, snap.max_hp = hdr.cur_hp, hdr.max_hp
            snap.cur_mp, snap.max_mp = hdr.cur_mp, hdr.max_mp
            snap.cur_cp, snap.max_cp = hdr.cur_cp, hdr.max_cp
            snap.char_name = hdr.char_name.decode("latin1", "replace")

        def copy_target():
            snap.target_obj = hdr.target_obj
            snap.target_npc_id = hdr.target_npc_id
            snap.target_level = hdr.target_level
            snap.target_cur_hp, snap.target_max_hp = hdr.target_cur_hp, hdr.target_max_hp
            snap.target_hostile = hdr.target_hostile
            snap.target_name = hdr.target_name.decode("latin1", "replace")

        self._read_seqlocked("vitals_seq", copy_vitals)
        self._read_seqlocked("target_seq", copy_target)
        return snap

    # --- radar ----------------------------------------------------------
    #
    # The radar block sits far past the fields we transcribed, so it is found by
    # signature rather than a fixed offset: radar_x/radar_y (world coords),
    # heading (<65536), count (<=64), then `count` blips of {obj,x,y,kind,dead}.
    # That is unmistakable, and locating it by shape rather than offset means a
    # change to the frame layout does not silently misread it. The offset is
    # cached once found (it is constant for a given build).

    _RADAR_HINT = 0x15650  # radar_x offset observed on frame v46; verified before use

    def _read_i32(self, off: int) -> int:
        import struct
        return struct.unpack_from("<i", ctypes.string_at(self._view + off, 4))[0]

    def _read_u32(self, off: int) -> int:
        import struct
        return struct.unpack_from("<I", ctypes.string_at(self._view + off, 4))[0]

    # v48 radar layout, relative to radar_x (= off):
    #   radar_x(0) radar_y(4) radar_z(8) heading(12) count(16) then blips at off+20
    #   blip = obj(0) x(4) y(8) z(12) kind(16) dead(20) type_id(24) name[28](28), stride 56
    _BLIP_STRIDE = 56
    _BLIPS_AT = 20

    def _looks_like_radar(self, off: int) -> bool:
        """off points at radar_x."""
        rx, ry = self._read_i32(off), self._read_i32(off + 4)
        heading, count = self._read_u32(off + 12), self._read_u32(off + 16)
        if heading > 65535 or not (1 <= count <= 64):
            return False
        if not (abs(rx) < 400000 and abs(ry) < 400000 and (rx or ry)):
            return False
        for j in range(min(count, 6)):
            b = off + self._BLIPS_AT + j * self._BLIP_STRIDE
            kind, dead, obj = self._read_i32(b + 16), self._read_i32(b + 20), self._read_u32(b)
            if kind not in (0, 1, 2, 3) or dead not in (0, 1) or obj < 0x1000:
                return False
            if not (abs(self._read_i32(b + 4)) < 400000 and abs(self._read_i32(b + 8)) < 400000):
                return False
        return True

    # Seconds to wait before re-running a full scan after a miss. The radar appears within a second
    # of entering the world; a summon can take a while (or never come) -- and while it is absent the
    # brain asks for it every tick, so its backoff is longer.
    RADAR_RESCAN = 2.0
    PET_RESCAN = 3.0
    PET_STALE_RESCAN = 30.0     # a saved pet offset reading 'no summon' is re-verified this often

    # ---- discovered offsets persist across runs: they are constants of a given DLL build ----
    _OFFSETS_FILE = Path(__file__).resolve().parent.parent / "logs" / "frame_offsets.json"

    def _saved_offsets(self) -> dict:
        """{"radar": off, "pet": off} remembered from an earlier run of THIS frame version, else {}."""
        cache = getattr(self, "_saved_cache", None)
        if cache is None:
            cache = {}
            try:
                import json
                data = json.loads(self._OFFSETS_FILE.read_text(encoding="utf-8"))
                cache = dict(data.get(f"v{FRAME_VERSION}", {}))
            except Exception:
                pass
            self._saved_cache = cache
        return cache

    def _remember_offset(self, key: str, off: int) -> None:
        """Best-effort: write a discovered offset so the next run skips the scan entirely."""
        try:
            import json
            data = {}
            if self._OFFSETS_FILE.is_file():
                data = json.loads(self._OFFSETS_FILE.read_text(encoding="utf-8"))
            data.setdefault(f"v{FRAME_VERSION}", {})[key] = off
            self._OFFSETS_FILE.parent.mkdir(parents=True, exist_ok=True)
            self._OFFSETS_FILE.write_text(json.dumps(data, indent=1), encoding="utf-8")
            self._saved_cache = dict(data[f"v{FRAME_VERSION}"])
        except Exception:
            pass

    def _plausible_radar_slot(self, off: int) -> bool:
        """A LENIENT check for an offset we already trust (hint / saved): the block may be
        unpopulated (count 0, coords 0 -- loading screen, empty area), which the strict scan
        rejects because on unknown memory an all-zero block proves nothing. Never used for scanning."""
        try:
            heading, count = self._read_u32(off + 12), self._read_u32(off + 16)
        except Exception:
            return False
        if heading > 65535 or count > 64:
            return False
        for j in range(min(count, 6)):
            b = off + self._BLIPS_AT + j * self._BLIP_STRIDE
            if self._read_i32(b + 16) not in (0, 1, 2, 3) or self._read_i32(b + 20) not in (0, 1, 2):
                return False
        return True

    # A saved offset that only passes the LENIENT check is provisional: the strict scan keeps
    # running at this cadence until the block is confirmed there, and moves the offset when the
    # radar turns up elsewhere. A DLL build that grows the header without bumping the frame
    # version (2026-09-19: the party block gained 36 bytes) leaves the cache pointing at memory
    # that reads as an empty radar -- which the lenient check accepts -- and the bot then saw no
    # world at all (no position, no mobs, no drops) while vitals and the summon still worked.
    STALE_RESCAN = 2.0

    def _locate_radar(self) -> int:
        if self._radar_off and not getattr(self, "_radar_provisional", False):
            return self._radar_off
        now = time.monotonic()
        saved = self._radar_off or self._saved_offsets().get("radar")
        if saved and self._looks_like_radar(saved):
            self._radar_off = saved                   # confirmed: the block is live at this offset
            self._radar_provisional = False
            return saved
        if self._radar_off and now - getattr(self, "_radar_check_at", 0.0) < self.STALE_RESCAN:
            return self._radar_off                    # provisional, re-checked a moment ago
        self._radar_check_at = now
        if self._looks_like_radar(self._RADAR_HINT):
            self._radar_off = self._RADAR_HINT
            self._radar_provisional = False
            self._remember_offset("radar", self._RADAR_HINT)
            return self._RADAR_HINT
        if not self._radar_off and now - getattr(self, "_radar_miss_at", 0.0) < self.RADAR_RESCAN:
            return 0                                  # missed a moment ago: don't burn 370 ms again
        for off in range(0x400, 0x40000, 4):
            if self._looks_like_radar(off):
                if self._radar_off and off != self._radar_off:
                    log.warning("radar block moved: %d -> %d (a new DLL build); cache updated", self._radar_off, off)
                self._radar_off = off
                self._radar_provisional = False
                self._remember_offset("radar", off)
                return off
        self._radar_miss_at = now
        if self._radar_off:
            return self._radar_off                    # still provisional: nothing better found
        # nothing strict anywhere (loading screen / empty area): the saved offset is used
        # provisionally when its memory at least looks like an empty radar
        if saved and self._plausible_radar_slot(saved):
            self._radar_off = saved
            self._radar_provisional = True
            return saved
        return 0

    def read_radar(self) -> "Radar | None":
        off = self._locate_radar()
        if not off:
            return None
        import struct
        seq_off = off - 4  # radar_seq precedes radar_x
        for _ in range(8):
            s1 = self._read_u32(seq_off)
            if s1 & 1:
                continue
            rx, ry, rz = self._read_i32(off), self._read_i32(off + 4), self._read_i32(off + 8)
            count = min(self._read_u32(off + 16), 64)
            raw = ctypes.string_at(self._view + off + self._BLIPS_AT, count * self._BLIP_STRIDE)
            s2 = self._read_u32(seq_off)
            if s1 != s2:
                continue
            blips = []
            for j in range(count):
                obj, x, y, z, kind, dead, tid, nm = struct.unpack_from(
                    "<IiiiiiI28s", raw, j * self._BLIP_STRIDE)
                name = nm.split(b"\x00", 1)[0].decode("latin1", "replace")
                blips.append(Blip(obj, x, y, kind, bool(dead), z=z, type_id=tid, name=name,
                                  sweepable=(dead == 2)))   # DLL marks a spoiled corpse dead==2
            return Radar(rx, ry, blips, z=rz)
        return None

    # --- chat + system messages (v49) -----------------------------------
    #
    # chat[] and sys[] sit far past the fields we transcribe, after the whole clan/party/quest span.
    # Rather than mirror all of that, the DLL writes a small locator at the struct tail: the magic
    # NOTIFY_MAGIC followed by the byte offsets of chat_seq and sys_seq. We scan the mapped section
    # for the magic once, validate the offsets, and cache them. Both rings then read like the radar:
    # a seqlock guards a consistent copy, and a *_total counter says how many have ever arrived so a
    # reader knows what it missed. Requires the v49 DLL; older DLLs never write the magic, so the
    # locator stays unfound and the readers return nothing (the bot's alerts/stats just stay quiet).

    LOCATOR_RETRY = 5.0   # a block not found is looked for again after this (it used to be never)

    def _cached_off(self, name: str):
        """A magic-located block's cached offset. >0 = found; 0 = scan now (never scanned, or the
        retry after a miss is due); None = missed a moment ago, report 'absent' without rescanning.
        A miss used to be cached for the whole session: a bot that read before the DLL had mapped
        the section and written the magics lost party support, alerts, drops and aggro until a
        restart (code review 2026-09-26)."""
        v = getattr(self, name, 0) or 0
        if v > 0:
            return v
        if v == -1 and time.monotonic() - (getattr(self, "_miss_at", None) or {}).get(name, 0.0) < self.LOCATOR_RETRY:
            return None
        return 0

    def _mark_miss(self, name: str) -> None:
        setattr(self, name, -1)
        if getattr(self, "_miss_at", None) is None:
            self._miss_at = {}
        self._miss_at[name] = time.monotonic()

    def _locate_notify(self):
        """Return (chat_off, sys_off) or (0, 0). Cached; scans the section once for NOTIFY_MAGIC."""
        if self._notify_sys_off == -1 and self._cached_off("_notify_sys_off") is None:
            return 0, 0                              # missed a moment ago (older DLL, or not mapped yet)
        if self._notify_chat_off and self._notify_sys_off > 0:
            return self._notify_chat_off, self._notify_sys_off
        import struct
        needle = struct.pack("<I", NOTIFY_MAGIC)
        blob = ctypes.string_at(self._view, min(SECTION_BYTES, 2 * 1024 * 1024))
        start = 0
        while True:
            i = blob.find(needle, start)
            if i < 0 or i + 12 > len(blob):
                break
            start = i + 4
            chat_off, sys_off = struct.unpack_from("<II", blob, i + 4)
            # Structural validation so a stray occurrence of the magic can't be mistaken for the
            # locator: both offsets in range + 4-aligned, chat precedes sys (as in the struct), and
            # each points at a plausible *_total (0 before any message, never absurdly large).
            if not (0x100 <= chat_off < sys_off < len(blob) - 8):
                continue
            if (chat_off | sys_off) & 3:
                continue
            chat_total = struct.unpack_from("<I", blob, chat_off + 4)[0]
            sys_total = struct.unpack_from("<I", blob, sys_off + 4)[0]
            if chat_total > 10_000_000 or sys_total > 100_000_000:
                continue
            self._notify_chat_off, self._notify_sys_off = chat_off, sys_off
            return chat_off, sys_off
        self._mark_miss("_notify_sys_off")                     # mark "scanned, absent" so we don't rescan 2 MB
        return 0, 0

    # --- fishing block (magic-located, like notify) ---------------------
    _FISH_FIELDS = ("state", "obj", "type", "hp", "time", "mode", "good", "anim", "penalty",
                    "color", "deceptive", "lure", "win", "x", "y", "z")

    def _locate_fish(self) -> int:
        """Byte offset of fish_seq, or 0. Scans once for FISH_MAGIC (+ offset) like _locate_notify."""
        c = self._cached_off("_fish_off")
        if c is None or c:
            return c or 0
        import struct
        needle = struct.pack("<I", FISH_MAGIC)
        blob = ctypes.string_at(self._view, min(SECTION_BYTES, 2 * 1024 * 1024))
        start = 0
        while True:
            i = blob.find(needle, start)
            if i < 0 or i + 8 > len(blob):
                break
            start = i + 4
            off = struct.unpack_from("<I", blob, i + 4)[0]
            if 0x100 <= off < len(blob) - 64 and not (off & 3):
                self._fish_off = off
                return off
        self._mark_miss("_fish_off")
        return 0

    def read_fishing(self):
        """The fishing block as a dict (see _FISH_FIELDS + 'updates'), or None on a DLL without it.
        state: 0 idle, 1 rod cast, 2 fish on (mode 1 = pulling -> Reeling, 0 = resting -> Pumping),
        3 ended (win 1/0). 'updates' counts fishing packets, so a caller can tell a fresh value from
        a stale one across casts."""
        off = self._locate_fish()
        if not off:
            return None
        import struct
        for _ in range(8):
            s1 = self._read_u32(off)
            if s1 & 1:
                continue
            raw = ctypes.string_at(self._view + off + 4, 17 * 4)
            if self._read_u32(off) != s1:
                continue
            vals = struct.unpack_from("<16iI", raw)
            d = dict(zip(self._FISH_FIELDS, vals[:16]))
            d["updates"] = vals[16]
            return d
        return None

    # --- aggro ring (who hits us / the summon), magic-located like the fish block -------------
    def _locate_aggro(self) -> int:
        c = self._cached_off("_aggro_off")
        if c is None or c:
            return c or 0
        import struct
        needle = struct.pack("<I", AGGRO_MAGIC)
        blob = ctypes.string_at(self._view, min(SECTION_BYTES, 2 * 1024 * 1024))
        start = 0
        while True:
            i = blob.find(needle, start)
            if i < 0 or i + 8 > len(blob):
                break
            start = i + 4
            off = struct.unpack_from("<I", blob, i + 4)[0]
            if 0x100 <= off < len(blob) - (12 + _AGGRO_MAX * 12) and not (off & 3):
                self._aggro_off = off
                return off
        self._mark_miss("_aggro_off")
        return 0

    # --- party (support role) -----------------------------------------------------------
    def _locate_party(self) -> int:
        c = self._cached_off("_party_off")
        if c is None or c:
            return c or 0
        needle = struct.pack("<I", PARTY_MAGIC)
        blob = ctypes.string_at(self._view, min(SECTION_BYTES, 2 * 1024 * 1024))
        start = 0
        while True:
            i = blob.find(needle, start)
            if i < 0 or i + 8 > len(blob):
                break
            start = i + 4
            off = struct.unpack_from("<I", blob, i + 4)[0]
            if 0x100 <= off < len(blob) - (16 + _PARTY_MAX * _PARTY_MEMBER_SIZE) and not (off & 3):
                self._party_off = off
                return off
        self._mark_miss("_party_off")
        return 0

    def party_available(self) -> bool:
        return self._locate_party() > 0

    def read_party(self):
        """The party as {'leader': obj, 'loot': rule, 'members': [{obj, name, level, cls, race, hp,
        max_hp, mp, max_mp, cp, max_cp, target, effects: [Buff]}]} -- members OTHER than us (the
        server never lists the recipient). None when the DLL has no party block. A leader id that
        matches no member means WE lead. Seqlocked."""
        off = self._locate_party()
        if not off:
            return None
        size = 16 + _PARTY_MAX * _PARTY_MEMBER_SIZE
        for _ in range(8):
            s1 = struct.unpack_from("<I", ctypes.string_at(self._view + off, 4), 0)[0]
            if s1 & 1:
                continue
            raw = ctypes.string_at(self._view + off, size)
            s2 = struct.unpack_from("<I", ctypes.string_at(self._view + off, 4), 0)[0]
            if s1 != s2:
                continue
            _, leader, loot, count = struct.unpack_from("<IIiI", raw, 0)
            members = []
            for i in range(min(count, _PARTY_MAX)):
                f = struct.unpack_from(_PARTY_MEMBER_FMT, raw, 16 + i * _PARTY_MEMBER_SIZE)
                obj, level, cls, race, chp, mhp, cmp_, mmp, ccp, mcp = f[:10]
                name = f[10].split(b"\0", 1)[0].decode("latin1", "replace")
                n_eff = min(f[11], _PARTY_EFFECT_MAX)
                target = f[12 + _PARTY_EFFECT_MAX * 3]
                effects_at = f[13 + _PARTY_EFFECT_MAX * 3]
                # the seconds were true when this member's PartySpelled ARRIVED: count down from it
                gone = (((_tick_ms() - effects_at) & 0xFFFFFFFF) / 1000.0) if effects_at else 0.0
                effects = [Buff(f[12 + k * 3], f[13 + k * 3], _left(f[14 + k * 3], gone))
                           for k in range(n_eff) if f[12 + k * 3]]
                if obj:
                    members.append({"obj": obj, "name": name, "level": level, "cls": cls, "race": race,
                                    "hp": chp, "max_hp": mhp, "mp": cmp_, "max_mp": mmp, "cp": ccp, "max_cp": mcp,
                                    "target": target, "effects": effects})
            return {"leader": leader, "loot": loot, "members": members}
        return None

    def read_ask(self):
        """The pending invitation: (seq, kind, name, extra) -- kind 1 = party (extra = loot rule),
        4 = friend, 5 = trade, 0 = nothing. (0, 0, '', 0) without the party-capable DLL."""
        off = self._locate_party()
        if not off:
            return (0, 0, "", 0)
        base = self._party_base_off()
        if not base:
            return (0, 0, "", 0)
        raw = ctypes.string_at(self._view + base, 4 + 4 + 4 + 4 + 36)
        seq, kind, obj, extra = struct.unpack_from("<IiIi", raw, 0)
        name = raw[16:52].split(b"\0", 1)[0].decode("latin1", "replace")
        return (seq, kind, name, extra)

    def read_ask_full(self):
        """The pending question WITH the object word: (seq, kind, obj, extra, name). For a
        ConfirmDlg (kind ASK_CONFIRM) obj = the requester id DlgAnswer echoes back, extra = the
        message id, name = its first text argument (who is asking)."""
        off = self._locate_party()
        base = self._party_base_off() if off else 0
        if not base:
            return (0, 0, 0, 0, "")
        raw = ctypes.string_at(self._view + base, 4 + 4 + 4 + 4 + 36)
        seq, kind, obj, extra = struct.unpack_from("<IiIi", raw, 0)
        name = raw[16:52].split(b"\0", 1)[0].decode("latin1", "replace")
        return (seq, kind, obj, extra, name)

    def dlg_answer(self, msg_id: int, yes: bool, request_id: int = 0) -> None:
        """Answer a ConfirmDlg (a resurrection offer, a summon request): DlgAnswer 0xC5."""
        self._command(CMD_DLG_ANSWER, int(msg_id), ("%d|%d" % (1 if yes else 0, int(request_id))).encode())

    def _party_base_off(self) -> int:
        """ask_seq's offset: stored right after party_off in the header (the PRTY locator's third word)."""
        c = self._cached_off("_ask_off")
        if c is None or c:
            return c or 0
        needle = struct.pack("<I", PARTY_MAGIC)
        blob = ctypes.string_at(self._view, min(SECTION_BYTES, 2 * 1024 * 1024))
        i = blob.find(needle)
        if i < 0 or i + 12 > len(blob):
            self._mark_miss("_ask_off")
            return 0
        off = struct.unpack_from("<I", blob, i + 8)[0]
        self._ask_off = off if (0x100 <= off < len(blob) - 64 and not (off & 3)) else -1
        return max(self._ask_off, 0)

    def party_accept(self) -> None:
        self._command(CMD_DO_ACTION, DO_PARTY_ACCEPT)

    def party_decline(self) -> None:
        self._command(CMD_DO_ACTION, DO_PARTY_DECLINE)

    def assist(self, member_obj: int) -> None:
        """Select what a party member has selected (the DLL's own assist: Action on their target)."""
        self._command(CMD_ASSIST, member_obj)

    # --- hotkeys / player input (assist mode) -------------------------------------------
    def _locate_hotkeys(self) -> int:
        c = self._cached_off("_hk_off")
        if c is None or c:
            return c or 0
        import struct
        needle = struct.pack("<I", HOTKEY_MAGIC)
        blob = ctypes.string_at(self._view, min(SECTION_BYTES, 2 * 1024 * 1024))
        start = 0
        while True:
            i = blob.find(needle, start)
            if i < 0 or i + 8 > len(blob):
                break
            start = i + 4
            off = struct.unpack_from("<I", blob, i + 4)[0]
            if 0x100 <= off < len(blob) - 9 * 4 and not (off & 3):
                self._hk_off = off
                return off
        self._mark_miss("_hk_off")
        return 0

    def hotkeys_available(self) -> bool:
        return self._locate_hotkeys() > 0

    def watch_hotkeys(self, vks) -> None:
        """Tell the DLL which virtual keys to report (up to 4; 0 clears a slot)."""
        off = self._locate_hotkeys()
        if not off:
            return
        import struct
        vals = [int(v) & 0xFF for v in list(vks)[:_HOTKEY_MAX]] + [0] * _HOTKEY_MAX
        ctypes.memmove(self._view + off, struct.pack("<4I", *vals[:_HOTKEY_MAX]), 16)

    def read_hotkey(self):
        """(press counter, last key, modifier bits) -- compare the counter with the last one seen."""
        off = self._locate_hotkeys()
        if not off:
            return (0, 0, 0)
        import struct
        seq, vk, mods = struct.unpack_from("<III", ctypes.string_at(self._view + off + 16, 12), 0)
        return (seq, vk, mods)

    def player_act_ms(self) -> int:
        """GetTickCount() of the player's last own action packet (0 = never / old DLL)."""
        off = self._locate_hotkeys()
        if not off:
            return 0
        import struct
        return struct.unpack_from("<I", ctypes.string_at(self._view + off + 28, 4), 0)[0]

    def read_aggro(self, since_total: int = 0):
        """New aggro entries since `since_total` as ([(attacker_obj, target_obj, skill_id), ...],
        total, self_obj), newest last -- or None on a DLL without the ring. A target equal to
        self_obj is a hit on US; any other target is a hit on our summon (the DLL records only
        those two). skill_id is 0 for a plain hit, else the skill being CAST at the target."""
        off = self._locate_aggro()
        if not off:
            return None
        import struct
        for _ in range(8):
            s1 = self._read_u32(off)
            if s1 & 1:
                continue
            raw = ctypes.string_at(self._view + off + 4, 8 + _AGGRO_MAX * 12)
            if self._read_u32(off) != s1:
                continue
            total, self_obj = struct.unpack_from("<II", raw)
            out = []
            if total > since_total:
                n_new = min(total - since_total, _AGGRO_MAX)
                for k in range(total - n_new + 1, total + 1):
                    a, t, sk = struct.unpack_from("<III", raw, 8 + ((k - 1) % _AGGRO_MAX) * 12)
                    out.append((a, t, sk))
            return out, total, self_obj
        return None

    def read_chat(self, since_total: int = 0) -> "tuple[list, int]":
        """Chat lines with id in (since_total, chat_total], newest last, as
        [{'id','type','name','text'}], plus the current chat_total. [] on an older DLL / no chat."""
        off, _ = self._locate_notify()
        if not off:
            return [], since_total
        return self._read_ring(off, since_total, _CHAT_MAX, _CHAT_STRIDE, self._parse_chat_line)

    def read_sys(self, since_total: int = 0) -> "tuple[list, int]":
        """System messages with id in (since_total, sys_total], newest last, as
        [{'id','msg','args':[{'type','a','b','text'}]}], plus the current sys_total."""
        _, off = self._locate_notify()
        if not off:
            return [], since_total
        return self._read_ring(off, since_total, _SYSMSG_MAX, _SYSMSG_STRIDE, self._parse_sysmsg)

    def _read_ring(self, off, since_total, ring_max, stride, parse):
        """Shared reader for the chat/sys rings: layout is seq(u32) total(u32) entries[ring_max].
        Entry N (1-based, from `total`) lives at slot (N-1) % ring_max. Seqlocked."""
        for _ in range(8):
            s1 = self._read_u32(off)                 # *_seq
            if s1 & 1:
                continue
            total = self._read_u32(off + 4)          # *_total
            if total <= since_total:                 # nothing new: skip copying the whole ring
                if self._read_u32(off) == s1:        # (the console polls this 5x/s, mostly idle)
                    return [], total
                continue
            raw = ctypes.string_at(self._view + off + 8, ring_max * stride)
            s2 = self._read_u32(off)
            if s1 != s2:
                continue
            out = []
            if total > since_total:
                n_new = min(total - since_total, ring_max)   # can't recover more than the ring holds
                for k in range(total - n_new + 1, total + 1):
                    ent = parse(raw, ((k - 1) % ring_max) * stride)
                    if ent is not None:
                        out.append(ent)
            return out, total
        return [], since_total

    @staticmethod
    def _parse_chat_line(raw, o):
        import struct
        cid, ctype = struct.unpack_from("<Ii", raw, o)
        if not cid:
            return None
        name = raw[o + 8:o + 8 + 36].split(b"\x00", 1)[0].decode("utf-8", "replace")
        text = raw[o + 44:o + 44 + 160].split(b"\x00", 1)[0].decode("utf-8", "replace")
        return {"id": cid, "type": ctype, "name": name, "text": text}

    @staticmethod
    def _parse_sysmsg(raw, o):
        import struct
        sid, msg, argc = struct.unpack_from("<IIi", raw, o)
        if not sid:
            return None
        args = []
        for j in range(min(max(argc, 0), _SYSMSG_ARGS)):
            ao = o + 12 + j * _SYSARG_STRIDE
            atype, a, b = struct.unpack_from("<iii", raw, ao)
            txt = raw[ao + 12:ao + 12 + 32].split(b"\x00", 1)[0].decode("utf-8", "replace")
            args.append({"type": atype, "a": a, "b": b, "text": txt})
        return {"id": sid, "msg": msg, "args": args}

    # --- buffs & pet (located by signature, like the radar) ------------
    #
    # These live before the radar in the struct. They are only WRITTEN when the server resends
    # them (a buff/summon change), so before the first such packet after the section exists they
    # read empty -- read_buffs returns None (unknown) until it has ever located a populated list.

    def read_buffs(self):
        """Our active buffs as a list of Buff(skill_id, level, seconds). Read straight from the
        transcribed struct (buff_count + buffs[40]) under the buffs_seq seqlock -- no signature
        scan: the field offset is fixed. [] means the frame currently holds no buffs (the server
        only (re)sends MagicEffectIcons 0x7f when the set CHANGES, so it can legitimately be empty
        until the next change -- callers must not read that as 'I have zero buffs' too eagerly)."""
        hdr = self._hdr
        out = []

        def copy():
            nonlocal out
            count = hdr.buff_count
            if count > BUFF_MAX:
                count = BUFF_MAX
            out = [Buff(hdr.buffs[i].skill_id, hdr.buffs[i].level, hdr.buffs[i].seconds)
                   for i in range(count)]

        seq = self._read_seqlocked("buffs_seq", copy)
        # COUNT DOWN from the packet's ARRIVAL: the DLL writes the seconds once per packet. Anchored
        # on buffs_seq changing (every packet bumps it), never on the numbers changing -- a recast
        # sends the same full duration as the cast before it.
        now = time.monotonic()
        if seq != getattr(self, "_buffs_seq_seen", None):
            self._buffs_seq_seen, self._buffs_at = seq, now
        gone = now - getattr(self, "_buffs_at", now)
        if gone > 0:
            out = [Buff(b.skill_id, b.level, _left(b.seconds, gone)) for b in out]
        return out

    def read_inventory(self) -> list:
        """The character's inventory as [{'item_id','obj','count','enchant','equipped'}], read from
        the transcribed items[] array under the items_seq seqlock. Populated by the DLL's ItemList
        (0x1B) handler (already whitelisted under MYTHIC_NO_CRYPT). [] until the first ItemList."""
        hdr = self._hdr
        out = []

        def copy():
            nonlocal out
            count = min(hdr.item_count, ITEM_MAX)
            out = [{"item_id": hdr.items[i].item_id, "obj": hdr.items[i].obj_id,
                    "count": hdr.items[i].count, "enchant": hdr.items[i].enchant,
                    "equipped": bool(hdr.items[i].equipped)}
                   for i in range(count) if hdr.items[i].item_id]

        self._read_seqlocked("items_seq", copy)
        return out

    def read_skills(self) -> list:
        """The character's LEARNED skills as [{'id','level','passive','disabled'}], from skills[]
        under the skills_seq seqlock. Populated by the DLL's SkillList (0x58) handler -- needs 0x58
        whitelisted under MYTHIC_NO_CRYPT (and the frame v49 DLL). [] until the first SkillList."""
        hdr = self._hdr
        out = []

        def copy():
            nonlocal out
            count = min(hdr.skill_count, SKILL_MAX)
            out = [{"id": hdr.skills[i].id, "level": hdr.skills[i].level,
                    "passive": bool(hdr.skills[i].passive), "disabled": bool(hdr.skills[i].disabled)}
                   for i in range(count) if hdr.skills[i].id]

        self._read_seqlocked("skills_seq", copy)
        return out

    def _locate_pet(self) -> int:
        """Find pet_obj by signature: obj>0x1000, npc 1..200000, summon-flag 0/1, level 1..90.
        Bulk-read like the buff locator. Only findable while a summon is actually out."""
        if self._pet_off:
            return self._pet_off
        import struct

        def looks_like_pet(off):
            try:
                obj, npc, summon, level, chp, mhp, cmp_, mmp = struct.unpack_from(
                    "<IIiiiiii", ctypes.string_at(self._view + off, 32))
            except Exception:
                return False
            return (obj > 0x1000 and 1 <= npc <= 200000 and summon in (0, 1) and 1 <= level <= 90
                    and 0 < mhp < 1000000 and 0 <= chp <= mhp and 0 <= mmp < 1000000 and 0 <= cmp_ <= mmp)

        # a previous run's offset: the block is at a fixed place per DLL build. It only VALIDATES
        # while a summon is out (pet_obj != 0), so with no summon we still return 0 -- but without
        # a scan, which is the whole point.
        saved = self._saved_offsets().get("pet")
        now = time.monotonic()
        if saved:
            if looks_like_pet(saved):
                self._pet_off = saved
                return saved
            # block present, no summon out: nothing to find -- but a STALE cache (a DLL build that
            # moved the block, see _locate_radar) reads 0 forever, so a slow scan still runs
            if self._read_u32(saved) == 0 and now - getattr(self, "_pet_stale_at", 0.0) < self.PET_STALE_RESCAN:
                return 0
            self._pet_stale_at = now
        if now - getattr(self, "_pet_miss_at", 0.0) < self.PET_RESCAN:
            return 0                                  # missed a moment ago: no 380 ms rescan yet
        hi = self._locate_radar() or 0x40000
        raw = ctypes.string_at(self._view + 0x400, hi - 0x400)
        n = len(raw)
        for o in range(0, n - 32, 4):
            obj, npc, summon, level, chp, mhp, cmp_, mmp = struct.unpack_from("<IIiiiiii", raw, o)
            if (obj > 0x1000 and 1 <= npc <= 200000 and summon in (0, 1) and 1 <= level <= 90
                    and 0 < mhp < 1000000 and 0 <= chp <= mhp
                    and 0 <= mmp < 1000000 and 0 <= cmp_ <= mmp):
                self._pet_off = 0x400 + o
                self._remember_offset("pet", self._pet_off)
                return self._pet_off
        self._pet_miss_at = now
        return 0

    def read_pet(self):
        """The summon's state as a dict (obj, npc_id, summon, level, hp/mp, name, effects), or None
        when nothing is out. `effects` is a list of Buff(skill_id, level, seconds) -- the summon's
        own buffs, from PartySpelled (durations already in seconds). Located only while a summon
        exists (pet_obj != 0); the offset is then cached."""
        off = self._locate_pet()
        if not off:
            return None
        seq_off = off - 8   # pet_seq, then pet_show_seq(4), then pet_obj
        blk = PetBlockC.from_address(self._view + off)   # live overlay on the located pet block
        for _ in range(8):
            s1 = self._read_u32(seq_off)
            if s1 & 1:
                continue
            obj = blk.pet_obj
            info = {
                "obj": obj, "npc_id": blk.pet_npc_id,
                "summon": blk.pet_summon, "level": blk.pet_level,
                "cur_hp": blk.pet_cur_hp, "max_hp": blk.pet_max_hp,
                "cur_mp": blk.pet_cur_mp, "max_mp": blk.pet_max_mp,
                "name": blk.pet_name.decode("latin1", "replace").split("\x00")[0],
            }
            # the summon's buffs: guard the count (a bad offset would read garbage -> bail to [])
            n = blk.pet_effect_count
            effects = []
            if 0 <= n <= L2CHILL_PET_EFFECT_MAX:
                for i in range(n):
                    e = blk.pet_effects[i]
                    effects.append(Buff(e.skill_id, e.level, e.seconds))
            info["effects"] = effects
            s2 = self._read_u32(seq_off)
            if s1 != s2:
                continue
            if not obj:
                return None
            # A summon at 0 HP is DEAD. On an older DLL that doesn't zero pet_obj on death the object
            # id lingers; treat 0 HP as gone so auto-resummon still fires. max_hp>0 guards an
            # unpopulated read (fields not filled in yet).
            if blk.pet_max_hp > 0 and blk.pet_cur_hp <= 0:
                return None
            return info
        return None

    # --- writing commands ----------------------------------------------

    _CMD_LOCK = threading.Lock()   # ONE command slot, two writers: the brain and the console's HTTP threads

    def _command(self, cmd_type: int, cmd_num: int = 0, cmd_arg: bytes = b"") -> None:
        """Publish one command: arg/num/type first, then bump cmd_seq last so the
        DLL never sees a half-written command. Under a lock: a console click (HTTP thread) and a
        brain command used to interleave -- a skill id paired with an object id, or two writers
        bumping cmd_seq to the same value so one command was never run (code review 2026-09-26)."""
        hdr = self._hdr
        arg = (cmd_arg[: CMD_ARG_MAX - 1] + b"\x00").ljust(CMD_ARG_MAX, b"\x00")
        with self._CMD_LOCK:
            # cmd_arg is a char array; write through its field offset, since reading
            # hdr.cmd_arg returns a *copy* as bytes rather than the field itself.
            ctypes.memmove(ctypes.addressof(hdr) + FrameHeader.cmd_arg.offset, arg, CMD_ARG_MAX)
            hdr.cmd_num = cmd_num
            hdr.cmd_type = cmd_type
            hdr.cmd_seq = (hdr.cmd_seq + 1) & 0xFFFFFFFF

    # convenience wrappers --------------------------------------------
    def next_target(self) -> None:
        self._command(CMD_DO_ACTION, DO_NEXT_TARGET)

    def attack(self) -> None:
        self._command(CMD_DO_ACTION, DO_ATTACK)

    def pickup(self) -> None:
        self._command(CMD_DO_ACTION, DO_PICKUP)

    def untarget(self) -> None:
        self._command(CMD_DO_ACTION, DO_UNTARGET)

    def sit(self) -> None:
        """Toggle sit/stand (0x45 action 0). The server auto-stands us on attack."""
        self._command(CMD_DO_ACTION, DO_SIT)

    def auto_shot(self, item_id: int, on: bool = True) -> None:
        """Toggle automatic use of a shot item (RequestAutoSoulShot): soulshots, spiritshots,
        FISHING shots. The server keeps the state; it is reset at relog."""
        self._command(CMD_AUTO_SHOT, int(item_id), b"1" if on else b"0")

    def logout(self) -> None:
        """Quit to the login screen (Logout 0x09). The character leaves the world at once."""
        self._command(CMD_DO_ACTION, DO_LOGOUT)

    def restart(self) -> None:
        """Back to the character-select screen (RequestRestart 0x46). The session stays logged in."""
        self._command(CMD_DO_ACTION, DO_RESTART)

    def unstuck(self) -> None:
        """The game's own /unstuck: teleport to the nearest town after the server's delay. A last
        resort for a wedged character (it leaves the farm spot); the panel exposes it as a button."""
        self._command(CMD_DO_ACTION, DO_UNSTUCK)

    def char_start(self) -> None:
        """Press Start on the character-select screen (the last-played character is preselected)."""
        self._command(CMD_CHAR_START)

    def vitals_seq(self) -> int:
        """The vitals seqlock counter: it advances on every UserInfo/StatusUpdate, so a change after a
        restart means the character is back in the world."""
        return int(self._hdr.vitals_seq)

    def request_items(self) -> None:
        """Ask the server for the whole bag again (RequestItemList) -- the console's refresh button."""
        self._command(CMD_DO_ACTION, DO_ITEM_LIST)

    def to_village(self) -> None:
        """Respawn in the nearest village (RequestRestartPoint 0). Only meaningful while dead --
        the same packet the client's own 'To Village' button sends."""
        self._command(CMD_DO_ACTION, DO_TO_VILLAGE)

    def target_self(self) -> None:
        """Select our own character (so a self-cast heal/buff lands on us, not the mob)."""
        self._command(CMD_TARGET_SELF)

    def pet_attack(self) -> None:
        """Send the summon/pet to attack our current target (RequestActionUse 0x45 action 16)."""
        self._command(CMD_DO_ACTION, DO_PET_ATTACK)

    def pet_skill(self, action_id: int) -> None:
        """Make the summon cast one of its skills, by RequestActionUse action id (server-defined)."""
        self._command(CMD_PET_SKILL, int(action_id))

    def pet_stop(self) -> None:
        """Halt the summon's current action (RequestActionUse 0x45 action 17)."""
        self._command(CMD_DO_ACTION, DO_PET_STOP)

    def pet_follow(self) -> None:
        """Toggle the summon between follow and stay (0x45 action 15). It is a TOGGLE, so we
        only send it when we actually want to flip the state, never on a timer."""
        self._command(CMD_DO_ACTION, DO_PET_FOLLOW)

    def pet_goto(self) -> None:
        """Recall the summon to the owner (0x45 action 53) -- used to pull a strayed servitor back."""
        self._command(CMD_DO_ACTION, DO_PET_GOTO)

    def pet_unsummon(self) -> None:
        """Dismiss the summon (0x45 action 19 pet / 52 servitor; the DLL picks by summon type)."""
        self._command(CMD_DO_ACTION, DO_PET_UNSUMMON)

    def send_key(self, vk: int, mods: str = "") -> None:
        """Press a hotkey the client's own UI listens for (F1-F12, A-Z, 0-9).

        This activates whatever the player put on that action-bar slot -- a skill,
        a macro, a potion -- so the bot fights with the character's own bar rather
        than needing skill ids. mods is any of 'a' (alt), 'c' (ctrl), 's' (shift).
        """
        self._command(CMD_SEND_KEY, vk, mods.encode("latin1", "replace"))

    def cast_seq(self) -> int:
        """A counter the DLL bumps every time the server CONFIRMS one of OUR casts (MagicSkillUser
        0x48, filtered to our object id). A rejected cast (no line of sight) is never confirmed, so
        this is the reliable 'am I actually landing hits' signal -- unlike the laggy target HP.
        v51: a SEQLOCK -- odd while the cast fields are being written (+2 per cast). An odd read
        returns the last stable value, so a half-written cast is never seen as a new one."""
        v = self._hdr.cast_seq
        if v & 1:
            return getattr(self, "_cast_seq_stable", 0)
        self._cast_seq_stable = v
        return v

    def cast_time_ms(self) -> int:
        """The server-stated cast time (ms) of our last CONFIRMED cast (MagicSkillUser hitTime).
        Written by the DLL just before it bumps cast_seq, so it matches the cast_seq you just saw.
        Returns 0 on an older DLL that doesn't publish it -> callers fall back to a fixed estimate."""
        return self._hdr.cast_time

    def cast_info(self) -> "tuple[int, int]":
        """(skill id, reuse ms) the server stated for our last CONFIRMED cast (MagicSkillUser),
        read under the cast seqlock (v51) so the skill and its reuse always belong together."""
        hdr = self._hdr
        for _ in range(8):
            s1 = hdr.cast_seq
            if s1 & 1:
                continue
            sid, reuse = int(hdr.cast_skill), int(hdr.cast_reuse)
            if hdr.cast_seq == s1:
                return sid, reuse
        return int(hdr.cast_skill), int(hdr.cast_reuse)

    def target_object(self, obj: int) -> None:
        """Target a specific object id from the radar -- no next-target range limit."""
        self._command(CMD_TARGET_OBJ, obj)

    def hold_cast(self, seconds: float, exact: bool = False) -> None:
        """Suppress target changes for `seconds` because a PLAYER cast is in flight. Extends the
        window if one is already running (never shortens it) -- unless `exact`: the server just
        CONFIRMED the cast and stated its real duration, which replaces the issue-time guess in
        both directions (a 0.5 s Sweeper no longer sits under a 1.4 s guess). See cast_hold_until."""
        deadline = time.monotonic() + max(0.0, seconds)
        if exact or deadline > self.cast_hold_until:
            self.cast_hold_until = deadline

    def is_casting(self, now: float | None = None) -> bool:
        """True while a player cast should still be protected from a target change."""
        return (time.monotonic() if now is None else now) < self.cast_hold_until

    def use_skill(self, skill_id: int, name: str = "", hold: float | None = None) -> None:
        # Every player cast opens a hold window so an involuntary retarget can't cancel it. `hold`
        # overrides the default for known-long casts (e.g. the summon spell passes a longer value).
        self._command(CMD_USE_SKILL, skill_id, name.encode("latin1", "replace"))
        self.hold_cast(self._cast_default_hold if hold is None else hold)

    def use_item(self, item_id: int, name: str = "") -> None:
        self._command(CMD_USE_ITEM, item_id, name.encode("latin1", "replace"))

    def move_to(self, x: int, y: int) -> None:
        """Walk to a world point via MoveBackwardToLocation. We send only the destination
        x,y; the DLL fills our current position/heading and z (it tracks them) and sets
        moveMovement=1 (mouse-style) so the server's L2Walker check doesn't kick us."""
        self._command(CMD_MOVE, 0, f"{int(x)},{int(y)}".encode("latin1", "replace"))

    def say(self, text: str) -> None:
        self._command(CMD_SAY, 0, text.encode("latin1", "replace"))

    # --- chat OUT: Say2 through the frame's say block (CMD_SAY2) ---------
    #
    # CMD_SAY types into the game's chat line and cannot express a whisper. CMD_SAY2 sends a real
    # Say2 packet from three fields that sit deep in the header (say_type / say_text / say_to). No
    # locator exists for them, but they are at a FIXED distance past sys_seq (see _SAY_FROM_SYS_SEQ),
    # which the v49 notify locator gives us. Nobody but us ever writes say_type, so before trusting
    # the derived offset we check the slot reads like an untouched (or our own last) channel number.

    def _locate_say(self) -> int:
        c = self._cached_off("_say_off")
        if c is None or c:
            return c or 0
        _, sys_off = self._locate_notify()
        if not sys_off:
            return 0                                   # older DLL: no notify locator, no chat out
        off = sys_off + _SAY_FROM_SYS_SEQ
        if off + 4 + _SAY_TEXT_MAX + _SAY_NAME_MAX > SECTION_BYTES or self._read_u32(off) > 32:
            self._mark_miss("_say_off")
            return 0
        self._say_off = off
        return off

    def say2(self, chat_type: int, text: str, to: str = "") -> None:
        """Send one chat line as a Say2 packet on `chat_type` (CHAT_ALL / CHAT_TELL / ...). The
        DLL refuses a line over 100 characters or a whisper name over 16, so both are cut here.
        Raises FrameError when the frame has no chat block (a pre-v49 DLL)."""
        off = self._locate_say()
        if not off:
            raise FrameError("this frame has no chat-out block (install the v49+ ddraw.dll)")
        text = " ".join((text or "").split())[:_SAY_LINE_CHARS]    # one line, no control chars
        if not text:
            return
        if chat_type == CHAT_TELL and not to:
            raise FrameError("a whisper needs a recipient")
        tb = text.encode("utf-8")[:_SAY_TEXT_MAX - 1]
        nb = (to or "")[:_SAY_TO_CHARS].encode("utf-8")[:_SAY_NAME_MAX - 1]
        # text + recipient first, the channel last: the DLL copies all three when the command lands
        ctypes.memmove(self._view + off + 4, tb.ljust(_SAY_TEXT_MAX, b"\x00"), _SAY_TEXT_MAX)
        ctypes.memmove(self._view + off + 4 + _SAY_TEXT_MAX, nb.ljust(_SAY_NAME_MAX, b"\x00"), _SAY_NAME_MAX)
        ctypes.memmove(self._view + off, int(chat_type).to_bytes(4, "little"), 4)
        self._command(CMD_SAY2)

    def whisper(self, to: str, text: str) -> None:
        """Whisper `text` to player `to` (Say2 channel TELL)."""
        self.say2(CHAT_TELL, text, to)

    def close(self) -> None:
        if self._view:
            k32.UnmapViewOfFile(self._view)
            self._view = None
        if self._h:
            k32.CloseHandle(self._h)
            self._h = None


_LOCK_DIR = Path(__file__).resolve().parent.parent / "logs"


def _lock_path(pid: int) -> Path:
    return _LOCK_DIR / f".attached-{pid}"


def _held_by_other(pid: int) -> bool:
    """Is another RUNNING bot attached to this client? (its lock names its python pid)"""
    import os
    try:
        holder = int(_lock_path(pid).read_text().strip() or 0)
    except (OSError, ValueError):
        return False
    if not holder or holder == os.getpid():
        return False
    from .procutil import find_pids
    return holder in find_pids("python.exe") or holder in find_pids("pythonw.exe")


def _write_lock(pid: int) -> None:
    import os
    try:
        _LOCK_DIR.mkdir(parents=True, exist_ok=True)
        _lock_path(pid).write_text(str(os.getpid()))
    except OSError:
        pass


def _name_of(fr: "SharedFrame") -> str:
    try:
        s = fr.read()
        return (s.char_name or "").strip(chr(0) + " ") if s.max_hp else ""
    except Exception:
        return ""


def open_frame(create: bool = False, pid: int = 0, client: int = 0, char: str = "") -> SharedFrame:
    """Find the running L2 client and open (or, on MythicLand, create) its frame.

    create=True is the MythicLand path: no CEF host runs, so we make the shared
    section ourselves and hold it for the proxy to publish into.

    TWO CLIENTS: `pid` picks one L2.exe outright; `client` = 1 / 2 / ... picks the Nth running
    L2.exe in process-id order; `char` picks the client whose character has that name. With
    none of them: a client with a character in the world that NO OTHER RUNNING BOT holds (each
    bot leaves logs/.attached-<pid> naming its own process). Each client has its own section
    (named by pid) and its own copy of the proxy.
    """
    from .procutil import find_pids      # was tools.memkey, which drags in pycryptodome + l2bot.crypt

    pids = sorted(find_pids("L2.exe"))
    if not pids:
        raise FrameError("L2.exe is not running")
    if pid:
        if pid not in pids:
            raise FrameError(f"no L2.exe with pid {pid} (running: {pids})")
        pids = [pid]
    elif client:
        if client > len(pids):
            raise FrameError(f"client #{client} asked for, but only {len(pids)} L2.exe running ({pids})")
        pids = [pids[client - 1]]
    last = None
    if char or (len(pids) > 1 and not pid and not client):
        # A NAME asked for, or nothing at all with several clients: open every client's section
        # (creating the missing ones) and give the DLL a moment to map and publish into a NEW
        # one -- judged at once, a fresh section reads empty, and closing it destroys it (that is
        # how both bots ended on the nuker's client, 2026-09-20). Then: the named character, or an
        # in-world client no other running bot holds. The pid order means nothing.
        opened = []
        for p_ in pids:
            try:
                opened.append((SharedFrame(p_, create=create), p_))
            except FrameError as exc:
                last = exc
        if not opened:
            raise last or FrameError("no client could be opened")
        names = {}
        deadline = time.monotonic() + 3.0
        while True:
            names = {p_: _name_of(fr) for fr, p_ in opened}
            want = (char and any(n.lower() == char.lower() for n in names.values())) or \
                   (not char and all(names.values()))
            if want or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        pick = None
        if char:
            pick = next((p_ for p_, n in names.items() if n.lower() == char.lower()), None)
            if pick is None:
                for fr, _ in opened:
                    fr.close()
                raise FrameError(f"no running client has the character {char!r} in the world (seen: {names})")
        else:
            free = [p_ for p_, n in names.items() if n and not _held_by_other(p_)]
            held = [p_ for p_, n in names.items() if n and _held_by_other(p_)]
            if free:
                pick = free[0]
            elif held:
                pick = held[0]
                log.warning("every in-world client (%s) is held by another bot -- sharing pid %d", names, pick)
            else:
                pick = opened[0][1]
                log.warning("several L2.exe running (%s), none with a character in the world yet: using pid %d", pids, pick)
        fr = next(fr for fr, p_ in opened if p_ == pick)
        for other, p_ in opened:
            if p_ != pick:
                other.close()              # the DLL keeps a mapped section alive for the next bot
        _write_lock(pick)
        log.info("clients %s: attached to pid %d (%s)", names, pick, names.get(pick) or "no character yet")
        return fr
    for pid in pids:
        try:
            fr = SharedFrame(pid, create=create)
            _write_lock(pid)
            return fr
        except FrameError as exc:
            last = exc
    raise last
