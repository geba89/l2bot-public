# Legacy: the network-proxy bot (`run.py`)

> **Not the active bot.** This is the project's first design: a standalone asyncio MITM proxy
> that decrypts the login and game protocols itself. The bot people run today is `run_web.py`
> with the in-client `ddraw.dll` proxy -- see the main [README](../README.md). This code and
> its notes are kept because the protocol work (login crypt, `l2.ini` format, opcode
> discovery) is still useful reference.

Sits between your game client and the server, decrypts both protocols, keeps a
live picture of the world from the packet stream, and injects its own packets
to farm.

```
L2 client  <-->  [ l2bot proxy ]  <-->  real server
                       |
                 world state: monsters, HP/MP, loot, position
                       |
                 farm loop: target -> approach -> kill -> loot
```

Because it reads the protocol rather than the screen, it knows exact HP values,
every monster's id and coordinates, and what dropped — no pixel matching, no
memory offsets that break when the server patches the client.

## Status

| Layer | State |
|---|---|
| Login crypt (Blowfish + XOR pass + checksum) | implemented, round-trips in `selftest` |
| Game crypt (rolling XOR) | implemented, verified end-to-end in `tests/test_flow.py` |
| Proxy plumbing, ServerList rewrite, packet injection | implemented and tested against a fake server |
| World state (monsters, items, players, own HP/MP/position) | implemented |
| Farm loop, chat control, consumables, safety rules | implemented |
| **Opcode table** | **stock-Interlude defaults — verify against your server with `discover`** |

