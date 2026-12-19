"use strict";

const peerOf = m => !m.recipient_id ? null : m.sender_id === state.actor ? m.recipient_id : m.sender_id;
const readKey = peer => `read:${state.team}:${state.actor}:${peer || "group"}`;
const typing = { start: -1, index: 0, members: [] };
let displayedThread, lastMessage;
function taskSuggestion(text) {
  const chineseAction = "(?:开发|创建|制作|实现|完成|设计|构建|编写|搭建|交付|撰写|整理|测试|验证)(?!进度|状态|情况|过程)";
  const chinese = new RegExp(
    "(?:^|[。！？\\n]\\s*)(?:请(?:你们?|团队|大家)?|麻烦(?:你们?|团队)?|帮我)?\\s*(?:先|尽快|共同|协作)?\\s*" +
    chineseAction + "|(?:帮我|需要|希望|任务是|目标是).{0,20}" + chineseAction, "u");
  const action = "(?:develop|build|create|implement|design|write|produce|deliver|complete|construct|draft|prepare|test|verify)";
  const english = new RegExp(
    "(?:^|[.!?\\n]\\s*)" + action + "\\b" +
    "|\\b(?:please|kindly)\\s+(?:help\\s+(?:me\\s+)?(?:to\\s+)?)?" + action + "\\b" +
    "|\\b(?:we|i|you|your team|the team)\\s+(?:need(?:s)?|want(?:s)?|would like|should|must)\\s+" +
    "(?:(?:you|your team|the team)\\s+)?(?:to\\s+)?" + action + "\\b" +
    "|\\b(?:your|the)\\s+(?:task|goal|assignment)\\s+is\\s+to\\s+" + action + "\\b" +
    "|\\b(?:can|could|would|will)\\s+you\\s+(?:please\\s+)?" + action + "\\b", "i");
  return chinese.test(text) || english.test(text.trim());
}
const canAssign = () => operator() && (!state.peer || state.peer === state.lead);

function markRead(peer) {
  if (!state.team || document.hidden) return;
  const changed = state.unread.delete(peer);
  try { localStorage.setItem(readKey(peer), String(state.seq)); } catch {}
  if (changed) renderNavigation();
}
function countUnread(message) {
  const peer = peerOf(message);
  if (state.view === "chat" && peer === state.peer && !document.hidden) {
    markRead(peer);
    return;
  }
  if (message.sender_id !== state.actor)
    state.unread.set(peer, (state.unread.get(peer) || 0) + 1);
}
function restoreUnread() {
  state.unread.clear();
  const reads = new Map();
  for (const m of state.messages) {
    const peer = peerOf(m);
    if (m.sender_id === state.actor || (state.view === "chat" && peer === state.peer && !document.hidden)) continue;
    if (!reads.has(peer)) {
      let seen = 0;
      try { seen = Number(localStorage.getItem(readKey(peer))); } catch {}
      reads.set(peer, seen);
    }
    if (m.seq > reads.get(peer)) state.unread.set(peer, (state.unread.get(peer) || 0) + 1);
  }
  if (state.view === "chat") markRead(state.peer);
}

