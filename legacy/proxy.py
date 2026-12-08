"""The man-in-the-middle proxy: login link, game link, packet plumbing.

The two links are handled very differently, because their ciphers are:

* **Login** uses Blowfish/ECB, which is *stateless*. Packets we do not care
  about are forwarded as raw ciphertext, untouched. We only decrypt to peek,
  and only re-encrypt the one packet we rewrite (ServerList).

* **Game** uses a rolling XOR whose key advances by the length of every packet
  that passes. There is no such thing as forwarding a game packet untouched --
  each side's key state must be driven independently, so every packet is
  decrypted on the way in and re-encrypted on the way out. That is exactly what
  makes injection possible: the client never sees the packets we add.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from .crypt import (
    GameCrypt,
    InitDecodeError,
    LoginCrypt,
    diagnose_init,
    unwrap_init,
    INIT_BLOWFISH_KEY,
)
from .opcodes import LS, S, name_of, LOGIN_SERVER_NAMES, SERVER_NAMES, CLIENT_NAMES

log = logging.getLogger("l2bot.proxy")

MAX_FRAME = 64 * 1024
SERVER_LIST_ENTRY_SIZE = 21


async def connect_upstream(
    host: str, port: int, bind_base: int = 0, bind_count: int = 0
):
    """Open a connection to the real server, optionally from a reserved port.

    The packet-level redirector (tools/redirect.py) has to tell the client's
    traffic apart from ours -- both go to the same address, and rewriting our
    own connections would bounce them straight back into our listener. Binding
    the proxy's upstream sockets to a known port range gives the filter
    something to exclude.
    """
    if not bind_base or not bind_count:
        return await asyncio.open_connection(host, port)

    last: OSError | None = None
    for candidate in range(bind_base, bind_base + bind_count):
        try:
            return await asyncio.open_connection(
                host, port, local_addr=("0.0.0.0", candidate)
            )
        except OSError as exc:
            last = exc
    raise OSError(
        f"no free source port in {bind_base}-{bind_base + bind_count - 1} "
        f"(needed so the redirector can ignore our own traffic): {last}"
    )


# ---------------------------------------------------------------------------
# Framing
# ---------------------------------------------------------------------------


async def read_frame(reader: asyncio.StreamReader) -> bytes | None:
    """Read one length-prefixed packet body. The 2-byte header counts itself."""
    header = await reader.readexactly(2)
    total = int.from_bytes(header, "little")
    if total < 2 or total > MAX_FRAME:
        raise ValueError(f"implausible frame length {total}")
    if total == 2:
        return b""
    return await reader.readexactly(total - 2)


def frame(body: bytes) -> bytes:
    return (len(body) + 2).to_bytes(2, "little") + body


# ---------------------------------------------------------------------------
# Shared state between the two listeners
# ---------------------------------------------------------------------------


@dataclass
class ProxyState:
    """What the login link learns and the game link needs."""

    game_upstream: tuple[str, int] | None = None
    game_listen_port: int = 7777
    rewritten: list[tuple[str, int]] = field(default_factory=list)
    # Source-port range for our own upstream connections; see connect_upstream.
    bind_base: int = 0
    bind_count: int = 0


# A hook receives one decrypted body and returns True to swallow it, so the
# other endpoint never sees it.
PacketHook = Callable[[bytes], Awaitable[bool]]


# ---------------------------------------------------------------------------
# Login link
# ---------------------------------------------------------------------------


class LoginLink:
    """Proxies one client<->login-server session and rewrites ServerList."""

    def __init__(self, state: ProxyState, upstream: tuple[str, int], recorder=None,
                 dump_dir: str | None = "logs"):
        self.state = state
        self.upstream = upstream
        self.recorder = recorder
        self.crypt = LoginCrypt()
        self.seen_init = False
        self.dump_dir = dump_dir
        # Set when Init could not be decoded. We then stop trying to read the
        # login stream and just relay it, so the player can still log in and
        # play normally while the format is worked out from the dump.
        self.passthrough = False

    async def handle(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        peer = client_writer.get_extra_info("peername")
        log.info("login: client %s connected, dialling %s:%s", peer, *self.upstream)
        try:
            srv_reader, srv_writer = await connect_upstream(
                *self.upstream, self.state.bind_base, self.state.bind_count
            )
        except OSError as exc:
            log.error("login: cannot reach upstream %s:%s -- %s", *self.upstream, exc)
            client_writer.close()
            return

        # Track which end hangs up first -- "the server stopped answering" and
        # "the client gave up" look identical from the outside otherwise.
        async def from_server():
            try:
                await self._pump_from_server(srv_reader, client_writer)
            except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
                log.info("login: SERVER closed the connection (%s)", type(exc).__name__)
                raise

        async def from_client():
            try:
                await self._pump_from_client(client_reader, srv_writer)
            except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
                log.info("login: CLIENT closed the connection (%s)", type(exc).__name__)
                raise

        try:
            await asyncio.gather(from_server(), from_client())
        except (asyncio.IncompleteReadError, ConnectionResetError):
            log.info("login: session ended")
        except Exception:
            log.exception("login: session aborted")
        finally:
            for w in (client_writer, srv_writer):
                if not w.is_closing():
                    w.close()

    async def _pump_from_server(self, reader, writer) -> None:
        while True:
            body = await read_frame(reader)
            if body is None:
                return
            body = await self._on_server_packet(body)
            writer.write(frame(body))
            await writer.drain()

    async def _pump_from_client(self, reader, writer) -> None:
        while True:
            body = await read_frame(reader)
            if body is None:
                return
            # Client->login packets are never rewritten, so they go through as
            # ciphertext. (Decrypting them would mean handling the RSA-wrapped
            # credential packet, which the bot has no reason to touch.)
            log.info("login: C->S %d bytes (relayed)", len(body))
            if self.recorder:
                self.recorder.note("login", "C->S", body[:1], body, decrypted=False)
            writer.write(frame(body))
            await writer.drain()

    async def _on_server_packet(self, body: bytes) -> bytes:
        if not self.seen_init:
            self.seen_init = True
            return self._handle_init(body)

        if self.passthrough:
            self._dump("login-s2c", body)
            log.info("login: S->C %d bytes (relayed, first byte 0x%02x)",
                     len(body), body[0] if body else -1)
            if self.recorder:
                self.recorder.note("login", "S->C", f"raw_{len(body)}B", body,
                                   decrypted=False)
            return body

        try:
            plain = self.crypt.decrypt(body)
        except ValueError as exc:
            log.warning("login: undecryptable packet (%s), forwarding as-is", exc)
            return body

        opcode = plain[0] if plain else -1
        if self.recorder:
            self.recorder.note(
                "login", "S->C", name_of(LOGIN_SERVER_NAMES, opcode), plain
            )

        if opcode == LS.SERVER_LIST:
            rewritten = self._rewrite_server_list(bytearray(plain))
            if rewritten is not None:
                return self.crypt.encrypt_block(rewritten)
        return body

    def _handle_init(self, body: bytes) -> bytes:
        """Read the session Blowfish key out of Init, then forward it verbatim.

        Forwarding the original ciphertext matters: the client must derive the
        exact same key we did, and re-encrypting would mean reproducing the
        server's random XOR seed byte for byte.
        """
        try:
            plain, xor_start = unwrap_init(body)
        except InitDecodeError as exc:
            path = self._dump("login-init", body)
            log.error("login: %s", exc)
            log.error("login: raw Init written to %s", path)
            log.error("diagnostics:\n%s", diagnose_init(body))
            log.warning(
                "login: relaying the login stream untouched so you can still "
                "play. ServerList will NOT be rewritten, so the client will "
                "connect straight to the real game server and bypass the bot."
            )
            self.passthrough = True
            return body

        key = plain[INIT_BLOWFISH_KEY : INIT_BLOWFISH_KEY + 16]
        self.crypt.rekey(key)
        log.info(
            "login: Init decoded (xor_start=%s), session blowfish key %s",
            xor_start if xor_start >= 0 else "none",
            key.hex(),
        )
        if self.recorder:
            self.recorder.note("login", "S->C", "Init", plain)
        return body

    def _dump(self, label: str, body: bytes) -> str:
        """Write a raw packet next to the logs for offline analysis."""
        if not self.dump_dir:
            return "(dumping disabled)"
        directory = Path(self.dump_dir)
        directory.mkdir(parents=True, exist_ok=True)
        n = len(list(directory.glob(f"{label}-*.bin")))
        path = directory / f"{label}-{n:03d}.bin"
        path.write_bytes(body)
        return str(path)

    def _rewrite_server_list(self, buf: bytearray) -> bytes | None:
        """Point every server entry at our local game proxy.

        Returns the modified buffer (checksum refreshed) or None if the packet
        did not match the expected layout, in which case the caller forwards
        the original untouched.
        """
        count = buf[1]
        need = 3 + count * SERVER_LIST_ENTRY_SIZE
        if count == 0 or need > len(buf):
            log.warning(
                "login: ServerList has %d entries but only %d bytes -- layout "
                "differs from stock Interlude, not rewriting. The client will "
                "connect straight to the real game server and bypass the bot.",
                count, len(buf),
            )
            return None

        local = ipaddress.IPv4Address("127.0.0.1").packed
        for i in range(count):
            off = 3 + i * SERVER_LIST_ENTRY_SIZE
            ip = ".".join(str(b) for b in buf[off + 1 : off + 5])
            port = int.from_bytes(buf[off + 5 : off + 9], "little")
            self.state.rewritten.append((ip, port))
            if self.state.game_upstream is None:
                self.state.game_upstream = (ip, port)
                log.info("login: game server discovered at %s:%d", ip, port)
            buf[off + 1 : off + 5] = local
            buf[off + 5 : off + 9] = self.state.game_listen_port.to_bytes(4, "little")

        log.info(
            "login: rewrote %d server entr%s to 127.0.0.1:%d",
            count, "y" if count == 1 else "ies", self.state.game_listen_port,
        )
        return bytes(buf)


# ---------------------------------------------------------------------------
# Game link
# ---------------------------------------------------------------------------


class GameLink:
    """Proxies one client<->game-server session, fully decrypting both ways.

    Hooks let the bot observe every packet and inject its own. Injection is
    serialised behind a lock per direction, because the XOR key advances with
    each packet and two concurrent writers would desynchronise it.
    """

    def __init__(self, state: ProxyState, recorder=None):
        self.state = state
        self.recorder = recorder
        self.client_crypt: GameCrypt | None = None
        self.server_crypt: GameCrypt | None = None
        self._to_server: asyncio.StreamWriter | None = None
        self._to_client: asyncio.StreamWriter | None = None
        self._server_lock = asyncio.Lock()
        self._client_lock = asyncio.Lock()
        self.on_server_packet: PacketHook | None = None
        self.on_client_packet: PacketHook | None = None
        self.connected = asyncio.Event()

    # --- injection API used by the bot ---------------------------------

    async def send_to_server(self, body: bytes) -> None:
        """Inject a client packet. The real client never learns about it."""
        if self._to_server is None:
            raise RuntimeError("game link not connected")
        async with self._server_lock:
            self._to_server.write(frame(self.server_crypt.encrypt(body)))
            await self._to_server.drain()
        if self.recorder:
            self.recorder.note(
                "game", "BOT->S", name_of(CLIENT_NAMES, body[0] if body else -1), body
            )

    async def send_to_client(self, body: bytes) -> None:
        """Inject a server packet, e.g. to show the player a status message."""
        if self._to_client is None:
            raise RuntimeError("game link not connected")
        async with self._client_lock:
            self._to_client.write(frame(self.client_crypt.encrypt(body)))
            await self._to_client.drain()

    # --- plumbing -------------------------------------------------------

    async def handle(self, client_reader, client_writer) -> None:
        upstream = self.state.game_upstream
        if upstream is None:
            log.error(
                "game: a client connected but no game server address is known "
                "yet. Either let the client log in through the login proxy "
                "first, or set game.host/game.port in config.yaml."
            )
            client_writer.close()
            return

        log.info("game: client connected, dialling %s:%s", *upstream)
        try:
            srv_reader, srv_writer = await connect_upstream(
                *upstream, self.state.bind_base, self.state.bind_count
            )
        except OSError as exc:
            log.error("game: cannot reach %s:%s -- %s", *upstream, exc)
            client_writer.close()
            return

        for sock in (client_writer, srv_writer):
            raw = sock.get_extra_info("socket")
            if raw is not None:
                raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        self._to_server, self._to_client = srv_writer, client_writer
        self.connected.set()

        try:
            await asyncio.gather(
                self._pump_from_server(srv_reader, client_writer),
                self._pump_from_client(client_reader, srv_writer),
            )
        except (asyncio.IncompleteReadError, ConnectionResetError):
            log.info("game: session closed")
        except Exception:
            log.exception("game: session aborted")
        finally:
            self.connected.clear()
            for w in (client_writer, srv_writer):
                if not w.is_closing():
                    w.close()

    async def _pump_from_server(self, reader, writer) -> None:
        while True:
            raw = await read_frame(reader)
            if raw is None:
                return

            just_armed = False
            if self.server_crypt is None:
                # Pre-handshake: the KeyPacket itself travels in the clear.
                body = raw
                just_armed = self._maybe_take_key(body)
            else:
                body = self.server_crypt.decrypt(raw)

            if self.recorder:
                self.recorder.note(
                    "game", "S->C", name_of(SERVER_NAMES, body[0] if body else -1), body
                )

            drop = False
            if self.on_server_packet is not None:
                try:
                    drop = await self.on_server_packet(body)
                except Exception:
                    log.exception("game: server-packet hook failed")

            if not drop:
                async with self._client_lock:
                    out = self.client_crypt.encrypt(body) if self.client_crypt else body
                    writer.write(frame(out))
                    await writer.drain()

            # Arm only after KeyPacket has gone out in the clear.
            if just_armed:
                self.client_crypt.enabled = True
                self.server_crypt.enabled = True

    async def _pump_from_client(self, reader, writer) -> None:
        while True:
            raw = await read_frame(reader)
            if raw is None:
                return

            body = raw if self.client_crypt is None else self.client_crypt.decrypt(raw)

            if self.recorder:
                self.recorder.note(
                    "game", "C->S", name_of(CLIENT_NAMES, body[0] if body else -1), body
                )

            drop = False
            if self.on_client_packet is not None:
                try:
                    drop = await self.on_client_packet(body)
                except Exception:
                    log.exception("game: client-packet hook failed")

            if not drop:
                async with self._server_lock:
                    out = self.server_crypt.encrypt(body) if self.server_crypt else body
                    writer.write(frame(out))
                    await writer.drain()

    def _maybe_take_key(self, body: bytes) -> bool:
        """Pull the XOR seed out of KeyPacket and build both ciphers.

        Returns True if the ciphers were created. They are left *disabled*: the
        KeyPacket carrying the seed is itself plaintext, so the caller forwards
        it first and enables the ciphers only afterwards.
        """
        if not body or body[0] != S.KEY_PACKET:
            return False
        if len(body) < 10 or body[1] == 0:
            log.error(
                "game: server rejected the protocol version (KeyPacket says "
                "not-ok). Your client's protocol does not match the server."
            )
            return False
        seed = body[2:10]
        self.client_crypt = GameCrypt(seed)
        self.server_crypt = GameCrypt(seed)
        log.info("game: XOR key established, seed %s", seed.hex())
        return True


# ---------------------------------------------------------------------------
# Listeners
# ---------------------------------------------------------------------------


async def serve(
    state: ProxyState,
    login_upstream: tuple[str, int],
    login_listen: tuple[str, int],
    game_listen: tuple[str, int],
    recorder=None,
    on_game_link: Callable[[GameLink], Awaitable[None]] | None = None,
) -> None:
    """Run both listeners until cancelled."""

    async def login_handler(r, w):
        await LoginLink(state, login_upstream, recorder).handle(r, w)

    async def game_handler(r, w):
        link = GameLink(state, recorder)
        if on_game_link is not None:
            await on_game_link(link)
        await link.handle(r, w)

    login_server = await asyncio.start_server(login_handler, *login_listen)
    game_server = await asyncio.start_server(game_handler, *game_listen)
    log.info("listening: login on %s:%d, game on %s:%d", *login_listen, *game_listen)
    async with login_server, game_server:
        await asyncio.gather(login_server.serve_forever(), game_server.serve_forever())
