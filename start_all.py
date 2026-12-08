"""start_all.py -- ONE launcher for every Lineage II client on this PC.

Starts a bot console for each running L2.exe and keeps watching: a client opened later gets its
bot within seconds, a bot whose client closed is let go, a bot that crashed while its client is
still running is restarted. Each bot works out its own character and takes that character's
settings and console port (instances.json, see l2bot/instances.py), so the same character always
lands on the same port. All of them are on ONE page: http://127.0.0.1:8777/team.html

    python start_all.py               (or double-click start_all.bat)
    python start_all.py --dry         extra options are passed on to every bot (run_web.py)

Every bot runs as its own process: one character's crash never takes the others down. Their logs
are logs/bot.log, logs/bot-<name>.log as before. Ctrl+C (or closing this window) stops them all.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from l2bot.procutil import find_pids                      # noqa: E402
from l2bot.shareframe import _held_by_other               # noqa: E402

SCAN_EVERY = 5.0          # seconds between looks for new / closed clients
RESTART_AFTER = 15.0      # a bot that died while its client still runs is restarted after this


def bot_cards() -> list:
    """What every console on this PC says about itself (the Team page's own probe)."""
    try:
        from l2bot import team
        return team.bots()
    except Exception:
        return []


def main() -> int:
    extra = [a for a in sys.argv[1:] if a not in ("--auto", "--headless")]
    print("Starting a bot for every Lineage II client -- Ctrl+C stops them all.")
    print("All bots on one page: http://127.0.0.1:8777/team.html\n")
    bots: dict[int, subprocess.Popen] = {}       # L2.exe pid -> its bot process
    died_at: dict[int, float] = {}
    shown = ""
    try:
        while True:
            pids = set(find_pids())
            now = time.monotonic()
            for pid, proc in list(bots.items()):
                if proc.poll() is not None:                       # the bot ended
                    del bots[pid]
                    if pid in pids:
                        print(f"  bot for client {pid} stopped (exit {proc.returncode}) -- restarting in {RESTART_AFTER:.0f} s")
                        died_at[pid] = now
                elif pid not in pids:                             # the client is gone
                    proc.terminate()
                    del bots[pid]
                    print(f"  client {pid} closed -- its bot stopped")
            for pid in sorted(pids):
                if pid in bots or now - died_at.get(pid, -1e9) < RESTART_AFTER:
                    continue
                if _held_by_other(pid):
                    continue                                      # a bot started by hand has it
                cmd = [sys.executable, str(ROOT / "run_web.py"), "--create", "--auto", "--headless",
                       "--pid", str(pid)] + extra
                bots[pid] = subprocess.Popen(cmd, cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                print(f"  client {pid}: bot starting (it waits until a character is in the world)")
            # a one-line roster whenever it changes
            cards = bot_cards()
            line = "  bots: " + (", ".join(f"{c.get('name') or '?'} :{c['port']}" for c in cards) or "none yet")
            if line != shown:
                print(line)
                shown = line
            time.sleep(SCAN_EVERY)
    except KeyboardInterrupt:
        print("\nstopping every bot...")
    finally:
        for proc in bots.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in bots.values():
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