The one thing not yet confirmed against a real server is the opcode table.
Everything else is tested. See [Bring-up](#bring-up) — step 3 exists precisely
to turn those defaults into measurements.

## Install

```powershell
pip install -r requirements.txt
python run.py selftest        # no network needed
python tests\test_flow.py     # full proxy pipeline against a fake server
```

## Point the client at the proxy

The client learns the game server's address from the login server, so the proxy
intercepts the login connection too and rewrites the address in `ServerList` to
point back at itself. You only need to redirect the login host.

This client connects to a **raw IP** (`203.0.113.10`) baked into
`system/l2.ini`, so a hosts-file entry does nothing — there is no name to
override.

The address lives in `system/l2.ini`, encrypted as `Lineage2Ver413`. The format
has three details that all have to be right, and each one fails silently rather
than loudly:

* **Block layout.** Each 128-byte block stores its chunk length at offset 3,
  and the chunk is **right-aligned to a 4-byte boundary** — it ends at the end
  of the block, starting at `128 - align4(len)`. For a full 124-byte chunk
  that is offset 4, so every full block decodes correctly even if you assume
  the data follows the length byte. Only the final short block differs. Get it
  wrong and just the tail of the config is corrupt.
* **Truncated inflate.** A short compressed stream does not raise — zlib runs
  off the end emitting plausible repeating garbage. The 4-byte prefix is the
  true uncompressed length; check `decompressobj().eof` as well.
* **CRC32 trailer.** 20 bytes at the end, holding CRC32 at offset 12 of
  everything before it, *including the header*. Every Ver413 file the client
  ships has one.

`tools/client_ini.py` reads and rewrites all of that:

```powershell
python tools\client_ini.py selftest              # prove the encoder, change nothing
python tools\client_ini.py show                  # current settings
python tools\client_ini.py patch --host 127.0.0.1
python tools\client_ini.py restore               # undo, byte-for-byte
```

Neither key is secret. The client has to decrypt the file itself, so the
modulus sits in `L2.exe` as a plain hex string and is read from there rather
than hardcoded. The matching public exponent — the half needed to *write* a
file the client accepts — is l2encdec's published default, and is used only
when the client's modulus matches that key pair; otherwise `patch` refuses
rather than writing a file the client cannot read.

`selftest` is the guard worth running first. It checks the modulus matches,
confirms the Ver111 encoder reproduces one of the client's own shipped files
byte-for-byte, and round-trips a patched Ver413 file back to identical text —
all without modifying anything. `patch` then re-reads what it wrote and
compares before declaring success.

Two dead ends worth recording, so nobody retries them:

* **Plain text is rejected by the client.** It parses nothing and dies before
  connecting, which looks like a "files are corrupted" error. `Ver111` is
  supported by the tool but is not what this client expects for `l2.ini`.
* **Packet-level redirect via WinDivert does not work on current Windows.**
  `tools/redirect.py` is complete and its filter is valid, but the WinDivert
  driver is on Microsoft's vulnerable-driver blocklist, so Code Integrity
  refuses to load it (`ERROR_DRIVER_BLOCKED`) no matter how elevated the
  prompt. Every published build is the same signed binary, so there is no
  newer version to switch to. It is kept for machines where that blocklist is
  not in force.

A hosts-file entry does nothing here either — the client dials a raw IP, so
there is no name to override.

`config.yaml` carries the real address so the proxy knows where to forward:

```yaml
login: {host: 203.0.113.10, port: 2106}
game:  {host: 203.0.113.10, port: 7777}
```

The launcher never overwrites an existing `.ini` (its own source says so) and
does no integrity check on them, so a patched file survives. Running `L2.exe`
directly bypasses the launcher entirely.

## Bring-up

Do these in order. Each step de-risks the next.

**1. Prove the crypt works.**

```powershell
python run.py sniff
```

Log in and stand around. You want to see:

```
login: Init decoded (xor_start=4), session blowfish key a1b2...
login: game server discovered at 12.34.56.78:7777
login: rewrote 1 server entry to 127.0.0.1:7777
game: XOR key established, seed 1122...
```

If you reach the character screen and can walk around, the whole crypt stack is
correct. Play for a minute or two — kill something, pick up a drop — so the
capture contains every packet the bot cares about.

**2. Verify the opcode table.**

```powershell
python run.py discover
```

This replays `logs/session.jsonl` and checks whether each packet decodes to
something *plausible* under the meaning assigned to it — coordinates inside the
world bounds, npc ids in range, HP not exceeding max HP:

```
dir    op     assumed            seen      ok  verdict
S->C   0x16   NpcInfo            1843    1843  CONFIRMED
S->C   0x0E   StatusUpdate        412     412  CONFIRMED
S->C   0x48   MagicSkillUse         0       0  NOT SEEN ... *
```

`CONFIRMED` means the bot can trust it. `WRONG` means fix the value in
`legacy/opcodes.py` — the "unmapped traffic" table at the bottom lists busy
opcodes we have no meaning for, which is where the real one usually is.

**3. Run it.**

```powershell
python run.py run            # opens the control window
python run.py run --no-gui   # headless, chat commands only
```

### The control window

```
● game link up      Tester  lv 42                              FIGHT
HP ████████░░  812/1040
MP █████░░░░░  210/400
CP ██████████  300/300
(-71234, 258110, -3120)   target: Orc Archer   objects: 23

[ START ]  [ Set Home Here ]  radius [1500]   home (-71234, 258110)

 nearby                          settings
 type   id      name     dist    kill npc ids  [20001, 20002]
 mob    20001   Orc...    340    HP potion id  [1060] below [55]%
 loot   57      Adena     120    flee below HP [25]%
 mob    20002   Orc...    780    skills (id, cooldown, mp)
```

The window runs on the main thread and polls state every 250 ms; the proxy runs
on a background thread. It only ever reads world state and writes `BotConfig`
fields, so there is nothing to synchronise — anything that sends a packet is
handed to the proxy's event loop instead.

**Set Home Here** captures your live position, so you never have to look
coordinates up. **Apply settings** pushes the panel into the running bot
immediately; **Save config** also writes it back to `config.yaml`. Bad input is
reported in a dialog and the previous value is kept rather than silently
zeroed.

### Chat commands

Everything also works from in-game chat, which is handier mid-fight. The bot
starts **paused**. Walk to your spot and type in any chat channel:

| Command | Effect |
|---|---|
| `.home 1500` | Anchor the farm zone here, radius 1500 |
| `.bot on` | Start farming |
| `.stop` | Stop |
| `.status` | State, HP, position, what it can see |
| `.help` | This list |

These messages are swallowed by the proxy — they never reach the server, so
nobody sees you typing them.

## Configuration

Everything lives in `config.yaml`. The parts worth attention:

```yaml
bot:
  npc_ids: []              # empty = anything attackable; else a whitelist
  radius: 1500             # stay within this of .home

  skills:                  # tried top to bottom each tick
    - {id: 3,  cooldown: 12, mp_cost: 20}
    - {id: 16, cooldown: 25, mp_cost: 30, min_target_hp: 0.4}

  hp_potion_item_id: 1060  # item template id; object id is found automatically
  hp_potion_at: 0.55

  flee_at_hp: 0.25         # break off and walk home
  stop_if_player_within: 0 # e.g. 900 to halt when anyone approaches
  jitter: 0.35             # +/-35% randomness on every delay
```

Consumables are configured by *template* id (1060 = Lesser Healing Potion), not
inventory object id. The bot locates the object id itself by scanning
`ItemList`/`InventoryUpdate` for the template id and taking the dword in front
of it — that field ordering is fixed even where the rest of the record varies.

## How it's put together

```
run.py                 CLI: sniff / discover / run / selftest
config.yaml
legacy/
  crypt.py             Blowfish + XOR pass (login), rolling XOR (game)
  buffer.py            little-endian reader/writer, UTF-16LE strings
  proxy.py             asyncio MITM, ServerList rewrite, injection API
  opcodes.py           the opcode tables
  packets.py           parsers (prefix-only) and builders
  world.py             accumulated world state
  brain.py             farm state machine + chat control
  gui.py               Tk control window
  runtime.py           the thread boundary between proxy and GUI
  discover.py          opcode verification from a capture
  recorder.py          JSONL + console packet log
tools/client_ini.py    decrypt / repoint / restore the client's l2.ini
tests/test_flow.py     end-to-end against a fake server
tests/test_gui.py      control window smoke test
```

Three design decisions worth knowing:

**Login is forwarded as ciphertext; game is fully re-encrypted.** Blowfish/ECB
is stateless, so login packets we do not modify pass through untouched and only
`ServerList` gets rewritten. The game cipher's key advances by the length of
every packet, so there is no such thing as passing one through — each side's key
state has to be driven independently. That is exactly what makes injection
possible: the client never sees the packets the bot adds.

**Parsers read only the prefix they need.** Private servers append fields to
packets like `UserInfo` and `NpcInfo`; nobody reorders the head. Decoding a
32-byte prefix of a 400-byte packet is far more robust than decoding all of it,
and an unknown trailing field can never break the farm loop.

**HP comes from `StatusUpdate`, not `UserInfo`.** `UserInfo`'s HP sits past a
variable-length name string in a region whose layout varies between builds, so
it is parsed best-effort and sanity-checked (`trustworthy`). `StatusUpdate` is a
flat attribute-id/value list that cannot drift, and it is what actually fires
during combat.

## Troubleshooting

**`could not decode login Init packet`** — the server uses a custom login crypt
or isn't Interlude. The error prints what it tried; the game protocol may still
be standard, in which case set `game.host`/`game.port` explicitly and let the
client log in without the login proxy.

**`ServerList ... layout differs from stock Interlude, not rewriting`** — the
client will connect straight past the bot. Set `game.host`/`game.port` manually
to the address in the warning.

**Client connects but nothing decrypts after the handshake** — almost always the
game server rejected the protocol version. Look for `server rejected the
protocol version` in the log.

**Bot does nothing after `.bot on`** — run `.status`. `monsters=0` means either
targeting filters exclude everything (`npc_ids`, `radius`) or `NpcInfo` is on a
different opcode; `discover` distinguishes the two. `position_known=False` means
`ValidatePosition` (client opcode `0x48`) is wrong on this server.
