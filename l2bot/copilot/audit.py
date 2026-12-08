"""audit.py -- the self-audit statistics, shared by tools/audit.py (a session file, after the fact)
and the live console (the last few thousand records in memory, while playing).

What a server-side detector looks at is timing: reaction to aggro, kill intervals, loot delay,
skill spacing. Humans have right-skewed, log-normal-ish distributions with a coefficient of
variation (CV = std / mean) around 0.3-0.6; a bot has spikes. Rule of thumb: CV below ~0.15 on a
human-driven action is suspicious. No dependencies beyond the standard library.
"""
from __future__ import annotations

import statistics
from collections import defaultdict

# periodic sensing records, not actions: excluded from the 'silent gap' measure
PERIODIC = frozenset({"pos", "players", "mobs"})

ROBOTIC_CV = 0.15
NOISY_CV = 0.8
MIN_SAMPLES = 3


def paired_deltas(records, first_event, second_event, key="target_id"):
    """Seconds from first_event to the next second_event with the same key."""
    pending = {}
    deltas = []
    for r in records:
        if r["event"] == first_event and r.get(key) is not None:
            pending[r[key]] = r["t"]
        elif r["event"] == second_event and r.get(key) in pending:
            deltas.append(r["t"] - pending.pop(r[key]))
    return deltas


def successive_deltas(records, event, max_gap=None):
    """Seconds between consecutive occurrences of one event type (optionally ignoring gaps longer
    than max_gap -- a break between two fights is not 'skill spacing')."""
    ts = [r["t"] for r in records if r["event"] == event]
    out = [b - a for a, b in zip(ts, ts[1:])]
    if max_gap is not None:
        out = [d for d in out if d <= max_gap]
    return out


def measure(values) -> dict:
    """{n, mean, std, cv, p50, verdict} for one timing series. verdict: 'n/a' (too few samples),
    'ROBOTIC', 'ok', 'very noisy'."""
    n = len(values)
    if n < MIN_SAMPLES:
        return {"n": n, "mean": None, "std": None, "cv": None, "p50": None, "verdict": "n/a"}
    mean = statistics.mean(values)
    std = statistics.pstdev(values)
    cv = std / mean if mean else 0.0
    verdict = "ROBOTIC" if cv < ROBOTIC_CV else ("ok" if cv < NOISY_CV else "very noisy")
    return {"n": n, "mean": round(mean, 3), "std": round(std, 3), "cv": round(cv, 3),
            "p50": round(statistics.median(values), 3), "verdict": verdict}


# the measures, in display order: (key, label, extractor)
MEASURES = (
    ("reaction", "reaction time (aggro -> attack)", lambda r: paired_deltas(r, "aggro", "attack_start")),
    ("ttk", "time to kill (attack -> kill)", lambda r: paired_deltas(r, "attack_start", "kill")),
    ("loot", "loot delay (kill -> loot)", lambda r: paired_deltas(r, "kill", "loot")),
    ("kill_interval", "kill interval (kill -> kill)", lambda r: successive_deltas(r, "kill")),
    ("skill", "skill spacing (< 30 s)", lambda r: successive_deltas(r, "skill", 30)),
    ("heal", "heal spacing (< 30 s)", lambda r: successive_deltas(r, "heal", 30)),
    ("walk", "walk spacing (< 60 s)", lambda r: successive_deltas(r, "walk", 60)),
)


def summarize(records) -> dict:
    """The whole audit as a dict: per-measure stats, event counts, the longest gap between
    ACTIONS, and an overall verdict ('ok' | 'ROBOTIC: a, b' | 'n/a' when nothing measured)."""
    records = [r for r in records if isinstance(r, dict) and "event" in r and "t" in r]
    out = {"measures": [], "counts": {}, "gap": None, "duration": 0, "verdict": "n/a"}
    if not records:
        return out
    counts = defaultdict(int)
    for r in records:
        counts[r["event"]] += 1
    out["counts"] = dict(counts)
    out["duration"] = round(records[-1]["t"] - records[0]["t"])
    acts = [r["t"] for r in records if r["event"] not in PERIODIC]
    gaps = [b - a for a, b in zip(acts, acts[1:])]
    out["gap"] = round(max(gaps), 1) if gaps else None
    bad, measured = [], 0
    for key, label, fn in MEASURES:
        m = measure(fn(records))
        m["key"], m["label"] = key, label
        out["measures"].append(m)
        if m["verdict"] != "n/a":
            measured += 1
        if m["verdict"] == "ROBOTIC":
            bad.append(key)
    out["verdict"] = ("ROBOTIC: " + ", ".join(bad)) if bad else ("ok" if measured else "n/a")
    return out
