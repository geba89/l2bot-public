"""Party support: the buffer follows the leader, buffs what is missing, heals the lowest, recharges,
casts on a member only after selecting them, accepts the right invitation. Virtual clock.
Run: python test_party.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).parent))

import l2bot.farmbrain as fb
from l2bot.farmbrain import FarmBrain, FarmConfig
from l2bot.party import PartyController, PartyConfig, PartyBuff
from l2bot.shareframe import Radar, Blip, Buff, BLIP_PLAYER, BLIP_HOSTILE
from test_assist import AssistFrame, Clock, ME

LEADER, MAGE = 5001, 5002
HEAL, RECHARGE, WIND_WALK, SHIELD = 1015, 1013, 1204, 1040     # Battle Heal, Recharge, Wind Walk, Shield
DANCE = 275                                                    # Dance of Fury (a self buff of the brain's)


class PartyFrame(AssistFrame):
    def __init__(self):
        super().__init__()
        self.mp = 700
        self.roster = {"leader": LEADER, "loot": 0, "members": [
            {"obj": LEADER, "name": "Spoiler", "level": 55, "cls": 54, "race": 4, "hp": 3000, "max_hp": 3000, "mp": 900, "max_mp": 1000,
             "cp": 100, "max_cp": 100, "target": 0, "effects": []},
            {"obj": MAGE, "name": "Summoner", "level": 50, "cls": 14, "race": 0, "hp": 2000, "max_hp": 2000, "mp": 1400, "max_mp": 1500,
             "cp": 100, "max_cp": 100, "target": 0, "effects": []}]}
        self.lx, self.ly = 120, 0; self.mx, self.my = 160, 60
        self.ask = (0, 0, "", 0)
        self.my_buffs = []                # OUR buff bar
        self.following = 0                # the leader obj the SERVER follows for us (a 2nd click on them)
        self.follow_ok = True             # the server takes the follow (False = no line of sight)
    def step(self):
        super().step()
        if self.following:
            tx, ty = (self.lx, self.ly) if self.following == LEADER else (self.mx, self.my)
            dx, dy = tx - self.x, ty - self.y; dd = (dx * dx + dy * dy) ** 0.5
            if dd > 60:
                hop = min(15.0, dd - 60); self.x += dx / dd * hop; self.y += dy / dd * hop
    def target_object(self, o):
        was = self.target_obj
        super().target_object(o)
        if o == was and o in (LEADER, MAGE) and self.follow_ok:
            self.following = o
        elif o != was:
            self.following = 0
    def use_skill(self, sid, name="", hold=None):
        self.following = 0                # a cast replaces the follow intention
        self._use_skill(sid, name, hold)
    def read(self):
        s = super().read(); s.cur_mp = self.mp; s.class_id = 42          # we are a Shillien Oracle (a caster)
        if self.target_obj in (LEADER, MAGE):
            s.target_name = "member"; s.target_hostile = 0; s.target_max_hp = s.target_cur_hp = 3000
        return s
    def read_radar(self):
        r = super().read_radar(); r.blips = [b for b in r.blips if b.obj != 100]
        r.blips.append(Blip(LEADER, self.lx, self.ly, BLIP_PLAYER, False, z=0, name="Spoiler"))
        r.blips.append(Blip(MAGE, self.mx, self.my, BLIP_PLAYER, False, z=0, name="Summoner"))
        return r
    def read_skills(self): return [{"id": HEAL, "level": 1}, {"id": RECHARGE, "level": 1}, {"id": WIND_WALK, "level": 1}, {"id": SHIELD, "level": 1}]
    def read_party(self): return {"leader": self.roster["leader"], "loot": 0, "members": [dict(m) for m in self.roster["members"]]}
    def read_buffs(self): return list(self.my_buffs)
    def target_self(self): self.calls.append((Clock.t, "target_self", None)); self.target_obj = ME; self.following = 0
    def read_ask(self): return self.ask
    def party_accept(self): self.calls.append((Clock.t, "party_accept", None))
    def party_available(self): return True
    def _use_skill(self, sid, name="", hold=None):          # the server: the cast lands on the selected member
        super().use_skill(sid, name, hold)
        if self.target_obj == ME and sid not in (HEAL, RECHARGE):
            self.my_buffs = [e for e in self.my_buffs if e.skill_id != sid] + [Buff(sid, 1, 1200)]
            return
        m = next((m for m in self.roster["members"] if m["obj"] == self.target_obj), None)
        if m is None: return
        if sid == HEAL: m["hp"] = m["max_hp"]
        elif sid == RECHARGE: m["mp"] = min(m["max_mp"], m["mp"] + m["max_mp"] // 4)
        else: m["effects"] = [e for e in m["effects"] if e.skill_id != sid] + [Buff(sid, 1, 1200)]


def run(f, seconds, step=0.1):
    end = Clock.t + seconds
    while Clock.t < end:
        f.step()
        if Clock.t >= brain._next:
            brain.tick()
        Clock.t = round(Clock.t + step, 3)


def setup(**over):
    global brain
    pc = PartyConfig(enabled=True, follow="leader", follow_distance=180, cast_range=550, heal_skill_id=HEAL, heal_at=0.7,
                     heal_cooldown=1.0, recharge_skill_id=RECHARGE, recharge_at=0.5, recharge_cooldown=1.0,
                     buffs=[PartyBuff(WIND_WALK, 30, "all", 1.0), PartyBuff(SHIELD, 30, "fighters", 1.0)], accept_from=["Spoiler"])
    for k, v in over.items(): setattr(pc, k, v)
    cfg = FarmConfig(enabled=True, mode="party", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0))
    f = PartyFrame(); brain = FarmBrain(f, cfg); brain._geo = None
    brain.party = PartyController(f, pc, brain=brain, log=lambda m: None)
    f.my_buffs = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]      # we are buffed unless a test says otherwise
    return f


def casts(f): return [(c[0], c[2]) for c in f.calls if c[1] == "use_skill"]
def selects(f): return [(c[0], c[2]) for c in f.calls if c[1] == "target_object"]


def test_buffs_missing_then_refresh():
    f = setup()
    f.my_buffs = []
    run(f, 8.0)
    cs = [s for _, s in casts(f)]
    # everyone (the two members AND ourselves) lacks Wind Walk; only the fighter (Spoiler, class 54) gets Shield
    assert cs.count(WIND_WALK) == 3 and cs.count(SHIELD) == 1, cs
    sel = [o for _, o in selects(f)]
    assert sel and all(o in (LEADER, MAGE) for o in sel), "buffs cast without selecting the member"
    # now everyone has them with plenty of time left: nothing more
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.my_buffs = [Buff(WIND_WALK, 1, 900)]
    f.calls.clear(); run(f, 16.0)               # (a buff just cast is never re-cast within 15 s)
    assert not casts(f), casts(f)
    # Wind Walk about to run out on the mage: recast on him only (the others are fresh: no top-up)
    f.roster["members"][1]["effects"] = [Buff(WIND_WALK, 1, 12)]
    f.calls.clear(); run(f, 4.0)
    assert [s for _, s in casts(f)] == [WIND_WALK] and selects(f)[0][1] == MAGE, (casts(f), selects(f))
    print("PASS: buffs cast where missing (class-aware), refreshed when about to expire, never when fresh")


def test_heal_lowest_and_recharge():
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.roster["members"][0]["hp"] = 1500          # leader 50%
    f.roster["members"][1]["hp"] = 800           # mage 40%: the lowest
    run(f, 3.0)
    heals = [(t, o) for (t, s), (_, o) in zip(casts(f), selects(f)) if s == HEAL]
    assert casts(f)[0][1] == HEAL and selects(f)[0][1] == MAGE, (casts(f), selects(f))
    # everyone healthy, the mage at 20% MP: recharge
    for m in f.roster["members"]: m["hp"] = m["max_hp"]
    f.roster["members"][1]["mp"] = 300
    f.calls.clear(); run(f, 3.0)
    assert set(s for _, s in casts(f)) == {RECHARGE} and set(o for _, o in selects(f)) == {MAGE}, (casts(f), selects(f))
    assert f.roster["members"][1]["mp"] >= 0.9 * f.roster["members"][1]["max_mp"]
    print("PASS: heals the lowest member first, recharges the one low on MP (up to the stop level)")


def test_follow_the_leader():
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.lx, f.ly = 900, 0                          # the leader ran off
    run(f, 8.0)
    clicks = [t for t, o in selects(f) if o == LEADER]
    assert len(clicks) >= 2 and clicks[1] - clicks[0] <= 0.6, f"no select + click on the leader: {selects(f)}"
    assert not [c for c in f.calls if c[1] == "move_to"], f"walked on its own instead of the game's follow: {f.calls}"
    assert f.following == LEADER and ((f.x - f.lx) ** 2 + (f.y - f.ly) ** 2) ** 0.5 < 200, (f.following, f.x, f.y)
    n = len(selects(f)); f.lx = 1600; run(f, 6.0)           # the leader moves on: the follow carries us, no new clicks
    assert len(selects(f)) == n, f"re-clicked while the follow was moving us: {selects(f)[n:]}"
    print("PASS: follows with the game's own follow (select + click), no walking of its own, no re-clicks while moving")


def test_follow_falls_back_when_the_server_refuses():
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.lx, f.ly = 900, 0; f.follow_ok = False      # no line of sight: the server ignores the follow click
    run(f, 16.0)
    moves = [c for c in f.calls if c[1] == "move_to"]
    assert moves and moves[0][2][0] > 300, f"no fallback walk: {f.calls}"
    clicks = [t for t, o in selects(f) if o == LEADER and t < moves[0][0]]
    assert len(clicks) >= 3 and moves[0][0] - selects(f)[0][0] >= 11.0, f"walked after {moves[0][0] - selects(f)[0][0]:.1f} s / {len(clicks)} clicks -- a single stall must only re-click the follow"
    print("PASS: a stalled follow is re-clicked first; only a second stall earns a routed leg of our own")


def test_follow_reissued_after_a_cast():
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.lx, f.ly = 700, 0
    run(f, 4.0); assert f.following == LEADER
    f.roster["members"][1]["hp"] = 600           # the mage needs a heal: the cast replaces the follow
    run(f, 3.0)
    assert HEAL in [s for _, s in casts(f)]
    f.lx = 1500; run(f, 5.0)
    assert f.following == LEADER, "did not re-follow after the heal"
    print("PASS: a heal breaks the follow; it is re-issued when the leader is far again")


def test_follow_reclicked_at_once_after_own_buff():
    """A dance / self buff comes from the BRAIN, not the controller. It ends the server's follow
    like any cast, but the controller was never told: it waited out its 6 s stall check, and the
    bladedancer stood still a median 7 s after every dance round (2026-11-03)."""
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.lx, f.ly = 700, 0
    run(f, 4.0); assert f.following == LEADER        # the server follow is on, and we caught up
    brain.cfg.buff_keys = [fb.Cast(id=DANCE, name="Dance of Fury")]
    run(f, 4.0)
    assert DANCE in [s for _, s in casts(f)], f"the self buff was not cast: {f.calls[-6:]}"
    assert f.following == 0, "the fake server should have dropped the follow on the cast"
    f.my_buffs.append(Buff(DANCE, 1, 120))           # (a targetless cast: the fake's bar does not show it itself)
    n = len(selects(f)); left = Clock.t
    f.lx = 1500                                      # the leader runs off
    run(f, 8.0)
    clicks = [t for t, o in selects(f)[n:] if o == LEADER]
    assert clicks and clicks[0] - left <= 2.0, f"first click {clicks[:1]} -- left at {left}, waited for the stall check"
    assert f.following == LEADER, "did not follow again"
    print("PASS: after its own buff the support re-clicks follow at once, not after the stall check")


def test_cast_only_when_selection_holds():
    f = setup()
    f.roster["members"][0]["hp"] = 900
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    real_target = f.target_object
    f.target_object = lambda o: (f.calls.append((Clock.t, "target_object", o)), None)[1]   # the selection never lands
    run(f, 3.0)
    assert selects(f) and not casts(f), "cast without the member selected"
    print("PASS: a cast waits for the member to be selected")


def test_accepts_the_right_invitation():
    f = setup()
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    run(f, 0.5)
    f.ask = (1, 1, "Stranger", 0); run(f, 1.0)
    assert not [c for c in f.calls if c[1] == "party_accept"], "accepted a stranger"
    f.ask = (2, 1, "Spoiler", 0); run(f, 1.0)
    assert [c for c in f.calls if c[1] == "party_accept"], "did not accept the friend"
    print("PASS: invitations: the listed name is accepted, a stranger is not")


MOBX, NUKE = 700, 1177


class FightingPartyFrame(PartyFrame):
    """The leader is fighting MOBX, 150 units from us."""
    def __init__(self):
        super().__init__()
        self.roster["members"][0]["target"] = MOBX
        self.mobx_hp = 3000
    def read_radar(self):
        r = super().read_radar()
        r.blips.append(Blip(MOBX, 150, 0, BLIP_HOSTILE, self.mobx_hp <= 0, z=0, type_id=20358, name="mob"))
        return r
    def read(self):
        s = super().read()
        if self.target_obj == MOBX:
            s.target_name = "mob"; s.target_hostile = 1; s.target_max_hp = 3000; s.target_cur_hp = self.mobx_hp
        return s
    def use_skill(self, sid, name="", hold=None):
        super().use_skill(sid, name, hold)
        if sid == NUKE and self.target_obj == MOBX:
            self.mobx_hp = max(0, self.mobx_hp - 500)


def test_support_helps_kill_after_its_duties():
    global brain
    f = FightingPartyFrame()
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    pc = PartyConfig(enabled=True, follow="leader", follow_distance=180, cast_range=550, heal_skill_id=HEAL, heal_at=0.7,
                     heal_cooldown=1.0, recharge_skill_id=RECHARGE, recharge_at=0.5, recharge_cooldown=1.0,
                     buffs=[], assist="leader", attack=True)
    cfg = FarmConfig(enabled=True, mode="party", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                     min_skill_period=1.0, attack_key_period=1.0)
    cfg.attack_keys = [fb.Cast(id=NUKE, cooldown=1.0)]
    brain = FarmBrain(f, cfg); brain._geo = None
    brain.party = PartyController(f, pc, brain=brain, log=lambda m: None)
    run(f, 6.0)
    nukes = [t for t, s in casts(f) if s == NUKE]
    assert nukes, f"the support never attacked the leader's target: {f.calls}"
    assert selects(f) and selects(f)[0][1] == MOBX and selects(f)[0][0] <= nukes[0], "nuked before selecting the mob"
    assert f.mobx_hp < 3000
    # a member drops low: the heal wins the next tick over the attack
    f.roster["members"][1]["hp"] = 600
    f.calls.clear(); run(f, 3.0)
    order = [s for _, s in casts(f)]
    assert order and order[0] == HEAL, f"the heal did not come first: {order}"
    print("PASS: the support nukes the leader's target once its duties are done; a heal still wins the tick")


class LeaderFrame(PartyFrame):
    """WE are the leader (a farming nuker): a mob stands on the Summoner (member MAGE), no other mob."""
    def __init__(self):
        super().__init__()
        self.roster["leader"] = ME              # the leader id matches nobody on the roster: we lead
        self.mobx_hp = 3000
        self.hitting = False
    def read_radar(self):
        r = super().read_radar()
        r.blips.append(Blip(MOBX, self.mx + 40, self.my, BLIP_HOSTILE, self.mobx_hp <= 0, z=0, type_id=20358, name="mob"))
        return r
    def read(self):
        s = super().read()
        if self.target_obj == MOBX:
            s.target_name = "mob"; s.target_hostile = 1; s.target_max_hp = 3000; s.target_cur_hp = self.mobx_hp
        return s
    def step(self):
        super().step()
        if self.hitting:
            self.roster["members"][1]["hp"] = max(1, self.roster["members"][1]["hp"] - 4)   # the mage is being hit
    def use_skill(self, sid, name="", hold=None):
        AssistFrame.use_skill(self, sid, name, hold)
        if sid == NUKE and self.target_obj == MOBX:
            self.mobx_hp = max(0, self.mobx_hp - 1500)


def test_leader_protects_a_member_being_hit():
    global brain
    f = LeaderFrame()
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    pc = PartyConfig(enabled=False, protect=True, protect_at=0.6, accept_from=[])
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                     max_range=30, attack_only_hostile=True)          # max_range 30: on its own it would never pick MOBX (200 away)
    cfg.attack_keys = [fb.Cast(id=NUKE, cooldown=1.0)]
    brain = FarmBrain(f, cfg); brain._geo = None
    brain.party = PartyController(f, pc, brain=brain, log=lambda m: None)
    run(f, 3.0)
    assert not selects(f), f"engaged something while nobody was hit: {selects(f)}"
    f.hitting = True
    t0 = Clock.t; run(f, 6.0)
    sel = selects(f)
    assert sel and sel[0][1] == MOBX, f"did not engage the mob on the member: {f.calls}"
    assert sel[0][0] - t0 <= 1.5, f"took {sel[0][0] - t0:.1f} s to react"
    assert f.mobx_hp == 0, "did not kill it"
    print(f"PASS: the leader engages the mob hitting a member {sel[0][0] - t0:.1f} s after the HP starts dropping")


def test_support_follows_while_hit():
    f = setup()
    real_radar = f.read_radar
    def radar_with_attacker():
        r = real_radar(); r.blips.append(Blip(900, 30, 0, BLIP_HOSTILE, False, z=0, type_id=20358, name="mob")); return r
    f.read_radar = radar_with_attacker            # the attacker is a live hostile next to us (under fire for real)
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    f.lx, f.ly = 1200, 0                         # the leader far away ...
    f.aggro.append((900, ME, 0)); f.total += 1   # ... and something hits US right now
    run(f, 1.0)
    f.aggro.append((900, ME, 0)); f.total += 1
    run(f, 3.0)
    assert f.following == LEADER or [c for c in f.calls if c[1] == "move_to"], f"stood still while hit instead of running to the leader: {f.calls}"
    print("PASS: the support keeps following the leader while it is being hit")


MIGHT, HERB_POWER = 1068, 2280


def test_herb_in_the_buffs_slot_counts_as_buffed():
    f = setup(buffs=[PartyBuff(MIGHT, 30, "all", 1.0)])
    f.read_skills = lambda: [{"id": MIGHT, "level": 1}]
    # the leader ate a Herb of Power (same slot as Might, 118 s left); the mage has nothing
    f.roster["members"][0]["effects"] = [Buff(HERB_POWER, 1, 118)]
    f.my_buffs = [Buff(MIGHT, 1, 900)]           # we have Might ourselves
    run(f, 6.0)
    assert [s for _, s in casts(f)] == [MIGHT] and selects(f)[0][1] == MAGE, (casts(f), selects(f))
    # the herb runs out: Might is missing on the leader now -> cast
    f.roster["members"][0]["effects"] = []; f.calls.clear(); run(f, 4.0)
    assert [s for _, s in casts(f)] == [MIGHT] and selects(f)[0][1] == LEADER, (casts(f), selects(f))
    print("PASS: a herb in the buff's slot counts as buffed (no recast over it); recast once it is gone")


FLAME_CHANT, HERB_CAST_SPD = 1002, 2283        # Chant of Flame (party-wide) / Herb of Casting Spd.: one slot


def test_herb_running_out_is_not_the_chant_running_out():
    """2026-11-02: the warcryer recast Chant of Flame 90 s after EVERY Herb of Casting Spd. the
    farmer picked up -- the herb's last 30 s were read as the chant's. The herb's timer is not ours:
    wait until it is gone, then cast only if the slot is really empty."""
    f = setup(buffs=[PartyBuff(FLAME_CHANT, 30, "all", 1.0)])
    f.read_skills = lambda: [{"id": FLAME_CHANT, "level": 1}]
    f.my_buffs = [Buff(FLAME_CHANT, 1, 900)]
    f.roster["members"][1]["effects"] = [Buff(FLAME_CHANT, 1, 900)]
    f.roster["members"][0]["effects"] = [Buff(HERB_CAST_SPD, 1, 118)]   # the leader just ate the herb
    run(f, 4.0)
    assert not casts(f), casts(f)
    for left in (25, 5):                                                 # under refresh_at (30 s): still the herb's
        f.roster["members"][0]["effects"] = [Buff(HERB_CAST_SPD, 1, left)]
        run(f, 4.0)
        assert not casts(f), f"chant recast over a herb with {left} s left: {casts(f)}"
    # the herb ends and the chant underneath resumes (the server kept it): still nothing to do
    f.roster["members"][0]["effects"] = [Buff(FLAME_CHANT, 1, 700)]
    run(f, 6.0)
    assert not casts(f), casts(f)
    # another herb, and this time the slot is EMPTY when it ends: one cast
    f.roster["members"][0]["effects"] = [Buff(HERB_CAST_SPD, 1, 10)]
    run(f, 4.0)
    assert not casts(f), casts(f)
    f.roster["members"][0]["effects"] = []
    run(f, 6.0)
    assert [s for _, s in casts(f)] == [FLAME_CHANT], casts(f)
    print("PASS: a herb running out is not the chant running out -- no recast until the slot is really empty")


def test_party_buffs_cover_the_support_itself():
    f = setup(buffs=[PartyBuff(WIND_WALK, 30, "all", 1.0)])
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900)]     # everyone else has it
    f.my_buffs = []
    run(f, 6.0)
    assert [s for _, s in casts(f)] == [WIND_WALK], casts(f)
    ts = [c[0] for c in f.calls if c[1] == "target_self"]
    assert ts and ts[0] < casts(f)[0][0], "did not select itself before the buff"
    assert f.my_buffs and f.my_buffs[0].skill_id == WIND_WALK
    f.calls.clear(); run(f, 8.0)
    assert not casts(f), f"recast on itself although it has the buff: {casts(f)}"
    print("PASS: party buffs cover the support itself: select self, cast once, no recast while it lasts")


def test_recharge_band_bursts_then_stays_quiet():
    f = setup(recharge_at=0.5, recharge_to=0.9, recharge_cooldown=1.0)
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    mage = f.roster["members"][1]
    mage["mp"] = 600                                   # 40 % of 1500: under the start level
    run(f, 8.0)
    rc = [t for t, s in casts(f) if s == RECHARGE]
    assert len(rc) == 2 and mage["mp"] >= 0.9 * mage["max_mp"], (rc, mage["mp"])   # 40 -> 65 -> 90: two casts, then stop
    # now the mage sits at 70 %: inside the band but above the start level -> nothing
    mage["mp"] = 1050; f.calls.clear(); run(f, 6.0)
    assert not [s for _, s in casts(f) if s == RECHARGE], "recharged a member above the start level"
    mage["mp"] = 700; f.calls.clear(); run(f, 8.0)   # 47 %: under the start level -> a new burst up to 90 %
    assert [s for _, s in casts(f) if s == RECHARGE] and mage["mp"] >= 0.9 * mage["max_mp"]
    print("PASS: recharge is a burst from under X% up to Y%, then quiet until it drops under X% again")


def test_buffs_and_recharge_by_member_name():
    f = setup(buffs=[PartyBuff(WIND_WALK, 30, "Summoner", 1.0), PartyBuff(SHIELD, 30, "Spoiler, Summoner", 1.0)],
              recharge_at=0.5, recharge_to=0.9, recharge_cooldown=1.0, recharge_who="Spoiler")
    f.my_buffs = []                                     # we lack both buffs but are named in neither
    f.roster["members"][0]["mp"] = 100; f.roster["members"][1]["mp"] = 100    # both dry
    run(f, 12.0)
    pairs = [(o, s) for (_, s), (_, o) in zip(casts(f), selects(f))]
    ww = [o for o, s in pairs if s == WIND_WALK]; sh = [o for o, s in pairs if s == SHIELD]
    rc = [o for o, s in pairs if s == RECHARGE]
    assert ww == [MAGE], ww
    assert sorted(sh) == sorted([LEADER, MAGE]), sh
    assert rc and set(rc) == {LEADER}, rc
    assert not [c for c in f.calls if c[1] == "target_self"], "buffed itself although not named"
    print("PASS: buffs and recharge go only to the named members (several names allowed)")


def test_nuker_waits_standing_for_the_recharge():
    global brain
    f = LeaderFrame()                                  # we lead; the mage (a member) is in reach
    f.mx, f.my = 400, 60                               # ... and the mob next to the mage is outside add_range
    f.my_mp = 150                                      # 21 % of 700
    real_read = f.read
    def read():
        s = real_read(); s.cur_mp = f.my_mp; return s
    f.read = read
    f.roster["members"][1]["hp"] = f.roster["members"][1]["max_hp"]
    pc = PartyConfig(enabled=False, protect=True, accept_from=[])
    cfg = FarmConfig(enabled=True, mode="farm", loot=True, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                     max_range=2000, rest_mp_at=0.3, rest_mp_to=0.8, rest_mp_party=True)
    cfg.attack_keys = [fb.Cast(id=NUKE, cooldown=1.0)]
    brain = FarmBrain(f, cfg); brain._geo = None
    brain.party = PartyController(f, pc, brain=brain, log=lambda m: None)
    f.items = [777]                                    # a drop lies 40 units away
    rr = f.read_radar
    def radar_with_a_spare_mob():
        r = rr(); r.blips.append(Blip(701, 300, 0, BLIP_HOSTILE, False, z=0, type_id=20358, name="mob")); return r
    f.read_radar = radar_with_a_spare_mob             # a second live mob 300 away: acquisition WOULD have something
    # the last fight's drop is picked up FIRST, then the wait (2026-10-28 20:48: low MP left the
    # drops on the ground and walked off)
    run(f, 3.0)
    assert [c for c in f.calls if c[1] == "target_object" and 777 in c[2:]], "the drop was not picked up before the wait"
    f.items = []                                       # lifted -- and with it the selection (this fake
    f.target_obj = 0                                   # reports any selected object as a live mob)
    n0 = len(f.calls)
    run(f, 6.0)
    assert brain.state == "wait-mp", brain.state
    picks = [x for x in selects(f) if x[1] != 777]     # (the two pickups of the drop came before the wait)
    assert not picks, f"picked a target while waiting for the recharge: {picks}"
    assert not [c for c in f.calls[n0:] if c[1] in ("pickup", "sit")], "looted or sat while waiting"
    # a mob starts hitting us: defence still runs
    f.aggro.append((MOBX, ME, 0)); f.total += 1; f.hp = 2500
    run(f, 1.0); f.aggro.append((MOBX, ME, 0)); f.total += 1
    run(f, 3.0)
    assert MOBX in [o for _, o in selects(f)], "did not defend while waiting"
    run(f, 6.0)                                        # the attacker is dead (one nuke): back to waiting, still under X%
    f.aggro.clear(); f.hitting = False
    n = len(selects(f)); run(f, 6.0)
    assert brain.state == "wait-mp" and len(selects(f)) == n, f"after the defence it went on fighting: state {brain.state}, picks {selects(f)[n:]}"
    # recharged: on we go (a new drop is picked, the next target taken)
    f.items = [778]
    f.my_mp = 600; f.aggro.clear(); f.hitting = False
    run(f, 6.0)
    assert brain.state != "wait-mp"
    # (a pickup is an Action on the drop itself: target_object(778))
    assert [c for c in f.calls if c[1] == "pickup" or (c[1] == "target_object" and 778 in c[2:])],         "did not resume looting after the recharge"
    print("PASS: under X% MP with a party member in reach the nuker waits standing (defence only) until Y%")


def test_wait_armed_by_a_mid_fight_dip():
    """MP dips under X during the fight, a recharge lands before the kill (MP reads above X at the
    kill): the nuker must still wait after the fight, until Y -- the recharger's band, mirrored."""
    global brain
    f = LeaderFrame(); f.mx, f.my = 400, 60
    f.my_mp = 300                                      # 43 %: above X at the start
    real_read = f.read
    def read():
        s = real_read(); s.cur_mp = f.my_mp; return s
    f.read = read
    f.roster["members"][1]["hp"] = f.roster["members"][1]["max_hp"]
    pc = PartyConfig(enabled=False, protect=True, accept_from=[])
    cfg = FarmConfig(enabled=True, mode="farm", loot=False, jitter=0.0, farm_range=0, hand_delay=(0.0, 0.0),
                     max_range=2000, rest_mp_at=0.1, rest_mp_to=0.6, rest_mp_party=True)
    cfg.attack_keys = [fb.Cast(id=NUKE, cooldown=1.0)]
    brain = FarmBrain(f, cfg); brain._geo = None
    brain.party = PartyController(f, pc, brain=brain, log=lambda m: None)
    f.mobx_hp = 3000
    real_use = f.use_skill
    def use_skill(sid, name="", hold=None):
        real_use(sid, name, hold)
        if sid == NUKE:
            f.my_mp = 50 if f.my_mp > 100 else 120     # the first nuke leaves 7 %; then a recharge lands: 17 %
    f.use_skill = use_skill
    rr = f.read_radar
    f.read_radar = lambda: (lambda r: (r.blips.append(Blip(701, 1500, 0, BLIP_HOSTILE, False, z=0, type_id=20358, name="mob")), r)[1])(rr())
    run(f, 12.0)
    assert f.mobx_hp == 0, "did not kill the first mob"
    assert brain.state == "wait-mp", f"MP dipped to 7 % mid-fight, read 17 % at the kill -- did not wait: state {brain.state}"
    assert 701 not in [o for _, o in selects(f)], "took the next mob instead of waiting for the recharge"
    print("PASS: a mid-fight dip under X arms the wait even though MP reads above X at the kill")


