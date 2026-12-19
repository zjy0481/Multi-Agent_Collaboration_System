"use strict";

function resetDeliveries(preserve = false) {
  state.deliveryTasks = [];
  state.deliveryLoad = null;
  $("delivery-refresh-state").hidden = true;
  state.executionRefresh = null;
  state.executionDirty = false;
  if (!preserve) state.deliveryDrafts.clear();
  state.deliveryFetch++;
  $("delivery-section").hidden = true;
  $("delivery-list").replaceChildren();
}
async function refreshDeliveries(team, generation) {
  if (!team || team !== state.team || generation !== state.generation || !operator()) return;
  const fetchId = ++state.deliveryFetch;
  const current = () => generation === state.generation && team === state.team && fetchId === state.deliveryFetch && operator();
  state.deliveryLoad = "loading";
  state.executionRefresh = null;
  state.executionDirty = false;
  let result;
  try {
    result = await api(`/v1/teams/${encodeURIComponent(team)}/delivery-requests`);
  } catch (error) {
    if (!current()) return;
    const transient = !error.status || error.status >= 500 || error.status === 429;
    state.deliveryLoad = transient ? "retry" : null;
    $("delivery-section").hidden = false;
    $("delivery-refresh-state").hidden = false;
    $("delivery-refresh-state").textContent = transient
      ? "送审状态暂时无法更新，系统会自动重试。"
      : "送审状态暂时不可用，请稍后刷新。";
    return;
  }
  if (!current()) return;
  state.deliveryLoad = null;
  $("delivery-refresh-state").hidden = true;
  state.deliveryTasks = result.tasks || [];
  renderDeliveries();
}
const requestLabel = {queued: "排队中", running: "准备中", submitted: "已送审", approved: "已通过", returned: "已退回", stale: "已过期", cancelled: "已取消", blocked: "受阻"};
function renderDeliveries() {
  const section = $("delivery-section"), list = $("delivery-list");
  section.hidden = state.actor !== "local-operator";
  list.replaceChildren();
  if (section.hidden) return;
  if (!state.deliveryTasks.length) list.append(element("p", "暂无可显示的任务", "empty"));
  for (const task of state.deliveryTasks) {
    const row = element("div", null, "delivery-row");
    row.append(element("strong", `任务 ${task.id.slice(0, 8)} · 修订 ${task.revision}`));
    row.append(element("p", `目标 ${task.goal_id.slice(0, 8)} · 负责人 ${nameOf(task.owner_id)} · 主审 ${nameOf(task.reviewer_id)}`));
    const execution = element("div");
    execution.id = `execution-${task.id}`;
    renderExecution(execution, task, task.execution);
    row.append(execution);
    if (task.request) {
      const r = task.request;
      row.append(element("p", `请求 ${r.id.slice(0, 8)} · ${requestLabel[r.status] || r.status}${r.submission_id ? ` · 提交 ${r.submission_id}` : ""}${r.review_id ? ` · 审查 ${r.review_id}` : ""}${r.review_decision ? ` · ${r.review_decision}` : ""}${r.reason ? ` · ${r.reason}` : ""}`));
    }
    list.append(row);
    if (task.goal_status !== "active" || !["ready", "assigned", "returned"].includes(task.status)
        || ["queued", "running"].includes(task.request?.status)) continue;
    let draft = state.deliveryDrafts.get(task.id);
    if (!draft || draft.revision !== task.revision) {
      draft = {revision: task.revision, paths: "", note: "", pending: null, busy: false};
      state.deliveryDrafts.set(task.id, draft);
    }
    const paths = element("textarea"); paths.rows = 2; paths.placeholder = "相对路径，每行一条（可留空）"; paths.value = draft.paths;
    paths.setAttribute("aria-label", `任务 ${task.id.slice(0, 8)} 文件路径`);
    paths.oninput = () => { draft.paths = paths.value; };
    const note = element("input"); note.placeholder = "补充说明（可留空）"; note.value = draft.note;
    note.setAttribute("aria-label", `任务 ${task.id.slice(0, 8)} 送审说明`);
    note.oninput = () => { draft.note = note.value; };
    const button = element("button", draft.busy ? "正在请求…" : "送审当前稿");
    button.type = "button";
    button.disabled = draft.busy;
    button.onclick = () => submitDelivery(task, draft);
    const manual = element("details", null, "manual-delivery");
    manual.open = !!draft.open;
    manual.addEventListener("toggle", () => { if (manual.isConnected) draft.open = manual.open; });
    manual.append(element("summary", "提前送审当前稿"),
      element("p", "负责人会按进度送审。需要提前检查草稿时，可在这里指定文件。"), paths, note, button);
    row.append(manual);
  }
}
async function submitDelivery(task, draft) {
  const team = state.team, generation = state.generation;
  const body = {expected_revision: task.revision, paths: draft.paths.split(/\r?\n/).map(x => x.trim()).filter(Boolean)};
  if (draft.note.trim()) body.note = draft.note.trim();
  const signature = JSON.stringify(body);
  if (!draft.pending || draft.pending.signature !== signature) draft.pending = {signature, request_id: key()};
  draft.busy = true; renderDeliveries();
  try {
    const result = await api(`/v1/teams/${encodeURIComponent(team)}/tasks/${encodeURIComponent(task.id)}/delivery-requests`, {
      method: "POST", body: JSON.stringify({...body, request_id: draft.pending.request_id}),
    });
    if (generation !== state.generation || team !== state.team) return;
    const current = state.deliveryTasks.find(item => item.id === task.id && item.revision === task.revision);
    if (current) current.request = result;
    state.deliveryFetch++;
    draft.pending = null;
    notice("送审请求已接收，可在团队送审进度中查看。");
    refreshDeliveries(team, generation);
  } catch (error) {
    if (generation !== state.generation || team !== state.team) return;
    if (error.status === 409 || error.status === 404 || error.status === 422) draft.pending = null;
    notice(`暂时无法确认送审结果。${error.message} 请在团队送审进度中核对。`);
    refreshDeliveries(team, generation);
  } finally {
    if (generation === state.generation && team === state.team) { draft.busy = false; renderDeliveries(); }
  }
}


