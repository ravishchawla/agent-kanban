// Agent Kanban — single-file front-end
// Talks to the FastAPI server; polls every 5s; HTML5 drag-and-drop between columns.
//
// Single unified entry concept:
//   - mode "once"      -> creates/edits a Task (kanban card)
//   - mode "recurring" -> creates/edits a CronJob (sidebar template)
// One modal handles both. Mode is fixed once an entity exists.

const API = "";
let agents = {};
let crons = [];           // last-seen list of cron templates
let mcpServers = [];      // last-seen list of MCP servers
let selectedMcpIds = new Set();   // currently selected MCP servers in modal
let selectedNativeTools = new Set();  // currently selected native tools in modal
let tickMinutes = 20;

// What is currently in the modal: { kind: "task" | "cron" | "new", id?: number, mode: "once"|"recurring" }
let editing = null;

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

async function api(path, opts = {}) {
  const r = await fetch(API + path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    const err = await r.text();
    throw new Error(`${r.status}: ${err}`);
  }
  if (r.status === 204) return null;
  return r.json();
}

function escapeHTML(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function renderMarkdown(text) {
  if (!text) return "";
  if (typeof marked === "undefined") return escapeHTML(text);
  const html = marked.parse(text, { breaks: true, gfm: true, mangle: false, headerIds: false });
  return (typeof DOMPurify !== "undefined") ? DOMPurify.sanitize(html) : html;
}

// ---------- Bootstrap ----------

async function bootstrap() {
  agents = await api("/api/agents");
  populateAssigneeSelect();
  await refresh();
  setInterval(refresh, 3000);
}

function populateAssigneeSelect() {
  const sel = $("#f-assignee");
  sel.innerHTML = "";
  for (const name of Object.keys(agents)) {
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  }
  sel.addEventListener("change", updateAgentHelp);
}

function updateAgentHelp() {
  const a = agents[$("#f-assignee").value];
  if (!a) { $("#agent-help").textContent = ""; return; }
  const isRecurring = $("#mode-row input[value='recurring']").checked;
  const warn = (isRecurring && a.tier === "paid")
    ? "  ⚠ Paid tier — fires on every schedule trigger."
    : "";
  $("#agent-help").textContent = (a.description || "") + warn;
  refreshModelOptions();
}

function refreshModelOptions(currentValue = null) {
  const a = agents[$("#f-assignee").value];
  const row = $("#f-model-row");
  const sel = $("#f-model");
  const models = (a && a.available_models) || [];
  if (!models.length) {
    row.hidden = true;
    return;
  }
  row.hidden = false;
  sel.innerHTML = "";
  for (const m of models) {
    const opt = document.createElement("option");
    opt.value = m.id;
    opt.textContent = m.name || m.id;
    sel.appendChild(opt);
  }
  const desired = currentValue || a.default_model || models[0].id;
  if (Array.from(sel.options).some(o => o.value === desired)) {
    sel.value = desired;
  }
}

// ---------- Refresh ----------

async function refresh() {
  const [tasks, cronList, servers] = await Promise.all([
    api("/api/tasks"),
    api("/api/crons"),
    api("/api/mcp-servers"),
  ]);
  crons = cronList;
  mcpServers = servers;
  // Collect categories the user has actually used so the datalist suggests them.
  for (const t of tasks) rememberCategory(t.category);
  for (const c of cronList) rememberCategory(c.category);
  refreshCategorySuggestions();
  renderRecurring(crons);
  renderBoard(tasks);
  refreshBell(tasks);
  fireDesktopNotifications(tasks);
  refreshWorkers();
  // Keep the right-side detail panel in sync if it's open.
  if (detailTaskId != null) {
    if (!tasks.find(t => t.id === detailTaskId)) closeTaskDetail();
    else renderTaskDetail();
  }
}

// Tasks currently flying to the archive — kept hidden from the board so that
// a polling refresh mid-animation can't pop them back in before the PATCH
// settles on the server side.
const _archivingIds = new Set();

function renderBoard(tasks) {
  const cronById = Object.fromEntries(crons.map(c => [c.id, c]));
  // Count children per parent task (for epic child-count badges).
  const childCount = {};
  for (const t of tasks) {
    if (t.parent_task_id) {
      childCount[t.parent_task_id] = (childCount[t.parent_task_id] || 0) + 1;
    }
  }
  for (const status of ["todo", "in_progress", "done"]) {
    const zone = document.querySelector(`[data-dropzone="${status}"]`);
    zone.innerHTML = "";
    const filtered = tasks.filter(t =>
      mappedStatus(t.status) === status
      && t.status !== "archived"
      && !_archivingIds.has(t.id)
    );
    document.getElementById(`count-${status}`).textContent = filtered.length;
    for (const t of filtered) zone.appendChild(renderCard(t, cronById, childCount));
  }
  const archivedCount = tasks.filter(t => t.status === "archived").length;
  const badge = $("#archive-count");
  if (badge) {
    badge.textContent = archivedCount ? archivedCount : "";
    badge.style.display = archivedCount ? "" : "none";
  }
  // If the popover is open, keep its contents in sync.
  if (archivePopover && !archivePopover.hasAttribute("hidden")) {
    renderArchivePopover(tasks);
  }
}

// "failed" is a real status but we display it in the Done column, styled red.
function mappedStatus(s) {
  return s === "failed" ? "done" : s;
}

function renderCard(t, cronById, childCount = {}) {
  const tpl = document.createElement("div");
  const isEpic = (t.kind || "task") === "epic";
  tpl.className = "card" + (isEpic ? " epic-card" : "");
  tpl.draggable = true;
  tpl.dataset.taskId = t.id;
  tpl.dataset.status = t.status;

  const tier = (agents[t.assignee] || {}).tier || "human";
  const failedTag = t.status === "failed"
    ? `<span style="color: var(--red); font-weight:500;">failed</span>` : "";

  // Lineage badge: cron-spawned tasks link back to their template.
  let lineage = "";
  const cronMatch = /^cron:(\d+)$/.exec(t.created_by || "");
  if (cronMatch) {
    const cronId = Number(cronMatch[1]);
    const c = cronById[cronId];
    const label = c ? `from: ${c.title}` : `from cron #${cronId}`;
    lineage = `<span class="lineage-badge" data-cron-id="${cronId}"
                     title="Open recurring template">${escapeHTML(label)}</span>`;
  } else if (t.created_by && t.created_by !== "human") {
    lineage = `<span class="lineage-badge" title="Created by agent">↳ ${escapeHTML(t.created_by)}</span>`;
  }

  // Cost / token count badge — only shown when the task has reached a final state.
  let costBadge = "";
  if ((t.status === "done" || t.status === "failed")) {
    const lbl = formatCostLabel(t);
    if (lbl) {
      costBadge = `<span class="cost-badge" title="${escapeHTML(formatCostTooltip(t))}">${escapeHTML(lbl)}</span>`;
    }
  }

  const kids = childCount[t.id] || 0;
  const epicBadge = isEpic
    ? `<span class="epic-pill" title="Epic — broken down into sub-stories">EPIC${kids ? ` · ${kids}` : ""}</span>`
    : "";

  tpl.innerHTML = `
    <div class="card-title">${escapeHTML(t.title)}</div>
    <div class="card-meta">
      ${epicBadge}
      <span class="assignee-badge tier-${tier}">${escapeHTML(t.assignee)}</span>
      ${lineage}
      ${costBadge}
      ${t.notes.length ? `<span class="notes-count">${t.notes.length} note${t.notes.length>1?'s':''}</span>` : ""}
      ${failedTag}
    </div>
  `;

  tpl.addEventListener("click", (e) => {
    // Lineage badge: open the cron instead of the task.
    const lin = e.target.closest(".lineage-badge");
    if (lin && lin.dataset.cronId) {
      e.stopPropagation();
      openEditCron(Number(lin.dataset.cronId));
      return;
    }
    // Done/Failed cards open the read-rich detail panel.
    if (t.status === "done" || t.status === "failed") {
      openTaskDetail(t.id);
    } else {
      openEditTask(t.id);
    }
  });
  tpl.addEventListener("dragstart", (e) => {
    tpl.classList.add("dragging");
    e.dataTransfer.setData("text/plain", String(t.id));
    e.dataTransfer.effectAllowed = "move";
  });
  tpl.addEventListener("dragend", () => tpl.classList.remove("dragging"));

  return tpl;
}

function formatCostLabel(t) {
  const cost = t.cost_usd;
  const usage = t.usage || {};
  const tok = usage.total_tokens
    ?? ((usage.prompt_tokens || 0) + (usage.completion_tokens || 0));
  if (typeof cost === "number") {
    if (cost === 0) return tok ? `~${formatTokens(tok)} tok` : "free";
    if (cost < 0.001) return "<$0.001";
    if (cost < 1) return `$${cost.toFixed(3)}`;
    return `$${cost.toFixed(2)}`;
  }
  if (tok) return `~${formatTokens(tok)} tok`;
  return "";
}

function formatTokens(n) {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

function formatCostTooltip(t) {
  const u = t.usage || {};
  const parts = [];
  if (typeof t.cost_usd === "number") parts.push(`Cost: $${t.cost_usd.toFixed(6)}`);
  if (u.prompt_tokens) parts.push(`Input: ${u.prompt_tokens} tokens`);
  if (u.completion_tokens) parts.push(`Output: ${u.completion_tokens} tokens`);
  if (u.total_tokens && !u.prompt_tokens && !u.completion_tokens)
    parts.push(`Total: ${u.total_tokens} tokens`);
  return parts.join("\n") || "No cost data reported";
}

function describeSchedule(c) {
  if (c.schedule_kind === "interval") {
    const m = c.schedule_value.match(/^(\d+)([mhd])$/);
    if (!m) return c.schedule_value;
    const n = m[1];
    const unit = { m: "min", h: "hour", d: "day" }[m[2]];
    return `every ${n} ${unit}${n === "1" ? "" : "s"}`;
  }
  return c.schedule_value;
}

function renderRecurring(list) {
  const container = $("#recurring-list");
  $("#count-recurring").textContent = list.length;
  if (!list.length) {
    container.innerHTML = `
      <div class="empty-rail">
        No recurring templates yet.<br/>
        Tap <strong>+</strong> above or pick "Recurring" when creating a task.
      </div>`;
    return;
  }
  container.innerHTML = "";
  for (const c of list) {
    const card = document.createElement("div");
    card.className = "recurring-card" + (c.enabled ? "" : " disabled");
    card.dataset.cronId = c.id;
    const tier = (agents[c.assignee] || {}).tier || "human";
    const lastTime = formatTimeOnly(c.last_fired_at);
    const nextTime = c.enabled ? formatTimeOnly(c.next_run_at) : null;
    card.innerHTML = `
      <div class="recurring-card-title">${escapeHTML(c.title)}</div>
      <div class="recurring-card-meta">
        <span class="assignee-badge tier-${tier}">${escapeHTML(c.assignee)}</span>
        <span class="schedule-pill">${escapeHTML(describeSchedule(c))}</span>
        ${c.enabled ? "" : '<span class="disabled-dot" title="disabled"></span>'}
      </div>
      <div class="recurring-card-times">
        <span class="muted">last: ${lastTime || "—"}</span>
        <span class="muted">next: ${nextTime || (c.enabled ? "—" : "(disabled)")}</span>
      </div>
    `;
    card.addEventListener("click", () => openEditCron(c.id));
    container.appendChild(card);
  }
}

// ---------- Drag-and-drop between columns ----------

for (const zone of $$("[data-dropzone]")) {
  zone.addEventListener("dragover", (e) => {
    e.preventDefault();
    zone.classList.add("drag-over");
  });
  zone.addEventListener("dragleave", () => zone.classList.remove("drag-over"));
  zone.addEventListener("drop", async (e) => {
    e.preventDefault();
    zone.classList.remove("drag-over");
    const id = Number(e.dataTransfer.getData("text/plain"));
    const newStatus = zone.dataset.dropzone;
    try {
      await api(`/api/tasks/${id}`, {
        method: "PATCH",
        body: JSON.stringify({ status: newStatus }),
      });
      await refresh();
    } catch (err) {
      alert("Move failed: " + err.message);
    }
  });
}

// ---------- Modal ----------

const modal = $("#entry-modal");

function setMode(mode, locked = false) {
  document.querySelector(`#mode-row input[value="${mode}"]`).checked = true;
  $("#schedule-fieldset").hidden = (mode !== "recurring");
  $("#epic-help").hidden = (mode !== "epic");
  $("#mode-row").classList.toggle("locked", !!locked);
  for (const r of document.querySelectorAll('#mode-row input[name="mode"]')) {
    r.disabled = !!locked;
  }
  updateAgentHelp();
}

function setScheduleKind(kind) {
  $("#interval-row").hidden = (kind !== "interval");
  $("#cron-row").hidden = (kind !== "cron");
}

function clearForm() {
  $("#f-title").value = "";
  $("#f-description").value = "";
  if ($("#f-assignee").options.length) $("#f-assignee").selectedIndex = 0;
  document.querySelector('input[name="kind"][value="interval"]').checked = true;
  setScheduleKind("interval");
  $("#f-interval-n").value = "30";
  $("#f-interval-unit").value = "m";
  $("#f-cron-expr").value = "";
  $("#f-enabled").checked = true;
  $("#notes-section").hidden = true;
  $("#delete-btn").hidden = true;
  $("#run-now-btn").hidden = true;
  $("#new-note").value = "";
  $("#f-category").value = "";
  refreshModelOptions();
  selectedMcpIds = new Set();
  selectedNativeTools = new Set();
  renderToolsChips();
  refreshCategorySuggestions();
}

let knownCategories = new Set();

function rememberCategory(cat) {
  if (cat) knownCategories.add(cat);
}

function refreshCategorySuggestions() {
  const dl = $("#category-suggestions");
  dl.innerHTML = "";
  for (const c of Array.from(knownCategories).sort()) {
    const opt = document.createElement("option");
    opt.value = c;
    dl.appendChild(opt);
  }
}

function renderToolsChips() {
  const container = $("#tools-chips");
  const empty = $("#tools-empty-hint");
  container.innerHTML = "";

  // 1. Native tools available to the current assignee.
  const assignee = $("#f-assignee").value;
  const nativeTools = (agents[assignee] || {}).native_tools || [];
  for (const t of nativeTools) {
    const isSelected = selectedNativeTools.has(t.id);
    const chip = document.createElement("span");
    chip.className = "chip" + (isSelected ? " selected" : "");
    chip.title = t.description || "";
    chip.innerHTML = `<span class="chip-dot"></span>${escapeHTML(t.name || t.id)}`;
    chip.addEventListener("click", () => {
      if (selectedNativeTools.has(t.id)) selectedNativeTools.delete(t.id);
      else selectedNativeTools.add(t.id);
      renderToolsChips();
    });
    container.appendChild(chip);
  }

  // 2. MCP servers (all, including disabled greyed out).
  for (const m of mcpServers) {
    const isSelected = selectedMcpIds.has(m.id);
    const chip = document.createElement("span");
    chip.className = "chip"
      + (isSelected ? " selected" : "")
      + (m.enabled ? "" : " disabled-chip");
    chip.title = m.enabled ? `${m.transport.toUpperCase()} ${m.url}` : "Disabled in settings";
    chip.innerHTML = `<span class="chip-dot"></span>${escapeHTML(m.name)}`;
    if (m.enabled) {
      chip.addEventListener("click", () => {
        if (selectedMcpIds.has(m.id)) selectedMcpIds.delete(m.id);
        else selectedMcpIds.add(m.id);
        renderToolsChips();
      });
    }
    container.appendChild(chip);
  }

  empty.hidden = nativeTools.length > 0 || mcpServers.length > 0;
}

function openNew(mode) {
  editing = { kind: "new", mode };
  clearForm();
  const titles = { once: "New task", epic: "New epic", recurring: "New recurring task" };
  $("#modal-title").textContent = titles[mode] || "New task";
  setMode(mode, false);
  modal.showModal();
}

async function openEditTask(taskId) {
  const t = await api(`/api/tasks/${taskId}`);
  const isEpic = (t.kind || "task") === "epic";
  editing = { kind: "task", id: taskId, mode: isEpic ? "epic" : "once" };
  clearForm();
  $("#modal-title").textContent = `${isEpic ? "Epic" : "Task"} #${t.id}`;
  $("#f-title").value = t.title;
  $("#f-description").value = t.description || "";
  $("#f-assignee").value = t.assignee;
  $("#f-category").value = t.category || "";
  refreshModelOptions(t.model || null);
  selectedMcpIds = new Set(t.mcp_server_ids || []);
  selectedNativeTools = new Set(t.native_tools || []);
  renderToolsChips();
  setMode(isEpic ? "epic" : "once", true);
  $("#notes-section").hidden = false;
  $("#delete-btn").hidden = false;
  $("#run-now-btn").hidden = true;
  renderNotes(t.notes);
  modal.showModal();
}

function openEditCron(cronId) {
  const c = crons.find(x => x.id === cronId);
  if (!c) return;
  editing = { kind: "cron", id: cronId, mode: "recurring" };
  clearForm();
  $("#modal-title").textContent = `Recurring: ${c.title}`;
  $("#f-title").value = c.title;
  $("#f-description").value = c.description || "";
  $("#f-assignee").value = c.assignee;
  $("#f-category").value = c.category || "";
  refreshModelOptions(c.model || null);
  selectedMcpIds = new Set(c.mcp_server_ids || []);
  selectedNativeTools = new Set(c.native_tools || []);
  renderToolsChips();
  document.querySelector(`input[name="kind"][value="${c.schedule_kind}"]`).checked = true;
  setScheduleKind(c.schedule_kind);
  if (c.schedule_kind === "interval") {
    const m = c.schedule_value.match(/^(\d+)([mhd])$/);
    if (m) {
      $("#f-interval-n").value = m[1];
      $("#f-interval-unit").value = m[2];
    }
  } else {
    $("#f-cron-expr").value = c.schedule_value;
  }
  $("#f-enabled").checked = c.enabled;
  setMode("recurring", true);
  $("#delete-btn").hidden = false;
  $("#run-now-btn").hidden = false;
  modal.showModal();
}

function renderNotes(notes) {
  const list = $("#notes-list");
  list.innerHTML = "";
  if (!notes.length) {
    list.innerHTML = '<div class="muted small">No notes yet.</div>';
    return;
  }
  for (const n of notes) {
    const el = document.createElement("div");
    el.className = "note";
    el.innerHTML = `
      <div class="note-header">
        <span class="note-author">${escapeHTML(n.author)}</span>
        <span>${new Date(n.created_at + "Z").toLocaleString()}</span>
      </div>
      <div class="note-body markdown">${renderMarkdown(n.body)}</div>
    `;
    list.appendChild(el);
  }
}

function readForm() {
  const mode = document.querySelector('input[name="mode"]:checked').value;
  const mcp_server_ids = Array.from(selectedMcpIds);
  const native_tools = Array.from(selectedNativeTools);
  const category = $("#f-category").value.trim();
  const model = $("#f-model-row").hidden ? "" : $("#f-model").value;
  const base = {
    title: $("#f-title").value.trim(),
    description: $("#f-description").value,
    assignee: $("#f-assignee").value,
    mcp_server_ids,
    native_tools,
    category,
    model,
  };
  if (mode === "once") return { mode, ...base };
  const kind = document.querySelector('input[name="kind"]:checked').value;
  const value = kind === "interval"
    ? `${$("#f-interval-n").value}${$("#f-interval-unit").value}`
    : $("#f-cron-expr").value.trim();
  return {
    mode,
    ...base,
    schedule_kind: kind,
    schedule_value: value,
    enabled: $("#f-enabled").checked,
  };
}

// ---------- Modal events ----------

$("#new-task-btn").addEventListener("click", () => openNew("once"));
$("#new-recurring-btn").addEventListener("click", () => openNew("recurring"));
$("#cancel-btn").addEventListener("click", () => modal.close());

for (const r of document.querySelectorAll('#mode-row input[name="mode"]')) {
  r.addEventListener("change", () => {
    $("#schedule-fieldset").hidden = r.value !== "recurring";
    $("#epic-help").hidden = r.value !== "epic";
    updateAgentHelp();
  });
}
for (const r of document.querySelectorAll('input[name="kind"]')) {
  r.addEventListener("change", () => setScheduleKind(r.value));
}
$("#f-assignee").addEventListener("change", () => {
  // Drop any selected native tools that don't belong to the new assignee.
  const supported = new Set(((agents[$("#f-assignee").value] || {}).native_tools || []).map(t => t.id));
  for (const id of Array.from(selectedNativeTools)) {
    if (!supported.has(id)) selectedNativeTools.delete(id);
  }
  renderToolsChips();
  updateAgentHelp();
});

$("#entry-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = readForm();
  if (!data.title) return;
  if (data.mode === "recurring" && !data.schedule_value) {
    alert("Please provide a schedule.");
    return;
  }
  try {
    if (editing.kind === "new" && (data.mode === "once" || data.mode === "epic")) {
      await api("/api/tasks", {
        method: "POST",
        body: JSON.stringify({
          title: data.title, description: data.description, assignee: data.assignee,
          mcp_server_ids: data.mcp_server_ids,
          native_tools: data.native_tools,
          category: data.category,
          model: data.model,
          kind: data.mode === "epic" ? "epic" : "task",
        }),
      });
    } else if (editing.kind === "new" && data.mode === "recurring") {
      await api("/api/crons", {
        method: "POST",
        body: JSON.stringify({
          title: data.title, description: data.description, assignee: data.assignee,
          schedule_kind: data.schedule_kind, schedule_value: data.schedule_value,
          enabled: data.enabled,
          mcp_server_ids: data.mcp_server_ids,
          native_tools: data.native_tools,
          category: data.category,
          model: data.model,
        }),
      });
    } else if (editing.kind === "task") {
      await api(`/api/tasks/${editing.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          title: data.title, description: data.description, assignee: data.assignee,
          mcp_server_ids: data.mcp_server_ids,
          native_tools: data.native_tools,
          category: data.category,
          model: data.model,
        }),
      });
    } else if (editing.kind === "cron") {
      await api(`/api/crons/${editing.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          title: data.title, description: data.description, assignee: data.assignee,
          schedule_kind: data.schedule_kind, schedule_value: data.schedule_value,
          enabled: data.enabled,
          mcp_server_ids: data.mcp_server_ids,
          native_tools: data.native_tools,
          category: data.category,
          model: data.model,
        }),
      });
    }
    modal.close();
    await refresh();
  } catch (err) {
    alert("Save failed: " + err.message);
  }
});

