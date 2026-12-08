"""profile.py -- per-server settings for the co-pilot layer, and a tiny .env loader.

A server profile lives in `servers/<name>.yaml` (NOT `profiles/`, which the console already
uses for per-character farm.yaml snapshots). It holds everything that is server-specific and
must not be hardcoded: paranoia level, GM name patterns, friends, alert radius, handover wait,
whether Claude may answer whispers. `servers/example.yaml` documents every key and
`servers/bot-allowed.yaml` is a preset for servers that allow bots; users' own profiles are gitignored.

Secrets never go in a profile: ANTHROPIC_API_KEY, TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID come
from the environment or a gitignored `.env` next to run_web.py (see .env.example).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

from .alerts import ALERT_KINDS

log = logging.getLogger("l2bot.copilot.profile")

ROOT = Path(__file__).resolve().parent.parent.parent
SERVERS_DIR = ROOT / "servers"


@dataclass
class ServerProfile:
    name: str = "default"
    # humanize
    paranoia: str = "high"                     # low | medium | high (see humanize.LEVELS)
    delay_sigma: float | None = None           # optional per-knob overrides of the level
    target_temperature: float | None = None
    walk_offset_radius: float | None = None
    play_range: list | None = None             # minutes [min, max] between rhythm breaks
    break_range: list | None = None            # minutes [min, max] a rhythm break lasts
    micro_pause: float | None = None           # probability per tick of a short pause
    afk_breaks: bool = False                   # random in-world afk breaks (play_range / break_range).
                                               # OFF by default: the hold skips survival, so a mob that
                                               # wanders in mid-break hurts before the break is cut short
    micro_pauses: bool = True                  # the 1.5-8 s 'looked at the phone' pauses
    # anomaly detection
    gm_patterns: list = field(default_factory=lambda: [r"^gm[_ ]", r"\[gm\]", r"^admin"])
    friends: list = field(default_factory=list)
    # Say2 channels sent to Telegram: all, party, clan, alliance. Not shout (1) or trade (8): over half
    # of all lines are shop adverts. Whispers have their own path. [] = none.
    chat_notify: list = field(default_factory=lambda: [0, 3, 4, 9])
    player_radius: float = 900.0
    teleport_speed: float = 300.0              # units/s -- faster than any run = a teleport
    teleport_min_jump: float = 1500.0          # ...and at least this far in one hop
    unknown_mob_warmup_s: float = 60.0
    pause_on_death: bool = True
    # alerts
    alert_min_interval_s: float = 30.0
    telegram_alerts: bool = True               # False = nothing goes to Telegram; the panel carries on
    alerts_off: list = field(default_factory=list)   # kinds nobody is told about: alerts.ALERT_KINDS
    # whispers
    chat_enabled: bool = True                  # may Claude answer when the human doesn't?
    chat_model: str = "claude-haiku-4-5-20251001"
    handover_wait_s: float = 25.0
    chat_reply_delay_ms: float = 6000.0
    chat_max_per_min: int = 6
    chat_extra_prompt: str = ""                # appended to the system prompt (e.g. your char's story)
    owner_name: str = ""                       # "" = the logged-in character's name

    def paranoia_overrides(self) -> dict:
        out = {}
        for k in ("delay_sigma", "target_temperature", "walk_offset_radius",
                  "play_range", "break_range", "micro_pause"):
            v = getattr(self, k)
            if v is not None:
                out[k] = v
        if not self.afk_breaks:
            out["play_range"] = [0, 0]             # SessionRhythm.break_due() is False for max <= 0
        if not self.micro_pauses:
            out["micro_pause"] = 0.0
        return out


def load_profile(name_or_path: str | Path | None) -> ServerProfile:
    """`None`/"" -> built-in defaults (paranoia high). A name -> servers/<name>.yaml. A path -> that
    file. Unknown keys are reported and ignored so a typo can't silently change behaviour."""
    if not name_or_path:
        return ServerProfile()
    path = Path(name_or_path)
    if not path.suffix:
        path = SERVERS_DIR / f"{name_or_path}.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"server profile not found: {path}")
    import yaml
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    known = {f.name for f in fields(ServerProfile)}
    unknown = set(raw) - known
    if unknown:
        log.warning("profile %s: ignoring unknown keys %s", path.name, ", ".join(sorted(unknown)))
    data = {k: v for k, v in raw.items() if k in known}
    data.setdefault("name", path.stem)
    prof = ServerProfile(**data)
    prof.gm_patterns = [str(p) for p in (prof.gm_patterns or []) if str(p).strip()]
    prof.friends = [str(f) for f in (prof.friends or []) if str(f).strip()]
    off = [str(k) for k in (prof.alerts_off or [])]
    unknown = set(off) - set(ALERT_KINDS)
    if unknown:
        log.warning("profile %s: alerts_off: ignoring unknown alerts %s", path.name, ", ".join(sorted(unknown)))
    prof.alerts_off = [k for k in off if k in ALERT_KINDS]
    return prof


PROFILE_EDITABLE = ("paranoia", "afk_breaks", "micro_pauses", "gm_patterns", "friends", "player_radius", "teleport_speed",
                    "teleport_min_jump", "pause_on_death", "alert_min_interval_s", "chat_enabled",
                    "chat_model", "handover_wait_s", "chat_reply_delay_ms", "chat_max_per_min",
                    "chat_extra_prompt", "owner_name")


def save_profile(prof: ServerProfile, path: str | Path | None = None) -> Path:
    """Write the profile back to servers/<name>.yaml (the console's live edits). Comments in a
    hand-written file are dropped -- the shipped examples document every key."""
    import yaml
    p = Path(path) if path else SERVERS_DIR / f"{prof.name}.yaml"
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    for f in fields(ServerProfile):
        v = getattr(prof, f.name)
        if f.name == "name" or v is None:
            continue
        data[f.name] = list(v) if isinstance(v, (list, tuple)) else v
    p.write_text("# server profile -- edited from the console (Setup > Co-pilot)\n"
                 + yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return p


def load_dotenv(path: str | Path | None = None, override: bool = False) -> int:
    """Read KEY=VALUE lines from `.env` (default: repo root) into os.environ. Returns how many
    were set. Comments and blank lines are skipped; surrounding quotes are stripped. Existing
    variables win unless override=True. No dependency on python-dotenv."""
    p = Path(path) if path else ROOT / ".env"
    if not p.is_file():
        return 0
    n = 0
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key and (override or key not in os.environ):
            os.environ[key] = val
            n += 1
    return n


def set_env_value(key: str, value: str, path: str | Path | None = None) -> Path:
    """Write KEY=value into `.env` (default: repo root; created if missing) and into os.environ,
    replacing an existing line for KEY and keeping every other line as it is. An empty value
    REMOVES the line and the variable. This is how the console stores the Claude API key: the
    file is gitignored, the value never goes into a profile or config.yaml."""
    p = Path(path) if path else ROOT / ".env"
    lines = p.read_text(encoding="utf-8").splitlines() if p.is_file() else []
    kept, found = [], False
    for line in lines:
        s = line.strip()
        k = s[7:].strip() if s.startswith("export ") else s
        k = k.partition("=")[0].strip() if "=" in k else None
        if k == key and not s.startswith("#"):
            if value and not found:
                kept.append(f"{key}={value}")
            found = True
            continue
        kept.append(line)
    if value and not found:
        kept.append(f"{key}={value}")
    p.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    if value:
        os.environ[key] = value
    else:
        os.environ.pop(key, None)
    return p
