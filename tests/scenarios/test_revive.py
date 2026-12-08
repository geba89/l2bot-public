"""Back from the dead (2026-11-05): a bot resurrected by the other bot or a player got up and fought
with no buffs. Death takes the buffs but not the timers: a cocktail stayed 'not due' for most of an
hour, the skill buffs waited for a gap with no mob near, and with the pause on death the bot got up
still engaged with the mob that killed it. Virtual clock. Run: python test_revive.py"""
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.copilot.layer import CopilotLayer
from l2bot.copilot.profile import ServerProfile
from l2bot.farmbrain import BuffItem, Cast, FarmBrain, FarmConfig
from l2bot.shareframe import Buff
import test_festival as tf
from test_festival import GroupFrame, Clock, ME

COCKTAIL, JUICE, TONIC = 9383, 9384, 9385
RAGE, MIGHT = 94, 1068                 # needs no selection / lands on the selection
NEAR = {100: [300, 0, 21531, 50000]}   # inside add_range, not attacking


class ReviveFrame(GroupFrame):
    def __init__(self, mobs):
        super().__init__(mobs)
        self.hp = 3000
        self.max_hp = 3000
        self.bar = {}                  # skill id -> seconds left at Clock 0, or -1 (a toggle)
        self.refused = set()

    def read(self):
        s = super().read()
        s.cur_hp, s.max_hp = self.hp, self.max_hp
        return s

    def read_buffs(self):
        return [Buff(i, 1, -1 if t == -1 else int(t - Clock.t)) for i, t in self.bar.items()
                if t == -1 or t > Clock.t]

    def use_skill(self, sid, name="", hold=None):
        super().use_skill(sid, name, hold)
        if sid not in self.refused:
            self.bar[sid] = Clock.t + 1200

    def read_chat(self, since=0): return ([], 0)

    def target_self(self):
        self.calls.append((Clock.t, "target_self", None))
        self.target_obj = ME

    def die(self, keep=False):
        self.hp = 0
        if not keep:
            self.bar.clear()

    def revive(self):
        self.hp = 2100


def setup(mobs=None, **over):
    f = ReviveFrame(dict(mobs) if mobs else {})
    kw = dict(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
              use_melee=True, player_attack=True, min_skill_period=1.0, on_death="hold")
    kw.update(over)
    b = FarmBrain(f, FarmConfig(**kw))
    b._geo = None
    tf.brain = b
    return f, b


def items(f): return [c[0] for c in f.calls if c[1] == "use_item"]
def casts(f, sid): return [c[0] for c in f.calls if c[1] == "use_skill" and c[2] == sid]
def pulls(f): return [c[0] for c in f.calls if c[1] == "target_object" and c[2] in f.mobs]


def down_and_up(f, keep=False):
    tf.run(f, 3.0)
    f.die(keep)
    tf.run(f, 5.0)
    f.revive()


def test_the_cocktail_comes_back_after_a_resurrect():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    down_and_up(f)
    assert len(items(f)) == 1
    tf.run(f, 3.0)
    assert len(items(f)) == 2, "the cocktail waited for its timer after the death: %s" % items(f)
    tf.run(f, 30.0)
    assert len(items(f)) == 2, "used more than once for one death"
    print("PASS: a cocktail is used again right after a resurrect, once")


def test_no_death_no_extra_cocktail():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    tf.run(f, 60.0)
    assert len(items(f)) == 1
    print("PASS: without a death the timer runs as before")


def test_buffs_go_before_the_pull_with_a_mob_in_sight():
    f, b = setup(NEAR, buff_items=[BuffItem(id=i, interval=3300.0) for i in (COCKTAIL, JUICE, TONIC)],
                 buff_keys=[Cast(id=RAGE), Cast(id=MIGHT)])
    b.cfg.enabled = False
    f.die()
    tf.run(f, 1.0)
    f.calls.clear()
    f.revive()
    b.cfg.enabled = True
    tf.run(f, 20.0)
    assert len(items(f)) == 3, items(f)
    assert casts(f, RAGE) and casts(f, MIGHT), f.calls[:12]
    assert pulls(f), "never went back to the farm"
    assert max(items(f) + casts(f, RAGE) + casts(f, MIGHT)) < min(pulls(f)), \
        "pulled before the buffs were on: %s" % f.calls[:12]
    print("PASS: every cocktail and buff goes before the next pull, with a mob in sight")


def test_every_cocktail_goes_before_the_pull():
    """More cocktails than the care budget lets through in a row: the ladder gets its turn between
    them, and that turn must not pull."""
    f, b = setup(NEAR, buff_items=[BuffItem(id=i, interval=3300.0) for i in (COCKTAIL, JUICE, TONIC, 9386, 9387)])
    b.cfg.enabled = False
    f.die()
    tf.run(f, 1.0)
    f.calls.clear()
    f.revive()
    b.cfg.enabled = True
    tf.run(f, 15.0)
    assert len(items(f)) == 5, items(f)
    assert max(items(f)) < min(pulls(f)), "pulled between the cocktails: %s" % f.calls[:14]
    print("PASS: a long list of cocktails is used up before the pull")