function renderNavigation() {
  const chat = state.view === "chat", peer = state.participants.find(p => p.id === state.peer);
  const group = chat && !peer;
  $("chat").hidden = !chat;
  $("observation").hidden = state.view !== "observe";
  $("results").hidden = state.view !== "results";
  for (const [id, active] of [["group", group], ["observe", state.view === "observe"], ["tasks-tab", state.view === "results"]])
    $(id).setAttribute("aria-current", active ? "page" : "false");
  const badge = $("group").querySelector(".unread");
  badge?.remove();
  if (state.unread.get(null)) $("group").append(element("span", state.unread.get(null), "unread"));
  const contacts = peers();
  $("member-title").textContent = `${operator() ? "团队成员" : "私聊"} · ${contacts.length}`;
  $("conversations").replaceChildren();
  for (const p of contacts) {
    const button = simpleButton(null, "contact", () => openConversation(p.id));
    button.setAttribute("aria-current", chat && peer === p ? "page" : "false");
    const face = avatar(p.id);
    if (p.status) face.append(element("span", null, "status " + p.status));
    button.title = [p.name, p.role_id, statusLabel[p.status]].filter(Boolean).join(" · ");
    button.append(face, element("span", p.name, "contact-name"));
    if (p.id === state.lead) button.append(element("span", "Lead", "lead"));
    if (state.unread.get(p.id)) button.append(element("span", state.unread.get(p.id), "unread"));
    $("conversations").append(button);
  }
  let title = "团队群聊", subtitle = `${agents().length} 位 Agent · ${nameOf(state.lead)} 协调`;
  if (state.view === "observe") {
    title = "Agent 协作";
    subtitle = "正式成员之间的对话与协作事件";
  } else if (state.view === "results") {
    title = "任务与成果";
    subtitle = "跟踪交付进展，处理团队请求";
  } else if (peer) {
    title = peer.name;
    subtitle = ["私聊", peer.role_id, peer.id === state.lead ? "Lead" : "", statusLabel[peer.status]].filter(Boolean).join(" · ");
  }
  $("conversation-title").textContent = title;
  $("subtitle").textContent = subtitle;
  $("facepile").replaceChildren();
  const faces = peer && chat ? [peer] : agents();
  for (const p of faces.slice(0, 4)) $("facepile").append(avatar(p.id));
  if (faces.length > 4) $("facepile").append(element("span", "+" + (faces.length - 4), "avatar more"));
}