const taskStatus = {
  assigned: "已指派",
  ready: "就绪",
  waiting_dependencies: "等待依赖",
  pending_review: "待验",
  returned: "已退回",
  accepted: "已通过",
  needs_recheck: "待复核",
};

function resetTaskResults() {
  state.tasks = [];
  state.openTask = null;
  state.taskFetch++;
  $("task-results").replaceChildren();
}

function renderTaskResults() {
  const list = $("task-results");
  list.replaceChildren();
  if (!state.tasks.length) list.append(element("p", "暂无可读任务", "empty"));
  for (const task of state.tasks) {
    const row = element("div", null, "goal");
    const button = element("button", `${task.terms.deliverables[0]} · ${taskStatus[task.status] || task.status}`);
    button.type = "button";
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", `task-detail-${task.id}`);
    button.onclick = () => {
      if (state.openTask === task.id) {
        state.openTask = null;
        state.taskFetch++;
        renderTaskResults();
      } else {
        renderTaskResults();
        openTaskResult(task.id);
      }
    };
    const detail = element("div");
    detail.id = `task-detail-${task.id}`;
    row.append(button, detail);
    list.append(row);
  }
}

function addResultNotes(parent, title, notes) {
  if (!notes.length) return;
  const list = element("ul");
  for (const note of notes) list.append(element("li", note));
  parent.append(element("strong", title), list);
}

const runLabels = {
  waiting_environment: "等待环境恢复", replanning: "重新规划",
  running: "正在处理", retrying: "正在恢复", blocked: "暂时受阻", waiting_dependencies: "等待依赖",
  waiting_human: "等待答复", waiting_approval: "等待审批", reviewing: "审核中", queued: "排队中",
};
const BUDGET_WAIT_LABEL = "等待额度决定";
function budgetForSource(source) {
  if (!operator() || typeof source !== "string" || !source) return null;
  return (state.budgetRequests || []).find(request => request.source_message_id === source) || null;
}
function budgetKeyForSource(source) {
  const request = budgetForSource(source);
  return request ? `${request.pause_id}\u0001${request.reason}` : "";
}
function budgetSourceLabel(source) {
  const message = (state.messages || []).find(item => item.id === source);
  const raw = typeof message?.text === "string" ? message.text.replace(/\s+/g, " ").trim() : "";
  if (raw) {
    const chars = Array.from(raw);
    return chars.length > 72 ? chars.slice(0, 72).join("") + "…" : raw;
  }
  const goal = (state.goals || []).find(item => item.source_message_id === source && item.id);
  if (goal) return `目标 ${String(goal.id).slice(0, 8)}`;
  return `来源 ${String(source).slice(0, 12)}`;
}
function budgetControlsLocked(pending) {
  return !!(pending && (pending.busy || pending.resolved || pending.stale || pending.uncertain));
}
function budgetDecisionStatus(pending) {
  if (!pending) return "";
  if (pending.busy) return "正在提交决定。";
  if (pending.resolved) return "决定已提交，正在刷新状态。";
  if (pending.stale) return "决定未生效，正在核对最新状态。";
  if (pending.uncertain) return "提交结果暂未确认，正在核对，不会自动重复提交。";
  return "";
}
function reconcileBudgetState() {
  if (!state.budgetDecisions) state.budgetDecisions = new Map();
  if (!state.budgetStopConfirm) state.budgetStopConfirm = new Set();
  const active = new Set((state.budgetRequests || []).map(item => item.pause_id));
  let changed = false;
  for (const [pauseId, pending] of [...state.budgetDecisions]) {
    if (!active.has(pauseId)) {
      if (!pending.busy) {
        state.budgetDecisions.delete(pauseId);
        state.budgetStopConfirm.delete(pauseId);
        changed = true;
      }
    } else if ((pending.uncertain || pending.stale) && !pending.busy) {
      // A revision conflict can roll back a stop. The fresh activity snapshot
      // still owns this request, so allow a new choice without replaying it.
      state.budgetDecisions.delete(pauseId);
      changed = true;
    }
  }
  for (const pauseId of [...state.budgetStopConfirm]) {
    if (!active.has(pauseId)) {
      state.budgetStopConfirm.delete(pauseId);
      changed = true;
    }
  }
  return changed;
}
const goalEnded = goal => ["completed", "failed", "cancelled", "timed_out"].includes(goal?.status);
const assignmentEnded = id => ["cancelled", "registration_failed"].includes(state.assignments[id]);

const modelPhaseLabels = {
  waiting: "等待模型首个有效响应",
  reasoning: "模型正在推理",
  answer: "模型正在生成回答",
  tool: "模型正在生成工具参数",
};
const modelActiveStatuses = new Set(["running", "reviewing"]);
const modelProgressStatuses = new Set(["running", "reviewing", "retrying", "replanning"]);
const activityViews = new Set();
let activityTimer = null;

function parseActivityTime(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  const text = value.trim();
  const explicitZone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(text);
  const parsed = Date.parse(explicitZone ? text : text + "Z");
  return Number.isFinite(parsed) ? parsed : null;
}

function durationLabel(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  if (total < 300) return `${total} 秒`;
  if (total < 3600) return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  return `${hours} 小时 ${minutes} 分 ${total % 60} 秒`;
}

function timeoutLabel(seconds) {
  return `${Number.isInteger(seconds) ? seconds : Math.round(seconds * 10) / 10} 秒`;
}

