"""events.py -- event bus, anomaly detection and the pause/handover switch.

The frame pump (layer.py) pushes raw game facts into the bus (position, nearby players,
whispers, death, mob list). AnomalyDetector turns them into 'anomaly' events. BotController is
the single place the bot loop checks before doing anything.

Design rule: the bot never tries to *handle* a GM or an unexpected situation. It stops and
hands over. A human answering within seconds beats any script.
"""
from __future__ import annotations

import json
import math
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


@dataclass
class Event:
    kind: str                 # 'pos', 'players', 'whisper', 'death', 'anomaly', ...
    data: dict = field(default_factory=dict)
    t: float = field(default_factory=time.time)


class EventBus:
    """Minimal pub/sub. Handlers run synchronously in the publisher's thread -- keep them fast.
    A handler that raises is logged and skipped, never allowed to take the publisher down."""

    def __init__(self, on_error: Callable[[Exception, str], None] | None = None):
        self._subs: dict[str, list[Callable[[Event], None]]] = defaultdict(list)
        self._on_error = on_error

    def subscribe(self, kind: str, handler: Callable[[Event], None]) -> None:
        self._subs[kind].append(handler)

    def publish(self, _kind: str, **data) -> Event:
        # underscore name so event payloads can freely use 'kind' as a field (anomalies do)
        ev = Event(_kind, data)
        for h in list(self._subs[_kind]) + list(self._subs["*"]):   # "*" = wildcard (session log)
            try:
                h(ev)
            except Exception as e:                                  # noqa: BLE001
                if self._on_error is not None:
                    self._on_error(e, _kind)
        return ev


class BotController:
    """The pause switch. The bot loop must call `is_paused()` at the top of every tick (and hold
    if so) and before any game action. Handover = pause + alert."""

    def __init__(self, bus: EventBus):
        self.bus = bus
        self._running = threading.Event()
        self._running.set()
        self.paused_reason: str | None = None
        self.paused_at: float = 0.0

    def pause(self, reason: str) -> bool:
        if self._running.is_set():
            self._running.clear()
            self.paused_reason = reason
            self.paused_at = time.time()
            self.bus.publish("pause", reason=reason)
            return True
        return False

    def resume(self, by: str = "human") -> bool:
        if not self._running.is_set():
            self._running.set()
            self.paused_reason = None
            self.paused_at = 0.0
            self.bus.publish("resume", by=by)
            return True
        return False

    def is_paused(self) -> bool:
        return not self._running.is_set()

    def wait_if_paused(self, timeout: float | None = None) -> bool:
        """Block the calling thread while paused (scripts). The brain does NOT use this -- it keeps
        ticking so the frame pump and whisper outbox stay alive -- it checks is_paused() instead."""
        return self._running.wait(timeout)


