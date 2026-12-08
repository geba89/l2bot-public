"""layer.py -- CopilotLayer: one object that owns the bus, the pause switch, the detector, the
alerts, the whisper responder, the session log and the paranoia profile.

Two threads talk to it:
  * the BRAIN thread calls `pump()` at the top of every tick (turns the shared frame into bus
    events) and `flush_outbox()` (sends at most one queued whisper through the frame's command
    slot -- the brain owns that slot, so nobody else writes to it);
  * WEB threads call `ctl.pause/resume`, `chat.human_answer`, `status()` and subscribe to alerts.

The LLM never gets near the frame: its text lands in `outbox`, and the brain decides when it goes.
"""
from __future__ import annotations

import logging
import os
import queue
import time
from collections import deque
from pathlib import Path

from .alerts import ALERT_KINDS, Alerts
from .chat_responder import ChatResponder
from .events import AnomalyDetector, BotController, EventBus
from .humanize import Paranoia, paranoia_for
from .. import names
from ..shareframe import SYSARG_ITEM, SYSARG_NUMBER
from .chat_notify import ChatNotifier
from .profile import ROOT, SERVERS_DIR, ServerProfile, load_dotenv, load_profile
from .session_log import SessionLog

log = logging.getLogger("l2bot.copilot")

POS_PERIOD_S = 2.0        # how often position / players / mobs are published
PUMP_PERIOD_S = 0.4       # how often the frame is sensed at all (chat, death)
SWITCH_CHECK_S = 5.0      # how often the shared server profile is checked for new alert switches