def test_support_heals_itself():
    f = setup()
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    real_read = f.read
    f.my_hp = 900                                       # 30 % of 3000: under the party heal_at (70 %)
    def read():
        s = real_read(); s.cur_hp = f.my_hp; return s
    f.read = read
    real_use = f.use_skill
    def use_skill(sid, name="", hold=None):
        real_use(sid, name, hold)
        if sid == HEAL and f.target_obj == ME: f.my_hp = 3000
    f.use_skill = use_skill
    run(f, 4.0)
    heals = [(t, s) for t, s in casts(f) if s == HEAL]
    assert heals and [c for c in f.calls if c[1] == "target_self" and c[0] < heals[0][0]], f"no self-heal: {f.calls}"
    assert f.my_hp == 3000
    print("PASS: the support heals ITSELF with the party heal (select self, cast)")


def test_support_own_heal_keys_in_party_mode():
    f = setup(heal_skill_id=0)                          # no party heal configured: the elder's own keys.heal must cover it
    brain.cfg.heal_keys = [fb.Heal(id=HEAL, at=0.6, target=0, cooldown=3.0)]
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    real_read = f.read
    f.my_hp = 1200                                      # 40 %
    def read():
        s = real_read(); s.cur_hp = f.my_hp; return s
    f.read = read
    real_use = f.use_skill
    def use_skill(sid, name="", hold=None):
        real_use(sid, name, hold)
        if sid == HEAL and f.target_obj == ME: f.my_hp = 3000
    f.use_skill = use_skill
    run(f, 4.0)
    assert f.my_hp == 3000, f"the own low-HP heal never fired in party mode: {f.calls}"
    print("PASS: the support's own low-HP heal list (keys.heal) works in party mode")


