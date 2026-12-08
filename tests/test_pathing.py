"""Movement regressions: no corner cutting through geodata, and the stuck-escape ladder.

Run directly: ``python tests/test_pathing.py``   (or pytest)

The geodata tests use a SYNTHETIC region (a dict of cell -> NSWE flags) plugged into GeoData,
so no Geodata.zip is needed.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot import geodata as G  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_brain_care import SelFrame, _brain  # noqa: E402


class FakeRegion:
    """cells: {(gx, gy): nswe}; anything not listed is open; height 0 everywhere unless in `heights`."""

    def __init__(self, cells, heights=None):
        self.cells = cells
        self.heights = heights or {}

    def cell(self, gx, gy, z):
        return self.cells.get((gx, gy), G.NSWE_ALL), self.heights.get((gx, gy), 0)


def _geo(cells, heights=None):
    g = G.GeoData(source=Path("nonexistent-geodata"))
    g.available = True
    reg = FakeRegion(cells, heights)
    g._region = lambda gx, gy: reg          # every region is the fake one
    return g


def W(gx):                                   # geo cell -> world coordinate (cell centre)
    return G.GeoData.worldX(gx)


def H(gy):
    return G.GeoData.worldY(gy)


def test_no_corner_cutting_straight_line():
    """A rock occupies cell (11,11). From (10,10) to (12,12) the straight diagonal passes the
    corner between (11,10) and (10,11): cell (10,10) itself allows E and S, but (11,10) is closed
    to the SOUTH (the rock is below it) and (10,11) closed to the EAST -> must be blocked."""
    cells = {(11, 10): G.NSWE_ALL & ~G.NSWE_SOUTH, (10, 11): G.NSWE_ALL & ~G.NSWE_EAST,
             (11, 11): 0}
    g = _geo(cells)
    assert not g.can_move(W(10), H(10), 0, W(12), H(12))
    assert g.can_move(W(10), H(10), 0, W(10), H(14))          # straight south is fine
    # A* must route AROUND, not through the corner: the path's first leg cannot be the diagonal
    path = g.find_path(W(10), H(10), 0, W(12), H(12))
    assert path, g.last_search
    for a, b in zip([(W(10), H(10))] + path, path):
        assert g.can_move(a[0], a[1], 0, b[0], b[1]), (a, b)


def test_walk_test_is_the_servers_nswe_only():
    """can_move is the server's own moveCheck: the NSWE flags decide, height alone does not (the
    server applies no climb limit -- a cliff is a CLOSED edge in the geodata). A 200-unit drop with
    open flags is walkable to the server, so it is walkable to us; a shut edge stops the walk at
    the last clear cell, and move_check reports where."""
    g = _geo({}, heights={(20, 10): 0, (21, 10): -200, (22, 10): -200})
    assert g.can_move(W(20), H(10), 0, W(22), H(10))
    g2 = _geo({(21, 10): G.NSWE_ALL & ~G.NSWE_EAST}, heights={(20, 10): 0, (21, 10): -40, (22, 10): -80})
    assert not g2.can_move(W(20), H(10), 0, W(22), H(10))
    assert g2.move_check(W(20), H(10), 0, W(22), H(10)) == (W(21), H(10))   # stops at the shut edge
    assert g2.can_move(W(20), H(10), 0, W(21), H(10))


def test_stuck_escape_ladder_and_handover():
    """Same destination, position frozen: level 1 sidestep, level 2 re-route, level 3 back off +
    sidestep, level 4 hand over (co-pilot pause) and stop walking into it."""
    import tempfile
    from l2bot.copilot.layer import CopilotLayer
    from l2bot.copilot.profile import ServerProfile
    f = SelFrame()
    b = _brain(f)
    layer = CopilotLayer(f, ServerProfile(chat_enabled=False, micro_pause=0.0),
                         sessions_dir=Path(tempfile.mkdtemp(prefix="l2bot-path-")), dotenv=False)
    b.copilot = layer
    layer.paranoia.walk_offset_radius = 0.0                    # exact destinations for the asserts
    b._radar = f.read_radar()                                  # we stand at (1000,1000)
    tx, ty = 1600, 1000
    straight = None
    for level in range(5):
        f.cmds.clear()
        mv = b._walk_toward(tx, ty)
        if level == 0:
            straight = mv[0]
            assert straight == (1600, 1000) and f.cmds[-1] == ("move_to", 1600, 1000)
        elif level == 1:                                        # sidestep: perpendicular, no x progress
            assert mv[0][0] == 1000 and abs(mv[0][1] - 1000) == 120, mv
        elif level == 3:                                        # back off 150 + sidestep the other way
            assert mv[0][0] == 850 and abs(mv[0][1] - 1000) == 120, mv
        elif level == 4:
            assert mv is None and not f.cmds                    # no more walking into it
            assert layer.ctl.is_paused() and layer.ctl.paused_reason == "anomaly:stuck"
        b._walk_since = time.monotonic() - 10                  # 'no progress for a while'
    assert b.stuck_events == 4
    # progress resets the ladder
    layer.ctl.resume()
    f.radar_x = None
    b._radar = type(b._radar)(1300, 1000, list(f.mobs.values()), z=0)
    f.cmds.clear()
    mv = b._walk_toward(tx, ty)
    assert b._walk_level == 0 and mv[0] == (1600, 1000)
    layer.close()


def test_stuck_report_is_rate_limited():
    f = SelFrame()
    b = _brain(f)
    b._radar = f.read_radar()
    b._walk_level = 4
    b._walk_key = (16, 10)
    now = time.monotonic()
    b._report_stuck(1600, 1000, now)
    first = b._stuck_reported_at
    b._report_stuck(1600, 1000, now + 10)
    assert b._stuck_reported_at == first                       # not re-reported within 60 s


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("ok  ", name)
        except Exception as e:                     # noqa: BLE001
            failed += 1
            import traceback
            print("FAIL", name, "->", e)
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    raise SystemExit(1 if failed else 0)
