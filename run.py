#!/usr/bin/env python3
"""Entry point.

    python run.py sniff      # proxy only: prove the crypt works, capture traffic
    python run.py discover   # check the captured traffic against the opcode table
    python run.py run        # proxy + farming bot + control window
    python run.py run --no-gui   # same, headless (chat commands only)
    python run.py selftest   # crypt round-trips, no network needed

Bring-up order is deliberate: sniff first, discover second, run third. The farm
loop is only as good as the opcode table it reads, and `discover` is what turns
that table from an assumption into a measurement.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import yaml

from legacy.brain import Brain, BotConfig, SkillSpec
from legacy.discover import analyse
from legacy.proxy import GameLink, ProxyState, serve
from legacy.recorder import Recorder
from legacy.runtime import Runtime
from legacy.world import World

ROOT = Path(__file__).parent
DEFAULT_CONFIG = ROOT / "config.yaml"


def load_config(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"no config at {path} -- copy config.yaml and fill in the login host")
    with path.open(encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    host = cfg.get("login", {}).get("host", "")
    if not host or "CHANGE.ME" in host:
        sys.exit(
            f"set login.host in {path} to your server's login address first "
            f"(you'll find it in the client's system/l2.ini)"
        )
    return cfg


def build_bot_config(raw: dict) -> BotConfig:
    raw = dict(raw or {})
    skills = [SkillSpec(**s) for s in raw.pop("skills", []) or []]
    known = {f for f in BotConfig.__dataclass_fields__}
    unknown = set(raw) - known
    if unknown:
        logging.getLogger("l2bot").warning(
            "ignoring unknown bot config keys: %s", ", ".join(sorted(unknown))
        )
    return BotConfig(**{k: v for k, v in raw.items() if k in known}, skills=skills)


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)-12s %(message)s",
        datefmt="%H:%M:%S",
    )


async def run_proxy(cfg: dict, with_bot: bool, runtime: Runtime | None = None) -> None:
    log_cfg = cfg.get("log", {})
    recorder = Recorder(
        path=log_cfg.get("packets"),
        console=bool(log_cfg.get("console_packets")),
    )

    bind = cfg.get("upstream_bind") or {}
    state = ProxyState(
        game_listen_port=int(cfg["listen"]["game_port"]),
        bind_base=int(bind.get("base", 0)),
        bind_count=int(bind.get("count", 0)),
    )
    game_cfg = cfg.get("game") or {}
    if game_cfg.get("host"):
        state.game_upstream = (game_cfg["host"], int(game_cfg.get("port", 7777)))

    bot_cfg = runtime.bot if runtime is not None else build_bot_config(cfg.get("bot", {}))
    if runtime is not None:
        runtime.loop = asyncio.get_running_loop()
        runtime.state = state
    tasks: list[asyncio.Task] = []

    async def on_game_link(link: GameLink) -> None:
        world = World()
        if runtime is not None:
            runtime.world = world
            runtime.link = link
        if not with_bot:
            link.on_server_packet = _observer(world.feed_server)
            link.on_client_packet = _observer(world.feed_client)
            return
        brain = Brain(link, world, bot_cfg)
        if runtime is not None:
            runtime.brain = brain
        link.on_server_packet = brain.on_server_packet
        link.on_client_packet = brain.on_client_packet
        tasks.append(asyncio.create_task(brain.run()))

    try:
        await serve(
            state,
            login_upstream=(cfg["login"]["host"], int(cfg["login"]["port"])),
            login_listen=(cfg["listen"]["login_host"], int(cfg["listen"]["login_port"])),
            game_listen=(cfg["listen"]["game_host"], int(cfg["listen"]["game_port"])),
            recorder=recorder,
            on_game_link=on_game_link,
        )
    finally:
        for t in tasks:
            t.cancel()
        print("\n" + recorder.summary())
        recorder.close()


def run_with_gui(cfg: dict, config_path: Path) -> None:
    """Proxy on a background thread, Tk window on the main thread.

    Tkinter must own the main thread on Windows, so asyncio gets a daemon
    thread. The two only meet through Runtime.
    """
    import threading

    from legacy.gui import ControlWindow
    from legacy.runtime import RuntimeLogHandler

    runtime = Runtime(cfg, build_bot_config(cfg.get("bot", {})))
    logging.getLogger("l2bot").addHandler(RuntimeLogHandler(runtime))

    def worker() -> None:
        try:
            asyncio.run(run_proxy(cfg, with_bot=True, runtime=runtime))
        except Exception as exc:
            logging.getLogger("l2bot").error("proxy stopped: %r", exc)

    thread = threading.Thread(target=worker, name="proxy", daemon=True)
    thread.start()

    ControlWindow(runtime, config_path).run()


def _observer(fn):
    async def hook(body: bytes) -> bool:
        fn(body)
        return False

    return hook


def selftest() -> int:
    """Round-trip the ciphers. Catches transcription errors without a server."""
    import os

    from legacy.crypt import (
        GameCrypt,
        LoginCrypt,
        append_checksum,
        dec_xor_pass,
        enc_xor_pass,
        verify_checksum,
    )

    failures = []

    # Game XOR: encrypting on one link and decrypting on the other must round
    # trip, and the key must advance identically on both sides.
    seed = os.urandom(8)
    a, b = GameCrypt(seed), GameCrypt(seed)
    a.enabled = b.enabled = True
    for i in range(200):
        msg = os.urandom(1 + (i * 7) % 300)
        if b.decrypt(a.encrypt(msg)) != msg:
            failures.append(f"game crypt round-trip failed at packet {i}")
            break
    else:
        print("ok   game XOR round-trip over 200 packets (key stays in lockstep)")

    # Login checksum
    buf = bytearray(os.urandom(60) + b"\x00" * 4)
    append_checksum(buf)
    if not verify_checksum(bytes(buf)):
        failures.append("login checksum does not verify its own output")
    else:
        print("ok   login checksum append/verify")

    # XOR pass
    plain = bytearray(os.urandom(72))
    plain[-8:] = b"\x00" * 8
    original = bytes(plain)
    enc_xor_pass(plain, key=0x12345678, start=4)
    restored = dec_xor_pass(bytes(plain), start=4)
    if restored[4:-8] != original[4:-8]:
        failures.append("login XOR pass does not round-trip")
    else:
        print("ok   login XOR pass round-trip")

    # Blowfish layer
    lc = LoginCrypt()
    body = b"hello lineage"
    if lc.decrypt(lc.encrypt(body))[: len(body)] != body:
        failures.append("login blowfish round-trip failed")
    else:
        print("ok   login blowfish encrypt/decrypt")

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print("  -", f)
        return 1
    print("\nall crypt self-tests passed")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "sniff", "discover", "selftest"])
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--log", type=Path, default=None, help="capture file for `discover`")
    ap.add_argument("--no-gui", action="store_true", help="run headless; chat commands only")
    args = ap.parse_args()

    if args.command == "selftest":
        return selftest()

    if args.command == "discover":
        path = args.log
        if path is None:
            cfg = load_config(args.config)
            path = cfg.get("log", {}).get("packets") or "logs/session.jsonl"
        print(analyse(path))
        return 0

    cfg = load_config(args.config)
    setup_logging(cfg.get("log", {}).get("level", "INFO"))
    try:
        if args.command == "run" and not args.no_gui:
            run_with_gui(cfg, args.config)
        else:
            asyncio.run(run_proxy(cfg, with_bot=args.command == "run"))
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