function modelActivityState(work, now = Date.now()) {
  if (!work || typeof work !== "object" || !modelActiveStatuses.has(work.status)) return null;
  const raw = work.model_activity;
  if (!raw || typeof raw !== "object") return null;
  const label = Object.hasOwn(modelPhaseLabels, raw.phase) && modelPhaseLabels[raw.phase];
  const startedAt = parseActivityTime(raw.started_at);
  const timeoutSeconds = raw.idle_timeout_seconds;
  if (!label || startedAt === null || typeof timeoutSeconds !== "number" ||
      !Number.isFinite(timeoutSeconds) || timeoutSeconds <= 0) return null;
  const lastOutputAt = raw.last_output_at == null ? null : parseActivityTime(raw.last_output_at);
  return {
    phase: raw.phase, label, startedAt, lastOutputAt, timeoutSeconds,
    timeoutMs: timeoutSeconds * 1000,
    prolonged: raw.prolonged === true, repetitive: raw.repetitive === true,
  };
}

function safeProgressState(work) {
  if (!work || typeof work !== "object" || !modelProgressStatuses.has(work.status)) return null;
  const raw = work.last_progress;
  if (!raw || typeof raw !== "object" || typeof raw.detail !== "string") return null;
  const at = parseActivityTime(raw.at);
  const detail = raw.detail.replace(/\s+/g, " ").trim();
  if (at === null || !detail) return null;
  const chars = Array.from(detail);
  return {
    at,
    rawAt: raw.at.trim(),
    detail: chars.length > 160 ? chars.slice(0, 160).join("") + "…" : detail,
  };
}

function workflowStructureSnapshot(workflow) {
  const result = {};
  for (const [source, work] of Object.entries(workflow || {})) {
    if (!work || typeof work !== "object") {
      result[source] = work;
      continue;
    }
    const {model_activity, last_progress, ...stable} = work;
    result[source] = stable;
  }
  return result;
}

function setActivityText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function registerActivityView(view) {
  activityViews.add(view);
  if (activityTimer === null && typeof setInterval === "function") {
    activityTimer = setInterval(() => tickActivityViews(Date.now()), 1000);
  }
}

function updateActivityView(view, now) {
  if (view.kind === "model") {
    const elapsedMs = Math.max(0, now - view.startedAt);
    const idleBase = view.lastOutputAt == null ? view.startedAt : Math.max(view.startedAt, view.lastOutputAt);
    const idleMs = Math.max(0, now - idleBase);
    const remainingMs = view.timeoutMs - idleMs;
    const elapsedSeconds = Math.floor(elapsedMs / 1000);
    setActivityText(view.elapsed, `${view.phase === "waiting" ? "已等待" : "已持续"} ${durationLabel(elapsedSeconds)}`);
    if (view.idle) setActivityText(view.idle, `距上次有效输出 ${durationLabel(Math.floor(idleMs / 1000))}`);
    if (remainingMs > 0) {
      const remaining = durationLabel(Math.ceil(remainingMs / 1000));
      setActivityText(view.remaining,
        `等待输出还剩 ${remaining} · 超过 ${view.timeoutLabel}无有效输出将自动恢复`);
    } else if (idleMs > view.timeoutMs) {
      setActivityText(view.remaining, `已超过 ${view.timeoutLabel}无有效输出，系统将自动恢复`);
    } else {
      setActivityText(view.remaining, `无有效输出已满 ${view.timeoutLabel}，系统将自动恢复`);
    }
  } else if (view.kind === "recovery") {
    if (view.targetAt === null) {
      setActivityText(view.remaining, "等待系统自动继续");
    } else if (view.targetAt > now) {
      setActivityText(view.remaining, `剩余 ${durationLabel(Math.ceil((view.targetAt - now) / 1000))}`);
    } else {
      setActivityText(view.remaining, "已到计划尝试时间，即将继续");
    }
  } else if (view.kind === "progress") {
    const age = Math.max(0, now - view.at);
    setActivityText(view.node, `${durationLabel(Math.floor(age / 1000))}前`);
  }
}

function tickActivityViews(now = Date.now()) {
  for (const view of activityViews) {
    if (!view.node.isConnected) {
      activityViews.delete(view);
      continue;
    }
    if (!document.hidden) updateActivityView(view, now);
  }
  if (!activityViews.size && activityTimer !== null) {
    if (typeof clearInterval === "function") clearInterval(activityTimer);
    activityTimer = null;
  }
}

function progressNode(work, now = Date.now()) {
  const progress = safeProgressState(work);
  if (!progress) return null;
  const line = element("p", null, "activity-progress");
  const age = element("time", null, "activity-progress-age");
  age.setAttribute("data-activity-field", "progress-age");
  age.setAttribute("datetime", progress.rawAt);
  age.dateTime = progress.rawAt;
  age.title = formatTime(progress.rawAt);
  line.append(
    element("span", "最近进展：", "activity-progress-label"),
    element("span", progress.detail, "activity-progress-detail"),
    element("span", " · ", "activity-progress-sep"),
    age,
  );
  const view = {node: age, kind: "progress", at: progress.at};
  registerActivityView(view);
  updateActivityView(view, now);
  return line;
}

