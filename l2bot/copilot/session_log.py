"""session_log.py -- append-only JSON-lines log of everything the bot does.

One file per session, one JSON object per line. Cheap to write, trivial to analyse
(tools/audit.py), and readable with any text tool. Log generously: every target pick, attack
start, skill use, loot, walk, whisper, anomaly, pause.
"""
from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path

# Suggested event vocabulary -- keep it consistent so tools/audit.py can rely on it:
#   aggro            target_id, mob_name          (a mob started attacking us / we noticed it)
#   target_pick      target_id, mob_name, dist, candidates
#   attack_start     target_id
#   skill            skill_id, target_id
#   kill             target_id, duration_s
#   loot             item_id, qty
#   walk             from=[x,y], to=[x,y]
#   pos              x, y, z                      (periodic, e.g. every 2 s)
#   players / mobs   (periodic radar snapshots; audit ignores them for the 'silent gap')
#   whisper_in       sender, text
#   whisper_out      to, text, source ('human'|'claude')
#   chat_pending     id, sender, text
#   anomaly          kind, severity, detail...
#   pause / resume   reason / by
#   break_start / break_end   seconds
#   micro_pause      seconds
#   death
#   session_start / session_end

# Events that are periodic sensing, not actions. audit.py excludes them from the gap analysis.
PERIODIC_EVENTS = frozenset({"pos", "players", "mobs"})


class SessionLog:
    def __init__(self, directory: str | Path = "sessions"):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
        self.path = self.dir / f"{stamp}.jsonl"
        # line-buffered so a crash loses at most one line
        self._fh = self.path.open("a", encoding="utf-8", buffering=1)
        self._lock = threading.Lock()          # the brain, the web server and the responder all log
        self.count = 0
        self.recent: deque = deque(maxlen=6000)   # the live self-audit reads these (a few hours of play)
        self.log("session_start")

    def log(self, event: str, **fields) -> None:
        """event  -- short snake_case name: 'aggro', 'attack_start', 'skill', 'loot', 'walk', ...
        fields -- anything JSON-serialisable. Include ids (target_id, skill_id) so audit.py can
        pair events."""
        record = {"t": round(time.time(), 3), "event": event, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            if self._fh.closed:
                return
            if event not in PERIODIC_EVENTS:
                self.recent.append(record)
            try:
                self._fh.write(line)
                self.count += 1
            except OSError:
                pass                                # a full disk must never stop the bot

    def snapshot(self) -> list:
        with self._lock:
            return list(self.recent)

    def close(self) -> None:
        with self._lock:
            if self._fh.closed:
                return
        self.log("session_end")
        with self._lock:
            self._fh.close()
