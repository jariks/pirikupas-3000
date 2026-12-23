// Board interactions: drag between columns, card panel, forms. All writes go through the server's move rules.
let dragging = false;
let openId = null;
let panelRequest = 0;
let panelOpener = null;
let boardState = null;
const fieldDefaults = new WeakMap();
const submittedFields = new WeakMap();

function csrf() {
  const m = document.cookie.match(/(?:^|; )csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : "";
}

document.body.addEventListener("htmx:configRequest", (e) => { e.detail.headers["X-CSRF-Token"] = csrf(); });
document.body.addEventListener("htmx:beforeSwap", (e) => {
  if (e.detail.target.id !== "board") return;
  const board = e.detail.target;
  boardState = {
    stages: [...board.querySelectorAll(".column, .collapsed details")].map(el => ({
      stage: el.dataset.stage, expanded: el.hasAttribute("data-expanded"), open: el.open,
      scroll: el.querySelector(".col-body")?.scrollTop,
    })),
    lanes: [...board.querySelectorAll(".columns")].map(el => el.scrollLeft),
    focus: document.activeElement.closest("[data-id]")?.dataset.id,
    y: window.scrollY,
  };
});
document.body.addEventListener("htmx:afterSwap", (e) => {
  if (e.detail.target.id !== "board") return;
  initBoard();
  if (!boardState) return;
  for (const state of boardState.stages) {
    const el = e.detail.target.querySelector(`[data-stage="${state.stage}"]`);
    if (!el) continue;
    if (state.expanded) expandCards(el);
    if (state.open !== undefined) el.open = state.open;
    if (state.scroll !== undefined) el.querySelector(".col-body").scrollTop = state.scroll;
  }
  e.detail.target.querySelectorAll(".columns").forEach((el, i) => el.scrollLeft = boardState.lanes[i]);
  if (boardState.focus) e.detail.target.querySelector(`[data-id="${boardState.focus}"]`)?.focus({ preventScroll: true });
  window.scrollTo(0, boardState.y);
  boardState = null;
});

// The button that started the current action: it shows a spinner and is locked until the server answers.
let lastButton = null;
document.addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (b) { lastButton = b; if (b.form) b.form._submitter = b; }
}, true);

function busy(button, on) {
  if (!button) return;
  if (on) {
    button.dataset.label = button.innerHTML;
    button.disabled = true;
    button.classList.add("busy");
    button.innerHTML = '<span class="spinner"></span>' + button.innerHTML;
  } else {
    button.disabled = false;
    button.classList.remove("busy");
    if (button.dataset.label !== undefined) button.innerHTML = button.dataset.label;
  }
}

async function post(url, body) {
  const button = lastButton && document.body.contains(lastButton) ? lastButton : null;
  lastButton = null;
  busy(button, true);
  let data;
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "X-CSRF-Token": csrf() },
      body: body instanceof FormData ? new URLSearchParams(body) : new URLSearchParams(body || {}),
    });
    const text = await res.text();
    try { data = JSON.parse(text); } catch (_) { data = { ok: res.ok, reasons: [text.slice(0, 300) || `HTTP ${res.status}`] }; }
    if (!res.ok && data.ok === undefined) data.ok = false;
    if (res.status === 403 && /csrf/.test(text)) data.reasons = ["Session expired: reload the page and try again"];
  } catch (err) {
    data = { ok: false, reasons: ["Cannot reach the server (network or server down). Nothing was changed."] };
  }
  busy(button, false);
  if (!data.ok) toast((data.reasons || ["Refused"]).join("; "), true);
  return data;
}

// Successes fade after 4 s; errors stay until you close them, so nothing fails silently.
function toast(text, bad) {
  const t = document.getElementById("toast");
  if (!t) return;
  t.innerHTML = "";
  const span = document.createElement("span");
  span.textContent = (bad ? "⚠ " : "✓ ") + text;
  t.appendChild(span);
  const x = document.createElement("button");
  x.className = "icon";
  x.textContent = "×";
  x.setAttribute("aria-label", "Dismiss notification");
  x.onclick = () => (t.className = "toast hidden");
  t.appendChild(x);
  t.className = "toast" + (bad ? " bad" : "");
  clearTimeout(t._h);
  if (!bad) t._h = setTimeout(() => (t.className = "toast hidden"), 4000);
}

function refreshBoard() {
  if (dragging || !document.getElementById("board")) return;
  htmx.trigger(document.body, "refresh-board");
}

function showAll(button) {
  const container = button.closest("[data-stage]");
  expandCards(container);
}

