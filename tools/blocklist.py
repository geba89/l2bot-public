#!/usr/bin/env python3
"""Disable / restore the Windows vulnerable-driver blocklist, reversibly.

WinDivert's driver is on Microsoft's vulnerable-driver blocklist, which on this
build is enforced as a signed WDAC policy file -- ``driversipolicy.p7b`` in
``System32\\CodeIntegrity``. The ``VulnerableDriverBlocklistEnable`` registry
value does *not* govern that file, so the only way to let the driver load is to
take the policy out of the boot path and reboot.

This is boot-safe. ``driversipolicy.p7b`` is a **deny** list: removing it makes
the system strictly more permissive, so it cannot lock you out the way an
allow-only base policy could. Only that one file is touched -- the signed base
policies that actually gate boot are left alone.

    python tools/blocklist.py status
    python tools/blocklist.py disable    # then reboot
    python tools/blocklist.py restore    # then reboot

Needs an **Administrator** prompt. The file is renamed, never deleted, so
restore is exact. A reboot is required either way -- the policy set is only read
at boot.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
from pathlib import Path

CI_DIR = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "CodeIntegrity"
BLOCKLIST = CI_DIR / "driversipolicy.p7b"
DISABLED = CI_DIR / "driversipolicy.p7b.l2bot-off"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _run(*args: str) -> tuple[int, str]:
    p = subprocess.run(args, capture_output=True, text=True)
    return p.returncode, (p.stdout + p.stderr).strip()


def cmd_status(_: argparse.Namespace) -> int:
    print(f"blocklist policy : {BLOCKLIST}")
    print(f"  present (active): {BLOCKLIST.exists()}")
    print(f"  disabled copy   : {DISABLED.exists()}  ({DISABLED.name})")
    if BLOCKLIST.exists():
        print("  -> blocklist is ACTIVE; WinDivert will be blocked until you "
              "disable it and reboot")
    elif DISABLED.exists():
        print("  -> blocklist is DISABLED; after a reboot WinDivert should load")
    else:
        print("  -> no blocklist file at all (already gone)")
    return 0


def _take_ownership(path: Path) -> bool:
    """Grant ourselves rights to rename a TrustedInstaller-owned file."""
    user = os.environ.get("USERNAME", "")
    rc, out = _run("takeown", "/f", str(path))
    if rc != 0:
        print(f"  takeown failed: {out}")
        return False
    rc, out = _run("icacls", str(path), "/grant", f"{user}:F")
    if rc != 0:
        print(f"  icacls failed: {out}")
        return False
    return True


def cmd_disable(_: argparse.Namespace) -> int:
    if not is_admin():
        print("error: run this from an Administrator prompt.", file=sys.stderr)
        return 1
    if DISABLED.exists() and not BLOCKLIST.exists():
        print("already disabled; reboot if you have not yet.")
        return 0
    if not BLOCKLIST.exists():
        print(f"no blocklist file at {BLOCKLIST}; nothing to do.")
        return 0

    print(f"taking ownership of {BLOCKLIST.name} ...")
    if not _take_ownership(BLOCKLIST):
        print("could not take ownership -- are you really elevated?", file=sys.stderr)
        return 1

    try:
        BLOCKLIST.rename(DISABLED)
    except OSError as exc:
        print(f"rename failed: {exc}", file=sys.stderr)
        return 1
    print(f"renamed -> {DISABLED.name}")
    print("\nblocklist disabled. REBOOT for it to take effect, then:")
    print("    python tools\\redirect.py --check")
    print("\nto undo: python tools\\blocklist.py restore  (then reboot)")
    return 0


def cmd_restore(_: argparse.Namespace) -> int:
    if not is_admin():
        print("error: run this from an Administrator prompt.", file=sys.stderr)
        return 1
    if BLOCKLIST.exists():
        print("blocklist already present; nothing to restore.")
        return 0
    if not DISABLED.exists():
        print(f"no disabled copy at {DISABLED}; nothing to restore.", file=sys.stderr)
        return 1
    try:
        DISABLED.rename(BLOCKLIST)
    except OSError as exc:
        print(f"rename failed: {exc}", file=sys.stderr)
        return 1
    print(f"restored {BLOCKLIST.name}. REBOOT to re-enable the blocklist.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="show whether the blocklist is active").set_defaults(func=cmd_status)
    sub.add_parser("disable", help="rename the blocklist out of the boot path").set_defaults(func=cmd_disable)
    sub.add_parser("restore", help="put the blocklist back").set_defaults(func=cmd_restore)
    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