class CopilotLayer:
    def __init__(self, frame, profile: ServerProfile | None = None, *,
                 sessions_dir: str | Path | None = None, chat_client=None,
                 telegram_token: str | None = None, telegram_chat_id: str | None = None,
                 dotenv: bool = True):
        if dotenv:
            load_dotenv()                                   # ANTHROPIC_API_KEY, TELEGRAM_*
        self.frame = frame
        self.profile = profile or ServerProfile()
        prof = self.profile
        self.bus = EventBus(on_error=lambda e, kind: log.exception("handler for %r failed: %s", kind, e))
        self.log = SessionLog(sessions_dir or (ROOT / "sessions"))
        self.bus.subscribe("*", self._log_event)             # everything on the bus is logged
        self.ctl = BotController(self.bus)
        self.detector = AnomalyDetector(
            self.bus, self.ctl, gm_patterns=prof.gm_patterns, friends=set(prof.friends),
            player_radius=prof.player_radius, teleport_speed=prof.teleport_speed,
            teleport_min_jump=prof.teleport_min_jump, warmup_s=prof.unknown_mob_warmup_s)
        self.detector.pause_on_death = bool(prof.pause_on_death)
        # mob species are remembered across sessions (no 'unknown mob' for a known one), next to
        # the session logs -- so a test's temporary sessions folder keeps its own list
        self.detector.KNOWN_MOBS_FILE = Path(sessions_dir or (ROOT / "sessions")) / "seen_mobs.json"
        self.alerts = Alerts(self.bus, telegram_token=telegram_token, telegram_chat_id=telegram_chat_id,
                             min_interval_s=prof.alert_min_interval_s, off=prof.alerts_off,
                             telegram_on=prof.telegram_alerts)
        self.paranoia: Paranoia = paranoia_for(prof.paranoia, **prof.paranoia_overrides())
        self.rhythm = self.paranoia.rhythm
        self.outbox: queue.Queue = queue.Queue()
        self.chat = ChatResponder(
            self.bus, self.enqueue_whisper, self.log.log, model=prof.chat_model,
            enabled=prof.chat_enabled, handover_wait_s=prof.handover_wait_s,
            reply_delay_ms=prof.chat_reply_delay_ms, max_per_min=prof.chat_max_per_min,
            owner_name=prof.owner_name or None, extra_prompt=prof.chat_extra_prompt,
            is_gm=self.detector.is_gm, client=chat_client)
        self.started = time.time()
        # pump state
        self._pump_at = 0.0
        self._radar_at = 0.0
        self._chat_seen: int | None = None
        self._sys_seen: int | None = None
        self.pickup_ids: list = []                      # system messages meaning "obtained", from the brain
        self._was_alive: bool | None = None
        self._own_name = ""
        self._pump_error_logged = False
        self.sent_whispers = 0
        self.chat_notify = ChatNotifier(self.alerts, prof.chat_notify, ROOT / "logs" / "chat-seen")
        self.chat_lines: deque = deque(maxlen=200)      # every channel, for the panel's chat card
        self.profile_path = SERVERS_DIR / f"{prof.name}.yaml"
        self._profile_stamp = self._profile_file_stamp()
        self._switches_at = 0.0
        self._audit_at = 0.0                            # the live self-audit is recomputed every few s
        self._audit = None
        self.log.log("copilot_start", profile=prof.name, paranoia=prof.paranoia,
                     chat_enabled=prof.chat_enabled, gm_patterns=prof.gm_patterns,
                     friends=len(prof.friends))
        log.info("co-pilot layer on: profile %s, paranoia %s, whisper auto-reply %s",
                 prof.name, prof.paranoia, "on" if prof.chat_enabled else "off")

    # -- logging ---------------------------------------------------------------

    def _log_event(self, ev) -> None:
        if ev.kind in ("players", "mobs"):
            # periodic radar snapshots: log the shape, not 64 entries every 2 s
            items = ev.data.get(ev.kind) or []
            self.log.log(ev.kind, count=len(items),
                         nearest=(items[0].get("name") if items else None))
            return
        self.log.log(ev.kind, **ev.data)

    # -- outbound whispers (brain thread sends them) ---------------------------

    CHANNELS = {"all": 0, "shout": 1, "tell": 2, "party": 3, "clan": 4, "trade": 8, "alliance": 9}
    NOTIFY_CHANNELS = ("all", "shout", "party", "clan", "trade", "alliance")   # whispers have their own alert

    def enqueue_whisper(self, to: str, text: str) -> None:
        self.outbox.put((2, text, to))

    def enqueue_say(self, channel, text: str, to: str = "", source: str = "human") -> None:
        """Queue one chat line for the brain thread to send. channel = a name from CHANNELS or a
        Say2 type number; a whisper needs `to`. Logged as chat_out with its source."""
        ctype = self.CHANNELS.get(str(channel).lower()) if not isinstance(channel, int) else channel
        if ctype is None:
            raise ValueError(f"unknown chat channel {channel!r}")
        text = " ".join((text or "").split())[:100]
        to = (to or "").strip() if ctype == 2 else ""      # a recipient only means something on a whisper
        if not text or (ctype == 2 and not to):
            return
        self.outbox.put((ctype, text, to))
        self.log.log("chat_out", channel=ctype, to=to, text=text, source=source)

    def flush_outbox(self) -> bool:
        """Send ONE queued chat line through the frame. Called by the brain thread only (the frame's
        command channel is a single slot the brain already paces). True = a command was issued."""
        try:
            ctype, text, to = self.outbox.get_nowait()
        except queue.Empty:
            return False
        fn = getattr(self.frame, "say2", None)
        if fn is None:
            log.warning("frame has no say2(); dropping chat line to %s", to or "channel %d" % ctype)
            return False
        try:
            fn(ctype, text, to)
            if ctype == 2:
                self.sent_whispers += 1
        except Exception as e:                              # noqa: BLE001
            log.warning("chat send failed (%s): %s", to or ctype, e)
            self.log.log("chat_error", channel=ctype, to=to, error=str(e))
        return True

    # -- sensing: frame -> bus ------------------------------------------------

    def pump(self, now: float | None = None) -> None:
        """Turn the shared frame into bus events. Cheap and throttled; safe to call every tick,
        whether or not the farm is enabled -- whispers and GM tests happen while idle too."""
        now = time.time() if now is None else now
        if now - self._pump_at < PUMP_PERIOD_S:
            return
        self._pump_at = now
        try:
            self._pump_vitals(now)
            if now - self._radar_at >= POS_PERIOD_S:
                self._radar_at = now
                self._pump_radar(now)
            self._pump_chat()
            self._pump_pickups()
            self._pump_alert_switches(now)
        except Exception as e:                              # noqa: BLE001
            if not self._pump_error_logged:
                self._pump_error_logged = True
                log.exception("co-pilot pump failed (logged once): %s", e)

    def _pump_vitals(self, now: float) -> None:
        s = self.frame.read()
        name = (getattr(s, "char_name", "") or "").strip("\x00 ")
        if name and name != self._own_name:
            self._own_name = name
            self.alerts.who = name
            if not self.chat.owner_name:
                self.chat.owner_name = name
        if s.max_hp > 0:
            alive = s.cur_hp > 0
            if self._was_alive is True and not alive:
                self.bus.publish("death", hp=s.cur_hp)
            if alive and self._was_alive is False:
                self.detector.expect_jump(30.0)             # a resurrect / To Village moves us far
            self._was_alive = alive

    def _pump_radar(self, now: float) -> None:
        r = self.frame.read_radar()
        if r is None or not (r.x or r.y):
            return
        self.bus.publish("pos", x=r.x, y=r.y, z=(r.z or 0))
        players, mobs = [], []
        for b in r.blips:
            d = r.dist(b)
            if b.kind == 2:                                   # BLIP_PLAYER
                players.append({"name": b.name or f"#{b.obj}", "dist": round(d), "obj": b.obj})
            elif b.hostile and not b.dead:
                mobs.append({"id": b.type_id, "name": b.name or (str(b.type_id) if b.type_id else ""),
                             "dist": round(d), "obj": b.obj})
        players.sort(key=lambda p: p["dist"])
        mobs.sort(key=lambda m: m["dist"])
        self.bus.publish("players", players=players)
        self.bus.publish("mobs", mobs=mobs,
                         warmup_done=(now - self.started) >= self.profile.unknown_mob_warmup_s)

    def _pump_chat(self) -> None:
        read_chat = getattr(self.frame, "read_chat", None)
        if read_chat is None:
            return
        if self._chat_seen is None:
            _, self._chat_seen = read_chat(0)                # prime: skip the ring's backlog
            return
        lines, self._chat_seen = read_chat(self._chat_seen)
        now = time.time()
        for c in lines:
            name = (c.get("name") or "").strip()
            text = (c.get("text") or "")[:160]
            ctype = c.get("type")
            self.chat_lines.append({"id": c.get("id"), "t": now, "type": ctype, "name": name, "text": text,
                                    "mine": name.startswith("->") or name == self._own_name})
            if not name.startswith("->") and name != self._own_name:
                self.chat_notify.add(ctype, name, text)
            if ctype != 2:                                  # only a whisper (CHAT_TELL) needs an answer
                continue
            # the server echoes OUR outgoing whisper back as "->Recipient": not an incoming one
            if not name or name.startswith("->") or name == self._own_name:
                continue
            self.bus.publish("whisper", sender=name, text=text)

    def _pump_pickups(self) -> None:
        """A weapon, armor or jewelry pickup is worth a look. Here and not in the console's drop tally:
        that one runs only while a page is polling, so a locked phone would hear nothing. Each reader
        of the ring keeps its own position, so neither takes messages from the other."""
        read_sys = getattr(type(self.frame), "read_sys", None)
        if read_sys is None:
            return
        if self._sys_seen is None:
            _, self._sys_seen = self.frame.read_sys(0)       # prime: skip the ring's backlog
            if not names.have_item_kinds():
                log.warning("names/itemkinds.json is missing: no gear pickup alerts. "
                            "Run tools/decode_item_kinds.py")
            return
        events, self._sys_seen = self.frame.read_sys(self._sys_seen)
        for e in events:
            if e.get("msg") not in self.pickup_ids:
                continue
            args = e.get("args") or []
            item = next((a["a"] for a in args if a["type"] == SYSARG_ITEM), None)
            kind = names.item_kind(item) if item else ""
            if not kind:
                continue
            count = next((a["a"] for a in args if a["type"] == SYSARG_NUMBER), 1)
            text = f"Picked up {kind}: {names.item_name(item) or '#%d' % item}"
            self.alerts.notify("gear", text + (f" x{count}" if count > 1 else ""), loud=True)

    def _pump_alert_switches(self, now: float) -> None:
        """Every bot on this PC runs on one server profile, but a console changes only its own
        process: a switch reaches the other bots through the file, or they go on sending what was
        just switched off."""
        if now - self._switches_at < SWITCH_CHECK_S:
            return
        self._switches_at = now
        stamp = self._profile_file_stamp()
        if stamp is None or stamp == self._profile_stamp:
            return
        self._profile_stamp = stamp
        try:
            fresh = load_profile(self.profile_path)
        except Exception as e:                              # noqa: BLE001 -- a half-edited file
            log.warning("server profile unreadable, keeping the current alert switches: %s", e)
            return
        p = self.profile
        p.alerts_off, p.telegram_alerts, p.chat_notify = fresh.alerts_off, fresh.telegram_alerts, fresh.chat_notify
        self._apply_alert_switches()

    def _profile_file_stamp(self) -> float | None:
        try:
            return self.profile_path.stat().st_mtime
        except OSError:
            return None                                     # built-in defaults: there is no file

    def _apply_alert_switches(self) -> None:
        p = self.profile
        self.alerts.off = set(p.alerts_off)
        self.alerts.telegram_on = bool(p.telegram_alerts)
        self.chat_notify.channels = set(p.chat_notify or ())

    def _set_notify(self, n: dict) -> bool:
        """Apply the switches named in `n`; the rest stay as they are, because the console sends only
        what was flipped on its page. True if anything changed."""
        p = self.profile
        off, channels = set(p.alerts_off), set(p.chat_notify or ())
        for kind, on in (n.get("kinds") or {}).items():
            if kind in ALERT_KINDS:
                (off.discard if on else off.add)(kind)
        for name, on in (n.get("channels") or {}).items():
            if name in self.NOTIFY_CHANNELS:
                (channels.add if on else channels.discard)(self.CHANNELS[name])
        telegram = bool(n.get("telegram", p.telegram_alerts))
        if (off, channels, telegram) == (set(p.alerts_off), set(p.chat_notify or ()), p.telegram_alerts):
            return False
        p.alerts_off, p.chat_notify, p.telegram_alerts = sorted(off), sorted(channels), telegram
        return True

    # -- the profile, editable from the console --------------------------------

    def profile_design(self) -> dict:
        """The server profile as the console's Setup > Co-pilot block."""
        from .profile import PROFILE_EDITABLE, SERVERS_DIR
        p = self.profile
        d = {k: (list(v) if isinstance(v, (list, tuple)) else v) for k in PROFILE_EDITABLE for v in [getattr(p, k)]}
        d["name"] = p.name
        d["path"] = str(SERVERS_DIR / f"{p.name}.yaml")
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        d["api_key"] = ""                                   # write-only: the key itself never leaves the box
        d["api_key_set"] = bool(key)
        d["api_key_hint"] = key[-4:] if len(key) >= 12 else ""
        d["notify"] = {"telegram": p.telegram_alerts,
                       "kinds": {k: k not in p.alerts_off for k in ALERT_KINDS},
                       "channels": {c: self.CHANNELS[c] in (p.chat_notify or ()) for c in self.NOTIFY_CHANNELS}}
        d["telegram_set"] = bool(self.alerts.tg_token and self.alerts.tg_chat)
        return d

    env_path = None                                         # tests point this at a temp file

    def set_api_key(self, key: str) -> None:
        """Store (or with '' remove) the Claude API key in the gitignored .env and in the running
        process, then let the responder rebuild its client. The key is never logged."""
        from .profile import set_env_value
        key = (key or "").strip()
        set_env_value("ANTHROPIC_API_KEY", key, self.env_path)
        self.chat.reset_client()
        self.log.log("api_key_set" if key else "api_key_removed")

    def update_profile(self, changes: dict) -> bool:
        """Apply edited profile fields to the LIVE objects (detector, responder, alerts, paranoia).
        Returns True if anything changed. The paranoia level is rebuilt only when one of its knobs
        changed, so an unrelated edit never resets the afk-break schedule."""
        from .profile import PROFILE_EDITABLE
        from .humanize import paranoia_for
        p = self.profile
        changed, rhythm_keys = False, ("paranoia", "afk_breaks", "micro_pauses")
        for k in PROFILE_EDITABLE:
            if k not in changes:
                continue
            v = changes[k]
            if k in ("gm_patterns", "friends"):
                v = [str(x).strip() for x in (v if isinstance(v, (list, tuple)) else str(v).split(",")) if str(x).strip()]
            elif k in ("pause_on_death", "chat_enabled", "afk_breaks", "micro_pauses"):
                v = bool(v)
            elif k in ("chat_max_per_min",):
                v = int(v or 0)
            elif k in ("player_radius", "teleport_speed", "teleport_min_jump", "alert_min_interval_s",
                       "handover_wait_s", "chat_reply_delay_ms"):
                v = float(v or 0)
            else:
                v = str(v or "")
            if getattr(p, k) != v:
                setattr(p, k, v)
                changed = True
                if k in rhythm_keys:
                    self.paranoia = paranoia_for(p.paranoia, **p.paranoia_overrides())
                    self.rhythm = self.paranoia.rhythm
        if "notify" in changes and self._set_notify(changes["notify"]):
            changed = True
        if not changed:
            return False
        d, c = self.detector, self.chat
        d.set_gm_patterns(p.gm_patterns)
        d.friends = {f.lower() for f in p.friends}
        d.player_radius, d.teleport_speed, d.teleport_min_jump = p.player_radius, p.teleport_speed, p.teleport_min_jump
        d.pause_on_death = bool(p.pause_on_death)
        self.alerts.min_interval_s = p.alert_min_interval_s
        self._apply_alert_switches()
        c.enabled, c.model, c.handover_wait_s = p.chat_enabled, p.chat_model, p.handover_wait_s
        c.reply_delay_ms, c.max_per_min, c.extra_prompt = p.chat_reply_delay_ms, p.chat_max_per_min, p.chat_extra_prompt
        if p.owner_name:
            c.owner_name = p.owner_name
        self.log.log("profile_edit", **{k: changes[k] for k in changes if k in PROFILE_EDITABLE or k == "notify"})
        log.info("co-pilot profile updated from the console")
        return True

    # -- status ---------------------------------------------------------------

    def audit(self, max_age_s: float = 5.0) -> dict:
        """The live self-audit over this session's actions (cached a few seconds: it walks a few
        thousand records and /api/state is polled 5x a second)."""
        now = time.time()
        if self._audit is None or now - self._audit_at > max_age_s:
            from .audit import summarize
            self._audit = summarize(self.log.snapshot())
            self._audit_at = now
        return self._audit

    def status(self) -> dict:
        now = time.time()
        nb = self.rhythm.next_break_at if self.rhythm.play_range[1] > 0 else None
        return {
            "on": True,
            "profile": self.profile.name,
            "paranoia": self.profile.paranoia,
            "paused": self.ctl.is_paused(),
            "reason": self.ctl.paused_reason,
            "paused_for": int(now - self.ctl.paused_at) if self.ctl.is_paused() else 0,
            "pending_chats": self.chat.pending_list(),
            "chat_auto": bool(self.chat.enabled),
            "replies": dict(self.chat.replies),
            "alerts": self.alerts.snapshot(12),
            "chat": list(self.chat_lines)[-60:],
            "audit": self.audit(),
            "session_log": str(self.log.path),
            "next_break_in": int(nb - now) if nb else None,
            "gm_patterns": list(self.profile.gm_patterns),
        }

    def close(self) -> None:
        self.log.close()
