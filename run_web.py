"""Launch the L2 Farm Console (browser UI) instead of the Tk panel.

Same brain, same shared frame, same farm.yaml as run_farm.py -- only the front-end differs. The
FarmBrain ticks in a background thread; a local HTTP server (l2bot.webserver) serves the console
and exposes live state. The co-pilot layer (l2bot.copilot) sits between the frame and the brain:
pause switch, anomaly alerts, whisper handover, human-shaped timing, session log.

Run:  python run_web.py --create                (the usual way: we create/hold the shared section ourselves)
      python run_web.py                         (attach to a section another host process created)
      python run_web.py --create --dry          (log actions instead of sending them)
      pythonw run_web.py --create --headless    (no console window, no browser; log to logs/bot.log)
      python run_web.py --create --debug        (+ /debug/* endpoints to fake whispers / teleports)

The panel binds 127.0.0.1 by default: only this PC can open it. The console has NO login, so
anyone who can reach the port controls the bot. To drive it from another device (e.g. a game in
a VM, the panel on the host) pass --host 0.0.0.0 on a trusted network only, never the internet.
"""

from __future__ import annotations

import argparse
import logging
import threading
import webbrowser
from pathlib import Path

from l2bot.farmbrain import FarmBrain
from l2bot.shareframe import open_frame
from l2bot.summon import SummonController
from l2bot.webserver import BotWebServer
from l2bot.config_io import DryFrame, load_config, save_config

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("l2bot.run")


