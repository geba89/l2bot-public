"""The AoE recipe: Frost Wall only with 2+ monsters on me, the single-target nuke otherwise.
Run: python test_aoe_rule.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast
from l2bot.shareframe import Radar, Blip, BLIP_HOSTILE
from test_assist import AssistFrame, Clock, ME
from l2bot.shareframe import Blip, BLIP_HOSTILE


class GroupFrame(AssistFrame):
    """The engaged mob (from AssistFrame) plus `pack`: extra live mobs [(obj, x, y)] around it.
    (Was imported from test_festival, a suite lost with the temp scratchpad on 2026-09-28.)"""
    mp = 700

    def __init__(self, pack):
        super().__init__(); self.pack = pack
    def read(self):
        s = super().read(); s.cur_mp = self.mp; return s
    def read_radar(self):
        r = super().read_radar()
        for o, x, y in self.pack:
            r.blips.append(Blip(o, x, y, BLIP_HOSTILE, False, z=0, type_id=21245, name="mob"))
        return r

FROST, HYDRO = 1174, 1235


def run(f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(pack):
    global brain
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, use_melee=False, player_attack=True,
                     jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=200,
                     min_skill_period=1.0, attack_key_period=1.0)
    cfg.attack_keys = [
        Cast(id=FROST, cooldown=1.0, name="Frost Wall",
             conditions=[{"s": "adds", "op": "ge", "v": 2}]),      # 2+ monsters on me
        Cast(id=HYDRO, cooldown=1.0, name="Hydro Blast"),          # otherwise (and while Frost Wall cools)
    ]
    f = GroupFrame(pack); brain = FarmBrain(f, cfg); brain._geo = None
    f.x, f.y = 180, 0
    return f


def casts(f): return [a for _, m, a in f.calls if m == "use_skill"]


def test_alone_single_target():
    f = setup([])                                  # only the engaged mob within add_range
    run(f, 6.0)
    assert FROST not in casts(f) and HYDRO in casts(f), casts(f)
    print("PASS: one monster -> the single-target nuke, never the AoE")


def test_two_or_more_aoe():
    f = setup([(301, 210, 40)])                    # a second mob 40 units from the first
    run(f, 6.0)
    assert casts(f) and casts(f)[0] == FROST, casts(f)
    print("PASS: two monsters -> Frost Wall first (the single-target nuke fills its 15 s reuse)")


class RefusingFrame(GroupFrame):
    """The server refuses Frost Wall (it is still cooling); the single-target nuke is fine."""
    def __init__(self, pack, refuse=FROST):
        super().__init__(pack); self.refuse = refuse; self.sysmsgs = []
    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid))
        self.hold_cast(self._cast_default_hold if hold is None else hold)
        if sid != self.refuse:
            self._pending = 1                       # accepted -> cast_seq advances
        else:
            self.sysmsgs.append(48)                 # "is being prepared for reuse"
    def read_sys(self, since): return ([{"id": since + k + 1, "msg": i} for k, i in enumerate(self.sysmsgs[since:])], len(self.sysmsgs))


def test_a_refused_aoe_does_not_silence_the_rotation():
    global brain
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, use_melee=False, player_attack=True,
                     jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=200,
                     min_skill_period=1.0, attack_key_period=1.0)
    cfg.attack_keys = [Cast(id=FROST, cooldown=1.0, name="Frost Wall"),
                       Cast(id=HYDRO, cooldown=1.0, name="Hydro Blast")]
    f = RefusingFrame([(301, 210, 40)]); brain = FarmBrain(f, cfg); brain._geo = None
    f.x, f.y = 180, 0
    t0 = Clock.t; run(f, 8.0)
    cs = [(round(t - t0, 1), a) for t, m, a in f.calls if m == "use_skill"]
    hydro = [t for t, a in cs if a == HYDRO]
    assert hydro, f"the refused AoE silenced the whole rotation: {cs}"
    assert hydro[0] <= 3.0, f"the ready nuke waited {hydro[0]:.1f} s after the refusal: {cs}"
    gaps = [round(b - a, 1) for a, b in zip(hydro, hydro[1:])]
    assert not gaps or max(gaps) <= 2.5, f"gaps between casts: {gaps}"
    print("PASS: a refused AoE backs off alone -- the ready single-target nuke keeps firing (%s)" % cs[:5])


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_alone_single_target, test_two_or_more_aoe, test_a_refused_aoe_does_not_silence_the_rotation):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
