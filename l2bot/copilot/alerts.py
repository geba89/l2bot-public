"""alerts.py -- get the human's attention.

Two channels:
  * 'panel'    -- pushed to the browser panel on the Mac via SSE (GET /events); the panel shows
                  a system notification and plays a sound. The same payloads are also kept in
                  `recent` so the polled /api/state can show them.
  * 'telegram' -- for when nobody is at the desk or the phone is locked. Loud alerts, plus players
                  arriving nearby under their own, slower limits.

Alerts are queued per connected panel, never dropped, and rate-limited per kind so a player
standing next to you doesn't produce 300 notifications. Telegram uses urllib (stdlib) so the
bot gains no dependency for it.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import re
import ssl
import threading
import time
import urllib.request
from collections import defaultdict, deque

log = logging.getLogger("l2bot.copilot.alerts")

# Players walking past would otherwise fill the phone: the panel's limit is a few seconds, and a
# player hovering at the edge of the radius "arrives" over and over.
TG_NEARBY_PER_PLAYER_S = 600.0
TG_NEARBY_ANY_S = 30.0
TG_TOKEN_FORMAT = re.compile(r"\d+:[A-Za-z0-9_-]+")
# Every alert that can be switched off (`alerts_off` in the server profile, Setup > Alerts).
# A switch only decides whether the human is told: a GM still pauses the bot with its alert off.
ALERT_KINDS = ("gm_visible", "gm_whisper", "teleport", "death", "stuck", "stopped", "pause", "resume",
               "chat_pending", "whisper_out", "gear", "player_nearby", "unknown_mob", "break_start")


def _tls_context() -> ssl.SSLContext:
    """Verified TLS that can reach Telegram. Python on Windows reads only the roots already in the
    system store, and Windows adds those on demand, so Telegram's Go Daddy root was missing and every
    send failed (2026-11-04). certifi carries the roots itself. Never fall back to no verification:
    the bot token travels on this connection."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class Alerts:
    def __init__(self, bus, *, telegram_token: str | None = None, telegram_chat_id: str | None = None,
                 min_interval_s: float = 30.0, keep: int = 60, off=(), telegram_on: bool = True):
        self.bus = bus
        token = (telegram_token or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        if token and not TG_TOKEN_FORMAT.fullmatch(token):
            log.warning("TELEGRAM_BOT_TOKEN is not in the form Telegram issues: Telegram alerts are off")
            token = ""                               # it goes in a URL: only a clean one gets that far
        self.tg_token = token
        self.tg_chat = (telegram_chat_id or os.getenv("TELEGRAM_CHAT_ID") or "").strip()
        self.min_interval_s = min_interval_s
        self.off = set(off)                          # kinds switched off: nobody is told
        self.telegram_on = telegram_on               # False = the panel only
        self._last_sent: dict[str, float] = defaultdict(float)
        self.who = ""                                # this bot's character: two bots share one chat
        self.farming = True                          # the brain keeps this current; off = Telegram quiet
        self._tg_nearby: dict[str, float] = {}       # player name -> when we last told Telegram
        self._tg_nearby_any = 0.0
        # Every connected panel gets its own queue; the SSE endpoint drains it.
        self.subscribers: list[queue.Queue] = []
        self._lock = threading.Lock()
        self.recent: deque = deque(maxlen=keep)     # newest last; for the polled /api/state
        self._seq = 0

        bus.subscribe("anomaly", self.on_anomaly)
        bus.subscribe("pause", self.on_pause)
        bus.subscribe("resume", lambda ev: self.notify("resume", f"Bot resumed by {ev.data.get('by', '?')}"))
        bus.subscribe("chat_pending", lambda ev: self.notify(
            "chat_pending", f"{ev.data['sender']}: {ev.data['text']}", loud=True,
            extra={"id": ev.data["id"], "sender": ev.data["sender"], "text": ev.data["text"],
                   "deadline": ev.data.get("deadline")}))
        bus.subscribe("whisper_out", lambda ev: self.notify(
            "whisper_out", f"-> {ev.data['to']} ({ev.data.get('source', '?')}): {ev.data['text']}"))
        bus.subscribe("break_start", lambda ev: self.notify(
            "break_start", "Taking a break for %.0f min" % (ev.data.get("seconds", 0) / 60)))

    # -- inbound --------------------------------------------------------------

    def on_anomaly(self, ev):
        d = ev.data
        loud = d.get("severity") == "pause"
        text = f"{d['kind']}: " + ", ".join(f"{k}={v}" for k, v in d.items() if k not in ("kind", "severity"))
        self.notify(d["kind"], text.rstrip(": "), loud=loud)
        if d["kind"] == "player_nearby" and d["kind"] not in self.off:
            self._nearby_to_telegram(d.get("name") or "?")

    def on_pause(self, ev):
        reason = ev.data["reason"]
        # "Bot paused: anomaly:death" is the death alert over again, so it obeys that switch too:
        # otherwise death switched off would still send a message about the death
        if reason.startswith("anomaly:") and reason.partition(":")[2] in self.off:
            return
        self.notify("pause", f"Bot paused: {reason}", loud=True)

    # -- outbound -------------------------------------------------------------

    def notify(self, kind: str, text: str, *, loud: bool = False, extra: dict | None = None) -> dict | None:
        if kind in self.off:
            log.info("alert %s (switched off): %s", kind, text)
            return None
        now = time.time()
        if not loud and now - self._last_sent[kind] < self.min_interval_s:
            return None                              # rate-limit the soft ones
        self._last_sent[kind] = now
        with self._lock:
            self._seq += 1
            payload = {"seq": self._seq, "kind": kind, "text": text, "loud": loud, "t": now, **(extra or {})}
            self.recent.append(payload)
            for q in self.subscribers:
                q.put(payload)
        (log.warning if loud else log.info)("alert %s: %s", kind, text)
        if loud:
            self._push_telegram(text)
        return payload

    def _nearby_to_telegram(self, name: str) -> None:
        """Apart from notify(): its limit is per kind, so a soft alert it drops is still news here."""
        now = time.time()
        if now - self._tg_nearby.get(name, 0.0) < TG_NEARBY_PER_PLAYER_S or now - self._tg_nearby_any < TG_NEARBY_ANY_S:
            return
        self._tg_nearby[name] = self._tg_nearby_any = now
        self._push_telegram(f"Player nearby: {name}")

    def telegram_ready(self) -> bool:
        return bool(self.telegram_on and self.farming and self.tg_token and self.tg_chat)

    def _push_telegram(self, text: str) -> None:
        if not self.telegram_ready():
            return
        if self.who:
            text = f"[{self.who}] {text}"
        # Fire-and-forget in a thread so a slow network never blocks the bot loop.
        threading.Thread(target=self._telegram_post, args=(text,), daemon=True).start()

    def _telegram_post(self, text: str) -> None:
        try:
            body = json.dumps({"chat_id": self.tg_chat, "text": text}).encode("utf-8")
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self.tg_token}/sendMessage", data=body,
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=5, context=_tls_context()).read()
        except Exception as e:                       # noqa: BLE001 -- never let it reach the bot
            # a warning: at debug level a dead channel looked exactly like a quiet day
            # never str(e): the token is in the URL, and InvalidURL quotes the URL with control
            # characters escaped, so even a find-and-replace of the token misses it
            log.warning("telegram push failed: %s", getattr(e, "reason", None) or type(e).__name__)

    def subscribe_panel(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self._lock:
            self.subscribers.append(q)
        return q

    def unsubscribe_panel(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def snapshot(self, n: int = 20) -> list:
        with self._lock:
            return list(self.recent)[-n:]
