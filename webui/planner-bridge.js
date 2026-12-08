/* planner-bridge.js -- connects the Interlude Craft Planner (planner.html, the artifact page served
 * by the console) to the bots on this PC.
 *
 * The planner itself is untouched: it renders every monster as a button with data-mob="<npc id>".
 * This script only ADDS to the page:
 *   - a small bar (bottom right): which bot, what a click does (prefer / spoil / never attack),
 *     and "use my level" -- the planner's level box filled from the bot's live character;
 *   - a "+bot" button after every monster name, and "all to bot" on every hunting-route step.
 * A click goes to /api/team {action: targets} on the console that served this page, which forwards
 * it to the chosen bot's own console (any port 8777-8790). The change is live and saved at once.
 */
(function () {
  "use strict";
  var LS_KEY = "l2b-planner";
  var st = { port: 0, list: "prio" };
  try { Object.assign(st, JSON.parse(localStorage.getItem(LS_KEY) || "{}")); } catch (e) { /* private mode */ }
  function save() { try { localStorage.setItem(LS_KEY, JSON.stringify(st)); } catch (e) { /* ignore */ } }

  var css = document.createElement("style");
  css.textContent =
    ".l2b-bar{position:fixed;right:12px;bottom:12px;z-index:50;display:flex;flex-wrap:wrap;gap:6px;align-items:center;" +
    "max-width:calc(100vw - 24px);background:var(--panel);border:1px solid var(--brass);border-radius:6px;padding:8px 10px;" +
    "box-shadow:var(--shadow);font-size:var(--s-sm)}" +
    ".l2b-bar b{font-family:var(--f-display);letter-spacing:.05em;color:var(--brass)}" +
    ".l2b-bar select{width:auto;padding:3px 6px}" +
    ".l2b-send{margin-left:4px;vertical-align:1px}" +
    ".l2b-step{margin-top:4px}" +
    ".l2b-toast{position:fixed;left:50%;bottom:70px;transform:translateX(-50%);z-index:60;background:var(--ink);color:var(--panel);" +
    "padding:7px 14px;border-radius:5px;font-size:var(--s-sm);max-width:min(560px,calc(100vw - 32px));opacity:0;transition:opacity .2s;pointer-events:none}" +
    ".l2b-toast.show{opacity:.95}" +
    "@media (max-width:640px){.l2b-bar{left:12px;right:12px}}";
  document.head.appendChild(css);

  var bar = document.createElement("div");
  bar.className = "l2b-bar";
  bar.innerHTML =
    '<b>BOT</b>' +
    '<select id="l2b-bot" aria-label="Bot"><option value="0">looking for bots…</option></select>' +
    '<select id="l2b-list" aria-label="What +bot does">' +
    '<option value="prio">+bot = prefer (priority)</option>' +
    '<option value="spoil">+bot = spoil these</option>' +
    '<option value="nospoil">+bot = never spoil</option>' +
    '<option value="ex">+bot = never attack</option></select>' +
    '<button type="button" class="mini" id="l2b-level">use my level</button>';
  document.body.appendChild(bar);
  var toastEl = document.createElement("div");
  toastEl.className = "l2b-toast";
  document.body.appendChild(toastEl);
  var toastT = 0;
  function toast(msg) {
    toastEl.textContent = msg;
    toastEl.classList.add("show");
    clearTimeout(toastT);
    toastT = setTimeout(function () { toastEl.classList.remove("show"); }, 3500);
  }

  var botSel = document.getElementById("l2b-bot");
  var listSel = document.getElementById("l2b-list");
  listSel.value = st.list;
  listSel.addEventListener("change", function () { st.list = listSel.value; save(); });
  var BOTS = [];

  function esc(t) {
    return String(t == null ? "" : t).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function bot() { return BOTS.find(function (b) { return b.port === st.port; }) || null; }

  function setLevel(lv) {
    var inp = document.getElementById("level");
    if (!inp || !lv) return;
    inp.value = lv;
    // the planner re-plans on its own input events
    inp.dispatchEvent(new Event("input", { bubbles: true }));
    inp.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function loadBots(first) {
    fetch("/api/team").then(function (r) { return r.json(); }).then(function (d) {
      BOTS = (d.bots || []).filter(function (b) { return b.name; });
      if (!BOTS.length) {
        botSel.innerHTML = '<option value="0">no bot running</option>';
        return;
      }
      if (!bot()) st.port = BOTS[0].port;
      botSel.innerHTML = BOTS.map(function (b) {
        return '<option value="' + (+b.port) + '">' + esc(b.name) + (b.level ? " · lv " + (+b.level) : "") +
          (b.cls ? " · " + esc(b.cls) : "") + "</option>";
      }).join("");
      botSel.value = String(st.port);
      save();
      if (first && st.autoLevel !== false && bot()) setLevel(bot().level);
    }).catch(function () { botSel.innerHTML = '<option value="0">console not reachable</option>'; });
  }
  botSel.addEventListener("change", function () {
    st.port = +botSel.value; save();
    if (bot()) setLevel(bot().level);
  });
  document.getElementById("l2b-level").addEventListener("click", function () {
    if (bot()) { setLevel(bot().level); toast("Level " + bot().level + " (" + bot().name + ")"); }
    else loadBots(false);
  });

  var LABEL = { prio: "priority list", spoil: "spoil list", nospoil: "never-spoil list", ex: "never-attack list" };
  function send(ids, what) {
    var b = bot();
    if (!b) { toast("No bot selected -- start a bot's console first"); return; }
    fetch("/api/team", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "targets", port: b.port, list: st.list, ids: ids, mode: "add" })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { toast("Not sent: " + (d.error || "error")); return; }
      toast(what + " → " + b.name + "'s " + LABEL[st.list] + " (" + d.ids.length + " mobs on it now, saved)");
    }).catch(function () { toast("Not sent: the console did not answer"); });
  }

  function mobName(btn) { return (btn.textContent || "").trim() || ("npc " + btn.getAttribute("data-mob")); }

  // ADD the buttons after the planner's own render -- it rebuilds whole sections, so a
  // MutationObserver re-adds them to whatever it drew.
  function decorate(root) {
    (root.querySelectorAll ? root : document).querySelectorAll("[data-mob]").forEach(function (m) {
      if (m.nextElementSibling && m.nextElementSibling.classList.contains("l2b-send")) return;
      var b = document.createElement("button");
      b.type = "button";
      b.className = "mini l2b-send";
      b.setAttribute("data-l2b-mob", m.getAttribute("data-mob"));
      b.setAttribute("data-l2b-name", mobName(m));
      b.title = "send this monster to the bot";
      b.textContent = "+bot";
      m.insertAdjacentElement("afterend", b);
    });
    (root.querySelectorAll ? root : document).querySelectorAll(".step").forEach(function (step) {
      if (step.querySelector(".l2b-step")) return;
      var mobs = step.querySelectorAll("[data-mob]");
      if (!mobs.length) return;
      var holder = step.querySelector(".gets") || step;
      var b = document.createElement("button");
      b.type = "button";
      b.className = "mini l2b-step";
      b.textContent = "all " + mobs.length + " to bot";
      b.title = "send every monster of this step to the bot";
      holder.appendChild(b);
    });
  }
  var pending = false;
  new MutationObserver(function () {
    if (pending) return;
    pending = true;
    requestAnimationFrame(function () { pending = false; decorate(document); });
  }).observe(document.body, { childList: true, subtree: true });
  decorate(document);

  document.addEventListener("click", function (ev) {
    var one = ev.target.closest("[data-l2b-mob]");
    if (one) {
      ev.preventDefault(); ev.stopPropagation();
      send([+one.getAttribute("data-l2b-mob")], one.getAttribute("data-l2b-name"));
      return;
    }
    var step = ev.target.closest(".l2b-step");
    if (step) {
      ev.preventDefault(); ev.stopPropagation();
      var box = step.closest(".step");
      var ids = [], seen = {};
      box.querySelectorAll("[data-mob]").forEach(function (m) {
        var id = +m.getAttribute("data-mob");
        if (id && !seen[id]) { seen[id] = 1; ids.push(id); }
      });
      send(ids, ids.length + " monsters");
    }
  }, true);

  loadBots(true);
  setInterval(function () { loadBots(false); }, 30000);   // a bot started later shows up
})();