$("#delete-btn").addEventListener("click", async () => {
  if (!editing || editing.kind === "new") return;
  const label = editing.kind === "task" ? "task" : "recurring template";
  if (!confirm(`Delete this ${label}?`)) return;
  try {
    if (editing.kind === "task") {
      await api(`/api/tasks/${editing.id}`, { method: "DELETE" });
    } else {
      await api(`/api/crons/${editing.id}`, { method: "DELETE" });
    }
    modal.close();
    await refresh();
  } catch (err) {
    alert("Delete failed: " + err.message);
  }
});

$("#run-now-btn").addEventListener("click", async () => {
  if (!editing || editing.kind !== "cron") return;
  try {
    await api(`/api/crons/${editing.id}/run`, { method: "POST" });
    alert("Cron fired. A new task will appear on the board.");
    await refresh();
  } catch (err) {
    alert("Run failed: " + err.message);
  }
});

$("#add-note-btn").addEventListener("click", async () => {
  if (!editing || editing.kind !== "task") return;
  const body = $("#new-note").value.trim();
  if (!body) return;
  await api(`/api/tasks/${editing.id}/notes`, {
    method: "POST",
    body: JSON.stringify({ author: "human", body }),
  });
  $("#new-note").value = "";
  const t = await api(`/api/tasks/${editing.id}`);
  renderNotes(t.notes);
  await refresh();
});

