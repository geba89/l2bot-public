#!/usr/bin/env python3
"""Read and repoint the client's encrypted l2.ini.

The client keeps its login server address in ``system/l2.ini`` as
``Lineage2Ver413``: the settings are zlib-compressed, split into 124-byte
chunks, and each chunk is RSA-wrapped into a 128-byte block.

Neither key is a secret. The client must decrypt the file itself, so the
modulus sits in ``L2.exe`` as a plain hex string and is read from there rather
than hardcoded. The matching public exponent -- the half needed to *write* a
file the client will accept -- is l2encdec's long-published default, and is
only used when the modulus in the client matches that key pair. If a client
ships a different modulus, ``patch`` refuses rather than producing a file the
client cannot read.

    python tools/client_ini.py show
    python tools/client_ini.py patch --host 127.0.0.1
    python tools/client_ini.py restore

``patch`` backs up first, re-reads what it wrote, and confirms the round trip
before declaring success. ``restore`` puts the original back byte-for-byte.
"""

from __future__ import annotations

import argparse
import re
import sys
import zlib
from pathlib import Path

HEADER_LEN = 28  # "Lineage2VerNNN" as UTF-16LE
BLOCK = 128
CHUNK = 124  # plaintext bytes carried by one RSA block
TAIL_SIZE = 20
TAIL_CRC32_OFFSET = 12
BACKUP_SUFFIX = ".l2bot-backup"

# l2encdec's default 41x key pair. The modulus is verified against the one
# found in the client before the exponent is trusted.
KNOWN_MODULUS_HEX = (
    "75b4d6de5c016544068a1acf125869f43d2e09fc55b8b1e289556daf9b8757635593446288b3653d"
    "a1ce91c87bb1a5c18f16323495c55d7d72c0890a83f69bfd1fd9434eb1c02f3e4679edfa43309319"
    "070129c267c85604d87bb65bae205de3707af1d2108881abb567c3b3d069ae67c3a4c6a3aa93d264"
    "13d4c66094ae2039"
)
PUBLIC_EXPONENT_HEX = (
    "30b4c2d798d47086145c75063c8e841e719776e400291d7838d3e6c4405b504c6a07f8fca27f32b8"
    "6643d2649d1d5f124cdd0bf272f0909dd7352fe10a77b34d831043d9ae541f8263c6fe3d1c14c2f0"
    "4e43a7253a6dda9a8c1562cbd493c1b631a1957618ad5dfe5ca28553f746e2fc6f2db816c7db223e"
    "c91e955081c1de65"
)
# Decryption exponents seen in the wild, tried in order.
PRIVATE_EXPONENTS = (0x1D, 0x35, 0x25)

# Ver111 is a single-byte XOR, recovered from the client's own Ver111 files:
# ttfontinfo.ini decrypts under this key to "[FontUsage]\r\nFont1=zonetitle".
VER111_KEY = 0xAC


class IniError(Exception):
    pass


# --- key material ---------------------------------------------------------


def find_modulus(system_dir: Path) -> int:
    """Pull the 1024-bit RSA modulus out of the client binaries."""
    for name in ("L2.exe", "Core.dll", "engine.dll", "Engine.dll"):
        path = system_dir / name
        if not path.exists():
            continue
        for m in re.finditer(rb"[0-9a-f]{256}", path.read_bytes()):
            candidate = int(m.group(), 16)
            if candidate.bit_length() > 1000:
                return candidate
    raise IniError(
        f"no RSA modulus found in {system_dir}. Expected a 256-character hex "
        f"string inside L2.exe or Core.dll."
    )


# --- decryption -----------------------------------------------------------


def read_header(raw: bytes) -> str:
    if len(raw) < HEADER_LEN:
        return ""
    text = raw[:HEADER_LEN].decode("utf-16-le", errors="replace").rstrip("\x00")
    return text if text.startswith("Lineage2Ver") else ""


def _align4(n: int) -> int:
    return (n + 3) & ~3


