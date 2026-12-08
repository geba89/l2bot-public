"""chat_notify.py -- send game chat to Telegram, for a player away from the screen.

Whispers already arrive on their own path (chat_pending); this covers the public channels. Three
things make the raw chat stream unusable as notifications, and each is handled here:

  * two bots in one clan both receive every clan line, in separate processes -> a claim file per
    line, first bot wins;
  * the player's own characters talk on those channels too -> their names are skipped;
  * a conversation is many short lines -> lines arriving close together go out as one message.

Nothing here runs on the brain thread beyond a list append: the flush has its own timer thread.
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("l2bot.copilot.chat_notify")

CHANNEL_NAMES = {0: "Chat", 1: "Shout", 3: "Party", 4: "Clan", 8: "Trade", 9: "Alliance"}
BATCH_S = 3.0              # a message per burst, not per line
SAME_LINE_S = 20.0         # the two bots read the same line within moments of each other
OWN_NAMES_EVERY_S = 60.0
TELEGRAM_MAX_CHARS = 4000  # Telegram refuses a message over 4096


def own_bot_names() -> set:
    """The characters of every bot on this PC, lower case."""
    from .. import team
    return {b["name"].lower() for b in team.bots() if b.get("name")}


class ChatNotifier:
    """Collects chat lines and sends them through `alerts`. `channels` are Say2 type numbers."""

    def __init__(self, alerts, channels, seen_dir: Path, *, batch_s: float = BATCH_S,
                 own_names: Callable[[], set] = own_bot_names):
        self.alerts = alerts
        self.channels = set(channels or ())
        self.seen_dir = Path(seen_dir)
        self.batch_s = batch_s
        self.own_names = own_names
        self._pending: list = []
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._own: set = set()
        self._own_at = 0.0

    def add(self, ctype, name: str, text: str) -> None:
        """One line from the game. Brain thread: only queues it."""
        # the farm check is here as well as at the send: a stopped bot that claimed a clan line and
        # stayed quiet would silence the bot that is still farming
        if ctype not in self.channels or not name or not self.alerts.telegram_ready():
            return
        with self._lock:
            self._pending.append((ctype, name, text))
            if self._timer is None:
                self._timer = threading.Timer(self.batch_s, self.flush)
                self._timer.daemon = True
                self._timer.start()

    def flush(self) -> None:
        """Send what has collected. On the timer thread, as the checks below touch disk and network."""
        with self._lock:
            lines, self._pending, self._timer = self._pending, [], None
        own = self._own_names()
        out = [f"{CHANNEL_NAMES.get(c, c)} · {n}: {t}" for c, n, t in lines
               if n.lower() not in own and self._claim(c, n, t)]
        if out:
            self.alerts._push_telegram("\n".join(out)[:TELEGRAM_MAX_CHARS])

    def _own_names(self) -> set:
        now = time.monotonic()
        if not self._own_at or now - self._own_at > OWN_NAMES_EVERY_S:
            self._own_at = now
            try:
                self._own = self.own_names()
            except Exception as e:                   # noqa: BLE001 -- keep the last list we had
                log.debug("could not list our bots: %s", e)
        return self._own | {self.alerts.who.lower()}

    def _claim(self, ctype, name: str, text: str) -> bool:
        """True for the first bot to report this line. Only a hash reaches the disk. When the check
        itself fails the line is sent: a duplicate is better than a message lost."""
        key = hashlib.sha1(f"{ctype}|{name}|{text}".encode("utf-8")).hexdigest()
        path = self.seen_dir / key
        now = time.time()
        try:
            self.seen_dir.mkdir(parents=True, exist_ok=True)
            self._forget_old(now)
            try:
                if now - path.stat().st_mtime < SAME_LINE_S:
                    return False
                path.unlink()                        # the same words said again later: news again
            except FileNotFoundError:
                pass
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))   # atomic: one bot wins
            except FileExistsError:                  # only here does this mean "the other bot won"
                return False
            return True
        except OSError as e:
            log.debug("chat claim failed: %s", e)
            return True

    def _forget_old(self, now: float) -> None:
        for f in self.seen_dir.iterdir():
            try:
                if now - f.stat().st_mtime > SAME_LINE_S * 10:
                    f.unlink()
            except OSError:
                pass                                 # the other bot got there first