GREATER_HEAL = 1217


def test_critical_heal_goes_first_normal_heal_above_it():
    f = setup(crit_heal_skill_id=GREATER_HEAL, crit_heal_at=0.4, crit_heal_cooldown=1.0)
    known = f.read_skills()
    f.read_skills = lambda: known + [{"id": GREATER_HEAL, "level": 1}]   # (party skills must be LEARNED)
    for m in f.roster["members"]: m["effects"] = [Buff(WIND_WALK, 1, 900), Buff(SHIELD, 1, 900)]
    real_use = f._use_skill
    def use(sid, name="", hold=None):
        real_use(sid, name, hold)
        m = next((m for m in f.roster["members"] if m["obj"] == f.target_obj), None)
        if m is not None and sid == GREATER_HEAL: m["hp"] = m["max_hp"]
    f._use_skill = use
    f.roster["members"][0]["hp"] = 900               # leader at 30 %: critical
    f.roster["members"][1]["hp"] = 1200              # mage at 60 %: normal heal range
    run(f, 4.0)
    cs = [s for _, s in casts(f)]
    assert cs and cs[0] == GREATER_HEAL and selects(f)[0][1] == LEADER, (cs, selects(f))
    assert HEAL in cs, f"the member at 60 % never got the normal heal: {cs}"
    print("PASS: critical heal first (under 40 %), the normal heal for the one at 60 %")


