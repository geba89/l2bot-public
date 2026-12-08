/* L2 Farm Console — live front-end (plain DOM, no framework).
 *
 * Two modes:
 *   PLAY  — the dashboard: vitals, target, summon, radar, drops, alerts, log. Nothing editable
 *           except START/STOP and the summon buttons.
 *   SETUP — the whole configuration on ONE scrollable page, in a fixed top-to-bottom order, with a
 *           sticky index on the left (jump + search). Each card shows its essential fields; the
 *           fine-tuning lives under a "More settings" chevron. Hints hide behind a "?" unless the
 *           "Show help" switch is on.
 *
 * Wiring: the shell is built ONCE; GET /api/state ~5x/s PATCHES the live values in place (so CSS
 * animations never restart and inputs keep focus). Config edits mutate the CFG mirror, POST it
 * (/api/config: apply live + persist) and re-render the setup page. Styles live in style.css.
 */
"use strict";

// The name shown everywhere a person (or a screen capture) can see it: tab title, top bar,
// notifications. Deliberately says nothing about what the app is for.
const APP_NAME = "Project Helper";
const APP_MARK = "PH";

// ---- persisted UI state -----------------------------------------------------------------
const LS = {
  get(k, d) { try { const v = localStorage.getItem("l2c." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem("l2c." + k, JSON.stringify(v)); } catch (e) {} },
};
const MODES = [["play", "Dashboard"], ["bag", "Bag"], ["setup", "Setup"], ["craft", "Craft"], ["log", "Log"], ["alerts", "Alerts"], ["map", "Map"]];
// a phone: same console, its own tab order, and Chat as a tab (on a PC it is a card on the Dashboard)
const PHONE_MODES = [["play", "Status"], ["bag", "Bag"], ["chat", "Chat"], ["map", "Map"], ["alerts", "Alerts"], ["log", "Log"], ["setup", "Setup"], ["craft", "Craft"]];
const isPhone = () => window.matchMedia("(max-width: 900px)").matches;
// iPhone browsers have NO `Notification` on a normal page (only on a home-screen web app), and naming
// a global that does not exist throws: read it through here, never bare.
const notifAllowed = () => "Notification" in window && Notification.permission === "granted";
// the Map tab (geodata debug picture) shows only while Setup ▸ Where to farm ▸ "Geodata map" is on
function modesShown() { return isPhone() ? PHONE_MODES : MODES; }   // the Map is always there: it is where the farm areas are drawn
const UI = {
  mode: LS.get("mode", "play"),          // "play" | "setup" | "log" | "alerts"
  help: LS.get("help", false),           // show hint lines under every field
  more: new Set(LS.get("more", [])),     // cards whose "More settings" is open
  q: "",                                 // setup search text
  group: "",                             // setup group currently in view (index highlight)
  chatTab: "all",                        // chat card filter: all | tell | party | trade | bot
  chatChan: "all",                       // chat send channel: all | tell | party | clan | shout | trade
};
if (!MODES.some(([k]) => k === UI.mode)) UI.mode = "play";
// ?mode=setup / ?mode=play in the URL overrides the remembered mode (bookmarks, smoke tests)
{ const qm = new URLSearchParams(location.search).get("mode"); if (MODES.some(([k]) => k === qm)) UI.mode = qm; }
// A front-end exception must never fail silently: show it in the top bar (and keep the console trace).
function showUiError(msg) {
  const bar = document.querySelector(".topbar"); if (!bar) return;
  let el = document.getElementById("jserr");
  if (!el) { el = document.createElement("span"); el.id = "jserr"; el.className = "pill red"; bar.appendChild(el); }
  el.textContent = "UI error: " + (msg || "unknown");
}
window.addEventListener("error", (ev) => showUiError(ev.message || ev.error));
let LIVE = null;                 // last /api/state snapshot
let logCleared = 0;              // how many log lines we've locally hidden (client-side "clear")
// START/STOP responsiveness: only rebuild the button when the state CHANGES (rebuilding it every
// poll ate clicks). `pendingRun` is an optimistic override so the button flips instantly on click.
let shownRunning = null;
let pendingRun = null;
let pendingUntil = 0;

// ---- tiny helpers -----------------------------------------------------------------------
const $ = (sel, root = document) => root.querySelector(sel);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const pct = (c, m) => (m > 0 ? Math.round((c / m) * 100) : 0);
const hms = (sec) => new Date(Math.max(0, sec) * 1000).toISOString().substr(11, 8);
function dur(sec) {                                   // buff/effect countdown, "20m00s" / "45s" / "off"
  if (sec <= 0) return "off";
  const m = Math.floor(sec / 60), s = sec % 60;
  return m ? m + "m" + String(s).padStart(2, "0") + "s" : s + "s";
}
function abbr(n) {                                    // 1234567 -> "1.23M", 12345 -> "12.3k"
  n = Number(n) || 0;
  if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(2).replace(/\.?0+$/, "") + "M";
  if (Math.abs(n) >= 1e4) return (n / 1e3).toFixed(1).replace(/\.0$/, "") + "k";
  return n.toLocaleString();
}
async function cmd(body) {
  try { await fetch("/api/command", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); }
  catch (e) { /* server gone; the next poll shows it */ }
}
async function cmd2(url, body) { try { await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); } catch (e) {} }

// ---- shell (built once): sidebar + main column ------------------------------------------
// Sidebar: brand, START/STOP, co-pilot pause/resume, nav (Dashboard / Setup / Log / Alerts), then a
// per-mode block (quick profiles + module switches on the dashboard; the profile being edited + the
// help switch in Setup). Main: a per-mode top bar (KPI strip / Setup header), the alert banner, the
// co-pilot whisper strip, the content.
function renderShell() {
  document.body.classList.toggle("help", !!UI.help);
  // console#bag opens that tab: a home-screen shortcut straight to it
  const deep = location.hash.slice(1);
  if (PHONE_MODES.some(([k]) => k === deep)) UI.mode = deep;
  if (UI.mode === "chat" && !isPhone()) UI.mode = "play";       // no Chat tab on a PC: it left the nav
  $("#root").innerHTML = `
  <div class="app">
    <div class="side" id="side">
      <div class="brand"><div class="mark">${APP_MARK}</div><div><div class="name">${APP_NAME}</div><div class="conn" id="conn"><span id="conn-txt">client connected</span></div></div></div>
      <div id="botswitch" class="botswitch"></div>
      <div id="runbtn"></div>
      <div id="cpbtn" class="cpbtn"></div>
      <div id="runbadge"></div>
      <div class="nav" id="nav"></div>
      <div class="hr"></div>
      <div id="side-extra" style="display:flex;flex-direction:column;gap:14px;min-height:0"></div>
      <div class="foot" id="side-foot"></div>
    </div>
    <div class="main">
      <div id="topbar"></div>
      <div class="alerts" id="alerts"></div>
      <div class="copilot" id="copilot"></div>
      <div class="content" id="content"></div>
    </div>
  </div>
  <div id="crit-overlay"></div>`;

  const root = $("#root");
  root.addEventListener("click", onClick);
  root.addEventListener("dblclick", onDblClick);
  root.addEventListener("change", onChange);
  root.addEventListener("input", onInput);
  root.addEventListener("keydown", onKeyDown);
  document.addEventListener("mousedown", onDocMouseDown);
  $("#content").addEventListener("scroll", onContentScroll, { passive: true });
  // Browsers gate sound + notifications behind a user gesture: on the FIRST interaction ask for
  // notification permission and unlock the AudioContext, then unhook (one-shot).
  const armAlerts = () => {
    try { if ("Notification" in window && Notification.permission === "default") Notification.requestPermission(); } catch (e) {}
    try { ALERT_AC = ALERT_AC || new (window.AudioContext || window.webkitAudioContext)(); if (ALERT_AC.state === "suspended") ALERT_AC.resume(); } catch (e) {}
    window.removeEventListener("pointerdown", armAlerts);
  };
  window.addEventListener("pointerdown", armAlerts);
  renderNav(); renderTop(); renderSide(); renderContent();
  ensureConfigData().then(() => { renderSide(); if (UI.mode === "play" && LIVE) patch(LIVE); });
}
function renderNav() {
  $("#nav").innerHTML = modesShown().map(([k, l]) =>
    `<div class="it${UI.mode === k ? " on" : ""}" data-action="mode" data-arg="${k}"><span>${l}</span><span class="b" id="nav-b-${k}"></span></div>`).join("")
    + (isPhone() ? `<div class="it" data-action="side-more"><span>More</span></div>` : "");   // the sidebar's profiles, switches, log out
}
function runBtnHTML(run) {
  return run ? `<div class="btn run stop" data-action="toggle-run"><i></i>STOP FARMING</div>`
             : `<div class="btn run start" data-action="toggle-run"><i></i>START FARMING</div>`;
}
function refreshNavForMap() { renderNav(); }
function setMode(m) {
  UI.mode = m; LS.set("mode", m); DD.open = null;
  document.body.classList.remove("more");
  renderNav(); renderTop(); renderSide(); renderContent();
}
// the top bar depends on the mode: KPI strip (dashboard) / title + search + save state (setup) / titles
function renderTop() {
  const t = $("#topbar"); if (!t) return;
  if (UI.mode === "play") {
    const cell = (k, id, sub, color) => `<div class="cell"><div class="k">${k}</div><div class="v" id="${id}"${color ? ` style="color:${color}"` : ""}>—</div><div class="sub" id="${sub}"></div></div>`;
    t.className = "kpis";
    t.innerHTML = cell("Kills", "ss-kills", "ss-kph", "var(--ac)") + cell("Deaths", "ss-deaths", "ss-deaths-sub", "var(--red)")
      + cell("Runtime", "st-runtime", "st-since") + cell("Exp / h", "ss-xph", "ss-xph-sub") + cell("Adena", "ss-adena", "ss-adenaph", "var(--amber)")
      + cell("Drops", "ss-drops-n", "ss-drops-k")
      + `<div class="tail"><span class="btn" data-action="reset-stats">Reset</span></div>`;
  } else if (UI.mode === "setup") {
    t.className = "topbar";
    t.innerHTML = `<span class="title">Setup</span>
      <div class="search"><span class="mono" style="font-size:12px;color:var(--muted-2)">⌕</span><input id="setup-q" placeholder='Find a setting… e.g. "potion", "radius", "resummon"' value="${esc(UI.q)}" autocomplete="off"/></div>
      <span class="live" id="save-state">● all changes applied &amp; saved</span><span id="save-actions" class="pair"></span>
      <span class="btn" data-action="export-yaml">Export YAML</span>`;
  } else if (UI.mode === "bag" || UI.mode === "chat") {
    t.className = "topbar slim";                      // (the phone hides this: the tab already says it)
    t.innerHTML = `<span class="title">${UI.mode === "bag" ? "Bag" : "Chat"}</span>`;
  } else if (UI.mode === "craft") {
    t.className = "topbar";
    t.innerHTML = `<span class="title">Crafting planner</span><span class="live" style="color:var(--muted)">a recipe against what is in your bag right now · intermediates are planned from their own recipes</span>`;
  } else if (UI.mode === "map") {
    t.className = "topbar";
    const tool = (k, l) => `<span class="btn${MAP.tool === k ? " ac" : ""}" data-map="tool" data-v="${k}">${l}</span>`;
    const drawing = MAP.tool === "hunt" || MAP.tool === "avoid";
    // FIXED layout: every button is always there (hidden when it does not apply) and the live
    // status sits under the toolbar -- a toolbar that re-wrapped on each click resized the map
    // below it, which was the flicker while drawing (2026-10-27)
    const hide = on => on ? "" : ' style="visibility:hidden"';
    t.innerHTML = `<span class="title">Map</span>
      <span class="pair mapdraw">${tool("view", "look")}${tool("hunt", "+ farm area")}${tool("avoid", "+ avoid area")}${tool("patrol", "+ patrol points")}
        <span class="btn ac" data-map="finish"${hide(drawing)}>finish area (${MAP.draft.length})</span>
        <span class="btn" data-map="undo"${hide(MAP.tool !== "view")}>undo</span><span class="btn" data-map="wipe"${hide(MAP.tool !== "view")}>clear ${MAP.tool === "hunt" ? "farm areas" : MAP.tool === "avoid" ? "avoid areas" : "patrol pts"}</span></span>
      <span class="pair mapdraw"><span class="btn" data-map="suggest" title="propose farm areas, avoid areas and a patrol route from what the bot saw while farming here">🪄 suggest</span><span class="btn" data-map="obstacles" title="propose avoid areas round the rocks, cliffs and walled-off ground the geodata shows inside your farm areas (no farming data needed)">🧱 obstacles</span><span class="btn ac" data-map="accept"${hide(!!MAP.proposal)}>✓ accept</span><span class="btn" data-map="discard"${hide(!!MAP.proposal)}>✗ discard</span><span class="btn" data-map="forget" title="forget the recorded data (moved to a new spot)">forget data</span></span>
      <span class="pair"><span class="btn" data-map="paint" title="re-centre on my position and paint the map again">⟳ paint here</span><span class="btn${MAP.follow ? " ac" : ""}" data-map="follow">follow me</span>${[600, 1200, 2400, 4800, 8000].map(r => `<span class="btn${MAP.r === r ? " ac" : ""}" data-map="r" data-v="${r}">${r}</span>`).join("")}<span class="btn" data-map="clear">clear trail</span></span>`;
  } else {
    t.className = "topbar";
    t.innerHTML = `<span class="title">${UI.mode === "log" ? "Log" : "Alerts"}</span><span class="live" id="view-sub" style="color:var(--muted)"></span>`
      + (UI.mode === "log" ? `<span class="btn" data-action="clear-log">Clear</span>` : `<span class="btn" data-action="mode" data-arg="setup" data-jump="alerts" title="turn alerts on or off">Choose alerts</span><span class="btn" data-action="unstuck" title="the game's own /unstuck: teleports you to town after the server delay">/unstuck</span>`);
  }
}
// the sidebar's per-mode block
function renderSide() {
  const x = $("#side-extra"), f = $("#side-foot"); if (!x) return;
  const sw = (on) => `<div class="sw${on ? " on" : ""}"></div>`;
  if (UI.mode === "setup") {
    const act = PROFILES.active || "";
    const np = pendingCount();
    x.innerHTML = `<div class="editing"><div class="k">Editing profile</div>
      <div class="qp on"><i></i><div style="min-width:0"><div class="n">${esc(act || "current settings")}</div><div class="t">${np ? np + " change" + (np > 1 ? "s" : "") + " pending — press Apply" : (act ? "applied · saved in profile" : "not saved as a profile yet")}</div></div></div>
      <div class="pair">${act ? `<span class="btn ac" data-prof="save" data-name="${esc(act)}">Save</span>` : ""}<a class="btn" href="/team.html" title="every character on this PC on one page, and team profiles">Team</a><a class="btn" href="/planner.html" target="_blank" title="Interlude Craft Planner: recipes, materials, where to hunt -- every monster has a +bot button that puts it on this bot's priority / spoil / never-attack list">Planner</a><span class="btn" data-prof="create">New…</span><span class="btn" data-prof="new">Save as…</span><span class="btn" data-action="jump" data-arg="profiles">Manage</span></div></div>
      <div class="helpsw" data-toggle="__help"><span>Show help under fields</span>${sw(!!UI.help)}</div>`;
    f.innerHTML = quitHTML();
    return;
  }
  const C = CFG, L = LIVE || {};
  const profs = (PROFILES.list || []).map(p => `<div class="qp${p.name === PROFILES.active ? " on" : ""}" data-qprof="${esc(p.name)}"><i></i><div style="min-width:0"><div class="n">${esc(p.name)}</div><div class="t">${p.name === PROFILES.active ? "active" : "&nbsp;"}</div></div></div>`).join("")
    || `<div class="qp" data-prof="new"><i></i><div><div class="n">+ Save current as profile</div><div class="t">&nbsp;</div></div></div>`;
  let mods = "";
  if (C) {
    const sumName = (L.summon && L.summon.has && L.summon.name) || "summon";
    const pwSub = C.safety && C.safety.pw && C.safety.pw.on ? ("alert · " + ((C.safety.pw.names || []).length ? C.safety.pw.names.join(", ") : "any player")) : "off";
    const rows = [
      ["loot.on", "Loot", C.loot.on ? "picking up · " + C.loot.range + " u" : "off"],
      ["spoil.on", "Spoiler", C.spoil.on ? (C.spoil.auto_sweep !== false ? "spoil + sweep" : "spoil") : "off"],
      ["sum.on", "Summon control", C.sum.on ? sumName + " · heal < " + C.sum.hpct + "%" : "off"],
      ["fish.on", "Fishing mode", C.fish && C.fish.on ? "fishing instead of farming" : "farming"],
      ["assist.on", "Assist mode", C.assist && C.assist.on ? "you play, the bot helps" : "off"],
      ["party.on", "Party support", C.party && C.party.on ? "buffer: follow, buff, heal" : "off"],
      ["safety.pw.on", "Player watch", pwSub],
    ];
    if (C.cp) rows.push(["cp.afk_breaks", "AFK breaks (co-pilot)", C.cp.afk_breaks ? "random 5-15 min every 40-90 min" : "off"]);
    if (C.cp) rows.push(["cp.chat_enabled", "Whisper auto-reply", C.cp.chat_enabled !== false ? (C.cp.api_key_set ? "Claude answers after " + C.cp.handover_wait_s + " s" : "no API key → Setup ▸ Safety") : "you answer, or nobody does"]);
    mods = rows.map(([p, l, s]) => `<div class="mod${getAt(p) ? " on" : ""}" data-mod="${p}"><div><div class="n">${l}</div><div class="s">${esc(s)}</div></div>${sw(!!getAt(p))}</div>`).join("");
  } else mods = `<div class="loading" style="padding:6px 0">loading…</div>`;
  x.innerHTML = `<div><div class="k" style="margin-bottom:8px">Quick profiles</div><div class="stack">${profs}</div></div>
    <div class="hr"></div>
    <div><div class="k" style="margin-bottom:8px">Modules</div><div class="stack">${mods}</div></div>`;
  f.innerHTML = `Toggles apply live. Thresholds, skills and item picks → Setup.<div id="cp-foot" style="margin-top:6px;color:var(--ac)"></div>` + quitHTML();
}
// =========================================================================================
// CRAFTING PLANNER: pick a recipe, see what the bag covers, what to craft first, what is missing
// =========================================================================================
const CRAFT = { list: null, q: "", sel: null, n: 1, plan: null };
function craftHTML() {
  return `<div class="view" style="max-width:980px">
    <div class="card"><div class="h"><div><div class="t">Recipe</div><div class="s">type to search the server's recipe table (${CRAFT.list ? CRAFT.list.length : "…"} recipes)</div></div></div>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <div style="flex:1 1 420px;display:flex;align-items:center;gap:8px;height:36px;padding:0 12px;border-radius:7px;border:1px solid var(--line-2);background:#fff"><span class="mono" style="font-size:13px;color:var(--muted-2)">⌕</span><input id="craft-q" placeholder="e.g. varnish of purity, iron arrow, mithril" value="${esc(CRAFT.q)}" autocomplete="off" style="flex:1;border:none;outline:none;background:transparent;font:14px var(--sans);color:var(--text);min-width:0"/></div>
        <label class="mono" style="font-size:12px;color:var(--muted)">copies <input id="craft-n" type="number" min="1" max="4096" value="${CRAFT.n}" style="width:70px"/></label>
        <span class="btn ac" data-craft="plan">Plan</span>
        <span class="btn" data-refresh-bag="1" title="ask the server for the whole bag again">↻ refresh bag</span>
        <a class="btn" href="/api/inventory.csv" download style="text-decoration:none" title="the whole bag as a spreadsheet: count, enchant, equipped, craftable, how many recipes use it -- press refresh bag first">⤓ inventory CSV</a>
      </div>
      <div id="craft-list" style="margin-top:8px"></div>
    </div>
    <div id="craft-plan"></div>
  </div>`;
}
async function craftInit() {
  if (!CRAFT.list) { try { CRAFT.list = await (await fetch("/api/recipes")).json(); } catch (e) { CRAFT.list = []; } renderContent(); return; }
  craftRenderList();
  const q = $("#craft-q"); if (q) { q.oninput = () => { CRAFT.q = q.value; craftRenderList(); }; q.focus(); }
  const n = $("#craft-n"); if (n) n.onchange = () => { CRAFT.n = Math.max(1, +n.value || 1); if (CRAFT.sel) craftPlan(); };
  if (CRAFT.plan) craftRenderPlan();
}
function craftRenderList() {
  const box = $("#craft-list"); if (!box || !CRAFT.list) return;
  const q = CRAFT.q.trim().toLowerCase();
  const hits = q ? CRAFT.list.filter(r => r.label.toLowerCase().includes(q)).slice(0, 30) : [];
  box.innerHTML = hits.map(r => `<div class="qp${CRAFT.sel && CRAFT.sel.id === r.id ? " on" : ""}" data-craft-pick="${r.id}"><i></i><div style="min-width:0"><div class="n">${esc(r.label)}${r.count > 1 ? ` <span class="mono" style="color:var(--muted)">×${r.count}</span>` : ""}</div><div class="t">${r.type} · level ${r.level}</div></div></div>`).join("")
    || (q ? `<div class="rnone">no recipe matches</div>` : (CRAFT.sel ? `<div class="qp on"><i></i><div><div class="n">${esc(CRAFT.sel.label)}</div><div class="t">${CRAFT.sel.type} · level ${CRAFT.sel.level}</div></div></div>` : ""));
}
async function craftPlan() {
  if (!CRAFT.sel) return;
  const box = $("#craft-plan"); if (box) box.innerHTML = `<div class="loading">planning…</div>`;
  try { CRAFT.plan = await (await fetch(`/api/craft?recipe=${CRAFT.sel.id}&n=${CRAFT.n}`)).json(); } catch (e) { CRAFT.plan = { error: String(e) }; }
  craftRenderPlan();
}
function craftRenderPlan() {
  const box = $("#craft-plan"); if (!box) return;
  const p = CRAFT.plan; if (!p) { box.innerHTML = ""; return; }
  if (p.error) { box.innerHTML = `<div class="card"><div class="rnone">${esc(p.error)}</div></div>`; return; }
  // per material: need = consumed + short, have = in the bag, missing = short
  const rows = {};
  for (const [id, c, name, have] of p.consume) rows[id] = { name, have, need: c, miss: 0 };
  for (const [id, c, name, have] of p.short) { const r = rows[id] || (rows[id] = { name, have, need: 0, miss: 0 }); r.need += c; r.miss += c; }
  const mats = Object.values(rows).sort((a, b) => (b.miss - a.miss) || a.name.localeCompare(b.name));
  const verdict = p.ok
    ? `<span class="pill ac">can craft ${p.copies}×</span> <span class="mono" style="color:var(--muted)">the bag affords ${p.max_copies} run${p.max_copies === 1 ? "" : "s"} of this recipe</span>`
    : `<span class="pill red">cannot craft ${p.copies}× yet</span> <span class="mono" style="color:var(--muted)">${p.max_copies ? "the bag affords " + p.max_copies : "not even one run"} · ${p.short.length} material${p.short.length === 1 ? "" : "s"} short</span>`;
  const steps = p.steps.map((s, i) => `<div class="qp"><i></i><div style="min-width:0"><div class="n">${i + 1}. craft ${s.runs}× ${esc(s.label)}${s.makes !== s.runs ? ` <span class="mono" style="color:var(--muted)">(makes ${s.makes})</span>` : ""}${s.rate < 100 ? ` <span class="mono" style="color:var(--amber)">${s.rate}% success</span>` : ""}</div><div class="t">${s.mats.map(([id, c, n]) => `${c} ${esc(n)}`).join(" · ")}</div></div></div>`).join("");
  box.innerHTML = `<div class="card"><div class="h"><div><div class="t">${esc(p.recipe.label)} × ${p.copies}${p.recipe.count > 1 ? ` <span class="mono" style="color:var(--muted)">(${p.copies * p.recipe.count} pieces)</span>` : ""}</div><div class="s">${p.recipe.type} · level ${p.recipe.level} · ${p.mp} MP for all steps${p.bag_items ? "" : " · <b>the bag looks empty — press refresh bag</b>"}</div></div>${verdict}</div>
    <div class="k" style="margin:8px 0 6px">Materials</div>
    <div style="overflow-x:auto"><table class="mono" style="font-size:12px;border-collapse:collapse;width:100%">
      <tr style="color:var(--muted)"><th style="text-align:left;padding:3px 6px">material</th><th style="text-align:right;padding:3px 6px">need</th><th style="text-align:right;padding:3px 6px">have</th><th style="text-align:right;padding:3px 6px">missing</th></tr>
      ${mats.map(r => `<tr style="${r.miss ? "color:var(--red)" : ""}"><td style="padding:3px 6px">${esc(r.name)}</td><td style="text-align:right;padding:3px 6px">${r.need}</td><td style="text-align:right;padding:3px 6px">${r.have}</td><td style="text-align:right;padding:3px 6px">${r.miss || ""}</td></tr>`).join("")}
    </table></div>
    <div class="k" style="margin:12px 0 6px">Crafting order</div><div class="stack">${steps}</div>
    <div class="mono" style="font-size:11px;color:var(--muted);margin-top:8px">finished intermediates in the bag are used first; raw materials cover the rest; what is still missing is listed in raw terms. Only the bag is counted (not the warehouse).</div>
  </div>`;
}

// =========================================================================================
// GEODATA MAP (debug): the server paints the cells, we draw us / mobs / the trail on a canvas
// =========================================================================================
const MAP = { r: 1200, follow: true, img: null, imgKey: "", timer: null, hide: false,
  tool: "view",      // look | hunt / avoid (click the corners of an area) | patrol (click the points)
  draft: [],         // the corners of the area being drawn, world [x, y]
  st: null,          // the last /api/geomap state (the drawn areas come with it)
  view: null };      // the last drawn picture's mapping, to turn a click back into a world point