function modelActivityNode(work, now = Date.now()) {
  const activity = modelActivityState(work, now);
  if (!activity) return null;
  const classes = ["model-activity", activity.phase];
  if (activity.prolonged) classes.push("prolonged");
  if (activity.repetitive) classes.push("repetitive");
  const panel = element("div", null, classes.join(" "));
  panel.setAttribute("role", "group");
  panel.setAttribute("data-activity-view", "model");
  panel.setAttribute("aria-label", `模型活动：${activity.label}`);

  const status = element("strong", null, "activity-state");
  status.setAttribute("role", "status");
  status.append(element("span", activity.label, "activity-name"));
  if (activity.prolonged) status.append(element("span", "本次响应用时较长", "activity-flag"));
  if (activity.repetitive) status.append(element("span", "模型输出重复", "activity-flag"));

  const metrics = element("div", null, "activity-metrics");
  const elapsed = element("span", null, "activity-metric");
  elapsed.setAttribute("data-activity-field", "elapsed");
  metrics.append(elapsed);
  let idle = null;
  if (activity.lastOutputAt !== null) {
    idle = element("span", null, "activity-metric");
    idle.setAttribute("data-activity-field", "idle");
    metrics.append(idle);
  }
  const remaining = element("span", null, "activity-metric activity-remaining");
  remaining.setAttribute("data-activity-field", "remaining");
  metrics.append(remaining);
  panel.append(status, metrics);

  const progress = progressNode(work, now);
  if (progress) panel.append(progress);
  const view = {
    node: panel, kind: "model", phase: activity.phase, startedAt: activity.startedAt,
    lastOutputAt: activity.lastOutputAt, timeoutMs: activity.timeoutMs,
    timeoutLabel: timeoutLabel(activity.timeoutSeconds), elapsed, idle, remaining,
  };
  registerActivityView(view);
  updateActivityView(view, now);
  return panel;
}

function recoveryNode(work, now = Date.now()) {
  if (!work || work.status !== "retrying") return null;
  const rawTarget = typeof work.next_attempt_at === "string" ? work.next_attempt_at.trim() : null;
  const targetAt = parseActivityTime(rawTarget);
  const panel = element("div", null, "model-activity recovering");
  panel.setAttribute("role", "group");
  panel.setAttribute("aria-label", "系统恢复状态");
  panel.setAttribute("data-activity-view", "recovery");
  const status = element("strong", "系统正在恢复", "activity-state");
  status.setAttribute("role", "status");
  const metrics = element("div", null, "activity-metrics");
  const remaining = element("span", null, "activity-metric activity-remaining");
  remaining.setAttribute("data-activity-field", "recovery");
  metrics.append(remaining);
  panel.append(status, metrics);
  if (targetAt !== null) {
    const absolute = element("small", null, "activity-next");
    const time = element("time", formatTime(rawTarget));
    time.setAttribute("datetime", rawTarget);
    time.dateTime = rawTarget;
    absolute.append(element("span", "下一次尝试 · "), time);
    panel.append(absolute);
  }
  const view = {node: panel, kind: "recovery", targetAt, remaining};
  registerActivityView(view);
  updateActivityView(view, now);
  return panel;
}

function buildModelRuntime(work, now = Date.now()) {
  const runtime = element("div", null, "model-runtime");
  const activity = modelActivityNode(work, now);
  if (activity) {
    runtime.append(activity);
    return runtime;
  }
  if (work?.status === "retrying") {
    const recovery = recoveryNode(work, now);
    if (recovery) runtime.append(recovery);
  }
  if (modelProgressStatuses.has(work?.status)) {
    const progress = progressNode(work, now);
    if (progress) runtime.append(progress);
  }
  return runtime.children.length ? runtime : null;
}

function appendModelRuntime(card, work) {
  const runtime = buildModelRuntime(work);
  if (!runtime) return;
  card.append(runtime);
  card._modelRuntimeNode = runtime;
}

function replaceModelRuntime(card, work) {
  const next = buildModelRuntime(work);
  const previous = card._modelRuntimeNode || null;
  if (previous) {
    if (next) previous.replaceWith(next);
    else previous.remove();
  } else if (next) {
    card.append(next);
  }
  card._modelRuntimeNode = next || null;
}

function syncWorkflowRuntimeViews() {
  for (const node of document.querySelectorAll("[data-work-live]")) {
    replaceModelRuntime(node, state.workflow?.[node.getAttribute("data-work-live")]);
  }
}

function renderExecution(node, task, work) {
  const stage = taskStatus[task.status] || task.status;
  const result = {assigned: "尚未提交", ready: "尚未提交", waiting_dependencies: "等待上游版本",
    accepted: "已通过审核", pending_review: "已送审", returned: "等待修改", needs_recheck: "版本需复核"};
  node.replaceChildren(element("p", `任务 · ${stage}　交付 · ${result[task.status] || stage}`));
  if (!work || task.goal_status !== "active") return;
  const card = element("section", null, "workflow " + work.status);
  const goal = (state.goals || []).find(item => item.id === task.goal_id);
  const budget = budgetForSource(goal?.source_message_id);
  card.append(element("strong", `执行 · ${budget ? BUDGET_WAIT_LABEL : runLabels[work.status] || "处理中"}`));
  if (work.detail) card.append(element("p", work.detail));
  appendModelRuntime(card, work);
  if (work.expires_at) card.append(element("small", `接手截止 · ${formatTime(work.expires_at)}`));
  node.append(card);
}

async function refreshExecutionLabels() {
  // Only the operator's delivery endpoint links execution state to task IDs.
  // Leave open drafts and any concurrent full refresh intact.
  if (!operator() || !state.team || !state.deliveryTasks.length || state.executionRefresh) return;
  const generation = state.generation, delivery = state.deliveryFetch;
  const request = {};
  state.executionRefresh = request;
  state.executionDirty = false;
  try {
    const result = await api(teamPath() + "/delivery-requests");
    if (generation !== state.generation || state.executionRefresh !== request || state.executionDirty) return;
    if (delivery !== state.deliveryFetch) {
      state.executionDirty = true;
      return;
    }
    const latest = new Map((result.tasks || []).map(task => [task.id, task]));
    for (const current of state.deliveryTasks) {
      const task = latest.get(current.id);
      const same = task && task.revision === current.revision;
      current.execution = same && task.goal_status === "active" ? task.execution : null;
      const node = $(`execution-${current.id}`);
      if (node) renderExecution(node, same ? task : current, current.execution);
    }
  } catch {
    // The next activity poll retries even if its workflow snapshot is unchanged.
    if (generation === state.generation && state.executionRefresh === request) state.executionDirty = true;
  } finally {
    if (state.executionRefresh === request) state.executionRefresh = null;
  }
}

