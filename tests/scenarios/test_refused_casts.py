"""REFUSED CASTS (2026-10-27 swamp): a mob behind something the geodata does not know refuses
every cast -- the bot walked in step by step for 10-30 s, 3-11 refusals in a row, on the same few
mobs. Now 3 refused casts in a row on one mob skip it (60 s ban) and the next mob is fought; with
an empty MP bar the refusals are the MP's fault and the mob is kept. Virtual clock.
Run: python test_refused_casts.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast
from test_defend import DefendFrame, Clock, NUKE

WALLED, OPEN = 501, 502


class WallFrame(DefendFrame):
    """WALLED stands 600 away and the server refuses every cast on it (the bot walks in after each
    refusal, as in the swamp); OPEN is 600 away the other way and fine. Walks arrive at once."""
    def __init__(self, mp=1000):
        super().__init__()
        self.mobs = {WALLED: [1000, 1600], OPEN: [1000, 400]}
        self.hp = {o: 3000 for o in self.mobs}
        self.mp = mp

    def read(self):
        s = super().read()
        s.cur_mp = self.mp
        return s

    def move_to(self, x, y):
        self.calls.append((Clock.t, "move_to", (x, y)))
        self.me = (int(x), int(y))

    def use_skill(self, sid, name="", hold=None):
        if self.target_obj == WALLED:                     # refused: no MagicSkillUse, no damage
            self.calls.append((Clock.t, "use_skill", sid)); self.hold_cast(0.9 if hold is None else hold)
            return
        super().use_skill(sid, name, hold)


def run(brain, f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(mp=1000):
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, use_melee=False, player_attack=True, approach=900,
                     jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=100, max_range=3000,
                     min_skill_period=1.0, attack_key_period=1.0)
    # 2.5 s like the real nuke: casts closer than the 1.2 s confirm grace never count as refused
    cfg.attack_keys = [Cast(id=NUKE, cooldown=2.5, name="Hydro Blast")]
    f = WallFrame(mp); b = FarmBrain(f, cfg); b._geo = None
    return f, b


def test_three_refusals_skip_the_mob():
    f, b = setup()
    run(b, f, 40.0)
    assert WALLED in b._blacklist, "the walled mob was never skipped"
    assert f.hp[OPEN] == 0, "the next mob was not fought after skipping the walled one"
    tried = [t for t, m, a in f.calls if m == "use_skill"]
    walks = [a for t, m, a in f.calls if m == "move_to"]
    assert len(walks) <= 4, f"kept walking in on the walled mob: {walks}"
    assert b.spots.trouble and b.spots.trouble[-1][2] == "refused", list(b.spots.trouble)
    print("PASS: 3 refused casts in a row -> the walled mob is skipped, the next one killed (%d casts)" % len(tried))


def test_no_mp_is_not_the_mobs_fault():
    f, b = setup(mp=50)                                   # 5 % MP: every refusal is the MP bar's
    run(b, f, 20.0)
    # (the older 'HP not dropping in range' timer may still drop it later -- that is not this rule)
    assert not any(k == "refused" for _, _, k in b.spots.trouble), "skipped a mob for refusals caused by an empty MP bar"
    print("PASS: refusals with an empty MP bar do not skip the mob")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_three_refusals_skip_the_mob, test_no_mp_is_not_the_mobs_fault):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