def cast_targets(f):
    """[(target, skill)] for every cast: the member selected last before it ('self' for target_self)."""
    out, tgt = [], None
    for c in f.calls:
        if c[1] == "target_object": tgt = c[2]
        elif c[1] == "target_self": tgt = "self"
        elif c[1] == "use_skill": out.append((tgt, c[2]))
    return out


def test_buff_round_member_by_member():
    f = setup()                                       # we are buffed; both members have nothing
    run(f, 10.0)
    got = [x for x in cast_targets(f) if x[1] in (WIND_WALK, SHIELD)]
    # ONE member's whole set, then the next -- not Wind Walk on everyone, then Shield
    assert got == [(LEADER, WIND_WALK), (LEADER, SHIELD), (MAGE, WIND_WALK)], got
    print("PASS: a buff round gives each member their whole set, one member after the other")


def test_round_tops_up_the_rest():
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 1200), Buff(SHIELD, 1, 1200)]
    run(f, 2.0)                                        # (the buffer learns the full time: 1200 s)
    f.roster["members"][0]["effects"] = [Buff(WIND_WALK, 1, 20), Buff(SHIELD, 1, 500)]   # WW low, Shield < half
    f.roster["members"][1]["effects"] = [Buff(WIND_WALK, 1, 1100)]                       # fresh
    f.calls.clear(); run(f, 8.0)
    got = [x for x in cast_targets(f) if x[1] in (WIND_WALK, SHIELD)]
    assert got == [(LEADER, WIND_WALK), (LEADER, SHIELD)], got
    print("PASS: a round started by one low buff also tops up the ones under half, leaves the fresh ones")


