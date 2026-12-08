# l2bot

A farm bot for **Lineage II Interlude** private servers, driven from a browser console.

A small proxy DLL loads into the game client, reads the packet stream and publishes the game world
(your vitals, target, nearby monsters/players/items, buffs, skills, party) into shared memory. A
Python "brain" reads that picture, makes one decision per tick, and sends actions back through the
same channel. Everything is configured and watched from a local web page.

```
 L2.exe ── ddraw.dll proxy ──► shared memory ──► Python brain (run_web.py) ──► http://127.0.0.1:8777
   ▲                                                    │
   └────────────── target / attack / skill / loot ◄─────┘
```

> [!WARNING]
> **Check your server's rules before using this.** Most servers forbid automation, and using a bot
> where it is not allowed can get your account banned. Use it only on servers that permit it, and
> at your own risk. The bot loads a DLL into the game client, which some antivirus tools flag.
> This project is not affiliated with or endorsed by NCSoft or any server.

## Features

- **Farm loop**: picks targets (geodata-aware, raid bosses and chests skipped), approaches, runs
  your skill rotation and debuffs, melee, spoil + sweep, loot, rest/sit, potions, buffs, toggles,
  emergency items, patrol routes and avoid-areas you draw on a map.
- **Summons and pets**: resummon, heal, recharge, pet skills and buffs.
- **Party / duo play**: a support bot that buffs, heals, recharges and resurrects its farmer, with
  or without a real party. One-click duo and team setups.
- **Assist mode**: you play; the bot only fills the gaps (potions, cures, sweep, loot, buffs).
- **Several clients at once**: one bot per game window, all on one team page.
- **Co-pilot layer**: anything unusual (a GM on the radar or in a whisper, a teleport, death,
  getting stuck) **pauses the bot and alerts you** in the panel and optionally on Telegram.
  Whispers wait for your reply; Claude can optionally write a short one if you don't answer.
- **Human-like timing**: varied delays, not-always-nearest targets, optional breaks, plus a
  session audit (`tools/audit.py`) that flags robotic patterns.

## Compatibility

