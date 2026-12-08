"""Summon (servitor / pet) control — a SEPARATE subsystem from the farm brain.

Design goal: keep every line of summon logic out of the tuned, known-good combat
loop. The controller reads the shared frame itself and issues AT MOST ONE pet
command per tick through the same single-command channel the brain uses, so the
only touch-point inside FarmBrain.tick() is one early call:

    if self.summon.maybe_act(now):
        return                 # the summon consumed this tick's single command

Because that returns early only when `enabled` is True *and* something was due,
wiring it in cannot change existing farm behaviour until the user turns it on.

What each capability maps to on the wire (all already supported by the v48 DLL):
  * attack   -> DO_PET_ATTACK  (owner's current target)      via frame.pet_attack()
  * stop     -> DO_PET_STOP                                   via frame.pet_stop()
  * skill    -> CMD_PET_SKILL(action_id) (RequestActionUse)   via frame.pet_skill()
  * heal     -> the PLAYER casts a servitor-heal skill; on this server it auto-finds
               the summon, so it is a plain frame.use_skill(id) with NO retargeting.
  * rebuff   -> the PLAYER casts summon-buff skills; like the heal they auto-apply to the
               summon with NO targeting, so they are player SKILL ids via frame.use_skill(id),
               refreshed on a timer (no summon buff-awareness in v1).
  * resummon -> the PLAYER recasts the summon spell = frame.use_skill(summon_skill_id)
               when read_pet() shows nothing is out (pet_obj == 0).

Two kinds of "summon skills", easy to mix up:
  * BUFFS   are PLAYER skill ids (#id) -> use_skill, auto-apply to the summon (this note).
  * SKILLS  (offensive) are the SERVITOR casting on its target -> pet_skill(action_id),
            a RequestActionUse action id from the server (the 1000-range).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, List


@dataclass
class PetSkill:
    """One timed summon skill. `action_id` is overloaded by list:
      * in cfg.buffs   it is a PLAYER skill id (#id), cast via use_skill (auto-applies to summon);
      * in cfg.skills  it is a SERVITOR RequestActionUse action id, cast via pet_skill.
    Named `action_id` for historical reasons; treat it as 'the id for this entry'."""
    action_id: int
    cooldown: float = 5.0
    target: int = 0             # BUFFS only: 0 = no target (auto-applies to the summon, like the heal);
                                # 1 = select the summon FIRST, then cast (for buffs that need a target,
                                # e.g. Might). Ignored for offensive `skills`.
    _next: float = 0.0          # earliest monotonic time we may cast it again


@dataclass
class SummonConfig:
    """All summon knobs. Defaults are OFF/neutral so an absent farm.yaml `summon:`
    section leaves the subsystem dormant."""
    enabled: bool = False

    # --- resummon: the PLAYER skill id that summons the servitor -----------------
    summon_skill_id: int = 0
    resummon: bool = True
    resummon_cooldown: float = 8.0        # don't spam the summon spell while it casts
    resummon_cast_hold: float = 4.0       # the summon spell is a LONG cast; hold target changes this
                                          # long so the brain's give-up can't retarget and cancel it

    # --- tanking: keep the summon on our hostile during a fight ------------------
    attack: bool = True
    attack_period: float = 3.0            # re-issue pet-attack this often while fighting

    # --- heal: a PLAYER skill that auto-heals the summon (no target needed) ------
    heal_skill_id: int = 0
    heal_at: float = 0.6                  # cast when summon hp fraction is below this
    heal_cooldown: float = 3.0
    heal_emergency_at: float = 0.25       # heal even when the summon is IDLE (has no live target) if it
                                          # is below THIS fraction. Above it, an idle low summon is NOT
                                          # healed -- the tick is yielded so the brain can send it at a
                                          # mob first. This breaks the heal-livelock (see maybe_act).

    # --- recharge: the SERVITOR casts 'master recharge' to refill the PLAYER's MP ------------
    #   This is a servitor action (RequestActionUse id, like the offensive skills), NOT a player
    #   cast -- the summon does the casting, so it is a pet_skill(action_id). Triggered by OUR MP
    #   fraction dropping below recharge_at, in OR out of combat (out of MP is out of MP).
    recharge_action_id: int = 0
    recharge_at: float = 0.5              # cast when the PLAYER's mp fraction is below this
    recharge_cooldown: float = 5.0

    # --- summon skills ----------------------------------------------------------
    buffs: List[PetSkill] = field(default_factory=list)   # PLAYER buff skill ids (#id), use_skill,
                                                          # auto-apply to summon; timer-refreshed
    skills: List[PetSkill] = field(default_factory=list)  # SERVITOR action ids, pet_skill, in-fight

    # --- global pacing ----------------------------------------------------------
    period: float = 1.0                   # min seconds between ANY two summon commands


class SummonController:
    """Issues at most one summon command per call, honouring a global `period` so it
    never floods the shared command channel. Priority (highest first):
    resummon -> REDIRECT to a new target -> heal pet -> recharge master MP -> tank re-poke ->
    offensive skills -> buffs. The redirect sits above heal so a summon whose mob just died is sent
    at the next attacker immediately instead of standing idle while it gets healed."""

    def __init__(self, frame, cfg: SummonConfig, log: Callable[[str], None] = print,
                 debug: Callable[[str], None] | None = None):
        self.frame = frame
        self.cfg = cfg
        self.log = log
        self.debug = debug or (lambda m: None)   # routine chatter (re-pokes, offensive casts)
        self._last = 0.0            # last time we issued ANY summon command
        self._attack_at = 0.0       # last pet-attack issue
        self._heal_at = 0.0
        self._recharge_at = 0.0     # last master-recharge cast
        self._resummon_at = 0.0
        self._attacked_obj = 0      # the mob we last sent the summon at -> redirect it when it changes
        self._had_pet = False       # so summon loss/return is logged exactly once
        self._buff_pending = None    # a target-requiring buff we selected the summon for, to cast next tick
        self.blocked_cast = ""       # "resummon"/"heal"/"buff" the controller wanted but was vetoed
        self._buff_sel_tries = 0     # how many times we (re)selected the summon for that pending buff
        # Last time we ordered the summon to ATTACK/skill OUR target. The farm brain reads this so a
        # servitor actively fighting counts as activity -- otherwise a pure-summoner (player casts
        # nothing) trips the brain's give-up timer and thrashes targets. See FarmBrain.tick().
        self.last_attack_at = 0.0
        self.last_kind = ""          # first word of the last issued command ("heal", "pet", "resummon",
                                     # "buff", "recharge", "select"): the brain's survival budget reads it

    def maybe_act(self, now: float, player_casts_ok: bool = True, heal_ok: bool = True) -> bool:
        """Return True iff a summon command was issued this tick (caller must then skip
        the player's own action for this tick, since the command channel holds one).
        player_casts_ok=False (the fishing rod is out: the server rejects every player cast)
        skips resummon / heal / buffs and records the one it wanted in `blocked_cast`, so the
        brain can pull the rod in first; servitor actions (attack, its own skills) still go out.
        heal_ok=False: the brain's survival budget is spent (too many heals in a row without the
        fight loop getting a turn) -- skip the heal this call so the tick reaches acquisition."""
        cfg = self.cfg
        self.blocked_cast = ""
        if not cfg.enabled:
            return False
        # Global rate limit: at most one summon command per `period`.
        if now - self._last < cfg.period:
            return False

        # Never act while we're dead — a corpse can't resummon or cast.
        try:
            snap = self.frame.read()
        except Exception:
            return False
        if getattr(snap, "cur_hp", 1) <= 0:
            return False

        pet = self.frame.read_pet()

        # 1) RESUMMON — nothing is out: the player recasts the summon spell.
        if not pet:
            if self._had_pet:
                self.log("summon: lost")
                self._had_pet = False
                self._attacked_obj = 0   # a new summon must be re-sent at the target
                self._buff_pending = None  # nothing left to select/cast on; also releases the brain's
                                           # 10a hold (see selecting_for_buff)
            if (cfg.resummon and cfg.summon_skill_id
                    and now - self._resummon_at >= cfg.resummon_cooldown):
                if not player_casts_ok:
                    self.blocked_cast = "resummon"
                    return False
                self._resummon_at = now
                # Long hold: the summon spell casts for seconds -- without this the brain's give-up
                # timer (no summon activity while it's dead) would retarget and cancel the resummon.
                return self._issue(now,
                                   lambda: self.frame.use_skill(cfg.summon_skill_id,
                                                                hold=cfg.resummon_cast_hold),
                                   "resummon #%d" % cfg.summon_skill_id)
            return False
        if not self._had_pet:
            self.log("summon: out (npc %s lv %s)"
                     % (pet.get("npc_id"), pet.get("level")))
            self._had_pet = True
            # A FRESH summon has no buffs -> restart every buff timer so they re-apply now, rather
            # than letting a still-running cooldown from the previous summon leave this one fighting
            # unbuffed. (Static cooldowns must be anchored to 'summon out', not to wall time.)
            for b in cfg.buffs:
                b._next = 0.0
            self._buff_pending = None

        # 1b) PENDING BUFF — last tick we selected the summon for a target-requiring buff (e.g. Might);
        #     cast it now, BEFORE tank/attack, so no pet_attack fires while the summon is our target.
        if self._buff_pending is not None and not player_casts_ok:
            self.blocked_cast = "buff"
        elif self._buff_pending is not None:
            b = self._buff_pending
            petobj = pet.get("obj", 0)
            if snap.target_obj != petobj:
                # The selection did NOT hold (the brain's 10a re-grabbed the mob before it learned to
                # wait, or the client changed target). Casting now would land a summon buff on the MOB
                # (rejected) and burn the whole cooldown. Re-select, a few tries, then give up on it.
                self._buff_sel_tries += 1
                if self._buff_sel_tries > 3 or not petobj:
                    self._buff_pending = None
                    b._next = now + b.cooldown
                    self.log("summon: could not keep the summon selected for buff #%d -- skipped"
                             % b.action_id)
                    return False
                return self._issue(now, lambda o=petobj: self.frame.target_object(o),
                                   "re-select summon for buff #%d" % b.action_id)
            self._buff_pending = None
            b._next = now + b.cooldown
            return self._issue(now, lambda sid=b.action_id: self.frame.use_skill(sid),
                               "buff pet #%d (targeted)" % b.action_id)

        in_fight = bool(snap.has_target and snap.target_hostile and not snap.target_dead)

        # 1c) REDIRECT — the player's target CHANGED (their mob died, or they switched). Send the
        #     summon at the new mob NOW, ABOVE heal: a servitor whose target died goes idle and won't
        #     pick the next attacker itself, so if heal kept winning it would sit doing nothing while an
        #     add beats on it (which keeps it low, which keeps heal winning -- a deadlock). One
        #     pet-attack breaks it; the summon's own AI carries the fight while healing resumes below.
        if in_fight and cfg.attack and snap.target_obj != self._attacked_obj:
            self._attacked_obj = snap.target_obj
            self._attack_at = now
            self.last_attack_at = now
            return self._issue(now, self.frame.pet_attack, "pet attack (new target)", quiet=True)

        # 2) HEAL — a player cast that auto-heals the summon on this server.
        mhp = pet.get("max_hp", 0)
        if cfg.heal_skill_id and mhp > 0:
            frac = pet.get("cur_hp", 0) / mhp
            heal_due = frac < cfg.heal_at and now - self._heal_at >= cfg.heal_cooldown
            emergency = frac <= cfg.heal_emergency_at
            # LIVELOCK GUARD: do NOT heal an IDLE summon (no live target to attack) unless it's an
            # emergency. Healing consumes this tick and returns True, which makes FarmBrain.tick() return
            # BEFORE it reaches target acquisition -- so the summon never gets sent at the next mob, keeps
            # eating hits without attacking, stays low, and we heal it forever until our MP is gone and we
            # die. Skipping the heal yields the tick to the brain, which acquires a mob; once the summon
            # has a target again (in_fight) the REDIRECT above sends it and healing resumes normally.
            # A true emergency (below heal_emergency_at) still heals even when idle, so we don't lose it.
            if heal_due and (in_fight or emergency) and heal_ok:
                if not player_casts_ok:
                    self.blocked_cast = "heal"
                else:
                    self._heal_at = now
                    return self._issue(now, lambda: self.frame.use_skill(cfg.heal_skill_id),
                                       "heal pet %.0f%%" % (frac * 100))

        # 3) RECHARGE — the servitor refills the PLAYER's MP ('master recharge') when we run low.
        #    A servitor action (pet_skill), fired on OUR mp fraction, in or out of combat. Its own
        #    cooldown stops it re-firing while MP climbs back. Placed above tanking so an out-of-MP
        #    summoner recovers before the summon spends the tick chasing the next mob.
        if (cfg.recharge_action_id and snap.max_mp
                and snap.mp_ratio < cfg.recharge_at
                and now - self._recharge_at >= cfg.recharge_cooldown):
            self._recharge_at = now
            return self._issue(now, lambda: self.frame.pet_skill(cfg.recharge_action_id),
                               "recharge master (MP %.0f%%)" % (snap.mp_ratio * 100))

        # 4) TANK (re-poke) — same target, but re-issue periodically so a servitor that dropped its
        #    target (or the target's HP stalled) keeps hitting it without a manual poke.
        if in_fight and cfg.attack and now - self._attack_at >= cfg.attack_period:
            self._attack_at = now
            self.last_attack_at = now                # tell the brain the summon is fighting our mob
            return self._issue(now, self.frame.pet_attack, "pet attack", quiet=True)

        # 5) OFFENSIVE SKILLS — only while there is a live hostile.
        if in_fight:
            for sk in cfg.skills:
                if now >= sk._next:
                    sk._next = now + sk.cooldown
                    self.last_attack_at = now        # an offensive servitor cast is fighting too
                    return self._issue(now, lambda a=sk.action_id: self.frame.pet_skill(a),
                                       "pet skill %d" % sk.action_id, quiet=True)

        # 6) BUFFS — the PLAYER casts summon-buff skills (player SKILL ids via use_skill). Timer-
        #    refreshed (static cooldown, reset when a fresh summon appears -- see above). Two flavours,
        #    per-buff `target`:
        #      target 0 -> auto-applies to the summon with NO targeting (like the heal): cast directly.
        #      target 1 -> needs the summon selected first (e.g. Might): select it this tick, then the
        #                  1b pending-cast fires next tick. We do NOT advance _next until it casts.
        for b in cfg.buffs:
            if now < b._next:
                continue
            if not player_casts_ok:
                self.blocked_cast = self.blocked_cast or "buff"
                break
            if b.target == 1:
                petobj = pet.get("obj")
                if not petobj:
                    continue                              # no summon to select -> skip this buff
                if snap.target_obj != petobj:
                    self._buff_pending = b
                    self._buff_sel_tries = 0
                    return self._issue(now, lambda o=petobj: self.frame.target_object(o),
                                       "select summon for buff #%d" % b.action_id)
                # summon already selected -> fall through and cast now
            b._next = now + b.cooldown
            return self._issue(now, lambda sid=b.action_id: self.frame.use_skill(sid),
                               "buff pet #%d" % b.action_id)

        return False

    def selecting_for_buff(self) -> int:
        """The summon's object id while a target-requiring buff is waiting for the summon to be
        SELECTED (step 6 -> 1b spans two ticks). The brain's 10a 'make the selection match my mob'
        step must hold off while this is non-zero -- otherwise it re-targets the mob in between, the
        buff lands on the mob (rejected) and is lost for a full cooldown. 0 when nothing is pending."""
        if not self.cfg.enabled or self._buff_pending is None:
            return 0
        pet = self.frame.read_pet()
        return pet.get("obj", 0) if pet else 0

    # --- manual pokes (for the panel's buttons / a test tool) -----------------
    def stop(self) -> None:
        self.frame.pet_stop()

    def recall(self) -> None:
        self.frame.pet_goto()

    def dismiss(self) -> None:
        self.frame.pet_unsummon()

    def _issue(self, now: float, fn: Callable[[], None], what: str, quiet: bool = False) -> bool:
        """Run one frame command, stamp the rate-limit clock, and log it (DEBUG when `quiet`: the
        every-3-s tank re-poke would otherwise drown the console). Returns True so callers can
        `return self._issue(...)` to both act and signal 'tick consumed'."""
        self._last = now
        self.last_kind = what.split()[0] if what else ""
        try:
            fn()
            (self.debug if quiet else self.log)("summon: " + what)
        except Exception as e:                     # never let a pet action kill the loop
            self.log("summon: %s FAILED: %s" % (what, e))
        return True