// ---------- Right-side detail panel (Done/Failed) ----------

const detail = $("#task-detail");
let detailTaskId = null;

async function openTaskDetail(taskId) {
  detailTaskId = taskId;
  document.body.classList.add("detail-open");
  detail.setAttribute("aria-hidden", "false");
  // Reset debug section only on the initial open, NOT on every poll re-render.
  $("#detail-debug-meta").textContent = "";
  $("#detail-debug-body").hidden = true;
  $("#detail-debug-body").textContent = "";
  $("#detail-debug-toggle").textContent = "View log";
  $("#detail-debug-copy").hidden = true;
  await renderTaskDetail();
}

function closeTaskDetail() {
  detailTaskId = null;
  document.body.classList.remove("detail-open");
  detail.setAttribute("aria-hidden", "true");
}

async function renderTaskDetail() {
  if (detailTaskId == null) return;
  let t;
  try {
    t = await api(`/api/tasks/${detailTaskId}`);
  } catch (err) {
    closeTaskDetail();
    return;
  }
  $("#detail-title").textContent = t.title;
  const status = $("#detail-status");
  status.className = `detail-status status-${t.status}`;
  status.textContent = t.status.replace("_", " ");

  // Metadata grid
  const tier = (agents[t.assignee] || {}).tier || "human";
  const lines = [
    ["Assignee", `<span class="assignee-badge tier-${tier}">${escapeHTML(t.assignee)}</span>`],
  ];
  if (t.created_by && t.created_by !== "human") {
    const cronMatch = /^cron:(\d+)$/.exec(t.created_by);
    if (cronMatch) {
      const c = crons.find(x => x.id === Number(cronMatch[1]));
      lines.push(["From", c ? escapeHTML(c.title) : escapeHTML(t.created_by)]);
    } else {
      lines.push(["Created by", escapeHTML(t.created_by)]);
    }
  }
  if (t.created_at) lines.push(["Created", formatDateTime(t.created_at)]);
  if (t.started_at) lines.push(["Started", formatDateTime(t.started_at)]);
  if (t.completed_at) lines.push(["Finished", formatDateTime(t.completed_at)]);
  const dur = formatDuration(t.started_at, t.completed_at);
  if (dur) lines.push(["Duration", dur]);
  if (t.model) lines.push(["Model", `<code>${escapeHTML(t.model)}</code>`]);
  if (t.category) lines.push(["Category", `<code>${escapeHTML(t.category)}</code>`]);
  if (t.wiki_path) lines.push(["Wiki page",
    `<a href="#" data-wiki-path="${escapeHTML(t.wiki_path)}" class="wiki-link"><code>${escapeHTML(t.wiki_path)}</code></a>`]);
  $("#detail-meta-grid").innerHTML =
    lines.map(([k, v]) => `<dt>${escapeHTML(k)}</dt><dd>${v}</dd>`).join("");
  // Wire wiki link → open memory viewer at that page.
  for (const a of $("#detail-meta-grid").querySelectorAll(".wiki-link")) {
    a.addEventListener("click", (e) => {
      e.preventDefault();
      openMemory(a.dataset.wikiPath);
    });
  }

  // Cost / usage
  const costSec = $("#detail-cost-section");
  const u = t.usage || {};
  if (typeof t.cost_usd === "number" || u.total_tokens || u.prompt_tokens || u.completion_tokens) {
    costSec.hidden = false;
    const rows = [];
    if (u.prompt_tokens) rows.push(["Input tokens", u.prompt_tokens.toLocaleString()]);
    if (u.completion_tokens) rows.push(["Output tokens", u.completion_tokens.toLocaleString()]);
    if (u.total_tokens && !u.prompt_tokens && !u.completion_tokens)
      rows.push(["Total tokens", u.total_tokens.toLocaleString()]);
    if (typeof t.cost_usd === "number")
      rows.push([
        '<span class="total">Estimated cost</span>',
        `<span class="total">$${t.cost_usd.toFixed(t.cost_usd >= 0.01 ? 4 : 6)}</span>`,
      ]);
    $("#detail-cost-body").innerHTML = rows
      .map(([k, v]) => `<span class="label">${k}</span><span class="value">${v}</span>`)
      .join("");
  } else {
    costSec.hidden = true;
  }

  // Tools used
  const toolsSec = $("#detail-tools-section");
  const toolsBody = $("#detail-tools-body");
  toolsBody.innerHTML = "";
  const usedNative = t.native_tools || [];
  const usedMcp = (t.mcp_server_ids || [])
    .map(id => mcpServers.find(m => m.id === id))
    .filter(Boolean);
  const nativeMeta = (agents[t.assignee] || {}).native_tools || [];
  for (const id of usedNative) {
    const meta = nativeMeta.find(x => x.id === id);
    const label = meta ? (meta.name || meta.id) : id;
    const chip = document.createElement("span");
    chip.className = "chip selected";
    chip.innerHTML = `<span class="chip-dot"></span>${escapeHTML(label)}`;
    toolsBody.appendChild(chip);
  }
  for (const m of usedMcp) {
    const chip = document.createElement("span");
    chip.className = "chip selected";
    chip.innerHTML = `<span class="chip-dot"></span>${escapeHTML(m.name)}`;
    toolsBody.appendChild(chip);
  }
  toolsSec.hidden = !toolsBody.children.length;

  // Prompt
  const descSec = $("#detail-description-section");
  if (t.description && t.description.trim()) {
    descSec.hidden = false;
    $("#detail-description-body").textContent = t.description;
  } else {
    descSec.hidden = true;
  }

  // Notes
  const notesEl = $("#detail-notes");
  if (!t.notes.length) {
    notesEl.innerHTML = '<div class="muted small">No notes recorded.</div>';
  } else {
    notesEl.innerHTML = "";
    for (const n of t.notes) {
      const el = document.createElement("div");
      el.className = "note";
      el.innerHTML = `
        <div class="note-header">
          <span class="note-author">${escapeHTML(n.author)}</span>
          <span>${escapeHTML(formatDateTime(n.created_at))}</span>
        </div>
        <div class="note-body markdown">${renderMarkdown(n.body)}</div>
      `;
      notesEl.appendChild(el);
    }
  }
}