def test_a_mob_on_us_is_answered_first():
    f, b = setup(NEAR, buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)], buff_keys=[Cast(id=MIGHT)])
    b.cfg.enabled = False
    f.die()
    tf.run(f, 1.0)
    f.calls.clear()
    f.mobs[100][0] = 40
    f.hitters = {100}
    f.revive()
    b.cfg.enabled = True
    tf.run(f, 3.0)
    assert 100 in [c[2] for c in f.calls if c[1] == "target_object"], "stood there buffing while being hit"
    assert items(f), "the cocktail must still go out mid-fight"
    print("PASS: a mob hitting us is answered at once, and the cocktail still goes out")


def test_a_kept_bar_is_left_alone():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    f.bar = {i: Clock.t + 900 for i in (1040, 1068, 1204, 1035)}
    down_and_up(f, keep=True)                         # a Noblesse Blessing: the buffs survive
    tf.run(f, 10.0)
    assert len(items(f)) == 1, "burned a cocktail with the buffs still on"
    print("PASS: buffs that survived the death cost no cocktail")


def test_a_stray_effect_is_not_a_kept_bar():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    f.bar = {4000: Clock.t + 9000}                    # something the server leaves on
    down_and_up(f, keep=True)
    tf.run(f, 3.0)
    assert len(items(f)) == 2, "one leftover effect read as 'still buffed'"
    print("PASS: one leftover effect does not count as the buffs surviving")


def test_toggles_are_not_a_kept_bar():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    f.bar = {i: -1 for i in (5000, 5001, 5002, 5003)}
    down_and_up(f, keep=True)
    tf.run(f, 3.0)
    assert len(items(f)) == 2, "endless effects read as 'still buffed'"
    print("PASS: effects with no timer do not count as the buffs surviving")


def test_a_resurrect_while_paused_drops_the_killer():
    """pause_on_death + on_death 'hold': _dead_hold never runs, so nothing else clears the fight."""
    f, b = setup({100: [40, 0, 21531, 50000]}, buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)],
                 buff_keys=[Cast(id=MIGHT)])
    tmp = tempfile.mkdtemp()
    layer = CopilotLayer(f, ServerProfile(), sessions_dir=tmp, dotenv=False)
    b.copilot = layer
    f.bar[MIGHT] = Clock.t + 900                       # up to now the bot was fighting, buffed
    tf.run(f, 3.0)
    assert b._engaged_obj == 100, "the test needs a fight in progress"
    f.die()
    layer.ctl.pause("anomaly:death")
    tf.run(f, 5.0)
    assert b._engaged_obj == 100, "the test needs the fight to outlive the death, as it did live"
    f.calls.clear()
    f.revive()
    tf.run(f, 0.5)
    assert b._engaged_obj == 0, "got up still engaged with the mob that killed us"
    layer.ctl.resume("revived")
    tf.run(f, 10.0)
    assert items(f) and casts(f, MIGHT), f.calls[:12]
    assert max(items(f) + casts(f, MIGHT)) < min(pulls(f)), "went straight back at the killer: %s" % f.calls[:12]
    layer.close()
    print("PASS: resurrected while paused: the fight is dropped and the buffs go first")


def test_a_resurrect_with_the_farm_stopped_counts_at_the_next_start():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    tf.run(f, 3.0)
    assert len(items(f)) == 1
    f.die()
    tf.run(f, 2.0)
    b.cfg.enabled = False                              # on_death stop / To Village
    tf.run(f, 2.0)
    f.revive()
    tf.run(f, 2.0)
    assert len(items(f)) == 1, "a stopped farm uses nothing"
    b.cfg.enabled = True
    tf.run(f, 3.0)
    assert len(items(f)) == 2, "START after a death waited for the old timer"
    print("PASS: a resurrect with the farm stopped is remembered for the next START")


def test_a_relog_is_not_a_resurrect():
    f, b = setup(buff_items=[BuffItem(id=COCKTAIL, interval=3300.0)])
    tf.run(f, 3.0)
    f.max_hp = f.hp = 0                                # character select: the vitals are wiped
    tf.run(f, 3.0)
    f.max_hp = f.hp = 3000
    tf.run(f, 3.0)
    assert len(items(f)) == 1, "a relog burned a cocktail"
    print("PASS: a relog is not a resurrect")


def test_a_refused_buff_does_not_hold_the_farm():
    f, b = setup(NEAR, buff_keys=[Cast(id=RAGE)])
    f.refused = {RAGE}                                 # never shows on the bar
    b.cfg.enabled = False
    f.die()
    tf.run(f, 1.0)
    f.calls.clear()
    f.revive()
    b.cfg.enabled = True
    tf.run(f, 10.0)
    assert pulls(f), "a buff that never lands kept the bot standing"
    print("PASS: a buff the server refuses does not keep the bot from farming")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_the_cocktail_comes_back_after_a_resurrect, test_no_death_no_extra_cocktail,
                  test_buffs_go_before_the_pull_with_a_mob_in_sight, test_every_cocktail_goes_before_the_pull,
                  test_a_mob_on_us_is_answered_first,
                  test_a_kept_bar_is_left_alone, test_a_stray_effect_is_not_a_kept_bar,
                  test_toggles_are_not_a_kept_bar, test_a_resurrect_while_paused_drops_the_killer,
                  test_a_resurrect_with_the_farm_stopped_counts_at_the_next_start,
                  test_a_relog_is_not_a_resurrect, test_a_refused_buff_does_not_hold_the_farm):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
