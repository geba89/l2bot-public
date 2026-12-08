"""Buff seconds count down from the PACKET'S ARRIVAL (the DLL writes them once per packet). The
clock resets on a new packet even when the numbers are identical -- a recast sends the same full
duration as the cast before it, and counting on from the old cast would recast in a loop."""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import l2bot.shareframe as sf


class _FakeHdr:
    def __init__(self):
        self.buffs_seq = 2
        self.buff_count = 1
        self.buffs = [types.SimpleNamespace(skill_id=1204, level=2, seconds=1200)]


def _frame():
    fr = sf.SharedFrame.__new__(sf.SharedFrame)
    fr._hdr = _FakeHdr()
    return fr


def test_own_buffs_count_down_and_reset_on_a_new_packet(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(sf.time, "monotonic", lambda: t[0])
    fr = _frame()
    assert fr.read_buffs()[0].seconds == 1200              # the packet just arrived
    t[0] += 300
    assert fr.read_buffs()[0].seconds == 900, "the seconds did not count down"
    t[0] += 1000
    assert fr.read_buffs()[0].seconds == 0, "a finite buff went below 0 / did not reach 0"
    fr._hdr.buffs_seq += 2                                  # the RECAST: same 1200, a NEW packet
    assert fr.read_buffs()[0].seconds == 1200, "a new packet with identical numbers did not reset the clock"


def test_permanent_effects_are_left_alone(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(sf.time, "monotonic", lambda: t[0])
    fr = _frame(); fr._hdr.buffs[0].seconds = -1
    fr.read_buffs(); t[0] += 500
    assert fr.read_buffs()[0].seconds == -1


def test_party_member_effects_count_down_from_their_packet(monkeypatch):
    now = [5_000_000]
    monkeypatch.setattr(sf, "_tick_ms", lambda: now[0])
    # one member record, packed exactly like the DLL writes it
    eff = [0] * (sf._PARTY_EFFECT_MAX * 3); eff[0:3] = [1204, 2, 1200]
    rec = sf.struct.pack(sf._PARTY_MEMBER_FMT, 5001, 54, 27, 0, 3000, 3000, 900, 1000, 100, 100,
                         b"alice", 1, *eff, 0, now[0] - 300_000)      # PartySpelled arrived 300 s ago
    f = sf.struct.unpack_from(sf._PARTY_MEMBER_FMT, rec, 0)
    effects_at = f[13 + sf._PARTY_EFFECT_MAX * 3]
    gone = ((sf._tick_ms() - effects_at) & 0xFFFFFFFF) / 1000.0
    assert sf._left(f[14], gone) == 900
