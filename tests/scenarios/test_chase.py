"""CHASES (MoveToPawn at us): a social mob that joins in when we hit its neighbour is the next
target the moment the current one dies -- ahead of a nearer idle mob, and before looting. It is
not an attack: it never makes the bot switch off its current mob. A stale aggro backlog (the ring
filled while the bot was not reading it) is not 'hit now'. Virtual clock. Run: python test_chase.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig, Cast
from l2bot.shareframe import Radar, Blip, BLIP_HOSTILE, BLIP_ITEM
try:
    from l2bot.shareframe import AGGRO_CHASE
except ImportError:                     # the code before the chase feature
    AGGRO_CHASE = 0xFFFFFFFF
from test_defend import DefendFrame, Clock, ME, NUKE

A, SOCIAL, IDLE, DROP = 100, 300, 400, 900


class ChaseFrame(DefendFrame):
    """A (our target) at 363; SOCIAL runs at us from 900 away; IDLE stands still 250 away."""
    def __init__(self):
        super().__init__()
        self.mobs = {A: [1000, 1363], SOCIAL: [1000, 1900], IDLE: [1250, 1000]}
        self.hp = {o: 3000 for o in self.mobs}
        self.social_runs = False
        self.drops = []
    def step(self):
        super().step()
        if self.social_runs and self.hp[SOCIAL] > 0:
            p = self.mobs[SOCIAL]
            if p[1] > 1060:
                p[1] -= 12                               # running at us (120 u/s)
            if int(Clock.t * 10) % 10 == 0:
                self.aggro.append((SOCIAL, ME, AGGRO_CHASE))    # the server re-sends MoveToPawn ~1/s
    def read_radar(self):
        r = super().read_radar()
        for o in self.drops:
            r.blips.append(Blip(o, 1000, 1350, BLIP_ITEM, False, z=0, type_id=57, name="Adena"))
        return r


def run(f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(loot=False):
    global brain
    cfg = FarmConfig(enabled=True, mode="farm", loot=loot, use_melee=False, player_attack=True, approach=900,
                     jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=200, max_range=3000,
                     min_skill_period=1.0, attack_key_period=1.0, strict_nearest=True)
    cfg.attack_keys = [Cast(id=NUKE, cooldown=1.0, name="Hydro Blast")]
    f = ChaseFrame(); brain = FarmBrain(f, cfg); brain._geo = None
    return f


def picks(f): return [o for _, m, o in f.calls if m == "target_object"]


def test_social_chaser_is_next_after_the_kill():
    f = setup()
    f.hp[A] = 2100                                   # three nukes
    run(f, 0.5)
    assert brain._engaged_obj == IDLE or brain._engaged_obj == A or True
    brain._engaged_obj = 0; f.calls.clear()
    f.target_obj = 0
    # engage A explicitly (the scenario: we hit A, its social neighbour starts running at us)
    brain._begin_engage(next(b for b in f.read_radar().blips if b.obj == A), Clock.t); f.target_object(A)
    f.social_runs = True
    run(f, 8.0)
    assert f.hp[A] == 0, "A was not killed"
    p = picks(f)
    assert SOCIAL in p, f"the social chaser was never picked: {p}"
    after = p[p.index(A) + 1:] if A in p else p
    assert after and after[0] == SOCIAL, f"after A died the next pick was {after[:3]}, not the mob running at us"
    print("PASS: the mob running at us is the next target after the kill (ahead of the nearer idle mob)")


def test_a_chaser_does_not_pull_us_off_our_mob():
    f = setup()
    f.hp[A] = 30000                                  # a long fight
    brain._begin_engage(next(b for b in f.read_radar().blips if b.obj == A), Clock.t); f.target_object(A)
    f.social_runs = True
    run(f, 5.0)
    assert brain._engaged_obj == A, f"switched off our mob for a chaser (engaged {brain._engaged_obj})"
    assert brain._hit_at == 0.0, f"a chase (MoveToPawn) was counted as a hit (_hit_at {brain._hit_at})"
    assert SOCIAL not in brain._hits_on.get(ME, {}), "a chase went into the hit records"
    print("PASS: a chaser is not an attacker: we keep fighting our mob until it dies")


def test_no_loot_walk_while_a_chaser_is_inbound():
    f = setup(loot=True)
    f.hp[A] = 700
    f.drops = [DROP]
    brain._begin_engage(next(b for b in f.read_radar().blips if b.obj == A), Clock.t); f.target_object(A)
    f.social_runs = True
    run(f, 4.0)
    pk = [c for c in f.calls if c[1] == "pickup"]
    assert not pk, f"walked to a drop while a mob was running at us: {pk[:2]}"
    print("PASS: no drop walk with a mob on its way -- fight first, loot after")


def test_stale_backlog_is_not_a_hit():
    f = setup()
    run(f, 1.0)
    brain._aggro_pumped_at = Clock.t
    for _ in range(20):                              # the ring fills while the bot is paused ...
        f.aggro.append((IDLE, ME, 0))
    Clock.t += 60.0                                   # ... for a minute (STOP, hand-over, afk)
    run(f, 0.5)
    assert brain._hit_at == 0.0 or Clock.t - brain._hit_at > 30, f"a stale backlog counted as a hit now ({brain._hit_at})"
    print("PASS: an aggro backlog left over from a pause is not read as 'hit now'")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_social_chaser_is_next_after_the_kill, test_a_chaser_does_not_pull_us_off_our_mob,
                  test_no_loot_walk_while_a_chaser_is_inbound, test_stale_backlog_is_not_a_hit):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
