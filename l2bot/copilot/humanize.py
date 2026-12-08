"""humanize.py -- timing, movement and targeting variance.

Why this exists: a server sees every action with a timestamp. Bots are usually caught
statistically (identical intervals, identical paths, identical targeting), not by any single
action. Every delay in the bot should come through here so the whole bot inherits human-shaped
randomness from one place.

The brain is a non-blocking tick loop (it sets a deadline `_next` rather than sleeping), so the
helpers here come in two flavours: ones that RETURN a duration for the caller to schedule
(`human_delay`, `SessionRhythm.micro_pause_seconds`, `SessionRhythm.start_break`) and the
blocking convenience wrappers from the reference implementation (`sleep_human`, `take_break`,
`maybe_micro_pause`) for scripts and tools.
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field, replace


def human_delay(base_ms: float, sigma: float = 0.35,
                floor_ms: float | None = None, cap_ms: float | None = None) -> float:
    """Return a delay in SECONDS.

    base_ms  -- the typical (median) value.
    sigma    -- how fat the tail is. 0.2 = tight, 0.35 = normal human, 0.6 = sloppy.

    Log-normal, not uniform: human reaction times cluster just above a minimum and have a long
    tail of slow responses. uniform(300, 600) has a flat histogram with hard edges -- plot 500
    samples and it's obviously a machine.
    """
    ms = base_ms * random.lognormvariate(0.0, max(0.0, sigma))
    if floor_ms is not None:
        ms = max(ms, floor_ms)
    if cap_ms is not None:
        ms = min(ms, cap_ms)
    return ms / 1000.0


def sleep_human(base_ms: float, **kw) -> float:
    """Sleep for a human_delay and return how long we actually slept."""
    d = human_delay(base_ms, **kw)
    time.sleep(d)
    return d


def offset_point(x: float, y: float, radius: float) -> tuple[float, float]:
    """A random point within `radius` of (x, y), uniform over the disc.

    Use for 'walk to near the mob' instead of 'walk to the mob's exact coords' -- humans click
    roughly, bots click exactly. sqrt() on the radius is what makes it uniform over area, not
    clustered at the centre. radius <= 0 returns the point unchanged.
    """
    if radius <= 0:
        return x, y
    r = radius * math.sqrt(random.random())
    a = random.uniform(0, 2 * math.pi)
    return x + r * math.cos(a), y + r * math.sin(a)


def pick_target(candidates: list, my_pos: tuple[float, float],
                temperature: float = 120.0, pos=lambda c: (c.x, c.y)):
    """Choose a target weighted toward 'close' but not always the closest.

    temperature is in game units: ~120 means a mob 120 units further away is about e (2.7x)
    less likely to be picked. Lower = greedier, higher = more random; <= 0 = always nearest.
    'Always nearest mob' is one of the most common bot fingerprints.
    """
    if not candidates:
        return None
    mx, my = my_pos
    dists = [math.hypot(pos(c)[0] - mx, pos(c)[1] - my) for c in candidates]
    if temperature <= 0:
        return candidates[dists.index(min(dists))]
    # weights relative to the NEAREST candidate so a far-away group never underflows to 0
    d0 = min(dists)
    weights = [math.exp(-(d - d0) / temperature) for d in dists]
    return random.choices(candidates, weights=weights, k=1)[0]


@dataclass
class SessionRhythm:
    """Decides when the bot takes breaks so uptime doesn't look like a cron job.

    play_range   -- minutes of activity before a break
    break_range  -- minutes of break
    micro_pause  -- probability per loop tick of a short 'distraction' pause
    """
    play_range: tuple[float, float] = (40, 90)
    break_range: tuple[float, float] = (5, 15)
    micro_pause: float = 0.004          # ~1 pause every 250 ticks
    micro_range_ms: tuple[float, float] = (1500, 8000)
    _next_break_at: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self):
        self._schedule_next_break()

    def _schedule_next_break(self):
        self._next_break_at = time.time() + random.uniform(*self.play_range) * 60

    @property
    def next_break_at(self) -> float:
        return self._next_break_at

    def break_due(self) -> bool:
        return self.play_range[1] > 0 and time.time() >= self._next_break_at

    def start_break(self) -> float:
        """Non-blocking: return how long this break lasts (seconds) and schedule the next one."""
        secs = random.uniform(*self.break_range) * 60
        self._schedule_next_break()
        return secs

    def take_break(self, sleep=time.sleep) -> float:
        """Blocking flavour: sleep for a break-length period. Returns seconds slept."""
        secs = self.start_break()
        sleep(secs)
        return secs

    def micro_pause_seconds(self) -> float:
        """Call once per loop tick. Occasionally returns a few seconds -- a human glancing at
        their phone -- for the caller to hold; 0.0 almost always."""
        if self.micro_pause > 0 and random.random() < self.micro_pause:
            return random.uniform(*self.micro_range_ms) / 1000
        return 0.0

    def maybe_micro_pause(self, sleep=time.sleep) -> float:
        """Blocking flavour of micro_pause_seconds."""
        secs = self.micro_pause_seconds()
        if secs:
            sleep(secs)
        return secs


@dataclass
class Paranoia:
    """One knob for how careful the bot is. Loaded from the per-server profile.
    On servers that fully allow botting, use LOW and let it rip."""
    delay_sigma: float            # log-normal sigma on every action delay
    target_temperature: float     # game units; see pick_target
    rhythm: SessionRhythm
    walk_offset_radius: float     # game units of slop on every walk destination
    tick_sigma: float = 0.25      # jitter on the poll interval itself (harmless, keeps it uneven)


PARANOIA_LOW = Paranoia(0.15, 40.0, SessionRhythm((240, 480), (1, 2), 0.0), 10.0, 0.1)
PARANOIA_HIGH = Paranoia(0.40, 150.0, SessionRhythm(), 60.0, 0.25)
PARANOIA_MEDIUM = Paranoia(0.30, 100.0, SessionRhythm((60, 150), (3, 8), 0.002), 40.0, 0.2)

LEVELS = {"low": PARANOIA_LOW, "medium": PARANOIA_MEDIUM, "high": PARANOIA_HIGH}


def paranoia_for(level: str = "high", **overrides) -> Paranoia:
    """A fresh Paranoia for a named level ('low' | 'medium' | 'high'), with optional per-field
    overrides from the profile: delay_sigma, target_temperature, walk_offset_radius, tick_sigma,
    play_range, break_range, micro_pause, micro_range_ms. Fresh = its own SessionRhythm clock."""
    base = LEVELS.get((level or "high").lower(), PARANOIA_HIGH)
    r = base.rhythm
    rhythm = SessionRhythm(
        play_range=tuple(overrides.pop("play_range", r.play_range)),
        break_range=tuple(overrides.pop("break_range", r.break_range)),
        micro_pause=float(overrides.pop("micro_pause", r.micro_pause)),
        micro_range_ms=tuple(overrides.pop("micro_range_ms", r.micro_range_ms)),
    )
    fields = {k: v for k, v in overrides.items()
              if k in ("delay_sigma", "target_temperature", "walk_offset_radius", "tick_sigma")
              and v is not None}
    return replace(base, rhythm=rhythm, **fields)
