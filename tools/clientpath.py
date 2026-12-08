"""Where is the game client? One answer shared by every tool.

The tools used to default to one developer's install folder. Instead they now ask the same place
the installer uses: the folder remembered in `client_path.txt` by `install_proxy.py` / INSTALL.bat,
else a client found around the bot folder (the bot can be dropped inside the client). If neither
exists the tool stops with a message telling the user how to point it at their client, rather
than guessing a path that does not exist on their machine.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_HOW = ("game client not found. Run INSTALL.bat (or `python install_proxy.py find`) once so it is "
        "remembered, or pass the client's folder on the command line.")


def client_system(arg: str | Path | None = None) -> Path:
    """The client's `system` folder (the one holding L2.exe).

    `arg` wins when given: either the system folder itself or the client folder above it.
    """
    if arg:
        p = Path(arg)
        # accept the client root too -- people paste whichever folder they see first
        if p.name.lower() != "system" and (p / "system").is_dir():
            p = p / "system"
        return p
    # reuse the installer's own logic so every tool agrees on which client is "the" client
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import install_proxy                                          # noqa: E402  (path set above)
    found = install_proxy.saved_client() or install_proxy.find_client_system()
    if found is None:
        sys.exit(_HOW)
    return found


def client_root(arg: str | Path | None = None) -> Path:
    """The client's top folder (the parent of `system`), for tools that work from there."""
    if arg:
        return Path(arg)
    return client_system().parent
