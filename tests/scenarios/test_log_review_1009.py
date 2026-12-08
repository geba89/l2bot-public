"""Log review 2026-10-09: a known mob species never re-raises 'unknown mob' in a later session, and a
target that left the radar is let go without the 5-select escalating ban.
Run: python test_log_review_1009.py"""
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

from l2bot.copilot.events import AnomalyDetector, EventBus, BotController, Event
import l2bot.farmbrain as fb
import test_assist as ta
from test_assist import Clock


def test_known_species_is_not_unknown_next_session():
    tmp = Path(tempfile.mkdtemp()) / "seen.json"
    AnomalyDetector.KNOWN_MOBS_FILE = tmp
    raised = []

    def session():
        bus = EventBus()
        d = AnomalyDetector(bus, BotController(bus), warmup_s=0.0)
        d._raise = lambda kind, sev, **kw: raised.append((kind, kw.get("name")))
        d.on_mobs(Event("mobs", {"mobs": [{"name": "21534", "id": 21534}], "warmup_done": True}))

    session()
    assert raised == [("unknown_mob", "21534")], raised
    session()                                             # a new session: the species is known
    assert len(raised) == 1, raised
    print("PASS: a species seen once is not 'unknown' in later sessions")


def test_vanished_target_is_let_go_without_a_ban():
    f = ta.setup()
    b = ta.brain
    b.cfg.mode = "farm"
    from l2bot.shareframe import Blip, BLIP_HOSTILE
    ghost = Blip(9999, 120, 0, BLIP_HOSTILE, False, z=0, type_id=21245, name="mob")
    base = f.read_radar
    present = [True]

    def radar():
        r = base()
        if present[0]:
            r.blips.append(ghost)
        return r
    f.read_radar = radar
    real_target = f.target_object

    def target(o):                                        # the server cannot select what is gone
        real_target(o)
        if o == 9999 and not present[0]:
            f.target_obj = 0
    f.target_object = target
    b._radar = f.read_radar()
    b._begin_engage(ghost, Clock.t)                       # engaged on it ...
    present[0] = False                                    # ... and it leaves the radar
    f.target_obj = 0
    ta.run(f, 1.5)
    assert 9999 not in b._blacklist, "a vanished object was banned"
    assert b._engaged_obj != 9999, "still engaged on an object that is gone"
    print("PASS: a target that left the radar is let go (no 5 selects, no ban)")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_known_species_is_not_unknown_next_session, test_vanished_target_is_let_go_without_a_ban):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