function closeMentions() {
  typing.start = -1;
  typing.index = 0;
  typing.members = [];
  $("mention-menu").replaceChildren();
  $("mention-menu").hidden = true;
}
function clearDraft() {
  $("text").value = "";
  $("text").style.height = "";
  $("kind").value = "chat";
  $("steer-active").checked = false;
  $("task-file").value = "";
  $("reply").replaceChildren();
  $("mention-tags").replaceChildren();
  closeMentions();
  state.mentions = [];
  state.reply = null;
  state.pending = null;
}
function draft() {
  return {text: $("text").value, kind: $("kind").value, mentions: state.mentions,
    reply: state.reply, steer: $("steer-active").checked, pending: state.pending};
}
function draftSnapshot() {
  return {text: $("text").value, kind: $("kind").value, mentions: [...state.mentions],
    reply: state.reply, steer: $("steer-active").checked};
}
function sameDraft(left, right) {
  return !!left && !!right && left.text === right.text && left.kind === right.kind &&
    left.reply === right.reply && !!left.steer === !!right.steer &&
    JSON.stringify(left.mentions || []) === JSON.stringify(right.mentions || []);
}
function messageBody(text, current, peer) {
  return {text, kind: current.kind, mentions: [...current.mentions],
    ...(current.steer ? {steer_active: true} : {}),
    ...(peer ? {recipient_id: peer} : {}),
    ...(current.reply ? {reply_to: current.reply} : {})};
}
function clearConfirmedDraft(pending) {
  // A same-team reconnect replaces the view, but not this exact request.
  const {team, actor, peer, session} = pending;
  if (state.session !== session || state.team !== team || state.actor !== actor) return false;
  if (state.peer === peer) {
    if (state.pending !== pending) return false;
    if (pending.draft && sameDraft(draftSnapshot(), pending.draft)) clearDraft();
    else state.pending = null;
    return true;
  }
  const saved = state.drafts.get(peer);
  if (!saved || saved.pending !== pending) return false;
  if (pending.draft && sameDraft(saved, pending.draft)) state.drafts.delete(peer);
  else saved.pending = null;
  return true;
}
async function checkMessageReceipt(generation, pending) {
  if (!pending?.body || pending.team !== state.team || pending.actor !== state.actor ||
      generation !== state.generation) return false;
  try {
    // A read-only lookup never posts a second message or creates new work.
    const result = await api(`/v1/teams/${encodeURIComponent(pending.team)}/messages/receipt`, {
      method: "POST", body: JSON.stringify({...pending.body, request_id: pending.request_id}),
      ...(typeof AbortSignal !== "undefined" && AbortSignal.timeout ? {signal: AbortSignal.timeout(5000)} : {}),
    });
    if (!result?.message_id || state.session !== pending.session ||
        pending.team !== state.team || pending.actor !== state.actor) return false;
    if (clearConfirmedDraft(pending) && state.peer === pending.peer) renderComposer();
    return true;
  } catch {
    return false;
  }
}
function reconcileDrafts(generation) {
  const candidates = new Set([state.pending, ...Array.from(state.drafts.values(), d => d.pending)]);
  for (const pending of candidates) {
    if (pending?.body) void checkMessageReceipt(generation, pending);
  }
}
function openConversation(peer) {
  if (state.peer !== peer) {
    state.drafts.set(state.peer, draft());
    clearDraft();
    state.peer = peer;
    const saved = state.drafts.get(peer);
    state.drafts.delete(peer);
    if (saved) {
      $("text").value = saved.text;
      $("kind").value = saved.kind;
      $("steer-active").checked = saved.steer;
      Object.assign(state, {mentions: saved.mentions, reply: saved.reply, pending: saved.pending});
    }
  }
  navigate("chat");
  markRead(peer);
  resizeText();
  $("text").focus();
}
function setReply(message, supplement = false) {
  state.reply = message.id;
  $("kind").value = supplement ? "supplement" : "chat";
  if (message.kind === "question") state.mentions = [];
  closeMentions();
  renderComposer();
  $("text").focus();
}
function draftStatusRequest(message) {
  openConversation(state.lead);
  if ($("text").value || state.reply || state.pending || state.mentions.length) {
    notice("已保留你和负责人的私聊草稿。请先处理草稿，再询问进度。");
    return;
  }
  state.reply = message.id;
  $("kind").value = "nudge";
  $("text").value = "请告诉我这项任务的当前进度、遇到的问题和下一步安排。";
  renderComposer();
  resizeText();
}
function renderComposer() {
  const kind = $("kind").value;
  const assignment = kind === "assignment", supplement = kind === "supplement";
  const nudge = kind === "nudge";
  const target = state.messages.find(m => m.id === state.reply);
  const answer = target?.kind === "question";
  $("reply").hidden = !target;
  $("reply").replaceChildren();
  if (target) {
    $("reply").append(element("span", `${nudge ? "询问进度" : supplement ? "补充要求" : answer ? "答复" : "引用"} · ${messageSummary(target.id)}`),
      simpleButton("取消", "subtle", () => {
        state.reply = null;
        $("kind").value = "chat";
        renderComposer();
      }));
  }
  $("assign").hidden = !canAssign() || !!target;
  $("assign").setAttribute("aria-pressed", String(assignment));
  $("kind-choice").hidden = assignment || supplement || answer || nudge;
  $("import-task").hidden = !canAssign() || !!target;
  $("mention").hidden = state.peer === "local-operator" || answer || nudge;
  $("steer-option").hidden = !supplement || !!state.peer;
  if ($("steer-option").hidden) $("steer-active").checked = false;
  $("text").placeholder = assignment ? "描述目标、交付物和验收要求，或导入任务文件…" :
    supplement ? "补充这项任务的要求…" : state.peer ? `发送给 ${nameOf(state.peer)} 的私信…` : "发送消息，输入 @ 点名成员";
  $("mention-tags").replaceChildren();
  $("mention-tags").hidden = !state.mentions.length;
  for (const id of state.mentions) {
    const tag = simpleButton("@" + nameOf(id), "tag", () => {
      state.mentions = state.mentions.filter(member => id !== member);
      renderComposer();
    });
    tag.append(icon("close"));
    tag.title = "取消点名";
    $("mention-tags").append(tag);
  }
  $("send").querySelector("span").textContent = assignment ? "下达任务" : supplement ? "发送补充" : "发送";
  $("send").disabled = state.sending;
  let route = "团队可见";
  if (state.peer) route = operator() || state.peer === "local-operator" ? "仅双方可见" : "成员私聊 · 操作者可开启旁观";
  if (answer) route = `答复 ${nameOf(target.sender_id)}`;
  else if (assignment && state.mentions.length && !state.mentions.includes(state.lead))
    route = "团队可见 · Lead 自动登记，点名成员同步接收";
  else if (state.mentions.length) route += state.peer ? " · 提醒对方处理" : ` · 点名 ${state.mentions.length} 位成员`;
  else if (kind === "progress") route += " · 仅同步进展";
  else if (!state.peer && operator()) route += ` · 默认由 ${nameOf(state.lead)} 接收`;
  if (!state.peer && operator() && !target && kind === "chat" && taskSuggestion($("text").value))
    route += " · 需要团队执行？点击“下达任务”切换";
  $("route").textContent = route;
  $("route").title = route;
}

