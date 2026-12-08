"""Lineage II Interlude (C6) packet encryption.

Two completely different schemes are in play:

* **Login server** -- Blowfish/ECB. The very first packet the server sends
  (``Init``) is encrypted with a hardcoded key and is additionally obfuscated
  with a rolling 32-bit XOR pass. ``Init`` carries the real Blowfish key used
  for every packet after it. Non-first packets carry a 4-byte XOR checksum.

* **Game server** -- a cheap rolling XOR stream cipher. The server's first
  packet (``KeyPacket``, opcode 0x00) is sent in the clear and carries an
  8-byte seed; the full 16-byte key is that seed plus a constant tail. After
  each packet the key's dword at offset 8 is advanced by the packet length,
  so the two endpoints stay in lockstep only if *every* packet is processed.
  A proxy must therefore fully decrypt and re-encrypt the stream -- it cannot
  pass bytes through untouched.
"""

from __future__ import annotations

from Crypto.Cipher import Blowfish

# Encrypts the login server's Init packet. Constant across all Interlude servers.
STATIC_BLOWFISH_KEY = bytes(
    [0x6B, 0x60, 0xCB, 0x5B, 0x82, 0xCE, 0x90, 0xB1,
     0xCC, 0x2B, 0x6C, 0x55, 0x6C, 0x6C, 0x6C, 0x6C]
)

# Bytes 8..15 of every game-server XOR key; only the first 8 are per-session.
GAME_KEY_TAIL = bytes([0xC8, 0x27, 0x93, 0x01, 0xA1, 0x6C, 0x31, 0x97])

_MASK32 = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# Game server -- rolling XOR
# ---------------------------------------------------------------------------


class GameCrypt:
    """Stream cipher for one TCP link, with independent in/out key state.

    A proxy needs two of these: one for the client-side socket and one for the
    server-side socket. They are *not* interchangeable -- each side's key has
    advanced by a different number of bytes as soon as the bot injects or
    swallows a single packet.
    """

    __slots__ = ("_in", "_out", "enabled")

    def __init__(self, seed8: bytes) -> None:
        if len(seed8) != 8:
            raise ValueError(f"game key seed must be 8 bytes, got {len(seed8)}")
        key = bytes(seed8) + GAME_KEY_TAIL
        self._in = bytearray(key)
        self._out = bytearray(key)
        # The handshake packets (ProtocolVersion, KeyPacket) travel in the
        # clear; the caller flips this once the key is known.
        self.enabled = False

    @staticmethod
    def _advance(key: bytearray, size: int) -> None:
        old = int.from_bytes(key[8:12], "little")
        key[8:12] = ((old + size) & _MASK32).to_bytes(4, "little")

    def decrypt(self, data: bytes) -> bytes:
        """Decrypt one packet body (no length header) arriving on this link."""
        if not self.enabled:
            return data
        key = self._in
        out = bytearray(len(data))
        prev = 0
        for i, cur in enumerate(data):
            out[i] = cur ^ key[i & 15] ^ prev
            prev = cur  # chains on the *ciphertext* byte
        self._advance(key, len(data))
        return bytes(out)

    def encrypt(self, data: bytes) -> bytes:
        """Encrypt one packet body (no length header) leaving on this link."""
        if not self.enabled:
            return data
        key = self._out
        out = bytearray(len(data))
        prev = 0
        for i, cur in enumerate(data):
            prev = cur ^ key[i & 15] ^ prev
            out[i] = prev
        self._advance(key, len(data))
        return bytes(out)


# ---------------------------------------------------------------------------
# Login server -- Blowfish + checksum + XOR pass
# ---------------------------------------------------------------------------


def verify_checksum(raw: bytes) -> bool:
    """Login packets XOR every dword together; the last dword is the check."""
    if len(raw) < 8 or len(raw) & 3:
        return False
    chk = 0
    for i in range(0, len(raw) - 4, 4):
        chk ^= int.from_bytes(raw[i : i + 4], "little")
    return chk == int.from_bytes(raw[-4:], "little")


def append_checksum(raw: bytearray) -> None:
    """Overwrite the final dword of ``raw`` with the checksum, in place."""
    chk = 0
    for i in range(0, len(raw) - 4, 4):
        chk ^= int.from_bytes(raw[i : i + 4], "little")
    raw[-4:] = chk.to_bytes(4, "little")


def dec_xor_pass(raw: bytes, start: int = 4) -> bytes:
    """Undo the rolling XOR obfuscation on the login Init packet.

    Walks dwords backwards from the end. The trailing dword is the seed key;
    each step recovers a plaintext dword and rolls the key back by subtracting
    it. ``start`` is the first byte the pass covers -- see :func:`unwrap_init`,
    which calibrates it instead of assuming.
    """
    b = bytearray(raw)
    pos = len(b) - 8
    if pos < start:
        return bytes(b)
    key = int.from_bytes(b[pos : pos + 4], "little")
    pos -= 4
    while pos >= start:
        val = int.from_bytes(b[pos : pos + 4], "little") ^ key
        key = (key - val) & _MASK32
        b[pos : pos + 4] = val.to_bytes(4, "little")
        pos -= 4
    return bytes(b)


def enc_xor_pass(raw: bytearray, key: int, start: int = 4) -> None:
    """Inverse of :func:`dec_xor_pass`, in place. ``raw`` must be padded so the
    final dword is free to receive the seed key."""
    stop = len(raw) - 8
    pos = start
    while pos < stop:
        val = int.from_bytes(raw[pos : pos + 4], "little")
        key = (key + val) & _MASK32
        val ^= key
        raw[pos : pos + 4] = val.to_bytes(4, "little")
        pos += 4
    raw[pos : pos + 4] = key.to_bytes(4, "little")


