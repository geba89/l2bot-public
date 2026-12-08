"""Companion link and frame locators (code review 2026-09-26): the known companion stays fresh while
the slow port scan runs; malformed documents are rejected and never kill the link; a class id of 0
is a real class; a companion is matched to the PLAYER, not to its summon (whose radar name is the
owner's); a magic-located block that was not found is looked for again after a few seconds."""
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import l2bot.companion as comp
import l2bot.shareframe as sf
from l2bot.party import PartyController, PartyConfig
from l2bot.shareframe import Blip, Radar, BLIP_PLAYER, BLIP_NPC


def _doc(name="alice", **kw):
    d = {"v": 1, "name": name, "level": 54, "cls_id": 27, "hp": 1000, "max_hp": 2000, "mp": 500, "max_mp": 1000,
         "cp": 0, "max_cp": 0, "buffs": [[1204, 2, 900]], "target_obj": 0, "obj": 0, "t": time.time()}
    d.update(kw)
    return d


def test_known_companion_stays_fresh_during_a_slow_scan(monkeypatch):
    monkeypatch.setattr(comp, "POLL_S", 0.1)
    monkeypatch.setattr(comp, "SCAN_S", 0.1)
    monkeypatch.setattr(comp, "STALE_S", 0.6)
    link = comp.CompanionLink(own_port=8777)

    def fetch(port):
        if port == 8778:
            return _doc(t=time.time())
        time.sleep(0.45)                              # a closed Windows port: the connect times out
        return None
    link._fetch = fetch
    link.start()
    try:
        fresh = []
        for _ in range(25):                           # 2.5 s: several full scans of 12 slow ports
            time.sleep(0.1)
            fresh.append(link.get("alice") is not None)
        assert all(fresh[5:]), f"the companion went stale during a scan: {fresh}"
    finally:
        link.stop()


def test_malformed_documents_are_rejected():
    assert comp._valid(_doc())
    assert not comp._valid(_doc(name=123))
    assert not comp._valid(_doc(buffs=[[1, 2]]))
    assert not comp._valid(_doc(hp="lots"))
    assert not comp._valid({"v": 2, "name": "x"})


def test_class_id_zero_is_a_real_class():
    class S:
        char_name = "fighter"; level = 5; class_id = 0; cur_hp = max_hp = cur_mp = max_mp = cur_cp = max_cp = 1; target_obj = 0
    class F:
        def read(self): return S()
        def read_buffs(self): return []
    class B:
        frame = F(); _radar = None; _self_obj = 0
    assert comp.link_document(B())["cls_id"] == 0


def test_companion_is_the_player_not_its_pet():
    link = comp.CompanionLink(own_port=0)
    link.feed(_doc(name="alice"))
    pet = Blip(700, 50, 0, BLIP_NPC, False, z=0, name="alice")          # a summon: title = the owner's name
    me = Blip(701, 60, 0, BLIP_PLAYER, False, z=0, name="alice")
    class Brain:
        _radar = Radar(0, 0, [pet, me], z=0)
    pc = PartyController(frame=object(), cfg=PartyConfig(companions=["alice"]), brain=Brain())
    pc.link = link
    rows = pc._companion_rows()
    assert rows and rows[0]["obj"] == 701, f"matched the pet: {rows}"


def test_a_missed_block_is_looked_for_again(monkeypatch):
    fr = sf.SharedFrame.__new__(sf.SharedFrame)
    t = [100.0]
    monkeypatch.setattr(sf.time, "monotonic", lambda: t[0])
    fr._mark_miss("_party_off")
    assert fr._cached_off("_party_off") is None       # just missed: absent, no rescan
    t[0] += sf.SharedFrame.LOCATOR_RETRY + 0.1
    assert fr._cached_off("_party_off") == 0          # the retry is due: scan again
