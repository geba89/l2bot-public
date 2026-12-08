"""DUO SETUP -- one click configures a SUPPORT (buffer / healer) and the FARMER it supports to work
together, from the skills each character has actually learned.

Before this, a working duo meant about fifteen settings spread over two consoles: party mode,
follow, two heals with the right thresholds, recharge band, resurrect, buffs and who gets them,
accept_from on both sides, companions, protect, the death handler, the stop-on-death mirror... and
one wrong value (a critical heal ABOVE the normal one, 'stop' on death) quietly broke the pair.

`setup(brain, role, partner)` applies one side and returns a list of what it changed, in words.
Fields the user already filled are KEPT unless `overwrite` -- a duo setup never wipes a tuned
buff list. The console's /api/duo calls this, and with `both` asks the partner's own console
(found through the companion link) to apply the mirror side, so both bots are set in one go.
"""
from __future__ import annotations

from . import names

# Interlude heals by role: a FAST heal (2 s cast) is the critical one -- a 5 s Greater Heal starts
# too late for someone at 30 % -- and the STRONG heal tops up the rest.
FAST_HEALS = (1218, 1015)                 # Greater Battle Heal, Battle Heal
STRONG_HEALS = (1401, 1217, 1011)         # Major Heal, Greater Heal, Heal
RES_SKILLS = (1016,)                      # Resurrection
RECHARGE_SKILLS = (1013,)                 # Recharge

# Party buffs and who they are for (who_matches values). Only LEARNED ids are used.
BUFF_WHO = {
    # everyone
    1204: "all", 1040: "all", 1035: "all", 1045: "all", 1048: "all", 1036: "all", 1243: "all",
    1087: "all", 1062: "all", 1044: "all", 1257: "all", 1073: "all", 1389: "all", 1397: "all",
    # casters (MAtk / casting speed / MP)
    1059: "casters", 1085: "casters", 1078: "casters", 1303: "casters",
    # fighters (PAtk / attack speed / crits)
    1068: "fighters", 1086: "fighters", 1077: "fighters", 1242: "fighters", 1268: "fighters",
    1240: "fighters", 1388: "fighters",
}

ROLES = ("support", "leader")


def learned(brain) -> set:
    """Skill ids the character knows (empty when the frame has no skill list yet)."""
    try:
        return {int(s["id"]) for s in (brain.frame.read_skills() or [])}
    except Exception:
        return set()


def _first(ids, have):
    return next((i for i in ids if i in have), 0)


def _sk(sid: int) -> str:
    return "%s (#%d)" % (names.skill_name(sid) or "skill", sid) if sid else "none"


def _party_cfg(brain):
    """The LIVE PartyConfig: the controller's object (what the running brain reads), made the
    config's too so a save writes what is live."""
    from .party import PartyConfig
    pc = getattr(getattr(brain, "party", None), "cfg", None) or getattr(brain.cfg, "party_cfg", None) or PartyConfig()
    brain.cfg.party_cfg = pc
    if getattr(brain, "party", None) is not None:
        brain.party.cfg = pc
    return pc


def _add_name(lst, name) -> list:
    low = {x.strip().lower() for x in lst}
    return list(lst) + ([name] if name.lower() not in low else [])


def _death_wait(cfg, changes) -> None:
    """Both sides: a death WAITS for the partner's resurrection (then To Village), never 'stop'
    (a stopped bot cannot accept it), and the console's stop-on-death mirror follows."""
    if cfg.on_death != "village" or cfg.death_wait < 60:
        cfg.on_death, cfg.death_wait = "village", max(120.0, float(cfg.death_wait or 0))
        changes.append("Safety > When I die: wait %.0f s for a resurrection, then To Village" % cfg.death_wait)
    if "dead" in (cfg.stop_on or []):
        cfg.stop_on = [k for k in cfg.stop_on if k != "dead"]


