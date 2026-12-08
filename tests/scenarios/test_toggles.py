"""Toggles (2026-11-05): Soul Cry and the stances stay on until pressed again, so a press on a running
one switches it OFF. The buff list has no way to say so: its row is a recast timer. The Toggles list
presses only when the buff bar disagrees. Virtual clock. Run: python test_toggles.py"""
import logging
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import BuffItem, Cast, FarmBrain, FarmConfig
import test_festival as tf
import test_revive as tr
from test_festival import Clock

SOUL_CRY, VICIOUS = 1001, 312
ABOVE_30 = {"s": "my_mp", "op": "gt", "v": 30}


class ToggleFrame(tr.ReviveFrame):
    """A press flips the skill, as on the server. `lag` is how long the bar takes to show it."""

    def __init__(self, mobs):
        super().__init__(mobs)
        self.mp = 1000
        self.lag = 0.0
        self.invisible = set()         # effects that never reach the bar
        self.running = set()           # the truth on the server
        self.shown_at = {}

    def read(self):
        s = super().read()
        s.cur_mp = self.mp
        return s

    def read_buffs(self):
        for sid in list(self.running):
            if sid not in self.invisible and Clock.t >= self.shown_at.get(sid, 0):
                self.bar[sid] = -1
        for sid in list(self.bar):
            if sid not in self.running and Clock.t >= self.shown_at.get(sid, 0):
                del self.bar[sid]
        return super().read_buffs()

    def use_skill(self, sid, name="", hold=None):
        tf.GroupFrame.use_skill(self, sid, name, hold)
        if self.mp <= 0 or sid in self.refused:
            return
        self.running ^= {sid}
        self.shown_at[sid] = Clock.t + self.lag

    def die(self, keep=False):
        super().die(keep)
        self.running.clear()


def setup(mobs=None, toggles=(SOUL_CRY,), **over):
    f = ToggleFrame(dict(mobs) if mobs else {})
    kw = dict(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
              use_melee=True, player_attack=True, min_skill_period=1.0, on_death="hold")
    kw.update(over)
    kw.setdefault("toggle_keys", [Cast(id=i) for i in toggles])
    b = FarmBrain(f, FarmConfig(**kw))
    b._geo = None
    tf.brain = b
    return f, b


def presses(f, sid=SOUL_CRY): return tr.casts(f, sid)


def test_turned_on_once_and_left_on():
    f, b = setup()
    tf.run(f, 60.0)
    assert len(presses(f)) == 1 and SOUL_CRY in f.running, presses(f)
    print("PASS: a toggle is pressed once and stays on")


def test_never_pressed_while_already_on():
    f, b = setup()
    f.running = {SOUL_CRY}
    tf.run(f, 60.0)
    assert not presses(f) and SOUL_CRY in f.running, "a press on a running toggle switches it off"
    print("PASS: a toggle that is already on is never pressed")


def test_a_slow_bar_does_not_get_a_second_press():
    f, b = setup()
    f.lag = 3.0
    tf.run(f, 30.0)
    assert len(presses(f)) == 1 and SOUL_CRY in f.running, presses(f)
    print("PASS: the bar taking a moment to show it does not cost a second press")


def test_comes_back_after_the_server_ends_it():
    f, b = setup()
    tf.run(f, 3.0)
    f.running.clear()                                  # ran out of MP, or a Cancel
    tf.run(f, 8.0)
    assert len(presses(f)) == 2 and SOUL_CRY in f.running, presses(f)
    print("PASS: a toggle the server ended is turned back on")


def test_low_mp_starts_nothing():
    f, b = setup()
    f.mp = 100                                         # under buff_min_mp (15 %)
    tf.run(f, 10.0)
    assert not presses(f), "started a toggle with no MP to run it"
    f.mp = 800
    tf.run(f, 3.0)
    assert len(presses(f)) == 1
    print("PASS: low MP starts nothing; the toggle goes on when MP is back")


def test_conditions_turn_it_off_and_back_on():
    f, b = setup(toggle_keys=[Cast(id=SOUL_CRY, conditions=[ABOVE_30])])
    tf.run(f, 3.0)
    assert SOUL_CRY in f.running
    f.mp = 200
    tf.run(f, 8.0)
    assert SOUL_CRY not in f.running, "stayed on with its condition false"
    assert len(presses(f)) == 2
    tf.run(f, 20.0)
    assert len(presses(f)) == 2, "pressed again with nothing to change"
    f.mp = 900
    tf.run(f, 8.0)
    assert SOUL_CRY in f.running and len(presses(f)) == 3
    print("PASS: an 'only if' condition turns the toggle off and back on")