class AnomalyDetector:
    """Subscribes to raw events and raises 'anomaly' events with a severity.
    severity: 'info' (log + soft alert), 'pause' (stop the bot and alert loudly).

    Position events arrive from the frame in BURSTS (the radar position refreshes when the
    character arrives somewhere, every few seconds), so 'teleport' is judged on the speed since
    the position LAST CHANGED, and on a minimum jump -- a burst-delayed run is ~150 units/s, a
    GM teleport is thousands of units in one hop."""

    def __init__(self, bus: EventBus, controller: BotController, *,
                 gm_patterns=(r"^gm[_ ]", r"\[gm\]", r"^admin"),
                 friends: set[str] | None = None,
                 player_radius: float = 900.0,
                 teleport_speed: float = 300.0,
                 teleport_min_jump: float = 1500.0,
                 stale_pos_s: float = 30.0,
                 warmup_s: float = 60.0):
        self.bus = bus
        self.ctl = controller
        pats = [p for p in (gm_patterns or ()) if p]
        self.gm_re = re.compile("|".join(pats), re.IGNORECASE) if pats else None
        self.friends = {f.lower() for f in (friends or set())}
        self.player_radius = player_radius
        self.teleport_speed = teleport_speed     # units/sec above which a move isn't walking
        self.teleport_min_jump = teleport_min_jump
        self.stale_pos_s = stale_pos_s           # no position for this long -> re-baseline silently
        self.warmup_s = warmup_s
        self.pause_on_death = True               # False = death is a soft alert only
        self.started = time.time()
        self._last_pos: tuple[float, float, float, float] | None = None   # x, y, z, t of last CHANGE
        self._last_pos_t = 0.0
        self._expect_jump_until = 0.0
        self._seen_mobs: set[str] = set()
        self._players_near: set[str] = set()

        bus.subscribe("pos", self.on_pos)
        bus.subscribe("players", self.on_players)
        bus.subscribe("whisper", self.on_whisper)
        bus.subscribe("death", self.on_death)
        bus.subscribe("mobs", self.on_mobs)

    # -- helpers ------------------------------------------------------------

    def is_gm(self, name: str) -> bool:
        return bool(self.gm_re and name and self.gm_re.search(name))

    team_fn = None          # callable(name) -> bool: the brain's party members / linked bots

    def is_friend(self, name: str) -> bool:
        """A configured friend -- or a TEAMMATE (party member, our own linked bot): the buffer kept
        raising 'player nearby' about the farmer and back, 60 alerts a day (2026-10-01)."""
        if not name:
            return False
        if name.lower() in self.friends:
            return True
        fn = self.team_fn
        try:
            return bool(fn and fn(name))
        except Exception:
            return False

    def expect_jump(self, seconds: float = 30.0) -> None:
        """The bot itself is about to move far (escape scroll, To Village, character select):
        ignore the next position jump for `seconds` instead of reading it as a GM teleport."""
        self._expect_jump_until = max(self._expect_jump_until, time.time() + seconds)

    def _raise(self, kind: str, severity: str, **detail) -> None:
        self.bus.publish("anomaly", kind=kind, severity=severity, **detail)
        if severity == "pause":
            self.ctl.pause(f"anomaly:{kind}")

    # -- raw event handlers -------------------------------------------------

    def on_pos(self, ev: Event) -> None:
        x, y, z, t = ev.data["x"], ev.data["y"], ev.data.get("z", 0), ev.t
        if not (x or y):
            return                                        # loading screen / unknown: ignore
        last = self._last_pos
        if last is None or t - self._last_pos_t > self.stale_pos_s:
            self._last_pos = (x, y, z, t)                 # (re)baseline, nothing to compare with
            self._last_pos_t = t
            return
        self._last_pos_t = t
        lx, ly, lz, lt = last
        dist = math.dist((x, y), (lx, ly))
        if dist < 1:
            return                                        # standing still: keep the change time
        dt = max(t - lt, 1e-3)
        speed = dist / dt
        expected = ev.data.get("expected", False) or t < self._expect_jump_until
        # A position jump far faster than any walk/run speed AND far longer than a burst-delayed
        # run = we were teleported. GMs do this to see whether the character reacts like a person.
        if dist >= self.teleport_min_jump and speed > self.teleport_speed and not expected:
            self._raise("teleport", "pause", speed=round(speed), dist=round(dist),
                        from_=[round(lx), round(ly), round(lz)], to=[round(x), round(y), round(z)])
        self._last_pos = (x, y, z, t)

    def on_players(self, ev: Event) -> None:
        """ev.data['players'] = [{'name': str, 'dist': float}, ...] -- everyone the client knows about."""
        near_now = set()
        gm_now = set()
        for p in ev.data.get("players", ()):
            name = p.get("name") or ""
            if self.is_gm(name):
                # ONCE per arrival: while the GM stays in view the alert (and the pause) used to
                # be raised again on every pump -- 202 alerts in 8 minutes (2026-10-09). A resume
                # by the player while the GM is still there is the player's decision.
                gm_now.add(name)
                if name not in getattr(self, "_gm_near", set()):
                    self._raise("gm_visible", "pause", name=name, dist=round(p.get("dist", 0)))
                continue
            if p.get("dist", 1e9) <= self.player_radius and not self.is_friend(name):
                near_now.add(name)
        for name in sorted(near_now - self._players_near):            # newly arrived
            self._raise("player_nearby", "info", name=name)
        self._players_near = near_now
        self._gm_near = gm_now

    def on_whisper(self, ev: Event) -> None:
        sender = ev.data.get("sender") or ""
        if self.is_gm(sender):
            self._raise("gm_whisper", "pause", sender=sender, text=ev.data.get("text", ""))
        # a normal whisper is not an anomaly -- chat_responder decides what to do with it

    def on_death(self, ev: Event) -> None:
        self._raise("death", "pause" if self.pause_on_death else "info")

    def set_gm_patterns(self, patterns) -> None:
        pats = [str(p) for p in (patterns or ()) if str(p).strip()]
        self.gm_re = re.compile("|".join(pats), re.IGNORECASE) if pats else None

    def on_mobs(self, ev: Event) -> None:
        """ev.data['mobs'] = [{'name': str, 'id': int, ...}]. A mob type never seen at this spot is
        worth a look (servers spawn bait mobs), but only after the warm-up so the first radar
        snapshot doesn't raise one alert per species."""
        warm = ev.data.get("warmup_done")
        if warm is None:
            warm = time.time() - self.started >= self.warmup_s
        known = self._known_mobs()
        for m in ev.data.get("mobs", ()):
            key = str(m.get("name") or m.get("id") or "")
            if not key or key in self._seen_mobs:
                continue
            self._seen_mobs.add(key)
            if key in known:
                continue                  # seen in an earlier session: not new at this spot
            known.add(key)
            self._save_known_mobs(known)
            if warm:
                self._raise("unknown_mob", "info", name=key, id=m.get("id"))

    # Species seen in ANY earlier session: a transforming mob (Alliance of Splendor's second form
    # only appears once the first is hit) raised 'unknown mob' every session, ~230 alerts a week.
    # Opt-in: the co-pilot layer points it at <sessions>/seen_mobs.json; None (a bare detector in
    # tests / scripts) = remember for this session only, never touch a file.
    KNOWN_MOBS_FILE = None

    def _known_mobs(self) -> set:
        if getattr(self, "_known", None) is None:
            self._known = set()
            if self.KNOWN_MOBS_FILE:
                try:
                    self._known = set(json.loads(Path(self.KNOWN_MOBS_FILE).read_text(encoding="utf-8")))
                except Exception:
                    pass
        return self._known

    def _save_known_mobs(self, known: set) -> None:
        if not self.KNOWN_MOBS_FILE:
            return
        try:
            f = Path(self.KNOWN_MOBS_FILE)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps(sorted(known)), encoding="utf-8")
        except Exception:
            pass
