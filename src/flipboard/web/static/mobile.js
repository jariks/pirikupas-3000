// Phone layout helpers. Only active while the phone media query matches; the desktop board is left alone.
// No new writes: every action still goes through board.js and the server's move rules.
(() => {
  const mq = window.matchMedia("(max-width: 760px)");
  const root = document.documentElement;
  const board = document.getElementById("board");
  const stagesNav = document.getElementById("m-stages");
  const backdrop = document.getElementById("m-backdrop");
  const panel = document.getElementById("panel");
  const tabKey = `pirikupas-stage-${document.body.dataset.tab || ""}`;
  const PREFERRED = ["candidate", "negotiating", "agreed", "contacted", "approved", "found"];

  const sheets = () => [...document.querySelectorAll(".new-search, .add-tab")];

  // --- stage switcher: one column at a time ----------------------------------------------------------------
  function currentStage(columns) {
    const saved = sessionStorage.getItem(tabKey);
    if (saved && columns.some(c => c.dataset.stage === saved)) return saved;
    const count = (c) => c.querySelectorAll(".col-body > .card").length;
    for (const st of PREFERRED) {
      const col = columns.find(c => c.dataset.stage === st);
      if (col && count(col)) return st;
    }
    return (columns.find(count) || columns[0])?.dataset.stage;
  }

  function showStage(stage, scroll) {
    if (!board) return;
    sessionStorage.setItem(tabKey, stage);
    board.querySelectorAll(".lane, .column").forEach(el => el.classList.remove("m-active"));
    const col = board.querySelector(`.column[data-stage="${stage}"]`);
    if (!col) return;
    col.classList.add("m-active");
    col.closest(".lane")?.classList.add("m-active");
    stagesNav?.querySelectorAll("button").forEach(b => {
      const on = b.dataset.stage === stage;
      b.setAttribute("aria-pressed", on);
      if (on && scroll !== false) stagesNav.scrollTo({ left: b.offsetLeft - (stagesNav.clientWidth - b.offsetWidth) / 2,
                                                       behavior: scroll ? "smooth" : "auto" });
    });
    if (scroll && stagesNav) {
      const top = stagesNav.getBoundingClientRect().top + window.scrollY;
      if (window.scrollY > top) window.scrollTo({ top });
    }
  }

  let first = true;
  function buildStages() {
    if (!board || !stagesNav) return;
    const columns = [...board.querySelectorAll(".lane .column")];
    if (!columns.length) { stagesNav.hidden = true; return; }
    const keepScroll = stagesNav.scrollLeft;
    stagesNav.replaceChildren();
    for (const lane of board.querySelectorAll(".lane")) {
      const sep = document.createElement("span");
      sep.className = "m-sep";
      sep.textContent = lane.querySelector("h2")?.textContent || "";
      stagesNav.appendChild(sep);
      for (const col of lane.querySelectorAll(".column")) {
        const n = col.querySelectorAll(".col-body > .card").length;
        const b = document.createElement("button");
        b.type = "button";
        b.dataset.stage = col.dataset.stage;
        b.className = [col.classList.contains("human") && "human", !n && "empty",
          col.querySelector(".card.review") && "has-review"].filter(Boolean).join(" ");
        b.append(col.querySelector("h3")?.firstChild?.textContent.trim() || col.dataset.stage);
        const count = document.createElement("b");
        count.textContent = col.querySelector("h3 .count")?.textContent || n;
        b.appendChild(count);
        b.onclick = () => showStage(col.dataset.stage, true);
        stagesNav.appendChild(b);
      }
    }
    const lanes = board.querySelector(".lanes");
    if (lanes && stagesNav.nextElementSibling !== lanes) lanes.before(stagesNav);  // the board swap drops it: put it back
    stagesNav.hidden = false;
    stagesNav.scrollLeft = keepScroll;
    root.classList.add("m-staged");
    showStage(currentStage(columns), first ? undefined : false);
    first = false;
  }

  // Swipe left/right on the board to move to the next/previous stage.
  let touch = null;
  board?.addEventListener("touchstart", (e) => {
    if (!mq.matches || e.touches.length !== 1) { touch = null; return; }
    const t = e.touches[0];
    touch = e.target.closest("input, textarea, select, .photos, table") ? null : { x: t.clientX, y: t.clientY, at: Date.now() };
  }, { passive: true });
  board?.addEventListener("touchend", (e) => {
    if (!touch || !stagesNav) return;
    const t = e.changedTouches[0];
    const dx = t.clientX - touch.x, dy = t.clientY - touch.y;
    const quick = Date.now() - touch.at < 600;
    touch = null;
    if (!quick || Math.abs(dx) < 70 || Math.abs(dy) > Math.abs(dx) * 0.5) return;
    const buttons = [...stagesNav.querySelectorAll("button")];
    const i = buttons.findIndex(b => b.getAttribute("aria-pressed") === "true");
    const next = buttons[i + (dx < 0 ? 1 : -1)];
    if (next) showStage(next.dataset.stage, true);
  }, { passive: true });

  // Drag-and-drop makes no sense with one column on screen (and fights scrolling): moves go through the card panel.
  function lockDrag() {
    if (!window.Sortable) return;
    document.querySelectorAll(".col-body").forEach(el => Sortable.get(el)?.option("disabled", mq.matches));
  }

  // --- bottom sheets (search, add tab) ------------------------------------------------------------------------
  function syncSheets() {
    const open = mq.matches && sheets().some(d => d.open);
    if (backdrop) backdrop.hidden = !open;
    document.querySelectorAll("[data-m-sheet]").forEach(b =>
      b.setAttribute("aria-expanded", !!document.querySelector(b.dataset.mSheet)?.open));
    lockScroll();
  }
  function closeSheets() { sheets().forEach(d => d.open = false); syncSheets(); }
  sheets().forEach(d => d.addEventListener("toggle", () => {
    if (d.open && mq.matches) {
      sheets().forEach(o => o !== d && (o.open = false));
      d.querySelector("input:not([type=hidden])")?.focus({ preventScroll: true });
    }
    syncSheets();
  }));
  backdrop?.addEventListener("click", closeSheets);
  document.querySelectorAll("[data-m-sheet]").forEach(b => b.addEventListener("click", () => {
    const d = document.querySelector(b.dataset.mSheet);
    if (!d) return;
    const opening = !d.open;
    closeSheets();
    d.open = opening;
  }));
  document.getElementById("search-form")?.addEventListener("submit", () => mq.matches && setTimeout(closeSheets, 0));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && mq.matches) closeSheets(); });

  // --- card panel: lock the page behind it, and let the phone's back button close it ---------------------------
  let pushed = false;
  function lockScroll() {
    const panelOpen = panel && !panel.classList.contains("hidden");
    root.classList.toggle("m-locked", mq.matches && (panelOpen || sheets().some(d => d.open)));
  }
  if (panel) new MutationObserver(() => {
    const open = !panel.classList.contains("hidden");
    lockScroll();
    if (!mq.matches) return;
    if (open && !pushed) { history.pushState({ mPanel: true }, ""); pushed = true; }
    else if (!open && pushed) { pushed = false; history.back(); }
  }).observe(panel, { attributes: true, attributeFilter: ["class"] });
  window.addEventListener("popstate", () => {
    if (!pushed) return;
    pushed = false;
    closePanel();
    if (!panel.classList.contains("hidden")) { history.pushState({ mPanel: true }, ""); pushed = true; }  // kept open: unsaved edits
  });

  // --- bottom nav ---------------------------------------------------------------------------------------------
  function attention() {
    const n = document.querySelectorAll(".attention .banner, #status .status-banner").length;
    document.querySelectorAll(".m-count").forEach(el => { el.textContent = n; el.hidden = !n; });
  }
  document.getElementById("m-attention")?.addEventListener("click", () => {
    closeSheets();
    const target = document.querySelector(".attention, #status .status-banner");
    if (target) target.scrollIntoView({ behavior: "smooth", block: "start" });
    else toast("Nothing needs your attention");
  });
  document.getElementById("m-top")?.addEventListener("click", (e) => {
    if (!board) return;
    e.preventDefault();
    closeSheets();
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  // --- wiring -------------------------------------------------------------------------------------------------
  function apply() {
    if (mq.matches) buildStages();
    else { root.classList.remove("m-staged"); if (stagesNav) stagesNav.hidden = true; }
    lockDrag();
    syncSheets();
    attention();
  }
  document.body.addEventListener("htmx:afterSwap", (e) => {
    if (e.detail.target.id === "board") apply();
    if (e.detail.target.id === "status") attention();
  });
  mq.addEventListener("change", apply);
  apply();
})();
