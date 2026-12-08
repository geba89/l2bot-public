"""Companion link -- party support WITHOUT a party.

Out of a party the server tells the support nothing about the other character: no MP, no buffs
(PartySmallWindow / PartySpelled go to party members only), HP only while it is selected. But
both characters run under OUR bots on this machine, and each bot knows its own character
exactly. So each bot serves a small `/api/link` document (name, HP/MP/CP, class, buffs with the
seconds left, what it has selected, its position) and the other bot polls it over localhost.

`CompanionLink` runs in its own thread -- HTTP never touches the brain's tick -- and keeps the
latest document per character name. The party controller turns a fresh document into a member
row exactly like a roster row (object id from OUR radar, by name: object ids are server-wide),
so heal / recharge / buffs / follow / assist / protect work unchanged in or out of a party.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request

log = logging.getLogger("l2bot.link")

PORTS = range(8777, 8791)        # where the consoles listen (8777 = the first bot, 8778 = the second...)
POLL_S = 0.5                     # a known companion is read this often
SCAN_S = 10.0                    # every other port is probed this often (a bot started later)
STALE_S = 3.0                    # a document older than this is ignored (the other bot stopped)


class CompanionLink:
    """Polls the other local bots' /api/link. `get(name)` -> the latest fresh document or None."""

    def __init__(self, own_port: int, host: str = "127.0.0.1"):
        self.own_port = own_port
        self.host = host
        self._docs = {}                  # name (lower) -> (doc, received_at)
        self._port_of = {}               # name (lower) -> port
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._scanner = None

    # --- lifecycle
    def start(self) -> "CompanionLink":
        """Start the two daemon threads: the fast poll of known companions and the slow port scan
        (separate, so a scan's closed-port timeouts never delay the poll). Returns self."""
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="companion-link")
            self._thread.start()
            self._scanner = threading.Thread(target=self._scan_loop, daemon=True, name="companion-scan")
            self._scanner.start()
        return self

    def stop(self) -> None:
        """Stop both threads (they exit within one poll interval)."""
        self._stop.set()

    # --- reads (any thread)
    def get(self, name: str):
        """The latest document for `name` (case-insensitive), or None when there is none or it is
        older than STALE_S (the other bot stopped)."""
        key = (name or "").strip().lower()
        with self._lock:
            got = self._docs.get(key)
        if got is None:
            return None
        doc, at = got
        if time.time() - at > STALE_S:
            return None
        return doc

    def names(self) -> list:
        """Characters currently linked (fresh), for the console's pickers."""
        now = time.time()
        with self._lock:
            return [d.get("name") for d, at in self._docs.values() if now - at <= STALE_S and d.get("name")]

    def feed(self, doc: dict) -> None:
        """Store a document directly (tests; also usable by an in-process second brain)."""
        if doc and doc.get("name"):
            with self._lock:
                self._docs[doc["name"].strip().lower()] = (doc, time.time())

    # --- the poller
    def _fetch(self, port: int):
        """One /api/link document from `port`, validated, or None."""
        try:
            with urllib.request.urlopen("http://%s:%d/api/link" % (self.host, port), timeout=0.4) as r:
                doc = json.loads(r.read())
        except Exception:
            return None
        return doc if _valid(doc) else None

    def _store(self, port: int, doc: dict) -> None:
        key = doc["name"].strip().lower()
        with self._lock:
            if key not in self._port_of:
                log.info("companion link: %s is on this machine (console port %d)", doc["name"], port)
            self._port_of[key] = port
            self._docs[key] = (doc, time.time())

    def _run(self) -> None:
        """Poll the KNOWN companions every POLL_S. Never dies: a bad document or an unexpected error
        is logged once and the loop goes on (a dead thread used to leave the link silently off)."""
        warned = False
        while not self._stop.is_set():
            try:
                with self._lock:
                    ports = sorted(set(self._port_of.values()))
                for port in ports:
                    doc = self._fetch(port)
                    if doc is not None:
                        self._store(port, doc)
            except Exception as e:
                if not warned:
                    warned = True
                    log.warning("companion link: %s -- the link keeps running", e)
            self._stop.wait(POLL_S)

    def _scan_loop(self) -> None:
        """Probe every other console port every SCAN_S, in its OWN thread: a closed localhost port
        costs ~0.45 s on Windows, a scan of 13 about 6 s, and in the poll loop that let the known
        companion's document go stale every scan (it dropped out of the member list)."""
        while not self._stop.is_set():
            for port in PORTS:
                if self._stop.is_set():
                    return
                if port == self.own_port:
                    continue
                with self._lock:
                    known = port in self._port_of.values()
                if known:
                    continue
                try:
                    doc = self._fetch(port)
                    if doc is not None:
                        self._store(port, doc)
                except Exception:
                    pass
            self._stop.wait(SCAN_S)


