"""Party support controller -- the buffer's bot.

Plays a SUPPORT role in a party of two (or more): follow the leader, keep every member buffed,
heal the lowest, recharge MP, cure debuffs, and (optionally) take the leader's target so the
main character's mob is what our own rules and the summon go for. One command per tick, the
same seam as the summon controller: the brain calls `maybe_act` and, when it returns True, the
tick is spent.

Everything comes from the DLL's party block (roster with HP/MP/CP, each member's effects from
PartySpelled, each member's target from TargetSelected) and the radar (positions). Members are
the OTHER players of the party: the server never lists the recipient, so a leader id matching
nobody means we lead.

Casting on a member is select-then-cast (two ticks), verified on the real selection, like the
summon buffs. A target-less buff (TARGET_PARTY / AURA in the skill XML) casts without touching
the selection. Priority: cure -> heal (lowest HP first) -> recharge (lowest MP first) -> follow
-> buffs -> assist. Ranges are radar distances; a member out of cast range is skipped, not
chased (follow covers the leader).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import skillinfo
from .shareframe import ASK_CONFIRM, MSG_RESURRECT

# Interlude class ids that spend MP as their main resource (recharge "casters" mode)
CASTER_CLASSES = frozenset(
    list(range(10, 18)) + list(range(25, 31)) + list(range(38, 44)) + list(range(49, 53))
    + list(range(94, 99)) + list(range(103, 106)) + list(range(110, 113)) + list(range(115, 117))
)


def who_matches(who: str, member: dict) -> bool:
    """Does `who` cover this member row? all | casters | fighters | me / myself | a member name |
    several names separated by commas. Names are case-insensitive."""
    w = (who or "all").strip().lower()
    if not w or w == "all":
        return True
    if w == "casters":
        return member.get("cls", -1) in CASTER_CLASSES
    if w == "fighters":
        return member.get("cls", -1) not in CASTER_CLASSES
    name = (member.get("name") or "").strip().lower()
    for part in w.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if part in ("me", "myself", "self") and member.get("obj") == "self":
            return True
        if part == name:
            return True
    return False


@dataclass
class PartyBuff:
    skill_id: int
    refresh_at: float = 30.0        # recast when the member's copy has fewer seconds left than this (or none)
    who: str = "all"                # all | casters | fighters | a member name
    cooldown: float = 8.0           # between two casts of this buff (any member)
    enabled: bool = True
    _last: float = 0.0

    def wants(self, member: dict) -> bool:
        return who_matches(self.who, member)


@dataclass
class PartyConfig:
    enabled: bool = False
    follow: str = "leader"          # leader | a member name | off
    follow_distance: int = 180      # trail this far behind
    cast_range: int = 550           # skip a member farther than this (don't chase, follow does)
    heal_skill_id: int = 0
    heal_at: float = 0.70           # a member under this HP fraction gets the heal
    heal_cooldown: float = 3.0
    crit_heal_skill_id: int = 0     # CRITICAL heal: a second, stronger heal for a member deep in trouble --
    crit_heal_at: float = 0.40      # ... below this HP fraction it goes FIRST (lowest member), before the
    crit_heal_cooldown: float = 2.0 # ... normal heal; between crit_heal_at and heal_at the normal heal runs
    heal_in_farm: bool = False      # a FARMING character (not the support) also heals the members with the
                                    # two heals above -- a summoner keeping its bladedancer alive when the
                                    # dances pull the mobs onto it (2026-10-27). Its own HP: the Low-HP list.
    res_skill_id: int = 0           # RESURRECT a dead member (Resurrection 1016) -- after the critical heal,
    res_wait: float = 20.0          # ... then this long for them to accept before it is cast on them again
    recharge_skill_id: int = 0
    recharge_keep: float = 0.30     # never recharge with our OWN MP under this: it is the heals' reserve
    recharge_at: float = 0.55       # a member under this MP fraction STARTS being recharged ...
    recharge_to: float = 0.90       # ... and is recharged until this (a burst, then quiet -- not one
                                    # cast per cooldown forever, which reads as a metronome)
    recharge_who: str = "all"       # all | casters | fighters | names (see who_matches)
    recharge_cooldown: float = 4.0
    buffs: list = field(default_factory=list)      # [PartyBuff]
    buff_rounds: bool = True        # BUFF ROUNDS: the moment any buff on anyone needs refreshing, the
                                    # buffer gives member 1 their whole set, then member 2, ... until the
                                    # round is done -- instead of one buff whenever each one runs low
    round_top_up: float = 0.5       # ... in a round, a buff with less than this share of its full time
                                    # left is recast too (so the whole set runs out together next time)
    cures: bool = True             # use the brain's Cure list on members (kind self -> cast on the member)
    assist: str = "off"             # off | leader | a member name: take their live target
    assist_range: int = 700
    attack: bool = False            # ... and cast MY attack skills (keys.attack) on it, once everything
                                    # above is satisfied -- the support helps kill
    protect: bool = True            # FARMING bot in a party: a member's HP dropping -> engage the mob on
                                    # them (the leader protects the buffer)
    protect_at: float = 0.6         # ... even mid-fight (our mob is dropped) when the member is under this
    hold_dead: bool = True          # FARMING bot: a member / linked partner is DEAD -> pull nothing new, defend
    hold_dead_max: float = 300.0    # ... only, until they are back up (or this many seconds, then farm on)
    accept_from: list = field(default_factory=list)   # names whose party invitations we accept ("*" = anyone)
    companions: list = field(default_factory=list)    # characters helped / watched WITHOUT a party: their own
                                                      # bot on this machine tells us their HP/MP/buffs (companion.py)


class PartyController:
    """One command per tick for the support role. `frame` is the SharedFrame (or a fake in tests)."""

    def __init__(self, frame, cfg: PartyConfig, brain=None, log=None):
        self.frame = frame
        self.cfg = cfg
        self.brain = brain
        self.log = log or (lambda m: None)
        self._pending = None            # (kind, member obj, skill id, since) -- selected, cast next tick
        self._heal_at = 0.0
        self._crit_at = 0.0             # the critical heal's own cooldown clock
        self._reuse_until = {}          # skill id -> the SERVER's reuse end (fed by the brain from cast_info)
        self._res_at = {}               # member obj -> when we last cast a resurrection on them
        self.revived_at = 0.0           # when we accepted a resurrection (the brain resumes a death pause)
        self._recharge_at = 0.0
        self._recharging = set()        # member objs inside the recharge band (entered below recharge_at,
                                        # left at recharge_to)
        self._last_seen = 0.0
        self._ask_seq = None
        self._skipped = {}              # member obj -> until (a cast refused 3x -> leave them 10 s)
        self._refusals = {}
        self._follow_pending = False    # the leader was just selected: the next click on them = follow
        self._follow_at = 0.0           # when the server follow was last issued (0 = not following)
        self._follow_pos = None         # our position / when it last changed while following
        self._follow_pos_at = 0.0
        self._follow_stall_at = 0.0     # when the follow last looked stalled (a second one -> we walk)
        self._follow_d = None           # distance to the leader / when it last shrank (closing = moving)
        self._follow_d_at = 0.0
        self._hp_seen = {}              # member obj -> last HP seen (protect: a drop = being hit)
        self._hit_at = {}               # member obj -> when their HP last dropped
        self._threat_read_at = 0.0
        self.party = None
        self.assist_target = 0
        self.link = None                # CompanionLink (run_web wires it); None = party roster only
        self._companions = []           # member rows built from the link this read
        self._round = None              # the buff round in progress: {"since", "force", "casts"} or None
        self._round_end = 0.0           # when the last round ended (a short calm before the next)
        self._buffed_at = {}            # (member obj, skill id) -> when we last cast that buff on them
        self._full = {}                 # skill id -> the most seconds ever seen left on it (~ its duration)

    ROUND_MAX = 120.0                   # a round that cannot finish (member away, no MP) ends after this
    ROUND_CALM = 5.0                    # after a round, the buff bars get this long to show the new timers

    def rebuff_now(self, now: float) -> bool:
        """Start a FULL rebuff round: every member's whole set is recast, whatever time it has left
        (the assist hotkey / the console's Rebuff button). False when there is nothing to cast."""
        if not any(b.enabled and b.skill_id for b in self.cfg.buffs):
            return False
        self._round = {"since": now, "force": True, "casts": 0}
        self.log("party: full rebuff round started")
        return True

    def round_active(self) -> bool:
        return self._round is not None

    # ------------------------------------------------------------------ helpers
    def _read(self):
        rd = getattr(type(self.frame), "read_party", None)
        self.party = None                   # (a dict made up for companions must not outlive them)
        if rd is not None:
            try:
                self.party = self.frame.read_party()
            except Exception:
                self.party = None
        self._companions = self._companion_rows()
        if self.party is None and self._companions:
            self.party = {"leader": 0, "loot": 0, "members": []}
        return self.party

    def _companion_rows(self) -> list:
        """Member rows for cfg.companions from the link: their own bot's numbers, OUR radar's object
        id (found by name; object ids are server-wide). A companion not on our radar is left out --
        it cannot be selected or cast on from here."""
        names = [n.strip() for n in (self.cfg.companions or []) if n and n.strip()]
        radar = getattr(self.brain, "_radar", None)
        if not names or self.link is None or radar is None:
            return []
        from .shareframe import Buff, BLIP_PLAYER
        now = time.time()
        rows = []
        for n in names:
            doc = self.link.get(n)
            if doc is None:
                continue
            key = doc["name"].strip().lower()
            # the object the companion's own bot published, when we see it; else a PLAYER blip by
            # name -- NOT any non-hostile one: a summon's radar name is its title = the owner's name
            obj = int(doc.get("obj") or 0)
            b = next((b for b in radar.blips if obj and b.obj == obj), None) or \
                next((b for b in radar.blips if b.kind == BLIP_PLAYER and (b.name or "").strip().lower() == key), None)
            if b is None:
                continue
            age = max(0.0, now - float(doc.get("t") or now))
            eff = [Buff(int(i), int(lv), int(sec) if sec == -1 else max(0, int(sec - age)))
                   for i, lv, sec in (doc.get("buffs") or [])]
            rows.append({"obj": b.obj, "name": doc["name"], "level": doc.get("level", 0), "cls": doc.get("cls_id", -1),
                         "race": -1, "hp": doc.get("hp", 0), "max_hp": doc.get("max_hp", 0),
                         "mp": doc.get("mp", 0), "max_mp": doc.get("max_mp", 0), "cp": doc.get("cp", 0),
                         "max_cp": doc.get("max_cp", 0), "target": doc.get("target_obj", 0), "effects": eff,
                         "companion": True})
        return rows

    def members(self) -> list:
        p = self.party or {}
        rows = list(p.get("members") or [])
        have = {(m.get("name") or "").lower() for m in rows}
        rows += [c for c in self._companions if c["name"].lower() not in have]
        return rows

    def we_lead(self) -> bool:
        p = self.party or {}
        return bool(p.get("members")) and not any(m["obj"] == p.get("leader") for m in p["members"])

    def leader(self):
        """The party leader -- or, with no party, the first companion (the one we support)."""
        p = self.party or {}
        lead = next((m for m in self.members() if m["obj"] == p.get("leader")), None)
        if lead is None and self._companions:
            lead = self._companions[0]
        return lead

    def member_named(self, name: str):
        n = (name or "").strip().lower()
        return next((m for m in self.members() if (m.get("name") or "").lower() == n), None)

    def _blip(self, obj: int):
        radar = getattr(self.brain, "_radar", None)
        if radar is None:
            return None
        for b in radar.blips:
            if b.obj == obj:
                return b
        return None

    def _dist(self, obj: int):
        radar = getattr(self.brain, "_radar", None)
        b = self._blip(obj)
        return radar.dist(b) if (b is not None and radar is not None) else None

    def _in_range(self, obj: int) -> bool:
        if obj == "self":
            return True
        d = self._dist(obj)
        return d is not None and d <= self.cfg.cast_range

    def _me(self, snap) -> dict:
        """OURSELVES as a member row (the server never lists the recipient): our own buff bar and
        class, so a party buff with who = all / casters / fighters / our name covers us too."""
        eff = self.brain._active_buffs() if (self.brain is not None and hasattr(self.brain, "_active_buffs")) else []
        return {"obj": "self", "name": (getattr(snap, "char_name", "") or "").strip(chr(0) + " "),
                "cls": int(getattr(snap, "class_id", -1) or -1), "effects": list(eff or []),
                "hp": getattr(snap, "cur_hp", 0), "max_hp": getattr(snap, "max_hp", 0),
                "mp": getattr(snap, "cur_mp", 0), "max_mp": getattr(snap, "max_mp", 0)}

    def note_reuse(self, sid: int, until: float) -> None:
        """The server stated `sid`'s reuse (it ends at `until`, monotonic). Party heals used to know
        only their configured cooldown: Greater Heal (10 s reuse) was requested every 2 s, refused
        56 % of the time, and each refusal spent the turn the fast heal needed (2026-10-01)."""
        if sid:
            self._reuse_until[int(sid)] = until

    def _ready(self, sid: int, now: float) -> bool:
        """Off the server's reuse (as far as we know it)."""
        return now >= self._reuse_until.get(int(sid), 0.0)

    @staticmethod
    def _dead(m: dict) -> bool:
        """A member known to be dead: HP known and at 0 (heals and buffs on a corpse are refused)."""
        return bool(m.get("max_hp")) and m.get("hp", 0) <= 0

    def dead_member(self):
        """The name of a party member / linked partner who is dead right now, or None. Reads the
        roster (and the link) itself: the farming bot does not run the support tick."""
        self._read()
        m = next((m for m in self.members() if self._dead(m)), None)
        return (m.get("name") or "a party member") if m is not None else None

    def _afford(self, sid: int, snap) -> bool:
        """Learned (see FarmBrain.knows) AND affordable (MP / HP cost)."""
        kn = getattr(self.brain, "knows", None)
        if kn is not None and not kn(sid):
            return False
        can = getattr(self.brain, "_can_afford", None)
        return can(sid, snap) if can else True

    # ------------------------------------------------------------------ invitations
    def maybe_accept(self, now: float) -> bool:
        """A party invitation from an allowed name is accepted (any bot, any mode)."""
        rd = getattr(type(self.frame), "read_ask", None)
        if rd is None:
            return False
        try:
            if hasattr(type(self.frame), "read_ask_full"):
                seq, kind, req, extra, name = self.frame.read_ask_full()
            else:
                (seq, kind, name, extra), req = self.frame.read_ask(), 0
        except Exception:
            return False
        if self._ask_seq is None:
            self._ask_seq = seq
            return False
        if seq == self._ask_seq:
            return False
        self._ask_seq = seq
        if kind == ASK_CONFIRM:
            return self._answer_confirm(extra, req, name)
        if kind != 1 or not self.cfg.accept_from:
            return False
        allowed = [a.strip().lower() for a in self.cfg.accept_from]
        if "*" in allowed or (name or "").lower() in allowed:
            self.frame.party_accept()
            self.log("party: accepted %s's invitation" % name)
            return True
        self.log("party: invitation from %s ignored (not in accept_from)" % name)
        return False

    def res_from_ok(self, name: str) -> bool:
        """May `name` resurrect us? accept_from (or '*'), a party member, or a linked bot of ours."""
        n = (name or "").strip().lower()
        allowed = {a.strip().lower() for a in (self.cfg.accept_from or [])}
        if "*" in allowed or (n and n in allowed):
            return True
        if n and any((m.get("name") or "").strip().lower() == n for m in self.members()):
            return True
        return bool(n) and self.link is not None and any((x or "").lower() == n for x in self.link.names())

    def _answer_confirm(self, msg_id: int, req: int, name: str) -> bool:
        """A ConfirmDlg. A RESURRECTION offer from a party member / an allowed name / our own linked
        bot is accepted -- the dead character gets up and the farm goes on. Others are left to the
        player (logged, so an unknown message id shows up in the log)."""
        if msg_id != MSG_RESURRECT:
            self.log("party: a question (message %d from %s) left to the player" % (msg_id, name or "?"))
            return False
        self._read()                        # a dead FARM bot does not read the roster on its own
        if not self.res_from_ok(name):
            self.log("party: resurrection offer from %s ignored (not a member / accept_from)" % (name or "?"))
            return False
        self.frame.dlg_answer(msg_id, True, req)
        self.log("party: accepted %s's resurrection" % (name or "?"))
        self.revived_at = time.monotonic()
        return True

    # ------------------------------------------------------------------ the support tick
    def maybe_act(self, snap, now: float, idle: bool = True) -> bool:
        """Returns True when it issued a command (the tick is spent). `idle`: the brain says we are
        not fighting / casting; the pending cast still completes when not idle."""
        cfg = self.cfg
        if self._read() is None:           # (enabled is not checked here: the brain calls this only in party mode)
            return False
        members = [m for m in self.members() if m["obj"] not in self._skipped or self._skipped[m["obj"]] < now]
        # 0) a selected member: cast now (verified on the real selection)
        if self._pending is not None:
            kind, obj, sid, since = self._pending
            self._pending = None
            selected = (self.brain._selected_self(snap) if (obj == "self" and self.brain is not None)
                        else snap.target_obj == obj)
            if selected and now - since < 3.0:
                if self.brain is not None and hasattr(self.brain, "_note_cast"):
                    self.brain._note_cast(now)          # the server's reuse counts from the issue
                self._intent_changed()
                self.frame.use_skill(sid, kind)
                self.log("party: %s #%d on %s" % (kind, sid, self._name(obj)))
                return True
            self._refuse(obj, now)
            return False
        if not idle or not members:
            return False
        # a dead member gets no heal / buff / recharge (the server refuses each, and three refusals
        # put them on the 10 s skip list -- exactly when the resurrection is wanted)
        dead = [m for m in members if self._dead(m)]
        members = [m for m in members if not self._dead(m)]
        # 1) cures: a debuff on a member -> the brain's Cure list (kind self -> cast on the member)
        if cfg.cures and self.brain is not None:
            br = self.brain
            for m in members:
                # (an effect counted down to 0 s is over; a debuff that survives 3 cures waits 30 s)
                eff = br.live_effects(m.get("effects")) if hasattr(br, "live_effects") else \
                    {b.skill_id for b in (m.get("effects") or [])}
                if hasattr(br, "cure_forget"):
                    br.cure_forget(m["obj"], eff)
                if not eff or not self._in_range(m["obj"]):
                    continue
                for c in getattr(br.cfg, "cures", []) or []:
                    if not c.enabled or c.kind != "self" or not c.id or not c.ready(now):
                        continue
                    matched = eff & c.effect_ids()
                    if not matched or (hasattr(br, "cure_blocked") and br.cure_blocked(m["obj"], matched, now)):
                        continue
                    if self._afford(c.id, snap):
                        c._last = now
                        if hasattr(br, "cure_cast"):
                            br.cure_cast(m["obj"], matched, c.id, now)
                            self.log("party: %s on %s" % (br.effect_names(matched), m.get("name")))
                        return self._cast_on(m, c.id, "cure", now)
        # 2a / 2) HEALS. Each is castable only off ITS SERVER REUSE as well as its cooldown; when one
        # of the two cannot be cast right now, the OTHER covers its HP band too -- the point of
        # having two heals (Greater Heal sat on its 10 s reuse while the elder died with Battle Heal
        # ready, 2026-10-01).
        crit_ok = bool(cfg.crit_heal_skill_id and now - self._crit_at >= cfg.crit_heal_cooldown
                       and self._ready(cfg.crit_heal_skill_id, now) and self._afford(cfg.crit_heal_skill_id, snap))
        heal_ok = bool(cfg.heal_skill_id and now - self._heal_at >= cfg.heal_cooldown
                       and self._ready(cfg.heal_skill_id, now) and self._afford(cfg.heal_skill_id, snap))
        top = max(cfg.heal_at if cfg.heal_skill_id else 0.0, cfg.crit_heal_at if cfg.crit_heal_skill_id else 0.0)
        crit_line = cfg.crit_heal_at if heal_ok else top
        heal_line = cfg.heal_at if crit_ok else top
        heal_pool = members + [self._me(snap)]
        # 2a) CRITICAL: a member (or ourselves) under its line gets the critical heal first
        if crit_ok:
            low = [m for m in heal_pool
                   if m.get("max_hp") and m["hp"] / m["max_hp"] < crit_line and self._in_range(m["obj"])]
            if low:
                m = min(low, key=lambda x: x["hp"] / x["max_hp"])
                self._crit_at = now
                return self._cast_on(m, cfg.crit_heal_skill_id, "critical heal", now)
        # 2r) RESURRECT a dead member in range, once per res_wait (they have to accept it)
        if cfg.res_skill_id and dead and self._ready(cfg.res_skill_id, now) and self._afford(cfg.res_skill_id, snap):
            pool = [m for m in dead if now - self._res_at.get(m["obj"], -1e9) >= cfg.res_wait
                    and self._in_range(m["obj"])]
            if pool:
                m = pool[0]
                self._res_at[m["obj"]] = now
                return self._cast_on(m, cfg.res_skill_id, "resurrect", now)
        # 2) heal the lowest -- ourselves included (the roster never lists the recipient)
        if heal_ok:
            low = [m for m in heal_pool
                   if m.get("max_hp") and m["hp"] / m["max_hp"] < heal_line and self._in_range(m["obj"])]
            if low:
                m = min(low, key=lambda x: x["hp"] / x["max_hp"])
                self._heal_at = now
                return self._cast_on(m, cfg.heal_skill_id, "heal", now)
        # 3) recharge: a member enters the band under recharge_at and leaves it at recharge_to;
        #    while inside, the lowest gets a recharge every cooldown
        if cfg.recharge_skill_id:
            stop = max(cfg.recharge_to, cfg.recharge_at)
            present = set()
            for m in members:
                if not m.get("max_mp") or not who_matches(cfg.recharge_who, m):
                    continue
                present.add(m["obj"])
                frac = m["mp"] / m["max_mp"]
                if frac < cfg.recharge_at:
                    self._recharging.add(m["obj"])
                elif frac >= stop:
                    self._recharging.discard(m["obj"])
            self._recharging &= present
            # OUR OWN RESERVE: a recharge is never paid out of the MP the heals need. The elder
            # recharged the spellsinger down to 14 % of its own MP and the pair sat for minutes
            # while it refilled (2026-10-27).
            mine = snap.cur_mp / snap.max_mp if getattr(snap, "max_mp", 0) else 1.0
            if (self._recharging and now - self._recharge_at >= cfg.recharge_cooldown
                    and mine >= cfg.recharge_keep and self._afford(cfg.recharge_skill_id, snap)):
                pool = [m for m in members if m["obj"] in self._recharging and self._in_range(m["obj"])]
                if pool:
                    m = min(pool, key=lambda x: x["mp"] / x["max_mp"])
                    self._recharge_at = now
                    return self._cast_on(m, cfg.recharge_skill_id, "recharge", now)
        # 4) follow -- a buff round in progress finishes first (everyone in it is in cast range)
        buff_members = members + [self._me(snap)]
        if cfg.buff_rounds and self._round is not None and self._buff_round(snap, now, buff_members):
            return True
        if self._follow(snap, now):
            return True
        # 5) buffs (buff-aware from PartySpelled: missing or expiring)
        if cfg.buff_rounds:
            if self._buff_round(snap, now, buff_members):
                return True
        else:
            if self._buff_one(snap, now, buff_members):
                return True
        return self._assist_step(snap, now)

    def round_tick(self, snap, now: float) -> bool:
        """ONLY a buff round (and the select-then-cast it is waiting on) -- for a mode whose own
        ladder is not the party one: the assist hotkey's rebuff. False when no round is running."""
        if self._round is None and self._pending is None:
            return False
        if self._read() is None:
            return False
        if self._pending is not None:
            kind, obj, sid, since = self._pending
            self._pending = None
            selected = (self.brain._selected_self(snap) if (obj == "self" and self.brain is not None)
                        else snap.target_obj == obj)
            if selected and now - since < 3.0:
                if self.brain is not None and hasattr(self.brain, "_note_cast"):
                    self.brain._note_cast(now)
                self.frame.use_skill(sid, kind)
                self.log("party: %s #%d on %s" % (kind, sid, self._name(obj)))
                return True
            self._refuse(obj, now)
        if self._round is None:
            return False
        members = [m for m in self.members() if not self._dead(m)
                   and (m["obj"] not in self._skipped or self._skipped[m["obj"]] < now)]
        return self._buff_round(snap, now, members + [self._me(snap)])

    # ------------------------------------------------------------------ buffs
    def _have(self, b, m):
        """The member's copy of buff b -- or a same-slot effect (a Herb of Power REPLACES Might for
        its two minutes and a recast is rejected) -- or None."""
        return next((e for e in (m.get("effects") or [])
                     if e.skill_id == b.skill_id or skillinfo.same_slot(b.skill_id, e.skill_id)), None)

    @staticmethod
    def _held_by_other(b, have) -> bool:
        """A DIFFERENT effect (a herb, potion or scroll) holds buff b's stack slot. Its timer is not
        ours: a Herb of Casting Spd. replaces Chant of Flame for 2 min, and treating its last 30 s
        as "the chant is running out" recast the chant 90 s after every herb the farmer picked up
        (127 casts in one night, 2026-11-02). While it holds the slot we wait: when it ends, either
        the chant underneath resumes (nothing to do) or the slot is empty and the next check casts."""
        return have is not None and have.skill_id != b.skill_id

    def _low(self, b, m) -> bool:
        """Missing, or within its refresh_at of running out: what STARTS a round. A slot held by a
        herb / potion is never low (see _held_by_other)."""
        have = self._have(b, m)
        if self._held_by_other(b, have):
            return False
        return have is None or (have.seconds != -1 and have.seconds <= b.refresh_at)

    def _buff_round(self, snap, now: float, buff_members: list) -> bool:
        """One cast of the round in progress -- or start one when anything is low. Members in
        order, each one's WHOLE set before the next member; inside a round a buff is recast when
        it is low, or under round_top_up of its full time (or always, for a forced rebuff). The
        per-buff cooldown is not used here: the server's reuse is, and a buff is cast at most once
        per member per round."""
        cfg = self.cfg
        for m in buff_members:                                   # learn each buff's full duration
            for e in (m.get("effects") or []):
                if e.seconds and e.seconds > self._full.get(e.skill_id, 0):
                    self._full[e.skill_id] = e.seconds
        rnd = self._round
        if rnd is None:
            if now - self._round_end < self.ROUND_CALM:
                return False
            if not any(b.enabled and b.skill_id and b.wants(m) and self._in_range(m["obj"]) and self._low(b, m)
                       and now - self._buffed_at.get((m["obj"], b.skill_id), -1e9) > 15.0
                       for b in cfg.buffs for m in buff_members):
                return False
            rnd = self._round = {"since": now, "force": False, "casts": 0}
            self.log("party: buff round started")
        waiting = False                                          # something still to do, not castable now
        for m in buff_members:
            if not self._in_range(m["obj"]):
                continue
            for b in cfg.buffs:
                if not b.enabled or not b.skill_id or not b.wants(m):
                    continue
                key = ("party" if skillinfo.is_targetless(b.skill_id) else m["obj"], b.skill_id)
                if self._buffed_at.get(key, -1e9) >= rnd["since"]:
                    continue                                     # done this round
                have = self._have(b, m)
                if not rnd["force"] and not self._low(b, m):
                    if have is not None and have.skill_id != b.skill_id:
                        continue                                 # a herb holds the slot: nothing to top up
                    full = self._full.get(b.skill_id, 0)
                    if have is None or have.seconds == -1 or not full or have.seconds >= full * cfg.round_top_up:
                        continue
                if self._held_by_other(b, have):
                    continue                                     # a herb holds the slot: wait for it to end
                if not self._ready(b.skill_id, now) or not self._afford(b.skill_id, snap):
                    waiting = True
                    continue
                self._buffed_at[key] = now
                b._last = now
                rnd["casts"] += 1
                if skillinfo.is_targetless(b.skill_id):
                    self._intent_changed()
                    self.frame.use_skill(b.skill_id, "party buff")
                    self.log("party: buff #%d (party-wide)" % b.skill_id)
                    return True
                return self._cast_on(m, b.skill_id, "buff", now)
        if waiting and now - rnd["since"] < self.ROUND_MAX:
            return False                                         # reuse / MP: the round goes on later
        self.log("party: buff round done -- %d casts in %.0f s" % (rnd["casts"], now - rnd["since"]))
        self._round = None
        self._round_end = now
        return False

    def _buff_one(self, snap, now: float, buff_members: list) -> bool:
        """buff_rounds OFF: the first buff a member is missing (or about to lose), on its own cooldown."""
        cfg = self.cfg
        for b in cfg.buffs:
            if not b.enabled or not b.skill_id or now - b._last < b.cooldown or not self._afford(b.skill_id, snap):
                continue
            for m in buff_members:
                if not b.wants(m) or not self._in_range(m["obj"]):
                    continue
                # the buff itself, OR a same-slot effect (a Herb of Power REPLACES Might for its two
                # minutes and a recast is rejected): either one, with time left, covers the member
                have = next((e for e in (m.get("effects") or [])
                             if e.skill_id == b.skill_id or skillinfo.same_slot(b.skill_id, e.skill_id)), None)
                if have is not None and (self._held_by_other(b, have) or have.seconds == -1
                                         or have.seconds > b.refresh_at):
                    continue                                     # covered, or a herb holds the slot
                b._last = now
                if skillinfo.is_targetless(b.skill_id):
                    self._intent_changed()
                    self.frame.use_skill(b.skill_id, "party buff")
                    self.log("party: buff #%d (party-wide)" % b.skill_id)
                    return True
                return self._cast_on(m, b.skill_id, "buff", now)
        return False

    def _assist_step(self, snap, now: float) -> bool:
        cfg = self.cfg
        # 6) assist: take the leader's / the named member's live target
        if cfg.assist and cfg.assist != "off":
            who = self.leader() if cfg.assist == "leader" else self.member_named(cfg.assist)
            tgt = who.get("target") if who else 0
            tb = self._blip(tgt) if tgt else None
            live = tb is not None and tb.hostile and not tb.dead
            if tgt and tgt != self.assist_target and live:
                d = self._dist(tgt)
                if d is not None and d <= cfg.assist_range:
                    self.assist_target = tgt
                    self._intent_changed()
                    self.frame.target_object(tgt)
                    self.log("party: assisting %s on obj %d" % (who.get("name"), tgt))
                    return True
            # 7) HELP KILL: my own attack rotation on that target (everything above came first, so a
            #    heal or a recharge always wins the tick). Select-then-cast like a member buff; the
            #    mob's HP for a finisher is read only while it is our selection.
            if cfg.attack and live and self.brain is not None and self._in_range(tgt):
                hp = (snap.target_hp_ratio if snap.target_obj == tgt and snap.target_max_hp else 1.0)
                pick = self.brain._pick_attack_key(snap, now, hp=hp)
                if pick is not None:
                    k, why = pick
                    k._last = now
                    if snap.target_obj == tgt:
                        self.brain._note_cast(now)
                        self._intent_changed()
                        self.frame.use_skill(k.id, why)
                        self.log("party: %s #%d on %s's target" % (why, k.id, who.get("name")))
                        return True
                    self._intent_changed()
                    self.frame.target_object(tgt)
                    self._pending = ("attack", tgt, k.id, now)
                    return True
        return False

    # ------------------------------------------------------------------ protect (the leader's side)
    PROTECT_RADIUS = 250.0          # the mob on a member stands this close to them (melee)
    PROTECT_REACH = 1500.0          # a member farther than this from us cannot be helped

    def threat(self, now: float):
        """A party member being hit: (member, attacker blip, member HP fraction) or None. 'Being
        hit' = their HP dropped within the last 2.5 s (the roster carries every member's HP); the
        attacker = the nearest live hostile within PROTECT_RADIUS of their blip. The lowest member
        first. Reads the roster at most every 0.4 s (any mode; the farming bot calls this)."""
        if now - self._threat_read_at >= 0.4:
            self._threat_read_at = now
            self._read()
            for m in self.members():
                obj = m["obj"]
                prev = self._hp_seen.get(obj)
                if prev is not None and m["hp"] < prev:
                    self._hit_at[obj] = now
                self._hp_seen[obj] = m["hp"]
        radar = getattr(self.brain, "_radar", None)
        if radar is None:
            return None
        # THE MEMBER'S OWN BOT, when it runs here, says exactly who is hitting it (its aggro ring):
        # a caster or archer shooting from beyond PROTECT_RADIUS was never found, and an elder that
        # heals itself shows no HP DROP between two reads while it is being hit (2026-10-01).
        told = {}
        if self.link is not None:
            for m in self.members():
                doc = self.link.get(m.get("name") or "")
                atk = [int(a) for a in (doc.get("attackers") or [])] if doc else []
                if atk:
                    told[m["obj"]] = atk
        hit = [m for m in self.members() if (now - self._hit_at.get(m["obj"], 0.0) < 2.5 or m["obj"] in told)
               and m.get("max_hp") and not self._dead(m)]
        for m in sorted(hit, key=lambda x: x["hp"] / x["max_hp"]):
            mb = self._blip(m["obj"])
            if mb is None or radar.dist(mb) > self.PROTECT_REACH:
                continue
            for a in told.get(m["obj"], ()):
                ab = self._blip(a)
                if ab is not None and ab.hostile and not ab.dead and radar.dist(ab) <= self.PROTECT_REACH:
                    return m, ab, m["hp"] / m["max_hp"]
            best, bd = None, self.PROTECT_RADIUS
            for b in radar.blips:
                if b.hostile and not b.dead:
                    d = ((b.x - mb.x) ** 2 + (b.y - mb.y) ** 2) ** 0.5
                    if d < bd:
                        best, bd = b, d
            if best is not None:
                return m, best, m["hp"] / m["max_hp"]
        return None

    FOLLOW_STALL = 6.0              # following, far, not a unit moved AND not closing for this long -> stalled
                                    # (the server re-sends MoveToPawn only every few seconds while a leg runs)
    FOLLOW_REISSUE = 8.0            # a follow older than this is clicked again when we are still far
    FOLLOW_STALL_WALK = 10.0        # a SECOND stall within this of the first -> a routed leg of our own

    def _intent_changed(self) -> None:
        """Any cast / selection / attack replaces the server's follow intention: forget it, so the
        next far-from-the-leader tick re-follows instead of trusting a follow that is over."""
        self._follow_at = 0.0
        self._follow_pending = False

    def _follow(self, snap, now: float) -> bool:
        """THE GAME'S OWN FOLLOW. Select the leader, click them again: the server's AI follows them
        continuously (moveToPawn every second), the way a person follows a party member -- not our
        leg-by-leg walk to where they last stood, which retraced their exact path and read as a bot.
        Our routed walk is the fallback when the server does not move us (no line of sight to them,
        or the follow was dropped)."""
        cfg = self.cfg
        if not cfg.follow or cfg.follow == "off" or self.brain is None:
            return False
        who = self.leader() if cfg.follow == "leader" else self.member_named(cfg.follow)
        if who is None:
            return False
        obj = who["obj"]
        b = self._blip(obj)
        d = self._dist(obj)
        if b is None or d is None or d <= cfg.follow_distance * 1.3:
            self._follow_pending = False
            return False                              # close enough (the server follow, if on, keeps us so)
        br = self.brain
        br.state = "follow"
        # the second click on the selected leader = follow
        if self._follow_pending:
            self._follow_pending = False
            if snap.target_obj == obj:
                self.frame.target_object(obj)
                self._follow_at = now
                self._follow_pos, self._follow_pos_at = br._pos, now
                self._follow_d, self._follow_d_at = d, now
                self.log("party: following %s" % who.get("name"))
                br._wait(0.5)
                return True
        if self._follow_at:
            if br._pos != self._follow_pos:
                self._follow_pos, self._follow_pos_at = br._pos, now
            if self._follow_d is None or d < self._follow_d - 30:
                self._follow_d, self._follow_d_at = d, now          # closing on the leader = moving
            elif d > self._follow_d:
                self._follow_d = d
            if now - max(self._follow_pos_at, self._follow_d_at) < self.FOLLOW_STALL:
                br._wait(0.4)                         # the server is moving us: nothing to do
                return True
            # far, following, and our position not refreshed for FOLLOW_STALL. Usually only the
            # FRAME is late (it refreshes when a move leg ends, every ~2 s under the server follow),
            # not the character -- and a walk of our own from that stale position landed BEHIND
            # where we really were: the "back step" (2026-09-21, 143 times in a morning). So: the
            # first stall just re-clicks the follow (server-side, cannot step back); only a second
            # stall soon after means the server really does not move us (no line of sight) -> one
            # routed leg of our own, then follow again.
            if now - self._follow_stall_at < self.FOLLOW_STALL_WALK:
                self._follow_at = 0.0
                self._follow_stall_at = 0.0
                br._walk_toward(b.x, b.y, stop_short=cfg.follow_distance)
                br._last_move = now
                br._last_move_pos = br._pos
                self.log("party: follow stalled twice -- walking toward %s myself" % who.get("name"))
                br._wait(0.6)
                return True
            self._follow_stall_at = now
            self._follow_at = 0.0
        # (re)issue: click the leader; selected already -> that click IS the follow
        self.frame.target_object(obj)
        if snap.target_obj == obj:
            self._follow_at = now
            self._follow_pos, self._follow_pos_at = br._pos, now
            self._follow_d, self._follow_d_at = d, now
            self.log("party: following %s" % who.get("name"))
            br._wait(0.5)
        else:
            self._follow_pending = True
            br._wait(0.3)
        return True

    def heal_members(self, snap, now: float) -> bool:
        """FARM-MODE member heals (cfg.heal_in_farm): the farming character casts the critical heal /
        heal on the lowest OTHER member under its line, within cast range -- the same reuse and
        cooldown bookkeeping as the support's maybe_act. Our own HP is the Low-HP list's job. Select
        this tick, cast the next (finished by maybe_act's pending step). True = the tick is spent."""
        cfg = self.cfg
        if not cfg.heal_in_farm or not (cfg.heal_skill_id or cfg.crit_heal_skill_id):
            return False
        if self._pending is not None:
            # the member is selected: cast (idle=False -> maybe_act does that step only, nothing else)
            self.maybe_act(snap, now, idle=False)
            return True
        if self._read() is None:
            return False
        members = [m for m in self.members() if not self._dead(m) and m.get("max_hp")
                   and (m["obj"] not in self._skipped or self._skipped[m["obj"]] < now)]
        for sid, line, kind, stamp, cd in (
                (cfg.crit_heal_skill_id, cfg.crit_heal_at, "critical heal", "_crit_at", cfg.crit_heal_cooldown),
                (cfg.heal_skill_id, cfg.heal_at, "heal", "_heal_at", cfg.heal_cooldown)):
            if (not sid or now - getattr(self, stamp) < cd or not self._ready(sid, now)
                    or not self._afford(sid, snap)):
                continue
            low = [m for m in members if m["hp"] / m["max_hp"] < line and self._in_range(m["obj"])]
            if low:
                m = min(low, key=lambda x: x["hp"] / x["max_hp"])
                setattr(self, stamp, now)
                return self._cast_on(m, sid, kind, now)
        return False

    def _cast_on(self, m: dict, sid: int, kind: str, now: float) -> bool:
        self._intent_changed()
        if skillinfo.is_targetless(sid):
            self.frame.use_skill(sid, kind)
            self.log("party: %s #%d" % (kind, sid))
            return True
        if m["obj"] == "self":
            self.frame.target_self()
        else:
            self.frame.target_object(m["obj"])
        self._pending = (kind, m["obj"], sid, now)
        return True

    def _refuse(self, obj: int, now: float) -> None:
        n = self._refusals.get(obj, 0) + 1
        self._refusals[obj] = n
        if n >= 3:
            self._skipped[obj] = now + 10.0
            self._refusals[obj] = 0
            self.log("party: cannot keep %s selected -- skipping them for 10 s" % self._name(obj))

    def _name(self, obj) -> str:
        if obj == "self":
            return "myself"
        return next((m.get("name") or str(obj) for m in self.members() if m["obj"] == obj), str(obj))

    def selecting(self) -> int:
        """The member we selected for a cast this tick (the brain's 10a must not re-grab the mob)."""
        return self._pending[1] if self._pending else 0