function assignmentStatus(message) {
  const goal = state.goals.find(g => g.source_message_id === message.id);
  const work = state.workflow?.[message.id];
  if (!goalEnded(goal) && budgetForSource(message.id)) return BUDGET_WAIT_LABEL;
  if (work && !goalEnded(goal) && runLabels[work.status]) return runLabels[work.status];
  if (goal) return goalLabel[goal.status] || goal.status;
  const label = {pending: "待处理", running: "处理中", blocked: "等待答复", waiting_approval: "等待审批",
    cancelled: "已取消", registration_failed: "登记失败", failed: "执行失败", delivered: "已投递"};
  return label[state.assignments[message.id]] || "已发送";
}

function timeTag(value) {
  const time = element("time");
  if (!value) return time;
  const date = new Date(value);
  time.dateTime = value;
  time.title = formatTime(value);
  time.textContent = date.toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false});
  return time;
}
function dateDivider(value) {
  const date = new Date(value);
  const today = date.toDateString() === new Date().toDateString();
  return element("div", today ? "今天" : date.toLocaleDateString("zh-CN"), "day");
}
function renderMessage(m) {
  const mine = m.sender_id === state.actor, assignment = m.kind === "assignment";
  const handoff = !m.recipient_id && m.kind === "progress" &&
    ["task.assigned", "task.updated", "task.ready"].includes(m.notice_kind);
  const item = element("article", null, "message" + (mine ? " self" : "") + (handoff ? " formal-notice" : ""));
  const body = element("div", null, "message-body"), meta = element("div", null, "meta");
  meta.append(element("strong", mine ? "我" : nameOf(m.sender_id)));
  if (m.sender_id === state.lead) meta.append(element("span", "Lead", "lead"));
  const label = {progress: "进展", question: "提问", supplement: "任务补充", correction: "更正", approval: "审批", nudge: "询问进度"};
  if (label[m.kind]) meta.append(element("span", label[m.kind], "kind"));
  meta.append(timeTag(m.created_at));
  const bubble = element("div", null, assignment ? "bubble assignment" : "bubble");
  if (assignment) {
    const heading = element("div", null, "assignment-title");
    heading.append(icon("task"), element("strong", "任务布置"), element("span", assignmentStatus(m), "pill"));
    bubble.append(heading);
  }
  if (m.reply_to) bubble.append(element("div", messageSummary(m.reply_to), "quote"));
  if (m.mentions?.length) bubble.append(element("div", m.mentions.map(id => "@" + nameOf(id)).join(" "), "mention"));
  const oldNotice = m.kind === "progress" && m.recipient_id === "local-operator" && m.sender_id !== "local-operator" &&
    /^平台执行通知：正式(?:任务|审查)未能完成（(?:缺少 review_result 正式决定|已用尽本回合的步骤预算|模型请求重试已耗尽)）。已保存检查点。请协调操作者续跑，或按现有委托流程调整安排。 续跑接口：POST \/v1\/sessions\/[^/\s]+\/turns\/[^/\s]+\/retry$/.test(m.text);
  bubble.append(element("p", oldNotice ? "历史运行记录：任务曾中断，检查点已保存。请查看任务的当前运行状态。" : m.text));
  const goal = assignment && state.goals.find(g => g.source_message_id === m.id);
  if (assignment) {
    appendRunStatus(bubble, m.id, goal);
    if (!m.recipient_id) appendGroupResults(bubble, goal);
  } else if (operator() && mine && state.promotions?.[m.id]) {
    bubble.append(element("small", "已转为任务", "promoted"));
  }
  const controls = element("div", null, "message-actions");
  if (m.active_input?.length) {
    const statuses = {applied: "已应用", fallback: "已普通投递", cancelled: "已取消", queued: "已排队"};
    bubble.append(element("small", m.active_input.map(x => `${nameOf(x.member_id)} · ${statuses[x.status] || x.status}`).join("、")));
  }
  const question = state.questions.find(q => q.question_id === m.id);
  if (m.kind !== "question" || (operator() && question && !question.answer_message_id && !question.closed_at))
    controls.append(simpleButton(m.kind === "question" ? "答复" : "引用", "subtle", () => setReply(m)));
  if (operator() && mine && !m.recipient_id && !m.reply_to && m.kind === "chat" &&
      (state.promotable || []).includes(m.id) && !(state.promotions || {})[m.id]) {
    const promote = simpleButton("转为任务", "subtle", () => promoteMessage(m.id, promote));
    controls.append(promote);
  }
  if (assignment && operator() && mine) {
    const goal = state.goals.find(g => g.source_message_id === m.id);
    if (goal ? ["active", "queued"].includes(goal.status) : !assignmentEnded(m.id))
      controls.append(simpleButton("补充要求", "subtle", () => setReply(m, true)));
    if (goal) controls.append(simpleButton("查看进展", "subtle", () => navigate("results")));
    if (goal?.status === "active") controls.append(simpleButton("询问进度", "subtle", () => draftStatusRequest(m)));
  }
  if (assignment && state.actor === state.lead && !assignmentEnded(m.id)
      && !state.goals.some(g => g.source_message_id === m.id)) {
    const register = simpleButton("登记目标", "subtle", () => registerGoal(m.id, register));
    controls.append(register);
  }
  body.append(meta, bubble, controls);
  item.append(avatar(m.sender_id), body);
  return item;
}
function repeatedProgress(m) {
  // Do not group task notices, private updates or requests for action.
  return m.kind === "progress" && m.reply_to && !m.notice_kind && !m.recipient_id && !m.mentions?.length;
}