function formatDateTime(s) {
  if (!s) return "";
  return new Date(s + (s.endsWith("Z") ? "" : "Z")).toLocaleString();
}

function formatTimeOnly(s) {
  if (!s) return "";
  const d = new Date(s + (s.endsWith("Z") ? "" : "Z"));
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function formatDuration(startIso, endIso) {
  if (!startIso || !endIso) return "";
  const ms = new Date(endIso + "Z").getTime() - new Date(startIso + "Z").getTime();
  if (!Number.isFinite(ms) || ms <= 0) return "";
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const r = s % 60;
  if (m < 60) return r ? `${m}m ${r}s` : `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

$("#detail-close").addEventListener("click", closeTaskDetail);

$("#detail-debug-toggle").addEventListener("click", async () => {
  if (detailTaskId == null) return;
  const body = $("#detail-debug-body");
  const btn = $("#detail-debug-toggle");
  const copyBtn = $("#detail-debug-copy");
  if (!body.hidden) {
    body.hidden = true;
    btn.textContent = "View log";
    copyBtn.hidden = true;
    return;
  }
  body.hidden = false;
  btn.textContent = "Hide log";
  body.textContent = "Loading…";
  try {
    const r = await api(`/api/tasks/${detailTaskId}/logs`);
    if (!r.files.length) {
      body.textContent = "No dispatch log was written for this task. (CLI binary not found, or task hasn't been picked up yet.)";
      $("#detail-debug-meta").textContent = "";
      copyBtn.hidden = true;
      return;
    }
    const sizeKb = (r.files[0].size / 1024).toFixed(1);
    $("#detail-debug-meta").innerHTML =
      `Latest: <code>${escapeHTML(r.latest_name)}</code> · ${sizeKb} kB`
      + (r.files.length > 1 ? ` · <span>${r.files.length} dispatches</span>` : "");
    body.textContent = r.latest;
    copyBtn.hidden = false;
  } catch (err) {
    body.textContent = `Failed to load: ${err.message}`;
    copyBtn.hidden = true;
  }
});

$("#detail-debug-copy").addEventListener("click", async () => {
  const text = $("#detail-debug-body").textContent;
  if (!text) return;
  const btn = $("#detail-debug-copy");
  const original = btn.textContent;
  try {
    await navigator.clipboard.writeText(text);
    btn.textContent = "Copied ✓";
  } catch (err) {
    // Fallback: select the pre and copy via execCommand.
    const range = document.createRange();
    range.selectNodeContents($("#detail-debug-body"));
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    try {
      document.execCommand("copy");
      btn.textContent = "Copied ✓";
    } catch (_) {
      btn.textContent = "Copy failed";
    }
    sel.removeAllRanges();
  }
  setTimeout(() => { btn.textContent = original; }, 1500);
});

$("#detail-delete").addEventListener("click", async () => {
  if (detailTaskId == null) return;
  if (!confirm("Delete this task?")) return;
  try {
    await api(`/api/tasks/${detailTaskId}`, { method: "DELETE" });
    closeTaskDetail();
    await refresh();
  } catch (err) {
    alert("Delete failed: " + err.message);
  }
});

$("#detail-archive").addEventListener("click", async () => {
  if (detailTaskId == null) return;
  const taskId = detailTaskId;
  const card = document.querySelector(`.card[data-task-id="${taskId}"]`);
  closeTaskDetail();
  _archivingIds.add(taskId);
  if (card) flyCardToArchive(card);
  // Fire the PATCH right away so the server state catches up while the
  // animation runs. Keep the id in _archivingIds until both finish.
  const apiCall = api(`/api/tasks/${taskId}`, {
    method: "PATCH",
    body: JSON.stringify({ status: "archived" }),
  }).catch(() => {});
  const animationDone = new Promise((r) => setTimeout(r, card ? 700 : 0));
  await Promise.all([apiCall, animationDone]);
  _archivingIds.delete(taskId);
  await refresh();
});

function flyCardToArchive(card) {
  const target = $("#archive-btn").getBoundingClientRect();
  const r = card.getBoundingClientRect();
  const dx = (target.left + target.width / 2) - (r.left + r.width / 2);
  const dy = (target.top + target.height / 2) - (r.top + r.height / 2);
  card.style.setProperty("--sweep-dx", `${dx}px`);
  card.style.setProperty("--sweep-dy", `${dy}px`);
  card.classList.add("sweeping");
}

$("#detail-rerun").addEventListener("click", async () => {
  if (detailTaskId == null) return;
  if (!confirm("Reset this task to To-do? It will be picked up on the next tick.")) return;
  try {
    await api(`/api/tasks/${detailTaskId}`, {
      method: "PATCH",
      body: JSON.stringify({ status: "todo" }),
    });
    closeTaskDetail();
    await refresh();
  } catch (err) {
    alert("Re-run failed: " + err.message);
  }
});

// ---------- Settings: MCP servers ----------

const settingsModal = $("#settings-modal");
const mcpModal = $("#mcp-modal");
let editingMcpId = null;

async function openSettings() {
  await Promise.all([refreshMcpList(), loadTickSetting()]);
  settingsModal.showModal();
}

async function refreshMcpList() {
  mcpServers = await api("/api/mcp-servers");
  const list = $("#mcp-list");
  if (!mcpServers.length) {
    list.innerHTML = `<div class="empty-list">
      No MCP servers yet. Add one to give tasks access to remote tools.
    </div>`;
    return;
  }
  list.innerHTML = "";
  for (const m of mcpServers) {
    const row = document.createElement("div");
    row.className = "mcp-row" + (m.enabled ? "" : " disabled");
    const headerCount = Object.keys(m.headers || {}).length;
    const oauthState = m.oauth.has_token
      ? "OAuth: authenticated"
      : (m.oauth.configured ? "OAuth: needs auth" : "");
    row.innerHTML = `
      <div class="mcp-row-main">
        <div class="mcp-row-title">${escapeHTML(m.name)}</div>
        <div class="mcp-row-meta">
          <span class="transport-pill">${escapeHTML(m.transport)}</span>
          <span class="muted" style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:280px;">${escapeHTML(m.url)}</span>
          ${headerCount ? `<span class="muted">${headerCount} header${headerCount === 1 ? "" : "s"}</span>` : ""}
          ${oauthState ? `<span class="muted">${escapeHTML(oauthState)}</span>` : ""}
          ${m.enabled ? "" : '<span class="muted">(disabled)</span>'}
        </div>
      </div>
    `;
    row.addEventListener("click", () => openEditMcp(m.id));
    list.appendChild(row);
  }
}

function renderHeaderRows(headersObj) {
  const container = $("#mf-headers");
  container.innerHTML = "";
  const entries = Object.entries(headersObj || {});
  if (!entries.length) entries.push(["", ""]);
  for (const [k, v] of entries) addHeaderRow(k, v);
}

function addHeaderRow(name = "", value = "") {
  const row = document.createElement("div");
  row.className = "header-row";
  row.innerHTML = `
    <input type="text" placeholder="Header" value="${escapeHTML(name)}"/>
    <input type="text" placeholder="Value" value="${escapeHTML(value)}"/>
    <button type="button" class="btn">×</button>
  `;
  row.querySelector("button").addEventListener("click", () => row.remove());
  $("#mf-headers").appendChild(row);
}

function readHeaderRows() {
  const out = {};
  for (const row of $("#mf-headers").querySelectorAll(".header-row")) {
    const [k, v] = row.querySelectorAll("input");
    if (k.value.trim()) out[k.value.trim()] = v.value;
  }
  return out;
}

function openNewMcp() {
  editingMcpId = null;
  $("#mcp-modal-title").textContent = "New MCP server";
  $("#mf-name").value = "";
  $("#mf-transport").value = "http";
  $("#mf-url").value = "";
  $("#mf-enabled").checked = true;
  renderHeaderRows({});
  $("#mf-oauth-section").hidden = true;
  $("#mf-delete-btn").hidden = true;
  $("#mf-test-result").textContent = "";
  mcpModal.showModal();
}

function openEditMcp(id) {
  const m = mcpServers.find(x => x.id === id);
  if (!m) return;
  editingMcpId = id;
  $("#mcp-modal-title").textContent = `MCP: ${m.name}`;
  $("#mf-name").value = m.name;
  $("#mf-transport").value = m.transport;
  $("#mf-url").value = m.url;
  $("#mf-enabled").checked = m.enabled;
  renderHeaderRows(m.headers || {});
  $("#mf-oauth-section").hidden = false;
  refreshOauthStatus(m);
  $("#mf-delete-btn").hidden = false;
  $("#mf-test-result").textContent = "";
  mcpModal.showModal();
}

function refreshOauthStatus(m) {
  const status = $("#mf-oauth-status");
  if (m.oauth.has_token) {
    const exp = m.oauth.expires_at
      ? ` (expires ${new Date(m.oauth.expires_at + "Z").toLocaleString()})`
      : "";
    status.innerHTML = `<span class="test-ok">Authenticated</span>${exp}`;
  } else if (m.oauth.configured) {
    status.textContent = "Client registered, awaiting authorization.";
  } else {
    status.textContent = "Not authenticated. Click Authenticate to start the OAuth flow.";
  }
}

$("#settings-btn").addEventListener("click", openSettings);
$("#settings-close-btn").addEventListener("click", () => {
  settingsModal.close();
  refresh();  // pick up any changes for the chip-picker on next open
});
$("#new-mcp-btn").addEventListener("click", openNewMcp);
$("#mf-cancel-btn").addEventListener("click", () => mcpModal.close());
$("#mf-add-header").addEventListener("click", () => addHeaderRow());

$("#tools-open-settings").addEventListener("click", (e) => {
  e.preventDefault();
  modal.close();
  openSettings();
});

$("#mcp-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    name: $("#mf-name").value.trim(),
    transport: $("#mf-transport").value,
    url: $("#mf-url").value.trim(),
    headers: readHeaderRows(),
    enabled: $("#mf-enabled").checked,
  };
  if (!payload.name || !payload.url) return;
  try {
    if (editingMcpId == null) {
      await api("/api/mcp-servers", { method: "POST", body: JSON.stringify(payload) });
    } else {
      await api(`/api/mcp-servers/${editingMcpId}`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
    }
    mcpModal.close();
    await refreshMcpList();
  } catch (err) {
    alert("Save failed: " + err.message);
  }
});

$("#mf-delete-btn").addEventListener("click", async () => {
  if (editingMcpId == null) return;
  if (!confirm("Delete this MCP server? Any tasks attached to it will lose access.")) return;
  try {
    await api(`/api/mcp-servers/${editingMcpId}`, { method: "DELETE" });
    mcpModal.close();
    await refreshMcpList();
  } catch (err) {
    alert("Delete failed: " + err.message);
  }
});

$("#mf-oauth-start").addEventListener("click", async () => {
  if (editingMcpId == null) { alert("Save the server first."); return; }
  // Save edits first so the registration uses the right URL.
  const payload = {
    name: $("#mf-name").value.trim(),
    transport: $("#mf-transport").value,
    url: $("#mf-url").value.trim(),
    headers: readHeaderRows(),
    enabled: $("#mf-enabled").checked,
  };
  try {
    await api(`/api/mcp-servers/${editingMcpId}`, {
      method: "PATCH", body: JSON.stringify(payload),
    });
    const r = await api(`/api/mcp-servers/${editingMcpId}/oauth/start`, { method: "POST" });
    window.open(r.authorization_url, "_blank", "noopener");
    // Poll a few times for the token to land after the user finishes authorizing.
    setTimeout(pollOauthStatus, 4000);
  } catch (err) {
    alert("OAuth start failed: " + err.message);
  }
});

$("#mf-oauth-clear").addEventListener("click", async () => {
  if (editingMcpId == null) return;
  if (!confirm("Clear stored OAuth tokens?")) return;
  try {
    const m = await api(`/api/mcp-servers/${editingMcpId}/oauth/clear`, { method: "POST" });
    refreshOauthStatus(m);
    await refreshMcpList();
  } catch (err) {
    alert("Clear failed: " + err.message);
  }
});

async function pollOauthStatus(attemptsLeft = 30) {
  if (editingMcpId == null) return;
  try {
    const all = await api("/api/mcp-servers");
    const m = all.find(x => x.id === editingMcpId);
    if (m && m.oauth.has_token) {
      mcpServers = all;
      refreshOauthStatus(m);
      await refreshMcpList();
      return;
    }
  } catch (e) { /* ignore transient */ }
  if (attemptsLeft > 0) setTimeout(() => pollOauthStatus(attemptsLeft - 1), 2000);
}

$("#mf-verify-btn").addEventListener("click", async () => {
  const payload = {
    transport: $("#mf-transport").value,
    url: $("#mf-url").value.trim(),
    headers: readHeaderRows(),
  };
  if (!payload.url) {
    $("#mf-test-result").innerHTML = `<span class="test-err">Enter a URL first.</span>`;
    return;
  }
  const resultEl = $("#mf-test-result");
  resultEl.textContent = "Verifying...";
  try {
    const r = await api("/api/mcp-servers/verify", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (r.ok) {
      const toolList = r.tool_names.length
        ? `<ul class="tool-list">${r.tool_names.map(n => `<li>${escapeHTML(n)}</li>`).join("")}</ul>`
        : "";
      resultEl.innerHTML =
        `<span class="test-ok">✓ Connected — ${r.tool_count} tool${r.tool_count === 1 ? "" : "s"}</span>` + toolList;
    } else {
      resultEl.innerHTML = `<span class="test-err">✕ ${escapeHTML(r.error || "Failed")}</span>`;
    }
  } catch (err) {
    resultEl.innerHTML = `<span class="test-err">${escapeHTML(err.message)}</span>`;
  }
});

// ---------- Tools panel ----------

const toolsPanel = $("#tools-panel");

function closeTools() {
  document.body.classList.remove("tools-open");
  toolsPanel.setAttribute("aria-hidden", "true");
}

async function openTools() {
  document.body.classList.add("tools-open");
  toolsPanel.setAttribute("aria-hidden", "false");
  const body = $("#tools-body");
  body.innerHTML = '<div class="muted small" style="padding:16px 18px;">Probing servers…</div>';
  try {
    const data = await api("/api/tools");
    renderToolsPanel(data.servers || []);
  } catch (err) {
    body.innerHTML = `<div class="muted small" style="padding:16px 18px;">Failed: ${escapeHTML(err.message)}</div>`;
  }
}

function renderToolsPanel(servers) {
  const body = $("#tools-body");
  if (!servers.length) {
    body.innerHTML = `<div class="empty-list">
      No enabled MCP servers. Add some in Settings.
    </div>`;
    return;
  }
  const total = servers.reduce((n, s) => n + (s.tools?.length || 0), 0);
  body.innerHTML = `<div class="tools-summary">
    ${total} tool${total === 1 ? "" : "s"} across ${servers.length} server${servers.length === 1 ? "" : "s"}
  </div>`;
  for (const sv of servers) {
    const section = document.createElement("section");
    section.className = "tools-server" + (sv.error ? " has-error" : "");
    const header = document.createElement("header");
    header.className = "tools-server-header";
    header.innerHTML = `
      <h4>${escapeHTML(sv.name)}</h4>
      <span class="transport-pill">${escapeHTML(sv.transport)}</span>
      <span class="muted small tools-server-count">${sv.tools.length} tool${sv.tools.length === 1 ? "" : "s"}</span>
    `;
    section.appendChild(header);
    if (sv.error) {
      const err = document.createElement("div");
      err.className = "test-err small";
      err.style.padding = "8px 0";
      err.textContent = sv.error;
      section.appendChild(err);
    }
    if (sv.tools.length) {
      const list = document.createElement("ul");
      list.className = "tools-list";
      for (const t of sv.tools) {
        const li = document.createElement("li");
        li.innerHTML = `
          <code class="tool-name">${escapeHTML(t.name)}</code>
          ${t.description ? `<div class="tool-desc">${escapeHTML(t.description)}</div>` : ""}
        `;
        list.appendChild(li);
      }
      section.appendChild(list);
    }
    body.appendChild(section);
  }
}

$("#tools-btn").addEventListener("click", openTools);
$("#tools-close-btn").addEventListener("click", closeTools);

// ---------- Memory (wiki) viewer ----------

const memoryPanel = $("#memory-panel");

function closeMemory() {
  document.body.classList.remove("memory-open");
  memoryPanel.setAttribute("aria-hidden", "true");
}

async function openMemory(initialPath = null) {
  document.body.classList.add("memory-open");
  memoryPanel.setAttribute("aria-hidden", "false");
  const indexPane = $("#memory-index");
  indexPane.innerHTML = '<div class="muted small">Loading…</div>';
  try {
    const idx = await api("/api/wiki/index");
    const buckets = idx.buckets || {};
    const cats = Object.keys(buckets).sort();
    if (!cats.length) {
      indexPane.innerHTML = `<div class="empty-list">
        No wiki pages yet.<br/>Complete a task to populate the wiki.</div>`;
      $("#memory-page").innerHTML = "";
      return;
    }
    indexPane.innerHTML = "";
    let firstPath = initialPath;
    for (const cat of cats) {
      const section = document.createElement("section");
      section.className = "memory-cat";
      section.innerHTML = `<h4>${escapeHTML(cat)}</h4>`;
      const ul = document.createElement("ul");
      for (const item of buckets[cat]) {
        const li = document.createElement("li");
        li.innerHTML = `<a href="#" data-path="${escapeHTML(item.path)}">${escapeHTML(item.title)}</a>`;
        li.querySelector("a").addEventListener("click", (e) => {
          e.preventDefault();
          loadMemoryPage(item.path);
        });
        ul.appendChild(li);
        if (!firstPath) firstPath = item.path;
      }
      section.appendChild(ul);
      indexPane.appendChild(section);
    }
    if (firstPath) loadMemoryPage(firstPath);
  } catch (err) {
    indexPane.innerHTML = `<div class="muted small">Failed to load: ${escapeHTML(err.message)}</div>`;
  }
}

async function loadMemoryPage(path) {
  const pageEl = $("#memory-page");
  pageEl.innerHTML = '<div class="muted small">Loading…</div>';
  try {
    const r = await api(`/api/wiki/page?path=${encodeURIComponent(path)}`);
    pageEl.innerHTML = `<div class="markdown">${renderMarkdown(r.markdown)}</div>`;
    // Rewrite relative wiki links to load inline instead of navigating away.
    for (const a of pageEl.querySelectorAll("a[href]")) {
      const href = a.getAttribute("href");
      if (!href || /^[a-z]+:/i.test(href) || href.startsWith("#")) continue;
      // Resolve href relative to the current page.
      const dir = path.includes("/") ? path.replace(/\/[^/]+$/, "") : "";
      const target = dir ? `${dir}/${href}` : href;
      const normalized = target.split("/").reduce((acc, part) => {
        if (part === "..") acc.pop();
        else if (part !== ".") acc.push(part);
        return acc;
      }, []).join("/");
      a.addEventListener("click", (e) => {
        e.preventDefault();
        loadMemoryPage(normalized);
      });
    }
    // Mark active item.
    for (const a of $("#memory-index").querySelectorAll("a[data-path]")) {
      a.classList.toggle("active", a.dataset.path === path);
    }
  } catch (err) {
    pageEl.innerHTML = `<div class="muted small">Failed to load: ${escapeHTML(err.message)}</div>`;
  }
}

$("#memory-btn").addEventListener("click", () => openMemory());
$("#memory-close-btn").addEventListener("click", closeMemory);

// ---------- Notifications: bell popover + desktop notifications ----------

const READ_KEY = "kanban-read-task-ids";
const SEEN_KEY = "kanban-seen-task-ids";  // task ids whose completion already fired a desktop notif

function loadSet(key) {
  try { return new Set(JSON.parse(localStorage.getItem(key) || "[]")); }
  catch (_) { return new Set(); }
}
function saveSet(key, set) {
  localStorage.setItem(key, JSON.stringify(Array.from(set)));
}

let readTaskIds = loadSet(READ_KEY);
let seenCompletionIds = loadSet(SEEN_KEY);
let firstRefresh = true;

function completedTasks(tasks) {
  return tasks
    .filter(t => t.status === "done" || t.status === "failed")
    .sort((a, b) => (b.completed_at || "").localeCompare(a.completed_at || ""));
}

function unreadCount(tasks) {
  return completedTasks(tasks).filter(t => !readTaskIds.has(t.id)).length;
}

function refreshBell(tasks) {
  const n = unreadCount(tasks);
  const dot = $("#bell-dot");
  if (dot) {
    dot.hidden = n === 0;
    dot.title = n ? `${n} unread` : "";
  }
  if (bellPopover && !bellPopover.hasAttribute("hidden")) {
    renderBellPopover(tasks);
  }
}

function fireDesktopNotifications(tasks) {
  // Skip the first refresh — we don't want a flood when the page loads.
  if (firstRefresh) {
    firstRefresh = false;
    for (const t of completedTasks(tasks)) seenCompletionIds.add(t.id);
    saveSet(SEEN_KEY, seenCompletionIds);
    return;
  }
  if (!("Notification" in window) || Notification.permission !== "granted") return;
  for (const t of completedTasks(tasks)) {
    if (seenCompletionIds.has(t.id)) continue;
    seenCompletionIds.add(t.id);
    const notif = new Notification(
      `${t.status === "done" ? "✓" : "✕"} ${t.title}`,
      {
        body: lastNoteSnippet(t),
        tag: `kanban-task-${t.id}`,
      }
    );
    notif.onclick = () => {
      window.focus();
      openTaskDetail(t.id);
      notif.close();
    };
  }
  saveSet(SEEN_KEY, seenCompletionIds);
}

function lastNoteSnippet(t) {
  if (!t.notes || !t.notes.length) return "";
  const last = t.notes[t.notes.length - 1];
  return (last.body || "").slice(0, 200);
}

function renderBellPopover(tasks) {
  const body = $("#bell-popover-body");
  const items = completedTasks(tasks).slice(0, 30);
  if (!items.length) {
    body.innerHTML = `<div class="empty-list">No completed tasks yet.</div>`;
    return;
  }
  body.innerHTML = "";
  for (const t of items) {
    const row = document.createElement("div");
    const isUnread = !readTaskIds.has(t.id);
    row.className = "notif-row" + (isUnread ? " unread" : "");
    const tier = (agents[t.assignee] || {}).tier || "human";
    const cost = formatCostLabel(t);
    row.innerHTML = `
      <div class="notif-row-main">
        <div class="notif-row-title">${escapeHTML(t.title)}</div>
        <div class="notif-row-meta">
          <span class="notif-status-pill ${t.status}">${t.status}</span>
          <span class="assignee-badge tier-${tier}">${escapeHTML(t.assignee)}</span>
          ${cost ? `<span class="cost-badge">${escapeHTML(cost)}</span>` : ""}
          <span>${escapeHTML(formatDateTime(t.completed_at))}</span>
        </div>
        ${lastNoteSnippet(t) ? `<div class="notif-row-snippet">${escapeHTML(lastNoteSnippet(t))}</div>` : ""}
      </div>
    `;
    row.addEventListener("click", () => {
      // Mark this one as read immediately so the dot/badge clears.
      readTaskIds.add(t.id);
      saveSet(READ_KEY, readTaskIds);
      openTaskDetail(t.id);
      toggleBellPopover(false);
      api("/api/tasks").then(refreshBell).catch(() => {});
    });
    body.appendChild(row);
  }
}

const bellPopover = $("#bell-popover");
const bellBtn = $("#bell-btn");

function toggleBellPopover(force) {
  const willOpen = (typeof force === "boolean") ? force : bellPopover.hasAttribute("hidden");
  if (willOpen) {
    bellPopover.removeAttribute("hidden");
    bellBtn.setAttribute("aria-expanded", "true");
  } else {
    bellPopover.setAttribute("hidden", "");
    bellBtn.setAttribute("aria-expanded", "false");
    // Mark every currently-completed task as read on close.
    api("/api/tasks").then(tasks => {
      for (const t of completedTasks(tasks)) readTaskIds.add(t.id);
      saveSet(READ_KEY, readTaskIds);
      refreshBell(tasks);
    }).catch(() => {});
  }
}

bellBtn.addEventListener("click", async (e) => {
  e.stopPropagation();
  if (bellPopover.hasAttribute("hidden")) {
    // Ask for permission the first time the user engages with notifications.
    if ("Notification" in window && Notification.permission === "default") {
      try { await Notification.requestPermission(); } catch (_) {}
    }
    const tasks = await api("/api/tasks");
    renderBellPopover(tasks);
    toggleBellPopover(true);
  } else {
    toggleBellPopover(false);
  }
});

document.addEventListener("click", (e) => {
  if (bellPopover.hasAttribute("hidden")) return;
  if (e.target.closest(".popover-anchor")) return;
  toggleBellPopover(false);
});

// ---------- Archive popover ----------

function renderArchivePopover(tasks) {
  const archived = tasks.filter(t => t.status === "archived")
    .sort((a, b) => (b.completed_at || "").localeCompare(a.completed_at || ""));
  const body = $("#archive-popover-body");
  if (!archived.length) {
    body.innerHTML = `<div class="empty-list">
      Nothing archived yet. Use the broom on the Done column to sweep finished tasks here.
    </div>`;
    return;
  }
  body.innerHTML = "";
  for (const t of archived) {
    const row = document.createElement("div");
    row.className = "archive-row";
    const tier = (agents[t.assignee] || {}).tier || "human";
    const cost = formatCostLabel(t);
    row.innerHTML = `
      <div class="archive-row-main">
        <div class="archive-row-title">${escapeHTML(t.title)}</div>
        <div class="archive-row-meta">
          <span class="assignee-badge tier-${tier}">${escapeHTML(t.assignee)}</span>
          ${cost ? `<span class="cost-badge">${escapeHTML(cost)}</span>` : ""}
          <span>${escapeHTML(formatDateTime(t.completed_at))}</span>
        </div>
      </div>
      <button type="button" class="btn small-btn" data-action="restore" title="Move back to Done">↩</button>
      <button type="button" class="btn small-btn danger" data-action="delete" title="Delete permanently">×</button>
    `;
    row.querySelector('[data-action="restore"]').addEventListener("click", async (e) => {
      e.stopPropagation();
      await api(`/api/tasks/${t.id}`, {
        method: "PATCH", body: JSON.stringify({ status: "done" }),
      });
      await refresh();
    });
    row.querySelector('[data-action="delete"]').addEventListener("click", async (e) => {
      e.stopPropagation();
      if (!confirm("Delete this task permanently?")) return;
      await api(`/api/tasks/${t.id}`, { method: "DELETE" });
      await refresh();
    });
    body.appendChild(row);
  }
}

const archivePopover = $("#archive-popover");
const archiveBtn = $("#archive-btn");

function toggleArchivePopover(force) {
  const willOpen = (typeof force === "boolean") ? force : archivePopover.hasAttribute("hidden");
  if (willOpen) {
    archivePopover.removeAttribute("hidden");
    archiveBtn.setAttribute("aria-expanded", "true");
  } else {
    archivePopover.setAttribute("hidden", "");
    archiveBtn.setAttribute("aria-expanded", "false");
  }
}

archiveBtn.addEventListener("click", async (e) => {
  e.stopPropagation();
  if (archivePopover.hasAttribute("hidden")) {
    const tasks = await api("/api/tasks");
    renderArchivePopover(tasks);
    toggleArchivePopover(true);
  } else {
    toggleArchivePopover(false);
  }
});

document.addEventListener("click", (e) => {
  if (archivePopover.hasAttribute("hidden")) return;
  if (e.target.closest(".popover-anchor")) return;
  toggleArchivePopover(false);
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !archivePopover.hasAttribute("hidden")) {
    toggleArchivePopover(false);
  }
});

// ---------- Sweep ----------

async function sweepDone() {
  const cards = Array.from(document.querySelectorAll('[data-dropzone="done"] .card'));
  if (!cards.length) {
    alert("Nothing to sweep — Done is empty.");
    return;
  }
  // Hide every swept card from re-renders during the animation.
  const ids = cards.map(c => Number(c.dataset.taskId)).filter(Boolean);
  for (const id of ids) _archivingIds.add(id);
  cards.forEach((card, i) => {
    card.style.transitionDelay = `${i * 50}ms`;
    flyCardToArchive(card);
  });
  const apiCall = api("/api/sweep-done", { method: "POST" }).catch(() => {});
  const animationDone = new Promise((r) =>
    setTimeout(r, 60 * cards.length + 700));
  await Promise.all([apiCall, animationDone]);
  for (const id of ids) _archivingIds.delete(id);
  await refresh();
}

$("#sweep-btn").addEventListener("click", (e) => { e.stopPropagation(); sweepDone(); });

// ---------- Settings: tick frequency ----------

async function loadTickSetting() {
  try {
    const r = await api("/api/settings");
    $("#set-tick").value = r.tick_minutes;
  } catch (e) { /* ignore */ }
}

$("#set-tick-save").addEventListener("click", async () => {
  const minutes = parseInt($("#set-tick").value, 10);
  if (!Number.isFinite(minutes) || minutes < 1) {
    $("#set-tick-status").textContent = "Enter a positive number of minutes.";
    return;
  }
  try {
    const r = await api("/api/settings/tick", {
      method: "POST", body: JSON.stringify({ tick_minutes: minutes }),
    });
    tickMinutes = r.tick_minutes;
    $("#set-tick-status").innerHTML = '<span class="test-ok">Saved.</span>';
    setTimeout(() => $("#set-tick-status").textContent = "", 2000);
  } catch (err) {
    $("#set-tick-status").innerHTML = `<span class="test-err">${escapeHTML(err.message)}</span>`;
  }
});

// ---------- Theme toggle ----------

const SUN_PATH = `<circle cx="12" cy="12" r="4"/>
  <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/>`;
const MOON_PATH = `<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>`;

function applyThemeIcon() {
  const theme = document.documentElement.getAttribute("data-theme");
  const icon = $("#theme-icon");
  if (icon) icon.innerHTML = theme === "light" ? MOON_PATH : SUN_PATH;
}

$("#theme-toggle").addEventListener("click", () => {
  const cur = document.documentElement.getAttribute("data-theme");
  const next = cur === "light" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("theme", next);
  applyThemeIcon();
});
applyThemeIcon();

// ---------- Workers popover ----------

const workersPopover = $("#workers-popover");
const workersBtn = $("#workers-btn");
let workersList = [];

function renderWorkersPopover(workers) {
  const body = $("#workers-popover-body");
  if (!workers.length) {
    body.innerHTML = `<div class="empty-list">No workers configured.</div>`;
    return;
  }
  body.innerHTML = `
    <div class="muted small" style="padding: 4px 8px 8px;">
      Each worker continuously claims the oldest todo task for its agent.
    </div>`;
  // Group by agent name for clearer display.
  const byAgent = {};
  for (const w of workers) (byAgent[w.agent] ||= []).push(w);
  for (const [agent, list] of Object.entries(byAgent)) {
    const sec = document.createElement("section");
    sec.className = "workers-group";
    sec.innerHTML = `<h4>${escapeHTML(agent)}</h4>`;
    for (const w of list) {
      const row = document.createElement("div");
      row.className = "worker-row";
      const dotClass = w.status === "busy" ? "busy" : (w.status === "stopped" ? "stopped" : "idle");
      const taskRef = w.current_task_id
        ? `<a href="#" data-task-id="${w.current_task_id}" class="worker-task-link">#${w.current_task_id}</a>`
        : "—";
      row.innerHTML = `
        <span class="worker-dot ${dotClass}"></span>
        <span class="worker-name">${escapeHTML(w.name)}</span>
        <span class="worker-status muted">${escapeHTML(w.status)}</span>
        <span class="worker-task">${taskRef}</span>
      `;
      const link = row.querySelector(".worker-task-link");
      if (link) link.addEventListener("click", (e) => {
        e.preventDefault();
        toggleWorkersPopover(false);
        openTaskDetail(Number(link.dataset.taskId));
      });
      sec.appendChild(row);
    }
    body.appendChild(sec);
  }
}

