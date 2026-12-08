"""The farming state machine.

One tick every ``TICK`` seconds decides a single action. Keeping it to one
action per tick is deliberate: the server rate-limits and, more importantly, a
bot that fires three packets in the same millisecond looks nothing like a
person clicking.

Control is via in-game chat. Type ``.bot on`` in any chat channel and the proxy
swallows the message before it reaches the server -- nobody sees it -- and
toggles the loop. ``.help`` lists the rest.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from enum import Enum, auto

from . import packets as pk
from .buffer import ReadError, Reader
from .opcodes import C, S
from .world import Entity, World, distance

log = logging.getLogger("l2bot.brain")

TICK = 0.25

# Object ids the server hands out are large; anything below this is not one.
# Used to sanity-check the inventory scan.
MIN_OBJECT_ID = 0x1000


@dataclass
class SkillSpec:
    id: int
    cooldown: float = 5.0
    mp_cost: int = 0
    # Only cast when the target still has at least this much HP left, so a
    # finishing blow is not wasted on an expensive nuke.
    min_target_hp: float = 0.0
    _last_used: float = field(default=0.0, repr=False)

    def ready(self, now: float) -> bool:
        return now - self._last_used >= self.cooldown


@dataclass
class BotConfig:
    enabled: bool = False

    # Farm zone. Anchored on wherever you stood when you typed .home.
    home_x: int = 0
    home_y: int = 0
    home_z: int = 0
    radius: int = 1500
    home_set: bool = False

    # Targeting
    npc_ids: list[int] = field(default_factory=list)  # empty = any attackable
    ignore_npc_ids: list[int] = field(default_factory=list)
    max_target_range: int = 1200
    melee_range: int = 80

    # Combat
    skills: list[SkillSpec] = field(default_factory=list)
    soulshot_item_id: int = 0
    soulshot_period: float = 30.0

    # Consumables (item template ids -- the bot finds their object ids itself)
    hp_potion_item_id: int = 0
    hp_potion_at: float = 0.55
    mp_potion_item_id: int = 0
    mp_potion_at: float = 0.30
    cp_potion_item_id: int = 0
    cp_potion_at: float = 0.50
    potion_cooldown: float = 3.0

    # Safety
    flee_at_hp: float = 0.25
    stop_if_player_within: int = 0  # 0 disables
    loot: bool = True
    loot_range: int = 700

    # Pacing -- every delay gets jitter so the timing is not machine-perfect.
    jitter: float = 0.35
    announce_in_game: bool = False


class State(Enum):
    IDLE = auto()
    APPROACH = auto()
    FIGHT = auto()
    LOOT = auto()
    FLEE = auto()
    DEAD = auto()


class Brain:
    def __init__(self, link, world: World, cfg: BotConfig) -> None:
        self.link = link
        self.world = world
        self.cfg = cfg
        self.state = State.IDLE
        self.running = True

        self._inventory: dict[int, int] = {}  # item template id -> object id
        self._next_action = 0.0
        self._last_potion = 0.0
        self._last_soulshot = 0.0
        self._state_since = time.monotonic()
        self._attacking: int = 0
        self._blacklist: dict[int, float] = {}  # object id -> ignore until

    # --- helpers --------------------------------------------------------

    def _wait(self, seconds: float) -> None:
        """Hold off the next action, with jitter so intervals are not uniform."""
        j = 1.0 + random.uniform(-self.cfg.jitter, self.cfg.jitter)
        self._next_action = time.monotonic() + max(0.05, seconds * j)

    def _goto(self, state: State) -> None:
        if state is not self.state:
            log.info("state %s -> %s", self.state.name, state.name)
            self.state = state
            self._state_since = time.monotonic()

    @property
    def _in_state_for(self) -> float:
        return time.monotonic() - self._state_since

    async def say(self, text: str) -> None:
        log.info("bot: %s", text)
        if not self.cfg.announce_in_game:
            return
        try:
            from .buffer import Writer
            body = (
                Writer().c(S.CREATURE_SAY).d(0).d(0).s("bot").s(text).bytes()
            )
            await self.link.send_to_client(body)
        except Exception:
            log.debug("in-game announce failed", exc_info=True)

    # --- packet hooks ---------------------------------------------------

    async def on_server_packet(self, body: bytes) -> bool:
        self.world.feed_server(body)
        if body and body[0] in (S.ITEM_LIST, S.INVENTORY_UPDATE):
            self._rescan_inventory(body)
        return False

    async def on_client_packet(self, body: bytes) -> bool:
        self.world.feed_client(body)
        if body and body[0] == C.SAY2:
            handled = await self._maybe_command(body)
            if handled:
                return True  # swallow: never reaches the server
        return False

    async def _maybe_command(self, body: bytes) -> bool:
        try:
            text = Reader(body, pos=1).s()
        except ReadError:
            return False
        if not text.startswith("."):
            return False

        parts = text[1:].split()
        if not parts:
            return False
        cmd, args = parts[0].lower(), parts[1:]
        cfg = self.cfg

        if cmd == "bot":
            cfg.enabled = args[0].lower() in ("on", "1", "start") if args else not cfg.enabled
            await self.say(f"farming {'ON' if cfg.enabled else 'OFF'}")
        elif cmd == "home":
            me = self.world.me
            cfg.home_x, cfg.home_y, cfg.home_z = me.x, me.y, me.z
            cfg.home_set = True
            if args and args[0].isdigit():
                cfg.radius = int(args[0])
            await self.say(f"home set to ({me.x},{me.y},{me.z}) r={cfg.radius}")
        elif cmd == "status":
            await self.say(
                f"{self.state.name} enabled={cfg.enabled} {self.world.health()}"
            )
        elif cmd == "help":
            await self.say(".bot on|off | .home [radius] | .status | .stop")
        elif cmd == "stop":
            cfg.enabled = False
            await self.say("stopped")
        else:
            return False
        return True

    def _rescan_inventory(self, body: bytes) -> None:
        """Locate consumables by scanning for their template id.

        ItemList's exact field layout drifts between server builds, but one
        thing is fixed: each entry stores the object id in the dword
        immediately before the item id. Scanning for the item ids we care about
        and stepping back four bytes is therefore far more reliable than
        decoding the whole record -- and we only need a handful of items.
        """
        wanted = {
            i
            for i in (
                self.cfg.hp_potion_item_id,
                self.cfg.mp_potion_item_id,
                self.cfg.cp_potion_item_id,
                self.cfg.soulshot_item_id,
            )
            if i
        }
        if not wanted:
            return
        for item_id in wanted:
            needle = item_id.to_bytes(4, "little")
            start = 4
            while True:
                idx = body.find(needle, start)
                if idx < 4:
                    break
                obj = int.from_bytes(body[idx - 4 : idx], "little")
                if obj >= MIN_OBJECT_ID:
                    if self._inventory.get(item_id) != obj:
                        log.info("inventory: item %d -> object %d", item_id, obj)
                    self._inventory[item_id] = obj
                    break
                start = idx + 1

    # --- actions --------------------------------------------------------

    async def _action_on(self, e: Entity) -> None:
        me = self.world.me
        await self.link.send_to_server(pk.build_action(e.object_id, me.x, me.y, me.z))

    async def _walk_to(self, x: int, y: int, z: int) -> None:
        me = self.world.me
        await self.link.send_to_server(pk.build_move_to(x, y, z, me.x, me.y, me.z))

    async def _use_potion(self, item_id: int) -> bool:
        obj = self._inventory.get(item_id)
        if not obj:
            return False
        now = time.monotonic()
        if now - self._last_potion < self.cfg.potion_cooldown:
            return False
        self._last_potion = now
        await self.link.send_to_server(pk.build_use_item(obj))
        return True

    # --- the loop -------------------------------------------------------

    async def run(self) -> None:
        await self.link.connected.wait()
        log.info("brain attached; type .help in game chat for controls")
        while self.running:
            await asyncio.sleep(TICK)
            try:
                await self.tick()
            except Exception:
                log.exception("tick failed")

    async def tick(self) -> None:
        cfg, world, me = self.cfg, self.world, self.world.me

        if me.dead:
            self._goto(State.DEAD)
            return
        if not cfg.enabled or not world.entered_world:
            return
        if time.monotonic() < self._next_action:
            return
        if not me.position_known or me.max_hp == 0:
            return  # still waiting for the first UserInfo

        # --- interrupts, checked before anything else -------------------

        if await self._survival():
            return

        if cfg.stop_if_player_within:
            near = [
                p for p in world.players()
                if world.dist_to(p) <= cfg.stop_if_player_within
            ]
            if near:
                cfg.enabled = False
                await self.say(
                    f"player {near[0].name or near[0].object_id} nearby -- stopping"
                )
                return

        if cfg.soulshot_item_id and (
            time.monotonic() - self._last_soulshot > cfg.soulshot_period
        ):
            if await self._use_soulshot():
                return

        # --- state machine ----------------------------------------------

        if self.state is State.DEAD:
            self._goto(State.IDLE)
        if self.state is State.FLEE:
            await self._tick_flee()
        elif self.state is State.LOOT:
            await self._tick_loot()
        elif self.state is State.APPROACH:
            await self._tick_approach()
        elif self.state is State.FIGHT:
            await self._tick_fight()
        else:
            await self._tick_idle()

    async def _survival(self) -> bool:
        """Potions and fleeing. Returns True if it consumed this tick."""
        cfg, me = self.cfg, self.world.me

        if cfg.cp_potion_item_id and me.max_cp and me.cp_ratio < cfg.cp_potion_at:
            if await self._use_potion(cfg.cp_potion_item_id):
                self._wait(0.6)
                return True

        if cfg.hp_potion_item_id and me.hp_ratio < cfg.hp_potion_at:
            if await self._use_potion(cfg.hp_potion_item_id):
                self._wait(0.6)
                return True

        if cfg.mp_potion_item_id and me.max_mp and me.mp_ratio < cfg.mp_potion_at:
            if await self._use_potion(cfg.mp_potion_item_id):
                self._wait(0.6)
                return True

        if me.hp_ratio < cfg.flee_at_hp and self.state is not State.FLEE:
            await self.say(f"HP {me.hp_ratio:.0%} -- disengaging")
            self._goto(State.FLEE)
            return False
        return False

    async def _use_soulshot(self) -> bool:
        obj = self._inventory.get(self.cfg.soulshot_item_id)
        if not obj:
            return False
        self._last_soulshot = time.monotonic()
        await self.link.send_to_server(pk.build_use_item(obj))
        self._wait(0.4)
        return True

    async def _tick_flee(self) -> None:
        """Break off, walk back to home, and wait for HP to come back."""
        cfg, me = self.cfg, self.world.me
        if me.hp_ratio > 0.85:
            await self.say("recovered")
            self._goto(State.IDLE)
            return
        if cfg.home_set:
            d = distance(me.x, me.y, me.z, cfg.home_x, cfg.home_y, cfg.home_z)
            if d > 200:
                await self._walk_to(cfg.home_x, cfg.home_y, cfg.home_z)
                self._wait(2.0)
                return
        # Sitting still regenerates faster than running in circles.
        self._wait(3.0)

    async def _tick_idle(self) -> None:
        cfg, world = self.cfg, self.world

        if cfg.loot:
            item = self._pick_loot()
            if item is not None:
                self._goto(State.LOOT)
                return

        mob = self._pick_target()
        if mob is None:
            # Nothing to kill. Drift back toward home so the next respawn is
            # in range, otherwise just idle.
            me = world.me
            if cfg.home_set:
                d = distance(me.x, me.y, me.z, cfg.home_x, cfg.home_y, cfg.home_z)
                if d > cfg.radius * 0.6:
                    await self._walk_to(cfg.home_x, cfg.home_y, cfg.home_z)
                    self._wait(2.5)
                    return
            self._wait(1.5)
            return

        self._attacking = mob.object_id
        self._goto(State.APPROACH)
        await self._action_on(mob)
        self._wait(0.8)

    async def _tick_approach(self) -> None:
        world = self.world
        mob = world.objects.get(self._attacking)
        if mob is None or mob.dead:
            self._goto(State.IDLE)
            return

        d = world.dist_to(mob)
        if d <= self.cfg.melee_range * 3:
            self._goto(State.FIGHT)
            return

        if self._in_state_for > 20.0:
            # Never got there -- unreachable geometry, or the mob kited away.
            log.info("giving up approach on %d", mob.object_id)
            self._blacklist[mob.object_id] = time.monotonic() + 60
            self._goto(State.IDLE)
            return

        await self._action_on(mob)  # re-issuing walks us into range
        self._wait(1.2)

    async def _tick_fight(self) -> None:
        world, cfg = self.world, self.cfg
        mob = world.objects.get(self._attacking)
        if mob is None or mob.dead:
            self._goto(State.LOOT if cfg.loot else State.IDLE)
            self._wait(0.6)
            return

        if self._in_state_for > 90.0:
            log.info("fight with %d is taking too long, abandoning", mob.object_id)
            self._blacklist[mob.object_id] = time.monotonic() + 120
            self._goto(State.IDLE)
            return

        now = time.monotonic()
        me = world.me
        for skill in cfg.skills:
            if not skill.ready(now):
                continue
            if skill.mp_cost and me.cur_mp < skill.mp_cost:
                continue
            if mob.max_hp and mob.hp_ratio < skill.min_target_hp:
                continue
            skill._last_used = now
            await self.link.send_to_server(pk.build_use_skill(skill.id))
            self._wait(1.6)
            return

        # No skill available: make sure the auto-attack is actually running.
        if not me.in_combat:
            await self._action_on(mob)
        self._wait(1.2)

    async def _tick_loot(self) -> None:
        item = self._pick_loot()
        if item is None:
            self._goto(State.IDLE)
            return
        if self._in_state_for > 15.0:
            self._blacklist[item.object_id] = time.monotonic() + 60
            self._goto(State.IDLE)
            return
        await self._action_on(item)
        self._wait(0.8)

    # --- selection ------------------------------------------------------

    def _blacklisted(self, object_id: int) -> bool:
        until = self._blacklist.get(object_id)
        if until is None:
            return False
        if time.monotonic() > until:
            del self._blacklist[object_id]
            return False
        return True

    def _pick_target(self) -> Entity | None:
        cfg, world, me = self.cfg, self.world, self.world.me
        best: Entity | None = None
        best_d = float("inf")
        for mob in world.monsters():
            if self._blacklisted(mob.object_id):
                continue
            if cfg.npc_ids and mob.npc_id not in cfg.npc_ids:
                continue
            if mob.npc_id in cfg.ignore_npc_ids:
                continue
            d = world.dist_to(mob)
            if d > cfg.max_target_range:
                continue
            if cfg.home_set:
                from_home = distance(
                    mob.x, mob.y, mob.z, cfg.home_x, cfg.home_y, cfg.home_z
                )
                if from_home > cfg.radius:
                    continue
            if d < best_d:
                best, best_d = mob, d
        return best

    def _pick_loot(self) -> Entity | None:
        world, cfg = self.world, self.cfg
        best: Entity | None = None
        best_d = float("inf")
        for item in world.ground_items():
            if self._blacklisted(item.object_id):
                continue
            d = world.dist_to(item)
            if d > cfg.loot_range:
                continue
            if d < best_d:
                best, best_d = item, d
        return best