def test_rebuff_now_recasts_everything():
    f = setup()
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 1200), Buff(SHIELD, 1, 1200)]
    run(f, 2.0)
    assert not casts(f)
    brain.party.rebuff_now(Clock.t)
    f.calls.clear(); run(f, 12.0)
    got = [x for x in cast_targets(f) if x[1] in (WIND_WALK, SHIELD)]
    assert got[:3] == [(LEADER, WIND_WALK), (LEADER, SHIELD), (MAGE, WIND_WALK)], got
    assert ("self", WIND_WALK) in got and len(got) == len(set(got)), got
    assert not brain.party.round_active()
    print("PASS: Rebuff now = a full round, everything recast once, then it ends")


def test_assist_hotkey_rebuff():
    f = setup()
    brain.cfg.mode = "assist"
    for m in f.roster["members"]:
        m["effects"] = [Buff(WIND_WALK, 1, 1200), Buff(SHIELD, 1, 1200)]
    run(f, 2.0)
    assert not casts(f), "assist mode buffs nobody on its own"
    f.hk = [1, 0x7A, 0]                               # F11 pressed in the game window
    f.calls.clear(); run(f, 12.0)
    got = [x for x in cast_targets(f) if x[1] in (WIND_WALK, SHIELD)]
    assert (LEADER, WIND_WALK) in got and (MAGE, WIND_WALK) in got and (LEADER, SHIELD) in got, got
    print("PASS: the Rebuff hotkey runs a full party round in assist mode")