function renderMessages() {
  if (state.view !== "chat") return;
  const list = $("messages");
  const thread = [state.team, state.actor, state.peer].join(":");
  const atBottom = list.scrollHeight - list.clientHeight - list.scrollTop < 72;
  const previous = list.scrollTop;
  const visible = state.messages.filter(m => peerOf(m) === state.peer);
  const writer = timelineWriter(list);
  if (!visible.length) {
    list.replaceChildren();
    const empty = element("div", null, "chat-empty");
    const image = element("img", null, "illustration");
    image.src = "/static/team.svg";
    image.alt = "";
    empty.append(state.peer ? avatar(state.peer) : image,
      element("h2", state.peer ? nameOf(state.peer) : "团队已就绪"),
      element("p", state.peer ? "在这里进行一对一交流。" : operator() ?
        "发一条消息，或点击下方“下达任务”开始协作。" : "给团队发送第一条消息。"));
    list.append(empty);
  }
  let day;
  const roster = state.participants.map(p => p.id).join("/");
  for (let i = 0; i < visible.length; i++) {
    const m = visible[i], next = new Date(m.created_at).toDateString();
    if (day !== next) writer.row(next, () => dateDivider(m.created_at));
    day = next;
    if (repeatedProgress(m)) {
      let end = i + 1;
      while (end < visible.length) {
        const n = visible[end];
        if (!repeatedProgress(n) || n.reply_to !== m.reply_to ||
            n.sender_id !== m.sender_id || n.text !== m.text ||
            new Date(n.created_at).toDateString() !== day) break;
        end++;
      }
      if (end - i > 1) {
        const group = visible.slice(i, end);
        writer.row(`${roster}:notices:${m.id}:${group.at(-1).id}`, () => {
          const details = element("details", null, "progress-group");
          details.append(element("summary", `${nameOf(m.sender_id)} · ${group.length} 条进展 · ${m.text.slice(0, 72)}`));
          for (const entry of group) details.append(renderMessage(entry));
          return details;
        });
        i = end - 1;
        continue;
      }
    }
    const status = m.kind === "assignment" ? assignmentStatus(m) :
      m.kind === "question" ? JSON.stringify(state.questions.find(q => q.question_id === m.id)) :
      JSON.stringify(m.active_input);
    writer.row(`${roster}:${m.id}:${status}:${(state.promotable || []).includes(m.id)}:${(state.promotions || {})[m.id] || ""}:${budgetKeyForSource(m.id)}:${JSON.stringify((state.workflow || {})[m.id])}:${JSON.stringify(state.goals.find(g => g.source_message_id === m.id)?.terminal)}`, () => renderMessage(m));
  }
  if (visible.length) writer.finish();
  const latest = visible.at(-1);
  const sent = latest && latest.id !== lastMessage && latest.sender_id === state.actor;
  list.scrollTop = atBottom || sent || thread !== displayedThread ? list.scrollHeight : previous;
  displayedThread = thread;
  lastMessage = latest?.id;
}

