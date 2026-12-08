"""A destroyer in the catacombs (2026-10-27): a mob is ALWAYS within add_range, HP drops under 30 %
and Zealot / Frenzy / Battle Roar must go out back to back -- each as soon as the one before has
finished casting, not after a flat 2 s -- and the weapon must be swinging again right after.
Rage (a SELF buff, no selection needed) must be kept up mid-fight, where between-fights buffing
never gets a turn. Virtual clock. Run: python test_destroyer.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast, Heal
from l2bot.shareframe import Buff
import test_assist as ta
from test_assist import Clock, MOB

ZEALOT, FRENZY, ROAR, RAGE, MIGHT = 420, 176, 121, 94, 1068
CAST_MS = 1000          # Frenzy's 1.5 s, cut by the destroyer's attack speed (the server says so)


class DestroFrame(ta.AssistFrame):
    """The server confirms each cast on the next read and states its real cast time; a self buff
    shows on the buff bar once confirmed."""

    def __init__(self):
        super().__init__()
        self.bar = {}                      # skill id -> expires at (virtual clock)

    def read_buffs(self):
        return [Buff(i, 1, int(t - Clock.t)) for i, t in self.bar.items() if t > Clock.t]

    def cast_time_ms(self):
        return CAST_MS

    def use_skill(self, sid, name="", hold=None):
        super().use_skill(sid, name, hold)
        if sid == RAGE:
            self.bar[RAGE] = Clock.t + 120


def setup(**over):
    f = DestroFrame()
    cfg = FarmConfig(enabled=True, mode="farm", use_melee=True, player_attack=True, loot=False, jitter=0.0,
                     farm_range=0, hand_delay=(0.0, 0.0), **over)
    cfg.heal_keys = [Heal(id=ZEALOT, cooldown=60, target=2, at=0.3, name="Zealot"),
                     Heal(id=FRENZY, cooldown=60, target=2, at=0.3, name="Frenzy"),
                     Heal(id=ROAR, cooldown=60, target=2, at=0.3, name="Battle Roar")]
    b = FarmBrain(f, cfg); b._geo = None
    ta.brain = b
    return f, b


def fighting(f, b):
    """Engage the mob that is always next to us (200 units: inside add_range)."""
    ta.run(f, 3.0)
    assert b._engaged_obj == MOB, "never engaged the mob"
    f.calls.clear()


def casts(f, *ids):
    return [(t, c) for t, k, c in f.calls if k == "use_skill" and (not ids or c in ids)]


def test_emergency_chain_back_to_back_then_swing():
    f, b = setup()
    fighting(f, b)
    f.hp = 450                                         # 15 %: all three are due
    ta.run(f, 8.0)
    got = casts(f, ZEALOT, FRENZY, ROAR)
    assert [c for _, c in got] == [ZEALOT, FRENZY, ROAR], got
    gaps = [round(got[i + 1][0] - got[i][0], 2) for i in range(2)]
    # the next skill goes as soon as the cast before it is over (1.0 s + the confirmation margin),
    # not a flat buff_cast_time later; one ladder turn between them is allowed (care_max_streak)
    assert all(g <= CAST_MS / 1000 + 0.75 for g in gaps), f"gaps {gaps} -- standing still between casts"
    last = got[-1][0]
    swing = [t for t, k, _ in f.calls if k == "attack" and t > last]
    assert swing and swing[0] - last <= CAST_MS / 1000 + 0.75, \
        f"weapon not clicked back right after the last cast: {swing[:1]} vs cast at {last}"
    print(f"PASS: Zealot / Frenzy / Battle Roar {gaps} s apart, attack again {swing[0] - last:.2f} s after the last")


def test_rage_kept_up_mid_fight_without_losing_the_mob():
    f, b = setup()
    fighting(f, b)
    b.cfg.buff_keys = [Cast(id=RAGE, cooldown=60, target=0, name="Rage")]   # due while the mob is on us
    ta.run(f, 3.0)
    assert casts(f, RAGE), "Rage never cast with a mob next to us"
    assert not [c for c in f.calls if c[1] == "target_self"], "selected myself mid-fight for a SELF buff"
    assert f.target_obj == MOB
    n = len(casts(f, RAGE))
    ta.run(f, 30.0)                                    # still on the bar: not again
    assert len(casts(f, RAGE)) == n, "recast Rage while it is still on"
    del f.bar[RAGE]                                    # ran out
    ta.run(f, 3.0)
    assert len(casts(f, RAGE)) == n + 1, "Rage not renewed mid-fight after it ran out"
    print("PASS: Rage kept up mid-fight, the mob stays selected")


def test_refused_rage_backs_off():
    f, b = setup()
    fighting(f, b)
    f.use_skill = lambda sid, name="", hold=None: ta.AssistFrame.use_skill(f, sid, name, hold)   # never lands
    b.cfg.buff_keys = [Cast(id=RAGE, cooldown=60, target=0, name="Rage")]
    ta.run(f, 45.0)
    n = len(casts(f, RAGE))
    assert 1 <= n <= 4, f"a refused Rage was retried {n} times in 45 s -- each one stops the weapon"
    print(f"PASS: a Rage that never lands (still on reuse) is tried {n}x in 45 s, backing off")


def test_selected_target_buff_waits_for_a_gap():
    f, b = setup()
    fighting(f, b)
    b.cfg.buff_keys = [Cast(id=MIGHT, cooldown=60, target=0, name="Might")]
    assert b._buff_needs_self(b.cfg.buff_keys[0]), "test premise: Might is cast on the selection"
    ta.run(f, 5.0)
    assert not casts(f, MIGHT), "a selected-target buff mid-fight would drop the mob"
    print("PASS: a buff that needs us selected still waits for a quiet moment")


def test_combat_buffs_off_keeps_the_old_rule():
    f, b = setup(combat_buffs=False)
    fighting(f, b)
    b.cfg.buff_keys = [Cast(id=RAGE, cooldown=60, target=0, name="Rage")]
    ta.run(f, 5.0)
    assert not casts(f, RAGE)
    print("PASS: combat buffs off -- self buffs only between fights, as before")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_emergency_chain_back_to_back_then_swing, test_rage_kept_up_mid_fight_without_losing_the_mob,
                  test_refused_rage_backs_off, test_selected_target_buff_waits_for_a_gap,
                  test_combat_buffs_off_keeps_the_old_rule):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
