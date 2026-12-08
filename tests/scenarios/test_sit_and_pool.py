"""SIT / STAND, THE MP POOL PLAN, LOOT AFTER A WAIT (2026-10-28, spellsinger + elven elder).

- The elder stood up, 'sat' 1.6 s later -- the server drops a press made while the last one still
  animates -- cast Invocation standing, and its 'stand up' then SAT it down: 2.5 min unable to move
  while the spellsinger died alone. Presses are now spaced, and "you cannot move while sitting"
  (sys 31) corrects a belief that went wrong anyway.
- Invocation during a rest: the elder stands up, channels, sits again.
- The pool plan (rest_pool_to): the farmer fights on to its own rest_mp_at with no standing wait
  for recharges, then rests until the party's MP added up is at the line.
- A drop clicked before a recharge wait was given up at once after it (its 20 s clock ran through
  the wait), and the loot step ran while seated at the rest spot ("cannot be reached").
Virtual clock. Run: python test_sit_and_pool.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig
from l2bot.shareframe import Radar, Blip, BLIP_PLAYER, BLIP_ITEM
import test_festival as tf
import test_rest_spot as tr
from test_festival import Clock

INVOC = 1430


class ServerSit:
    """A server's sit toggle: a press within DROP s of the previous accepted one is ignored."""
    DROP = 2.0

    def sit(self):
        self.calls.append((Clock.t, "sit", None))
        if Clock.t - self._sit_ok_at < self.DROP:
            self.dropped += 1
            return
        self._sit_ok_at = Clock.t
        self.sitting = not self.sitting


class ElderFrame(ServerSit, tr.SupportFrame):
    """The elder beside its resting leader. Invocation is refused while seated (sys 31), works
    standing; sys messages come from `self.sys`."""
    def __init__(self):
        super().__init__()
        self.sys = []
        self.reuse = 0.0
        self._sit_ok_at = -1e9                             # (set here: the fake's __getattr__ stubs
        self.dropped = 0                                   #  every attribute it does not have)

    def step(self):
        mp = self.mp
        super().step()
        self.mp = mp                                      # MP holds still: these tests are about the presses

    def read_skills(self):
        return [{"id": INVOC, "level": 1, "passive": False, "disabled": False}]

    def read_sys(self, since):
        return [m for i, m in enumerate(self.sys) if i >= since], len(self.sys)

    def use_skill(self, sid, name="", hold=None):
        self.calls.append((Clock.t, "use_skill", sid))
        self.hold_cast(0.5 if hold is None else hold)
        if self.sitting:
            self.sys.append({"id": len(self.sys) + 1, "msg": 31, "args": []})   # "You cannot move while sitting"
            return
        if sid == INVOC and self.reuse <= Clock.t:
            self.reuse = Clock.t + 900
            self._seq += 2
            self._last = (sid, 900000)


def elder(mp=600):
    f = ElderFrame()
    f.mp = mp
    b = FarmBrain(f, FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0), herbs=False,
                                invocation_id=INVOC, invocation_at=0.3, invocation_time=10.0)); b._geo = None
    b.party = PartyController(f, PartyConfig(follow="leader", heal_at=0.6), brain=b, log=lambda m: None)
    b.party.link = link = tr.FakeLink()
    tf.brain = b
    return f, b, link


def test_presses_are_spaced_and_never_desync():
    f, b, link = elder(mp=950)                            # full: no Invocation in the way
    tf.run(f, 3.0)
    assert f.sitting and b._sitting
    link.resting = False                                  # the leader blinks up ...
    tf.run(f, 1.6)
    link.resting = True                                   # ... and down again 1.6 s later (12:10:29-31)
    tf.run(f, 6.0)
    assert not f.dropped, f"{f.dropped} press(es) made inside the server's animation"
    assert f.sitting == b._sitting, "the bot's belief and the character disagree"
    link.resting = False
    tf.run(f, 4.0)
    assert not f.sitting, "still seated after the leader stood up -- the 12:11 stuck"
    print("PASS: sit/stand presses spaced past the animation -- the bot and the character agree")


def test_server_says_sitting_is_believed():
    f, b, link = elder(mp=950)
    link.resting = False
    tf.run(f, 2.0)
    f.sitting = True                                      # a press the bot thinks did the opposite
    f._sit_ok_at = Clock.t - 10
    f.sys.append({"id": len(f.sys) + 1, "msg": 31, "args": []})
    tf.run(f, 2.0)
    assert not f.sitting, "sys 31 ('cannot move while sitting') did not stand us up"
    print("PASS: 'you cannot move while sitting' from the server -> the bot stands up")