async function promoteMessage(id, button) {
  if (button.disabled) return;
  const generation = state.generation, team = state.team;
  button.disabled = true;
  try {
    const result = await api(`/v1/teams/${encodeURIComponent(team)}/messages/${encodeURIComponent(id)}/promote`, {method: "POST"});
    if (generation !== state.generation || team !== state.team) return;
    state.promotions[id] = result.message_id;
    renderMessages();
    refreshActivity();
    notice("已转为任务，原消息与问答仍然保留");
  } catch (e) {
    if (generation === state.generation && team === state.team) notice(`${e.message}，可再次尝试`);
  } finally { button.disabled = false; }
}

async function registerGoal(id, button) {
  button.disabled = true;
  try {
    await api(`/v1/teams/${encodeURIComponent(state.team)}/goals`, {
      method: "POST",
      body: JSON.stringify({ request_id: key(), source_message_id: id }),
    });
    notice("目标登记请求已提交，等待实时更新");
  } catch (e) {
    notice(e.message);
  } finally {
    button.disabled = false;
  }
}

async function readFileText(file, extensions, max) {
  if (!extensions.some(ext => file.name.toLowerCase().endsWith(ext))) throw Error("仅支持 " + extensions.join("、") + " 文件");
  if (file.size > max * 4 + 3) throw Error(`文件内容不能超过 ${max} 字。`);
  let text;
  try { text = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer()); }
  catch { throw Error("无法读取文件，请确认内容为 UTF-8 文本。"); }
  if (!text.trim() || text.includes("\0")) throw Error("请选择非空的纯文本文件。");
  if (Array.from(text).length > max) throw Error(`文件内容不能超过 ${max} 字。`);
  return text;
}