def _rsa_payload(body: bytes, modulus: int, exponent: int) -> bytes:
    """Undo add_padding: size byte at offset 3, data right-aligned to 4 bytes.

    The right-alignment is the subtle part. The chunk does not follow the size
    byte -- it ends at the end of the block, starting at
    ``128 - align4(chunk_size)``. For a full 124-byte chunk that happens to be
    offset 4, so every full block decodes correctly either way; only the final
    short block differs, which corrupts just the tail of the stream and lets
    zlib run off the end producing plausible-looking repeated garbage.
    """
    payload = bytearray()
    for off in range(0, len(body) - BLOCK + 1, BLOCK):
        value = pow(int.from_bytes(body[off : off + BLOCK], "big"), exponent, modulus)
        block = value.to_bytes(BLOCK, "big")
        chunk_size = min(block[3], CHUNK)
        if chunk_size == 0:
            continue
        start = BLOCK - _align4(chunk_size)
        payload += block[start : start + chunk_size]
    return bytes(payload)


def decrypt_bytes(path: Path, modulus: int) -> bytes:
    raw = path.read_bytes()
    if len(raw) < HEADER_LEN:
        raise IniError(f"{path} is too small to be an encrypted ini")

    header = read_header(raw)
    if not header:
        return raw  # already plain text
    body = raw[HEADER_LEN:]

    if header.endswith("111"):
        return bytes(b ^ VER111_KEY for b in body)
    if not header.endswith(("411", "412", "413", "414")):
        raise IniError(f"unsupported encryption {header!r}")

    # Drop the CRC trailer so it is never mistaken for part of a block.
    if verify_tail(raw):
        body = body[:-TAIL_SIZE]

    errors = []
    for exponent in PRIVATE_EXPONENTS:
        payload = _rsa_payload(body, modulus, exponent)
        if len(payload) < 8:
            errors.append(f"e=0x{exponent:x}: empty payload")
            continue
        declared = int.from_bytes(payload[:4], "little")
        decomp = zlib.decompressobj()
        try:
            plain = decomp.decompress(payload[4:])
        except zlib.error as exc:
            errors.append(f"e=0x{exponent:x}: {exc}")
            continue
        # A truncated stream does not raise -- inflate simply runs off the end
        # and emits repeating garbage. Insist the stream actually terminated.
        if not decomp.eof:
            errors.append(f"e=0x{exponent:x}: compressed stream is truncated")
            continue
        # The final RSA block is zero-padded, and inflating across that padding
        # yields plausible-looking but repeating garbage rather than an error.
        # The 4-byte prefix is the real length, so trust it over the inflater.
        if 0 < declared <= len(plain):
            plain = plain[:declared]
        return plain
    raise IniError(
        f"could not decrypt {path.name} ({header}); tried " + "; ".join(errors)
    )


def decrypt(path: Path, modulus: int) -> str:
    return decrypt_bytes(path, modulus).decode("utf-8", errors="replace")


# --- encryption -----------------------------------------------------------


def encrypt_ver413(payload: bytes, modulus: int) -> bytes:
    """Wrap settings back up as a Lineage2Ver413 file.

    Exactly inverts the decryption path: zlib the text, prefix its length,
    then for each 124-byte chunk build ``00 00 .. 00 <len> <chunk>`` padded to
    128 bytes so the leading zeros survive the big-endian conversion, and raise
    it to the public exponent.
    """
    if modulus != int(KNOWN_MODULUS_HEX, 16):
        raise IniError(
            "this client uses an RSA modulus we have no encryption exponent "
            "for, so a patched file could not be read back by the client. "
            "Refusing to write it."
        )
    exponent = int(PUBLIC_EXPONENT_HEX, 16)

    compressed = zlib.compress(payload, 6)  # level 6 gives the 78 9c the client ships
    blob = len(payload).to_bytes(4, "little") + compressed

    out = bytearray("Lineage2Ver413".encode("utf-16-le"))
    for off in range(0, len(blob), CHUNK):
        chunk = blob[off : off + CHUNK]
        block = bytearray(BLOCK)
        block[3] = len(chunk)
        start = BLOCK - _align4(len(chunk))
        block[start : start + len(chunk)] = chunk
        cipher = pow(int.from_bytes(bytes(block), "big"), exponent, modulus)
        out += cipher.to_bytes(BLOCK, "big")

    # 20-byte trailer holding CRC32 of everything before it -- header included,
    # because the header is prepended before the tail is computed. Every
    # Ver413 file the client ships carries this; omitting it produced a file
    # the client rejected without a word.
    tail = bytearray(TAIL_SIZE)
    crc = zlib.crc32(bytes(out)) & 0xFFFFFFFF
    tail[TAIL_CRC32_OFFSET : TAIL_CRC32_OFFSET + 4] = crc.to_bytes(4, "little")
    out += tail
    return bytes(out)


