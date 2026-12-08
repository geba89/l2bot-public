# l2bot — install & run

The detailed guide. For an overview and the short version, see [README.md](README.md).

## What's in here

- `proxy/dllmain.c` → `proxy/build.bat` → `proxy/ddraw.dll`: the proxy that loads into the game.
  It's shipped as source; build it once with VS 2022 Build Tools.
- `install_proxy.py`: installs that proxy into the client, and can restore the original.
- `Project Helper.bat` (`run_web.py`): the browser console plus the farm brain. `run_farm.py` is the old Tk panel.
- `farm.yaml`: your character's settings (edited from the console's **Setup** page).
- `servers/<name>.yaml`: your server's co-pilot profile (start from `servers/example.yaml`).

## One-time setup (and after any full client reinstall)

The proxy survives typical client auto-updates (`ddraw.dll` is not in the updater manifests we've
seen), so you normally do this once. Redo it if you reinstall the client or the bot stops seeing the game.

**Manual:**
```
cd l2bot
python -m pip install -r requirements.txt
proxy\build.bat                    # -> proxy\ddraw.dll (needs VS 2022 Build Tools, C++ workload)
python install_proxy.py            # auto-detects the client, then remembers it in client_path.txt
python install_proxy.py status     # check it's installed
```

If it can't find the client automatically:
`python install_proxy.py --client "D:\Games\Lineage II" install`

**Portable zip (no Python needed on the target PC):** on a PC where the bot already works, run
`python tools/build_package.py`. It builds a zip with a portable Python, the DLL, and your geodata
and name tables if present. Add `--personal` to also pack *your* profiles, `farm*.yaml` and `.env`,
but only for moving to your own new PC, because it contains your API keys. Unzip it on the target
PC and double-click **`INSTALL.bat`**. It finds the game (or lets you pick the folder), installs the
proxy and makes Desktop shortcuts. Game in another folder later? Run **`Change game folder.bat`**.

## Every play session

1. Launch the game **through its own updater** if it has one, and log in.
2. Get your character **in-world**.
3. Start the bot: double-click `Project Helper.bat` (or `python run_web.py --create`).
4. Open http://127.0.0.1:8777. In **Setup**, set up your character (see below), then click **START**.

Actions (target / attack / loot) go through the proxy and work even if the game window isn't focused.

Useful flags for `run_web.py`:

