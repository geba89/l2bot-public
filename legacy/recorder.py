"""Packet log.

Two outputs, because they serve different jobs:

* ``session.jsonl`` -- one JSON object per packet, for the discovery tool to
  chew on. This is what turns "I guessed opcode 0x2F" into "0x2F is confirmed
  on this server".
* the console -- a filtered, human-readable trickle so you can watch the
  handshake succeed or fail in real time.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .buffer import hexdump


class Recorder:
    def __init__(
        self,
        path: str | Path | None = None,
        console: bool = False,
        console_filter: set[str] | None = None,
        max_body: int = 512,
    ) -> None:
        self.fh = None
        if path is not None:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self.fh = p.open("a", encoding="utf-8")
        self.console = console
        self.console_filter = console_filter
        self.max_body = max_body
        self.counts: dict[tuple[str, str, int], int] = {}
        self.start = time.time()

    def note(
        self,
        link: str,
        direction: str,
        label: str | bytes,
        body: bytes,
        decrypted: bool = True,
    ) -> None:
        opcode = body[0] if body else -1
        if isinstance(label, bytes):
            label = f"0x{opcode:02X}"

        key = (link, direction, opcode)
        self.counts[key] = self.counts.get(key, 0) + 1

        if self.fh is not None:
            self.fh.write(
                json.dumps(
                    {
                        "t": round(time.time() - self.start, 4),
                        "link": link,
                        "dir": direction,
                        "op": opcode,
                        "name": label,
                        "len": len(body),
                        "decrypted": decrypted,
                        "body": body[: self.max_body].hex(),
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )

        if self.console and (self.console_filter is None or label in self.console_filter):
            print(f"[{link}] {direction} {label} ({len(body)}B)")
            print(hexdump(body[:64]))

    def summary(self) -> str:
        """Opcode frequency table -- the starting point for verifying opcodes."""
        rows = sorted(self.counts.items(), key=lambda kv: -kv[1])
        lines = [f"{'link':<6} {'dir':<6} {'opcode':<8} {'count':>7}"]
        for (link, direction, op), n in rows:
            lines.append(f"{link:<6} {direction:<6} 0x{op:02X}     {n:>7}")
        return "\n".join(lines)

    def close(self) -> None:
        if self.fh is not None:
            self.fh.close()
            self.fh = None
