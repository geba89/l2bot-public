"""End-to-end test of the game link against a fake server.

This is the test that matters. The crypt self-test proves the algorithms round
trip; this proves the *plumbing* -- that the proxy decrypts what the server
sent, re-encrypts something the client can read, keeps both key states in
lockstep across an injected packet, and builds correct world state along the
way.

Run directly: ``python tests/test_flow.py``
"""

from __future__ import annotations

import asyncio
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from legacy.buffer import Writer
from legacy.crypt import GameCrypt
from legacy.opcodes import C, S
from legacy.packets import NPC_ID_OFFSET, SU_CUR_HP, SU_MAX_HP, build_action
from legacy.proxy import GameLink, ProxyState, frame, read_frame
from legacy.world import World

SEED = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77, 0x88])

MOB_OID = 0x20000001
MOB_NPC_ID = 20001
MOB_X, MOB_Y, MOB_Z = -71000, 258000, -3120


def make_key_packet() -> bytes:
    return b"\x00\x01" + SEED + struct.pack("<IIB", 1, 1, 1)


def make_npc_info() -> bytes:
    w = Writer().c(S.NPC_INFO)
    w.d(MOB_OID).d(MOB_NPC_ID + NPC_ID_OFFSET).d(1)
    w.d(MOB_X).d(MOB_Y).d(MOB_Z).d(16384)
    w.b(b"\x00" * 40)  # trailing fields the parser must not need
    return w.bytes()


def make_status_update(oid: int, cur: int, mx: int) -> bytes:
    return (
        Writer().c(S.STATUS_UPDATE).d(oid).d(2)
        .d(SU_CUR_HP).d(cur).d(SU_MAX_HP).d(mx).bytes()
    )


class FakeServer:
    """Speaks the server half of the handshake, then talks encrypted."""

    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.ready = asyncio.Event()
        self.port = 0

    async def start(self) -> None:
        self._srv = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._srv.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        crypt = GameCrypt(SEED)

        # Handshake: client's ProtocolVersion in the clear, our key in the clear.
        first = await read_frame(reader)
        self.received.append(first)
        writer.write(frame(make_key_packet()))
        await writer.drain()
        crypt.enabled = True

        writer.write(frame(crypt.encrypt(make_npc_info())))
        writer.write(frame(crypt.encrypt(make_status_update(MOB_OID, 400, 500))))
        await writer.drain()
        self.ready.set()

        while True:
            try:
                raw = await read_frame(reader)
            except (asyncio.IncompleteReadError, ConnectionResetError):
                return
            if raw is None:
                return
            self.received.append(crypt.decrypt(raw))


class FakeClient:
    def __init__(self, port: int) -> None:
        self.port = port
        self.received: list[bytes] = []

    async def run(self, hold: float) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        crypt = GameCrypt(SEED)

        writer.write(frame(Writer().c(C.PROTOCOL_VERSION).d(746).bytes()))
        await writer.drain()

        key_packet = await read_frame(reader)
        assert key_packet[0] == S.KEY_PACKET, "first server packet was not KeyPacket"
        assert key_packet[2:10] == SEED, "key seed did not survive the proxy"
        crypt.enabled = True

        deadline = asyncio.get_running_loop().time() + hold
        while asyncio.get_running_loop().time() < deadline:
            try:
                raw = await asyncio.wait_for(read_frame(reader), timeout=0.3)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                continue
            if raw is None:
                break
            self.received.append(crypt.decrypt(raw))
        writer.close()


async def main() -> int:
    server = FakeServer()
    await server.start()

    state = ProxyState()
    state.game_upstream = ("127.0.0.1", server.port)

    world = World()
    link = GameLink(state)
    injected = asyncio.Event()

    async def on_server(body: bytes) -> bool:
        world.feed_server(body)
        # Inject once, right after the mob spawns, to prove the key states stay
        # in lockstep even though the client never sees this packet.
        if body and body[0] == S.STATUS_UPDATE and not injected.is_set():
            injected.set()
            await link.send_to_server(build_action(MOB_OID, 0, 0, 0))
        return False

    async def on_client(body: bytes) -> bool:
        world.feed_client(body)
        return False

    link.on_server_packet = on_server
    link.on_client_packet = on_client

    proxy_srv = await asyncio.start_server(link.handle, "127.0.0.1", 0)
    proxy_port = proxy_srv.sockets[0].getsockname()[1]

    client = FakeClient(proxy_port)
    async with proxy_srv:
        await asyncio.wait_for(client.run(hold=1.5), timeout=10)

    # --- assertions -----------------------------------------------------

    failures: list[str] = []

    ops = [p[0] for p in client.received]
    if S.NPC_INFO not in ops:
        failures.append(f"client never received a decryptable NpcInfo (got ops {ops})")
    if S.STATUS_UPDATE not in ops:
        failures.append(f"client never received a decryptable StatusUpdate (got {ops})")

    mob = world.objects.get(MOB_OID)
    if mob is None:
        failures.append("world did not register the spawned monster")
    else:
        if (mob.npc_id, mob.x, mob.y, mob.z) != (MOB_NPC_ID, MOB_X, MOB_Y, MOB_Z):
            failures.append(f"monster decoded wrong: {mob}")
        if (mob.cur_hp, mob.max_hp) != (400, 500):
            failures.append(f"StatusUpdate not applied: hp={mob.cur_hp}/{mob.max_hp}")
        if not mob.attackable:
            failures.append("monster should be attackable")

    server_ops = [p[0] for p in server.received if p]
    if C.ACTION not in server_ops:
        failures.append(f"injected Action never reached the server (got {server_ops})")
    if C.ACTION in [p[0] for p in client.received]:
        failures.append("client saw the injected packet -- it must not")

    # The strongest signal: the client decrypted every packet after an
    # injection happened mid-stream. If key states had drifted, these would be
    # garbage rather than valid opcodes.
    if any(p and p[0] not in (S.NPC_INFO, S.STATUS_UPDATE) for p in client.received):
        failures.append(f"client got unexpected/corrupt packets: {[p[:4].hex() for p in client.received]}")

    if failures:
        print("FAILURES:")
        for f in failures:
            print("  -", f)
        return 1

    print("ok   handshake forwarded, key seed intact")
    print("ok   server->client packets decrypt correctly through the proxy")
    print("ok   NpcInfo + StatusUpdate parsed into world state")
    print("ok   injected packet reached the server and was hidden from the client")
    print("ok   key state stayed in lockstep across the injection")
    print("\nend-to-end flow test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
