#!/usr/bin/env python3
"""Install (or remove) the l2bot ddraw proxy into the game client.

The client loads our `ddraw.dll` at startup (it imports ddraw and looks in its own
folder first). Our proxy forwards every real ddraw call to `ddraw_orig.dll`, so the
game is unaffected -- it just also loads our hooks. Unlike dsetup/d3d9, ddraw.dll is
not in the updater manifests we have seen (MythicLand's included), so it survives auto-update. A full client
REINSTALL wipes it, though -- that's what this script is for.

    python install_proxy.py            # install (client found automatically, then remembered)
    python install_proxy.py find       # print which client folder it would use
    python install_proxy.py status
    python install_proxy.py restore    # put the real ddraw back
    python install_proxy.py --client "E:\\path\\to\\system" install
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROXY = HERE / "proxy" / "ddraw.dll"                 # our prebuilt proxy (source of truth)
REAL_DDRAW = Path(r"C:\Windows\SysWOW64\ddraw.dll")  # the real 32-bit system ddraw


SAVED = HERE / "client_path.txt"      # the client folder the installer found/was told (machine-local)


def find_client_system(start: Path = HERE):
    """Find the client's `system` folder (the one holding L2.exe) by looking around this
    folder and walking up a few parents -- so the whole l2bot folder can just be dropped
    inside (or next to) the client and this finds it with no configuration."""
    p = start.resolve()
    for _ in range(6):
        if (p / "L2.exe").exists():
            return p
        if (p / "system" / "L2.exe").exists():
            return p / "system"
        if p.parent == p:
            break
        p = p.parent
    return None


def scan_drives() -> list:
    """Every `system` folder holding L2.exe one or two levels under a drive root (C:\\Lineage II\\system,
    D:\\Games\\Lineage II\\system) or under Program Files. Shallow on purpose: a fresh PC has the
    client in one of these spots, and a full-disk walk would take minutes."""
    import string
    hits = []
    for letter in string.ascii_uppercase[2:]:                 # A:/B: are floppy letters -- skip
        root = Path(f"{letter}:\\")
        if not root.exists():
            continue
        for pat in ("*/system/L2.exe", "*/*/system/L2.exe"):
            try:
                hits += [h.parent for h in root.glob(pat) if h.parent not in hits]
            except OSError:                                    # an unreadable folder ends one pattern only
                continue
    return hits


def saved_client():
    """The client folder remembered by an earlier install, if it still holds L2.exe."""
    try:
        p = Path(SAVED.read_text(encoding="utf-8").strip())
        return p if (p / "L2.exe").exists() else None
    except OSError:
        return None


def default_client() -> Path:
    """Remembered path -> around this folder -> the old fixed spot. (scan_drives() is only for the
    installer's `find`: it is slow-ish and must not run on every launcher start.)"""
    # Last resort is only a placeholder: `install` refuses a folder without L2.exe and tells the
    # user to pick theirs, so this never gets a DLL dropped into it.
    return saved_client() or find_client_system() or Path(r"C:\Lineage II\system")


def remember(client: Path) -> None:
    """Save the client folder so every later launcher run (check/restore) uses the same one."""
    try:
        SAVED.write_text(str(client), encoding="utf-8")
    except OSError:
        pass                                                   # read-only folder: still works via --client


def find(_client: Path) -> int:
    """For INSTALL.bat: print the client `system` folder (remembered, nearby, or found on a drive)
    and remember it. Exit 1 when there is none -- the installer then asks the user."""
    p = saved_client() or find_client_system()
    if p is None:
        hits = scan_drives()
        if len(hits) > 1:
            print("several clients found -- using the first; pass --client to pick another:",
                  *hits, sep="\n  ", file=sys.stderr)
        p = hits[0] if hits else None
    if p is None:
        return 1
    remember(p)
    print(p)
    return 0


def is_our_proxy(p: Path) -> bool:
    """Is `p` our proxy (it forwards to ddraw_orig.dll)?"""
    return p.exists() and b"ddraw_orig" in p.read_bytes()


def _copy_atomic(src: Path, dst: Path) -> None:
    """Copy to a temporary file next to `dst`, then replace `dst` in one step: an interrupted copy
    (Ctrl+C, a full disk, a scanner holding the file) never leaves a truncated ddraw.dll the client
    cannot load -- the old file stays until the new one is complete."""
    tmp = dst.with_name(dst.name + ".new")
    shutil.copy2(src, tmp)
    if tmp.stat().st_size != src.stat().st_size:
        tmp.unlink()
        raise OSError(f"copy of {src.name} came out short")
    os.replace(tmp, dst)


def status(client: Path) -> int:
    dll = client / "ddraw.dll"
    orig = client / "ddraw_orig.dll"
    print(f"client   : {client}")
    print(f"proxy src: {PROXY}  ({'ok' if PROXY.exists() else 'MISSING'})")
    if dll.exists():
        kind = "OUR PROXY" if is_our_proxy(dll) else "stock/real ddraw"
        print(f"ddraw.dll: {kind}  ({dll.stat().st_size} bytes)")
    else:
        print("ddraw.dll: not present")
    print(f"ddraw_orig.dll: {'present' if orig.exists() else 'MISSING'}"
          f"{'' if orig.exists() else ' (forward target -- needed for the proxy to work)'}")
    return 0


def check(client: Path) -> int:
    """Quiet: exit 0 if our proxy is installed AND matches the current proxy/ddraw.dll (so an
    outdated install triggers a reinstall); exit 1 otherwise. For the one-click launcher."""
    import filecmp
    dll = client / "ddraw.dll"
    if dll.exists() and is_our_proxy(dll) and PROXY.exists() and filecmp.cmp(dll, PROXY, shallow=False):
        return 0
    return 1


def install(client: Path) -> int:
    if not PROXY.exists():
        sys.exit(f"proxy not found: {PROXY}")
    client.mkdir(parents=True, exist_ok=True)
    dll = client / "ddraw.dll"
    orig = client / "ddraw_orig.dll"

    # 1. make sure the forward target (the REAL ddraw) exists as ddraw_orig.dll -- and that it is NOT
    #    our proxy (a proxy forwarding to itself recurses until the client dies)
    if orig.exists() and is_our_proxy(orig):
        print("ddraw_orig.dll is our PROXY, not the real ddraw -- replacing it")
        orig.unlink()
    if not orig.exists():
        if dll.exists() and not is_our_proxy(dll) and dll.stat().st_size > PROXY.stat().st_size:   # a real ddraw, not a broken copy of ours
            _copy_atomic(dll, orig)
            print("kept the client's own ddraw.dll as ddraw_orig.dll (forward target)")
        elif REAL_DDRAW.exists():
            _copy_atomic(REAL_DDRAW, orig)
            print(f"copied the system ddraw -> ddraw_orig.dll (from {REAL_DDRAW})")
        else:
            sys.exit(f"no forward target: neither a stock ddraw.dll nor {REAL_DDRAW} exists")

    # 2. drop in the proxy (atomically: never a half-written ddraw.dll)
    _copy_atomic(PROXY, dll)
    print(f"installed proxy ddraw.dll ({dll.stat().st_size} bytes) into {client}")
    print("\nNext: launch the client, get in-world, then double-click Project Helper.bat")
    return 0


def restore(client: Path) -> int:
    dll = client / "ddraw.dll"
    orig = client / "ddraw_orig.dll"
    if not is_our_proxy(dll):
        # ... unless it is BROKEN: a truncated proxy has no marker left, and the client cannot load
        # it. With the real ddraw kept as ddraw_orig.dll, a ddraw.dll of a different size is put back.
        if (orig.exists() and dll.exists() and not is_our_proxy(orig) and PROXY.exists()
                and dll.stat().st_size < PROXY.stat().st_size):          # a partial copy of ours
            _copy_atomic(orig, dll)
            print("ddraw.dll was damaged (truncated) -- restored the real one from ddraw_orig.dll")
            return 0
        print("ddraw.dll is not our proxy; nothing to restore.")
        return 0
    if orig.exists():
        _copy_atomic(orig, dll)
        print("restored the real ddraw.dll from ddraw_orig.dll")
    else:
        dll.unlink()
        print("removed the proxy ddraw.dll (client will fall back to the system ddraw)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client", default=None, help="client system folder (remembered after install)")
    ap.add_argument("cmd", nargs="?", default="install",
                    choices=["install", "restore", "status", "check", "find"])
    args = ap.parse_args()
    if args.client:
        client = Path(args.client)
        if client.name.lower() != "system" and (client / "system" / "L2.exe").exists():
            client = client / "system"                       # the user pasted the client folder itself
    else:
        client = default_client()
    if args.cmd == "install":
        # A wrong folder from the picker must never get a ddraw.dll dropped into it (install() would
        # even create the folder). Checked here, not in install(): the tests drive install() directly.
        if not (client / "L2.exe").exists():
            sys.exit(f"[X] {client} has no L2.exe -- pick the Lineage II folder (the one holding system\\L2.exe)")
        remember(client)                                      # later check/restore use the same client
    return {"install": install, "restore": restore, "status": status, "check": check,
            "find": find}[args.cmd](client)


if __name__ == "__main__":
    raise SystemExit(main())