function appendRunStatus(parent, source, goal) {
  const work = state.workflow?.[source];
  if (!work) return;
  const historical = goalEnded(goal) || (!goal && assignmentEnded(source));
  if (historical && !work.records?.length) return;
  const section = element("section", null, "workflow " + work.status);
  const budget = historical ? null : budgetForSource(source);
  const title = element("div", null, "workflow-heading");
  const current = work.role_id && state.participants.find(p => p.role_id === work.role_id);
  const status = budget ? BUDGET_WAIT_LABEL : runLabels[work.status] || "运行状态";
  title.append(element("span", "", "workflow-dot"), element("strong", current ? `${current.name} · ${status}` : status));
  if (!historical) section.append(title);
  const detail = budget && !work.detail ? `额度暂停，${budget.reason}` : work.detail;
  if (!historical && detail) section.append(element("p", detail));
  if (!historical && work.status === "waiting_environment" && work.next_attempt_at)
    section.append(element("small", `下次复检 · ${formatTime(work.next_attempt_at)}`));
  if (!historical && work.status === "replanning" && work.expires_at)
    section.append(element("small", `接手截止 · ${formatTime(work.expires_at)}`));
  if (!historical) {
    appendModelRuntime(section, work);
    section.setAttribute("data-work-live", source);
  }
  if (work.records?.length) {
    const records = element("details");
    records.append(element("summary", historical ? "历史运行记录" : "运行记录"));
    const key = `${state.generation}/${source}`;
    records.open = state.openRecords?.has(key) || false;
    records.addEventListener("toggle", () => {
      if (!records.isConnected) return;
      if (records.open) state.openRecords?.add(key);
      else state.openRecords?.delete(key);
    });
    for (const record of work.records) {
      const member = state.participants.find(p => p.role_id === record.role_id);
      const line = [record.at && formatTime(record.at), member?.name || record.role_id, record.detail];
      records.append(element("p", line.filter(Boolean).join(" · ")));
    }
    section.append(records);
  }
  parent.append(section);
}

function appendAcceptance(parent, goal) {
  const frozen = goal?.terminal?.frozen;
  if (!frozen || !goalEnded(goal)) return;
  const required = frozen.required_deliveries || [];
  const missing = required.filter(item => item.accepted === false);
  const checks = element("div", null, "acceptance-summary");
  let shown = false;
  if (missing.length) {
    checks.append(element("strong", `未验收 · ${missing.length} 项`));
    for (const item of missing) checks.append(element("p", item.name || "未命名交付项"));
    shown = true;
  } else if (required.length && required.every(item => item.accepted === true)) {
    checks.append(element("strong", `必交项已验收 · ${required.length} 项`));
    shown = true;
  }
  if (Array.isArray(frozen.effective_task_ids) && Array.isArray(frozen.accepted_task_ids)) {
    const covered = new Set([...frozen.accepted_task_ids, ...required.map(item => item.task_id)]);
    const extra = frozen.effective_task_ids.filter(id => !covered.has(id));
    if (extra.length) {
      checks.append(element("p", `${extra.length} 项其他任务未验收`));
      shown = true;
    }
  }
  if (goal.status === "completed") {
    const summary = frozen.validation_summary;
    if (summary?.checks) {
      checks.append(element("p", `已附 ${summary.checks} 次验证 · ${summary.assertions} 项断言 · 覆盖 ${summary.covered_versions} 个最终版本`));
      shown = true;
    }
    const app = (frozen.final_versions || []).some(v => /\.(zip|html?)$/i.test(v.source_path || ""));
    if (summary?.browser_checks || app) {
      checks.append(element("p", summary?.browser_checks
        ? `其中使用浏览器环境 ${summary.browser_checks} 次`
        : "未附浏览器环境验收记录"));
      shown = true;
    }
  }
  if (shown) parent.append(checks);
}

function appendGroupResults(parent, goal) {
  if (!goalEnded(goal)) return;
  appendAcceptance(parent, goal);
  const versions = goal.status === "completed" ? goal.terminal?.frozen?.final_versions || [] : [];
  if (!versions.length) return;
  const result = element("section", null, "workflow delivered");
  result.append(element("strong", "最终成果"));
  const principal = versions.filter(v => /\.(zip|tar|gz|pdf)$/i.test(v.source_path || "") ||
    /(?:readme|guide|指南|说明|测试报告|report)/i.test(v.source_path || ""));
  const primary = (principal.length ? principal : versions).slice(0, 4);
  result.append(resultVersionList(primary, true));
  const remaining = versions.filter(v => !primary.includes(v));
  if (remaining.length) {
    const details = element("details");
    details.append(element("summary", `其他文件 · ${remaining.length}`), resultVersionList(remaining, true));
    result.append(details);
  }
  parent.append(result);
}

function resultVersionList(versions, compact = false) {
  const list = element("ul");
  for (const version of versions) {
    const link = element("a", `${version.source_path} · v${version.version}`);
    link.href = `/v1/artifacts/${encodeURIComponent(version.artifact_id)}/versions/${encodeURIComponent(version.version)}`;
    link.download = version.source_path.split(/[\\/]/).pop();
    const item = element("li");
    item.append(link);
    if (!compact && version.version_id) item.append(element("div", `版本 ID · ${version.version_id}`));
    list.append(item);
  }
  return list;
}

