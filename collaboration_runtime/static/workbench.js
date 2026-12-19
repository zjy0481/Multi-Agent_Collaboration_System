"use strict";
const $ = (id) => document.getElementById(id);
const state = {
  team: null,
  actor: null,
  lead: null,
  participants: [],
  messages: [],
  goals: [],
  tasks: [],
  openTask: null,
  taskFetch: 0,
  questions: [],
  approvals: [],
  approvalRequests: new Map(),
  approvalFetch: 0,
  deliveryTasks: [],
  deliveryDrafts: new Map(),
  deliveryFetch: 0,
  deliveryLoad: null,
  executionDirty: false,
  executionRefresh: null,
  view: "chat",
  peer: null,
  drafts: new Map(),
  mentions: [],
  unread: new Map(),
  assignments: {},
  promotable: [], promotions: {}, workflow: {}, environmentRequests: [], openRecords: new Set(),
  budgetRequests: [], budgetDecisions: new Map(), budgetStopConfirm: new Set(),
  activityVersion: 0,
  activityFetch: 0,
  sending: false,
  listRequest: 0,
  session: 0,
  reply: null,
  stream: null,
  reconnect: null,
  seq: 0,
  generation: 0,
  pending: null,
};

const operator = () => state.actor === "local-operator";
const teamPath = () => `/v1/teams/${encodeURIComponent(state.team)}`;
const key = () => crypto.randomUUID();
const nameOf = (id) => state.participants.find(p => p.id === id)?.name || "未知成员";
const peers = () => state.participants.filter(p => p.id !== state.actor);
const agents = () => state.participants.filter(p => p.id !== "local-operator");
const statusLabel = { idle: "空闲", queued: "待处理", running: "工作中", waiting_human: "等待答复",
  waiting_environment: "等待环境", replanning: "重新规划",
  waiting_approval: "等待审批", retrying: "正在恢复", blocked: "暂时受阻", paused: "已暂停" };
const goalLabel = {active: "活动中", queued: "排队中", completed: "已完成", failed: "未完成", cancelled: "已取消", timed_out: "已超时"};
function safeBudgetRequests(value) {
  if (!Array.isArray(value)) return [];
  const seen = new Set(), result = [];
  for (const item of value) {
    if (!item || typeof item !== "object") continue;
    if (typeof item.pause_id !== "string" || !item.pause_id.trim() ||
        typeof item.source_message_id !== "string" || !item.source_message_id.trim() ||
        typeof item.reason !== "string") continue;
    const reason = item.reason.replace(/\s+/g, " ").trim();
    if (!reason || seen.has(item.pause_id)) continue;
    seen.add(item.pause_id);
    const chars = Array.from(reason);
    result.push({
      pause_id: item.pause_id,
      source_message_id: item.source_message_id,
      reason: chars.length > 240 ? chars.slice(0, 240).join("") + "…" : reason,
    });
  }
  return result;
}

function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}

function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", `/static/icons.svg#${name}`);
  svg.append(use);
  return svg;
}

function avatar(id, label = nameOf(id), index = agents().findIndex(m => m.id === id)) {
  const initials = label.match(/[a-z][a-z-]*/gi);
  const text = initials?.length > 1 ? (initials[0][0] + initials[1][0]).toUpperCase() :
    Array.from(label.trim())[0]?.toUpperCase() || "A";
  const face = element("span", id === "local-operator" && operator() ? "我" : text,
    `avatar tone-${index < 0 ? "user" : index % 6}`);
  face.setAttribute("aria-hidden", "true");
  face.title = label;
  return face;
}

function simpleButton(text, cls, fn) {
  const button = element("button", text, cls);
  button.type = "button";
  button.onclick = fn;
  return button;
}

// Both timelines are ordered. Keep unchanged rows in the DOM so incoming events
// don't cancel a text selection or move focus while someone reads the history.
function timelineWriter(list) {
  let index = 0;
  return {
    row(key, create) {
      const previous = list.children[index++];
      if (previous?.timelineKey === key) return;
      const node = create();
      node.timelineKey = key;
      if (previous) previous.replaceWith(node);
      else list.append(node);
    },
    finish() {
      while (list.children.length > index) list.lastElementChild.remove();
    },
  };
}

