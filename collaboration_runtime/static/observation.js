"use strict";

let observation = null;
function stopObservation() {
  clearTimeout(observation?.retry);
  observation?.stream?.close();
  observation = null;
  if ($("settings").open) $("settings").close();
  for (const id of ["timeline", "filter-pair", "filter-member", "filter-task", "filter-version"]) $(id).replaceChildren();
  for (const id of ["observe-filters", "observe-foot", "observe-intro", "load-earlier", "timeline-scroll"])
    $(id).hidden = true;
  $("observe-state").textContent = "";
}

function retryObservation(view, attempt) {
  clearTimeout(view.retry);
  view.retry = setTimeout(() => {
    if (view === observation) openObservation(attempt + 1);
  }, Math.min(1000 * 2 ** attempt, 15000));
}

async function openObservation(attempt = 0) {
  if (!operator() || state.view !== "observe") return;
  stopObservation();
  const url = teamPath() + "/observation";
  const view = observation = {url, type: "all", items: [], stream: null, loading: true};
  try {
    const data = await api(url);
    if (view !== observation) return;
    Object.assign(view, data, {loading: false});
    renderObservation(true);
    const stream = new EventSource(`${url}/events?after=${encodeURIComponent(data.cursor)}`);
    view.stream = stream;
    stream.addEventListener("observation.batch", event => {
      if (view !== observation || view.mode === "off") return;
      try {
        const incoming = JSON.parse(event.data).items;
        const last = view.items.at(-1)?.seq || 0;
        view.items.push(...incoming.filter(item => item.seq > last));
        renderObservation();
      } catch { openObservation(); }
    });
    stream.addEventListener("stream.reset", () => { if (view === observation) openObservation(); });
    stream.onopen = () => {
      if (view !== observation) return;
      attempt = 0;
      view.reconnecting = false;
      renderObservation();
    };
    stream.onerror = () => {
      if (view !== observation) return;
      view.reconnecting = true;
      renderObservation();
      if (stream.readyState === EventSource.CLOSED) {
        stream.close();
        retryObservation(view, attempt);
      }
    };
  } catch (err) {
    if (view !== observation) return;
    const retry = !err.status || err.status >= 500 || err.status === 429;
    if (retry) retryObservation(view, attempt);
    $("timeline-scroll").hidden = false;
    $("timeline").replaceChildren(element("p", retry ? "暂时无法连接，正在重试…" : err.message, "empty"),
      simpleButton("重试", "secondary", () => openObservation()));
  }
}

async function changeObservation(mode) {
  const view = observation;
  if (!view || view.saving || !operator()) return;
  view.saving = true;
  if ($("settings").open) $("settings").close();
  try {
    await api(view.url, {method: "PUT", body: JSON.stringify({mode, expected_revision: view.revision})});
  } catch (err) {
    if (view === observation) notice(err.message);
  } finally {
    if (view === observation) openObservation();
  }
}

async function loadEarlier() {
  const view = observation;
  if (!view?.before || view.loading) return;
  view.loading = true;
  $("load-earlier").disabled = true;
  try {
    const data = await api(`${view.url}?before=${view.before}`);
    if (view !== observation) return;
    if (data.revision !== view.revision) return openObservation();
    const box = $("timeline-scroll");
    const bottom = box.scrollHeight - box.scrollTop;
    view.before = data.before;
    view.items.unshift(...data.items);
    renderObservation();
    box.scrollTop = box.scrollHeight - bottom;
  } catch (err) {
    if (view === observation) notice(err.message);
  } finally {
    view.loading = false;
    if (view === observation) $("load-earlier").disabled = false;
  }
}