async function openTaskResult(taskId) {
  const detail = $(`task-detail-${taskId}`);
  if (!detail) return;
  state.openTask = taskId;
  const request = ++state.taskFetch;
  detail.previousElementSibling.setAttribute("aria-expanded", "true");
  detail.textContent = "正在读取交付详情";
  try {
    const task = await api(`/v1/teams/${encodeURIComponent(state.team)}/tasks/${encodeURIComponent(taskId)}`);
    if (request !== state.taskFetch) return;
    const result = task.result;
    detail.replaceChildren(element("p", `任务修订 ${task.revision} · ${taskStatus[task.status] || task.status}`));
    if (result.stale_input_versions.length)
      detail.append(element("strong", "需复核的旧输入版本"), resultVersionList(result.stale_input_versions));
    if (!result.submissions.length) detail.append(element("p", "暂无可读提交", "empty"));
    for (const submission of result.submissions) {
      const entry = element("details");
      const current = submission.id === result.current_submission_id;
      entry.open = current;
      entry.append(element("summary", `${current ? "当前提交" : "历史提交"} · 修订 ${submission.task_revision} · ${formatTime(submission.created_at)}`));
      entry.append(element("p", `提交 ${submission.id} · 负责人 ${nameOf(submission.owner_id)}`));
      if (submission.previous_return_id) entry.append(element("p", `关联退回决定 ${submission.previous_return_id}`));
      entry.append(resultVersionList(submission.versions));
      addResultNotes(entry, "验证证据", submission.evidence);
      addResultNotes(entry, "遗留问题", submission.open_issues);
      const review = submission.review;
      if (review) {
        entry.append(element("p", `${review.decision === "approved" ? "通过" : "退回"} · 主审 ${nameOf(review.reviewer_id)} · ${formatTime(review.created_at)}`));
        entry.append(element("p", `审查决定 ${review.id}`));
        addResultNotes(entry, "审查依据", review.findings.map((finding) =>
          `${finding.requirement}：${finding.met ? "通过" : "未通过"}；${finding.evidence}`));
        if (review.expected) entry.append(element("p", `退回预期：${review.expected}`));
        addResultNotes(entry, "复验项", review.recheck_items);
      } else {
        entry.append(element("p", "尚无审查决定"));
      }
      detail.append(entry);
    }
  } catch (error) {
    if (request === state.taskFetch) detail.textContent = error.message;
  }
}
async function refreshApprovals(team, generation) {
  const request = ++state.approvalFetch;
  try {
    const approvals = await api(`/v1/teams/${encodeURIComponent(team)}/approvals`);
    if (generation !== state.generation || team !== state.team || request !== state.approvalFetch || state.actor !== "local-operator") return;
    state.approvals = approvals.filter((a) => a.status === "awaiting_approval");
    renderApprovals();
  } catch (e) {
    if (generation === state.generation && team === state.team && request === state.approvalFetch) notice(`审批列表加载失败：${e.message}`);
  }
}
function safeRepository(value) {
  // Display only a sanitized address; the original remains in the signed decision body.
  return String(value).replace(/(\w+:\/\/)[^/@\s]+@/g, "$1[已隐藏]@").replace(/^[^/@\s]+@/, "[已隐藏]@").replace(/[?#].*$/, "?[已隐藏]");
}
function renderApprovals() {
  renderAttention();
  const section = $("approval-section");
  section.hidden = state.actor !== "local-operator";
  const list = $("approvals");
  list.replaceChildren();
  if (section.hidden) return;
  if (!state.approvals.length) list.append(element("p", "暂无待审批推送", "empty"));
  for (const approval of state.approvals) {
    const row = element("div", null, "approval");
    row.append(element("strong", "推送请求"),
      element("div", `仓库：${safeRepository(approval.remote_repository ?? approval.repository)}`),
      element("div", `目标 ref：${approval.ref}`),
      element("div", `提交 SHA：${approval.sha}`),
      element("div", `摘要：${approval.digest}`));
    if (approval.member_id) row.append(element("div", `申请人：${nameOf(approval.member_id)}`));
    for (const [decision, label] of [["approve", "批准此提交"], ["reject", "拒绝"]]) {
      const button = element("button", label);
      button.type = "button";
      button.disabled = !!state.approvalRequests.get(approval.approval_id)?.busy;
      button.onclick = () => decideApproval(approval, decision);
      row.append(button);
    }
    list.append(row);
  }
}
async function decideApproval(approval, decision) {
  const team = state.team, generation = state.generation;
  let pending = state.approvalRequests.get(approval.approval_id);
  if (pending?.busy) return;
  if (pending && pending.decision !== decision) {
    notice("上次决定的结果尚未确认，请重试相同决定或刷新审批列表。");
    return;
  }
  if (!pending) pending = {request_id: key(), decision, busy: false};
  pending.busy = true;
  state.approvalRequests.set(approval.approval_id, pending);
  renderApprovals();
  try {
    await api(`/v1/approvals/${encodeURIComponent(approval.approval_id)}/decision`, {
      method: "POST",
      body: JSON.stringify({request_id: pending.request_id, decision, action: approval.action,
        repository: approval.repository, ref: approval.ref, sha: approval.sha, digest: approval.digest}),
    });
    if (generation !== state.generation || team !== state.team) return;
    state.approvals = state.approvals.filter((a) => a.approval_id !== approval.approval_id);
    state.approvalRequests.delete(approval.approval_id);
    notice(decision === "approve" ? "已批准该提交的推送" : "已拒绝该推送");
    await refreshApprovals(team, generation);
  } catch (e) {
    if (generation === state.generation && team === state.team) notice(`审批结果未确认：${e.message}；可重试相同决定`);
  } finally {
    pending.busy = false;
    if (generation === state.generation && team === state.team) renderApprovals();
  }
}

function appendDeliveryPlan(row, goal) {
  if (goalEnded(goal)) return;
  const items = state.workflow?.[goal.source_message_id]?.delivery_plan ?? goal.delivery_plan;
  if (!items?.length) return;
  const names = new Map(items.map(item => [item.key, item.name]));
  const list = element("ol", null, "delivery-plan");
  for (const item of items) {
    const entry = element("li");
    const waiting = item.depends_on.map(key => names.get(key) || key).join("、");
    const status = {
      confirming: "待确认",
      needs_revision: "等待负责人调整计划",
      waiting_registration: waiting ? `等待${waiting}登记` : "等待登记",
      registered: item.status === "waiting_dependencies" ? "等待上游版本" : taskStatus[item.status] || "已登记",
    }[item.state] || "处理中";
    entry.append(element("span", `${item.name} · ${status}`));
    entry.append(element("small", `负责人 ${nameOf(item.owner_id)} · 主审 ${nameOf(item.reviewer_id)}`));
    list.append(entry);
  }
  row.append(element("strong", "交付计划"), list);
}

function renderGoals() {
  const goals = $("goals");
  goals.replaceChildren();
  const opening = state.messages.filter(m => m.kind === "assignment" && !state.goals.some(g => g.source_message_id === m.id));
  if (!state.goals.length && !opening.length) goals.append(element("p", "布置任务后，在这里查看进展与成果。", "empty"));
  for (const message of opening.reverse()) {
    const row = element("div", null, "goal");
    row.append(element("strong", assignmentStatus(message)), element("div", messageSummary(message.id)));
    appendRunStatus(row, message.id);
    goals.append(row);
  }
  for (const g of [...state.goals].reverse()) {
    const row = element("div", null, "goal");
    row.append(
      element(
        "strong",
        ({active: "活动中", queued: "排队中", completed: "已完成", failed: "未完成", cancelled: "已取消", timed_out: "已超时"})[g.status] || g.status,
      ),
      element("div", `来源：${messageSummary(g.source_message_id)}`),
      element("div", `修订 ${g.revision}`),
    );
    appendRunStatus(row, g.source_message_id, g);
    appendDeliveryPlan(row, g);
    if (goalEnded(g) && g.terminal?.reason && g.status !== "completed")
      row.append(element("p", g.terminal.reason));
    appendAcceptance(row, g);
    const finalVersions = g.status === "completed" ? g.terminal?.frozen?.final_versions || [] : [];
    const finalIds = new Set(finalVersions.map((version) => version.version_id));
    const previews = state.actor === "local-operator"
      ? (g.candidate_previews || []).filter((version) => !finalIds.has(version.version_id))
      : [];
    if (previews.length) {
      row.append(element("strong", "候选预览（未验收）"), resultVersionList(previews));
    }
    if (finalVersions.length) {
      row.append(element("strong", "最终成果"), resultVersionList(finalVersions));
    }
    goals.append(row);
  }
}
function renderQuestions() {
  const list = $("questions");
  list.replaceChildren();
  const pending = state.questions.filter((q) => !q.answer_message_id && !q.closed_at);
  if (!pending.length) list.append(element("p", "暂无待答问题", "empty"));
  for (const q of pending) {
    const message = state.messages.find((m) => m.id === q.question_id);
    if (!message) continue;
    const row = element("div", null, "question");
    row.append(
      element("strong", nameOf(q.asker_id)),
      element("div", message.text.slice(0, 120)),
      element("small", message.recipient_id ? `私聊 · ${nameOf(q.asker_id)}` : "群聊"),
    );
    if (state.actor === "local-operator") {
      const answer = element("button", "答复");
      answer.type = "button";
      answer.onclick = () => {
        openConversation(peerOf(message));
        setReply(message);
      };
      row.append(answer);
    }
    list.append(row);
  }
}

function openBudgetStopConfirm(pauseId) {
  if (!operator()) return;
  if (!(state.budgetRequests || []).some(request => request.pause_id === pauseId)) return;
  const pending = state.budgetDecisions?.get(pauseId);
  if (budgetControlsLocked(pending)) return;
  if (!state.budgetStopConfirm) state.budgetStopConfirm = new Set();
  state.budgetStopConfirm.add(pauseId);
  renderBudgetRequests();
}

function renderBudgetRequests() {
  const section = $("budget-section"), list = $("budget-requests");
  const requests = operator() ? state.budgetRequests || [] : [];
  section.hidden = !requests.length;
  list.replaceChildren();
  if (!requests.length) return;
  const decisions = state.budgetDecisions || new Map();
  const confirmations = state.budgetStopConfirm || new Set();
  for (const request of requests) {
    const pending = decisions.get(request.pause_id);
    const locked = budgetControlsLocked(pending);
    const card = element("article", null, "budget-request" + (locked ? " locked" : ""));
    card.setAttribute("data-budget-pause-id", request.pause_id);
    card.append(
      element("strong", "模型资源额度已用完", "budget-title"),
      element("p", `关联目标 ${budgetSourceLabel(request.source_message_id)}`, "budget-source"),
      element("p", request.reason, "budget-reason"),
      element("p", "已暂停新的模型请求。原定截止时间仍然有效。", "budget-explanation"),
    );
    const impacts = element("ul", null, "budget-impact");
    impacts.append(
      element("li", "继续会按当前配置追加一轮额度，不更改模型配置。再次用尽会再次询问。"),
      element("li", "停止会结束本目标，已保存的记录和成果仍可查看，其他目标不受影响。"),
    );
    card.append(impacts);
    const actions = element("div", null, "budget-actions");
    const proceed = element("button", pending?.busy ? "正在提交…" : "追加一轮并继续", "primary budget-continue");
    proceed.type = "button";
    proceed.disabled = locked;
    proceed.onclick = () => decideBudget(request, "continue");
    const stop = element("button", "停止本目标", "danger budget-stop");
    stop.type = "button";
    stop.disabled = locked;
    stop.onclick = () => openBudgetStopConfirm(request.pause_id);
    actions.append(proceed, stop);
    card.append(actions);
    const statusText = budgetDecisionStatus(pending);
    if (statusText) {
      const status = element("p", statusText, "budget-status");
      status.setAttribute("role", "status");
      card.append(status);
    }
    if (!locked && confirmations.has(request.pause_id)) {
      const confirm = element("div", null, "budget-confirm");
      confirm.setAttribute("role", "group");
      confirm.setAttribute("aria-label", "确认停止本目标");
      confirm.append(element("p", "确认停止本目标？停止会结束本目标，已保存的记录和成果仍可查看，其他目标不受影响。"));
      const confirmStop = element("button", pending?.busy ? "正在提交…" : "确认停止", "danger budget-confirm-stop");
      confirmStop.type = "button";
      confirmStop.disabled = locked;
      confirmStop.onclick = () => decideBudget(request, "stop");
      const cancel = element("button", "取消", "secondary budget-cancel-stop");
      cancel.type = "button";
      cancel.disabled = !!pending?.busy;
      cancel.onclick = () => {
        if (pending?.busy) return;
        state.budgetStopConfirm.delete(request.pause_id);
        renderBudgetRequests();
      };
      confirm.append(confirmStop, cancel);
      card.append(confirm);
    }
    list.append(card);
  }
}

async function decideBudget(request, decision) {
  if (!operator() || !["continue", "stop"].includes(decision)) return;
  const team = state.team, generation = state.generation, pauseId = request?.pause_id;
  if (!team || typeof pauseId !== "string" ||
      !(state.budgetRequests || []).some(item => item.pause_id === pauseId)) {
    notice("该额度请求已更新，请刷新后重试。");
    renderBudgetRequests();
    return;
  }
  if (!state.budgetDecisions) state.budgetDecisions = new Map();
  if (budgetControlsLocked(state.budgetDecisions.get(pauseId))) return;
  const pending = {decision, busy: true, resolved: false, stale: false, uncertain: false};
  state.budgetDecisions.set(pauseId, pending);
  state.budgetStopConfirm?.delete(pauseId);
  renderBudgetRequests();
  try {
    await api(`/v1/teams/${encodeURIComponent(team)}/budget-requests/${encodeURIComponent(pauseId)}/decision`, {
      method: "POST",
      body: JSON.stringify({decision}),
    });
    if (generation !== state.generation || team !== state.team) return;
    pending.busy = false;
    pending.resolved = true;
    renderBudgetRequests();
    const refreshed = await refreshActivity();
    if (generation !== state.generation || team !== state.team) return;
    const stillWaiting = (state.budgetRequests || []).some(item => item.pause_id === pauseId);
    if (refreshed && !stillWaiting) {
      notice(decision === "continue"
        ? "已提交继续决定，将按当前配置追加一轮额度。"
        : "已提交停止决定，本目标将结束。");
    } else if (refreshed) {
      notice("决定已提交，状态尚未更新，后续刷新会核对。");
    } else {
      notice("决定已提交，但状态暂未刷新，后续会核对。");
    }
  } catch (error) {
    if (generation !== state.generation || team !== state.team) return;
    pending.busy = false;
    const stale = [404, 409, 422].includes(error?.status);
    pending.stale = stale;
    pending.uncertain = !stale;
    renderBudgetRequests();
    notice(stale
      ? "该额度决定未生效，正在核对最新状态。"
      : "额度决定结果暂未确认，正在刷新核对，不会自动重复提交。");
    const refreshed = await refreshActivity();
    if (generation !== state.generation || team !== state.team) return;
    if (refreshed && !state.budgetDecisions.has(pauseId) &&
        (state.budgetRequests || []).some(item => item.pause_id === pauseId)) {
      notice("核对后请求仍待决定，可重新选择。");
    }
  } finally {
    if (generation === state.generation && team === state.team && pending.busy) {
      pending.busy = false;
      renderBudgetRequests();
    }
  }
}

function renderAttention() {
  const incidents = operator() ? state.environmentRequests || [] : [];
  const list = $("environment-list");
  $("environment-section").hidden = !incidents.length;
  list.replaceChildren();
  for (const request of incidents) {
    const card = element("section", null, "workflow waiting_environment");
    card.append(element("strong", request.action), element("p", `${request.affected} 项工作受影响。${request.condition}`));
    card.append(element("small", `下次复检 · ${formatTime(request.next_check_at)}　等待至 ${formatTime(request.expires_at)}`));
    list.append(card);
  }
  const approvals = operator() ? state.approvals || [] : [];
  const budgets = operator() ? state.budgetRequests || [] : [];
  const questionCount = state.questions.filter(q => !q.answer_message_id && !q.closed_at).length;
  const count = questionCount + approvals.length + incidents.length + budgets.length;
  const label = count ? String(count) : "";
  $("attention").hidden = !count;
  $("attention").textContent = label;
  $("inbox").hidden = !count || !operator();
  const parts = [];
  if (questionCount) parts.push(`${questionCount} 项待答问题`);
  if (approvals.length) parts.push(`${approvals.length} 项待审批`);
  if (incidents.length) parts.push(`${incidents.length} 项环境协助`);
  if (budgets.length) parts.push(`${budgets.length} 项额度决定`);
  $("inbox").textContent = count ? `有 ${count} 项待办（${parts.join("、")}）　查看 →` : "";
}
