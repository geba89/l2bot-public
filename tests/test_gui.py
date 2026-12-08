"""Smoke test for the control window.

Builds the real window, feeds it a populated world, runs several refresh
cycles, exercises every button and the settings round-trip, then closes. It
never opens a socket. Catches the usual Tk breakage -- bad widget options,
missing variables, paint errors on empty state -- without a server or a client.

Run directly: ``python tests/test_gui.py``
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from legacy.brain import BotConfig, SkillSpec
from legacy.gui import ControlWindow
from legacy.runtime import Runtime
from legacy.world import Entity, World

CONFIG = Path(__file__).resolve().parent.parent / "config.yaml"


def make_world() -> World:
    w = World()
    me = w.me
    me.object_id, me.name, me.level = 268437500, "Tester", 42
    me.x, me.y, me.z = -71234, 258110, -3120
    me.cur_hp, me.max_hp = 812, 1040
    me.cur_mp, me.max_mp = 210, 400
    me.cur_cp, me.max_cp = 300, 300
    me.position_known = True
    me.target_id = 536870913

    for i, (oid, npc, name, dx) in enumerate(
        [
            (536870913, 20001, "Orc Archer", 340),
            (536870914, 20002, "Orc Fighter", 780),
            (536870915, 20001, "Orc Archer", 1210),
        ]
    ):
        w.objects[oid] = Entity(
            oid, "npc", me.x + dx, me.y, me.z,
            npc_id=npc, name=name, attackable=True,
            cur_hp=100 - i * 20, max_hp=100,
        )
    w.objects[900001] = Entity(900001, "item", me.x + 120, me.y, me.z, item_id=57, count=430)
    w.objects[700001] = Entity(700001, "player", me.x + 500, me.y, me.z, name="SomeGuy")
    return w


def main() -> int:
    failures: list[str] = []

    bot = BotConfig(skills=[SkillSpec(id=3, cooldown=12, mp_cost=20)], hp_potion_item_id=1060)
    rt = Runtime({}, bot)
    win = ControlWindow(rt, CONFIG)

    # 1. Paint with nothing connected -- the state the window opens in.
    win._paint()
    win.root.update()

    # 2. Paint with a live world.
    rt.world = make_world()
    for _ in range(3):
        win._paint()
        win.root.update()

    rows = win.tree.get_children()
    if len(rows) != 5:
        failures.append(f"expected 5 nearby rows (3 mobs + loot + player), got {len(rows)}")

    # 3. Start/stop button.
    win._toggle()
    if not bot.enabled:
        failures.append("toggle did not enable farming")
    win._paint()
    if win.btn_toggle.cget("text") != "STOP":
        failures.append("button should read STOP while running")
    win._toggle()
    if bot.enabled:
        failures.append("toggle did not disable farming")

    # 4. Set Home Here picks up the live position.
    win.var_radius.set("900")
    win._set_home()
    if not bot.home_set or (bot.home_x, bot.home_y) != (-71234, 258110):
        failures.append(f"set home failed: set={bot.home_set} ({bot.home_x},{bot.home_y})")
    if bot.radius != 900:
        failures.append(f"radius not applied: {bot.radius}")

    # 5. Settings round-trip, including percent fields and the skill box.
    win.vars["npc_ids"].set("20001, 20002")
    win.vars["hp_potion_at"].set("70")
    win.vars["flee_at_hp"].set("30")
    win.vars["mp_potion_item_id"].set("728")
    win.txt_skills.delete("1.0", "end")
    win.txt_skills.insert("1.0", "3, 12, 20\n16, 25, 30\n")
    win._apply()

    if bot.npc_ids != [20001, 20002]:
        failures.append(f"npc_ids not parsed: {bot.npc_ids}")
    if abs(bot.hp_potion_at - 0.70) > 1e-9:
        failures.append(f"hp_potion_at should be 0.70, got {bot.hp_potion_at}")
    if abs(bot.flee_at_hp - 0.30) > 1e-9:
        failures.append(f"flee_at_hp should be 0.30, got {bot.flee_at_hp}")
    if bot.mp_potion_item_id != 728:
        failures.append(f"mp_potion_item_id not applied: {bot.mp_potion_item_id}")
    if [s.id for s in bot.skills] != [3, 16]:
        failures.append(f"skills not parsed: {[s.id for s in bot.skills]}")

    # 6. Bad input must be reported, not crash, and must not corrupt the value.
    win.vars["max_target_range"].set("not a number")
    import tkinter.messagebox as mb

    warned: list[str] = []
    mb.showwarning = lambda title, msg: warned.append(msg)
    win._apply()
    if not warned:
        failures.append("invalid input did not raise a warning dialog")
    if bot.max_target_range != 1200:
        failures.append(f"invalid input corrupted max_target_range: {bot.max_target_range}")

    win.root.update()
    win.root.destroy()

    if failures:
        print("FAILURES:")
        for f in failures:
            print("  -", f)
        return 1

    print("ok   window builds and paints with no connection")
    print("ok   paints a live world; nearby list shows mobs, loot and players")
    print("ok   START/STOP toggles farming and updates the button")
    print("ok   Set Home Here captures live position and radius")
    print("ok   settings pane round-trips into BotConfig (ids, percents, skills)")
    print("ok   invalid input warns instead of crashing or corrupting config")
    print("\ncontrol window test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