function workersSummary(workers) {
  if (!workers.length) return "";
  const busy = workers.filter(w => w.status === "busy").length;
  return `${busy}/${workers.length}`;
}

function toggleWorkersPopover(force) {
  const willOpen = (typeof force === "boolean") ? force : workersPopover.hasAttribute("hidden");
  if (willOpen) {
    workersPopover.removeAttribute("hidden");
    workersBtn.setAttribute("aria-expanded", "true");
  } else {
    workersPopover.setAttribute("hidden", "");
    workersBtn.setAttribute("aria-expanded", "false");
  }
}

async function refreshWorkers() {
  try {
    const r = await api("/api/workers");
    workersList = r.workers || [];
    $("#workers-summary").textContent = workersSummary(workersList);
    if (!workersPopover.hasAttribute("hidden")) {
      renderWorkersPopover(workersList);
    }
  } catch (err) { /* ignore */ }
}

workersBtn.addEventListener("click", async (e) => {
  e.stopPropagation();
  if (workersPopover.hasAttribute("hidden")) {
    await refreshWorkers();
    renderWorkersPopover(workersList);
    toggleWorkersPopover(true);
  } else {
    toggleWorkersPopover(false);
  }
});

document.addEventListener("click", (e) => {
  if (workersPopover.hasAttribute("hidden")) return;
  if (e.target.closest(".popover-anchor")) return;
  toggleWorkersPopover(false);
});

bootstrap().catch((e) => {
  console.error(e);
  document.body.innerHTML = `<pre style="padding:24px;color:#ef4444;">Failed to load: ${e.message}</pre>`;
});