function notice(text) {
  $("notice").textContent = text || "";
  clearTimeout(notice.timer);
  if (text) notice.timer = setTimeout(() => { $("notice").textContent = ""; }, 7500);
}

const errors = new Map([
  ["Invalid local credential", "访问令牌无效，请核对后再试。"],
  ["Could not obtain a Lead decision from the configured model", "未能选出 Lead，请检查模型配置或网络，修复后重试。"],
  ["Role ID already belongs to a team member", "团队中已经存在此角色 ID。"],
  ["Team contract version has changed", "成员名单已变化，请核对新名单后重试。"],
  ["A supplement must reference the original assignment", "请从原任务点击“补充要求”。"],
  ["Goal is no longer active", "目标已结束，请刷新查看。"],
  ["Observation settings have changed", "旁观设置已在其他窗口变更，请核对后重试。"],
]);
async function api(url, options = {}) {
  const session = state.session;
  const response = await fetch(url, {
    credentials: "same-origin",
    ...options,
    headers: { ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers },
  });
  if (response.status === 401 && url !== "/v1/auth/login") {
    if (session !== state.session) throw Object.assign(new Error(""), {stale: true});
    const expired = !!state.actor;
    showLogin();
    throw new Error(expired ? "会话已失效，请重新登录" : "");
  }
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))).detail;
    const raw = typeof detail === "string" ? detail : detail?.message || detail?.[0]?.msg;
    const message = detail?.line ? `角色文件第 ${detail.line} 行有误，${raw.replace(/^Line \d+: /, "")}` :
      /could not be prepared/.test(raw) ? "无法初始化工作区。请检查 Docker 和沙箱镜像后重试。" :
      errors.get(raw) || raw || `请求失败 (${response.status})`;
    throw Object.assign(new Error(message), { status: response.status });
  }
  return response.status === 204 ? null : response.json();
}
const post = (url, body) => api(url, {method: "POST", body: JSON.stringify(body)});