def test_a_row_switched_off_is_left_alone():
    f, b = setup(toggle_keys=[Cast(id=SOUL_CRY, enabled=False)])
    tf.run(f, 10.0)
    assert not presses(f)
    f.running = {SOUL_CRY}
    tf.run(f, 10.0)
    assert not presses(f) and SOUL_CRY in f.running, "a row switched off must not turn the skill off"
    print("PASS: a row switched off leaves the skill as it is, on or off")


def test_several_toggles_each_get_their_turn():
    f, b = setup(toggles=(SOUL_CRY, VICIOUS))
    tf.run(f, 10.0)
    assert f.running == {SOUL_CRY, VICIOUS}, f.running
    print("PASS: several toggles are all turned on")


def test_on_both_lists_it_is_pressed_once():
    f, b = setup(buff_keys=[Cast(id=SOUL_CRY, cooldown=5.0)])
    f.lag = 3.0                                        # the bar lags: a second list sees it as still off
    tf.run(f, 40.0)
    assert len(presses(f)) == 1 and SOUL_CRY in f.running, "two lists pressing one toggle: %s" % presses(f)
    print("PASS: a toggle also listed under Buffs is still pressed only once")


def test_a_row_switched_off_gives_the_skill_back_to_the_buff_list():
    f, b = setup(toggle_keys=[Cast(id=SOUL_CRY, enabled=False)], buff_keys=[Cast(id=SOUL_CRY)])
    tf.run(f, 5.0)
    assert len(presses(f)) == 1
    print("PASS: a disabled toggle row does not block the same skill in Buffs")


def test_pressed_mid_fight():
    f, b = setup({100: [40, 0, 21531, 50000]})
    f.hitters = {100}
    tf.run(f, 2.0)
    b.cfg.toggle_keys[0]._last = 0.0
    f.running.clear()                                  # a mob's Cancel, mid-fight
    tf.run(f, 3.0)
    assert SOUL_CRY in f.running and b._engaged_obj == 100
    print("PASS: a toggle lost in a fight comes back without dropping the fight")


def test_not_pressed_seated():
    f, b = setup()
    b._sitting = True
    tf.run(f, 5.0)
    assert not presses(f), "the server refuses a cast while seated"
    print("PASS: nothing is pressed while seated")


def test_a_bar_that_never_shows_it_stops_the_flipping():
    f, b = setup()
    f.invisible = {SOUL_CRY}
    seen = []
    handler = logging.Handler()
    handler.emit = lambda r: seen.append(r.getMessage())
    fb.log.addHandler(handler)
    try:
        tf.run(f, 120.0)
    finally:
        fb.log.removeHandler(handler)
    assert len(presses(f)) == fb.FarmBrain.TOGGLE_TRIES, presses(f)
    assert SOUL_CRY in f.running, "odd presses leave it as one press did"
    assert any("never agreed" in m for m in seen), "gave up without saying so"
    print("PASS: a toggle the bar never shows is pressed three times, then left on with a warning")


def test_a_resurrect_turns_it_back_on_before_the_pull():
    f, b = setup(tr.NEAR, buff_items=[BuffItem(id=tr.COCKTAIL, interval=3300.0)])
    b.cfg.enabled = False
    f.die()
    tf.run(f, 1.0)
    f.calls.clear()
    f.revive()
    b.cfg.enabled = True
    tf.run(f, 10.0)
    assert SOUL_CRY in f.running, "the toggle stayed off after the resurrect"
    assert max(presses(f)) < min(tr.pulls(f)), "pulled before the toggle was on: %s" % f.calls[:8]
    print("PASS: after a resurrect the toggle goes back on before the next pull")


def test_a_resurrect_retries_a_toggle_that_had_given_up():
    f, b = setup()
    f.invisible = {SOUL_CRY}
    tf.run(f, 60.0)
    assert len(presses(f)) == fb.FarmBrain.TOGGLE_TRIES
    f.invisible = set()
    f.die()
    tf.run(f, 3.0)
    f.revive()
    tf.run(f, 3.0)
    assert SOUL_CRY in f.running and len(presses(f)) == fb.FarmBrain.TOGGLE_TRIES + 1
    print("PASS: a resurrect gives a toggle that had given up another try")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_turned_on_once_and_left_on, test_never_pressed_while_already_on,
                  test_a_slow_bar_does_not_get_a_second_press, test_comes_back_after_the_server_ends_it,
                  test_low_mp_starts_nothing, test_conditions_turn_it_off_and_back_on,
                  test_a_row_switched_off_is_left_alone, test_several_toggles_each_get_their_turn,
                  test_on_both_lists_it_is_pressed_once, test_a_row_switched_off_gives_the_skill_back_to_the_buff_list,
                  test_pressed_mid_fight, test_not_pressed_seated, test_a_bar_that_never_shows_it_stops_the_flipping,
                  test_a_resurrect_turns_it_back_on_before_the_pull, test_a_resurrect_retries_a_toggle_that_had_given_up):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