def setup(brain, role: str, partner: str, overwrite: bool = False, link_only: bool = False) -> list:
    """Configure THIS bot's side of the duo. Returns the changes, one line each. `link_only`: the
    NAMES only (accept / companions / follow) -- a team template already carries its skills."""
    if role not in ROLES:
        raise ValueError("role must be support or leader")
    partner = (partner or "").strip()
    if not partner:
        raise ValueError("pick the partner character")
    cfg, pc, have = brain.cfg, _party_cfg(brain), learned(brain)
    changes = []
    pc.accept_from = _add_name(pc.accept_from or [], partner)      # invitations + resurrections
    pc.companions = _add_name(pc.companions or [], partner)        # works with or without a party
    changes.append("Party & team > Partner: %s's invitations and resurrections accepted, linked without a party too" % partner)
    _death_wait(cfg, changes)

    if link_only:
        if role == "support" and (pc.follow or "leader") != "off":
            pc.follow = partner
            changes.append("Party & team > Support: following %s" % partner)
        if role == "support" and pc.recharge_skill_id and (pc.recharge_who or "all") == "all":
            pc.recharge_who = partner
        return changes

    if role == "leader":
        if not pc.protect:
            pc.protect = True
            changes.append("Party & team > Farmer: protect %s -- their attacker is engaged" % partner)
        pc.protect_at = pc.protect_at or 0.6
        if not pc.hold_dead:
            pc.hold_dead = True
            changes.append("Party & team > Farmer: %s dead -> pull nothing new, defend only until they are back up" % partner)
        if hasattr(cfg, "rest_mp_party") and not cfg.rest_mp_party:
            cfg.rest_mp_party = True
            changes.append("MP & resting: out of MP -> wait (defending only) for %s's recharge" % partner)
        return changes

    # ---- support
    cfg.mode = "party"
    pc.enabled = True
    pc.follow = partner
    changes.append("Character > Role: Party support; Party & team > Support: following %s" % partner)
    fast, strong = _first(FAST_HEALS, have), _first(STRONG_HEALS, have)
    if overwrite or not pc.heal_skill_id:
        pc.heal_skill_id = strong or fast
        pc.heal_at, pc.heal_cooldown = 0.70, 1.0
        if pc.heal_skill_id:
            changes.append("Party & team > Support: heal %s under 70 %%" % _sk(pc.heal_skill_id))
    if overwrite or not pc.crit_heal_skill_id:
        crit = fast if fast and fast != pc.heal_skill_id else 0
        pc.crit_heal_skill_id = crit
        pc.crit_heal_at, pc.crit_heal_cooldown = 0.45, 1.0
        if crit:
            changes.append("Party & team > Support: critical heal %s under 45 %% (the fast one goes first)" % _sk(crit))
    # a critical line ABOVE the normal one turns the pair upside down (seen live: 60 % vs 40 %)
    if pc.crit_heal_skill_id and pc.heal_skill_id and pc.crit_heal_at > pc.heal_at:
        pc.crit_heal_at, pc.heal_at = pc.heal_at, pc.crit_heal_at
        changes.append("Party & team > Support: heal lines swapped: critical %.0f %% < normal %.0f %%" % (pc.crit_heal_at * 100, pc.heal_at * 100))
    if overwrite or not pc.res_skill_id:
        pc.res_skill_id = _first(RES_SKILLS, have)
        if pc.res_skill_id:
            changes.append("Party & team > Support: resurrect %s" % _sk(pc.res_skill_id))
    if overwrite or not pc.recharge_skill_id:
        pc.recharge_skill_id = _first(RECHARGE_SKILLS, have)
        if pc.recharge_skill_id:
            # from 60 %: recharging only under 40 % left the elder idle while the farmer drained,
            # then both sat for minutes (2026-10-28 15:57-16:13). Under keep 30 % it heals only.
            pc.recharge_at, pc.recharge_to, pc.recharge_who = 0.60, 0.85, partner
            pc.recharge_keep = pc.recharge_keep or 0.30
            changes.append("Party & team > Support: recharge %s from 60 %% up to 85 %% MP, keeping 30 %% of my own for heals" % partner)
    if overwrite or not pc.buffs:
        from .party import PartyBuff
        buffs = [PartyBuff(sid, 30.0, who, 8.0) for sid, who in BUFF_WHO.items() if sid in have]
        if buffs:
            pc.buffs = buffs
            changes.append("Party & team > Party buffs: " + ", ".join(names.skill_name(b.skill_id) or str(b.skill_id) for b in buffs))
    pc.cures = True
    pc.protect = False                    # the support does not run off after mobs
    return changes