function mapHTML() {
  return `<div class="view" style="display:flex;flex-direction:column;gap:8px;height:100%">
    <div class="mono maphelp" style="font-size:11px;color:var(--muted)">
      <span style="color:#4e8c5a">■</span> walkable · <span style="color:#966">■</span> shut edge / closed cell · <span style="color:#967">■</span> higher floor · <span style="color:#369">■</span> lower floor · <span style="color:#151516">■</span> no geodata ·
      <span style="color:#e6e678">—</span> my trail · <span style="color:#50c8ff">—</span> walk leg · <span style="color:#ff8cff">—</span> routed leg · <span style="color:#ff5a5a">—</span> escape · <span style="color:#ff2828">○</span> gave up · <span style="color:#ffc83c">●</span> mob · <span style="color:#fff">◎</span> me ·
      <span style="color:#50dc78">■</span> farm area · <span style="color:#ffe628">■</span> avoid area (dashed = proposed) · <span style="color:#7fb3ff">●</span> patrol point · <span style="color:#c9a0ff">R</span> rest spot · <span style="color:#ffaa28">■</span> monsters seen / killed (suggest) · <span style="color:#b4ff8c">- -</span> suggested area / <span style="color:#5ce1ff">route</span>
    </div>
    <div class="mono maphelp" style="font-size:11px;color:var(--muted-2)">Draw: pick <b>+ farm area</b> (or <b>+ avoid area</b>), click its corners on the map, then <b>finish area</b>. With a farm area drawn the bot pulls only monsters inside it (instead of the farm circle) and walks back into it when idle; nothing inside an avoid area is pulled or looted, and every walk goes round it (a monster hitting you is always fought). <b>+ patrol points</b>: click the route, in order. Saved to the profile at once -- Save the profile to keep it.</div>
    <div class="mono" id="map-sub" style="font-size:11px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-height:15px"></div>
    <div id="geomap-box" style="flex:1;min-height:0;overflow:hidden;background:#101013;border-radius:8px;display:flex;align-items:center;justify-content:center"><canvas id="geomap" width="900" height="900" style="image-rendering:pixelated;display:block"></canvas></div>
  </div>`;
}
const mapStride = r => r <= 2400 ? 1 : r <= 4800 ? 2 : 3;  // paint every n-th cell on the big ranges (&t=)
// Only the small JSON is re-read each tick (the picture is fetched when we walk away from its
// centre). A tick still in flight skips the next one, so a slow link cannot pile requests up.
let MAP_BUSY = false;
async function mapPulse() { if (MAP_BUSY) return; MAP_BUSY = true; try { await mapTick(); } finally { MAP_BUSY = false; } }
function mapStart() { mapStop(); mapTick(); MAP.timer = setInterval(mapPulse, 500); }
function mapStop() { if (MAP.timer) { clearInterval(MAP.timer); MAP.timer = null; } }
async function mapTick() {
  if (UI.mode !== "map") { mapStop(); return; }
  let st; try { st = await (await fetch("/api/geomap")).json(); } catch (e) { return; }
  MAP.st = st;
  const cv = $("#geomap"); if (!cv) return;
  const sub = $("#map-sub");
  if (!st.geo) { if (sub) sub.textContent = "no geodata loaded (Geodata.zip in 'game files')"; }
  const me = st.me || (st.anchor ? [st.anchor[0], st.anchor[1], 0] : null);
  if (!me) { if (sub) sub.textContent = "waiting for a position…"; return; }
  if (!MAP.center || MAP.follow) {
    // re-fetch the picture only when we moved a good way from its centre (it is cached server-side)
    if (!MAP.center || Math.hypot(me[0] - MAP.center[0], me[1] - MAP.center[1]) > MAP.r * 0.4 || Math.abs(me[2] - MAP.center[2]) > 64) MAP.center = [me[0], me[1], me[2]];
  }
  const [cx, cy, cz] = MAP.center;
  // the panel's width / height, in steps of 0.1 (a 1-px resize must not repaint the picture)
  const box = $("#geomap-box");
  if (box && box.clientHeight > 50) {
    const a = Math.max(0.5, Math.min(2.5, Math.round(box.clientWidth / box.clientHeight * 10) / 10));
    if (!MAP.aspect || Math.abs(a - MAP.aspect) >= 0.15) MAP.aspect = a;
  }
  const asp = MAP.aspect || 1;
  const key = `${cx},${cy},${cz},${MAP.r},${asp}`;
  if (key !== MAP.imgKey) {
    MAP.imgKey = key;
    const img = new Image(), S = 3, T = mapStride(MAP.r), ctr = [cx, cy, cz];
    MAP.painting = true;
    // the picture keeps the centre it was painted for: drawing the OLD picture with the NEW
    // centre while the next one loads made everything jump (the other half of the flicker)
    img.onload = () => { if (MAP.imgKey !== key) return; MAP.img = img; MAP.imgS = S; MAP.imgT = T; MAP.imgCenter = ctr; MAP.painting = false; mapDraw(MAP.st || st); };
    img.onerror = () => { MAP.painting = false; MAP.imgKey = ""; };
    img.src = `/api/geomap.png?x=${cx}&y=${cy}&z=${cz}&r=${MAP.r}&s=${S}&t=${T}&a=${asp}`;
  }
  mapDraw(st);
  // patrol points nobody can see: a route saved at another spot sits far off the map (2026-10-27 the
  // bot kept walking 13 old points 7-10k away while the user drew a new farm area)
  const wps = st.wps || [], half = MAP.r;
  const off = wps.filter(p => Math.abs(p[0] - cx) > half * asp || Math.abs(p[1] - cy) > half);
  let warn = "";
  if (st.patrol_off) warn = ` · ⚠ patrol ignored: ${st.patrol_off} -- clear them (+ patrol points → clear)`;
  else if (off.length) warn = ` · ⚠ ${off.length} of ${wps.length} patrol points are off this map (+ patrol points → clear)`;
  const sp = st.spots;
  const data = sp ? ` · suggest data: ${sp.minutes} min, ${sp.kills} kills, ${sp.trouble} trouble spots` : "";
  const prop = MAP.proposal ? ` · 🪄 ${(MAP.proposal.notes || []).join(" · ")}` : "";
  if (sub) sub.textContent = (MAP.painting ? "painting… · " : "") + (prop || (`centre ${cx},${cy} z ${cz} · ${(st.mobs || []).length} on radar` + data)) + warn;
}
function mapDraw(st) {
  const cv = $("#geomap"); if (!cv || !MAP.img || !MAP.imgCenter) return;
  const img = MAP.img, S = MAP.imgS || 3, T = MAP.imgT || 1, cols = img.width / S, rows = img.height / S, C = MAP.imgCenter;
  // the picture's top-left world corner (mirrors geomap.render: the centre cell minus half the cells)
  const WX = 655360, WY = 589824;                 // -WORLD_MIN_X / -WORLD_MIN_Y of the L2J geodata grid
  const gx0 = Math.floor((C[0] + WX) / 16) - Math.floor(cols * T / 2), gy0 = Math.floor((C[1] + WY) / 16) - Math.floor(rows * T / 2);
  const x0 = gx0 * 16 - WX, y0 = gy0 * 16 - WY;
  // fit the panel: the picture (painted in the panel's shape) scaled to fill the box (CSS size),
  // drawn at a whole multiple so the cells stay crisp; clicks map back through getBoundingClientRect
  const box = $("#geomap-box");
  const f = box ? Math.max(0.2, Math.min((box.clientWidth - 4) / img.width, (box.clientHeight - 4) / img.height)) : 1;
  const Z = Math.max(1, Math.floor(f));
  if (cv.width !== img.width * Z || cv.height !== img.height * Z) { cv.width = img.width * Z; cv.height = img.height * Z; }
  const cw = Math.round(img.width * f) + "px", ch = Math.round(img.height * f) + "px";
  if (cv.style.width !== cw || cv.style.height !== ch) { cv.style.width = cw; cv.style.height = ch; }
  const ctx = cv.getContext("2d"); ctx.imageSmoothingEnabled = false;
  ctx.drawImage(img, 0, 0, cv.width, cv.height);
  const P = (x, y) => [(x - x0) / (16 * T) * S * Z, (y - y0) / (16 * T) * S * Z];
  MAP.view = { x0, y0, k: 16 * T / (S * Z) };          // canvas pixel -> world: x0 + px * k
  // THE DRAWN AREAS: farm (green), avoid (YELLOW), the one being drawn (dashed), patrol points, rest spot.
  // Avoid areas were red / orange: the user is colour blind and could hardly see them -- the geodata
  // picture paints its walls and cliffs dark red too (2026-11-03). Yellow is for avoid areas ONLY.
  const AVOID = "#ffe628", AVOID_FILL = "rgba(255,230,40,0.22)", AVOID_PROP_FILL = "rgba(255,230,40,0.12)";
  const ROUTE = "#5ce1ff";                              // the suggested patrol route (was yellow)
  const poly = (pts, fill, edge, closed, dash) => {
    if (!pts || !pts.length) return;
    ctx.beginPath(); pts.forEach((p, i) => { const [px, py] = P(p[0], p[1]); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); });
    if (closed) { ctx.closePath(); ctx.fillStyle = fill; ctx.fill(); }
    ctx.setLineDash(dash ? [6, 4] : []); ctx.strokeStyle = edge; ctx.lineWidth = 2; ctx.stroke(); ctx.setLineDash([]);
  };
  for (const z of st.hunt || []) poly(z, "rgba(80,220,120,0.18)", "#50dc78", true);
  for (const z of st.avoid || []) poly(z, AVOID_FILL, AVOID, true);
  if (MAP.draft.length) {
    poly(MAP.draft, null, MAP.tool === "avoid" ? AVOID : "#50dc78", false, true);
    for (const p of MAP.draft) { const [px, py] = P(p[0], p[1]); ctx.fillStyle = "#fff"; ctx.fillRect(px - 3, py - 3, 6, 6); }
  }
  const pr = MAP.proposal;
  if (pr) {
    // heat: where monsters were seen / killed (brighter = more), then the proposed areas + route
    const cw = (pr.cell || 200) / 16 / (MAP.imgT || 1) * (MAP.imgS || 3) * Z;
    for (const [hx, hy, v] of pr.heat || []) { const [px, py] = P(hx, hy); ctx.fillStyle = `rgba(255,170,40,${0.12 + 0.5 * v})`; ctx.fillRect(px - cw / 2, py - cw / 2, cw, cw); }
    for (const z of pr.hunt || []) poly(z, "rgba(160,255,120,0.10)", "#b4ff8c", true, true);
    for (const z of pr.avoid || []) poly(z, AVOID_PROP_FILL, AVOID, true, true);    // proposed = dashed
    if ((pr.wps || []).length > 1) poly(pr.wps, null, ROUTE, false, true);
    (pr.wps || []).forEach((p, i) => { const [px, py] = P(p[0], p[1]); ctx.strokeStyle = ROUTE; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(px, py, 8, 0, Math.PI * 2); ctx.stroke();
      ctx.fillStyle = ROUTE; ctx.font = "bold 10px sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillText(String(i + 1), px, py); });
  }
  const wps = st.wps || [];
  if (wps.length > 1) poly(wps, null, "#7fb3ff", false, true);
  wps.forEach((p, i) => { const [px, py] = P(p[0], p[1]); ctx.fillStyle = "#7fb3ff"; ctx.beginPath(); ctx.arc(px, py, 7, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#000"; ctx.font = "bold 10px sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillText(String(i + 1), px, py); });
  if ((st.rest || []).length >= 2) { const [px, py] = P(st.rest[0], st.rest[1]); ctx.fillStyle = "#c9a0ff"; ctx.font = "bold 14px sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle"; ctx.fillText("R", px, py); }
  const line = (a, b, col, w) => { const [ax, ay] = P(a[0], a[1]), [bx, by] = P(b[0], b[1]); ctx.strokeStyle = col; ctx.lineWidth = w || 1.5; ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke(); };
  const ring = (x, y, col, r) => { const [px, py] = P(x, y); ctx.strokeStyle = col; ctx.lineWidth = 2; ctx.beginPath(); ctx.arc(px, py, r, 0, Math.PI * 2); ctx.stroke(); };
  const dot = (x, y, col, r) => { const [px, py] = P(x, y); ctx.fillStyle = col; ctx.beginPath(); ctx.arc(px, py, r, 0, Math.PI * 2); ctx.fill(); };
  let last = null;
  for (const e of st.trail || []) {
    if (e.k === "step") { if (last) line(last, [e.x, e.y], "#e6e678", 1.2); last = [e.x, e.y]; }
    else if (e.k === "walk") line(e.from_, e.to, e.escape ? "#ff5a5a" : (e.routed ? "#ff8cff" : "#50c8ff"), 1.5);
    else if (e.k === "giveup") { ring(e.x, e.y, "#ff2828", 7); if (e.mx != null) { line([e.x, e.y], [e.mx, e.my], "#ff2828", 1); ring(e.mx, e.my, "#ff2828", 4); } }
    else if (e.k === "stuck") ring(e.x, e.y, "#ff5a5a", 5);
  }
  for (const m of st.mobs || []) {
    const [x, y, obj, kind, dead] = m;
    if (kind === 3) { dot(x, y, "#9cf", 2); continue; }             // ground item
    if (kind === 2) { dot(x, y, "#f9f", 3); continue; }             // player
    dot(x, y, dead ? "#6e6e6e" : (obj === st.engaged ? "#ff6a00" : (kind === 1 ? "#ffc83c" : "#8ab")), obj === st.engaged ? 5 : 3);
  }
  if (st.anchor) ring(st.anchor[0], st.anchor[1], "#8ff", 6);
  if (st.me) { ring(st.me[0], st.me[1], "#fff", 7); dot(st.me[0], st.me[1], "#fff", 2); }
}
// DRAWING on the map: a click is turned back into a world point with the last picture's mapping
function mapCanvasClick(e) {
  if (MAP.tool === "view" || !MAP.view || !MAP.st) return;
  const cv = $("#geomap"), rc = cv.getBoundingClientRect();
  const px = (e.clientX - rc.left) * (cv.width / rc.width), py = (e.clientY - rc.top) * (cv.height / rc.height);
  const w = [Math.round(MAP.view.x0 + px * MAP.view.k), Math.round(MAP.view.y0 + py * MAP.view.k)];
  if (MAP.tool === "patrol") { mapSave({ wps: (MAP.st.wps || []).concat([w]) }); return; }
  MAP.draft.push(w);                                  // a corner of the area being drawn
  renderTop(); mapDraw(MAP.st);
}
function mapSave(body) { return cmd(Object.assign({ type: "map_edit" }, body)).then(() => mapTick()); }
function mapToolAction(w, v) {
  const st = MAP.st || {};
  const key = MAP.tool === "hunt" ? "hunt" : MAP.tool === "avoid" ? "avoid" : "wps";
  if (w === "tool") {
    MAP.tool = v; MAP.draft = [];
    if (v !== "view") MAP.follow = false;             // hold the picture still while drawing on it
  } else if (w === "finish") {
    if (MAP.draft.length < 3) { alert("An area needs at least 3 corners -- click them on the map."); return; }
    mapSave({ [key]: (st[key] || []).concat([MAP.draft]) }); MAP.draft = [];
  } else if (w === "undo") {
    if (MAP.draft.length) MAP.draft.pop();             // the last corner of the area being drawn
    else if ((st[key] || []).length) mapSave({ [key]: st[key].slice(0, -1) });   // else the last area / point
  } else if (w === "wipe") {
    const what = key === "hunt" ? "all farm areas" : key === "avoid" ? "all avoid areas" : "all patrol points";
    if (confirm("Remove " + what + "?")) { mapSave({ [key]: [] }); MAP.draft = []; }
  } else if (w === "suggest") {
    mapSuggest("map_suggest");
  } else if (w === "obstacles") {
    mapSuggest("map_obstacles");
  } else if (w === "accept" && MAP.proposal) {
    // a 🪄 proposal REPLACES the farm areas and the patrol route; every proposal ADDS its avoid
    // areas to the ones already drawn (those were the user's own judgement). Only keys the
    // proposal really has are sent: map_edit replaces each key it gets, and a 🧱 obstacles
    // proposal must never touch the farm areas or the route.
    const p = MAP.proposal, body = { avoid: (st.avoid || []).concat(p.avoid || []) };
    if (Array.isArray(p.hunt)) body.hunt = p.hunt;
    if (Array.isArray(p.wps)) body.wps = p.wps;
    mapSave(body);
    MAP.proposal = null;
  } else if (w === "discard") {
    MAP.proposal = null;
  } else if (w === "forget") {
    if (confirm("Forget everything recorded for 'suggest' (monster sightings, kills, trouble spots)?")) { cmd({ type: "map_forget" }); MAP.proposal = null; }
  }
}
// AUTO-SUGGEST: the bot proposes areas + a route from its own recordings (l2bot/spotsuggest.py);
// drawn dashed on the map until the user accepts or discards it
// 🧱 obstacles uses the same path: avoid areas found in the geodata (l2bot/geoavoid.py)
async function mapSuggest(type) {
  let r;
  try { r = await (await fetch("/api/command", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ type: type || "map_suggest" }) })).json(); }
  catch (e) { alert("suggest failed: the bot did not answer"); return; }
  if (!r || !r.ok) { alert((r && r.error) || "suggest failed"); return; }
  MAP.proposal = r;
  MAP.center = null; MAP.follow = false;              // centre on us and hold still to look at it
  renderTop(); mapTick();
}
// ---- bot switcher: each bot is its own console on its own port, so "switching" is going there -----
// Alerts only reach the console of their own bot: the ⚠ count is how you hear about the other one.
const BOTS_EVERY_MS = 10000;
let BOTS_HTML = "";
async function botsLoad() {
  let bots;
  try { bots = (await (await fetch("/api/team", { cache: "no-store" })).json()).bots || []; } catch (e) { return; }
  const box = $("#botswitch"); if (!box) return;
  const here = +location.port;
  const html = bots.length < 2 ? "" : bots.map(b => {
    const warn = b.port !== here && b.alerts ? ` ⚠ ${b.alerts}` : "";
    return `<span class="bot${b.port === here ? " on" : ""}" data-action="bot-go" data-arg="${b.port}">${esc(b.name || ":" + b.port)}${warn}</span>`;
  }).join("");
  if (html !== BOTS_HTML) { BOTS_HTML = html; box.innerHTML = html; }   // a rebuild mid-tap would eat the tap
}
async function botsLoop() { await botsLoad(); setTimeout(botsLoop, BOTS_EVERY_MS); }

function quitHTML() {
  // CLOSE the helper (the whole process), not just STOP farming -- for a headless VM where there is no
  // console window to close. Confirmed in onClick.
  const b = (arg, label, title) => `<span class="btn" data-action="leave" data-arg="${arg}" style="flex:1;justify-content:center" title="${title}">${label}</span>`;
  return `<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
    <a class="btn" href="/team.html" style="justify-content:center;text-decoration:none">All bots</a>
    <div style="display:flex;gap:6px">${b("char_select", "Char select", "stop farming and go back to the character list")}${b("logout", "Log out", "stop farming and quit to the login screen")}</div>
    <span class="btn" data-action="quit" style="justify-content:center;color:var(--muted)">Quit helper</span></div>`;
}

// ---- Bag tab: what is in the bag, and a Use button -------------------------------------------
// MythicLand sends the bag at login or on request only, so opening the tab asks for it and counts
// are re-read after each use. A name that does not read as a consumable (l2bot webserver _bag) needs
// a second tap: a material does nothing, spare gear would be put on. Worn gear never reaches this list.
const BAG = { items: [], worn: 0, q: "", show: LS.get("bagShow", "use"), armed: 0, msg: "" };
function bagHTML() {
  return `<div class="view bag">
    <div class="bagtools"><input id="bag-q" placeholder="Find an item…" autocomplete="off" value="${esc(BAG.q)}"/>
      <span class="btn" data-refresh-bag="1" title="ask the server for the whole bag again">↻</span></div>
    <div class="tabs bagtabs" id="bag-tabs"></div>
    <div class="bagmsg" id="bag-msg"></div>
    <div id="bag-list"></div></div>`;
}
async function bagLoad(ask) {
  if (ask) { await cmd({ type: "refresh_bag" }); await new Promise(r => setTimeout(r, 900)); }   // the ItemList takes a moment
  try { const b = await (await fetch("/api/bag")).json(); BAG.items = b.items || []; BAG.worn = b.worn || 0; } catch (e) { return; }
  bagDraw();
}
function bagRefresh() {
  BAG.msg = "refreshing…"; bagDraw();
  bagLoad(true).then(() => { BAG.msg = ""; bagDraw(); });
}
function bagDraw() {
  const box = $("#bag-list"); if (!box) return;
  const q = BAG.q.trim().toLowerCase();
  const use = BAG.items.filter(i => i.use).length;
  $("#bag-tabs").innerHTML = [["use", `Consumables ${use}`], ["all", `All ${BAG.items.length}`]]
    .map(([k, l]) => `<span${BAG.show === k ? ' class="on"' : ""} data-bag-show="${k}">${l}</span>`).join("");
  $("#bag-msg").textContent = BAG.msg;
  const rows = BAG.items.filter(i => (q ? i.n.toLowerCase().includes(q) : BAG.show === "all" || i.use));
  box.innerHTML = rows.map(i => `<div class="bagrow"><div class="n">${esc(i.n)}${i.ench ? ` <span class="mono">+${i.ench}</span>` : ""}</div>
      <div class="ct">${i.ct > 1 ? "×" + abbr(i.ct) : ""}</div>
      <span class="btn${i.use ? " ac" : ""}" data-bag-use="${i.id}">${BAG.armed === i.id ? "Sure?" : "Use"}</span></div>`).join("")
    || `<div class="empty">${BAG.items.length ? "nothing matches" : "the bag looks empty — press ↻"}</div>`;
}
async function bagUse(el) {
  const id = +el.getAttribute("data-bag-use"), it = BAG.items.find(i => i.id === id);
  if (!it) return;
  if (!it.use && BAG.armed !== id) {                  // the second tap, within 3 s, is the real one
    BAG.armed = id; bagDraw();
    setTimeout(() => { if (BAG.armed === id) { BAG.armed = 0; bagDraw(); } }, 3000);
    return;
  }
  BAG.armed = 0;
  let r = {};
  try { r = await (await fetch("/api/command", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ type: "use_item", id }) })).json(); }
  catch (e) { r = { ok: false, error: "the bot did not answer" }; }
  BAG.msg = r.ok === false ? r.error : "used " + it.n;
  bagDraw();
  setTimeout(() => bagLoad(true).then(() => { BAG.msg = ""; bagDraw(); }), 800);
}

// ---- content router ---------------------------------------------------------------------
function renderContent() {
  const c = $("#content");
  c.classList.toggle("fill", UI.mode !== "setup" && UI.mode !== "craft" && UI.mode !== "bag");   // Setup, Craft and the Bag scroll; the rest fill the viewport
  if (UI.mode === "play") {
    c.innerHTML = playHTML(); if (LIVE) patch(LIVE);
    // the dashboard's Consumables / Ranges / Modules need the config too: load it on the first
    // visit instead of waiting for a trip to Setup (the list stayed empty until then)
    if (!CFG) ensureConfigData().then(() => { if (LIVE) patch(LIVE); renderSide(); });
    return;
  }
  if (UI.mode === "bag") { c.innerHTML = bagHTML(); bagLoad(true); return; }
  if (UI.mode === "chat") { c.innerHTML = `<div class="chatview">${chatCardHTML()}</div>`; CHAT_KEY = ""; if (LIVE) patch(LIVE); return; }
  if (UI.mode === "log") { c.innerHTML = `<div class="view"><div class="logbox" id="logbox"></div></div>`; if (LIVE) patch(LIVE); return; }
  if (UI.mode === "map") { c.innerHTML = mapHTML(); mapStart(); return; }
  if (UI.mode === "craft") { c.innerHTML = craftHTML(); craftInit(); return; }
  if (UI.mode === "alerts") { AUDIT_KEY = ALIST_KEY = ""; c.innerHTML =`<div class="view"><div class="card" id="audit-card"><div class="h"><div><div class="t">Self-audit — this session</div><div class="s">the timing a server-side detector looks at · CV = spread / mean · humans sit around 0.3–0.6, a machine under 0.15</div></div><span class="pill grey" id="audit-verdict">n/a</span></div><div id="audit-rows"></div></div><div class="alist" id="alist"></div></div>`; if (LIVE) patch(LIVE); return; }
  // setup needs the live config + dropdown sources; fetch once, then render (a machine without the
  // decoded name tables gets empty dropdown sources -- that must not loop on "loading")
  if (!CFG || !SRC.loaded) { c.innerHTML = `<div class="loading">loading config…</div>`; ensureConfigData().then(renderContent); return; }
  const st = c.scrollTop;                         // a re-render after an edit must not jump the page
  c.innerHTML = setupHTML();
  c.scrollTop = st;
  applySearch();
  updateIndexActive();
  if (DD.open) { const q = $("#ddq-" + DD.open); if (q) q.focus(); }   // keep the open dropdown's search focused
}

