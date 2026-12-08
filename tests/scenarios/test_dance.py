"""Dance rounds: while any dance / song is on, none is cast; once all have run out, the whole set
is danced back to back; an ordinary buff keeps its own refresh rule. Virtual clock.
Run: python test_dance.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast
from l2bot.shareframe import Buff
import test_assist as ta
from test_assist import Clock

FIRE, WARRIOR, FURY, WIND = 274, 271, 275, 1204


class DanceFrame(ta.AssistFrame):
    def __init__(self):
        super().__init__()
        self.bar = {}                                  # skill id -> expires at (virtual clock)

    def read_buffs(self):
        return [Buff(i, 1, int(t - Clock.t)) for i, t in self.bar.items() if t > Clock.t]

    def use_skill(self, sid, name="", hold=None):
        super().use_skill(sid, name, hold)
        self.bar[sid] = Clock.t + 120                  # a dance lasts 2 minutes


def setup(**over):
    f = DanceFrame()
    cfg = FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0), buff_refresh_at=60,
                     buff_cast_time=1.0, **over)
    cfg.buff_keys = [Cast(id=FIRE, cooldown=181), Cast(id=WARRIOR, cooldown=181), Cast(id=FURY, cooldown=181)]
    b = FarmBrain(f, cfg); b._geo = None
    return f, b


def buff_loop(f, b, seconds):
    end = Clock.t + seconds
    while Clock.t < end:
        if Clock.t >= b._next:
            b._buffs_tick = None                       # (the brain reads the bar once per tick)
            b._maybe_buff(f.read())
            if Clock.t >= b._next:
                b._wait(0.5)
        Clock.t = round(Clock.t + 0.1, 3)


def casts(f): return [(round(c[0]), c[2]) for c in f.calls if c[1] == "use_skill"]


def test_whole_set_then_wait_for_all_to_end():
    f, b = setup()
    buff_loop(f, b, 10.0)
    first = casts(f)
    assert [s for _, s in first] == [FIRE, WARRIOR, FURY], first      # all three, back to back
    assert first[-1][0] - first[0][0] <= 6, first
    f.calls.clear()
    f.bar[FIRE] = Clock.t + 5                          # Dance of Fire runs out first; the others are on
    buff_loop(f, b, 60.0)
    assert not casts(f), "re-danced one while others were still on (or at 60 s left)"
    buff_loop(f, b, 70.0)                              # now all have run out
    again = [s for _, s in casts(f)]
    assert again == [FIRE, WARRIOR, FURY], again
    print("PASS: the whole set back to back, then nothing until ALL dances have run out")


def test_off_keeps_the_old_rule_and_buffs_are_not_dances():
    f, b = setup(dance_rounds=False)
    b.cfg.buff_keys.append(Cast(id=WIND, cooldown=0))
    buff_loop(f, b, 10.0)
    assert sorted(s for _, s in casts(f)) == sorted([FIRE, WARRIOR, FURY, WIND])
    f.calls.clear()
    f.bar[FIRE] = Clock.t + 50                          # under the 60 s refresh: recast alone
    buff_loop(f, b, 3.0)
    assert [s for _, s in casts(f)] == [FIRE], casts(f)
    assert not FarmBrain._is_dance(Cast(id=WIND))
    print("PASS: dance rounds off = each one refreshed on its own; Wind Walk is not a dance")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_whole_set_then_wait_for_all_to_end, test_off_keeps_the_old_rule_and_buffs_are_not_dances):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