def test_invocation_while_resting_stands_casts_sits():
    f, b, link = elder(mp=600)                            # 60 %: over invocation_at, but resting
    tf.run(f, 1.5)
    assert f.sitting, "should sit with the resting leader first"
    tf.run(f, 8.0)
    inv = [c for c in f.calls if c[1] == "use_skill" and c[2] == INVOC]
    assert inv, "Invocation never cast during the rest"
    assert not [m for m in f.sys if m["msg"] == 31], "cast Invocation while seated (refused)"
    assert f.reuse > Clock.t, "the server never took Invocation"
    tf.run(f, 15.0)                                       # the channel is over, the leader still rests
    assert f.sitting and b._sitting, "did not sit down again after the channel"
    print("PASS: resting + Invocation ready -> the elder stands, channels, sits again")


def pool_farmer(**over):
    f, b = tr.setup(**{"rest_pool_to": 0.8, **over})
    return f, b


def test_pool_waits_standing_while_the_elder_has_mp():
    f, b = pool_farmer()
    f.mp = 150                                            # 15 %: under rest_mp_at 30 %, elder full
    tf.run(f, 10.0)
    # 35 s of recharges standing beat a 5 min sit for the pool (2026-10-28 15:57-16:13)
    assert b.state == "wait-mp", b.state
    assert b._rest_trip is None and tr.dist(f, tr.START) < 50, "walked off to sit although the elder can recharge"
    print("PASS: pool plan -- with the elder's MP to give, the farmer waits standing for recharges")


def test_pool_sits_until_the_healer_is_back():
    f, b = pool_farmer(rest_pool_to=0.5)
    f.mp = 150
    f.elder_mp = 840                                      # 30 %: under the 40 % 'can still recharge' line
    states, sat_at_spot, elder_at_end = set(), False, None
    for _ in range(1200):                                 # 120 s, watched step by step
        tf.run(f, 0.1)
        if not sat_at_spot:
            states.add(b.state)                           # (before the sit: no standing wait)
        sat_at_spot |= f.sitting and tr.dist(f, tr.SPOT) <= fb.FarmBrain.REST_ARRIVE
        if sat_at_spot and elder_at_end is None and b._rest_trip is not None and b._rest_trip["phase"] == "back":
            elder_at_end = f.elder_mp / 2800
    assert "wait-mp" not in states, "stood waiting for a recharge the elder cannot give"
    assert sat_at_spot, "did not go to the rest spot and sit"
    # pool 50 % = 1900 of 3800 comes with our bar full and the elder at ~32 % -- the 16:55 death.
    # The rest must hold until the healer is back over its keep line.
    assert elder_at_end is not None, "the rest never ended"
    # (no link in this fake: the keep line is the RECHARGER_MP fallback)
    assert elder_at_end >= fb.FarmBrain.RECHARGER_MP, "rest ended with the healer at %.0f%%" % (elder_at_end * 100)
    print("PASS: pool plan -- elder dry: sit until the pool AND the healer are back (elder %.0f%%)" % (elder_at_end * 100))


def test_pool_member_trigger_under_the_floor():
    f, b = pool_farmer()
    f.elder_mp = 600                                      # 21 %: low, but we are full -- fight on (18:49)
    tf.run(f, 8.0)
    assert b._rest_trip is None, "a low elder alone must not stop a full nuker"
    f.elder_mp = 200                                      # 7 %: no heals left
    tf.run(f, 20.0)
    assert b._rest_trip is not None, "a nearly dry support must start the rest"
    print("PASS: pool plan -- a low elder alone does not stop us; a dry one (under 10 %) does")


class KeepLink:
    """The elder's link document: its own recharge keep line and where it stands."""
    def __init__(self, keep=0.30, x=None, y=None):
        self.keep, self.x, self.y, self.mp = keep, x, y, 1000
    def names(self): return ["bob"]
    def get(self, name):
        if name != "bob":
            return None
        import time as _t
        return {"name": "bob", "mode": "party", "recharge_keep": self.keep, "hp": 1300, "max_hp": 1300,
                "x": self.x or 0, "y": self.y or 0, "t": _t.time()}


def test_recharge_wait_uses_the_elders_keep_line():
    f, b = pool_farmer()
    b.party.link = KeepLink(keep=0.30)
    f.mp = 150                                            # we are low
    f.elder_mp = 1050                                     # 37.5 %: over its 30 % keep (+5 %): it can give
    tf.run(f, 6.0)
    assert b.state == "wait-mp" and b._rest_trip is None, "the elder can still recharge -- wait standing"
    f.elder_mp = 900                                      # 32 %: under keep + margin -- heals only now
    tf.run(f, 20.0)
    assert b._rest_trip is not None, "both low -> rest"
    print("PASS: the elder's own keep line (from its link) decides 'wait for recharges' vs 'both rest'")


def test_farmer_walks_back_to_a_support_left_behind():
    f, b = tr.setup(rest_spot=[])
    lk = KeepLink(x=int(f.x) - 1400, y=int(f.y))          # stuck on the terrain 1,400 behind (18:19)
    b.party.link = lk
    tf.run(f, 3.0)
    assert b.state == "wait-support", b.state
    assert f.x < tr.START[0] - 100, "did not walk back toward the support"
    lk.x = int(f.x) - 300                                 # it caught up
    tf.run(f, 2.0)
    assert b.state != "wait-support", "still holding with the support beside us"
    print("PASS: support 1,400 behind -> no new pulls, walk back to it; farm on once it is near")


