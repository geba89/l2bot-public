"""Invocation (2026-10-27): an elder's MP channel. Cast when MP is low and nobody needs it, then
STAND STILL for the channel -- no follow click, no buff, no herb (each one cancels it) -- break off
only when someone needs a heal; the server's 15 min reuse is kept, a refusal waits 60 s instead of
re-casting every 6 s. Virtual clock. Run: python test_invocation.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig
import test_festival as tf
import test_rest_spot as tr
from test_festival import Clock

INVOC = 1430


class ElderFrame(tr.SupportFrame):
    """The elder; the leader stands 600 away (a follow would walk us off the spot). Invocation is
    confirmed by the server unless it is on reuse."""
    def __init__(self):
        super().__init__()
        self.reuse_until = {}
    def read_radar(self):
        r = super().read_radar()
        for b in r.blips:
            if b.obj == tr.SINGER:
                b.x = int(self.x) + 600
        return r
    def read_skills(self):
        return [{"id": INVOC, "level": 1, "passive": False, "disabled": False}]
    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid))
        self.hold_cast(0.5 if hold is None else hold)
        if sid == INVOC and self.reuse_until.get(sid, 0) <= Clock.t:
            self.reuse_until[sid] = Clock.t + 900
            self._seq += 2
            self._last = (sid, 900000)


def setup():
    f = ElderFrame()
    f.mp = 200                                            # 20 % MP
    b = FarmBrain(f, FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0),
                                invocation_id=INVOC, invocation_at=0.3, herbs=False)); b._geo = None
    b.party = PartyController(f, PartyConfig(follow="leader", follow_distance=180, heal_at=0.6),
                              brain=b, log=lambda m: None)
    tf.brain = b
    return f, b


def casts(f): return [c for c in f.calls if c[1] == "use_skill" and c[2] == INVOC]


def test_cast_then_stand_still():
    f, b = setup()
    tf.run(f, 2.0)
    assert len(casts(f)) == 1, casts(f)
    n = len(f.calls)
    tf.run(f, 25.0)
    moved = [c for c in f.calls[n:] if c[1] in ("move_to", "target_object", "follow", "use_skill")]
    assert not moved, f"did something during the channel (cancels it): {moved[:4]}"
    assert b.state == "invocation"
    tf.run(f, 10.0)                                       # the channel is over: follow again
    assert b._channel is None
    assert len(casts(f)) == 1, "re-cast inside the server's reuse"
    print("PASS: Invocation cast once, then nothing at all for the channel; no re-cast in its reuse")


def test_breaks_off_when_the_leader_needs_a_heal():
    f, b = setup()
    tf.run(f, 3.0)
    assert b._channel is not None
    f.elder_hp = 500                                      # the leader at 38 %
    tf.run(f, 1.0)
    assert b._channel is None, "kept channelling while the leader needed a heal"
    print("PASS: the channel is broken off when someone needs a heal")


def test_not_started_when_needed_and_refusal_waits():
    f, b = setup()
    f.elder_hp = 500
    tf.run(f, 3.0)
    assert not casts(f), "started a 30 s channel while the leader needed a heal"
    f.elder_hp = 1300
    f.reuse_until[INVOC] = Clock.t + 9999                 # still on reuse (e.g. after a bot restart)
    tf.run(f, 30.0)
    assert len(casts(f)) == 1, f"a refused Invocation was re-cast {len(casts(f))} times in 30 s"
    print("PASS: not started while needed; a refused cast waits 60 s instead of hammering")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_cast_then_stand_still, test_breaks_off_when_the_leader_needs_a_heal,
                  test_not_started_when_needed_and_refusal_waits):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
