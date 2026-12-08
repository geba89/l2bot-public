"""Tkinter control window.

Runs on the main thread and polls :class:`Runtime` every ``REFRESH_MS``. It
never blocks on the proxy and never touches a socket -- anything that sends a
packet is handed to the proxy's event loop via ``Runtime.submit``.

Layout:

    status line ....... link state, character, HP/MP/CP, position, target
    controls .......... start/stop, set home, radius
    left pane ......... what the bot can see right now (monsters, loot)
    right pane ........ live settings
    log ............... tail of the proxy log
"""

from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import yaml

from .brain import SkillSpec
from .runtime import Runtime

REFRESH_MS = 250

BG = "#1e1f26"
FG = "#d8dae3"
DIM = "#8a8fa3"
ACCENT = "#5aa9e6"
OK = "#5fd07a"
WARN = "#e6b35a"
BAD = "#e05a5a"


class ControlWindow:
    def __init__(self, runtime: Runtime, config_path: Path) -> None:
        self.rt = runtime
        self.config_path = config_path
        self.root = tk.Tk()
        self.root.title("l2bot")
        self.root.geometry("980x680")
        self.root.minsize(860, 600)
        self.root.configure(bg=BG)
        self._log_len = 0

        self._style()
        self._build()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(REFRESH_MS, self._refresh)

    # --- construction ---------------------------------------------------

    def _style(self) -> None:
        s = ttk.Style()
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", background=BG, foreground=FG, fieldbackground="#2a2c36")
        s.configure("TFrame", background=BG)
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("Dim.TLabel", foreground=DIM)
        s.configure("Head.TLabel", font=("Segoe UI", 10, "bold"))
        s.configure("TLabelframe", background=BG, foreground=DIM)
        s.configure("TLabelframe.Label", background=BG, foreground=DIM)
        s.configure("TButton", padding=6)
        s.configure("TEntry", foreground=FG)
        s.configure("Treeview", background="#242630", fieldbackground="#242630", foreground=FG, rowheight=20)
        s.configure("Treeview.Heading", background="#2f313d", foreground=DIM)
        s.map("Treeview", background=[("selected", "#3a5a7a")])

    def _build(self) -> None:
        root = self.root
        outer = ttk.Frame(root, padding=10)
        outer.pack(fill="both", expand=True)

        # --- status ------------------------------------------------------
        status = ttk.Frame(outer)
        status.pack(fill="x")

        self.lbl_link = ttk.Label(status, text="● starting", style="Head.TLabel")
        self.lbl_link.pack(side="left")
        self.lbl_char = ttk.Label(status, text="", style="Dim.TLabel")
        self.lbl_char.pack(side="left", padx=14)
        self.lbl_state = ttk.Label(status, text="", style="Head.TLabel")
        self.lbl_state.pack(side="right")

        bars = ttk.Frame(outer)
        bars.pack(fill="x", pady=(8, 4))
        self.bars = {}
        for i, (key, colour) in enumerate((("HP", BAD), ("MP", ACCENT), ("CP", OK))):
            ttk.Label(bars, text=key, width=3, style="Dim.TLabel").grid(row=i, column=0, sticky="w")
            canvas = tk.Canvas(bars, height=14, bg="#2a2c36", highlightthickness=0)
            canvas.grid(row=i, column=1, sticky="ew", padx=6, pady=1)
            lbl = ttk.Label(bars, text="-", width=14, style="Dim.TLabel")
            lbl.grid(row=i, column=2, sticky="e")
            self.bars[key] = (canvas, lbl, colour)
        bars.columnconfigure(1, weight=1)

        self.lbl_pos = ttk.Label(outer, text="position unknown", style="Dim.TLabel")
        self.lbl_pos.pack(fill="x", pady=(2, 8))

        # --- controls ----------------------------------------------------
        ctrl = ttk.Frame(outer)
        ctrl.pack(fill="x", pady=(0, 10))

        self.btn_toggle = tk.Button(
            ctrl, text="START", width=12, relief="flat", bd=0,
            bg=OK, fg="#10121a", activebackground=OK,
            font=("Segoe UI", 10, "bold"), cursor="hand2",
            command=self._toggle,
        )
        self.btn_toggle.pack(side="left")

        ttk.Button(ctrl, text="Set Home Here", command=self._set_home).pack(side="left", padx=6)

        ttk.Label(ctrl, text="radius", style="Dim.TLabel").pack(side="left", padx=(10, 3))
        self.var_radius = tk.StringVar(value=str(self.rt.bot.radius))
        ttk.Entry(ctrl, textvariable=self.var_radius, width=7).pack(side="left")

        self.lbl_home = ttk.Label(ctrl, text="home not set", style="Dim.TLabel")
        self.lbl_home.pack(side="left", padx=12)

        ttk.Button(ctrl, text="Save config", command=self._save).pack(side="right")
        ttk.Button(ctrl, text="Apply settings", command=self._apply).pack(side="right", padx=6)

        # --- middle: what it sees | settings ------------------------------
        middle = ttk.Frame(outer)
        middle.pack(fill="both", expand=True)

        seen = ttk.Labelframe(middle, text=" nearby ", padding=6)
        seen.pack(side="left", fill="both", expand=True)

        self.tree = ttk.Treeview(
            seen, columns=("kind", "id", "name", "dist", "hp"), show="headings", height=12
        )
        for col, head, w in (
            ("kind", "type", 60), ("id", "npc/item id", 90),
            ("name", "name", 130), ("dist", "dist", 60), ("hp", "hp", 60),
        ):
            self.tree.heading(col, text=head)
            self.tree.column(col, width=w, anchor="w")
        self.tree.pack(fill="both", expand=True)

        settings = ttk.Labelframe(middle, text=" settings ", padding=8)
        settings.pack(side="left", fill="y", padx=(10, 0))
        self._build_settings(settings)

        # --- log ----------------------------------------------------------
        logframe = ttk.Labelframe(outer, text=" log ", padding=4)
        logframe.pack(fill="both", expand=True, pady=(10, 0))
        self.txt_log = tk.Text(
            logframe, height=8, bg="#16171d", fg=DIM, insertbackground=FG,
            relief="flat", wrap="none", font=("Consolas", 9),
        )
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.configure(state="disabled")

    def _build_settings(self, parent: ttk.Labelframe) -> None:
        bot = self.rt.bot
        self.vars: dict[str, tk.StringVar] = {}

        def row(r: int, label: str, key: str, value, width: int = 10, hint: str = ""):
            ttk.Label(parent, text=label, style="Dim.TLabel").grid(row=r, column=0, sticky="w", pady=2)
            var = tk.StringVar(value=str(value))
            ttk.Entry(parent, textvariable=var, width=width).grid(row=r, column=1, sticky="w", padx=6)
            if hint:
                ttk.Label(parent, text=hint, style="Dim.TLabel").grid(row=r, column=2, sticky="w")
            self.vars[key] = var

        r = 0
        row(r, "kill npc ids", "npc_ids", ",".join(map(str, bot.npc_ids)), 16, "blank = any"); r += 1
        row(r, "target range", "max_target_range", bot.max_target_range); r += 1
        ttk.Separator(parent, orient="horizontal").grid(row=r, column=0, columnspan=3, sticky="ew", pady=6); r += 1

        row(r, "HP potion id", "hp_potion_item_id", bot.hp_potion_item_id); r += 1
        row(r, "  use below %", "hp_potion_at", int(bot.hp_potion_at * 100)); r += 1
        row(r, "MP potion id", "mp_potion_item_id", bot.mp_potion_item_id); r += 1
        row(r, "  use below %", "mp_potion_at", int(bot.mp_potion_at * 100)); r += 1
        row(r, "CP potion id", "cp_potion_item_id", bot.cp_potion_item_id); r += 1
        row(r, "  use below %", "cp_potion_at", int(bot.cp_potion_at * 100)); r += 1
        row(r, "soulshot id", "soulshot_item_id", bot.soulshot_item_id); r += 1
        ttk.Separator(parent, orient="horizontal").grid(row=r, column=0, columnspan=3, sticky="ew", pady=6); r += 1

        row(r, "flee below HP %", "flee_at_hp", int(bot.flee_at_hp * 100)); r += 1
        row(r, "stop if player <", "stop_if_player_within", bot.stop_if_player_within, 10, "0 = off"); r += 1

        self.var_loot = tk.BooleanVar(value=bot.loot)
        ttk.Checkbutton(parent, text="pick up loot", variable=self.var_loot).grid(
            row=r, column=0, columnspan=2, sticky="w", pady=4
        ); r += 1

        ttk.Label(parent, text="skills  (id, cooldown, mp)", style="Dim.TLabel").grid(
            row=r, column=0, columnspan=3, sticky="w", pady=(6, 2)
        ); r += 1
        self.txt_skills = tk.Text(
            parent, width=26, height=6, bg="#2a2c36", fg=FG, insertbackground=FG,
            relief="flat", font=("Consolas", 9),
        )
        self.txt_skills.grid(row=r, column=0, columnspan=3, sticky="ew")
        self.txt_skills.insert(
            "1.0", "\n".join(f"{s.id}, {s.cooldown:g}, {s.mp_cost}" for s in bot.skills)
        )

    # --- actions --------------------------------------------------------

    def _toggle(self) -> None:
        self.rt.bot.enabled = not self.rt.bot.enabled
        self.rt.logs.append(
            f"* farming {'started' if self.rt.bot.enabled else 'stopped'} from control window"
        )

    def _set_home(self) -> None:
        world = self.rt.world
        if world is None or not world.me.position_known:
            messagebox.showwarning(
                "No position yet",
                "The bot does not know where you are.\n\n"
                "Log in through the proxy and move a little, then try again.",
            )
            return
        bot, me = self.rt.bot, world.me
        bot.home_x, bot.home_y, bot.home_z = me.x, me.y, me.z
        bot.home_set = True
        self._apply_radius()
        self.rt.logs.append(f"* home set to ({me.x}, {me.y}, {me.z}) r={bot.radius}")

    def _apply_radius(self) -> None:
        try:
            self.rt.bot.radius = max(100, int(self.var_radius.get()))
        except ValueError:
            self.var_radius.set(str(self.rt.bot.radius))

    def _apply(self) -> None:
        """Push the settings pane into the live BotConfig."""
        bot = self.rt.bot
        self._apply_radius()
        problems: list[str] = []

        def as_int(key: str, default: int) -> int:
            raw = self.vars[key].get().strip()
            try:
                return int(raw) if raw else 0
            except ValueError:
                problems.append(f"{key}: '{raw}' is not a number")
                return default

        def as_pct(key: str, default: float) -> float:
            raw = self.vars[key].get().strip().rstrip("%")
            try:
                v = float(raw) if raw else 0.0
            except ValueError:
                problems.append(f"{key}: '{raw}' is not a number")
                return default
            return min(1.0, max(0.0, v / 100.0))

        ids_raw = self.vars["npc_ids"].get().replace(";", ",")
        npc_ids = []
        for part in ids_raw.split(","):
            part = part.strip()
            if not part:
                continue
            if part.isdigit():
                npc_ids.append(int(part))
            else:
                problems.append(f"npc id '{part}' is not a number")

        bot.npc_ids = npc_ids
        bot.max_target_range = as_int("max_target_range", bot.max_target_range)
        bot.hp_potion_item_id = as_int("hp_potion_item_id", bot.hp_potion_item_id)
        bot.hp_potion_at = as_pct("hp_potion_at", bot.hp_potion_at)
        bot.mp_potion_item_id = as_int("mp_potion_item_id", bot.mp_potion_item_id)
        bot.mp_potion_at = as_pct("mp_potion_at", bot.mp_potion_at)
        bot.cp_potion_item_id = as_int("cp_potion_item_id", bot.cp_potion_item_id)
        bot.cp_potion_at = as_pct("cp_potion_at", bot.cp_potion_at)
        bot.soulshot_item_id = as_int("soulshot_item_id", bot.soulshot_item_id)
        bot.flee_at_hp = as_pct("flee_at_hp", bot.flee_at_hp)
        bot.stop_if_player_within = as_int("stop_if_player_within", bot.stop_if_player_within)
        bot.loot = bool(self.var_loot.get())

        skills: list[SkillSpec] = []
        for lineno, line in enumerate(self.txt_skills.get("1.0", "end").splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.replace(";", ",").split(",")]
            try:
                skills.append(
                    SkillSpec(
                        id=int(parts[0]),
                        cooldown=float(parts[1]) if len(parts) > 1 else 5.0,
                        mp_cost=int(parts[2]) if len(parts) > 2 else 0,
                    )
                )
            except (ValueError, IndexError):
                problems.append(f"skill line {lineno}: '{line}' should be 'id, cooldown, mp'")
        bot.skills = skills

        if problems:
            messagebox.showwarning("Some settings were ignored", "\n".join(problems))
        self.rt.logs.append(f"* settings applied ({len(skills)} skills, {len(npc_ids)} npc filters)")

    def _save(self) -> None:
        """Write the live settings back to config.yaml, preserving the rest."""
        self._apply()
        bot = self.rt.bot
        try:
            with self.config_path.open(encoding="utf-8") as fh:
                doc = yaml.safe_load(fh) or {}
        except OSError as exc:
            messagebox.showerror("Cannot read config", str(exc))
            return

        doc.setdefault("bot", {}).update(
            {
                "radius": bot.radius,
                "npc_ids": bot.npc_ids,
                "max_target_range": bot.max_target_range,
                "hp_potion_item_id": bot.hp_potion_item_id,
                "hp_potion_at": round(bot.hp_potion_at, 3),
                "mp_potion_item_id": bot.mp_potion_item_id,
                "mp_potion_at": round(bot.mp_potion_at, 3),
                "cp_potion_item_id": bot.cp_potion_item_id,
                "cp_potion_at": round(bot.cp_potion_at, 3),
                "soulshot_item_id": bot.soulshot_item_id,
                "flee_at_hp": round(bot.flee_at_hp, 3),
                "stop_if_player_within": bot.stop_if_player_within,
                "loot": bot.loot,
                "skills": [
                    {"id": s.id, "cooldown": s.cooldown, "mp_cost": s.mp_cost}
                    for s in bot.skills
                ],
            }
        )
        try:
            with self.config_path.open("w", encoding="utf-8") as fh:
                yaml.safe_dump(doc, fh, sort_keys=False, allow_unicode=True)
        except OSError as exc:
            messagebox.showerror("Cannot write config", str(exc))
            return
        self.rt.logs.append(f"* saved to {self.config_path}")

    # --- refresh --------------------------------------------------------

    def _refresh(self) -> None:
        try:
            self._paint()
        except Exception as exc:  # never let a paint error kill the window
            self.rt.logs.append(f"! gui refresh: {exc!r}")
        self.root.after(REFRESH_MS, self._refresh)

    def _paint(self) -> None:
        rt = self.rt

        if rt.game_connected:
            self.lbl_link.configure(text="● game link up", foreground=OK)
        elif rt.login_seen:
            self.lbl_link.configure(text="● login seen, waiting for game", foreground=WARN)
        else:
            self.lbl_link.configure(text="● waiting for client", foreground=DIM)

        world = rt.world
        if world is not None:
            me = world.me
            self.lbl_char.configure(
                text=f"{me.name or '?'}   lv {me.level or '?'}" if me.object_id else ""
            )
            self._bar("HP", me.cur_hp, me.max_hp)
            self._bar("MP", me.cur_mp, me.max_mp)
            self._bar("CP", me.cur_cp, me.max_cp)

            target = world.target()
            tgt = f"target: {target.name or target.npc_id or target.object_id}" if target else "target: -"
            pos = f"({me.x}, {me.y}, {me.z})" if me.position_known else "position unknown"
            self.lbl_pos.configure(text=f"{pos}    {tgt}    objects: {len(world.objects)}")
            self._paint_tree(world)
        else:
            self.lbl_char.configure(text="")

        brain = rt.brain
        if brain is not None:
            self.lbl_state.configure(
                text=brain.state.name,
                foreground=OK if rt.bot.enabled else DIM,
            )

        if rt.bot.enabled:
            self.btn_toggle.configure(text="STOP", bg=BAD, activebackground=BAD)
        else:
            self.btn_toggle.configure(text="START", bg=OK, activebackground=OK)

        bot = rt.bot
        self.lbl_home.configure(
            text=f"home ({bot.home_x}, {bot.home_y})" if bot.home_set else "home not set"
        )

        self._paint_log()

    def _bar(self, key: str, cur: int, mx: int) -> None:
        canvas, label, colour = self.bars[key]
        canvas.delete("all")
        w = canvas.winfo_width() or 1
        ratio = (cur / mx) if mx else 0.0
        canvas.create_rectangle(0, 0, int(w * ratio), 14, fill=colour, outline="")
        label.configure(text=f"{cur}/{mx}" if mx else "-")

    def _paint_tree(self, world) -> None:
        rows = []
        for mob in world.monsters():
            rows.append(("mob", mob.npc_id, mob.name, int(world.dist_to(mob)),
                         f"{mob.hp_ratio:.0%}" if mob.max_hp else "?"))
        for item in world.ground_items():
            rows.append(("loot", item.item_id, item.name, int(world.dist_to(item)), ""))
        for p in world.players():
            rows.append(("player", p.object_id, p.name, int(world.dist_to(p)), ""))
        rows.sort(key=lambda r: r[3])
        rows = rows[:60]

        # Rebuilding the whole tree is fine at this size and avoids the bugs
        # that come with trying to diff it.
        self.tree.delete(*self.tree.get_children())
        for r in rows:
            self.tree.insert("", "end", values=r)

    def _paint_log(self) -> None:
        n = len(self.rt.logs)
        if n == self._log_len:
            return
        self._log_len = n
        text = "\n".join(list(self.rt.logs)[-200:])
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.insert("1.0", text)
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    # --- lifecycle ------------------------------------------------------

    def _on_close(self) -> None:
        self.rt.bot.enabled = False
        self.rt.stopping = True
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
