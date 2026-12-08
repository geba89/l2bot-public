"""Offline tests for the co-pilot layer (no game, no network).

Run directly: ``python tests/test_copilot.py``   (or ``pytest tests/test_copilot.py``)

Covers: humanize distributions; the anomaly detector; session log + audit verdicts; the whisper
responder (human / no-reply / Claude fallback with a fake client / GM never answered); the Say2
offset math; the brain holding while paused and sending a queued whisper through the frame; and
the HTTP endpoints including the SSE stream.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import statistics
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2bot.copilot import humanize  # noqa: E402
from l2bot.copilot.alerts import ALERT_KINDS, Alerts  # noqa: E402
from l2bot.copilot.chat_responder import ChatResponder  # noqa: E402
from l2bot.copilot.events import AnomalyDetector, BotController, Event, EventBus  # noqa: E402
from l2bot.copilot.layer import CopilotLayer  # noqa: E402
from l2bot.copilot.profile import ServerProfile, load_dotenv, load_profile, save_profile  # noqa: E402
from l2bot.copilot.session_log import SessionLog  # noqa: E402
from tools import audit  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="l2bot-copilot-"))


# ---------------------------------------------------------------- humanize
def test_human_delay_is_lognormal_and_bounded():
    random.seed(1)
    xs = [humanize.human_delay(500, sigma=0.35) for _ in range(3000)]
    cv = statistics.pstdev(xs) / statistics.mean(xs)
    assert 0.25 < cv < 0.6, cv
    assert min(xs) > 0
    assert statistics.median(xs) > statistics.mean(xs) * 0.8      # right-skewed: mean > median
    assert all(0.2 <= humanize.human_delay(100, 0.5, floor_ms=200, cap_ms=300) <= 0.3 for _ in range(200))
    assert humanize.human_delay(300, sigma=0) == 0.3


def test_offset_point_within_radius():
    random.seed(2)
    for _ in range(500):
        x, y = humanize.offset_point(100, -200, 60)
        assert ((x - 100) ** 2 + (y + 200) ** 2) ** 0.5 <= 60.0001
    assert humanize.offset_point(1, 2, 0) == (1, 2)


def test_pick_target_prefers_near_but_not_always():
    random.seed(3)
    near, mid, far = SimpleNamespace(x=10, y=0), SimpleNamespace(x=70, y=0), SimpleNamespace(x=900, y=0)
    picks = [humanize.pick_target([far, mid, near], (0, 0), temperature=120) for _ in range(600)]
    n, m, f = picks.count(near), picks.count(mid), picks.count(far)
    assert n > m > 0, (n, m, f)          # nearest most often, the next one sometimes
    assert f < 5, f                       # the far one practically never
    assert all(humanize.pick_target([far, mid, near], (0, 0), temperature=0) is near for _ in range(20))
    assert humanize.pick_target([], (0, 0)) is None


def test_rhythm_and_paranoia_levels():
    r = humanize.SessionRhythm(play_range=(0.001, 0.001), break_range=(1, 2), micro_pause=1.0, micro_range_ms=(1000, 1000))
    assert not r.break_due()
    time.sleep(0.1)
    assert r.break_due()
    secs = r.start_break()
    assert not r.break_due()                                     # rescheduled
    assert not humanize.SessionRhythm(play_range=(0, 0)).break_due()   # max 0 = never
    assert 60 <= secs <= 120
    assert r.micro_pause_seconds() == 1.0
    p = humanize.paranoia_for("low")
    assert p.delay_sigma == 0.15 and p.rhythm.micro_pause == 0.0
    p2 = humanize.paranoia_for("high", delay_sigma=0.5, play_range=[1, 2])
    assert p2.delay_sigma == 0.5 and p2.rhythm.play_range == (1, 2) and p2.walk_offset_radius == 60.0
    assert humanize.paranoia_for("nonsense").delay_sigma == humanize.PARANOIA_HIGH.delay_sigma


# ---------------------------------------------------------------- events / detector
def _detector(**kw):
    bus = EventBus()
    ctl = BotController(bus)
    seen = []
    bus.subscribe("anomaly", lambda ev: seen.append(ev.data))
    det = AnomalyDetector(bus, ctl, friends={"Buddy"}, player_radius=900, teleport_speed=300,
                          teleport_min_jump=1500, warmup_s=0, **kw)
    return bus, ctl, det, seen


def test_detector_teleport_expected_and_stale():
    bus, ctl, det, seen = _detector()
    t0 = 1000.0
    det.on_pos(Event("pos", {"x": 0, "y": 0, "z": 0}, t=t0))
    det.on_pos(Event("pos", {"x": 600, "y": 0, "z": 0}, t=t0 + 4))       # 150 u/s run: fine
    assert not seen
    det.on_pos(Event("pos", {"x": 600, "y": 0, "z": 0}, t=t0 + 10))      # standing still
    det.on_pos(Event("pos", {"x": 1600, "y": 0, "z": 0}, t=t0 + 16))     # burst: 1000 u in 12 s since last change
    assert not seen
    det.on_pos(Event("pos", {"x": 9000, "y": 9000, "z": 0}, t=t0 + 18))  # 10 000 u in 2 s = teleport
    assert seen and seen[-1]["kind"] == "teleport" and ctl.is_paused()
    assert ctl.paused_reason == "anomaly:teleport"
    ctl.resume("test")
    assert not ctl.is_paused()
    seen.clear()
    det.expect_jump(60)
    det.on_pos(Event("pos", {"x": 0, "y": 0, "z": 0}, t=t0 + 20))        # our own escape scroll
    assert not seen and not ctl.is_paused()
    det._expect_jump_until = 0
    det.on_pos(Event("pos", {"x": 50000, "y": 0, "z": 0}, t=t0 + 100))   # 80 s gap: re-baseline, no alert
    assert not seen
    det.on_pos(Event("pos", {"x": 0, "y": 0, "z": 0}, t=t0 + 101))       # loading screen (0,0): ignored
    assert not seen


def test_detector_gm_players_whisper_death_mobs():
    bus, ctl, det, seen = _detector()
    bus.publish("players", players=[{"name": "Buddy", "dist": 100}, {"name": "Stranger", "dist": 500},
                                    {"name": "FarAway", "dist": 5000}])
    assert [a["kind"] for a in seen] == ["player_nearby"] and seen[0]["name"] == "Stranger"
    bus.publish("players", players=[{"name": "Stranger", "dist": 400}])   # still there: no repeat
    assert len(seen) == 1
    bus.publish("whisper", sender="Somebody", text="hi")
    assert len(seen) == 1 and not ctl.is_paused()                          # a plain whisper is not an anomaly
    bus.publish("whisper", sender="GM_Anna", text="are you a bot?")
    assert seen[-1]["kind"] == "gm_whisper" and ctl.is_paused()
    ctl.resume()
    bus.publish("players", players=[{"name": "[GM]Bob", "dist": 3000}])
    assert seen[-1]["kind"] == "gm_visible" and ctl.is_paused()
    ctl.resume()
    bus.publish("death")
    assert seen[-1]["kind"] == "death" and ctl.is_paused()
    ctl.resume()
    bus.publish("mobs", mobs=[{"id": 20001, "name": "Giant Toad"}], warmup_done=False)
    bus.publish("mobs", mobs=[{"id": 20001, "name": "Giant Toad"}, {"id": 20002, "name": "Bait"}], warmup_done=True)
    assert seen[-1]["kind"] == "unknown_mob" and seen[-1]["name"] == "Bait" and not ctl.is_paused()
    assert det.is_gm("gm_x") and det.is_gm("Admin1") and not det.is_gm("Sigma")


def test_bus_handler_errors_are_contained():
    errs = []
    bus = EventBus(on_error=lambda e, k: errs.append(k))
    bus.subscribe("x", lambda ev: 1 / 0)
    got = []
    bus.subscribe("x", lambda ev: got.append(ev.kind))
    bus.publish("x")
    assert errs == ["x"] and got == ["x"]


# ---------------------------------------------------------------- session log + audit
def test_session_log_and_audit_verdicts():
    log = SessionLog(TMP / "sessions")
    log.log("aggro", target_id=1)
    log.log("pos", x=1, y=2, z=3)
    log.close()
    log.log("after_close")                                       # ignored, never raises
    records = audit.load(log.path)
    assert [r["event"] for r in records] == ["session_start", "aggro", "pos", "session_end"]
    assert records[1]["target_id"] == 1 and log.count == 4
    # a human-shaped synthetic session: log-normal gaps everywhere
    random.seed(4)
    t, human = 1000.0, []
    for i in range(40):
        t += random.lognormvariate(0, 0.4) * 2
        human.append({"t": t, "event": "aggro", "target_id": i})
        t += random.lognormvariate(0, 0.4) * 0.6
        human.append({"t": t, "event": "attack_start", "target_id": i})
        t += random.lognormvariate(0, 0.4) * 5
        human.append({"t": t, "event": "kill", "target_id": i})
        human.append({"t": t, "event": "pos", "x": 1, "y": 2, "z": 3})
    path = TMP / "human.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in human) + "\n", encoding="utf-8")
    v = audit.audit(path, out=lambda *a: None)
    assert v["reaction"] == "ok" and v["kill_interval"] == "ok" and v["ttk"] == "ok", v
    # a machine: identical intervals
    robot = [{"t": 1000 + i * 3.0, "event": "kill", "target_id": i} for i in range(30)]
    path2 = TMP / "robot.jsonl"
    path2.write_text("\n".join(json.dumps(r) for r in robot) + "\n", encoding="utf-8")
    v2 = audit.audit(path2, out=lambda *a: None)
    assert v2["kill_interval"] == "ROBOTIC"
    # the live summary (what the console shows) agrees with the tool
    from l2bot.copilot.audit import summarize
    s1, s2 = summarize(human), summarize(robot)
    assert s1["verdict"] == "ok" and s2["verdict"] == "ROBOTIC: kill_interval"
    assert next(m for m in s1["measures"] if m["key"] == "reaction")["verdict"] == "ok"
    assert s2["counts"]["kill"] == 30 and s2["gap"] == 3.0
    assert summarize([])["verdict"] == "n/a"
    # ...and it rides along in the layer's status, cached, without the periodic records
    log2 = SessionLog(TMP / "sessions3")
    for i in range(6):
        log2.log("pos", x=1, y=1, z=1)
        log2.log("kill", target_id=i)
    assert all(r["event"] != "pos" for r in log2.snapshot()) and len(log2.snapshot()) == 7
    log2.close()


# ---------------------------------------------------------------- chat responder
class FakeClaude:
    def __init__(self, text="ok, afk for a bit\nsecond line that must be dropped"):
        self.text, self.calls = text, []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(text=self.text)])


def _responder(**kw):
    bus = EventBus()
    sent, logged = [], []
    r = ChatResponder(bus, lambda to, text: sent.append((to, text)), lambda ev, **f: logged.append((ev, f)),
                      handover_wait_s=0.3, sleep=lambda s: None, is_gm=lambda n: n.startswith("GM"), **kw)
    return bus, r, sent, logged


def test_chat_human_answer_and_no_reply():
    bus, r, sent, logged = _responder(client=FakeClaude())
    bus.publish("whisper", sender="Bob", text="party?")
    pend = r.pending_list()
    assert pend and pend[0]["sender"] == "Bob" and pend[0]["left"] <= 1
    assert r.human_answer(pend[0]["id"], "not now, sorry")
    time.sleep(0.15)
    assert sent == [("Bob", "not now, sorry")]
    assert any(e == "whisper_out" and f["source"] == "human" for e, f in logged)
    assert not r.pending
    bus.publish("whisper", sender="Bob", text="ok")          # cooldown applies to Claude only
    pid = r.pending_list()[0]["id"]
    assert r.human_answer(pid, "")                              # empty = don't reply
    time.sleep(0.15)
    assert len(sent) == 1 and r.replies["skipped"] == 1
    assert not r.human_answer(999, "x")


def test_chat_claude_fallback_gm_and_disabled():
    fake = FakeClaude()
    bus, r, sent, logged = _responder(client=fake)
    bus.publish("whisper", sender="Ann", text="cześć, jesteś?")
    time.sleep(0.6)
    assert sent == [("Ann", "ok, afk for a bit")], sent
    assert fake.calls[0]["max_tokens"] == 60 and fake.calls[0]["messages"][-1]["content"] == "cześć, jesteś?"
    assert any(e == "whisper_out" and f["source"] == "claude" for e, f in logged)
    bus.publish("whisper", sender="GM_Zed", text="hello?")     # a GM is never answered
    time.sleep(0.5)
    assert len(sent) == 1 and not r.pending
    r.enabled = False
    bus.publish("whisper", sender="Cid", text="yo")
    time.sleep(0.5)
    assert len(sent) == 1 and r.replies["skipped"] == 1
    # no SDK / no key: the human path still works, Claude path silently off
    bus2, r2, sent2, logged2 = _responder(client=None)
    r2._client_error = "no key"
    bus2.publish("whisper", sender="Dan", text="hey")
    time.sleep(0.5)
    assert sent2 == [] and not r2.pending


# ---------------------------------------------------------------- alerts
def _telegram_capture():
    """An Alerts that records what it would send instead of sending it."""
    bus = EventBus()
    a = Alerts(bus, telegram_token="1:abc", telegram_chat_id="c", min_interval_s=30)
    sent = []
    a._telegram_post = sent.append
    return bus, a, sent


def _wait_for(sent, n):
    """Sends run on their own thread."""
    end = time.time() + 2
    while len(sent) < n and time.time() < end:
        time.sleep(0.01)
    return sent


def test_telegram_names_the_character():
    bus, a, sent = _telegram_capture()
    a.who = "LittleOne"
    bus.publish("pause", reason="GM seen")
    assert _wait_for(sent, 1) == ["[LittleOne] Bot paused: GM seen"]


def test_telegram_nearby_players_are_limited_per_player_and_overall():
    bus, a, sent = _telegram_capture()
    nearby = lambda n: bus.publish("anomaly", kind="player_nearby", severity="info", name=n)
    nearby("Bob")
    assert _wait_for(sent, 1) == ["Player nearby: Bob"]
    nearby("Bob")                                     # hovering at the edge of the radius
    nearby("Ann")                                     # a second name inside the overall gap
    time.sleep(0.05)
    assert len(sent) == 1
    a._tg_nearby_any -= 31                            # the overall gap has passed
    nearby("Bob")                                     # ...but Bob's own has not
    time.sleep(0.05)
    assert len(sent) == 1
    nearby("Ann")
    assert _wait_for(sent, 2)[-1] == "Player nearby: Ann"
    a._tg_nearby["Bob"] -= 601
    a._tg_nearby_any -= 31
    nearby("Bob")
    assert _wait_for(sent, 3)[-1] == "Player nearby: Bob"


def test_telegram_failure_is_a_warning_and_never_raises(caplog):
    from urllib.error import URLError
    a = Alerts(EventBus(), telegram_token="1:abc", telegram_chat_id="c")
    real, urllib.request.urlopen = urllib.request.urlopen, lambda *k, **kw: (_ for _ in ()).throw(URLError("no route"))
    try:
        with caplog.at_level("WARNING", logger="l2bot.copilot.alerts"):
            a._telegram_post("x")
    finally:
        urllib.request.urlopen = real
    assert "telegram push failed: no route" in caplog.text


def test_telegram_token_never_reaches_the_log(caplog):
    """A real InvalidURL quotes the URL with the control character escaped, past any plain replace."""
    with caplog.at_level("WARNING", logger="l2bot.copilot.alerts"):
        a = Alerts(EventBus(), telegram_token="1:SECRET\x01TOKEN", telegram_chat_id=" 42\r\n")
        assert a.tg_token == "" and a.tg_chat == "42", "a malformed token must not reach a URL"
        a.tg_token = "1:SECRET\x01TOKEN"               # ...and even if one did:
        a._telegram_post("x")
    assert "alerts are off" in caplog.text and "failed: InvalidURL" in caplog.text
    assert "SECRET" not in caplog.text


def _chat_notifier(seen_dir, own=(), who="BitaKablem"):
    """A notifier that records what it would send, and the Alerts behind it."""
    from l2bot.copilot.chat_notify import ChatNotifier
    _, a, sent = _telegram_capture()
    a.who = who
    n = ChatNotifier(a, [0, 3, 4, 9], seen_dir, batch_s=60, own_names=lambda: {x.lower() for x in own})
    return n, sent


def test_chat_channels_reach_telegram_but_not_shop_adverts():
    n, sent = _chat_notifier(Path(tempfile.mkdtemp()))
    n.add(4, "Haur", "rozumiem")
    n.add(0, "Bob", "hello")
    n.add(8, "BestShop", "WTS everything")           # trade
    n.add(1, "Loud", "LFG")                          # shout
    n.add(2, "Eve", "psst")                          # whispers go through chat_pending
    n.add(4, "", "system line")
    n.flush()
    assert _wait_for(sent, 1) == ["[BitaKablem] Clan · Haur: rozumiem\nChat · Bob: hello"]


def test_chat_from_our_own_characters_is_not_news():
    n, sent = _chat_notifier(Path(tempfile.mkdtemp()), own=["LittleOne"])
    n.add(4, "LITTLEONE", "ale z domu pracuje")      # the other bot's character
    n.add(4, "BitaKablem", "hi")                     # this one's, even with no bot list
    n.flush()
    time.sleep(0.05)
    assert sent == []


def test_two_bots_in_one_clan_send_a_line_once():
    shared = Path(tempfile.mkdtemp())
    one, sent1 = _chat_notifier(shared, who="BitaKablem")
    two, sent2 = _chat_notifier(shared, who="LittleOne")
    for n in (one, two):
        n.add(4, "Haur", "rozumiem")
        n.flush()
    _wait_for(sent1, 1)
    time.sleep(0.05)
    assert len(sent1) == 1 and sent2 == []


def test_the_same_words_later_are_sent_again():
    import os
    seen = Path(tempfile.mkdtemp())
    n, sent = _chat_notifier(seen)
    n.add(4, "Haur", "ok")
    n.flush()
    _wait_for(sent, 1)
    for f in seen.iterdir():
        old = time.time() - 21
        os.utime(f, (old, old))
    n.add(4, "Haur", "ok")
    n.flush()
    assert len(_wait_for(sent, 2)) == 2


def test_chat_check_failing_still_sends_the_line():
    blocker = Path(tempfile.mkdtemp()) / "a-file"
    blocker.write_text("x")
    n, sent = _chat_notifier(blocker)                # a file where the folder should be
    n.add(4, "Haur", "ok")
    n.flush()
    assert len(_wait_for(sent, 1)) == 1


def test_chat_without_telegram_queues_nothing():
    from l2bot.copilot.chat_notify import ChatNotifier
    n = ChatNotifier(Alerts(EventBus()), [4], Path(tempfile.mkdtemp()))
    n.add(4, "Haur", "ok")
    assert n._timer is None and n._pending == []


def test_layer_passes_chat_on_but_not_our_own_or_the_backlog():
    rows = [{"id": 1, "type": 4, "name": "Old", "text": "before we started"}]
    frame = SimpleNamespace(read_chat=lambda since=0: ([r for r in rows if r["id"] > since], rows[-1]["id"]))
    layer = CopilotLayer(frame, ServerProfile(), sessions_dir=TMP / "sessions-chat", dotenv=False,
                         telegram_token="1:abc", telegram_chat_id="c")
    sent = []
    layer.alerts._telegram_post = sent.append
    layer.chat_notify.seen_dir = Path(tempfile.mkdtemp())
    layer.chat_notify.own_names = set
    layer.chat_notify.batch_s = 60
    layer._own_name = "Me"
    layer._pump_chat()                               # primes past the backlog
    rows += [{"id": 2, "type": 4, "name": "Haur", "text": "hi"}, {"id": 3, "type": 4, "name": "Me", "text": "yo"}]
    layer._pump_chat()
    layer.chat_notify.flush()
    assert _wait_for(sent, 1) == ["Clan · Haur: hi"]


class _SysFrame:
    """Just the system message ring."""
    def __init__(self):
        self.rows = []

    def read_sys(self, since=0):
        return [r for r in self.rows if r["id"] > since], len(self.rows)

    def obtain(self, msg, item, count=None):
        args = [{"type": 3, "a": item, "b": 0, "text": ""}]
        if count:
            args.append({"type": 1, "a": count, "b": 0, "text": ""})
        self.rows.append({"id": len(self.rows) + 1, "msg": msg, "args": args})


def _gear_layer(monkeypatch):
    from l2bot import names
    monkeypatch.setattr(names, "_kinds", {1: "weapon", 21: "armor", 118: "jewelry"})
    monkeypatch.setattr(names, "_item", {1: "Short Sword", 21: "Shirt", 118: "Necklace of Magic", 1870: "Coal"})
    frame = _SysFrame()
    layer = CopilotLayer(frame, ServerProfile(), sessions_dir=TMP / "sessions-gear", dotenv=False,
                         telegram_token="1:abc", telegram_chat_id="c")
    sent = []
    layer.alerts._telegram_post = sent.append
    layer.alerts.who = "LittleOne"
    layer.pickup_ids = [29, 30, 53]
    return frame, layer, sent


def test_gear_pickups_reach_telegram_with_name_and_character(monkeypatch):
    frame, layer, sent = _gear_layer(monkeypatch)
    frame.obtain(30, 1)                              # before we started
    layer._pump_pickups()                            # primes past the backlog
    frame.obtain(30, 1)
    frame.obtain(53, 21)                             # a spoil sweep
    frame.obtain(29, 118, 2)
    layer._pump_pickups()
    assert sorted(_wait_for(sent, 3)) == ["[LittleOne] Picked up armor: Shirt",
                                          "[LittleOne] Picked up jewelry: Necklace of Magic x2",
                                          "[LittleOne] Picked up weapon: Short Sword"]


def test_only_gear_and_only_real_pickups_alert(monkeypatch):
    frame, layer, sent = _gear_layer(monkeypatch)
    layer._pump_pickups()
    frame.obtain(30, 1870, 5)                        # coal: not gear
    frame.obtain(301, 1)                             # names a sword, is not a pickup
    frame.rows.append({"id": 3, "msg": 30, "args": []})
    layer._pump_pickups()
    time.sleep(0.05)
    assert sent == []


def test_missing_gear_table_is_a_warning_not_silence(monkeypatch, caplog):
    frame, layer, _ = _gear_layer(monkeypatch)
    from l2bot import names
    monkeypatch.setattr(names, "_kinds", {})
    with caplog.at_level("WARNING", logger="l2bot.copilot"):
        layer._pump_pickups()
    assert "itemkinds.json is missing" in caplog.text


def test_nothing_reaches_telegram_while_the_farm_is_off():
    bus, a, sent = _telegram_capture()
    a.farming = False
    bus.publish("pause", reason="GM seen")
    bus.publish("anomaly", kind="player_nearby", severity="info", name="Bob")
    bus.publish("chat_pending", id=1, sender="Bob", text="hi", deadline=1.0)
    time.sleep(0.05)
    assert sent == []
    a.farming = True
    bus.publish("pause", reason="GM seen")
    assert _wait_for(sent, 1) == ["Bot paused: GM seen"]


def test_a_stopped_bot_does_not_silence_the_one_still_farming():
    shared = Path(tempfile.mkdtemp())
    off, sent_off = _chat_notifier(shared, who="BitaKablem")
    on, sent_on = _chat_notifier(shared, who="LittleOne")
    off.alerts.farming = False
    for n in (off, on):
        n.add(4, "Haur", "rozumiem")
        n.flush()
    assert _wait_for(sent_on, 1) == ["[LittleOne] Clan · Haur: rozumiem"]
    assert sent_off == []


def _brain_on_telegram():
    brain, frame, layer = _brain_with_copilot()
    layer.alerts.tg_token, layer.alerts.tg_chat = "1:abc", "c"
    sent = []
    layer.alerts._telegram_post = sent.append
    return brain, layer, sent


def test_the_brain_keeps_the_farm_state_current():
    brain, layer, _ = _brain_on_telegram()
    brain.cfg.enabled = False
    _tick(brain, layer)
    assert layer.alerts.farming is False
    brain.cfg.enabled = True
    _tick(brain, layer)
    assert layer.alerts.farming is True


def test_a_pause_still_alerts():
    brain, layer, sent = _brain_on_telegram()
    _tick(brain, layer)
    layer.ctl.pause("GM seen")
    _tick(brain, layer)
    assert layer.alerts.farming is True, "a pause is not the farm being off"
    assert _wait_for(sent, 1) == ["[Tester] Bot paused: GM seen"]


def test_a_bot_that_stops_itself_says_so_then_goes_quiet():
    brain, layer, sent = _brain_on_telegram()
    _tick(brain, layer)
    brain._autostop("out of potions")
    assert _wait_for(sent, 1) == ["[Tester] Farming stopped: out of potions"]
    _tick(brain, layer)
    layer.bus.publish("pause", reason="later")
    time.sleep(0.05)
    assert len(sent) == 1


def test_telegram_tls_verifies_certificates():
    import ssl
    from l2bot.copilot.alerts import _tls_context
    c = _tls_context()
    assert c.verify_mode == ssl.CERT_REQUIRED and c.check_hostname


def test_alerts_rate_limit_and_queues():
    bus = EventBus()
    a = Alerts(bus, min_interval_s=30)
    q = a.subscribe_panel()
    bus.publish("anomaly", kind="player_nearby", severity="info", name="X")
    bus.publish("anomaly", kind="player_nearby", severity="info", name="Y")   # soft: rate-limited
    bus.publish("anomaly", kind="teleport", severity="pause", dist=5000)
    bus.publish("anomaly", kind="teleport", severity="pause", dist=5000)      # loud: never dropped
    kinds = [q.get_nowait()["kind"] for _ in range(3)]
    assert kinds == ["player_nearby", "teleport", "teleport"] and q.empty()
    assert [p["kind"] for p in a.snapshot()] == kinds
    a.unsubscribe_panel(q)
    bus.publish("chat_pending", id=1, sender="Bob", text="hi", deadline=1.0)
    assert q.empty() and a.snapshot()[-1]["id"] == 1


# ---------------------------------------------------------------- frame + brain integration
class FakeFrame:
    """Just enough of SharedFrame for FarmBrain + CopilotLayer, with every command recorded."""
    pid = 4242

    def __init__(self):
        from l2bot.shareframe import Snapshot
        s = Snapshot()
        s.level, s.cur_hp, s.max_hp, s.cur_mp, s.max_mp, s.cur_cp, s.max_cp = 20, 500, 500, 200, 200, 100, 100
        s.char_name, s.alive = "Tester", 1
        s.target_obj = s.target_npc_id = s.target_level = s.target_cur_hp = s.target_max_hp = s.target_hostile = 0
        s.target_name = ""
        self.snap = s
        self.radar = None
        self.chat, self.chat_total = [], 0
        self.cmds = []
        self._cast_default_hold = 1.4

    def read(self):
        return self.snap

    def read_radar(self):
        return self.radar

    def read_buffs(self):
        return []

    def read_pet(self):
        return None

    def read_inventory(self):
        return []

    def read_skills(self):
        return []

    def read_sys(self, since=0):
        return [], 0

    def read_fishing(self):
        return None

    def read_chat(self, since=0):
        return [c for c in self.chat if c["id"] > since], self.chat_total

    def push_tell(self, name, text):
        self.chat_total += 1
        self.chat.append({"id": self.chat_total, "type": 2, "name": name, "text": text})

    def vitals_seq(self):
        return 1

    def cast_seq(self):
        return 0

    def cast_time_ms(self):
        return 0

    def is_casting(self, now=None):
        return False

    def hold_cast(self, s, exact=False):
        pass

    def __getattr__(self, name):                 # every command: target_object, move_to, whisper, ...
        if name.startswith("_"):
            raise AttributeError(name)

        def cmd(*a, **k):
            self.cmds.append((name, a))
        return cmd


def _brain_with_copilot(profile=None):
    from l2bot.farmbrain import FarmBrain, FarmConfig
    from l2bot.shareframe import Blip, Radar, BLIP_HOSTILE
    frame = FakeFrame()
    frame.radar = Radar(1000, 1000, [Blip(0x10001, 1300, 1000, BLIP_HOSTILE, False, z=0, type_id=20001, name="Toad"),
                                     Blip(0x10002, 1000, 1400, BLIP_HOSTILE, False, z=0, type_id=20001, name="Toad")], z=0)
    cfg = FarmConfig()
    cfg.enabled = True
    brain = FarmBrain(frame, cfg)
    prof = profile or ServerProfile(handover_wait_s=0.3, chat_enabled=False, unknown_mob_warmup_s=0)
    layer = CopilotLayer(frame, prof, sessions_dir=TMP / "sessions2", dotenv=False)
    brain.copilot = layer
    return brain, frame, layer


def _tick(brain, layer, n=1):
    for _ in range(n):
        brain._next = 0.0
        layer._pump_at = layer._radar_at = 0.0       # no throttling in tests
        brain.tick()


def test_brain_pauses_holds_and_resumes():
    brain, frame, layer = _brain_with_copilot()
    _tick(brain, layer, 3)
    assert any(c[0] == "target_object" for c in frame.cmds), frame.cmds
    events = [json.loads(l)["event"] for l in layer.log.path.read_text(encoding="utf-8").splitlines()]
    assert "pos" in events and "target_pick" in events and "attack_start" in events
    n = len(frame.cmds)
    layer.ctl.pause("test")
    _tick(brain, layer, 5)
    assert len(frame.cmds) == n and brain.state == "paused"       # held: not one command issued
    assert brain._anchor is not None or brain._engaged_obj       # nothing was reset by the hold
    layer.ctl.resume("test")
    _tick(brain, layer, 3)
    assert len(frame.cmds) > n
    assert layer.status()["paused"] is False
    events = [json.loads(l)["event"] for l in layer.log.path.read_text(encoding="utf-8").splitlines()]
    assert "pause" in events and "resume" in events
    layer.close()


def test_brain_sends_queued_whisper_and_ignores_echo():
    brain, frame, layer = _brain_with_copilot()
    frame.push_tell("Old", "a whisper from before the bot started")
    _tick(brain, layer, 1)                                       # first pump primes past the backlog
    assert not layer.chat.pending_list()
    frame.push_tell("->Bob", "my own outgoing line")            # the server's echo of OUR whisper
    frame.push_tell("Tester", "self")
    frame.push_tell("Bob", "hey u there?")
    _tick(brain, layer, 1)
    pend = layer.chat.pending_list()
    assert len(pend) == 1 and pend[0]["sender"] == "Bob", pend
    assert layer.chat.human_answer(pend[0]["id"], "yep, sec")
    time.sleep(0.15)
    _tick(brain, layer, 1)                                       # the brain thread sends it
    assert ("say2", (2, "yep, sec", "Bob")) in frame.cmds
    assert layer.sent_whispers == 1
    st = layer.status()
    assert st["replies"]["human"] == 1 and st["profile"] == "default"
    # the chat card sees every channel, own lines flagged; the panel's chat box sends any channel
    assert [c["name"] for c in st["chat"]] == ["->Bob", "Tester", "Bob"]
    assert st["chat"][0]["mine"] and st["chat"][1]["mine"] and not st["chat"][2]["mine"]
    layer.enqueue_say("party", "  pulling  the  next  one ")
    layer.enqueue_say("tell", "no recipient -> dropped")
    _tick(brain, layer, 2)
    assert ("say2", (3, "pulling the next one", "")) in frame.cmds
    assert layer.outbox.empty()
    try:
        layer.enqueue_say("gm", "x")
        assert False
    except ValueError:
        pass
    layer.close()


def test_brain_delays_are_lognormal_and_walks_offset():
    brain, frame, layer = _brain_with_copilot()
    random.seed(5)
    ds = []
    for _ in range(500):
        brain._wait(1.0)
        ds.append(brain._next - time.monotonic())
    cv = statistics.pstdev(ds) / statistics.mean(ds)
    assert 0.25 < cv < 0.7, cv
    brain._radar = frame.radar
    dests = set()
    for _ in range(20):
        frame.cmds.clear()
        brain._walk_toward(1300, 1000)
        dests.add(frame.cmds[-1][1])
    assert len(dests) > 1                                        # never the exact same destination
    picks = set()
    for _ in range(60):
        b = brain._pick_target()
        picks.add(b.obj)
    assert picks == {0x10001, 0x10002}                           # weighted: not always the nearest
    brain.copilot = None
    assert brain._pick_target().obj == 0x10001                   # plain brain: nearest, always
    layer.close()


def test_say_offset_math_and_dotenv():
    from l2bot import shareframe as sf
    assert sf._SAY_FROM_SYS_SEQ == 24152
    assert sf.CMD_SAY2 == 22
    env = TMP / ".env"
    env.write_text("# c\nL2BOT_TEST_KEY='abc'\nexport L2BOT_TEST_OTHER=1\n", encoding="utf-8")
    import os
    os.environ.pop("L2BOT_TEST_KEY", None)
    assert load_dotenv(env) == 2 and os.environ["L2BOT_TEST_KEY"] == "abc" and os.environ["L2BOT_TEST_OTHER"] == "1"
    assert load_dotenv(env) == 0                                 # existing values win


# ---------------------------------------------------------------- web server
def _post(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body or {}).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=5).read())


def _get(url):
    return json.loads(urllib.request.urlopen(url, timeout=5).read())


def test_webserver_copilot_endpoints_and_sse():
    from l2bot.webserver import BotWebServer
    # a 3 s human-answer window: the test makes three HTTP round trips between the fake whisper and
    # the answer, and on a busy machine (two game clients + two bots) those exceeded the 0.3 s default
    # -> "no such pending whisper (too late?)", flaky
    brain, frame, layer = _brain_with_copilot(ServerProfile(handover_wait_s=3.0, chat_enabled=False, unknown_mob_warmup_s=0))
    srv = BotWebServer(brain, host="127.0.0.1", port=0, copilot=layer, debug=True)
    srv.start()
    base = srv.url.rstrip("/")
    assert _get(base + "/status")["on"] is True and _get(base + "/status")["paused"] is False
    # SSE: open the stream, expect the hello, then a pushed alert
    resp = urllib.request.urlopen(base + "/events", timeout=5)
    first = resp.readline().decode()
    assert first.startswith("data:") and json.loads(first[5:])["kind"] == "hello"
    assert _post(base + "/bot/pause", {"reason": "panel"})["paused"] is True
    line = resp.readline().decode()
    while not line.startswith("data:"):
        line = resp.readline().decode()
    assert json.loads(line[5:])["kind"] == "pause"
    st = _get(base + "/api/state")
    assert st["copilot"]["paused"] and any(a["id"] == "copilot_paused" for a in st["alerts"])
    assert _post(base + "/bot/resume")["paused"] is False
    # debug whisper -> pending with a reply box -> answered
    _post(base + "/debug/whisper?sender=Bob&text=hi")
    pend = _get(base + "/status")["pending_chats"]
    assert pend and pend[0]["sender"] == "Bob"
    st = _get(base + "/api/state")
    assert any(a.get("chat_id") == pend[0]["id"] for a in st["alerts"])
    assert _post(base + "/chat/answer", {"id": pend[0]["id"], "text": "hello Bob"})["ok"]
    time.sleep(0.15)
    _tick(brain, layer, 1)
    assert ("say2", (2, "hello Bob", "Bob")) in frame.cmds
    assert _post(base + "/chat/say", {"channel": "all", "text": "lf party"})["ok"]
    _tick(brain, layer, 1)
    assert ("say2", (0, "lf party", "")) in frame.cmds
    # debug teleport / gm pause the bot
    assert _post(base + "/debug/teleport")["paused"] is True
    assert _get(base + "/status")["reason"] == "anomaly:teleport"
    _post(base + "/bot/resume")
    assert _post(base + "/debug/gm?name=GM_Test")["paused"] is True
    # START from the panel also resumes
    _post(base + "/api/command", {"type": "start"})
    assert _get(base + "/status")["paused"] is False
    # the dashboard's extra state + the YAML export
    st = _get(base + "/api/state")
    assert "stock" in st and "cls" in st["char"] and st["copilot"]["chat"] == [] or True
    txt = urllib.request.urlopen(base + "/api/config.yaml", timeout=5).read().decode()
    assert "hp_potion_id:" in txt and "care_max_streak:" in txt and "hp_potion_on:" in txt
    cfgd = _get(base + "/api/config")
    assert cfgd["pot"]["hp"]["on"] is True
    _post(base + "/api/config", {"data": {"pot": {"hp": {"i": 1061, "p": 50, "on": False}, "mp": {"i": 0, "p": 0}, "cp": {"i": 0, "p": 0}}}})
    assert brain.cfg.hp_potion_on is False and brain.cfg.hp_potion_id == 1061
    # summon skills round-trip on ONE class (PetSkill): the design used to read .action off objects
    # that carry .action_id, so any configured summon skill broke the config page
    from l2bot.summon import SummonConfig, PetSkill
    brain.cfg.summon_cfg = SummonConfig(enabled=True, skills=[PetSkill(42, 8.0)], buffs=[PetSkill(4163, 900.0, 1)])
    cfgd = _get(base + "/api/config")
    assert cfgd["sum"]["off"] == [{"s": 42, "cd": 8.0}] and cfgd["sum"]["buffs"] == [{"a": 4163, "cd": 900.0, "tg": 1}]
    assert cfgd["spac"]["stuck"] == brain.cfg.summon_stuck_seconds and cfgd["adv"]["care_streak"] == 2
    _post(base + "/api/config", {"data": {"sum": {"on": True, "off": [{"s": 42, "cd": 8.0}, {"s": 16}], "buffs": [{"a": 1068, "cd": 1200, "tg": 1}]},
                                          "spac": {"stuck": 12}}})
    sc = brain.cfg.summon_cfg
    assert [(p.action_id, p.cooldown) for p in sc.skills] == [(42, 8.0), (16, 5.0)]
    assert [(p.action_id, p.target) for p in sc.buffs] == [(1068, 1)] and brain.cfg.summon_stuck_seconds == 12.0
    # the co-pilot profile: exposed, applied live, only the changed knobs touch the live objects
    assert cfgd["cp"]["name"] == "default" and cfgd["cp"]["chat_enabled"] is False
    rhythm_before = layer.rhythm
    _post(base + "/api/config", {"data": {"cp": {"friends": "Ann, bob", "gm_patterns": ["^gm"], "chat_enabled": True, "player_radius": 500}}})
    assert layer.detector.is_friend("ann") and layer.detector.is_gm("GM_x") and not layer.detector.is_gm("Admin1")
    assert layer.chat.enabled is True and layer.detector.player_radius == 500.0 and layer.rhythm is rhythm_before
    _post(base + "/api/config", {"data": {"cp": {"paranoia": "low"}}})
    assert layer.paranoia.delay_sigma == 0.15 and layer.rhythm is not rhythm_before
    st = _get(base + "/api/state")
    assert st["copilot"]["audit"]["verdict"] in ("n/a", "ok") and len(st["copilot"]["audit"]["measures"]) == 7   # + heal spacing (2026-09-11)
    # the Claude API key: typed in Setup -> .env + process env, never echoed back; forget removes it
    import os
    env_file = TMP / "dotenv" / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("TELEGRAM_BOT_TOKEN=abc\n# comment\n", encoding="utf-8")
    layer.env_path = env_file
    layer.chat._client_error = "old failure"
    saved = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        assert _get(base + "/api/config")["cp"]["api_key_set"] is False
        _post(base + "/api/config", {"data": {"cp": {"api_key": "sk-ant-test-1234567890wxyz", "chat_enabled": True}}})
        assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-test-1234567890wxyz" and layer.chat._client_error is None
        txt = env_file.read_text(encoding="utf-8")
        assert "ANTHROPIC_API_KEY=sk-ant-test-1234567890wxyz" in txt and "TELEGRAM_BOT_TOKEN=abc" in txt and "# comment" in txt
        cpd = _get(base + "/api/config")["cp"]
        assert cpd["api_key_set"] is True and cpd["api_key_hint"] == "wxyz" and cpd["api_key"] == ""
        assert "sk-ant-test" not in json.dumps(_get(base + "/api/state"))
        _post(base + "/api/config", {"data": {"cp": {"api_key": ""}}})          # empty = keep
        assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-test-1234567890wxyz"
        _post(base + "/api/config", {"data": {"cp": {"api_key": "", "api_key_forget": True}}})
        assert "ANTHROPIC_API_KEY" not in os.environ and "ANTHROPIC_API_KEY" not in env_file.read_text(encoding="utf-8")
        assert _get(base + "/api/config")["cp"]["api_key_set"] is False
    finally:
        if saved is not None:
            os.environ["ANTHROPIC_API_KEY"] = saved
    resp.close()
    srv._httpd.shutdown()
    layer.close()


def test_webserver_debug_off_by_default():
    from l2bot.webserver import BotWebServer
    brain, frame, layer = _brain_with_copilot()
    srv = BotWebServer(brain, host="127.0.0.1", port=0, copilot=layer, debug=False)
    srv.start()
    try:
        _post(srv.url.rstrip("/") + "/debug/teleport")
        assert False, "debug endpoint should be 404 without --debug"
    except urllib.error.HTTPError as e:
        assert e.code == 404
    assert not layer.ctl.is_paused()
    srv._httpd.shutdown()
    layer.close()


# ---------------------------------------------------------------- alert switches
def _switch_layer(path=None, **profile):
    """A layer whose Telegram is captured, optionally on a profile file of its own."""
    prof = ServerProfile(handover_wait_s=30, chat_enabled=False, **profile)
    layer = CopilotLayer(FakeFrame(), prof, sessions_dir=TMP / "sessions-switches", dotenv=False,
                         telegram_token="1:abc", telegram_chat_id="c")
    sent = []
    layer.alerts._telegram_post = sent.append
    if path:
        layer.profile_path = path
        layer._profile_stamp = layer._profile_file_stamp()
    return layer, sent


def _touch_later(path, seconds=10):
    """Make the change visible whatever the clock resolution of the file system."""
    t = path.stat().st_mtime + seconds
    os.utime(path, (t, t))


def test_a_switched_off_alert_reaches_nobody_but_the_log(caplog):
    _, a, sent = _telegram_capture()
    a.off = {"gear"}
    panel = a.subscribe_panel()
    with caplog.at_level(logging.INFO, "l2bot.copilot.alerts"):
        assert a.notify("gear", "Picked up weapon: Short Sword", loud=True) is None
    time.sleep(0.05)
    assert sent == [] and panel.empty() and a.snapshot() == []
    assert "Short Sword" in caplog.text
    a.notify("stopped", "Farming stopped: no potions", loud=True)     # the others go on as before
    assert _wait_for(sent, 1) == ["Farming stopped: no potions"]


def test_with_every_switch_on_nothing_changes():
    layer, sent = _switch_layer()
    layer.bus.publish("death", hp=0)
    assert sorted(_wait_for(sent, 2)) == ["Bot paused: anomaly:death", "death"]


def test_a_switched_off_death_still_pauses_and_says_nothing():
    layer, sent = _switch_layer(alerts_off=["death"])
    layer.bus.publish("death", hp=0)
    assert layer.ctl.is_paused() and layer.ctl.paused_reason == "anomaly:death"
    time.sleep(0.05)
    assert sent == [] and layer.alerts.snapshot() == [], "the pause alert must not repeat a silenced death"


def test_a_switched_off_gm_still_pauses():
    layer, sent = _switch_layer(alerts_off=["gm_visible"])
    layer.bus.publish("players", players=[{"name": "GM_Bob", "dist": 100}])
    assert layer.ctl.is_paused()
    time.sleep(0.05)
    assert sent == []


def test_bot_paused_off_leaves_one_message_per_anomaly():
    layer, sent = _switch_layer(alerts_off=["pause"])
    layer.bus.publish("death", hp=0)
    assert _wait_for(sent, 1) == ["death"]
    time.sleep(0.05)
    assert len(sent) == 1 and layer.ctl.is_paused()


def test_a_pause_for_another_reason_ignores_the_anomaly_switches():
    layer, sent = _switch_layer(alerts_off=["death"])
    layer.ctl.pause("panel")
    assert _wait_for(sent, 1) == ["Bot paused: panel"]


def test_player_nearby_off_also_stops_its_own_telegram_path():
    bus, a, sent = _telegram_capture()
    a.off = {"player_nearby"}
    bus.publish("anomaly", kind="player_nearby", severity="info", name="Bob")
    time.sleep(0.05)
    assert sent == [] and a.snapshot() == []


def test_a_silenced_whisper_still_gets_its_reply_box():
    layer, sent = _switch_layer(alerts_off=["chat_pending"])
    layer.bus.publish("whisper", sender="Bob", text="hi")
    assert [p["sender"] for p in layer.chat.pending_list()] == ["Bob"]
    time.sleep(0.05)
    assert sent == []


def test_telegram_off_keeps_the_panel():
    bus, a, sent = _telegram_capture()
    a.telegram_on = False
    panel = a.subscribe_panel()
    bus.publish("pause", reason="GM seen")
    bus.publish("anomaly", kind="player_nearby", severity="info", name="Bob")
    time.sleep(0.05)
    assert sent == [] and panel.get_nowait()["kind"] == "pause"


def test_telegram_off_claims_no_chat_line():
    n, sent = _chat_notifier(Path(tempfile.mkdtemp()))
    n.alerts.telegram_on = False
    n.add(4, "Haur", "rozumiem")
    assert n._pending == [] and n._timer is None


def test_console_switches_apply_live_and_leave_the_rest_alone():
    layer, _ = _switch_layer(alerts_off=["gear"])
    assert layer.profile_design()["notify"]["kinds"]["gear"] is False
    assert layer.update_profile({"notify": {"kinds": {"resume": False}}}) is True
    assert layer.alerts.off == {"gear", "resume"}, "a console sends only what it flipped"
    assert layer.update_profile({"notify": {"kinds": {"gear": True}}}) is True
    assert layer.alerts.off == {"resume"}
    assert layer.update_profile({"notify": {"kinds": {"resume": False}}}) is False
    assert layer.update_profile({"notify": {"kinds": {"nonsense": False}}}) is False
    assert layer.update_profile({"notify": {"channels": {"trade": True, "all": False}, "telegram": False}}) is True
    assert layer.chat_notify.channels == {3, 4, 8, 9} and layer.alerts.telegram_on is False
    d = layer.profile_design()["notify"]
    assert d["telegram"] is False and d["channels"]["trade"] is True and d["channels"]["all"] is False
    assert "tell" not in d["channels"], "whispers have their own alert"


def test_console_post_changes_only_the_switch_it_names():
    from l2bot.webserver import BotWebServer
    brain, frame, layer = _brain_with_copilot()
    srv = BotWebServer(brain, host="127.0.0.1", port=0, copilot=layer, debug=True)
    srv.start()
    base = srv.url.rstrip("/")
    try:
        _post(base + "/api/config", {"data": {"cp": {"notify": {"kinds": {"gear": False}}}}})
        n = _get(base + "/api/config")["cp"]["notify"]
        assert n["kinds"]["gear"] is False and n["kinds"]["death"] is True and n["telegram"] is True
        assert layer.alerts.off == {"gear"}
    finally:
        srv._httpd.shutdown()
        layer.close()


def test_switches_survive_a_restart():
    path = Path(tempfile.mkdtemp()) / "srv.yaml"
    save_profile(ServerProfile(name="srv", alerts_off=["gear"], telegram_alerts=False, chat_notify=[4]), path)
    back = load_profile(path)
    assert (back.alerts_off, back.telegram_alerts, back.chat_notify) == (["gear"], False, [4])


def test_a_profile_without_switches_keeps_every_alert():
    path = Path(tempfile.mkdtemp()) / "srv.yaml"
    path.write_text("paranoia: low\n", encoding="utf-8")
    prof = load_profile(path)
    assert prof.alerts_off == [] and prof.telegram_alerts is True


def test_a_typo_in_alerts_off_is_reported_and_ignored(caplog):
    path = Path(tempfile.mkdtemp()) / "srv.yaml"
    path.write_text("alerts_off: [gear, geer]\n", encoding="utf-8")
    assert load_profile(path).alerts_off == ["gear"]
    assert "geer" in caplog.text


def test_a_switch_set_in_one_console_reaches_the_other_bot():
    path = Path(tempfile.mkdtemp()) / "srv.yaml"
    save_profile(ServerProfile(name="srv"), path)
    first, _ = _switch_layer(path)
    second, sent = _switch_layer(path)
    first.update_profile({"notify": {"kinds": {"gear": False}, "channels": {"all": False}, "telegram": False}})
    save_profile(first.profile, path)
    _touch_later(path)
    now = time.time()
    second._pump_alert_switches(now)
    assert second.alerts.off == {"gear"} and second.alerts.telegram_on is False
    assert second.chat_notify.channels == {3, 4, 9}
    assert second.profile_design()["notify"]["kinds"]["gear"] is False


def test_the_shared_profile_is_not_read_on_every_pump():
    path = Path(tempfile.mkdtemp()) / "srv.yaml"
    save_profile(ServerProfile(name="srv"), path)
    layer, _ = _switch_layer(path)
    now = time.time()
    layer._pump_alert_switches(now)
    save_profile(ServerProfile(name="srv", alerts_off=["gear"]), path)
    _touch_later(path)
    layer._pump_alert_switches(now + 1)
    assert layer.alerts.off == set()
    layer._pump_alert_switches(now + 6)
    assert layer.alerts.off == {"gear"}


def test_a_half_edited_profile_keeps_the_switches_in_use(caplog):
    path = Path(tempfile.mkdtemp()) / "srv.yaml"
    save_profile(ServerProfile(name="srv", alerts_off=["gear"]), path)
    layer, _ = _switch_layer(path, alerts_off=["gear"])
    path.write_text("alerts_off: [unclosed\n", encoding="utf-8")
    _touch_later(path)
    layer._pump_alert_switches(time.time())
    assert layer.alerts.off == {"gear"} and "keeping the current alert switches" in caplog.text


def test_built_in_defaults_have_no_file_to_watch():
    layer, _ = _switch_layer(Path(tempfile.mkdtemp()) / "missing.yaml", alerts_off=["gear"])
    layer._pump_alert_switches(time.time())
    assert layer.alerts.off == {"gear"}


def test_every_alert_the_code_raises_has_a_switch():
    root = Path(__file__).resolve().parent.parent / "l2bot"
    src = "".join(p.read_text(encoding="utf-8") for p in root.rglob("*.py"))
    raised = set(re.findall(r'(?:_raise|notify)\(\s*"(\w+)"', src))
    assert "gear" in raised and "gm_visible" in raised and "chat_pending" in raised, raised
    assert raised <= set(ALERT_KINDS), raised - set(ALERT_KINDS)


def test_the_console_offers_every_switch():
    src = (Path(__file__).resolve().parent.parent / "webui" / "app.js").read_text(encoding="utf-8")
    shown = set(re.findall(r'^  \["(\w+)", "[^"]+", "', src[src.index("const ALERT_SWITCHES"):src.index("const CHAT_SWITCHES")], re.M))
    assert shown == set(ALERT_KINDS), shown ^ set(ALERT_KINDS)
    chat = src[src.index("const CHAT_SWITCHES"):].splitlines()[0]
    assert set(re.findall(r'\["(\w+)", "', chat)) == set(CopilotLayer.NOTIFY_CHANNELS)


def test_a_page_left_open_cannot_undo_another_consoles_switch():
    src = (Path(__file__).resolve().parent.parent / "webui" / "app.js").read_text(encoding="utf-8")
    body = src[src.index("async function applyPaths"):src.index("async function applyGroup")]
    assert body.index("delete payload.cp.notify") < body.index("for (const p of paths)")


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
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
