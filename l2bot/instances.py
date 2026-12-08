"""instances.py -- which character runs as which bot instance (settings file, logs, console port).

start_all.py starts one bot per running L2.exe; each bot (run_web.py --auto) attaches to its client,
reads the character's name, and looks it up here. A character seen before gets the SAME instance
name and port as last time -- its farm(-<name>).yaml, logs/bot(-<name>).log, sessions/<name>/ and its
bookmark http://127.0.0.1:<port>/ keep working whichever client window it is in today. A new
character gets its own name and the first free port.

Stored in instances.json next to farm.yaml (personal, gitignored):
    {"heal": {"name": "", "port": 8777}, "dwarf": {"name": "second", "port": 8778}}
name "" is the default instance (farm.yaml, logs/bot.log).
"""
from __future__ import annotations

import json
import socket
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE = ROOT / "instances.json"
PORTS = range(8777, 8791)          # the same range the Team page probes


def load(path: Path = FILE) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return {str(k).lower(): v for k, v in d.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        return {}


def save(data: dict, path: Path = FILE) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def port_free(port: int, host: str = "0.0.0.0") -> bool:
    """Can a console bind this port right now? (another bot holding it = no)"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def safe_name(char: str) -> str:
    return "".join(ch for ch in char if ch.isalnum() or ch in "-_")[:24].lower() or "bot"


def resolve(char: str, path: Path = FILE, free=port_free) -> tuple[str, int]:
    """(instance name, console port) for this character -- remembered, or assigned and saved."""
    data = load(path)
    key = char.strip().lower()
    used_names = {v.get("name", "") for k, v in data.items() if k != key}
    used_ports = {int(v.get("port", 0)) for k, v in data.items() if k != key}
    cur = data.get(key)
    if cur is not None:
        name, port = str(cur.get("name", "")), int(cur.get("port", 0))
        if port in PORTS and free(port):
            return name, port
        # its port is taken (a bot started by hand, another program): the next free one, this time
        port = next((p for p in PORTS if p not in used_ports and free(p)), 0)
        if not port:
            raise RuntimeError("no free console port in %d-%d" % (PORTS[0], PORTS[-1]))
        return name, port
    # a new character: the default instance if nobody has it yet, else its own name
    name = "" if "" not in used_names else safe_name(char)
    while name in used_names:
        name += "_"
    port = next((p for p in PORTS if p not in used_ports and free(p)), 0)
    if not port:
        raise RuntimeError("no free console port in %d-%d" % (PORTS[0], PORTS[-1]))
    data[key] = {"name": name, "port": port}
    save(data, path)
    return name, port