function decisionText(item) {
  const person = nameOf(item.actor_id), owner = nameOf(item.owner_id), reviewer = nameOf(item.reviewer_id);
  const task = `任务 ${item.task_id?.slice(0, 8)}`;
  const proposal = `委托 ${item.proposal_id.slice(0, 8)} · 第 ${item.version} 版`;
  switch (item.type) {
    case "proposal.created": return `${person} 提出${proposal}，由 ${owner} 负责`;
    case "proposal.countered": return `${person} 提出修订方案 · ${proposal}`;
    case "proposal.confirmed": return `${item.actor_id ? person : "成员"} 确认${proposal}`;
    case "proposal.rejected": return `${person} 拒绝${proposal}`;
    case "proposal.withdrawn": return `${person} 撤回${proposal}`;
    case "task.assigned": return `${person} 登记${task} · ${owner} 负责，${reviewer} 主审`;
    case "task.updated": return `${person} 将${task} 更新至修订 ${item.version}`;
    case "task.submitted": return `${owner} 提交${task}，等待 ${reviewer} 审查`;
    case "task.approved": return `${reviewer} 通过了 ${owner} 的提交 · ${task}`;
    case "task.returned": return `${reviewer} 退回了 ${owner} 的提交 · ${task}`;
    case "task.ready": return `前置任务已通过，${owner} 可继续处理${task}`;
    case "task.needs_recheck": return `上游交付发生变化，${task} 需要复核`;
  }
}

