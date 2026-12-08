"""Little-endian binary reader/writer for Lineage II packet bodies.

Field-type letters follow the convention used throughout L2 packet
documentation (and L2J's writeC/writeH/writeD/... methods):

    c  uint8              h  int16              d  int32
    q  int64              f  double (8 bytes)   s  UTF-16LE, NUL-terminated
    b  raw bytes

Every multi-byte value in the L2 protocol is little-endian.
"""

from __future__ import annotations

import struct


class ReadError(Exception):
    """Raised when a packet is shorter than the structure we expect."""


class Reader:
    """Sequential reader over a decrypted packet body.

    The body includes the opcode byte at position 0, so most parsers start
    with ``r.c()`` to consume it (or construct with ``pos=1`` to skip it).
    """

    __slots__ = ("data", "pos")

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = data
        self.pos = pos

    def __len__(self) -> int:
        return len(self.data)

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def _take(self, n: int) -> bytes:
        end = self.pos + n
        if end > len(self.data):
            raise ReadError(
                f"want {n} bytes at offset {self.pos}, only {self.remaining} left "
                f"(packet is {len(self.data)} bytes)"
            )
        chunk = self.data[self.pos : end]
        self.pos = end
        return chunk

    # --- scalars ---------------------------------------------------------

    def c(self) -> int:
        """uint8"""
        return self._take(1)[0]

    def h(self) -> int:
        """int16"""
        return struct.unpack_from("<h", self._take(2))[0]

    def uh(self) -> int:
        """uint16"""
        return struct.unpack_from("<H", self._take(2))[0]

    def d(self) -> int:
        """int32"""
        return struct.unpack_from("<i", self._take(4))[0]

    def ud(self) -> int:
        """uint32 -- use for object IDs, which are unsigned on the wire."""
        return struct.unpack_from("<I", self._take(4))[0]

    def q(self) -> int:
        """int64"""
        return struct.unpack_from("<q", self._take(8))[0]

    def f(self) -> float:
        """double -- L2J's writeF emits an 8-byte double, not a float."""
        return struct.unpack_from("<d", self._take(8))[0]

    def b(self, n: int) -> bytes:
        """raw bytes"""
        return self._take(n)

    def s(self) -> str:
        """UTF-16LE string terminated by a 0x0000 code unit."""
        data = self.data
        start = end = self.pos
        n = len(data)
        while end + 1 < n:
            if data[end] == 0 and data[end + 1] == 0:
                self.pos = end + 2
                return data[start:end].decode("utf-16-le", errors="replace")
            end += 2
        raise ReadError(f"unterminated string at offset {start}")

    def skip(self, n: int) -> "Reader":
        self._take(n)
        return self


class Writer:
    """Builds a packet body. Start with the opcode: ``Writer().c(0x04)``."""

    __slots__ = ("buf",)

    def __init__(self) -> None:
        self.buf = bytearray()

    def __len__(self) -> int:
        return len(self.buf)

    def c(self, v: int) -> "Writer":
        self.buf.append(v & 0xFF)
        return self

    def h(self, v: int) -> "Writer":
        self.buf += struct.pack("<h", v)
        return self

    def d(self, v: int) -> "Writer":
        # Accept both signed and unsigned 32-bit values (object IDs are large).
        self.buf += struct.pack("<I", v & 0xFFFFFFFF)
        return self

    def q(self, v: int) -> "Writer":
        self.buf += struct.pack("<q", v)
        return self

    def f(self, v: float) -> "Writer":
        self.buf += struct.pack("<d", v)
        return self

    def b(self, v: bytes) -> "Writer":
        self.buf += v
        return self

    def s(self, v: str) -> "Writer":
        self.buf += v.encode("utf-16-le") + b"\x00\x00"
        return self

    def bytes(self) -> bytes:
        return bytes(self.buf)


def hexdump(data: bytes, width: int = 16, indent: str = "  ") -> str:
    """Classic offset / hex / ASCII dump, for the packet log."""
    lines = []
    for off in range(0, len(data), width):
        chunk = data[off : off + width]
        hexpart = " ".join(f"{b:02x}" for b in chunk)
        text = "".join(chr(b) if 0x20 <= b < 0x7F else "." for b in chunk)
        lines.append(f"{indent}{off:04x}  {hexpart:<{width * 3 - 1}}  |{text}|")
    return "\n".join(lines)