| | |
|---|---|
| Game | Lineage II **Interlude** (C6) client |
| OS | **Windows 10/11** (the bot and the DLL are Windows-only) |
| Server game traffic | **Unencrypted** game stream: supported (tested on MythicLand) |
| | Standard Interlude GameCrypt: **not supported yet** (see [Contributing](#contributing)) |
| Opcodes | Stock Interlude. Servers that changed them need remapping |

**How to tell if your server works:** follow the quick start. If the console shows your character's
HP/MP, your target and nearby monsters, you're good. If it attaches but stays empty or shows nonsense,
your server most likely encrypts its game traffic.

## Requirements

- Windows 10 or 11 with your server's Interlude client installed.
- [Python](https://www.python.org/downloads/) **3.10 or newer** (tick *"Add python.exe to PATH"*).
- [Visual Studio 2022 Build Tools](https://visualstudio.microsoft.com/visual-cpp-build-tools/)
  with the *Desktop development with C++* workload, to build the DLL. It is shipped as source only.

## Quick start

```powershell
git clone https://github.com/geba89/l2bot-public.git
cd l2bot-public
python -m pip install -r requirements.txt

# 1. build the proxy DLL -> proxy\ddraw.dll
proxy\build.bat

# 2. close the game, then install the DLL into the client (it finds the client and remembers it)
python install_proxy.py
python install_proxy.py status          # should say "OUR PROXY"
#    not found?  python install_proxy.py --client "D:\Games\Lineage II" install

# 3. describe your server (GM name patterns, friends, alerts...)
copy servers\example.yaml servers\default.yaml
notepad servers\default.yaml
```

Then, every session:

1. Start the game and get your character **standing in the world**.
2. Double-click **`Project Helper.bat`** (or run `python run_web.py --create`).
3. Open **http://127.0.0.1:8777**, go to **Setup**, enter your skills and potions, **Save**.
4. Press **START**.

To undo everything: `python install_proxy.py restore` (or `Uninstall (restore game).bat`) puts the
original `ddraw.dll` back.

More detail, including every setting, remote control and troubleshooting, is in [HOWTO.md](HOWTO.md).

## Configuration

Everything lives in four places. The first three are gitignored, so updates never overwrite them.

| What | Where | How |
|---|---|---|
| **Your character**: skills, potions, loot, ranges, rotation | `farm.yaml` | The console's **Setup** page (template: `farm.example.yaml`). Snapshots per character in `profiles/` |
| **Your server**: GM name patterns, friends, alert rules, timing caution | `servers/<name>.yaml` | Copy `servers/example.yaml` (every key is documented there), run with `--server <name>`. Default: `servers/default.yaml` |
| **Secrets**: API keys | `.env` | Copy `.env.example`. Both keys are optional |
| **Never-attack lists** | `raidbosses.txt`, `chests.txt` | Plain npc-id lists (stock Interlude ids); add your own |

`servers/bot-allowed.yaml` is a ready preset for servers that explicitly allow bots: low caution,
no player-nearby alerts, auto-replies on.

### Optional data

- **Monster / item names.** Without them the console shows numeric ids. `tools/decode_names.py`
  turns the client's `npcname-e.dat` / `itemname-e.dat` into `names/*.json`, but it needs a
  `.dat` decrypt toolkit (see the script's docstring). Name tables are client data and stay out of git.
- **Geodata** for wall-aware pathing: put your server pack's L2J geodata at `game files/Geodata.zip`
  (or set `geodata_source` in `farm.yaml`). Without it the bot still works, it just can't see walls.
- **Telegram alerts**: create a bot with @BotFather, get your chat id from @userinfobot, put both in `.env`.
- **Whisper auto-replies**: set `ANTHROPIC_API_KEY` in `.env` and `chat_enabled: true` in your server
  profile. You always get the first chance to answer from the panel.

## Several characters

- `Project Helper 2.bat` runs a second bot on port 8778 for a second game window.
- `start_all.bat` starts one bot per running `L2.exe`. All bots share one page:
  **http://127.0.0.1:8777/team.html**.

## Security notes

- **The console has no login.** Anyone who can reach its port controls the bot. It listens on
  `127.0.0.1` (this PC only) by default. `--host 0.0.0.0` makes it reachable from your network, for
  example to watch a bot in a VM from the host. Only do that on a network you trust, and never
  forward the port to the internet.
- API keys are write-only in the console: they're saved to `.env` and never sent back to the browser.
- `tools/build_package.py` (a portable install zip) leaves out your settings and `.env` unless you
  pass `--personal`. Never share a `--personal` zip.

## Contributing

Issues and pull requests are welcome. The biggest open items:

- **Standard GameCrypt support** in the DLL, so servers that encrypt their game stream work.
- A self-contained `.dat` name decoder (`tools/decode_names.py` currently needs an external toolkit).
- Opcode remapping for servers that changed them.

Start with [`CLAUDE.md`](CLAUDE.md) (a map of the code) and [`docs/FLOW.md`](docs/FLOW.md) (the order
of everything inside one tick). The tests need Windows:

```powershell
python tests\scenarios\run_all.py
python -m pytest tests
```

[`legacy/`](legacy/README.md) holds the project's first design, a standalone network proxy with its
own login/game crypt (`run.py`). It's kept as protocol reference.

## Credits

- Game data in `l2bot/data/*.json` and the craft planner comes from the [L2J](https://www.l2jserver.com/)
  Orion datapack. `raidbosses.txt` / `chests.txt` list stock Interlude npc ids from an L2J database.
- `tools/client_ini.py` uses the public key pair published with l2encdec.

## License

[MIT](LICENSE). Lineage II is a trademark of NCSoft Corporation. This project is not affiliated with NCSoft.