function setMenu(open) {
  $("workspace").classList.toggle("menu-open", open);
  $("scrim").hidden = !open;
  $("menu").setAttribute("aria-expanded", String(open));
}
function resetTeam() {
  clearTimeout(state.reconnect);
  state.generation++;
  state.stream?.close();
  state.stream = null;
  stopObservation();
  closeEditors();
  setMenu(false);
  state.drafts.clear();
  state.unread.clear();
  state.approvalRequests.clear();
  state.budgetDecisions.clear();
  state.budgetStopConfirm.clear();
  Object.assign(state, {team: null, actor: null, lead: null, participants: [], messages: [],
    goals: [], questions: [], approvals: [], assignments: {}, promotable: [], promotions: {}, workflow: {}, environmentRequests: [], budgetRequests: [], openRecords: new Set(), questionsDirty: false, activityVersion: 0, view: "chat", peer: null});
  clearDraft();
  resetTaskResults();
  resetDeliveries();
  for (const id of ["messages", "goals", "questions", "approvals", "conversations", "facepile"]) $(id).replaceChildren();
  $("identity").textContent = "本机用户";
  $("approval-section").hidden = true;
  $("budget-section").hidden = true;
  $("budget-requests").replaceChildren();
  $("subtitle").textContent = "";
  $("conversation-title").textContent = "团队空间";
  $("connection").textContent = "未连接";
  for (const id of ["chat", "observation", "results", "manage-members", "observe", "new-team", "add-agent", "nav"])
    $(id).hidden = true;
}
function showLogin() {
  state.session++;
  state.listRequest++;
  resetTeam();
  $("teams").replaceChildren();
  $("token").value = "";
  $("workspace").hidden = true;
  $("login").hidden = false;
}
async function loadTeams(preferred = state.team, preserve = false, excluded = null) {
  const request = ++state.listRequest;
  const teams = (await api("/v1/teams")).filter(team => team.team_id !== excluded);
  if (request !== state.listRequest) return;
  const select = $("teams");
  select.replaceChildren();
  for (const team of teams) select.append(new Option(team.name, team.team_id));
  select.disabled = !teams.length;
  $("welcome").hidden = !!teams.length;
  $("workspace").classList.toggle("no-team", !teams.length);
  if (!teams.length) {
    resetTeam();
    select.append(new Option("暂无团队", ""));
    $("connection").textContent = "已连接";
    $("new-team").hidden = false;
  } else {
    let saved = "";
    try { saved = sessionStorage.getItem("current-team"); } catch {}
    const chosen = [preferred, saved].find(id => teams.some(t => t.team_id === id)) || teams[0].team_id;
    select.value = chosen;
    await loadTeam(chosen, preserve);
  }
  if (request !== state.listRequest) return;
  $("login").hidden = true;
  const firstView = $("workspace").hidden;
  $("workspace").hidden = false;
  if (firstView && state.team && state.view === "chat") $("messages").scrollTop = $("messages").scrollHeight;
}
function retryTeam(generation, attempt) {
  clearTimeout(state.reconnect);
  $("connection").textContent = "连接中断，正在重连";
  state.reconnect = setTimeout(() => {
    if (generation === state.generation) loadTeam(state.team, true, attempt + 1);
  }, Math.min(1000 * 2 ** attempt, 15000));
}
function forgetMissingTeam(id) {
  resetTeam();
  $("composer").inert = true;
  return recoverMissingTeam(id, state.generation);
}
async function recoverMissingTeam(id, generation, attempt = 0) {
  if (generation !== state.generation) return;
  try {
    await loadTeams(null, false, id);
  } catch (error) {
    if (generation !== state.generation) return;
    $("connection").textContent = "团队列表加载失败，正在重连";
    clearTimeout(state.reconnect);
    state.reconnect = setTimeout(() => recoverMissingTeam(id, generation, attempt + 1),
      Math.min(1000 * 2 ** attempt, 15000));
  }
}
async function loadTeam(id, preserve = false, attempt = 0) {
  clearTimeout(state.reconnect);
  const same = preserve && id === state.team;
  if (!same) resetTeam();
  else {
    state.stream?.close();
    stopObservation();
    resetTaskResults();
    resetDeliveries(true);
  }
  setMenu(false);
  const generation = ++state.generation;
  state.team = id;
  state.sending = false;
  $("connection").textContent = "正在加载";
  $("composer").inert = true;
  try {
    const s = await api(teamPath() + "/snapshot");
    if (generation !== state.generation) return;
    if (state.actor && state.actor !== s.actor_id) return loadTeam(id);
    state.actor = s.actor_id;
    state.lead = s.lead_id;
    state.participants = s.participants;
    state.messages = s.messages;
    state.goals = s.goals;
    state.tasks = s.tasks || [];
    applyQuestions(s.questions || []);
    state.seq = state.messages.reduce((max, message) => Math.max(max, message.seq), 0);
    $("nav").hidden = false;
    $("identity").textContent = operator() ? "本机用户" : nameOf(state.actor);
    for (const control of ["new-team", "observe", "manage-members", "add-agent"]) $(control).hidden = !operator();
    try { sessionStorage.setItem("current-team", id); } catch {}
    restoreUnread();
    renderTaskResults();
    render();
    $("composer").inert = false;
    connect(s.cursor, generation, attempt);
    if (same) reconcileDrafts(generation);
    if (operator()) {
      refreshActivity();
      refreshApprovals(id, generation);
      refreshDeliveries(id, generation);
      if (state.view === "observe") openObservation();
    }
  } catch (e) {
    if (generation === state.generation) {
      if (e.status === 403 || e.status === 404) return forgetMissingTeam(id);
      if (!e.status || e.status >= 500 || e.status === 429) return retryTeam(generation, attempt);
      $("connection").textContent = "加载失败";
      notice(e.message);
    }
  }
}

function pendingForQuestion(pending, id) {
  return !!id && pending?.team === state.team && pending?.actor === state.actor &&
    pending.body?.reply_to === id;
}

