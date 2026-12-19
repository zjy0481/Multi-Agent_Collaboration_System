const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag = "div") {
    this.tag = tag;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.className = "";
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.checked = false;
    this.open = false;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.scrollTop = 0;
    this.ownerDocument = null;
  }

  get classList() {
    return {
      toggle: (name, force) => {
        const names = new Set(this.className.split(/\s+/).filter(Boolean));
        const enabled = force === undefined ? !names.has(name) : Boolean(force);
        if (enabled) names.add(name);
        else names.delete(name);
        this.className = [...names].join(" ");
      },
    };
  }

  append(...nodes) {
    for (const node of nodes) {
      if (!node || typeof node !== "object") continue;
      if (node.parentNode) {
        const index = node.parentNode.children.indexOf(node);
        if (index >= 0) node.parentNode.children.splice(index, 1);
      }
      node.parentNode = this;
      this.children.push(node);
    }
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parentNode = null;
    this.children = [];
    this.append(...nodes);
  }

  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }

  getAttribute(name) {
    return Object.hasOwn(this.attributes, name) ? this.attributes[name] : null;
  }

  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  }

  remove() {
    if (!this.parentNode) return;
    const index = this.parentNode.children.indexOf(this);
    if (index >= 0) this.parentNode.children.splice(index, 1);
    this.parentNode = null;
  }

  replaceWith(next) {
    if (!this.parentNode) return;
    const siblings = this.parentNode.children;
    const index = siblings.indexOf(this);
    if (index < 0) return;
    siblings[index] = next;
    next.parentNode = this.parentNode;
    this.parentNode = null;
  }

  querySelector(selector) {
    if (/^[a-z][a-z0-9-]*$/i.test(selector)) {
      let child = this.children.find(node => node.tag === selector);
      if (!child) {
        child = this.ownerDocument?.createElement(selector) || new Element(selector);
        this.append(child);
      }
      return child;
    }
    if (!selector.startsWith(".")) return null;
    const className = selector.slice(1);
    return findAll(this, node => String(node.className).split(/\s+/).includes(className))[0] || null;
  }

  reset() {}
  close() {
    this.open = false;
  }
  focus() {}

  get isConnected() {
    let node = this;
    while (node.parentNode) node = node.parentNode;
    return node === this.ownerDocument?.body;
  }
}

function findAll(node, predicate, matches = []) {
  if (!node) return matches;
  if (predicate(node)) matches.push(node);
  for (const child of node.children) findAll(child, predicate, matches);
  return matches;
}

function findByClass(node, className) {
  return findAll(node, item => String(item.className).split(/\s+/).includes(className))[0] || null;
}

function findAllByClass(node, className) {
  return findAll(node, item => String(item.className).split(/\s+/).includes(className));
}

function allText(node) {
  if (!node) return "";
  return [node.textContent || "", ...node.children.map(allText)].join("");
}

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  };
}

const members = [
  { id: "lead", name: "负责人", role_id: "lead", status: "blocked" },
  { id: "qa", name: "质量审核", role_id: "qa", status: "blocked" },
];

function activity(overrides = {}) {
  return {
    version: 1,
    members,
    assignments: {},
    workflow: {},
    budget_requests: [],
    environment_requests: [],
    ...overrides,
  };
}

function createWorkbench() {
  const document = {
    hidden: false,
    activeElement: null,
    body: new Element("body"),
    addEventListener() {},
    createElement(tag) {
      const node = new Element(tag);
      node.ownerDocument = document;
      return node;
    },
    createElementNS(_, tag) {
      return document.createElement(tag);
    },
    getElementById(id) {
      const existing = findAll(document.body, item => item.id === id)[0];
      if (existing) return existing;
      const node = document.createElement("div");
      node.id = id;
      document.body.append(node);
      return node;
    },
    querySelectorAll(selector) {
      if (selector !== "[data-work-live]") return [];
      return findAll(document.body, node => node.getAttribute("data-work-live") !== null);
    },
  };
  document.body.ownerDocument = document;
  let nextRequest = 0;
  const context = {
    console,
    document,
    Map,
    Set,
    URL,
    crypto: { randomUUID: () => `request-${++nextRequest}` },
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: async () => {
      throw new Error("未配置 fetch");
    },
  };
  vm.createContext(context);
  require("./workbench_scripts.cjs")(context);
  const run = source => vm.runInContext(source, context);
  return { context, document, run };
}