| flag | effect |
|---|---|
| `--create` | the bot creates the shared-memory section itself (the normal case; the launchers pass it) |
| `--server <name>` | use `servers/<name>.yaml` (default `default`; `none` = built-in defaults) |
| `--dry` | log actions instead of sending them, a safe first run |
| `--headless` | no console window, no browser; everything goes to `logs/bot.log` |
| `--host 0.0.0.0` | reachable from other devices (see [Remote console](#remote-console)) |
| `--port 8778 --name second` | a second bot for a second game window |
| `--debug` | adds `/debug/*` endpoints that fake whispers / teleports / GMs for testing |

## Configuring for a character

The bot works with **any character**: it reads whoever is logged in. Only the config is
character-specific. In **Setup**:

- **Skills**: enter each skill's **id** as `#id:cooldown`, by role:
  - `attack`: your damage skills, e.g. `#1177:1.0` (cycled while fighting).
  - `debuff`: cast once per monster.
  - `self-buff`: recast on each skill's cooldown.
  - `heal`: cast when HP drops below "heal when HP <".
  - (F-keys still work, e.g. `F1:0.5`, but ids are crash-safe and need no window focus.)
- **mage (cast only)**: leave ON for a caster (never melee), OFF for a fighter.
- **farm range**: 0 = anywhere; e.g. `2000` = only farm within that radius of where you press
  START (your anchor). The panel shows your coordinates.
- **avoid raid & grand bosses**: ON by default; the bot never attacks any npc id in
  `raidbosses.txt`. Add your own ids in the **never-attack npc ids** field.
- Thresholds: sit MP %, heal HP %, flee HP %, give-up time, loot range, etc.

Click **Apply** for the running bot, **Save to file** to keep it for next time. Save named
snapshots per character with the profile buttons (stored in `profiles/`).

## Configuring for a server

Copy `servers/example.yaml` to `servers/default.yaml` (or `servers/<name>.yaml` and run with
`--server <name>`). Every key is documented in the file. The ones to set first:

- **`gm_patterns`**: regexes for how your server names its staff. A match on the radar or in a
  whisper pauses the bot and alerts you.
- **`friends`**: your friends / clan, who never trigger the "player nearby" alert.
- **`paranoia`**: `low` / `medium` / `high` timing caution.

Most of it can also be changed live from **Setup > Co-pilot** and **Setup > Alerts**, which write
back to the active profile file.

## Co-pilot: alerts, handover, whispers

The bot grinds; anything unusual (a GM name on the radar or in a whisper, a teleport, death)
**pauses it and hands over to you** with a loud alert in the panel (and on Telegram if
configured). Whispers wait ~25 s for your reply in the panel. Then, only if you enabled it,
Claude answers with one short casual line.

1. Copy `.env.example` to `.env`. Optionally fill in `ANTHROPIC_API_KEY` (whisper auto-replies,
   plus `chat_enabled: true` in the server profile) and `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`.
2. Set `gm_patterns`, `friends` and `paranoia` in your server profile (above).

**Too many alerts?** Go to Console > Setup > Alerts (or **Choose alerts** on the Alerts tab), then
click Apply. There's one switch per alert, one for Telegram as a whole, and a choice of which game
chat channels are sent. "Off" only means you aren't told: a GM still pauses the bot, and the log
still records it. The switches are saved in `servers/<name>.yaml` (`alerts_off`, `telegram_alerts`,
`chat_notify`) and reach every bot on the PC within a few seconds. Each GM, teleport, death or stuck
alert comes with a second "Bot paused" message; switch off **Bot paused** to get one instead of two.

After a real session, run `python tools/audit.py`. It prints reaction-time and kill-interval
histograms, and nothing should be flagged ROBOTIC.

## Remote console

Typical setup: the game runs in a VM (or on a gaming PC) and you watch from another machine.

> [!CAUTION]
> The console has **no login**. Anyone who can reach the port controls the bot. Only do this on a
> network you trust, and never forward the port to the internet.

1. Start headless and reachable:
   ```
   pythonw run_web.py --create --headless --host 0.0.0.0
   ```
   or add `"--host", "0.0.0.0"` to `ARGS` in `run_headless.pyw` and double-click it.
2. Open `http://<that-pc-ip>:8777/` from the other machine (`ipconfig` shows the IP). Click once
   anywhere in the page, then **enable notifications** when the strip offers it. Browsers only
   allow sound and notifications after a click.
3. Windows Firewall asks to "allow python on private networks" on the first start: accept, or add
   a rule: `netsh advfirewall firewall add rule name="l2bot panel" dir=in action=allow protocol=TCP localport=8777`.
4. To start with Windows: Task Scheduler → Create Task → trigger "At log on", action
   `C:\...\pythonw.exe` with arguments `"C:\path\to\l2bot\run_web.py" --create --headless --host 0.0.0.0`,
   "Start in" = the l2bot folder. The game must be in-world before the bot can attach. It exits if
   `L2.exe` isn't running, so you may prefer to start it after the client.

Test the chain without the game: `python run_web.py --create --debug`, then
`curl -X POST "http://localhost:8777/debug/whisper?sender=Bob&text=hi"` (a reply box appears and the
panel beeps) and `curl -X POST http://localhost:8777/debug/teleport` (the bot pauses).

## If something breaks

- **Bot says it can't open the shared frame / no world state**: the proxy isn't loaded. Run
  `python install_proxy.py status`. If it doesn't say "OUR PROXY", run `python install_proxy.py`,
  then relaunch the client.
- **Attached, but HP/target/radar stay empty or look like garbage**: your server most likely
  encrypts its game stream, which the DLL doesn't support yet (see README → Compatibility).
- **Windows Security deletes `ddraw.dll`**: it's a proxy DLL loaded into another process, which some
  scanners flag. Allow it under Protection history, or build it yourself from source and add the
  bot folder as an exclusion.
- **Client updated / reinstalled**: re-run `python install_proxy.py`.
- **Rebuild the proxy** (after editing `proxy/dllmain.c`): run `proxy\build.bat`, then
  `python install_proxy.py`.
- **Undo everything**: `python install_proxy.py restore` puts the real ddraw back.

## Notes / limits

- Cast rate is floored at ~1 s: the client crashes if driven to cast faster than a cast animation
  finishes. That's a client limit, not the bot.
- Stay at the PC. The co-pilot pauses on anything unusual and expects a human to take over.
- Follow your server's rules on automation.
