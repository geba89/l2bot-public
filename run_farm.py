#!/usr/bin/env python3
"""Farm bot for the L2jChill client, driven through the proxy's shared frame.

    python run_farm.py            # opens the control panel
    python run_farm.py --dry      # panel + brain, but log actions instead of sending
    python run_farm.py --headless # no panel; .config from farm.yaml, START immediately

Requires the L2jChill client in-world (launched via Play L2jChill.cmd, which
starts l2chill_cef.exe + injects the proxy DLL). No driver, no login key.
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from l2bot import names
from l2bot.farmbrain import FarmBrain
from l2bot.shareframe import open_frame
from l2bot.summon import SummonConfig, SummonController

from l2bot.config_io import (  # the config format + DryFrame now live there, shared with run_web
    CFG_PATH, DryFrame, load_config, save_config, _frac, _fmt_dur,
    _keys_field_text, _parse_keys_field, _heal_field_text, _parse_heal_field,
    _buff_field_text, _parse_buff_field, _buff_items_text, _parse_buff_items,
    _pet_field_text, _parse_pet_skills,
)

ROOT = Path(__file__).parent

# Tk palette for the legacy control panel (this file's widgets only).
BG, FG, DIM, OK, BAD, ACC = "#1e1f26", "#d8dae3", "#8a8fa3", "#5fd07a", "#e05a5a", "#5aa9e6"


class RadarView:
    """The 3-section named radar (Monsters / Items / Players), embedded in a parent frame -- the
    owner (the main panel) calls refresh(radar) from its own loop. Double-click a monster/player to
    target it, an item to walk over and pick it up. Names come from the decoded client tables
    (l2bot.names); an unknown id falls back to the id itself."""

    SECTIONS = (("mob", "Monsters", BAD), ("item", "Items", OK), ("player", "Players", ACC))

    def __init__(self, parent, brain: FarmBrain):
        self.brain = brain
        self.lists = {}
        self.heads = {}
        self._rows = {"mob": [], "item": [], "player": []}   # (obj, x, y) parallel to each listbox
        for key, title, col in self.SECTIONS:
            frame = tk.Frame(parent, bg=BG)
            frame.pack(fill="both", expand=True, pady=(4, 0))
            self.heads[key] = ttk.Label(frame, text=title, style="D.TLabel",
                                        font=("Segoe UI", 9, "bold"))
            self.heads[key].pack(anchor="w")
            lb = tk.Listbox(frame, bg="#16171d", fg=FG, relief="flat", font=("Consolas", 9), height=6,
                            selectbackground=col, selectforeground="#10121a",
                            highlightthickness=0, activestyle="none", exportselection=False)
            lb.pack(fill="both", expand=True)
            lb.bind("<Double-Button-1>", lambda e, k=key: self._click(k))
            lb.bind("<Return>", lambda e, k=key: self._click(k))
            self.lists[key] = lb

    def _label(self, key, b):
        if key == "mob":
            nm = names.npc_name(b.type_id) or b.name or "npc"
            return f"{nm} [{b.type_id}]" if b.type_id else nm      # show the npc id
        if key == "item":
            nm = names.item_name(b.type_id) or b.name or "item"
            return f"{nm} [{b.type_id}]" if b.type_id else nm      # show the item id
        return b.name or f"player {b.obj}"

    def _fill(self, key, blips, r):
        lb = self.lists[key]
        keep = lb.curselection()
        lb.delete(0, "end")
        rows = []
        for b in blips[:40]:
            lb.insert("end", f"{self._label(key, b):32.32s} {r.dist(b):5.0f}")
            rows.append((b.obj, b.x, b.y))
        self._rows[key] = rows
        title = next(t for k, t, _ in self.SECTIONS if k == key)
        self.heads[key].configure(text=f"{title}  ({len(rows)})")
        if keep and keep[0] < len(rows):           # keep the row under the cursor selectable
            lb.selection_set(keep[0])

    def refresh(self, r):
        """Fill the three lists from a radar snapshot the owner already read (None = no radar)."""
        if r is None:
            return
        self._fill("mob", sorted((b for b in r.blips if b.hostile and not b.dead), key=r.dist), r)
        self._fill("item", sorted((b for b in r.blips if b.is_item), key=r.dist), r)
        self._fill("player", sorted((b for b in r.blips if b.kind == 2), key=r.dist), r)

    def _click(self, key):
        lb = self.lists[key]
        sel = lb.curselection()
        if not sel or sel[0] >= len(self._rows[key]):
            return
        obj, x, y = self._rows[key][sel[0]]
        if key == "item":
            self.brain.frame.move_to(x, y)               # walk to the drop...
            lb.after(1500, self.brain.frame.pickup)      # ...then grab it once we're on it
        else:
            self.brain.frame.target_object(obj)          # target the monster / player


class Panel:
    def __init__(self, brain: FarmBrain):
        self.brain = brain
        self.root = tk.Tk()
        self.root.title("Project Helper")
        self.root.geometry("470x820")
        self.root.configure(bg=BG)
        self._build()
        self.root.after(200, self._refresh)

    def _build(self):
        s = ttk.Style()
        try: s.theme_use("clam")
        except tk.TclError: pass
        s.configure(".", background=BG, foreground=FG)
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("D.TLabel", foreground=DIM)

        top = tk.Frame(self.root, bg=BG); top.pack(fill="x", padx=12, pady=10)
        self.lbl_char = ttk.Label(top, text="—", font=("Segoe UI", 11, "bold")); self.lbl_char.pack(side="left")
        self.lbl_state = ttk.Label(top, text="idle", font=("Segoe UI", 11, "bold")); self.lbl_state.pack(side="right")

        self.bars = {}
        bf = tk.Frame(self.root, bg=BG); bf.pack(fill="x", padx=12)
        for key, col in (("HP", BAD), ("MP", ACC), ("CP", OK)):
            row = tk.Frame(bf, bg=BG); row.pack(fill="x", pady=2)
            ttk.Label(row, text=key, width=3, style="D.TLabel").pack(side="left")
            cv = tk.Canvas(row, height=14, bg="#2a2c36", highlightthickness=0); cv.pack(side="left", fill="x", expand=True, padx=6)
            lb = ttk.Label(row, text="-", width=12, style="D.TLabel"); lb.pack(side="right")
            self.bars[key] = (cv, lb, col)

        self.lbl_target = ttk.Label(self.root, text="target: —", style="D.TLabel"); self.lbl_target.pack(fill="x", padx=12, pady=(8, 2))
        self.lbl_kills = ttk.Label(self.root, text="kills: 0", style="D.TLabel"); self.lbl_kills.pack(fill="x", padx=12)
        self.lbl_pos = ttk.Label(self.root, text="pos: —", style="D.TLabel"); self.lbl_pos.pack(fill="x", padx=12)
        self.lbl_pet = ttk.Label(self.root, text="pet: —", style="D.TLabel"); self.lbl_pet.pack(fill="x", padx=12)

        # buff-item timer: live countdown to the next recast + On/Off and Recast-now controls
        self.lbl_buffitems = ttk.Label(self.root, text="buff items: —", style="D.TLabel")
        self.lbl_buffitems.pack(fill="x", padx=12)
        bif = tk.Frame(self.root, bg=BG); bif.pack(fill="x", padx=12, pady=(2, 4))
        tk.Button(bif, text="Recast now", bd=0, relief="flat", bg="#2a2c36", fg=FG,
                  font=("Segoe UI", 9), cursor="hand2", command=self._buffitems_now).pack(side="left", padx=3)
        tk.Button(bif, text="On/Off", bd=0, relief="flat", bg="#2a2c36", fg=FG,
                  font=("Segoe UI", 9), cursor="hand2", command=self._buffitems_toggle).pack(side="left", padx=3)

        # live NAMED radar (double-click to target/pickup) + buffs, straight from the shared frame
        rf = tk.Frame(self.root, bg=BG); rf.pack(fill="both", expand=True, padx=12, pady=(6, 0))
        self.radar = RadarView(rf, self.brain)
        ttk.Label(self.root, text="dbl-click: monster/player = target, item = walk & pickup",
                  style="D.TLabel", font=("Segoe UI", 8)).pack(anchor="w", padx=12)
        ttk.Label(self.root, text="buffs", style="D.TLabel").pack(anchor="w", padx=12, pady=(4, 0))
        self.buff_box = tk.Text(self.root, height=3, bg="#16171d", fg=FG, relief="flat",
                                font=("Consolas", 8)); self.buff_box.pack(fill="x", padx=12)
        self.buff_box.configure(state="disabled")
        self._slow = 0                 # throttle counter: buffs/pet are read ~1/s, not every tick

        btnf = tk.Frame(self.root, bg=BG); btnf.pack(fill="x", padx=12, pady=12)
        self.btn = tk.Button(btnf, text="START", width=12, bd=0, relief="flat",
                             bg=OK, fg="#10121a", font=("Segoe UI", 11, "bold"),
                             cursor="hand2", command=self._toggle)
        self.btn.pack(side="left")
        self.btn_settings = tk.Button(btnf, text="Settings", width=10, bd=0, relief="flat",
                                      bg="#2a2c36", fg=FG, font=("Segoe UI", 10),
                                      cursor="hand2", command=self._open_settings)
        self.btn_settings.pack(side="left", padx=8)
        self.btn_center = tk.Button(btnf, text="Set Center", width=11, bd=0, relief="flat",
                                    bg="#2a2c36", fg=FG, font=("Segoe UI", 10),
                                    cursor="hand2", command=self._set_center)
        self.btn_center.pack(side="left")

        # Manual summon pokes: issue the pet command straight to the frame, so they work by hand
        # even while the summon subsystem (Settings ▸ Summons) is OFF -- useful for tuning ids.
        sbtn = tk.Frame(self.root, bg=BG); sbtn.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Label(sbtn, text="summon", width=7, style="D.TLabel").pack(side="left")
        for label, fn in (("Attack", self._pet_attack), ("Stop", self._pet_stop),
                          ("Follow", self._pet_follow), ("Come", self._pet_come),
                          ("Resummon", self._pet_resummon), ("Dismiss", self._pet_dismiss)):
            tk.Button(sbtn, text=label, bd=0, relief="flat", bg="#2a2c36", fg=FG,
                      font=("Segoe UI", 9), cursor="hand2",
                      command=fn).pack(side="left", padx=3)

        self.log = tk.Text(self.root, height=6, bg="#16171d", fg=DIM, relief="flat",
                           font=("Consolas", 9)); self.log.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.log.configure(state="disabled")

    def _open_settings(self):
        SettingsWindow(self.root, self.brain, self._logline)

    def _set_center(self):
        """Set the radius-mode farm CENTER to the character's current position. The center is
        otherwise captured automatically on START; this lets you re-anchor it after moving to a
        new spot without stopping the bot (only matters when 'farm range' > 0)."""
        r = self.brain.frame.read_radar()
        if r is None or not (r.x or r.y):
            self._logline("center: no position yet (is the client in-world?)")
            return
        self.brain._anchor = (int(r.x), int(r.y))
        self._logline(f"farm center set at {int(r.x)},{int(r.y)}")

    # --- manual summon pokes (bypass the controller's gating; act right now) ---
    def _pet_attack(self):
        self.brain.frame.pet_attack(); self._logline("summon: attack (manual)")

    def _pet_stop(self):
        self.brain.frame.pet_stop(); self._logline("summon: stop (manual)")

    def _pet_follow(self):
        self.brain.frame.pet_follow(); self._logline("summon: follow/stay toggle (manual)")

    def _pet_come(self):
        self.brain.frame.pet_goto(); self._logline("summon: come to me (manual)")

    def _pet_dismiss(self):
        self.brain.frame.pet_unsummon(); self._logline("summon: dismiss (manual)")

    def _pet_resummon(self):
        """Cast the configured summon skill by hand. Needs a summon skill id set in the Summons tab,
        since resummon is a PLAYER cast (RequestMagicSkillUse), not a pet action."""
        sc = getattr(self.brain.cfg, "summon_cfg", None)
        sid = sc.summon_skill_id if sc else 0
        if not sid:
            self._logline("summon: set a 'summon skill id' in Settings ▸ Summons first")
            return
        self.brain.frame.use_skill(sid); self._logline(f"summon: resummon #{sid} (manual)")

    def _buffitems_now(self):
        """Reset every buff item's timer so it re-casts on the next tick (does NOT re-enable a
        disabled one -- turn it On first)."""
        for it in self.brain.cfg.buff_items:
            it._next = 0.0
        self._logline("buff items: recast now")

    def _buffitems_toggle(self):
        """Flip all buff items On/Off together. A disabled item is never used, but its timer keeps
        counting so re-enabling doesn't fire a burst."""
        items = self.brain.cfg.buff_items
        if not items:
            self._logline("buff items: none configured (Settings ▸ Loot & Potions)")
            return
        on = not all(it.enabled for it in items)   # any off -> turn all on; all on -> turn all off
        for it in items:
            it.enabled = on
        self._logline("buff items: " + ("ON" if on else "OFF"))

    def _toggle(self):
        self.brain.cfg.enabled = not self.brain.cfg.enabled
        self._logline(f"farm {'STARTED' if self.brain.cfg.enabled else 'STOPPED'}")

    def _logline(self, msg):
        self.log.configure(state="normal"); self.log.insert("end", msg + "\n"); self.log.see("end"); self.log.configure(state="disabled")

    def _settext(self, box, text):
        box.configure(state="normal"); box.delete("1.0", "end"); box.insert("end", text)
        box.configure(state="disabled")

    def _bar(self, key, cur, mx):
        cv, lb, col = self.bars[key]
        cv.delete("all")
        w = cv.winfo_width() or 1
        cv.create_rectangle(0, 0, int(w * (cur / mx if mx else 0)), 14, fill=col, outline="")
        lb.configure(text=f"{cur}/{mx}" if mx else "-")

    def _refresh(self):
        try:
            s = self.brain.frame.read()
            self.lbl_char.configure(text=f"{s.char_name or '?'}  lv {s.level}")
            self._bar("HP", s.cur_hp, s.max_hp); self._bar("MP", s.cur_mp, s.max_mp); self._bar("CP", s.cur_cp, s.max_cp)
            if s.has_target:
                self.lbl_target.configure(text=f"target: {s.target_name or s.target_npc_id}  {s.target_cur_hp}/{s.target_max_hp}"
                                               f"  {'hostile' if s.target_hostile else 'neutral'}")
            else:
                self.lbl_target.configure(text="target: —")
            self.lbl_kills.configure(text=f"kills: {self.brain.kills}   state: {self.brain.state}")
            r = self.brain.frame.read_radar()
            if r is not None:
                txt = f"pos: {r.x}, {r.y}"
                if self.brain._anchor:
                    ax, ay = self.brain._anchor
                    d = ((r.x - ax) ** 2 + (r.y - ay) ** 2) ** 0.5
                    txt += f"   center {ax},{ay}  ({d:.0f} / {self.brain.cfg.farm_range})"
                self.lbl_pos.configure(text=txt)
                self.radar.refresh(r)          # the embedded named radar lists
            # buffs + pet: ~once a second (each is a full-frame signature scan until located)
            self._slow = (self._slow + 1) % 5
            if self._slow == 0:
                buffs = self.brain.frame.read_buffs()
                if buffs is None:
                    btxt = "(waiting -- recast a buff to populate)"
                elif not buffs:
                    btxt = "(none)"
                else:
                    btxt = "   ".join(f"{b.skill_id}:{_fmt_dur(b.seconds)}" for b in buffs)
                self._settext(self.buff_box, btxt)
                pet = self.brain.frame.read_pet()
                if pet:
                    line = (f"pet: npc {pet['npc_id']} lv{pet['level']}   "
                            f"hp {pet['cur_hp']}/{pet['max_hp']}   "
                            f"mp {pet['cur_mp']}/{pet['max_mp']}")
                    # summon's own buffs, with time left (minutes) -- from pet_effects (PartySpelled)
                    eff = pet.get("effects") or []
                    if eff:
                        line += "   buffs: " + " ".join(f"{b.skill_id}:{_fmt_dur(b.seconds)}" for b in eff)
                    self.lbl_pet.configure(text=line)
                else:
                    self.lbl_pet.configure(text="pet: —")
                # buff-item recast countdown (next use), or 'off'/'due'
                items = self.brain.cfg.buff_items
                if items:
                    now = time.monotonic()
                    parts = []
                    for it in items:
                        if not it.enabled:
                            parts.append(f"{it.id}: off")
                        else:
                            left = it._next - now
                            parts.append(f"{it.id}: {'due' if left <= 0 else _fmt_dur(int(left))}")
                    self.lbl_buffitems.configure(text="buff items: " + "   ".join(parts))
                else:
                    self.lbl_buffitems.configure(text="buff items: —")
            self.lbl_state.configure(text=self.brain.state, foreground=OK if self.brain.cfg.enabled else DIM)
            self.btn.configure(text="STOP" if self.brain.cfg.enabled else "START",
                               bg=BAD if self.brain.cfg.enabled else OK)
        except Exception as e:
            self.lbl_target.configure(text=f"frame error: {e}")
        self.root.after(200, self._refresh)

    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.mainloop()

    def _close(self):
        self.brain.cfg.enabled = False
        self.brain.running = False
        self.root.destroy()