// =========================================================================================
// DASHBOARD (design 2a): me + target | consumables + ranges | chat ; radar below
// =========================================================================================
// Element ids are the contract with patchPlay(); keep them when restyling.
// the chat card: on the Dashboard on a PC, the whole Chat tab on a phone
function chatCardHTML() {
  const tabs = [["all", "All"], ["tell", "Whisper"], ["party", "Party"], ["trade", "Trade"], ["bot", "Bot"]];
  return `<div class="card chat">
      <div class="ch"><span class="k">Chat</span><div class="tabs">${tabs.map(([k, l]) => `<span${UI.chatTab === k ? ' class="on"' : ""} data-chat-tab="${k}">${l}</span>`).join("")}</div></div>
      <div class="chatlog" id="chat-log"></div>
      <div class="chatsend">
        <span class="chan" id="chat-chan" data-action="chat-chan" title="click to change the channel">${chanLabel(UI.chatChan)}</span>
        <input id="chat-to" data-chat-to placeholder="to" class="${UI.chatChan === "tell" ? "" : "hidden"}" autocomplete="off" maxlength="16"/>
        <input id="chat-text" data-chat-say placeholder='Say something…  +trade  !shout  #party  "Name whisper  .help' autocomplete="off" maxlength="120"/>
        <span class="btn ac" data-action="chat-send">Send</span>
      </div>
    </div>`;
}
function playHTML() {
  const vrow = (k, cls, id) => `<div class="vrow"><span class="k">${k}</span><div class="bar ${cls}"><div id="${id}-bar"></div></div><span class="t" id="${id}-txt">—</span></div>`;
  const rcol = (title, k, color) => `<div class="rcol"><div class="lh"><span style="color:${color}">${title}</span><span class="c" id="rlcount-${k}"></span></div><div class="body" id="rlbody-${k}"></div></div>`;
  return `<div class="play">
    <div class="card me">
      <div style="display:flex;justify-content:space-between;align-items:baseline;gap:10px"><span class="name" id="me-name">—</span><span class="meta" id="me-meta">—</span></div>
      ${vrow("HP", "hp", "d-hp")}${vrow("MP", "mp", "d-mp")}${vrow("CP", "cp", "d-cp")}
      <div class="tgt-meta" id="me-pos"></div>
      <div class="chips" id="my-buffs"></div>
      <div class="hr"></div>
      <div style="display:flex;justify-content:space-between;align-items:baseline;gap:10px"><span class="tgt-name" id="tgt-name">no target</span><span class="pill grey" id="tgt-flag">—</span></div>
      <div class="tgt-meta" id="tgt-meta"></div>
      <div class="vrow" style="grid-template-columns:1fr 100px"><div class="bar tg"><div id="tgt-bar"></div></div><span class="t" id="tgt-hp"></span></div>
      <div class="tgt-meta" id="fish-line" style="color:var(--ac)"></div>
      <div class="tgt-meta" id="assist-line" style="color:var(--ac)"></div><div class="actions" id="assist-btns"></div>
      <div id="party-card"></div>
      <div class="sum-line" id="summon-card"><span class="n"><span class="k">Summon</span> <b id="sum-name">—</b> <span class="tgt-meta">HP <span id="sum-hptxt"></span> · MP <span id="sum-mptxt"></span></span></span>
        <div class="actions">${["Attack", "Stop", "Come", "Resummon", "Dismiss"].map(l => `<span class="btn" data-action="summon" data-arg="${l.toLowerCase()}">${l}</span>`).join("")}</div></div>
      <div class="chips" id="sum-buffs"></div>
    </div>
    <div class="card cons-card">
      <div style="display:flex;justify-content:space-between;align-items:baseline"><span class="k">Consumables</span><span><span class="mono" style="font-size:11px;color:var(--ac);cursor:pointer;margin-right:10px" data-refresh-bag="1" title="ask the server for the whole bag again">↻ refresh bag</span><span class="mono" style="font-size:11px;color:var(--ac);cursor:pointer" data-action="mode" data-arg="setup" data-jump="alive">configure in Setup →</span></span></div>
      <div id="cons-list" style="display:flex;flex-direction:column;gap:6px"></div>
      <div class="hr" style="margin-top:2px"></div>
      <div class="k">Ranges</div>
      <div id="ranges" style="display:flex;flex-direction:column;gap:8px"></div>
    </div>
    ${isPhone() ? "" : chatCardHTML()}
    <div class="card radar">
      ${rcol("MONSTERS", "m", "var(--red)")}${rcol("ITEMS", "i", "var(--amber)")}${rcol("PLAYERS", "p", "var(--blue)")}
      <div class="rcol"><div class="lh"><span style="color:var(--ac)">DROPS</span><span class="c" id="rlcount-d"></span></div><div class="body" id="ss-drops"></div></div>
    </div>
  </div>`;
}
const CHAN_LABELS = { all: "All", tell: "Whisper", party: "Party", clan: "Clan", shout: "Shout", trade: "Trade" };
function chanLabel(c) { return CHAN_LABELS[c] || c; }

// =========================================================================================
// SETUP — config mirror, field builders, cards
// =========================================================================================
let CFG = null;                                   // live config mirror (/api/config shape)
const SRC = { skills: [], items: [], mobs: [] };  // dropdown sources (fetched once)
const DD = { open: null, q: "" };                 // which dropdown is open + its search text

async function ensureConfigData() {
  const jobs = [];
  if (!CFG) jobs.push(fetch("/api/config").then(r => r.json()).then(c => { CFG = c; CFG_BASE = deepcopy(c); }));
  // the character's LEARNED skills (the server falls back to every skill while no character is in
  // the world -- then the list is fetched again once one is, see refreshSkillsFor)
  if (!SRC.skills.length) jobs.push(fetch("/api/skills").then(r => r.json()).then(a => { SRC.skills = a; SRC.skillsFor = SRC.pendingChar || ""; }));
  if (!SRC.items.length) jobs.push(fetch("/api/items").then(r => r.json()).then(a => { SRC.items = a; }));
  if (!SRC.mobs.length) jobs.push(fetch("/api/mobs").then(r => r.json()).then(a => { SRC.mobs = a; }));
  if (!PROFILES.loaded) jobs.push(loadProfiles());
  await Promise.all(jobs);
  SRC.loaded = true;
}
function srcOf(kind) { return kind === "items" ? SRC.items : kind === "mobs" ? SRC.mobs : SRC.skills; }
function refreshSkillsFor(name) {
  // a new character in the world (or a list fetched before one was): the pickers must show THAT
  // character's skills, not the all-skills fallback cached at page load
  SRC.pendingChar = name;
  const stale = SRC.skillsFor !== name || !SRC.skills.some(x => x.learned);
  if (!name || !stale || SRC.skillsBusy) return;
  SRC.skillsBusy = true;
  fetch("/api/skills").then(r => r.json()).then(a => {
    if (a.some(x => x.learned)) { SRC.skills = a; SRC.skillsFor = name; if (UI.mode === "setup") renderContent(); }
  }).catch(() => {}).finally(() => { SRC.skillsBusy = false; });
}
function nameOf(kind, id) { const o = srcOf(kind).find(x => x.id === id); return o ? o.n : ""; }

// set a value at a dotted path in CFG (e.g. "atk.0.s"), then apply+persist and re-render
// PENDING EDITS. A Setup edit changes CFG (what the page shows) but NOT the bot until you press
// Apply -- per group (the header buttons) or all at once (top bar). CFG_BASE is the last applied
// config; PENDING[group] lists {path, old} so Revert can put things back exactly. Dashboard switches
// and range sliders still apply at once (they are explicit one-click controls).
let CFG_BASE = null;
const PENDING = {};
let EDIT_GROUP = "";                      // the Setup group the current click/edit happened in
function deepcopy(v) { return v === undefined ? undefined : JSON.parse(JSON.stringify(v)); }
function getAtSafe(path, root) { try { const k = path.split("."); let o = root || CFG; for (const p of k) o = o[p]; return o; } catch (e) { return undefined; } }
function setAt(root, path, v) {
  const k = path.split("."); let o = root;
  for (let i = 0; i < k.length - 1; i++) { if (o[k[i]] === undefined || o[k[i]] === null) o[k[i]] = /^\d+$/.test(k[i + 1]) ? [] : {}; o = o[k[i]]; }
  if (v === undefined) { if (Array.isArray(o)) o.splice(+k[k.length - 1], 1); else delete o[k[k.length - 1]]; } else o[k[k.length - 1]] = v;
}
function groupOf(t) { const g = t && t.closest ? t.closest(".group") : null; return g ? g.getAttribute("data-group") : ""; }
function mark(path) {                     // remember the value BEFORE this edit, once per path per group
  const g = EDIT_GROUP || "misc";
  const list = PENDING[g] || (PENDING[g] = []);
  if (list.some(e => e.path === path)) return;
  list.push({ path, old: deepcopy(getAtSafe(path)) });
}
function pendingCount(g) { return g ? (PENDING[g] || []).length : Object.values(PENDING).reduce((n, l) => n + l.length, 0); }
function cfgSet(path, v) { mark(path); getAtParent(path)[lastKey(path)] = v; commit(); }
function commit() { renderContent(); renderSide(); }
async function applyPaths(paths) {        // POST base + these paths' current values; they become the new base
  if (!paths.length) return;
  const payload = deepcopy(CFG_BASE || CFG);
  // alert switches are shared by every bot on this PC: send only the ones flipped here, or a page left
  // open would switch back on what another bot's console turned off
  if (payload.cp) delete payload.cp.notify;
  for (const p of paths) setAt(payload, p, deepcopy(getAtSafe(p)));
  const st = $("#save-state"); if (st) { st.textContent = "● applying…"; st.classList.add("saving"); }
  await cmd2("/api/config", { data: payload, save: true });
  await refreshFromServer();
  refreshNavForMap();
}
async function applyGroup(g) { const ps = (PENDING[g] || []).map(e => e.path); delete PENDING[g]; await applyPaths(ps); renderContent(); renderSide(); }
function revertGroup(g) { for (const e of (PENDING[g] || []).slice().reverse()) setAt(CFG, e.path, deepcopy(e.old)); delete PENDING[g]; renderContent(); renderSide(); }
async function applyAll() { const ps = []; for (const g of Object.keys(PENDING)) { ps.push(...PENDING[g].map(e => e.path)); delete PENDING[g]; } await applyPaths(ps); renderContent(); renderSide(); }
function revertAll() { for (const g of Object.keys(PENDING)) revertGroup(g); }
async function refreshFromServer() {       // re-pull the applied config; keep pending edits on top of it
  try {
    const fresh = await (await fetch("/api/config")).json();
    const keep = [];
    for (const g of Object.keys(PENDING)) for (const e of PENDING[g]) keep.push([e.path, deepcopy(getAtSafe(e.path))]);
    CFG_BASE = deepcopy(fresh); CFG = deepcopy(fresh);
    for (const [p, v] of keep) setAt(CFG, p, v);
  } catch (e) {}
  refreshSaveState();
}
function refreshSaveState() {
  const st = $("#save-state"), act = $("#save-actions"); if (!st) return;
  const n = pendingCount();
  st.classList.remove("saving");
  st.textContent = n ? `● ${n} change${n > 1 ? "s" : ""} pending — not applied yet` : "● all changes applied & saved";
  st.classList.toggle("pending", n > 0);
  if (act) act.innerHTML = n ? `<span class="btn ac" data-action="apply-all">Apply all</span><span class="btn" data-action="revert-all">Revert all</span>` : "";
}
function postConfig() { applyPaths([]); }   // (legacy name: nothing to post without paths)
function getAt(path) { const k = path.split("."); let o = CFG; for (const p of k) o = o[p]; return o; }
function getAtParent(path) { const k = path.split("."); let o = CFG; for (let i = 0; i < k.length - 1; i++) o = o[k[i]]; return o; }
function lastKey(path) { const k = path.split("."); return k[k.length - 1]; }
function listAt(key) { return getAt(key); }

// ---- field builders (HTML with data-* hooks) -----------------------------------------------
function fDrop(id, kind, path, curId, clearable) {
  // the id lands in "#ddq-<id>" selectors: a path-derived id with dots ("cvmatk.0.cond0") made the
  // selector invalid, and every CONDITION dropdown (target is… / I have buff…) silently broke
  id = String(id).replace(/[^A-Za-z0-9_-]/g, "_");
  const nm = curId ? (nameOf(kind, curId) || ("#" + curId)) : "Select…";
  return `<div class="dd" data-dd>
    <div class="cur" data-ddtoggle="${id}"><span class="n${curId ? "" : " ph"}">${esc(nm)}</span><span class="id">${curId ? "#" + curId : ""}</span><span class="ar">▼</span></div>
    ${DD.open === id ? ddPanel(id, kind, path, clearable) : ""}</div>`;
}
function ddPanel(id, kind, path, clearable) {
  return `<div class="ddp">
    <input id="ddq-${id}" data-ddq="${id}" data-kind="${kind}" data-path="${path}" data-clearable="${clearable ? 1 : 0}" value="${esc(DD.q)}" placeholder="Search…" autocomplete="off"/>
    <div class="opts" id="ddopts-${id}">${ddOptions(id, kind, path, clearable)}</div></div>`;
}
function ddOptions(id, kind, path, clearable) {
  const q = DD.q.toLowerCase();
  // an add-to-list dropdown leaves out what the list already holds: seeing it there again read as
  // "not added yet"
  const have = path[0] === "+" ? new Set(getAtSafe(path.slice(1)) || []) : null;
  const list = srcOf(kind).filter(x => (!have || !have.has(x.id)) && (!q || x.n.toLowerCase().includes(q) || String(x.id).includes(q))).slice(0, 300);
  let rows = "";
  if (clearable && !q) rows += `<div class="opt off" data-ddpick="${id}" data-path="${path}" data-id="0"><span class="n">— none / off —</span><span class="m">off</span></div>`;
  if (kind === "mobs" && !q) {                    // what is on the radar right now, before the 6,000 others
    const near = nearbyMobs(have);
    if (near.length) rows += `<div class="ddsec">Around you</div>` + near.map(m =>
      `<div class="opt" data-ddpick="${id}" data-path="${path}" data-id="${m.id}"><span class="n">${esc(m.n)}</span><span class="m">${m.c > 1 ? "x" + m.c + " · " : ""}${m.d} away · #${m.id}</span></div>`).join("")
      + `<div class="ddsec">All monsters</div>`;
  }
  rows += list.map(x => {
    const meta = x.ct !== undefined ? ("x" + x.ct + " · #" + x.id) : (x.lv ? ("Lv " + x.lv + " · #" + x.id) : ("#" + x.id));
    return `<div class="opt" data-ddpick="${id}" data-path="${path}" data-id="${x.id}"><span class="n">${esc(x.n)}</span><span class="m">${meta}</span></div>`;
  }).join("");
  return rows || `<div class="nomatch">No match</div>`;
}
// ---- monster lists: what is around you, one click to add -----------------------------------
function nearbyMobs(have) {
  // monster TYPES on the radar now, nearest first, without the ones listed already. "h" (hostile) is
  // missing from an older bot: then every npc is offered.
  const ms = (LIVE && LIVE.radar && LIVE.radar.lists && LIVE.radar.lists.m) || [];
  const by = new Map();
  for (const e of ms) {
    if (!e.id || e.h === false || (have && have.has(e.id))) continue;
    const m = by.get(e.id);
    if (m) { m.c++; m.d = Math.min(m.d, e.d); } else by.set(e.id, { id: e.id, n: nameOf("mobs", e.id) || e.n || ("#" + e.id), d: e.d, c: 1 });
  }
  return [...by.values()].sort((a, b) => a.d - b.d).slice(0, 12);
}
function nearbyHTML(path) {
  const near = nearbyMobs(new Set(getAtSafe(path) || []));
  if (!near.length) return `<span class="none">around you: nothing new on the radar</span>`;
  return `<span class="none">around you:</span>` + near.map(m =>
    `<span class="chip qadd" data-qadd="${path}" data-id="${m.id}" title="add ${esc(m.n)} (#${m.id}), ${m.d} away">+ ${esc(m.n)}${m.c > 1 ? " ×" + m.c : ""}</span>`).join("");
}
function fNearby(path) { return `<div class="chips nearby" data-nearby="${path}">${nearbyHTML(path)}</div>`; }
function refreshNearby() {                        // each poll while Setup is open: the radar moves on
  for (const el of document.querySelectorAll("[data-nearby]")) {
    const h = nearbyHTML(el.getAttribute("data-nearby"));
    if (el.innerHTML !== h) el.innerHTML = h;
  }
}
// "Never attack" and "Prefer these first" contradict each other: adding a monster to one takes it
// out of the other
const MOB_OPPOSITE = { "loot.ex": "loot.prio", "loot.prio": "loot.ex" };
function addToList(path, id) {
  const arr = getAt(path);
  if (!id || arr.includes(id)) return;
  mark(path); arr.push(id);
  const other = MOB_OPPOSITE[path], oarr = other && getAtSafe(other);
  if (oarr && oarr.includes(id)) { mark(other); getAtParent(other)[lastKey(other)] = oarr.filter(v => v !== id); }
  commit();
}

function fNum(tag, path, value, unit, wide) {
  return `<div class="num${wide ? " wide" : ""}"><span class="k">${esc(tag)}</span><input data-num="${path}" value="${value == null ? "" : value}"/><span class="k">${esc(unit || "")}</span></div>`;
}
function fText(path, value, placeholder, list, type) {
  return `<input class="text" type="${type || "text"}"${type === "password" ? ' autocomplete="new-password" spellcheck="false"' : ""} data-text="${path}"${list ? ' data-list="1"' : ""} value="${esc(value == null ? "" : value)}" placeholder="${esc(placeholder || "")}"/>`;
}
function fSlider(path, value, min, max, step, disp) {
  return `<div class="slider"><input type="range" data-slider="${path}" min="${min}" max="${max}" step="${step}" value="${value}"/><span class="v" data-sliderval="${path}">${esc(disp)}</span></div>`;
}
function fSeg(path, value, labels) {            // numeric index value
  return `<div class="seg">${labels.map((l, i) => `<div class="${i === value ? "on" : ""}" data-seg="${path}" data-i="${i}">${esc(l)}</div>`).join("")}</div>`;
}
function fSegV(path, value, opts) {             // string value: [[value, label], ...]
  return `<div class="seg">${opts.map(([v, l]) => `<div class="${v === value ? "on" : ""}" data-segv="${path}" data-v="${esc(v)}">${esc(l)}</div>`).join("")}</div>`;
}
function fToggle(path, value, onText, offText) {
  return `<div class="toggle${value ? " on" : ""}" data-toggle="${path}"><div class="tr"></div><span class="tl">${esc(value ? (onText || "on") : (offText || "off"))}</span></div>`;
}
function fChips(path, ids, kind, emptyText) {
  const chips = (ids || []).map(id => `<span class="chip"><span class="mono" style="font-size:11px">${esc(nameOf(kind, id) || ("#" + id))} [${id}]</span><span class="x" data-chip-rm="${path}" data-id="${id}">✕</span></span>`).join("");
  return `<div class="chips f">${chips || `<span class="none">${esc(emptyText || "nothing listed")}</span>`}</div>`;
}
function fRead(v) { return `<span class="read">${esc(v)}</span>`; }
function fCountdown(id) { return `<span class="read" style="color:var(--muted)" data-bi-countdown="${id}">next in …</span>`; }
function fRecast(id) { return `<span class="btn" data-recast="${id}">Recast now</span>`; }
function skillHint(id) { const s = SRC.skills.find(x => x.id === id); return s ? `#${s.id} · ${s.n}` : (id ? `#${id}` : ""); }

// ---- behavior conditions: an AND-list gating a skill / rule ------------------------------
const COND_SUBJ = [["my_hp", "my HP %"], ["my_mp", "my MP %"], ["my_cp", "my CP %"],
  ["pet_hp", "summon HP %"], ["pet_mp", "summon MP %"],
  ["target_hp", "target HP %"], ["distance", "distance"], ["adds", "adds on me"],
  ["buff", "I have buff"], ["target_npc", "target is"],
  ["corpse", "target is a corpse"], ["sweepable", "corpse is spoiled"]];
