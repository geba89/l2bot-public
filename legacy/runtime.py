"""Shared state between the asyncio proxy (background thread) and the GUI
(main thread).

Tkinter insists on owning the main thread and asyncio wants to block it, so
they run in separate threads and meet here. The rules that keep that safe:

* The GUI only ever *reads* world/brain state. Plain attribute reads of ints
  and strings are atomic under the GIL, so a torn read is impossible -- the
  worst case is a value one tick stale, which for a 250 ms refresh is invisible.
* The GUI *writes* only to ``BotConfig`` fields, which the brain reads the same
  way. Again single assignments, no compound state.
* Anything that sends a packet must run on the proxy's loop, so it goes through
  :meth:`Runtime.submit`.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import TYPE_CHECKING, Any, Coroutine

if TYPE_CHECKING:
    from .brain import Brain, BotConfig
    from .proxy import GameLink
    from .world import World


class Runtime:
    """Handle on the running proxy, refreshed as connections come and go."""

    def __init__(self, cfg: dict, bot_cfg: "BotConfig") -> None:
        self.cfg = cfg
        self.bot = bot_cfg
        self.loop: asyncio.AbstractEventLoop | None = None
        self.world: "World | None" = None
        self.brain: "Brain | None" = None
        self.link: "GameLink | None" = None
        self.state: Any = None  # ProxyState, once serving
        self.logs: deque[str] = deque(maxlen=2000)
        self.stopping = False

    @property
    def login_seen(self) -> bool:
        """True once the login proxy has learned the game server's address."""
        return self.state is not None and self.state.game_upstream is not None

    @property
    def game_connected(self) -> bool:
        return self.link is not None and self.link.connected.is_set()

    def submit(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run a coroutine on the proxy's event loop from the GUI thread."""
        if self.loop is None or self.loop.is_closed():
            self.logs.append("! not connected yet")
            return
        asyncio.run_coroutine_threadsafe(coro, self.loop)


class RuntimeLogHandler(logging.Handler):
    """Mirrors the log into the GUI's pane."""

    def __init__(self, runtime: Runtime) -> None:
        super().__init__()
        self.runtime = runtime
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.runtime.logs.append(self.format(record))
        except Exception:
            pass
