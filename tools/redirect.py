#!/usr/bin/env python3
"""Redirect the client to the proxy at the packet layer -- no client changes.

Rather than changing where the client *asks* to go, this changes where its
packets *land*, using WinDivert:

    client --> 203.0.113.10:7777  ..[rewritten]..>  127.0.0.1:7777  (proxy)
    proxy  --> 203.0.113.10:7777  (untouched -- excluded by source port)

**Only the game port is redirected, deliberately.** The login connection is
left completely alone, which sidesteps the login protocol entirely -- this
server uses a custom static Blowfish key we do not have, so its Init packet
cannot be decoded. None of that matters here: the client talks to the real
login server, is told the game server is at 203.0.113.10:7777, and that
connection is what gets diverted. The game protocol needs no external key --
its XOR seed arrives in the clear in the first packet -- so the bot has
everything it needs without ever reading a login packet.

That also means ``l2.ini`` stays untouched.

Both the client and the proxy dial the same address, so the filter has to tell
them apart. The proxy binds its upstream sockets to a reserved source-port
range (see ``connect_upstream`` in l2bot/proxy.py) and this excludes that
range -- otherwise the proxy's own connections would be bounced back into its
own listener.

Return traffic is rewritten symmetrically: replies leaving the proxy carry
``src=127.0.0.1``, which would not match the connection the client opened, so
the source is rewritten back to the real server address and the destination
back to the address the client sent from.

Requires an **Administrator** prompt -- WinDivert loads a kernel driver.

    python tools/redirect.py --check     # verify admin + driver, change nothing
    python tools/redirect.py             # run until Ctrl-C
"""

from __future__ import annotations

import argparse
import ctypes
import logging
import sys
from pathlib import Path

LOOPBACK = "127.0.0.1"

log = logging.getLogger("redirect")


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def build_filter(server: str, ports: tuple[int, ...], base: int, count: int) -> str:
    dst = " or ".join(f"tcp.DstPort == {p}" for p in ports)
    src = " or ".join(f"tcp.SrcPort == {p}" for p in ports)
    # Exclude our own upstream ports. Written as an explicit or-of-comparisons
    # rather than `not (a and b)`: WinDivert's expression language rejects `not`
    # in front of a parenthesised group, and fails with a bare
    # ERROR_INVALID_PARAMETER that looks exactly like a driver problem.
    not_ours = f"tcp.SrcPort < {base} or tcp.SrcPort > {base + count - 1}"
    return (
        f"ip and tcp and ("
        f"(ip.DstAddr == {server} and ({dst}) and ({not_ours}))"
        f" or (ip.SrcAddr == {LOOPBACK} and ({src}))"
        f")"
    )


def compile_filter(filt: str) -> tuple[bool, str]:
    """Ask WinDivert to parse the filter. Needs no driver and no elevation."""
    try:
        import pydivert
    except ImportError:
        return True, "pydivert not installed; skipping filter check"

    dll_dir = Path(pydivert.__file__).parent / "windivert_dll"
    dll_path = next(iter(dll_dir.glob("WinDivert*.dll")), None)
    if dll_path is None:
        return True, "bundled WinDivert dll not found; skipping filter check"

    try:
        wd = ctypes.WinDLL(str(dll_path))
        fn = wd.WinDivertHelperCompileFilter
    except (OSError, AttributeError):
        return True, "WinDivertHelperCompileFilter unavailable; skipping filter check"

    fn.argtypes = [
        ctypes.c_char_p, ctypes.c_uint, ctypes.c_char_p, ctypes.c_uint,
        ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_uint),
    ]
    fn.restype = ctypes.c_bool

    obj = ctypes.create_string_buffer(4096)
    err = ctypes.c_char_p()
    pos = ctypes.c_uint()
    ok = fn(filt.encode(), 0, obj, 4096, ctypes.byref(err), ctypes.byref(pos))
    if ok:
        return True, "filter compiles"
    p = pos.value
    msg = err.value.decode() if err.value else "unknown parse error"
    return False, f"{msg} at character {p}:\n    ...{filt[max(0, p - 40):p]}>>>HERE>>>{filt[p:p + 40]}..."


def run(server: str, ports: tuple[int, ...], base: int, count: int, check: bool) -> int:
    filt = build_filter(server, ports, base, count)
    print(f"filter: {filt}\n")

    # Validate the filter before touching the driver, so a syntax mistake does
    # not masquerade as "the driver failed to load".
    ok, detail = compile_filter(filt)
    if not ok:
        print(f"error: the packet filter is invalid.\n  {detail}", file=sys.stderr)
        return 1
    print(f"filter check: {detail}")

    if not is_admin():
        print(
            "error: this needs an Administrator prompt (WinDivert loads a kernel "
            "driver).\n\nClose this window, right-click PowerShell -> "
            "'Run as administrator', then:\n"
            "    cd <your l2bot folder>\n"
            "    python tools\\redirect.py --server <game server IP>",
            file=sys.stderr,
        )
        return 1

    try:
        import pydivert
    except ImportError:
        print("error: pydivert is not installed.  pip install pydivert", file=sys.stderr)
        return 1

    # Maps the client's source port -> the address it originally sent from, so
    # replies can be addressed back to it.
    origins: dict[int, str] = {}

    try:
        handle = pydivert.WinDivert(filt)
        handle.open()
    except Exception as exc:
        print(
            f"error: could not open WinDivert ({exc}).\n\n"
            "Most likely the driver failed to load. Check that you are on an "
            "Administrator prompt and that no other WinDivert-based tool is "
            "running.",
            file=sys.stderr,
        )
        return 1

    if check:
        handle.close()
        print("ok: running as Administrator and the WinDivert driver loads.")
        print("Nothing was changed. Run without --check to start redirecting.")
        return 0

    print(f"redirecting {server}:{'/'.join(map(str, ports))} -> {LOOPBACK}")
    print(f"ignoring our own upstream connections from ports {base}-{base + count - 1}")
    print("Ctrl-C to stop. Traffic returns to normal the moment this exits.\n")

    seen = 0
    try:
        for packet in handle:
            if packet.dst_addr == server:
                # Client -> server: land it on the local proxy instead.
                origins.setdefault(packet.src_port, packet.src_addr)
                packet.src_addr = LOOPBACK
                packet.dst_addr = LOOPBACK
                seen += 1
                if seen in (1, 10, 100) or seen % 1000 == 0:
                    log.info("redirected %d packets (latest port %d)", seen, packet.src_port)
            else:
                # Proxy -> client: make it look like it came from the server.
                packet.src_addr = server
                packet.dst_addr = origins.get(packet.dst_port, LOOPBACK)
            handle.send(packet)
    except KeyboardInterrupt:
        print("\nstopping; traffic is back to normal")
    finally:
        handle.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    # no default: the game server address is per server (see the client's l2.ini / login reply)
    ap.add_argument("--server", required=True, help="game server IP the client connects to")
    ap.add_argument(
        "--ports",
        default="7777",
        help="game port only by default; the login connection is left alone",
    )
    ap.add_argument("--bind-base", type=int, default=54000)
    ap.add_argument("--bind-count", type=int, default=64)
    ap.add_argument("--check", action="store_true", help="verify prerequisites only")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    ports = tuple(int(p) for p in args.ports.split(","))
    return run(args.server, ports, args.bind_base, args.bind_count, args.check)


if __name__ == "__main__":
    raise SystemExit(main())