# Constant sitting at bytes 5..9 of a decrypted Init packet. Interlude clients
# and servers all use this revision, which makes it a perfect calibration
# target: if we see it, our decrypt is correct.
INIT_PROTOCOL_REVISION = 0x0000C621

# Byte offsets inside the decrypted Init body (opcode included at 0).
INIT_SESSION_ID = 1
INIT_PROTOCOL = 5
INIT_RSA_MODULUS = 9  # 128 bytes
INIT_GG_DATA = 137  # 16 bytes
INIT_BLOWFISH_KEY = 153  # 16 bytes


class InitDecodeError(Exception):
    """The login Init packet did not decode to anything recognisable."""


def unwrap_init(body: bytes) -> tuple[bytes, int]:
    """Decrypt the login server's Init packet and return ``(plain, xor_start)``.

    The published descriptions of the XOR pass disagree about which byte it
    starts on, and being wrong by four bytes silently corrupts the Blowfish key
    we need for the rest of the session. So rather than trust one reading, this
    tries each candidate and keeps whichever one reproduces the known protocol
    revision constant. The winning offset is returned so the caller can reuse
    it without re-probing.
    """
    plain_bf = Blowfish.new(STATIC_BLOWFISH_KEY, Blowfish.MODE_ECB).decrypt(body)

    attempts = []
    for start in (4, 0, 8):
        cand = dec_xor_pass(plain_bf, start)
        rev = int.from_bytes(cand[INIT_PROTOCOL : INIT_PROTOCOL + 4], "little")
        attempts.append((start, rev))
        if rev == INIT_PROTOCOL_REVISION and cand[0] == 0x00:
            return cand, start

    # Some servers skip the XOR pass entirely.
    rev = int.from_bytes(plain_bf[INIT_PROTOCOL : INIT_PROTOCOL + 4], "little")
    if rev == INIT_PROTOCOL_REVISION and plain_bf[0] == 0x00:
        return plain_bf, -1

    tried = ", ".join(f"start={s}:rev=0x{r:08x}" for s, r in attempts)
    raise InitDecodeError(
        f"could not decode login Init packet (expected protocol revision "
        f"0x{INIT_PROTOCOL_REVISION:08x}; tried {tried}, no-xor:rev=0x{rev:08x}). "
        f"The server likely uses a custom login crypt or a non-Interlude "
        f"protocol."
    )


def diagnose_init(body: bytes) -> str:
    """Everything we can say about an Init packet we failed to decode.

    Printed and written alongside the raw bytes when decoding fails, so the
    format can be worked out offline instead of by guessing.
    """
    lines = [
        f"raw body: {len(body)} bytes"
        f"  (a stock Interlude Init is 176 after padding)",
        f"  {body[:64].hex(' ')}",
    ]

    if len(body) % 8:
        lines.append(
            f"  !! length is not a multiple of 8, so this is not a Blowfish "
            f"payload at all -- the server may send something else first"
        )
        return "\n".join(lines)

    plain = Blowfish.new(STATIC_BLOWFISH_KEY, Blowfish.MODE_ECB).decrypt(body)
    lines.append(f"after static-key Blowfish:")
    lines.append(f"  {plain[:64].hex(' ')}")
    lines.append(f"  opcode byte = 0x{plain[0]:02x} (Init should be 0x00)")
    lines.append(f"  checksum valid = {verify_checksum(plain)}")

    for start in (0, 4, 8):
        cand = dec_xor_pass(plain, start)
        rev = int.from_bytes(cand[INIT_PROTOCOL : INIT_PROTOCOL + 4], "little")
        lines.append(
            f"  xor_start={start}: opcode=0x{cand[0]:02x} rev=0x{rev:08x} "
            f"checksum={verify_checksum(cand)}"
        )
        lines.append(f"    {cand[:48].hex(' ')}")
    return "\n".join(lines)


class LoginCrypt:
    """Blowfish state for one direction of the login link.

    Starts on the static key; :meth:`rekey` swaps in the per-session key
    recovered from Init.
    """

    __slots__ = ("_cipher",)

    def __init__(self) -> None:
        self._cipher = Blowfish.new(STATIC_BLOWFISH_KEY, Blowfish.MODE_ECB)

    def rekey(self, key: bytes) -> None:
        if len(key) != 16:
            raise ValueError(f"blowfish key must be 16 bytes, got {len(key)}")
        self._cipher = Blowfish.new(key, Blowfish.MODE_ECB)

    def decrypt(self, body: bytes) -> bytes:
        if len(body) & 7:
            raise ValueError(f"login packet body must be a multiple of 8, got {len(body)}")
        return self._cipher.decrypt(body)

    def encrypt_block(self, padded: bytes) -> bytes:
        """Re-encrypt a buffer we decrypted and edited in place.

        Refreshes the checksum but changes nothing else, so the packet keeps
        its original length -- important, because the length header has already
        been decided by the sender.
        """
        buf = bytearray(padded)
        append_checksum(buf)
        return self._cipher.encrypt(bytes(buf))

    def encrypt(self, plain: bytes) -> bytes:
        """Pad to a Blowfish block, append the checksum, encrypt."""
        size = len(plain) + 4  # room for the checksum dword
        size += (8 - (size & 7)) & 7
        buf = bytearray(size)
        buf[: len(plain)] = plain
        append_checksum(buf)
        return self._cipher.encrypt(bytes(buf))