def verify_tail(raw: bytes) -> bool:
    """Check a file's CRC32 trailer the way the client does."""
    if len(raw) < TAIL_SIZE + HEADER_LEN:
        return False
    stored = int.from_bytes(
        raw[-TAIL_SIZE + TAIL_CRC32_OFFSET : -TAIL_SIZE + TAIL_CRC32_OFFSET + 4], "little"
    )
    return stored == (zlib.crc32(raw[:-TAIL_SIZE]) & 0xFFFFFFFF)


def encrypt_ver111(payload: bytes) -> bytes:
    header = "Lineage2Ver111".encode("utf-16-le")
    return header + bytes(b ^ VER111_KEY for b in payload)


# --- editing --------------------------------------------------------------


def repoint(text: str, host: str) -> tuple[str, str]:
    """Replace ServerAddr, returning (new_text, previous_host)."""
    match = re.search(r"^(\s*ServerAddr\s*=\s*)(.*?)\s*$", text, re.MULTILINE)
    if match is None:
        raise IniError("no ServerAddr line found in the decrypted ini")
    previous = match.group(2)
    return text[: match.start()] + match.group(1) + host + text[match.end() :], previous


# --- commands -------------------------------------------------------------


def cmd_show(args: argparse.Namespace) -> int:
    system = Path(args.client) / "system"
    raw = (system / "l2.ini").read_bytes()
    print(f"format: {read_header(raw) or 'plain text'}")
    text = decrypt(system / "l2.ini", find_modulus(system))
    if args.full:
        print(text)
    else:
        for line in text.splitlines():
            if re.match(r"\s*(ServerAddr|Port|Host|EXEName|L2VersionCheck)\s*=", line):
                print(line.strip())
        print("\n(use --full for the whole file)")
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Prove the encoder before it is ever pointed at a real client."""
    system = Path(args.client) / "system"
    modulus = find_modulus(system)
    failures = []

    print(f"modulus from client matches l2encdec default key: "
          f"{modulus == int(KNOWN_MODULUS_HEX, 16)}")

    # Ver111: our encoder must reproduce a file the client already ships.
    v111 = system / "ttfontinfo.ini"
    if v111.exists():
        original = v111.read_bytes()
        if encrypt_ver111(decrypt_bytes(v111, modulus)) == original:
            print("ok   Ver111 encoder reproduces ttfontinfo.ini byte-for-byte")
        else:
            failures.append("Ver111 encoder does not reproduce the client's own file")

    # The client's own files must pass the CRC check we are about to imitate.
    v413 = [f for f in system.iterdir()
            if f.is_file() and f.stat().st_size > 60
            and read_header(f.read_bytes()).endswith("413")]
    good = sum(1 for f in v413 if verify_tail(f.read_bytes()))
    print(f"ok   CRC32 trailer verifies on {good}/{len(v413)} of the client's Ver413 files")

    original = decrypt_bytes(system / "l2.ini", modulus)
    print(f"ok   l2.ini decrypts to {len(original)} bytes, "
          f"ends {original[-30:]!r}")
    if b"PhysicsDetailL00" in original[-80:]:
        failures.append("decrypted text still ends in inflater garbage")

    # Ver413: encrypt then decrypt must return exactly what went in.
    original_text = original.decode("utf-8", errors="replace")
    for host in ("127.0.0.1", "10.20.30.40"):
        edited, _ = repoint(original_text, host)
        blob = encrypt_ver413(edited.encode("utf-8"), modulus)
        tmp = Path(args.client) / "system" / f".l2bot-selftest-{host}.tmp"
        try:
            tmp.write_bytes(blob)
            back = decrypt(tmp, modulus)
        finally:
            tmp.unlink(missing_ok=True)
        if not verify_tail(blob):
            failures.append(f"our own CRC trailer does not verify for {host}")
        elif back != edited:
            failures.append(
                f"Ver413 round trip lost data for {host}: "
                f"{len(edited)} in, {len(back)} out"
            )
        elif f"ServerAddr={host}" not in back:
            failures.append(f"Ver413 round trip lost ServerAddr for {host}")
        else:
            print(f"ok   Ver413 round trip exact for ServerAddr={host} "
                  f"({len(blob)} bytes, CRC trailer verifies)")

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print("  -", f)
        return 1
    print("\nencoder self-test passed")
    return 0


def cmd_patch(args: argparse.Namespace) -> int:
    system = Path(args.client) / "system"
    target = system / "l2.ini"
    backup = target.with_suffix(target.suffix + BACKUP_SUFFIX)
    modulus = find_modulus(system)

    text = decrypt(target, modulus)
    new_text, previous = repoint(text, args.host)

    if previous == args.host:
        print(f"already points at {args.host}; nothing to do")
        return 0

    if args.format == "plain":
        data = new_text.encode("utf-8")
        label = "plain text"
    elif args.format == "ver111":
        data = encrypt_ver111(new_text.encode("utf-8"))
        label = "Lineage2Ver111"
    else:
        data = encrypt_ver413(new_text.encode("utf-8"), modulus)
        label = "Lineage2Ver413"

    if not backup.exists():
        backup.write_bytes(target.read_bytes())
        print(f"backed up original -> {backup.name}")
    else:
        print(f"backup already exists ({backup.name}), keeping it")

    target.write_bytes(data)
    print(f"ServerAddr: {previous} -> {args.host}")
    print(f"wrote {target} as {label} ({len(data)} bytes)")

    # Read it straight back. A file we cannot decrypt is one the client cannot
    # decrypt either, and finding that out now beats finding out from the game.
    check = decrypt(target, modulus)
    if check != new_text:
        raise IniError("wrote the file but it did not read back identically")
    print("verified: decrypted the patched file and it matches exactly")
    print(f"\nStart the client. To undo:\n"
          f"    python tools/client_ini.py restore --client {args.client}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    target = Path(args.client) / "system" / "l2.ini"
    backup = target.with_suffix(target.suffix + BACKUP_SUFFIX)
    if not backup.exists():
        print(f"no backup at {backup} -- nothing to restore", file=sys.stderr)
        return 1
    target.write_bytes(backup.read_bytes())
    print(f"restored the original encrypted l2.ini from {backup.name}")
    return 0


def main() -> int:
    # The subparser copy of --client MUST default to SUPPRESS: an ordinary
    # default there silently overwrites a value already parsed from the
    # top-level flag, which is how a patch aimed at a scratch copy once landed
    # on the real client.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--client", default=argparse.SUPPRESS, help="client root folder")

    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    # default: the client the installer remembered / found (tools/clientpath.py)
    ap.add_argument("--client", default=None, help="client root folder (default: the installed client)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("show", parents=[common], help="decrypt and print current settings")
    p.add_argument("--full", action="store_true")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("selftest", parents=[common], help="verify the encoder, change nothing")
    p.set_defaults(func=cmd_selftest)

    p = sub.add_parser("patch", parents=[common], help="point the client at a new address")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--format", choices=["ver413", "ver111", "plain"], default="ver413")
    p.set_defaults(func=cmd_patch)

    p = sub.add_parser("restore", parents=[common], help="put the original file back")
    p.set_defaults(func=cmd_restore)

    args = ap.parse_args()
    if args.client is None:                     # resolved late: only now do we know it is needed
        from clientpath import client_root
        args.client = str(client_root())
    print(f"client: {Path(args.client).resolve()}")
    try:
        return args.func(args)
    except IniError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