async function expandCards(container) {
  container.dataset.expanded = "true";
  const button = container.querySelector(".more");
  const table = container.querySelector("table");
  if (table && button) {  // a collapsed stage: the server rendered only the first rows
    const tab = new URLSearchParams(document.getElementById("board").getAttribute("hx-get").split("?")[1]).get("tab");
    const res = await fetch(`/board/rows/${container.dataset.stage}?tab=${tab || ""}`);
    if (!res.ok) { toast(`Could not load all cards: HTTP ${res.status}`, true); return; }
    table.innerHTML = await res.text();
  }
  const shown = container.querySelector(".shown");
  if (shown) shown.textContent = container.querySelectorAll("tr").length;
  if (button) button.hidden = true;
}

function fieldValue(el) {
  return el.type === "checkbox" || el.type === "radio" ? el.checked : el.value;
}

function panelFields() {
  const fields = new Map();
  document.querySelectorAll("#panel form").forEach(form => {
    const key = [form.getAttribute("onsubmit"), [...form.querySelectorAll('input[type="hidden"]')].map(el => [el.name, el.value])];
    [...form.elements].filter(el => el.matches('textarea, select, input:not([type="hidden"]):not([type="submit"]):not([type="file"])'))
      .forEach((el, i) => fields.set(JSON.stringify([key, el.name, i]), el));
  });
  return fields;
}

function panelDrafts() {
  return [...panelFields()].filter(([, el]) => fieldValue(el) !== fieldDefaults.get(el));
}

// Keep only edits; server updates to untouched fields must remain visible after a panel action.
function saveSubmitted(form) {
  for (const [el, value] of submittedFields.get(form) || []) fieldDefaults.set(el, value);
}

document.addEventListener("submit", e => {
  if (e.target.closest("#panel")) submittedFields.set(e.target,
    [...panelFields().values()].filter(el => el.form === e.target).map(el => [el, fieldValue(el)]));
}, true);