const isChat = item => item.type === "message.created";
const pairKey = item => [item.sender_id, item.recipient_id].sort().join("/");
function fillFilter(id, placeholder, options) {
  const select = $(id), prior = select.value;
  select.replaceChildren(new Option(placeholder, ""));
  for (const [value, label] of options) select.append(new Option(label, value));
  if (options.has(prior)) select.value = prior;
}
function eventRevision(item) {
  if (!Number.isInteger(item.version) || item.version < 1) return "";
  if (item.type.startsWith("task.")) return `任务修订 ${item.version}`;
  if (item.type.startsWith("proposal.")) return `委托第 ${item.version} 版`;
  return "";
}
function fillObservationFilters(items) {
  const members = new Map(agents().map(m => [m.id, m.name]));
  const goals = new Map(state.goals.map(g => [g.source_message_id, g.id]));
  const pairs = new Map(), tasks = new Map(), proposals = new Map(), revisions = new Map();
  for (const item of items) {
    if (item.assignment_id && !item.goal_id) item.goal_id = goals.get(item.assignment_id) || null;
    if (isChat(item)) pairs.set(pairKey(item), pairKey(item).split("/").map(nameOf).join(" ↔ "));
    if (item.task_id) {
      tasks.set(item.task_id, `任务 ${item.task_id.slice(0, 8)}`);
      if (item.proposal_id) proposals.set(item.proposal_id, item.task_id);
    }
    if (item.goal_id) tasks.set("goal/" + item.goal_id, `目标 ${item.goal_id.slice(0, 8)}`);
    const revision = eventRevision(item);
    if (revision) revisions.set(revision, revision);
  }
  fillFilter("filter-member", "全部成员", members);
  fillFilter("filter-pair", "双方会话", pairs);
  fillFilter("filter-task", "全部任务与目标", tasks);
  fillFilter("filter-version", "全部版本", revisions);
  $("filter-version").hidden = observation.type !== "event";
  $("filter-version").disabled = !revisions.size;
  $("filter-pair").hidden = observation.type === "event";
  $("filter-pair").disabled = observation.type === "event" || !pairs.size;
  $("filter-task").disabled = !tasks.size;
  return proposals;
}
function renderObservedItem(item, messages) {
  if (!isChat(item)) {
    const row = element("article", null, "decision");
    row.append(icon(item.type === "task.approved" ? "check" : "bolt"),
      element("span", decisionText(item)), timeTag(item.created_at));
    return row;
  }
  const row = element("article", null, "exchange");
  const body = element("div", null, "exchange-body");
  const meta = element("div", null, "meta");
  meta.append(element("strong", nameOf(item.sender_id)), icon("arrow"), element("strong", nameOf(item.recipient_id)));
  if (item.kind !== "chat") meta.append(element("span", item.kind === "progress" ? "进展" : "更正", "kind"));
  meta.append(timeTag(item.created_at));
  body.append(meta);
  if (messages.has(item.reply_to)) body.append(element("div", messages.get(item.reply_to).text.slice(0, 120), "quote"));
  body.append(element("p", item.text));
  row.append(avatar(item.sender_id), body);
  return row;
}
function renderObservation(scroll = false) {
  if (!observation?.mode) return;
  const {mode, items, type, before, reconnecting} = observation;
  const disabled = mode === "off";
  $("observe-intro").hidden = !disabled;
  $("timeline-scroll").hidden = $("observe-filters").hidden = $("observe-foot").hidden = disabled;
  if (disabled) return;
  const box = $("timeline-scroll");
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const proposals = fillObservationFilters(items);
  const member = $("filter-member").value, pair = $("filter-pair").value, task = $("filter-task").value;
  const revision = type === "event" ? $("filter-version").value : "";
  for (const button of document.querySelectorAll("[data-filter]"))
    button.setAttribute("aria-pressed", String(button.dataset.filter === type));
  const shown = items.filter(item => {
    const chat = isChat(item);
    if (type !== "all" && chat !== (type === "chat")) return false;
    if (member && ![item.sender_id, item.recipient_id, item.actor_id, item.owner_id,
      item.reviewer_id, item.dispatcher_id].includes(member)) return false;
    if (pair && (!chat || pairKey(item) !== pair)) return false;
    if (revision && revision !== eventRevision(item)) return false;
    if (task && task !== (item.task_id || proposals.get(item.proposal_id)) && task !== "goal/" + item.goal_id) return false;
    return true;
  });
  const messages = new Map(items.filter(isChat).map(m => [m.id, m]));
  const log = $("timeline");
  const writer = timelineWriter(log);
  $("load-earlier").hidden = !before;
  $("load-earlier").disabled = observation.loading;
  let day;
  if (!shown.length) writer.row("empty-" + items.length, () => element("p", items.length ? "当前已加载的记录中没有匹配项。" :
    "暂无成员间对话或协作事件。团队开始协作后，记录会实时出现在这里。", "empty"));
  const roster = state.participants.map(p => p.id).join("/");
  for (const item of shown) {
    if (item.created_at) {
      const next = new Date(item.created_at).toDateString();
      if (day !== next) writer.row(next, () => dateDivider(item.created_at));
      day = next;
    }
    writer.row(`${roster}:${item.seq}:${messages.has(item.reply_to)}`, () => renderObservedItem(item, messages));
  }
  writer.finish();
  const range = mode === "future" ? "仅开启后的记录" : "含历史记录";
  $("observe-state").textContent = `只读旁观 · ${range} · ${shown.length} / ${items.length} 条${before ? "（可加载更早记录）" : ""}${reconnecting ? " · 正在重连" : ""}`;
  if (scroll || atEnd) box.scrollTop = box.scrollHeight;
}
function bindObservation() {
  $("observe-future").onclick = () => changeObservation("future");
  $("observe-history").onclick = $("observe-all").onclick = () => changeObservation("all");
  $("observe-off").onclick = () => changeObservation("off");
  $("observe-settings").onclick = () => {
    const all = observation.mode === "all";
    $("setting-description").textContent = all ? "当前可以查看全部历史记录。" : "当前仅能查看开启旁观后产生的记录。";
    $("observe-all").hidden = all;
    $("settings").showModal();
  };
  $("close-settings").onclick = () => $("settings").close();
  $("load-earlier").onclick = loadEarlier;
  for (const button of document.querySelectorAll("[data-filter]")) {
    button.onclick = () => {
      observation.type = button.dataset.filter;
      if (observation.type === "event") $("filter-pair").value = "";
      else $("filter-version").value = "";
      renderObservation(true);
    };
  }
  for (const name of ["member", "pair", "task", "version"]) $("filter-" + name).onchange = () => renderObservation(true);
  $("clear-filters").onclick = () => {
    observation.type = "all";
    for (const name of ["member", "pair", "task", "version"]) $("filter-" + name).value = "";
    renderObservation(true);
  };
}
