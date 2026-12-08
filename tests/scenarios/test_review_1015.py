"""2026-10-15 requests: champions are not picked (but fought back); the Craft Planner's +bot puts
monsters on a bot's lists. Run: python test_review_1015.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.shareframe import Radar, Blip, BLIP_HOSTILE
import test_assist as ta
from test_assist import Clock

CHAMP, PLAIN = 501, 502


def champion_world(skip):
    f = ta.AssistFrame()
    cfg = FarmConfig(enabled=True, mode="farm", jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                     skip_champions=skip, strict_nearest=True)
    b = FarmBrain(f, cfg); b._geo = None
    # the champion is the nearer one; the server titles it "Champion", same npc id as the other
    b._radar = Radar(0, 0, [Blip(CHAMP, 100, 0, BLIP_HOSTILE, False, z=0, type_id=21245, name="Champion"),
                            Blip(PLAIN, 400, 0, BLIP_HOSTILE, False, z=0, type_id=21245, name="")], z=0)
    return b


def test_champion_skipped_when_seeking_fought_when_defending():
    assert champion_world(False)._nearest_hostile().obj == CHAMP
    b = champion_world(True)
    assert b._nearest_hostile().obj == PLAIN, "picked the champion"
    # every defend / protect search passes ignore_farm=True: the champion hitting us is fought
    assert b._nearest_hostile(max_dist=300, ignore_farm=True).obj == CHAMP
    print("PASS: skip_champions -- never picked, still fought back")


def test_planner_targets():
    from l2bot.webserver import BotWebServer
    from l2bot import team
    saved = []
    b = FarmBrain(ta.AssistFrame(), FarmConfig(exclude_npc_ids=[21245], priority_npc_ids=[20001]))
    srv = BotWebServer(b, port=0, save_cb=lambda c: saved.append(1))
    r = srv._command({"type": "targets", "list": "prio", "ids": [21245, "21246", 20001, -3, "x"]})
    assert r["ok"] and b.cfg.priority_npc_ids == [20001, 21245, 21246], b.cfg.priority_npc_ids
    assert b.cfg.exclude_npc_ids == [], "a preferred mob stayed on 'never attack'"
    assert saved, "not saved"
    srv._command({"type": "targets", "list": "ex", "ids": [20001]})
    assert 20001 in b.cfg.exclude_npc_ids and 20001 not in b.cfg.priority_npc_ids
    srv._command({"type": "targets", "list": "spoil", "ids": [21246], "mode": "set"})
    assert b.cfg.spoil_npc_ids == [21246]
    assert not srv._command({"type": "targets", "list": "bogus", "ids": [1]})["ok"]
    # the Team route forwards to the chosen bot's console -- bot ports only
    calls = []
    team._post = lambda port, path, body, timeout=8.0: (calls.append((port, path, body)), {"ok": True})[1]
    srv._team({"action": "targets", "port": 8778, "list": "spoil", "ids": [1]})
    assert calls == [(8778, "/api/command", {"type": "targets", "list": "spoil", "ids": [1], "mode": "add"})], calls
    assert not srv._team({"action": "targets", "port": 22, "list": "spoil", "ids": [1]})["ok"]
    print("PASS: planner +bot -- priority / spoil / never-attack lists, kept exclusive, saved, any bot port")


def test_never_spoil_list():
    b = FarmBrain(ta.AssistFrame(), FarmConfig(spoil_id=254, spoil_skip_npc_ids=[21245]))
    assert not b._spoil_wanted(21245) and b._spoil_wanted(21246)        # no whitelist: everything else
    b.cfg.spoil_npc_ids = [21245, 21246]
    assert not b._spoil_wanted(21245), "never-spoil must win over spoil-only"
    assert b._spoil_wanted(21246) and not b._spoil_wanted(20001)
    from l2bot.webserver import BotWebServer
    srv = BotWebServer(b, port=0, save_cb=lambda c: None)
    srv._command({"type": "targets", "list": "spoil", "ids": [21245]})
    assert 21245 not in b.cfg.spoil_skip_npc_ids, "spoil and never-spoil at once"
    srv._command({"type": "targets", "list": "nospoil", "ids": [21246]})
    assert 21246 in b.cfg.spoil_skip_npc_ids and 21246 not in b.cfg.spoil_npc_ids
    print("PASS: never-spoil list -- wins over spoil-only, kept exclusive from the planner")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    try:
        for t in (test_champion_skipped_when_seeking_fought_when_defending, test_planner_targets,
                  test_never_spoil_list):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
