# l2bot — contributor notes for AI coding assistants

A Lineage II **Interlude** farm bot. A small proxy DLL (`proxy/dllmain.c`, built as `ddraw.dll`)
loads into the game client, parses the packet stream and publishes the world into a shared-memory
section. A Python "brain" reads that section, decides one action per tick, and writes commands back.
A browser console (`run_web.py` → `l2bot/webserver.py` + `webui/`) drives it.

Read `README.md` for setup and `docs/FLOW.md` for the order of everything inside one tick.

## Map

| path | role |
|---|---|
| `proxy/dllmain.c`, `proxy/*.h` | the in-client proxy (C, MSVC x86), built by `proxy/build.bat` |
| `install_proxy.py` | finds the client, installs/restores `ddraw.dll` |
| `l2bot/shareframe.py` | the ONLY code that reads/writes the game (shared memory) |
| `l2bot/farmbrain.py` | the tick ladder and every farm feature |
| `l2bot/summon.py`, `party.py`, `companion.py`, `duo.py`, `team.py` | pets, party support, multi-client |
| `l2bot/copilot/` | pause switch, alerts (panel + Telegram), whisper handover, humanized timing, session log |
| `l2bot/webserver.py`, `webui/` | stdlib HTTP console; it flips switches and config, it never decides a fight |
| `servers/*.yaml` | per-server co-pilot profile (`--server <name>`); `example.yaml` documents every key |
| `farm.example.yaml` | per-character farm template (copied to the gitignored `farm.yaml`) |
| `legacy/` | the original network-proxy bot (`run.py`); kept for reference, not the active path |
| `tools/` | probes, data generators, packaging |

## Rules

- **Windows only at runtime.** `l2bot/shareframe.py` uses `ctypes.WinDLL` at import, so the tests
  only run on Windows: `python tests/scenarios/run_all.py` and `python -m pytest tests`.
- **One decision per tick.** A step that acts returns; ordering lives in `FarmBrain.tick()`.
- **The web server never acts on the game** except through brain/config switches.
- **Never commit game data or secrets.** `game files/`, `names/`, `.env`, `farm.yaml`, `logs/`,
  `sessions/`, `profiles/` and compiled DLLs are gitignored on purpose -- client/server data is
  copyrighted, and the DLL ships as source.
- **Don't write into a user's game folder without backing up first.** `install_proxy.py` keeps the
  original `ddraw.dll` and `restore` puts it back; `tools/client_ini.py` round-trips before patching.
- **Comments explain why.** The codebase documents decisions and dead ends inline; keep doing that.
- **The supported DLL build is `MYTHIC_NO_CRYPT`** (servers with an unencrypted game stream). The
  code outside that flag belongs to a different client build with its own overlay; it is not a
  generic "encrypted server" mode. Adding stock GameCrypt support is open work.
- Opcodes are stock Interlude. Servers that differ need `run.py discover` (legacy) or the DLL's
  packet log to remap them.