async function openCard(id, want, error) {
  id = Number(id);
  const same = id === openId;
  if (!same && openId !== null && panelDrafts().length && !confirm("Discard unsaved card edits?")) return;
  if (!same && !document.activeElement.closest("#panel")) panelOpener = document.activeElement;
  openId = id;
  const request = ++panelRequest;
  const p = document.getElementById("panel");
  const q = new URLSearchParams();
  if (want) q.set("want", want);
  if (error) q.set("error", error);
  p.classList.remove("hidden");
  if (!same) {
    p.innerHTML = '<div class="loading"><span class="spinner"></span> Loading card…</div>';
    p.scrollTop = 0;
    p.focus({ preventScroll: true });
  }
  try {
    const res = await fetch(`/card/${id}?${q}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const html = await res.text();
    if (id !== openId || request !== panelRequest) return;
    const scroll = p.scrollTop;
    const hadFocus = p.contains(document.activeElement);
    const active = [...panelFields()].find(([, el]) => el === document.activeElement);
    const drafts = same ? panelDrafts().map(([key, el]) => [key, fieldValue(el)]) : [];
    const selection = active && [active[1].selectionStart, active[1].selectionEnd];
    p.innerHTML = html;
    initPhotoOrder(p);
    p.querySelector(".close")?.setAttribute("aria-label", "Close card");
    const fields = panelFields();
    for (const el of fields.values()) fieldDefaults.set(el, fieldValue(el));
    for (const [key, value] of drafts) {
      const el = fields.get(key);
      if (!el) continue;
      if (typeof value === "boolean") el.checked = value; else el.value = value;
      el.dispatchEvent(new Event("input", { bubbles: true }));
    }
    if (same && active) {
      const el = fields.get(active[0]);
      (el || p).focus({ preventScroll: true });
      if (el && selection[0] !== null && el.setSelectionRange) el.setSelectionRange(...selection);
    } else if (same && hadFocus) p.focus({ preventScroll: true });
    if (same) p.scrollTop = scroll;
  } catch (err) {
    if (id !== openId || request !== panelRequest) return;
    if (same) { toast(`Could not reload card #${id}: ${err.message}`, true); return; }
    p.innerHTML = `<div class="banner red">Could not load card #${id}: ${err.message}. <button onclick="openCard(${id})">Retry</button></div>`;
  }
}

function closePanel() {
  if (openId === null) return;
  if (panelDrafts().length && !confirm("Discard unsaved card edits?")) return;
  openId = null;
  ++panelRequest;
  document.getElementById("panel").classList.add("hidden");
  const opener = panelOpener?.isConnected ? panelOpener : document.querySelector(`[data-id="${panelOpener?.dataset.id}"]`);
  opener?.focus({ preventScroll: true });
}

async function afterWrite(data, id, form) {
  if (data.ok) {
    if (form) saveSubmitted(form);
    refreshBoard();
    if (id && Number(id) === openId) openCard(id);
    return;
  }
  const msg = (data.reasons || ["refused"]).join("; ");
  if (form && form.querySelector(".errors")) form.querySelector(".errors").textContent = "⚠ " + msg;
}

async function submitMove(form, id) {
  const data = await post(`/card/${id}/move`, new FormData(form));
  if (data.ok) toast(`Moved to ${new FormData(form).get("to")}`);
  afterWrite(data, id, form);
  return false;
}

async function submitUpdate(form, id) {
  const data = await post(`/card/${id}/update`, new FormData(form));
  if (data.ok) toast("Saved");
  afterWrite(data, id, form);
  return false;
}

async function submitResale(form, id, action) {
  if ((action === 'approve' || action === 'check') && form.closest('.resale').querySelector('[data-resale-editor][data-dirty]')) {
    toast('Save the edited resale details before checking or approving them', true);
    return false;
  }
  const body = new FormData(form);
  form.querySelectorAll("[data-photo-order]").forEach(box => body.set(`${box.dataset.photoOrder}:photos`,
    [...box.querySelectorAll("[data-index]")].filter(el => el.querySelector("input").checked).map(el => el.dataset.index).join(",")));
  const data = await post(`/card/${id}/resale/${action}`, body);
  if (data.ok) toast(data.note || (action === 'approve' ? 'Approved: publishing on the next worker tick' : 'Saved'));
  afterWrite(data, id, form);
  return false;
}

// Files need multipart; post() sends url-encoded bodies.
async function uploadResalePhotos(form, id) {
  if (form.closest('.resale').querySelector('[data-resale-editor][data-dirty]')) {
    toast('Save the edited resale details before uploading photos', true);
    return false;
  }
  const button = form.querySelector("button");
  busy(button, true);
  let data;
  try {
    const res = await fetch(`/card/${id}/resale/upload`, { method: "POST", headers: { "X-CSRF-Token": csrf() }, body: new FormData(form) });
    const text = await res.text();
    try { data = JSON.parse(text); } catch (_) { data = { ok: false, reasons: [text.slice(0, 300) || `HTTP ${res.status}`] }; }
  } catch (err) {
    data = { ok: false, reasons: [`Upload failed: ${err.message}`] };
  } finally {
    busy(button, false);
  }
  if (data.ok) toast(data.note);
  afterWrite(data, id, form);
  return false;
}

function numberPhotos(box) {
  let n = 0;
  box.querySelectorAll("[data-index]").forEach(el => {
    el.querySelector(".pos").textContent = el.querySelector("input").checked ? `#${++n}` : "";
  });
}

function initPhotoOrder(root) {
  root.querySelectorAll("[data-photo-order]").forEach(box => {
    numberPhotos(box);
    box.addEventListener("change", () => numberPhotos(box));
    if (window.Sortable) Sortable.create(box, {
      animation: 120,
      onEnd: () => { numberPhotos(box); box.querySelector("input").dispatchEvent(new Event("input", { bubbles: true })); },
    });
  });
}

document.addEventListener('input', (event) => {
  const editor = event.target.closest('[data-resale-editor]');
  if (!editor) return;
  editor.dataset.dirty = 'true';
  editor.querySelector('.errors').textContent = 'Save these changes before approving publication.';
  const approve = editor.closest('.resale').querySelector('[data-resale-approval] button');
  if (approve) approve.disabled = true;
});

async function submitSend(form, id) {
  const data = await post(`/card/${id}/send`, new FormData(form));
  if (data.ok) toast("Approved: the worker sends it on its next tick");
  afterWrite(data, id, form);
  return false;
}

async function submitApprove(form, id) {
  const body = new FormData(form);
  if (form._submitter && form._submitter.name === "send") body.set("send", "1");
  const data = await post(`/card/${id}/approve`, body);
  if (data.ok) toast(data.note || (body.get("send") ? "Approved: the worker sends the message on its next tick" : "Saved"));
  afterWrite(data, id, form);
  return false;
}

async function toggleAuto(id, on) {
  const data = await post(`/card/${id}/auto`, { on: on ? "1" : "0" });
  if (data.ok) toast(`AI negotiation ${on ? "on" : "off"}`);
  if (data.ok && Number(id) === openId) openCard(id);
}

async function submitNote(form, id) {
  const data = await post(`/card/${id}/note`, new FormData(form));
  if (data.ok) toast("Note added");
  afterWrite(data, id, form);
  return false;
}

async function act(url, id) {
  const data = await post(url);
  if (data.ok) toast(data.note || "Done");
  afterWrite(data, id);
}

// Hide a chat banner at once; the server remembers it until there is news on that chat.
async function dismissBanner(key, button) {
  button.closest(".banner").remove();
  await post(`/attention/${key}/dismiss`);
}

async function submitSearch(form) {
  const data = await post("/search", new FormData(form));
  if (data.ok) { toast(`Search queued (#${data.job_id}): watch the status bar, results appear as cards`); form.reset(); refreshBoard(); }
  return false;
}

function copyText(id) {
  navigator.clipboard.writeText(document.getElementById(id).textContent.trim());
  toast("Copied");
}

// One-click discard from found/candidate; the card disappears at once and the toast offers an undo.
async function discardCard(id, button) {
  lastButton = button;
  const data = await post(`/card/${id}/discard`);
  if (!data.ok) return;
  document.querySelector(`.card[data-id="${id}"]`)?.remove();
  toast(`Discarded #${id}`);
  const t = document.getElementById("toast");
  const undo = document.createElement("button");
  undo.className = "undo";
  undo.textContent = "Undo";
  undo.onclick = async () => {
    t.className = "toast hidden";
    const back = await post(`/card/${id}/reevaluate`);
    if (back.ok) { toast(`#${id} is back in Found and will be re-evaluated`); refreshBoard(); }
  };
  t.insertBefore(undo, t.lastChild);
  refreshBoard();
}

function initBoard() {
  document.querySelectorAll(".card").forEach(el => {
    el.tabIndex = 0;
    el.setAttribute("role", "button");
  });
  if (!window.Sortable) return;
  document.querySelectorAll(".col-body").forEach((el) => {
    Sortable.create(el, {
      group: "board",
      animation: 120,
      delay: 150,
      delayOnTouchOnly: true,
      onStart: () => (dragging = true),
      onEnd: async (evt) => {
        dragging = false;
        if (evt.from === evt.to) return;
        const id = evt.item.dataset.id;
        const to = evt.to.dataset.stage;
        evt.item.classList.add("busy");
        const data = await post(`/card/${id}/move`, { to });
        if (data.ok) { toast(`Moved to ${to}`); refreshBoard(); return; }
        // Snap back and open the card so the missing fields can be filled in.
        refreshBoard();
        openCard(id, to, (data.reasons || []).join("; "));
      },
    });
  });
}

async function checkNow(button) {
  lastButton = button;
  const data = await post("/status/check");
  if (data.ok) toast(data.note);
}

// Board/status refresh failures are shown too (otherwise a dead server looks like a quiet board).
document.body.addEventListener("htmx:sendError", () => toast("Cannot reach the server: the board is not updating", true));
document.body.addEventListener("htmx:responseError", (e) => toast(`Refresh failed (HTTP ${e.detail.xhr.status})`, true));

// --- tabs, watches, settings ---------------------------------------------------------------------------------

async function createTab(form) {
  const data = await post("/tabs", new FormData(form));
  if (data.ok) location.href = `/?tab=${data.tab_id}`;
  return false;
}

async function renameTab(id, current) {
  const name = prompt("Tab name", current);
  if (!name || name === current) return;
  const data = await post(`/tabs/${id}/rename`, { name });
  if (data.ok) location.reload();
}

async function deleteTab(id, name) {
  if (!confirm(`Delete the tab "${name}" and its watches? Cards you have not acted on are hidden, not deleted.`)) return;
  const data = await post(`/tabs/${id}/delete`);
  if (data.ok) location.href = "/";
}

async function deleteWatch(id) {
  if (!confirm("Remove this watch?")) return;
  const data = await post(`/watch/${id}/delete`);
  if (data.ok) location.reload();
}

async function saveSettings(form) {
  const data = await post("/settings", new FormData(form));
  if (data.ok) toast("Saved");
  return false;
}

async function saveLogin(form, platform) {
  const data = await post(`/settings/login/${platform}`, new FormData(form));
  if (data.ok) location.reload();
  return false;
}

async function deleteLogin(platform) {
  if (!confirm(`Remove the saved ${platform} login?`)) return;
  const data = await post(`/settings/login/${platform}`, { delete: "1" });
  if (data.ok) location.reload();
}

initBoard();
const linkedCard = new URLSearchParams(location.search).get("card");
if (linkedCard && /^[1-9]\d*$/.test(linkedCard)) openCard(Number(linkedCard));
setInterval(refreshBoard, 30000);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closePanel();
  const card = e.target.closest('.card, .collapsed tr[role="button"]');
  if (card && e.target === card && (e.key === "Enter" || e.key === " ")) {
    e.preventDefault();
    openCard(card.dataset.id);
  }
  // x or Delete on a focused found/candidate card discards it; focus moves to the next card.
  if (card && e.target === card && (e.key === "x" || e.key === "Delete")) {
    const button = card.querySelector(".discard");
    if (!button) return;
    e.preventDefault();
    const next = card.nextElementSibling || card.previousElementSibling;
    discardCard(card.dataset.id, button).then(() => next?.focus());
  }
});
