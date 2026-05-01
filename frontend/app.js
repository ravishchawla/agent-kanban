// Agent Kanban — single-file front-end
// Talks to the FastAPI server; polls every 5s; HTML5 drag-and-drop between columns.

const API = "";  // same origin
let agents = {};
let tickMinutes = 20;
let currentTaskId = null;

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

// ---------- Bootstrap ----------

async function bootstrap() {
  agents = await api("/api/agents");
  const cfg = await api("/api/config");
  tickMinutes = cfg.tick_minutes;
  $("#tick-info").textContent = `tick: every ${tickMinutes} min`;
  populateAssigneeSelect();
  await refresh();
  setInterval(refresh, 5000);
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
  updateAgentHelp();
}

function updateAgentHelp() {
  const a = agents[$("#f-assignee").value];
  $("#agent-help").textContent = a ? a.description || "" : "";
}

// ---------- Render ----------

async function refresh() {
  const tasks = await api("/api/tasks");
  for (const status of ["todo", "in_progress", "done"]) {
    const zone = document.querySelector(`[data-dropzone="${status}"]`);
    zone.innerHTML = "";
    const filtered = tasks.filter(t => mappedStatus(t.status) === status);
    document.getElementById(`count-${status}`).textContent = filtered.length;
    for (const t of filtered) zone.appendChild(renderCard(t));
  }
}

// "failed" is a real status but we display it in the Done column, styled red.
function mappedStatus(s) {
  if (s === "failed") return "done";
  return s;
}

function renderCard(t) {
  const tpl = document.createElement("div");
  tpl.className = "card";
  tpl.draggable = true;
  tpl.dataset.taskId = t.id;
  tpl.dataset.status = t.status;

  const tier = (agents[t.assignee] || {}).tier || "human";
  const failedTag = t.status === "failed"
    ? `<span style="color: var(--red); font-weight:500;">failed</span>` : "";
  const createdBy = t.created_by !== "human"
    ? `<span class="created-by-badge" title="Created by agent">↳ ${escapeHTML(t.created_by)}</span>`
    : "";

  tpl.innerHTML = `
    <div class="card-title">${escapeHTML(t.title)}</div>
    <div class="card-meta">
      <span class="assignee-badge tier-${tier}">${escapeHTML(t.assignee)}</span>
      ${createdBy}
      ${t.notes.length ? `<span class="notes-count">${t.notes.length} note${t.notes.length>1?'s':''}</span>` : ""}
      ${failedTag}
    </div>
  `;

  tpl.addEventListener("click", () => openTaskModal(t.id));
  tpl.addEventListener("dragstart", (e) => {
    tpl.classList.add("dragging");
    e.dataTransfer.setData("text/plain", String(t.id));
    e.dataTransfer.effectAllowed = "move";
  });
  tpl.addEventListener("dragend", () => tpl.classList.remove("dragging"));

  return tpl;
}

function escapeHTML(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---------- DnD between columns ----------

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

// ---------- Task modal ----------

const modal = $("#task-modal");

function openNewTaskModal() {
  currentTaskId = null;
  $("#modal-title").textContent = "New task";
  $("#f-title").value = "";
  $("#f-description").value = "";
  $("#f-assignee").value = "human";
  updateAgentHelp();
  $("#notes-section").hidden = true;
  $("#delete-btn").hidden = true;
  modal.showModal();
}

async function openTaskModal(taskId) {
  currentTaskId = taskId;
  const t = await api(`/api/tasks/${taskId}`);
  $("#modal-title").textContent = `Task #${t.id}`;
  $("#f-title").value = t.title;
  $("#f-description").value = t.description || "";
  $("#f-assignee").value = t.assignee;
  updateAgentHelp();
  $("#notes-section").hidden = false;
  $("#delete-btn").hidden = false;
  renderNotes(t.notes);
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
      <div class="note-body">${escapeHTML(n.body)}</div>
    `;
    list.appendChild(el);
  }
}

$("#new-task-btn").addEventListener("click", openNewTaskModal);
$("#cancel-btn").addEventListener("click", () => modal.close());

$("#task-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    title: $("#f-title").value.trim(),
    description: $("#f-description").value,
    assignee: $("#f-assignee").value,
  };
  if (!payload.title) return;
  try {
    if (currentTaskId == null) {
      await api("/api/tasks", { method: "POST", body: JSON.stringify(payload) });
    } else {
      await api(`/api/tasks/${currentTaskId}`, {
        method: "PATCH", body: JSON.stringify(payload),
      });
    }
    modal.close();
    await refresh();
  } catch (err) {
    alert("Save failed: " + err.message);
  }
});

$("#delete-btn").addEventListener("click", async () => {
  if (currentTaskId == null) return;
  if (!confirm("Delete this task?")) return;
  await api(`/api/tasks/${currentTaskId}`, { method: "DELETE" });
  modal.close();
  await refresh();
});

$("#add-note-btn").addEventListener("click", async () => {
  if (currentTaskId == null) return;
  const body = $("#new-note").value.trim();
  if (!body) return;
  await api(`/api/tasks/${currentTaskId}/notes`, {
    method: "POST",
    body: JSON.stringify({ author: "human", body }),
  });
  $("#new-note").value = "";
  const t = await api(`/api/tasks/${currentTaskId}`);
  renderNotes(t.notes);
  await refresh();
});

$("#tick-now-btn").addEventListener("click", async () => {
  $("#tick-now-btn").disabled = true;
  $("#tick-now-btn").textContent = "Dispatching...";
  try {
    const r = await api("/api/tick", { method: "POST" });
    const ids = r.dispatched_task_ids;
    if (!ids.length) {
      alert("No tasks to dispatch.");
    } else {
      alert(`Dispatched ${ids.length} task(s): ${ids.join(", ")}\n\nAgents are running in the background. Refresh to see notes appear.`);
    }
    await refresh();
  } catch (err) {
    alert("Tick failed: " + err.message);
  } finally {
    $("#tick-now-btn").disabled = false;
    $("#tick-now-btn").textContent = "Run tick now";
  }
});

bootstrap().catch((e) => {
  console.error(e);
  document.body.innerHTML = `<pre style="padding:24px;color:#ef4444;">Failed to load: ${e.message}</pre>`;
});