if __name__ == "__main__":
    real = fb.time.monotonic
    fb.time.monotonic = lambda: Clock.t
    fb.random.uniform = lambda a, b: (a + b) / 2
    try:
        for t in (test_buffs_missing_then_refresh, test_heal_lowest_and_recharge, test_follow_the_leader, test_follow_falls_back_when_the_server_refuses, test_follow_reissued_after_a_cast, test_follow_reclicked_at_once_after_own_buff,
                  test_cast_only_when_selection_holds, test_accepts_the_right_invitation, test_support_helps_kill_after_its_duties, test_leader_protects_a_member_being_hit, test_support_follows_while_hit, test_herb_in_the_buffs_slot_counts_as_buffed, test_herb_running_out_is_not_the_chant_running_out, test_party_buffs_cover_the_support_itself, test_recharge_band_bursts_then_stays_quiet, test_buffs_and_recharge_by_member_name, test_nuker_waits_standing_for_the_recharge, test_wait_armed_by_a_mid_fight_dip, test_support_heals_itself, test_support_own_heal_keys_in_party_mode, test_critical_heal_goes_first_normal_heal_above_it,
                  test_buff_round_member_by_member, test_round_tops_up_the_rest, test_rebuff_now_recasts_everything, test_assist_hotkey_rebuff):
            Clock.t = 1000.0
            t()
    finally:
        fb.time.monotonic = real
    print("\nALL PASS")