def _valid(doc) -> bool:
    """A usable link document: v 1, a string name, numeric vitals, well-formed buff triples."""
    try:
        if not isinstance(doc, dict) or doc.get("v") != 1:
            return False
        if not isinstance(doc.get("name"), str) or not doc["name"].strip():
            return False
        for k in ("hp", "max_hp", "mp", "max_mp"):
            float(doc.get(k, 0))
        for b in doc.get("buffs") or []:
            if len(b) != 3:
                return False
            int(b[0]); int(b[1]); int(b[2])
        float(doc.get("t", 0))
        for a in doc.get("attackers") or []:
            int(a)
        return True
    except (TypeError, ValueError):
        return False


def link_document(brain) -> dict:
    """What THIS bot publishes about its own character on /api/link."""
    fr = brain.frame
    s = fr.read()
    try:
        buffs = [[b.skill_id, b.level, b.seconds] for b in (fr.read_buffs() or [])]
    except Exception:
        buffs = []
    r = getattr(brain, "_radar", None)
    name = (s.char_name or "").strip(chr(0) + " ")
    cls = getattr(s, "class_id", None)
    # WHO IS HITTING US (our aggro ring, live attackers only): the leader's protect engages exactly
    # these -- object ids are server-wide -- instead of guessing the nearest mob to us
    attackers = []
    me = int(getattr(brain, "_self_obj", 0) or 0)
    if me and hasattr(brain, "_attackers_of"):
        try:
            now = time.monotonic()
            dead = getattr(brain, "_recent_kills", {}) or {}
            attackers = [int(a) for a in brain._attackers_of(me, now) if a not in dead][:4]
        except Exception:
            attackers = []
    return {"v": 1, "name": name, "level": s.level, "cls_id": int(cls) if cls is not None else -1,
            "hp": s.cur_hp, "max_hp": s.max_hp, "mp": s.cur_mp, "max_mp": s.max_mp,
            "cp": s.cur_cp, "max_cp": s.max_cp, "buffs": buffs,
            "target_obj": int(s.target_obj or 0), "obj": int(getattr(brain, "_self_obj", 0) or 0),
            "x": int(r.x) if r is not None else 0, "y": int(r.y) if r is not None else 0,
            "attackers": attackers,
            # sitting to regenerate (rest_mp_at / the rest spot): the support sits down with us
            "resting": bool(getattr(brain, "_sitting", False)),
            # "party" = this character is the SUPPORT: a farmer leaves it the mana herbs
            "mode": str(getattr(getattr(brain, "cfg", None), "mode", "") or ""),
            # the support's own MP line: under it, it recharges no one (heals only) -- the farmer
            # waits standing for recharges above it, and rests with the support below it
            "recharge_keep": _recharge_keep(brain),
            "t": time.time()}


def _recharge_keep(brain):
    """This support's party.recharge_keep (a fraction), or None when it recharges no one."""
    pc = getattr(brain, "party", None)
    pcfg = getattr(pc, "cfg", None) if pc is not None else None
    if pcfg is None or not getattr(pcfg, "recharge_skill_id", 0):
        return None
    return float(getattr(pcfg, "recharge_keep", 0.3))
