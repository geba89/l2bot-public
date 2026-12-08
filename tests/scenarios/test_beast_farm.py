"""Beast farm: a young beast is fed (not attacked), followed through every growth, killed at the
kill stage; someone else's grown beast is left alone. Virtual clock. Run: python test_beast_farm.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_HOSTILE
from l2bot import beastfarm
import test_assist as ta
from test_assist import Clock, ME

GROW = {21451: 21452, 21452: 21460, 21460: 21468}      # the golden Kookaburra line
STRANGER = 900                                         # another player's grown beast


class BeastFrame(ta.AssistFrame):
    def __init__(self):
        super().__init__()
        self.beasts = {}           # obj -> [npc, x, y, hp, dead]
        self.next_obj = 1000
        self.fail_next = 0         # feeds that do not grow (the chance at later stages)
        self.feeds = []            # (obj, npc, item)
        self.hits = []             # npc id of every attack's target
        self.bag = [{"item_id": beastfarm.GOLDEN_SPICE, "obj": 1, "count": 50, "enchant": 0, "equipped": False}]
        self.hitters = set()       # beast objs that keep swinging at us (a young one attacks on its own)
        self._swing_at = 0.0

    def step(self):
        super().step()
        if Clock.t >= self._swing_at:                       # one swing a second from each live hitter
            self._swing_at = Clock.t + 1.0
            for o in list(self.hitters):
                bt = self.beasts.get(o)
                if bt is None or bt[4]:
                    self.hitters.discard(o)
                    continue
                self.aggro.append((o, ME, 0)); self.total += 1; self.hp -= 5

    def read(self):
        s = super().read()
        bt = self.beasts.get(self.target_obj)
        if bt is not None:
            s.target_npc_id = bt[0]; s.target_level = 65; s.target_max_hp = 1000; s.target_cur_hp = 0 if bt[4] else bt[3]
            s.target_hostile = 1; s.target_name = "Alpen Kookaburra"
        return s

    def read_radar(self):
        blips = [Blip(o, x, y, BLIP_HOSTILE, dead, z=0, type_id=n, name="") for o, (n, x, y, hp, dead) in self.beasts.items()]
        return Radar(self.x, self.y, blips, z=0)

    def read_inventory(self): return self.bag

    def use_item(self, i, name=""):
        super().use_item(i, name)
        o = self.target_obj
        if o not in self.beasts or i not in beastfarm.SPICES:
            return
        n, x, y, hp, dead = self.beasts[o]
        self.feeds.append((o, n, i))
        if n not in GROW or o == STRANGER:
            return
        if self.fail_next and n != 21451:                   # (the young one always grows)
            self.fail_next -= 1
            return
        del self.beasts[o]                                  # it grows: a NEW object at the same spot
        new = self.next_obj; self.next_obj += 1
        self.beasts[new] = [GROW[n], x, y, 1000, False]
        self.aggro.append((new, ME, 0)); self.total += 1    # ... and attacks its feeder
        self.hp -= 50

    def attack(self):
        super().attack()
        bt = self.beasts.get(self.target_obj)
        self.hits.append(bt[0] if bt else None)
        if bt is not None and not bt[4]:
            bt[3] -= 400
            if bt[3] <= 0:
                bt[3] = 0; bt[4] = True


def setup(**over):
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, use_melee=True, player_attack=True, jitter=0.0,
                     farm_range=0, hand_delay=(0.0, 0.0), beast_farm=True, beast_spice="golden", **over)
    f = BeastFrame(); b = FarmBrain(f, cfg); b._geo = None
    ta.brain = b
    return f, b


def test_feed_through_every_stage_then_kill():
    f, b = setup()
    f.beasts = {500: [21451, 150, 0, 1000, False]}                    # a young Kookaburra
    f.fail_next = 2                                                  # stage 1 -> 2 takes three spices
    ta.run(f, 40.0)
    assert f.hits and set(f.hits) == {21468}, f"attacked a beast it should feed: {f.hits}"
    fed_npcs = [n for _, n, _ in f.feeds]
    assert fed_npcs[:1] == [21451] and 21452 in fed_npcs and 21460 in fed_npcs, fed_npcs
    assert 21468 not in fed_npcs, "fed the final form instead of killing it"
    assert fed_npcs.count(21452) == 3, fed_npcs                      # two failed growths, then it grew
    final = [o for o, v in f.beasts.items() if v[0] == 21468]
    assert final and f.beasts[final[0]][4], f"the final form was not killed: {f.beasts}"
    assert all(i == beastfarm.GOLDEN_SPICE for _, _, i in f.feeds)
    print("PASS: young beast fed, followed through every growth, killed at the final form")


def test_kill_stage_one():
    f, b = setup(beast_kill_stage=1)
    f.beasts = {500: [21451, 150, 0, 1000, False]}
    ta.run(f, 30.0)
    assert [n for _, n, _ in f.feeds] == [21451], f.feeds
    assert any(v[0] == 21452 and v[4] for v in f.beasts.values()), f.beasts
    print("PASS: kill stage 1 -- one spice, then the grown beast is killed")


def test_strangers_beast_left_alone():
    f, b = setup()
    f.beasts = {STRANGER: [21460, 120, 0, 1000, False]}             # grown by somebody else
    ta.run(f, 10.0)
    assert not f.feeds and not [c for c in f.calls if c[1] == "attack"], f.calls
    assert STRANGER not in [c[2] for c in f.calls if c[1] == "target_object"]
    print("PASS: another player's beast is neither fed nor attacked")


def test_no_spice_no_feeding():
    f, b = setup()
    f.bag = [{"item_id": 1061, "obj": 2, "count": 5, "enchant": 0, "equipped": False}]
    f.beasts = {500: [21451, 150, 0, 1000, False]}
    ta.run(f, 6.0)
    assert not f.feeds and not [c for c in f.calls if c[1] == "attack"], f.calls
    print("PASS: no spice in the bag -- young beasts are left alone (never attacked)")


AREA = [[300, -300], [900, -300], [900, 300], [300, 300]]     # a farm area east of us (we stand at 5,5)
PIT = [[-500, -500], [-100, -500], [-100, 500], [-500, 500]]  # an avoid area west of us


def test_only_beasts_inside_the_farm_area():
    # the nearest young beast is outside the area, one is in the avoid area: only the one in the area
    # is fed -- the bug fed whatever was nearest within Max target range (2026-11-08)
    f, b = setup(hunt_zones=[AREA], avoid_zones=[PIT])
    f.beasts = {500: [21451, 150, 0, 1000, False],       # nearest, outside the farm area
                501: [21451, -300, 0, 1000, False],      # in the avoid area
                502: [21451, 600, 0, 1000, False]}       # in the farm area
    ta.run(f, 10.0)                                      # (walks up to it first: ~4 s)
    fed = {o for o, n, _ in f.feeds if n == 21451}         # the young beast picked (it then grows)
    assert fed == {502}, f"fed beasts outside the farm area: {f.feeds}"
    print("PASS: a farm area limits which young beast is fed; never one in an avoid area")


def test_no_beast_in_the_area_none_fed():
    f, b = setup(hunt_zones=[AREA])
    f.beasts = {500: [21451, 150, 0, 1000, False]}         # the only one is outside
    ta.run(f, 4.0)
    assert not f.feeds, f"fed a beast outside the farm area: {f.feeds}"
    print("PASS: no young beast inside the farm area -- none is fed")


def test_area_replaces_the_range_for_beasts():
    # as for mobs: a drawn area is the limit, Max target range on top would leave its far side alone
    far = [[1500, -300], [2500, -300], [2500, 300], [1500, 300]]
    f, b = setup(hunt_zones=[far], max_range=1000)
    f.beasts = {500: [21451, 2000, 0, 1000, False]}
    ta.run(f, 25.0)                                      # (walks up to it first: ~16 s)
    assert {o for o, n, _ in f.feeds if n == 21451} == {500}, f"left the beast in the area for the range: {f.feeds}"
    f, b = setup(max_range=1000)                           # no area: the range still holds
    f.beasts = {500: [21451, 2000, 0, 1000, False]}
    ta.run(f, 25.0)
    assert not f.feeds, f"fed past Max target range with no area drawn: {f.feeds}"
    print("PASS: a farm area replaces Max target range for beasts too; without one the range holds")


def test_young_beast_hitting_me_is_fed_not_killed():
    # a young Alpen Buffalo attacks on its own: DEFEND killed it three times in five minutes (2026-11-08)
    f, b = setup()
    f.beasts = {500: [21451, 60, 0, 1000, False]}
    f.hitters = {500}
    ta.run(f, 3.0)
    assert 21451 not in f.hits, f"fought the young beast hitting me: {f.hits}"
    assert [n for _, n, _ in f.feeds][:1] == [21451], f"did not feed the young beast on me: {f.feeds}"
    print("PASS: a young beast hitting me is fed, not fought")


def test_fight_finished_first_then_the_young_attacker_is_fed():
    # killing our final form while a young one joins in: no switch to the young one, it is fed after
    f, b = setup()
    f.beasts = {600: [21468, 80, 0, 1000, False],           # our final form, waiting for the kill
                501: [21451, 60, 40, 1000, False]}          # a young one that starts hitting us
    b._beast_mine.add(600); b._beast_kill = 600
    f.hitters = {600, 501}
    ta.run(f, 20.0)
    assert 21451 not in f.hits, f"switched to the young beast and hit it: {f.hits}"
    assert f.beasts[600][4], "the final form was not killed"
    young_fed = [o for o, n, _ in f.feeds if n == 21451]
    assert young_fed == [501], f"the young attacker was not fed after the fight: {f.feeds}"
    print("PASS: the fight is finished first; then the young attacker is fed, never hit")


def test_no_spice_the_young_attacker_is_fought():
    f, b = setup()
    f.bag = [{"item_id": 1061, "obj": 2, "count": 5, "enchant": 0, "equipped": False}]   # no spice (an empty bag reads as "not loaded yet")
    f.beasts = {500: [21451, 60, 0, 1000, False]}
    f.hitters = {500}
    ta.run(f, 6.0)
    assert 21451 in f.hits and not f.feeds, f"no spice, yet the attacker was not fought: {f.hits} {f.feeds}"
    print("PASS: no spice -- a young beast hitting me is fought like any mob")


def _far_final_young_on_me(**bag):
    # our final form untouched and far off (step 5b would switch to whatever is on us), a young one hitting us
    f, b = setup()
    if "bag" in bag:
        f.bag = bag["bag"]
    f.beasts = {600: [21468, 700, 0, 100000, False], 501: [21451, 60, 0, 1000, False]}   # (600 outlives the test)
    b._beast_mine.add(600); b._beast_kill = 600
    ta.run(f, 1.0)                                # the hunt takes our final form
    f.hitters = {501}
    hits_before = len(f.hits)
    ta.run(f, 6.0)
    return f, f.hits[hits_before:]


def test_mid_fight_no_switch_to_the_young_attacker():
    f, hits = _far_final_young_on_me()
    assert 21451 not in hits, f"switched to the young beast mid-fight: {hits}"
    print("PASS: mid-fight, a young beast on me does not pull the target off ours")


def test_mid_fight_no_spice_the_young_attacker_is_fought():
    f, hits = _far_final_young_on_me(bag=[{"item_id": 1061, "obj": 2, "count": 5, "enchant": 0, "equipped": False}])
    assert 21451 in hits, f"no spice, yet the young beast on me was left hitting: {hits}"
    print("PASS: mid-fight with no spice, a young beast on me is fought like any mob")


def test_far_young_beast_walked_up_to_then_fed():
    # spices used from 650-930 away ran out before the character got there: "not growing", skipped
    # for 2 minutes, back to the middle (2026-11-08). Now: walk up, then feed -- no spice on the way.
    f, b = setup()
    f.beasts = {500: [21451, 800, 0, 1000, False]}
    seen_far = []
    real_use = f.use_item
    def use(i, name=""):
        seen_far.append(((f.x - 800) ** 2 + (f.y - 0) ** 2) ** 0.5)
        real_use(i, name)
    f.use_item = use
    ta.run(f, 20.0)
    assert seen_far, "never fed the far beast"
    assert max(seen_far[:1]) <= b.BEAST_FEED_NEAR, f"fed from {seen_far[0]:.0f} away, before walking up"
    assert any(n == 21452 for n, *_ in f.beasts.values()) or any(n == 21452 for _, n, _ in f.feeds), \
        f"the far beast did not grow: {f.feeds}"
    print("PASS: a far young beast is walked up to first; the spice is used close, and it grows")


def test_unreachable_young_beast_given_up_without_spice():
    f, b = setup()
    f.beasts = {500: [21451, 800, 0, 1000, False]}
    f.move_to = lambda x, y: None                     # something in the way: we never get closer
    ta.run(f, 12.0)
    assert not f.feeds, f"spice used on a beast we could not reach: {f.feeds}"
    assert 500 in b._beast_skip and b._beast is None, "did not give up on the unreachable beast"
    print("PASS: a young beast we cannot get closer to is left after 8 s, no spice spent")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_feed_through_every_stage_then_kill, test_kill_stage_one, test_strangers_beast_left_alone,
                  test_no_spice_no_feeding, test_only_beasts_inside_the_farm_area,
                  test_no_beast_in_the_area_none_fed, test_area_replaces_the_range_for_beasts,
                  test_young_beast_hitting_me_is_fed_not_killed,
                  test_fight_finished_first_then_the_young_attacker_is_fed, test_no_spice_the_young_attacker_is_fought,
                  test_mid_fight_no_switch_to_the_young_attacker, test_mid_fight_no_spice_the_young_attacker_is_fought,
                  test_far_young_beast_walked_up_to_then_fed, test_unreachable_young_beast_given_up_without_spice):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
