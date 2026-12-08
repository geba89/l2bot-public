"""audit.py -- self-audit of a session log.

    python tools/audit.py sessions/2026-09-11_20-15-03.jsonl
    python tools/audit.py            # the newest file in sessions/

Prints, for the things a server-side detector would look at:
  * reaction time  (aggro  -> attack_start on the same target)
  * time to kill   (attack_start -> kill)
  * loot delay     (kill   -> first loot)
  * kill interval  (kill   -> next kill)
  * skill spacing  (skill  -> skill)
  * walk spacing   (walk   -> walk)
  * session shape  (pauses, breaks, total time, longest gap between ACTIONS)
and for each, a text histogram plus the coefficient of variation (CV = std / mean).

Rule of thumb: CV below ~0.15 on a human-driven action is suspicious -- people are not that
consistent. Aim for 0.3-0.6 and a right-skewed histogram. Exit code 1 if anything is ROBOTIC.
The same statistics run LIVE in the console (Alerts view, "Self-audit" card).
No dependencies beyond the standard library, so it runs anywhere.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.copilot.audit import MEASURES, PERIODIC, measure  # noqa: E402


def load(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def text_histogram(values, bins=12, width=40):
    if not values:
        return "  (no data)"
    lo, hi = min(values), max(values)
    if hi == lo:
        return f"  all values == {lo:.3f}  <-- that is a machine"
    step = (hi - lo) / bins
    counts = [0] * bins
    for v in values:
        i = min(int((v - lo) / step), bins - 1)
        counts[i] += 1
    peak = max(counts)
    lines = []
    for i, c in enumerate(counts):
        bar = "#" * int(width * c / peak)
        lines.append(f"  {lo + i * step:8.2f}s | {bar} {c}")
    return "\n".join(lines)


def describe(name, values, out=print):
    """Print one measure. Returns the verdict string ('ROBOTIC' | 'ok' | 'very noisy' | 'n/a')."""
    m = measure(values)
    out(f"\n== {name}  (n={m['n']})")
    if m["verdict"] == "n/a":
        out("  not enough samples")
        return "n/a"
    out(f"  mean {m['mean']:.3f}s  std {m['std']:.3f}s  CV {m['cv']:.2f} -> {m['verdict']}")
    out(f"  p50 {m['p50']:.3f}s  min {min(values):.3f}s  max {max(values):.3f}s")
    out(text_histogram(values))
    return m["verdict"]


def session_shape(records, out=print):
    out("\n== session shape")
    t0, t1 = records[0]["t"], records[-1]["t"]
    out(f"  duration {(t1 - t0) / 60:.1f} min")
    counts = {}
    for r in records:
        counts[r["event"]] = counts.get(r["event"], 0) + 1
    for ev in ("kill", "target_pick", "loot", "skill", "walk", "pause", "resume", "break_start",
               "micro_pause", "anomaly", "whisper_in", "whisper_out", "death"):
        out(f"  {ev:14s} {counts.get(ev, 0)}")
    # longest gap with no ACTION at all -- a human leaves gaps, a naive bot never does
    acts = [r["t"] for r in records if r["event"] not in PERIODIC]
    gaps = [b - a for a, b in zip(acts, acts[1:])]
    if gaps:
        out(f"  longest silent gap {max(gaps):.1f}s  (between non-periodic events)")


def audit(path, out=print) -> dict:
    records = load(path)
    out(f"{path}: {len(records)} records")
    if not records:
        return {}
    session_shape(records, out)
    verdicts = {key: describe(label, fn(records), out) for key, label, fn in MEASURES}
    bad = [k for k, v in verdicts.items() if v == "ROBOTIC"]
    out("\n" + ("ROBOTIC: " + ", ".join(bad) if bad else "verdict: nothing looks machine-like"))
    return verdicts


def main(argv) -> int:
    if len(argv) > 2:
        print(__doc__)
        return 1
    if len(argv) == 2:
        path = Path(argv[1])
    else:
        sessions = Path(__file__).resolve().parent.parent / "sessions"
        files = sorted(sessions.glob("*.jsonl"))
        if not files:
            print(f"no session logs in {sessions}")
            return 1
        path = files[-1]
    verdicts = audit(path)
    return 1 if any(v == "ROBOTIC" for v in verdicts.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
