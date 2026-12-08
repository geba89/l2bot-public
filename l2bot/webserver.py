"""Local web backend for the L2 Farm Console UI.

Design decision: the browser console is a thin client. This stdlib HTTP server
runs in the SAME process as the FarmBrain (which ticks in its own thread), serves the static
`webui/` files, and exposes the live shared-frame + brain state as JSON. The page POLLS
`/api/state` ~5x/s and POSTs user actions to `/api/command`. No React, no websockets, no third-
party deps -- it mirrors exactly what the Tk panel does today, just over HTTP.

Endpoints:
  GET  /                -> webui/index.html
  GET  /<file>          -> static file from webui/
  GET  /api/state       -> one JSON snapshot (vitals, target, summon, radar, buffs, log, counters)
  POST /api/command     -> {type: start|stop|toggle|target|pickup|summon|clear_log, ...}
  /api/config, /api/profiles, /api/skills, /api/items -> the settings sections.

Co-pilot layer (when run_web attaches one, see l2bot/copilot):
  GET  /status          -> {paused, reason, pending_chats, ...}
  POST /bot/pause       -> hand over to the human (the brain holds, keeps its state)
  POST /bot/resume      -> give it back
  POST /chat/answer     -> {id, text}: the human's reply to a pending whisper ("" = don't reply)
  POST /chat/say        -> {channel, text, to}: say something from the panel's chat box
  GET  /events          -> Server-Sent Events: alerts + pending whispers pushed as they happen
  POST /debug/whisper?sender=X&text=Y, /debug/teleport, /debug/gm?name=X  (only with --debug)
"""

from __future__ import annotations

import json
import logging
import queue
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import socket
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import names
from .farmbrain import BuffItem, Cast, Cure, EmergencyItem, Heal, Rule, waypoint_xy
from . import debuffs
from .shareframe import BLIP_ITEM, BLIP_PLAYER
from .summon import PetSkill

WEBUI_DIR = Path(__file__).resolve().parent.parent / "webui"

# how far the radar view spans, in game units, before a blip is clamped to the edge
_RADAR_SPAN = 3000.0

_MIME = {
    ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
}


class LogRing(logging.Handler):
    """Captures recent log records so the console can show the live action log. Colour is chosen
    by level (and left to the UI's palette) so the page needs no knowledge of Python logging."""

    COLORS = {logging.INFO: "#dbe4ec", logging.WARNING: "#f5cd7c", logging.ERROR: "#ff8d97"}

    def __init__(self, maxlen: int = 400):
        super().__init__(level=logging.INFO)
        self._buf: deque = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            item = {
                "t": time.strftime("%H:%M:%S", time.localtime(record.created)),
                "m": record.getMessage(),
                "color": self.COLORS.get(record.levelno, "#8ba0b1"),
            }
            with self._lock:
                self._buf.append(item)
        except Exception:
            pass  # a logging handler must never raise

    def snapshot(self) -> list:
        with self._lock:
            return list(self._buf)

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


# SystemMessage argument types (shareframe.h L2CHILL_SYSARG_*). A "You have obtained ..." pickup
# carries the item's own id as an ITEM arg and its count (for a stackable) as a NUMBER arg.
from .shareframe import SYSARG_ITEM, SYSARG_NUMBER  # noqa: E402
ADENA_ITEM_ID = 57

# Interlude class ids -> names (UserInfo class_id), for the dashboard's "Shillien Elder · lv 52" line.
CLASS_NAMES = {
    0: "Human Fighter", 1: "Warrior", 2: "Gladiator", 3: "Warlord", 4: "Knight", 5: "Paladin", 6: "Dark Avenger",
    7: "Rogue", 8: "Treasure Hunter", 9: "Hawkeye", 10: "Human Mystic", 11: "Wizard", 12: "Sorcerer", 13: "Necromancer",
    14: "Warlock", 15: "Cleric", 16: "Bishop", 17: "Prophet", 18: "Elven Fighter", 19: "Elven Knight", 20: "Temple Knight",
    21: "Swordsinger", 22: "Elven Scout", 23: "Plains Walker", 24: "Silver Ranger", 25: "Elven Mystic", 26: "Elven Wizard",
    27: "Spellsinger", 28: "Elemental Summoner", 29: "Elven Oracle", 30: "Elven Elder", 31: "Dark Fighter", 32: "Palus Knight",
    33: "Shillien Knight", 34: "Bladedancer", 35: "Assassin", 36: "Abyss Walker", 37: "Phantom Ranger", 38: "Dark Mystic",
    39: "Dark Wizard", 40: "Spellhowler", 41: "Phantom Summoner", 42: "Shillien Oracle", 43: "Shillien Elder", 44: "Orc Fighter",
    45: "Orc Raider", 46: "Destroyer", 47: "Orc Monk", 48: "Tyrant", 49: "Orc Mystic", 50: "Orc Shaman", 51: "Overlord",
    52: "Warcryer", 53: "Dwarven Fighter", 54: "Scavenger", 55: "Bounty Hunter", 56: "Artisan", 57: "Warsmith",
    88: "Duelist", 89: "Dreadnought", 90: "Phoenix Knight", 91: "Hell Knight", 92: "Sagittarius", 93: "Adventurer",
    94: "Archmage", 95: "Soultaker", 96: "Arcana Lord", 97: "Cardinal", 98: "Hierophant", 99: "Eva's Templar",
    100: "Sword Muse", 101: "Wind Rider", 102: "Moonlight Sentinel", 103: "Mystic Muse", 104: "Elemental Master",
    105: "Eva's Saint", 106: "Shillien Templar", 107: "Spectral Dancer", 108: "Ghost Hunter", 109: "Ghost Sentinel",
    110: "Storm Screamer", 111: "Spectral Master", 112: "Shillien Saint", 113: "Titan", 114: "Grand Khavatari",
    115: "Dominator", 116: "Doomcryer", 117: "Fortune Seeker", 118: "Maestro",
}



def _write(h: BaseHTTPRequestHandler, data: bytes) -> None:
    """Write a response body, tolerating a client that has already disconnected."""
    try:
        h.wfile.write(data)
    except (ConnectionError, TimeoutError):
        pass          # browser closed/cancelled mid-response -- nothing to do and nothing wrong


class SessionStats:
    """Accumulates farming stats for the session (updated ~5x/s from /api/state): deaths, EXP gained,
    adena gained, and a drop list. Kills come from the brain; rates are per-hour.

    On MythicLand the bag (ItemList) is only sent at login, so inventory never updates as you farm --
    drops and adena therefore come from the server's "You have obtained ..." SYSTEM MESSAGES
    (`feed_sys`), which DO arrive per pickup. The inventory-diff path is kept as a fallback for a
    client (e.g. L2jChill) that does publish live InventoryUpdates."""

    def __init__(self):
        self.reset()

    def reset(self, kills_base: int = 0):
        self.t0 = time.monotonic()
        self.start_exp = None
        self.start_adena = None
        self.deaths = 0
        self._prev_alive = None    # unknown until the first snapshot with a real max_hp
        self._last_exp = None
        self._last_adena = 0
        self.drops = {}            # item_id -> count gained this session (sys pickups + inv diff)
        self.quest = {}            # item_id -> count of QUEST items ("earned"), kept out of drops
        self._sys_adena = 0        # adena from pickup system messages (the live source on MythicLand)
        self._pickup_msgs = set()  # message ids already reported as feeding the drop tally
        self._unlisted_msgs = set()  # item-naming ids already reported as NOT in the allow-list
        self._prev_inv = None      # item_id -> total count last seen (None until first real inventory)
        # brain.kills is a lifetime counter that reset() cannot zero, so remember its value here and
        # report kills-since-reset -- otherwise a reset would keep old kills against a fresh clock and
        # spike kills/hour.
        self._kills_base = kills_base

    def update(self, s, exp, inv):
        if s.max_hp > 0:                          # only a real snapshot can say alive/dead
            alive = s.cur_hp > 0
            # count the alive->dead TRANSITION only; starting (or resetting) while already dead is
            # a baseline, not a death that happened on this watch
            if self._prev_alive is True and not alive:
                self.deaths += 1
            self._prev_alive = alive
        if exp:
            if self.start_exp is None:
                self.start_exp = exp
            self._last_exp = exp
        if inv:                                   # inventory populated -> track adena + drops
            cur = {}
            for it in inv:
                cur[it["item_id"]] = cur.get(it["item_id"], 0) + it.get("count", 0)
            adena = cur.get(57, 0)
            if self.start_adena is None:
                self.start_adena = adena
            self._last_adena = adena
            if self._prev_inv is not None:        # count only INCREASES as drops
                for iid, c in cur.items():
                    d = c - self._prev_inv.get(iid, 0)
                    if d > 0:
                        self.drops[iid] = self.drops.get(iid, 0) + d
            self._prev_inv = cur

    def feed_sys(self, events, pickup_ids=None, quest_ids=None, exclude_ids=None):
        """Accumulate drops + adena from 'You have obtained ...' system messages. A pickup carries the
        item's id as an ITEM arg and, for a stackable, its count as a NUMBER arg (else 1). This is the
        live drop source on MythicLand, where the bag itself never refreshes.

        `pickup_ids` (cfg.pickup_msg_ids) pins WHICH system-message ids count as a pickup. Empty (the
        default) falls back to "any message carrying an ITEM arg", which is what got drops working --
        but that also matches non-pickups that name an item, e.g. "you do not have enough <item>",
        which would inflate the list. Every distinct contributing message id is logged ONCE so the
        real pickup ids can be read off a session and pinned in farm.yaml; after that the tally is
        exact. Adena (item 57) is kept out of the drop list and counted separately."""
        allow, quest, skip = set(pickup_ids or ()), set(quest_ids or ()), set(exclude_ids or ())
        for e in events:
            msg = e.get("msg")
            if msg in skip:
                continue                      # e.g. "you do not have enough <item>" -- names an item
                                              # but is the opposite of a pickup
            item = next((a["a"] for a in e.get("args", []) if a["type"] == SYSARG_ITEM), None)
            if not item:
                continue
            num = next((a["a"] for a in e["args"] if a["type"] == SYSARG_NUMBER), None)
            cnt = num if (num and num > 0) else 1
            if msg in quest:                  # "you have EARNED x" -- a quest item, its own tally.
                self.quest[item] = self.quest.get(item, 0) + cnt   # (checked BEFORE the allow-list,
                continue                                            # or pinning pickup ids would
                                                                    # silently drop quest items)
            if allow and msg not in allow:
                if msg not in self._unlisted_msgs:   # discovery: a NEW obtain form would otherwise
                    self._unlisted_msgs.add(msg)     # vanish silently behind the allow-list
                    logging.getLogger("l2bot.web").info(
                        "system message id %s names item %s but is not in pickup_msg_ids -- if the "
                        "chat said 'obtained', add %s to farm.yaml pickup_msg_ids", msg, item, msg)
                continue                      # pinned: only the configured pickup messages count
            if msg not in self._pickup_msgs:  # first time this message id fed the tally -- name it
                self._pickup_msgs.add(msg)
                logging.getLogger("l2bot.web").info(
                    "drops: counting system message id %s as a pickup (item %s) -- pin the real ones "
                    "in farm.yaml `pickup_msg_ids` if anything looks wrong", msg, item)
            if item == ADENA_ITEM_ID:
                self._sys_adena += cnt
            else:
                self.drops[item] = self.drops.get(item, 0) + cnt

    def snapshot(self, kills):
        kills = max(0, kills - self._kills_base)      # kills since the last reset, not lifetime
        rt = max(0.0, time.monotonic() - self.t0)
        hrs = rt / 3600 if rt > 0 else 1e-9
        exp_g = (self._last_exp - self.start_exp) if (self.start_exp is not None and self._last_exp is not None) else 0
        # adena: the live system-message tally when we have one (MythicLand); else the inventory delta
        # (a client with live InventoryUpdates). Sys wins because the bag is frozen on MythicLand.
        adena_g = self._sys_adena or ((self._last_adena - self.start_adena) if self.start_adena is not None else 0)
        named = lambda d: sorted(({"id": k, "n": names.item_name(k) or ("#" + str(k)), "count": v}
                                  for k, v in d.items()), key=lambda e: -e["count"])
        return {"kills": kills, "deaths": self.deaths, "runtime": int(rt),
                "exp": exp_g, "adena": adena_g,
                "kph": round(kills / hrs), "xph": round(exp_g / hrs), "aph": round(adena_g / hrs),
                "drops": named(self.drops), "quest": named(self.quest)}