def setup_logging(headless: bool, name: str = "") -> None:
    """Console at INFO (unless headless: under pythonw there is no console and a print to a
    closed stdout can kill the process) and everything (DEBUG) to logs/bot.log, rotated.
    A named instance (second client) logs to logs/bot-<name>.log."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
    if not headless:
        ch = logging.StreamHandler()
        ch.setLevel(logging.INFO)
        ch.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S"))
        root.addHandler(ch)
    try:
        from logging.handlers import RotatingFileHandler
        (ROOT / "logs").mkdir(exist_ok=True)
        fh = RotatingFileHandler(ROOT / "logs" / (f"bot-{name}.log" if name else "bot.log"), maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception as e:                      # a log file must never stop the bot
        logging.getLogger("l2bot").warning("file log unavailable: %s", e)


def say(msg: str, headless: bool, level: int = logging.INFO) -> None:
    """print() for a human at the console; the log file otherwise (never print under pythonw:
    stdout is closed there and a print can kill the process)."""
    if headless:
        log.log(level, msg)
    else:
        print(msg)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry", action="store_true", help="log actions instead of sending them")
    ap.add_argument("--create", action="store_true",
                    help="create + hold the shared section ourselves (no separate host process)")
    ap.add_argument("--port", type=int, default=8777)
    # loopback by default: the console has no login, so reachable == in control
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default 127.0.0.1 = this PC only; 0.0.0.0 = reachable from your LAN, no login!)")
    ap.add_argument("--browser", action="store_true", help="open the console in the browser on start (off by default: open the printed URL yourself)")
    ap.add_argument("--no-browser", action="store_true", help="(kept for old launchers; the browser is not opened unless --browser)")
    ap.add_argument("--headless", action="store_true",
                    help="no console output and no browser (for pythonw / Task Scheduler); implies --no-browser")
    ap.add_argument("--server", default="default",
                    help="co-pilot server profile: servers/<name>.yaml (default: servers/default.yaml; "
                         "'none' = built-in defaults). Start from servers/example.yaml")
    ap.add_argument("--no-copilot", action="store_true", help="run the plain brain without the co-pilot layer")
    ap.add_argument("--debug", action="store_true", help="expose /debug/* endpoints (fake whisper / teleport / GM)")
    # TWO CLIENTS: one bot per game window. --client 2 attaches to the second L2.exe (by start
    # order); --name gives this bot its own config (farm-<name>.yaml), log, session folder and
    # active-profile marker, so the two never overwrite each other. --port must differ too.
    ap.add_argument("--client", type=int, default=0, help="attach to the Nth running L2.exe (1 = first started); 0 = any")
    ap.add_argument("--pid", type=int, default=0, help="attach to this exact L2.exe process id")
    ap.add_argument("--char", default="", help="attach to the client whose character has this name")
    ap.add_argument("--name", default="", help="instance name: farm-<name>.yaml, logs/bot-<name>.log, sessions/<name>/")
    ap.add_argument("--auto", action="store_true",
                    help="(start_all.py) attach, read the character, and take ITS instance name + port from "
                         "instances.json -- the same settings and console port as last time")
    args = ap.parse_args()
    headless = args.headless
    real = None
    if args.auto:
        # the character decides the instance, so attach BEFORE the log / settings files are chosen
        import time as _t
        from l2bot import instances
        from l2bot.shareframe import _name_of
        try:
            real = open_frame(create=args.create, pid=args.pid, client=args.client, char=args.char)
        except Exception as e:
            setup_logging(headless, "")
            say(f"cannot open the shared frame: {e}", headless, logging.ERROR)
            return 1
        char = _name_of(real)
        while not char:                             # at the login / character screen: wait for the world
            _t.sleep(2.0)
            char = _name_of(real)
        try:
            args.name, args.port = instances.resolve(char)
        except RuntimeError as e:
            setup_logging(headless, "")
            say(f"{char}: {e}", headless, logging.ERROR)
            return 1
    name = "".join(ch for ch in args.name if ch.isalnum() or ch in "-_")[:24]
    setup_logging(headless, name)
    if args.auto:
        say(f"{_name_of(real)} -> instance '{name or 'default'}', console port {args.port}", headless)
    if name:
        import l2bot.config_io as _cio
        _cio.CFG_PATH = ROOT / f"farm-{name}.yaml"
        if not _cio.CFG_PATH.exists() and (ROOT / "farm.yaml").exists():
            _cio.CFG_PATH.write_text((ROOT / "farm.yaml").read_text(encoding="utf-8"), encoding="utf-8")
            say(f"created farm-{name}.yaml from farm.yaml -- tune it for this character in Setup", headless)

    try:
        if real is None:
            real = open_frame(create=args.create, pid=args.pid, client=args.client, char=args.char)
        say(f"attached to L2.exe pid {real.pid}" + (f" as '{name}'" if name else ""), headless)
    except Exception as e:
        say(f"cannot open the shared frame: {e}", headless, logging.ERROR)
        return 1
    frame = DryFrame(real) if args.dry else real
    cfg = load_config()
    brain = FarmBrain(frame, cfg)
    # same SEPARATE summon controller wiring as the Tk entry point
    brain.summon = SummonController(frame, cfg.summon_cfg,
                                    log=logging.getLogger("l2bot.summon").info,
                                    debug=logging.getLogger("l2bot.summon").debug)
    from l2bot.party import PartyController
    brain.party = PartyController(frame, cfg.party_cfg, brain=brain, log=logging.getLogger("l2bot.party").info)
    # the companion link: the other bots on this machine tell us their character's HP/MP/buffs, so
    # the support works (and protect / wait-for-recharge work) WITHOUT a party
    from l2bot.companion import CompanionLink
    brain.party.link = CompanionLink(own_port=args.port).start()

    copilot = None
    if not args.no_copilot:
        from l2bot.copilot.layer import CopilotLayer
        from l2bot.copilot.profile import load_profile, SERVERS_DIR
        try:
            profile = load_profile(None if args.server.lower() == "none" else args.server)
        except FileNotFoundError as e:
            # A fresh checkout has no servers/default.yaml yet: that is normal, not a problem. The
            # built-ins are named "default", so console edits create servers/default.yaml.
            if args.server == "default":
                log.info("no %s/default.yaml yet -- built-in co-pilot defaults (paranoia high); "
                         "copy %s/example.yaml to default.yaml or edit in Setup > Co-pilot",
                         SERVERS_DIR.name, SERVERS_DIR.name)
            else:
                log.warning("%s -- using built-in co-pilot defaults (paranoia high). Start from %s/example.yaml",
                            e, SERVERS_DIR.name)
            profile = load_profile(None)
        copilot = CopilotLayer(frame, profile, sessions_dir=(ROOT / "sessions" / name) if name else None)
        brain.copilot = copilot

    # brain loops in the background; the web server reads its state on demand
    threading.Thread(target=brain.run, daemon=True, name="brain").start()

    import l2bot.config_io as _cio2
    server = BotWebServer(brain, host=args.host, port=args.port, save_cb=save_config, load_cb=load_config,
                          cfg_path=_cio2.CFG_PATH, profiles_dir=ROOT / "profiles", copilot=copilot, debug=args.debug,
                          instance=name)
    try:
        server.start()
    except OSError as e:
        say(f"cannot bind {args.host}:{args.port}: {e}", headless, logging.ERROR)
        return 1
    urls = [server.url] + server.lan_urls()
    say("\n  Project Helper -> " + "\n                    ".join(urls) + "\n", headless)
    if copilot is not None:
        say(f"  co-pilot: profile {copilot.profile.name}, paranoia {copilot.profile.paranoia}, "
            f"session log {copilot.log.path.name}", headless)
        if args.debug:
            say("  debug endpoints ON: POST /debug/whisper?sender=X&text=Y, /debug/teleport, /debug/gm", headless)
    if args.browser and not args.no_browser and not headless:   # opt-in since 2026-09-12
        try:
            webbrowser.open(server.url)
        except Exception:
            pass

    # keep the main thread alive; Ctrl+C stops everything (daemon threads exit with us)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        say("\nstopping.", headless)
    finally:
        if copilot is not None:
            copilot.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