function applyQuestions(questions) {
  state.questions = questions;
  const closed = id => questions.some(q => q.question_id === id && (q.closed_at || q.answer_message_id));
  if (closed(state.reply) && !pendingForQuestion(state.pending, state.reply)) {
    state.reply = null;
    if (state.pending !== state.inflightPending) state.pending = null;
  }
  for (const draft of state.drafts.values()) {
    if (closed(draft.reply) && !pendingForQuestion(draft.pending, draft.reply)) {
      draft.reply = null;
      if (draft.pending !== state.inflightPending) draft.pending = null;
    }
  }
}

async function refreshQuestions() {
  const generation = state.generation, team = state.team;
  const request = state.questionFetch = (state.questionFetch || 0) + 1;
  try {
    const snapshot = await api(`/v1/teams/${encodeURIComponent(team)}/snapshot`);
    if (generation !== state.generation || team !== state.team || request !== state.questionFetch) return;
    const current = new Map(state.questions.map(q => [q.question_id, q]));
    for (const incoming of snapshot.questions || []) {
      const old = current.get(incoming.question_id);
      current.set(incoming.question_id, old ? {...old, ...incoming,
        closed_at: old.closed_at || incoming.closed_at,
        answer_message_id: old.answer_message_id || incoming.answer_message_id} : incoming);
    }
    state.questionsDirty = false;
    applyQuestions([...current.values()]);
    render();
  } catch (_) {
    if (generation === state.generation && team === state.team && request === state.questionFetch) {
      state.questionsDirty = true;
    }
  }
}

async function refreshActivity() {
  if (!operator() || !state.team) return false;
  const generation = state.generation, request = ++state.activityFetch;
  try {
    const data = await api(teamPath() + "/activity");
    if (generation !== state.generation || request !== state.activityFetch) return false;
    if (state.questionsDirty) {
      state.questionsDirty = false;
      refreshQuestions();
    }
    const assignmentsChanged = JSON.stringify(state.assignments) !== JSON.stringify(data.assignments);
    const previousWorkflow = state.workflow || {};
    const nextWorkflow = data.workflow || {};
    const workflowChanged = JSON.stringify(previousWorkflow) !== JSON.stringify(nextWorkflow);
    const workflowStructureChanged =
      JSON.stringify(workflowStructureSnapshot(previousWorkflow)) !==
      JSON.stringify(workflowStructureSnapshot(nextWorkflow));
    const promotionChanged = JSON.stringify([state.promotable, state.promotions]) !== JSON.stringify([data.promotable || [], data.promotions || {}]);
    const rosterChanged = data.version !== state.activityVersion;
    const statusChanged = JSON.stringify(agents()) !== JSON.stringify(data.members);
    const previousBudgetRequests = state.budgetRequests || [];
    const nextBudgetRequests = safeBudgetRequests(data.budget_requests);
    const budgetChanged = JSON.stringify(previousBudgetRequests) !== JSON.stringify(nextBudgetRequests);
    state.participants = [{id: "local-operator", name: "用户"}, ...data.members];
    state.activityVersion = data.version;
    state.assignments = data.assignments || {};
    state.promotable = data.promotable || [];
    state.promotions = data.promotions || {};
    state.workflow = nextWorkflow;
    state.budgetRequests = nextBudgetRequests;
    const budgetReconciled = reconcileBudgetState();
    if (JSON.stringify(state.environmentRequests) !== JSON.stringify(data.environment_requests || [])) {
      state.environmentRequests = data.environment_requests || [];
      renderAttention();
    }
    if (budgetChanged) {
      renderBudgetRequests();
      renderAttention();
    } else if (budgetReconciled) {
      renderBudgetRequests();
    }
    // A waiting question can stay first in the goal summary while a different role streams.
    // Check visible task labels on the existing poll, even if the summary has not changed.
    const activeTask = state.deliveryTasks.some(task => task.goal_status === "active" &&
      ["running", "reviewing"].includes(task.execution?.status));
    if (workflowStructureChanged || statusChanged ||
        (!state.executionRefresh && (workflowChanged || activeTask))) state.executionDirty = true;
    if (state.deliveryLoad === "retry") refreshDeliveries(state.team, generation);
    else if (!state.deliveryLoad && state.executionDirty) refreshExecutionLabels();
    if (rosterChanged || statusChanged) {
      renderNavigation();
      if (state.view === "observe") renderObservation();
    }
    if (assignmentsChanged || rosterChanged || promotionChanged || workflowStructureChanged || budgetChanged) {
      renderMessages();
      renderGoals();
    } else if (workflowChanged) {
      syncWorkflowRuntimeViews();
    }
    return true;
  } catch (err) {
    if (generation !== state.generation || request !== state.activityFetch) return false;
    if (err.status === 403 || err.status === 404) {
      forgetMissingTeam(state.team);
      return false;
    }
    notice(err.message);
    return false;
  }
}