function resizeText() {
  const text = $("text");
  text.style.height = "auto";
  text.style.height = Math.min(text.scrollHeight + 2, 200) + "px";
}
function mentionMenu(start = -1, query = "") {
  if ($("mention").hidden) return;
  const members = agents().filter(m => m.id !== state.actor && !state.mentions.includes(m.id)
    && (!state.peer || m.id === state.peer)
    && `${m.name} ${m.role_id || ""}`.toLowerCase().includes(query.toLowerCase()));
  closeMentions();
  if (!members.length) {
    if (start < 0) notice("没有其他可点名的成员");
    return;
  }
  typing.start = start;
  typing.members = members;
  $("mention-menu").hidden = false;
  for (const member of members) {
    const row = simpleButton(null, "suggestion", () => chooseMention(member));
    row.append(avatar(member.id), element("span", member.name), element("small", member.role_id || ""));
    $("mention-menu").append(row);
  }
  highlightMention(0);
}
function highlightMention(delta) {
  const count = typing.members.length;
  typing.index = (typing.index + count + delta) % count;
  const options = $("mention-menu").children;
  for (let i = 0; i < options.length; i++) options[i].classList.toggle("selected", i === typing.index);
  options[typing.index].scrollIntoView({block: "nearest"});
}
function chooseMention(member) {
  const input = $("text");
  if (typing.start >= 0) input.setRangeText("", typing.start, input.selectionStart, "end");
  if (!state.mentions.includes(member.id)) state.mentions.push(member.id);
  closeMentions();
  renderComposer();
  input.focus();
}
async function sendMessage(event) {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text || !state.team || state.sending) return;
  if (Array.from(text).length > 12000) return notice("消息不能超过 12000 字，请分段发送。");
  const team = state.team, actor = state.actor, peer = state.peer, generation = state.generation;
  const current = draftSnapshot(), body = messageBody(text, current, peer);
  const signature = JSON.stringify(body);
  const retrying = !!(state.pending?.request_id && state.pending.body &&
    state.pending.team === team && state.pending.actor === actor && state.pending.peer === peer &&
    state.pending.signature === signature);
  if (!retrying && state.questions.some(q => q.question_id === state.reply && (q.answer_message_id || q.closed_at)))
    return notice("这个问题已结束，请取消引用后发送其他消息。");
  closeMentions();
  if (!retrying) state.pending = {team, actor, peer, session: state.session, draft: current, signature,
    body: {...body, mentions: [...body.mentions]}, request_id: key()};
  const pending = state.pending;
  const requestBody = retrying ? pending.body : body;
  state.inflightPending = pending;
  state.sending = true;
  $("composer").inert = true;
  $("send").disabled = true;
  try {
    const sent = await post(`/v1/teams/${encodeURIComponent(team)}/messages`,
      {...requestBody, request_id: pending.request_id});
    const matched = clearConfirmedDraft(pending);
    if (state.session !== pending.session || state.generation !== generation ||
        state.team !== team || state.actor !== actor) {
      if (matched && peer === state.peer) renderComposer();
      return;
    }
    const existing = state.messages.find(m => m.id === sent.message_id);
    if (existing && sent.active_input && !existing.active_input?.length) {
      existing.active_input = sent.active_input;
      renderMessages();
    }
    notice("");
    if (requestBody.kind === "assignment") refreshActivity();
  } catch (err) {
    if (state.generation !== generation || state.team !== team || state.actor !== actor || err.stale) return;
    if (!err.status || err.status >= 500 || err.status === 408) {
      const received = await checkMessageReceipt(generation, pending);
      if (state.generation === generation && state.team === team && state.actor === actor)
        notice(received ? "" : "暂时无法确认消息是否送达。已保留草稿，再次发送相同内容不会重复投递。");
    } else {
      notice(err.message);
    }
  } finally {
    if (state.inflightPending === pending) state.inflightPending = null;
    if (state.generation === generation && state.team === team && state.actor === actor) {
      state.sending = false;
      $("composer").inert = false;
      renderComposer();
      if (state.view === "chat") $("text").focus();
    }
  }
}
function bindChat() {
  const text = $("text");
  $("composer").onsubmit = sendMessage;
  $("kind").onchange = renderComposer;
  $("assign").onclick = () => {
    $("kind").value = $("kind").value === "assignment" ? "chat" : "assignment";
    renderComposer();
    text.focus();
  };
  $("import-task").onclick = () => $("task-file").click();
  $("task-file").onchange = async e => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file || !canAssign() || state.reply) return;
    const {generation, peer} = state;
    try {
      const task = await readFileText(file, [".md", ".txt"], 12000);
      if (generation !== state.generation || peer !== state.peer || state.view !== "chat" || state.reply) return;
      if (text.value.trim() && !confirm("用导入的任务覆盖当前草稿？")) return;
      text.value = task;
      $("kind").value = "assignment";
      closeMentions();
      renderComposer();
      resizeText();
      text.focus();
    } catch (error) { if (generation === state.generation) notice(error.message); }
  };
  $("mention").onclick = () => {
    if (!$("mention-menu").hidden) return closeMentions();
    mentionMenu();
    text.focus();
  };
  text.oninput = () => {
    resizeText();
    renderComposer();
    const prefix = text.value.slice(0, text.selectionStart);
    const match = prefix.match(/(?:^|[^a-zA-Z0-9._-])@([^\s@]*)$/u);
    if (match) mentionMenu(prefix.lastIndexOf("@"), match[1]);
    else closeMentions();
  };
  text.onkeydown = event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (!$("mention-menu").hidden) {
      if (event.key === "Escape") return closeMentions();
      if (["ArrowUp", "ArrowDown", "Enter"].includes(event.key)) {
        event.preventDefault();
        if (event.key === "Enter") chooseMention(typing.members[typing.index]);
        else highlightMention(event.key === "ArrowDown" ? 1 : -1);
        return;
      }
      if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) closeMentions();
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      $("composer").requestSubmit();
    }
  };
  document.addEventListener("pointerdown", event => {
    if (!$("mention-menu").contains(event.target) && !$("mention").contains(event.target)) closeMentions();
  });
}