function setupWorkbench(team = "team name") {
  const workbench = createWorkbench();
  workbench.run(`state.team=${JSON.stringify(team)}; state.actor="local-operator"; state.lead="lead";
    state.generation=1; state.activityVersion=1; state.view="chat"; state.peer=null;
    state.participants=[{id:"local-operator",name:"用户"},{id:"lead",name:"负责人",role_id:"lead",status:"blocked"}];
    state.messages=[]; state.goals=[]; state.questions=[]; state.approvals=[];
    state.assignments={}; state.promotions={}; state.promotable=[]; state.workflow={};
    state.environmentRequests=[]; state.deliveryDrafts=new Map();`);
  return workbench;
}

function cardByPause(document, pauseId) {
  return findAll(document.body, node => node.getAttribute("data-budget-pause-id") === pauseId)[0] || null;
}

async function expectScenario(name, scenario) {
  try {
    await scenario();
    console.log(`PASS ${name}`);
  } catch (error) {
    process.exitCode = 1;
    console.error(`FAIL ${name}\n${error.stack || error.message}`);
  }
}

(async () => {
  await expectScenario("展示额度暂停、影响说明并与其他等待共存", async () => {
    const workbench = setupWorkbench();
    const sourceOne = "source-1";
    const sourceTwo = "source-2";
    const budgetRequests = [
      { pause_id: "pause-1", source_message_id: sourceOne, reason: "模型决策次数已达到上限（8 次）。" },
      { pause_id: "pause-1", source_message_id: sourceTwo, reason: "重复的暂停不应额外显示。" },
      { pause_id: "pause-2", source_message_id: sourceTwo, reason: "  服务商已报告的模型用量达到上限（1000 token）。  " },
      { pause_id: "ignored-1", source_message_id: "", reason: "无来源。" },
      { pause_id: "ignored-2", source_message_id: sourceTwo, reason: 123 },
    ];
    workbench.context.activityResponse = activity({
      workflow: {
        [sourceOne]: { status: "blocked", detail: "模型额度已耗尽，本目标已暂停，等待你的决定。" },
        [sourceTwo]: { status: "blocked", detail: "资源额度已用完，本目标已暂停，等待你的决定。" },
      },
      environment_requests: [{
        action: "请启动 Docker Desktop",
        affected: 1,
        condition: "系统复检后继续",
        next_check_at: "2026-12-19T09:00:00Z",
        expires_at: "2026-12-19T09:30:00Z",
      }],
      budget_requests: budgetRequests,
    });
    workbench.context.fetch = async url => {
      assert(String(url).endsWith("/activity"));
      return jsonResponse(workbench.context.activityResponse);
    };
    workbench.run(`
      state.messages=[
        {id:"source-1",sender_id:"local-operator",kind:"assignment",text:"搭建接口",created_at:"2026-12-19T08:00:00Z",seq:1},
        {id:"source-2",sender_id:"local-operator",kind:"assignment",text:"撰写测试",created_at:"2026-12-19T08:00:01Z",seq:2}
      ];
      state.goals=[
        {id:"goal-1",source_message_id:"source-1",status:"active",revision:1},
        {id:"goal-2",source_message_id:"source-2",status:"active",revision:1}
      ];
      state.questions=[{question_id:"q-1",asker_id:"lead",answer_message_id:null,closed_at:null}];
      state.approvals=[{approval_id:"approval-1",status:"awaiting_approval",repository:"repo",ref:"main",sha:"abc",digest:"d"}];
      state.assignments={}; state.workflow={};
      renderApprovals();
    `);
    await workbench.run("refreshActivity()");
    const state = workbench.run("state");
    assert(Array.isArray(state.budgetRequests), "活动刷新应保存已规范化的额度暂停请求");
    assert.deepEqual(
      Array.from(state.budgetRequests, item => ({ ...item })),
      [
        { pause_id: "pause-1", source_message_id: sourceOne, reason: "模型决策次数已达到上限（8 次）。" },
        { pause_id: "pause-2", source_message_id: sourceTwo, reason: "服务商已报告的模型用量达到上限（1000 token）。" },
      ],
      "应忽略非法条目、按 pause_id 去重并归一化原因文本",
    );
    const html = fs.readFileSync(path.join(__dirname, "../collaboration_runtime/static/index.html"), "utf8");
    assert.match(html, /id="budget-section"/);
    assert.match(html, /id="budget-requests"/);
    const section = workbench.document.getElementById("budget-section");
    const list = workbench.document.getElementById("budget-requests");
    assert.equal(section.hidden, false, "操作者存在额度请求时应显示专用区域");
    assert.equal(list.children.length, 2, "每个 pause_id 只应有一张操作卡");
    const text = allText(list);
    assert.match(text, /搭建接口/);
    assert.match(text, /撰写测试/);
    assert.match(text, /模型决策次数已达到上限（8 次）。/);
    assert.match(text, /服务商已报告的模型用量达到上限（1000 token）。/);
    assert.match(text, /已暂停新的模型请求。原定截止时间仍然有效。/);
    assert.match(text, /按当前配置/);
    assert.match(text, /追加一轮/);
    assert.match(text, /不更改模型配置/);
    assert.match(text, /停止会结束本目标/);
    assert.match(text, /已保存的记录和成果仍可查看/);
    assert.match(text, /其他目标不受影响/);
    assert.doesNotMatch(text, /不会继续消耗额度|决定前会保持暂停|暂停原因：|继续：|停止：|[；;]/);
    for (const pauseId of ["pause-1", "pause-2"]) {
      const card = cardByPause(workbench.document, pauseId);
      assert(card, `缺少 ${pauseId} 卡片`);
      const proceed = findByClass(card, "budget-continue");
      const stop = findByClass(card, "budget-stop");
      assert(proceed && proceed.disabled === false, `${pauseId} 应可追加一轮并继续`);
      assert(stop && stop.disabled === false, `${pauseId} 应可主动停止目标`);
      assert.match(proceed.textContent, /追加一轮并继续/);
      assert.match(stop.textContent, /停止本目标/);
    }
    assert.equal(workbench.run("state.approvals.length"), 1, "授权请求应保持可处理");
    assert.equal(workbench.document.getElementById("approval-section").hidden, false);
    assert.equal(workbench.document.getElementById("environment-section").hidden, false);
    assert.equal(workbench.document.getElementById("attention").textContent, "5", "待办角标应计入问题、授权、环境和额度");
    assert.match(workbench.document.getElementById("inbox").textContent, /待答问题/);
    assert.match(workbench.document.getElementById("inbox").textContent, /待审批/);
    assert.match(workbench.document.getElementById("inbox").textContent, /环境协助/);
    assert.match(workbench.document.getElementById("inbox").textContent, /额度决定/);
    const goalsText = allText(workbench.document.getElementById("goals"));
    assert.match(goalsText, /等待额度决定/);
    assert.doesNotMatch(goalsText, /暂时受阻/);
    const messagesText = allText(workbench.document.getElementById("messages"));
    assert.match(messagesText, /等待额度决定/);
    assert.equal(workbench.run("assignmentStatus(state.messages[0])"), "等待额度决定");
    const postCalls = [];
    workbench.context.fetch = async (url, options = {}) => {
      if (options.method === "POST") postCalls.push({ url, options });
      return jsonResponse(activity({ workflow: workbench.context.activityResponse.workflow, budget_requests: budgetRequests }));
    };
    await workbench.run("refreshActivity()");
    assert.equal(postCalls.length, 0, "仅展示与刷新不得替用户作出决定");
    assert.equal(budgetRequests.length, 5, "请求对象本身不应被前端修改");
  });

  await expectScenario("非操作者不渲染也不能决定额度", async () => {
    const workbench = setupWorkbench();
    let fetches = 0;
    workbench.context.fetch = async () => {
      fetches++;
      return jsonResponse(activity());
    };
    workbench.run(`
      state.actor="qa";
      state.participants=[{id:"local-operator",name:"用户"},{id:"lead",name:"负责人",role_id:"lead",status:"blocked"},{id:"qa",name:"质量审核",role_id:"qa",status:"blocked"}];
      state.budgetRequests=[{pause_id:"pause-1",source_message_id:"source-1",reason:"模型决策次数已达到上限（8 次）。"}];
      state.messages=[{id:"source-1",sender_id:"lead",kind:"assignment",text:"内部任务",created_at:"2026-12-19T08:00:00Z",seq:1}];
      state.goals=[{id:"goal-1",source_message_id:"source-1",status:"active",revision:1}];
      state.workflow={ "source-1": {status:"blocked", detail:"额度暂停。"} };
      state.questions=[]; state.approvals=[]; state.environmentRequests=[];
      render();
    `);
    assert.equal(workbench.document.getElementById("budget-section").hidden, true);
    assert.equal(workbench.document.getElementById("budget-requests").children.length, 0);
    assert.equal(workbench.document.getElementById("attention").hidden, true);
    assert.equal(workbench.document.getElementById("inbox").hidden, true);
    assert.doesNotMatch(allText(workbench.document.getElementById("messages")), /等待额度决定/);
    assert.doesNotMatch(allText(workbench.document.getElementById("goals")), /等待额度决定/);
    await workbench.run("refreshActivity()");
    assert.equal(fetches, 0, "非操作者不得请求操作者的活动接口");
  });

  await expectScenario("重复点击只提交一次且只作用于对应目标，成功后刷新并保留草稿", async () => {
    const workbench = setupWorkbench();
    const pauseOne = "pause/a";
    const pauseTwo = "pause-b";
    let budgetRequests = [
      { pause_id: pauseOne, source_message_id: "source-a", reason: "模型累计用时已达到上限。" },
      { pause_id: pauseTwo, source_message_id: "source-b", reason: "模型决策次数已达到上限。" },
    ];
    let workflow = {
      "source-a": { status: "blocked", detail: "额度暂停，等待决定。" },
      "source-b": { status: "blocked", detail: "额度暂停，等待决定。" },
    };
    let resolvePost;
    const fetchCalls = [];
    workbench.context.fetch = async (url, options = {}) => {
      fetchCalls.push({ url: String(url), options });
      if (String(url).endsWith("/activity")) {
        return jsonResponse(activity({ workflow, budget_requests: budgetRequests }));
      }
      if (String(url).includes("/budget-requests/")) {
        return new Promise(resolve => {
          resolvePost = () => resolve(jsonResponse({ pause_id: pauseOne, decision: "continue" }));
        });
      }
      throw new Error(`意外请求 ${url}`);
    };
    workbench.run(`
      state.messages=[
        {id:"source-a",sender_id:"local-operator",kind:"assignment",text:"目标甲",created_at:"2026-12-19T08:00:00Z",seq:1},
        {id:"source-b",sender_id:"local-operator",kind:"assignment",text:"目标乙",created_at:"2026-12-19T08:00:01Z",seq:2}
      ];
      state.goals=[
        {id:"goal-a",source_message_id:"source-a",status:"active",revision:1},
        {id:"goal-b",source_message_id:"source-b",status:"active",revision:1}
      ];
      state.deliveryDrafts=new Map([["task-1",{paths:"out/keep.txt",note:"保留说明",pending:null,busy:false}]]);
      document.getElementById("text").value="尚未发送的答复草稿";
      renderMessages(); renderGoals();
    `);
    await workbench.run("refreshActivity()");
    const card = cardByPause(workbench.document, pauseOne);
    assert(card, "缺少待决策卡片");
    const continueButton = findByClass(card, "budget-continue");
    const stopButton = findByClass(card, "budget-stop");
    const first = continueButton.onclick();
    const second = continueButton.onclick();
    const conflicting = stopButton.onclick();
    const posts = fetchCalls.filter(call => call.options.method === "POST");
    assert.equal(posts.length, 1, "同一暂停的并发点击只能发出一个决定请求");
    assert.equal(posts[0].url, "/v1/teams/team%20name/budget-requests/pause%2Fa/decision");
    assert.equal(posts[0].options.body, JSON.stringify({ decision: "continue" }));
    const busyCard = cardByPause(workbench.document, pauseOne);
    assert(findByClass(busyCard, "budget-continue").disabled, "提交中必须禁用继续按钮");
    assert(findByClass(busyCard, "budget-stop").disabled, "提交中必须禁用停止按钮");
    assert.match(allText(busyCard), /正在提交决定/);
    const untouchedCard = cardByPause(workbench.document, pauseTwo);
    assert.equal(findByClass(untouchedCard, "budget-continue").disabled, false, "不得锁住其他目标的决定");
    const postIndex = fetchCalls.findIndex(call => call.options.method === "POST");
    budgetRequests = [budgetRequests[1]];
    workflow = {
      "source-a": { status: "running", detail: "已追加一轮额度，继续处理。" },
      "source-b": { status: "blocked", detail: "额度暂停，等待决定。" },
    };
    resolvePost();
    await Promise.all([first, second, conflicting]);
    const refreshedIndex = fetchCalls.findIndex((call, index) => index > postIndex && call.url.endsWith("/activity"));
    assert(refreshedIndex > postIndex, "成功提交后必须刷新活动状态");
    assert.equal(fetchCalls.filter(call => call.options.method === "POST").length, 1);
    assert.deepEqual(Array.from(workbench.run("state.budgetRequests"), item => item.pause_id), [pauseTwo]);
    assert.equal(cardByPause(workbench.document, pauseOne), null, "已处理的暂停卡应随刷新移除");
    const remaining = cardByPause(workbench.document, pauseTwo);
    assert(remaining && findByClass(remaining, "budget-continue").disabled === false, "另一个目标应保持原样可决策");
    assert.equal(workbench.run("state.workflow['source-a'].status"), "running");
    assert.equal(workbench.document.getElementById("text").value, "尚未发送的答复草稿");
    assert.equal(workbench.run("state.deliveryDrafts.get('task-1').paths"), "out/keep.txt");
    assert.equal(workbench.run("state.deliveryDrafts.get('task-1').note"), "保留说明");
  });

  await expectScenario("停止目标必须二次确认，可取消或以后再决定", async () => {
    const workbench = setupWorkbench();
    let budgetRequests = [
      { pause_id: "pause-stop", source_message_id: "source-1", reason: "服务商已报告的模型用量达到上限。" },
    ];
    let resolvePost;
    const fetchCalls = [];
    workbench.context.fetch = async (url, options = {}) => {
      fetchCalls.push({ url: String(url), options });
      if (String(url).endsWith("/activity")) {
        return jsonResponse(activity({
          workflow: { "source-1": { status: "blocked", detail: "已暂停，等待决定。" } },
          budget_requests: budgetRequests,
        }));
      }
      if (String(url).includes("/budget-requests/")) {
        return new Promise(resolve => {
          resolvePost = () => resolve(jsonResponse({ pause_id: "pause-stop", decision: "stop" }));
        });
      }
      throw new Error(`意外请求 ${url}`);
    };
    workbench.run(`
      state.messages=[{id:"source-1",sender_id:"local-operator",kind:"assignment",text:"准备停止的目标",created_at:"2026-12-19T08:00:00Z",seq:1}];
      state.goals=[{id:"goal-1",source_message_id:"source-1",status:"active",revision:1}];
      document.getElementById("text").value="停止确认时保留的草稿";
    `);
    await workbench.run("refreshActivity()");
    let card = cardByPause(workbench.document, "pause-stop");
    assert(card);
    findByClass(card, "budget-stop").onclick();
    assert.equal(fetchCalls.filter(call => call.options.method === "POST").length, 0, "首次点击停止不得直接提交");
    card = cardByPause(workbench.document, "pause-stop");
    const confirmation = findByClass(card, "budget-confirm");
    assert(confirmation, "停止必须显示二次确认区");
    assert.match(allText(confirmation), /确认停止本目标/);
    assert.match(allText(confirmation), /停止会结束本目标/);
    assert.match(allText(confirmation), /已保存的记录和成果仍可查看/);
    assert.match(allText(confirmation), /其他目标不受影响/);
    findByClass(confirmation, "budget-cancel-stop").onclick();
    card = cardByPause(workbench.document, "pause-stop");
    assert.equal(findByClass(card, "budget-confirm"), null, "取消后应回到待决策状态");
    assert(findByClass(card, "budget-stop"), "取消后仍允许以后再决定");
    assert.equal(fetchCalls.filter(call => call.options.method === "POST").length, 0);
    findByClass(card, "budget-stop").onclick();
    card = cardByPause(workbench.document, "pause-stop");
    const confirmStop = findByClass(card, "budget-confirm-stop");
    const first = confirmStop.onclick();
    const second = confirmStop.onclick();
    const posts = fetchCalls.filter(call => call.options.method === "POST");
    assert.equal(posts.length, 1, "确认停止重复点击也只能提交一次");
    assert.equal(posts[0].url, "/v1/teams/team%20name/budget-requests/pause-stop/decision");
    assert.equal(posts[0].options.body, JSON.stringify({ decision: "stop" }));
    budgetRequests = [];
    resolvePost();
    await Promise.all([first, second]);
    assert.equal(cardByPause(workbench.document, "pause-stop"), null);
    assert.equal(workbench.run("state.budgetStopConfirm.size"), 0);
    assert.equal(workbench.document.getElementById("text").value, "停止确认时保留的草稿");
  });

  await expectScenario("过期或已处理的暂停不会重复提交，并会刷新状态", async () => {
    const workbench = setupWorkbench();
    const fetchCalls = [];
    const persisted = {
      version: 1,
      members,
      assignments: {},
      workflow: { "source-1": { status: "blocked", detail: "已暂停。" } },
      budget_requests: [{ pause_id: "pause-expired", source_message_id: "source-1", reason: "模型累计用时已达到上限。" }],
    };
    workbench.context.fetch = async (url, options = {}) => {
      fetchCalls.push({ url: String(url), options });
      if (String(url).endsWith("/activity")) return jsonResponse(persisted);
      persisted.budget_requests = [];
      return jsonResponse({ detail: "Budget request is no longer active" }, 409);
    };
    await workbench.run("refreshActivity()");
    const card = cardByPause(workbench.document, "pause-expired");
    assert(card, "缺少等待处理的额度暂停卡片");
    assert(findByClass(card, "budget-continue"), "缺少继续决定按钮");
    const result = findByClass(card, "budget-continue").onclick();
    await result;
    assert.equal(fetchCalls.filter(call => call.options.method === "POST").length, 1);
    assert.equal(workbench.run("state.budgetDecisions.size"), 0);
    assert.equal(cardByPause(workbench.document, "pause-expired"), null);
    await workbench.run("decideBudget({pause_id:'pause-expired',source_message_id:'source-1'}, 'continue')");
    assert.equal(fetchCalls.filter(call => call.options.method === "POST").length, 1, "过期后不得重试新的决定请求");
  });

  await expectScenario("停止操作冲突后核对仍有效的额度请求，允许再次选择并重新确认", async () => {
    const workbench = setupWorkbench();
    let posts = 0;
    const persisted = {
      version: 1, members, assignments: {},
      budget_requests: [{ pause_id: "pause-conflict", source_message_id: "source-1", reason: "模型额度已用尽。" }],
    };
    workbench.context.fetch = async (url, options = {}) => {
      if (String(url).endsWith("/activity")) return jsonResponse(persisted);
      assert.equal(options.body, JSON.stringify({ decision: "stop" }));
      if (++posts === 1) return jsonResponse({ detail: "Goal revision changed" }, 409);
      persisted.budget_requests = [];
      return jsonResponse({ pause_id: "pause-conflict", decision: "stop" });
    };
    const card = () => cardByPause(workbench.document, "pause-conflict");
    await workbench.run("refreshActivity()");
    findByClass(card(), "budget-stop").onclick();
    await findByClass(card(), "budget-confirm-stop").onclick();
    assert.equal(posts, 1);
    assert.equal(findByClass(card(), "budget-continue").disabled, false);
    assert.equal(findByClass(card(), "budget-stop").disabled, false);
    assert.equal(findByClass(card(), "budget-confirm"), null);
    findByClass(card(), "budget-stop").onclick();
    assert.equal(posts, 1);
    await findByClass(card(), "budget-confirm-stop").onclick();
    assert.equal(posts, 2);
    assert.equal(card(), null);
  });

  await expectScenario("提交结果未知时不自动重试，核对确认后再由用户决定", async () => {
    const workbench = setupWorkbench();
    let failGets = false;
    let postCount = 0;
    const persisted = {
      version: 1,
      members,
      assignments: {},
      workflow: { "source-1": { status: "blocked", detail: "已暂停。" } },
      budget_requests: [{ pause_id: "pause-unknown", source_message_id: "source-1", reason: "模型决策次数已达到上限。" }],
    };
    workbench.context.fetch = async (url, options = {}) => {
      if (options.method === "POST") {
        postCount++;
        throw new Error("连接中断");
      }
      if (failGets) throw new Error("仍离线");
      return jsonResponse(persisted);
    };
    await workbench.run("refreshActivity()");
    const firstCard = cardByPause(workbench.document, "pause-unknown");
    assert(firstCard, "缺少等待处理的额度暂停卡片");
    assert(findByClass(firstCard, "budget-continue"), "缺少继续决定按钮");
    failGets = true;
    await findByClass(firstCard, "budget-continue").onclick();
    assert.equal(postCount, 1, "提交失败后不得自动重发");
    let pending = workbench.run("state.budgetDecisions.get('pause-unknown')");
    assert.equal(pending.uncertain, true);
    const lockedCard = cardByPause(workbench.document, "pause-unknown");
    assert(findByClass(lockedCard, "budget-continue").disabled, "结果未刷新确认前应锁定按钮");
    assert(findByClass(lockedCard, "budget-stop").disabled);
    assert.match(allText(lockedCard), /暂未确认/);
    assert.equal(postCount, 1, "状态刷新失败时也不得再次提交");
    failGets = false;
    await workbench.run("refreshActivity()");
    pending = workbench.run("state.budgetDecisions.get('pause-unknown')");
    assert.equal(pending, undefined, "成功核对后应解除未知状态");
    const refreshedCard = cardByPause(workbench.document, "pause-unknown");
    assert.equal(findByClass(refreshedCard, "budget-continue").disabled, false);
    assert.equal(postCount, 1, "刷新核对本身不得替用户重复提交");
  });

  await expectScenario("旧团队迟到的成功响应不能污染新团队的目标", async () => {
    const workbench = setupWorkbench("team-a");
    let resolvePost;
    const fetchCalls = [];
    workbench.context.fetch = async (url, options = {}) => {
      fetchCalls.push({ url: String(url), options });
      if (String(url).endsWith("/activity")) {
        return jsonResponse(activity({
          workflow: { "source-a": { status: "blocked", detail: "已暂停。" } },
          budget_requests: [{ pause_id: "pause-a", source_message_id: "source-a", reason: "模型决策次数已达到上限。" }],
        }));
      }
      return new Promise(resolve => {
        resolvePost = () => resolve(jsonResponse({ pause_id: "pause-a", decision: "continue" }));
      });
    };
    await workbench.run("refreshActivity()");
    const card = cardByPause(workbench.document, "pause-a");
    assert(card, "缺少旧团队的额度暂停卡片");
    assert(findByClass(card, "budget-continue"), "缺少继续决定按钮");
    const pendingDecision = findByClass(card, "budget-continue").onclick();
    workbench.run(`
      state.team="team-b"; state.generation+=1;
      state.budgetRequests=[{pause_id:"pause-b",source_message_id:"source-b",reason:"模型累计用时已达到上限。"}];
      state.budgetDecisions=new Map(); state.budgetStopConfirm=new Set();
      state.workflow={"source-b":{status:"blocked",detail:"已暂停。"}};
      state.messages=[{id:"source-b",sender_id:"local-operator",kind:"assignment",text:"新团队目标",created_at:"2026-12-19T08:00:00Z",seq:1}];
      state.goals=[{id:"goal-b",source_message_id:"source-b",status:"active",revision:1}];
      document.getElementById("budget-requests").replaceChildren();
      render();
    `);
    resolvePost();
    await pendingDecision;
    assert.equal(workbench.run("state.team"), "team-b");
    assert.deepEqual(Array.from(workbench.run("state.budgetRequests"), item => item.pause_id), ["pause-b"]);
    const newCard = cardByPause(workbench.document, "pause-b");
    assert(newCard && findByClass(newCard, "budget-continue").disabled === false);
    assert.equal(fetchCalls.filter(call => call.options.method === "POST").length, 1);
    assert.equal(fetchCalls.filter(call => call.url.endsWith("/activity")).length, 1, "旧团队的迟到响应不得触发新团队刷新");
    assert.equal(workbench.run("state.budgetDecisions.get('pause-a')"), undefined);
  });

  await expectScenario("blocked 工作流显示额度状态并抑制旧阶段、进展与恢复提示", async () => {
    const workbench = setupWorkbench();
    workbench.context.activityResponse = activity({
      workflow: {
        "source-1": {
          status: "blocked",
          detail: "模型额度已耗尽，本目标已暂停，等待你决定是否追加一轮或停止。",
          model_activity: {
            phase: "reasoning",
            started_at: "2026-12-19T08:00:00Z",
            last_output_at: "2026-12-19T08:00:10Z",
            idle_timeout_seconds: 180,
            prolonged: true,
            raw_content: "RAW_SECRET",
          },
          last_progress: { at: "2026-12-19T08:00:20Z", detail: "不应显示的旧进展。" },
          next_attempt_at: "2026-12-19T08:05:00Z",
          handoff: true,
        },
      },
      budget_requests: [{ pause_id: "pause-1", source_message_id: "source-1", reason: "模型决策次数已达到上限（8 次）。" }],
    });
    workbench.context.fetch = async () => jsonResponse(workbench.context.activityResponse);
    workbench.run(`
      state.messages=[{id:"source-1",sender_id:"local-operator",kind:"assignment",text:"兼容旧投影的任务",created_at:"2026-12-19T08:00:00Z",seq:1}];
      state.goals=[{id:"goal-1",source_message_id:"source-1",status:"active",revision:1}];
    `);
    await workbench.run("refreshActivity()");
    const messagesText = allText(workbench.document.getElementById("messages"));
    const goalsText = allText(workbench.document.getElementById("goals"));
    for (const text of [messagesText, goalsText]) {
      assert.match(text, /等待额度决定/);
      assert.match(text, /模型额度已耗尽，本目标已暂停，等待你决定是否追加一轮或停止。/);
      assert.doesNotMatch(text, /模型正在推理/);
      assert.doesNotMatch(text, /不应显示的旧进展/);
      assert.doesNotMatch(text, /系统正在恢复/);
      assert.doesNotMatch(text, /下一次尝试/);
      assert.doesNotMatch(text, /RAW_SECRET/);
    }
    workbench.run(`state.workflow={"source-1":{status:"blocked"}}; render();`);
    for (const id of ["messages", "goals"]) {
      const text = allText(workbench.document.getElementById(id));
      assert.match(text, /模型决策次数已达到上限（8 次）。/);
      assert.doesNotMatch(text, /额度暂停：|[；;]/);
    }
    workbench.context.activityResponse = activity({
      workflow: { "source-1": { status: "finished", detail: "工作已结束。" } },
      budget_requests: [],
    });
    workbench.run(`
      state.goals=[{id:"goal-1",source_message_id:"source-1",status:"failed",revision:1,
        terminal:{reason:"用户选择停止本目标，已保留记录和成果。"}}];
    `);
    await workbench.run("refreshActivity()");
    assert.equal(workbench.document.getElementById("budget-section").hidden, true, "处理后应隐藏额度区域");
    assert.doesNotMatch(allText(workbench.document.getElementById("goals")), /等待额度决定/);
    assert.match(allText(workbench.document.getElementById("goals")), /用户选择停止本目标/);
  });
})();