function navigate(view) {
  if (view === "observe" && !operator()) return;
  if (state.view === "observe" && view !== "observe") stopObservation();
  state.view = view;
  setMenu(false);
  render();
  if (view === "observe") openObservation();
  if (view === "results" && operator()) {
    refreshDeliveries(state.team, state.generation);
    refreshApprovals(state.team, state.generation);
  }
}
function render() {
  renderNavigation();
  renderComposer();
  renderMessages();
  renderGoals();
  renderQuestions();
  renderBudgetRequests();
  renderAttention();
}

function connect(cursor, generation, attempt = 0) {
  const stream = new EventSource(
    `/v1/teams/${encodeURIComponent(state.team)}/events?after=${encodeURIComponent(cursor ?? "")}`,
  );
  state.stream = stream;
  stream.onopen = () => {
    attempt = 0;
    if (generation === state.generation)
      $("connection").textContent = "实时连接";
  };
  stream.onerror = () => {
    if (generation !== state.generation) return;
    // A non-200 response permanently closes EventSource. For transient network
    // errors the browser keeps the stream alive and sends Last-Event-ID itself.
    if (stream.readyState === EventSource.CLOSED) retryTeam(generation, attempt);
    else $("connection").textContent = "连接中断，正在重连";
  };
  for (const type of ["message.created", "goal.registered", "question.closed"])
    stream.addEventListener(type, (event) => {
      if (generation !== state.generation) return;
      try {
        const data = JSON.parse(event.data);
        if (type === "message.created" && data.message?.kind === "approval" && state.actor === "local-operator")
          refreshApprovals(state.team, generation);
        if (Number(data.seq) <= state.seq) return;
        state.seq = Number(data.seq);
        if (
          type === "message.created" &&
          !state.messages.some((m) => m.id === data.message.id)
        ) {
          state.messages.push(data.message);
          countUnread(data.message);
          if (data.message.kind === "assignment") refreshActivity();
        }
        if (data.question) {
          const questions = new Map(state.questions.map(q => [q.question_id, q]));
          questions.set(data.question.question_id, data.question);
          applyQuestions([...questions.values()]);
        }
        if (
          type === "goal.registered" &&
          !state.goals.some((g) => g.id === data.goal.id)
        ) {
          state.goals.push(data.goal);
          if (state.view === "observe") renderObservation();
        }
        render();
      } catch (_) {
        notice("无法读取实时事件，请刷新工作台");
      }
    });
  for (const type of ["goal.completed", "goal.failed", "goal.cancelled", "goal.timed_out"]) {
    stream.addEventListener(type, (event) => {
      if (generation !== state.generation) return;
      try {
        const data = JSON.parse(event.data);
        updateGoal(data.goal);
        if (state.questions.some(q => !q.closed_at && !q.answer_message_id)) refreshQuestions();
        refreshActivity();
        for (const status of data.supplement_statuses || []) {
          const existing = state.messages.find(m => m.id === status.id);
          if (existing) existing.active_input = status.active_input;
        }
        render();
      } catch (_) { notice("无法更新目标状态，请刷新工作台"); }
    });
  }
  for (const type of ["goal.activated", "goal.acceptance_updated", "goal.preview_published",
                      "goal.planned", "goal.plan_attention"]) {
    stream.addEventListener(type, (event) => {
      if (generation !== state.generation) return;
      try { updateGoal(JSON.parse(event.data).goal); render(); }
      catch (_) { notice("无法更新目标状态，请刷新工作台"); }
    });
  }
  stream.addEventListener("supplement.status", (event) => {
    if (generation !== state.generation) return;
    try {
      const incoming = JSON.parse(event.data).message;
      const existing = state.messages.find(m => m.id === incoming.id);
      if (existing) { existing.active_input = incoming.active_input; render(); }
    } catch (_) { notice("无法更新补充状态，请刷新工作台"); }
  });
  stream.addEventListener("stream.reset", () => {
    if (generation === state.generation) loadTeam(state.team, true, 1);
  });
  for (const type of ["delivery.requested", "delivery.started", "delivery.finished", "delivery.updated",
    "goal.completed", "goal.failed", "goal.cancelled", "goal.timed_out"]) {
    stream.addEventListener(type, () => {
      if (generation === state.generation && state.actor === "local-operator") refreshDeliveries(state.team, generation);
    });
  }
  for (const type of ["task.assigned", "task.updated", "task.submitted", "task.approved", "task.returned", "task.needs_recheck"]) {
    stream.addEventListener(type, (event) => {
      if (generation !== state.generation) return;
      if (state.actor === "local-operator") refreshDeliveries(state.team, generation);
      try {
        const { task } = JSON.parse(event.data);
        if (!task) return;
        const index = state.tasks.findIndex((item) => item.id === task.id);
        if (index < 0) state.tasks.push(task);
        else state.tasks[index] = task;
        const open = state.openTask;
        renderTaskResults();
        if (open) openTaskResult(open);
      } catch (_) {
        notice("无法读取任务更新，请刷新工作台");
      }
    });
  }
}

