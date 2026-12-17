"use strict";

const peerOf = m => !m.recipient_id ? null : m.sender_id === state.actor ? m.recipient_id : m.sender_id;
const readKey = peer => `read:${state.team}:${state.actor}:${peer || "group"}`;
const typing = { start: -1, index: 0, members: [] };
let displayedThread, lastMessage;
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
function renderComposer() {
  const kind = $("kind").value;
  const assignment = kind === "assignment", supplement = kind === "supplement";
  const target = state.messages.find(m => m.id === state.reply);
  const answer = target?.kind === "question";
  $("reply").hidden = !target;
  $("reply").replaceChildren();
  if (target) {
    $("reply").append(element("span", `${supplement ? "补充要求" : answer ? "答复" : "引用"} · ${messageSummary(target.id)}`),
      simpleButton("取消", "subtle", () => {
        state.reply = null;
        $("kind").value = "chat";
        renderComposer();
      }));
  }
  $("assign").hidden = !canAssign() || !!target;
  $("assign").setAttribute("aria-pressed", String(assignment));
  $("kind-choice").hidden = assignment || supplement || answer;
  $("import-task").hidden = !canAssign() || !!target;
  $("mention").hidden = state.peer === "local-operator" || answer;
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
    route = "仅点名成员接收，登记目标请同时点名 Lead";
  else if (state.mentions.length) route += state.peer ? " · 提醒对方处理" : ` · 点名 ${state.mentions.length} 位成员`;
  else if (kind === "progress") route += " · 仅同步进展";
  else if (!state.peer && operator()) route += ` · 默认由 ${nameOf(state.lead)} 接收`;
  $("route").textContent = route;
  $("route").title = route;
}

function assignmentStatus(message) {
  const goal = state.goals.find(g => g.source_message_id === message.id);
  if (goal) return goalLabel[goal.status] || goal.status;
  const label = {pending: "待处理", running: "处理中", blocked: "等待答复", waiting_approval: "等待审批",
    cancelled: "已取消", failed: "执行失败", delivered: "已投递"};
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
  const item = element("article", null, "message" + (mine ? " self" : ""));
  const body = element("div", null, "message-body"), meta = element("div", null, "meta");
  meta.append(element("strong", mine ? "我" : nameOf(m.sender_id)));
  if (m.sender_id === state.lead) meta.append(element("span", "Lead", "lead"));
  const label = {progress: "进展", question: "提问", supplement: "任务补充", correction: "更正", approval: "审批"};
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
  bubble.append(element("p", m.text));
  const controls = element("div", null, "message-actions");
  if (m.active_input?.length) {
    const statuses = {applied: "已应用", fallback: "已普通投递", cancelled: "已取消", queued: "已排队"};
    bubble.append(element("small", m.active_input.map(x => `${nameOf(x.member_id)} · ${statuses[x.status] || x.status}`).join("、")));
  }
  const question = state.questions.find(q => q.question_id === m.id);
  if (m.kind !== "question" || (operator() && question && !question.answer_message_id))
    controls.append(simpleButton(m.kind === "question" ? "答复" : "引用", "subtle", () => setReply(m)));
  if (assignment && operator() && mine) {
    const goal = state.goals.find(g => g.source_message_id === m.id);
    if (goal ? ["active", "queued"].includes(goal.status) : state.assignments[m.id] !== "cancelled")
      controls.append(simpleButton("补充要求", "subtle", () => setReply(m, true)));
    if (goal) controls.append(simpleButton("查看进展", "subtle", () => navigate("results")));
  }
  if (assignment && state.actor === state.lead && !state.goals.some(g => g.source_message_id === m.id)) {
    const register = simpleButton("登记目标", "subtle", () => registerGoal(m.id, register));
    controls.append(register);
  }
  body.append(meta, bubble, controls);
  item.append(avatar(m.sender_id), body);
  return item;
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
        "发一条消息，或点击下方“布置任务”开始协作。" : "给团队发送第一条消息。"));
    list.append(empty);
  }
  let day;
  const roster = state.participants.map(p => p.id).join("/");
  for (const m of visible) {
    const next = new Date(m.created_at).toDateString();
    if (day !== next) writer.row(next, () => dateDivider(m.created_at));
    day = next;
    const status = m.kind === "assignment" ? assignmentStatus(m) :
      m.kind === "question" ? state.questions.find(q => q.question_id === m.id)?.answer_message_id :
      JSON.stringify(m.active_input);
    writer.row(`${roster}:${m.id}:${status}`, () => renderMessage(m));
  }
  if (visible.length) writer.finish();
  const latest = visible.at(-1);
  const sent = latest && latest.id !== lastMessage && latest.sender_id === state.actor;
  list.scrollTop = atBottom || sent || thread !== displayedThread ? list.scrollHeight : previous;
  displayedThread = thread;
  lastMessage = latest?.id;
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
  if (state.questions.some(q => q.question_id === state.reply && q.answer_message_id))
    return notice("该问题已有答复，请取消引用后发送其他消息。");
  closeMentions();
  const body = { text, kind: $("kind").value, mentions: [...state.mentions],
    ...($("steer-active").checked ? {steer_active: true} : {}),
    ...(state.peer ? {recipient_id: state.peer} : {}),
    ...(state.reply ? {reply_to: state.reply} : {}) };
  const signature = JSON.stringify(body);
  if (state.pending?.signature !== signature) state.pending = {signature, request_id: key()};
  const {generation, pending, peer} = state;
  state.sending = true;
  $("composer").inert = true;
  $("send").disabled = true;
  try {
    const sent = await post(teamPath() + "/messages", {...body, request_id: pending.request_id});
    if (state.generation !== generation) return;
    if (state.peer === peer && state.pending === pending) clearDraft();
    else if (state.drafts.get(peer)?.pending === pending) state.drafts.delete(peer);
    const existing = state.messages.find(m => m.id === sent.message_id);
    if (existing && sent.active_input && !existing.active_input?.length) {
      existing.active_input = sent.active_input;
      renderMessages();
    }
    notice("");
    if (body.kind === "assignment") refreshActivity();
  } catch (err) {
    if (state.generation === generation) notice(`${err.message}，可再次发送以重试。`);
  } finally {
    if (state.generation === generation) {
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
