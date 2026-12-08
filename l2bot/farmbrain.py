"""The farm loop, driven entirely through the L2jChill shared frame.

Much simpler than the packet-proxy brain, because the proxy's DLL already does
the hard parts: NEXT_TARGET picks the nearest live hostile, PICKUP grabs the
nearest ground item, and it acts by synthesising input so nothing desyncs the
crypt. The brain just decides, once per tick, which single command to issue.

One command per tick on purpose: the frame's command channel is a single slot
the DLL consumes, and one deliberate action every ~400 ms both stays within
that and looks like a person playing.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field

from .shareframe import BLIP_PLAYER, SharedFrame, Snapshot, VK_F1
from . import beastfarm
from . import debuffs
from . import names
from . import skillinfo
from . import spotsuggest
from . import zonepath
import collections
from .copilot.humanize import human_delay, offset_point, pick_target

log = logging.getLogger("l2bot.farm")

# Absolute floor between skill presses. This client GP-faults if driven faster than a skill's
# CAST can finish -- pressing again mid-cast re-enters its hotkey handler (NConsoleWnd::UseShortcut
# <- UseShortcut) or floods MagicSkillUse. A skill's "reuse" is only the timer AFTER the cast, so
# the real safe interval is cast_time + reuse. 1.0s covers typical low-level casts; set a longer
# per-skill `cooldown` for anything with a slow cast.
MIN_SKILL_PERIOD = 1.0

# Loot issues the PICKUP action and lets the game path to the drop (like a manual click); success
# is the item vanishing from the radar, so it's position-independent. Per-drop patience is a TRY
# COUNT, not a distance, because our own tracked position can lag the character as it walks.
LOOT_ITEM_TRIES = 12      # pickup attempts on one drop before giving up on it


def _load_id_file(filename: str) -> set:
    """Read a file of npc ids (one per line, '#' comments) from the project root."""
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), filename)
    ids = set()
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    try:
                        ids.add(int(line.split()[0]))
                    except ValueError:
                        pass
    except OSError:
        pass
    return ids


def load_raidbosses() -> set:
    return _load_id_file("raidbosses.txt")


def load_chests() -> set:
    return _load_id_file("chests.txt")


@dataclass
class Skill:
    id: int
    name: str = ""
    cooldown: float = 5.0
    min_target_hp: float = 0.0   # only cast while target HP is ABOVE this (don't waste on low mobs)
    finish_below: float = 0.0    # FINISHER: only cast while target HP is AT/BELOW this fraction
    _last: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)


@dataclass
class Cast:
    """One castable action in a role list. Two flavours:

      * id  > 0  -> injected as a RequestMagicSkillUse PACKET (no hotkey, no client
                    shortcut-handler crash, and no game focus needed). PREFERRED.
      * vk  > 0  -> pressed as an F-key hotkey (legacy; can hit the UseShortcut crash).

    Cooldown is tracked HERE, client-side (MythicLand doesn't publish it): we know when
    we cast, so we won't fire the same skill again until its cooldown elapses -- the bot
    moves on to the next ready skill instead of hammering one that is still cooling.
    """
    id: int = 0
    vk: int = 0
    name: str = ""
    cooldown: float = 0.0
    min_target_hp: float = 0.0   # only cast while target HP is ABOVE this (don't waste a nuke on
                                 # an almost-dead mob)
    finish_below: float = 0.0    # FINISHER: only cast while target HP is AT/BELOW this fraction
                                 # (0 = no restriction). Held back until the mob is low, then fired.
    target: int = 0              # BUFFS only: 0 = self (target self before casting), 1 = summon
                                 # (target the summon before casting). Ignored for attack/debuff.
    enabled: bool = True         # a DISABLED skill is never used -- lets you add a skill and turn it on
                                 # when ready. New skills added in the UI default to OFF on purpose.
    conditions: list = field(default_factory=list)   # extra AND-conditions (see FarmBrain._cond_ok);
                                                     # empty = fire on the role's normal trigger only.
    _last: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)

    def fire(self, frame) -> None:
        if self.id:
            frame.use_skill(self.id, self.name)     # packet -> RequestMagicSkillUse
        else:
            frame.send_key(self.vk)                 # hotkey press

    def label(self) -> str:
        return self.name or (f"#{self.id}" if self.id else f"F{self.vk - VK_F1 + 1}")


@dataclass
class SummonSkill:
    """One summon/servitor skill, cast by RequestActionUse action id (0x45). MythicLand's action
    ids are server-defined -- you know them from your L2J side. Cooldown tracked client-side."""
    action: int
    name: str = ""
    cooldown: float = 5.0
    _last: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)


@dataclass
class BuffItem:
    """A consumable used on a fixed timer -- e.g. a 60-minute buff item that applies to BOTH the
    player and the summon. Re-used every `interval` seconds (set it a little UNDER the buff's real
    duration so it never lapses). Uses the item by id via RequestUseItem; no targeting."""
    id: int
    interval: float = 3300.0        # seconds between uses (default ~55 min for a 60-min buff)
    name: str = ""
    enabled: bool = True            # panel On/Off toggle; a disabled item is never used
    _next: float = field(default=0.0, repr=False)


def waypoint_xy(p) -> list:
    """Normalise one patrol point to [x, y]. Accepts the list form the console writes AND the
    {x, y} mapping a hand-edited farm.yaml might use -- every consumer (brain, save, design) used
    to handle only one of the two, so a dict point 500'd the config page with KeyError: 0."""
    if isinstance(p, dict):
        return [int(p["x"]), int(p["y"])]
    return [int(p[0]), int(p[1])]


@dataclass
class Rule:
    """A free-form behavior rule (Option B): WHEN <conditions> DO <action>. Evaluated in list order;
    the first eligible one fires (one per tick). Conditions use the same engine as per-skill
    conditions. Kinds split by WHEN they can run (see FarmBrain._RULE_UPKEEP / _RULE_COMBAT):
      * "skill"    -- I cast a skill on the engaged mob; fight loop only (needs a target).
      * "petskill" -- the SERVITOR casts one of its own skills, by RequestActionUse ACTION id
                      (NOT the skill id -- capture it from the client's packet log); any time.
      * "item"     -- use an inventory item by id; any time.
      * "pet"      -- a pet command (attack/stop/come/resummon/dismiss); any time.

    NOTE `_last` starts at 0 while `now` is time.monotonic() (a large number), so every rule is
    "ready" on its first evaluation and fires once shortly after start regardless of cooldown --
    which is what you want for a start-of-session buff."""
    enabled: bool = True
    when: list = field(default_factory=list)   # conditions (FarmBrain._cond_ok)
    kind: str = "skill"                        # "skill" | "petskill" | "item" | "pet"
    id: int = 0                                # skill id / servitor ACTION id / item id
    cmd: str = ""                              # pet command: attack/stop/come/resummon/dismiss
    cooldown: float = 2.0                      # min seconds between firings of THIS rule
    _last: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)


@dataclass
class Cure:
    """A debuff cure. WHEN `who` ("me" / "summon") has effect `effect_id` -- the skill id the buff chip
    shows for poison, bleed, wind shackle, ... -- DO `kind`: "self" = I cast skill `id` on myself,
    "summon" = I cast skill `id` on the summon, "petskill" = the servitor casts action `id`
    (RequestActionUse id), "item" = use item `id`. Own cooldown so a resisted cure can't spam."""
    effect_id: int
    kind: str = "self"
    id: int = 0
    who: str = "me"
    cooldown: float = 5.0
    name: str = ""
    enabled: bool = True
    category: str = ""            # a debuff CATEGORY from l2bot/data/debuffs.json ("poison", ...):
                                  # matches every skill id in it; "" = the single effect_id
    _last: float = 0.0

    def effect_ids(self) -> frozenset:
        return debuffs.ids_for(self.category) if self.category else frozenset({self.effect_id} if self.effect_id else ())

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)


@dataclass
class EmergencyItem:
    """An inventory item used when OUR HP drops to/below `at` (e.g. a Blessed Scroll of Escape or a
    special heal item) -- beyond the single HP potion. Its own client-side cooldown stops spam; the
    most urgent eligible one (lowest `at`) fires first. Uses the item by id via RequestUseItem."""
    id: int
    at: float = 0.3               # fire when HP fraction is at/below this
    cooldown: float = 10.0
    name: str = ""
    stop: bool = False            # an ESCAPE item: after using it, STOP the farm (then after_stop
                                  # says whether to log off) -- a farm left running in town after a
                                  # scroll of escape resummoned every 8 s for six hours (2026-09-13)
    _last: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)


@dataclass
class Heal:
    """One HP-tiered heal (#16). Config format:  #id:cooldown:target:hp%   (or an F-key token)

        target: 0 = self   -> select ourselves first, then cast, so it lands on us
                1 = enemy  -> cast with the mob still selected (a beneficial skill auto-applies to
                              us, and we never touch the target -> no 'random target after heal')
                2 = none   -> cast directly (for a heal that takes no target)
        hp%   : cast when OUR HP is at/below this fraction.

    Tiers coexist: give a 50% heal and a 10% emergency heal and the most urgent eligible one
    (lowest `at`) fires. "Stop healing at 90%" is just a tier with at=90.
    """
    id: int = 0
    vk: int = 0
    name: str = ""
    cooldown: float = 3.0
    target: int = 0
    at: float = 0.5
    enabled: bool = True         # a disabled heal/emergency cast is never used
    conditions: list = field(default_factory=list)   # extra AND-conditions (FarmBrain._cond_ok)
    _last: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last >= self.cooldown and now >= getattr(self, "_ready_at", 0.0)

    def fire(self, frame) -> None:
        if self.id:
            frame.use_skill(self.id, self.name)
        else:
            frame.send_key(self.vk)

    def label(self) -> str:
        return self.name or (f"#{self.id}" if self.id else f"F{self.vk - VK_F1 + 1}")


@dataclass
class FarmConfig:
    enabled: bool = False
    # consumables, by item id (the DLL resolves the object id itself)
    hp_potion_id: int = 0
    rest_mp_at: float = 0.0          # SIT and regenerate when MP is below this fraction between fights (0 = off)
    rest_mp_to: float = 0.8          # ... stand up again at this fraction (or the moment something comes at us)
    rest_mp_party: bool = True       # with a PARTY MEMBER in reach (the recharger): wait STANDING for the
                                     # recharge instead of sitting -- no new targets, no looting, only
                                     # defence, until rest_mp_to. Two players doing exactly that.
    hunt_zones: list = field(default_factory=list)  # FARM AREAS drawn on the Map tab: polygons of world
                                     # [x, y]; when any is set, only mobs inside one are pulled (replaces
                                     # the farm circle) and an idle bot walks back into it
    avoid_zones: list = field(default_factory=list) # AVOID AREAS: no mob inside is pulled, no drop
                                     # inside is walked to (pits, tree clusters -- swamp, 2026-10-27)
    rest_spot: list = field(default_factory=list)   # [x, y] = a SAFE place to rest at: when our MP (with
                                     # no recharger who has MP to give) or a party member's MP is under
                                     # rest_mp_at, walk there, sit until everyone is at rest_mp_to, walk
                                     # back. Empty = sit where we are (spellsinger + elder, 2026-10-27)
    rest_pool_to: float = 0.0        # PARTY MP POOL plan (0 = off): fight on while OUR MP is above
                                     # rest_mp_at, then finish the fight -- the rest of our MP is the
                                     # defence reserve -- and wait STANDING for recharges while the
                                     # recharger has MP to give (rest_mp_party); with it dry too, sit
                                     # until the MP of us + the members near together is at this
                                     # fraction. The support's own line is party.recharge_keep (2026-10-28)
    herbs: bool = True               # a Herb of Life on the ground near us is picked up when HP is low
    herb_range: int = 200            # ... within this many units (walking to it)
    invocation_id: int = 0           # an MP CHANNEL skill (Invocation 1430): cast when MP is under
    invocation_at: float = 0.3       # ... this, only when nothing needs us; then we stand STILL for
    invocation_time: float = 30.0    # ... its channel (any move or action cancels it) unless needed
    herb_mp_at: float = 0.5          # a Herb of Mana is picked up when MP is under this (0 = never)
    herb_support_first: bool = True  # a FARMER leaves the mana herbs to a support (elder / recharger)
                                     # nearby that needs MP more -- also in its normal loot
    hp_potion_at: float = 0.60
    mp_potion_id: int = 0
    mp_potion_at: float = 0.30
    cp_potion_id: int = 0
    cp_potion_at: float = 0.50
    # alerts: which inventory item ids are your soulshots/spiritshots (for the "out of shots" alert)
    soulshot_ids: list[int] = field(default_factory=list)
    # System-message ids that mean "you picked something up", used by the console's drop tally.
    # Empty = count any message that names an item (how drops first worked); pin the real ids here
    # once they're known so a non-pickup that names an item can't inflate the list.
    # Captured live on MythicLand (2026-09-10) and confirmed against the chat text: 29 and 30 are the
    # two "You have obtained ..." forms and 53 is the obtain from a SPOIL sweep. Pinning them stops
    # consumption messages that also name an item from counting as loot -- 1148 "automatic use of
    # Soulshot activated", 301/302 "<scroll> has disappeared" were all being tallied as drops.
    # Unlisted item-naming messages are still logged once, so a form we have not met yet surfaces.
    pickup_msg_ids: list[int] = field(default_factory=lambda: [29, 30, 53])
    # Seconds between uses of the SAME potion type. L2 healing potions heal over time (~15 s); the
    # old 2.5 s throttle re-drank while one was still active -- 8 Healing Potions in 24 s, all but
    # the first wasted. The 2.5 s spacing between DIFFERENT types is kept.
    potion_cooldown: float = 12.0
    # live on/off per potion (the dashboard's Consumables switches): off = configured but never drunk
    hp_potion_on: bool = True
    mp_potion_on: bool = True
    cp_potion_on: bool = True
    # "You have EARNED <item>" = a quest item, as opposed to "You have OBTAINED <item>" = a real
    # drop. Both name an item, so without this the quest pickups pollute the drop list. Captured
    # live on MythicLand: 30 = obtained, 54 = earned. Counted separately rather than discarded.
    quest_msg_ids: list[int] = field(default_factory=lambda: [54])
    # System-message ids that mean "you do not have enough <item>". THE only reliable way to notice
    # you ran out mid-session: MythicLand sends the bag (ItemList) at login only, so the inventory
    # never shrinks as you drink and an inventory-based check can never fire. Empty until captured --
    # the console logs any message that names one of your potions/shots so the id can be read off.
    out_of_item_msg_ids: list[int] = field(default_factory=list)
    # Conditions that STOP the farm instead of only showing a banner, so an unattended character
    # doesn't keep fighting with no heals. Values: "dead", "no_potion", "no_shots", "overweight".
    stop_on: list[str] = field(default_factory=lambda: ["dead"])
    # DEATH HANDLER. "hold" = stay a corpse and resume if resurrected (the farm keeps running);
    # "stop" = stop the farm the moment we die; "village" = wait `death_wait` seconds for a party
    # resurrect, then press To Village and stop (needs the v50 DLL for the packet).
    on_death: str = "stop"
    death_wait: float = 30.0
    # SESSION LIMITS: stop after this many minutes since START (0 = never) / on reaching a level.
    session_minutes: float = 0.0
    stop_at_level: int = 0
    # AFTER AN AUTOMATIC STOP (limit / death handler / player watch / out of items): leave the game
    # so the character isn't left standing. "none" = stay; "restart" = character-select screen;
    # "logout" = quit to the login screen. A manual STOP never triggers it (you are there).
    after_stop: str = "logout"         # default: an automatic stop has no reason to stay online
    after_stop_delay: float = 5.0      # seconds to wait first (lets To Village / an escape land)
    # SCHEDULED BREAK: every break_every_min minutes of farming leave to the character-select
    # screen for break_minutes, then press Start and carry on (re-anchor, resummon, recast). The
    # login session stays alive at character select, so no password is needed. 0 = no breaks.
    break_every_min: float = 0.0
    break_minutes: float = 5.0
    # PLAYER WATCH (anti-PK / GM). When a PLAYER blip matches -- any player, or one whose name
    # contains one of `player_names` (case-insensitive, e.g. "Admin", "GM") -- within
    # `player_range` (0 = anywhere on the radar): "alert" just raises the console alert, "stop"
    # stops the farm, "escape" uses `escape_item_id` (a Scroll of Escape) and then stops.
    player_watch: bool = False
    player_names: list[str] = field(default_factory=list)
    player_range: int = 0
    player_action: str = "alert"
    escape_item_id: int = 0
    # FISHING MODE. mode "fish": stand at the water with a rod + bait EQUIPPED (by hand), cast
    # Fishing and play the reel/pump minigame from the ExFishing* packets the DLL publishes. Nothing
    # is sought; a monster that comes within fish_engage_range (fishing monsters spawn right on you)
    # or that hits us is fought by the normal defend logic -- the summon first -- then fishing
    # resumes. Skill ids are the Interlude defaults; the skills exist on every character.
    mode: str = "farm"                 # "farm" | "fish"
    fish_skill_id: int = 1312          # Fishing (cast the rod; cast again to stop)
    pump_skill_id: int = 1313          # Pumping -- when the fish is RESTING (hpMode 0)
    reel_skill_id: int = 1314          # Reeling -- when the fish is PULLING (hpMode 1)
    fish_engage_range: int = 400       # attack any hostile this close even before it hits us
    fish_recast_delay: float = 2.0     # seconds after a catch/escape before the next cast (varied +-)
    fish_react_ms: int = 350           # median reaction to a new minigame round (log-normal, capped 0.75 s)
    fish_mistake_pct: float = 6.0      # % of rounds played wrong or missed on purpose (0 = perfect = bot-like)
    fish_shot_id: int = 0              # Fishing Shot item id -> auto-use switched on when the rod goes out
    # STRICTLY NEAREST: ignore the co-pilot's weighted 'not always the closest' pick and always take
    # the nearest reachable mob (a summoner in a dense spot: no walks to a mob 1000 units away).
    strict_nearest: bool = False
    # TARGET PRIORITY: npc ids to engage first, in list order (nearest within the same rank);
    # anything not listed comes after. Empty = plain nearest-first.
    priority_npc_ids: list[int] = field(default_factory=list)
    # consumable buff items used on a timer (e.g. a 60-min buff that hits player AND summon)
    buff_items: list = field(default_factory=list)   # list[BuffItem]
    # emergency items fired when OUR HP is low (escape/res scroll, special heal item) -- by HP tier
    emergency_items: list = field(default_factory=list)   # list[EmergencyItem]
    # debuff cures (poison / bleed / wind shackle ... on me or on the summon), see Cure
    cures: list = field(default_factory=list)             # list[Cure]
    # CAST INTERRUPT: a mob casting one of these debuff categories at me / the summon (the aggro
    # ring carries the skill id) is engaged at once -- damage breaks a monster's cast -- so the
    # Cancel that strips every buff in the catacombs never lands.
    interrupt_on: dict = field(default_factory=lambda: {"cancel": True, "paralysis": True})
    # free-form behavior rules (Option B): WHEN conditions DO action, evaluated in order during a fight
    rules: list = field(default_factory=list)             # list[Rule]
    # combat
    attack_only_hostile: bool = True
    avoid_raidbosses: bool = True  # never attack ids listed in raidbosses.txt (raid + grand bosses)
    avoid_chests: bool = True      # never attack ids listed in chests.txt (treasure chests)
    exclude_npc_ids: list[int] = field(default_factory=list)   # extra npc ids to never attack
    defend_excluded: bool = True   # if an EXCLUDED mob attacks us anyway, fight back (True) instead of
                                   # standing there ignoring it (False). Never affects ACQUISITION --
                                   # we still never SEEK excluded mobs, only whether DEFEND may hit one.
    # BEAST FARM: the feedable beasts (Alpen Kookaburra / Buffalo / Cougar) are not attacked young --
    # a young one is fed spice (Golden / Crystal, from the bag) until it has grown to beast_kill_stage,
    # following it through every growth (each one is a new monster that attacks its feeder), then
    # killed like any mob. Other people's beasts are never touched. See beastfarm.py.
    beast_farm: bool = False
    beast_spice: str = "auto"      # golden | crystal | auto (whichever the bag holds more of)
    beast_kill_stage: int = 3      # 1..3: feed until this growth stage, then kill it (3 = the final form)
    beast_feed_every: float = 2.5  # seconds between two spices on the same beast
    skip_champions: bool = False   # never PICK a champion (the server titles them "Champion"); one
                                   # that attacks us or runs at us is still fought -- defend, protect
                                   # and the chaser check do not go through the acquisition filter
    # spoiler / corpse skills. `spoil_id` (if set) is cast ONCE on the live mob at the start of a
    # fight (Spoil), so the corpse can be swept. `corpse_skills` are skill ids cast IN ORDER on the
    # CORPSE right after the kill (before looting): e.g. Sweeper (items straight to bag) then Corpse
    # Life Drain (heals us). Independent of spoil -- a non-spoiler can still corpse-drain every kill.
    spoil_id: int = 0
    spoil_npc_ids: list[int] = field(default_factory=list)   # ONLY spoil these npc ids; empty = all mobs
    spoil_skip_npc_ids: list[int] = field(default_factory=list)   # NEVER spoil these (they are still fought)
    spoil_range: int = 60          # Spoil is a short-range skill: only cast it once we're this close
                                   # (or the mob has started taking damage = we're in melee). Stops a
                                   # melee spoiler wasting Spoil from across the room on engage.
    spoil_festival_id: int = 0     # Spoil Festival (302): cast INSTEAD of Spoil when >= spoil_festival_min
    spoil_festival_min: int = 3    # live hostiles sit within its 200-unit radius round the target
    spoil_mode: str = "auto"       # "auto": festival for a group, Spoil for a single; "festival": the festival
                                   # ONLY -- no MP means no spoil at all, never a plain Spoil; "spoil": plain only
    sweep_each: bool = False       # SOLO spoiling: sweep our kill at once, even with adds on us (HP > 40%);
                                   # off = GROUP spoiling: every sweep waits until nothing is hitting us
    sweep_all: bool = True         # after our kill: sweep every other spoiled corpse within sweep_all_range
    sweep_all_range: int = 300     # ... walking to each (Sweeper reaches 40; an AoE spoil leaves corpses spread)
    auto_sweep: bool = True        # when spoiler is on, auto-cast Sweeper on a mob WE spoiled after the
    sweep_id: int = 42             # kill (no need to add it to corpse skills). Sweeper skill id = 42.
    corpse_skills: list[int] = field(default_factory=list)
    # per corpse skill: an AND-list of conditions (same engine as everywhere else) evaluated when
    # its turn comes -- "Corpse Life Drain only if my HP < 80%". Keyed by skill id; empty = always.
    corpse_conditions: dict = field(default_factory=dict)
    corpse_timeout: float = 4.0    # stop casting on a corpse after this long (it decays / despawns)
    pole_mode: bool = False        # POLEARM: the weapon hits several mobs at once -- face the best
                                   # target, step back when surrounded, swing when they have closed
    pole_radius: int = 80          # the weapon's reach: mobs this close to US are caught by a swing
    pole_angle: int = 120          # the server's cone (POWER_ATTACK_ANGLE), centred on our facing
    pole_min_targets: int = 2      # fewer mobs than this: play it straight, no repositioning
    pole_backstep: int = 180       # how far back to step so they re-form in front (0 = never step)
    pole_gather_s: float = 1.3     # let them close after the step before swinging
    pole_step_every: float = 6.0   # at most one repositioning step this often
    use_melee: bool = False        # False = caster: never walk in to auto-attack with the weapon;
                                   #         only cast the attack keys, wait when they are cooling
    player_attack: bool = True     # SUMMONER "summon only": when False the PLAYER casts no attack
                                   # skills / never weapon-attacks -- the summon does all the damage
                                   # while the player just debuffs/heals/buffs. Debuffs + spoil still run.
    loot: bool = True
    loot_range: int = 1000         # pick up items within this distance. MUST be >= your kill
                                   # distance: a caster's drop lands a full cast-range away
    loot_item_tries: int = LOOT_ITEM_TRIES       # pickup attempts on one drop before giving up
    loot_skip_ids: list = field(default_factory=list)   # item ids never picked up (a nuker's drops lie a
                                                        # cast-range away: skip the herbs you don't want)
    loot_grace: float = 1.2        # after a kill, keep waiting to loot for this long even if no
                                   # drop is on the radar yet -- the drop packet lags the death. Kept
                                   # short: a longer wait stalls targeting the next mob on no-drop kills
    npc_ids: list[int] = field(default_factory=list)   # whitelist; empty = any hostile
    max_range: int = 3000                              # ignore radar blips past this (with farm areas
                                                       # drawn, the areas are the limit instead)
    max_z_diff: int = 0                                # 0 = off; >0 = only target mobs within this
                                                       # many units of our height (rejects other
                                                       # floors in catacombs; ~150 separates floors)
    use_geodata: bool = False                          # opt-in: use L2J geodata to reject targets we
                                                       # can't walk to (through a wall / another floor)
                                                       # -- fixes catacombs "target through wall, stuck".
                                                       # OFF until validated that the server's map matches
    geodata_source: str = ""                           # path to Geodata.zip or a dir of .l2j files;
                                                       # "" = default (<repo>/game files/Geodata.zip)
    farm_range: int = 0                                # 0 = anywhere; >0 = only mobs within this
                                                       # distance of the anchor (set where START is pressed)
    recenter_seconds: float = 5.0                      # radius mode: if nothing is targetable for this
                                                       # long (area cleared, after looting), walk back
                                                       # to the anchor to wait for respawns. 0 = off
    # PATROL. A loop of world points to farm around, instead of holding one spot. When the area
    # around the current point has been clear for `recenter_seconds`, the anchor ADVANCES to the
    # next point and the bot walks there -- so it clears a route rather than waiting on respawns.
    # Points are [x, y] world coordinates, captured from the console's "Add my position".
    waypoints: list = field(default_factory=list)
    patrol: bool = False                               # walk the loop; off = classic single anchor
    patrol_mode: str = "pingpong"                      # pingpong = 1-2-3-2-1-2..., loop = 1-2-3-1-2-3...
    PATROL_DEFAULT_RADIUS = 900                        # used when patrolling with no farm_range set
    stuck_seconds: float = 10.0    # give up on a target we can't damage AND can't get closer to for
                                   # this long WHILE STANDING STILL (covers 'cannot see'/'can't reach')
    summon_stuck_seconds: float = 8.0   # SUMMONER give-up: abandon a mob when the summon is neither
                                   # MOVING (chasing/repositioning) nor damaging it (target HP dropping)
                                   # for this long -- i.e. it's frozen and can't reach/hurt it. Can be
                                   # short because a real, working summon keeps resetting it by moving
                                   # or landing hits; only a genuinely stuck summon trips it.
    cast_hold: float = 1.4         # how long a PLAYER cast is protected from a target change / move
                                   # (they cancel the cast on this server). Set near your typical spell
                                   # cast time: too low retargets before a cast finishes and cancels it;
                                   # too high paces your own casts slower. The summon spell uses its own
                                   # (longer) resummon_cast_hold. See tick()'s cast guard.
    combat_hold: float = 3.0       # count as "in combat" for this long after the last hit taken
    add_range: int = 400           # a live hostile within this counts as "on me": fight before looting,
                                   # and never sit while one is this close
    approach: int = 0              # caster: if the target is farther than this, WALK toward it before
                                   # casting (0 = auto: CAST_REACH_AUTO, shrunk live when the server
                                   # says 'too far'). Walking counts as progress, so it never abandons
                                   # a mob it's closing on
    follow_summon: bool = False    # SUMMONER: trail the SUMMON instead of walking onto the mob.
                                   # Approaching the mob is what pulls aggro onto the player; following
                                   # the summon keeps it between you and what it tanks. Needs a summon.
    follow_distance: int = 600     # stay within this many units of the summon. Bigger = you hang back
                                   # further (safer from aggro, but must stay in heal/recharge range)
    follow_engage_range: int = 1200  # SUMMONER: don't let the summon run off to mobs farther than this
                                   # from YOU -- otherwise it kills a distant mob before your (slower)
                                   # body can walk over, and you perpetually chase. 0 = no cap. When
                                   # nothing is in range the player walks toward the nearest mob to
                                   # bring the fight (and the summon) back to it.
    # hotkey-bar skills by ROLE (F1..F12). Set the bar up in-game; the bot presses
    # keys, tracking each skill's cooldown itself so it never spams a cooling one.
    attack_keys: list[Cast] = field(default_factory=list)   # cycled while fighting
    debuff_keys: list[Cast] = field(default_factory=list)   # cast once per new target
    buff_keys: list[Cast] = field(default_factory=list)     # self-buffs, per-skill cooldown
    toggle_keys: list[Cast] = field(default_factory=list)   # on until pressed again: _keep_toggles
    heal_keys: list = field(default_factory=list)           # list[Heal]: LOW-HP casts fired DURING a
                                                            # fight (heal/drain/panic-nuke), by HP tier
    rest_heals: list = field(default_factory=list)          # list[Heal]: top-up heals fired only when
                                                            # IDLE (between fights) -- 'heal after fight'
    attack_key_period: float = 1.0   # min seconds between attack-skill casts (your skills' reuse)
    debug_map: bool = False          # record the movement trail + show the geodata Map tab (debugging)
    # ASSIST mode (mode == "assist"): the player plays, the bot helps in the pauses (potions, cures, sweep, loot, buffs; never picks a fight).
    assist_sweep: bool = True        # sweep spoiled corpses (nearest first) when idle
    assist_sweep_walk: bool = True   # ... walking to each one within assist_sweep_range
    assist_sweep_range: int = 300    # how far a corpse may be to walk to it (units)
    assist_loot: bool = True         # pick up drops in loot range when idle
    assist_buffs: bool = True        # self-buffs on their timers + rest heals when idle
    assist_summon: bool = True       # the summon attacks my target at once; its heals / buffs when idle
    assist_cures: bool = True        # cures: items and target-less casts any time, the rest when idle
    assist_idle_after: float = 1.5   # seconds after the player's last own action before the bot acts
    assist_key_toggle: str = "F9"    # in-game key: assist on / off
    assist_key_sweep: str = "F10"    # in-game key: sweep now (ignores the idle rule for one sequence)
    assist_key_rebuff: str = "F11"   # in-game key: a full round of the Party buffs list, now (any mode)
    hand_delay: tuple = (0.4, 0.7)   # seconds between selecting a mob and the first key on it (a hand
                                     # moves from the mouse to the bar; 0.2 s reads as a macro)
    min_skill_period: float = 1.0    # HARD floor between skill casts. 1.0 is the safe value for
                                     # this client; lowering it casts faster but too low can crash
                                     # L2.exe (cast_time re-entrancy) -- tune down cautiously
    heal_at: float = 0.5             # DEFAULT HP trigger for a heal entry that omits its own
    heal_self: bool = True           # DEFAULT target mode when a heal omits `target`
                                     # (True -> self-target; a per-heal target overrides it)
    # id-based skills/buffs (L2jChill fallback; ignored when the *_keys above are set)
    skills: list[Skill] = field(default_factory=list)
    buffs: list[Skill] = field(default_factory=list)
    buff_interval: float = 180.0   # re-cast the whole id-buff set every N seconds (F-key fallback)
    combat_buffs: bool = True      # SELF buffs that need no selection (Rage...) are also kept up
                                   # mid-fight; off = self buffs only between fights (the old rule)
    dance_rounds: bool = True      # DANCES / SONGS among the self buffs: none is cast while any of them
                                   # is still on; once they have ALL run out, the whole set is danced /
                                   # sung back to back (Bladedancer / Swordsinger, 2026-10-23)
    buff_refresh_at: float = 60.0  # buff-aware (#17): recast a skill-id buff when it's missing or
                                   # its remaining time drops to/below this many SECONDS
    buff_cast_time: float = 2.0    # pause after each buff/heal cast
    buff_min_mp: float = 0.15      # don't start buffing below this MP fraction
    # summon / servitor control (RequestActionUse 0x45 action ids -- server-defined; you know them).
    summon_attack: bool = False    # order the summon to attack our target when we engage
    summon_skills: list[SummonSkill] = field(default_factory=list)  # cast in rotation during fights
    summon_heal_action: int = 0    # action id of the summon's heal (0 = none)
    summon_heal_at: float = 0.5    # cast the summon heal when OUR HP is below this
    summon_period: float = 1.0     # min seconds between summon casts (server also gates by reuse)
    # pacing
    tick: float = 0.15             # decision interval; low so targeting/looting react quickly
    jitter: float = 0.2
    # SURVIVAL vs FIGHTING (the heal-loop death). Every survival step at the top of the ladder --
    # potions, the low-HP cast, timed items, upkeep rules, the summon heal -- consumes a whole tick,
    # and while HP stays low they fire back to back forever: the fight loop under them never runs,
    # nothing gets targeted, the summon stands idle without an attack order, and the mobs kill
    # summon and summoner while we keep healing. At most this many CONSECUTIVE survival actions may
    # run before the ladder gets one turn (defend / acquire / attack / pet attack). 0 = no cap.
    care_max_streak: int = 2

    # Fraction fields are 0-1. People naturally type percentages ("50" for 50%), which would
    # e.g. make heal_at=50 -> HP is never >= 50 -> heals forever. Treat any value > 1 as a percent.
    def normalize(self) -> None:
        for name in ("hp_potion_at", "mp_potion_at", "cp_potion_at", "heal_at",
                     "buff_min_mp", "summon_heal_at", "rest_mp_at", "rest_mp_to", "herb_mp_at", "invocation_at",
                     "rest_pool_to"):
            v = getattr(self, name)
            if v and v > 1:
                setattr(self, name, v / 100.0)

    def __post_init__(self) -> None:
        self.normalize()


class FarmBrain:
    """One decision per tick, in a fixed priority order.

    The guiding principle of this rewrite is that the BRAIN owns "who am I
    fighting" and "am I under attack", read from the radar and vitals -- it does
    NOT trust the client's target slot, because this client steals target focus
    (it auto-selects a new mob the instant ours dies, and can drop our target
    mid-fight). Every earlier "walked off leaving the drop" / "attacked a random
    new mob" bug traced back to reading intent out of that slot.

    Priority each tick (first one that acts wins):
        1. potions            -- survive (HP/MP/CP)
        2. heal spell         -- HP low
        3. death bookkeeping  -- our mob died -> count it, drop the client's auto-target, loot next
        4. defend             -- taking damage and NOT locked on a live mob -> hit the attacker
        5. loot               -- drops in range and it's safe -> pick them up
        6. drop excluded      -- targeted a raid boss / chest -> let go
        7. acquire / retarget -- no live mob -> re-assert ours if alive, else pick nearest
        8. fight              -- debuffs, attack skills, finisher, stuck give-up

    Survival is potions + heal only: flee (escape scrolls) and MP-rest (sitting) were removed --
    there's no reliable sit-posture signal from the DLL, so guessing it was a net negative.
    """

    def __init__(self, frame: SharedFrame, cfg: FarmConfig) -> None:
        self.frame = frame
        self.cfg = cfg
        # Tell the shared frame how long to protect a player cast from a target change (see cfg.cast_hold
        # and SharedFrame.use_skill). Best-effort: a DryFrame stubs commands so the value is inert there.
        try:
            self.frame._cast_default_hold = cfg.cast_hold
        except Exception:
            pass
        self.running = True
        self.state = "idle"
        self._next = 0.0
        self._last_potion = 0.0
        self.kills = 0
        self._blacklist: dict[int, float] = {}   # obj -> time until we may target it again

        # who we're fighting -- OUR truth, not the client's target slot
        self._engaged_obj = 0
        self._engaged_since = 0.0
        self._engaged_hp = 1 << 30        # lowest target HP we've seen (progress = it dropping)
        self._active_at = 0.0             # last productive thing on this target: moved, cast an attack,
                                          # took damage, or its HP dropped. No activity -> stuck.
        self._summon_mob_dist = 1e9       # closest the summon has gotten to the engaged mob. While it
                                          # SHRINKS the summon is approaching = progress -- robust to the
                                          # frame's bursty position updates (a tick-to-tick delta reads
                                          # the summon as frozen between bursts and gave false give-ups).
        self._summon_progress_at = 0.0    # last time the summon made progress on this mob: it got CLOSER
                                          # to it, OR the mob's HP dropped. Neither for summon_stuck_seconds
                                          # (frozen AT the mob, not damaging it) -> stuck, give up.
        self._summon_hp = 1 << 30         # lowest summon HP seen this fight. If it DROPS the summon is
                                          # in a live fight (being hit) even if it's stunned and neither
                                          # moving nor landing hits -- so a stun no longer reads as stuck.
        self._approach_since = 0.0        # when we started walking to the current target (45s backstop)
        self._approach_mindist = 1e9      # closest we've gotten to the target while approaching
        self._approach_progress_at = 0.0  # last time we got CLOSER to it (approach give-up clock)
        self._pos = None                  # our last known (x, y)
        self._last_move_pos = None        # our position when we last issued an approach move_to
        # STUCK detection for every walk (see _walk_toward): the same destination, our position not
        # changing, escalating escapes -- sidestep, re-route with a bigger budget, back off, then
        # hand over (co-pilot pause + alert) instead of grinding into a rock forever.
        self._walk_key = None             # coarse destination the current walk is about
        self._walk_since = 0.0            # last time our position changed while walking there
        self._walk_pos0 = None            # position at that time
        self._walk_level = 0              # escalation level (0 = walking normally)
        self._walk_side = 1               # which side the next sidestep goes (alternates)
        self._stuck_reported_at = 0.0
        self.stuck_events = 0
        self._pick_fails = 0              # target_object issued but the slot never became ours
        self._gone_fails = 0              # our own selection while the engaged mob is out of view (10a)
        self._unselectable = {}           # obj -> how many times its selection failed (ban escalates)
        self._cure_pending = None         # a Cure we selected self / the summon for; cast next tick
        self._interrupt = None            # (caster obj, when, skill) -- a mob casting Cancel etc. at us
        self._interrupt_key = None        # cfg.interrupt_on snapshot the id set was built from
        self._interrupt_set = frozenset()
        self._recent_kills = {}           # obj -> when we killed it; not re-engaged for 30 s (a corpse
                                          # whose blip flips back to 'alive' was counted twice)

        # combat / movement sensing
        self._last_vit = None             # last hp+cp, to notice being hit
        self._last_cast_seq = 0           # frame's cast counter, to notice a CONFIRMED cast landing
        self._dmg_at = 0.0                # last time our hp/cp dropped

        # loot
        self._loot_ignore: set = set()    # drops we've given up on (stuck / owned by someone)
        self._loot_at = 0.0               # last pickup issued (the follow hop waits for it)
        self._loot_last = 0               # drop obj we're currently working on
        self._loot_tries = 0              # TOTAL pickup attempts this kill (the budget)
        self._loot_last_tries = 0         # pickup attempts on the current drop
        self._kill_at = 0.0               # when the last kill happened (loot grace window)
        self._buff_pending = None         # a buff we've retargeted for, to cast next tick
        self._dance_round = None          # when the current dance round started (None = no round)

        # summoner: notice the summon taking damage so we react (acquire fast rather than dawdle)
        self._summon_hp_last = 0          # summon HP last tick, to detect a drop = it's being hit
        self._summon_dmg_at = 0.0         # last time the summon's HP dropped (it's under attack)
        self._summon_threat = False       # this tick: the summon is being hit / has a mob on it
        self._aggro_seen = 0              # aggro ring cursor
        self._self_obj = 0                # our own object id (from the aggro block)
        self._hits_on = {}                # target obj -> {attacker obj: last time} (aggro, 4 s memory)
        self._chasing = {}                # mob obj -> when it was last seen RUNNING AT US (MoveToPawn), not a hit
        self._aggro_pumped_at = 0.0       # the last aggro read: a long gap = a stale backlog in the ring
        self._summon_blip = None          # the summon's radar blip this tick (position), or None

        # spoiler / corpse skills
        self._spoiled = False             # have we cast Spoil on the CURRENT mob yet (once per mob)
        self._corpse_obj = 0              # a fresh corpse we still owe corpse-skill casts (0 = none)
        self._corpse_skills_left: list[int] = []   # queued corpse skill ids for _corpse_obj
        self._corpse_since = 0.0          # when the corpse phase began (corpse_timeout backstop)
        self._corpse_cast_at = 0.0        # last corpse cast (min_skill_period floor between two casts)
        # MELEE CLICK DISCIPLINE: a person clicks attack ONCE and the client auto-attacks; the bot
        # used to re-send the attack every second (20 packets a fight -- the loudest bot tell in the
        # logs). Now it clicks on engage, when a disabling debuff on us ends, and when our swings
        # stop (the DLL publishes our own Attack packets; the target's HP is the fallback signal).
        self._swing_at = 0.0              # last own swing seen (or the target's HP dropping)
        self._atk_sent_at = 0.0           # when we last clicked attack
        self._atk_sent_for = 0            # ... and on which mob
        self._disabled_prev = False       # a stun/sleep/paralysis/fear was on us last tick
        self._act_after = 0.0             # first action on a fresh selection not before this (hand delay)
        self._cast_issued_at = 0.0        # last player cast issued (cast -> cast floor, min_skill_period)
        self._disable_set = frozenset()   # ids of the disabling categories (built once)
        self._line_cache = None           # (key, when, blocked) of the last straight-line geodata check
        self._move_eta = 0.0              # when the walk we issued should have arrived (re-issue after)
        self._move_from = None            # the leg we are on: (from, dest, issued at) for _est_pos
        self._move_dest = None
        self._move_t0 = 0.0
        self._run_speed = 110.0           # units/s, learned from arrivals (a re-issue MID-hop stops the char)
        self._giveups = {}                # obj -> how often we gave up on it (the ban escalates)
        self._skill_lv = {}               # id -> learned level (from the frame's SkillList, refreshed)
        self._skill_lv_at = 0.0
        self._afford_warned = {}          # skill id -> when we last logged 'not enough MP'
        self._cast_issued_seq = 0         # cast_seq when the last cast was issued (refused = no bump)
        self._cast_checked = True         # the refusal check for that cast ran already
        self._bag = None                  # {item_id: count} from the frame, refreshed every 2 s
        self._bag_at = 0.0
        self._trail = collections.deque(maxlen=800)   # movement trail for the debug Map (cfg.debug_map)
        self._pos_changed_at = 0.0        # when our position last changed (attack-move stall detector)
        self._assist_on = True            # the in-game toggle (F9 by default); the mode itself is cfg.mode
        self._assist_force_until = 0.0    # "sweep now": the idle rule is waived until this time
        self._assist_prev_target = 0      # the player's selection before we touched it (restored after)
        self._assist_corpse = 0           # the corpse we are sweeping right now
        self._assist_resume = 0.0         # a sweep interrupted a FIGHT at this time: go back to it after
        self._assist_corpse_at = 0.0
        self._assist_swept = {}           # obj -> when we swept it (do not sweep twice)
        self._herb_tries = {}             # item obj -> attempts (a herb we cannot reach is left alone)
        self._herb_at = 0.0               # last herb pickup order
        self._spoiled_objs = {}           # obj -> when a Spoil / Spoil Festival covered it (never spoil twice)
        # obj -> when the SERVER confirmed the spoil (612 / 357). _spoiled_objs is booked at cast time,
        # so only this one can tell "spoiled, but the corpse rolled no spoil drop" from "it resisted"
        self._spoil_confirmed = {}
        self._spoil_pending = None        # (kind, target obj, [covered objs], at, ok, failed) -- awaiting the server's verdicts
        self._spoil_issued = None         # (target obj, [booked objs], at, cast_seq at issue) -- did the SERVER take it?
        self._spoil_ready_at = 0.0        # the server's reuse for the spoil skill ends here
        self._hit_at = 0.0                # last REAL hit on us (aggro ring) -- a poison tick is not an attack
        self._sitting = False             # we WANT to sit (regenerating MP); stand before anything else
        self._sit_at = 0.0
        self._sit_sent = False            # what the last sit/stand TOGGLE press made us (see _want_sit)
        self._sit_toggled_at = -1e9       # ... and when it was pressed
        self._sit_fix_at = -1e9           # the last "server says we are sitting" correction
        self._invoc_stand = False         # stood up from a rest to cast Invocation (cast once settled)
        self._sit_stop_at = 0.0           # the 'stop moving' sent before a sit press (see _sit_sync)
        self._loot_tick_at = -1e9         # the last loot step (a gap = looting was interrupted)
        self._skip_logged_kill = 0        # the kill whose skipped post-fight phase we already explained
        self._sys_seen = None             # cursor into the frame's system-message ring (None = not read yet)
        self._festival_at = 0.0           # last Spoil Festival cast (its own reuse, 10 s)
        self._festival_ready_at = 0.0     # the server's reuse for the festival ends here (NOT Spoil's clock)
        self._assist_fight_at = 0.0       # last sign of the player fighting (a swing / a hit / a cast)
        self._hk_seq = None               # last hotkey counter seen (None = not read yet)
        self._hk_watch_key = None         # which keys we asked the DLL to watch (re-sent when changed)
        self._backoffs = 0                # consecutive 100-unit back-offs in _walk_toward (capped)

        # heal / buff bookkeeping
        self._heal_pending = False        # targeted self, the heal cast comes next tick
        self._rest_pending = False        # same, for the idle post-fight top-up heal
        self._care_streak = 0             # consecutive survival actions without a fight-loop turn
                                          # (see FarmConfig.care_max_streak)
        self._care_prev = 0               # the streak before the ladder's turn began (restored when
                                          # that turn was only the re-select our own self-heal caused)
        self._buff_idx = 0
        self._buff_due = 0.0
        self._debuffs_left: list[Cast] = []
        self._last_attack_key = 0.0
        self._atk_idx = 0                 # round-robin cursor over attack_keys
        self._atk_issued_at = 0.0         # when we last ISSUED an attack skill (to detect a cast that
        self._atk_issued_seq = 0          # never confirmed = out of MP/range) and the cast_seq then
        self._skill_pause_until = 0.0     # MELEE only: back off skill attempts, weapon-attack meanwhile
        self._atk_issued_key = None       # the Cast we last issued (backed off alone when refused)
        self._pole_step_at = 0.0          # last polearm repositioning step
        self._pole_gather_until = 0.0     # let the mobs close after it before we swing
        self._pole_said = 0.0             # (log throttle)
        self._cast_reach = 0.0            # caster: the working cast range (auto mode), shrunk on 'too far'
        self._cast_verdict = None         # (sys msg id, at) -- the server's word on our last cast
        self._verdict_done = 0.0          # the verdict timestamp already acted on
        self._unconfirmed_at = 0.0        # when an attack cast was last found unconfirmed (no MagicSkillUse)
        self._los_fails = 0               # 'cannot see target' refusals on the engaged mob
        self._refused_n = 0               # attack casts refused IN A ROW on the engaged mob (REFUSED_LIMIT)
        self.spots = spotsuggest.SpotLog()  # what we saw while farming -> Map 'suggest' (spotsuggest.py)
        self._los_move_at = 0.0
        self._loot_last_dist = None       # distance to the current drop at the last pickup (progress = walking)
        self._loot_last_since = 0.0
        self._loot_moved = False          # did we get closer to the current drop at all?
        self._loot_pos0 = None            # our position at the first click on the current drop
        self._wait_mp = False             # standing still for the party's recharge (rest_mp_party)
        self._rest_trip = None            # a walk to cfg.rest_spot: {"phase": go / sit / back, "from", "since"}
        self._channel = None              # an Invocation in progress: {"until", "since", "seq", "confirmed"}
        self._invoc_ready_at = 0.0        # the MP channel skill's reuse ends here (the server's, once known)
        self._mp_low_seen = False         # MP dipped under rest_mp_at at some point (mid-fight counts):
                                          # the wait band is entered after the fight, like the recharger's
        self._loot_eta = 0.0              # when the walk to the current drop should be over
        self._loot_refused = {}           # drop obj -> until: a drop the server would not let us walk to
        self._loot_last_xy = None         # where the current drop lies
        self._loot_here = None            # (x, y, frame pos then): where the last pickup left us
        self._beast = None                # the beast we are feeding: {obj, species, stage, line, x, y, ...}
        self._beast_mine = set()          # objs of beasts WE grew (only those are ours to kill)
        self._beast_kill = 0              # our beast that reached the kill stage: the next target
        self._beast_first_seen = {}       # beast obj -> when it first showed on the radar (a growth = a new obj)
        self._beast_skip = {}             # obj -> until: a young beast we gave up feeding
        self._beast_nospice_logged = False
                                          # (someone else's, unreachable) is left alone ACROSS kills

        # radius mode / safe spot / flee
        self._anchor = None               # (x, y) farm centre: START position, or the current waypoint
        self._idle_since = 0.0            # when we last had nothing to do (recenter timer)
        self._wp = 0                      # index of the waypoint we're farming around (patrol mode)
        self._wp_dir = 1                  # pingpong: walking up (+1) or back down (-1) the list
        self._patrol_at = 0.0             # last tick spent walking the route (fights pause the stuck clock)
        self._last_move = 0.0             # last time we issued a walk command

        self._radar = None                # cached radar for THIS tick (read once)

        # Summon subsystem: a SEPARATE controller (l2bot/summon.py) that run_farm attaches
        # here when configured. None = no summon control at all, so the brain is unchanged.
        self.summon = None
        self.party = None                 # PartyController (support role), wired by the entry point
        # Co-pilot layer (l2bot/copilot): run_web attaches it. None = the brain behaves exactly as
        # before (uniform jitter, nearest target, no pause switch, no session log). With it: every
        # delay is log-normal, walks are offset, targets are weighted, and the top of every tick
        # pumps the frame into the event bus and HOLDS while the human has taken over.
        self.copilot = None
        self._hold_until = 0.0            # rhythm break (afk): hold everything until this time

        # Geodata (optional): load lazily so a missing zip / disabled flag is harmless. Used only to
        # reject unreachable (through-wall / other-floor) targets during acquisition -- see
        # _geo_reachable. Verdicts are cached per mob for a few seconds because the fallback is an
        # A* search (hundreds of ms) that must never run per mob per tick on the brain thread.
        self._geo = None
        self._reach_cache = {}           # blip obj -> (reachable, expires_at)
        # self-stop plumbing (death handler / session limits / player watch): the brain flips
        # cfg.enabled off itself -- it must work with no console polling -- and tells the console why
        self.on_stop = None              # callable(reason) set by the web console (runtime clock, banner)
        self.stop_reason = ""            # last automatic stop, "" after START
        self.threat = None               # {"name","dist","at"} of the last matching player seen
        self._threat_log = {}            # player obj -> last time we logged it (no log spam)
        self._run_since = None           # monotonic time of the current START (session limit)
        self._dead_since = 0.0           # when we died (death handler's resurrect wait)
        self._down = False               # dead on the last tick: the next one alive is a resurrect
        self._rebuff_until = 0.0         # just got up: until then buffs go before the next pull
        self._cure_fail = {}              # (who, effect ids) -> [casts, back-off until]: see cure_cast
        self._cure_matched = set()
        self._leave_at = 0.0             # after an automatic stop: when to log out / restart (0 = no)
        self._break_next_at = 0.0        # scheduled break: when the next one is due (0 = none)
        self._break_sched_min = 0.0      # break_every_min the schedule was built from (live edits)
        self._break_sched_len = 0.0      # break_minutes the running break was built from
        self._break_started_at = 0.0     # when the running break began (so a shorter length ends it)
        self._break_phase = ""           # "" | "out" (at character select) | "entering" (Start pressed)
        self._break_until = 0.0          # end of the current break
        self._break_vseq = -1            # vitals seq when we left: a change = back in the world
        self._break_key_at = 0.0         # last Start press (retry timer)
        self._break_tries = 0
        # fishing minigame state (mode "fish"), see _fishing_step / _fish_react
        self._fish_phase = "idle"        # idle | cast | combat | done
        self._fish_cast_at = 0.0         # when we cast the rod (bite wait / no-start timeout)
        self._fish_updates0 = 0          # frame 'updates' counter at cast time (fresh vs stale state)
        self._fish_seq = -1              # 'updates' value we last reacted to (one action per round)
        self._fish_act_at = 0.0          # last reel/pump cast
        self._fish_last = ""             # "reel" / "pump" we cast last
        self._fish_bad = 0               # consecutive 'wrong action' verdicts (goodUse 2)
        self._fish_judged = -1           # 'updates' value whose goodUse verdict we already counted
        self._fish_round_at = 0.0        # when the current round appeared (reaction timing)
        self._fish_round_seen = -1       # 'updates' value of that round
        self._fish_react_in = 0.0        # this round's reaction delay (drawn once per round)
        self._fish_oops = False          # this round is a deliberate mistake (do not learn from its verdict)
        self._fish_pause = 0.0           # the pause before the next cast, drawn once per catch
        self._fish_invert = False        # deceptive fish: reel/pump meaning is flipped
        self._fish_fails = 0             # casts that produced no ExFishingStart (no rod/bait/water?)
        self._fish_done_at = 0.0
        self._fish_warned = False
        self._fish_spot = None           # (x, y) where we stood when the rod last went out
        self._fish_water = None          # (x, y) where the float landed = the water's direction
        self._fish_faced = True          # False after any fight / walk: re-face the water before casting
        self._fish_back_t0 = 0.0         # when the walk to the point behind the spot began (bounded)
        self._fish_shot_on = False       # a fishing shot has been used for the upcoming cast
        self.fish_catches = 0
        self.fish_lost = 0
        self._wp_best_d = 1e9            # patrol: closest we have been to the current waypoint
        self._wp_progress_at = 0.0       # patrol: last time that distance shrank (stuck guard)
        self._geo_warned = False
        self._astar_budget = 1           # A* searches allowed this tick (tick() resets it to 1)
        self._seek_obj = 0               # the target the hunt chose itself (not defend / assist / beast)
        self._closer_at = 0.0            # next look for a nearer target while running to this one
        self._far_seek = None            # [obj, best distance, when it last improved]: a far mob in the area
        self._avoid_logged = None        # the avoid-area corner last logged (one line per detour)
        self._patrol_off = ""            # why the saved patrol route is ignored here ('' = it is not)
        if getattr(cfg, "use_geodata", False):
            try:
                from .geodata import GeoData
                self._geo = GeoData(cfg.geodata_source or None)
                log.info("geodata %s", "loaded" if self._geo.available else "source not found")
            except Exception as e:
                log.warning("geodata disabled: %s", e)

        self._raidbosses = load_raidbosses()
        self._chests = load_chests()
        log.info("loaded %d raid/grand boss + %d treasure chest ids to avoid",
                 len(self._raidbosses), len(self._chests))

    # --- small helpers --------------------------------------------------

    def _wait(self, seconds: float, floor: float = 0.15) -> None:
        """Pace the next decision. With the co-pilot layer every delay is LOG-NORMAL around
        `seconds` (right-skewed, like a person), sigma from the paranoia profile; without it the
        legacy uniform +/- jitter applies. `floor` is the shortest delay: 0.15 s for a decision a
        hand makes; a lower one only for WATCHING (the loot poll waiting for a drop to vanish)."""
        cp = self.copilot
        if cp is not None:
            d = human_delay(seconds * 1000.0, sigma=cp.paranoia.delay_sigma, floor_ms=floor * 1000.0)
        else:
            j = 1.0 + random.uniform(-self.cfg.jitter, self.cfg.jitter)
            d = max(floor, seconds * j)
        self._next = time.monotonic() + d

    def _is_excluded(self, npc_id: int) -> bool:
        cfg = self.cfg
        if cfg.avoid_raidbosses and npc_id in self._raidbosses:
            return True
        if cfg.avoid_chests and npc_id in self._chests:
            return True
        return npc_id in cfg.exclude_npc_ids

    @staticmethod
    def _is_champion(b) -> bool:
        """A champion shares its npc id with the ordinary mob, so the id lists cannot tell them
        apart. What gives it away is the title: MythicLand sends "Champion" where an ordinary mob
        has none, and the DLL falls back to the title for a monster without a server-side name."""
        return "champion" in (getattr(b, "name", "") or "").lower()

    def _blip(self, obj: int):
        """The radar blip for an object id this tick, or None if it isn't on the radar."""
        if not obj or self._radar is None:
            return None
        for b in self._radar.blips:
            if b.obj == obj:
                return b
        return None

    def _active_buffs(self) -> list:
        """Our buff list for THIS tick. Several rule conditions and _maybe_buff need it; one seqlocked
        copy of the 40-entry array per tick instead of one per condition."""
        if getattr(self, "_buffs_tick", None) is None:
            self._buffs_tick = list(self.frame.read_buffs() or [])
        return self._buffs_tick

    def _target_distance(self, obj: int):
        b = self._blip(obj)
        return self._radar.dist(b) if (b is not None and self._radar is not None) else None

    # --- behavior conditions (Option A): per-skill AND-gates ----------------
    _COND_OPS = {"lt": lambda a, b: a < b, "le": lambda a, b: a <= b, "gt": lambda a, b: a > b,
                 "ge": lambda a, b: a >= b, "eq": lambda a, b: a == b, "ne": lambda a, b: a != b}

    def _cond_ok(self, c: dict, s: Snapshot) -> bool:
        """Evaluate one condition {s: subject, op: operator, v: value}. Unknown/unjudgeable -> True
        (never block on something we can't read). Core subjects only (per the chosen scope)."""
        subj, op, v = c.get("s"), c.get("op"), c.get("v")
        if subj == "buff":                       # v = skill id; op present/absent
            active = {b.skill_id for b in self._active_buffs()}
            present = int(v or 0) in active
            return present if op == "present" else (not present)
        if subj == "target_npc":                 # v = list of npc ids; op in/not_in
            ids = v if isinstance(v, list) else ([v] if v else [])
            inside = s.target_npc_id in [int(i) for i in ids]
            return inside if op == "in" else (not inside)
        if subj in ("corpse", "sweepable"):      # is the current target a corpse / a SPOILED one?
            # `sweepable` is the Die packet's spoil bit the DLL encodes as dead==2 (the blue glow) --
            # the only reliable "Sweeper will work here" signal, so a sweep rule can gate on it.
            b = self._blip(s.target_obj) if s.target_obj else None
            if subj == "sweepable":
                val = bool(b is not None and getattr(b, "sweepable", False))
            else:
                val = bool(s.target_dead or (b is not None and b.dead))
            return val if op == "yes" else (not val)
        if subj in ("pet_hp", "pet_mp"):         # the summon's own HP/MP %, from read_pet()
            pet = self.frame.read_pet()
            pool = (pet.get("max_hp") if subj == "pet_hp" else pet.get("max_mp")) if pet else 0
            if not pet or not pool:
                return False                     # no summon (or no MP pool) -> a pet condition can't hold
            cur = pet.get("cur_hp", 0) if subj == "pet_hp" else pet.get("cur_mp", 0)
            try:
                return self._COND_OPS.get(op, lambda a, b: True)(100.0 * cur / pool, float(v))
            except (TypeError, ValueError):
                return True
        # numeric subjects
        if subj == "distance":
            d = self._target_distance(self._engaged_obj) if self._engaged_obj else None
            if d is None:
                return True                      # unknown distance -> don't gate on it
            val = d
        elif subj == "adds":
            val = self._count_hostiles(self.cfg.add_range)
        else:
            val = {"my_hp": s.hp_ratio, "my_mp": s.mp_ratio, "my_cp": s.cp_ratio,
                   "target_hp": s.target_hp_ratio if s.target_max_hp else 1.0}.get(subj)   # unknown = full
            if val is None:
                return True
            val *= 100.0                          # ratios shown/entered as percents
        try:
            return self._COND_OPS.get(op, lambda a, b: True)(val, float(v))
        except (TypeError, ValueError):
            return True

    def _conditions_pass(self, conds, s: Snapshot) -> bool:
        return all(self._cond_ok(c, s) for c in (conds or []))

    def _pet_cmd(self, cmd: str) -> None:
        """Dispatch a pet command from a behavior rule (or elsewhere)."""
        cmd = (cmd or "").lower()
        if cmd == "attack":
            self.frame.pet_attack()
        elif cmd == "stop":
            self.frame.pet_stop()
        elif cmd == "come":
            self.frame.pet_goto()
        elif cmd == "dismiss":
            self.frame.pet_unsummon()
        elif cmd == "resummon":
            sc = getattr(self.cfg, "summon_cfg", None)
            if sc and sc.summon_skill_id:
                self.frame.use_skill(sc.summon_skill_id)

    def _rules(self, s: Snapshot, now: float, kinds) -> bool:
        """Option B: fire the first eligible behavior rule (in list order) whose kind is in `kinds`.
        A rule needs its conditions to pass and its own cooldown ready. Called twice per tick: SKILL
        rules run only inside the fight loop (they cast on the engaged target), while UPKEEP rules
        (petskill / pet / item -- summon self-buffs, potions, pet commands) run early every tick so
        e.g. 'when pet hp < 20% cast a heal' fires between fights too, not just while attacking."""
        cfg = self.cfg
        for r in cfg.rules:
            if r.kind not in kinds:
                continue
            if not r.enabled or not r.ready(now) or not self._conditions_pass(r.when, s):
                continue
            if r.kind == "skill":
                # I cast on the CURRENT target -> needs a real engaged mob and to be in range
                if not r.id or not self._engaged_obj or not self._in_skill_range(s) or not self._can_afford(r.id, s):
                    continue
                r._last = now
                self._note_cast(now)
                self.frame.use_skill(r.id, "rule")
                log.debug("rule -> cast #%d", r.id)
                self._wait(max(cfg.min_skill_period, cfg.attack_key_period))
                return True
            if r.kind == "item":
                if not r.id:
                    continue
                r._last = now
                r.id = self._resolve_item(r.id, now, "rule")
                self.frame.use_item(r.id)
                log.info("rule -> use item #%d", r.id)
                self._wait(0.6)
                return True
            if r.kind == "pet":
                if not r.cmd:
                    continue
                r._last = now
                self._pet_cmd(r.cmd)
                log.info("rule -> pet %s", r.cmd)
                self._wait(0.5)
                return True
            if r.kind == "petskill":
                # the SERVITOR casts its own skill (4000-range etc.) via RequestActionUse -- no player
                # range/target needed; the summon handles its own targeting on this server.
                if not r.id:
                    continue
                r._last = now
                self.frame.pet_skill(r.id)
                log.debug("rule -> servitor casts #%d", r.id)
                self._wait(0.5)
                return True
        return False

    # rule-kind groups: SKILL rules only make sense mid-fight; the rest are maintenance, any time.
    _RULE_UPKEEP = ("petskill", "pet", "item")
    _RULE_COMBAT = ("skill",)

    def _in_skill_range(self, s: Snapshot) -> bool:
        """True once we're close enough to land a SHORT-RANGE cast (Spoil, most debuffs) on the engaged
        mob: radar distance <= spoil_range (radar can lag), OR the mob has started taking damage (proof
        we're actually in melee -- robust to the frame's bursty position updates), OR the mob isn't on
        the radar to judge. Stops a melee char wasting a short-range skill from across the room."""
        d = self._target_distance(self._engaged_obj)
        took_damage = bool(s.target_max_hp) and s.target_cur_hp < s.target_max_hp
        return d is None or d <= self.cfg.spoil_range or took_damage

    CAST_REACH_AUTO = 600.0    # caster with approach 0: walk to within this before casting (the usual
                               # Interlude nuke range); the server's own 'too far' shrinks it live
    CAST_REACH_MIN = 150.0
    LOS_TRIES = 3              # 'cannot see target' refusals on one mob before it is given up (walled)
    SYS_TOO_FAR, SYS_NO_MP, SYS_REUSE, SYS_CANT_SEE = 22, 24, 48, 181     # the server's cast refusals
    SYS_CAST_VERDICTS = frozenset((22, 23, 24, 48, 144, 181))
    MELEE_DETOUR_MIN = 150.0   # a melee char only detours a mob farther than this (closer: just attack)
    MELEE_WALK_FROM = 450.0    # ... and walks (our legs) to any mob farther than this; the attack click
                               # covers the last stretch (the server's long attack-move stalls)
    MELEE_DETOUR_STOP = 90.0   # ... and stops its own walk this short of it; the attack click closes the rest
    LINE_TTL = 0.8             # a straight-line verdict (blocked / clear) stays valid this long

    def _cast_reach_now(self) -> float:
        """The caster's working cast range: cfg.approach when set, else the auto reach (which the
        server's 'too far' shrinks during the session). 0 for a melee character (never used)."""
        cfg = self.cfg
        if cfg.use_melee:
            return 0.0
        if cfg.approach:
            return float(cfg.approach)
        if not self._cast_reach:
            self._cast_reach = self.CAST_REACH_AUTO
        return self._cast_reach

    def _give_up(self, obj: int, now: float, base: float = 10.0, kind: str = "gave up") -> None:
        """Blacklist a mob we could not reach / hit. ESCALATING: the n-th give-up on the same mob
        bans it 4x longer (base, 4*base, 16*base ... capped at 600 s). A fixed 10 s meant the same
        wall-side mob was re-picked, walked to, given up, re-picked ... until a human moved us."""
        n = self._giveups.get(obj, 0) + 1
        self._giveups[obj] = n
        secs = min(600.0, base * 4 ** (n - 1))
        self._blacklist[obj] = now + secs
        tb = self._blip(obj)
        if tb is not None:
            self.spots.note_trouble(tb.x, tb.y, kind)     # Map 'suggest' avoids where this repeats
        if self._radar is not None:
            self._trace("giveup", x=int(self._radar.x), y=int(self._radar.y), obj=obj, n=n, secs=secs,
                        mx=int(tb.x) if tb is not None else None, my=int(tb.y) if tb is not None else None)
        if n > 1:
            log.info("obj %d given up %d times -- ignoring it for %.0fs", obj, n, secs)

    def _line_blocked(self, tb, now: float) -> bool:
        """Geodata: is the straight line from us to `tb` blocked? Cached briefly per position so the
        Bresenham walk over the cells runs a couple of times a second, not every tick."""
        geo = getattr(self, "_geo", None)
        if geo is None or not geo.available or self._radar is None:
            return False
        ux, uy = int(self._radar.x), int(self._radar.y)
        key = (tb.obj, ux // 16, uy // 16)
        hit = self._line_cache
        if hit is not None and hit[0] == key and now - hit[1] < self.LINE_TTL:
            return hit[2]
        try:
            blocked = not geo.can_move(ux, uy, self._radar.z if self._radar.z is not None else 0, int(tb.x), int(tb.y))
        except Exception:
            blocked = False
        self._line_cache = (key, now, blocked)
        return blocked

    REACH_TTL = 4.0        # a REACHABLE verdict stays valid this long
    REACH_TTL_NO = 20.0    # an UNREACHABLE (dead-end) verdict: walls don't move, and re-running an
                           # exhaustive search every 4 s on every walled-off mob is what stalled us
    REACH_TTL_UNSURE = 6.0 # a search the deadline cut short: undetermined, retry soon
    REACH_NODES = 5000     # A* node budget for the gate: a closed room / other floor exhausts sooner
    REACH_DEADLINE = 0.15  # wall-clock cap per gate search (brain thread!); a walled-off room
                           # exhausts well inside this, and a mob we can't decide in time is skipped
    ROUTE_DEADLINE = 0.30  # wall-clock cap when planning a walk around an obstacle
    REFUSED_LIMIT = 3      # attack casts refused in a row on one mob -> skip it (blocked line of sight)
    REFUSED_MIN_MP = 0.15  # below this MP a refusal is the MP bar's fault, not the mob's
    AVOID_MARGIN = 120.0   # clearance kept from a drawn avoid area when walking round it
    CORNER_CLIMB = 128     # a detour corner more than this above / below us is off a cliff: skipped

    def _geo_reachable(self, b) -> bool:
        """Can we actually WALK to this blip? The wrong question is "is the straight line clear":
        a mob behind a rock or a camp fence fails that yet is trivially reachable by walking round,
        and on open terrain almost every line over a few hundred units clips something (0 of 13 mobs
        passed on the Dion plains). The right question is "does a path exist": cheap LOS first, and
        only if that is blocked a bounded A*. A mob in another catacomb room or on another floor
        exhausts the search quickly (every wall closed) and is rejected; a rock is routed around.
        True when geodata is off/absent or our position is unknown -- never block what we can't
        judge -- but an exception is LOGGED once, not swallowed: silent failure here is exactly how
        geodata was once quietly disabled for half the world."""
        geo = getattr(self, "_geo", None)
        if geo is None or not geo.available:
            return True
        r = self._radar
        if r is None or not (r.x or r.y):
            return True
        now = time.monotonic()
        hit = self._reach_cache.get(b.obj)
        if hit is not None and hit[1] > now:
            return hit[0]
        z = r.z if r.z is not None else 0
        why = "los"
        try:
            ok = geo.can_move(r.x, r.y, z, b.x, b.y)
            if not ok:
                if getattr(self, "_astar_budget", 1) <= 0:
                    return None                       # undetermined THIS tick; not cached, retried next
                self._astar_budget -= 1
                ok = geo.find_path(r.x, r.y, z, int(b.x), int(b.y), max_nodes=self.REACH_NODES,
                                   deadline=self.REACH_DEADLINE) is not None
                why = getattr(geo, "last_search", "exhausted")
        except Exception as e:
            if not self._geo_warned:
                log.warning("geodata check failed (%s) -- treating targets as reachable", e)
                self._geo_warned = True
            ok = True
        if len(self._reach_cache) > 256:                 # bounded: drop expired entries
            self._reach_cache = {k: v for k, v in self._reach_cache.items() if v[1] > now}
        ttl = self.REACH_TTL if ok else (self.REACH_TTL_UNSURE if why == "timeout" else self.REACH_TTL_NO)
        self._reach_cache[b.obj] = (ok, now + ttl)
        return ok

    def _walk_toward(self, tx, ty, stop_short: float = 0.0, hop: float = 600.0, precise: bool = False):
        """The ONE way the bot walks anywhere. Hops <= `hop` units toward (tx,ty), stopping
        `stop_short` before it (cast range / follow distance): the frame position only refreshes
        when the character ARRIVES somewhere, so short hops keep it updating every few seconds
        instead of freezing for one long move. If geodata says the hop is blocked, walks to the
        first A* waypoint AROUND the obstacle instead of into it. Previously only the player approach
        routed; the summoner follow, relocate and return-to-anchor walks were straight lines, which
        is where the character kept getting stuck. Returns ((x, y), routed) or None if we have no
        position."""
        r = self._radar
        if r is None or not (r.x or r.y):
            return None
        ux, uy = r.x, r.y
        now = time.monotonic()
        cp = self.copilot
        otx, oty = tx, ty                                # the REAL target, before the co-pilot slop
        if cp is not None and not precise:
            # humans click NEAR the spot, bots click ON it: a little slop on every destination.
            # `precise` walks (back to the fishing spot, whose arrival check is 40 units) skip it,
            # or a 60-unit slop could miss the check and send the bot back and forth around it.
            tx, ty = offset_point(tx, ty, cp.paranoia.walk_offset_radius)
        d = ((tx - ux) ** 2 + (ty - uy) ** 2) ** 0.5
        if d <= 0:
            return None
        if d - stop_short < 25:
            # Already there (within stop_short): nothing to walk. Issuing 5-unit hops here is what
            # produced today's false 'stuck' (position frozen because there was nowhere to go) and
            # a pointless 120-unit sidestep off the follow spot.
            self._walk_key = None
            return None

        # STUCK? Same (coarse) destination as the last walk and our position has not changed for
        # STUCK_PROBE_S although we keep issuing moves -> escalate an escape. The frame position
        # refreshes in bursts of a few seconds, so the probe is generous; a false positive costs one
        # harmless sidestep. Progress (any 30-unit change) resets the whole thing.
        # Keyed on the REAL target: the slop moves tx,ty on every call and flipped this key across
        # the 100-unit grid, which kept restarting the 5 s stuck timer (the ladder never climbed).
        key = (int(otx) // 100, int(oty) // 100)
        if key != self._walk_key:
            self._walk_key, self._walk_since, self._walk_pos0, self._walk_level = key, now, (ux, uy), 0
        elif self._walk_pos0 is None or ((ux - self._walk_pos0[0]) ** 2 + (uy - self._walk_pos0[1]) ** 2) > 30 * 30:
            self._walk_since, self._walk_pos0, self._walk_level = now, (ux, uy), 0
        elif now - self._walk_since > self.STUCK_PROBE_S:
            self._walk_level += 1
            self._walk_since = now
            self.stuck_events += 1
            log.info("walk: no progress toward (%d,%d) for %.0fs -- escape level %d",
                     tx, ty, self.STUCK_PROBE_S, self._walk_level)
            self._trace("stuck", x=int(ux), y=int(uy), level=self._walk_level, tx=int(tx), ty=int(ty))
        level = self._walk_level

        # AVOID AREAS: the straight line (and geodata's A*, which knows only walls) went right
        # through the pits / tree clusters the user marked on the Map. Head for the next corner of
        # the way round instead; stop_short belongs to the real target, so a corner leg runs all
        # the way to the corner. Geodata still routes each leg round the walls on it.
        via = self._avoid_via(ux, uy, tx, ty)
        if via is not None:
            tx, ty, stop_short = via[0], via[1], 0.0
            d = max(1.0, ((tx - ux) ** 2 + (ty - uy) ** 2) ** 0.5)

        step = min(hop, max(0.0, d - stop_short))
        frac = step / d
        hx, hy = int(ux + (tx - ux) * frac), int(uy + (ty - uy) * frac)
        dest, routed = (hx, hy), False
        geo = getattr(self, "_geo", None)
        geo_on = geo is not None and geo.available
        z = r.z if r.z is not None else 0
        dirx, diry = (tx - ux) / d, (ty - uy) / d           # unit vector toward the target

        if level >= self.STUCK_GIVE_UP_LEVEL:
            # Every escape failed. Do NOT keep walking into it: report and let the caller's own
            # give-up (blacklist the mob / skip the waypoint) or the human take it from here.
            self._report_stuck(tx, ty, now)
            return None
        if level:
            self._backoffs = 0
        if level == 1 or level == 3:
            # SIDESTEP: 120 units perpendicular to the line to the target, alternating sides (level
            # 3 backs off first). Gets a character off the edge of a rock / tree / fence post that a
            # straight line keeps hitting.
            side = self._walk_side
            self._walk_side = -side
            back = 150.0 if level == 3 else 0.0
            dest = (int(ux - diry * 120.0 * side - dirx * back), int(uy + dirx * 120.0 * side - diry * back))
            routed = False
            if geo_on:
                try:                                  # a sidestep INTO the obstacle is no escape: try
                    if not geo.can_move(ux, uy, z, dest[0], dest[1]):      # the other side, else back off
                        alt = (int(ux + diry * 120.0 * side - dirx * back), int(uy - dirx * 120.0 * side - diry * back))
                        if geo.can_move(ux, uy, z, alt[0], alt[1]):
                            dest = alt
                            self._walk_side = side    # keep alternating from the side that worked
                        else:
                            dest = (int(ux - dirx * 150.0), int(uy - diry * 150.0))
                        log.debug("walk: sidestep blocked by geodata -> %s", "other side" if dest == alt else "backing off")
                except Exception:
                    pass
        elif geo_on:
            try:
                blocked = not geo.can_move(ux, uy, z, hx, hy)
                if blocked or level == 2:
                    # route to the FULL target, not the hop point -- a hop point can land inside the
                    # very wall we are trying to get round. Level 2 = the straight line looked clear to
                    # the geodata but we are not moving: ask for a route anyway, with a bigger budget.
                    # a long route needs nodes, not just time: 9,000 nodes exhausted on a 2,800-unit
                    # walk round the arena in 0.27 s while 60,000 found it in the same time
                    budget = self.ROUTE_DEADLINE * (3.0 if level >= 2 else 1.0) * (2.0 if d > 1500 else 1.0)
                    path = geo.find_path(ux, uy, z, int(tx), int(ty), max_nodes=60000, deadline=budget)
                    if path:
                        dest, routed = (int(path[0][0]), int(path[0][1])), True
                    elif blocked:
                        # No route found (deadline / dead end) and the straight hop is blocked: walking
                        # straight would only push into the obstacle. Shorten the hop to the last clear
                        # cell instead, or step back if not even that.
                        dest = self._last_clear_point(geo, ux, uy, z, hx, hy)
                        if dest is None:
                            # BACK OFF 100 -- but not forever: every back-off moves us, which read
                            # as progress and never tripped the stuck ladder, and the return walk
                            # backed away from the anchor 100 units at a time for a whole minute.
                            self._backoffs += 1
                            if self._backoffs >= 2:
                                self._backoffs = 0
                                self._walk_level = max(self._walk_level, 1)
                                self._walk_since = now
                                log.info("walk: no route and no clear hop toward (%d,%d) -- escape level %d",
                                         tx, ty, self._walk_level)
                                return self._walk_toward(otx, oty, stop_short, hop, precise)
                            dest = (int(ux - dirx * 100), int(uy - diry * 100))
                        else:
                            self._backoffs = 0
            except Exception as e:
                if not self._geo_warned:
                    log.warning("geodata routing failed (%s) -- walking straight", e)
                    self._geo_warned = True
        self.frame.move_to(dest[0], dest[1])
        # When should this leg be done? Re-issuing a move BEFORE the character arrives restarts it
        # (a visible stop mid-run); the old fixed 2.5 s fallback did exactly that on every 600-unit
        # hop. The position refreshes on arrival (StopMove), so a re-issue is only for a lost walk.
        leg = ((dest[0] - ux) ** 2 + (dest[1] - uy) ** 2) ** 0.5
        self._move_eta = now + max(2.5, leg / self._run_speed + 1.0)
        self._move_from, self._move_dest, self._move_t0 = (ux, uy), (dest[0], dest[1]), now
        if cp is not None:
            cp.log.log("walk", from_=[int(ux), int(uy)], to=[int(dest[0]), int(dest[1])], routed=routed,
                       escape=level or None)
        self._trace("walk", from_=[int(ux), int(uy)], to=[int(dest[0]), int(dest[1])], routed=routed,
                    escape=level or None)
        return dest, routed

    def _avoid_via(self, ux: float, uy: float, tx: float, ty: float):
        """The next corner to walk to on the way round the avoid areas, or None when the straight
        line to (tx,ty) crosses none of them (or no way round exists -- then walk as before)."""
        avoid = self._polys(self.cfg.avoid_zones)
        if not avoid:
            return None
        geo = getattr(self, "_geo", None)
        node_ok = None
        if geo is not None and getattr(geo, "available", False):
            r = getattr(self, "_radar", None)
            uz = int(r.z) if r is not None and r.z is not None else None

            def node_ok(x, y):
                """A corner we can STAND on: not a closed cell, and either near our height or
                walkable in a straight line from us / to the target. Height alone is not enough: a
                corner 147 above us on a gentle hill was a fine one (checked on a real stuck spot,
                2026-11-02). No geodata = unknown = allowed (as before)."""
                if uz is None or not geo.has_geo(int(x), int(y)):
                    return True
                if geo.nswe(int(x), int(y), uz) == 0:
                    return False
                if abs(geo.nearest_z(int(x), int(y), uz) - uz) <= self.CORNER_CLIMB:
                    return True
                return (geo.can_move(int(ux), int(uy), uz, int(x), int(y))
                        or geo.can_move(int(x), int(y), uz, int(tx), int(ty)))
        try:
            chain = zonepath.detour(ux, uy, tx, ty, avoid, margin=self.AVOID_MARGIN, node_ok=node_ok)
        except Exception as e:                            # bad drawing data must never stop a walk
            log.debug("avoid-area routing failed: %s", e)
            return None
        if not chain:
            self._avoid_logged = None
            return None
        cx, cy = chain[0]
        key = (int(cx) // 100, int(cy) // 100)
        if key != self._avoid_logged:
            self._avoid_logged = key
            log.info("walk: round an avoid area to (%d,%d) -- via (%d,%d)%s", tx, ty, cx, cy,
                     f", {len(chain)} corners" if len(chain) > 1 else "")
        return cx, cy

    def _trace(self, kind: str, **kw) -> None:
        """Append a movement event for the debug Map (only while cfg.debug_map is on)."""
        if getattr(self.cfg, "debug_map", False):
            kw["k"] = kind
            kw["t"] = round(time.time(), 2)
            self._trail.append(kw)

    def trail(self) -> list:
        return list(self._trail)

    def _walk_due(self, now: float) -> bool:
        """Issue the next leg? Yes once our position updated (we arrived somewhere) or the leg we
        issued should long have finished (lost / cancelled walk). NOT on a mid-leg position update
        that shows us on our way: re-issuing then restarts the run (a visible stop-start on every
        approach, 2026-09-20)."""
        if now >= self._move_eta:
            return True
        if self._pos == self._last_move_pos:
            return False
        if self._move_from is not None and self._move_dest is not None and self._pos is not None:
            fx, fy = self._move_from
            dx, dy = self._move_dest
            leg = ((dx - fx) ** 2 + (dy - fy) ** 2) ** 0.5
            left = ((dx - self._pos[0]) ** 2 + (dy - self._pos[1]) ** 2) ** 0.5
            if 60 < left < leg - 30:
                return False                  # on the leg, still going: let it run
        return True

    def _est_pos(self, now: float):
        """Where we most likely are RIGHT NOW: the last known position, advanced along the leg we
        issued at the learned run speed. The frame's own position refreshes only when the character
        stops, so during a 500-unit approach the radar says we are still at the start."""
        if self._pos is None:
            return None
        if self._move_from is None or self._move_dest is None or now >= self._move_eta:
            return self._pos
        fx, fy = self._move_from
        dx, dy = self._move_dest
        leg = ((dx - fx) ** 2 + (dy - fy) ** 2) ** 0.5
        if leg < 1:
            return self._pos
        done = min(1.0, max(0.0, self._run_speed * (now - self._move_t0) / leg))
        ex, ey = fx + (dx - fx) * done, fy + (dy - fy) * done
        # the frame has caught up past the estimate (a mid-leg update): trust the newer of the two
        if ((self._pos[0] - fx) ** 2 + (self._pos[1] - fy) ** 2) > ((ex - fx) ** 2 + (ey - fy) ** 2):
            return self._pos
        return ex, ey

    STUCK_PROBE_S = 5.0        # no position change for this long while walking = stuck (bursty frame!)
    STUCK_GIVE_UP_LEVEL = 4    # sidestep -> re-route -> back off + sidestep -> give up / hand over
    STUCK_REPORT_EVERY = 60.0

    @staticmethod
    def _last_clear_point(geo, ux, uy, z, hx, hy):
        """The farthest point along ux,uy -> hx,hy that geodata says we can reach in a straight
        line (binary search over the segment), or None if not even the first quarter is clear."""
        lo, hi = 0.0, 1.0
        for _ in range(5):
            mid = (lo + hi) / 2
            px, py = int(ux + (hx - ux) * mid), int(uy + (hy - uy) * mid)
            if geo.can_move(ux, uy, z, px, py):
                lo = mid
            else:
                hi = mid
        if lo < 0.25:
            return None
        return int(ux + (hx - ux) * lo * 0.9), int(uy + (hy - uy) * lo * 0.9)

    def _report_stuck(self, tx, ty, now: float) -> None:
        """Every escape failed on this destination. Log it, and with the co-pilot on, hand over
        (pause + loud alert): a human unsticks a character in seconds; a bot grinding into a rock
        for minutes is both useless and exactly what a watcher looks for."""
        if now - self._stuck_reported_at < self.STUCK_REPORT_EVERY:
            return
        self._stuck_reported_at = now
        log.warning("STUCK: could not reach (%d,%d) after %d escapes", tx, ty, self.STUCK_GIVE_UP_LEVEL)
        if self._radar is not None:
            self.spots.note_trouble(self._radar.x, self._radar.y, "stuck")
        cp = self.copilot
        if cp is not None:
            r = self._radar
            cp.detector._raise("stuck", "pause", to=[int(tx), int(ty)],
                               at=[int(r.x), int(r.y)] if r is not None else None)

    # --- drawn areas (Map tab): farm areas and avoid areas, polygons of world [x, y] ---

    @staticmethod
    def _polys(spec) -> list:
        """The usable polygons of a hunt_zones / avoid_zones list (3+ points each)."""
        out = []
        for p in spec or []:
            try:
                pts = [(float(q[0]), float(q[1])) for q in p]
            except (TypeError, ValueError, IndexError):
                continue
            if len(pts) >= 3:
                out.append(pts)
        return out

    @staticmethod
    def _in_poly(x: float, y: float, pts: list) -> bool:
        """Point in polygon (ray casting): an odd number of edge crossings to the right = inside."""
        inside = False
        j = len(pts) - 1
        for i in range(len(pts)):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
                inside = not inside
            j = i
        return inside

    def _zone_ok(self, x: float, y: float, zones=None, avoid=None) -> bool:
        """May we hunt / walk for a drop at (x, y)? Not inside any avoid area, and inside a farm area
        when any is drawn."""
        zones = self._polys(self.cfg.hunt_zones) if zones is None else zones
        avoid = self._polys(self.cfg.avoid_zones) if avoid is None else avoid
        if any(self._in_poly(x, y, p) for p in avoid):
            return False
        return not zones or any(self._in_poly(x, y, p) for p in zones)

    def _zone_home(self, x: float, y: float):
        """The centre of the farm area we stand in, else of the nearest one (None = no areas)."""
        zones = self._polys(self.cfg.hunt_zones)
        if not zones:
            return None
        cents = [(sum(p[0] for p in z) / len(z), sum(p[1] for p in z) / len(z), z) for z in zones]
        for cx, cy, z in cents:
            if self._in_poly(x, y, z):
                return cx, cy, True
        cx, cy, _ = min(cents, key=lambda c: (c[0] - x) ** 2 + (c[1] - y) ** 2)
        return cx, cy, False

    def _nearest_hostile(self, max_dist: float | None = None, ignore_farm: bool = False,
                         ignore_blacklist: bool = False, ignore_exclude: bool = False,
                         geo_check: bool = True, want: int = 1):
        """Nearest live hostile on the radar. ignore_farm lets DEFEND hit a mob just outside the
        farm circle; ignore_blacklist lets DEFEND re-target a mob we recently gave up on if it's
        now attacking us (a real attacker outranks a 'stuck' blacklist); ignore_exclude lets DEFEND
        fight an EXCLUDED mob (raid boss / chest / user list) that has aggro on us -- we never SEEK
        excluded mobs, but if one is already hitting us we must not stand there ignoring it.
        want > 1 returns a LIST of up to `want` reachable candidates, nearest first, all of the
        same priority rank -- the co-pilot's weighted target pick chooses among them."""
        radar = self._radar
        if radar is None:
            return None
        cfg = self.cfg
        tnow = time.monotonic()
        recent = getattr(self, "_recent_kills", None)
        if recent is None:
            recent = self._recent_kills = {}
        if len(recent) > 64:
            recent = self._recent_kills = {o: t for o, t in recent.items() if tnow - t < 30.0}
        ax, ay = self._anchor if self._anchor else (0, 0)
        # CHAMPIONS are skipped only when SEEKING: every defend / protect / summon-defend search
        # passes ignore_farm=True, and a champion already hitting us must be fought back
        skip_champ = cfg.skip_champions and not ignore_farm
        # PATROL: mobs BEHIND us (relative to the point we are walking to) are left for the way back
        # unless they are close -- the circle travels with us, and a mob 500 units behind turned
        # the character round mid-leg, 22 times in 15 minutes (2026-10-23). A mob on us is defend's.
        ahead = None
        if not ignore_farm and self._patrolling() and self._anchor is not None:
            wx, wy = self._anchor
            ux, uy = wx - radar.x, wy - radar.y
            ul = (ux * ux + uy * uy) ** 0.5
            if ul > self.PATROL_ARRIVE:
                ahead = (ux / ul, uy / ul)
        zones, avoid = self._polys(cfg.hunt_zones), self._polys(cfg.avoid_zones)
        cands = []                      # (distance, blip) that pass every CHEAP filter
        for b in radar.blips:
            if not b.hostile or b.dead or (not ignore_blacklist and b.obj in self._blacklist):
                continue
            if skip_champ and self._is_champion(b):
                continue
            if ahead is not None:
                bx, by = b.x - radar.x, b.y - radar.y
                if bx * ahead[0] + by * ahead[1] < -self.PATROL_BEHIND and (bx * bx + by * by) > self.PATROL_NEAR ** 2:
                    continue
            if cfg.beast_farm and not ignore_farm and beastfarm.is_beast(b.type_id) and not self._beast_target_ok(b):
                continue                                  # fed, not hunted -- and never someone else's
            if b.obj in recent and tnow - recent[b.obj] < 30.0:
                continue                                  # our own fresh corpse (respawn takes longer)
            # Exclude BEFORE selecting -- the blip already carries the npc id (type_id), so acquisition
            # never even targets a raid boss / chest / user-excluded mob. Kills the old "grab for 0.5s,
            # then drop after the post-select check" thrash and the accidental raid-boss engage. DEFEND
            # passes ignore_exclude=True: if an excluded mob already has aggro on us we still turn and
            # fight it rather than let it whittle us down while we ignore it.
            if not ignore_exclude and self._is_excluded(b.type_id):
                continue
            d = radar.dist(b)
            # a drawn farm area IS the hunting limit: with this range on top, mobs across a big area
            # were left alone while the bot stood in its middle. DEFEND keeps the range.
            if (d > cfg.max_range and (ignore_farm or not zones)) or (max_dist is not None and d > max_dist):
                continue
            if cfg.max_z_diff:
                zd = radar.zdist(b)
                if zd is not None and zd > cfg.max_z_diff:
                    continue
            if not ignore_farm and (zones or avoid):
                # DRAWN AREAS (the Map tab) replace the farm circle: only inside a farm area, never
                # inside an avoid area. A mob already on us is DEFEND's (ignore_farm) wherever it is.
                if not self._zone_ok(b.x, b.y, zones, avoid):
                    continue
            elif not ignore_farm and self._radius() and self._anchor is not None:
                # PATROL: the farm circle travels WITH us -- we fight what we meet along the route,
                # not only what sits around the (possibly far-off) next waypoint.
                cx, cy = (radar.x, radar.y) if self._patrolling() else (ax, ay)
                if ((b.x - cx) ** 2 + (b.y - cy) ** 2) ** 0.5 > self._radius():
                    continue
            cands.append((d, b))
        # PRIORITY: every listed npc id is ONE rank -- the NEAREST priority mob first, whichever of
        # them it is; unlisted mobs only when no priority one is reachable. (List order used to be
        # the rank: the bot ran across the map for the first id and walked past the second one
        # standing next to it, 2026-10-09.)
        prio = cfg.priority_npc_ids
        if prio:
            listed = set(prio)
            cands = [((0 if b.type_id in listed else 1, d), b) for d, b in cands]
        # Geodata gate LAST and nearest-FIRST: it can fall back to an A* search (hundreds of ms),
        # so it runs on the nearest candidates only, in order, and stops at the first that is
        # actually walkable. A mob we can't reach (wall / other room / other floor) is skipped so we
        # never target it and stand there stuck.
        use_geo = geo_check and getattr(self, "_geo", None) is not None
        picked, first_rank = [], None
        for key, b in sorted(cands, key=lambda t: t[0]):
            if use_geo:
                v = self._geo_reachable(b)
                if v is not True:                     # False = unreachable; None = not decided yet
                    continue
            if want <= 1:
                return b
            rank = key[0] if prio else 0
            if first_rank is None:
                first_rank = rank
            elif rank != first_rank:
                break                                 # never mix priority ranks in one choice
            picked.append(b)
            if len(picked) >= want:
                break
        if want <= 1:
            return None
        return picked

    CLOSER_EVERY = 1.0         # how often a run looks again; a pick can cost an A* search
    CLOSER_MARGIN = 150.0      # nearer by at least this: two mobs at much the same distance must not
                               # turn the character back and forth
    CLOSER_MIN_RUN = 300.0     # the rest of a shorter run is not worth a change of mind

    def _closer_target(self, s: Snapshot, now: float, casting: bool, under_fire: bool):
        """A nearer mob than the one we are running to, or None. "Strictly the nearest" holds at the
        moment of the pick, and a long run then goes straight past what has come along since (895
        units to an Ursus Cub past a Frost Yeti at 374, 2026-11-04). Only a run the hunt itself chose,
        with the target untouched: a mob we started on, or that started on us, is finished first."""
        cfg, radar = self.cfg, self._radar
        if (not cfg.strict_nearest or radar is None or self._engaged_obj != self._seek_obj
                or now < self._closer_at or casting or under_fire):
            return None
        self._closer_at = now + self.CLOSER_EVERY
        cur = self._blip(self._engaged_obj)
        if cur is None or not s.target_max_hp or s.target_cur_hp < s.target_max_hp:
            return None
        d = radar.dist(cur)
        # a caster inside its reach is not running: it is about to cast at this mob
        if d < (self.CLOSER_MIN_RUN if cfg.use_melee else max(self.CLOSER_MIN_RUN, self._cast_reach_now())):
            return None
        alt = self._nearest_hostile(max_dist=d - self.CLOSER_MARGIN)
        if alt is None:
            return None
        prio = cfg.priority_npc_ids
        if prio and cur.type_id in prio and alt.type_id not in prio:
            return None                               # the list outranks distance, as at the pick
        return alt

    FAR_SEEK_PROGRESS = 100.0  # closer by this much counts as getting there
    FAR_SEEK_GIVEUP_S = 8.0    # no such progress for this long: something is in the way

    def _seek_far_mob(self, now: float) -> bool:
        """Nothing is targetable, yet the farm area may still hold mobs: the reachability check is
        bounded, and a far one fails it on the search limit alone. Walk at the nearest instead of
        standing in the middle; once near, the normal pick takes it. One that really is walled off
        stops the progress and is given up. True = we are on it, nothing else to do this tick."""
        radar = self._radar
        mob = self._nearest_hostile(geo_check=False)
        if mob is None:
            self._far_seek = None
            return False
        d = radar.dist(mob)
        st = self._far_seek
        if st is None or st[0] != mob.obj:
            st = self._far_seek = [mob.obj, d, now]
        elif d < st[1] - self.FAR_SEEK_PROGRESS:
            st[1], st[2] = d, now
        elif now - st[2] > self.FAR_SEEK_GIVEUP_S:
            log.info("farm area: no way to obj %d (npc %d, %.0f away) -- leaving it", mob.obj, mob.type_id, d)
            self._give_up(mob.obj, now, base=60.0)
            self._far_seek = None
            return True
        self.state = "seek"
        if self._walk_due(now):
            self._walk_toward(mob.x, mob.y)
            self._last_move = now
            self._last_move_pos = self._pos
            log.debug("farm area: walking to obj %d, %.0f away", mob.obj, d)
        self._wait(0.6)
        return True

    def _pick_target(self):
        # SUMMONER: cap engage range so the summon never sprints off to a mob we can't walk to.
        cfg = self.cfg
        md = cfg.follow_engage_range if (cfg.follow_summon and cfg.follow_engage_range) else None
        # WHAT IS ALREADY FIGHTING US comes first: a mob that hit me or the summon in the last few
        # seconds (the DLL's aggro ring) beats any "nearest" or weighted pick -- otherwise a kill
        # was followed by a walk to a fresh mob 600-1000 units away while the one on the cat kept
        # hitting it.
        now = time.monotonic()
        # BEAST FARM: the beast we fed up to the kill stage (it is on us already -- it attacks its feeder)
        if self._beast_kill:
            kb = self._blip(self._beast_kill)
            if kb is not None and not kb.dead:
                return kb
            self._beast_kill = 0
        pet = self.frame.read_pet() if (self.summon is not None and self.summon.cfg.enabled) else None
        for who in (self._self_obj, (pet or {}).get("obj", 0)):
            atk = self._aggro_blip(who, now) if who else None
            # (the blacklist is for mobs we could not reach or hit -- one that is HITTING US is
            #  neither, and skipping it for an old ban is how a Blade of Splendor hit the nuker for
            #  11 s while it walked to a mob 954 units away, 2026-09-26)
            if atk is not None and (cfg.defend_excluded or not self._is_excluded(atk.type_id)):
                return atk
        # NEXT: a mob RUNNING AT US -- a social one that joined in when we hit its neighbour. It is
        # the next target the moment the current one dies, ahead of any idle mob that is nearer.
        for b in self._chasers(now):
            if cfg.defend_excluded or not self._is_excluded(b.type_id):
                log.info("next target: obj %d (npc %d) is running at me, %.0f away", b.obj, b.type_id,
                         self._radar.dist(b))
                return b
        cp = self.copilot
        if cp is None or cp.paranoia.target_temperature <= 0 or self._radar is None or cfg.strict_nearest:
            return self._nearest_hostile(max_dist=md)
        # Co-pilot: weighted toward 'close' but not ALWAYS the closest -- "always the nearest mob"
        # is one of the most common bot fingerprints. Candidates share the top priority rank.
        cands = self._nearest_hostile(max_dist=md, want=4)
        if not cands:
            return None
        return pick_target(cands, (self._radar.x, self._radar.y), cp.paranoia.target_temperature)

    # --- beast farm -------------------------------------------------------

    def _beast_target_ok(self, b) -> bool:
        """May the hunt pick this feedable beast? Only one WE grew to the kill stage."""
        st = beastfarm.stage_of(b.type_id)
        return st is not None and b.obj in self._beast_mine and st[1] >= self._beast_kill_stage()

    def _beast_kill_stage(self) -> int:
        return max(1, min(beastfarm.FINAL_STAGE, int(self.cfg.beast_kill_stage or beastfarm.FINAL_STAGE)))

    def _beast_spice(self, line, now: float) -> int:
        """The spice for a beast of `line` (None = young). 'auto' feeds the young one whichever
        spice the bag holds more of; a grown one always eats its own line's spice."""
        pref = (self.cfg.beast_spice or "auto").lower()
        if line is None and pref == "auto":
            bag = self._bag_counts(now)
            pref = "crystal" if bag.get(beastfarm.CRYSTAL_SPICE, 0) > bag.get(beastfarm.GOLDEN_SPICE, 0) else "golden"
        return beastfarm.spice_for(line, pref)

    def _beast_have_spice(self, item_id: int, now: float) -> bool:
        """False only when the bag is KNOWN and holds none of it. (MythicLand sends the bag at login
        only, so the count never shrinks -- running out mid-session shows as beasts that stop growing.)"""
        bag = self._bag_counts(now)
        return not bag or bag.get(item_id, 0) > 0

    def _beast_track(self, now: float) -> None:
        """When each beast first showed up: a growth replaces the beast with a NEW object, so 'new
        since the old one vanished' is how the grown form is told from a stranger's beast."""
        radar = self._radar
        if radar is None:
            return
        seen = self._beast_first_seen
        here = set()
        for b in radar.blips:
            if beastfarm.is_beast(b.type_id) or b.type_id in beastfarm.TAMED:
                here.add(b.obj)
                seen.setdefault(b.obj, now)
        if len(seen) > 256:
            self._beast_first_seen = {o: t for o, t in seen.items() if o in here}

    def _beast_continue(self, s: Snapshot, now: float, casting: bool) -> bool:
        """Keep feeding the beast we started on: follow it through each growth, feed it its
        spice, hand it to the hunt at the kill stage. Runs ABOVE defend: the grown beast hits us
        (it attacks its feeder) and must be fed, not fought, until it is big enough."""
        bt = self._beast
        if bt is None or self._radar is None:
            return False
        cfg = self.cfg
        b = self._blip(bt["obj"])
        if b is None or b.dead:
            if b is not None and b.dead:
                log.info("beast farm: the %s died before it grew (stage %d)", bt["species"], bt["stage"])
                self._beast = None
                return False
            # GONE -- grown (a new object at the same spot), tamed, or out of sight
            bt.setdefault("lost_at", now)
            lost = bt["lost_at"]
            near = []
            for nb in self._radar.blips:
                if nb.dead or self._beast_first_seen.get(nb.obj, 0) < lost - 2.0:
                    continue                                      # was there before ours vanished
                if ((nb.x - bt["x"]) ** 2 + (nb.y - bt["y"]) ** 2) ** 0.5 > 500:
                    continue
                st = beastfarm.stage_of(nb.type_id)
                if nb.type_id in beastfarm.TAMED:
                    log.info("beast farm: the %s was TAMED (npc %d) -- it follows you now", bt["species"], nb.type_id)
                    self._beast = None
                    return False
                if st is not None and st[0] == bt["species"] and st[1] > bt["stage"]:
                    near.append((((nb.x - bt["x"]) ** 2 + (nb.y - bt["y"]) ** 2), nb, st))
            if near:
                _, nb, st = min(near, key=lambda t: t[0])
                self._beast_mine.add(nb.obj)
                log.info("beast farm: the %s grew -- stage %d (npc %d) after %d spice", bt["species"], st[1],
                         nb.type_id, bt["feeds"])
                if st[1] >= self._beast_kill_stage():
                    self._beast = None
                    self._beast_kill = nb.obj                     # the hunt takes it from here
                    return False
                self._beast = {"obj": nb.obj, "species": st[0], "stage": st[1], "line": st[2], "x": nb.x, "y": nb.y,
                               "feeds": 0, "next": now + 0.8, "spice": self._beast_spice(st[2], now), "switched": False}
                return self._beast_feed(s, now, casting)
            if now - lost > 4.0:
                log.info("beast farm: lost sight of the %s (stage %d)", bt["species"], bt["stage"])
                self._beast = None
                return False
            self.state = "beast"
            self._wait(0.2)
            return True
        bt["x"], bt["y"] = b.x, b.y
        bt.pop("lost_at", None)
        return self._beast_feed(s, now, casting)

    BEAST_FEED_NEAR = 150.0    # spice only from this close; farther, the bot walks up first

    def _beast_feed(self, s: Snapshot, now: float, casting: bool) -> bool:
        bt = self._beast
        cfg = self.cfg
        self.state = "beast"
        if s.target_obj != bt["obj"]:
            if casting:
                self._wait(0.2)
                return True
            self.frame.target_object(bt["obj"])
            self._wait(0.3)
            return True
        # WALK UP FIRST: a spice used from afar is spent while the character is still running, and
        # four of them made a young beast 650-930 away "not growing" -- skipped for 2 minutes, the
        # bot back in the middle of the area -- while the near ones grew (2026-11-08)
        b, radar = self._blip(bt["obj"]), self._radar
        if b is not None and radar is not None and radar.dist(b) > self.BEAST_FEED_NEAR:
            d = radar.dist(b)
            ap = bt.get("approach")
            if ap is None or d < ap[0] - self.FAR_SEEK_PROGRESS:
                bt["approach"] = [d, now]
            elif now - ap[1] > self.FAR_SEEK_GIVEUP_S:
                log.info("beast farm: no way to the %s (%.0f away) -- leaving it", bt["species"], d)
                self._beast_skip[bt["obj"]] = now + 120.0
                self._beast = None
                return False
            if self._walk_due(now):
                self._walk_toward(b.x, b.y, stop_short=self.BEAST_FEED_NEAR * 0.5)
                self._last_move = now
                self._last_move_pos = self._pos
            self._wait(0.3)
            return True
        bt.pop("approach", None)
        if casting or now < bt["next"]:
            self._wait(0.2)
            return True
        # NOT GROWING: a later stage grows on a chance, so a few spices are normal; a dozen means the
        # wrong spice for this line (switch once) -- or none left
        if bt["feeds"] >= 12 and not bt["switched"] and bt["stage"] > 0:
            bt["switched"] = True
            bt["spice"] = beastfarm.other_spice(bt["spice"])
            bt["feeds"] = 0
            log.info("beast farm: the %s did not grow on 12 spice -- trying %s", bt["species"],
                     names.item_name(bt["spice"]) or bt["spice"])
        elif bt["feeds"] >= (4 if bt["stage"] == 0 else 12):
            log.info("beast farm: the %s (stage %d) did not grow on %d spice -- %s", bt["species"], bt["stage"],
                     bt["feeds"], "leaving it for 2 minutes" if bt["stage"] == 0 else "leaving it to the hunt")
            if bt["stage"] == 0:
                self._beast_skip[bt["obj"]] = now + 120.0
            else:
                self._beast_kill = bt["obj"]                      # it is ours and on us: kill it as it is
            self._beast = None
            return False
        if not self._beast_have_spice(bt["spice"], now):
            other = beastfarm.other_spice(bt["spice"])
            if bt["stage"] == 0 and self._beast_have_spice(other, now):
                bt["spice"] = other
            else:
                log.warning("beast farm: no %s in the bag", names.item_name(bt["spice"]) or bt["spice"])
                self._beast = None
                return False
        self.frame.use_item(bt["spice"], names.item_name(bt["spice"]) or "")
        self.frame.hold_cast(1.0)
        bt["feeds"] += 1
        bt["next"] = now + max(1.0, float(cfg.beast_feed_every or 2.5))
        if self.copilot is not None:
            self.copilot.log.log("beast_feed", target_id=bt["obj"], stage=bt["stage"], item_id=bt["spice"])
        self._wait(0.3)
        return True

    def _beast_start(self, s: Snapshot, now: float, casting: bool) -> bool:
        """Nothing being fed: start on the nearest young beast (always unclaimed -- a fed one grows at
        once). Below loot / sweep: those finish first."""
        if self._beast is not None or self._radar is None or casting:
            return False
        cfg = self.cfg
        if self._beast_skip:
            self._beast_skip = {o: u for o, u in self._beast_skip.items() if u > now}
        radar = self._radar
        # the same limits as the hunt (_nearest_hostile): drawn areas replace the range and the farm
        # circle. This pick once knew only those two, and fed beasts 2,000+ away -- outside the farm
        # area and across avoid areas -- while the walk back into the area never came (2026-11-08).
        zones, avoid = self._polys(cfg.hunt_zones), self._polys(cfg.avoid_zones)
        best, bd = None, float("inf")
        for b in radar.blips:
            st = beastfarm.stage_of(b.type_id)
            if st is None or st[1] != 0 or b.dead or b.obj in self._beast_skip or b.obj in self._blacklist:
                continue
            d = radar.dist(b)
            if d > cfg.max_range and not zones:
                continue
            if zones or avoid:
                if not self._zone_ok(b.x, b.y, zones, avoid):
                    continue
            elif self._radius() and self._anchor is not None:
                cx, cy = (radar.x, radar.y) if self._patrolling() else self._anchor
                if ((b.x - cx) ** 2 + (b.y - cy) ** 2) ** 0.5 > self._radius():
                    continue
            if d < bd:
                best, bd = b, d
        if best is None:
            return False
        return self._beast_begin(s, best, bd, now, casting, "")

    def _beast_begin(self, s: Snapshot, b, d: float, now: float, casting: bool, why: str) -> bool:
        """Start feeding the young beast `b`. False (nothing started) when the bag holds no spice."""
        spice = self._beast_spice(None, now)
        if not self._beast_have_spice(spice, now) and not self._beast_have_spice(beastfarm.other_spice(spice), now):
            if not self._beast_nospice_logged:
                self._beast_nospice_logged = True
                log.warning("beast farm: no Golden or Crystal Spice in the bag -- beasts are left alone")
            return False
        st = beastfarm.stage_of(b.type_id)
        self._beast_mine.add(b.obj)
        self._beast = {"obj": b.obj, "species": st[0], "stage": 0, "line": None, "x": b.x, "y": b.y,
                       "feeds": 0, "next": now, "spice": spice, "switched": False}
        log.info("beast farm: feeding a young %s (obj %d, %.0f away%s) with %s", st[0], b.obj, d, why,
                 names.item_name(spice) or spice)
        return self._beast_feed(s, now, casting)

    def _beast_feedable(self, b, now: float) -> bool:
        """A young beast we would feed rather than fight, even while it hits us: young ones attack on
        their own, and DEFEND killed three of them in five minutes (2026-11-08). Not one that already
        failed to grow, and not with no spice left -- then it is fought like any mob on us."""
        if not self.cfg.beast_farm or b is None or b.dead or b.obj in self._beast_skip:
            return False
        st = beastfarm.stage_of(b.type_id)
        if st is None or st[1] != 0:
            return False
        spice = self._beast_spice(None, now)
        return self._beast_have_spice(spice, now) or self._beast_have_spice(beastfarm.other_spice(spice), now)

    def _beast_attacker(self, s: Snapshot, now: float, casting: bool, engaged_alive: bool) -> bool:
        """A young beast hitting us, or running at us, is fed instead of fought -- once we are free: a
        fight in progress is finished first, and our own grown beast waiting for the kill goes first
        (feeding beside it would leave a final form hitting us through three growths)."""
        if self._beast is not None or engaged_alive or self._radar is None:
            return False
        kb = self._blip(self._beast_kill) if self._beast_kill else None
        if kb is not None and not kb.dead:            # (the id stays set until the next pick clears it)
            return False
        if self._beast_skip:
            self._beast_skip = {o: u for o, u in self._beast_skip.items() if u > now}
        cands = []
        for a in self._attackers_of(self._self_obj, now) if self._self_obj else ():
            b = self._blip(a)
            if b is not None and a not in self._recent_kills and self._beast_feedable(b, now):
                cands.append(b)
        cands += [b for b in self._chasers(now) if self._beast_feedable(b, now)]
        if not cands:
            return False
        b = min(cands, key=self._radar.dist)
        return self._beast_begin(s, b, self._radar.dist(b), now, casting, ", it is on me")

    def _count_hostiles(self, dist: int) -> int:
        """Live hostiles within `dist` of us. Fixed: the previous build stubbed this to 0,
        which silently disabled add-detection (#14 'monster on me does nothing')."""
        radar = self._radar
        if radar is None:
            return 0
        beasts = self.cfg.beast_farm                  # a young / someone else's beast is no danger
        return sum(1 for b in radar.blips if b.hostile and not b.dead and radar.dist(b) <= dist
                   and not (beasts and beastfarm.is_beast(b.type_id) and not self._beast_target_ok(b)))

    def _begin_engage(self, blip, now: float) -> None:
        """Adopt `blip` as the mob we're fighting and reset all per-target progress state."""
        self._engaged_obj = blip.obj
        self._engaged_since = now
        self._engaged_hp = 1 << 30
        self._active_at = now
        self._summon_mob_dist = 1e9        # re-baseline: let the summon close on the new mob afresh
        self._summon_progress_at = now
        self._summon_hp = 1 << 30          # re-baseline the summon-HP-drop = live-fight signal
        self._approach_since = now
        self._approach_mindist = 1e9
        self._approach_progress_at = now
        self._last_move_pos = None        # force a fresh approach move for the new target
        # ... and the previous LEG is over: _walk_due() otherwise kept 'on the leg, still going'
        # for the old destination and the approach to the new mob waited out its ETA
        self._move_eta = 0.0
        self._move_from = self._move_dest = None
        if self._sitting:
            # a fight that starts from anywhere (summon-defend, protect, an interrupt) stands us
            # up: seated, the server refuses every skill and attack (only the rest step used to)
            self._want_sit(False, time.monotonic())
            log.info("rest: standing up -- a fight is starting")
        self._gone_fails = 0
        self._pick_fails = 0
        self._los_fails = 0
        self._refused_n = 0
        self._cast_verdict = None
        self._unconfirmed_at = 0.0
        # Spoil is armed for a new mob UNLESS a Spoil Festival (or an earlier Spoil) already covered
        # it: a pull of five dies one by one, and the bot used to spoil each survivor again --
        # a wasted festival on mobs that were spoiled already, every time.
        for o, ts in list(self._spoiled_objs.items()):
            if now - ts > 300:
                del self._spoiled_objs[o]
        for o, ts in list(self._spoil_confirmed.items()):
            if now - ts > 300:
                del self._spoil_confirmed[o]
        self._spoiled = blip.obj in self._spoiled_objs
        lo, hi = (list(self.cfg.hand_delay) + [0.0, 0.0])[:2]
        self._act_after = now + random.uniform(float(lo), float(hi))   # click the mob, THEN reach for a key
        self._atk_sent_for = 0
        self._debuffs_left = [k for k in self.cfg.debuff_keys if k.enabled]
        self._buff_pending = None          # a between-fights buff we had retargeted for is off now
        self._fish_faced = False           # fishing: we turn to the mob -> re-face the water after
        cp = self.copilot
        if cp is not None:
            dist = round(self._radar.dist(blip)) if self._radar is not None else None
            cp.log.log("target_pick", target_id=blip.obj, mob_id=blip.type_id, mob_name=blip.name,
                       dist=dist, state=self.state)
            cp.log.log("attack_start", target_id=blip.obj)

    def _engaged_died(self, s: Snapshot) -> bool:
        """Did the mob WE were fighting die? Robust to the client stealing target focus:
        we look at our own engaged object on the radar, not at whatever is selected now."""
        obj = self._engaged_obj
        if not obj:
            return False
        if s.target_obj == obj and s.target_dead:
            return True                       # fast path: still selected, HP 0
        b = self._blip(obj)
        if b is not None:
            return b.dead                     # on radar, flagged dead (set from the Die packet)
        # Blip gone from the radar: do NOT guess it died. When mobs are packed, a LIVE low-HP mob
        # blinks out of the nearest-64 list, and the old 'gone + low HP = dead' guess made us drop a
        # mob we were killing and never return to it. If it really died, its blip goes dead (above)
        # or the client shows target_dead; if it just left the radar, the stuck check handles it.
        return False

    # --- the decision loop ----------------------------------------------

    def tick(self) -> None:
        cfg = self.cfg
        # At most ONE A* search per tick for target acquisition (see _geo_reachable). A first look at a
        # room with a dozen walled-off mobs cost 1,054 ms in a single tick -- a stutter on a 2-core
        # box, with the console starved of the GIL meanwhile. Spread over ticks it is <=150 ms each.
        self._astar_budget = 1
        self._watch_revive()
        # CO-PILOT, before anything else and whether or not the farm is enabled:
        #   sense  -- pump the frame into the bus (position, players, mobs, whispers, death);
        #   speak  -- one queued whisper reply uses this tick's command slot (the brain owns it);
        #   hold   -- while the human has taken over (pause switch), do NOTHING: no reset of the
        #             anchor / engagement, so RESUME continues exactly where it stopped.
        cp = self.copilot
        if cp is not None and getattr(cp.detector, "team_fn", None) is None:
            cp.detector.team_fn = self._is_teammate
        if cp is not None:
            cp.pickup_ids = self.cfg.pickup_msg_ids
            cp.alerts.farming = cfg.enabled              # (a pause keeps this on: that is when alerts matter)
            cp.pump()
            if cp.flush_outbox():
                self._wait(0.3)
                return
        if cp is not None and cp.ctl.is_paused() and cfg.enabled:
            # Handed over to the human -- but a DEAD character is still handled (village / stop / log
            # off): with pause_on_death the co-pilot paused before the death handler ever ran, and the
            # character lay there (or stood in town) for hours. "hold" = the human decides.
            sp = self.frame.read()
            if sp.max_hp and sp.cur_hp <= 0:
                # a party member's resurrection is answered while we lie here paused
                if self.party is not None:
                    self.party.maybe_accept(time.monotonic())
                if cfg.on_death != "hold":
                    self._dead_hold(sp)
                return
            # RESURRECTED by the party: the pause was the death's own, so the farm goes on
            rv = getattr(self.party, "revived_at", 0.0) if self.party is not None else 0.0
            if (rv and time.monotonic() - rv < 120.0 and sp.max_hp and sp.cur_hp > 0
                    and (cp.ctl.paused_reason or "").endswith("death")):
                self.party.revived_at = 0.0
                log.info("resurrected by the party -- resuming")
                cp.ctl.resume("revived")
                return
            self.state = "paused"
            return
        if not cfg.enabled:
            if self._leave_at and time.monotonic() >= self._leave_at:
                self._leave_at = 0.0
                if cp is not None:
                    cp.detector.expect_jump(60.0)     # leaving the world moves us: not a GM teleport
                if cfg.after_stop == "logout":
                    log.warning("after the automatic stop: LOGGING OUT")
                    self.frame.logout()
                elif cfg.after_stop == "restart":
                    log.warning("after the automatic stop: leaving to the character-select screen")
                    self.frame.restart()
            self._hold_until = 0.0   # STOP ends an afk break too
            self._anchor = None      # re-anchor on the next START
            self._engaged_obj = 0    # ... and a fresh fight: a mob engaged before STOP carried its
                                     # stale approach clock over ("not closing for 0.0s" on START)
            self._run_since = None
            self._break_phase = ""
            self._break_next_at = 0.0
            self._fish_shot_on = False
            # STOP forgets the fishing spot too: START fishes from wherever you stand now, and the
            # minigame restarts clean (the old spot kept pulling the character back after a move)
            self._fish_spot = self._fish_water = None
            self._fish_faced = True
            self._fish_back_t0 = 0.0
            self._fish_phase = "idle"
            self._fish_fails = 0
            return
        if self._run_since is None:
            self._run_since = time.monotonic()
            self._break_next_at = (self._run_since + cfg.break_every_min * 60.0) if cfg.break_every_min else 0.0
            self._break_sched_min = cfg.break_every_min
        if self._break_step(time.monotonic()):
            return
        # RHYTHM BREAK (co-pilot): stand still for a while, like a person who walked away. Started
        # below when nothing is going on; STOP cancels it (above). The frame pump keeps running.
        if self._hold_until:
            interrupted = False
            if time.monotonic() < self._hold_until:
                # a break is not a coma: something hitting us ends it at once (defend runs below)
                sh = self.frame.read()
                hit = self._last_vit is not None and sh.max_hp and sh.cur_hp + sh.cur_cp < self._last_vit
                rr = self.frame.read_radar()           # ... or a mob right ON us (melee reach), before it hits
                close = rr is not None and any(b.hostile and not b.dead and rr.dist(b) <= self.AFK_WAKE_RADIUS
                                               for b in rr.blips)
                if hit or close:
                    interrupted = True
                else:
                    self.state = "afk"
                    return
            self._hold_until = 0.0
            log.info("rhythm: break %s, farming continues", "interrupted -- a mob is on us" if interrupted else "over")
            if cp is not None:
                cp.bus.publish("break_end", interrupted=interrupted)

        # Summon subsystem gets first refusal on the tick, BEFORE the player's pace gate below,
        # so a servitor still tanks/heals/rebuffs while the player is mid-cooldown. It self-limits
        # via its own `period` and only consumes the tick when something is actually due; when
        # disabled or nothing is due it yields and the player's turn proceeds unchanged.
        rod_out = cfg.mode == "fish" and self._fish_phase in ("cast", "combat")
        # Survival budget: after care_max_streak consecutive survival actions the ladder MUST get a
        # turn, or a low HP that the heals can't outpace starves targeting forever (see FarmConfig).
        care_ok = not cfg.care_max_streak or self._care_streak < cfg.care_max_streak
        if self.summon is not None:
            if self.summon.maybe_act(time.monotonic(), player_casts_ok=not rod_out, heal_ok=care_ok):
                if self.summon.last_kind == "heal":
                    self._care_streak += 1
                    if self.copilot is not None:
                        self.copilot.log.log("heal", who="summon")   # summon heals have a cadence too
                elif self.summon.last_kind == "pet":        # an attack order IS the fight getting its turn
                    self._care_streak = 0
                return
            blocked = getattr(self.summon, "blocked_cast", "")
            # The controller needs a PLAYER cast (resummon / heal / a buff) but the rod is out and the
            # server rejects every other cast while fishing -> pull the rod in first (casting Fishing
            # again ends it); the controller casts on its next turn and the rod goes back out after.
            # A buff only interrupts the bite wait, never a fish that is already on.
            if rod_out and (blocked in ("resummon", "heal") or (blocked == "buff" and self._fish_phase == "cast")):
                self._stop_rod("summon needs a %s" % blocked)
                return

        # Capture the farm anchor the first tick after START: our own position normally, or -- when
        # patrolling -- the NEAREST waypoint, so the route is joined at the closest point instead of
        # always restarting from the top of the list.
        if self._anchor is None and cfg.patrol and len(cfg.waypoints) > 1:
            # A route saved at ANOTHER spot must not drag us there: 2026-10-27 the user drew a new
            # farm area in another part of the swamp, the 13 old patrol points (7-10k away, off the
            # map) stayed in the profile, and the bot skipped from one unreachable point to the next.
            r = self.frame.read_radar()
            if r is not None and (r.x or r.y):
                why = self._patrol_stale(r.x, r.y)
                if why and why != self._patrol_off:
                    log.warning("patrol: ignoring the %d saved patrol points -- %s. Farming the spot "
                                "instead; clear or redraw them on the Map tab", len(cfg.waypoints), why)
                self._patrol_off = why
        if self._radius() and self._anchor is None:
            r = self.frame.read_radar()
            if r is not None and (r.x or r.y):
                if self._patrolling():
                    near = min(range(len(cfg.waypoints)),
                               key=lambda i: (lambda p: 1e18 if p is None else
                                              (p[0] - r.x) ** 2 + (p[1] - r.y) ** 2)(self._waypoint(i)))
                    self._wp = near
                    self._anchor = self._waypoint(near) or (r.x, r.y)
                    log.info("patrol: %d waypoints, joining at #%d (%d, %d), radius %d",
                             len(cfg.waypoints), near + 1, self._anchor[0], self._anchor[1], self._radius())
                else:
                    self._anchor = (r.x, r.y)
                    log.info("farm anchor set at (%d, %d), range %d", r.x, r.y, self._radius())
        if time.monotonic() < self._next:
            return
        s = self.frame.read()
        if s.max_hp == 0:
            return  # vitals not populated yet

        now = time.monotonic()
        self._radar = self.frame.read_radar()          # ONE radar read, shared by every helper
        if cfg.enabled and cfg.mode == "farm":
            self.spots.sample(self._radar, now)        # where the monsters are, for Map 'suggest'
        self._buffs_tick = None                        # buff list, read at most once per tick
        self._blacklist = {o: t for o, t in getattr(self, "_blacklist", {}).items() if t > now}

        # SUMMONER: watch the summon's HP for a DROP = it's being hit right now. Used below so we don't
        # sit in post-kill loot-grace while the summon is a punching bag -- we acquire the attacker fast
        # instead, and the summon (which attacks our target) gets redirected onto it.
        # AGGRO: who hit / cast on us and on the summon since last tick (DLL ring; None on an old DLL)
        self._pump_aggro(now)
        self._pump_sys(now)
        # a sit/stand press waiting for the previous one to finish animating: nothing else can act
        # meanwhile anyway (seated, the server refuses every move and cast)
        if self._sit_sync(now):
            self._wait(0.3)
            return
        # OBJECT IDS ARE REUSED on this server: a respawn gets the id of the mob killed minutes ago.
        # Every per-object memory (spoiled, swept, recently killed) must die with the object: a
        # dead blip spends its record, a live blip carrying a recent kill's id IS the respawn.
        if self._radar is not None and (self._spoiled_objs or self._recent_kills or self._assist_swept):
            for b in self._radar.blips:
                if b.dead:
                    self._spoiled_objs.pop(b.obj, None)
                elif b.obj in self._recent_kills and now - self._recent_kills[b.obj] > 5.0:
                    del self._recent_kills[b.obj]
                    self._spoiled_objs.pop(b.obj, None)
                    self._assist_swept.pop(b.obj, None)
        self._summon_threat = False
        self._summon_blip = None
        if self.summon is not None and self.summon.cfg.enabled:
            pet = self.frame.read_pet()
            php = pet.get("cur_hp", 0) if pet else 0
            if php and self._summon_hp_last and php < self._summon_hp_last:
                self._summon_dmg_at = now
            if php:
                self._summon_hp_last = php
            # THREAT = its HP dropped in the last 3 s. (A "live hostile standing next to the summon"
            # test was tried too and turned every dense spot into a permanent threat -- there is
            # always a passive mob within reach of the cat -- so no drop was ever picked up.)
            # Read by the post-kill defend (5d) and the loot gate (6); proximity to the summon only
            # decides WHICH mob it is sent at.
            self._summon_blip = self._blip(pet["obj"]) if (pet and pet.get("obj")) else None
            # a recorded hit counts only from a LIVE HOSTILE (_aggro_blip): the cat's own self-buff is
            # a MagicSkillUse with caster == target == the cat, and it made the cat look 'under
            # attack' every time it recast its shield -- which blocked looting for good
            self._summon_threat = (now - self._summon_dmg_at < 3.0
                                   or bool(pet and pet.get("obj") and self._aggro_blip(pet["obj"], now) is not None))

        # track whether our COORDINATES are changing (= we're actually moving). The server updates
        # our position in bursts, but any change means we're making headway -> counts as activity, so
        # the give-up timer never fires while we're still walking to a mob.
        if self._radar is not None and (self._radar.x or self._radar.y):
            if self._pos is None:
                self._pos = (self._radar.x, self._radar.y)
            else:
                dx, dy = self._radar.x - self._pos[0], self._radar.y - self._pos[1]
                if dx * dx + dy * dy > 30 * 30:        # coordinates changed -> we moved
                    if self._last_move_pos is not None and self._last_move:
                        # a leg just completed: its length / time since we issued it = our run speed
                        # (used to time the next leg so a re-issue never lands mid-run)
                        lx, ly = self._last_move_pos
                        leg = ((self._radar.x - lx) ** 2 + (self._radar.y - ly) ** 2) ** 0.5
                        dt = now - self._last_move
                        if leg > 150 and 0.8 < dt < 30:
                            self._run_speed = min(320.0, max(60.0, 0.7 * self._run_speed + 0.3 * leg / dt))
                    self._pos = (self._radar.x, self._radar.y)
                    self._active_at = now              # moving is activity -> not stuck
                    self._pos_changed_at = now
                    self._trace("step", x=int(self._radar.x), y=int(self._radar.y), state=self.state)
                    if cp is not None and self._engaged_obj:
                        # each server move order refreshes our position: the legs of an approach
                        # walk, so the session log shows whether we walked in long runs or inched
                        cp.log.log("step", d=int((dx * dx + dy * dy) ** 0.5), state=self.state)

        if cfg.rest_mp_at and s.max_mp:
            self._note_mp_band(s.cur_mp / s.max_mp)   # the MP band is watched every tick (mid-fight dips arm the wait)
        # sense: being hit (HP or CP dropped)
        vit = s.cur_hp + s.cur_cp
        if self._last_vit is not None and vit < self._last_vit:
            if cp is not None and now - self._dmg_at > cfg.combat_hold:
                # a NEW fight is starting (damage after a quiet spell): the 'aggro' mark that
                # tools/audit.py pairs with the following attack_start to measure reaction time
                atk = self._nearest_hostile(max_dist=cfg.add_range, ignore_farm=True, ignore_blacklist=True,
                                            ignore_exclude=True, geo_check=False)
                cp.log.log("aggro", target_id=(atk.obj if atk is not None else (s.target_obj or None)),
                           mob_name=(atk.name if atk is not None else None), hp=s.cur_hp)
            self._dmg_at = now
            # taking damage is activity (a fight IS happening) -- from the mob WE are fighting. Hits
            # from a DIFFERENT mob kept an out-of-range / walled target alive past the give-up for
            # 40 s while our HP drained (the buffer, 21:28). Older DLL (no ring): any damage counts.
            hitters = self._hits_on.get(self._self_obj, {}) if self._self_obj else None
            if hitters is None or not self._engaged_obj or now - hitters.get(self._engaged_obj, 0.0) < 2.5:
                self._active_at = now
        self._last_vit = vit

        # a CONFIRMED cast (the server accepted a RequestMagicSkillUse -> MagicSkillUser) is the
        # reliable 'I'm actually landing hits' signal. A cast blocked by line-of-sight is rejected
        # and never confirmed, so this stays put -> the give-up timer runs and we drop a blocked mob,
        # while a real fight (casts landing) keeps resetting it even though the target HP is laggy.
        cs = self.frame.cast_seq()
        if self._spoil_issued is not None:
            self._check_spoil_issued(cs, now)
        if cs != self._last_cast_seq:
            self._last_cast_seq = cs
            self._active_at = now
            self._refused_n = 0                      # a cast landed: the refusal streak is over
            # a confirmed cast on the engaged mob RECOVERS the auto reach (a blocked mob that never
            # answered shrank it, and 315 stayed for the rest of the session): at least this
            # distance, and 5 % back toward CAST_REACH_AUTO per cast
            if self._cast_reach and self._engaged_obj and not cfg.use_melee and not cfg.approach:
                dd = self._target_distance(self._engaged_obj)
                if dd is not None:
                    self._cast_reach = min(self.CAST_REACH_AUTO, max(self._cast_reach, dd) * 1.05)
            # A cast just CONFIRMED. If the DLL published the server's real cast time, replace the
            # fixed issue-time estimate with the EXACT remaining duration (+ a small margin for the
            # result packet / latency) so we neither retarget early (clipping the cast) nor wait too
            # long. 0 = older DLL that doesn't publish it -> keep the estimate use_skill() already set.
            ct = self.frame.cast_time_ms()
            if ct > 0:
                # The cast started when we SENT the request (the server confirms a latency later);
                # this tick may be up to a period after that. Measured from the issue, the hold ends
                # when the cast really does -- it used to overshoot by ~1 s, and the kill (processed
                # only once the hold is over) was noticed that late on every single cast.
                base = self._cast_issued_at if 0 <= now - self._cast_issued_at < 3.0 else now
                self.frame.hold_cast(max(0.05, base + ct / 1000.0 + 0.3 - now), exact=True)
            # THE SERVER'S REUSE for the skill that just confirmed: every role entry with that id is
            # not ready until it ends. Without this the bot re-issued a cooling nuke every period,
            # the server refused it, the refusal looked like 'didn't cast' and cost a 4 s pause --
            # the gaps between casts were 6-8 s on a skill with a 4 s reuse.
            self._apply_server_reuse(now)
        # A PLAYER cast in flight: on this server ANY target change (or a move) cancels it. While
        # this holds we must not defend/acquire/give-up/reassert/approach -- only survival, heal and
        # loot (which never retarget). Set by frame.use_skill() for every player cast, brain OR summon
        # controller (they share this frame), so a resummon or a nuke is equally protected. Fixes the
        # summon-recast-cancelled and cast-cancelled-on-target-change reports.
        casting = self.frame.is_casting(now)
        # 'under attack' = a real HIT on us (the aggro ring: Attack / MagicSkillUse aimed at us),
        # not any HP drop: a poison or bleed tick after the last kill of a group used to count as
        # being attacked and sent the character to the next group before sweeping or looting.
        # Older DLL (no aggro ring, self obj unknown): HP drops are all we have.
        hit_ref = self._hit_at if self._self_obj else self._dmg_at
        under_attack = now - hit_ref < cfg.combat_hold
        # A genuinely NEW attacker: damage that landed clearly AFTER our last kill. Right after a
        # kill we're still 'under_attack' from the mob we just killed (residual, within combat_hold)
        # -- that must NOT count, or defend grabs a new mob before we ever loot the drop.
        fresh_attack = under_attack and (hit_ref - self._kill_at) > 0.5
        # ... but a hit from a DIFFERENT, LIVING mob is never residual, whenever it started: the
        # killed mob is in _recent_kills and _aggro_blip skips it, so anything it returns is a
        # real attacker. (A Blade of Splendor hitting us from before the kill was ignored for 11 s.)
        living_attacker = self._aggro_blip(self._self_obj, now) if self._self_obj else None
        if under_attack and living_attacker is not None:
            fresh_attack = True

        # FOCUS-FIRE. As long as we have an engaged mob, it IS our target -- we never let defend or
        # acquire switch to a different mob mid-fight. Radar churn dropping the blip (which happens
        # when several mobs are packed close) must NOT drop the target: that thrashing between two
        # adjacent mobs is exactly what killed the character. The engaged mob is cleared ONLY by
        # death detection (step 3) or the stuck/give-up logic -- and only then can we pick another.
        engaged_alive = bool(self._engaged_obj)

        # keep the recenter timer honest: any real activity resets it
        if engaged_alive or self.state == "loot":
            self._idle_since = 0.0

        # SESSION RHYTHM (co-pilot): when nothing is going on, occasionally take an afk break of a
        # random length (uptime without gaps looks like a cron job), and now and then a few seconds'
        # micro-pause (glanced at the phone). Never mid-fight, never while something hits us, never
        # with the rod out (a fish on the line needs a reel/pump every second, and a fishing monster
        # spawning on us during a hold would go unanswered).
        if (cp is not None and not engaged_alive and not under_attack and self.state != "dead"
                and not self._rod_out()):
            if cp.rhythm.break_due():
                secs = cp.rhythm.start_break()
                self._hold_until = now + secs
                self.state = "afk"
                log.info("rhythm: taking a %.0f min break", secs / 60)
                cp.bus.publish("break_start", seconds=round(secs))
                return
            mp = cp.rhythm.micro_pause_seconds()
            if mp:
                self._next = now + mp
                cp.log.log("micro_pause", seconds=round(mp, 1))
                return

        # -1. SELF-STOP checks: session limit / level reached, and a watched player nearby. These
        #     stop the farm from the brain itself (the console's stop_on runs only while it polls).
        if self._limits(s, now) or self._player_watch(now):
            return

        # -0. HOTKEYS from the game window (assist toggle / sweep now), any mode
        self._hotkeys_pump(now)
        # -0b. a party invitation from an allowed name is accepted in any mode (the main's bot too)
        if self.party is not None and self.party.maybe_accept(now):
            self._wait(0.5)
            return

        # PARTY SUPPORT (the buffer): follow, buff, heal, recharge, cure -- no hunting of its own.
        if cfg.mode == "party":
            self._party_tick(s, now, casting)
            return

        # ASSIST: the player drives; the ladder below is the farm's. See _assist_tick.
        if cfg.mode == "assist":
            self._assist_tick(s, now, casting)
            return

        # 0. DEAD: nothing below makes sense on a corpse. Without this the ladder keeps running --
        #    _survival sees hp_ratio 0 < threshold and burns a potion every 2.5 s, and upkeep item /
        #    servitor rules keep firing. The console's stop_on=["dead"] only MITIGATES that (and only
        #    while the console is polling); the brain itself must not act while dead.
        if self._dead_hold(s):
            return

        # Steps 1-2c are SURVIVAL. Each returns after one action; `care_ok` (above) lets at most
        # care_max_streak of them run back to back, then the ladder below gets a turn even if HP is
        # still low -- that one turn is what targets the attacker / sends the summon at it. The
        # emergency items (1b) are exempt: an escape scroll at 15% must never wait.
        # 0b. CURES: a debuff we can remove (poison / bleed / wind shackle / ...) -- before potions,
        #     because poison keeps eating what the potion gives back.
        if self._cures(s, now):
            return

        # 0c. INTERRUPT a mob casting Cancel / paralysis at us or the summon (the aggro ring carries
        #     the skill id): select it NOW so the summon turns on it and a self-attacking player hits
        #     it -- damage breaks a monster's cast. Beats potions: a Cancel strips every buff.
        if self._interrupt is not None:
            caster, t0, sk = self._interrupt
            self._interrupt = None
            cb = self._blip(caster)
            if (now - t0 < 3.0 and cb is not None and cb.hostile and not cb.dead and not casting
                    and caster != self._engaged_obj and not self._is_excluded(cb.type_id)):
                log.info("interrupt: obj %d casting %s (#%d) on %s -- attacking it", caster,
                         debuffs.name_of(sk) or "?", sk, "the summon" if self._summon_blip is not None else "me")
                self._corpse_obj = 0
                self._corpse_skills_left = []
                self._begin_engage(cb, now)
                self.state = "interrupt"
                self.frame.target_object(caster)
                self._wait(0.2)
                return

        # 1. potions -- survive first
        if care_ok and self._survival(s):
            self._care_streak += 1
            return
        # 1a. a HERB OF LIFE lying near us while HP is low: free healing, worth a few steps even
        #     mid-fight (the pickup is a click on the item; the attack is re-clicked after)
        if self._herb_step(s, now):
            return

        # 1b. emergency items (escape / res scroll, special heal item) fired on a low-HP tier.
        if self._emergency_items(s, now):
            return

        # 2. heal spell when HP is low. (Flee and MP-rest were removed on purpose: there's no
        #    reliable sit-posture signal from the DLL, so client-side sitting did more harm than
        #    good -- heal + potions + the emergency-item list above are the survival kit.)
        if care_ok and casting and self.cfg.heal_keys and self._heal_pick(s, now) is not None:
            # the next one is due while the last is still casting: wait for THAT cast to end, in
            # short polls (casting over a cast is refused). Waiting is not a survival action -- the
            # streak is not spent, and the ladder below has nothing to do mid-cast anyway.
            self._wait(0.1)
            return
        if care_ok and self._heal(s):
            self._care_streak += 1
            return
        # 2-party. a PARTY MEMBER low on HP (party.heal_in_farm): our heal on them -- the select, then
        #     the cast next tick; 10a re-selects our mob after it (the summon keeps on it: a friendly
        #     selection is never an attack order)
        if care_ok and not casting and self.party is not None and self.party.heal_members(s, now):
            self._care_streak += 1
            return
        # 2a. TOGGLES: no cast time and no selection, so mid-fight is as good as any other moment.
        if care_ok and not casting and self._keep_toggles(s, now):
            self._care_streak += 1
            return
        # 2a. SELF buffs that need no selection (Rage, War Cry...) kept up MID-FIGHT: between-fights
        #     buffing waits for nothing within add_range, which in a packed spot never comes.
        if care_ok and not casting and self._combat_buff(s, now):
            self._care_streak += 1
            return

        # 2b. timed buff items (e.g. a 60-min buff that hits us AND the summon). Fired on their own
        #     interval, in or out of combat -- a long-duration buff shouldn't wait for a combat gap.
        if care_ok and self._buff_items(now):
            self._care_streak += 1
            return

        # 2c. UPKEEP behavior rules (summon self-buffs, potions, pet commands): evaluated EVERY tick,
        #     in or out of combat, so e.g. "when pet hp < 20% cast a heal" or "keep the damage shield
        #     up" fire even between fights. Skill rules (which cast on the current mob) run later, in
        #     the fight loop, where there is a target.
        if care_ok and cfg.rules and self._rules(s, now, self._RULE_UPKEEP):
            self._care_streak += 1
            return
        # the ladder gets its turn: budget refilled -- unless that turn is only the re-select of
        # our mob that our own self-heal made necessary (10a restores the streak in that case, or
        # heal / re-select / heal / re-select would alternate forever and the attack never fire)
        self._care_prev, self._care_streak = self._care_streak, 0

        # 2e. INVOCATION (a farmer's MP channel): started only with no fight and nothing near; while
        #     it runs the rest of the ladder (loot, acquire, patrol -- all of them move) waits. A hit
        #     breaks it off (keep_ok) and DEFEND below answers it; the heals above always run.
        if cfg.invocation_id:
            under = self._under_fire(now)
            quiet = (not engaged_alive and not under and not casting
                     and self._count_hostiles(cfg.add_range) == 0)
            if self._invocation_step(s, now, start_ok=quiet, keep_ok=not under):
                return

        # 2d. FISHING minigame keeps going even while a fight is on (the summon tanks the fishing
        #     monster while we reel). A player who attacks with skills himself must stop fishing
        #     first: casting Fishing again ends it (the server rejects any other cast while fishing).
        if cfg.mode == "fish" and self._fish_phase in ("cast", "combat"):
            if engaged_alive and cfg.player_attack:
                self._stop_rod("fighting back myself")
                return
            if self._fish_phase == "combat" and self._fish_react(now):
                return

        # 3. did the mob WE were fighting die? Count it, wipe per-kill loot state, and DROP the
        #     target the client auto-selected on the corpse -- that auto-select running off to a
        #     new mob (instead of looting) was the whole of #1/#24. Bookkeeping only: the next
        #     tick loots, or defends if something is now on us.
        if self._engaged_obj and self._engaged_died(s):
            # Don't cut a cast in flight: if we're mid-cast when the mob dies, WAIT for the cast to
            # finish before untargeting/looting -- untargeting cancels the animation and the bot used
            # to jump straight to pickup mid-cast. The mob stays dead, so we process it next tick.
            if casting:
                self._wait(0.2)
                return
            self.kills += 1
            log.info("kill #%d (obj %d)", self.kills, self._engaged_obj)
            corpse = self._engaged_obj
            cb = self._blip(corpse)
            if cb is not None:
                self.spots.kill(cb.x, cb.y)            # where farming WORKS, for Map 'suggest'
            self._recent_kills[corpse] = now          # a corpse must not be 'killed' twice (see _nearest_hostile)
            self._spoiled_objs.pop(corpse, None)       # its spoil record is spent (the id will come back on a respawn)
            if cp is not None:
                cp.log.log("kill", target_id=corpse, duration_s=round(now - self._engaged_since, 2),
                           kills=self.kills)
            self._engaged_obj = 0
            self._loot_last = 0
            self._loot_tries = 0
            self._loot_seen = 0
            self._loot_last_tries = 0
            self._loot_ignore = set()
            self._kill_at = now
            # Corpse skills (sweep / corpse life drain / ...): keep the corpse SELECTED and queue the
            # casts -- the corpse-skill step below casts them in order, then untargets and loots.
            corpse_casts = list(cfg.corpse_skills)
            # AUTO-SWEEP: if spoiler is on and we actually cast Spoil on THIS mob, sweep it first
            # (Sweeper only works on a spoiled corpse). Saves configuring it by hand. A resisted spoil
            # just makes the sweep no-op server-side. (True 'was it spoiled' needs the Die sweepable
            # flag -- a DLL follow-up; casting spoil is the prerequisite we can see.)
            if (cfg.spoil_id and cfg.auto_sweep and self._spoiled and cfg.sweep_id
                    and cfg.sweep_id not in corpse_casts):
                corpse_casts.insert(0, cfg.sweep_id)
            if corpse_casts:
                self._corpse_obj = corpse
                self._corpse_skills_left = corpse_casts
                self._corpse_since = now
                self.state = "corpse"
                self._wait(0.15)
                return
            self.state = "loot" if cfg.loot else "idle"
            if s.target_obj == corpse:
                self.frame.untarget()
            self._wait(0.15)
            return

        # SAFETY FIRST (the owner's rule): while a live monster is on us, nothing but killing --
        # no sweep, no pickup. The corpse phase, sweep-all and loot below all yield to under_fire;
        # potions (step 1) and a Herb of Life at low HP (1a) are the only exceptions.
        under_fire = self._under_fire(now)
        # SOLO spoiling (sweep_each): our kill's corpse, already confirmed sweepable by its Die packet,
        # is swept right now even with adds on us -- Sweeper is a 0.5 s cast and the corpse decays
        # fast -- as long as HP is above 40%. Group spoiling (the default) waits for calm.
        if (cfg.sweep_each and self._corpse_obj and under_fire and s.hp_ratio > 0.4 and self._corpse_skills_left
                and self._corpse_skills_left[0] == cfg.sweep_id):
            cb = self._blip(self._corpse_obj)
            if cb is not None and cb.dead and cb.sweepable and self._corpse_step(s, now, casting):
                return
        if under_fire and not self._engaged_obj and self.kills != self._skip_logged_kill and now - self._kill_at < 5.0:
            self._skip_logged_kill = self.kills
            atk = self._aggro_blip(self._self_obj, now) if self._self_obj else None
            log.info("kill #%d: post-fight sweep / loot wait -- %s", self.kills,
                     ("obj %d (npc %d) is hitting me" % (atk.obj, atk.type_id)) if atk is not None else "damage after the kill")

        # 4b. BEAST FARM: a beast we are growing is FED, not fought, even while it hits us (every
        #     grown form attacks its feeder) -- above defend, below potions / heals.
        if cfg.beast_farm:
            self._beast_track(now)
            if self._beast_continue(s, now, casting):
                return
            if self._beast_attacker(s, now, casting, engaged_alive):
                return

        # 5. DEFEND (#3/#5/#6/#14): if our HP is dropping and we are NOT already locked onto a
        #    live mob (we're looting / resting / idle / our target just died), turn and hit the
        #    thing on us -- nearest first. Runs ABOVE loot and rest so a hit always wins.
        if fresh_attack and not engaged_alive and not casting:
            # Only defend against something ACTUALLY on us: a NEW hostile within add_range. Residual
            # damage from the mob we just killed doesn't count (fresh_attack excludes it), so we loot
            # the drop instead of chasing a mob that isn't really attacking.
            # DEFEND picks the nearest hostile within add_range -- NOT the mob that hit us -- so it
            # must go through the reachability gate too: in a catacomb the nearest-by-air is often
            # in the walled-off room next door, and that is exactly how the bot kept "targeting
            # monsters from other rooms". A mob actually hitting us is reachable by construction
            # (adjacent, or through a doorway with line of sight), so the gate passes it cheaply.
            atk = self._aggro_blip(self._self_obj, now)      # the mob that actually hit ME (DLL ring)
            if atk is None:
                atk = self._nearest_hostile(max_dist=cfg.add_range, ignore_farm=True,
                                            ignore_blacklist=True, ignore_exclude=cfg.defend_excluded)
            if atk is None:
                # Nothing PASSED the reachability gate, yet something is hitting us. A mob standing
                # in water / on a ledge geodata marks unwalkable (the fishing monster on the shore
                # line) would otherwise never be engaged and we'd die reeling. Better the nearest
                # mob by air than no defence at all.
                atk = self._nearest_hostile(max_dist=cfg.add_range, ignore_farm=True, ignore_blacklist=True,
                                            ignore_exclude=cfg.defend_excluded, geo_check=False)
            if atk is not None:
                log.info("under attack -- defending, obj %d (%.0f away)", atk.obj, self._radar.dist(atk))
                self._begin_engage(atk, now)
                self.state = "defend"
                self.frame.target_object(atk.obj)
                self._wait(0.3)
                return

        # 5p. PROTECT (party): a member's HP is dropping -> the mob on them, above acquisition and
        #     loot. Mid-fight we switch only when our own mob is still untouched or the member is
        #     under protect_at (a nuker's kill is one cast: finishing it first costs nothing).
        if (self.party is not None and self.party.cfg.protect and not casting
                and hasattr(type(self.frame), "read_party")):
            thr = self.party.threat(now)
            if thr is not None:
                m, atk, frac = thr
                untouched = bool(s.target_max_hp) and s.target_cur_hp >= s.target_max_hp
                if atk.obj != self._engaged_obj and (not engaged_alive or untouched or frac <= self.party.cfg.protect_at):
                    log.info("protect: %s is being hit (HP %.0f%%) -- engaging obj %d (npc %d, %.0f away)",
                             m.get("name"), frac * 100, atk.obj, atk.type_id, self._radar.dist(atk))
                    self._begin_engage(atk, now)
                    self.state = "protect"
                    self.frame.target_object(atk.obj)
                    self._wait(0.3)
                    return

        # 5b. SUMMONER self-defence: even while the summon is tanking mob A, if something NEW starts
        #     hitting US (mob B, e.g. an add that walked past the summon), switch our target to it so
        #     the summon -- which attacks our CURRENT target -- turns to defend us. This deliberately
        #     overrides focus-fire, because a summoner's own body is squishy: getting the pet onto
        #     whatever is hitting us matters more than finishing the current mob. The 1.5s hold stops
        #     ping-ponging when two mobs both hit us. Detection radius is generous (not the small
        #     add_range) so a ranged attacker a bit further out still pulls the pet back to defend.
        summoner = self.summon is not None and self.summon.cfg.enabled
        if fresh_attack and engaged_alive and now - self._engaged_since > 1.5 and not casting:
            atk = self._aggro_blip(self._self_obj, now)      # the mob that actually hit ME (DLL ring)
            if atk is None and summoner:
                atk = self._nearest_hostile(max_dist=max(cfg.add_range, 600), ignore_farm=True,
                                            ignore_blacklist=True, ignore_exclude=cfg.defend_excluded)
            if atk is None and summoner:                      # same fallback as step 5
                atk = self._nearest_hostile(max_dist=cfg.add_range, ignore_farm=True, ignore_blacklist=True,
                                            ignore_exclude=cfg.defend_excluded, geo_check=False)
            if self._beast_feedable(atk, now):
                atk = None                                # fed once this fight is over (4b), never fought
            if atk is not None and atk.obj != self._engaged_obj:
                # EVERY class, not only a summoner: a mob standing on us beats the one we are walking
                # to or nuking from range -- unless OUR mob is hitting us too (then finish it) or is
                # almost dead (one more hit). A summoner switches regardless (its body is the weak
                # point; the pet follows our selection).
                mine_hits_me = self._engaged_obj in self._attackers_of(self._self_obj, now)
                on_mine = s.target_obj == self._engaged_obj and s.target_max_hp
                almost_dead = bool(on_mine and s.target_cur_hp < 0.3 * s.target_max_hp)
                untouched = bool(on_mine and s.target_cur_hp >= s.target_max_hp)
                # 'far' = our mob is out of reach while the attacker is on us: the nuker's case (its
                # target 363 units off, a Blade of Splendor at 40). A melee char trading blows with a
                # damaged mob in reach keeps it -- switching there only thrashes between two mobs.
                near = max(cfg.add_range, 200)
                eb = self._blip(self._engaged_obj)
                engaged_far = (eb is not None and self._radar is not None and self._radar.dist(eb) > near
                               and self._radar.dist(atk) <= near)
                if summoner or ((engaged_far or untouched) and not (mine_hits_me or almost_dead)):
                    log.info("under attack -- switching to the attacker obj %d (npc %d, %.0f away)%s",
                             atk.obj, atk.type_id, self._radar.dist(atk) if self._radar else -1,
                             " (summoner: the pet follows)" if summoner else "")
                    self._begin_engage(atk, now)
                    self.state = "defend"
                    self.frame.target_object(atk.obj)
                    self._wait(0.3)
                    return

        # 5d. SUMMONER, my mob just died (or I have none) and the SUMMON is being hit / has a mob
        #     standing on it -> send it at THAT mob now, before corpse skills and loot. Picking up
        #     drops while the summon stands in a pack with no order is how it dies: the controller
        #     only redirects it when OUR selection changes, so we must select the attacker. Nearest
        #     to the summon, not to us.
        if self._summon_threat and not engaged_alive and not casting and self._summon_blip is not None:
            pb = self._summon_blip
            atk = self._aggro_blip(pb.obj, now)          # the mob that actually hit the summon (DLL ring)
            if atk is None:                               # old DLL / no hit seen yet: adjacent to the cat
                res = self._nearest_hostile(max_dist=max(cfg.follow_engage_range or 0, cfg.add_range, 600) + 600,
                                            ignore_farm=True, ignore_blacklist=True,
                                            ignore_exclude=cfg.defend_excluded, want=6)
                cands = res if isinstance(res, list) else ([res] if res is not None else [])
                cands = [b for b in cands if ((b.x - pb.x) ** 2 + (b.y - pb.y) ** 2) ** 0.5 <= cfg.add_range]
                atk = min(cands, key=lambda b: (b.x - pb.x) ** 2 + (b.y - pb.y) ** 2) if cands else None
            if atk is not None:
                log.info("summon under attack -- sending it at obj %d (%.0f from the summon), loot waits",
                         atk.obj, ((atk.x - pb.x) ** 2 + (atk.y - pb.y) ** 2) ** 0.5)
                self._corpse_obj = 0                  # the corpse can wait / decay; the summon can't
                self._corpse_skills_left = []
                self._begin_engage(atk, now)
                self.state = "defend"
                self.frame.target_object(atk.obj)
                self._wait(0.3)
                return

        # 5c. CORPSE SKILLS: right after a kill, cast the queued skills on the corpse in order
        #     (Sweeper -> items to bag; Corpse Life Drain -> heals us; etc.), then release and loot.
        #     Runs BELOW defend (a live threat wins) but ABOVE loot, because the corpse decays fast and
        #     sweeping must happen before we wander off to pick up drops. Bounded by corpse_timeout and
        #     by the corpse leaving the radar, so a failed/decayed corpse can never hang the bot.
        if self._corpse_obj and not under_fire and self._corpse_step(s, now, casting):
            return

        # 5e. SWEEP-ALL (spoiler in a group spot): our kill is done with; every OTHER spoiled corpse
        #     around us (Spoil Festival leaves several) is swept before we loot or pick the next mob --
        #     when nothing is on us. The corpses were flagged sweepable by their Die packets, so no
        #     bookkeeping of who spoiled what is needed.
        if (cfg.spoil_id and cfg.sweep_all and cfg.sweep_id and not self._corpse_obj and not fresh_attack
                and not under_fire and not engaged_alive and not self._summon_threat
                and self._sweep_corpses(s, now, reach=cfg.sweep_all_range, walk=True, restore=False)):
            self.state = "sweep"
            return

        # 6. loot: a kill just happened OR drops are lying in range. Safe & resumable -- DEFEND
        #    above already stole priority if we were being hurt, so reaching here means it's calm.
        # SUMMON-ONLY (the summon fights, I cast nothing): I can pick up drops WHILE the cat tanks
        # the next mob -- that is how a summoner plays. In a dense spot there is always a mob on the
        # cat, so waiting for calm meant the drops decayed unlooted (the 'no drops picked' report).
        summon_only = (self.summon is not None and self.summon.cfg.enabled
                       and cfg.follow_summon and not cfg.player_attack)
        # (waiting for the recharge: defence only; SEATED -- the rest spot -- a pickup cannot walk
        # and the drop was written off as unreachable for 3 min, 2026-10-28 12:05). Low MP does
        # NOT skip the loot: the drops of the last fight are picked up FIRST, then the rest step
        # below starts the wait / the walk to the rest spot -- it left them on the ground and
        # walked off (2026-10-28 20:48, the user's report)
        if (cfg.loot and not fresh_attack and not under_fire and not casting and (not engaged_alive or summon_only)
                and not self._wait_mp and not self._sitting and not self._sit_sent
                and self._rest_trip is None):
            if self._loot_step():
                self.state = "loot"
                return
        if cfg.loot and not fresh_attack and not under_fire and not engaged_alive:
            # No drop on the radar yet -- but SpawnItem/DropItem lags the kill, so a herb can still
            # be about to appear. Hold in loot for a short grace window rather than dashing to the
            # next mob and leaving it (#2). Outside the window, fall through and go fight.
            # SUMMONER exception: if the summon is under attack RIGHT NOW, don't dawdle here -- fall
            # through to acquire the attacker so the summon is redirected onto it instead of being left
            # a punching bag (the other half of the heal-livelock fix).
            if now - self._kill_at < cfg.loot_grace and not self._summon_threat:
                self.state = "loot"
                self._wait(0.25)
                return

        # CAST GUARD: everything below this line either changes the target (excluded-drop, acquire,
        # reassert, give-up) or MOVES (approach/follow) -- both cancel a cast in progress. If a player
        # cast is in flight, hold the whole target/movement layer until it finishes. Survival, heal and
        # loot already ran above and never retarget, so this only defers combat re-selection by <=1.4s
        # (or the resummon window). This is the general fix for "target change cancels my cast" and, via
        # the long resummon hold, for "resummon gets cancelled because the character retargets".
        if casting:
            self._wait(0.3)
            return

        # Safety net for an excluded target we did NOT choose -- e.g. the client auto-selecting an
        # adjacent raid boss on a corpse after a kill. A mob we deliberately engaged (target_obj ==
        # _engaged_obj, incl. an excluded attacker we chose to DEFEND against) is kept: acquisition
        # already filters excluded, so the only excluded target reaching here is either a stray
        # client auto-select (drop it) or our own defend pick (keep it).
        if (s.has_target and not s.target_dead and s.target_obj != self._engaged_obj
                and self._is_excluded(s.target_npc_id)):
            log.info("avoiding npc %d (raid boss / excluded, not our pick) -- dropping it", s.target_npc_id)
            self._blacklist[s.target_obj] = now + 600
            self.frame.untarget()
            self._wait(0.5)
            return

        # 9. acquire / retarget: no live mob of ours -> re-assert it if it's still alive (the
        #    client dropped our target, #4), otherwise pick the nearest hostile.
        if not engaged_alive:
            # (a lost selection on a still-engaged mob is re-asserted in 10a, with a give-up count)
            self._engaged_obj = 0
            # (no other casts while the rod is out: the server rejects them)
            fishing_busy = cfg.mode == "fish" and self._fish_phase in ("cast", "combat")
            # Not while something is ON us or on the summon. A rest heal / rebuff between fights is
            # a luxury: with a live mob inside add_range, or an add hitting the summon, looping on
            # them here (each consumes the tick) kept the summon idle with no attack order until it
            # died. Acquire first; the in-fight heal (step 2) still covers low HP once engaged.
            danger = (self._count_hostiles(cfg.add_range) > 0
                      or bool(self._chasers(now))               # something is running at us
                      or (self.summon is not None and self.summon.cfg.enabled
                          and now - self._summon_dmg_at < 3.0))
            if not fishing_busy and self._rebuffing(s, now):                # just got up: buffs first
                return
            if not fishing_busy and self._rest_mp(s, now, danger):          # sit for MP between fights
                return
            if not fishing_busy and not danger and self._rest_heal(s):     # top up HP after the fight
                return
            if not fishing_busy and not danger and self._maybe_buff(s):    # refresh self-buffs between fights
                return
            if not fishing_busy and self._partner_down_hold(now):           # the healer is dead: pull nothing
                return
            if not fishing_busy and self._support_far_hold(now):            # the healer fell behind: go to it
                return
            # BEAST FARM: nothing to fight -> start feeding the nearest young beast
            if (cfg.beast_farm and not fishing_busy and not under_fire and not self._beast_kill
                    and not self._chasers(now) and self._beast_start(s, now, casting)):
                return

            if cfg.mode == "fish":
                # FISHING: never seek. A hostile that comes close (fishing monsters spawn on us) is
                # engaged straight away -- the summon is sent at it, we keep reeling -- and once
                # it is dead and looted the ladder lands back here and the rod goes out again.
                near = self._nearest_hostile(max_dist=cfg.fish_engage_range, ignore_farm=True,
                                             ignore_blacklist=True, geo_check=False)
                if near is not None:
                    self._idle_since = 0.0
                    log.info("fishing: monster obj %d within %d -- engaging", near.obj, cfg.fish_engage_range)
                    self._begin_engage(near, now)
                    self.state = "defend"
                    self.frame.target_object(near.obj)
                    self._wait(0.3)
                    return
                self._fishing_step(now)
                return

            self.state = "seek"
            mob = self._pick_target()
            if mob is None:
                # SUMMONER: nothing within engage range. Rather than stand idle (or let the summon
                # sprint to a distant mob and leave us chasing), WALK toward the nearest mob to bring
                # the fight -- and the summon, which trails us when idle -- back to us; target once close.
                if cfg.follow_summon and cfg.follow_engage_range:
                    far = self._nearest_hostile()          # uncapped: is there anything at all?
                    if far is not None and self._radar is not None and self._pos is not None:
                        d = self._radar.dist(far)
                        if d > cfg.follow_engage_range and self._walk_due(now):
                            self._walk_toward(far.x, far.y, stop_short=cfg.follow_engage_range * 0.7)
                            self._last_move = now
                            self._last_move_pos = self._pos
                            self.state = "relocate"
                            log.debug("relocate: nearest mob %.0f away -> walking in", d)
                        self._wait(0.5)
                        return
                self._recenter_or_hold(now)
                return
            self._idle_since = 0.0
            self._far_seek = None
            self._begin_engage(mob, now)
            self._seek_obj = mob.obj
            self.frame.target_object(mob.obj)
            self._wait(0.2)
            return

        # 10a. make the client's selection match the mob we intend to fight (#4). If it keeps
        #      refusing, the mob is unreachable/gone -> blacklist briefly and move on.
        if s.target_obj != self._engaged_obj:
            # The summon controller selected the SUMMON for a target-requiring buff (Might etc.) and
            # casts it on its next turn. Re-grabbing the mob here in between made that cast land on the
            # mob (rejected) and lose the buff for a whole cooldown. Hold until it has cast.
            if (self.summon is not None and s.target_obj
                    and s.target_obj == self.summon.selecting_for_buff()):
                self._wait(0.3)
                return
            if s.has_target and not s.target_hostile:
                # OUR OWN doing: a self-heal / self-buff selected ourselves (or the summon). Not a
                # failed pick -- five heals in a row used to hit the 5-strike rule below and
                # blacklist the very mob we were fighting, mid-fight, at low HP. And not the
                # ladder's turn either (see the survival budget): the streak stays as it was.
                if self._blip(self._engaged_obj) is None:
                    # ... but if the mob has LEFT VIEW (its radar entry gone without a Die), this
                    # branch re-selected it forever: no give-up below 10a is ever reached
                    self._gone_fails = getattr(self, "_gone_fails", 0) + 1
                    if self._gone_fails >= 5:
                        log.info("obj %d is out of view -- letting it go", self._engaged_obj)
                        self._engaged_obj = 0
                        self._gone_fails = 0
                        self._wait(0.3)
                        return
                self.frame.target_object(self._engaged_obj)
                self._care_streak = self._care_prev
                self._wait(0.2)
                return
            self._pick_fails += 1
            if self._blip(self._engaged_obj) is None and self._pick_fails >= 2:
                # GONE from the radar (died out of view, despawned, walked off): nothing to select.
                # It used to take 5 failed selects and an escalating ban ('npc 0, -1 away', 350
                # times in a week) for an object that no longer exists.
                log.debug("obj %d left the radar -- letting it go", self._engaged_obj)
                self._engaged_obj = 0
                self._pick_fails = 0
                self._wait(0.2)
                return
            if self._pick_fails >= 5:
                # ESCALATING ban: a spawn that never becomes selectable (three of one group did, for
                # an hour: 5 s ban -> picked again a minute later -> 1 s wasted, every minute) is
                # banned 5 s, then 20, 80, 320, 600. Logged with npc / distance / height so the
                # kind of object can be recognised afterwards.
                obj = self._engaged_obj
                n = self._unselectable.get(obj, 0) + 1
                self._unselectable[obj] = n
                ban = min(600, 5 * 4 ** (n - 1))
                if self._self_obj and obj in self._attackers_of(self._self_obj, now):
                    # it is HITTING US: a short breather at most, never the escalating ban -- a
                    # 600 s ban left the bot unable to defend against its own attacker (2026-09-26)
                    ban = 5
                    self._unselectable[obj] = n - 1
                tb = self._blip(obj)
                log.info("cannot select obj %d (npc %d, %.0f away, z-diff %s) -- skipping it for %ds (%d. time)",
                         obj, tb.type_id if tb else 0, self._radar.dist(tb) if (tb and self._radar) else -1,
                         self._radar.zdist(tb) if (tb and self._radar) else "?", ban, n)
                self._blacklist[obj] = now + ban
                self._engaged_obj = 0
                self.frame.untarget()
                self._wait(0.5)
                return
            self.frame.target_object(self._engaged_obj)
            self._wait(0.2)
            return
        self._pick_fails = 0
        if self.state not in ("fight", "defend", "approach"):
            self.state = "fight"

        if self._engaged_hp >= (1 << 30):
            self._engaged_hp = s.target_cur_hp              # FIRST reading of this mob: not damage.
                                                            # (it used to count as a hit of ours, so the
                                                            #  bot believed it had already swung)
        elif s.target_cur_hp < self._engaged_hp:            # the mob lost HP -> something IS hurting it
            self._engaged_hp = s.target_cur_hp
            self._active_at = now
            self._summon_progress_at = now                  # the summon IS damaging it -> not stuck
            if not self.summon or not self.summon.cfg.enabled:
                self._swing_at = now                        # (older DLL: no own-swing entries) my hits land

        # still running to a mob nothing has touched: has a nearer one come along?
        closer = self._closer_target(s, now, casting, under_fire)
        if closer is not None:
            log.info("nearer target: obj %d (npc %d) %.0f away, was heading %.0f away", closer.obj, closer.type_id,
                     self._radar.dist(closer), self._target_distance(self._engaged_obj) or 0)
            self._begin_engage(closer, now)
            self._seek_obj = closer.obj
            self.frame.target_object(closer.obj)
            self._wait(0.2)
            return

        # 10b. APPROACH: out of casting reach -> walk toward it (stopping at cast range, not onto it).
        #      Give-up here is DISTANCE-based -- are we getting CLOSER? -- which survives the frame's
        #      very sparse position updates (coords can sit frozen ~7s while we're actually running).
        #      Over a 10s window a moving character's distance still drops, so a real walk is never cut
        #      short; only a mob we truly can't close on (wall / it out-runs us) is dropped.
        # SUMMONER positioning: trail the SUMMON, never walk onto the mob. Approaching the mob is
        # exactly what pulls aggro onto the player -- so for a summoner we step toward the summon
        # (which is on the mob, tanking) and stop follow_distance short, keeping it between us and
        # the fight. Replaces the mob-approach below (that path is skipped when follow_summon is on).
        if cfg.mode == "fish":
            pass                                            # a fisher never walks: cast from the spot
        elif cfg.follow_summon and self.summon is not None and self.summon.cfg.enabled:
            # Follow the MOB (our engaged target) at follow_distance -- it's always on the radar (it's
            # what we selected), unlike the summon's own blip which can drop out of the nearest-64.
            # The summon tanks ON the mob, so trailing the mob keeps us right behind the summon. During
            # travel the mob is far, so we walk toward it (with the summon); at the fight we settle
            # follow_distance short -- beyond aggro range, the summon's body between us and the mob.
            tb = self._blip(self._engaged_obj)
            d = self._radar.dist(tb) if (tb is not None and self._radar is not None) else None
            if (d is not None and self._pos is not None and not fresh_attack and d > cfg.follow_distance * 1.15
                    and now - self._loot_at > 1.5):           # a pickup walk in progress is not interrupted
                self.state = "follow"
                # HOP toward the mob, but re-issue ONLY when our position actually updated (or after a
                # timeout). Re-sending move_to every tick from a stale, bursty position CANCELS the walk
                # in progress -> the character never travels. Cap the hop so position refreshes en route.
                if self._walk_due(now):
                    self._walk_toward(tb.x, tb.y, stop_short=cfg.follow_distance)   # stop short of it
                    self._last_move = now
                    self._last_move_pos = self._pos
                    log.debug("follow (mob %d): %.0f away -> hop to within %d",
                             s.target_npc_id, d, cfg.follow_distance)
                self._wait(0.4)
                return
        elif not fresh_attack and (cfg.use_melee or self._cast_reach_now()):
            # CASTER: walk in to cast range (cfg.approach). MELEE: the attack click makes the SERVER
            # walk us in, along a straight line -- but when geodata says that line is blocked (a rock,
            # a fence post, a ledge), the server switches to its own cell path and inches the
            # character node by node all the way to the mob. So a melee char first walks OUR smoothed
            # route round the obstacle and clicks attack only once the straight line is clear.
            tb = self._blip(self._engaged_obj)
            d = self._radar.dist(tb) if (tb is not None and self._radar is not None) else None
            if cfg.use_melee:
                stop_short = self.MELEE_DETOUR_STOP
                # (a) a FAR mob: walk there ourselves. The server's long attack-move stopped the
                #     character part-way, repeatedly, on lines our port of its own geodata check calls
                #     clear (arena ledges, 2026-09-16) -- whatever it trips on, our legs are the same
                #     packet a click on the ground sends and the stuck ladder covers the unknowns.
                # (b) any distance: geodata says the straight line is blocked -> route round it.
                # (c) the attack-move STALLED: clicked, far from the mob, not a unit moved for 3 s ->
                #     take the walk over instead of standing there until the 15 s give-up.
                stalled = (d is not None and d > self.MELEE_DETOUR_MIN and self._atk_sent_for == self._engaged_obj
                           and now - self._atk_sent_at > 3.0 and now - self._pos_changed_at > 3.0)
                want = d is not None and (d > self.MELEE_WALK_FROM
                                          or (d > self.MELEE_DETOUR_MIN and self._line_blocked(tb, now))
                                          or stalled)
                if stalled and (self._walk_due(now) or now - self._last_move > 3.0):
                    log.info("attack-move stalled %.0fs at %.0f from npc %d -- walking there myself",
                             now - self._pos_changed_at, d, s.target_npc_id)
            else:
                reach = self._cast_reach_now()
                stalled = False
                # a caster on its way: the radar still shows the start of the leg -- judge from where
                # we most likely are, so the cast goes the moment the mob is in reach, mid-run
                ep = self._est_pos(now)
                if tb is not None and ep is not None and ep != self._pos:
                    d = min(d, ((tb.x - ep[0]) ** 2 + (tb.y - ep[1]) ** 2) ** 0.5) if d is not None else None
                # THE SERVER'S VERDICT on a refused cast (system messages 22 / 181), or a cast that
                # never confirmed while nothing moved. Either way the answer is our own legs:
                #  - 'cannot see target': the line is blocked -> walk toward the mob ROUND the
                #    obstacle (routed hop), halving the distance; LOS_TRIES of those -> walled, give up
                #  - 'too far' (or unconfirmed, still, beyond half reach): the real range is shorter
                #    than we think -> shrink the working reach so the approach below walks us in
                v = self._cast_verdict
                fresh_v = v is not None and now - v[1] < 3.0
                if fresh_v and v[1] != self._verdict_done and d is not None and now - self._los_move_at > 2.0:
                    self._verdict_done = v[1]           # acted on (or noted) once; the verdict itself is
                    if v[0] == self.SYS_CANT_SEE:       # kept so a later 'unconfirmed' knows the server spoke
                        self._los_fails += 1
                        if self._los_fails >= self.LOS_TRIES:
                            log.info("can't see npc %d after %d moves -- walled, skipping it", s.target_npc_id, self._los_fails)
                            self._give_up(self._engaged_obj, now, base=60.0)
                            self._engaged_obj = 0
                            self.frame.untarget()
                            self._wait(0.5)
                            return
                        if tb is not None:
                            self.state = "approach"
                            self._los_move_at = now
                            mv = self._walk_toward(tb.x, tb.y, stop_short=max(80.0, d * 0.5), hop=800.0)
                            self._last_move = now
                            self._last_move_pos = self._pos
                            self._skill_pause_until = now + 1.5
                            log.info("can't see npc %d (%.0f away) -- moving closer%s (%d/%d)", s.target_npc_id, d,
                                     " round the obstacle" if (mv and mv[1]) else "", self._los_fails, self.LOS_TRIES)
                            self._wait(0.6)
                            return
                    elif v[0] == self.SYS_TOO_FAR and d > self.CAST_REACH_MIN:
                        self._cast_reach = reach = max(self.CAST_REACH_MIN, min(reach, d * 0.85))
                        log.info("npc %d too far for the cast at %.0f -- walking in, reach now %.0f", s.target_npc_id, d, reach)
                # (an unconfirmed cast with NO word from the server: it neither refused nor -- position
                #  frozen -- walked us in. A refusal for reuse / MP / a bad target is a verdict too, and
                #  it never shrinks the reach.)
                elif (self._unconfirmed_at and now - self._unconfirmed_at < 1.0 and d is not None and not fresh_v
                      and d > max(self.CAST_REACH_MIN, reach * 0.5) and now - self._pos_changed_at > 2.0):
                    self._unconfirmed_at = 0.0
                    self._cast_reach = reach = max(self.CAST_REACH_MIN, min(reach, d * 0.85))
                    log.info("cast on npc %d never confirmed at %.0f (standing still) -- walking in, reach now %.0f",
                             s.target_npc_id, d, reach)
                stop_short = reach * 0.93            # (was 0.85: 50 units = half a second of running, per mob)
                want = d is not None and d > reach
            if want:
                self.state = "approach"
                if d < self._approach_mindist - 50:         # got meaningfully closer -> progress
                    self._approach_mindist = d
                    self._approach_progress_at = now
                if now - self._approach_progress_at > 10.0 or now - self._approach_since > 45.0:
                    log.info("can't reach npc %d: %.0f away, not closing for %.1fs -- skipping",
                             s.target_npc_id, d, now - self._approach_progress_at)
                    self._give_up(self._engaged_obj, now, base=20.0)
                    self._engaged_obj = 0
                    self.frame.untarget()
                    self._wait(0.5)
                    return
                # re-issue the walk ONLY when our position actually updated (recomputing the dest from
                # a stale position aimed behind us and stalled the walk) -- except for a stall
                # takeover: we KNOW nothing moved, so an old leg's ETA must not hold the walk back
                # (one takeover waited 14 s on the ETA of a leg that never went anywhere).
                if self._walk_due(now) or (cfg.use_melee and stalled and now - self._last_move > 3.0):
                    ux, uy = self._radar.x, self._radar.y
                    # hop toward the mob, stopping at cast range; routes round a wall if geodata says
                    # the straight hop is blocked (see _walk_toward)
                    mv = self._walk_toward(tb.x, tb.y, stop_short=stop_short, hop=800.0)
                    if mv and mv[1]:
                        log.info("approach npc %d: straight line blocked -> routing round it, leg to (%d,%d)",
                                 s.target_npc_id, mv[0][0], mv[0][1])
                    if cfg.use_melee:
                        self._atk_sent_for = 0             # our walk cancelled the attack: click again after
                    self._last_move = now
                    self._last_move_pos = self._pos
                    log.debug("approach npc %d: at (%d,%d), %.0f away (closest %.0f, not-closer %.1fs)",
                             s.target_npc_id, ux, uy, d, self._approach_mindist,
                             now - self._approach_progress_at)
                self._wait(0.25)                        # the next leg goes out soon after arrival
                return
        if self.state == "approach":                        # arrived / in range -> fight
            self.state = "fight"
            self._active_at = now                           # fresh start so the in-range timer can't
                                                            # instantly fire after a long walk

        # 10b2. IN-RANGE give-up. We've reached the mob but its HP is NOT dropping (and we're not
        #       moving or taking damage) for the timeout -> we can't actually hit it: no line of
        #       sight (blocked by a tree/wall), immune, or out of MP. Casting does NOT reset the
        #       timer -- only the mob losing HP (or us moving / taking damage) does, so pelting a
        #       blocked mob no longer looks like progress. The floor is generous so a real fight,
        #       whose target HP updates in bursts, is never cut short. Defend can still re-target a
        #       blacklisted mob that attacks us.
        #
        #       SUMMONER regime: when a summon is doing the fighting the player casts nothing, takes
        #       no damage and stands still, so NONE of the fast-timer resets fire and the mob's laggy
        #       HP burst is the only signal -- with a small stuck_seconds the brain would abandon a
        #       mob the summon is happily killing (the target-thrash bug). So while the summon is
        #       actively attacking THIS mob, treat that as activity (fast timer can't fire) and fall
        #       back to the longer summon_stuck_seconds keyed on REAL progress (_summon_progress_at = the
        #       target's HP dropping). That still abandons a mob the summon truly can't hurt.
        # "actively attacking" = it re-issued pet-attack within one attack cycle (+slack). Beyond that
        # window the summon has stopped fighting this mob, so the normal fast timer applies again.
        summon_fighting = (self.summon is not None and self.summon.cfg.enabled
                           and now - self.summon.last_attack_at < max(2.0, self.summon.cfg.attack_period + 1.0))
        if summon_fighting:
            self._active_at = now                          # the summon is on our mob -> mute the player's
                                                           # own fast timer (the player is passive here)
            # Progress = the summon is CLOSING on the mob (still travelling = fine) OR the mob's HP is
            # dropping (fighting = fine). Distance-closing survives the frame's bursty position updates,
            # where a tick-to-tick delta wrongly read a running summon as frozen and gave up mid-run.
            # (HP-drop already stamped _summon_progress_at above.) last_attack_at is NOT progress -- it's
            # always fresh even when the summon can't reach the mob.
            pet = self.frame.read_pet()
            # STUN: a stunned summon can't move or hit, so neither the distance nor the mob-HP signal
            # ticks -- but if it's being HIT (its HP dropping) the fight is plainly still live and we
            # must not abandon the mob. Treat summon-HP-drop as progress; a truly stuck (unreachable/
            # immune, taking no damage) summon still trips the timer and we give up.
            php = pet.get("cur_hp", 0) if pet else 0
            if php and php < self._summon_hp:
                self._summon_hp = php
                self._summon_progress_at = now
            sb = self._blip(pet["obj"]) if (pet and pet.get("obj")) else None
            tb = self._blip(self._engaged_obj)
            if sb is None or tb is None:
                self._summon_progress_at = now             # can't see summon or mob -> don't judge/give up
            else:
                smob = ((sb.x - tb.x) ** 2 + (sb.y - tb.y) ** 2) ** 0.5
                if smob < self._summon_mob_dist - 30:      # summon got closer to the mob -> progressing
                    self._summon_mob_dist = smob
                    self._summon_progress_at = now
            if now - self._summon_progress_at > cfg.summon_stuck_seconds:
                log.info("summon stuck %.1fs on npc %d (not closing, mob HP not dropping) -- skipping",
                         now - self._summon_progress_at, s.target_npc_id)
                self._give_up(self._engaged_obj, now)
                self._engaged_obj = 0
                self.frame.untarget()
                self._wait(0.5)
                return
        elif now - self._active_at > cfg.stuck_seconds:    # your 'give up target s' -- honored directly
            log.info("npc %d HP not dropping for %.1fs in range -- can't hit it (blocked?), skipping",
                     s.target_npc_id, now - self._active_at)
            # a mob we can see but not hit is usually behind a wall the geodata knows about: ban it
            # long enough that we actually go elsewhere instead of re-picking it every 10 s
            tb = self._blip(self._engaged_obj)
            walled = tb is not None and self._line_blocked(tb, now)
            self._give_up(self._engaged_obj, now, base=60.0 if walled else 10.0)
            self._engaged_obj = 0
            self.frame.untarget()
            self._wait(0.5)
            return

        # 10b2b. BEHAVIOR RULES (Option B): your custom "I cast skill" rules, evaluated in order. They
        #        sit ABOVE the fixed roles so a rule can preempt the normal spoil/debuff/attack. (The
        #        summon/pet/item rules already ran up top in _rules upkeep, so they fire between fights.)
        if cfg.rules and self._rules(s, now, self._RULE_COMBAT):
            return

        # 10b3. SPOIL: cast once on the live mob, before debuffs/attack, so it lands while the mob is
        #       healthy and the corpse becomes sweepable. Spoiler chars only (spoil_id set). If a spoil
        #       whitelist is set, only spoil those npc ids (empty list = spoil everything).
        if self._festival_on_adds(s, now):
            return
        if (cfg.spoil_id and not self._spoiled
                and self._spoil_wanted(s.target_npc_id)):
            # Spoil is short-range: don't fire it the instant we engage from across the room (the
            # server rejects an out-of-range cast and _spoiled would swallow it). Wait until we're in
            # range (see _in_skill_range). The auto-attack / approach below walks us in first.
            # SPOIL FESTIVAL: a group round the target (its 200-unit radius) -> the AoE spoil instead,
            # so every mob of the pull dies sweepable. Same short cast range as Spoil (40).
            # each skill has its OWN reuse: a festival's 10 s used to hold the next single Spoil too
            sid = cfg.spoil_id if now >= self._spoil_ready_at else 0
            fest_ready = self._festival_ready(now)
            mode = getattr(cfg, "spoil_mode", "auto") if cfg.spoil_festival_id else "spoil"
            if mode == "festival":
                # FESTIVAL ONLY (group farming): the festival or nothing. Not enough MP -> no spoil
                # on this mob at all -- the group is worth the AoE, a single Spoil on one of them is
                # not -- and the next tick tries again as MP comes back.
                sid = cfg.spoil_festival_id
                if not fest_ready or not self._can_afford(sid, s):
                    sid = 0
            elif mode == "auto" and (fest_ready
                    and self._count_hostiles_near(self._engaged_obj, 200, unspoiled=True) >= max(1, cfg.spoil_festival_min)
                    and self._can_afford(cfg.spoil_festival_id, s)):
                sid = cfg.spoil_festival_id
            if sid and self._in_skill_range(s) and self._can_afford(sid, s):
                if now < self._act_after or now - self._cast_issued_at < cfg.min_skill_period:
                    self._wait(0.1)                       # a hand's delay after the click / cast floor
                    return
                self._spoiled = True                  # provisional: cleared again if the server refuses
                self._note_cast(now)
                self.frame.use_skill(sid, "spoil festival" if sid != cfg.spoil_id else "spoil")
                self._spoiled_objs[self._engaged_obj] = now
                booked = [self._engaged_obj]
                if sid != cfg.spoil_id:
                    self._festival_at = now
                    # everything alive within its radius round the target is booked as covered; the
                    # server's verdicts (see _pump_sys) un-book the ones it resisted on
                    covered = self._hostiles_near(self._engaged_obj, 200)
                    for o in covered:
                        self._spoiled_objs[o] = now
                    booked = list(covered) or booked
                    self._spoil_pending = ("festival", self._engaged_obj, covered, now, 0, 0)
                    log.info("spoil festival on the group round npc %d (%d mobs covered)", s.target_npc_id, len(covered))
                else:
                    self._spoil_pending = ("spoil", self._engaged_obj, [self._engaged_obj], now, 0, 0)
                log.debug("spoil npc %d", s.target_npc_id)
                self._spoil_issued = (self._engaged_obj, booked, now, self._last_cast_seq,
                                      "festival" if sid != cfg.spoil_id else "spoil")
                # the cast guard holds the ladder for the server-stated cast time; the attack
                # click follows the moment the spoil lands (it used to sit out min_skill_period)
                self._wait(0.3)
                return
            # out of range -> fall through to the attack step, which walks us in; spoil fires next tick

        # 10c. debuffs: once per newly-engaged target, one per tick. Same short-range guard as Spoil --
        #      a melee debuff (Slow etc.) cast from across the room is rejected; wait until we're close.
        if self._in_skill_range(s):
            for i, k in enumerate(self._debuffs_left):
                if not k.ready(now) or not self._conditions_pass(k.conditions, s) or not self._can_afford(k.id, s):
                    continue                          # leave it queued -> retry when it's eligible
                if now < self._act_after or now - self._cast_issued_at < cfg.min_skill_period:
                    self._wait(0.1)
                    return
                self._debuffs_left.pop(i)
                k._last = now
                self._note_cast(now)
                k.fire(self.frame)
                log.debug("debuff %s on npc %d", k.label(), s.target_npc_id)
                self._wait(0.3)
                return

        # 10d. attack skills + finisher -- SKIPPED in "summon only" mode (player_attack=False): the
        #      summon does the damage, the player only debuffed/healed/buffed above.
        if cfg.player_attack and self._attack(s, now):
            return

        # 10e. nothing to cast right now -- poll quickly so a skill fires the moment it's off
        #      cooldown (a long wait here is what made casting feel laggy, #20/#21)
        if cfg.player_attack and cfg.use_melee and cfg.mode != "fish":
            self._melee_click(s, now)   # fighter: (re-)click attack only when it is needed
        else:
            # caster / summon-only: NEVER the weapon. Re-check soon -- and every 0.1 s when a skill's
            # reuse ends within half a second, so the cast goes the moment it is ready.
            self._wait(0.1 if self._next_attack_ready(now) - now < 0.5 else 0.2)

    # --- attack selection ----------------------------------------------

    def _attack(self, s: Snapshot, now: float) -> bool:
        """Fire one attack skill this tick, or trigger a melee swing. Finishers first:
        a skill with finish_below only fires while the target is at/under that HP fraction,
        and it takes priority so it lands the moment the mob is low. Normal skills rotate."""
        cfg = self.cfg
        keys = cfg.attack_keys
        melee = cfg.use_melee and cfg.mode != "fish"     # a fisher never walks into melee
        if now < self._act_after:                         # just selected it: a hand's delay first
            self._wait(0.1)
            return True

        # OUT-OF-MP (or out-of-range / silenced) fallback: if the last attack SKILL we issued never
        # CONFIRMED -- the server's cast counter didn't advance within a grace -- it couldn't be cast.
        # Stop hammering a skill we can't afford: back off skill attempts for a few seconds, and a melee
        # char keeps swinging the WEAPON so the fight continues. (The bug: a 30%-HP finisher froze the
        # character the moment MP ran out.) When MP regenerates the retry after the pause just works.
        if (self._atk_issued_at and self._last_cast_seq == self._atk_issued_seq
                and 1.2 < now - self._atk_issued_at < 10.0):
            # THE REFUSED SKILL BACKS OFF ALONE, not the whole rotation. A global pause (4 s) meant
            # one refused Frost Wall silenced the single-target nuke that was ready -- seconds of
            # standing still with mobs on us (2026-09-23). A melee char still gets the pause, since
            # its fallback IS the weapon.
            v = self._cast_verdict
            reuse_refusal = v is not None and v[0] == self.SYS_REUSE and now - v[1] < 3.0
            back = 2.0 if reuse_refusal else 4.0
            k0 = self._atk_issued_key
            if k0 is not None:
                k0._ready_at = max(getattr(k0, "_ready_at", 0.0), now + back)
            if melee or k0 is None:
                self._skill_pause_until = now + (0.8 if reuse_refusal else back)
            self._atk_issued_at = 0.0
            self._unconfirmed_at = now
            log.info("%s didn't cast (%s) -- %s",
                     k0.label() if k0 is not None else "attack skill",
                     "still cooling" if reuse_refusal else "out of MP / range?",
                     "using the weapon" if melee else ("the next ready skill takes over" if k0 is not None else "checking range / line of sight"))
            # REFUSED IN A ROW: the server keeps rejecting our casts on THIS mob while we have MP --
            # it stands behind something the geodata does not know (2026-10-27 swamp: chains of
            # 3-11 refusals, the bot walking in step by step for 10-30 s on the same few mobs).
            # A cooling refusal or an empty MP bar says nothing about the mob, so they don't count.
            mp_ok = s.max_mp <= 0 or s.cur_mp >= self.REFUSED_MIN_MP * s.max_mp
            if not reuse_refusal and mp_ok and not melee and self._engaged_obj:
                self._refused_n += 1
                if self._refused_n >= self.REFUSED_LIMIT:
                    log.info("npc %d refused %d casts in a row (blocked line of sight?) -- skipping it",
                             s.target_npc_id, self._refused_n)
                    self._give_up(self._engaged_obj, now, base=60.0, kind="refused")
                    self._refused_n = 0
                    self._engaged_obj = 0
                    self.frame.untarget()
                    self._wait(0.5)
                    return True
        if now < self._skill_pause_until:
            if melee:
                self._melee_click(s, now); return True
            return False              # caster: can't melee -- poll-wait handles MP regen / potion

        if not keys:
            if melee:
                self._melee_click(s, now)
                return True
            return False

        period = max(cfg.min_skill_period, cfg.attack_key_period)
        if now - self._last_attack_key < period:
            return False

        pick = self._pick_attack_key(s, now)
        if pick is None:
            return False
        k, why = pick
        return self._fire_attack(k, now, period, why)

    def _pick_attack_key(self, s: Snapshot, now: float, hp: "float | None" = None):
        """The attack skill to cast now -- (Cast, why) or None -- without firing it. Finishers first
        (in their HP window), then the rotation (F1->F2->...); a finisher-only skill is skipped
        there, a nuke with min_target_hp while the mob is below it. `hp` = the target's HP fraction
        when the snapshot's selection is not the mob (the party support attacking the leader's
        target); unknown -> 1.0, so no finisher. Advances the rotation index when it picks one."""
        keys = self.cfg.attack_keys
        if hp is None:
            # UNKNOWN (no StatusUpdate yet) reads as 0 % from target_hp_ratio -- which made every
            # finisher eligible on a fresh, full-HP mob. Unknown = full.
            hp = s.target_hp_ratio if s.target_max_hp else 1.0
        n = len(keys)
        for k in keys:
            if (k.enabled and k.finish_below and k.ready(now) and hp <= k.finish_below
                    and self._conditions_pass(k.conditions, s) and self._can_afford(k.id, s)):
                return k, "finisher"
        for off in range(n):
            k = keys[(self._atk_idx + off) % n]
            if not k.enabled or k.finish_below:
                continue
            if not k.ready(now):
                continue
            if not self._conditions_pass(k.conditions, s):
                continue
            if k.min_target_hp and hp < k.min_target_hp:
                continue
            if not self._can_afford(k.id, s):
                continue
            self._atk_idx = (self._atk_idx + off + 1) % n
            return k, "attack"
        return None

    def _next_attack_ready(self, now: float) -> float:
        """When the soonest enabled rotation skill is ready again (its own cooldown and the
        server's reuse); +inf without attack keys."""
        best = float("inf")
        for k in self.cfg.attack_keys:
            if not k.enabled or k.finish_below:
                continue
            best = min(best, max(k._last + k.cooldown, getattr(k, "_ready_at", 0.0)))
        return best

    def _bag_counts(self, now: float) -> dict:
        """{item_id: count} of what we carry (frame inventory, refreshed every 2 s); {} if unknown."""
        if self._bag is None or now - self._bag_at > 2.0:
            self._bag_at = now
            rd = getattr(self.frame, "read_inventory", None)
            try:
                inv = rd() if rd is not None else None
            except Exception:
                inv = None
            bag = {}
            for it in inv or []:
                bag[it["item_id"]] = bag.get(it["item_id"], 0) + int(it.get("count") or 0)
            self._bag = bag
        return self._bag

    def _resolve_item(self, item_id: int, now: float, why: str = "") -> int:
        """The item to actually use for a configured id. A STAGED item (a soul crystal) changes its
        id every time it levels -- 'Red Soul Crystal - Stage 1' is 4630, Stage 2 is 4631 -- so the
        configured id goes stale after a success. If the id is not in the bag but another stage of
        the same family is, use (and remember) that one. Unknown bag -> the id as configured."""
        bag = self._bag_counts(now)
        if not bag or item_id in bag:
            return item_id
        for fid in names.item_family(item_id):
            if fid in bag:
                log.info("%s item %s (#%d) is not in the bag -> using %s (#%d) instead",
                         why, names.item_name(item_id), item_id, names.item_name(fid), fid)
                return fid
        return item_id

    def knows(self, sid: int) -> bool:
        """Has the character LEARNED `sid`? True while the skill list is not known yet (never block
        on what we cannot read). A template profile lists every buff of the class; the ones this
        character does not have yet are simply skipped instead of being refused by the server."""
        self._skill_level(sid)                       # refreshes the list every 5 s
        return not self._skill_lv or int(sid) in self._skill_lv

    def _skill_level(self, sid: int) -> int:
        """The level we KNOW the skill at (frame SkillList, refreshed every 5 s); 1 when unknown."""
        now = time.monotonic()
        if now - self._skill_lv_at > 5.0:
            self._skill_lv_at = now
            rd = getattr(self.frame, "read_skills", None)
            try:
                lst = rd() if rd is not None else None
            except Exception:
                lst = None
            if lst:
                self._skill_lv = {int(k["id"]): int(k.get("level") or 1) for k in lst if k.get("id")}
        return self._skill_lv.get(sid, 1)

    def _can_afford(self, sid: int, s: Snapshot) -> bool:
        """Do we have the MP (and HP) this cast costs, per the server's skill XMLs? A cast the server
        refuses for MP still replaces the ATTACK intention (the AI switches to CAST before doCast
        rejects it), so the character stops swinging and stands 'waiting for MP' -- checking here
        skips the cast and keeps the weapon going. Unknown skill / no table -> True (cast as before)."""
        if not sid or not skillinfo.available():
            return True
        lv = self._skill_level(sid)
        mp = skillinfo.mp_cost(sid, lv)
        hp = skillinfo.hp_cost(sid, lv)
        if (mp and s.cur_mp < mp) or (hp and s.cur_hp <= hp):
            now = time.monotonic()
            if now - self._afford_warned.get(sid, 0.0) > 30.0:
                self._afford_warned[sid] = now
                log.info("skill %s needs %d MP, have %d -- skipping the cast (weapon keeps going)",
                         skillinfo.name_of(sid) or ("#%d" % sid), mp, s.cur_mp)
            return False
        return True

    SPOIL_CONFIRM_S = 1.6            # a spoil that has not confirmed by now was refused
    SPOIL_RETRY_S = 2.0              # ... and with no reuse figure from the server, retry after this

    def _check_spoil_issued(self, cast_seq: int, now: float) -> None:
        """Did the SERVER take the Spoil we issued? It bumps cast_seq only for a cast it accepted.
        Accepted -> the booking stands. REFUSED (reuse / out of range / bad target) -> un-book
        every mob that cast booked, so the mob is spoiled on a later try. The case that cost a
        whole spot: 'Alliance of Splendor' TRANSFORMS when hit -- the new mob is a new object, the
        bot tries Spoil at once, the skill is still on its reuse, the server refuses, and the mob
        was booked as spoiled anyway and never spoiled again (2026-09-23)."""
        obj, booked, at, seq0 = self._spoil_issued[:4]
        festival = len(self._spoil_issued) > 4 and self._spoil_issued[4] == "festival"
        if cast_seq != seq0:                              # accepted: the reuse is stamped below
            self._spoil_issued = None
            return
        if now - at < self.SPOIL_CONFIRM_S:
            return
        self._spoil_issued = None
        for o in booked:
            if self._spoiled_objs.get(o) == at or self._spoiled_objs.get(o, 0.0) >= at:
                self._spoiled_objs.pop(o, None)
        if self._engaged_obj == obj or self._engaged_obj in booked:
            self._spoiled = False                         # try again on this mob
        self._spoil_pending = None
        v = self._cast_verdict
        why = ""
        if v is not None and now - v[1] < 3.0:
            why = {self.SYS_REUSE: "still cooling", self.SYS_TOO_FAR: "too far",
                   self.SYS_CANT_SEE: "no line of sight", self.SYS_NO_MP: "not enough MP"}.get(v[0], "refused")
            if v[0] == self.SYS_REUSE:
                if festival and now >= self._festival_ready_at:
                    self._festival_ready_at = now + self.SPOIL_RETRY_S
                elif not festival and now >= self._spoil_ready_at:
                    self._spoil_ready_at = now + self.SPOIL_RETRY_S
        elif festival:
            self._festival_ready_at = max(self._festival_ready_at, now + self.SPOIL_RETRY_S)
        else:
            self._spoil_ready_at = max(self._spoil_ready_at, now + self.SPOIL_RETRY_S)
        log.info("spoil was not accepted%s -- will cast it again on this mob", " (%s)" % why if why else "")

    def _apply_server_reuse(self, now: float) -> None:
        """Stamp `_ready_at` (the server's reuse end) on every role entry of the skill that just
        confirmed -- attack / debuff / buff / heal / rest-heal keys and skill rules. `ready()` on
        each honours it besides the configured cooldown."""
        rd = getattr(type(self.frame), "cast_info", None)
        if rd is None:
            return
        try:
            sid, reuse = self.frame.cast_info()
        except Exception:
            return
        if not sid or reuse <= 0:
            return
        cfg = self.cfg
        # the server starts the reuse when the cast STARTS: count from the moment we sent the
        # request (we notice the confirmation up to a period later), not from this tick
        base = self._cast_issued_at if 0 <= now - self._cast_issued_at < 3.0 else now
        until = base + reuse / 1000.0 + 0.15      # the server started its clock ~a latency after our send
        for lst in (cfg.attack_keys, cfg.debuff_keys, cfg.buff_keys, cfg.heal_keys, cfg.rest_heals, cfg.rules):
            for k in lst or []:
                if getattr(k, "id", 0) == sid:
                    k._ready_at = until
        if self.party is not None and hasattr(self.party, "note_reuse"):
            self.party.note_reuse(sid, until)     # party heals / resurrection are not role entries either
        if sid and sid == cfg.invocation_id:
            self._invoc_ready_at = until          # Invocation's 15 min, as the server states it
        if sid and sid == cfg.spoil_id:
            self._spoil_ready_at = until          # Spoil is not a role entry: its reuse is kept here
        elif sid and sid == cfg.spoil_festival_id:
            self._festival_ready_at = until       # ... and the festival's on its own clock

    def _note_cast(self, now: float) -> None:
        """Bookkeeping for a player cast we just issued: the cast->cast floor, and the refusal check
        (a cast the server refuses never bumps cast_seq -- and it has killed the auto-attack)."""
        self._cast_issued_at = now
        self._cast_issued_seq = self._last_cast_seq
        self._cast_checked = False

    SYS_SPOIL_OK, SYS_UNAFFECTED, SYS_ALREADY_SPOILED = 612, 139, 357

    def _pump_sys(self, now: float) -> None:
        """The server's own verdicts on our spoils (system messages): 612 'Spoil was successful'
        per mob, 139 '<mob> was unaffected by <skill>' per resisted mob, 357 'already spoiled'.
        Without them a festival booked every covered mob as spoiled -- including the ones it
        resisted on, which were then killed unspoiled and unswept."""
        rd = getattr(type(self.frame), "read_sys", None)
        if rd is None:
            return
        try:
            if self._sys_seen is None:
                _, self._sys_seen = self.frame.read_sys(0)
                return
            msgs, self._sys_seen = self.frame.read_sys(self._sys_seen)
        except Exception:
            return
        # A message is {'id': its SEQUENCE number in the ring, 'msg': the system message id}. This
        # read 'id' until 2026-10-28, so no verdict below (cast refusals, spoil results, "cannot
        # move while sitting") ever matched a real message -- the test fakes had the same mix-up.
        for m in msgs or []:
            if m.get("msg") in self.SYS_CAST_VERDICTS:
                self._cast_verdict = (m.get("msg"), now)
            # the server says we SIT while we think we stand (a dropped toggle press): believe it --
            # _sit_sync then presses 'stand'. Not right after our own press: a message already on
            # its way would flip us back.
            if (m.get("msg") == self.SYS_SITTING and not self._sit_sent
                    and now - self._sit_toggled_at > self.SIT_GAP + 1.0 and now - self._sit_fix_at > 5.0):
                self._sit_sent = True
                self._sit_fix_at = now
                log.info("rest: the server says we are sitting -- standing up")
        pend = self._spoil_pending
        if pend is None:
            return
        kind, target, covered, at, ok, failed = pend
        if now - at > 4.0:
            self._spoil_pending = None
            return
        for m in msgs or []:
            sid = m.get("msg")
            if sid == self.SYS_SPOIL_OK:
                ok += 1
                if kind == "spoil":
                    self._spoiled_objs[target] = now
                    self._spoil_confirmed[target] = now
            elif sid == self.SYS_ALREADY_SPOILED:
                if kind == "spoil":
                    self._spoiled_objs[target] = now
                    self._spoil_confirmed[target] = now
            elif sid == self.SYS_UNAFFECTED:
                failed += 1                                   # counted for the log only: a group is
                                                              # spoiled ONCE, a resisted mob stays booked
        self._spoil_pending = (kind, target, covered, at, ok, failed)
        if kind == "festival" and (ok + failed) >= len(covered) and covered:
            log.info("spoil festival: %d of %d spoiled%s", ok, len(covered), (" (%d resisted)" % failed) if failed else "")
            if not failed:                                # the 612s name no mob: only "all of them" is
                for o in covered:                         # known per mob
                    self._spoil_confirmed[o] = now
            self._spoil_pending = None

    def _hostiles_near(self, obj: int, radius: float) -> list:
        """Object ids of the live hostiles within `radius` of the blip `obj` (itself included)."""
        r = self._radar
        tb = self._blip(obj)
        if r is None or tb is None:
            return []
        return [b.obj for b in r.blips
                if b.hostile and not b.dead and ((b.x - tb.x) ** 2 + (b.y - tb.y) ** 2) <= radius * radius]

    def _count_hostiles_near(self, obj: int, radius: float, unspoiled: bool = False) -> int:
        """Live hostiles within `radius` of the blip `obj`; `unspoiled` counts only the ones no
        Spoil / Festival has covered yet (the survivors of a pull do not justify another festival)."""
        objs = self._hostiles_near(obj, radius)
        if unspoiled:
            # (a mob we would not spoil anyway does not justify a festival either)
            objs = [o for o in objs if o not in self._spoiled_objs
                    and self._spoil_wanted(getattr(self._blip(o), "type_id", 0))]
        return len(objs)

    def _spoil_wanted(self, npc_id: int) -> bool:
        """Spoil this monster? Never if it is on the never-spoil list; otherwise yes when the
        spoil-only list is empty or holds it."""
        cfg = self.cfg
        if npc_id in (cfg.spoil_skip_npc_ids or ()):
            return False
        return not cfg.spoil_npc_ids or npc_id in cfg.spoil_npc_ids

    def _festival_ready(self, now: float) -> bool:
        """Is Spoil Festival off its reuse? Our own count from the last cast AND the server's stated
        reuse (whichever ends later)."""
        return now - self._festival_at >= self._festival_reuse_s() and now >= self._festival_ready_at

    FESTIVAL_RADIUS = 200.0    # Spoil Festival's area round its target

    def _festival_on_adds(self, s: Snapshot, now: float) -> bool:
        """MID-FIGHT festival: our target is already spoiled, and SOCIAL ADDS joined in -- mobs that
        hit us or are running at us, unspoiled, within the festival's radius of the target. With at
        least spoil_festival_min of them, cast the festival on the target now so every add dies
        sweepable (one Spoil each as they became the next target cost a cast per mob, and the
        single-target spoil only looked at the group when the fight STARTED). True if it cast / waits."""
        cfg = self.cfg
        if not (cfg.spoil_id and cfg.spoil_festival_id and self._spoiled and self._engaged_obj):
            return False
        if getattr(cfg, "spoil_mode", "auto") == "spoil" or not self._festival_ready(now):
            return False
        tb = self._blip(self._engaged_obj)
        if tb is None or self._radar is None:
            return False
        on_us = set(self._attackers_of(self._self_obj, now)) if self._self_obj else set()
        on_us.update(b.obj for b in self._chasers(now))
        r2 = self.FESTIVAL_RADIUS ** 2
        adds = []
        for o in on_us:
            b = self._blip(o)
            if (b is None or not b.hostile or b.dead or o == self._engaged_obj or o in self._spoiled_objs
                    or o in self._recent_kills):
                continue
            if not self._spoil_wanted(b.type_id):
                continue                                  # the spoil / never-spoil lists hold for adds too
            if (b.x - tb.x) ** 2 + (b.y - tb.y) ** 2 <= r2:
                adds.append(o)
        if len(adds) < max(1, cfg.spoil_festival_min):
            return False
        if not self._in_skill_range(s) or not self._can_afford(cfg.spoil_festival_id, s):
            return False
        if now < self._act_after or now - self._cast_issued_at < cfg.min_skill_period:
            self._wait(0.1)
            return True
        self._note_cast(now)
        self.frame.use_skill(cfg.spoil_festival_id, "spoil festival")
        self._festival_at = now
        covered = [o for o in self._hostiles_near(self._engaged_obj, self.FESTIVAL_RADIUS)
                   if o not in self._spoiled_objs]
        for o in covered:
            self._spoiled_objs[o] = now
        self._spoil_pending = ("festival", self._engaged_obj, covered, now, 0, 0)
        # _spoiled stays True (the target was spoiled already); a refusal un-books only the adds
        self._spoil_issued = (0, covered, now, self._last_cast_seq, "festival")
        log.info("spoil festival mid-fight: %d adds joined round npc %d (%d mobs covered)",
                 len(adds), s.target_npc_id, len(covered))
        self._wait(0.3)
        return True

    def _festival_reuse_s(self) -> float:
        """The festival's reuse from the skill table (10 s), plus a margin; 10.5 s when unknown."""
        rec = skillinfo._load().get(str(self.cfg.spoil_festival_id)) if self.cfg.spoil_festival_id else None
        reuse = int(rec.get("reuse", 10000)) if rec else 10000
        return reuse / 1000.0 + 0.5

    def _corpse_step(self, s: Snapshot, now: float, casting: bool) -> bool:
        """The corpse phase of our own kill (5c): cast the queued corpse skills (Sweeper first) on
        the corpse in order, then release it. True while it owns the tick."""
        cfg = self.cfg
        cb = self._blip(self._corpse_obj)
        # A corpse cast in flight (the sweep): nothing else until it lands. The hold ends when
        # the server's stated cast time is up (0.5 s for Sweeper), so this is the real pace of
        # the corpse phase -- it used to sit out min_skill_period (2 s in a tuned profile) after
        # every sweep, which was most of the 3 s 'kill -> loot' delay a spoiler saw.
        if casting and now - self._corpse_since <= cfg.corpse_timeout:
            self._wait(0.15)
            return True
        if (cb is None or not self._corpse_skills_left
                or now - self._corpse_since > cfg.corpse_timeout):
            corpse = self._corpse_obj
            self._corpse_obj = 0
            self._corpse_skills_left = []
            # Release the corpse -- but only if it IS what is selected. The player often clicks
            # the next mob while the sweep lands; untargeting blindly cancelled THEIR pick, and
            # the character visibly selected, dropped and re-selected the same mob. Acquisition
            # selects its own pick regardless, so a foreign selection costs nothing.
            if s.target_obj == corpse:
                self.frame.untarget()
            self.state = "loot" if cfg.loot else "idle"
            self._wait(0.1)
            return True
        # SWEEP gate: Sweeper only works on a SPOILED (sweepable, blue-glow) corpse. The DLL flags
        # that via the Die packet's sweepable bit (blip.sweepable). If the next queued skill is the
        # sweep and the corpse isn't confirmed sweepable yet, wait briefly for the Die packet; if
        # it's still not sweepable after a short grace, the spoil resisted -> skip the sweep.
        if self._corpse_skills_left[0] == cfg.sweep_id and not cb.sweepable:
            # The sweepable bit rides the Die packet, the same packet that flags the blip dead. So
            # a blip already DEAD without the bit is a resisted spoil -- final, no reason to wait.
            # Only a death known from HP 0 alone (Die packet still in flight) earns the grace.
            # (Waiting 1.5 s on every resisted corpse was most of the target-switch delay a
            # spoiler saw with three mobs on him.)
            if not cb.dead and now - self._corpse_since < 1.5:
                self._wait(0.2)
                return True
            self._corpse_skills_left.pop(0)           # nothing to sweep -> don't waste the cast
            # Two causes look the same here: the Die packet's bit means "spoil items were rolled", so
            # a spoil the server CONFIRMED can still leave a plain corpse when its drop roll came up
            # empty (3 of 7 confirmed spoils, 2026-11-08). "spoil resisted" for those read as a bug.
            ok_at = self._spoil_confirmed.pop(self._corpse_obj, None)
            if ok_at is not None and now - ok_at < 300:
                log.info("no sweep on obj %d -- it was spoiled, but no spoil drop this time", self._corpse_obj)
            else:
                log.info("no sweep on obj %d -- the spoil did not land", self._corpse_obj)
            self._wait(0.1)
            return True
        # CONDITIONS: a corpse skill can be gated ("Corpse Life Drain only if my HP < 80%"); one
        # whose conditions fail right now is dropped from the queue, the next one gets its turn.
        conds = getattr(cfg, "corpse_conditions", None) or {}
        while self._corpse_skills_left and (not self._conditions_pass(
                conds.get(self._corpse_skills_left[0]) or conds.get(str(self._corpse_skills_left[0])) or [], s)
                or not self._can_afford(self._corpse_skills_left[0], s)):
            log.debug("corpse skill #%d skipped -- conditions not met / no MP", self._corpse_skills_left.pop(0))
        if not self._corpse_skills_left:
            self._wait(0.1)                           # the block above releases the corpse next tick
            return True
        if s.target_obj != self._corpse_obj:      # select the corpse before casting on it
            self.frame.target_object(self._corpse_obj)
            self._wait(0.3)
            return True
        # cast -> cast keeps the hard floor (min_skill_period, the client-safety contract);
        # cast -> release above only waits for the cast itself.
        if now - self._corpse_cast_at < cfg.min_skill_period:
            self._wait(0.15)
            return True
        sid = self._corpse_skills_left.pop(0)
        self.frame.use_skill(sid, "corpse")
        self._corpse_cast_at = now
        if sid == cfg.sweep_id:
            self._assist_swept[self._corpse_obj] = now   # the glow stays after a sweep: never sweep it twice
        log.debug("corpse skill #%d on obj %d (%d left)",
                 sid, self._corpse_obj, len(self._corpse_skills_left))
        self._wait(0.25)
        return True
        return False

    # ------------------------------------------------------------------ ASSIST mode
    _VK = {"F%d" % i: 0x6F + i for i in range(1, 13)}
    _VK.update({"INSERT": 0x2D, "DELETE": 0x2E, "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
                "PAUSE": 0x13, "SCROLL": 0x91, "NUM0": 0x60, "NUM1": 0x61, "NUM2": 0x62, "NUM3": 0x63,
                "NUM4": 0x64, "NUM5": 0x65, "NUM6": 0x66, "NUM7": 0x67, "NUM8": 0x68, "NUM9": 0x69,
                "NUMMUL": 0x6A, "NUMADD": 0x6B, "NUMSUB": 0x6D, "NUMDIV": 0x6F})

    @classmethod
    def vk_of(cls, name: str) -> int:
        """A key name from the config ('F9', 'NUM5', 'INSERT', or a hex/decimal code) -> VK, 0 = none."""
        n = (name or "").strip().upper()
        if not n or n in ("NONE", "OFF", "-"):
            return 0
        if n in cls._VK:
            return cls._VK[n]
        try:
            return int(n, 0) & 0xFF
        except ValueError:
            return 0

    def _hotkeys_pump(self, now: float) -> None:
        """Ask the DLL to watch the configured keys (re-sent when the config changes) and act on
        presses: toggle assist, sweep now. Keys reach us only while the game window is in front."""
        fr = self.frame
        # methods on the CLASS, not the instance: a test frame that records every attribute through
        # __getattr__ would otherwise log a phantom 'read_hotkey' command on every tick
        if not (hasattr(type(fr), "read_hotkey") and hasattr(type(fr), "watch_hotkeys")):
            return
        cfg = self.cfg
        keys = (self.vk_of(cfg.assist_key_toggle), self.vk_of(cfg.assist_key_sweep),
                self.vk_of(cfg.assist_key_rebuff))
        if keys != self._hk_watch_key:
            try:
                fr.watch_hotkeys(keys)
                self._hk_watch_key = keys
            except Exception:
                return
        try:
            seq, vk, mods = fr.read_hotkey()
        except Exception:
            return
        if self._hk_seq is None:
            self._hk_seq = seq                                     # presses before we started are not ours
            return
        if seq == self._hk_seq:
            return
        self._hk_seq = seq
        if vk and vk == keys[0]:
            self._assist_on = not self._assist_on
            log.info("assist %s (hotkey)", "ON" if self._assist_on else "OFF")
            if self.copilot is not None:
                self.copilot.bus.publish("assist_toggle", on=self._assist_on)
        elif vk and vk == keys[1]:
            self._assist_force_until = now + 20.0
            self._assist_swept.clear()
            log.info("assist: sweep now (hotkey)")
        elif vk and vk == keys[2]:
            ok = self.party is not None and self.party.rebuff_now(now)
            log.info("rebuff now (hotkey)%s", "" if ok else " -- the Party buffs list is empty")

    def _player_idle(self, s: Snapshot, now: float) -> bool:
        """The rule everything in assist follows: act only in the player's pauses. Not idle while
        a live hostile is selected and fought (our swings, hits on us, a cast), while a dialog or a
        shop window is open, or within assist_idle_after of the player's last own action packet
        (the DLL stamps those; an older DLL leaves it 0 and only the fight signs count)."""
        cfg = self.cfg
        if now < self._assist_force_until:
            return True
        if s.has_target and s.target_hostile and not s.target_dead:
            # a live hostile is selected: fighting unless nothing has happened for a while
            if (now - self._swing_at < 2.5 or now - self._dmg_at < 2.0 or self.frame.is_casting(now)
                    or now - self._atk_sent_at < 2.5):
                self._assist_fight_at = now
                return False
        modal = False
        if hasattr(type(self.frame), "modal_open"):
            try:
                modal = bool(self.frame.modal_open())
            except Exception:
                modal = False
        if modal:
            return False
        act = getattr(self.frame, "player_act_ms", None) if hasattr(type(self.frame), "player_act_ms") else None
        if act is not None:
            try:
                ms = int(act() or 0)
            except Exception:
                ms = 0
            if ms:
                import ctypes
                since = (ctypes.windll.kernel32.GetTickCount() - ms) & 0xFFFFFFFF
                if since < cfg.assist_idle_after * 1000.0:
                    return False
        return True

    def _own_action(self) -> None:
        """The support ladder's OWN step just cast, selected or walked (a dance, a self buff, my heal,
        a cure, Invocation, a herb walk): that replaces the server's follow, exactly like a party
        cast does -- so tell the controller (party._intent_changed), and the next far-from-the-leader
        tick clicks follow again AT ONCE. Without it the controller still believed in the old follow
        and waited out its 6 s stall check: the bladedancer stood after every dance round and set
        off a median 7 s after the leader (1 s otherwise; session 2026-11-03 14:30-15:58)."""
        if self.party is not None:
            self.party._intent_changed()

    def _party_tick(self, s: Snapshot, now: float, casting: bool) -> None:
        """The support role's ladder: survive, cure myself, then the party controller."""
        cfg = self.cfg
        if self._dead_hold(s):                  # the death handler (stop / village / hold) -- a
            return                              # resurrection offer is answered by maybe_accept
        self.state = "party"                    # (after: _dead_hold keys its 'just died' on state)
        if self._survival(s):
            return
        # MY OWN low-HP heals (keys.heal, target self) -- the farm ladder's step 2, which the party
        # ladder never reached: the elder healed everyone but itself (2026-09-21). Before the
        # controller, so the self selection it needs is not taken back by follow / assist.
        if not casting and self._heal(s):
            return self._own_action()
        if self._emergency_items(s, now):
            return
        if self._cures(s, now):
            return self._own_action()
        # BUFF ITEMS (cocktails, scrolls) on their timers -- the party ladder never reached the
        # farm's step 2b, so they were never used in party mode (2026-10-01)
        if not casting and (self._keep_toggles(s, now) or self._buff_items(now)):
            return
        if self.party is None:
            self.state = "party-off"
            self._wait(1.0)
            return
        # mode == "party" IS the switch: a profile saved with `party.enabled: false` next to
        # `mode: party` left the support standing still ("party-off", 2026-09-20)
        self.party.cfg.enabled = True
        # INVOCATION: our MP channel, when nobody needs us -- and then nothing else while it runs
        if cfg.invocation_id:
            try:
                self.party._read()
                needed = self._support_needed(s, now)
            except Exception:
                needed = True
            if self._invocation_step(s, now, start_ok=not needed and not casting, keep_ok=not needed):
                return self._own_action()
        # HERBS for the support: low MP (or HP) and a herb near where the farmer kills -- it walks
        # a little further than a farmer would; never while someone needs a heal
        if cfg.herbs and not casting and not self._sitting:
            try:
                self.party._read()
                free = not self._support_needed(s, now)
            except Exception:
                free = False
            if free and self._herb_step(s, now, reach=max(cfg.herb_range, self.SUPPORT_HERB_REACH)):
                return self._own_action()
        if self._rest_with_leader(s, now, casting):
            return
        # a SELF-buff waiting for our own selection casts BEFORE the controller can re-select the
        # leader (follow / assist) -- it used to lose the selection every tick and never land
        if self._buff_pending is not None and not casting and cfg.assist_buffs and self._maybe_buff(s):
            return self._own_action()
        # 'idle' = not casting. Being HIT does not stop the support: a mob on the buffer 1300 units
        # behind the leader left it standing still, 675 -> 310 HP (2026-09-20); following runs it
        # to the leader, who protects it (see PROTECT in the farm ladder).
        idle = not casting or (self.party._pending is not None)
        if self.party.maybe_act(s, now, idle=idle):
            return
        if casting:
            self._wait(0.2)
            return
        if cfg.assist_buffs and self._maybe_buff(s):          # my own buffs between casts
            self._own_action()
            return
        self._wait(0.4)

    def _assist_tick(self, s: Snapshot, now: float, casting: bool) -> None:
        cfg = self.cfg
        if not self._assist_on:
            self.state = "assist-off"
            self._wait(0.5)
            return
        self.state = "assist"
        if s.max_hp and s.cur_hp <= 0:                     # dead: the player handles that
            self._wait(1.0)
            return
        # ALWAYS: the things that touch neither the target nor the position
        if self._survival(s):
            return
        if self._emergency_items(s, now):
            return
        if not casting and (self._keep_toggles(s, now) or self._buff_items(now)):
            return
        idle = self._player_idle(s, now)
        if cfg.assist_cures and self._cures(s, now, select_ok=idle):
            return
        # the summon: "attack my target" goes out at once (a pet command); its heals / buffs need
        # the pet selected, so those wait for a pause
        if cfg.assist_summon and self.summon is not None and self.summon.cfg.enabled:
            if self.summon.maybe_act(now, player_casts_ok=idle and not casting, heal_ok=idle):
                return
        if casting:
            self._wait(0.2)
            return
        # REBUFF (the hotkey / the console button): the player asked for it, so the round runs
        # without waiting for a pause -- then their selection is given back, as after a sweep
        if self.party is not None and (self.party.round_active() or self.party._pending is not None):
            if not self._assist_prev_target and s.target_obj and not self._selected_self(s):
                self._assist_prev_target = s.target_obj
            if self.party.round_tick(s, now):
                self.state = "assist-rebuff"
                self._wait(0.3)
                return
        if not idle:
            self._assist_corpse = 0                       # a sweep in progress yields to the player
            self._wait(0.25)
            return
        # IDLE: sweep, loot, buffs -- one action per tick, then restore the player's selection
        if cfg.assist_sweep and self._sweep_corpses(s, now, reach=cfg.assist_sweep_range, walk=cfg.assist_sweep_walk, restore=True):
            return
        if cfg.assist_loot and cfg.loot and not casting and self._loot_step():
            self.state = "assist-loot"
            return
        if cfg.assist_buffs and (self._maybe_buff(s) or self._rest_heal(s)):
            return
        if self._assist_resume_fight(s, now):
            return
        if self._assist_prev_target and s.target_obj != self._assist_prev_target:
            prev = self._blip(self._assist_prev_target)
            self._assist_prev_target = 0
            if prev is not None and not prev.dead:
                self.frame.target_object(prev.obj)         # give the player their selection back
                self._wait(0.3)
                return
        self._assist_prev_target = 0
        self._wait(0.4)

    def _assist_resume_fight(self, s: Snapshot, now: float) -> bool:
        """BACK TO THE FIGHT after a mid-fight sweep. Selecting the corpse cancelled the auto-attack
        on the server, and giving the selection back does not restart it -- with an AoE pull the
        player's own mob was often dead already, nothing was restored, and the spoiler stood among
        live mobs (2026-10-09). The mob to return to: the player's previous target if it lives,
        else whatever is hitting us, else a mob running at us. Select it, then attack."""
        if not self._assist_resume:
            return False
        if now - self._assist_resume > 12.0:
            self._assist_resume = 0.0
            return False
        tgt = None
        prev = self._blip(self._assist_prev_target) if self._assist_prev_target else None
        if prev is not None and prev.hostile and not prev.dead:
            tgt = prev
        if tgt is None and self._self_obj:
            tgt = self._aggro_blip(self._self_obj, now)
        if tgt is None:
            ch = self._chasers(now)
            tgt = ch[0] if ch else None
        if tgt is None:
            self._assist_resume = 0.0                     # nothing left alive on us: the fight is over
            return False
        if s.target_obj != tgt.obj:
            self.frame.target_object(tgt.obj)
            self._wait(0.3)
            return True
        self._assist_resume = 0.0
        self._assist_prev_target = 0
        self.frame.attack()
        self._atk_sent_at = now
        log.info("assist: back to the fight -- attacking obj %d (npc %d)", tgt.obj, tgt.type_id)
        self._wait(0.3)
        return True

    def _sweep_corpses(self, s: Snapshot, now: float, reach: float, walk: bool, restore: bool) -> bool:
        """Sweep the spoiled corpses around us, nearest first: select, Sweeper (its exact cast
        hold paces the next), next corpse. Walks to a corpse beyond Sweeper's reach when `walk`
        and it is within `reach`. `restore`: remember the selection we found and give it back
        afterwards (assist mode). Returns True while busy. Used by Farm (sweep-all) and Assist."""
        cfg = self.cfg
        r = self._radar
        if r is None or not cfg.sweep_id:
            return False
        if self.frame.is_casting(now):
            self._wait(0.15)
            return True
        # the corpse in hand: selected? cast. (Sweeper turns the corpse plain: sweepable drops.)
        if self._assist_corpse:
            cb = self._blip(self._assist_corpse)
            if cb is None or not cb.sweepable or now - self._assist_corpse_at > 12.0 or self._assist_corpse in self._assist_swept:
                self._assist_corpse = 0
            elif s.target_obj != self._assist_corpse:
                d = r.dist(cb)
                if d > 60 and walk and d <= reach:
                    if self._walk_due(now):
                        self._walk_toward(cb.x, cb.y, stop_short=40)
                        self._last_move = now
                        self._last_move_pos = self._pos
                    self._wait(0.4)
                    return True
                self.frame.target_object(self._assist_corpse)
                self._wait(0.3)
                return True
            else:
                if not self._can_afford(cfg.sweep_id, s):
                    self._assist_corpse = 0
                    return False
                self._note_cast(now)
                self.frame.use_skill(cfg.sweep_id, "sweep")
                self._assist_swept[self._assist_corpse] = now
                log.info("assist: sweeping corpse %d", self._assist_corpse)
                self._assist_corpse = 0
                self._wait(0.3)
                return True
        # pick the next spoiled corpse
        for o, t in list(self._assist_swept.items()):
            if now - t > 60:
                del self._assist_swept[o]
        if not walk:
            reach = min(reach, 60)
        best, bd = None, 1e9
        for b in r.blips:
            if b.dead and b.sweepable and b.obj not in self._assist_swept and b.obj != self._corpse_obj:
                d = r.dist(b)
                if d <= reach and d < bd:
                    best, bd = b, d
        if best is None:
            return False
        if restore and not self._assist_prev_target and s.has_target and s.target_obj != best.obj and not s.target_dead:
            self._assist_prev_target = s.target_obj            # remember what the player had selected
        if restore and not self._assist_resume and (now - self._assist_fight_at < 5.0 or self._under_fire(now)):
            self._assist_resume = now                          # mid-fight sweep: the fight resumes after it
        self._assist_corpse = best.obj
        self._assist_corpse_at = now
        self._wait(0.1)
        return True

    def _disabled_now(self) -> bool:
        """A stun / sleep / paralysis / fear on us right now (from the buff bar; ids from the server's
        skill XMLs). While it is on, a click does nothing; the moment it drops, a person clicks."""
        if not self._disable_set:
            ids = frozenset()
            for cat in ("stun", "sleep", "paralysis", "fear"):
                ids |= debuffs.ids_for(cat)
            self._disable_set = ids or frozenset({0})
        return any(b.skill_id in self._disable_set for b in self._active_buffs())

    POLE_MAX_EXTRA = 4              # the server hits the target + at most 4 more per swing

    def _pole_targets(self, radius: float = 0.0) -> list:
        """Live hostiles within the weapon's reach of US (the server measures from the attacker,
        not from the target)."""
        r = self._radar
        if r is None:
            return []
        reach = radius or float(self.cfg.pole_radius)
        return [b for b in r.blips if b.hostile and not b.dead and b.obj not in self._recent_kills
                and r.dist(b) <= reach]

    def _pole_hits(self, facing_obj: int, at=None) -> int:
        """How many mobs a swing would hit if we faced `facing_obj` from `at` (our position by
        default): the target itself plus everyone inside the cone, capped like the server."""
        import math
        r = self._radar
        tb = self._blip(facing_obj)
        if r is None or tb is None:
            return 0
        ox, oy = at if at is not None else (r.x, r.y)
        fx, fy = tb.x - ox, tb.y - oy
        flen = (fx * fx + fy * fy) ** 0.5
        if flen < 1:
            return 1
        fx, fy = fx / flen, fy / flen
        half = math.cos(math.radians(self.cfg.pole_angle / 2.0))
        reach = float(self.cfg.pole_radius)
        n = 0
        for b in self._radar.blips:
            if not b.hostile or b.dead or b.obj in self._recent_kills:
                continue
            dx, dy = b.x - ox, b.y - oy
            d = (dx * dx + dy * dy) ** 0.5
            if d > reach:
                continue
            if b.obj == facing_obj or d < 1:
                n += 1
                continue
            if (dx * fx + dy * fy) / d >= half:        # inside the 120-degree cone
                n += 1
        return min(n, self.POLE_MAX_EXTRA + 1)

    def _pole_best_target(self, now: float):
        """The mob to face: the one whose direction catches the most others. Ties go to the one we
        are already fighting (no pointless re-selecting), then to the nearest."""
        r = self._radar
        near = self._pole_targets()
        if r is None or len(near) < 2:
            return None
        best, score = None, 0
        for b in near:
            n = self._pole_hits(b.obj)
            if n > score or (n == score and best is not None and b.obj == self._engaged_obj):
                best, score = b, n
        return (best, score) if best is not None else None

    def _pole_step(self, s: Snapshot, now: float) -> bool:
        """SURROUNDED -> step back so they re-form in front of us. The direction is away from the
        cluster's centre; the distance is pole_backstep. Geodata-routed like every other walk, and
        never toward more monsters. Returns True when it owns the tick."""
        cfg = self.cfg
        r = self._radar
        if not cfg.pole_backstep or r is None or now - self._pole_step_at < cfg.pole_step_every:
            return False
        near = self._pole_targets(radius=max(cfg.pole_radius * 2.5, 220))
        if len(near) < max(2, cfg.pole_min_targets):
            return False
        best = self._pole_best_target(now)
        covered = best[1] if best else 0
        if covered >= min(len(near), self.POLE_MAX_EXTRA + 1):
            return False                                   # already hitting everything we could
        if covered < 1:
            # NOBODY is in reach yet: they are still running at us and will bunch up on their own.
            # Stepping now only pushes them further and costs the gather wait -- every step in the
            # first live session said "a swing would hit 0" (2026-09-23).
            return False
        if not (self._swing_at > self._engaged_since or self._under_fire(now)):
            # HIT THEM FIRST. The opening swing is the pull: with a pole it lands on everything in
            # the cone, so the mobs aggro and run at US -- and only then is their shape worth
            # measuring. Repositioning before the first swing rearranges mobs that are not even
            # coming yet.
            return False
        cx = sum(b.x for b in near) / len(near)
        cy = sum(b.y for b in near) / len(near)
        ax, ay = r.x - cx, r.y - cy                        # away from the pack
        alen = (ax * ax + ay * ay) ** 0.5
        if alen < 1:                                       # standing in the middle of them: any way out
            tb = near[0]
            ax, ay = r.x - tb.x, r.y - tb.y
            alen = (ax * ax + ay * ay) ** 0.5 or 1.0
        tx = int(r.x + ax / alen * cfg.pole_backstep)
        ty = int(r.y + ay / alen * cfg.pole_backstep)
        geo = getattr(self, "_geo", None)
        if geo is not None and geo.available:
            try:
                if not geo.can_move(int(r.x), int(r.y), r.z if r.z is not None else 0, tx, ty):
                    return False                           # a wall behind us: stand and fight
            except Exception:
                pass
        self._pole_step_at = now
        self._pole_gather_until = now + cfg.pole_gather_s
        self._walk_toward(tx, ty, precise=True)
        self._last_move = now
        self._last_move_pos = self._pos
        self.state = "pole-step"
        if now - self._pole_said > 10.0:
            self._pole_said = now
            log.info("polearm: %d mobs around me, a swing would hit %d -- stepping back %d so they line up",
                     len(near), covered, cfg.pole_backstep)
        self._wait(0.4)
        return True

    def _melee_click(self, s: Snapshot, now: float) -> None:
        """Click attack the way a hand does. ONCE on a fresh mob (the client auto-attacks from then
        on); at once when a disabling debuff on us ends (the auto-attack died with it); and when our
        swings have stopped -- within 1.5 s while something is hitting us (no dawdling with three
        mobs on us), ~3 s when calm. Never into a stun. Polls every 0.3 s otherwise (no packet)."""
        cfg = self.cfg
        # POLEARM: step back when they have surrounded us, and let them close before swinging
        if cfg.pole_mode and self._engaged_obj and not self._disabled_now():
            if now < self._pole_gather_until:
                # the runners are the point of the wait: end it as soon as none is still out of reach
                inbound = [b for b in self._chasers(now) if self._radar.dist(b) > cfg.pole_radius]
                if self._chasing and not inbound:
                    self._pole_gather_until = 0.0
                else:
                    self.state = "pole-gather"
                    self._wait(0.2)
                    return
            if self._pole_step(s, now):
                return
            best = self._pole_best_target(now)
            if (best is not None and best[0].obj != self._engaged_obj
                    and best[1] > self._pole_hits(self._engaged_obj)):
                # face the mob that catches the most: with a pole the damage is shared anyway, so
                # switching costs nothing and a swing lands on two or three instead of one
                self._begin_engage(best[0], now)
                self.frame.target_object(best[0].obj)
                self.state = "fight"
                self._wait(0.3)
                return
        disabled = self._disabled_now()
        was = self._disabled_prev
        self._disabled_prev = disabled
        refused = False
        if (not self._cast_checked and self._cast_issued_at and now - self._cast_issued_at > 1.2
                and self._last_cast_seq == self._cast_issued_seq):
            # the cast we issued never CONFIRMED (no MP / range / silenced): the server already
            # swapped our attack intention for the cast -> the weapon stopped. Click it back now.
            self._cast_checked = True
            refused = True
            log.info("a cast was refused (no confirmation) -- clicking attack again")
        if disabled:
            click = False
        elif refused:
            click = True
        elif was or self._atk_sent_for != self._engaged_obj:
            click = now >= self._act_after           # fresh mob / stun just ended -> click (hand delay first)
        else:
            pressed = (now - self._dmg_at < cfg.combat_hold
                       or bool(self._self_obj and self._attackers_of(self._self_obj, now)))
            gap = 1.5 if pressed else 3.0
            click = now - max(self._swing_at, self._atk_sent_at) > gap
        if click:
            self.frame.attack()
            self._atk_sent_at = now
            self._atk_sent_for = self._engaged_obj
            self._swing_at = now                     # give the click time to turn into a swing
        self._wait(0.3)

    def _fire_attack(self, k: Cast, now: float, period: float, why: str) -> bool:
        k._last = now
        self._last_attack_key = now
        self._note_cast(now)
        # remember this issue so _attack can tell next tick whether it actually CONFIRMED (cast_seq
        # advanced) -- if not, we're out of MP/range and fall back to the weapon.
        self._atk_issued_at = now
        self._atk_issued_seq = self._last_cast_seq
        self._atk_issued_key = k
        k.fire(self.frame)
        log.debug("%s %s", why, k.label())
        if self.copilot is not None:
            self.copilot.log.log("skill", skill_id=(k.id or k.vk), target_id=self._engaged_obj, why=why)
        # NOT a full period: the confirmation (cast time, reuse, the kill) must be seen promptly;
        # `_last_attack_key` + period still gates the next cast
        self._wait(min(period, 0.15))
        return True

    # --- radius mode: return to the anchor when there's nothing to do ---

    def _patrolling(self) -> bool:
        return bool(self.cfg.patrol and len(self.cfg.waypoints) > 1 and not self._patrol_off)

    PATROL_FAR = 5000          # the nearest patrol point this far away at START = a route from elsewhere
    PATROL_ZONE_NEAR = 800     # a patrol point this close to a farm area belongs to it

    def _patrol_stale(self, x: float, y: float) -> str:
        """Why the saved patrol route does not belong where we stand ('' = it does): with farm
        areas drawn, fewer than two points in or near them; without, the nearest point is far."""
        pts = [p for p in (self._waypoint(i) for i in range(len(self.cfg.waypoints))) if p]
        if len(pts) < 2:
            return ""
        zones = self._polys(self.cfg.hunt_zones)
        if zones:
            near = [p for p in pts if any(zonepath.dist_to_poly(p[0], p[1], z) <= self.PATROL_ZONE_NEAR
                                          for z in zones)]
            if len(near) < 2:
                return "only %d of them in or near the farm area(s)" % len(near)
            return ""
        nearest = min(((p[0] - x) ** 2 + (p[1] - y) ** 2) ** 0.5 for p in pts)
        if nearest > self.PATROL_FAR:
            return "the nearest is %.0f away" % nearest
        return ""

    def _radius(self) -> int:
        """The farm circle around the anchor. Patrolling needs one (it is what 'this point is clear'
        means), so fall back to a sane default when the user left farm_range at 'anywhere'."""
        cfg = self.cfg
        if cfg.farm_range:
            return cfg.farm_range
        return cfg.PATROL_DEFAULT_RADIUS if self._patrolling() else 0

    def _waypoint(self, i: int):
        """Waypoint i as (x, y), or None if the list is malformed."""
        try:
            return tuple(waypoint_xy(self.cfg.waypoints[i % len(self.cfg.waypoints)]))
        except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError):
            return None

    def _advance_waypoint(self, now: float) -> None:
        """This point is reached (or skipped) -- make the NEXT one the anchor and head there.
        pingpong: 1 2 3 2 1 2 3 ...; loop: 1 2 3 1 2 3 ..."""
        n = len(self.cfg.waypoints)
        if (self.cfg.patrol_mode or "pingpong") == "pingpong" and n > 2:
            if not 0 <= self._wp + self._wp_dir < n:
                self._wp_dir = -self._wp_dir             # the end of the line: turn round
            self._wp = (self._wp + self._wp_dir) % n
        else:
            self._wp = (self._wp + 1) % n
        nxt = self._waypoint(self._wp)
        if nxt is None:
            return
        self._anchor = nxt
        self._idle_since = now
        self._wp_best_d = 1e9             # fresh stuck-guard for the new leg
        self._wp_progress_at = now
        log.info("patrol: moving to waypoint %d/%d (%d, %d)",
                 self._wp + 1, len(self.cfg.waypoints), nxt[0], nxt[1])

    AFK_WAKE_RADIUS = 150      # a hostile this close during an afk hold ends the hold (it is about to hit)
    PATROL_ARRIVE = 120        # within this of a waypoint = reached it -> head for the next one
                               # (200 turned round a third of the way short on a route of points
                               # 650 apart, 2026-10-23)
    PATROL_STUCK = 20.0        # no progress toward the waypoint for this long -> skip it
    PATROL_BEHIND = 150        # a mob more than this far BEHIND us on a leg is not picked ...
    PATROL_NEAR = 300          # ... unless it is this close anyway

    def _recenter_or_hold(self, now: float) -> None:
        """Called when no mob is targetable. PATROLLING: keep walking the route (no waiting -- the
        loop is continuous, see _patrol_step). Single-spot radius mode: walk back to the anchor
        if we've drifted out of the circle or the area's been clear for recenter_seconds; else hold."""
        cfg = self.cfg
        if self._patrolling():
            self._patrol_step(now)
            return
        # FARM AREAS drawn on the map: outside them -> walk back into the nearest; inside and clear
        # for recenter_seconds -> to its centre, where the most of it is in view
        r = self._radar
        home = self._zone_home(r.x, r.y) if r is not None and (r.x or r.y) else None
        if home is not None:
            hx, hy, inside = home
            if inside and self._seek_far_mob(now):
                return
            d = ((r.x - hx) ** 2 + (r.y - hy) ** 2) ** 0.5
            if not inside:
                self._idle_since = now
            elif self._idle_since == 0.0:
                self._idle_since = now
            cleared = bool(cfg.recenter_seconds) and now - self._idle_since > cfg.recenter_seconds
            if (not inside or cleared) and d > 200:
                self.state = "return"
                if self._walk_due(now):
                    self._walk_toward(hx, hy)
                    self._last_move = now
                    self._last_move_pos = self._pos
                    log.info("nothing to farm -- %s the farm area", "back into" if not inside else "to the middle of")
                self._wait(0.6)
                return
            self._wait(1.0)
            return
        radius = self._radius()
        if radius and self._anchor is not None:
            r = self._radar
            if r is not None and (r.x or r.y):
                ax, ay = self._anchor
                d = ((r.x - ax) ** 2 + (r.y - ay) ** 2) ** 0.5
                drifted = d > radius
                # the 'area is clear' timer counts only while we are inside the circle; while
                # walking back it must not run (it would otherwise expire mid-walk)
                if drifted:
                    self._idle_since = now
                    idle_for = 0.0
                else:
                    if self._idle_since == 0.0:
                        self._idle_since = now
                    idle_for = now - self._idle_since
                cleared = bool(cfg.recenter_seconds) and idle_for > cfg.recenter_seconds
                if (drifted or cleared) and d > 200:
                    self.state = "return"
                    if self._walk_due(now):
                        # hop back (routing round walls) rather than one long straight move -- this
                        # walk was a straight line before, a classic place to jam on a doorway
                        self._walk_toward(ax, ay)
                        self._last_move = now
                        self._last_move_pos = self._pos
                        log.info("nothing to farm (%.0fs idle, %.0f from center) -- returning", idle_for, d)
                    self._wait(0.6)
                    return
            elif self._idle_since == 0.0:
                self._idle_since = now
        self._wait(1.0)     # genuinely nothing in range; hold

    def _patrol_step(self, now: float) -> None:
        """Continuous patrol: walk toward the current waypoint; the moment we are within
        PATROL_ARRIVE of it, take the next one -- no stopping, no clear-timer. Mobs met along the
        way are fought (acquisition uses a circle around US while patrolling) and the walk resumes
        from wherever the fight ended. A waypoint we make no progress toward for PATROL_STUCK
        seconds (wall, unreachable point) is skipped so the loop can never wedge on one leg."""
        r = self._radar
        if r is None or not (r.x or r.y) or self._anchor is None:
            self._wait(1.0)
            return
        ax, ay = self._anchor
        d = ((r.x - ax) ** 2 + (r.y - ay) ** 2) ** 0.5
        # the stuck clock runs only while we WALK the route: a fight (or loot, rest, buffs) in
        # between used to count as "no progress" -- two kills on the way and a waypoint 1100 away
        # was skipped after 20 s (2026-10-23)
        if now - self._patrol_at > 3.0:
            self._wp_best_d = d
            self._wp_progress_at = now
        self._patrol_at = now
        if d <= self.PATROL_ARRIVE:
            self._advance_waypoint(now)
            ax, ay = self._anchor
            d = ((r.x - ax) ** 2 + (r.y - ay) ** 2) ** 0.5
        if d < self._wp_best_d - 50:                       # got meaningfully closer -> progress
            self._wp_best_d = d
            self._wp_progress_at = now
        elif now - self._wp_progress_at > self.PATROL_STUCK:
            log.info("patrol: no progress toward waypoint %d for %.0fs (%.0f away) -- skipping it",
                     self._wp + 1, now - self._wp_progress_at, d)
            self._advance_waypoint(now)
            ax, ay = self._anchor
        self.state = "patrol"
        # re-issue the hop only when our position actually updated (or after a timeout): re-sending
        # move_to from a stale position cancels the walk in progress
        if self._walk_due(now):
            self._walk_toward(ax, ay)
            self._last_move = now
            self._last_move_pos = self._pos
        self._wait(0.6)

    # --- loot -----------------------------------------------------------

    LOOT_RESUME_GAP = 3.0    # no loot tick for this long = looting was interrupted (see _loot_step)
    LOOT_NEAR = 150.0        # a drop this close is picked without a real walk ...
    LOOT_CLICK_NEAR = 0.12   # ... the pause after its click (0.3 for a walk)
    LOOT_ANSWER_NEAR = 0.6   # ... re-clicked if still there after this (1.2 + travel for a walk)
    LOOT_POLL = 0.08         # radar poll while a clicked drop has not vanished yet

    def _loot_step(self) -> bool:
        """Grab the nearest ground item in loot_range by issuing PICKUP -- the game paths the
        character to it exactly like a manual click. Success = the item vanishing from the radar.
        loot_item_tries is a TOTAL budget of pickup attempts PER KILL (so '5' means ~5 attempts
        then move on, not 5 per drop); a single drop that won't come is given up after 3 tries so
        the budget goes to other drops. Returns False when the budget's spent or nothing's in range."""
        radar = self._radar
        if radar is None:
            return False
        # never picked up: the user's skip list, plus the mana herbs while a support needs them more
        skip = set(self.cfg.loot_skip_ids or ())
        if self.cfg.herbs and self.cfg.herb_mp_at:
            try:
                if self._mana_herbs_left(self.frame.read()):
                    skip |= self.HERBS_MANA | {self.HERB_RECOVERY}
            except Exception:
                pass
        # the per-kill budget, but never less than two tries per drop actually lying in range: a
        # group kill leaves 15 drops, and a fixed 12 walked away from the last few every time
        in_range = sum(1 for b in radar.blips if b.is_item and radar.dist(b) <= self.cfg.loot_range
                       and b.type_id not in skip)
        self._loot_seen = max(getattr(self, "_loot_seen", 0), in_range)      # the most drops this phase saw
        if self._loot_tries >= max(self.cfg.loot_item_tries, 2 * self._loot_seen + 2):
            return False                                  # total loot budget spent
        best, bd = None, float("inf")
        now_ = time.monotonic()
        # LOOTING WAS INTERRUPTED (a recharge wait, a rest, a defence): the drop clicked before it
        # still had its clock running, and the first loot tick after a 35 s wait gave it up at once
        # ("walked, still not ours" -- 20 s on one drop). A gap means a fresh click and clock.
        if now_ - self._loot_tick_at > self.LOOT_RESUME_GAP:
            self._loot_last = 0
            self._loot_here = None
            self._loot_eta = 0.0
        self._loot_tick_at = now_
        if self._loot_refused:
            self._loot_refused = {o: u for o, u in self._loot_refused.items() if u > now_}
        # WHERE WE STAND. The frame's own position does not refresh while we run from drop to drop,
        # so "nearest to us" kept measuring from where the pile started and zig-zagged across it.
        # The drop we just picked up is where the server walked us: measure the next one from
        # there, until the frame reports a fresh position of its own.
        here = (radar.x, radar.y)
        if self._loot_last and self._blip(self._loot_last) is None and self._loot_last_xy is not None:
            self._loot_here = (*self._loot_last_xy, here)          # picked up (or gone): we are there
            self._loot_last = 0
        lh = self._loot_here
        if lh is not None:
            if lh[2] != here:
                self._loot_here = None                            # the frame moved on its own: trust it
            else:
                here = lh[:2]
        hx, hy = here
        avoid = self._polys(self.cfg.avoid_zones)
        for b in radar.blips:
            if (b.is_item and b.obj not in self._loot_ignore and b.obj not in self._loot_refused
                    and b.type_id not in skip):
                if radar.dist(b) > self.cfg.loot_range:
                    continue
                if avoid and any(self._in_poly(b.x, b.y, p) for p in avoid):
                    continue                              # a drop inside an avoid area stays there
                if avoid and any(zonepath.crosses(hx, hy, b.x, b.y, p) for p in avoid
                                 if not self._in_poly(hx, hy, p)):
                    continue                              # the server walks a pickup STRAIGHT: not across one
                d = ((b.x - hx) ** 2 + (b.y - hy) ** 2) ** 0.5
                if d < bd:
                    best, bd = b, d
        if best is None:
            # the pile is done: the next one gets a fresh budget. Assist mode never passes through
            # a kill, so its budget used to be spent once and never come back.
            self._loot_tries = 0
            self._loot_seen = 0
            self._loot_here = None
            if self._loot_ignore:
                present = {b.obj for b in radar.blips if b.is_item}
                self._loot_ignore &= present                      # forget drops that are gone
            return False
        now = time.monotonic()
        if best.obj != self._loot_last:     # a different drop -> a fresh click and a fresh clock
            self._loot_last = best.obj
            self._loot_last_tries = 0
            self._loot_last_since = now
            self._loot_moved = False
            self._loot_pos0 = self._pos
            self._loot_eta = 0.0
            self._loot_last_xy = (best.x, best.y)
        if self._pos is not None and self._loot_pos0 is not None and self._pos != self._loot_pos0:
            self._loot_moved = True                       # the character has moved since the first click
        # ONE click, then PATIENCE. The pickup is server-driven (it walks us there like a mouse
        # click); another click before we arrive only restarts that walk, and the frame's own
        # position does not reliably refresh mid-run -- so patience is measured in TIME (the
        # expected travel), not in clicks. Three clicks 0.6 s apart declared a 600-unit drop
        # (5 s of running) unreachable after 1.8 s and went for the next mob (2026-09-21 10:27).
        if now < self._loot_eta:
            # short polls: the drop vanishing is the "done", see it fast. Only WATCHING the radar,
            # so under the 0.15 s hand floor -- the pile at our feet is where the time goes
            self._wait(self.LOOT_POLL, floor=self.LOOT_POLL)
            return True
        if self._loot_last_tries and not self._loot_moved and bd > 60:
            # a full travel time after the click and the character never moved: the server refused
            # the pickup (another player's drop, a spot it will not path to). Remembered across
            # kills -- the per-kill ignore alone replayed the same dead drops after every kill.
            self._loot_ignore.add(best.obj)
            self._loot_refused[best.obj] = now + 180.0
            self._loot_last = 0
            log.info("drop %s (obj %d, %.0f away) cannot be reached -- leaving it for 3 min",
                     names.item_name(best.type_id) or best.type_id, best.obj, bd)
            return True
        # a drop practically at our feet that two clicks did not lift is not ours (3 clicks x ~1.7 s
        # each cost 5 s per such drop after a train, 2026-10-15); a far one keeps its third walk
        # (3 at our feet since the re-click comes after 0.6 s, not 1.2: a click the server ignored
        # once is nearly always taken the second time -- 445 re-clicks, 17 given up, 2026-11-01)
        give_up = 3
        if self._loot_last_tries >= give_up or now - self._loot_last_since > 20.0:
            self._loot_ignore.add(best.obj)                # walked, still not ours: spend the rest elsewhere
            if bd <= 150:
                # at our feet and it would not lift: not ours -- or a GHOST, a drop the radar still
                # shows after a disconnect (the server forgot it with the session). Remembered
                # across kills: the per-kill ignore list made every kill walk back to it (2026-10-23)
                self._loot_refused[best.obj] = now + 300.0
                log.info("drop %s (obj %d) at my feet will not lift -- leaving it for 5 min",
                         names.item_name(best.type_id) or best.type_id, best.obj)
            self._loot_last = 0
            return True
        # THIS drop, by its object id (an Action on a ground item IS the pick-up). The DLL's own
        # "pick up the nearest" measured from its position, not ours, and could keep clicking a
        # different, unpickable drop while we waited on this one.
        self.frame.target_object(best.obj)
        self._loot_at = now
        if self.copilot is not None:
            self.copilot.log.log("loot", item_id=best.type_id, target_id=best.obj, dist=round(bd),
                                 attempt=self._loot_last_tries + 1)
        self._loot_tries += 1               # total (budget)
        self._loot_last_tries += 1          # this drop
        # wait for the walk: distance at the learned run speed, plus the pickup itself and the
        # server's answer. A drop at our feet: the server answers at once (the fastest tenth of
        # 8,000 pickups took 0.32 s = our own 0.3 s pause) -- so a short pause, a re-click after
        # 0.6 s if it was ignored. Was 0.51 s per item against a player's ~0.25 (2026-11-01)
        near = bd <= self.LOOT_NEAR
        self._loot_eta = now + min(12.0, bd / max(60.0, self._run_speed) + (self.LOOT_ANSWER_NEAR if near else 1.2))
        self._wait(self.LOOT_CLICK_NEAR if near else 0.3)
        return True

    # --- heal / buff ----------------------------------------------------

    def _heal(self, s: Snapshot) -> bool:
        """LOW-HP responses. This slot is 'what to cast when MY HP is low', not only heals -- each
        entry has an HP trigger (`at`) and a target mode: 0 = self (a real heal), 1 = the enemy (a
        NUKE or DRAIN/vampiric spell to kill it fast / lifesteal HP back), 2 = no target. Fires the
        FIRST configured entry that's triggered (hp <= its at) and off cooldown -- so LIST ORDER is
        priority, and a drain (target 1) and a heal (target 0) both fire on their own cooldowns
        rather than one starving the other."""
        cfg = self.cfg
        if not cfg.heal_keys:
            self._heal_pending = False
            return False
        now = time.monotonic()
        hp = s.hp_ratio
        h = self._heal_pick(s, now)
        if h is None:
            self._heal_pending = False
            return False
        if self._rod_out():                    # the cast would be rejected while fishing
            self._stop_rod("low HP -- need to heal")
            return True
        # target self before it UNLESS it's mode 1 (enemy) or 2 (no target) -- so a target-1 drain/
        # nuke lands on the MONSTER (that's the point: kill/drain it while low), and only a mode-0
        # entry selects self. A mis-typed value falls back to self so it can never nuke nothing.
        # The check is on the ACTUAL selection, not on a 'did I target self last tick' flag: with a
        # mob selected the heal is rejected, with NOTHING selected (right after a kill) it silently
        # does nothing and HP never climbs -- the "keeps healing but nothing happens" loop -- and a
        # defend / summon re-target between the two ticks used to make the cast land elsewhere.
        if h.target not in (1, 2) and not self._selected_self(s):
            self.frame.target_self()
            self._heal_pending = True
            self._wait(0.3)
            return True
        h._last = now
        self._heal_pending = False
        h.fire(self.frame)
        where = "self" if h.target not in (1, 2) else ("enemy" if h.target == 1 else "no-target")
        log.info("low HP %.0f%% -> cast %s on %s", hp * 100, h.label(), where)
        if self.copilot is not None:
            self.copilot.log.log("heal", skill_id=(h.id or h.vk), who="self")
        self._after_self_cast(h, now)
        return True

    def _heal_pick(self, s: Snapshot, now: float):
        """The low-HP entry that would fire now (list order = priority), or None."""
        hp = s.hp_ratio

        def usable(x):
            if not x.enabled or hp > x.at or not x.ready(now) or not self._conditions_pass(x.conditions, s):
                return False
            if not self._can_afford(x.id, s):
                return False
            # an ENEMY-cast (drain/nuke) needs a LIVE hostile target -- otherwise it just gets stuck
            # trying to cast on the corpse of the mob we just killed while our HP is low.
            if x.target == 1:
                return s.has_target and s.target_hostile and not s.target_dead
            return True

        return next((x for x in self.cfg.heal_keys if usable(x)), None)

    def _after_self_cast(self, k, now: float) -> None:
        """After a heal / emergency / mid-fight buff cast. A skill-id cast holds the frame until the
        server says it is over (its REAL cast time, attack speed included), so only a beat here:
        the next emergency skill goes the moment this one ends -- a flat buff_cast_time made a
        destroyer stand 2+ s after every 1 s Frenzy / Battle Roar at 15 % HP (2026-10-26). An
        F-key has no hold to go by and keeps the flat pause. The cast took over from the weapon,
        so the attack is clicked again as soon as the cast is done (the "fresh mob" click)."""
        if not k.id:
            self._wait(self.cfg.buff_cast_time)
            return
        self._note_cast(now)                    # confirmation / refusal check, reuse counted from here
        if self._engaged_obj:
            self._atk_sent_for = 0
        self._wait(0.15)

    def _selected_self(self, s: Snapshot) -> bool:
        """Is OUR OWN character the current selection? The frame carries no own-object id, so:
        something is selected, it is not hostile, and its name is ours (or unknown). The summon is
        also non-hostile but carries its own name, so it does not pass."""
        if not s.has_target or s.target_hostile:
            return False
        me = (s.char_name or "").strip("\x00 ")
        tn = (s.target_name or "").strip("\x00 ")
        return not tn or not me or tn == me

    def _rest_mp(self, s: Snapshot, now: float, danger: bool) -> bool:
        """SIT between fights when MP is under rest_mp_at, stand at rest_mp_to -- or at once when a
        hostile comes within add_range (the server also stands us up when hit). What a spoiler does
        by hand: the festival costs 150 MP and a 1,180 MP pool is empty after three groups. Returns
        True while it owns the tick (sitting)."""
        cfg = self.cfg
        if not cfg.rest_mp_at or not s.max_mp:
            self._wait_mp = False
            self._mp_low_seen = False
            return False
        frac = s.cur_mp / s.max_mp
        self._note_mp_band(frac)
        # A REST SPOT: walk there, sit with the party until everyone's MP is back, walk back
        if self._rest_trip is not None or (cfg.rest_spot and self._rest_trip_due(s, frac, now)):
            return self._rest_trip_step(s, now, frac, danger)
        # A RECHARGER IN REACH: wait standing, the way two players do it -- the nuker stops, the
        # elder recharges, the nuker goes on at rest_mp_to. Nothing but defence meanwhile (no new
        # target, no drop walking); a mob on us ends the wait for that fight and it resumes after.
        # (the pool plan too: it only decides when we SIT -- a recharger with MP to give is waited
        # for standing first, and only a dry one sends us to sit for the pool)
        if cfg.rest_mp_party and self._recharger_has_mp():
            # Standing needs no 'nothing within add_range' guard (that is for SITTING): a passive
            # mob nearby, or the residual 'under fire' right after the defend kill, must not push
            # us into the next fight -- the wait resumes after a defence (the user's report). An
            # actual attacker is handled by DEFEND above, before this step is ever reached.
            if self._wait_mp:
                if frac >= cfg.rest_mp_to:
                    self._wait_mp = False
                    log.info("rest: MP %.0f%% -- recharged, going on", frac * 100)
                    self._wait(0.2)
                    return True                               # this tick is spent: the next one loots first
                                                              # (falling through here went straight to a new mob)
                self.state = "wait-mp"
                self._wait(0.5)
                return True
            if not self._mp_low_seen:
                return False
            if s.has_target and s.target_hostile and not s.target_dead:
                return False
            self._wait_mp = True
            self.state = "wait-mp"
            log.info("rest: MP %.0f%% -- standing still for the recharge until %.0f%%", frac * 100, cfg.rest_mp_to * 100)
            self._wait(0.5)
            return True
        self._wait_mp = False
        if self._sitting:
            done = self._rest_done(s, frac, None) if cfg.rest_pool_to else frac >= cfg.rest_mp_to
            if danger or done or now - self._sit_at > 300:
                self._want_sit(False, now)
                log.info("rest: standing up (MP %.0f%%%s)", frac * 100, ", something is coming" if danger else "")
                self._wait(0.8)
                return True
            self.state = "rest"
            self._wait(1.0)
            return True
        if danger or frac >= cfg.rest_mp_at or self._under_fire(now):
            return False
        if s.has_target and s.target_hostile and not s.target_dead:
            return False
        self._want_sit(True, now)
        self.state = "rest"
        log.info("rest: MP %.0f%% -- sitting until %.0f%%", frac * 100, cfg.rest_mp_to * 100)
        self._wait(1.0)
        return True

    REST_ARRIVE = 150.0              # at the rest spot within this
    REST_WALK_MAX = 120.0            # the spot not reached in this long -> rest where we are
    REST_MAX = 900.0                 # never sit longer than this (a member's MP that never fills)

    def _rest_trip_due(self, s: Snapshot, frac: float, now: float) -> bool:
        """Start a trip to the rest spot? Not mid-fight. Yes when a party member nearby (the elder)
        is under rest_mp_at -- nobody recharges THEM -- or when we are and no party member is in
        reach to recharge us (with one, the standing wait for the recharge below comes first)."""
        cfg = self.cfg
        if self._under_fire(now) or (s.has_target and s.target_hostile and not s.target_dead):
            return False
        if cfg.rest_pool_to:
            # the pool plan: OUR MP decides; a member only when it is nearly dry (no heals left).
            # With a recharger that still has MP, the standing wait below comes first: 35 s of
            # recharges against a 5 min sit for the pool (2026-10-28 15:57-16:13)
            if self._party_mp_low(self.POOL_MEMBER_FLOOR) is not None:
                return True
            return frac < cfg.rest_mp_at and not (cfg.rest_mp_party and self._recharger_has_mp())
        if self._party_mp_low(cfg.rest_mp_at) is not None:
            return True
        if frac >= cfg.rest_mp_at:
            return False
        return not (cfg.rest_mp_party and self._recharger_has_mp())

    RECHARGER_MP = 0.4               # a member nearby with at least this much MP can still recharge us
    # pool plan: a member (the healer) under this MP forces the rest -- at 9 % the elder had one heal
    # left for the fight in progress (seen live: the farmer died twice in 12 minutes)
    # ... but the user's call (2026-10-28 18:49): a low elder alone does NOT stop a full nuker --
    # only a nearly DRY one (no heals left) does; otherwise it recovers with Invocation / herbs
    POOL_MEMBER_FLOOR = 0.10
    RECHARGER_MARGIN = 0.05          # 'can still recharge' = MP at its keep line + this

    def _pool_mp(self, s: Snapshot) -> float:
        """The PARTY MP POOL: our MP plus every member within 900 on the radar, as one fraction of
        the summed maximums (rest_pool_to ends the rest on this, not on each bar separately)."""
        cur, mx = float(s.cur_mp), float(s.max_mp)
        pc = self.party
        if pc is not None and self._radar is not None:
            try:
                pc._read()
                for m in pc.members():
                    b = next((b for b in self._radar.blips if b.obj == m["obj"]), None)
                    if b is not None and self._radar.dist(b) <= 900 and m.get("max_mp"):
                        cur += m["mp"]
                        mx += m["max_mp"]
            except Exception:
                pass
        return cur / mx if mx else 1.0

    def _rest_done(self, s: Snapshot, frac: float, behind) -> bool:
        """Can the rest end? The pool plan: the pool is at rest_pool_to AND no recharger near is
        under its own keep line (a full nuker beside an empty healer is not rested). Otherwise: we are at
        rest_mp_to and no member near is under it."""
        if self.cfg.rest_pool_to:
            # the user's rule: rest until the COMBINED MP is at the line -- and never stand up with
            # the healer still under its own keep line (its heal reserve): 'pool 60 %' ended a
            # rest with the farmer full and the elder at ~15 %, dead a minute later (2026-10-28 16:55)
            return self._pool_mp(s) >= self.cfg.rest_pool_to and self._support_below_keep() is None
        return frac >= self.cfg.rest_mp_to and behind is None

    def _member_keep(self, m) -> "float | None":
        """A member's recharge line: its own party.recharge_keep from the link (under it, it
        recharges no one and keeps its MP for heals); RECHARGER_MP for a member without a link
        document; None when its link says it has no recharge at all."""
        link = getattr(self.party, "link", None)
        doc = link.get(m.get("name") or "") if link is not None else None
        if not doc:
            return self.RECHARGER_MP
        if "recharge_keep" not in doc:                    # an older bot: the old fixed guess
            return self.RECHARGER_MP
        k = doc.get("recharge_keep")
        return None if k is None else float(k)

    def _recharger_has_mp(self) -> bool:
        """A party member in reach with MP to GIVE: the standing wait for a recharge only makes
        sense then. A support keeps its own reserve (party.recharge_keep, read from its link) and
        stops recharging under it -- waiting for it would never end."""
        pc = self.party
        if pc is None or self._radar is None:
            return False
        try:
            pc._read()
        except Exception:
            return False
        for m in pc.members():
            b = next((b for b in self._radar.blips if b.obj == m["obj"]), None)
            if b is None or self._radar.dist(b) > 900 or not m.get("max_mp"):
                continue
            keep = self._member_keep(m)
            # a little over its line: one recharge's cost must not drop it straight under
            if keep is not None and m["mp"] / m["max_mp"] >= keep + self.RECHARGER_MARGIN:
                return True
        return False

    def _support_below_keep(self):
        """A recharger near us still under its own keep line (its heal reserve), or None."""
        pc = self.party
        if pc is None or self._radar is None:
            return None
        try:
            pc._read()
        except Exception:
            return None
        for m in pc.members():
            b = next((b for b in self._radar.blips if b.obj == m["obj"]), None)
            if b is None or self._radar.dist(b) > 900 or not m.get("max_mp"):
                continue
            keep = self._member_keep(m)
            if keep is not None and m["mp"] / m["max_mp"] < keep:
                return m
        return None

    def _party_mp_low(self, line: float):
        """A party member (roster or linked companion) on the radar within 900 whose MP is under
        `line` (a fraction), or None."""
        pc = self.party
        if pc is None or self._radar is None:
            return None
        try:
            pc._read()
        except Exception:
            return None
        for m in pc.members():
            if not m.get("max_mp"):
                continue
            b = next((b for b in self._radar.blips if b.obj == m["obj"]), None)
            if b is not None and self._radar.dist(b) <= 900 and m["mp"] / m["max_mp"] < line:
                return m
        return None

    def _rest_trip_step(self, s: Snapshot, now: float, frac: float, danger: bool) -> bool:
        """THE REST TRIP (cfg.rest_spot). go: walk to the spot (no pulls on the way; whatever hits
        us is fought by DEFEND above, then the walk goes on) -> sit: sit until our MP and every
        nearby member's are at rest_mp_to -- stand while something is near, sit again after -> back:
        walk to where we left and farm on. The party's support follows us and sits while we sit
        (it reads `resting` on our link). True while it owns the tick."""
        cfg = self.cfg
        r = self._radar
        t = self._rest_trip
        if not cfg.rest_spot or r is None or not (r.x or r.y):
            if t is not None and self._sitting:                    # the spot was cleared mid-rest
                self._want_sit(False, now)
            self._rest_trip = None
            return False
        sx, sy = cfg.rest_spot[0], cfg.rest_spot[1]
        if t is None:
            low = self._party_mp_low(cfg.rest_mp_at)
            self._rest_trip = t = {"phase": "go", "from": (r.x, r.y), "since": now}
            self._wait_mp = False
            log.info("rest: MP %.0f%%%s -- walking to the rest spot (%d, %d)", frac * 100,
                     ", %s %.0f%%" % (low.get("name"), 100 * low["mp"] / low["max_mp"]) if low else "", sx, sy)
        if t["phase"] == "go":
            d = ((r.x - sx) ** 2 + (r.y - sy) ** 2) ** 0.5
            if d > self.REST_ARRIVE and now - t["since"] < self.REST_WALK_MAX:
                self.state = "rest-walk"
                if self._walk_due(now):
                    self._walk_toward(sx, sy, precise=True)
                    self._last_move = now
                    self._last_move_pos = self._pos
                self._wait(0.5)
                return True
            if d > self.REST_ARRIVE:
                log.info("rest: the rest spot not reached in %.0f s (%.0f away) -- resting here", self.REST_WALK_MAX, d)
            t["phase"], t["since"] = "sit", now
        if t["phase"] == "sit" and ((r.x - sx) ** 2 + (r.y - sy) ** 2) ** 0.5 > 2 * self.REST_ARRIVE:
            # moved off the spot (a fight, a chase, a click by hand): back to it before sitting --
            # it sat down 600 units away in the middle of the hunting ground (2026-10-27 11:41)
            self._stood_up()                                       # we moved: we are standing
            log.info("rest: not at the rest spot any more -- walking back to it")
            t["phase"], t["since"] = "go", now
            return self._rest_trip_step(s, now, frac, danger)
        if t["phase"] == "sit":
            behind = self._party_mp_low(cfg.rest_mp_to)
            if self._rest_done(s, frac, behind) or now - t["since"] > self.REST_MAX:
                if self._sitting:
                    self._want_sit(False, now)
                log.info("rest: MP %.0f%%%s -- rested, walking back to the hunt", frac * 100,
                         " (party pool %.0f%%)" % (self._pool_mp(s) * 100) if cfg.rest_pool_to else "")
                t["phase"], t["since"] = "back", now
                self._wait(0.8)
                return True
            if danger or self._under_fire(now):
                if self._sitting:
                    self._want_sit(False, now)
                    log.info("rest: standing up -- something is near the rest spot")
                    self._wait(0.8)
                    return True
                self.state = "rest-guard"                          # no pulls: only DEFEND answers
                self._wait(0.5)
                return True
            if not self._sitting:
                self._want_sit(True, now)
                if cfg.rest_pool_to:
                    log.info("rest: sitting at the rest spot until the party MP pool is %.0f%% (now %.0f%%) "
                             "and the healer is over its keep line", cfg.rest_pool_to * 100, self._pool_mp(s) * 100)
                else:
                    log.info("rest: sitting at the rest spot until %.0f%% MP%s", cfg.rest_mp_to * 100,
                             " (waiting for %s too)" % behind.get("name") if behind else "")
                self._wait(1.0)
                return True
            self.state = "rest"
            self._wait(1.0)
            return True
        fx, fy = t["from"]                                         # back
        d = ((r.x - fx) ** 2 + (r.y - fy) ** 2) ** 0.5
        if d <= 200 or now - t["since"] > self.REST_WALK_MAX:
            self._rest_trip = None
            log.info("rest: back at the hunt")
            return False
        self.state = "rest-back"
        if self._walk_due(now):
            self._walk_toward(fx, fy)
            self._last_move = now
            self._last_move_pos = self._pos
        self._wait(0.5)
        return True

    def _invocation_step(self, s: Snapshot, now: float, start_ok: bool, keep_ok: bool) -> bool:
        """INVOCATION (cfg.invocation_id): an MP channel -- ~30 s of fast MP during which any move or
        action cancels it. Cast when MP is under invocation_at and `start_ok` (nothing needs us),
        then HOLD the whole tick: no follow, no buffs, no herbs, no pulls -- the follow clicked
        between casts used to cancel it at once and the buff list re-cast it every 6 s into its
        15 min reuse (2026-10-25). Broken off only when `keep_ok` fails (someone needs a heal,
        something hits us). A cast the server never confirms (still on reuse) waits 60 s."""
        cfg = self.cfg
        sid = cfg.invocation_id
        if not sid:
            return False
        mp = s.mp_ratio if s.max_mp else 1.0
        ch = self._channel
        if ch is not None:
            if not ch["confirmed"]:
                if self._last_cast_seq != ch["seq"]:
                    ch["confirmed"] = True
                elif now - ch["since"] > 2.5:
                    self._channel = None
                    self._invoc_ready_at = max(self._invoc_ready_at, now + 60.0)
                    log.info("Invocation was refused (still on reuse?) -- trying again in 60 s")
                    return False
            if now >= ch["until"] or mp >= 0.98:
                self._channel = None
                log.info("Invocation over -- MP %.0f%%", mp * 100)
                return False
            if not keep_ok:
                self._channel = None
                log.info("Invocation: breaking off at MP %.0f%% -- needed", mp * 100)
                return False
            self.state = "invocation"
            self._wait(0.5)
            return True
        # RESTING (seated beside the resting leader): cast it the moment it is ready, not only under
        # invocation_at -- the user's plan: the elder stands up, channels, sits down again after
        resting = self._sitting or self._invoc_stand
        line = self.INVOC_REST_LINE if resting else cfg.invocation_at
        if (not start_ok or mp >= line or now < self._invoc_ready_at
                or not self.knows(sid) or not self._can_afford(sid, s)):
            self._invoc_stand = False
            return False
        if not self._sit_settled(now):
            # seated, the server refuses it ("refused (still on reuse?)" twice, 2026-10-28 12:08):
            # stand up first and cast once the stand-up has finished
            if self._sitting:
                self._want_sit(False, now)
                log.info("rest: standing up to cast Invocation (MP %.0f%%)", mp * 100)
            self._invoc_stand = True
            self.state = "invocation"
            self._wait(0.5)
            return True
        self._invoc_stand = False
        self._invoc_ready_at = now + 15.0                 # a guard until the server states the reuse
        self._note_cast(now)
        self.frame.use_skill(sid, "Invocation", hold=2.5)
        self._channel = {"until": now + cfg.invocation_time + 2.5, "since": now, "seq": self._last_cast_seq,
                         "confirmed": False}
        log.info("MP %.0f%% -- Invocation: standing still for ~%.0f s", mp * 100, cfg.invocation_time)
        self._wait(0.5)
        return True

    INVOC_REST_LINE = 0.95  # while resting, Invocation goes whenever ready and MP is under this
    SIT_STOP_WAIT = 0.7  # after the 'stop' sent before a sit, before the sit itself
    SIT_GAP = 2.5        # the server IGNORES a sit/stand press while the last one's animation plays
    SYS_SITTING = 31     # "You cannot move while sitting" -- also the answer to a cast made seated

    def _want_sit(self, sit: bool, now: float) -> None:
        """Sit down / stand up. Sitting is ONE toggle on the server (action 0) and a press made while
        the previous one still animates is dropped -- after that every later press does the opposite
        of what we think. 2026-10-28 12:10: the elder stood, 'sat' 1.6 s later (dropped), cast
        Invocation standing, and the 'stand up' after it SAT it down: 2.5 min unable to move while
        the spellsinger died alone. So `_sitting` is what we WANT, `_sit_sent` what we last pressed,
        and `_sit_sync` presses at most once per SIT_GAP until the two agree."""
        if sit and not self._sitting:
            self._sit_at = now
        self._sitting = sit
        self._sit_sync(now)

    def _sit_sync(self, now: float) -> bool:
        """Press the toggle when what we want differs from what we last pressed and the previous
        press has finished animating. True while a press is still waiting for its turn."""
        if self._sitting == self._sit_sent:
            self._sit_stop_at = 0.0
            return False
        if now - self._sit_toggled_at < self.SIT_GAP:
            return True
        if self._sitting:
            # a SIT asked for while still MOVING is ignored by the server, silently -- the elder
            # 'sat' following the farmer onto the rest spot, stood there all rest, and its 'stand up'
            # then sat it down (2026-10-28 20:30-20:37). Stop first (a move to where we stand also
            # ends the game's own follow), sit a moment later.
            r = self._radar
            if not self._sit_stop_at and r is not None and (r.x or r.y):
                self.frame.move_to(r.x, r.y)
                self._sit_stop_at = now
                return True
            if now - self._sit_stop_at < self.SIT_STOP_WAIT:
                return True
        self._sit_stop_at = 0.0
        self.frame.sit()
        self._sit_sent = self._sitting
        self._sit_toggled_at = now
        return False

    def _stood_up(self) -> None:
        """The SERVER stood us up (a hit does that): nothing to press, both views are 'standing'."""
        self._sitting = self._sit_sent = False

    def _sit_settled(self, now: float) -> bool:
        """Standing, and the last stand-up finished animating: a cast now is not refused for sitting."""
        return not self._sitting and not self._sit_sent and now - self._sit_toggled_at >= self.SIT_GAP

    def _support_needed(self, s: Snapshot, now: float) -> bool:
        """SUPPORT: is anyone in trouble -- a member (or we) under the party heal line, or something
        hitting us? Then no sitting and no walking off for a herb. (The party was read this tick.)"""
        pc = self.party
        return self._under_fire(now) or any(
            m.get("max_hp") and 0 < m.get("hp", 0) < m["max_hp"] * pc.cfg.heal_at for m in pc.members() + [pc._me(s)])

    def _rest_with_leader(self, s: Snapshot, now: float, casting: bool) -> bool:
        """SUPPORT: the leader sat down to regenerate (its bot's link says `resting` -- at the rest
        spot or where it stands) and we are beside it: sit too, our MP comes back with theirs. Stand
        the moment we are needed -- anyone (us included) under the party heal line, something hitting
        us -- or when the leader stands up. True while it owns the tick."""
        pc = self.party
        fol = (pc.cfg.follow or "").strip()
        try:
            pc._read()
            lead = pc.leader() if fol.lower() in ("", "leader", "off") else pc.member_named(fol)
        except Exception:
            lead = None
        doc = pc.link.get(lead.get("name") or "") if (lead is not None and pc.link is not None) else None
        resting = bool(doc and doc.get("resting"))
        d = pc._dist(lead["obj"]) if lead is not None else None
        near = d is not None and d <= max(400, pc.cfg.follow_distance + 200)
        need = self._support_needed(s, now)
        if self._sitting:
            if resting and near and not need:
                self.state = "rest"
                self._wait(1.0)
                return True
            self._want_sit(False, now)
            log.info("rest: standing up (%s)", "needed" if need else "the leader is up")
            self._wait(0.8)
            return True
        if resting and near and not need and not casting and s.max_mp and s.cur_mp < s.max_mp * 0.98:
            self._want_sit(True, now)
            log.info("rest: %s is resting -- sitting down too", lead.get("name"))
            self._wait(1.0)
            return True
        return False

    def _note_mp_band(self, frac: float) -> None:
        """The recharger's band, mirrored: under rest_mp_at at ANY moment (mid-fight too) arms the
        wait; rest_mp_to disarms it. Checking only between fights missed it -- one recharge had
        landed by then, MP read 12 %, the nuker fought on and the elder recharged a running target
        for a minute (2026-09-21 11:59)."""
        cfg = self.cfg
        if frac < cfg.rest_mp_at:
            self._mp_low_seen = True
        elif frac >= cfg.rest_mp_to:
            self._mp_low_seen = False

    def _partner_down_hold(self, now: float) -> bool:
        """PARTNER DOWN: a party member / linked partner is dead -> no new pull. We stand and only
        DEFEND (step 5 above still answers anything hitting us, and a mob already running at us is
        fought) until they are back up -- their healer resurrects them, or they return from town --
        or party.hold_dead_max runs out. Farming on alone without the heals is how the second
        death happens. True while it owns the tick."""
        pc = self.party
        if pc is None or not getattr(pc.cfg, "hold_dead", False) or self._chasers(now):
            self._partner_dead_since = 0.0
            return False
        if now - getattr(self, "_partner_dead_read", 0.0) >= 1.0:   # the roster read is not free: 1 Hz
            self._partner_dead_read = now
            try:
                self._partner_dead_name = pc.dead_member()
            except Exception:
                self._partner_dead_name = None
        who = getattr(self, "_partner_dead_name", None)
        if not who:
            if getattr(self, "_partner_dead_since", 0.0):
                log.info("partner is back up -- farming on")
            self._partner_dead_since = 0.0
            return False
        since = getattr(self, "_partner_dead_since", 0.0)
        if not since:
            self._partner_dead_since = since = now
            log.info("%s is DEAD -- no new pulls, defending only (up to %.0f s)", who, pc.cfg.hold_dead_max)
        if now - since >= pc.cfg.hold_dead_max:
            if now - since < pc.cfg.hold_dead_max + 1.0:
                log.info("%s still dead after %.0f s -- farming on alone", who, pc.cfg.hold_dead_max)
            return False
        self.state = "wait-partner"
        self._wait(0.5)
        return True

    SUPPORT_LEASH = 900.0    # our support (a bot in party mode) further than this: no new pulls
    SUPPORT_BACK = 500.0     # ... farm on again once it is this close

    def _support_far_hold(self, now: float) -> bool:
        """SUPPORT FELL BEHIND: our healer (a linked bot in party-support mode) is over SUPPORT_LEASH
        away -> no new pull; walk back toward it (DEFEND above still answers anything hitting us)
        until it is within SUPPORT_BACK. 2026-10-28 18:19: the elder stuck on the terrain 1,400
        away after a rest, the farmer farmed on alone and died at 18:20:59. Its position comes from its
        LINK, so it works off our radar too. True while it owns the tick."""
        pc = self.party
        link = getattr(pc, "link", None) if pc is not None else None
        r = self._radar
        if link is None or r is None or not (r.x or r.y) or self._chasers(now):
            self._support_far = False
            return False
        far = None
        for nm in link.names():
            doc = link.get(nm)
            if (not doc or doc.get("mode") != "party" or not doc.get("max_hp") or doc.get("hp", 0) <= 0
                    or not (doc.get("x") or doc.get("y")) or time.time() - float(doc.get("t", 0)) > 10.0):
                continue                                   # not a support / dead (that hold is above) / stale
            d = ((doc["x"] - r.x) ** 2 + (doc["y"] - r.y) ** 2) ** 0.5
            if far is None or d > far[0]:
                far = (d, doc)
        if far is None:
            self._support_far = False
            return False
        d, doc = far
        line = self.SUPPORT_BACK if getattr(self, "_support_far", False) else self.SUPPORT_LEASH
        if d <= line:
            if getattr(self, "_support_far", False):
                log.info("%s is with us again (%.0f away) -- farming on", doc.get("name"), d)
            self._support_far = False
            return False
        if not getattr(self, "_support_far", False):
            log.info("%s is %.0f away -- no new pulls, walking back to it", doc.get("name"), d)
        self._support_far = True
        self.state = "wait-support"
        if self._walk_due(now):
            self._walk_toward(doc["x"], doc["y"])
            self._last_move = now
            self._last_move_pos = self._pos
        self._wait(0.5)
        return True

    def _rest_heal(self, s: Snapshot) -> bool:
        """Top-up heals cast only when IDLE (between fights) -- 'heal after the fight'. Same
        #id:cooldown:target:hp% format as the in-combat casts, but these fire when we have no live
        target, so you can burst a mob down fast and recover before moving to the next. Only self /
        no-target modes make sense here (there's no enemy); target 1 is ignored when idle."""
        cfg = self.cfg
        if not cfg.rest_heals:
            self._rest_pending = False
            return False
        now = time.monotonic()
        hp = s.hp_ratio
        h = next((x for x in cfg.rest_heals if x.enabled and hp <= x.at and x.ready(now)
                  and x.target != 1 and self._conditions_pass(x.conditions, s) and self._can_afford(x.id, s)), None)
        if h is None:
            self._rest_pending = False
            return False
        # A self heal needs a target (ourselves). When idle there's no mob selected, so we must
        # ALWAYS select self first for a target-0 heal -- otherwise the cast has no target and does
        # nothing, and HP only crept up by regen (the bug). target-2 casts need no target. Judged on
        # the real selection: if a defend / the summon controller re-targeted between the two ticks,
        # select self again instead of casting on whatever is selected now.
        if h.target == 0 and not self._selected_self(s):
            self.frame.target_self()
            self._rest_pending = True
            self._wait(0.4)
            return True
        h._last = now
        self._rest_pending = False
        h.fire(self.frame)
        self.state = "rest"
        log.info("rest heal: HP %.0f%% -> %s", hp * 100, h.label())
        self._wait(cfg.buff_cast_time)
        return True

    def _maybe_buff(self, s: Snapshot) -> bool:
        """Keep self-buffs up (#17). A buff given as a SKILL ID is buff-aware: we read the live
        buff list and recast it only when it's missing or within buff_refresh_at seconds of
        expiring. A buff given as an F-key has no visible skill id, so it falls back to a per-key
        timer (its cooldown = the buff's duration). Reads the effect id off the buff bar, which for
        standard buffs equals the cast id (e.g. Might 1068 -> buff 1068)."""
        cfg = self.cfg
        now = time.monotonic()
        if s.mp_ratio < cfg.buff_min_mp:
            return False
        # finish a buff we retargeted for last tick: selecting self / the summon is one command, the
        # cast is the next. Done here so the target is definitely set before we cast.
        if self._buff_pending is not None:
            k = self._buff_pending
            self._buff_pending = None
            # is the unit we selected still selected? (a fight / a low-HP self-target may have run in
            # between -- then the cast would land on the wrong unit; just re-evaluate below instead)
            if k.target == 1:
                pet = self.frame.read_pet()
                ok = bool(pet and pet.get("obj") and s.target_obj == pet["obj"])
            elif self._buff_needs_self(k):
                ok = self._selected_self(s)                # we ourselves are selected (same test as heals)
            else:
                ok = not (s.has_target and s.target_hostile)
            if ok:
                k._last = now
                k.fire(self.frame)
                log.info("buff %s (on %s)", k.label(), "summon" if k.target == 1 else "self")
                self._wait(cfg.buff_cast_time)
                return True
        # {skill_id: seconds_left}; an empty read means "unknown", handled by casting missing ones
        # (each cast triggers a fresh 0x7f that then fills the frame, so it self-corrects).
        active = {b.skill_id: b.seconds for b in self._active_buffs()}
        dances, skip = self._dance_round_step(active, now)
        toggles = self._toggle_ids()
        for k in cfg.buff_keys:
            if id(k) in skip or k.id in toggles:
                continue
            wanted = (id(k) in dances) or self._buff_wanted(k, active, now)
            if not k.enabled or not wanted or not self._conditions_pass(k.conditions, s):
                continue
            # land the buff on the right unit first (#1): target self, or target the summon.
            if k.target == 1:                          # summon buff
                pet = self.frame.read_pet()
                if not pet or not pet.get("obj"):
                    continue                           # no summon out -> skip it
                if s.target_obj != pet["obj"]:
                    self.frame.target_object(pet["obj"])
                    self._buff_pending = k
                    self._wait(0.3)
                    return True
            elif (s.has_target and s.target_hostile) or (self._buff_needs_self(k) and not self._selected_self(s)):
                # self buff, but a mob is selected -> self first. A TARGET_ONE buff (Mental Shield,
                # Might...) lands on whatever is SELECTED and the server answers 'incorrect target'
                # to no selection at all -- so between fights we must select ourselves too. (It was
                # fired unselected every 10-30 s and never landed, 2026-09-19.)
                self.frame.target_self()
                self._buff_pending = k
                self._wait(0.3)
                return True
            k._last = now
            k.fire(self.frame)
            log.info("buff %s", k.label())
            self._wait(cfg.buff_cast_time)
            return True
        if cfg.buffs and (now >= self._buff_due or self._buff_idx):
            if self._buff_idx >= len(cfg.buffs):
                self._buff_idx = 0                     # the list was shortened by a live edit
            buff = cfg.buffs[self._buff_idx]
            if not skillinfo.is_targetless(buff.id) and not self._selected_self(s):
                self.frame.target_self()               # a TARGET_ONE buff lands on the selection
                self._wait(0.3)
                return True
            self.frame.use_skill(buff.id, buff.name)
            log.info("buff %d/%d: %s", self._buff_idx + 1, len(cfg.buffs), buff.name or buff.id)
            self._buff_idx += 1
            if self._buff_idx >= len(cfg.buffs):
                self._buff_idx = 0
                self._buff_due = now + cfg.buff_interval
            self._wait(cfg.buff_cast_time)
            return True
        return False

    def _combat_buff(self, s: Snapshot, now: float) -> bool:
        """Keep SELF buffs up mid-fight -- only skill-id buffs whose skill needs no selection
        (Rage, War Cry...): they never touch the mob we are fighting. Between-fights buffing waits
        for nothing within add_range, which in the catacombs never comes -- a destroyer's Rage went
        out once in 25 minutes (2026-10-26). Cast only when MISSING from the bar: refreshing early
        mid-fight costs swings and a still-cooling recast is refused. A cast that never shows up
        (refused: the server's reuse is still running after a restart) backs off 6, 12, 24 ... s,
        so it can't keep stopping the weapon. Buffs that need us selected wait for a gap."""
        cfg = self.cfg
        if not cfg.combat_buffs or not cfg.buff_keys or s.mp_ratio < cfg.buff_min_mp:
            return False
        if self._sitting or self._sit_sent:
            return False                    # seated at the rest spot: the server refuses it (sys 31)
        active = None
        toggles = self._toggle_ids()
        for k in cfg.buff_keys:
            if not k.enabled or not k.id or k.target != 0 or self._buff_needs_self(k) or k.id in toggles:
                continue
            if cfg.dance_rounds and self._is_dance(k):
                continue                                   # dances go as a set (_dance_round_step)
            if active is None:
                active = {b.skill_id: b.seconds for b in self._active_buffs()}
            if k.id in active or any(skillinfo.same_slot(k.id, sid) for sid in active):
                k._combat_miss = 0                         # it is on: any earlier refusal is over
                continue
            miss = getattr(k, "_combat_miss", 0)
            if (now - k._last < 6.0 * (2 ** min(miss, 5)) or now < getattr(k, "_ready_at", 0.0)
                    or not self._conditions_pass(k.conditions, s) or not self._can_afford(k.id, s)):
                continue
            k._last = now
            k._combat_miss = miss + 1                      # cleared once it shows on the bar
            k.fire(self.frame)
            log.info("buff %s (mid-fight)", k.label())
            self._after_self_cast(k, now)
            return True
        return False

    @staticmethod
    def _is_dance(k: Cast) -> bool:
        """A Bladedancer dance or a Swordsinger song, by its skill name."""
        n = (names.skill_name(k.id) or k.name or "").lower()
        return n.startswith("dance of") or n.startswith("song of") or n.startswith("dance ") or n.startswith("song ")

    def _dance_round_step(self, active: dict, now: float):
        """DANCE ROUNDS (cfg.dance_rounds): the self-buff dances and songs are cast as ONE set.
        While any of them is still on: none of them (skip). Once every one has run out: a round
        starts and each is cast once, back to back, in list order (returned as `dances`, cast even
        though the usual refresh rule would wait). Returns (ids to cast now, ids to skip)."""
        cfg = self.cfg
        group = [k for k in cfg.buff_keys if k.enabled and k.id and k.target != 1 and self._is_dance(k)]             if cfg.dance_rounds else []
        if not group:
            self._dance_round = None
            return set(), set()
        rnd = getattr(self, "_dance_round", None)
        if rnd is not None:
            left = [k for k in group if k._last < rnd]
            if not left or now - rnd > 60.0:
                log.info("dance round done (%d of %d cast)", len(group) - len(left), len(group))
                self._dance_round = rnd = None
        if rnd is None:
            still_on = [k for k in group if k.id in active and active[k.id] != 0]
            # (6 s: the buff bar takes a beat to show a dance we just cast)
            if not still_on and all(now - k._last > 6.0 for k in group):
                self._dance_round = rnd = now
                log.info("dance round: all %d dances / songs are over -- dancing them all", len(group))
        if rnd is None:
            return set(), {id(k) for k in group}
        return ({id(k) for k in group if k._last < rnd},
                {id(k) for k in group if k._last >= rnd})

    TOGGLE_GAP = 5.0    # the bar takes a beat to show a press, and a second press would undo the first
    # Presses that never show on the bar, then the skill is left alone. Odd on purpose: if the bar
    # simply cannot see it, the skill ends up as one press left it.
    TOGGLE_TRIES = 3

    def _toggle_ids(self) -> set:
        return {t.id for t in self.cfg.toggle_keys if t.enabled and t.id}

    def _keep_toggles(self, s: Snapshot, now: float) -> bool:
        """TOGGLES (Soul Cry, the stances): one press turns them on, the next turns them off, so a
        timer can only ever flip them. The buff bar decides instead: a press is made only when the
        bar disagrees with what we want, which is ON unless the row's conditions say otherwise. Low
        MP starts nothing, and a toggle that drains us dry ends by itself. A row switched off in the
        console means 'leave it alone', not 'turn it off'. An empty bar at the very start can read as
        off while the skill is on; the press then shows up as a change and the next one puts it back."""
        cfg = self.cfg
        if not cfg.toggle_keys or self._sitting or self._sit_sent:
            return False                    # seated at the rest spot: the server refuses it (sys 31)
        active = None
        for k in cfg.toggle_keys:
            if not k.enabled or not k.id:
                continue
            if active is None:
                active = {b.skill_id for b in self._active_buffs()}
            want = self._conditions_pass(k.conditions, s)
            if (k.id in active) == want:
                k._toggle_miss = 0
                continue
            miss = getattr(k, "_toggle_miss", 0)
            if miss >= self.TOGGLE_TRIES or now - k._last < self.TOGGLE_GAP:
                continue
            if want and (s.mp_ratio < cfg.buff_min_mp or not self._can_afford(k.id, s)):
                continue
            k._last = now
            k._toggle_miss = miss + 1
            k.fire(self.frame)
            log.info("toggle %s %s", k.label(), "on" if want else "off")
            if k._toggle_miss == self.TOGGLE_TRIES:
                log.warning("toggle %s: pressed %d times and the buff bar never agreed -- leaving it alone",
                            k.label(), self.TOGGLE_TRIES)
            self._after_self_cast(k, now)
            return True
        return False

    def _buff_needs_self(self, k: Cast) -> bool:
        """A self buff whose skill is cast ON THE SELECTED UNIT (TARGET_ONE / PARTY_MEMBER) needs us
        selected first; a SELF / aura skill does not. Unknown skill: assume it needs the selection."""
        if not k.id or k.target != 0:
            return False
        tt = skillinfo.target_type(k.id)
        return not tt or tt not in skillinfo.TARGETLESS

    def _buff_wanted(self, k: Cast, active: dict, now: float) -> bool:
        """Should buff k be (re)cast now? A self skill-id buff is buff-aware (recast when missing or
        expiring, read from the live buff list); a summon buff or an F-key buff uses a timer, since
        we can't yet see the summon's effects or an F-key's skill id."""
        cfg = self.cfg
        if k.target == 1 or not k.id:
            return k.ready(now)
        secs = active.get(k.id)
        if secs is None:
            # a same-slot effect (a Herb of Power replaces Might for two minutes; the recast would be
            # rejected) covers the buff while it lasts
            for sid, left in active.items():
                if skillinfo.same_slot(k.id, sid):
                    secs = left
                    break
        missing = secs is None
        expiring = secs is not None and secs != -1 and secs <= cfg.buff_refresh_at
        # 6s guard: the server's 0x7f takes a beat to land after a cast; don't recast the same buff
        # until then or we'd double-cast before the frame reflects it.
        return (missing or expiring) and now - k._last > 6.0

    def _buff_items(self, now: float) -> bool:
        """Use each configured buff item once per its interval. Returns True (consumes the tick) if
        one was used. Timer-based like the summon buffs -- a 60-min buff just refreshes in the
        background. The item auto-applies (no target), so it never disturbs our mob selection."""
        for it in self.cfg.buff_items:
            if not it.enabled:
                continue
            if now >= it._next:
                it._next = now + it.interval
                it.id = self._resolve_item(it.id, now, "buff item")
                self.frame.use_item(it.id)
                log.info("buff item %s (every %.0fs)", it.name or it.id, it.interval)
                self._wait(0.6)
                return True
        return False

    # A full set is about ten casts of buff_cast_time. This is only a limit: the pull goes ahead the
    # moment nothing is left to cast.
    REBUFF_WINDOW = 60.0
    # Timed effects still on after a death = a Noblesse Blessing kept the whole bar. One or two are
    # only something the server leaves on, and judging by those would keep the bot bare.
    BAR_SURVIVED = 3

    def _watch_revive(self) -> None:
        """Every tick, whatever the bot is doing: a resurrect lands while the farm is paused or
        stopped too."""
        s = self.frame.read()
        if not s.max_hp:
            return                                 # vitals not in yet: a relog is not a resurrect
        down = s.cur_hp <= 0
        if self._down and not down:
            self._after_revive(time.monotonic())
        self._down = down

    def _after_revive(self, now: float) -> None:
        """Death takes the buffs but not the timers: a cocktail used ten minutes ago stayed 'not due'
        for another 45, and the skill buffs waited for a gap with no mob near, which a farm spot
        never has. The bot got up and fought bare. So everything comes due again and goes before the
        next pull (_rebuffing). The engagement goes too: with the pause on death and on_death 'hold',
        _dead_hold never ran, and the bot got up still engaged with the mob that killed it."""
        self._engaged_obj = 0
        self._buff_pending = None
        kept = sum(1 for b in (self.frame.read_buffs() or []) if b.seconds > 0)
        if kept >= self.BAR_SURVIVED:
            log.info("resurrected with %d buffs still on -- nothing to redo", kept)
            return
        log.info("resurrected without buffs -- buffing before the next pull")
        for it in self.cfg.buff_items:
            it._next = 0.0
        for k in self.cfg.buff_keys + self.cfg.toggle_keys:
            k._last = 0.0
            k._toggle_miss = 0
        self._buff_due, self._buff_idx = 0.0, 0
        self._rebuff_until = now + self.REBUFF_WINDOW

    def _rebuffing(self, s: Snapshot, now: float) -> bool:
        """Just got up with nothing on us: cocktails and buffs first, mobs in sight or not. True
        while that owns the tick. A mob hitting us never gets this far (defend comes first, and the
        cocktails carry on from step 2b), so this cannot leave the bot standing there being hit."""
        if now >= self._rebuff_until:
            return False
        if self._keep_toggles(s, now):
            self.state = "rebuff"
            return True
        if any(it.enabled and now >= it._next for it in self.cfg.buff_items):
            self.state = "rebuff"
            self._wait(0.1)                        # step 2b uses it next tick, once the care budget is back
            return True
        if self._maybe_buff(s):
            self.state = "rebuff"
            return True
        return False

    def _dead_hold(self, s: Snapshot) -> bool:
        """True (and hold a beat) while the character is dead: HP known and at 0. Ends the current
        fight so a stale engagement doesn't resume on the mob that killed us. Then the DEATH
        HANDLER (cfg.on_death): stop now, or wait for a resurrect and go To Village, or just hold."""
        if not (s.max_hp and s.cur_hp <= 0):
            if self._dead_since:
                log.info("alive again (resurrected) -- carrying on")
            self._dead_since = 0.0
            return False
        cfg = self.cfg
        now = time.monotonic()
        if self.state != "dead":
            log.info("character is DEAD (death handler: %s)", cfg.on_death)
            self.state = "dead"
            self._engaged_obj = 0
            self._dead_since = now
            if cfg.on_death == "stop":
                self._autostop("character died")
                return True
        if cfg.on_death == "village" and now - self._dead_since >= cfg.death_wait:
            log.info("no resurrect after %.0fs -> To Village", now - self._dead_since)
            if self.copilot is not None:
                self.copilot.detector.expect_jump(60.0)    # the respawn is a far move, not a GM teleport
            self.frame.to_village()
            self._autostop("character died -- returned to village")
            return True
        self._wait(1.0)
        return True

    # --- fishing ---------------------------------------------------------

    def _fishing_step(self, now: float) -> None:
        """Idle-side of the fishing state machine (called when nothing is engaged):
        idle --cast Fishing--> cast --ExFishingStart/StartCombat--> combat --ExFishingEnd--> done
        --recast delay--> idle. combat rounds are played by _fish_react (also from mid-fight)."""
        cfg = self.cfg
        f = self.frame.read_fishing()
        if f is None:
            if not self._fish_warned:
                log.warning("fishing: the frame has no fishing block -- install the current "
                            "proxy/ddraw.dll (python install_proxy.py) and restart the client")
                self._fish_warned = True
            self._wait(2.0)
            return
        st, fresh = f["state"], f["updates"] != self._fish_updates0
        self.state = "fishing"
        if self._fish_phase == "cast":
            if fresh and st == 2:
                self._fish_phase = "combat"
                self._fish_invert = bool(f.get("deceptive"))
                self._fish_bad = 0
                self._fish_seq = -1
                self._fish_new_round(f, now)                  # the first round's clock starts now
                log.info("fishing: a fish is on (hp %d, %ds, mode %d%s)", f["hp"], f["time"], f["mode"],
                         ", deceptive" if f.get("deceptive") else "")
            elif fresh and st == 3:
                self._fish_phase = "done"; self._fish_done_at = now
                log.info("fishing: nothing bit")
            elif fresh and st == 1:
                self._fish_fails = 0                          # the rod is in the water: wait for a bite
                r = self._radar
                if self._fish_spot is None and r is not None and (r.x or r.y):
                    # THE spot: come back here after a fight. Recorded ONCE per fishing session --
                    # re-recording it on every cast (as this did) moved it by the facing step each
                    # time, 25 units toward the water per cast, until the character stood in the lake
                    self._fish_spot = (r.x, r.y)
                if f.get("x") or f.get("y"):
                    self._fish_water = (f["x"], f["y"])       # where the float landed = the water
                self._fish_faced = True
                if now - self._fish_cast_at > 120:            # server ends it itself long before this
                    self._fish_phase = "idle"
            elif not fresh and now - self._fish_cast_at > 4.0:
                # no ExFishingStart at all -> the cast was refused (no rod / no bait / not at water)
                self._fish_fails += 1
                self._fish_phase = "idle"
                log.warning("fishing: the cast did not start (%d/5) -- rod + bait equipped, at the water?",
                            self._fish_fails)
                if self._fish_fails >= 5:
                    self._autostop("fishing cannot start here (rod / bait / water)")
                    return
            self._wait(0.4)
            return
        if self._fish_phase == "combat":
            if st == 3:
                self._fish_phase = "done"; self._fish_done_at = now
                if f["win"] == 1:
                    self.fish_catches += 1
                    log.info("fishing: CAUGHT one (#%d)", self.fish_catches)
                else:
                    self.fish_lost += 1
                    log.info("fishing: the fish got away (%d lost)", self.fish_lost)
            elif not self._fish_react(now):
                self._wait(0.2)
            return
        if self._fish_phase == "done":
            if self._fish_pause <= 0.0:
                # the pause before the next cast: log-normal around the setting, and now and then
                # (1 in 12) a longer one -- a look around, a sip of something
                self._fish_pause = human_delay(cfg.fish_recast_delay * 1000.0, sigma=0.4, floor_ms=400.0)
                if random.random() < 1 / 12:
                    self._fish_pause += random.uniform(3.0, 9.0)
            if now - self._fish_done_at < self._fish_pause:
                self._wait(0.3)
                return
            self._fish_pause = 0.0
            self._fish_phase = "idle"
        # idle -> back on the spot, facing the water, shots on, then cast the rod
        if self.frame.is_casting(now):                        # e.g. the resummon spell in flight
            self._wait(0.3)
            return
        r = self._radar
        if self._fish_spot is not None and r is not None and (r.x or r.y):
            sx, sy = self._fish_spot
            d = ((r.x - sx) ** 2 + (r.y - sy) ** 2) ** 0.5
            if (d > 40 or not self._fish_faced) and self._fish_water is not None:
                # A fight / a pickup walked us off the spot, or turned us away from the water (the
                # server refuses a cast that does not face water). Come back FROM BEHIND: walk to a
                # point 35 units on the land side of the spot, then one short move ONTO the spot --
                # that last move sets the heading toward the float and ends exactly where we fished
                # from, so a hundred fights later we still stand on the same spot, not in the lake.
                wx, wy = self._fish_water
                dx, dy = wx - sx, wy - sy
                n = (dx * dx + dy * dy) ** 0.5 or 1.0
                bx, by = int(sx - dx / n * 35), int(sy - dy / n * 35)
                db = ((r.x - bx) ** 2 + (r.y - by) ** 2) ** 0.5
                self.state = "return"
                if db > 25 and (self._fish_back_t0 == 0.0 or now - self._fish_back_t0 < 10.0):
                    if self._fish_back_t0 == 0.0:
                        self._fish_back_t0 = now
                    if self._walk_due(now):
                        self._walk_toward(bx, by, precise=True)
                        self._last_move = now
                        self._last_move_pos = self._pos
                        log.info("fishing: %.0f from the spot -- walking back (via the land side)", d)
                    self._wait(0.6)
                    return
                if db <= 25:
                    self.frame.move_to(int(sx), int(sy))                  # the step onto the spot, facing the water
                else:                                                     # could not reach the land side: face from here
                    self.frame.move_to(int(r.x + dx / n * 25), int(r.y + dy / n * 25))
                    log.info("fishing: the land side of the spot is unreachable -- facing the water from here")
                self._fish_back_t0 = 0.0
                self._fish_faced = True
                log.debug("fishing: onto the spot, facing the water")
                self._wait(1.2)
                return
            if d > 40:                                        # (no water direction known yet)
                self.state = "return"
                if self._walk_due(now):
                    self._walk_toward(sx, sy, precise=True)
                    self._last_move = now
                    self._last_move_pos = self._pos
                    log.info("fishing: %.0f from the spot -- walking back", d)
                self._fish_faced = False
                self._wait(0.6)
                return
        self._fish_shot_on = False                             # a fresh attempt: no charge yet
        self._fish_updates0 = f["updates"]
        self._fish_cast_at = now
        self._fish_phase = "cast"
        self.frame.use_skill(cfg.fish_skill_id, "fishing", hold=0.5)
        log.debug("fishing: rod cast")
        self._wait(1.0)

    def _rod_out(self) -> bool:
        return self.cfg.mode == "fish" and self._fish_phase in ("cast", "combat")

    def _stop_rod(self, why: str) -> None:
        """End fishing NOW (casting Fishing again ends it): the server rejects every other player
        cast while the rod is out, so a heal, an escape scroll, a resummon or our own attack must
        pull it in first. The rod goes back out after the recast delay."""
        log.info("fishing: pulling the rod in (%s)", why)
        self.frame.use_skill(self.cfg.fish_skill_id, "stop fishing", hold=0.3)
        self._fish_phase = "done"
        self._fish_done_at = time.monotonic()
        self._wait(0.8)

    def _fish_new_round(self, f: dict, now: float) -> None:
        """A new minigame round just appeared: note when, draw this round's reaction delay and
        whether it will be a deliberate mistake (and which kind)."""
        if f["updates"] == self._fish_round_seen:
            return
        cfg = self.cfg
        self._fish_round_seen = f["updates"]
        self._fish_round_at = now
        self._fish_react_in = min(0.75, human_delay(float(cfg.fish_react_ms), sigma=0.35, floor_ms=120.0))
        self._fish_oops = bool(cfg.fish_mistake_pct) and random.random() * 100.0 < cfg.fish_mistake_pct
        self._fish_oops_kind = random.choice(("wrong", "miss", "late"))
        if self._fish_oops:
            log.debug("fishing: a deliberate %s this round", self._fish_oops_kind)

    def _fish_react(self, now: float) -> bool:
        """One round of the minigame: on a NEW ExFishingHpRegen, Reel when the fish is pulling
        (hpMode 1) and Pump when it is resting (hpMode 0); a deceptive fish flips that. The server's
        verdict on our previous action (goodUse 2 = wrong) is used to learn the flip live, so a
        misread mode bit can't lose every fish. Returns True when a cast was issued."""
        cfg = self.cfg
        f = self.frame.read_fishing()
        if not f or f["state"] != 2 or f["updates"] == self._fish_seq:
            return False
        if self._fish_last and f["good"] == 2 and self._fish_judged != f["updates"] and not self._fish_oops:
            self._fish_bad += 1
            if self._fish_bad >= 2:                        # twice wrong in a row -> we have it inverted
                self._fish_invert = not self._fish_invert
                self._fish_bad = 0
                log.debug("fishing: flipping reel/pump (server says our actions are wrong)")
        elif f["good"] == 1:
            self._fish_bad = 0
        self._fish_judged = f["updates"]                   # this round's verdict has been counted
        # HUMAN TIMING. A person reads the gauge and reacts a few hundred ms later, never the same
        # twice; the bot used to act on the very next tick, every round, for hours. One reaction
        # delay per round, log-normal around fish_react_ms, capped so it lands inside the round.
        # (The round's start is noted BEFORE the reuse gate below, or the delay would count from
        # whenever the gate opened and creep later every round.)
        self._fish_new_round(f, now)
        if now - self._fish_act_at < 0.9:                  # Reeling/Pumping reuse ~1 s
            return False
        if now - self._fish_round_at < self._fish_react_in:
            return False                                   # still 'reading the gauge'
        if self._fish_oops and self._fish_oops_kind == "miss":
            self._fish_seq = f["updates"]                  # a missed click: this round goes by unplayed
            self._fish_last = ""
            return False
        if self._fish_oops and self._fish_oops_kind == "late" and now - self._fish_round_at < 1.1:
            return False                                   # too slow: the action lands late (or not at all)
        if cfg.fish_shot_id and not self._fish_shot_on:
            # fishing shots have NO auto-use (unlike soul/spirit/beast shots): one is USED by hand
            # before EVERY pump/reel and charges just that action. Two commands per round: the
            # shot this tick, the action next tick (the round is ~1 s, a tick 0.15 s).
            self.frame.use_item(cfg.fish_shot_id, "fishing shot")
            self._fish_shot_on = True
            self._wait(0.15)
            return True
        reel = (f["mode"] == 1) != self._fish_invert
        if self._fish_oops and self._fish_oops_kind == "wrong":
            reel = not reel                                # the wrong button, the way a hand slips
        self._fish_last = "reel" if reel else "pump"
        self.frame.use_skill(cfg.reel_skill_id if reel else cfg.pump_skill_id, self._fish_last, hold=0.3)
        self._fish_shot_on = False                         # the action consumed the charge
        self._fish_seq = f["updates"]                      # one action per round
        self._fish_act_at = now
        self._wait(0.2)
        return True

    def _autostop(self, reason: str) -> None:
        """Stop the farm from inside the brain and record why (the console shows it until START)."""
        log.warning("STOPPED automatically: %s", reason)
        self.stop_reason = reason
        # the last word: from here on Telegram is quiet, which must not read as "all is well"
        if self.copilot is not None:
            self.copilot.alerts.notify("stopped", f"Farming stopped: {reason}", loud=True)
        self.cfg.enabled = False
        self._engaged_obj = 0
        self._run_since = None
        self.state = "stopped"
        self._break_phase = ""
        self.schedule_after_stop()
        if self.on_stop is not None:
            try:
                self.on_stop(reason)
            except Exception:
                log.exception("on_stop callback failed")

    def schedule_after_stop(self) -> None:
        """Arm the after-stop action (cfg.after_stop) -- called by every AUTOMATIC stop, the brain's
        own and the console's out-of-items one. The idle tick fires it after after_stop_delay."""
        if self.cfg.after_stop in ("logout", "restart"):
            self._leave_at = time.monotonic() + max(0.0, self.cfg.after_stop_delay)
            log.info("will %s in %.0fs", "log out" if self.cfg.after_stop == "logout" else "go to character select",
                     self.cfg.after_stop_delay)

    BREAK_KEY_RETRY = 20.0     # press Start again if the world hasn't loaded after this long
    BREAK_KEY_TRIES = 12       # ... this many times (4 min), then give up and stop

    def _break_step(self, now: float) -> bool:
        """Scheduled break state machine. Returns True while it owns the tick (nothing else may act:
        at character select every packet would be refused). Phases: due -> pull the rod in, leave
        to character select ('out') -> wait break_minutes -> press Start ('entering') -> vitals
        move again = back in the world -> settle, re-anchor, carry on."""
        cfg = self.cfg
        # LIVE SETTINGS. The schedule used to be computed once at START, so an edit in the console
        # did nothing until a full restart, and 0 could not cancel a pending or a running break.
        # Re-derive it from the knobs whenever they change: a new interval counts from the edit,
        # 0 cancels (and ends a break that is running right now), a new length re-times a running one.
        if self._break_phase == "":
            if cfg.break_every_min != self._break_sched_min:
                self._break_sched_min = cfg.break_every_min
                if cfg.break_every_min:
                    self._break_next_at = now + cfg.break_every_min * 60.0
                    log.info("break schedule changed: next break in %.0f min", cfg.break_every_min)
                else:
                    self._break_next_at = 0.0
                    log.info("scheduled breaks switched OFF")
        elif self._break_phase == "out":
            if not cfg.break_every_min:
                if self._break_until > now:
                    log.info("scheduled breaks switched OFF -- ending the current break now")
                self._break_until = min(self._break_until, now)
                self._break_sched_min = 0.0
            elif cfg.break_minutes != self._break_sched_len:
                self._break_sched_len = cfg.break_minutes
                self._break_until = self._break_started_at + cfg.break_minutes * 60.0
                log.info("break length changed: back in %.0f s", max(0.0, self._break_until - now))
        if self._break_phase == "out":
            self.state = "break"
            if now >= self._break_until:
                self.frame.char_start()
                self._break_phase = "entering"
                self._break_key_at = now
                self._break_tries = 1
                # the reference is taken HERE, at the character-select screen (nothing publishes
                # vitals there): taken before leaving, the leave itself moved the counter and 're-entry'
                # was confirmed 8 s after Start whether or not the server had taken it
                self._break_vseq = self.frame.vitals_seq()
                log.info("break over -- pressing Start on the character-select screen")
            self._wait(1.0)
            return True
        if self._break_phase == "entering":
            self.state = "re-entering"
            vseq = self.frame.vitals_seq()
            if vseq != self._break_vseq and now - self._break_key_at > 8.0:      # world loaded + settled
                self._break_phase = ""
                self._anchor = None                                              # re-anchor where we stand
                self._fish_spot = self._fish_water = None
                self._fish_back_t0 = 0.0
                self._fish_phase = "idle"
                self._break_next_at = (now + cfg.break_every_min * 60.0) if cfg.break_every_min else 0.0
                self._break_sched_min = cfg.break_every_min
                log.info("back in the world -- farming continues (next break in %.0f min)", cfg.break_every_min)
                self._wait(2.0)
                return True
            if now - self._break_key_at > self.BREAK_KEY_RETRY:
                if self._break_tries >= self.BREAK_KEY_TRIES:
                    self._break_phase = ""
                    self._autostop("could not re-enter the world after the break (Start not accepted?)")
                    return True
                self.frame.char_start()
                self._break_key_at = now
                self._break_tries += 1
                log.info("still not in the world -- pressing Start again (%d)", self._break_tries)
            self._wait(1.0)
            return True
        # not on a break: is one due? (only between fights, alive, rod in)
        if not self._break_next_at or now < self._break_next_at or self._engaged_obj or self.state == "dead":
            return False
        if self._rod_out():
            self._stop_rod("break time")
            return True
        self._break_vseq = self.frame.vitals_seq()
        if self.copilot is not None:
            self.copilot.detector.expect_jump(cfg.break_minutes * 60.0 + 120.0)   # re-entry = a far move
        self.frame.restart()
        self._break_phase = "out"
        self._break_started_at = now
        self._break_sched_len = cfg.break_minutes
        self._break_until = now + cfg.break_minutes * 60.0
        self.state = "break"
        log.info("BREAK: leaving to the character-select screen for %.0f min", cfg.break_minutes)
        self._wait(2.0)
        return True

    def _limits(self, s: Snapshot, now: float) -> bool:
        """Session limits: stop after N minutes of farming since START, or on reaching a level."""
        cfg = self.cfg
        if cfg.session_minutes and self._run_since is not None \
                and now - self._run_since >= cfg.session_minutes * 60.0:
            self._autostop("session limit reached (%g min)" % cfg.session_minutes)
            return True
        if cfg.stop_at_level and s.level and s.level >= cfg.stop_at_level:
            self._autostop("reached level %d" % s.level)
            return True
        return False

    def _is_teammate(self, name: str) -> bool:
        """A party member, a companion / our own linked bot, or a name we accept invitations from:
        never 'a player nearby' (the partner tripping player watch stopped the farm)."""
        n = (name or "").strip().lower()
        pt = self.party
        if not n or pt is None:
            return False
        now = time.monotonic()
        if now - getattr(self, "_team_read_at", 0.0) > 2.0:   # the farmer may not read the roster itself
            self._team_read_at = now
            try:
                pt._read()
            except Exception:
                pass
        if any((m.get("name") or "").strip().lower() == n for m in pt.members()):
            return True
        pc = pt.cfg
        if n in {x.strip().lower() for x in list(pc.companions or []) + list(pc.accept_from or [])}:
            return True
        link = getattr(pt, "link", None)
        return link is not None and any((x or "").lower() == n for x in link.names())

    def _player_watch(self, now: float) -> bool:
        """Anti-PK / GM watch: a PLAYER on the radar matching the name filter (any player when the
        filter is empty) within player_range. Records it in self.threat for the console alert and,
        per player_action, stops the farm or uses the escape item first. Returns True when the tick
        was consumed (we stopped)."""
        cfg = self.cfg
        radar = self._radar
        if not cfg.player_watch or radar is None:
            return False
        pats = [p.lower() for p in (cfg.player_names or []) if p]
        for b in radar.blips:
            if b.kind != BLIP_PLAYER:
                continue
            name = b.name or ""
            if pats and not any(p in name.lower() for p in pats):
                continue
            if self._is_teammate(name):
                continue
            d = radar.dist(b)
            if cfg.player_range and d > cfg.player_range:
                continue
            self.threat = {"name": name or ("#%d" % b.obj), "dist": int(d), "at": now}
            if now - self._threat_log.get(b.obj, 0.0) > 30.0:
                self._threat_log[b.obj] = now
                log.warning("PLAYER nearby: %s (%.0f away) -> %s", self.threat["name"], d, cfg.player_action)
            if cfg.player_action == "escape" and cfg.escape_item_id:
                if self.copilot is not None:
                    self.copilot.detector.expect_jump(45.0)   # an escape scroll IS a teleport, ours
                self.frame.use_item(cfg.escape_item_id)
                self._autostop("player %s nearby -- used escape item" % self.threat["name"])
                return True
            if cfg.player_action in ("stop", "escape"):
                self._autostop("player %s nearby" % self.threat["name"])
                return True
            return False                       # alert only: the console shows self.threat
        return False

    HERBS_LIFE = frozenset({8154, 8600, 8601, 8602, 8952})       # Herb of Life, Greater, Superior (both id families)
    HERBS_MANA = frozenset({8155, 8603, 8604, 8605, 8953})       # Herb of Mana, Greater, Superior (both id families)
    HERB_RECOVERY = 8614                                         # HP and MP: counts as both
    SUPPORT_HERB_REACH = 500                                     # a support walks this far for a herb: the
                                                                 # drops lie where the farmer kills, not at its feet

    CHASE_MEMORY = 3.0     # the server re-sends MoveToPawn about every second while a mob runs at us
    AGGRO_STALE_GAP = 12.0  # no aggro read for longer (STOP, hand-over, afk break) = the ring is a stale backlog;
                            # above the co-pilot micro-pause (<= 8 s) plus the longest wait (2 s): a real hit is never dropped

    def _chasers(self, now: float) -> list:
        """Live hostile blips RUNNING AT US right now (MoveToPawn with us as the target), nearest
        first. Aggro the server shows before the first hit: a social mob that joins in when we hit
        its neighbour. Not an attack -- a chaser never triggers DEFEND; it is the next pick."""
        r = self._radar
        if r is None or not self._chasing:
            return []
        out = []
        for b in r.blips:
            t = self._chasing.get(b.obj)
            if (t is not None and now - t < self.CHASE_MEMORY and b.hostile and not b.dead
                    and b.obj not in self._recent_kills and b.obj != self._engaged_obj):
                out.append(b)
        out.sort(key=r.dist)
        return out

    def _under_fire(self, now: float) -> bool:
        """A LIVE monster is on us: one hit us within AGGRO_MEMORY and is still alive per the aggro
        ring -- the mob we just killed does not count, even before its Die packet lands (its last
        hit was seconds ago; treating it as a threat closed the whole post-fight phase and the bot
        ran to the next mob without sweeping or looting). Damage alone counts only when it landed
        after our last kill and a live hostile stands within add_range. The gate for everything
        that is not fighting or surviving: no sweep, no pickup while it holds."""
        if self._self_obj:
            # a mob RUNNING AT US counts too: no drop walk, no sweep, no sit with it on its way
            return self._aggro_blip(self._self_obj, now) is not None or bool(self._chasers(now))
        # no aggro ring (old DLL): damage after the last kill with a live hostile near us
        return (now - self._dmg_at < 2.0 and self._dmg_at > self._kill_at + 0.3
                and self._count_hostiles(self.cfg.add_range) > 0)

    def _herb_step(self, s: Snapshot, now: float, reach: float = 0.0) -> bool:
        """A HERB lying near us that we need: a Herb of Life when HP is low, a Herb of Mana when MP
        is under herb_mp_at (Recovery counts for both) -- a click on the item, the game walks us
        there. `reach` (0 = herb_range) is how far we walk for it. A mana herb a support needs more
        is left to it (_mana_herbs_left). One order every 3 s, two tries per herb, then it is left."""
        cfg = self.cfg
        if not cfg.herbs or now - self._herb_at < 3.0 or self._radar is None:
            return False
        want = set()
        if s.max_hp and s.hp_ratio < max(cfg.hp_potion_at, 0.5):
            want |= self.HERBS_LIFE | {self.HERB_RECOVERY}
        if s.max_mp and cfg.herb_mp_at and s.mp_ratio < cfg.herb_mp_at and not self._mana_herbs_left(s):
            want |= self.HERBS_MANA | {self.HERB_RECOVERY}
        if not want:
            return False
        reach = reach or cfg.herb_range
        best, bd = None, 1e9
        for b in self._radar.blips:
            if b.is_item and b.type_id in want and self._herb_tries.get(b.obj, 0) < 2:
                d = self._radar.dist(b)
                if d <= reach and d < bd:
                    best, bd = b, d
        if best is None:
            return False
        self._herb_tries[best.obj] = self._herb_tries.get(best.obj, 0) + 1
        self._herb_at = now
        self.frame.target_object(best.obj)                  # Action on an item = pick it up
        self._atk_sent_for = 0                              # the click drops the attack: re-click after
        why = ("MP %.0f%%" % (s.mp_ratio * 100)) if best.type_id in self.HERBS_MANA else ("HP %.0f%%" % (s.hp_ratio * 100))
        log.info("%s -- picking up %s (%.0f away)", why, names.item_name(best.type_id) or "a herb", bd)
        self._wait(0.6)
        return True

    def _mana_herbs_left(self, s: Snapshot) -> bool:
        """SUPPORT FIRST (cfg.herb_support_first): leave the mana herbs to a party member nearby who
        needs MP more -- a support bot (its link says mode party: the elder / recharger keeps the
        whole party going) under herb_mp_at, or anyone whose MP is lower than ours. Only a FARMER
        leaves them; the support itself never does. Read at most once a second."""
        cfg = self.cfg
        if not cfg.herb_support_first or cfg.mode == "party" or self.party is None:
            return False
        now = time.monotonic()
        if now - getattr(self, "_herb_left_at", 0.0) < 1.0:
            return getattr(self, "_herb_left", False)
        self._herb_left_at = now
        mine = s.mp_ratio if s.max_mp else 1.0
        m = self._party_mp_low(cfg.herb_mp_at)
        left = False
        if m is not None:
            frac = m["mp"] / m["max_mp"]
            link = getattr(self.party, "link", None)
            doc = link.get(m.get("name") or "") if link is not None else None
            left = bool(doc and doc.get("mode") == "party") or frac < mine
        self._herb_left = left
        return left

    def _survival(self, s: Snapshot) -> bool:
        cfg = self.cfg
        now = time.monotonic()
        if now - self._last_potion < 2.5:
            return False
        last = getattr(self, "_potion_last", None)
        if last is None:
            last = self._potion_last = {"cp": 0.0, "hp": 0.0, "mp": 0.0}
        cd = getattr(cfg, "potion_cooldown", 12.0)

        def drink(kind, item_id):
            # per-TYPE cooldown: a healing potion is a heal-over-time, re-drinking while it runs
            # just wastes the potion (see FarmConfig.potion_cooldown)
            if now - last[kind] < cd:
                return False
            self.frame.use_item(item_id)
            last[kind] = now
            self._last_potion = now
            self._wait(0.6)
            return True

        # each potion has a live on/off switch on the dashboard (hp_potion_on ...): off = never drink it
        if cfg.cp_potion_id and cfg.cp_potion_on and s.max_cp and s.cp_ratio < cfg.cp_potion_at and drink("cp", cfg.cp_potion_id):
            return True
        if cfg.hp_potion_id and cfg.hp_potion_on and s.hp_ratio < cfg.hp_potion_at and drink("hp", cfg.hp_potion_id):
            return True
        if cfg.mp_potion_id and cfg.mp_potion_on and s.max_mp and s.mp_ratio < cfg.mp_potion_at and drink("mp", cfg.mp_potion_id):
            return True
        return False

    # --- aggro (who hits whom), from the DLL's ring ---------------------------------------
    AGGRO_MEMORY = 4.0         # a hit older than this no longer says "it is on me"

    def _pump_aggro(self, now: float) -> None:
        rd = getattr(self.frame, "read_aggro", None)
        if rd is None:
            return
        try:
            res = rd(self._aggro_seen)
        except Exception:
            return
        if not res:
            return
        entries, total, self_obj = res
        self._aggro_seen = total
        if self_obj:
            self._self_obj = self_obj
        # A GAP since the last read (STOP, a co-pilot pause, an afk break, the fishing hold): the ring
        # filled while nobody read it, and every entry would be stamped 'now' -- the bot defended
        # against attackers from ten minutes ago and blocked looting (code review 2026-09-26). Skip it.
        stale = self._aggro_pumped_at and now - self._aggro_pumped_at > self.AGGRO_STALE_GAP
        self._aggro_pumped_at = now
        if stale:
            return
        watch = self._interrupt_ids()
        from .shareframe import AGGRO_CHASE
        for entry in entries:
            attacker, target = entry[0], entry[1]
            skill = entry[2] if len(entry) > 2 else 0
            if skill == AGGRO_CHASE:
                # RUNNING AT US (MoveToPawn): aggro, but not a hit -- nothing below may treat it as
                # damage. Kept for the next pick (a social mob joining in) and 'something is coming'.
                if self._self_obj and target == self._self_obj and attacker not in self._recent_kills:
                    self._chasing[attacker] = now
                continue
            if self._self_obj and attacker == self._self_obj:
                self._swing_at = now            # our own swing: the auto-attack IS running
                continue
            ab = self._blip(attacker) if self._radar is not None else None
            if ab is not None and not ab.hostile:
                continue                        # a party member's recharge / heal / buff, our summon:
                                                # not an attack (the elder's Recharge counted as one)
            self._hits_on.setdefault(target, {})[attacker] = now
            if self._self_obj and target == self._self_obj and attacker not in self._recent_kills:
                self._hit_at = now              # somebody alive is actually hitting us
                self._stood_up()                # (a hit stands us up server-side)
            if skill and skill in watch:
                self._interrupt = (attacker, now, skill)
        if self._chasing:
            self._chasing = {o: t for o, t in self._chasing.items() if now - t < self.CHASE_MEMORY}
        if entries or len(self._hits_on) > 8:
            for tgt in list(self._hits_on):
                d = {a: t for a, t in self._hits_on[tgt].items() if now - t < self.AGGRO_MEMORY}
                if d:
                    self._hits_on[tgt] = d
                else:
                    del self._hits_on[tgt]

    def _interrupt_ids(self) -> frozenset:
        """Skill ids whose CAST at us / the summon triggers an interrupt (union of the enabled
        categories in cfg.interrupt_on); rebuilt only when the switches change."""
        on = getattr(self.cfg, "interrupt_on", None) or {}
        key = tuple(sorted(k for k, v in on.items() if v))
        if key != self._interrupt_key:
            ids = frozenset()
            for cat in key:
                ids |= debuffs.ids_for(cat)
            self._interrupt_key, self._interrupt_set = key, ids
        return self._interrupt_set

    def _attackers_of(self, obj: int, now: float) -> list:
        """Attacker object ids that hit `obj` within AGGRO_MEMORY, most recent first."""
        d = self._hits_on.get(obj) or {}
        return [a for a, t in sorted(d.items(), key=lambda kv: -kv[1]) if now - t < self.AGGRO_MEMORY]

    def _aggro_blip(self, obj: int, now: float):
        """The radar blip of the most recent LIVE hostile attacker of `obj` (excluded mobs only
        when defend_excluded), or None."""
        if not obj:
            return None
        for a in self._attackers_of(obj, now):
            if a in self._recent_kills:                    # dead by our own count (Die packet may lag)
                continue
            b = self._blip(a)
            if b is None or not b.hostile or b.dead:
                continue
            if not self.cfg.defend_excluded and self._is_excluded(b.type_id):
                continue
            return b
        return None

    CURE_TRIES = 3          # a debuff still there after this many cures is one the cure cannot remove
    CURE_BACKOFF = 30.0     # ... (a stronger poison than the skill's level): leave it this long

    @staticmethod
    def live_effects(effects) -> set:
        """Effect ids that are really ON: an effect our countdown took to 0 s is over even when the
        server has not resent the effect list yet (a finished poison kept firing Cure Poison every
        5 s, 2026-10-09). -1 (permanent / toggle) stays."""
        return {getattr(b, "skill_id", 0) for b in (effects or []) if getattr(b, "seconds", -1) != 0}

    def cure_blocked(self, who, matched, now: float) -> bool:
        """Has the cure for `matched` on `who` failed CURE_TRIES times? Then wait CURE_BACKOFF."""
        rec = self._cure_fail.get((who, frozenset(matched)))
        return bool(rec and rec[1] > now)

    def cure_cast(self, who, matched, cure_id: int, now: float) -> None:
        """Count one cure cast on `who` for the effects `matched`; the CURE_TRIES-th one with the same
        effects still on starts the back-off."""
        key = (who, frozenset(matched))
        rec = self._cure_fail.setdefault(key, [0, 0.0])
        rec[0] += 1
        if rec[0] >= self.CURE_TRIES:
            rec[0], rec[1] = 0, now + self.CURE_BACKOFF
            log.info("cure #%d did not remove %s on %s after %d casts -- leaving it %.0f s",
                     cure_id, self.effect_names(matched), "me" if who == "me" else who,
                     self.CURE_TRIES, self.CURE_BACKOFF)

    def cure_forget(self, who, present: set) -> None:
        """Effects no longer on `who`: their cure history is over."""
        for key in [k for k in self._cure_fail if k[0] == who and not (k[1] & present)]:
            del self._cure_fail[key]

    @staticmethod
    def effect_names(ids) -> str:
        return ", ".join("%s (#%d)" % (debuffs.name_of(i) or names.skill_name(i) or "?", i) for i in sorted(ids))

    def _cures(self, s: Snapshot, now: float, select_ok: bool = True) -> bool:
        """Fire the first enabled Cure whose effect is on me / on the summon and whose cooldown is
        ready. A cast on myself / the summon selects the unit first (one tick) and casts the next,
        like the heals; a servitor action or an item needs no selection. Paralysis / stun block every
        command on the server, so a cure for those only works once the effect has worn off (or the
        servitor's own AI casts it) -- the caster belongs in the priority list instead."""
        cfg = self.cfg
        if not cfg.cures:
            self._cure_pending = None
            return False
        pet = None
        mine = None
        if self._cure_pending is not None:                 # the unit was selected last tick -> cast
            c = self._cure_pending
            self._cure_pending = None
            if c.kind == "self":
                ok = self._selected_self(s)
            else:
                pet = self.frame.read_pet()
                ok = bool(pet and pet.get("obj") and s.target_obj == pet["obj"])
            if ok:
                c._last = now
                self.frame.use_skill(c.id, c.name or "cure")
                matched = getattr(self, "_cure_matched", set())
                self.cure_cast(c.who, matched, c.id, now)
                log.info("cure: %s on %s -> cast #%d on %s", self.effect_names(matched), c.who, c.id,
                         "myself" if c.kind == "self" else "the summon")
                self._wait(cfg.buff_cast_time)
                return True
        for c in cfg.cures:
            ids = c.effect_ids()
            if not c.enabled or not ids or not c.ready(now):
                continue
            if c.who == "summon":
                pet = pet or self.frame.read_pet()
                eff = self.live_effects((pet or {}).get("effects"))
            else:
                if mine is None:
                    mine = self.live_effects(self._active_buffs())
                    self.cure_forget("me", mine)
                eff = mine
            matched = eff & ids
            if not matched or self.cure_blocked(c.who, matched, now):
                continue
            self._cure_matched = matched
            if c.kind == "item":
                if not c.id:
                    continue
                c._last = now
                self.frame.use_item(c.id, c.name)
                self.cure_cast(c.who, matched, c.id, now)
                log.info("cure: %s on %s -> item #%d", self.effect_names(matched), c.who, c.id)
                self._wait(0.6)
                return True
            if c.kind == "petskill":
                if not c.id:
                    continue
                c._last = now
                self.frame.pet_skill(c.id)
                self.cure_cast(c.who, matched, c.id, now)
                log.info("cure: %s on %s -> servitor action %d", self.effect_names(matched), c.who, c.id)
                self._wait(0.5)
                return True
            if not c.id or not self.knows(c.id):            # (a template's cure the class does not have)
                continue
            if self._rod_out():                             # a player cast is refused while fishing
                self._stop_rod("cure")
                return True
            if not select_ok:
                # assist mode, the player is fighting: only a cast that needs no selection may go
                if c.kind == "self" and skillinfo.is_targetless(c.id):
                    c._last = now
                    self.frame.use_skill(c.id, c.name or "cure")
                    self.cure_cast(c.who, matched, c.id, now)
                    log.info("cure: %s on me -> cast #%d (target-less, mid-fight)", self.effect_names(matched), c.id)
                    self._wait(cfg.buff_cast_time)
                    return True
                continue
            if c.kind == "summon":
                pet = pet or self.frame.read_pet()
                if not pet or not pet.get("obj"):
                    continue
                if s.target_obj != pet["obj"]:
                    self.frame.target_object(pet["obj"])
                    self._cure_pending = c
                    self._wait(0.3)
                    return True
            elif not self._selected_self(s):
                self.frame.target_self()
                self._cure_pending = c
                self._wait(0.3)
                return True
            c._last = now
            self.frame.use_skill(c.id, c.name or "cure")
            self.cure_cast(c.who, matched, c.id, now)
            log.info("cure: %s on %s -> cast #%d on %s", self.effect_names(matched), c.who, c.id,
                     "myself" if c.kind == "self" else "the summon")
            self._wait(cfg.buff_cast_time)
            return True
        return False

    def _emergency_items(self, s: Snapshot, now: float) -> bool:
        """Use an inventory item when OUR HP is low -- e.g. a Blessed Scroll of Escape at 15% to flee,
        or a special heal item at 40%. Most urgent tier (lowest `at`) fires first; each has its own
        cooldown so it can't spam. Independent of the HP potion, so several can coexist."""
        items = self.cfg.emergency_items
        if not items or s.max_hp == 0:
            return False
        hp = s.cur_hp / s.max_hp
        for it in sorted(items, key=lambda e: e.at):
            if hp <= it.at and it.ready(now):
                if self._rod_out():            # an escape scroll is refused while fishing
                    self._stop_rod("emergency item")
                    return True
                it._last = now
                if self.copilot is not None:
                    self.copilot.detector.expect_jump(45.0)   # may be an escape scroll: our own teleport
                self.frame.use_item(it.id, it.name)
                log.info("emergency item %s at HP %.0f%%", it.name or ("#" + str(it.id)), hp * 100)
                if it.stop:
                    self._autostop("escaped with %s at HP %.0f%%" % (it.name or ("#" + str(it.id)), hp * 100))
                    if self._leave_at:                    # log off / char select only AFTER the scroll has
                        self._leave_at = max(self._leave_at, now + 20.0)   # landed us in town (its cast time)
                    return True
                self._wait(0.6)
                return True
        return False

    def run(self) -> None:
        log.info("farm brain attached to frame (pid %d)", self.frame.pid)
        while self.running:
            cp = self.copilot
            if cp is not None:
                # even the poll interval is uneven: no fixed 150 ms heartbeat anywhere in the loop
                nap = human_delay(self.cfg.tick * 1000.0, sigma=cp.paranoia.tick_sigma, floor_ms=40.0)
            else:
                nap = self.cfg.tick
            # ... but wake when the next decision is DUE if that is sooner: a 0.08 s loot poll
            # waited out the whole ~0.15 s heartbeat, which set the pace of every pile (2026-11-01)
            # (only a due time in the FUTURE: stopped / paused, _next lies in the past and the loop
            # must keep its normal pace, not spin)
            due = self._next - time.monotonic()
            if 0.0 < due < nap:
                nap = max(0.02, due)
            time.sleep(nap)
            try:
                self.tick()
            except Exception:
                log.exception("farm tick failed")