function condMeta(subj) {
  if (subj === "buff") return { ops: [["present", "have"], ["absent", "missing"]], val: "skill" };
  if (subj === "target_npc") return { ops: [["in", "one of"], ["not_in", "not one of"]], val: "mobs" };
  if (subj === "corpse" || subj === "sweepable") return { ops: [["yes", "yes"], ["no", "no"]], val: "none" };
  return { ops: [["lt", "<"], ["le", "≤"], ["gt", ">"], ["ge", "≥"], ["eq", "="], ["ne", "≠"]], val: "num" };
}
function condRowHTML(path, i, c) {
  const meta = condMeta(c.s);
  const subj = `<select class="sel" data-cond-subj="${path}" data-i="${i}">${COND_SUBJ.map(([k, l]) => `<option value="${k}"${k === c.s ? " selected" : ""}>${l}</option>`).join("")}</select>`;
  const op = `<select class="sel" data-cond-op="${path}" data-i="${i}">${meta.ops.map(([k, l]) => `<option value="${k}"${k === c.op ? " selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
  let val;
  if (meta.val === "none") val = "";
  else if (meta.val === "num") val = `<input class="sel v" data-cond-v="${path}" data-i="${i}" value="${c.v == null ? 50 : c.v}"/>`;
  else if (meta.val === "skill") val = fDrop("cv" + path + i, "skills", path + "." + i + ".v", +c.v || 0);
  else val = `<span style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">${fChips(path + "." + i + ".v", Array.isArray(c.v) ? c.v : [], "mobs", "no monsters yet")}${fDrop("cvm" + path + i, "mobs", "+" + path + "." + i + ".v", 0)}</span>`;
  return `<div class="cr">${subj}${op}${val}<span class="ico" data-cond-rm="${path}" data-i="${i}">✕</span></div>`;
}
function condEditor(path, conds) {
  conds = conds || [];
  return `<div class="cond"><div class="ch"><span class="k">Only if</span>${conds.length ? "" : `<span class="always">always (no conditions)</span>`}<span class="btn sm" data-cond-add="${path}">+ condition</span></div>${conds.map((c, i) => condRowHTML(path, i, c)).join("")}</div>`;
}

// ---- a row: label | fields | controls (+ hint, + condition editor) -------------------------
// opts.hint  = help text: shown as a "?" tooltip, or as a line when "Show help" is on.
// opts.info  = always-visible small note (e.g. the picked skill's id/name).
function rowHTML(fields, opts = {}) {
  const idx = opts.index !== undefined;
  const q = opts.hint ? `<span class="q" title="${esc(opts.hint)}">?</span>` : "";
  const left = idx ? `<div class="l"><span class="n">${opts.index}</span></div>`
                   : `<div class="l">${esc(opts.label || "")}${q}</div>`;
  const ctrls = `<div class="c">${opts.reorderKey !== undefined ? `<span class="ico" data-up="${opts.reorderKey}" data-i="${opts.i}">▲</span><span class="ico" data-down="${opts.reorderKey}" data-i="${opts.i}">▼</span>` : ""}${opts.removeKey !== undefined ? `<span class="ico" data-rm="${opts.removeKey}" data-i="${opts.i}">✕</span>` : ""}</div>`;
  const hint = opts.hint ? `<div class="hint">${esc(opts.hint)}</div>` : "";
  const info = opts.info ? `<div class="hint" style="display:block">${esc(opts.info)}</div>` : "";
  const cond = opts.condPath ? condEditor(opts.condPath, opts.conds) : "";
  return `<div class="row${idx ? " idx" : ""}" data-search="${esc((opts.label || "") + " " + (opts.hint || ""))}">${left}<div class="f">${fields.join("")}</div>${ctrls}${info}${hint}${cond}</div>`;
}
function cardBox(c) {
  const key = c.key || c.title;
  const add = c.addLabel ? `<span class="btn ac" data-add="${c.addKey}">${esc(c.addLabel)}</span>` : "";
  const warn = c.warn ? `<div class="warn">${esc(c.warn)}</div>` : "";
  const empty = c.empty ? `<div class="empty">${esc(c.empty)}</div>` : "";
  const note = c.note ? `<div class="note">${esc(c.note)}</div>` : "";
  const sub = c.sub ? `<div class="s">${esc(c.sub)}</div>` : "";
  const more = (c.more && c.more.length) ? `<div class="more${UI.more.has(key) ? " open" : ""}" data-more="${esc(key)}"><span class="mh" data-action="more" data-arg="${esc(key)}"><i>▶</i> More settings</span><div class="mb">${c.more.join("")}</div></div>` : "";
  return `<div class="card" data-card="${esc(key)}"><div class="h"><div><div class="t">${esc(c.title)}</div>${sub}</div>${add}</div>${warn}${empty}<div class="rows">${(c.rows || []).join("")}</div>${more}${note}</div>`;
}
function dupWarn(arr) {
  const ids = arr.map(r => r.s).filter(Boolean);
  const dup = ids.find((v, i) => ids.indexOf(v) !== i);
  return dup ? `Heads up: "${nameOf("skills", dup)}" is picked twice — the second entry won't fire.` : "";
}
function pad(i) { return String(i + 1).padStart(2, "0"); }

// ---- the setup page: groups in a fixed order -----------------------------------------------
// The Setup page, by TASK (2026-10-28): each group answers one question, and everything about one
// subject lives in one place -- party settings used to be spread over six groups. The cards are
// built by blocks() below (the old per-subject builders); cardsFor() composes the groups from them.
// Each setting keeps its path, so profiles / farm.yaml / the server are untouched by the layout.
const GROUPS = [
  ["character", "Character", "profile and role -- what this bot does"],
  ["fighting", "Fighting", "skills, targets, what never to attack"],
  ["alive", "Staying alive", "buffs, heals, potions, cures, emergencies"],
  ["mp", "MP & resting", "when to stop and get MP back"],
  ["party", "Party & team", "partner, support duties, the farmer's side"],
  ["summon", "Summon", "servitor control"],
  ["loot", "Loot & spoil", "what to pick up, spoil and sweep"],
  ["where", "Where to farm", "patrol route and walking (areas: Map tab)"],
  ["safety", "Safety", "death, players, breaks, limits, co-pilot"],
  ["alerts", "Alerts", "what you are told about, and what goes to Telegram"],
  ["advanced", "Advanced", "custom WHEN -> DO rules"],
];
// which groups a role hides (still reachable with "show all")
const ROLE_HIDES = { farmer: [], support: ["where", "summon"], assist: ["where"], fishing: ["where", "loot", "party"] };
function roleOf(C) {
  C = C || CFG || {};
  if (C.party && C.party.on) return "support";
  if (C.assist && C.assist.on) return "assist";
  if (C.fish && C.fish.on) return "fishing";
  return "farmer";
}
function visibleGroups() {
  const hide = UI.showAll ? [] : (ROLE_HIDES[roleOf()] || []);
  return GROUPS.filter(([k]) => !hide.includes(k));
}
function setupHTML() {
  const cards = visibleGroups().map(([k, l, s]) => [k, l, s, cardsFor(k)]);
  const hidden = GROUPS.length - cards.length;
  const idx = cards.map(([k, l, , cs]) => `<div class="it${UI.group === k ? " on" : ""}" data-action="jump" data-arg="${k}"><i></i><span>${l}</span><span class="c">${cs.length}</span></div>`).join("");
  const gbtns = (k) => pendingCount(k) ? `<span class="pair gh-actions"><span class="pill amber">${pendingCount(k)} pending</span><span class="btn ac sm" data-gapply="${k}">Apply</span><span class="btn sm" data-grevert="${k}">Revert</span></span>` : "";
  const groups = cards.map(([k, l, s, cs]) => `<div class="group${pendingCount(k) ? " dirty" : ""}" id="g-${k}" data-group="${k}"><div class="gh"><span class="t">${l}</span><span class="s">${s}</span>${gbtns(k)}</div>${cs.map(cardBox).join("")}</div>`).join("");
  const all = `<div class="it all" data-action="show-all"><i></i><span>${UI.showAll ? "only my role's groups" : "show all (" + hidden + " hidden)"}</span></div>`;
  return `<div class="setup"><div class="index">${idx}${hidden || UI.showAll ? all : ""}</div><div class="stack">${groups}</div></div>`;
}

// search: hide cards that don't mention the text (title, labels, hints); open "more" while searching
function applySearch() {
  const q = UI.q.trim().toLowerCase();
  for (const cardEl of document.querySelectorAll(".setup .card")) {
    let hit = !q;
    if (q) {
      const t = (cardEl.querySelector(".h .t") || {}).textContent || "";
      hit = t.toLowerCase().includes(q) || [...cardEl.querySelectorAll("[data-search]")].some(r => r.getAttribute("data-search").toLowerCase().includes(q));
      if (hit) { const m = cardEl.querySelector(".more"); if (m) m.classList.add("open"); }
    }
    cardEl.classList.toggle("hidden", !hit);
  }
  for (const g of document.querySelectorAll(".setup .group")) {
    g.classList.toggle("hidden", !!q && !g.querySelector(".card:not(.hidden)"));
  }
}
function updateIndexActive() {
  const c = $("#content"); if (!c || UI.mode !== "setup") return;
  const top = c.getBoundingClientRect().top + 40;
  let cur = "";
  for (const g of c.querySelectorAll(".group:not(.hidden)")) {
    if (g.getBoundingClientRect().top <= top) cur = g.getAttribute("data-group"); else break;
  }
  if (!cur) { const f = c.querySelector(".group:not(.hidden)"); cur = f ? f.getAttribute("data-group") : ""; }
  if (cur !== UI.group) {
    UI.group = cur;
    for (const it of document.querySelectorAll(".index .it")) it.classList.toggle("on", it.getAttribute("data-arg") === cur);
  }
}
let _scrollT = null;
function onContentScroll() { if (_scrollT) return; _scrollT = setTimeout(() => { _scrollT = null; updateIndexActive(); }, 80); }

// ---- the alert switches (Setup > Alerts); the ids are alerts.ALERT_KINDS -------------------
const ALERT_SWITCHES = [
  ["gear", "Gear picked up", "a weapon, armor or jewelry reached the bag"],
  ["player_nearby", "Player nearby", "a stranger within the Stranger alert distance (Safety)"],
  ["chat_pending", "Whisper waiting", "someone whispered you; the reply box stays in the panel either way"],
  ["pause", "Bot paused", "the second message after a GM, teleport, death or stuck alert, and any pause you press yourself. Off = one message for those instead of two"],
  ["stopped", "Farming stopped", "the bot stopped by itself, e.g. out of potions"],
  ["gm_visible", "GM on the radar", "the bot still pauses with this off"],
  ["gm_whisper", "GM whisper", "the bot still pauses with this off"],
  ["teleport", "Teleported", "moved far in one hop; the bot still pauses with this off"],
  ["death", "Death", "whether the bot pauses is 'On death' under Safety"],
  ["stuck", "Stuck", "could not walk free; the bot still pauses with this off"],
];
const PANEL_ALERT_SWITCHES = [                   // these never go to Telegram
  ["resume", "Bot resumed", "panel only"],
  ["whisper_out", "Whisper sent", "panel only"],
  ["unknown_mob", "New monster", "panel only"],
  ["break_start", "Break started", "panel only"],
];
const CHAT_SWITCHES = [["all", "All"], ["party", "Party"], ["clan", "Clan"], ["alliance", "Alliance"], ["shout", "Shout"], ["trade", "Trade"]];

// ---- cards per group: composed from the subject blocks -----------------------------------
function cardsFor(g) {
  const from = (src, ...ids) => blocks(src).filter(c => !ids.length || ids.includes(c.id || c.title));
  const role = roleOf();
  switch (g) {
    case "character": return [...blocks("profiles"), roleCard(role),
      ...(role === "assist" ? blocks("assist") : []), ...(role === "fishing" ? blocks("fishing") : [])];
    case "fighting": return [...blocks("combat"), ...from("targeting", "Targeting", "Never attack", "Beast farm")];
    case "alive": return [...blocks("support"), ...from("items", "Potions & herbs", "Cures", "Emergency items", "Timed buff items", "Soulshots to watch")];
    case "mp": return from("items", "mp");
    case "party": return role === "support" ? blocks("party") : [...from("party", "Partner", "Farmer: fighting next to a support"), ...from("party", "Support: heal, recharge, resurrect", "Party buffs")];
    case "summon": return blocks("summon");
    case "loot": return [...from("targeting", "Loot"), ...blocks("spoiler")];
    case "where": return blocks("movement");
    case "safety": return [...blocks("safety"), ...blocks("copilot")];
    case "alerts": return blocks("alerts");
    case "advanced": return blocks("rules");
  }
  return [];
}
function roleCard(role) {
  const opt = (v, l, d) => `<div class="role${role === v ? " on" : ""}" data-role="${v}"><div class="n">${l}</div><div class="s">${d}</div></div>`;
  return { title: "Role", sub: "what this character does -- the groups below follow it",
    rows: [`<div class="roles">${opt("farmer", "Farmer", "hunts on its own or with a support")}${opt("support", "Party support", "follows, buffs, heals, recharges")}${opt("assist", "Assist", "you play, the bot does the chores")}${opt("fishing", "Fishing", "fishes and defends")}</div>`] };
}

// ---- the subject blocks (the cards themselves) ------------------------------------------
function blocks(g) {
  const C = CFG, A = C.adv || {}, SP = C.spac || {};
  if (g === "profiles") return [profilesCard()];

  if (g === "combat") return [
    { title: "Combat mode", rows: [
      rowHTML([fToggle("sum.melee", !!(C.sum && C.sum.melee), "melee (weapon)", "caster (skills only)")], { label: "Fighting style", hint: "Melee = swing the weapon between skills (fighters/daggers) — this is what keeps a fighter hitting when out of MP. Caster = skills only, never weapon-attack." }),
      rowHTML([fToggle("sum.player_attack", (C.sum && C.sum.player_attack) !== false, "I attack", "summon only")], { label: "Player attacks", hint: "OFF = summon-only: you cast no attack skills, the summon deals the damage (you still debuff / heal / buff)." }),
      rowHTML([fToggle("sum.pole", !!(C.sum && C.sum.pole), "polearm (hits several)", "single target")], { label: "Weapon", hint: "a POLE swing hits the target plus every monster within your reach that is inside a 120° cone in FRONT of you (max 4 extra). With this on the bot faces the mob that catches the most, and steps back when they have surrounded you so they re-form in front." }),
      ...(C.sum && C.sum.pole ? [rowHTML([fNum("reach", "sum.pole_radius", C.sum.pole_radius == null ? 80 : C.sum.pole_radius, "units"), fNum("from", "sum.pole_min", C.sum.pole_min == null ? 2 : C.sum.pole_min, "mobs"), fNum("step back", "sum.pole_back", C.sum.pole_back == null ? 180 : C.sum.pole_back, "units"), fNum("let them close", "sum.pole_gather", C.sum.pole_gather == null ? 1.3 : C.sum.pole_gather, "s")], { label: "Polearm", hint: "reach = your weapon's range (a pole is ~80); the step back happens only from this many monsters and only when a swing would not already catch them all; 0 units = never step" })] : []),
      rowHTML((C.dcats || []).filter(([k]) => ["cancel", "paralysis", "sleep", "fear", "silence", "stun", "root"].includes(k)).map(([k, l]) => fToggle("intr." + k, !!(C.intr && C.intr[k]), l, l)), { label: "Interrupt casters", hint: "a monster casting one of these at you or the summon is targeted the moment its cast starts (the game broadcasts every cast), so the summon / you hit it before the cast lands -- damage breaks a monster's cast. Cancel is what strips your buffs in the catacombs." }),
    ], more: [
      rowHTML([fNum("s", "adv.attack_period", A.attack_period, "")], { label: "Attack skill period", hint: "minimum time between two attack skills" }),
      rowHTML([fNum("s", "adv.min_skill", A.min_skill, "")], { label: "Min skill period", hint: "safety floor for any cast — too low can crash the client" }),
      rowHTML([fNum("s", "adv.cast_hold", A.cast_hold, "")], { label: "Cast hold (anti-cancel)", hint: "no target change while a cast is in flight" }),
      rowHTML([fNum("s", "adv.combat_hold", A.combat_hold, "")], { label: "Combat hold", hint: "how long after taking damage we still count as 'under attack'" }),
      rowHTML([fNum("units", "adv.add_range", A.add_range, "")], { label: "Defend within", hint: "a monster hitting you inside this range is fought back (add range)" }),
      rowHTML([fToggle("adv.only_hostile", A.only_hostile !== false, "hostiles only", "any")], { label: "Attack only hostiles" }),
      rowHTML([fNum("max", "adv.care_streak", A.care_streak == null ? 2 : A.care_streak, "in a row")], { label: "Survival budget", hint: "how many potions / heals / item uses may run back to back before the fight loop MUST get a turn (targeting, pet attack). 0 = uncapped -- that was the 'keeps healing, never targets' death" }),
    ] },
    { title: "Attack skills", sub: "rotated top to bottom while fighting", addLabel: "+ Add attack skill", addKey: "atk",
      empty: C.atk.length ? "" : "No attack skills yet — add one.", warn: dupWarn(C.atk),
      rows: C.atk.map((r, i) => rowHTML([fToggle("atk." + i + ".on", r.on !== false, "on", "off"), fDrop("atk" + i, "skills", "atk." + i + ".s", r.s), fNum("cd", "atk." + i + ".cd", r.cd, "s"), fNum("finisher <", "atk." + i + ".fin", r.fin, "%")], { index: pad(i), i, reorderKey: "atk", removeKey: "atk", info: skillHint(r.s), condPath: "atk." + i + ".cond", conds: r.cond })) },
    { title: "Debuffs", sub: "cast once each on every newly-targeted monster", addLabel: "+ Add debuff", addKey: "deb",
      empty: C.deb.length ? "" : "No debuffs — the bot will just attack.",
      rows: C.deb.map((r, i) => rowHTML([fToggle("deb." + i + ".on", r.on !== false, "on", "off"), fDrop("deb" + i, "skills", "deb." + i + ".s", r.s), fNum("cd", "deb." + i + ".cd", r.cd, "s")], { index: pad(i), i, reorderKey: "deb", removeKey: "deb", info: skillHint(r.s), condPath: "deb." + i + ".cond", conds: r.cond })) },
  ];

  if (g === "support") return [
    { title: "Toggles", sub: "skills that stay on until pressed again, like Soul Cry or a stance: kept on from what the buff bar shows, never pressed while already on", addLabel: "+ Add toggle", addKey: "tog", warn: dupWarn(C.tog),
      note: "A row switched off = the bot leaves that skill alone. With an 'only if' condition the skill is turned off when it stops being true, and back on when it holds again: 'my MP % > 30' saves your MP.",
      rows: C.tog.map((r, i) => rowHTML([fToggle("tog." + i + ".on", r.on !== false, "on", "off"), fDrop("tog" + i, "skills", "tog." + i + ".s", r.s)], { index: pad(i), i, reorderKey: "tog", removeKey: "tog", info: skillHint(r.s), condPath: "tog." + i + ".cond", conds: r.cond })) },
    { title: "Buffs", sub: "keep yourself / the summon buffed", addLabel: "+ Add buff", addKey: "buf",
      rows: C.buf.map((r, i) => rowHTML([fToggle("buf." + i + ".on", r.on !== false, "on", "off"), fDrop("buf" + i, "skills", "buf." + i + ".s", r.s), fSeg("buf." + i + ".tg", r.tg, ["Self", "Summon"]), fNum("recast", "buf." + i + ".cd", r.cd, "s")], { index: pad(i), i, reorderKey: "buf", removeKey: "buf", info: skillHint(r.s), condPath: "buf." + i + ".cond", conds: r.cond })),
      more: [
        rowHTML([fNum("%", "adv.buff_min_mp", A.buff_min_mp, "MP")], { label: "Don't buff below MP" }),
        rowHTML([fNum("s", "adv.buff_refresh", A.buff_refresh, "")], { label: "Recast buff when under", hint: "a skill-id buff is recast when the buff bar shows less than this left" }),
        rowHTML([fToggle("adv.combat_buffs", A.combat_buffs !== false, "also mid-fight", "between fights only")], { label: "Self buffs", hint: "also mid-fight = a self buff that needs no target (Rage, War Cry...) is cast again as soon as it runs out, even with monsters around -- it never changes your target. Buffs cast on a target (Might...) still wait for a quiet moment. Between fights only = the old rule: nothing within the add range." }),
        rowHTML([fToggle("adv.dance_rounds", A.dance_rounds !== false, "all together", "one by one")], { label: "Dances & songs", hint: "all together = while ANY of your dances / songs is still on, none is cast; once they have ALL run out, the bot dances / sings the whole set back to back (Bladedancer, Swordsinger). The 'Recast buff when under' value does not apply to them." }),
        rowHTML([fNum("s", "adv.buff_cast", A.buff_cast, "")], { label: "Pause after each buff/heal" }),
      ] },
    { title: "Heals / emergency casts", sub: "fire when YOUR HP drops — list order is priority", addLabel: "+ Add emergency cast", addKey: "heal",
      note: 'Target "Enemy" is for drains — a lifesteal nuke both heals you and kills faster.',
      rows: C.heal.map((r, i) => rowHTML([fToggle("heal." + i + ".on", r.on !== false, "on", "off"), fDrop("heal" + i, "skills", "heal." + i + ".s", r.s), fSeg("heal." + i + ".tg", r.tg, ["Self", "Enemy", "None"]), fNum("cast below", "heal." + i + ".hp", r.hp, "% HP"), fNum("every", "heal." + i + ".cd", r.cd == null ? 3 : r.cd, "s")], { index: pad(i), i, reorderKey: "heal", removeKey: "heal", info: skillHint(r.s), condPath: "heal." + i + ".cond", conds: r.cond })) },
    { title: "Rest heals", sub: "top-up heals cast when idle, between fights", addLabel: "+ Add rest heal", addKey: "rheal",
      empty: (C.rheal || []).length ? "" : "No rest heals.",
      rows: (C.rheal || []).map((r, i) => rowHTML([fToggle("rheal." + i + ".on", r.on !== false, "on", "off"), fDrop("rh" + i, "skills", "rheal." + i + ".s", r.s), fNum("cast below", "rheal." + i + ".hp", r.hp, "% HP"), fNum("cooldown", "rheal." + i + ".cd", r.cd, "s")], { index: pad(i), i, removeKey: "rheal", info: skillHint(r.s) })) },
  ];

  if (g === "items") {
    const pot = (lab, key, tag) => rowHTML([fToggle("pot." + key + ".on", C.pot[key].on !== false, "on", "off"), fDrop("pot" + key, "items", "pot." + key + ".i", C.pot[key].i, true), fNum("use below", "pot." + key + ".p", C.pot[key].p, "% " + tag),
      ...(C.pot[key].i && LIVE && LIVE.stock && LIVE.stock[C.pot[key].i] !== undefined ? [fRead(LIVE.stock[C.pot[key].i] > 0 ? "×" + LIVE.stock[C.pot[key].i] + " in bag" : "×0 — none in bag")] : [])], { label: lab });
    return [
      { title: "Potions & herbs", sub: "picked from your bag / the ground", rows: [pot("HP potion", "hp", "HP"), pot("MP potion", "mp", "MP"), pot("CP potion", "cp", "CP"),
          rowHTML([fToggle("pot.herbs", C.pot.herbs !== false, "on", "off"), fNum("within", "pot.herb_range", C.pot.herb_range == null ? 200 : C.pot.herb_range, "units")], { label: "Herbs", hint: "when HP is under the HP-potion threshold and a Herb of Life (any grade) lies this close, walk over and pick it up -- even mid-fight; the attack is re-clicked after. Herbs of Mana: see the next row. A support bot (Party support on) walks up to 500 for a herb, since the drops lie where the farmer kills -- never while someone needs a heal." })],
        more: [rowHTML([fNum("re-use the same potion every", "pot.cd", C.pot.cd == null ? 12 : C.pot.cd, "s")], { label: "Potion cooldown", hint: "healing potions heal over ~15 s — drinking another while one is running only wastes it" })] },
      { id: "mp", title: "Resting for MP", sub: "when to stop and get MP back -- alone or as a pair", rows: [
          rowHTML([fNum("sit below", "pot.rest_mp_at", C.pot.rest_mp_at || 0, "% MP"), fNum("stand at", "pot.rest_mp_to", C.pot.rest_mp_to == null ? 80 : C.pot.rest_mp_to, "% MP"), fToggle("pot.rest_mp_party", C.pot.rest_mp_party !== false, "wait for the party's recharge", "sit even in a party")], { label: "Rest for MP", hint: "after the fight: under 'sit below' you stop pulling. With a recharger near that still has MP to give (and the toggle on) you wait STANDING for its recharges up to 'stand at' -- seconds, not minutes; otherwise you rest (sit) until 'stand at'. 0 = never. A monster coming close stands you up at once." }),
          rowHTML([fNum("rest until the pool is", "pot.rest_pool_to", C.pot.rest_pool_to || 0, "% MP")], { label: "Party MP pool", hint: "for a nuker + recharger pair (0 = off). You rest only when YOU are under 'sit below' AND the recharger is under its own 'keep' line (Party & team > Recharge) -- it then heals only. The rest lasts until your MP plus the MP of the party members near you, added up, is at this %, and never ends while the recharger is still under its keep line. A recharger nearly dry (under 10 %) starts the rest too. While you rest it stands up to cast its MP channel skill whenever that is ready." }),
          rowHTML([`<span class="mono">${(C.pot.rest_spot || []).length >= 2 ? C.pot.rest_spot[0] + ", " + C.pot.rest_spot[1] : "none -- sit where I am"}</span>`, `<span class="btn ac" data-action="rest-spot" data-arg="here">Set = my position</span>`, (C.pot.rest_spot || []).length >= 2 ? `<span class="btn" data-action="rest-spot" data-arg="clear">Clear</span>` : ""], { label: "Rest spot", hint: "a SAFE place on open, flat ground near the hunt (no monsters walk by, nothing to get stuck on): stand there in game and press Set. Every rest walks there, sits, and walks back. Empty = sit where you are. A support (role Party support) sits down beside you and stands up whenever someone needs a heal." }),
          rowHTML([fDrop("pinv", "skills", "pot.invocation_id", C.pot.invocation_id || 0, true), fNum("below", "pot.invocation_at", C.pot.invocation_at == null ? 30 : C.pot.invocation_at, "% MP"), fNum("channel", "pot.invocation_time", C.pot.invocation_time == null ? 30 : C.pot.invocation_time, "s")], { label: "MP channel skill", info: skillHint(C.pot.invocation_id || 0), hint: "Invocation (elder / recharger): cast when MP is under this and nobody needs you -- no one under the heal line, nothing hitting you, (farming) no fight and no monster near. Then the bot stands completely STILL for the channel: no follow, no buffs, no loot -- any move cancels it. It breaks off only when someone needs a heal or you are hit. Uses the server's reuse (15 min). Do NOT also put it in the buff list or a rule." }),
          rowHTML([fNum("pick below", "pot.herb_mp_at", C.pot.herb_mp_at == null ? 50 : C.pot.herb_mp_at, "% MP"), fToggle("pot.herb_support_first", C.pot.herb_support_first !== false, "support first", "whoever is closest")], { label: "Herbs of Mana", hint: "a Herb of Mana (or Recovery) is picked up when MP is under this (0 = never). Support first = a FARMING character leaves the mana herbs -- in its loot too -- to a party member nearby that needs MP more: the elder / recharger (a bot in Party support mode) or anyone with less MP than you. Once the support is full again, the farmer takes them as before." })] },
      { title: "Timed buff items", sub: "consumables re-used on a timer — set the interval a little under the real duration", addLabel: "+ Add buff item", addKey: "bitems",
        empty: C.bitems.length ? "" : "No timed items.",
        rows: C.bitems.map((r, i) => rowHTML([fDrop("bi" + i, "items", "bitems." + i + ".i", r.i), fNum("every", "bitems." + i + ".iv", r.iv, "min"), fToggle("bitems." + i + ".on", r.on, "on", "off"),
          ...(r.i ? [fCountdown(r.i), fRecast(r.i)] : [])], { index: pad(i), i, removeKey: "bitems" })) },
      { title: "Cures", sub: "remove a debuff the moment it shows on you or on the summon", addLabel: "+ Add cure", addKey: "cures",
        empty: (C.cures || []).length ? "" : "No cures. Poison, bleed and wind shackle are the ones that drain you.",
        note: "Pick a debuff CATEGORY (poison, bleed, paralysis, ...): every skill of that kind from the server's own skill files counts -- a monster's Poison and a player's Poison alike. 'a specific effect id' is the manual way (hover a buff chip while the debuff is on). Paralysis and stun block every command on the server, so a cure for them lands only after they wear off; the cast interrupt (Fighting) is what stops them.",
        rows: (C.cures || []).map((r, i) => rowHTML([
          fToggle("cures." + i + ".on", r.on !== false, "on", "off"),
          fSegV("cures." + i + ".who", r.who || "me", [["me", "on me"], ["summon", "on the summon"]]),
          fSelect("cures." + i + ".cat", r.cat || "", [["", "a specific effect id…"]].concat((C.dcats || []).map(([k, l]) => [k, l]))),
          ...(r.cat ? [] : [fNum("effect id", "cures." + i + ".eff", r.eff, ""), liveEffectPick("cures." + i + ".eff", r.who)]),
          fSegV("cures." + i + ".kind", r.kind || "self", [["self", "I cast on myself"], ["summon", "I cast on the summon"], ["petskill", "servitor action"], ["item", "use item"]]),
          r.kind === "item" ? fDrop("cu" + i, "items", "cures." + i + ".id", r.id, true) : r.kind === "petskill" ? fNum("action id", "cures." + i + ".id", r.id, "") : fDrop("cu" + i, "skills", "cures." + i + ".id", r.id, true),
          fNum("every", "cures." + i + ".cd", r.cd, "s")], { index: pad(i), i, removeKey: "cures", info: (r.kind === "self" || r.kind === "summon") ? skillHint(r.id) : "" })) },
      { title: "Emergency items", sub: "used when YOUR HP drops — e.g. an escape scroll at 15%. Most urgent (lowest %) fires first.", addLabel: "+ Add emergency item", addKey: "eitems",
        empty: (C.eitems || []).length ? "" : "No emergency items.",
        rows: (C.eitems || []).map((r, i) => rowHTML([fDrop("ei" + i, "items", "eitems." + i + ".i", r.i), fNum("use below", "eitems." + i + ".hp", r.hp, "% HP"), fNum("cooldown", "eitems." + i + ".cd", r.cd, "s"), fToggle("eitems." + i + ".st", !!r.st, "then STOP the farm", "keep farming")], { index: pad(i), i, removeKey: "eitems", hint: "'then STOP' is for an escape scroll: after it you are in town, so the farm stops and 'After an automatic stop' (Safety) decides whether to log off. Off = a heal item: keep fighting." })) },
      { title: "Soulshots to watch", sub: "the game auto-fires shots itself — this only raises an alert when none are left",
        rows: [rowHTML([fChips("shots", C.shots || [], "items", "none watched"), fDrop("shot", "items", "+shots", 0)], { label: "Watching" })] },
    ];
  }

  if (g === "summon") {
    const su = C.sum;
    return [
      { title: "Servitor control", sub: "off unless enabled — a separate subsystem", rows: [
        rowHTML([fToggle("sum.on", su.on, "enabled", "disabled")], { label: "Enable summon control", hint: "tank with the summon, keep it healed and buffed, resummon if it dies" }),
        rowHTML([fDrop("sum1", "skills", "sum.skill", su.skill, true), fToggle("sum.resummon", su.resummon, "resummon on death", "never resummon")], { label: "Summon skill", info: skillHint(su.skill) }),
        rowHTML([fToggle("sum.attack", su.attack, "attacks my target", "off")], { label: "Send summon to attack", hint: "the summon tanks the monster you are fighting" }),
      ], more: [
        rowHTML([fNum("s", "spac.attack_period", SP.attack_period, "")], { label: "Pet re-attack every" }),
        rowHTML([fNum("s", "spac.resummon_cd", SP.resummon_cd, "")], { label: "Resummon cooldown" }),
        rowHTML([fNum("s", "spac.resummon_hold", SP.resummon_hold, "")], { label: "Resummon cast hold" }),
        rowHTML([fNum("s", "spac.heal_cd", SP.heal_cd, "")], { label: "Summon heal cooldown" }),
        rowHTML([fNum("s", "spac.recharge_cd", SP.recharge_cd, "")], { label: "Master recharge cooldown" }),
        rowHTML([fNum("s", "spac.period", SP.period, "")], { label: "Min between summon commands" }),
        rowHTML([fNum("s", "spac.stuck", SP.stuck, "")], { label: "Summon give-up", hint: "abandon a mob when the summon is neither closing on it nor damaging it for this long" }),
      ] },
      { title: "Summon buffs (controller)", sub: "PLAYER skills that buff the summon, recast on a timer (reset when a fresh summon appears)",
        addLabel: "+ Add summon buff", addKey: "sum.buffs",
        empty: (su.buffs || []).length ? "" : "None. (A buff in Staying alive with target Summon is buff-aware instead; use either.)",
        rows: (su.buffs || []).map((r, i) => rowHTML([fDrop("sb" + i, "skills", "sum.buffs." + i + ".a", r.a), fNum("every", "sum.buffs." + i + ".cd", r.cd, "s"), fSeg("sum.buffs." + i + ".tg", r.tg, ["auto-apply", "select summon first"])], { index: pad(i), i, removeKey: "sum.buffs", info: skillHint(r.a) })) },
      { title: "Keeping it alive", rows: [
        rowHTML([fDrop("sum2", "skills", "sum.heal", su.heal, true), fNum("heal <", "sum.hpct", su.hpct, "%"), fNum("emergency <", "sum.epct", su.epct, "%"), fNum("every", "spac.heal_cd", SP.heal_cd, "s")], { label: "Summon heal", info: skillHint(su.heal), hint: "'emergency' heals even when the summon is idle; above it an idle summon is sent at the next mob first" }),
        rowHTML([fNum("action id", "sum.rech", su.rech, ""), fNum("my MP <", "sum.mppct", su.mppct, "%")], { label: "Master recharge", hint: "the servitor's recharge as its ACTION id (the number the client sends, NOT the skill id)" }),
      ] },
      { title: "Summon offensive skills", sub: "the SERVITOR's own skills, by ACTION id (NOT the skill id — capture it with the message dumper)",
        addLabel: "+ Add summon skill", addKey: "sum.off",
        empty: su.off.length ? "" : "No summon skills — it will only auto-attack.",
        rows: su.off.map((r, i) => rowHTML([fNum("action id", "sum.off." + i + ".s", r.s, ""), fNum("every", "sum.off." + i + ".cd", r.cd == null ? 5 : r.cd, "s")], { index: pad(i), i, removeKey: "sum.off" })) },
      { title: "Positioning", rows: [
        rowHTML([fToggle("sum.follow", su.follow, "trailing it", "approach mobs myself")], { label: "Follow the summon", hint: "walking onto the mob is what makes it aggro YOU — following keeps the summon between you and the fight" }),
        rowHTML([fSlider("sum.fdist", su.fdist, 40, 600, 10, su.fdist + " units")], { label: "Follow distance" }),
        rowHTML([fSlider("sum.engage", su.engage, 0, 3000, 50, su.engage ? su.engage + " units" : "no cap")], { label: "Engage range", hint: "do not let it run to mobs farther than this — try ~1200" }),
      ] },
    ];
  }

  if (g === "spoiler") return [
    { title: "Spoil", sub: "cast once at the start of every fight", rows: [
      rowHTML([fToggle("spoil.on", C.spoil.on, "enabled", "disabled"), fDrop("sp", "skills", "spoil.skill", C.spoil.skill, true)], { label: "Spoiler", info: skillHint(C.spoil.skill) }),
      rowHTML([fToggle("spoil.auto_sweep", C.spoil.auto_sweep !== false, "on", "off")], { label: "Auto-sweep spoiled corpses", hint: "after a kill, automatically cast Sweeper on the corpse — only if the spoil landed (blue glow)" }),
      rowHTML([fSelect("spoil.mode", C.spoil.mode || "auto", [["auto", "auto: festival for a group, Spoil for a single"], ["festival", "festival only (no MP = no spoil, never plain Spoil)"], ["spoil", "plain Spoil only"]])], { label: "Which spoil", hint: "GROUP farming: 'festival only' -- the AoE spoil or nothing; when MP is short the mob is fought unspoiled and the next group gets the festival once MP is back. 'auto' falls back to plain Spoil on singles or when the festival is unaffordable." }),
      rowHTML([fDrop("spf", "skills", "spoil.festival", C.spoil.festival || 0, true), fSlider("spoil.festival_min", C.spoil.festival_min || 3, 1, 12, 1, (C.spoil.festival_min || 3) + " mobs")], { label: "Spoil Festival", info: skillHint(C.spoil.festival || 0), hint: "the AoE spoil (Spoil Festival, 302): cast INSTEAD of Spoil when at least this many live monsters stand within 200 units of the target. Leave the skill empty to always use plain Spoil." }),
      rowHTML([fToggle("spoil.sweep_each", !!C.spoil.sweep_each, "after each kill (solo)", "when the fight is over (group)")], { label: "Sweep timing", hint: "SOLO spoiling: your kill is swept the moment it dies, even with other monsters on you (only while HP is above 40%). GROUP spoiling: every sweep waits until nothing is hitting you -- safety first, the corpses are swept together afterwards." }),
      rowHTML([fToggle("spoil.sweep_all", C.spoil.sweep_all !== false, "on", "off"), fSlider("spoil.sweep_all_range", C.spoil.sweep_all_range || 300, 60, 1500, 20, (C.spoil.sweep_all_range || 300) + " units")], { label: "Sweep every spoiled corpse", hint: "after your kill, walk to and sweep every other spoiled corpse within this range before looting or taking the next monster — the rest of a Spoil Festival pull" }),
    ], more: [
      rowHTML([fNum("within", "spoil.range", C.spoil.range, "units")], { label: "Spoil range", hint: "Spoil is short-range — the bot waits until you're this close (or already hitting the mob) before casting it" }),
      rowHTML([fNum("give up after", "spoil.timeout", C.spoil.timeout, "s")], { label: "Corpse-cast timeout" }),
      rowHTML([fDrop("sweepid", "skills", "spoil.sweep_id", C.spoil.sweep_id, true)], { label: "Sweeper skill", info: skillHint(C.spoil.sweep_id), hint: "cast by auto-sweep on a spoiled corpse; Sweeper is 42 on Interlude" }),
    ] },
    { title: "Corpse skills", sub: "cast on the corpse after the kill, in order (Sweeper, Corpse Life Drain…)", addLabel: "+ Add corpse skill", addKey: "spoil.corpse",
      empty: C.spoil.corpse.length ? "" : "No corpse skills. (With spoiler on, Sweeper is automatic.)",
      note: "Each corpse skill can carry conditions (\"Only if\"): e.g. Corpse Life Drain only if my HP < 80%. Behavior rules of kind \"I cast skill\" need a LIVE target, so they never fire on a corpse -- use these rows for corpse casts.",
      rows: C.spoil.corpse.map((r, i) => rowHTML([fDrop("cs" + i, "skills", "spoil.corpse." + i + ".s", r.s)], { index: pad(i), i, reorderKey: "spoil.corpse", removeKey: "spoil.corpse", info: skillHint(r.s), condPath: "spoil.corpse." + i + ".cond", conds: r.cond })) },
    { title: "Which monsters to spoil",
      sub: ((C.spoil.npcs || []).length ? "⚠ spoiling ONLY these " + C.spoil.npcs.length + " — empty the list to spoil everything" : "spoiling ALL monsters (add some to restrict)") + ((C.spoil.skip || []).length ? " · never: " + C.spoil.skip.length : ""),
      rows: [rowHTML([fChips("spoil.npcs", C.spoil.npcs || [], "mobs", "all monsters"), fDrop("spadd", "mobs", "+spoil.npcs", 0)], { label: (C.spoil.npcs || []).length ? "Spoil ONLY these" : "Restrict to…" }),
             rowHTML([fChips("spoil.skip", C.spoil.skip || [], "mobs", "none"), fDrop("spskip", "mobs", "+spoil.skip", 0)], { label: "Never spoil these", hint: "these monsters are still fought (and looted), just never spoiled -- also not counted towards a Spoil Festival. Wins over the list above." })] },
  ];

  if (g === "targeting") {
    const lt = C.loot;
    return [
      { title: "Targeting", rows: [
        rowHTML([fSlider("loot.maxTarget", lt.maxTarget, 300, 3000, 50, lt.maxTarget + " units")], { label: "Max target range", hint: "how far from the character a monster is looked for. With a farm area drawn on the Map, the area is the limit instead and this applies to nothing inside it." }),
        rowHTML([fSlider("loot.farm", lt.farm, 0, 6000, 100, lt.farm ? lt.farm + " units" : "anywhere")], { label: "Farm radius", hint: "0 = anywhere; otherwise only fight within this distance of the spot where you pressed START (or the patrol point)" }),
        rowHTML([fChips("loot.prio", lt.prio || [], "mobs", "nearest first"), fDrop("prio", "mobs", "+loot.prio", 0)], { label: "Prefer these first", hint: "monster priority: the NEAREST of these is engaged before anything else (the list order does not matter); other mobs only when none of these is reachable. Adding one here takes it off Never attack." }),
        rowHTML([fNearby("loot.prio")], { label: "", hint: "one click adds a monster from your radar" }),
        rowHTML([fToggle("loot.strict", !!lt.strict, "strictly the nearest", "co-pilot may vary")], { label: "Next target", hint: "ON = always the nearest reachable monster, looking again on the way there so a nearer one is not run past (a mob already hitting you or the summon still comes first). OFF = the co-pilot sometimes takes the 2nd-4th nearest so the pick does not look scripted." }),
      ], more: [
        rowHTML([fNum("units", "adv.max_z", A.max_z, "")], { label: "Max floor Z-diff", hint: "0 = off; ~150 rejects mobs on another catacomb floor" }),
        rowHTML([fNum("s", "adv.recenter", A.recenter, "")], { label: "Recenter after idle", hint: "radius mode: walk back to the center after this long with nothing to fight" }),
      ] },
      { title: "Never attack", sub: "the bot walks past everything on this list", rows: [
        rowHTML([fChips("loot.ex", lt.ex, "mobs", "nothing excluded"), fDrop("ex", "mobs", "+loot.ex", 0)], { label: "Excluded", hint: "adding one here takes it off Prefer these first" }),
        rowHTML([fNearby("loot.ex")], { label: "", hint: "one click adds a monster from your radar" }),
        rowHTML([fToggle("loot.raid", lt.raid, "on", "off"), fToggle("loot.chest", lt.chest, "on", "off")], { label: "Avoid raid bosses · chests" }),
        rowHTML([fToggle("loot.defend", lt.defend, "fight back", "ignore")], { label: "If one attacks me", hint: "if an excluded mob attacks you anyway, fight back instead of ignoring it" }),
        rowHTML([fToggle("loot.champ", !!lt.champ, "skip them", "attack")], { label: "Champion monsters", hint: "skip them = never pick a Champion as the next target; one that attacks you (or runs at you) is still fought back" }),
      ] },
      { title: "Beast farm", sub: "feed the young beasts until they grow, then kill them",
        note: "For the Beast Farm's Alpen Kookaburra / Buffalo / Cougar. A young beast is not attacked: the bot selects it and feeds it Golden or Crystal Spice from your bag. Every growth replaces it with a bigger beast that attacks you -- the bot keeps feeding that one (its own spice line) until it reaches the stage below, then kills it like any monster (spoil included). Other players' beasts are never touched. Carry plenty of spice: a later stage can take several.",
        rows: [
          rowHTML([fToggle("loot.beast", !!lt.beast, "on", "off")], { label: "Beast farm" }),
          rowHTML([fSelect("loot.beast_spice", lt.beast_spice || "auto", [["auto", "auto (whichever I carry more of)"], ["golden", "Golden Spice"], ["crystal", "Crystal Spice"]])], { label: "Spice", hint: "what the young beast is fed; it picks the line, and a grown beast always gets its own line's spice" }),
          rowHTML([fSelect("loot.beast_stage", String(lt.beast_stage || 3), [["1", "1 -- first growth (2x HP)"], ["2", "2 -- second growth (4x HP)"], ["3", "3 -- final form (8x HP, best drops)"]])], { label: "Kill at stage", hint: "feed until it has grown this far, then kill it" }),
          rowHTML([fNum("every", "loot.beast_every", lt.beast_every == null ? 2.5 : lt.beast_every, "s")], { label: "Feed", hint: "seconds between two spices on the same beast (a later stage grows on a chance, so it may take a few)" }),
        ] },
      { title: "Loot", rows: [
        rowHTML([fToggle("loot.on", lt.on, "on", "off")], { label: "Pick up drops" }),
        rowHTML([fSlider("loot.range", lt.range, 100, 1600, 50, lt.range + " units")], { label: "Loot range", hint: "must be ≥ your kill distance — a caster's drop lands a full cast-range away" }),
        rowHTML([fChips("loot.skip", lt.skip || [], "items", "everything is picked up"), fDrop("lskip", "items", "+loot.skip", 0)], { label: "Never pick up", hint: "drops the bot never walks for (a nuker's drops lie a cast-range away: e.g. the herbs you don't need). A Herb of Life is still taken when HP is low." }),
      ], more: [
        rowHTML([fNum("attempts", "loot.tries", lt.tries, "")], { label: "Tries per kill" }),
        rowHTML([fNum("s", "adv.loot_grace", A.loot_grace, "")], { label: "Loot grace after kill", hint: "keep waiting for the drop packet this long after a kill" }),
      ] },
    ];
  }

  if (g === "movement") {
    const W = C.wp || { on: false, points: [] };
    return [
      { title: "Patrol route", sub: "walk the loop nonstop — fight whatever you meet on the way, then carry on",
        note: "Stand where you want a point and press \"Add my position\". Needs at least 2 points. While patrolling the Farm radius (900 by default) travels with you: monsters within it are engaged, the walk resumes after the fight. A point you can't reach is skipped after 20 s of walking toward it (fights on the way do not count).",
        empty: W.points.length ? "" : "No route yet — walk somewhere and press \"Add my position\".",
        rows: [
          rowHTML([fToggle("wp.on", !!W.on, "patrolling", "single spot"), `<span class="btn ac" data-action="add-waypoint">+ Add my position</span>`], { label: "Walk the route" }),
          rowHTML([fSelect("wp.mode", W.mode || "pingpong", [["pingpong", "back and forth: 1 → 2 → 3 → 2 → 1"], ["loop", "loop: 1 → 2 → 3 → 1"]])], { label: "Order", hint: "back and forth for a line of points; loop for a circle where the last point is next to the first" }),
          ...W.points.map((p, i) => rowHTML([fNum("x", "wp.points." + i + ".x", p.x, "", true), fNum("y", "wp.points." + i + ".y", p.y, "", true)], { index: pad(i), i, removeKey: "wp.points" })),
        ] },
      { title: "Walking", rows: [
        rowHTML([fSlider("mv.approach", C.mv.approach, 0, 1400, 50, C.mv.approach ? C.mv.approach + " units" : "auto (600, shrinks when the server says too far)")], { label: "Approach range", hint: "caster: walk toward the target until within this range before casting; 'cannot see target' moves you round the obstacle" }),
        rowHTML([fSlider("mv.stuck", C.mv.stuck, 3, 60, 1, C.mv.stuck + "s")], { label: "Stuck timeout", hint: "abandon a monster you cannot damage or reach after this long" }),
        C.mv.geo_avail
          ? rowHTML([fToggle("mv.geo", C.mv.geo, "on", "off")], { label: "Use geodata", hint: "skip targets you can't actually reach (behind a wall / on another floor) and route around obstacles" })
          : rowHTML([`<div class="toggle dis"><div class="tr"></div><span class="tl">unavailable</span></div>`], { label: "Use geodata", hint: "Put Geodata.zip in the 'game files' folder (or set geodata_source) to enable this." }),
        rowHTML([fToggle("mv.map", !!C.mv.map, "recording", "off")], { label: "Geodata map (debug)", hint: "records where the bot walked, every leg it issued and every give-up, and shows the Map tab: the geodata cells around you with that trail drawn on top. Debugging only -- changes nothing in how the bot plays." }),
      ] },
    ];
  }

  if (g === "party") {
    const P = C.party || { on: false, enabled: false, follow: "leader", follow_distance: 180, cast_range: 550, heal: 0, heal_at: 70, heal_cd: 3, recharge: 0, recharge_at: 55, recharge_who: "all", recharge_cd: 4, buffs: [], cures: true, assist: "off", assist_range: 700, accept_from: "", protect: true, protect_at: 60 };
    const bl = P.buffs || [];
    return [
      { title: "Partner", sub: "who plays with whom -- set this up first, on BOTH bots",
        note: "Form the party by hand, or let a bot accept the invitation. Members are read from the party window, their buffs from the server, positions from the radar. Duo setup fills this whole group in one click.",
        rows: [
          rowHTML([duoControls(P)], { label: "Duo setup", hint: "ONE CLICK for a support + farmer pair: picks heals / critical heal / resurrect / recharge / buffs from the skills this character KNOWS, links the two bots (with or without a party), protect + wait-for-recharge on the farmer, and 'wait for a resurrection' on death for both. Fields you already set are kept unless 'replace' is ticked. With 'both bots' the partner's console is set up too." }),
          rowHTML([fText("party.accept_from", P.accept_from || "", "names, comma separated; * = anyone")], { label: "Accept invitations from", hint: "a party invitation from one of these names is accepted automatically -- in ANY mode, so set it on the main character's bot too" }),
          rowHTML([fText("party.companions", P.companions || "", "names, comma separated")], { label: "Help without a party", hint: "characters run by ANOTHER bot on this PC: that bot tells this one their HP, MP and buffs, so heal / recharge / buffs / follow work with no party at all. Set it on BOTH bots (the farmer's side gets protect and wait-for-recharge from it)." }),
        ] },
      { title: "Support: heal, recharge, resurrect", sub: "what the support (role Party support) does for the others",
        note: "Casting on a member selects them first, then casts; a member out of cast range is skipped, not chased.",
        rows: [
          rowHTML([fSelect("party.follow", P.follow || "leader", followChoices(P)), fNum("stay", "party.follow_distance", P.follow_distance, "units behind")], { label: "Follow", hint: "walk after the leader (routed) and stop this far short" }),
          rowHTML([fDrop("pcrit", "skills", "party.crit", P.crit || 0, true), fNum("below", "party.crit_at", P.crit_at == null ? 40 : P.crit_at, "% HP"), fNum("every", "party.crit_cd", P.crit_cd == null ? 2 : P.crit_cd, "s")], { label: "Critical heal", info: skillHint(P.crit || 0), hint: "a second, stronger heal: a member (or you) under this HP gets it FIRST, before the normal heal -- e.g. Greater Heal below 40 %, Battle Heal below 70 %" }),
          rowHTML([fDrop("pheal", "skills", "party.heal", P.heal || 0, true), fNum("below", "party.heal_at", P.heal_at, "% HP"), fNum("every", "party.heal_cd", P.heal_cd, "s")], { label: "Heal", info: skillHint(P.heal || 0), hint: "the lowest member under the threshold, within cast range" }),
          rowHTML([fDrop("prech", "skills", "party.recharge", P.recharge || 0, true), fNum("below", "party.recharge_at", P.recharge_at, "% MP"), fNum("up to", "party.recharge_to", P.recharge_to == null ? 90 : P.recharge_to, "%"), fNum("keep", "party.recharge_keep", P.recharge_keep == null ? 30 : P.recharge_keep, "% own MP"), whoSelect("party.recharge_who", P.recharge_who || "all", P.members)], { label: "Recharge", info: skillHint(P.recharge || 0), hint: "a member under the first value is recharged (one cast per cooldown, lowest first) until they reach the second -- a burst, then quiet. Keep = never recharge while YOUR OWN MP is under this: the rest is the heals' reserve (an elder that recharges itself dry cannot heal, and the pair has to sit for minutes)." }),
          rowHTML([fDrop("pres", "skills", "party.res", P.res || 0, true), fNum("retry after", "party.res_wait", P.res_wait == null ? 20 : P.res_wait, "s")], { label: "Resurrect", info: skillHint(P.res || 0), hint: "a dead member in cast range is resurrected (right after the critical heal); their bot accepts it when On death is 'wait for a resurrect' or 'hold' -- not 'stop'" }),
          rowHTML([fNum("cast range", "party.cast_range", P.cast_range, "units"), fToggle("party.cures", P.cures !== false, "on", "off")], { label: "Range / cures", hint: "cures: your Cures list (Staying alive) is cast on a member carrying that debuff" }),
          rowHTML([fSelect("party.assist", P.assist || "off", [["off", "no"], ["leader", "take the leader's target"]]), fNum("within", "party.assist_range", P.assist_range, "units"), fToggle("party.attack", !!P.attack, "and cast my attack skills on it", "select only")], { label: "Assist", hint: "select what the leader is fighting; with 'cast my attack skills' the support casts its own attack rotation (Skills > Attack) on it once cures, heal, recharge, follow and buffs are all satisfied" }),
        ] },
      { title: "Farmer: fighting next to a support", sub: "what the farming character does for its partner",
        note: "The farmer also stops pulling and walks back when its support falls more than 900 units behind (stuck on the terrain), and farms on once it is near again. When it rests for MP is set in MP & resting.",
        rows: [
          rowHTML([fToggle("party.protect", P.protect !== false, "on", "off"), fNum("switch under", "party.protect_at", P.protect_at == null ? 60 : P.protect_at, "% HP")], { label: "Protect members", hint: "the FARMING bot (the leader): a party member's HP dropping -> engage the mob on them right away; mid-fight it switches when the member is under this HP (or its own mob is still untouched)" }),
          rowHTML([fToggle("party.hold_dead", P.hold_dead !== false, "defend only", "farm on"), fNum("at most", "party.hold_dead_max", P.hold_dead_max == null ? 300 : P.hold_dead_max, "s")], { label: "Partner dead", hint: "the FARMING bot: while a party member / linked partner is dead it pulls nothing new and only defends, until they are back up (resurrected, or back from town) or the time runs out" }),
          rowHTML([fToggle("party.heal_in_farm", !!P.heal_in_farm, "heal members too", "support only")], { label: "While farming", hint: "heal members too = a FARMING character (Party support off -- e.g. a summoner with a bladedancer) also casts the Heal / Critical heal above on a party member or linked companion under its line. The mob stays your target: it is re-selected right after the heal, and the summon keeps attacking. Your own HP is the Low-HP list's job." }),
        ] },
      { title: "Party buffs", sub: P.rounds !== false ? "in ROUNDS: the moment one runs low, every member gets their whole set, one member after the other" : "recast on a member when missing or about to run out",
        addLabel: "+ Add buff", addKey: "party.buffs",
        empty: bl.length ? "" : "No party buffs yet.",
        rows: [rowHTML([fToggle("party.rounds", P.rounds !== false, "full rounds", "one at a time"), fNum("top up under", "party.top_up", P.top_up == null ? 50 : P.top_up, "% left"), `<span class="btn ac" data-rebuff="1">Rebuff now</span>`], { label: "Buffing", hint: "full rounds = when any buff on anyone is missing or under its 'refresh under' time, the buffer starts a round: member 1 gets every buff they need, then member 2, and so on until done; buffs with less than the top-up share of their time left are recast in the same round, so next time they all run out together. Rebuff now = a full round at once, everything recast (also the Rebuff hotkey in the Assist card)." })].concat(bl.map((b, i) => rowHTML([fToggle("party.buffs." + i + ".on", b.on !== false, "on", "off"), fDrop("pb" + i, "skills", "party.buffs." + i + ".skill", b.skill || 0, true), fNum("refresh under", "party.buffs." + i + ".refresh", b.refresh == null ? 30 : b.refresh, "s left"), whoSelect("party.buffs." + i + ".who", b.who || "all", P.members)], { index: pad(i), i, removeKey: "party.buffs", info: skillHint(b.skill || 0), hint: "who gets it: everyone (you included), casters / fighters by class, or one member by name (names of the current party; 'custom' = type several names separated by commas)" }))) },
    ];
  }
  if (g === "assist") {
    const A = C.assist || { on: false, sweep: true, walk: true, range: 300, loot: true, buffs: true, summon: true, cures: true, idle: 1.5, key_toggle: "F9", key_sweep: "F10", hotkeys: false };
    const keys = ["F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10", "F11", "F12", "INSERT", "DELETE", "HOME", "END", "PAGEUP", "PAGEDOWN", "PAUSE", "SCROLL", "NUM0", "NUM1", "NUM2", "NUM3", "NUM4", "NUM5", "NUM6", "NUM7", "NUM8", "NUM9", "NUMMUL", "NUMADD", "NUMSUB", "NUMDIV", "NONE"];
    return [
      { title: "Assist mode", sub: "you move, target and attack; the bot does the chores whenever you pause",
        note: "Potions, emergency items and item cures fire any time. Everything that touches your target or your position (sweeping, looting, buffs, summon heals) waits until you are idle: no live monster being fought, no dialog open, and nothing sent by your own hand for the idle delay. What you had selected is re-selected afterwards. Sweeping runs nearest corpse first and stops the moment you act.",
        rows: [
          rowHTML([fToggle("assist.sweep", A.sweep !== false, "on", "off"), fToggle("assist.walk", A.walk !== false, "walk to them", "only in reach")], { label: "Sweep spoiled corpses", hint: "after an AoE spoil: select, Sweeper, next. 'Walk to them' moves you to each corpse within the range below; 'only in reach' sweeps just the ones Sweeper can reach from where you stand" }),
          rowHTML([fSlider("assist.range", A.range == null ? 300 : A.range, 60, 1500, 20, (A.range == null ? 300 : A.range) + " units")], { label: "Sweep range", hint: "how far a corpse may be for the bot to walk to it" }),
          rowHTML([fToggle("assist.loot", A.loot !== false, "on", "off")], { label: "Pick up drops", hint: "in loot range, when idle (needs Pick up drops on in Loot & spoil)" }),
          rowHTML([fToggle("assist.buffs", A.buffs !== false, "on", "off")], { label: "Buffs & rest heals", hint: "self-buffs on their timers and the rest heals, when idle" }),
          rowHTML([fToggle("assist.summon", A.summon !== false, "on", "off")], { label: "Summon", hint: "the summon attacks whatever you attack, at once; its heals and buffs wait for a pause (they need it selected)" }),
          rowHTML([fToggle("assist.cures", A.cures !== false, "on", "off")], { label: "Cures", hint: "items and target-less casts any time; a cure that needs you or the summon selected waits for a pause" }),
          rowHTML([fSlider("assist.idle", A.idle == null ? 1.5 : A.idle, 0.3, 6, 0.1, (A.idle == null ? 1.5 : A.idle) + " s")], { label: "Idle after", hint: "how long after your last own click / key the bot may act" + (A.hotkeys ? "" : " (needs the current ddraw.dll -- until then only the fight signs count)") }),
          rowHTML([fSelect("assist.key_toggle", A.key_toggle || "F9", keys.map(k => [k, k])), fSelect("assist.key_sweep", A.key_sweep || "F10", keys.map(k => [k, k])), fSelect("assist.key_rebuff", A.key_rebuff || "F11", keys.map(k => [k, k]))], { label: "Hotkeys", hint: "in-game keys (the game window must be in front): assist on/off, sweep now, rebuff now (a full round of the Party buffs list, in any mode). Pick keys the game does not use." + (A.hotkeys ? "" : " Needs the current ddraw.dll (python install_proxy.py).") }),
        ] },
    ];
  }
  if (g === "fishing") {
    const F = C.fish || { on: false, cast: 1312, pump: 1313, reel: 1314, engage: 400, delay: 2 };
    return [
      { title: "Fishing mode", sub: "replaces farming: cast, play the reel / pump minigame, defend, cast again",
        note: "Equip the rod and bait yourself and stand at the water, then START. A monster that spawns on you (or attacks) is fought by the normal defend logic — with a summon out it tanks while you keep reeling — and fishing resumes afterwards. First time: run tools\\fish_probe.py while fishing by hand once to confirm the packet values on this server.",
        rows: [
          rowHTML([fNum("engage within", "fish.engage", F.engage, "units")], { label: "Defend range", hint: "attack any hostile this close even before it hits you — fishing monsters spawn right next to you" }),
          rowHTML([fDrop("fshot", "items", "fish.shot", F.shot || 0, true)], { label: "Fishing shots", hint: "one is used before EVERY pumping / reeling action (fishing shots have no auto-use, unlike soulshots)" }),
          rowHTML([fNum("wait", "fish.delay", F.delay, "s")], { label: "Between casts", hint: "the typical pause; the real one varies around it, and every dozen casts or so it is a few seconds longer" }),
          rowHTML([fSlider("fish.react", F.react == null ? 350 : F.react, 100, 700, 10, (F.react == null ? 350 : F.react) + " ms")], { label: "Reaction time", hint: "typical delay before reeling / pumping once a round starts; drawn anew every round (log-normal). A human sits around 300-450 ms" }),
          rowHTML([fSlider("fish.oops", F.oops == null ? 6 : F.oops, 0, 30, 1, (F.oops == null ? 6 : F.oops) + " %")], { label: "Mistakes", hint: "share of rounds played wrong, missed or late on purpose. 0 = perfect play, which is exactly what a bot looks like; 5-10 % is human" }),
        ], more: [
          rowHTML([fDrop("fcast", "skills", "fish.cast", F.cast, true)], { label: "Fishing skill", info: skillHint(F.cast) }),
          rowHTML([fDrop("fpump", "skills", "fish.pump", F.pump, true)], { label: "Pumping skill", info: skillHint(F.pump), hint: "used while the fish is resting" }),
          rowHTML([fDrop("freel", "skills", "fish.reel", F.reel, true)], { label: "Reeling skill", info: skillHint(F.reel), hint: "used while the fish is pulling" }),
        ] },
    ];
  }

  if (g === "rules") {
    const rules = C.rules || [];
    return [{ title: "Behavior rules", sub: "WHEN the conditions hold, DO the action — checked top to bottom, first match wins",
      addLabel: "+ Add rule", addKey: "rules",
      empty: rules.length ? "" : "No rules. Optional — the Combat cards handle normal rotations; rules are for custom logic.",
      note: "A rule fires ABOVE your normal skills. Each has its own cooldown. Skill rules cast on your current target; servitor / item / pet rules run any time.",
      rows: rules.map((r, i) => ruleBlockHTML(i, r)) }];
  }

  if (g === "safety") {
    const SF = C.safety || {}, PW = SF.pw || { on: false, names: [], range: 0, action: "alert", item: 0 };
    return [
      { title: "When I die", rows: [
        rowHTML([fSegV("safety.death", SF.death || "stop", [["stop", "Stop"], ["village", "Wait, then To Village"], ["hold", "Keep going"]])], { label: "Death handler", hint: "Stop = stop farming where you fell. To Village = wait for a resurrect, then press To Village and stop. Keep going = stay a corpse; farming resumes if you get resurrected." }),
        ...(SF.death === "village" ? [rowHTML([fNum("wait", "safety.death_wait", SF.death_wait, "s")], { label: "Resurrect wait", hint: "how long to wait for a party resurrect before going to the village" })] : []),
      ] },
      { title: "Players nearby", sub: "anti-PK / GM watch — reacts to other players on the radar", rows: [
        rowHTML([fToggle("safety.pw.on", !!PW.on, "watching", "off")], { label: "Watch for players" }),
        rowHTML([fText("safety.pw.names", (PW.names || []).join(", "), "Admin, GM  (empty = any player)", true)], { label: "Names containing", hint: "comma-separated, case-insensitive; a player whose name contains any of these triggers the reaction. Leave empty to react to ANY player." }),
        rowHTML([fSegV("safety.pw.action", PW.action || "alert", [["alert", "Alert only"], ["stop", "Stop"], ["escape", "Escape + stop"]]), fNum("within", "safety.pw.range", PW.range, "units")], { label: "Reaction", hint: "'within' 0 = anywhere on the radar" }),
        ...(PW.action === "escape" ? [rowHTML([fDrop("escape", "items", "safety.pw.item", PW.item, true)], { label: "Escape item", hint: "a Scroll of Escape — used once, then the farm stops" })] : []),
      ] },
      { title: "Scheduled break", sub: "leave to the character-select screen for a while, then press Start and carry on",
        note: "The login session stays alive at character select, so no password is needed. On return the bot re-anchors where it stands, resummons and recasts. A full relog (login screen) is not possible: the login handshake and the launcher are outside the proxy.",
        rows: [
          rowHTML([fNum("every", "safety.brk_every", SF.brk_every, "min"), fNum("for", "safety.brk_min", SF.brk_min, "min")], { label: "Break", hint: "every = 0 disables breaks; the next break waits for the current fight to end and the rod to come in" }),
        ] },
      { title: "After an automatic stop", sub: "limit reached, died, player nearby, out of items — then what?",
        rows: [
          rowHTML([fSegV("safety.after", SF.after || "none", [["none", "Stay in game"], ["restart", "Character select"], ["logout", "Log out"]])], { label: "Leave the game", hint: "pressing STOP yourself never triggers this" }),
          ...(SF.after && SF.after !== "none" ? [rowHTML([fNum("after", "safety.after_delay", SF.after_delay, "s")], { label: "Delay", hint: "wait first so To Village / an escape scroll can land" })] : []),
        ] },
      { title: "Session limits", rows: [
        rowHTML([fNum("stop after", "safety.session_min", SF.session_min, "min")], { label: "Time limit", hint: "0 = unlimited; counts from START" }),
        rowHTML([fNum("stop at level", "safety.stop_level", SF.stop_level, "")], { label: "Level limit", hint: "0 = off" }),
      ] },
      { title: "Stop when out of…", sub: "STOP farming instead of only showing an alert",
        note: "\"Out of potions/shots\" comes from the server's own \"you do not have enough…\" message; until that id is pinned in farm.yaml (out_of_item_msg_ids) those two can't fire — the console logs the id the first time it appears.",
        rows: [
          rowHTML([fToggle("safety.no_potion", !!SF.no_potion, "stop", "keep going")], { label: "Potions" }),
          rowHTML([fToggle("safety.no_shots", !!SF.no_shots, "stop", "keep going")], { label: "Soulshots" }),
          rowHTML([fToggle("safety.overweight", !!SF.overweight, "stop", "keep going")], { label: "Overweight / bag full" }),
        ] },
    ];
  }

  if (g === "copilot") {
    const P = C.cp;
    if (!P) return [{ title: "Co-pilot layer is off", sub: "start the helper without --no-copilot to get handover, alerts and whisper replies", rows: [] }];
    return [
      { title: "Profile", sub: "servers/" + P.name + ".yaml — edits apply live and are saved there", rows: [
        rowHTML([fSegV("cp.paranoia", P.paranoia || "high", [["low", "Low"], ["medium", "Medium"], ["high", "High"]])], { label: "Paranoia", hint: "one knob for every delay, walk offset, target choice and afk break. High for a server that hunts bots; Low where botting is allowed." }),
        rowHTML([fToggle("cp.pause_on_death", P.pause_on_death !== false, "pause + alert", "alert only")], { label: "On death" }),
        rowHTML([fToggle("cp.afk_breaks", !!P.afk_breaks, "random afk breaks", "off"), fToggle("cp.micro_pauses", P.micro_pauses !== false, "micro-pauses", "off")], { label: "Rhythm", hint: "afk break = stand still for 5-15 min every 40-90 min of farming (paranoia sets the ranges); it is cut short the moment a mob comes close or hits you. Micro-pauses are 1.5-8 s. This is separate from the scheduled character-select break in Safety & limits." }),
      ], more: [
        rowHTML([fNum("s", "cp.alert_min_interval_s", P.alert_min_interval_s, "")], { label: "Soft alerts at most every", hint: "a player standing next to you must not produce 300 notifications" }),
        rowHTML([fNum("units/s", "cp.teleport_speed", P.teleport_speed, ""), fNum("min jump", "cp.teleport_min_jump", P.teleport_min_jump, "units")], { label: "Teleport detection", hint: "a hop at least this long AND faster than any run = a GM teleport -> pause" }),
      ] },
      { title: "GM & players", sub: "a GM name on the radar or in a whisper = pause + loud alert, never auto-answered", rows: [
        rowHTML([fText("cp.gm_patterns", (P.gm_patterns || []).join(", "), "^gm[_ ], \\[gm\\], ^admin", true)], { label: "GM name patterns", hint: "comma-separated regular expressions, case-insensitive, matched against player names" }),
        rowHTML([fText("cp.friends", (P.friends || []).join(", "), "clan mates, friends", true)], { label: "Friends", hint: "no 'player nearby' alert for these names" }),
        rowHTML([fNum("within", "cp.player_radius", P.player_radius, "units")], { label: "Stranger alert", hint: "a non-friend closer than this = one soft alert; 0 = off" }),
      ] },
      { title: "Whisper replies", sub: "you get the handover time to answer from the panel; then Claude writes one casual line", rows: [
        rowHTML([fToggle("cp.chat_enabled", P.chat_enabled !== false, "Claude answers", "human only")], { label: "Automatic replies", hint: "needs the Claude API key below; without it only your own replies go out" }),
        rowHTML([fText("cp.api_key", "", P.api_key_set ? `stored · ends …${P.api_key_hint} · type a new key to replace it` : "sk-ant-… · saved to .env on Apply, never shown again", false, "password")], { label: "Claude API key", hint: "console.anthropic.com → API keys. Stored only in the gitignored .env next to run_web.py and in the running process; not in config.yaml or the server profile. Leave empty to keep the current key." }),
        ...(P.api_key_set ? [rowHTML([fToggle("cp.api_key_forget", !!P.api_key_forget, "forget the stored key on Apply", "keep the stored key")], { label: "Remove key" })] : []),
        rowHTML([fNum("wait", "cp.handover_wait_s", P.handover_wait_s, "s")], { label: "Handover time" }),
        rowHTML([fText("cp.chat_extra_prompt", P.chat_extra_prompt || "", "e.g. You are a dwarf spoiler farming in the catacombs.")], { label: "About your character", hint: "appended to the reply instructions so the answers fit who you are" }),
      ], more: [
        rowHTML([fText("cp.chat_model", P.chat_model || "", "claude-haiku-4-5-20251001")], { label: "Model", hint: "claude-haiku-4-5-20251001 is plenty for one-liners; claude-sonnet-5 if replies feel dumb" }),
        rowHTML([fNum("ms", "cp.chat_reply_delay_ms", P.chat_reply_delay_ms, ""), fNum("max", "cp.chat_max_per_min", P.chat_max_per_min, "/ min")], { label: "Reply pacing" }),
        rowHTML([fText("cp.owner_name", P.owner_name || "", "empty = the logged-in character")], { label: "Name in replies" }),
      ] },
    ];
  }

  if (g === "alerts") {
    const P = C.cp;
    if (!P) return [{ title: "Co-pilot layer is off", sub: "start the helper without --no-copilot to get alerts", rows: [] }];
    const N = P.notify, row = ([k, label, hint]) => rowHTML([fToggle("cp.notify.kinds." + k, N.kinds[k])], { label, hint });
    return [
      { title: "Telegram", sub: "messages to your phone, while the farm is running",
        warn: P.telegram_set ? "" : "Telegram is not set up: add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to .env next to run_web.py, then restart the bot.",
        rows: [
          rowHTML([fToggle("cp.notify.telegram", N.telegram, "sending", "off")], { label: "Send to Telegram", hint: "off = nothing reaches your phone and the panel carries on: handy while you sit at the PC" }),
          rowHTML(CHAT_SWITCHES.map(([k, l]) => fToggle("cp.notify.channels." + k, N.channels[k], l, l)), { label: "Game chat", hint: "the channels sent to Telegram. Whispers are the 'Whisper waiting' alert below" }),
        ] },
      { title: "Alerts", sub: "off = you are not told: no Telegram, no sound or popup in the panel. The bot does the same either way, and the log keeps it. One setting for every bot on this PC.",
        rows: ALERT_SWITCHES.map(row), more: PANEL_ALERT_SWITCHES.map(row) },
    ];
  }
  return [];
}

// ---- behavior rule block ------------------------------------------------------------------
const RULE_KINDS = [["skill", "I cast skill"], ["petskill", "Servitor casts"], ["item", "Use item"], ["pet", "Pet command"]];
const PET_CMDS = [["attack", "attack"], ["stop", "stop"], ["come", "come"], ["resummon", "resummon"], ["dismiss", "dismiss"]];
function ruleValueHTML(i, r) {
  if (r.kind === "item") return fDrop("ri" + i, "items", "rules." + i + ".id", +r.id || 0);
  if (r.kind === "pet") return `<select class="sel" data-rule-cmd="rules.${i}">${PET_CMDS.map(([k, l]) => `<option value="${k}"${k === r.cmd ? " selected" : ""}>${l}</option>`).join("")}</select>`;
  if (r.kind === "petskill") return fNum("action id", "rules." + i + ".id", +r.id || 0, "");   // servitor ACTION id, not skill id
  return fDrop("rk" + i, "skills", "rules." + i + ".id", +r.id || 0);
}
function ruleBlockHTML(i, r) {
  const kindSel = `<select class="sel" data-rule-kind="rules.${i}">${RULE_KINDS.map(([k, l]) => `<option value="${k}"${k === r.kind ? " selected" : ""}>${l}</option>`).join("")}</select>`;
  return `<div class="rule" data-search="rule ${esc(r.kind)}"><div class="rh"><span class="mono" style="font-size:11px;color:var(--ac)">${pad(i)}</span>${fToggle("rules." + i + ".on", r.on !== false, "on", "off")}<span class="k">Do</span>${kindSel}${ruleValueHTML(i, r)}${fNum("every", "rules." + i + ".cd", r.cd, "s")}<span class="sp"></span><span class="ico" data-rm="rules" data-i="${i}">✕</span></div>${condEditor("rules." + i + ".when", r.when)}</div>`;
}

// blank rows added by the "+ Add" buttons, per list key (new skills default to OFF)
// a dropdown of the effects on me / on the summon RIGHT NOW (from the live state), so a debuff's id
// can be picked while it is on instead of read off a tooltip
// a plain <select> bound to a string path (data-selv): the 11 debuff categories do not fit a segment
// who-picker for party buffs / recharge: all / casters / fighters / myself / each current member;
// a value that is none of those (several names, a member not online) is kept as a 'custom' entry
function whoSelect(path, value, members) {
  const v = value || "all";
  const opts = [["all", "everyone"], ["casters", "casters"], ["fighters", "fighters"], ["me", "myself"]];
  (members || []).forEach(n => { if (!opts.some(([k]) => k === n)) opts.push([n, n]); });
  if (!opts.some(([k]) => k === v)) opts.push([v, v + " (custom)"]);
  opts.push(["__custom__", "custom…"]);
  return `<select class="sel" data-who="${path}">${opts.map(([k, l]) => `<option value="${esc(k)}"${k === v ? " selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
}
function fSelect(path, value, opts) {
  return `<select class="sel" data-selv="${path}">${opts.map(([v, l]) => `<option value="${esc(v)}"${v === value ? " selected" : ""}>${esc(l)}</option>`).join("")}</select>`;
}
function liveEffectPick(path, who) {
  const L = LIVE || {};
  const list = who === "summon" ? ((L.summon && L.summon.buffs) || []) : (L.buffs || []);
  const opts = list.filter(b => b.id).map(b => `<option value="${b.id}">${esc(b.n)} (#${b.id})</option>`).join("");
  return `<select class="sel" data-cure-pick="${path}" title="effects on ${who === "summon" ? "the summon" : "me"} right now"><option value="">pick a current effect…</option>${opts || `<option value="" disabled>none active on ${who === "summon" ? "the summon" : "me"}</option>`}</select>`;
}
function blankRow(key) {
  if (key === "atk") return { s: 0, cd: 1, fin: 0, on: false, cond: [] };
  if (key === "deb") return { s: 0, cd: 8, on: false, cond: [] };
  if (key === "buf") return { s: 0, tg: 0, cd: 1200, on: false, cond: [] };
  if (key === "tog") return { s: 0, on: false, cond: [] };
  if (key === "heal") return { s: 0, tg: 0, hp: 35, cd: 3, on: false, cond: [] };
  if (key === "spoil.corpse") return { s: 0, cond: [] };
  if (key === "sum.off") return { s: 0, cd: 5 };
  if (key === "sum.buffs") return { a: 0, cd: 1200, tg: 0 };
  if (key === "bitems") return { i: 0, iv: 55, on: true };
  if (key === "eitems") return { i: 0, hp: 15, cd: 10, st: true };
  if (key === "cures") return { on: true, who: "me", eff: 0, cat: "poison", kind: "self", id: 0, cd: 5 };
  if (key === "rheal") return { s: 0, hp: 70, cd: 3, on: false, cond: [] };
  if (key === "rules") return { on: true, when: [], kind: "skill", id: 0, cmd: "", cd: 2 };
  if (key === "party.buffs") return { skill: 0, refresh: 30, who: "all", cd: 8, on: true };
  return {};
}

// ---- Profiles (a card at the top of Setup) -----------------------------------------------
let PROFILES = { active: "", list: [], loaded: false };
// ---- Duo setup (l2bot/duo.py via /api/duo) -------------------------------------------
function duoPartners(P) {
  const me = ((LIVE && LIVE.char && LIVE.char.name) || "").toLowerCase();
  return [...new Set((P.members || []).filter(n => n && n.toLowerCase() !== me))];
}
function followChoices(P) {
  const out = [["leader", "the leader"], ["off", "nobody"]];
  for (const n of duoPartners(P)) out.push([n, n]);
  if (P.follow && !out.some(o => o[0] === P.follow)) out.push([P.follow, P.follow]);
  return out;
}
function duoControls(P) {
  const ps = duoPartners(P);
  const opts = ps.length ? ps.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join("")
                         : `<option value="">(start the partner's bot first)</option>`;
  return `<span style="display:inline-flex;flex-wrap:wrap;gap:8px;align-items:center">`
    + `<select id="duo-role"><option value="support">this character SUPPORTS</option><option value="leader">this character FARMS with</option></select>`
    + `<select id="duo-partner">${opts}</select>`
    + `<label><input type="checkbox" id="duo-both" checked> both bots</label>`
    + `<label><input type="checkbox" id="duo-over"> replace my heals / buffs</label>`
    + `<span class="btn ac" data-action="duo-setup">Set up</span></span>`;
}
async function duoSetup() {
  const v = id => document.getElementById(id);
  const partner = v("duo-partner") ? v("duo-partner").value : "";
  if (!partner) { window.alert("Pick the partner -- its bot must be running on this PC (or in the party)."); return; }
  if (pendingCount() && !window.confirm(pendingCount() + " pending change(s) will be discarded. Set up the duo?")) return;
  const body = { role: v("duo-role").value, partner, both: v("duo-both").checked, overwrite: v("duo-over").checked, save: true };
  let res;
  try { res = await (await fetch("/api/duo", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).json(); }
  catch (e) { window.alert("Duo setup failed: " + e); return; }
  if (!res.ok) { window.alert("Duo setup failed: " + (res.error || "?")); return; }
  for (const g of Object.keys(PENDING)) delete PENDING[g];
  CFG = null; await ensureConfigData();
  renderContent();
  window.alert("This bot:\n- " + (res.me || []).join("\n- ")
    + (res.partner ? "\n\n" + partner + "'s bot:\n- " + res.partner.join("\n- ") : "")
    + "\n\nSaved. Check Setup > Party & team, then START both.");
}

async function loadProfiles() { try { PROFILES = await (await fetch("/api/profiles")).json(); } catch (e) {} PROFILES.loaded = true; }
function profilesCard() {
  const cards = (PROFILES.list || []).map(p => {
    const on = p.name === PROFILES.active;
    return `<div class="prof${on ? " on" : ""}"><div style="display:flex;justify-content:space-between;align-items:start;gap:10px"><span class="pn">${esc(p.name)}</span>${on ? `<span class="pill ac">ACTIVE</span>` : ""}</div>
      <div class="actions"><span class="btn" data-prof="load" data-name="${esc(p.name)}">Load</span><span class="btn ac" data-prof="save" data-name="${esc(p.name)}">Save current here</span><span class="btn" data-prof="delete" data-name="${esc(p.name)}">Delete</span></div></div>`;
  }).join("");
  return { title: "Profiles", sub: "switching a profile swaps EVERY setting below; the current settings are the live config",
    rows: [`<div class="profiles">${cards}<div class="prof new" data-prof="create">+ New profile (defaults or a template)</div><div class="prof new" data-prof="new">+ Save current as new profile</div></div>`] };
}

// =========================================================================================
// LIVE PATCH (every poll)
// =========================================================================================
function setBar(id, c, m) {
  const bar = $("#" + id + "-bar"), txt = $("#" + id + "-txt");
  if (bar) bar.style.width = pct(c, m) + "%";
  if (txt) txt.textContent = c + " / " + m;
}
function chips(el, arr) {
  if (!el) return;
  el.innerHTML = (arr || []).map(b => `<span class="chip" title="effect id ${b.id || "?"} — use it in Buffs & heals ▸ Cures"><span>${esc(b.n)}</span><span class="t">${dur(b.t)}</span></span>`).join("")
    || `<span class="none mono" style="font-size:11px;color:var(--muted-3)">none</span>`;
}
let shownBadge = "";
function patch(s) {
  let run = s.running;
  if (pendingRun !== null) {                     // honor an optimistic click until the server confirms
    if (run === pendingRun || Date.now() > pendingUntil) pendingRun = null;
    else run = pendingRun;
  }
  const btn = $("#runbtn"), badge = $("#runbadge");
  if (btn && shownRunning !== run) { btn.innerHTML = runBtnHTML(run); shownRunning = run; }
  const cp = s.copilot || {};
  // the sidebar badge only exists for the two exceptional states; rebuilt on change only
  const bkey = cp.paused ? "paused" : (run && s.state === "afk" ? "afk" : "");
  if (badge && (bkey !== shownBadge || bkey === "paused")) {
    shownBadge = bkey;
    badge.innerHTML = bkey === "paused" ? `<div class="paused-badge">PAUSED · ${esc(cp.reason || "handed over")} · ${hms(cp.paused_for || 0)}</div>`
                    : bkey === "afk" ? `<div class="afk-badge">AFK BREAK · back soon</div>` : "";
  }
  patchCopilot(cp);
  const nb = $("#nav-b-log"); if (nb) nb.textContent = s.logs ? String(Math.max(0, s.logs.length - logCleared)) : "";
  const na = $("#nav-b-alerts"); if (na) { const n = (s.alerts || []).length; na.textContent = n ? String(n) : ""; }

  const lb = $("#logbox");
  if (lb) {
    const logs = (s.logs || []).slice(logCleared);
    const atBottom = lb.scrollHeight - lb.scrollTop - lb.clientHeight < 40;
    lb.innerHTML = logs.map(l => `<div class="logline ${logClass(l.color)}"><span class="t">${esc(l.t)}</span><span>${esc(l.m)}</span></div>`).join("") || `<div class="rnone">nothing logged yet</div>`;
    if (atBottom) lb.scrollTop = lb.scrollHeight;
  }
  const vs = $("#view-sub");
  if (vs) vs.textContent = UI.mode === "log" ? ((s.logs ? s.logs.length - logCleared : 0) + " events") : ((s.alerts || []).length + " active");
  if (UI.mode === "play") patchPlay(s);
  if (UI.mode === "chat") patchChat(cp.chat);
  if (UI.mode === "alerts") { patchAlertsView(s.alerts); patchAudit(cp.audit); }
  const ab = $("#nav-b-alerts");
  if (ab && cp.audit && /ROBOTIC/.test(cp.audit.verdict) && !ab.textContent.startsWith("!")) ab.textContent = "!" + ab.textContent;
  const cf = $("#cp-foot");                         // sidebar footer: on every view, with the live audit verdict
  if (cf) {
    const av = cp.audit ? cp.audit.verdict : "n/a";
    cf.textContent = cp.on ? `co-pilot · ${cp.profile} · paranoia ${cp.paranoia}` + (cp.next_break_in != null && s.running ? ` · break in ${dur(cp.next_break_in)}` : "") + (cp.replies && (cp.replies.human || cp.replies.claude) ? ` · replies ${cp.replies.human}/${cp.replies.claude}` : "") + ` · audit: ${av}` : "co-pilot off";
    cf.style.color = /ROBOTIC/.test(av) ? "var(--red)" : "var(--ac)";
  }
  patchBitems(s);          // live countdowns on the timed-item rows (text only, never inputs)
  patchAlerts(s.alerts);   // banner + sound/notification on any newly-raised alert
}
// the backend colours log lines by level; map those to the palette classes
function logClass(color) {
  if (color === "#ff8d97") return "err";
  if (color === "#f5cd7c") return "warn";
  if (color === "#dbe4ec") return "ok";
  return "info";
}

// ---- alerts: banner mirrors the set; sound + Notification fire on a NEW alert id only --------
let ALERT_SEEN = new Set();
let ALERT_AC = null;
// Dismissed alert ids (client-side). An id stays dismissed while it is present; once it leaves the
// set it is forgotten, so the same condition re-shows the banner next time it appears.
const DISMISSED = new Set();
let ALERT_KEY = "";
function patchAlerts(alerts) {
  alerts = (alerts || []).slice().sort((a, b) => (b.level === "error") - (a.level === "error"));
  const present = new Set(alerts.map(a => a.id));
  for (const id of [...DISMISSED]) if (!present.has(id)) DISMISSED.delete(id);
  const live = alerts.filter(a => !DISMISSED.has(a.id));
  const errs = live.filter(a => a.level === "error"), warns = live.filter(a => a.level !== "error");
  const hasError = errs.length > 0;
  const banner = $("#alerts");
  if (banner) {
    const key = live.map(a => a.id).join(",");
    if (key !== ALERT_KEY) {                   // rebuild only when the set changes (buttons stay clickable)
      ALERT_KEY = key;
      if (hasError) {
        const a = errs[0];
        const rest = [...errs.slice(1), ...warns].map(w => w.msg);
        banner.className = "alerts crit";
        banner.innerHTML = `<span class="bang">!</span><span class="t">${esc(a.msg)}</span>
          <span class="more">${esc(new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }))}${rest.length ? " · also: " + esc(rest.join(" · ")) : ""}</span>
          <span class="sp"></span><span class="btn" data-action="dismiss-alert" data-arg="${esc(a.id)}">Dismiss</span><span class="btn solid" data-action="stop-escape">Stop &amp; escape</span>`;
      } else if (warns.length) {
        banner.className = "alerts warn";
        banner.innerHTML = `● ${warns.length} warning${warns.length > 1 ? "s" : ""} — ${esc(warns.map(w => w.msg).join(" · "))}<span class="show" data-action="mode" data-arg="alerts">show</span>`;
      } else {
        banner.className = "alerts";
        banner.innerHTML = "";
      }
    }
  }
  setCritical(hasError && !muted());
  const now = new Set(alerts.map(a => a.id));
  // co-pilot alerts (pause, whispers) are announced by the SSE stream the instant they happen;
  // while it is connected the poll must not announce them a second time
  const fresh = alerts.filter(a => !ALERT_SEEN.has(a.id) && !(SSE_OK && /^(copilot_|chat_)/.test(a.id)));
  ALERT_SEEN = now;
  if (fresh.length) notifyAlerts(fresh);
}

// =========================================================================================
// CO-PILOT — pause/resume, pending whispers with a reply box, live alerts over SSE
// =========================================================================================
// The strip under the alert banner is rebuilt only when the SET of pending whispers changes
// (rebuilding every poll would eat the text you are typing); countdowns are patched in place.
let CP_KEY = "", CP_PAUSED = null, SSE_OK = false, CP_LAST_SEQ = 0;
const CP_RECENT = [];
function patchCopilot(cp) {
  const cb = $("#cpbtn");
  if (cb && cp.on && CP_PAUSED !== !!cp.paused) {
    CP_PAUSED = !!cp.paused;
    cb.innerHTML = CP_PAUSED ? `<div class="btn resume" data-action="resume">RESUME</div>`
                             : `<div class="btn pause" data-action="pause" title="hand the character over to yourself">Pause (hand over)</div>`;
  }
  const box = $("#copilot"); if (!box) return;
  if (!cp.on) { box.classList.remove("show"); return; }
  const pend = cp.pending_chats || [];
  const key = pend.map(p => p.id).join(",") + "|" + notifAllowed() + "|" + CP_RECENT.length;
  const show = pend.length > 0 || CP_RECENT.length > 0;
  box.classList.toggle("show", show);
  if (!show) { CP_KEY = ""; return; }
  if (key !== CP_KEY) {
    CP_KEY = key;
    const notif = ("Notification" in window && Notification.permission !== "granted")
      ? `<span class="btn sm" data-action="enable-notif">enable Mac notifications</span>` : "";
    box.innerHTML = `
      <div class="cp-chats">${pend.map(p => `
        <div class="cp-chat" data-chat="${p.id}">
          <span class="who">${esc(p.sender)}</span><span class="txt">${esc(p.text)}</span>
          <span class="left" data-left="${p.id}">${p.left}s</span>
          <input data-reply="${p.id}" placeholder="reply… (Enter sends, empty = don't reply)" autocomplete="off" maxlength="100"/>
          <span class="btn sm" data-action="chat-skip" data-arg="${p.id}">no reply</span>
        </div>`).join("")}</div>
      <div class="cp-recent">${notif}${CP_RECENT.slice(0, 6).map(a => `<span class="ev${a.loud ? " loud" : ""}" title="${esc(a.text)}">${esc(new Date(a.t * 1000).toLocaleTimeString())} ${esc(a.kind)}</span>`).join("")}</div>`;
    const first = box.querySelector("input[data-reply]"); if (first) first.focus();
  }
  for (const p of pend) { const el = box.querySelector(`[data-left="${p.id}"]`); if (el) el.textContent = p.left + "s"; }
}
function onCopilotEvent(a) {
  if (a.kind === "hello") return;
  if (a.seq && a.seq <= CP_LAST_SEQ) return;              // a reconnect replays nothing, but be safe
  CP_LAST_SEQ = a.seq || CP_LAST_SEQ;
  CP_RECENT.unshift(a); if (CP_RECENT.length > 30) CP_RECENT.pop();
  if ((a.loud || a.kind === "chat_pending") && !muted()) {
    beep(a.kind !== "chat_pending");
    if (notifAllowed()) {
      try { new Notification(APP_NAME + " — " + (a.kind === "chat_pending" ? "whisper" : "ALERT"), { body: a.text, tag: a.kind + (a.id || "") }); } catch (e) {}
    }
    if (a.kind === "chat_pending") { try { window.focus(); } catch (e) {} }
  }
  if (LIVE) patch(LIVE);
}
function startSSE() {
  if (!("EventSource" in window)) return;
  const es = new EventSource("/events");
  es.onopen = () => { SSE_OK = true; };
  es.onerror = () => { SSE_OK = false; };               // EventSource reconnects on its own
  es.onmessage = (e) => { try { onCopilotEvent(JSON.parse(e.data)); } catch (err) {} };
}
async function sendReply(id, text) {
  await cmd2("/chat/answer", { id: +id, text: text || "" });
  CP_KEY = "";                                          // force a strip rebuild on the next poll
  if (LIVE) patch(LIVE);
}
function onKeyDown(e) {
  if (e.key !== "Enter") return;
  const say = e.target.closest && e.target.closest("input[data-chat-say], input[data-chat-to]");
  if (say) { e.preventDefault(); sendChat(); return; }
  const inp = e.target.closest && e.target.closest("input[data-reply]");
  if (!inp) return;
  e.preventDefault();
  inp.disabled = true;
  sendReply(inp.getAttribute("data-reply"), inp.value.trim());
}
// While a CRITICAL alert stands: pulsing screen edge, flashing tab title, alarm every few seconds.
let CRIT_TITLE_TIMER = null, CRIT_TITLE_ORIG = null, CRIT_BEEP_AT = 0;
function setCritical(on) {
  const ov = $("#crit-overlay"); if (ov) ov.style.display = on ? "block" : "none";
  if (on) {
    const t = Date.now();
    if (t - CRIT_BEEP_AT > 3500) { CRIT_BEEP_AT = t; beep(true); }
    if (!CRIT_TITLE_TIMER) {
      CRIT_TITLE_ORIG = document.title;
      let flip = false;
      CRIT_TITLE_TIMER = setInterval(() => { document.title = (flip = !flip) ? "🔴 ALERT — " + APP_NAME : (CRIT_TITLE_ORIG || APP_NAME); }, 650);
    }
  } else if (CRIT_TITLE_TIMER) {
    clearInterval(CRIT_TITLE_TIMER); CRIT_TITLE_TIMER = null;
    document.title = CRIT_TITLE_ORIG || APP_NAME;
    CRIT_BEEP_AT = 0;
  }
}
// while the bot is PAUSED (handed over) or STOPPED there is nothing to react to: no sound, no
// system notification, no screen pulse -- the banner text still shows
function muted() { return !!(LIVE && (!LIVE.running || (LIVE.copilot && LIVE.copilot.paused))); }
function notifyAlerts(fresh) {
  if (muted()) return;
  beep(fresh.some(a => a.level === "error"));
  if (notifAllowed()) {
    for (const a of fresh) { try { new Notification(APP_NAME + " — " + (a.level === "error" ? "ALERT" : "Warning"), { body: a.msg, tag: a.id }); } catch (e) {} }
  }
}
function beep(urgent) {                            // short WebAudio blip; double, higher tone for errors
  try {
    ALERT_AC = ALERT_AC || new (window.AudioContext || window.webkitAudioContext)();
    const ac = ALERT_AC, t0 = ac.currentTime;
    const tone = (start, freq) => {
      const o = ac.createOscillator(), g = ac.createGain();
      o.type = "sine"; o.frequency.value = freq;
      g.gain.setValueAtTime(0.0001, start);
      g.gain.exponentialRampToValueAtTime(0.25, start + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, start + 0.28);
      o.connect(g).connect(ac.destination); o.start(start); o.stop(start + 0.3);
    };
    tone(t0, urgent ? 880 : 660);
    if (urgent) tone(t0 + 0.16, 1046);
  } catch (e) { /* audio blocked until a click — the banner still shows */ }
}
function patchBitems(s) {
  if (!s.bitems) return;
  for (const b of s.bitems) {
    const el = document.querySelector(`[data-bi-countdown="${b.id}"]`);
    if (el) el.textContent = b.next_in < 0 ? "paused" : (b.next_in === 0 ? "due now" : "next in " + dur(b.next_in));
  }
}
function patchPlay(s) {
  const set = (id, v) => { const e = $("#" + id); if (e) e.textContent = v; };
  const cp = s.copilot || {};
  set("me-name", s.char.name || "—");
  if (s.char.name && SRC.loaded) refreshSkillsFor(s.char.name);
  const stateTxt = cp.paused ? "paused" : (s.running ? "farming · " + (s.state || "") : (s.state === "stopped" ? "auto-stopped" : "idle"));
  set("me-meta", [s.char.cls || "", "lv " + s.char.level, stateTxt].filter(Boolean).join(" · "));
  setBar("d-hp", s.hp.c, s.hp.m); setBar("d-mp", s.mp.c, s.mp.m); setBar("d-cp", s.cp.c, s.cp.m);
  const me = s.radar && s.radar.self, near = s.radar && s.radar.lists ? s.radar.lists.p.length : 0;
  set("me-pos", me && (me.x || me.y) ? `at ${me.x}, ${me.y}` + (near ? ` · ${near} player${near > 1 ? "s" : ""} near` : "") : "");
  const t = s.target;
  const flag = $("#tgt-flag");
  if (t.has) {
    set("tgt-name", t.name); set("tgt-meta", `[${t.id}] lv ${t.lv} · ${t.dist || 0} u`);
    set("tgt-hp", `${t.hp} / ${t.m}`);
    const bar = $("#tgt-bar"); if (bar) bar.style.width = pct(t.hp, t.m) + "%";
    if (flag) { flag.textContent = t.hostile ? "HOSTILE" : "NEUTRAL"; flag.className = "pill " + (t.hostile ? "red" : "grey"); }
  } else {
    set("tgt-name", "no target"); set("tgt-meta", ""); set("tgt-hp", "");
    const bar = $("#tgt-bar"); if (bar) bar.style.width = "0%";
    if (flag) { flag.textContent = "—"; flag.className = "pill grey"; }
  }
  const as = s.assist;                              // assist mode: one line under the target + buttons
  if (as && as.on) {
    set("assist-line", `ASSIST ${as.active ? "ON" : "PAUSED"} · ${as.state} · ${as.key_toggle}: on/off · ${as.key_sweep}: sweep now${as.hotkeys ? "" : " · (hotkeys need the new ddraw.dll)"}`);
    const box = $("#assist-btns"); if (box && !box.innerHTML) box.innerHTML = `<span class="btn" data-assist="toggle">Assist on/off</span><span class="btn ac" data-assist="sweep">Sweep now</span><span class="btn" data-rebuff="1">Rebuff now</span>`;
  } else { set("assist-line", ""); const box = $("#assist-btns"); if (box) box.innerHTML = ""; }
  const pt = s.party;                               // the party: members with HP / MP, when there is one
  const pc = $("#party-card");
  if (pc) {
    if (pt && (pt.members || []).length) {
      pc.innerHTML = `<div class="hr"></div><div class="k">Party${pt.on ? " · support ON" : ""}${pt.we_lead ? " · I lead" : ""}</div>` + pt.members.map(m => {
        const hp = m.max_hp ? Math.round(100 * m.hp / m.max_hp) : 0, mp = m.max_mp ? Math.round(100 * m.mp / m.max_mp) : 0;
        return `<div class="vrow" style="grid-template-columns:110px 1fr 1fr 60px"><span class="k" title="level ${m.level}">${m.leader ? "★ " : ""}${esc(m.name)}</span><div class="bar hp" title="HP ${m.hp}/${m.max_hp}"><div style="width:${hp}%"></div></div><div class="bar mp" title="MP ${m.mp}/${m.max_mp}"><div style="width:${mp}%"></div></div><span class="t">${m.dist == null ? "—" : m.dist + "u"}</span></div>`;
      }).join("");
    } else if (pt && pt.on) {
      pc.innerHTML = `<div class="hr"></div><div class="k">Party · support ON · ${pt.dll ? "not in a party yet" : "needs the current ddraw.dll"}</div>`;
    } else pc.innerHTML = "";
  }
  const fi = s.fishing;                             // fishing mode: one line under the target
  if (fi && fi.on) {
    const ph = fi.no_dll ? "needs the new ddraw.dll" : fi.phase === "combat" ? `fish on · HP ${fi.hp} · ${fi.time}s · ${fi.mode === 1 ? "REEL" : "PUMP"}` : fi.phase;
    set("fish-line", `FISHING · ${ph} · caught ${fi.catches} · lost ${fi.lost}`);
  } else set("fish-line", "");
  const su = s.summon;                              // the line only shows while a summon is out
  const sumCard = $("#summon-card"); if (sumCard) sumCard.classList.toggle("hidden", !su.has);
  const sb = $("#sum-buffs"); if (sb) sb.classList.toggle("hidden", !su.has);
  if (su.has) { set("sum-name", su.name); set("sum-hptxt", `${su.hp} / ${su.hm}`); set("sum-mptxt", `${su.mp} / ${su.mm}`); chips(sb, su.buffs); }
  chips($("#my-buffs"), s.buffs);
  patchSession(s.stats, s);
  patchCons(s);
  patchRanges();
  patchRadar(s.radar);
  patchChat(cp.chat);
}

// ---- consumables card: potions + timed items, switch / rule / live state / Recast ------------
let CONS_KEY = "";
function patchCons(s) {
  const box = $("#cons-list"); if (!box || !CFG) return;
  const stock = s.stock || {};
  const bi = {}; for (const b of (s.bitems || [])) bi[b.id] = b;
  const rows = [];
  for (const [k, lab, tag] of [["hp", "HP potion", "HP"], ["mp", "MP potion", "MP"], ["cp", "CP potion", "CP"]]) {
    const p = CFG.pot[k];
    if (!p.i) { rows.push({ path: "pot." + k + ".on", on: false, id: 0, name: lab, rule: "not configured", state: "", cls: "off" }); continue; }
    const n = stock[p.i];
    const on = p.on !== false;
    rows.push({ path: "pot." + k + ".on", on, id: p.i, name: nameOf("items", p.i) || ("#" + p.i),
      rule: `use below ${p.p} % ${tag}`,
      state: !on ? "off" : (n === undefined ? "" : n > 0 ? `×${n} in bag` : "×0 — none in bag"),
      cls: !on ? "off" : (n === 0 ? "bad" : "") });
  }
  CFG.bitems.forEach((b, i) => {
    if (!b.i) return;
    const live = bi[b.i] || {};
    const on = b.on !== false;
    let state = "off", cls = "off";
    if (on) {
      if (live.next_in === 0) { state = "due now"; cls = "due"; }
      else if (live.next_in > 0) { state = "next in " + dur(live.next_in); cls = ""; }
      else { state = "waiting for START"; cls = ""; }
      const n = stock[b.i]; if (n === 0) { state = "×0 — none in bag"; cls = "bad"; }
    }
    rows.push({ path: "bitems." + i + ".on", on, id: b.i, name: nameOf("items", b.i) || ("#" + b.i), rule: `buff item · every ${b.iv} min`, state, cls, recast: true });
  });
  const key = rows.map(r => r.path + ":" + r.id + ":" + (r.on ? 1 : 0)).join("|");
  if (key !== CONS_KEY || !box.children.length) {    // a re-rendered dashboard has an EMPTY box with the old key
    CONS_KEY = key;
    box.innerHTML = rows.map(r => `<div class="cons${r.on ? " on" : ""}">
      <div class="sw${r.on ? " on" : ""}" data-mod="${r.path}"${r.id ? "" : ' style="opacity:.35"'}></div>
      <div><div class="n">${esc(r.name)}</div><div class="r">${esc(r.rule)}</div><div class="st ${r.cls}" data-cons-st="${r.path}">${esc(r.state)}</div></div>
      ${r.recast && r.on ? `<span class="btn ol sm" data-recast="${r.id}">Recast</span>` : "<span></span>"}
    </div>`).join("") || `<div class="rnone">no consumables configured</div>`;
  } else {
    for (const r of rows) { const el = box.querySelector(`[data-cons-st="${r.path}"]`); if (el) { el.textContent = r.state; el.className = "st " + r.cls; } }
  }
}
// ---- ranges: farm radius + target range, live sliders with ± ---------------------------------
const RANGES = [["loot.farm", "Farm radius", 0, 3000, 100], ["loot.maxTarget", "Target range", 300, 3000, 50]];
let RANGES_BUILT = false;
function patchRanges() {
  const box = $("#ranges"); if (!box || !CFG) return;
  if (!RANGES_BUILT || !box.children.length) {
    RANGES_BUILT = true;
    box.innerHTML = RANGES.map(([p, l, lo, hi, st]) => `<div class="rng"><span class="l">${l}</span><span class="pm" data-rngpm="${p}" data-d="${-st}">−</span><input type="range" data-rng="${p}" min="${lo}" max="${hi}" step="${st}" value="${getAt(p)}"/><span class="pm" data-rngpm="${p}" data-d="${st}">+</span><span class="v" data-rngv="${p}">${getAt(p)} u</span></div>`).join("");
    return;
  }
  for (const [p] of RANGES) {
    const v = getAt(p);
    const inp = box.querySelector(`[data-rng="${p}"]`); if (inp && document.activeElement !== inp && +inp.value !== v) inp.value = v;
    const lbl = box.querySelector(`[data-rngv="${p}"]`); if (lbl) lbl.textContent = (p === "loot.farm" && !v ? "anywhere" : v + " u");
  }
}

// ---- chat card: every channel the client received, filtered by tab; own lines dimmed ---------
const CHAN_NAMES = { 0: "All", 1: "Shout", 2: "Whisper", 3: "Party", 4: "Clan", 8: "Trade", 9: "Ally", 17: "Hero" };
const TAB_TYPES = { all: null, tell: [2], party: [3], trade: [8] };
const BOT_LINES = [];                     // local ".command" echo + replies (the Bot tab)
let CHAT_KEY = "";
function patchChat(lines) {
  const box = $("#chat-log"); if (!box) return;
  lines = lines || [];
  let rows;
  if (UI.chatTab === "bot") {
    const cpEv = CP_RECENT.slice(0, 40).map(a => ({ t: a.t, name: "Helper", text: a.kind + ": " + a.text, type: "b", mine: false }));
    rows = [...BOT_LINES, ...cpEv].sort((a, b) => a.t - b.t).slice(-80);
  } else {
    const types = TAB_TYPES[UI.chatTab];
    rows = lines.filter(l => !types || types.includes(l.type)).slice(-80);
  }
  const key = UI.chatTab + "|" + rows.length + "|" + (rows.length ? (rows[rows.length - 1].id || rows[rows.length - 1].t) : 0);
  if (key === CHAT_KEY || box.matches(":hover")) return;
  CHAT_KEY = key;
  const tm = (t) => new Date((t || 0) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  box.innerHTML = rows.length ? rows.map(l => `<div class="cl c${l.type}${l.mine ? " me" : ""}"><span class="tm">${esc(tm(l.t))}</span><span class="tx"><span class="nm">${esc(l.type === 2 && !l.mine ? "[Whisper] " : "")}${esc(l.name || "")}</span> ${esc(l.text)}</span></div>`).join("")
    : `<div class="rnone">${UI.chatTab === "bot" ? "helper messages and .commands show here" : "no chat yet"}</div>`;
  box.scrollTop = box.scrollHeight;
}
function botSay(text) { BOT_LINES.push({ t: Date.now() / 1000, name: "Helper", text, type: "b", mine: false }); if (BOT_LINES.length > 100) BOT_LINES.shift(); CHAT_KEY = ""; patchChat((LIVE && LIVE.copilot || {}).chat); }
async function sendChat() {
  const text = $("#chat-text"), to = $("#chat-to");
  if (!text || !text.value.trim()) return;
  let line = text.value.trim();
  text.value = "";
  if (line[0] === ".") { await botCommand(line); return; }
  // the game's own prefixes work here too: +trade  !shout  #party  @clan  $alliance  "Name whisper
  const body = { channel: UI.chatChan, text: line, to: to ? to.value.trim() : "" };
  const PREFIX = { "+": "trade", "!": "shout", "#": "party", "@": "clan", "$": "alliance" };
  if (line[0] === '"') {
    const m = line.match(/^"(\S+)\s+([\s\S]+)$/);
    if (!m) { botSay('whisper syntax: "Name message'); return; }
    body.channel = "tell"; body.to = m[1]; body.text = m[2].trim();
    if (to) { to.value = m[1]; }
  } else if (PREFIX[line[0]] && line.length > 1) {
    body.channel = PREFIX[line[0]]; body.text = line.slice(1).trim();
  }
  if (!body.text) return;
  if (body.channel === "tell" && !body.to) { if (to) { to.classList.remove("hidden"); to.focus(); } botSay('whisper: type the name in the "to" box, or write  "Name message'); return; }
  await cmd2("/chat/say", body);
}
// local helper commands typed into the chat box (never sent to the game)
async function botCommand(line) {
  const [c, ...rest] = line.slice(1).split(/\s+/);
  BOT_LINES.push({ t: Date.now() / 1000, name: "You → Helper", text: line, type: "b", mine: true });
  UI.chatTab = "bot"; renderChatTabs();
  const s = LIVE || {}, cp = s.copilot || {};
  switch ((c || "").toLowerCase()) {
    case "help": botSay(".status · .start · .stop · .pause · .resume · .profile <name> · .unstuck · .quit"); break;
    case "status": botSay(`${s.running ? "farming" : "idle"} · ${s.state || "?"} · HP ${pct(s.hp.c, s.hp.m)}% · ${(s.radar && s.radar.lists.m.length) || 0} mobs in range` + (cp.paused ? ` · PAUSED (${cp.reason})` : "")); break;
    case "start": await cmd({ type: "start" }); botSay("farming started"); break;
    case "stop": await cmd({ type: "stop" }); botSay("farming stopped"); break;
    case "pause": await cmd2("/bot/pause", { reason: "chat" }); botSay("paused — handed over to you"); break;
    case "resume": await cmd2("/bot/resume", { by: "chat" }); botSay("resumed"); break;
    case "profile": if (rest.length) { await onProfile("load", rest.join(" ")); botSay("profile loaded: " + rest.join(" ")); } else botSay("usage: .profile <name>"); break;
    case "unstuck": await cmd({ type: "unstuck" }); botSay("/unstuck sent — the game will move you to town after its delay"); break;
    case "quit": quitHelper(); break;
    default: botSay("unknown command — .help lists them");
  }
}
function renderChatTabs() { for (const el of document.querySelectorAll("[data-chat-tab]")) el.classList.toggle("on", el.getAttribute("data-chat-tab") === UI.chatTab); CHAT_KEY = ""; patchChat((LIVE && LIVE.copilot || {}).chat); }
function quitHelper() {
  if (!window.confirm("Close the helper completely? Farming stops and the process exits (the game keeps running).")) return;
  cmd({ type: "quit" });
  botSay("closing…");
}

// ---- KPI strip + drops column ---------------------------------------------------------------
function hm(sec) { sec = Math.max(0, sec | 0); const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60); return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`; }
function patchSession(st, s) {
  if (!st) return;
  const set = (id, v) => { const e = $("#" + id); if (e) e.textContent = v; };
  set("ss-kills", st.kills); set("ss-kph", st.kph + " / h");
  set("ss-deaths", st.deaths);
  set("st-runtime", hm(s ? s.runtime : st.runtime));
  set("st-since", s && s.runtime ? "since " + new Date(Date.now() - s.runtime * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
  set("ss-xph", abbr(st.xph)); set("ss-xph-sub", st.exp ? "+" + abbr(st.exp) + " total" : "");
  set("ss-adena", abbr(st.adena)); set("ss-adenaph", abbr(st.aph) + " / h");
  const drops = st.drops || [], quest = st.quest || [];
  const total = drops.reduce((a, d) => a + d.count, 0);
  set("ss-drops-n", abbr(total)); set("ss-drops-k", drops.length + " kind" + (drops.length === 1 ? "" : "s"));
  set("rlcount-d", drops.length + quest.length ? (drops.length + " kinds") : "");
  const box = $("#ss-drops");
  if (box && !box.matches(":hover")) {                       // freeze while the cursor is over it
    const row = (d, q) => `<div class="rrow${q ? " q" : ""}" style="cursor:default"><div style="min-width:0"><div class="n">${esc(d.n)}</div><div class="id">${q ? "quest" : ""}</div></div><div class="d">×${d.count.toLocaleString()}</div></div>`;
    box.innerHTML = (drops.length || quest.length) ? drops.map(d => row(d, false)).join("") + quest.map(d => row(d, true)).join("")
      : `<div class="rnone">no drops yet</div>`;
  }
}
function patchRadar(r) {
  if (!r) return;
  const hints = { m: "dbl-click to target", i: "dbl-click to pick up", p: "" };
  for (const k of ["m", "i", "p"]) {
    const list = r.lists[k] || [];
    const count = $("#rlcount-" + k); if (count) count.textContent = list.length + (list.length && hints[k] ? " · " + hints[k] : "");
    const body = $("#rlbody-" + k);
    if (!body || body.matches(":hover")) continue;           // freeze while the pointer is over it
    const rows = list.slice(0, 40);
    const html = rows.length
      ? rows.map(row => `<div class="rrow" data-action="radar" data-kind="${k}" data-obj="${row.obj}" data-x="${row.x}" data-y="${row.y}"><div style="min-width:0"><div class="n">${esc(row.n)}</div><div class="id">${k === "p" ? "player" : "[" + row.id + "]"}</div></div><div class="d">${row.d} u</div></div>`).join("")
      : `<div class="rnone">none in range</div>`;
    const st = body.scrollTop; body.innerHTML = html; body.scrollTop = st;
  }
}
// ---- self-audit card (Alerts view): one row per timing measure, live ---------------------------
let AUDIT_KEY = "";
function patchAudit(a) {
  const rows = $("#audit-rows"), v = $("#audit-verdict"); if (!rows || !a) return;
  const key = JSON.stringify(a);
  if (key === AUDIT_KEY) return;
  AUDIT_KEY = key;
  const bad = /ROBOTIC/.test(a.verdict);
  if (v) { v.textContent = a.verdict; v.className = "pill " + (bad ? "red" : a.verdict === "ok" ? "ac" : "grey"); }
  const cls = (m) => m.verdict === "ROBOTIC" ? "err" : m.verdict === "ok" ? "ok" : "info";
  const fmt = (x) => x == null ? "—" : x.toFixed(2);
  rows.innerHTML = (a.measures || []).map(m => `<div class="arow ${cls(m)}"><span class="tm">${esc(m.label)}</span><span class="lv">${esc(m.verdict.toUpperCase())}</span><span class="mono" style="font-size:12px">n=${m.n}${m.n >= 3 ? ` · mean ${fmt(m.mean)} s · median ${fmt(m.p50)} s · CV <b>${fmt(m.cv)}</b>` : " · not enough samples yet"}</span><span></span></div>`).join("")
    + `<div class="arow info"><span class="tm">session shape</span><span class="lv">INFO</span><span class="mono" style="font-size:12px">${hm(a.duration || 0)} logged · kills ${a.counts.kill || 0} · breaks ${a.counts.break_start || 0} · micro-pauses ${a.counts.micro_pause || 0} · pauses ${a.counts.pause || 0} · longest silent gap ${a.gap == null ? "—" : a.gap + " s"}</span><span></span></div>`;
}

// ---- Alerts view: every active alert + the co-pilot's recent events ---------------------------
let ALIST_KEY = "";
function patchAlertsView(alerts) {
  const box = $("#alist"); if (!box) return;
  alerts = alerts || [];
  const key = alerts.map(a => a.id + (DISMISSED.has(a.id) ? "d" : "")).join(",") + "|" + CP_RECENT.length;
  if (key === ALIST_KEY) return;
  ALIST_KEY = key;
  const lv = (l) => l === "error" ? "err" : l === "warn" ? "warn" : "info";
  const now = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const rows = alerts.map(a => `<div class="arow ${lv(a.level)}${DISMISSED.has(a.id) ? " dim" : ""}"><span class="tm">${esc(now)} · active</span><span class="lv">${a.level === "error" ? "CRITICAL" : "WARNING"}</span><span>${esc(a.msg)}</span>${DISMISSED.has(a.id) ? `<span class="pill grey">dismissed</span>` : `<span class="btn xs" data-action="dismiss-alert" data-arg="${esc(a.id)}">Dismiss</span>`}</div>`)
    .concat(CP_RECENT.slice(0, 40).map(a => `<div class="arow ${a.loud ? "err" : "info"}"><span class="tm">${esc(new Date(a.t * 1000).toLocaleTimeString())}</span><span class="lv">${a.loud ? "ALERT" : "EVENT"}</span><span>${esc(a.kind)}: ${esc(a.text)}</span><span></span></div>`));
  box.innerHTML = rows.join("") || `<div class="rnone">no alerts</div>`;
}

// =========================================================================================
// EVENTS
// =========================================================================================
function onClick(e) {
  const t = e.target;
  if (t.id === "geomap") { mapCanvasClick(e); return; }
  const A = (sel) => t.closest(sel);
  EDIT_GROUP = groupOf(t);
  let x = A("[data-gapply]"); if (x) { applyGroup(x.getAttribute("data-gapply")); return; }
  x = A("[data-grevert]"); if (x) { revertGroup(x.getAttribute("data-grevert")); return; }
  const el = A("[data-action]");
  if (el) {
    const a = el.getAttribute("data-action"), arg = el.getAttribute("data-arg");
    if (a === "apply-all") { applyAll(); return; }
    if (a === "revert-all") { revertAll(); return; }
    if (a === "mode") {
      const jump = el.getAttribute("data-jump");
      setMode(arg);
      if (jump) setTimeout(() => { const g = $("#g-" + jump); if (g) g.scrollIntoView({ behavior: "smooth", block: "start" }); }, 60);
    }
    else if (a === "dismiss-alert") { DISMISSED.add(arg); if (LIVE) patch(LIVE); }
    else if (a === "stop-escape") {
      // STOP now, then use the escape item if one is configured under Player watch
      const item = CFG && CFG.safety && CFG.safety.pw ? +CFG.safety.pw.item || 0 : 0;
      pendingRun = false; pendingUntil = Date.now() + 2000;
      cmd({ type: "stop" }).then(() => { if (item) cmd({ type: "recast_item", id: item }); });
      for (const x of (LIVE && LIVE.alerts) || []) if (x.level === "error") DISMISSED.add(x.id);
      if (LIVE) patch(LIVE);
    }
    else if (a === "unstuck") { if (window.confirm("Send /unstuck? The game teleports you to the nearest town after its delay.")) cmd({ type: "unstuck" }); }
    else if (a === "quit") quitHelper();
    else if (a === "side-more") document.body.classList.toggle("more");
    else if (a === "bot-go") { if (+arg !== +location.port) location.href = `${location.protocol}//${location.hostname}:${arg}/#${UI.mode}`; }   // same tab, other bot
    else if (a === "leave") {
      const say = arg === "logout" ? "Stop farming and LOG OUT to the login screen?\n\nLogging back in needs the password at the PC."
                                   : "Stop farming and go back to the character list?";
      if (window.confirm(say)) cmd({ type: "leave_game", where: arg });
    }
    else if (a === "export-yaml") window.open("/api/config.yaml", "_blank");
    else if (a === "duo-setup") duoSetup();
    else if (a === "chat-send") sendChat();
    else if (a === "chat-chan") {
      const order = ["all", "tell", "party", "clan", "shout", "trade"];
      UI.chatChan = order[(order.indexOf(UI.chatChan) + 1) % order.length];
      const chip = $("#chat-chan"); if (chip) chip.textContent = chanLabel(UI.chatChan);
      const to = $("#chat-to"); if (to) to.classList.toggle("hidden", UI.chatChan !== "tell");
    }
    else if (a === "toggle-run") {
      const cur = pendingRun !== null ? pendingRun : !!(LIVE && LIVE.running);
      const want = !cur;
      pendingRun = want; pendingUntil = Date.now() + 2000;
      const btn = $("#runbtn"); if (btn) { btn.innerHTML = runBtnHTML(want); shownRunning = want; }
      cmd({ type: want ? "start" : "stop" });
    }
    else if (a === "summon") cmd({ type: "summon", cmd: arg });
    else if (a === "pause") { CP_PAUSED = null; cmd2("/bot/pause", { reason: "panel" }); }
    else if (a === "resume") { CP_PAUSED = null; cmd2("/bot/resume", { by: "panel" }); }
    else if (a === "chat-skip") sendReply(arg, "");
    else if (a === "enable-notif") { try { Notification.requestPermission().then(() => { CP_KEY = ""; if (LIVE) patch(LIVE); }); } catch (e) {} }
    else if (a === "reset-stats") cmd({ type: "reset_stats" });
    else if (a === "add-waypoint") {
      cmd({ type: "add_waypoint" }).then(() => refreshFromServer()).then(() => renderContent());
    }
    else if (a === "rest-spot") {
      // stand somewhere safe in game, press it: that spot is where the rest trip goes ("clear" = sit in place)
      cmd({ type: "rest_spot", clear: arg === "clear" }).then(() => refreshFromServer()).then(() => renderContent());
    }
    else if (a === "clear-log") { logCleared = LIVE ? (LIVE.logs || []).length : 0; if (LIVE) patch(LIVE); }
    else if (a === "show-all") { UI.showAll = !UI.showAll; renderContent(); }
    else if (a === "jump") { const g = $("#g-" + arg); if (g) g.scrollIntoView({ behavior: "smooth", block: "start" }); }
    else if (a === "more") {
      if (UI.more.has(arg)) UI.more.delete(arg); else UI.more.add(arg);
      LS.set("more", [...UI.more]);
      const m = document.querySelector(`[data-more="${CSS.escape(arg)}"]`); if (m) m.classList.toggle("open", UI.more.has(arg));
    }
    return;
  }
  x = A("[data-chat-tab]");
  if (x) { UI.chatTab = x.getAttribute("data-chat-tab"); renderChatTabs(); return; }
  x = A("[data-mod]");          // sidebar module switch / consumable switch: flip a CFG boolean, applied at once
  if (x) { if (!CFG) return; const p = x.getAttribute("data-mod"); getAtParent(p)[lastKey(p)] = !getAt(p); applyPaths([p]).then(() => { renderSide(); if (LIVE) patch(LIVE); }); renderSide(); CONS_KEY = ""; if (LIVE) patch(LIVE); return; }
  x = A("[data-qprof]");
  if (x) { onProfile("load", x.getAttribute("data-qprof")).then(renderSide); return; }
  x = A("[data-rngpm]");
  if (x) {
    const p = x.getAttribute("data-rngpm"), d = +x.getAttribute("data-d");
    const spec = RANGES.find(r => r[0] === p); if (!spec || !CFG) return;
    getAtParent(p)[lastKey(p)] = Math.max(spec[2], Math.min(spec[3], (getAt(p) || 0) + d));
    applyPaths([p]); patchRanges(); renderSide(); return;
  }
  x = A("[data-ddtoggle]");
  if (x) { const id = x.getAttribute("data-ddtoggle"); DD.open = DD.open === id ? null : id; DD.q = ""; renderContent(); return; }
  x = A("[data-ddpick]");
  if (x) {
    const path = x.getAttribute("data-path"), id = +x.getAttribute("data-id");
    // add-to-list: the dropdown stays open with its search, to add several in a row
    if (path[0] === "+") { addToList(path.slice(1), id); return; }
    DD.open = null; DD.q = "";
    cfgSet(path, id);
    return;
  }
  x = A("[data-qadd]"); if (x) { addToList(x.getAttribute("data-qadd"), +x.getAttribute("data-id")); return; }
  x = A("[data-add]"); if (x) { const k = x.getAttribute("data-add"); mark(k); listAt(k).push(blankRow(k)); commit(); return; }
  x = A("[data-rm]"); if (x) { const k = x.getAttribute("data-rm"); mark(k); listAt(k).splice(+x.getAttribute("data-i"), 1); commit(); return; }
  x = A("[data-up]"); if (x) { moveRow(x.getAttribute("data-up"), +x.getAttribute("data-i"), -1); return; }
  x = A("[data-down]"); if (x) { moveRow(x.getAttribute("data-down"), +x.getAttribute("data-i"), 1); return; }
  x = A("[data-chip-rm]"); if (x) { const p = x.getAttribute("data-chip-rm"), id = +x.getAttribute("data-id"); cfgSet(p, listAt(p).filter(v => v !== id)); return; }
  x = A("[data-toggle]");
  if (x) {
    const p = x.getAttribute("data-toggle");
    if (p === "__help") { UI.help = !UI.help; LS.set("help", UI.help); document.body.classList.toggle("help", UI.help); renderSide(); renderContent(); return; }
    cfgSet(p, !getAt(p)); return;
  }
  x = A("[data-seg]"); if (x) { cfgSet(x.getAttribute("data-seg"), +x.getAttribute("data-i")); return; }
  x = A("[data-segv]"); if (x) { cfgSet(x.getAttribute("data-segv"), x.getAttribute("data-v")); return; }
  // ROLE: the three mode switches as one choice (exactly one on, or none = farmer); the server
  // resolves them to cfg.mode (_resolve_mode). Pending in the Character group like any edit.
  x = A("[data-role]"); if (x) {
    const r = x.getAttribute("data-role");
    for (const [path, want] of [["party.on", r === "support"], ["assist.on", r === "assist"], ["fish.on", r === "fishing"]]) {
      if (!getAtParent(path)) continue;
      if (!!getAtSafe(path) !== want) { mark(path); getAtParent(path)[lastKey(path)] = want; }
    }
    commit(); return;
  }
  x = A("[data-cond-add]"); if (x) { const p = x.getAttribute("data-cond-add"), par = getAtParent(p), k = lastKey(p); mark(p); if (!Array.isArray(par[k])) par[k] = []; par[k].push({ s: "my_hp", op: "lt", v: 50 }); commit(); return; }
  x = A("[data-cond-rm]"); if (x) { const p = x.getAttribute("data-cond-rm"); mark(p); const a = getAt(p); if (Array.isArray(a)) a.splice(+x.getAttribute("data-i"), 1); commit(); return; }
  x = A("[data-recast]"); if (x) { cmd({ type: "recast_item", id: +x.getAttribute("data-recast") }); return; }
  x = A("[data-bag-use]"); if (x) { bagUse(x); return; }
  x = A("[data-bag-show]"); if (x) { BAG.show = x.getAttribute("data-bag-show"); LS.set("bagShow", BAG.show); bagDraw(); return; }
  x = A("[data-refresh-bag]"); if (x) { bagRefresh(); return; }
  x = A("[data-rebuff]"); if (x) { cmd({ type: "rebuff" }); return; }
  x = A("[data-assist]"); if (x) { cmd({ type: x.getAttribute("data-assist") === "sweep" ? "assist_sweep" : "assist_toggle" }); return; }
  x = A("[data-craft-pick]"); if (x) { const id = +x.getAttribute("data-craft-pick"); CRAFT.sel = (CRAFT.list || []).find(r => r.id === id) || null; CRAFT.q = ""; const q = $("#craft-q"); if (q) q.value = ""; craftRenderList(); craftPlan(); return; }
  x = A("[data-craft]"); if (x) { craftPlan(); return; }
  x = A("[data-map]"); if (x) { const w = x.getAttribute("data-map"); if (w === "follow") MAP.follow = !MAP.follow; else if (w === "r") { MAP.r = +x.getAttribute("data-v"); MAP.center = null; } else if (w === "paint") { MAP.center = null; MAP.imgKey = ""; } else if (w === "clear") { cmd({ type: "map_clear" }); } else mapToolAction(w, x.getAttribute("data-v")); renderTop(); mapTick(); return; }
  x = A("[data-prof]"); if (x) { onProfile(x.getAttribute("data-prof"), x.getAttribute("data-name")); return; }
}
function onChange(e) {
  const t = e.target;
  EDIT_GROUP = groupOf(t);
  if (t.matches("[data-num]")) { const v = parseFloat(t.value); cfgSet(t.getAttribute("data-num"), isNaN(v) ? 0 : v); }
  else if (t.matches("[data-text]")) {
    const p = t.getAttribute("data-text");
    cfgSet(p, t.getAttribute("data-list") ? t.value.split(",").map(s => s.trim()).filter(Boolean) : t.value);
  }
  else if (t.matches("[data-slider]")) { renderContent(); }
  else if (t.matches("[data-cond-subj]")) {
    mark(t.getAttribute("data-cond-subj"));
    const c = getAt(t.getAttribute("data-cond-subj"))[+t.getAttribute("data-i")];
    c.s = t.value;
    const m = condMeta(c.s); c.op = m.ops[0][0];
    c.v = m.val === "num" ? 50 : (m.val === "mobs" ? [] : 0);
    commit();
  } else if (t.matches("[data-cond-op]")) { mark(t.getAttribute("data-cond-op")); getAt(t.getAttribute("data-cond-op"))[+t.getAttribute("data-i")].op = t.value; commit(); }
  else if (t.matches("[data-cond-v]")) { const v = parseFloat(t.value); cfgSet(t.getAttribute("data-cond-v") + "." + t.getAttribute("data-i") + ".v", isNaN(v) ? 0 : v); }
  else if (t.matches("[data-rule-kind]")) { mark(t.getAttribute("data-rule-kind")); const r = getAt(t.getAttribute("data-rule-kind")); r.kind = t.value; r.id = 0; r.cmd = t.value === "pet" ? "attack" : ""; commit(); }
  else if (t.matches("[data-cure-pick]")) { const v = +t.value; if (v) cfgSet(t.getAttribute("data-cure-pick"), v); }
  else if (t.matches("[data-selv]")) { cfgSet(t.getAttribute("data-selv"), t.value); }
  else if (t.matches("[data-who]")) {
    const p = t.getAttribute("data-who");
    if (t.value === "__custom__") { const s = prompt("Members, separated by commas (names as in the party window):", ""); if (s != null && s.trim()) cfgSet(p, s.trim()); else renderContent(); }
    else cfgSet(p, t.value);
  }
  else if (t.matches("[data-rule-cmd]")) { mark(t.getAttribute("data-rule-cmd")); getAt(t.getAttribute("data-rule-cmd")).cmd = t.value; commit(); }
}
function onInput(e) {
  const t = e.target;
  if (t.id === "bag-q") { BAG.q = t.value; bagDraw(); return; }
  EDIT_GROUP = groupOf(t);
  if (t.matches("[data-ddq]")) {
    DD.q = t.value;
    const box = $("#ddopts-" + t.getAttribute("data-ddq"));
    if (box) box.innerHTML = ddOptions(t.getAttribute("data-ddq"), t.getAttribute("data-kind"), t.getAttribute("data-path"), t.getAttribute("data-clearable") === "1");
  } else if (t.matches("[data-slider]")) {
    const path = t.getAttribute("data-slider"), v = +t.value;
    mark(path);
    getAtParent(path)[lastKey(path)] = v;                     // update CFG silently while dragging
    const lbl = document.querySelector(`[data-sliderval="${path}"]`);
    if (lbl) lbl.textContent = sliderLabel(path, v);
    refreshSaveState();
  } else if (t.matches("[data-rng]")) {                       // dashboard range sliders
    const path = t.getAttribute("data-rng"), v = +t.value;
    if (!CFG) return;
    getAtParent(path)[lastKey(path)] = v;
    const lbl = document.querySelector(`[data-rngv="${path}"]`);
    if (lbl) lbl.textContent = (path === "loot.farm" && !v ? "anywhere" : v + " u");
    clearTimeout(window._rngT); window._rngT = setTimeout(() => applyPaths([path]), 250);   // dashboard: applies at once
  } else if (t.id === "setup-q") { UI.q = t.value; applySearch(); updateIndexActive(); }
}
function moveRow(key, i, dir) {
  mark(key);
  const arr = listAt(key), j = i + dir;
  if (j < 0 || j >= arr.length) return;
  [arr[i], arr[j]] = [arr[j], arr[i]];
  commit();
}
function sliderLabel(path, v) {
  if (path === "sum.engage") return v ? v + " units" : "no cap";
  if (path === "loot.farm") return v ? v + " units" : "anywhere";
  if (path === "mv.approach") return v ? v + " units" : "auto (600)";
  if (path === "mv.stuck") return v + "s";
  if (path === "fish.react") return v + " ms";
  if (path === "assist.range") return v + " units";
  if (path === "party.follow_distance" || path === "party.cast_range" || path === "party.assist_range") return v + " units";
  if (path === "spoil.festival_min") return v + " mobs";
  if (path === "spoil.sweep_all_range") return v + " units";
  if (path === "assist.idle") return v + " s";
  if (path === "fish.oops") return v + " %";
  return v + " units";
}
async function onProfile(action, name) {
  if ((action === "new" || action === "save") && pendingCount()) {   // ("create" discards instead: a fresh start)
    if (!window.confirm(pendingCount() + " pending change(s) are not applied yet. Apply them first and save?")) return;
    await applyAll();
  }
  if (action === "create") {
    // a NEW profile from DEFAULTS (or from a template profile) -- the current setup is left alone
    if (pendingCount() && !window.confirm(pendingCount() + " pending change(s) will be discarded. Create a new profile?")) return;
    const n = window.prompt("Name of the new profile:", "");
    if (!n) return;
    const names = ((PROFILES && PROFILES.list) || []).map(p => p.name);
    const from = window.prompt("Start from which profile? Leave EMPTY for clean defaults.\n\nAvailable: " + (names.join(", ") || "(none)"), "");
    if (from === null) return;
    for (const g of Object.keys(PENDING)) delete PENDING[g];
    let res = {};
    try { res = await (await fetch("/api/profiles", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ action: "new", name: n, from: from.trim() }) })).json(); } catch (e) { res = { ok: false, error: String(e) }; }
    if (!res.ok) window.alert("Could not create the profile: " + (res.error || "?"));
    CFG = null; await ensureConfigData();
  } else if (action === "new") {
    const n = window.prompt("Name this profile (snapshots the current settings):", "");
    if (!n) return;
    await cmd2("/api/profiles", { action: "save_as", name: n });
  } else if (action === "save") {
    if (!window.confirm("Save the current settings into profile \"" + name + "\"?")) return;
    await cmd2("/api/profiles", { action: "save", name });
  } else if (action === "load") {
    if (pendingCount() && !window.confirm(pendingCount() + " pending change(s) will be discarded. Load \"" + name + "\"?")) return;
    for (const g of Object.keys(PENDING)) delete PENDING[g];
    await cmd2("/api/profiles", { action: "load", name });
    CFG = null; await ensureConfigData();                    // config changed on the server -> refetch
  } else if (action === "delete") {
    if (!window.confirm("Delete profile \"" + name + "\"?")) return;
    await cmd2("/api/profiles", { action: "delete", name });
  }
  await loadProfiles();
  renderContent();
}
function onDblClick(e) {
  const el = e.target.closest("[data-action=radar]");
  if (!el) return;
  if (el.getAttribute("data-kind") === "i") cmd({ type: "pickup", obj: +el.getAttribute("data-obj"), x: +el.getAttribute("data-x"), y: +el.getAttribute("data-y") });
  else cmd({ type: "target", obj: +el.getAttribute("data-obj") });
}
function onDocMouseDown(e) {   // click outside an open dropdown closes it
  if (DD.open && !e.target.closest("[data-dd]")) { DD.open = null; if (UI.mode === "setup") renderContent(); }
}

// =========================================================================================
// POLL LOOP — one request in flight at a time (setInterval piled them up and the server saw
// connections aborted mid-write)
// =========================================================================================
async function poll() {
  const conn = $("#conn"), txt = $("#conn-txt");
  try {
    const r = await fetch("/api/state", { cache: "no-store" });
    LIVE = await r.json();
  } catch (e) {
    if (conn) conn.classList.add("off");
    if (txt) txt.textContent = "helper not running";
    return;
  }
  if (conn) conn.classList.remove("off");
  if (txt) txt.textContent = "client connected";
  // apart from the fetch: a drawing bug once showed as "helper not running" on a healthy bot, with
  // every panel after it (stats, log, chat, alerts) silently dead
  try { patch(LIVE); } catch (e) { console.error(e); showUiError(e.message); }
  try { if (UI.mode === "setup") refreshNearby(); } catch (e) { console.error(e); }
}
// the state is ~50 KB: 5x a second is fine on a LAN, ~900 MB an hour on a phone's data plan
async function pollLoop() { await poll(); setTimeout(pollLoop, isPhone() ? 1000 : 200); }

renderShell();
pollLoop();
startSSE();
botsLoop();