function updateGoal(goal) {
  if (!goal) return;
  const index = state.goals.findIndex((item) => item.id === goal.id);
  if (index < 0) state.goals.push(goal);
  else state.goals[index] = goal;
}

function messageSummary(id) {
  const message = state.messages.find((m) => m.id === id);
  return message ? message.text.slice(0, 120) : `消息 ${id}`;
}
function formatTime(value) {
  if (!value) return "";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function start() {
  // All tabs share an HttpOnly session cookie. Never broadcast credentials or chat data.
  const sessions = typeof BroadcastChannel === "function" ? new BroadcastChannel("workbench-session") : null;
  if (sessions) sessions.onmessage = event => {
    showLogin();
    notice("");
    if (event.data === "login") loadTeams().catch(e => notice(e.message));
  };
  $("login-form").onsubmit = async event => {
    event.preventDefault();
    try {
      await post("/v1/auth/login", {token: $("token").value});
      state.session++;
      sessions?.postMessage("login");
      $("token").value = "";
      notice("");
      await loadTeams();
    } catch (err) { notice(err.message); }
  };
  $("logout").onclick = async () => {
    try {
      await api("/v1/auth/session", {method: "DELETE"});
      sessions?.postMessage("logout");
      showLogin();
      notice("");
    } catch (err) { notice(err.message); }
  };
  $("teams").onchange = event => { state.listRequest++; loadTeam(event.target.value); };
  $("refresh").onclick = () => loadTeams(state.team, true).catch(e => notice(e.message));
  $("menu").onclick = () => setMenu(true);
  $("scrim").onclick = () => setMenu(false);
  $("group").onclick = () => openConversation(null);
  $("tasks-tab").onclick = $("inbox").onclick = () => navigate("results");
  $("observe").onclick = () => navigate("observe");
  $("delivery-refresh").onclick = () => refreshDeliveries(state.team, state.generation);
  document.addEventListener("keydown", e => { if (e.key === "Escape") setMenu(false); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshActivity();
      if (state.view === "chat") markRead(state.peer);
    }
  });
  bindChat();
  bindTeamEditor();
  bindObservation();
  setInterval(() => { if (!document.hidden) refreshActivity(); }, 5000);
  loadTeams().catch(e => {
    if (e.stale) return;
    if ($("workspace").hidden) showLogin();
    notice(e.message);
  });
}

document.addEventListener("DOMContentLoaded", start);