def test_drop_clicked_before_a_wait_is_clicked_again():
    f, b = tr.setup(loot=True, rest_spot=[])
    drop = Blip(9100, f.x + 300, f.y, BLIP_ITEM, False, z=0, type_id=57)
    b._radar = Radar(int(f.x), int(f.y), [drop], z=0)
    assert b._loot_step()                                 # first click
    Clock.t += 40.0                                       # a 35 s recharge wait, nothing moved
    b._radar = Radar(int(f.x), int(f.y), [drop], z=0)
    b._loot_step()
    assert drop.obj not in b._loot_ignore, "the drop was given up straight after the wait"
    picks = [c for c in f.calls if c[1] == "target_object" and c[2] == drop.obj]     # a pickup = select the drop
    assert len(picks) >= 2, f"no fresh click after the wait: {picks}"
    print("PASS: a drop clicked before a recharge wait is clicked again after it, not given up")


def test_no_loot_while_seated():
    f, b = tr.setup(loot=True)
    f.elder_mp = 300                                      # to the rest spot, sit
    tf.run(f, 20.0)
    assert f.sitting
    n = len(f.calls)
    f.items = [Blip(9101, int(f.x) + 400, int(f.y), BLIP_ITEM, False, z=0, type_id=57)]
    orig = f.read_radar
    f.read_radar = lambda: Radar(int(f.x), int(f.y), orig().blips + f.items, z=0)
    tf.run(f, 5.0)
    assert not [c for c in f.calls[n:] if c[1] == "target_object" and c[2] == 9101], "clicked a drop while seated"
    assert 9101 not in b._loot_refused, "a drop was written off while we sat"
    print("PASS: no pickup clicks while seated at the rest spot")


class MovingSitFrame(ElderFrame):
    """A server that ignores a sit request while the character is moving (no message)."""
    def sit(self):
        if self.dest is not None and not self.sitting:
            self.calls.append((Clock.t, "sit-ignored", None))
            return
        super().sit()


def test_no_sit_while_moving():
    f = MovingSitFrame()
    f.mp = 950
    b = FarmBrain(f, FarmConfig(enabled=True, mode="party", jitter=0.0, hand_delay=(0.0, 0.0), herbs=False)); b._geo = None
    b.party = PartyController(f, PartyConfig(follow="leader", heal_at=0.6), brain=b, log=lambda m: None)
    b.party.link = link = tr.FakeLink()
    tf.brain = b
    f.dest = (f.x + 2000, f.y)                            # still following the leader onto the rest spot
    tf.run(f, 4.0)
    assert not [c for c in f.calls if c[1] == "sit-ignored"], "pressed sit while still moving (20:30:28)"
    assert f.sitting and b._sitting, "did not end up seated beside the resting leader"
    link.resting = False
    tf.run(f, 4.0)
    assert not f.sitting, "the stand-up sat it down instead (20:35:37)"
    print("PASS: a sit is pressed only after stopping -- no silent 'sit' that a stand-up later reverses")


def test_drops_picked_up_before_the_rest_trip():
    f, b = tr.setup(loot=True, loot_range=600)
    f.mp = 50                                             # 5 %: under sit below ...
    f.elder_mp = 300                                      # ... and the elder dry: the rest trip is due
    drop = Blip(9200, int(f.x) + 200, int(f.y), BLIP_ITEM, False, z=0, type_id=57)
    items = [drop]
    orig_radar, orig_target = f.read_radar, f.target_object
    f.read_radar = lambda: Radar(int(f.x), int(f.y), orig_radar().blips + items, z=0)
    def pick(o):                                          # the server lifts it at once
        orig_target(o)
        if o == drop.obj:
            items.clear()
    f.target_object = pick
    picked_at = trip_at = None
    for _ in range(300):
        tf.run(f, 0.1)
        if picked_at is None and not items:
            picked_at = Clock.t
        if trip_at is None and b._rest_trip is not None:
            trip_at = Clock.t
    assert picked_at is not None, "the drop was left on the ground (20:48 report)"
    assert trip_at is not None and picked_at <= trip_at, "walked off to rest before picking the drop up"
    print("PASS: low MP -> the last fight's drops are picked up first, then the walk to the rest spot")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_presses_are_spaced_and_never_desync, test_server_says_sitting_is_believed,
                  test_invocation_while_resting_stands_casts_sits, test_pool_waits_standing_while_the_elder_has_mp,
                  test_pool_sits_until_the_healer_is_back,
                  test_pool_member_trigger_under_the_floor,
                  test_recharge_wait_uses_the_elders_keep_line, test_farmer_walks_back_to_a_support_left_behind, test_drop_clicked_before_a_wait_is_clicked_again,
                  test_no_loot_while_seated, test_no_sit_while_moving, test_drops_picked_up_before_the_rest_trip):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