class SettingsWindow:
    """A live editor for the farm config: change behaviour on the fly, Save to farm.yaml."""

    def __init__(self, parent, brain: FarmBrain, log):
        self.brain = brain
        self.cfg = brain.cfg
        self.log = log
        self.win = tk.Toplevel(parent)
        self.win.title("Project Helper — settings")
        self.win.configure(bg=BG)
        self.win.geometry("540x660")
        self.win.minsize(460, 420)
        self.vars = {}
        self._build()

    def _row(self, parent, label, key, value, help="", width=18):
        """A labelled entry with an optional dim help line under it, so every knob explains
        itself (#18) instead of being a bare name in a long list."""
        block = tk.Frame(parent, bg=BG); block.pack(fill="x", pady=(4, 0))
        line = tk.Frame(block, bg=BG); line.pack(fill="x")
        ttk.Label(line, text=label, width=20, anchor="w", style="D.TLabel").pack(side="left")
        v = tk.StringVar(value=str(value))
        tk.Entry(line, textvariable=v, width=width, bg="#2a2c36", fg=FG,
                 insertbackground=FG, relief="flat").pack(side="left", fill="x", expand=True)
        if help:
            tk.Label(block, text=help, bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="w",
                     justify="left", wraplength=470).pack(fill="x", padx=(6, 0))
        self.vars[key] = v

    def _check(self, parent, label, key, value, help=""):
        v = tk.BooleanVar(value=bool(value))
        tk.Checkbutton(parent, text=label, variable=v, bg=BG, fg=FG, selectcolor="#2a2c36",
                       activebackground=BG, activeforeground=FG, relief="flat",
                       highlightthickness=0).pack(anchor="w")
        if help:
            tk.Label(parent, text=help, bg=BG, fg=DIM, font=("Segoe UI", 8), anchor="w",
                     justify="left", wraplength=470).pack(fill="x", padx=(22, 0))
        self.vars[key] = v

    def _head(self, parent, text):
        ttk.Label(parent, text=text, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(10, 2))

    def _scroll_page(self, nb, title):
        """Add a tab to the notebook whose content scrolls, and return the inner frame to pack into.
        Tabs keep each group short instead of one long chaotic scroll (#18)."""
        outer = tk.Frame(nb, bg=BG)
        nb.add(outer, text=title)
        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        inner = tk.Frame(canvas, bg=BG)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        wid = canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(wid, width=e.width))
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True, padx=(12, 0))
        sb.pack(side="right", fill="y")

        def _wheel(e):
            canvas.yview_scroll(int(-e.delta / 120), "units")
        canvas.bind("<Enter>", lambda e: canvas.bind_all("<MouseWheel>", _wheel))
        canvas.bind("<Leave>", lambda e: canvas.unbind_all("<MouseWheel>"))
        return inner

    def _build(self):
        c = self.cfg

        # Buttons + status pinned to the BOTTOM so they're always reachable no matter how many
        # fields there are (this is what was scrolling off the screen before).
        bar = tk.Frame(self.win, bg=BG); bar.pack(side="bottom", fill="x", padx=14, pady=(6, 10))
        tk.Button(bar, text="Apply", width=10, bd=0, bg=ACC, fg="#10121a",
                  font=("Segoe UI", 10, "bold"), cursor="hand2",
                  command=self._apply).pack(side="left")
        tk.Button(bar, text="Save to file", width=12, bd=0, bg=OK, fg="#10121a",
                  font=("Segoe UI", 10, "bold"), cursor="hand2",
                  command=self._save).pack(side="left", padx=8)
        tk.Button(bar, text="Close", width=8, bd=0, bg="#2a2c36", fg=FG,
                  cursor="hand2", command=self.win.destroy).pack(side="right")
        self.status = ttk.Label(self.win, text="", style="D.TLabel")
        self.status.pack(side="bottom", fill="x", padx=14)

        # Tabbed content, so the long list isn't one chaotic scroll (#18). Dark-styled notebook.
        style = ttk.Style()
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background="#2a2c36", foreground=FG,
                        padding=(12, 5), borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", ACC)],
                  foreground=[("selected", "#10121a")])
        nb = ttk.Notebook(self.win)
        nb.pack(side="top", fill="both", expand=True, padx=8, pady=(8, 0))

        f = self._scroll_page(nb, "Mode")
        self._head(f, "Mode")
        # Checked = mage (cast only). Stored INVERTED into use_melee so the label reads naturally.
        self._check(f, "mage — cast only, never melee", "mage_mode", not c.use_melee,
                    help="cast attack skills from range; unchecked = walk in and swing the weapon")
        self._check(f, "pick up drops / herbs / event items", "loot", c.loot)
        self._check(f, "only attack hostile (aggressive) monsters", "attack_only_hostile",
                    c.attack_only_hostile)
        self._check(f, "avoid raid & grand bosses", "avoid_raidbosses", c.avoid_raidbosses,
                    help="never attack npc ids listed in raidbosses.txt")
        self._check(f, "avoid treasure chests", "avoid_chests", c.avoid_chests,
                    help="never attack npc ids listed in chests.txt")

        f = self._scroll_page(nb, "Skills")
        self._head(f, "Attack / debuff / buff skills")
        self._row(f, "attack", "attack_keys", _keys_field_text(c.attack_keys),
                  help="rotated while fighting. token = #skillId or F1-F12, then :cooldown, then "
                       ":finisherHP% (a finisher only fires when target HP <= that %). "
                       "e.g. #1177:1, #1169:1:30")
        self._row(f, "debuff", "debuff_keys", _keys_field_text(c.debuff_keys),
                  help="cast once each on every newly-targeted monster")
        self._row(f, "buff", "buff_keys", _buff_field_text(c.buff_keys),
                  help="#skillId:target  -- target 0=self, 1=summon. A #skillId SELF buff is buff-"
                       "AWARE (recast only when missing/expiring); summon buffs & F-key buffs use a "
                       "timer. e.g. #1068:0, #1040:0, #1252:1")

        self._head(f, "Low-HP casts   (fire when YOUR HP is low: heals, drains, panic nukes)")
        self._row(f, "low-HP casts", "heal_keys", _heal_field_text(c.heal_keys),
                  help="#id:cooldown:target:hp%  — fires when your HP <= hp%. target 0=self (heal), "
                       "1=enemy (nuke/DRAIN it to kill fast & lifesteal), 2=none. List order = "
                       "priority. e.g. #1172:1:1:35 (drain at 35%), #1015:1:0:20 (heal at 20%)")
        self._check(f, "default heal target = self", "heal_self", c.heal_self,
                    help="used only by a heal entry that doesn't set its own target field")
        self._row(f, "default heal at HP%", "heal_at", c.heal_at,
                  help="HP trigger for a heal entry that omits its own %")
        self._row(f, "rest heal (after fight)", "rest_heals", _heal_field_text(c.rest_heals),
                  help="heals cast only when IDLE (between fights) to top up before the next mob. "
                       "target 0=self, 2=none. e.g. #1015:1:0:90 (heal up to 90% when not fighting)")

        f = self._scroll_page(nb, "Targeting")
        self._head(f, "Targeting & range   (game units)")
        self._row(f, "farm range (0=off)", "farm_range", c.farm_range,
                  help="only fight monsters within this distance of the center (Set Center / START); "
                       "0 = roam anywhere")
        self._row(f, "recenter after idle s", "recenter_seconds", c.recenter_seconds,
                  help="radius mode: after the area's clear this long, walk back to the center")
        self._row(f, "max target range", "max_range", c.max_range,
                  help="ignore any monster farther than this")
        self._row(f, "monster-on-me range", "add_range", c.add_range,
                  help="a live monster this close counts as attacking you -> triggers defend")
        self._row(f, "approach range (0=auto)", "approach", c.approach,
                  help="caster: walk toward the target until within this range before casting; "
                       "0 = auto (~900). Prevents standing out of range / abandoning a mob you're closing on")
        self._row(f, "max floor height (0=off)", "max_z_diff", c.max_z_diff,
                  help="reject mobs more than this many units above/below you (catacombs); ~150/floor")
        self._row(f, "give up target s", "stuck_seconds", c.stuck_seconds,
                  help="abandon a monster you can't damage AND can't get closer to, while standing "
                       "still, for this long (covers 'cannot see target' / blocked path)")

        f = self._scroll_page(nb, "Combat")
        self._head(f, "Combat pacing")
        self._row(f, "attack period s", "attack_key_period", c.attack_key_period,
                  help="min seconds between attack-skill casts (your skills' reuse)")
        self._row(f, "skill floor s", "min_skill_period", c.min_skill_period,
                  help="HARD floor between casts; 1.0 is safe for this client. Lower = faster but too "
                       "low can crash L2.exe -- tune down cautiously")
        self._row(f, "in-combat hold s", "combat_hold", c.combat_hold,
                  help="stay 'in combat' this long after the last hit taken (gates buffing)")
        self._row(f, "min MP to buff", "buff_min_mp", c.buff_min_mp,
                  help="don't start (re)buffing below this MP")
        self._row(f, "rebuff when < s left", "buff_refresh_at", c.buff_refresh_at,
                  help="buff-aware: recast a #skillId buff when its remaining time drops below this")
        self._row(f, "F-key buff timer s", "buff_interval", c.buff_interval,
                  help="fallback for F-key buffs (no visible id): re-cast the whole set this often")
        self._row(f, "cast pause s", "buff_cast_time", c.buff_cast_time,
                  help="wait this long after each buff/heal cast")

        f = self._scroll_page(nb, "Loot & Potions")
        self._head(f, "Loot")
        self._row(f, "loot range", "loot_range", c.loot_range,
                  help="pick up items within this distance. MUST be >= your kill distance — a "
                       "caster's drop lands a full cast-range away")
        self._row(f, "tries per drop", "loot_item_tries", c.loot_item_tries,
                  help="pickup attempts before skipping a stuck / not-yours drop")
        self._row(f, "wait for drop s", "loot_grace", c.loot_grace,
                  help="after a kill, keep waiting to loot this long even if no drop shows yet "
                       "(the drop packet lags the death) -- stops it leaving herbs")

        self._head(f, "Potions   (id, at%  —  id 0 = off)")
        self._row(f, "HP potion", "hp_potion", f"{c.hp_potion_id}, {c.hp_potion_at}",
                  help="use when HP below at%")
        self._row(f, "MP potion", "mp_potion", f"{c.mp_potion_id}, {c.mp_potion_at}",
                  help="use when MP below at%")
        self._row(f, "CP potion", "cp_potion", f"{c.cp_potion_id}, {c.cp_potion_at}",
                  help="use when CP below at%")
        self._row(f, "buff items (id:seconds)", "buff_items", _buff_items_text(c.buff_items),
                  help="consumables used on a timer -- e.g. a 60-min buff that hits you AND the "
                       "summon. item id : interval seconds (set a bit UNDER the real duration so it "
                       "never lapses). e.g. 6577:3300  = use item 6577 every 55 min")

        f = self._scroll_page(nb, "Advanced")
        self._head(f, "Advanced")
        self._row(f, "never-attack ids", "exclude_npc_ids",
                  ", ".join(str(i) for i in c.exclude_npc_ids),
                  help="comma/space list of npc ids to never attack")
        self._row(f, "tick s", "tick", c.tick,
                  help="decision interval; lower = snappier but more CPU")
        self._row(f, "jitter", "jitter", c.jitter,
                  help="randomize wait times by ±this fraction to look human (0.2 = ±20%)")

        # --- Summons: a SEPARATE subsystem, off unless enabled -----------------------
        f = self._scroll_page(nb, "Summons")
        sc = getattr(c, "summon_cfg", None) or SummonConfig()
        self._head(f, "Summon / servitor   (separate subsystem — off unless enabled)")
        self._check(f, "enable summon control", "su_enabled", sc.enabled,
                    help="tank with the summon, keep it healed/buffed, resummon if it dies. "
                         "Summon skills are RequestActionUse ACTION ids from your server, not skill ids")
        self._row(f, "summon skill id (#id)", "su_summon_id", str(sc.summon_skill_id),
                  help="the PLAYER skill that summons the servitor — used to auto-resummon; 0 = off")
        self._check(f, "auto-resummon when it dies", "su_resummon", sc.resummon)
        self._check(f, "send summon to attack my target", "su_attack", sc.attack,
                    help="the summon tanks the monster you're fighting")
        self._row(f, "re-send attack every s", "su_attack_period", sc.attack_period,
                  help="re-issue the attack order this often so it picks up the next mob")
        self._check(f, "follow the summon (don't approach mobs)", "follow_summon", c.follow_summon,
                    help="SUMMONER: trail the summon instead of walking onto the monster. Walking "
                         "onto the mob is what makes it aggro YOU -- following keeps the summon "
                         "between you and the fight. Turn this ON for a hands-off summoner.")
        self._row(f, "follow distance", "follow_distance", c.follow_distance,
                  help="stay within this many units of the summon. Raise it if mobs still aggro you "
                       "(you hang back further); lower it if you fall out of heal/recharge range.")
        self._row(f, "engage range (summoner)", "follow_engage_range", c.follow_engage_range,
                  help="don't let the summon run to mobs farther than this from you -- else it kills "
                       "them before your slower body arrives and you chase forever. When nothing's in "
                       "range you walk toward the nearest mob. 0 = no cap. Try ~1200.")
        self._row(f, "summon heal skill (#id)", "su_heal_id", str(sc.heal_skill_id),
                  help="a PLAYER heal that auto-targets the summon on this server (no target needed); "
                       "0 = off")
        self._row(f, "heal summon at HP%", "su_heal_at", sc.heal_at,
                  help="cast the summon heal when its HP drops below this")
        self._row(f, "summon heal cooldown s", "su_heal_cd", sc.heal_cooldown)
        self._row(f, "master recharge (action id)", "su_recharge_id", str(sc.recharge_action_id),
                  help="the SERVITOR skill that refills YOUR MP (RequestActionUse action id, "
                       "1000-range). The summon casts it when your MP is low; 0 = off")
        self._row(f, "recharge me at MP%", "su_recharge_at", sc.recharge_at,
                  help="have the summon cast master recharge when YOUR MP drops below this")
        self._row(f, "recharge cooldown s", "su_recharge_cd", sc.recharge_cooldown)
        self._row(f, "summon buffs (#id:cd:target)", "su_buffs", _pet_field_text(sc.buffs),
                  help="PLAYER buff skills, id:cooldownSeconds:target. target 0 (or omitted) = auto-"
                       "applies to the summon with no targeting (like the heal); target 1 = select the "
                       "summon FIRST, then cast (for buffs that need a target, e.g. Might). Timers "
                       "restart on resummon. e.g. 1268:1200, 1040:1200:1")
        self._row(f, "summon skills (action:cd)", "su_skills", _pet_field_text(sc.skills),
                  help="SERVITOR's own offensive skills, fired while fighting. RequestActionUse "
                       "ACTION ids (1000-range), not skill ids. e.g. 16:8")
        self._row(f, "command period s", "su_period", sc.period,
                  help="minimum seconds between any two summon commands (shared command channel)")
        self._row(f, "give up (summon) s", "summon_stuck_seconds", c.summon_stuck_seconds,
                  help="SUMMONER give-up: abandon a mob when the summon is neither MOVING nor "
                       "damaging it (its HP dropping) for this long -- i.e. frozen, can't reach/hurt "
                       "it. Safe to keep short (~8s): a real summon resets it by moving or landing "
                       "hits, so only a genuinely stuck one trips it.")

    def _apply(self) -> bool:
        c = self.cfg
        try:
            c.use_melee = not self.vars["mage_mode"].get()   # checkbox is "mage (cast only)"
            c.loot = self.vars["loot"].get()
            c.attack_only_hostile = self.vars["attack_only_hostile"].get()
            c.avoid_raidbosses = self.vars["avoid_raidbosses"].get()
            c.avoid_chests = self.vars["avoid_chests"].get()
            c.heal_self = self.vars["heal_self"].get()
            c.exclude_npc_ids = [int(x) for x in
                                 self.vars["exclude_npc_ids"].get().replace(",", " ").split()]
            # skills
            c.attack_keys = _parse_keys_field(self.vars["attack_keys"].get(), 0.0)
            c.debuff_keys = _parse_keys_field(self.vars["debuff_keys"].get(), 0.0)
            c.buff_keys = _parse_buff_field(self.vars["buff_keys"].get(), c.buff_interval)
            c.heal_at = float(self.vars["heal_at"].get())
            dflt_at = _frac(c.heal_at)
            c.heal_keys = _parse_heal_field(self.vars["heal_keys"].get(), 3.0,
                                            0 if c.heal_self else 1, dflt_at)
            c.rest_heals = _parse_heal_field(self.vars["rest_heals"].get(), 3.0, 0, dflt_at)
            # targeting & range
            c.farm_range = int(float(self.vars["farm_range"].get()))
            c.recenter_seconds = float(self.vars["recenter_seconds"].get())
            c.max_range = int(float(self.vars["max_range"].get()))
            c.add_range = int(float(self.vars["add_range"].get()))
            c.approach = int(float(self.vars["approach"].get()))
            c.max_z_diff = int(float(self.vars["max_z_diff"].get()))
            c.stuck_seconds = float(self.vars["stuck_seconds"].get())
            # combat pacing
            c.attack_key_period = float(self.vars["attack_key_period"].get())
            c.min_skill_period = float(self.vars["min_skill_period"].get())
            c.combat_hold = float(self.vars["combat_hold"].get())
            c.buff_min_mp = float(self.vars["buff_min_mp"].get())
            c.buff_interval = float(self.vars["buff_interval"].get())
            c.buff_refresh_at = float(self.vars["buff_refresh_at"].get())
            c.buff_cast_time = float(self.vars["buff_cast_time"].get())
            # loot
            c.loot_range = int(float(self.vars["loot_range"].get()))
            c.loot_item_tries = int(float(self.vars["loot_item_tries"].get()))
            c.loot_grace = float(self.vars["loot_grace"].get())
            # advanced
            c.tick = float(self.vars["tick"].get())
            c.jitter = float(self.vars["jitter"].get())
            for name in ("hp_potion", "mp_potion", "cp_potion"):
                pid, at = (self.vars[name].get().split(",") + ["0"])[:2]
                setattr(c, f"{name}_id", int(float(pid.strip() or 0)))
                setattr(c, f"{name}_at", float(at.strip() or 0))
            if "buff_items" in self.vars:
                # Preserve each item's running timer across an Apply so tweaking OTHER settings
                # doesn't reset it and burn the consumable. Only an id/interval change restarts it.
                new = _parse_buff_items(self.vars["buff_items"].get())
                old = {b.id: b for b in c.buff_items}
                for b in new:
                    prev = old.get(b.id)
                    if prev is not None:
                        b.enabled = prev.enabled            # keep the panel On/Off state
                        if prev.interval == b.interval:
                            b._next = prev._next            # and the running timer if unchanged
                c.buff_items = new
            # summons — mutate the EXISTING SummonConfig in place (the live controller holds a
            # reference to this same object), so Apply takes effect without a restart.
            sc = getattr(c, "summon_cfg", None)
            if sc is not None and "su_enabled" in self.vars:
                sc.enabled = self.vars["su_enabled"].get()
                sc.summon_skill_id = int(float(self.vars["su_summon_id"].get() or 0))
                sc.resummon = self.vars["su_resummon"].get()
                sc.attack = self.vars["su_attack"].get()
                sc.attack_period = float(self.vars["su_attack_period"].get())
                sc.heal_skill_id = int(float(self.vars["su_heal_id"].get() or 0))
                sc.heal_at = _frac(self.vars["su_heal_at"].get())
                sc.heal_cooldown = float(self.vars["su_heal_cd"].get())
                sc.recharge_action_id = int(float(self.vars["su_recharge_id"].get() or 0))
                sc.recharge_at = _frac(self.vars["su_recharge_at"].get())
                sc.recharge_cooldown = float(self.vars["su_recharge_cd"].get())
                sc.period = float(self.vars["su_period"].get())
                sc.buffs = _parse_pet_skills(self.vars["su_buffs"].get())
                sc.skills = _parse_pet_skills(self.vars["su_skills"].get())
                # summoner give-up + follow live on the FarmConfig (the brain reads them), not sc
                if "summon_stuck_seconds" in self.vars:
                    c.summon_stuck_seconds = float(self.vars["summon_stuck_seconds"].get())
                if "follow_summon" in self.vars:
                    c.follow_summon = self.vars["follow_summon"].get()
                    c.follow_distance = int(float(self.vars["follow_distance"].get() or 0))
                    c.follow_engage_range = int(float(self.vars["follow_engage_range"].get() or 0))
        except Exception as e:
            self.status.configure(text=f"error: {e}", foreground=BAD)
            return False
        c.normalize()   # accept "50" as 50% etc.
        self.status.configure(text="applied to the running bot", foreground=OK)
        self.log("settings applied")
        return True

    def _save(self):
        if not self._apply():
            return
        try:
            save_config(self.cfg)
        except Exception as e:
            self.status.configure(text=f"save failed: {e}", foreground=BAD)
            return
        self.status.configure(text=f"saved to {CFG_PATH.name}", foreground=OK)
        self.log(f"settings saved to {CFG_PATH.name}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--create", action="store_true",
                    help="create + hold the shared section ourselves (MythicLand: no CEF host)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    try:
        real = open_frame(create=args.create)
    except Exception as e:
        print(f"cannot open the shared frame: {e}")
        return 1
    frame = DryFrame(real) if args.dry else real
    cfg = load_config()
    brain = FarmBrain(frame, cfg)
    # Attach the SEPARATE summon controller. The brain only ever calls brain.summon.maybe_act();
    # it stays None-safe, so this is the sole wiring needed. Off unless summon.enabled in farm.yaml.
    brain.summon = SummonController(frame, cfg.summon_cfg,
                                    log=logging.getLogger("l2bot.summon").info,
                                    debug=logging.getLogger("l2bot.summon").debug)

    if args.headless:
        cfg.enabled = True
        brain.run()
        return 0

    threading.Thread(target=brain.run, daemon=True).start()
    Panel(brain).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
