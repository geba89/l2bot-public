"""POLEARM mode: the swing hits the target + everyone inside a 120-degree cone within the weapon's
reach OF US (the server's rule). The bot faces the mob that catches the most; when the mobs have
surrounded us it steps back so they re-form in front, waits for them to close, then swings.
Virtual clock. Run: python test_pole.py"""
import sys, math
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, Snapshot, BLIP_HOSTILE

ME = 42
REACH, SPEED = 80, 150.0


class Clock:
    t = 1000.0


class PoleFrame:
    """Mobs chase us: each step they close on our position and stop at melee reach."""

    def __init__(self, mobs):
        self.calls = []
        self.me = [1000.0, 1000.0]
        self.dest = None
        self.mobs = {o: [float(x), float(y)] for o, x, y in mobs}     # obj -> [x, y]
        self.hp = {o: 3000 for o in self.mobs}
        self.target_obj = 0
        self.chasing = True
        self.hold_until = 0.0
        self._seq = 0
        self.swings = []            # (t, [objs hit]) -- what a swing would catch, by the server's rule
        self.aggro = []             # the DLL's ring: our own swings, and the mobs hitting us

    # --- world
    def step(self, dt=0.1):
        if self.dest is not None:
            dx, dy = self.dest[0] - self.me[0], self.dest[1] - self.me[1]
            d = (dx * dx + dy * dy) ** 0.5
            hop = SPEED * dt
            if d <= hop:
                self.me = [float(self.dest[0]), float(self.dest[1])]; self.dest = None
            else:
                self.me[0] += dx / d * hop; self.me[1] += dy / d * hop
        if self.chasing:
            for o, p in self.mobs.items():
                dx, dy = self.me[0] - p[0], self.me[1] - p[1]
                d = (dx * dx + dy * dy) ** 0.5
                if d > REACH - 10:                    # they run to melee range and stop there
                    hop = min(120.0 * dt, d - (REACH - 10))
                    p[0] += dx / d * hop; p[1] += dy / d * hop

    def hits_if_facing(self, obj):
        """The server's rule, independently of the bot's own maths."""
        if obj not in self.mobs:
            return []
        fx, fy = self.mobs[obj][0] - self.me[0], self.mobs[obj][1] - self.me[1]
        fl = (fx * fx + fy * fy) ** 0.5 or 1.0
        fx, fy = fx / fl, fy / fl
        out = []
        for o, p in self.mobs.items():
            dx, dy = p[0] - self.me[0], p[1] - self.me[1]
            d = (dx * dx + dy * dy) ** 0.5
            if d > REACH:
                continue
            if o == obj or d < 1 or (dx * fx + dy * fy) / d >= math.cos(math.radians(60)):
                out.append(o)
        return out[:5]

    # --- reads
    def read(self):
        s = Snapshot()
        s.level = 58; s.cur_hp = s.max_hp = 3000; s.cur_mp = s.max_mp = 900; s.cur_cp = s.max_cp = 500
        s.char_name = "dwarf"; s.alive = True
        s.target_obj = self.target_obj
        s.target_max_hp = s.target_cur_hp = 0; s.target_hostile = 0; s.target_name = ""; s.target_npc_id = 0
        if self.target_obj in self.mobs:
            s.target_npc_id = 20948; s.target_level = 58; s.target_max_hp = 3000
            s.target_cur_hp = self.hp[self.target_obj]; s.target_hostile = 1; s.target_name = "mob"
        return s

    def read_radar(self):
        b = [Blip(o, int(p[0]), int(p[1]), BLIP_HOSTILE, self.hp[o] <= 0, z=0, type_id=20948, name="mob")
             for o, p in self.mobs.items()]
        return Radar(int(self.me[0]), int(self.me[1]), b, z=0)

    def read_pet(self): return None
    def read_buffs(self): return []
    def read_aggro(self, since):
        new = self.aggro[since:]; return (new, len(self.aggro), ME)
    def read_sys(self, since): return ([], 0)
    def read_skills(self): return []
    def cast_seq(self): return self._seq
    def cast_time_ms(self): return 0
    def hold_cast(self, seconds, exact=False): pass
    def is_casting(self, now=None): return False

    # --- commands
    def attack(self):
        self.calls.append((Clock.t, "attack", None))
        hit = self.hits_if_facing(self.target_obj)
        self.swings.append((Clock.t, hit))
        for o in hit:
            self.hp[o] = max(0, self.hp[o] - 400)
            self.aggro.append((ME, o, 0))          # our own swing (the DLL publishes these)
            self.aggro.append((o, ME, 0))          # ... and they hit back
    def target_object(self, o): self.calls.append((Clock.t, "target_object", o)); self.target_obj = o
    def untarget(self): self.calls.append((Clock.t, "untarget", None)); self.target_obj = 0
    def move_to(self, x, y, z=0): self.calls.append((Clock.t, "move_to", (x, y))); self.dest = (x, y)
    def __getattr__(self, name):
        def stub(*a, **k): self.calls.append((Clock.t, name, a))
        return stub