class BotWebServer:
    """Owns the HTTP server and builds JSON snapshots from a live FarmBrain."""

    def __init__(self, brain, host: str = "127.0.0.1", port: int = 8777, save_cb=None,
                 load_cb=None, cfg_path=None, profiles_dir=None, copilot=None, debug: bool = False,
                 instance: str = ""):
        self.brain = brain
        self.instance = instance        # "" = the first / only bot; a name = the second client's bot
        self.host = host
        self.port = port
        self.copilot = copilot          # CopilotLayer (pause switch, alerts, whispers) or None
        self.debug = debug              # expose /debug/* (fake game events for testing without the client)
        self.save_cb = save_cb          # callable(cfg) -> persist live cfg to farm.yaml (run_web wires it)
        self.load_cb = load_cb          # callable() -> fresh cfg read from farm.yaml
        self.cfg_path = Path(cfg_path) if cfg_path else None   # farm.yaml path (for profile copy)
        self.profiles_dir = Path(profiles_dir) if profiles_dir else None
        self._active_profile = ""
        try:                                        # the profile last saved/loaded survives a restart
            f = self.profiles_dir / (".active-" + self.instance if self.instance else ".active") if self.profiles_dir else None
            if f and f.is_file():
                self._active_profile = f.read_text(encoding="utf-8").strip()
        except Exception:
            pass
        self.stats = SessionStats()
        self.log_ring = LogRing()
        # chat/sys event tracking (v49 notify locator). None until primed to the current totals on the
        # first poll, so we don't alert on the backlog already in the ring when the console connects.
        self._chat_seen = None
        self._sys_seen = None
        self._events = []          # transient alerts (chat lines): [{id, level, msg, until}]
        brain.on_stop = self._auto_stopped   # the brain stops itself (death / limits / player watch)
        self._out_of = {}          # item_id -> monotonic expiry: the server said we ran out of it
        self._out_of_candidates = set()   # msg ids already reported as naming a tracked consumable
        # runtime clock: seconds the farm has spent ENABLED (accumulated across start/stop)
        self._run_secs = 0.0
        self._run_since = None      # monotonic time of the last START, or None while stopped
        self._httpd = None

    # --- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        """Attach the log capture and start serving in a daemon thread."""
        # Capture on the `l2bot` logger (parent of l2bot.farmbrain / .summon / .web) and force it to
        # INFO so our ring fills even if the caller never ran logging.basicConfig. Scoped on purpose:
        # we don't touch the root logger's level or the caller's console handler.
        l2 = logging.getLogger("l2bot")
        l2.setLevel(logging.INFO)
        l2.addHandler(self.log_ring)
        server = self                                    # closure for the handler class

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):                   # silence the default stderr access log
                pass

            def do_GET(self):
                if server._request_ok(self, post=False):
                    server._handle_get(self)

            def do_POST(self):
                if server._request_ok(self, post=True):
                    server._handle_post(self)

        class QuietServer(ThreadingHTTPServer):
            """ThreadingHTTPServer that does not dump a traceback when a CLIENT goes away.

            The console polls /api/state several times a second; every page refresh, tab close or
            request the browser decides to cancel aborts a connection we may be part-way through
            writing to. socketserver treats any exception in a request thread as a server error and
            prints the whole stack, which floods the window with WinError 10053 / 10054 noise that
            looks like a crash but means "the other end hung up". Real errors still print."""
            daemon_threads = True

            def handle_error(self, request, client_address):
                if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
                    return
                super().handle_error(request, client_address)

        self._httpd = QuietServer((self.host, self.port), Handler)
        self.port = self._httpd.server_address[1]       # port 0 = ephemeral (tests)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        # the console's side effects (auto-stop, drop tally, chat alerts) with no page open too
        self._hk_lock = getattr(self, "_hk_lock", None) or threading.Lock()
        self._hk_at, self._hk_alerts = 0.0, None
        threading.Thread(target=self._housekeeping_loop, daemon=True, name="console-housekeeping").start()

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "") else self.host
        return f"http://{host}:{self.port}/"

    def lan_urls(self) -> list:
        """Every address the panel is reachable at from another machine (the Mac through the VM's
        NAT) when bound to 0.0.0.0; [] when bound to loopback only."""
        if self.host not in ("0.0.0.0", ""):
            return []
        import socket
        out = []
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if not ip.startswith("127."):
                    out.append(f"http://{ip}:{self.port}/")
        except OSError:
            pass
        return out

    # --- runtime accounting -------------------------------------------------
    def _runtime_seconds(self) -> int:
        secs = self._run_secs
        if self._run_since is not None:
            secs += time.monotonic() - self._run_since
        return int(secs)

    def _auto_stopped(self, reason: str) -> None:
        """Brain-thread callback: cfg.enabled is already off; stop the runtime clock and show a
        sticky banner (until the next START) saying why."""
        if self._run_since is not None:
            self._run_secs += time.monotonic() - self._run_since
            self._run_since = None
        self._events.append({"id": "autostop", "level": "error",
                             "msg": "Farm STOPPED automatically: " + reason,
                             "until": time.monotonic() + 24 * 3600.0})

    def _set_running(self, on: bool) -> None:
        """Flip the farm on/off and keep the runtime clock honest."""
        cfg = self.brain.cfg
        if on and not cfg.enabled:
            self._run_since = time.monotonic()
        elif not on and cfg.enabled and self._run_since is not None:
            self._run_secs += time.monotonic() - self._run_since
            self._run_since = None
        cfg.enabled = on

    # --- request routing ----------------------------------------------------
    @staticmethod
    def _host_ok(host: str) -> bool:
        """Is this Host header one of OUR names? An IP address (the phone uses the Tailscale 100.x
        one, the Mac the VM's), localhost, or this machine's own name. Anything else is a site's own
        domain pointed at us (DNS rebinding), which would otherwise let that site read this console.
        No patterns like *.ts.net: anyone can own a name under those. Browsers always send Host; an
        empty one is an old tool, not a page."""
        name = (host or "").strip().lower()
        name = name[1:].split("]")[0] if name.startswith("[") else name.rsplit(":", 1)[0] if name.count(":") == 1 else name
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return name in ("", "localhost", socket.gethostname().lower())

    def _request_ok(self, h: BaseHTTPRequestHandler, post: bool) -> bool:
        """The console has no login: being reachable is the whole of its access control. The network
        (Tailscale) decides WHO reaches it, but a web page open on one of those devices could still
        make that browser POST commands here. Browsers stamp every cross-site POST with its Origin,
        so one that is not this very address is refused. Bots and curl send no Origin at all."""
        host = h.headers.get("Host") or ""
        origin = h.headers.get("Origin")
        if self._host_ok(host) and not (post and origin is not None and urlsplit(origin).netloc.lower() != host.lower()):
            return True
        logging.getLogger("l2bot.web").warning("refused a %s from %s (Host %s, Origin %s)", h.command, h.client_address[0], host, origin)
        h.send_error(403, "not from this console")
        return False

    def _handle_get(self, h: BaseHTTPRequestHandler) -> None:
        path = h.path.split("?", 1)[0]
        if path == "/api/state":
            self._send_json(h, self._state())
            return
        if path == "/api/link":                      # the companion link (companion.py): our own numbers
            try:
                from .companion import link_document
                self._send_json(h, link_document(self.brain))
            except Exception:
                self._send_json(h, {"v": 0})
            return
        if path == "/status":
            self._send_json(h, self._copilot_status())
            return
        if path == "/events":
            self._sse(h)
            return
        if path == "/api/skills":
            self._send_json(h, self._skill_source())
            return
        if path == "/api/items":
            self._send_json(h, self._item_source())
            return
        if path == "/api/bag":                       # the Bag tab: what can be used right now
            self._send_json(h, self._bag())
            return
        if path == "/api/mobs":
            self._send_json(h, names.all_npcs())
            return
        if path == "/api/geomap":
            self._send_json(h, self._geomap_state())
            return
        if path == "/api/recipes":
            from . import crafting
            self._send_json(h, crafting.recipes())
            return
        if path == "/api/craft":
            self._send_json(h, self._craft_plan(h.path))
            return
        if path == "/api/geomap.png":
            self._send_geomap_png(h)
            return
        if path == "/api/team":                      # every bot on this PC + the team profiles
            from . import team
            self._send_json(h, {"bots": team.bots(), "teams": team.teams(self._teams_dir()),
                                "profiles": [p["name"] for p in self._profiles_list()["list"]]})
            return
        if path == "/api/config":
            self._send_json(h, self._config_get())
            return
        if path == "/api/config.yaml":
            # the live settings as farm.yaml text (the Setup page's "Export YAML")
            try:
                import yaml as _yaml
                from .config_io import config_to_dict
                data = _yaml.safe_dump(config_to_dict(self.brain.cfg), sort_keys=False).encode("utf-8")
            except Exception as e:
                data = ("# export failed: %s\n" % e).encode("utf-8")
            h.send_response(200)
            h.send_header("Content-Type", "text/plain; charset=utf-8")
            h.send_header("Content-Disposition", "inline; filename=\"farm.yaml\"")
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            _write(h, data)
            return
        if path == "/api/inventory.csv":
            # the bag as a spreadsheet (Craft tab's "inventory CSV"); press refresh bag first --
            # MythicLand only sends the ItemList at login or on request
            data, fname = self._inventory_csv()
            h.send_response(200)
            h.send_header("Content-Type", "text/csv; charset=utf-8")
            h.send_header("Content-Disposition", "attachment; filename=\"%s\"" % fname)
            h.send_header("Content-Length", str(len(data)))
            h.end_headers()
            _write(h, data)
            return
        if path == "/api/profiles":
            self._send_json(h, self._profiles_list())
            return
        # static files
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        self._send_static(h, rel)

    _COPILOT_POSTS = ("/bot/pause", "/bot/resume", "/chat/answer", "/chat/say")
    _DEBUG_POSTS = ("/debug/whisper", "/debug/teleport", "/debug/gm")

    def _handle_post(self, h: BaseHTTPRequestHandler) -> None:
        path, _, qs = h.path.partition("?")
        # Drain the body BEFORE any refusal: closing a socket with unread request data makes
        # Windows send a RST, and the client sees "connection reset" instead of the 404.
        try:
            length = int(h.headers.get("Content-Length", 0))
            body = json.loads(h.rfile.read(length) or b"{}")
        except Exception:
            body = {}
        if path not in ("/api/command", "/api/config", "/api/profiles", "/api/duo", "/api/team") + self._COPILOT_POSTS + self._DEBUG_POSTS:
            h.send_error(404)
            return
        if path in self._DEBUG_POSTS and not self.debug:
            h.send_error(404, "debug endpoints are off (start with --debug)")
            return
        if qs:                                              # ?sender=x&text=y also accepted (curl-friendly)
            for k, v in parse_qs(qs).items():
                body.setdefault(k, v[0])
        try:
            if path == "/api/config":
                result = self._config_apply(body)
            elif path == "/api/profiles":
                result = self._profiles_action(body)
            elif path == "/api/duo":
                result = self._duo(body)
            elif path == "/api/team":
                result = self._team(body)
            elif path in self._COPILOT_POSTS or path in self._DEBUG_POSTS:
                result = self._copilot_post(path, body)
            else:
                result = self._command(body)
        except Exception as e:
            logging.getLogger("l2bot.web").warning("%s %r failed: %s", path, body, e)
            result = {"ok": False, "error": str(e)}
        self._send_json(h, result)

    # --- co-pilot: status / pause / whispers / SSE / debug -------------------
    def _copilot_status(self) -> dict:
        cp = self.copilot
        if cp is None:
            return {"on": False, "paused": False, "reason": None, "pending_chats": []}
        st = cp.status()
        st["running"] = bool(self.brain.cfg.enabled)
        st["state"] = self.brain.state
        return st

    def _copilot_post(self, path: str, body: dict) -> dict:
        cp = self.copilot
        if cp is None:
            return {"ok": False, "error": "co-pilot layer is off (run_web without --no-copilot)"}
        if path == "/bot/pause":
            cp.ctl.pause(str(body.get("reason") or "panel"))
            return {"ok": True, **self._copilot_status()}
        if path == "/bot/resume":
            cp.ctl.resume(str(body.get("by") or "panel"))
            return {"ok": True, **self._copilot_status()}
        if path == "/chat/answer":
            ok = cp.chat.human_answer(int(body.get("id", 0)), str(body.get("text", "")))
            return {"ok": ok, "error": None if ok else "no such pending whisper (too late?)"}
        if path == "/chat/say":
            # the panel's chat box: {channel: all|shout|tell|party|clan|trade|alliance, text, to}
            cp.enqueue_say(body.get("channel", "all"), str(body.get("text", "")), str(body.get("to", "")).strip())
            return {"ok": True}
        # --- debug: fake game events, so the whole chain can be tested without the client ---
        if path == "/debug/whisper":
            cp.bus.publish("whisper", sender=str(body.get("sender") or "Tester"),
                           text=str(body.get("text") or "hi, u there?"))
            return {"ok": True}
        if path == "/debug/teleport":
            cp.bus.publish("pos", x=10000, y=10000, z=0)
            cp.bus.publish("pos", x=60000, y=60000, z=0)
            return {"ok": True, "paused": cp.ctl.is_paused()}
        if path == "/debug/gm":
            cp.bus.publish("players", players=[{"name": str(body.get("name") or "GM_Test"), "dist": 120}])
            return {"ok": True, "paused": cp.ctl.is_paused()}
        return {"ok": False, "error": "unknown"}

    def _sse(self, h: BaseHTTPRequestHandler) -> None:
        """Server-Sent Events: the panel keeps this one GET open and receives every alert / pending
        whisper as a JSON line the moment it happens. A comment line every 15 s keeps the connection
        alive through the VM's NAT. The request thread is held for the life of the connection --
        fine, the server is threaded and its threads are daemons."""
        cp = self.copilot
        if cp is None:
            h.send_error(404, "co-pilot layer is off")
            return
        q = cp.alerts.subscribe_panel()
        try:
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream; charset=utf-8")
            h.send_header("Cache-Control", "no-store")
            h.send_header("X-Accel-Buffering", "no")
            h.end_headers()
            hello = {"kind": "hello", "text": "connected", "loud": False, "t": time.time(),
                     "status": self._copilot_status()}
            h.wfile.write(f"data: {json.dumps(hello)}\n\n".encode("utf-8"))
            h.wfile.flush()
            while True:
                try:
                    payload = q.get(timeout=15)
                    h.wfile.write(f"data: {json.dumps(payload)}\n\n".encode("utf-8"))
                except queue.Empty:
                    h.wfile.write(b": keepalive\n\n")
                h.wfile.flush()
        except (ConnectionError, TimeoutError, OSError):
            pass                                            # the panel went away; nothing wrong
        finally:
            cp.alerts.unsubscribe_panel(q)

    # --- state snapshot -----------------------------------------------------
    def _state(self) -> dict:
        brain = self.brain
        frame = brain.frame
        s = frame.read()
        cfg = brain.cfg

        target = self._target(s)
        radar = self._radar(frame)
        # session stats + alerts: read EXP (header) + inventory once, feed the tracker
        hdr = self._hdr()
        try:
            inv = frame.read_inventory()
        except Exception:
            inv = []
        alerts = self._housekeeping(s, inv, hdr)
        # fill the target's distance from the radar blip that matches its object id (the Snapshot
        # itself carries no position, but the radar lists do)
        if target.get("has"):
            for k in ("m", "i", "p"):
                hit = next((e for e in radar["lists"][k] if e["obj"] == s.target_obj), None)
                if hit:
                    target["dist"] = hit["d"]
                    break

        # bag counts for the configured consumables (the dashboard's "×214 in bag" / "×0 -- none")
        watched = {cfg.hp_potion_id, cfg.mp_potion_id, cfg.cp_potion_id} | {b.id for b in cfg.buff_items} \
            | {e.id for e in cfg.emergency_items} | set(getattr(cfg, "soulshot_ids", None) or ())
        watched.discard(0)
        stock = {}
        if inv:
            counts = {}
            for it in inv:
                counts[it["item_id"]] = counts.get(it["item_id"], 0) + it.get("count", 0)
            stock = {str(i): counts.get(i, 0) for i in watched}
        out = {
            "running": bool(cfg.enabled),
            "state": brain.state,
            "instance": self.instance,
            "party": self._party_state(),
            "assist": self._assist_state(),
            "char": {"name": s.char_name or "", "level": s.level,
                     "cls": CLASS_NAMES.get(getattr(hdr, "class_id", -1), "") if hdr else ""},
            "stock": stock,
            "profile": self._active_profile,
            "hp": {"c": s.cur_hp, "m": s.max_hp},
            "mp": {"c": s.cur_mp, "m": s.max_mp},
            "cp": {"c": s.cur_cp, "m": s.max_cp},
            "kills": brain.kills,
            "runtime": self._runtime_seconds(),
            "target": target,
            "summon": self._summon(frame),
            "fishing": self._fishing(frame),
            "buffs": self._buffs(frame),
            "radar": radar,
            "bitems": self._bitems_status(),
            "stats": self.stats.snapshot(brain.kills),
            "alerts": alerts,
            "logs": self.log_ring.snapshot(),
            "copilot": self._copilot_status(),
        }
        return out

    def _hdr(self):
        """The live FrameHeader (for EXP / weight), through a DryFrame if needed; None for a stub.
        Looked up in the INSTANCE dicts: a DryFrame's __getattr__ answers any name with a logging
        stub, so getattr(dry, '_hdr') was a function and every /api/state raised in --dry mode."""
        f = self.brain.frame
        for cand in (f, getattr(f, "__dict__", {}).get("_r")):
            h = getattr(cand, "__dict__", {}).get("_hdr") if cand is not None else None
            if h is not None and hasattr(h, "exp_lo"):
                return h
        return None

    HOUSEKEEPING_S = 1.0

    def _housekeeping(self, s=None, inv=None, hdr=None):
        """The console's SIDE EFFECTS -- session stats, the chat / system-message pump (drops, adena,
        chat alerts), the alert list and the automatic stop -- in ONE place, under a lock, at most
        once per half second. Called by /api/state AND by a timer thread: they used to run only
        while a page polled (a headless bot never auto-stopped when potions ran out, and two open
        pages read the same message cursor and counted drops twice). Returns the alert list."""
        import time as _t
        if getattr(self, "_hk_lock", None) is None:
            self._hk_lock, self._hk_at, self._hk_alerts = threading.Lock(), 0.0, None
        frame = self.brain.frame
        if s is None:
            s = frame.read()
        if hdr is None:
            hdr = self._hdr()
        if inv is None:
            try:
                inv = frame.read_inventory()
            except Exception:
                inv = []
        # the SIDE EFFECTS that consume a cursor (the message ring) or accumulate (session stats):
        # once per half second, whoever calls -- two pages used to count every drop twice
        with self._hk_lock:
            now = _t.monotonic()
            if now - self._hk_at >= 0.5:
                self._hk_at = now
                exp = (hdr.exp_lo | (hdr.exp_hi << 32)) if hdr else 0
                self.stats.update(s, exp, inv)
                self._pump_notify(frame, s)
        # the alert list is DISPLAY: always computed from the current state (a cached one missed an
        # alert raised a moment ago); the automatic stop acts on it (stopping twice is harmless)
        alerts = self._alerts(s, inv, hdr)
        self._maybe_autostop(alerts)
        self._hk_alerts = alerts
        return alerts

    def _housekeeping_loop(self) -> None:
        """Run the side effects every HOUSEKEEPING_S whether or not a page is open."""
        import time as _t
        warned = False
        while not getattr(self, "_hk_stop", False):
            try:
                self._housekeeping()
            except Exception as e:
                if not warned:
                    warned = True
                    logging.getLogger("l2bot.web").warning("housekeeping failed (%s) -- retrying", e)
            _t.sleep(self.HOUSEKEEPING_S)

    def _tracked_items(self) -> dict:
        """{item_id: label} for the consumables worth warning about -- the three potions and every
        configured shot. Used both to raise 'out of X' and to spot the server telling us we ran out."""
        cfg = self.brain.cfg
        out = {}
        for attr, label in (("hp_potion_id", "HP potions"), ("mp_potion_id", "MP potions"),
                            ("cp_potion_id", "CP potions")):
            pid = getattr(cfg, attr, 0)
            if pid:
                out[pid] = label
        for sid in getattr(cfg, "soulshot_ids", None) or ():
            out[sid] = "soulshots / spiritshots"
        return out

    def _alerts(self, s, inv, hdr) -> list:
        """Compute active alerts.

        'Out of X' comes from TWO sources. The reliable one is the server's own "you do not have
        enough <item>" system message (`_out_of`, set in _pump_notify) -- on MythicLand the bag is
        sent at LOGIN ONLY, so the inventory never shrinks as you drink and an inventory check can
        never notice you ran out mid-session. The inventory check is kept as a second source for a
        client that does publish live inventory, and is skipped while the bag is empty so we don't
        cry 'out of everything' before the first ItemList."""
        cfg = self.brain.cfg
        now = time.monotonic()
        out = []
        # co-pilot handover: the loudest thing on the page until the human resumes; and every
        # whisper still waiting for an answer (the strip under the banner carries the reply box)
        cp = self.copilot
        if cp is not None:
            if cp.ctl.is_paused():
                out.append({"id": "copilot_paused", "level": "error",
                            "msg": "HANDED OVER TO YOU: %s -- press Resume when done" % (cp.ctl.paused_reason or "paused")})
            for p in cp.chat.pending_list():
                out.append({"id": "chat_%d" % p["id"], "level": "warn", "chat_id": p["id"], "left": p["left"],
                            "msg": "Whisper from %s: %s" % (p["sender"], p["text"][:120])})
        if s.max_hp and s.cur_hp <= 0:
            out.append({"id": "dead", "level": "error", "msg": "Your character is DEAD"})
        # a watched player seen by the brain in the last 15 s (anti-PK / GM watch)
        th = getattr(self.brain, "threat", None)
        if th and now - th.get("at", 0) < 15.0:
            out.append({"id": "player", "level": "error",
                        "msg": "Player nearby: %s (%d away)" % (th["name"], th["dist"])})

        # the server said we ran out (sticky for a while, since the message arrives only on a try)
        self._out_of = {i: t for i, t in getattr(self, "_out_of", {}).items() if t > now}
        tracked = self._tracked_items()
        for iid in self._out_of:
            label = tracked.get(iid) or names.item_name(iid) or ("#" + str(iid))
            aid = "no_shots" if iid in (getattr(cfg, "soulshot_ids", None) or ()) else "no_pot_%d" % iid
            out.append({"id": aid, "level": "warn", "msg": "Out of " + label})

        if inv:
            counts = {}
            for it in inv:
                counts[it["item_id"]] = counts.get(it["item_id"], 0) + it.get("count", 0)
            if getattr(cfg, "soulshot_ids", None) and not any(counts.get(x, 0) > 0 for x in cfg.soulshot_ids):
                out.append({"id": "no_shots", "level": "warn", "msg": "Out of soulshots / spiritshots"})
            for pid, label in ((cfg.hp_potion_id, "HP potions"), (cfg.mp_potion_id, "MP potions"),
                               (cfg.cp_potion_id, "CP potions")):
                if pid and counts.get(pid, 0) <= 0:
                    out.append({"id": "no_pot_%d" % pid, "level": "warn", "msg": "Out of " + label})
        if hdr:
            ml, cl = getattr(hdr, "max_load", 0), getattr(hdr, "cur_load", 0)
            if ml and cl / ml > 0.98:
                out.append({"id": "overweight", "level": "warn", "msg": "Overweight / inventory full"})
        # transient chat events (a whisper, or any chat while dead) live for a few seconds so the
        # banner shows them briefly and the UI fires one sound/notification on their rising edge.
        self._events = [e for e in getattr(self, "_events", []) if e["until"] > now]
        out.extend({"id": e["id"], "level": e["level"], "msg": e["msg"]} for e in self._events)
        # the message and inventory sources can raise the SAME id -- keep the first of each so the
        # banner never shows a condition twice (and the UI's rising-edge sound fires once).
        seen, uniq = set(), []
        for a in out:
            if a["id"] in seen:
                continue
            seen.add(a["id"])
            uniq.append(a)
        return uniq

    def _pump_notify(self, frame, s) -> None:
        """Read new chat + system messages (v49 notify locator) and turn them into stats + alerts.
        Drops/adena come from pickup system messages; a whisper -- or any chat while you're dead --
        becomes a transient alert. Safe on an older DLL / stub frame: the reads just return nothing."""
        read_chat = getattr(frame, "read_chat", None)
        read_sys = getattr(frame, "read_sys", None)
        if not read_chat or not read_sys:
            return
        try:
            # First poll: prime the seen-counters to the current totals so we don't alert on the
            # backlog already sitting in the rings when the console connects.
            if self._chat_seen is None:
                _, self._chat_seen = read_chat(0)
                _, self._sys_seen = read_sys(0)
                return
            chat_new, self._chat_seen = read_chat(self._chat_seen)
            sys_new, self._sys_seen = read_sys(self._sys_seen)
        except Exception:
            return

        cfg = self.brain.cfg
        self.stats.feed_sys(sys_new,
                            getattr(cfg, "pickup_msg_ids", None),
                            getattr(cfg, "quest_msg_ids", None),
                            getattr(cfg, "out_of_item_msg_ids", None))
        self._scan_out_of_items(sys_new)
        # Discovery aid: log pickup/other system messages so MythicLand's message ids can be mapped
        # (e.g. the adena/"not enough" ids we don't yet know). Cheap -- only fires on genuinely new msgs.
        for e in sys_new:
            logging.getLogger("l2bot.web").debug("sysmsg %s args=%s", e["msg"], e["args"])

        dead = bool(s.max_hp and s.cur_hp <= 0)
        now = time.monotonic()
        from .shareframe import CHAT_TELL, CHAT_NAMES
        for c in chat_new:
            ch = c["type"]
            # whisper always; general (and anything else) only while you're dead, per the request --
            # general chat is otherwise too noisy to alert on. With the co-pilot layer on, whispers
            # are ITS job (pending reply box + auto-answer), so only the dead-chat case stays here.
            if (ch == CHAT_TELL and self.copilot is None) or dead:
                chan = CHAT_NAMES.get(ch, "Chat")
                who = c["name"] or "?"
                self._events.append({
                    "id": "chat_%d" % c["id"],
                    "level": "error" if dead else "warn",
                    "msg": "[%s] %s: %s" % (chan, who, c["text"][:120]),
                    "until": now + 20.0,
                })

    # A "you don't have enough <item>" is sent only at the MOMENT of a failed use, so the alert is
    # held for a while afterwards -- long enough to survive the gap between two attempts.
    OUT_OF_STICKY = 90.0

    def _scan_out_of_items(self, events) -> None:
        """Notice the server telling us a consumable ran out. Messages whose id is pinned in
        `out_of_item_msg_ids` set the sticky flag that _alerts reports. Until those ids are known,
        ANY message naming one of your potions/shots is logged ONCE as a candidate -- run yourself
        out of something and the id to pin is the one that appears."""
        cfg = self.brain.cfg
        tracked = self._tracked_items()
        if not tracked:
            return
        pinned = set(getattr(cfg, "out_of_item_msg_ids", None) or ())
        now = time.monotonic()
        for e in events:
            for a in e.get("args", []):
                if a["type"] != SYSARG_ITEM or a["a"] not in tracked:
                    continue
                if pinned:
                    if e.get("msg") in pinned:
                        self._out_of[a["a"]] = now + self.OUT_OF_STICKY
                elif e.get("msg") not in self._out_of_candidates:
                    self._out_of_candidates.add(e.get("msg"))
                    logging.getLogger("l2bot.web").info(
                        "system message id %s names your %s -- if that was 'you do not have enough', "
                        "add %s to farm.yaml `out_of_item_msg_ids` to arm the out-of-%s alert",
                        e.get("msg"), tracked[a["a"]], e.get("msg"), tracked[a["a"]])

    def _maybe_autostop(self, alerts) -> None:
        """Stop the farm when a condition the user marked critical holds, instead of only showing a
        banner -- an unattended character otherwise keeps fighting with no heals until it dies."""
        cfg = self.brain.cfg
        want = set(getattr(cfg, "stop_on", None) or ())
        if not want or not cfg.enabled:
            return
        for a in alerts:
            cat = "no_potion" if a["id"].startswith("no_pot_") else a["id"]
            if cat in want:
                cp = getattr(self.brain, "copilot", None)
                if cp is not None:                    # before the stop: Telegram goes quiet after it
                    cp.alerts.notify("stopped", "Farming stopped: " + a["msg"], loud=True)
                self._set_running(False)
                if hasattr(self.brain, "schedule_after_stop"):
                    self.brain.schedule_after_stop()
                logging.getLogger("l2bot.web").warning("STOPPED automatically: %s", a["msg"])
                self._events.append({"id": "autostop", "level": "error",
                                     "msg": "Farm STOPPED automatically: " + a["msg"],
                                     "until": time.monotonic() + 60.0})
                return

    def _bitems_status(self) -> list:
        """Per timed-buff-item: seconds until its next auto-use (or -1 when disabled) -- drives the
        live countdown + Recast-now button on the Potions tab."""
        now = time.monotonic()
        out = []
        for b in getattr(self.brain.cfg, "buff_items", []):
            out.append({"id": b.id, "on": b.enabled,
                        "next_in": -1 if not b.enabled else max(0, int(b._next - now))})
        return out

    def _target(self, s) -> dict:
        if not s.has_target:
            return {"has": False}
        return {
            "has": True,
            "name": s.target_name or names.npc_name(s.target_npc_id) or str(s.target_npc_id),
            "id": s.target_npc_id, "lv": s.target_level,
            "hp": s.target_cur_hp, "m": s.target_max_hp,
            "hostile": bool(s.target_hostile),
            "dist": 0,   # filled from the radar below if we can find the blip
        }

    def _fishing(self, frame) -> dict:
        """Live fishing state for the Play view (only meaningful in mode 'fish')."""
        b = self.brain
        out = {"on": getattr(b.cfg, "mode", "farm") == "fish", "phase": getattr(b, "_fish_phase", "idle"),
               "catches": getattr(b, "fish_catches", 0), "lost": getattr(b, "fish_lost", 0)}
        rf = getattr(frame, "read_fishing", None)
        f = rf() if rf else None
        if f:
            out.update({"state": f["state"], "hp": f["hp"], "time": f["time"], "mode": f["mode"]})
        else:
            out["no_dll"] = True
        return out

    def _summon(self, frame) -> dict:
        pet = frame.read_pet()
        if not pet:
            return {"has": False}
        eff = pet.get("effects") or []
        return {
            "has": True,
            "name": pet.get("name") or names.npc_name(pet.get("npc_id", 0)) or "summon",
            "hp": pet.get("cur_hp", 0), "hm": pet.get("max_hp", 0),
            "mp": pet.get("cur_mp", 0), "mm": pet.get("max_mp", 0),
            "buffs": [{"n": names.skill_name(b.skill_id) or str(b.skill_id), "t": b.seconds, "id": b.skill_id} for b in eff],
        }

    def _buffs(self, frame) -> list:
        buffs = frame.read_buffs()
        if not buffs:
            return []
        return [{"n": names.skill_name(b.skill_id) or str(b.skill_id), "t": b.seconds, "id": b.skill_id} for b in buffs]

    def _radar(self, frame) -> dict:
        r = frame.read_radar()
        if r is None:
            return {"self": {"x": 0, "y": 0}, "blips": [], "lists": {"m": [], "i": [], "p": []}}
        sx, sy = r.x, r.y
        blips, lists = [], {"m": [], "i": [], "p": []}
        for b in r.blips:
            dist = r.dist(b)
            if b.kind == BLIP_ITEM:
                kind, name = "i", (names.item_name(b.type_id) or b.name or str(b.type_id))
            elif b.kind == BLIP_PLAYER:
                kind, name = "p", (b.name or "player")
            else:
                kind, name = "m", (b.name or names.npc_name(b.type_id) or str(b.type_id))
            # normalized position for the radar dial, clamped to the edge
            nx = max(-0.95, min(0.95, (b.x - sx) / _RADAR_SPAN))
            ny = max(-0.95, min(0.95, (b.y - sy) / _RADAR_SPAN))
            blips.append({"x": nx, "y": ny, "t": kind, "n": name, "d": int(dist)})
            lists[kind].append({"n": name, "id": b.type_id, "obj": b.obj,
                                "x": b.x, "y": b.y, "d": int(dist), "h": bool(b.hostile)})
        for k in lists:
            lists[k].sort(key=lambda e: e["d"])
        return {"self": {"x": sx, "y": sy}, "blips": blips, "lists": lists}

    # --- commands -----------------------------------------------------------
    def _command(self, body: dict) -> dict:
        brain = self.brain
        frame = brain.frame
        t = body.get("type")
        if t in ("start", "stop", "toggle"):
            on = (t == "start") or (t == "toggle" and not brain.cfg.enabled)
            if on:
                # A human pressing START means "I've dealt with it" -- clear the sticky "ran out"
                # flags, otherwise a restock followed by START inside the 90 s window is stopped
                # again by _maybe_autostop on a stale alert.
                self._out_of.clear()
                self._events = [e for e in self._events if e["id"] != "autostop"]
                brain.stop_reason = ""
                brain.threat = None
                brain._leave_at = 0.0                 # a human START cancels a pending log-out
                if self.copilot is not None:
                    self.copilot.ctl.resume("panel START")   # ...and ends a handover, same reason
            self._set_running(on)
            logging.getLogger("l2bot.web").info("farm %s", "STARTED" if on else "STOPPED")
        elif t == "target":
            frame.target_object(int(body["obj"]))
        elif t == "pickup":
            # walk to the item, then let the brain's loot step grab it; if coords absent, target it
            if "x" in body and "y" in body:
                frame.move_to(int(body["x"]), int(body["y"]))
            else:
                frame.target_object(int(body["obj"]))
        elif t == "summon":
            self._summon_command(body.get("cmd", ""))
        elif t == "unstuck":
            # the game's own /unstuck (teleport to town after the server delay) -- a human's last resort
            frame.unstuck()
            logging.getLogger("l2bot.web").warning("/unstuck sent -- the character will be moved to town")
        elif t == "quit":
            # CLOSE the helper: stop farming, flush the session log, and end the process. Needed
            # for a headless VM where there is no console window to close. The reply goes out first.
            self._set_running(False)
            logging.getLogger("l2bot.web").warning("QUIT requested from the panel -- shutting down")
            threading.Thread(target=self._quit_soon, daemon=True).start()
        elif t == "assist_toggle":
            brain._assist_on = not getattr(brain, "_assist_on", True)
            logging.getLogger("l2bot.web").info("assist %s (console)", "ON" if brain._assist_on else "OFF")
        elif t == "rebuff":
            # a FULL buff round of the Party buffs list, now (assist hotkey's twin)
            pc = getattr(brain, "party", None)
            ok = pc is not None and pc.rebuff_now(time.monotonic())
            logging.getLogger("l2bot.web").info("rebuff now (console)%s", "" if ok else " -- the Party buffs list is empty")
        elif t == "assist_sweep":
            brain._assist_force_until = time.monotonic() + 20.0
            getattr(brain, "_assist_swept", {}).clear()
            logging.getLogger("l2bot.web").info("assist: sweep now (console)")
        elif t == "map_clear":
            if hasattr(brain, "_trail"):
                brain._trail.clear()
        elif t == "refresh_bag":
            # the server re-sends the whole ItemList; counts on the dashboard follow within a second
            frame.request_items()
            logging.getLogger("l2bot.web").info("bag refresh requested")
        elif t == "use_item":
            # The Bag tab's Use button. The DLL uses the FIRST stack with this item id, and using a
            # worn item takes it off -- so anything worn is refused here, whatever the page sent.
            iid = int(body.get("id") or 0)
            have = [it for it in (frame.read_inventory() or []) if it.get("item_id") == iid]
            if not have:
                return {"ok": False, "error": "not in the bag any more -- refresh it"}
            if any(it.get("equipped") for it in have):
                return {"ok": False, "error": "that item is equipped -- not used"}
            frame.use_item(iid)
            logging.getLogger("l2bot.web").info("used item %s (from the console)", names.item_name(iid) or ("#" + str(iid)))
        elif t == "leave_game":
            # Leave the world from the console: "char_select" keeps the session (the character can
            # go back in), "logout" drops to the login screen (the password is needed at the PC).
            # Farming stops FIRST, or the brain keeps commanding a character that is leaving.
            where = body.get("where")
            if where not in ("char_select", "logout"):
                return {"ok": False, "error": "leave_game: where must be char_select or logout"}
            self._set_running(False)
            (frame.restart if where == "char_select" else frame.logout)()
            logging.getLogger("l2bot.web").warning("%s requested from the console", where)
        elif t == "recast_item":
            # Use a timed buff item NOW and restart its timer, regardless of whether farming is running.
            iid = int(body["id"])
            frame.use_item(iid)
            now = time.monotonic()
            for bi in brain.cfg.buff_items:
                if bi.id == iid:
                    bi._next = now + bi.interval           # re-arm from now (no double-fire by the brain)
            logging.getLogger("l2bot.web").info("recast item %s", names.item_name(iid) or ("#" + str(iid)))
        elif t == "add_waypoint":
            # Capture where the character is standing RIGHT NOW as the next patrol point -- the
            # radar block carries our own world position, so no typing coordinates.
            r = frame.read_radar()
            if not r or not (r.x or r.y):
                return {"ok": False, "error": "position not available yet (is the client in-world?)"}
            brain.cfg.waypoints.append([int(r.x), int(r.y)])
            brain._anchor = None                       # re-join the route at the nearest point
            logging.getLogger("l2bot.web").info(
                "waypoint %d added at (%d, %d)", len(brain.cfg.waypoints), r.x, r.y)
            if self.save_cb:
                try:
                    self.save_cb(brain.cfg)
                except Exception:
                    pass
        elif t == "map_edit":
            # What the user DREW on the Map tab: farm areas, avoid areas (polygons of world points)
            # and patrol points. Each key present replaces that list; then saved like any setting.
            def pts(v):
                return [[int(float(p[0])), int(float(p[1]))] for p in (v or [])]
            cfg = brain.cfg
            try:
                if "hunt" in body:
                    cfg.hunt_zones = [pts(z) for z in body["hunt"] if len(z or []) >= 3]
                if "avoid" in body:
                    cfg.avoid_zones = [pts(z) for z in body["avoid"] if len(z or []) >= 3]
                if "wps" in body:
                    cfg.waypoints = pts(body["wps"])
                    cfg.patrol = len(cfg.waypoints) > 1       # points drawn = walk them; cleared = single spot
                # re-plan from scratch after ANY edit: re-join the route at the nearest point, and
                # re-judge whether the saved route belongs to the farm area drawn now
                brain._anchor = None
            except (TypeError, ValueError, IndexError) as e:
                return {"ok": False, "error": "bad map data: %s" % e}
            logging.getLogger("l2bot.web").info("map: %d farm area(s), %d avoid area(s), %d patrol point(s)",
                                                len(cfg.hunt_zones), len(cfg.avoid_zones), len(cfg.waypoints))
            if self.save_cb:
                try:
                    self.save_cb(cfg)
                except Exception:
                    pass
        elif t == "map_suggest":
            # Auto-suggest farm / avoid areas and a patrol route from what the bot saw while
            # farming (spotsuggest.py). Returns a PROPOSAL; the console applies it via map_edit.
            from . import spotsuggest
            r = frame.read_radar()
            if not r or not (r.x or r.y):
                return {"ok": False, "error": "position not available yet (is the client in-world?)"}
            geo = getattr(brain, "_geo", None)
            try:
                return spotsuggest.suggest(brain.spots, (r.x, r.y, r.z if r.z is not None else 0),
                                           avoid=brain.cfg.avoid_zones, geo=geo,
                                           radius=float(body.get("radius") or 2500))
            except Exception as e:
                logging.getLogger("l2bot.web").exception("map suggest failed")
                return {"ok": False, "error": "suggest failed: %s" % e}
        elif t == "map_obstacles":
            # Avoid areas from the GEODATA (geoavoid.py): the rocks / cliffs / walled-off pockets
            # the Map picture shows, inside the farm areas (or round us when none is drawn).
            # Needs no recorded data. Returns a PROPOSAL with only "avoid" -- the console ADDS it
            # to the drawn avoid areas and leaves the farm areas and patrol route alone.
            from . import geoavoid
            r = frame.read_radar()
            if not r or not (r.x or r.y):
                return {"ok": False, "error": "position not available yet (is the client in-world?)"}
            try:
                return geoavoid.obstacles(getattr(brain, "_geo", None), (r.x, r.y, r.z if r.z is not None else 0),
                                          zones=brain.cfg.hunt_zones, avoid=brain.cfg.avoid_zones,
                                          radius=float(body.get("radius") or 1600))
            except Exception as e:
                logging.getLogger("l2bot.web").exception("map obstacles failed")
                return {"ok": False, "error": "obstacle scan failed: %s" % e}
        elif t == "map_forget":
            brain.spots.forget()                       # a new spot: start collecting afresh
            logging.getLogger("l2bot.web").info("map: suggest data cleared")
        elif t == "rest_spot":
            # The SAFE place the rest trip walks to: where the character stands right now, or none
            # (sit where you are). Set by standing there in game -- no coordinates to type.
            if body.get("clear"):
                brain.cfg.rest_spot = []
                logging.getLogger("l2bot.web").info("rest spot cleared")
            else:
                r = frame.read_radar()
                if not r or not (r.x or r.y):
                    return {"ok": False, "error": "position not available yet (is the client in-world?)"}
                brain.cfg.rest_spot = [int(r.x), int(r.y)]
                logging.getLogger("l2bot.web").info("rest spot set at (%d, %d)", r.x, r.y)
            if self.save_cb:
                try:
                    self.save_cb(brain.cfg)
                except Exception:
                    pass
        elif t == "targets":
            return self._targets(body)
        elif t == "reset_stats":
            self.stats.reset(getattr(brain, "kills", 0))
        elif t == "clear_log":
            self.log_ring.clear()
        else:
            return {"ok": False, "error": f"unknown command {t!r}"}
        return {"ok": True}

    def _quit_soon(self) -> None:
        """Exit the whole process shortly after the panel's quit command was answered."""
        time.sleep(0.4)
        try:
            self.brain.running = False
            if self.copilot is not None:
                self.copilot.close()
        finally:
            import os
            os._exit(0)

    def _summon_command(self, cmd: str) -> None:
        frame = self.brain.frame
        cmd = cmd.lower()
        if cmd == "attack":
            frame.pet_attack()
        elif cmd == "stop":
            frame.pet_stop()
        elif cmd == "come":
            frame.pet_goto()
        elif cmd == "dismiss":
            frame.pet_unsummon()
        elif cmd == "resummon":
            sid = getattr(self.brain.cfg, "summon_cfg", None)
            sid = sid.summon_skill_id if sid else 0
            if sid:
                frame.use_skill(sid)
        # 'follow' has no direct pet packet; the brain's follow_summon handles positioning
        logging.getLogger("l2bot.web").info("summon: %s", cmd)

    # --- dropdown sources: prefer THIS character's learned skills / inventory ----
    # Read from the live frame; fall back to the full name-file list when the frame hasn't published
    # them yet. Learned skills need the rebuilt DLL (0x58 whitelisted); inventory works with the
    # currently-installed DLL (0x1B already parsed). Graceful either way.
    def _skill_source(self) -> list:
        try:
            learned = self.brain.frame.read_skills()
        except Exception:
            learned = None
        if learned:
            seen, out = set(), []
            for s in learned:
                sid = s.get("id")
                if not sid or sid in seen or s.get("passive"):      # a passive cannot be cast: not a choice
                    continue
                seen.add(sid)
                out.append({"id": sid, "n": names.skill_name(sid) or ("#" + str(sid)),
                            "lv": s.get("level", 0), "learned": True})
            out.sort(key=lambda e: e["n"].lower())
            return out
        return names.all_skills()          # fallback: every known skill (DLL not yet rebuilt)

    # a name with one of these words is a thing you USE; anything else (a material, gear in the bag)
    # gets a confirming second tap on the Bag tab. The item table holds names only, no item types.
    _USE_WORDS = frozenset(("potion", "scroll", "elixir", "herb", "cocktail", "juice", "tonic", "firework",
                            "soulshot", "spiritshot", "gift", "box", "chest", "pouch", "candy", "cake",
                            "confection", "drink", "food"))

    def _bag(self) -> dict:
        """The Bag tab: {items: [{id, n, ct, ench, use}], worn: count}. Stacks summed, adena left out
        (it is on the dashboard), and any id with a worn copy left out: using it would take it off.
        `use`: a consumable by its name, or one this profile already uses (potions, timed items)."""
        try:
            inv = self.brain.frame.read_inventory() or []
        except Exception:
            inv = []
        cfg = self.brain.cfg
        mine = {cfg.hp_potion_id, cfg.mp_potion_id, cfg.cp_potion_id} | {b.id for b in cfg.buff_items}
        worn = {it["item_id"] for it in inv if it.get("equipped")}
        rows: dict = {}
        for it in inv:
            iid = it.get("item_id")
            if not iid or iid == 57 or iid in worn:
                continue
            r = rows.setdefault(iid, {"id": iid, "n": names.item_name(iid) or ("#%d" % iid), "ct": 0, "ench": 0})
            r["ct"] += max(0, int(it.get("count") or 0))
            r["ench"] = max(r["ench"], int(it.get("enchant") or 0))
        for r in rows.values():
            words = r["n"].lower().replace(":", " ").replace("-", " ").split()
            r["use"] = r["id"] in mine or (words[:1] not in (["recipe"], ["spellbook"])
                                           and not self._USE_WORDS.isdisjoint(words))
        return {"items": sorted(rows.values(), key=lambda r: (not r["use"], r["n"].lower())), "worn": len(worn)}

    def _item_source(self) -> list:
        try:
            inv = self.brain.frame.read_inventory()
        except Exception:
            inv = None
        if inv:
            agg = {}
            for it in inv:
                iid = it.get("item_id")
                if not iid:
                    continue
                agg[iid] = agg.get(iid, 0) + max(0, it.get("count", 1))
            out = [{"id": iid, "n": names.item_name(iid) or ("#" + str(iid)), "ct": ct, "have": True}
                   for iid, ct in agg.items()]
            out.sort(key=lambda e: e["n"].lower())
            return out
        return names.all_items()           # fallback: every known item

    # --- config (design-shaped JSON <-> live FarmConfig/SummonConfig) --------
    def _config_get(self) -> dict:
        return self._cfg_to_design(self.brain.cfg)

    def _geo_available(self) -> bool:
        """Is a geodata source present (so the UI can enable the toggle rather than 'coming soon')?"""
        geo = getattr(self.brain, "_geo", None)
        if geo is not None:
            return bool(getattr(geo, "available", False))
        try:
            from .geodata import GeoData
            src = getattr(self.brain.cfg, "geodata_source", "") or None
            return GeoData(src).available
        except Exception:
            return False

    def _load_into_live(self, fresh) -> None:
        """A loaded profile replaces the LIVE config field by field -- not through the page's view of
        it, which drops everything the page does not show (tick, jitter, hand_delay, pickup_msg_ids,
        min_target_hp...). Role lists keep their running clocks by skill id; the summon and party
        blocks are updated IN PLACE (their controllers hold references to them)."""
        import dataclasses as _dc
        cfg = self.brain.cfg
        roles = ("attack_keys", "debuff_keys", "buff_keys", "toggle_keys", "heal_keys", "rest_heals")
        for f in _dc.fields(cfg):
            n = f.name
            if n in ("summon_cfg", "party_cfg"):
                continue
            new = getattr(fresh, n)
            if n in roles:
                new = self._carry(new, [o for o in getattr(cfg, n) if getattr(o, "id", 0)], ("_last", "_ready_at"))
            setattr(cfg, n, new)
        for n in ("summon_cfg", "party_cfg"):
            live, new = getattr(cfg, n, None), getattr(fresh, n, None)
            if new is None:
                continue
            if live is None:
                setattr(cfg, n, new)
                continue
            for f in _dc.fields(new):
                if not f.name.startswith("_"):
                    setattr(live, f.name, getattr(new, f.name))
        if self.brain.party is not None and getattr(cfg, "party_cfg", None) is not None:
            self.brain.party.cfg = cfg.party_cfg
        if cfg.mode == "party" and getattr(cfg, "party_cfg", None) is not None:
            cfg.party_cfg.enabled = True

    def _cfg_to_design(self, cfg) -> dict:
        """Serialise a FarmConfig into the shape the console's settings sections expect."""
        sc = getattr(cfg, "summon_cfg", None)
        p100 = lambda f: round((f or 0) * 100)      # fraction -> percent for the UI

        pot = lambda pid, at, on: {"i": pid, "p": p100(at), "on": bool(on)}
        out = {
            "atk": [{"s": c.id, "cd": c.cooldown, "fin": p100(c.finish_below), "on": c.enabled, "cond": c.conditions}
                    for c in cfg.attack_keys if c.id],
            "deb": [{"s": c.id, "cd": c.cooldown, "on": c.enabled, "cond": c.conditions} for c in cfg.debuff_keys if c.id],
            "buf": [{"s": c.id, "tg": c.target, "cd": c.cooldown, "on": c.enabled, "cond": c.conditions} for c in cfg.buff_keys if c.id],
            "tog": [{"s": c.id, "on": c.enabled, "cond": c.conditions} for c in cfg.toggle_keys if c.id],
            "heal": [{"s": hh.id, "tg": hh.target, "hp": p100(hh.at), "cd": hh.cooldown, "on": hh.enabled, "cond": hh.conditions}
                     for hh in cfg.heal_keys if hh.id],
            "spoil": {"on": bool(cfg.spoil_id), "skill": cfg.spoil_id,
                      "npcs": list(cfg.spoil_npc_ids), "skip": list(cfg.spoil_skip_npc_ids),
                      "range": cfg.spoil_range,
                      "auto_sweep": cfg.auto_sweep, "sweep_id": cfg.sweep_id,
                      "festival": cfg.spoil_festival_id, "festival_min": cfg.spoil_festival_min,
                      "sweep_all": cfg.sweep_all, "sweep_all_range": cfg.sweep_all_range, "sweep_each": cfg.sweep_each,
                      "mode": getattr(cfg, "spoil_mode", "auto"),
                      "corpse": [{"s": sid, "cond": (getattr(cfg, "corpse_conditions", {}) or {}).get(sid, [])}
                                 for sid in cfg.corpse_skills],
                      "timeout": cfg.corpse_timeout},
            "pot": {"hp": pot(cfg.hp_potion_id, cfg.hp_potion_at, cfg.hp_potion_on),
                    "mp": pot(cfg.mp_potion_id, cfg.mp_potion_at, cfg.mp_potion_on),
                    "cp": pot(cfg.cp_potion_id, cfg.cp_potion_at, cfg.cp_potion_on),
                    "cd": getattr(cfg, "potion_cooldown", 12.0),
                    "herbs": cfg.herbs, "herb_range": cfg.herb_range,
                    "herb_mp_at": p100(cfg.herb_mp_at), "herb_support_first": cfg.herb_support_first,
                    "rest_mp_at": p100(cfg.rest_mp_at), "rest_mp_to": p100(cfg.rest_mp_to),
                    "rest_mp_party": bool(getattr(cfg, "rest_mp_party", True)),
                    "rest_pool_to": p100(getattr(cfg, "rest_pool_to", 0.0)),
                    "rest_spot": list(getattr(cfg, "rest_spot", None) or []),
                    "invocation_id": cfg.invocation_id, "invocation_at": p100(cfg.invocation_at),
                    "invocation_time": cfg.invocation_time},
            "shots": list(getattr(cfg, "soulshot_ids", [])),
            # which conditions STOP the farm rather than only showing a banner
            "safety": {**{k: k in (getattr(cfg, "stop_on", None) or ())
                          for k in ("dead", "no_potion", "no_shots", "overweight")},
                       "death": cfg.on_death, "death_wait": cfg.death_wait,
                       "session_min": cfg.session_minutes, "stop_level": cfg.stop_at_level,
                       "after": cfg.after_stop, "after_delay": cfg.after_stop_delay,
                       "brk_every": cfg.break_every_min, "brk_min": cfg.break_minutes,
                       "pw": {"on": cfg.player_watch, "names": list(cfg.player_names),
                              "range": cfg.player_range, "action": cfg.player_action,
                              "item": cfg.escape_item_id}},
            # patrol route (world coords), walked as a loop when `on`
            "wp": {"on": bool(getattr(cfg, "patrol", False)), "mode": cfg.patrol_mode,
                   "points": [dict(zip("xy", waypoint_xy(p)))
                              for p in (getattr(cfg, "waypoints", None) or [])]},
            "bitems": [{"i": b.id, "iv": round(b.interval / 60), "on": b.enabled}
                       for b in cfg.buff_items],
            "eitems": [{"i": e.id, "hp": p100(e.at), "cd": e.cooldown, "st": getattr(e, "stop", False)}
                       for e in cfg.emergency_items],
            "cures": [{"who": c.who, "eff": c.effect_id, "cat": getattr(c, "category", ""), "kind": c.kind, "id": c.id,
                       "cd": c.cooldown, "on": c.enabled} for c in getattr(cfg, "cures", [])],
            "intr": dict(getattr(cfg, "interrupt_on", {}) or {}),
            "dcats": [list(x) for x in debuffs.CATEGORIES] if debuffs.available() else [],
            "rules": [{"on": r.enabled, "when": r.when, "kind": r.kind, "id": r.id, "cmd": r.cmd,
                       "cd": r.cooldown} for r in getattr(cfg, "rules", [])],
            "sum": {
                "on": bool(sc and sc.enabled), "skill": sc.summon_skill_id if sc else 0,
                "resummon": bool(sc and sc.resummon), "attack": bool(sc and sc.attack),
                "player_attack": cfg.player_attack,
                "follow": cfg.follow_summon, "fdist": cfg.follow_distance,
                "engage": cfg.follow_engage_range, "melee": cfg.use_melee,
                "pole": bool(getattr(cfg, "pole_mode", False)), "pole_radius": cfg.pole_radius,
                "pole_min": cfg.pole_min_targets, "pole_back": cfg.pole_backstep,
                "pole_gather": cfg.pole_gather_s,
                "heal": sc.heal_skill_id if sc else 0, "hpct": p100(sc.heal_at if sc else 0),
                "epct": p100(sc.heal_emergency_at if sc else 0),
                "rech": sc.recharge_action_id if sc else 0, "mppct": p100(sc.recharge_at if sc else 0),
                # PetSkill everywhere (the loader's class): the design used to read `.action` while the
                # loader wrote `.action_id`, so the page failed with any summon skill configured, and an
                # edit swapped in a third class the controller could not read -> a tick error every tick.
                "off": [{"s": ps.action_id, "cd": ps.cooldown} for ps in (sc.skills if sc else [])],
                # the controller's own summon-buff list (player skills auto-applied to the summon on a
                # timer; tg 1 = select the summon first). Was YAML-only.
                "buffs": [{"a": ps.action_id, "cd": ps.cooldown, "tg": ps.target} for ps in (sc.buffs if sc else [])],
            },
            "loot": {"on": cfg.loot, "range": cfg.loot_range, "tries": cfg.loot_item_tries,
                     "skip": [int(x) for x in (getattr(cfg, "loot_skip_ids", None) or [])],
                     "maxTarget": cfg.max_range, "farm": cfg.farm_range,
                     "ex": list(cfg.exclude_npc_ids), "prio": list(cfg.priority_npc_ids),
                     "strict": getattr(cfg, "strict_nearest", False),
                     "raid": cfg.avoid_raidbosses,
                     "chest": cfg.avoid_chests, "defend": cfg.defend_excluded,
                     "champ": cfg.skip_champions,
                     "beast": cfg.beast_farm, "beast_spice": cfg.beast_spice,
                     "beast_stage": cfg.beast_kill_stage, "beast_every": cfg.beast_feed_every},
            "fish": {"on": getattr(cfg, "mode", "farm") == "fish", "cast": cfg.fish_skill_id,
                     "pump": cfg.pump_skill_id, "reel": cfg.reel_skill_id,
                     "engage": cfg.fish_engage_range, "delay": cfg.fish_recast_delay,
                     "shot": cfg.fish_shot_id, "react": cfg.fish_react_ms, "oops": cfg.fish_mistake_pct},
            "party": self._party_design(cfg),
            "assist": {"on": getattr(cfg, "mode", "farm") == "assist", "sweep": cfg.assist_sweep,
                       "walk": cfg.assist_sweep_walk, "range": cfg.assist_sweep_range, "loot": cfg.assist_loot,
                       "buffs": cfg.assist_buffs, "summon": cfg.assist_summon, "cures": cfg.assist_cures,
                       "idle": cfg.assist_idle_after, "key_toggle": cfg.assist_key_toggle,
                       "key_sweep": cfg.assist_key_sweep, "key_rebuff": cfg.assist_key_rebuff,
                       "hotkeys": self._hotkeys_available()},
            "mv": {"approach": cfg.approach, "stuck": cfg.stuck_seconds,
                   "geo": cfg.use_geodata, "geo_avail": self._geo_available(),
                   "map": bool(getattr(cfg, "debug_map", False))},
            # --- Advanced: the knobs the main tabs don't surface (were in the old Tk Settings) ---
            "rheal": [{"s": h.id, "hp": p100(h.at), "cd": h.cooldown, "on": h.enabled, "cond": h.conditions}
                      for h in cfg.rest_heals if h.id],
            "adv": {
                "max_z": cfg.max_z_diff, "add_range": cfg.add_range, "combat_hold": cfg.combat_hold,
                "attack_period": cfg.attack_key_period, "min_skill": cfg.min_skill_period,
                "cast_hold": cfg.cast_hold, "recenter": cfg.recenter_seconds,
                "loot_grace": cfg.loot_grace, "only_hostile": cfg.attack_only_hostile,
                "buff_min_mp": p100(cfg.buff_min_mp), "buff_refresh": cfg.buff_refresh_at, "dance_rounds": cfg.dance_rounds,
                "combat_buffs": cfg.combat_buffs,
                "buff_cast": cfg.buff_cast_time, "care_streak": cfg.care_max_streak,
            },
            "spac": {
                "attack_period": sc.attack_period if sc else 3.0,
                "resummon_cd": sc.resummon_cooldown if sc else 8.0,
                "resummon_hold": sc.resummon_cast_hold if sc else 4.0,
                "heal_cd": sc.heal_cooldown if sc else 3.0,
                "recharge_cd": sc.recharge_cooldown if sc else 5.0,
                "period": sc.period if sc else 1.0,
                "stuck": cfg.summon_stuck_seconds,
            },
            # the co-pilot server profile (paranoia, GM patterns, friends, whisper replies) -- None
            # when the layer is off. Applied live and saved to servers/<name>.yaml.
            "cp": self.copilot.profile_design() if self.copilot is not None else None,
        }
        return out

    @staticmethod
    def _carry(new_list, old_list, attrs):
        """Rebuilt role rows keep what the PAGE does not send, from the old row with the same skill
        id: the cooldown clock, the server's reuse clock, min_target_hp, a heal's cooldown when the
        page left it out. And the rows the page never shows at all -- F-key rows (id 0, a key) --
        are kept as they were. (Every Apply re-sends the whole config; each one used to reset
        these, and the next save wrote the loss to farm.yaml -- code review 2026-09-26.)"""
        old = {}
        for o in old_list:
            if getattr(o, "id", 0):
                old.setdefault(o.id, o)
        for n in new_list:
            p = old.get(getattr(n, "id", 0))
            if p is None:
                continue
            for a in attrs:
                if hasattr(p, a):
                    setattr(n, a, getattr(p, a))
        return list(new_list) + [o for o in old_list if not getattr(o, "id", 0) and getattr(o, "vk", 0)]

    @staticmethod
    def _keep(new_list, old_list, key_attr, timer_attr):
        """Carry a timing field (_last cooldown clock / _next timer) from the OLD list to the NEW one,
        matched by key_attr (id/action). So rebuilding a role on a config edit doesn't reset cooldowns
        and re-fire skills. Entries with no match keep their fresh (0) timer -- fine for casts."""
        old = {}
        for o in old_list:
            old.setdefault(getattr(o, key_attr), o)
        for n in new_list:
            prev = old.get(getattr(n, key_attr))
            if prev is not None:
                setattr(n, timer_attr, getattr(prev, timer_attr))
        return new_list

    def _config_apply(self, body: dict) -> dict:
        """Apply a design-shaped config dict to the LIVE config. One section may be sent at a time
        (`{section:'skills', data:{...}}`) or the whole thing. Mutates in place so the running brain
        and the summon controller (which share these objects) see the change immediately."""
        cfg = self.brain.cfg
        sc = getattr(cfg, "summon_cfg", None)
        d = body.get("data", body)
        frac = lambda v: max(0.0, min(1.0, (v or 0) / 100.0))   # UI percent -> fraction

        def sk(sid):                       # resolve a skill name so brain logs read nicely
            return names.skill_name(int(sid)) or ""

        # CRITICAL: carry each entry's cooldown/timer state across the rebuild, matched by id. Without
        # this every config edit recreates the lists with fresh timers (_last=0 = "ready now", _next=0
        # = "due now"), which re-fires self-buffs and, worst of all, BURNS timed buff-item consumables
        # on every unrelated edit. Preserving the timers means an edit changes only what you edited.
        switches = {}                                     # party / assist / fish -> on?  (resolved at the end)
        en = lambda r: bool(r.get("on", True))            # per-skill enable (new UI rows send on=false)
        cn = lambda r: list(r.get("cond", []))            # behavior conditions (AND-gates)
        clocks = ("_last", "_ready_at")
        if "atk" in d:
            cfg.attack_keys = self._carry(
                [Cast(id=int(r["s"]), cooldown=float(r.get("cd", 0)), finish_below=frac(r.get("fin", 0)),
                      name=sk(r["s"]), enabled=en(r), conditions=cn(r)) for r in d["atk"] if r.get("s")],
                cfg.attack_keys, clocks + ("min_target_hp",))
        if "deb" in d:
            cfg.debuff_keys = self._carry(
                [Cast(id=int(r["s"]), cooldown=float(r.get("cd", 0)), name=sk(r["s"]), enabled=en(r), conditions=cn(r))
                 for r in d["deb"] if r.get("s")], cfg.debuff_keys, clocks + ("min_target_hp",))
        if "buf" in d:
            cfg.buff_keys = self._carry(
                [Cast(id=int(r["s"]), target=int(r.get("tg", 0)), cooldown=float(r.get("cd", 0)),
                      name=sk(r["s"]), enabled=en(r), conditions=cn(r)) for r in d["buf"] if r.get("s")],
                cfg.buff_keys, clocks)
        if "tog" in d:
            cfg.toggle_keys = self._carry(
                [Cast(id=int(r["s"]), name=sk(r["s"]), enabled=en(r), conditions=cn(r)) for r in d["tog"] if r.get("s")],
                cfg.toggle_keys, clocks)
        if "heal" in d:
            rows = d["heal"]
            heals = [Heal(id=int(r["s"]), target=int(r.get("tg", 0)), at=frac(r.get("hp", 50)),
                          cooldown=float(r["cd"]) if r.get("cd") is not None else -1.0,
                          name=sk(r["s"]), enabled=en(r), conditions=cn(r)) for r in rows if r.get("s")]
            olds = {h.id: h for h in cfg.heal_keys if h.id}
            for h in heals:                           # a page without the cooldown keeps the old one
                if h.cooldown < 0:
                    h.cooldown = olds[h.id].cooldown if h.id in olds else 3.0
            cfg.heal_keys = self._carry(heals, cfg.heal_keys, clocks)
        if "spoil" in d:
            sp = d["spoil"]
            cfg.spoil_id = int(sp.get("skill", 0)) if sp.get("on") else 0
            if "npcs" in sp:
                cfg.spoil_npc_ids = [int(x) for x in sp.get("npcs", [])]
            if "skip" in sp:
                cfg.spoil_skip_npc_ids = [int(x) for x in sp.get("skip", [])]
            if "auto_sweep" in sp:
                cfg.auto_sweep = bool(sp["auto_sweep"])
            if "sweep_id" in sp:
                cfg.sweep_id = int(sp["sweep_id"])
            if "festival" in sp:
                cfg.spoil_festival_id = int(sp["festival"] or 0)
            if "festival_min" in sp:
                cfg.spoil_festival_min = int(max(1, min(12, int(sp["festival_min"] or 3))))
            if "sweep_all" in sp:
                cfg.sweep_all = bool(sp["sweep_all"])
            if "sweep_each" in sp:
                cfg.sweep_each = bool(sp["sweep_each"])
            if "mode" in sp and sp["mode"] in ("auto", "festival", "spoil"):
                cfg.spoil_mode = sp["mode"]
            if "sweep_all_range" in sp:
                cfg.sweep_all_range = int(max(60, min(1500, int(sp["sweep_all_range"] or 300))))
            if "range" in sp:
                cfg.spoil_range = int(sp["range"])
            cfg.corpse_skills = [int(c["s"]) for c in sp.get("corpse", []) if c.get("s")]
            cfg.corpse_conditions = {int(c["s"]): list(c.get("cond") or []) for c in sp.get("corpse", []) if c.get("s")}
            cfg.corpse_timeout = float(sp.get("timeout", cfg.corpse_timeout))
        if "pot" in d:
            pp = d["pot"]
            if "herbs" in pp:
                cfg.herbs = bool(pp["herbs"])
            if "herb_range" in pp:
                cfg.herb_range = int(max(50, min(600, int(pp["herb_range"] or 200))))
            if "herb_mp_at" in pp:
                cfg.herb_mp_at = frac(pp["herb_mp_at"])
            if "invocation_id" in pp:
                cfg.invocation_id = int(pp["invocation_id"] or 0)
            if "invocation_at" in pp:
                cfg.invocation_at = frac(pp["invocation_at"])
            if "invocation_time" in pp:
                cfg.invocation_time = max(5.0, min(120.0, float(pp["invocation_time"] or 30)))
            if "herb_support_first" in pp:
                cfg.herb_support_first = bool(pp["herb_support_first"])
            if "rest_mp_at" in pp:
                cfg.rest_mp_at = frac(pp["rest_mp_at"])
            if "rest_mp_party" in pp:
                cfg.rest_mp_party = bool(pp["rest_mp_party"])
            if "rest_mp_to" in pp:
                cfg.rest_mp_to = max(frac(pp["rest_mp_to"]), 0.1)
            if "rest_pool_to" in pp:
                cfg.rest_pool_to = frac(pp["rest_pool_to"])
            cfg.hp_potion_id = int(pp["hp"]["i"]); cfg.hp_potion_at = frac(pp["hp"]["p"])
            cfg.mp_potion_id = int(pp["mp"]["i"]); cfg.mp_potion_at = frac(pp["mp"]["p"])
            cfg.cp_potion_id = int(pp["cp"]["i"]); cfg.cp_potion_at = frac(pp["cp"]["p"])
            cfg.hp_potion_on = bool(pp["hp"].get("on", True))
            cfg.mp_potion_on = bool(pp["mp"].get("on", True))
            cfg.cp_potion_on = bool(pp["cp"].get("on", True))
            if "cd" in pp:
                cfg.potion_cooldown = max(0.0, float(pp["cd"] or 0))
        if "shots" in d:
            cfg.soulshot_ids = [int(x) for x in d["shots"]]
        if "safety" in d:
            sf = d["safety"]
            if "death" in sf:
                cfg.on_death = sf["death"] if sf["death"] in ("hold", "stop", "village") else "stop"
                sf["dead"] = cfg.on_death == "stop"      # the console's stop_on mirror
            cfg.stop_on = [k for k in ("dead", "no_potion", "no_shots", "overweight") if sf.get(k)]
            if "death_wait" in sf:
                cfg.death_wait = max(0.0, float(sf["death_wait"] or 0))
            if "session_min" in sf:
                cfg.session_minutes = max(0.0, float(sf["session_min"] or 0))
            if "stop_level" in sf:
                cfg.stop_at_level = max(0, int(sf["stop_level"] or 0))
            if "after" in sf:
                cfg.after_stop = sf["after"] if sf["after"] in ("none", "restart", "logout") else "none"
            if "after_delay" in sf:
                cfg.after_stop_delay = max(0.0, float(sf["after_delay"] or 0))
            if "brk_every" in sf:
                cfg.break_every_min = max(0.0, float(sf["brk_every"] or 0))
            if "brk_min" in sf:
                cfg.break_minutes = max(1.0, float(sf["brk_min"] or 5))
            if "pw" in sf:
                pw = sf["pw"]
                cfg.player_watch = bool(pw.get("on", cfg.player_watch))
                if "names" in pw:
                    cfg.player_names = [str(x).strip() for x in pw["names"] if str(x).strip()]
                if "range" in pw:
                    cfg.player_range = max(0, int(pw["range"] or 0))
                if "action" in pw:
                    cfg.player_action = pw["action"] if pw["action"] in ("alert", "stop", "escape") else "alert"
                if "item" in pw:
                    cfg.escape_item_id = int(pw["item"] or 0)
        if "wp" in d:
            w = d["wp"]
            # ONLY re-anchor when the route itself actually changed. The console posts the WHOLE
            # config on every edit, so this block runs even when you only touched a skill -- and
            # clearing the anchor there re-centres the farm circle on wherever you happen to be
            # standing, quietly moving the spot you set out to farm.
            norm = lambda ps: [waypoint_xy(p) for p in (ps or [])]
            before = (norm(cfg.waypoints), bool(cfg.patrol))
            if "points" in w:
                cfg.waypoints = [[int(p["x"]), int(p["y"])] for p in w["points"]]
            if "on" in w:
                cfg.patrol = bool(w["on"])
            if w.get("mode") in ("pingpong", "loop"):
                cfg.patrol_mode = w["mode"]
            after = (norm(cfg.waypoints), bool(cfg.patrol))
            if before != after:
                # the index could otherwise dangle past a shortened list; re-join at the nearest point
                self.brain._anchor = None
        if "bitems" in d:
            now = time.monotonic()
            old_bi = {}
            for b in cfg.buff_items:
                old_bi.setdefault(b.id, b)
            new_bi = []
            for r in d["bitems"]:
                iid = int(r["i"])
                if not iid:
                    continue
                bi = BuffItem(id=iid, interval=float(r.get("iv", 55)) * 60,
                              enabled=bool(r.get("on", True)), name=names.item_name(iid) or "")
                prev = old_bi.get(iid)
                # An EDIT must NEVER burn a buff potion as a side effect. Keep an existing item's
                # running schedule, but if that schedule is already DUE (prev._next <= now -- e.g. the
                # item was just enabled, or hasn't fired yet this session), defer it a full interval
                # instead of letting the very next tick consume it. A newly added item also waits a
                # full interval. Net: after any config change, every buff item's next use is in the
                # future, so touching settings can't drink a potion. (Use "Recast now" for an
                # immediate, deliberate use.)
                bi._next = prev._next if (prev is not None and prev._next > now) else now + bi.interval
                new_bi.append(bi)
            cfg.buff_items = new_bi
        if "rules" in d:
            new_rules = [Rule(enabled=bool(r.get("on", True)), when=list(r.get("when", [])),
                              kind=str(r.get("kind", "skill")), id=int(r.get("id", 0) or 0),
                              cmd=str(r.get("cmd", "")), cooldown=float(r.get("cd", 2.0)))
                         for r in d["rules"]]
            # the cooldown clocks survive an Apply, matched by what the rule does (kind, id, command):
            # a fresh clock is 'ready now', and an item rule was used again on every unrelated edit
            clocks = {}
            for r in cfg.rules:
                clocks.setdefault((r.kind, r.id, r.cmd), []).append(r._last)
            for r in new_rules:
                left = clocks.get((r.kind, r.id, r.cmd))
                if left:
                    r._last = left.pop(0)
            cfg.rules = new_rules
        if "cures" in d:
            cfg.cures = self._keep(
                [Cure(effect_id=int(r.get("eff") or 0), kind=str(r.get("kind", "self")), id=int(r.get("id") or 0),
                      who=str(r.get("who", "me")), cooldown=float(r.get("cd", 5)), enabled=bool(r.get("on", True)),
                      name=names.skill_name(int(r.get("id") or 0)) or "", category=str(r.get("cat") or ""))
                 for r in d["cures"] if r.get("eff") or r.get("cat")], getattr(cfg, "cures", []), "effect_id", "_last")
        if "intr" in d and isinstance(d["intr"], dict):
            cfg.interrupt_on = {str(k): bool(v) for k, v in d["intr"].items()}
        if "eitems" in d:
            cfg.emergency_items = self._keep(
                [EmergencyItem(id=int(r["i"]), at=frac(r.get("hp", 30)), cooldown=float(r.get("cd", 10)),
                               name=names.item_name(int(r["i"])) or "", stop=bool(r.get("st", False)))
                 for r in d["eitems"] if r.get("i")], cfg.emergency_items, "id", "_last")
        if "sum" in d:
            # the FIGHTING STYLE lives in this section but is not the summon's: apply it even when
            # the character has no summon config (a dwarf with a polearm)
            su = d["sum"]
            if "melee" in su:
                cfg.use_melee = bool(su["melee"])
            if "pole" in su:
                cfg.pole_mode = bool(su["pole"])
            for key, attr, conv in (("pole_radius", "pole_radius", int), ("pole_min", "pole_min_targets", int),
                                    ("pole_back", "pole_backstep", int), ("pole_gather", "pole_gather_s", float)):
                if key in su:
                    try:
                        setattr(cfg, attr, conv(su[key] or 0))
                    except (TypeError, ValueError):
                        pass
        if "sum" in d and sc is not None:
            su = d["sum"]
            sc.enabled = bool(su.get("on"))
            sc.summon_skill_id = int(su.get("skill", 0))
            sc.resummon = bool(su.get("resummon", True))
            sc.attack = bool(su.get("attack", True))
            sc.heal_skill_id = int(su.get("heal", 0))
            sc.heal_at = frac(su.get("hpct", 60))
            sc.heal_emergency_at = frac(su.get("epct", 25))
            sc.recharge_action_id = int(su.get("rech", 0))
            sc.recharge_at = frac(su.get("mppct", 50))
            if "off" in su:
                old = {p.action_id: p for p in sc.skills}
                sc.skills = self._keep(
                    [PetSkill(int(o["s"]), float(o.get("cd") or (old[int(o["s"])].cooldown if int(o["s"]) in old else 5.0)))
                     for o in su.get("off", []) if o.get("s")], sc.skills, "action_id", "_next")
            if "buffs" in su:
                sc.buffs = self._keep(
                    [PetSkill(int(o["a"]), float(o.get("cd") or 1200.0), int(o.get("tg", 0) or 0))
                     for o in su.get("buffs", []) if o.get("a")], sc.buffs, "action_id", "_next")
            cfg.follow_summon = bool(su.get("follow", cfg.follow_summon))
            cfg.follow_distance = int(su.get("fdist", cfg.follow_distance))
            cfg.follow_engage_range = int(su.get("engage", cfg.follow_engage_range))
            if "player_attack" in su:
                cfg.player_attack = bool(su["player_attack"])
        if "loot" in d:
            lt = d["loot"]
            cfg.loot = bool(lt.get("on", cfg.loot))
            cfg.loot_range = int(lt.get("range", cfg.loot_range))
            cfg.loot_item_tries = int(lt.get("tries", cfg.loot_item_tries))
            if "skip" in lt:
                cfg.loot_skip_ids = [int(x) for x in lt["skip"]]
            cfg.max_range = int(lt.get("maxTarget", cfg.max_range))
            cfg.farm_range = int(lt.get("farm", cfg.farm_range))
            cfg.exclude_npc_ids = [int(x) for x in lt.get("ex", [])]
            if "prio" in lt:
                cfg.priority_npc_ids = [int(x) for x in lt["prio"]]
            if "strict" in lt:
                cfg.strict_nearest = bool(lt["strict"])
            cfg.avoid_raidbosses = bool(lt.get("raid", cfg.avoid_raidbosses))
            cfg.avoid_chests = bool(lt.get("chest", cfg.avoid_chests))
            cfg.defend_excluded = bool(lt.get("defend", cfg.defend_excluded))
            cfg.skip_champions = bool(lt.get("champ", cfg.skip_champions))
            cfg.beast_farm = bool(lt.get("beast", cfg.beast_farm))
            if str(lt.get("beast_spice", "")) in ("auto", "golden", "crystal"):
                cfg.beast_spice = str(lt["beast_spice"])
            if "beast_stage" in lt:
                cfg.beast_kill_stage = max(1, min(3, int(lt["beast_stage"] or 3)))
            if "beast_every" in lt:
                cfg.beast_feed_every = max(1.0, min(10.0, float(lt["beast_every"] or 2.5)))
        if "rheal" in d:
            cfg.rest_heals = self._keep(
                [Heal(id=int(r["s"]), target=0, at=frac(r.get("hp", 70)), cooldown=float(r.get("cd", 3)),
                      name=sk(r["s"]), enabled=en(r), conditions=cn(r)) for r in d["rheal"] if r.get("s")],
                cfg.rest_heals, "id", "_last")
        if "adv" in d:
            a = d["adv"]
            cfg.max_z_diff = int(a.get("max_z", cfg.max_z_diff))
            cfg.add_range = int(a.get("add_range", cfg.add_range))
            cfg.combat_hold = float(a.get("combat_hold", cfg.combat_hold))
            cfg.attack_key_period = float(a.get("attack_period", cfg.attack_key_period))
            cfg.min_skill_period = float(a.get("min_skill", cfg.min_skill_period))
            cfg.cast_hold = float(a.get("cast_hold", cfg.cast_hold))
            cfg.recenter_seconds = float(a.get("recenter", cfg.recenter_seconds))
            cfg.loot_grace = float(a.get("loot_grace", cfg.loot_grace))
            cfg.attack_only_hostile = bool(a.get("only_hostile", cfg.attack_only_hostile))
            cfg.buff_min_mp = frac(a.get("buff_min_mp", cfg.buff_min_mp * 100))
            cfg.buff_refresh_at = float(a.get("buff_refresh", cfg.buff_refresh_at))
            if "dance_rounds" in a:
                cfg.dance_rounds = bool(a["dance_rounds"])
            if "combat_buffs" in a:
                cfg.combat_buffs = bool(a["combat_buffs"])
            cfg.buff_cast_time = float(a.get("buff_cast", cfg.buff_cast_time))
            cfg.care_max_streak = max(0, int(a.get("care_streak", cfg.care_max_streak) or 0))
            try:                       # keep the frame's cast-hold in sync with the edited value
                self.brain.frame._cast_default_hold = cfg.cast_hold
            except Exception:
                pass
        if "spac" in d and sc is not None:
            sp = d["spac"]
            sc.attack_period = float(sp.get("attack_period", sc.attack_period))
            sc.resummon_cooldown = float(sp.get("resummon_cd", sc.resummon_cooldown))
            sc.resummon_cast_hold = float(sp.get("resummon_hold", sc.resummon_cast_hold))
            sc.heal_cooldown = float(sp.get("heal_cd", sc.heal_cooldown))
            sc.recharge_cooldown = float(sp.get("recharge_cd", sc.recharge_cooldown))
            sc.period = float(sp.get("period", sc.period))
            cfg.summon_stuck_seconds = float(sp.get("stuck", cfg.summon_stuck_seconds))
        if d.get("cp") and self.copilot is not None:
            # the API key is not a profile field: it goes to .env, and only when a value was typed
            # (an empty box means 'keep'); the forget switch removes it
            key = str(d["cp"].get("api_key") or "").strip()
            if key:
                self.copilot.set_api_key(key)
            elif d["cp"].get("api_key_forget"):
                self.copilot.set_api_key("")
            changed = self.copilot.update_profile(d["cp"])
            if changed and body.get("save"):
                try:
                    from .copilot.profile import save_profile
                    save_profile(self.copilot.profile)
                except Exception as e:
                    logging.getLogger("l2bot.web").warning("co-pilot profile save failed: %s", e)
        if "party" in d:
            if "on" in d["party"]:
                switches["party"] = bool(d["party"]["on"])
            self._party_apply(cfg, {k: v for k, v in d["party"].items() if k != "on"})
        if "assist" in d:
            a = d["assist"]
            if "on" in a:
                switches["assist"] = bool(a["on"])
            for key, attr in (("sweep", "assist_sweep"), ("walk", "assist_sweep_walk"), ("loot", "assist_loot"),
                              ("buffs", "assist_buffs"), ("summon", "assist_summon"), ("cures", "assist_cures")):
                if key in a:
                    setattr(cfg, attr, bool(a[key]))
            if "range" in a:
                cfg.assist_sweep_range = int(max(60, min(1500, float(a["range"] or 300))))
            if "idle" in a:
                cfg.assist_idle_after = float(max(0.3, min(10.0, float(a["idle"] or 1.5))))
            for key, attr in (("key_toggle", "assist_key_toggle"), ("key_sweep", "assist_key_sweep"),
                              ("key_rebuff", "assist_key_rebuff")):
                if key in a:
                    setattr(cfg, attr, str(a[key] or "").strip()[:12])
        if "fish" in d:
            fi = d["fish"]
            if "on" in fi:
                switches["fish"] = bool(fi["on"])
            for key, attr in (("cast", "fish_skill_id"), ("pump", "pump_skill_id"), ("reel", "reel_skill_id"),
                              ("engage", "fish_engage_range"), ("shot", "fish_shot_id")):
                if key in fi:
                    setattr(cfg, attr, max(0, int(fi[key] or 0)))
            if "delay" in fi:
                cfg.fish_recast_delay = max(0.0, float(fi["delay"] or 0))
            if "react" in fi:
                cfg.fish_react_ms = int(max(100, min(700, float(fi["react"] or 350))))
            if "oops" in fi:
                cfg.fish_mistake_pct = max(0.0, min(30.0, float(fi["oops"] or 0)))
        if "mv" in d:
            mv = d["mv"]
            cfg.approach = int(mv.get("approach", cfg.approach))
            cfg.stuck_seconds = float(mv.get("stuck", cfg.stuck_seconds))
            if "map" in mv:
                cfg.debug_map = bool(mv["map"])
            if "geo" in mv:
                want = bool(mv["geo"])
                cfg.use_geodata = want
                # load geodata on first enable so the brain's _geo picks it up without a restart
                if want and getattr(self.brain, "_geo", None) is None:
                    try:
                        from .geodata import GeoData
                        self.brain._geo = GeoData(cfg.geodata_source or None)
                    except Exception:
                        self.brain._geo = None

        if switches:
            self._resolve_mode(cfg, switches)

        if body.get("save") and self.save_cb:
            try:
                self.save_cb(cfg)
            except Exception as e:
                logging.getLogger("l2bot.web").warning("save failed: %s", e)
                return {"ok": True, "saved": False, "error": str(e)}
        return {"ok": True, "saved": bool(body.get("save") and self.save_cb)}

    def _teams_dir(self):
        from pathlib import Path as _P
        base = self.profiles_dir or _P("profiles")
        return _P(base) / "teams"

    _TARGET_LISTS = {"prio": "priority_npc_ids", "spoil": "spoil_npc_ids", "ex": "exclude_npc_ids",
                     "nospoil": "spoil_skip_npc_ids"}

    def _targets(self, body: dict) -> dict:
        """{type: targets, list: prio|spoil|ex, ids: [npc ids], mode: add|set|remove} -- the Craft
        Planner's "send to bot". Live at once and saved like any edit. A mob put on the priority or
        spoil list is taken off 'never attack' (and the other way round): both at once is a contradiction."""
        cfg = self.brain.cfg
        lst = str(body.get("list") or "")
        attr = self._TARGET_LISTS.get(lst)
        if attr is None:
            return {"ok": False, "error": "list must be prio, spoil, nospoil or ex"}
        ids = []
        for x in body.get("ids") or []:
            try:
                n = int(x)
            except (TypeError, ValueError):
                continue
            if 0 < n < 10_000_000 and n not in ids:
                ids.append(n)
        ids = ids[:100]
        mode = str(body.get("mode") or "add")
        cur = [int(x) for x in getattr(cfg, attr, []) or []]
        if mode == "set":
            new = ids
        elif mode == "remove":
            new = [x for x in cur if x not in ids]
        else:
            new = cur + [x for x in ids if x not in cur]
        setattr(cfg, attr, new)
        if mode != "remove":
            others = {"ex": ("priority_npc_ids", "spoil_npc_ids"), "spoil": ("exclude_npc_ids", "spoil_skip_npc_ids"),
                      "nospoil": ("spoil_npc_ids",)}.get(lst, ("exclude_npc_ids",))
            for o in others:
                setattr(cfg, o, [x for x in getattr(cfg, o, []) or [] if x not in ids])
        if self.save_cb:
            try:
                self.save_cb(cfg)
            except Exception:
                pass
        logging.getLogger("l2bot.web").info("targets: %s %s %s (planner)", lst, mode, ids)
        return {"ok": True, "list": lst, "ids": new,
                "names": [names.npc_name(x) or str(x) for x in new]}

    def _team(self, body: dict) -> dict:
        """/api/team POST: {action: cmd, port, type: start|stop} | {action: load, team, assign: {port: member}}
        | {action: save, name, note, members: [{role, profile, label}]} | {action: delete, name}."""
        from . import team
        a = body.get("action")
        if a == "cmd":
            return {"ok": True, "result": team.command(int(body.get("port") or 0), str(body.get("type") or ""))}
        if a == "targets":                         # the Craft Planner: monsters onto ANY bot's lists
            port = int(body.get("port") or 0)
            if port not in team.PORTS:
                return {"ok": False, "error": "not a bot port"}
            return team._post(port, "/api/command", {"type": "targets", "list": body.get("list"),
                                                     "ids": body.get("ids") or [], "mode": body.get("mode") or "add"})
        if a == "load":
            return {"ok": True, "report": team.load_team(self._teams_dir(), str(body.get("team") or ""), body.get("assign") or {})}
        if a == "save":
            return {"ok": True, "team": team.save_team(self._teams_dir(), str(body.get("name") or ""),
                                                       body.get("members") or [], str(body.get("note") or ""))}
        if a == "delete":
            f = self._teams_dir() / (team._safe(str(body.get("name") or "")) + ".json")
            if f.is_file():
                f.unlink()
            return {"ok": True}
        return {"ok": False, "error": "unknown team action %r" % a}

    def _duo(self, body: dict) -> dict:
        """DUO SETUP (duo.py): {role: support|leader, partner, overwrite, both, save}. With `both`,
        the partner's own console applies the mirror role -- found through the companion link --
        so one click sets up the pair. Returns every change, per side."""
        from . import duo
        role, partner = str(body.get("role") or ""), str(body.get("partner") or "").strip()
        overwrite = bool(body.get("overwrite"))
        out = {"ok": True, "me": duo.setup(self.brain, role, partner, overwrite, link_only=bool(body.get("link_only")))}
        if body.get("save", True) and self.save_cb:
            self.save_cb(self.brain.cfg)
        if body.get("both"):
            link = getattr(getattr(self.brain, "party", None), "link", None)
            port = getattr(link, "_port_of", {}).get(partner.lower()) if link is not None else None
            if not port:
                out["partner"] = ["%s's bot is not running on this machine -- set it up in its own console" % partner]
            else:
                import json as _json, urllib.request as _ur
                me = (self.brain.frame.read().char_name or "").strip(chr(0) + " ")
                req = _ur.Request("http://127.0.0.1:%d/api/duo" % port, method="POST",
                                  data=_json.dumps({"role": "leader" if role == "support" else "support",
                                                    "partner": me, "overwrite": overwrite,
                                                    "save": body.get("save", True)}).encode(),
                                  headers={"Content-Type": "application/json"})
                try:
                    with _ur.urlopen(req, timeout=5) as r:
                        res = _json.loads(r.read())
                    out["partner"] = res.get("me") or [res.get("error") or "no answer"]
                except Exception as e:
                    out["partner"] = ["could not reach %s's console: %s" % (partner, e)]
        return out

    # --- profiles (named farm.yaml snapshots in profiles/) ------------------
    @staticmethod
    def _resolve_mode(cfg, switches: dict) -> None:
        """ONE mode from the party / assist / fish switches. The page sends every switch with each
        Apply, so the one the user just turned on is the one that is on and is NOT the current mode;
        one turned off that is the current mode falls back to farm. (Three fixed-order setters, each
        turning only itself on, silently undid e.g. fish -> party.)"""
        cur = getattr(cfg, "mode", "farm")
        on = [m for m in ("party", "assist", "fish") if switches.get(m)]
        if cur in switches and not switches[cur]:
            cur = "farm"
        fresh = [m for m in on if m != cur]
        cfg.mode = fresh[0] if fresh else (cur if (cur in on or cur == "farm") else "farm")
        if cfg.mode == "party":
            pc = getattr(cfg, "party_cfg", None)
            if pc is not None:
                pc.enabled = True

    def _remember_active(self) -> None:
        try:
            (self.profiles_dir / (".active-" + self.instance if self.instance else ".active")).write_text(self._active_profile, encoding="utf-8")
        except Exception:
            pass

    def _profiles_list(self) -> dict:
        items = []
        if self.profiles_dir and self.profiles_dir.is_dir():
            items = sorted(p.stem for p in self.profiles_dir.glob("*.yaml"))
        return {"active": self._active_profile, "list": [{"name": n} for n in items]}

    def _profiles_action(self, body: dict) -> dict:
        import shutil
        if not (self.profiles_dir and self.cfg_path):
            return {"ok": False, "error": "profiles not configured"}
        self.profiles_dir.mkdir(parents=True, exist_ok=True)
        action = body.get("action")
        name = (body.get("name") or "").strip()
        safe = "".join(c for c in name if c.isalnum() or c in " _-").strip()   # no path tricks
        target = self.profiles_dir / (safe + ".yaml")
        if action in ("save", "save_as"):
            # save    = overwrite an existing profile with the CURRENT settings (update in place)
            # save_as = same write, used for creating a new named profile
            if not safe:
                return {"ok": False, "error": "empty name"}
            if self.save_cb:
                self.save_cb(self.brain.cfg)                 # flush live cfg to farm.yaml first
            if self.cfg_path.is_file():
                shutil.copyfile(self.cfg_path, target)
            self._active_profile = safe
            self._remember_active()
            logging.getLogger("l2bot.web").info("profile %s: %s",
                                                "updated" if action == "save" else "saved", safe)
        elif action == "new":
            # NEW profile: every setting at its default (or a copy of another profile, `from`),
            # written under the new name and made active -- the current character's setup is left
            # alone (a 'Save as' copied it, and a new character then needed dozens of switches off)
            if not safe:
                return {"ok": False, "error": "empty name"}
            if target.is_file():
                return {"ok": False, "error": "a profile named %s already exists" % safe}
            from . import config_io
            src = "".join(c for c in str(body.get("from") or "") if c.isalnum() or c in " _-").strip()
            if src:
                srcf = self.profiles_dir / (src + ".yaml")
                if not srcf.is_file():
                    return {"ok": False, "error": "no such profile to start from: %s" % src}
                shutil.copyfile(srcf, target)
            else:
                config_io.write_document(target, config_io.default_document())
            logging.getLogger("l2bot.web").info("profile created: %s (%s)", safe, ("from " + src) if src else "defaults")
            return self._profiles_action({"action": "load", "name": safe})
        elif action == "load":
            if not target.is_file():
                return {"ok": False, "error": "no such profile"}
            shutil.copyfile(target, self.cfg_path)           # make it the active farm.yaml
            if self.load_cb:
                fresh = self.load_cb()                       # parse it, then apply to the LIVE cfg
                self._load_into_live(fresh)
            self._active_profile = safe
            self._remember_active()
            logging.getLogger("l2bot.web").info("profile loaded: %s -- all settings swapped", safe)
        elif action == "delete":
            if target.is_file():
                target.unlink()
            if self._active_profile == safe:
                self._active_profile = ""
                self._remember_active()
            logging.getLogger("l2bot.web").info("profile deleted: %s", safe)
        else:
            return {"ok": False, "error": f"unknown profile action {action!r}"}
        return {"ok": True, "active": self._active_profile}

    # --- helpers ------------------------------------------------------------
    # --- party (support role) -----------------------------------------------------------
    def _party_design(self, cfg) -> dict:
        pc = getattr(cfg, "party_cfg", None)
        if pc is None:
            from .party import PartyConfig
            pc = cfg.party_cfg = PartyConfig()
        return {"on": getattr(cfg, "mode", "farm") == "party", "enabled": pc.enabled, "follow": pc.follow,
                "follow_distance": pc.follow_distance, "cast_range": pc.cast_range,
                "heal": pc.heal_skill_id, "heal_at": round(pc.heal_at * 100), "heal_cd": pc.heal_cooldown,
                "crit": pc.crit_heal_skill_id, "crit_at": round(pc.crit_heal_at * 100), "crit_cd": pc.crit_heal_cooldown,
                "res": pc.res_skill_id, "res_wait": pc.res_wait,
                "recharge": pc.recharge_skill_id, "recharge_at": round(pc.recharge_at * 100), "recharge_who": pc.recharge_who,
                "recharge_to": round(pc.recharge_to * 100), "members": self._party_names(),
                "recharge_cd": pc.recharge_cooldown,
                "buffs": [{"skill": b.skill_id, "refresh": b.refresh_at, "who": b.who, "cd": b.cooldown, "on": b.enabled} for b in pc.buffs],
                "rounds": pc.buff_rounds, "top_up": round(pc.round_top_up * 100), "heal_in_farm": pc.heal_in_farm,
                "recharge_keep": round(pc.recharge_keep * 100),
                "cures": pc.cures, "assist": pc.assist, "assist_range": pc.assist_range, "attack": pc.attack,
                "protect": pc.protect, "protect_at": round(pc.protect_at * 100),
                "hold_dead": pc.hold_dead, "hold_dead_max": pc.hold_dead_max,
                "accept_from": ", ".join(pc.accept_from),
                "companions": ", ".join(getattr(pc, "companions", []) or [])}

    def _party_apply(self, cfg, p: dict) -> None:
        from .party import PartyConfig, PartyBuff
        pc = getattr(cfg, "party_cfg", None) or PartyConfig()
        cfg.party_cfg = pc
        if "on" in p:
            if p["on"]:
                cfg.mode = "party"
                pc.enabled = True
            elif getattr(cfg, "mode", "farm") == "party":
                cfg.mode = "farm"
        if "enabled" in p:
            pc.enabled = bool(p["enabled"])
        for key, attr, conv in (("follow", "follow", str), ("follow_distance", "follow_distance", int), ("cast_range", "cast_range", int),
                                ("heal", "heal_skill_id", int), ("heal_cd", "heal_cooldown", float), ("recharge", "recharge_skill_id", int),
                                ("crit", "crit_heal_skill_id", int), ("crit_cd", "crit_heal_cooldown", float),
                                ("res", "res_skill_id", int), ("res_wait", "res_wait", float),
                                ("recharge_who", "recharge_who", str), ("recharge_cd", "recharge_cooldown", float),
                                ("cures", "cures", bool), ("assist", "assist", str), ("assist_range", "assist_range", int),
                                ("attack", "attack", bool), ("protect", "protect", bool),
                                ("hold_dead", "hold_dead", bool), ("hold_dead_max", "hold_dead_max", float),
                                ("rounds", "buff_rounds", bool), ("heal_in_farm", "heal_in_farm", bool)):
            if key in p:
                try:
                    setattr(pc, attr, conv(p[key] or (0 if conv in (int, float) else ("" if conv is str else False))))
                except (TypeError, ValueError):
                    pass
        if "heal_at" in p:
            pc.heal_at = max(0.0, min(1.0, float(p["heal_at"] or 0) / 100.0))
        if "recharge_at" in p:
            pc.recharge_at = max(0.0, min(1.0, float(p["recharge_at"] or 0) / 100.0))
        if "recharge_to" in p:
            pc.recharge_to = max(0.0, min(1.0, float(p["recharge_to"] or 0) / 100.0))
        if "recharge_keep" in p:
            pc.recharge_keep = max(0.0, min(1.0, float(p["recharge_keep"] or 0) / 100.0))
        if "crit_at" in p:
            pc.crit_heal_at = max(0.0, min(1.0, float(p["crit_at"] or 0) / 100.0))
        if "protect_at" in p:
            pc.protect_at = max(0.0, min(1.0, float(p["protect_at"] or 0) / 100.0))
        if "top_up" in p:
            pc.round_top_up = max(0.0, min(1.0, float(p["top_up"] or 0) / 100.0))
        if "buffs" in p:
            clocks = {b.skill_id: b._last for b in pc.buffs}     # (their cooldown clocks survive an Apply)
            pc.buffs = [PartyBuff(skill_id=int(b.get("skill", 0) or 0), refresh_at=float(b.get("refresh", 30) or 30),
                                  who=str(b.get("who", "all") or "all"), cooldown=float(b.get("cd", 8) or 8), enabled=bool(b.get("on", True)))
                        for b in p["buffs"] if int(b.get("skill", 0) or 0)]
            for b in pc.buffs:
                b._last = clocks.get(b.skill_id, 0.0)
        if "accept_from" in p:
            pc.accept_from = [x.strip() for x in str(p["accept_from"] or "").replace(";", ",").split(",") if x.strip()]
        if "companions" in p:
            pc.companions = [x.strip() for x in str(p["companions"] or "").replace(";", ",").split(",") if x.strip()]
        if getattr(self.brain, "party", None) is not None:
            self.brain.party.cfg = pc

    def _party_names(self) -> list:
        """Names to pick members by: the live roster plus ourselves (for the who-pickers)."""
        out = []
        fr = getattr(self.brain, "frame", None)
        try:
            me = (fr.read().char_name or "").strip("\x00 ") if fr is not None else ""
        except Exception:
            me = ""
        if me:
            out.append(me)
        try:
            party = fr.read_party() if (fr is not None and hasattr(type(fr), "read_party")) else None
        except Exception:
            party = None
        for m in (party or {}).get("members") or []:
            if m.get("name") and m["name"] not in out:
                out.append(m["name"])
        pc = getattr(self.brain, "party", None)
        link = getattr(pc, "link", None) if pc is not None else None
        for n in (link.names() if link is not None else []):
            if n and n not in out:
                out.append(n)                       # characters of the other bots on this PC
        return out

    def _party_state(self) -> dict:
        pc = getattr(self.brain, "party", None)
        if pc is None:
            return {"on": False, "members": []}
        try:
            pc._read()                              # the roster AND the linked companions
            party = pc.party
        except Exception:
            party = None
        members = []
        for m in pc.members():
            d = pc._dist(m["obj"])
            members.append({"name": m["name"], "level": m["level"], "hp": m["hp"], "max_hp": m["max_hp"], "mp": m["mp"],
                            "max_mp": m["max_mp"], "leader": m["obj"] == (party or {}).get("leader"),
                            "dist": round(d) if d is not None else None, "buffs": len(m.get("effects") or [])})
        return {"on": getattr(self.brain.cfg, "mode", "farm") == "party", "enabled": pc.cfg.enabled,
                "members": members, "we_lead": pc.we_lead() if party else False, "dll": hasattr(type(self.brain.frame), "read_party")
                and (self.brain.frame.party_available() if hasattr(self.brain.frame, "party_available") else True)}

    def _hotkeys_available(self) -> bool:
        fn = getattr(getattr(self.brain, "frame", None), "hotkeys_available", None)
        try:
            return bool(fn()) if fn else False
        except Exception:
            return False

    def _assist_state(self) -> dict:
        b = self.brain
        return {"on": getattr(b.cfg, "mode", "farm") == "assist", "active": bool(getattr(b, "_assist_on", True)),
                "state": b.state, "hotkeys": self._hotkeys_available(),
                "key_toggle": b.cfg.assist_key_toggle, "key_sweep": b.cfg.assist_key_sweep,
                "key_rebuff": b.cfg.assist_key_rebuff}

    # --- crafting planner: a recipe against the live bag -------------------------------------
    def _craft_plan(self, raw_path: str) -> dict:
        from urllib.parse import parse_qs, urlsplit
        from . import crafting
        q = parse_qs(urlsplit(raw_path).query)
        try:
            rid = int(q.get("recipe", ["0"])[0])
            n = max(1, min(4096, int(q.get("n", ["1"])[0])))
        except ValueError:
            return {"error": "bad recipe / count"}
        bag: dict = {}
        try:
            for it in self.brain.frame.read_inventory() or []:
                bag[it["item_id"]] = bag.get(it["item_id"], 0) + int(it.get("count") or 0)
        except Exception:
            pass
        res = crafting.plan(rid, bag, n)
        res["bag_items"] = len(bag)
        return res

    def _inventory_csv(self) -> tuple:
        """(bytes, filename): one row per item -- stackables summed, while a weapon at +3 and the same
        weapon at +0 (or equipped vs carried) stay separate rows since they are different things to
        plan with. UTF-8 with a BOM so Excel shows the names right on a double-click."""
        import csv
        import io
        from . import crafting
        try:
            inv = self.brain.frame.read_inventory() or []
        except Exception:
            inv = []
        rows: dict = {}
        for it in inv:
            key = (it["item_id"], int(it.get("enchant") or 0), bool(it.get("equipped")))
            rows[key] = rows.get(key, 0) + max(0, int(it.get("count") or 0))
        uses = crafting.material_uses()
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["item_id", "name", "count", "enchant", "equipped", "craftable", "used_in_recipes"])
        for (iid, ench, eq), ct in sorted(rows.items(), key=lambda kv: ((names.item_name(kv[0][0]) or "").lower(), kv[0])):
            w.writerow([iid, names.item_name(iid) or ("#%d" % iid), ct, ench, "yes" if eq else "",
                        "yes" if crafting.craftable(iid) else "", uses.get(iid, 0)])
        try:
            me = (self.brain.frame.read().char_name or "").strip("\x00 ")
        except Exception:
            me = ""
        # a file name safe on any OS: the character, then the time, so dumps sort by date
        safe = "".join(c for c in me if c.isalnum() or c in "-_") or "inventory"
        fname = "%s-%s.csv" % (safe, time.strftime("%Y-%m-%d_%H%M"))
        return buf.getvalue().encode("utf-8-sig"), fname

    # --- geodata map (debug): the picture + the live overlay data -------------------------
    _GEOMAP_CACHE = {}

    def _geomap_state(self) -> dict:
        """What the Map tab draws over the picture: us, the radar, the brain's movement trail."""
        brain = self.brain
        try:
            r = brain.frame.read_radar()
        except Exception:
            r = None
        me = [r.x, r.y, r.z if r.z is not None else 0] if r and (r.x or r.y) else None
        mobs = []
        if r:
            for b in r.blips:
                mobs.append([int(b.x), int(b.y), int(b.obj), b.kind, bool(b.dead), b.name or ""])
        engaged = getattr(brain, "_engaged_obj", 0)
        anchor = getattr(brain, "_anchor", None)
        return {"on": bool(getattr(brain.cfg, "debug_map", False)), "me": me, "mobs": mobs,
                "engaged": engaged, "anchor": list(anchor) if anchor else None,
                "trail": brain.trail() if hasattr(brain, "trail") else [],
                "geo": self._geo_available(), "scale": 3,
                # what the user drew on the map (farm / avoid areas, patrol points, the rest spot)
                "hunt": list(getattr(brain.cfg, "hunt_zones", None) or []),
                "avoid": list(getattr(brain.cfg, "avoid_zones", None) or []),
                "wps": [list(p) for p in (getattr(brain.cfg, "waypoints", None) or [])],
                "rest": list(getattr(brain.cfg, "rest_spot", None) or []),
                # why the brain ignores the saved patrol route here ('' = it does not)
                "patrol_off": getattr(brain, "_patrol_off", ""),
                # how much the 'suggest' button has to go on (samples / kills / trouble / minutes)
                "spots": brain.spots.stats() if hasattr(brain, "spots") else None}

    def _send_geomap_png(self, h: BaseHTTPRequestHandler) -> None:
        from urllib.parse import parse_qs, urlsplit
        from . import geomap
        q = parse_qs(urlsplit(h.path).query)

        def num(k, d):
            try:
                return int(float(q.get(k, [d])[0]))
            except (ValueError, TypeError):
                return d
        x, y, z, rad = num("x", 0), num("y", 0), num("z", 0), max(300, min(8000, num("r", 1200)))
        # pixels per cell: the console asks for fewer on the big ranges (an 8000 picture at 3 px per
        # cell would be 3000 px wide and take three times as long to paint)
        sc = max(1, min(3, num("s", 3)))
        # the panel's width / height (x10): the picture is painted in that shape
        try:
            asp = max(0.5, min(2.5, float(q.get("a", ["1"])[0])))
        except (ValueError, TypeError):
            asp = 1.0
        # cache by cell block + height band: the picture only changes when we move a fair bit
        st = max(1, min(4, num("t", 1)))          # paint every t-th cell (the big ranges)
        key = (x // 64, y // 64, z // 64, rad, sc, round(asp, 1), st)
        data = self._GEOMAP_CACHE.get(key)
        if data is None:
            geo = getattr(self.brain, "_geo", None)
            if geo is None:
                try:
                    from .geodata import GeoData
                    geo = GeoData(self.brain.cfg.geodata_source or None)
                    self.brain._geo = geo
                except Exception:
                    geo = None
            data = geomap.render(geo, x, y, z, radius=rad, scale=sc, aspect=asp, stride=st).png()
            if len(self._GEOMAP_CACHE) > 8:
                self._GEOMAP_CACHE.clear()
            self._GEOMAP_CACHE[key] = data
        h.send_response(200)
        h.send_header("Content-Type", "image/png")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        _write(h, data)

    def _send_json(self, h: BaseHTTPRequestHandler, obj: dict) -> None:
        data = json.dumps(obj).encode("utf-8")
        h.send_response(200)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.end_headers()
        _write(h, data)

    def _send_static(self, h: BaseHTTPRequestHandler, rel: str) -> None:
        # resolve inside WEBUI_DIR only (no path traversal)
        target = (WEBUI_DIR / rel).resolve()
        if WEBUI_DIR not in target.parents and target != WEBUI_DIR or not target.is_file():
            h.send_error(404)
            return
        data = target.read_bytes()
        h.send_response(200)
        h.send_header("Content-Type", _MIME.get(target.suffix, "application/octet-stream"))
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")   # dev-friendly: edits show on a plain reload
        h.end_headers()
        h.wfile.write(data)
