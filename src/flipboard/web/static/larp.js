// LARP mode: a purely cosmetic sci-fi skin over the board. It only restyles and relabels; every button, form and
// handler is the same element doing the same thing. Relabelled controls keep their real name in the tooltip.
(() => {
const KEY = "pirikupas-larp";
const root = document.documentElement;

const WORDS = {
  // stages
  "Found": "Signal Acquired", "Candidate": "Quantum Candidate", "Discarded": "Event Horizon",
  "Approved": "Commander Sanctioned", "Contacted": "First Contact", "Negotiating": "Diplomatic Entanglement",
  "Agreed": "Treaty Ratified", "Lost": "Lost to the Void", "Bought": "Asset Captured",
  "Inspected": "Spectral Analysis", "Prepared": "Hyperdrive Primed", "Drafted": "Transmission Encoded",
  "Listed": "Broadcasting", "Liquidate": "Supernova Protocol", "Reserved": "Orbit Locked",
  "Handed over": "Teleported", "Done": "Mission Complete", "Archived": "Deep Archive",
  // lanes
  "Acquire": "Phase I // Harvest Vector", "Prepare": "Phase II // Matter Refinement", "Sell": "Phase III // Market Singularity",
  // header and panel
  "+ New search": "⌖ Launch Probe Swarm", "⚙ Settings": "⚙ Core Calibration", "Start search": "ENGAGE PROBES",
  "Add tab": "Fork Dimension", "Re-evaluate": "Re-run Neural Consensus", "Load seller profile": "Deep-scan Lifeform",
  "Approve only": "Sanction (silent mode)", "Save": "Commit to Ledger", "Send": "Transmit",
  "Send again": "Retransmit Packet", "Add note": "Append to Captain's Log", "Copy": "Clone to Clipboard Matrix",
  "Copy price": "Clone Price Vector", "Copy delivery details": "Clone Teleport Coordinates", "Save price": "Lock Price Vector",
  "Dismiss review flag": "Silence Anomaly Alarm", "Retry draft": "Re-synthesize Transmission", "Removed": "Purged",
  "Accept": "Ratify", "Reject": "Veto", "Save settings": "Recalibrate Core",
  "Seller profile": "Lifeform Dossier", "Approve and contact the seller": "Sanction & Initiate First Contact",
  "First message": "Opening Transmission", "Message the seller": "Hail Lifeform", "Listing draft": "Encoded Broadcast",
  "Next step": "Trajectory Options", "Note": "Captain's Log", "History": "Temporal Record",
  "● Idle": "● Core idling · awaiting directives",
};
const PATTERNS = [
  [/^→ (.+)$/, (m) => `⇒ Warp to ${WORDS[m[1]] || m[1]}`],
  [/^Approve & send via (.+)$/, (m) => `⚡ Sanction + Transmit via ${m[1]} Relay`],
  [/^Send via (.+)$/, (m) => `Transmit via ${m[1]} Relay`],
  [/^Chat with (seller|buyer)(.*)$/, (m) => `Comms Channel // ${m[1] === "seller" ? "Supplier" : "Acquirer"} Lifeform${m[2]}`],
  [/^\+(\d+) more$/, (m) => `+${m[1]} more in hyperspace`],
];
const SELECTOR = ".lane h2, .column h3, .collapsed summary, .panel h3, .panel .stage, button, summary, .settings-link, .statusbar .worker";

let on = localStorage.getItem(KEY) === "1";
let observer = null;
let timers = [];

function relabel(el) {
  for (const node of el.childNodes) {
    if (node.nodeType !== Node.TEXT_NODE || !node.textContent.trim()) continue;
    const raw = node._larpOrig ?? node.textContent;
    const text = raw.trim();
    let out = WORDS[text];
    if (!out) for (const [re, fn] of PATTERNS) { const m = text.match(re); if (m) { out = fn(m); break; } }
    if (!out) continue;
    node._larpOrig = raw;
    node.textContent = raw.replace(text, out);
    if (el.matches("button, summary, a") && !el.hasAttribute("data-larp-title")) {
      el.setAttribute("data-larp-title", el.getAttribute("title") ?? "");
      el.setAttribute("data-larp-orig", text);
      el.title = `${el.title ? el.title + " · " : ""}real action: ${text}`;
    }
  }
}

function restore() {
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) if (n._larpOrig !== undefined) { n.textContent = n._larpOrig; delete n._larpOrig; }
  document.querySelectorAll("[data-larp-title]").forEach(el => {
    // board.js rebuilds a busy button's innerHTML, which drops the remembered text node: put the label back by hand.
    const label = [...el.childNodes].find(n => n.nodeType === Node.TEXT_NODE && n.textContent.trim());
    if (label) label.textContent = label.textContent.replace(label.textContent.trim(), el.getAttribute("data-larp-orig"));
    el.removeAttribute("data-larp-orig");
    const t = el.getAttribute("data-larp-title");
    t ? el.title = t : el.removeAttribute("title");
    el.removeAttribute("data-larp-title");
  });
  document.querySelectorAll(".larp-x").forEach(el => el.remove());
}

const hex = (n) => Array.from({ length: n }, () => "0123456789ABCDEF"[Math.random() * 16 | 0]).join("");
const pick = (a) => a[Math.random() * a.length | 0];

function decorate() {
  document.querySelectorAll(SELECTOR).forEach(relabel);
  document.querySelectorAll(".card").forEach(card => {
    if (card.querySelector(".larp-tag")) return;
    const tag = document.createElement("div");
    tag.className = "larp-x larp-tag";
    const id = Number(card.dataset.id || 0);
    tag.textContent = `ASSET 0x${(id * 2654435761 >>> 0).toString(16).toUpperCase().padStart(8, "0")} · ψ=${(id % 97 / 97).toFixed(3)}`;
    card.prepend(tag);
  });
}

// --- ambient chrome --------------------------------------------------------------------------------------------
function stars() {
  const c = document.createElement("canvas");
  c.className = "larp-x larp-stars";
  document.body.prepend(c);
  const ctx = c.getContext("2d");
  let pts = [];
  const size = () => {
    c.width = innerWidth; c.height = innerHeight;
    pts = Array.from({ length: 260 }, () => ({ x: Math.random() * c.width, y: Math.random() * c.height, z: Math.random() }));
  };
  size(); addEventListener("resize", size);
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const frame = () => {
    if (!c.isConnected) return;
    ctx.fillStyle = "rgba(2,4,12,.35)"; ctx.fillRect(0, 0, c.width, c.height);
    for (const p of pts) {
      if (!still) { p.x -= .15 + p.z * 1.4; if (p.x < 0) { p.x = c.width; p.y = Math.random() * c.height; } }
      ctx.fillStyle = `rgba(${150 + p.z * 105 | 0},${200 + p.z * 55 | 0},255,${.3 + p.z * .7})`;
      ctx.fillRect(p.x, p.y, p.z * 2 + .5, p.z * 2 + .5);
    }
    requestAnimationFrame(frame);
  };
  frame();
}

const LOG_VERBS = ["Collapsing", "Entangling", "Recalibrating", "Defragmenting", "Harmonizing", "Triangulating",
  "Bootstrapping", "Re-weighting", "Folding", "Synchronizing", "Hashing", "Annealing", "Interpolating"];
const LOG_NOUNS = ["price wavefunction", "seller sentiment tensor", "Vinted flux capacitor", "skelbiu.lt subspace relay",
  "arbitrage manifold", "haggle-coefficient lattice", "profit eigenvector", "comparables hypercube",
  "liquidity plasma", "negotiation qubits", "depreciation gradient", "market dark matter", "LLM council quorum"];

function hud() {
  const box = document.createElement("div");
  box.className = "larp-x larp-hud";
  box.setAttribute("aria-hidden", "true");
  box.innerHTML = `
    <div class="larp-radar"><svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="46"/><circle cx="50" cy="50" r="30"/>
      <circle cx="50" cy="50" r="14"/><line x1="50" y1="2" x2="50" y2="98"/><line x1="2" y1="50" x2="98" y2="50"/>
      <path class="sweep" d="M50 50 L50 4 A46 46 0 0 1 90 28 Z"/></svg></div>
    <div class="larp-meters"></div>
    <pre class="larp-log"></pre>`;
  document.body.append(box);
  const meters = box.querySelector(".larp-meters");
  const names = ["FLUX", "ENTROPY", "WARP", "GREED IDX", "QBIT COH", "ALPHA"];
  meters.innerHTML = names.map(n => `<div><span>${n}</span><i><b></b></i><em></em></div>`).join("");
  const log = box.querySelector(".larp-log");
  const lines = [];
  const tick = () => {
    meters.querySelectorAll("div").forEach(d => {
      const v = Math.random();
      d.querySelector("b").style.width = `${(v * 100).toFixed(0)}%`;
      d.querySelector("em").textContent = (v * 9999).toFixed(1);
    });
    const real = document.querySelector(".statusbar .worker")?.textContent.trim().replace(/\s+/g, " ");
    lines.push(Math.random() < .15 && real ? `[0x${hex(4)}] CORE ▸ ${real}`
      : `[0x${hex(4)}] ${pick(LOG_VERBS)} ${pick(LOG_NOUNS)}… ${pick(["OK", "OK", "OK", "Δ" + hex(3), "NOMINAL", "∞"])}`);
    if (lines.length > 14) lines.shift();
    log.textContent = lines.join("\n");
  };
  tick();
  timers.push(setInterval(tick, 700));

  const ticker = document.createElement("div");
  ticker.className = "larp-x larp-ticker";
  ticker.setAttribute("aria-hidden", "true");
  ticker.innerHTML = `<span>${Array.from({ length: 40 }, () => `${hex(2)}:${hex(6)}`).join("  ·  ")}</span>`;
  document.body.append(ticker);
}

function hudBrand() {
  document.querySelectorAll(".brand").forEach(b => {
    if (b.querySelector(".larp-x")) return;
    const s = document.createElement("small");
    s.className = "larp-x";
    s.textContent = "HYPERDIMENSIONAL ARBITRAGE NEXUS · BUILD 3000." + hex(4);
    b.append(s);
  });
}

function enable() {
  root.classList.add("larp");
  stars(); hud(); hudBrand(); decorate();
  let pending = false;
  observer = new MutationObserver(() => {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => { pending = false; observer.disconnect(); decorate(); watch(); });
  });
  const watch = () => observer.observe(document.body, { childList: true, subtree: true });
  watch();
}

function disable() {
  root.classList.remove("larp");
  observer?.disconnect(); observer = null;
  timers.forEach(clearInterval); timers = [];
  restore();
}

window.toggleLarp = (button) => {
  on = !on;
  localStorage.setItem(KEY, on ? "1" : "0");
  on ? enable() : disable();
  syncButtons();
};
function syncButtons() {
  document.querySelectorAll(".larp-toggle").forEach(b => {
    b.setAttribute("aria-pressed", on);
    b.textContent = on ? "◉ LARP" : "◌ LARP";
  });
}
syncButtons();
if (on) enable();
})();