def run(f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step(step)
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(mobs, **over):
    global brain
    kw = dict(enabled=True, mode="farm", loot=False, use_melee=True, player_attack=True,
              jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0), add_range=300,
              pole_mode=True, pole_radius=REACH, pole_min_targets=2, pole_backstep=180,
              pole_gather_s=1.3, pole_step_every=6.0)
    kw.update(over)
    cfg = FarmConfig(**kw)
    f = PoleFrame(mobs); brain = FarmBrain(f, cfg); brain._geo = None
    return f


def best_swing(f):
    return max((len(h) for _, h in f.swings), default=0)


def test_faces_the_mob_that_catches_the_most():
    # three mobs in a clump to the north, one lone mob to the south -- all at melee reach
    f = setup([(101, 1000, 1060), (102, 1030, 1050), (103, 1050, 1030), (104, 1000, 940)], pole_backstep=0)
    f.chasing = False
    run(f, 4.0)
    assert f.swings, "never swung"
    assert best_swing(f) >= 3, f"faced the lone mob: swings {[(t, h) for t, h in f.swings][:3]}"
    print("PASS: faces the clump (a swing catches %d) instead of the loner" % best_swing(f))


def test_steps_back_when_surrounded_then_hits_them_all():
    # FOUR mobs around us, one on each side: no facing can catch more than two
    f = setup([(101, 1000, 1060), (102, 1000, 940), (103, 1060, 1000), (104, 940, 1000)])
    before = max(len(f.hits_if_facing(o)) for o in f.mobs)      # surrounded: no facing catches more than 2
    assert before <= 2, before
    run(f, 12.0)
    assert [c for c in f.calls if c[1] == "move_to"], "never stepped back"
    assert best_swing(f) >= 3, f"after the step a swing still caught only {best_swing(f)}"
    print("PASS: surrounded -> steps back, they re-form in front, a swing catches %d" % best_swing(f))


def test_no_step_when_they_are_already_in_front():
    f = setup([(101, 1000, 1055), (102, 1030, 1045), (103, 1045, 1030)])
    f.chasing = False
    run(f, 6.0)
    assert not [c for c in f.calls if c[1] == "move_to"], "shuffled although the swing already caught them all"
    assert best_swing(f) >= 3
    print("PASS: a group already in front is swung at, not shuffled around")


def test_two_mobs_only_is_left_alone():
    f = setup([(101, 1000, 1060), (102, 1000, 940)], pole_min_targets=3)
    run(f, 6.0)
    assert not [c for c in f.calls if c[1] == "move_to"], "stepped back below the configured minimum"
    print("PASS: below 'from N mobs' the bot just fights")


def test_no_step_while_they_are_still_running_in():
    # four mobs 200 units away, still closing: nothing is in reach, so there is nothing to improve
    f = setup([(101, 1000, 1200), (102, 1000, 800), (103, 1200, 1000), (104, 800, 1000)])
    f.chasing = False                                   # frozen mid-approach
    run(f, 6.0)
    assert not [c for c in f.calls if c[1] == "move_to" and
                abs(c[2][0] - 1000) + abs(c[2][1] - 1000) > 300], f"stepped back before contact: {f.calls}"
    print("PASS: no step while the mobs are still closing (nothing in reach yet)")


def test_hits_first_then_repositions():
    """The opening swing is the pull: with the mobs ringed around us the FIRST thing must be an
    attack (they aggro and run at us), and only after that a step."""
    f = setup([(101, 1000, 1060), (102, 1000, 940), (103, 1060, 1000), (104, 940, 1000)])
    run(f, 12.0)
    first_attack = next((t for t, m, a in f.calls if m == "attack"), None)
    first_step = next((t for t, m, a in f.calls if m == "move_to"), None)
    assert first_attack is not None, "never swung"
    assert first_step is None or first_attack < first_step, "stepped back before landing the first swing"
    assert best_swing(f) >= 3, f"after the step a swing caught only {best_swing(f)}"
    print("PASS: swing first (the pull), then reposition -- best swing caught %d" % best_swing(f))


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_faces_the_mob_that_catches_the_most, test_steps_back_when_surrounded_then_hits_them_all,
                  test_no_step_when_they_are_already_in_front, test_two_mobs_only_is_left_alone, test_no_step_while_they_are_still_running_in, test_hits_first_then_repositions):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
