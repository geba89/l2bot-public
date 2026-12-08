# How a tick flows — the order of everything the bot does

One decision per tick. `FarmBrain.run()` (l2bot/farmbrain.py) sleeps ~150 ms (jittered) and
calls `tick()`. `tick()` is a **priority ladder**: the first step that acts `return`s and the
rest of the ladder does not run this tick. Every step is a method on `FarmBrain`; the summon
controller and the co-pilot layer are separate objects the ladder calls into.

## Files

| file | owns |
|---|---|
| `l2bot/farmbrain.py` | the ladder (`tick`) and every farm feature as a method: survival (`_survival`, `_emergency_items`, `_heal`), rest (`_rest_heal`, `_maybe_buff`, `_buff_items`), rules (`_rules`), targeting (`_nearest_hostile`, `_pick_target`, `_begin_engage`), walking (`_walk_toward`), loot (`_loot_step`), spoil/corpse (steps 5c/10b3), attack (`_attack`, `_fire_attack`), patrol/recenter, fishing (`_fishing_step`, `_fish_react`, `_stop_rod`), death (`_dead_hold`), breaks (`_break_step`), limits, player watch |
| `l2bot/summon.py` | `SummonController.maybe_act()`: resummon → pending targeted buff → redirect → heal → recharge → tank → offensive skills → buffs. One pet command per call, rate-limited by `period` |
| `l2bot/copilot/layer.py` | `pump()` (frame → events), `flush_outbox()` (one chat line), the pause switch, alerts, whisper responder, session log, humanize profile |
| `l2bot/shareframe.py` | the only place that reads/writes the game (shared memory): `read()`, `read_radar()`, `read_pet()`, `read_chat()`, `target_object()`, `use_skill()`, `move_to()`, `say2()` … |
| `l2bot/webserver.py` | HTTP API + `/api/state`; it never decides anything about the fight, it only flips `cfg.enabled`, pause, and config |
| `l2bot/config_io.py` | farm.yaml ↔ `FarmConfig` |

So yes: **changing spoil, loot, fishing, heal or targeting means editing `farmbrain.py`**, which is
one big file (~2,400 lines). Each feature is its own method, but the ORDER lives in `tick()`.
Splitting it into per-feature modules would be pure code movement; it was deliberately not done
yet because only a live session can prove `tick()` unchanged. The tests in
`tests/test_brain_care.py` now cover enough of the ladder that a split is realistic.

## The ladder, top to bottom (numbers match the comments in `tick()`)

```
 revive     dead → alive (paused or stopped too): fight dropped, buff timers due again (_after_revive)
 co-pilot   pump frame → events; send one queued chat line; HOLD if paused (keeps all state)
 enabled?   STOP → after-stop leave (logout / char select), reset anchor, afk hold, fishing
 break      scheduled character-select break state machine (_break_step)
 afk        rhythm break hold — never with the rod out; ends at once if we take damage
 summon     SummonController.maybe_act()  ← before the pace gate, so the pet acts between our waits
            (heal skipped when the survival budget is spent; rod out → player casts blocked)
 anchor     first tick after START: capture the farm centre / join the patrol route
 pace gate  time < _next → nothing this tick   (every step below ends with _wait(...))
 sense      one radar read; moved? hit? cast confirmed? (feeds the give-up timers)
 rhythm     afk break / micro-pause — only idle, not under attack, not fishing
 -1  limits + player watch          → autostop
  0  dead                            → hold; death handler
  1  potions          ┐
  1b emergency items  │ SURVIVAL: each consumes the tick. At most care_max_streak (2) of 1/2/2b/2c
  2  low-HP cast      │ in a row (plus the summon heal), then the ladder MUST get a real turn.
  2a toggles, buffs   │ a toggle is pressed only when the buff bar disagrees (_keep_toggles).
  2b timed items      │ 1b (escape scroll) is exempt. A self-heal selects SELF first and checks
  2c upkeep rules     ┘ the real selection.
  2d fishing: rod out + engaged + I attack → pull rod in; fish on → reel/pump
  3  my mob died      → count, untarget (or queue corpse skills), loot next
  5  DEFEND           new damage & no live mob → target nearest attacker (geo gate, air fallback)
  5b summoner defend  something new hits ME while the pet tanks → switch pet to it
  5c corpse skills    sweep / corpse drain, bounded by corpse_timeout
  6  loot             pickup budget per kill; short grace for late drops (skipped if pet under attack)
     CAST GUARD       a player cast in flight → nothing below may retarget or move
  8  drop excluded    client auto-selected a raid boss / chest → untarget, blacklist
  9  no live mob      just resurrected: toggles, cocktails, buffs before any pull, mobs in sight or not
                      (_rebuffing); otherwise rest heal, self-buffs (both skipped while a mob is in add_range or the pet was
                      just hit) → fishing: engage a close mob or run the rod state machine
                      → farm: pick target (weighted), relocate (summoner), recenter / patrol
 10a selection ≠ my mob → re-select (own self-target: free; anything else: 5 strikes → skip mob)
 10b approach / follow-summon walk (hops; give-up when not closing)
 10b2 in-range give-up (HP not dropping, not moving, not hit; summoner: pet not closing / no HP drop)
 10b2b combat rules  (kind "skill")
 10b3 spoil (once per mob, in range)
 10c debuffs (once per mob, in range)
 10d attack skills (finisher first, rotation), or
 10e melee swing / short poll wait
```

## What resets the give-up timers (so they cannot fire during a legit fight)

`_active_at`: we moved, we took damage, the mob's HP dropped, **any** of our casts confirmed
(heals included). Summoner: pet closing on the mob, mob HP dropping, pet HP dropping (stun).

## Steps that can consume ticks repeatedly, and what bounds each

| step | bound |
|---|---|
| potions | 2.5 s between any two, 12 s per type |
| low-HP cast / summon heal / timed items / upkeep rules | **survival budget** (care_max_streak) + own cooldowns |
| corpse skills | corpse_timeout, list length |
| loot | pickup budget per kill, 3 tries per drop, loot_grace |
| rest heal / self-buffs | not while danger; buff-aware (won't recast an active buff for 6 s) |
| approach / follow | distance-progress give-up (10 s / 45 s backstop) |
| patrol / recenter | stuck guard 20 s per waypoint |
| fishing | cast refused 5× → autostop; server ends a stale rod itself |
| summon controller | `period` between any two commands; heal/tank/buffs each have cooldowns |

## Where to change what

- **Spoil / sweep**: `tick()` step 10b3 (cast) and 5c (corpse), `_in_skill_range`, config `spoil_*`,
  `auto_sweep`, `corpse_skills`.
- **Fishing**: `_fishing_step` (idle side: return to spot, face water, cast), `_fish_react` (rounds),
  `_stop_rod`, step 2d, the fish-mode branch in step 9. Config `mode`, `fish_*`.
- **Healing**: `_heal` (in fight), `_rest_heal` (idle), potions in `_survival`, `care_max_streak`.
- **Targeting**: `_nearest_hostile` (filters, priority ranks, geodata), `_pick_target` (weighted with
  the co-pilot), `_begin_engage`, defend in steps 5/5b, step 10a.
- **Summon**: `l2bot/summon.py` only; the brain reads `last_attack_at`, `selecting_for_buff`,
  `last_kind`, `blocked_cast`.
- **Co-pilot** (alerts, pause, whispers, humanize): `l2bot/copilot/*`; the brain touches it only at
  the top of `tick()`, in `_wait`, `_walk_toward`, `_pick_target` and the log hooks.
