const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

(async () => {
class Element {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.listeners = {};
    this.style = {};
    this.className = '';
    this.textContent = '';
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.checked = false;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.scrollTop = 0;
  }

  append(...nodes) {
    for (const node of nodes) {
      if (!node || typeof node !== 'object') continue;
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
    return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
  }

  addEventListener(type, listener) {
    (this.listeners[type] ||= []).push(listener);
  }

  focus() {}
  querySelector() { return null; }
  remove() {
    const siblings = this.parentNode.children;
    siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }
  replaceWith(next) {
    const siblings = this.parentNode.children;
    siblings[siblings.indexOf(this)] = next;
    next.parentNode = this.parentNode;
    this.parentNode = null;
  }

  get isConnected() {
    let node = this;
    while (node.parentNode) node = node.parentNode;
    return node === this.ownerDocument?.body;
  }
}

function allText(node) {
  return [node.textContent || '', ...node.children.map(allText)].join('');
}

function findAll(node, predicate, matches = []) {
  if (predicate(node)) matches.push(node);
  for (const child of node.children) findAll(child, predicate, matches);
  return matches;
}

function findByClass(node, className) {
  return findAll(node, item => String(item.className).split(/\s+/).includes(className))[0] || null;
}

function createWorkbench(nowIso = '2026-12-19T04:00:00Z') {
  const document = {
    hidden: false,
    activeElement: null,
    body: new Element('body'),
    addEventListener() {},
    createElement(tag) {
      const node = new Element(tag);
      node.ownerDocument = document;
      return node;
    },
    createElementNS(_, tag) {
      return document.createElement(tag);
    },
    querySelectorAll(selector) {
      if (selector !== '[data-work-live]') return [];
      return findAll(document.body, item => item.getAttribute('data-work-live') !== null);
    },
    getElementById(id) {
      const existing = findAll(document.body, item => item.id === id)[0];
      if (existing) return existing;
      const node = document.createElement('div');
      node.id = id;
      document.body.append(node);
      return node;
    },
  };
  const intervals = new Map();
  let nextInterval = 1;
  const fetchCalls = [];
  const context = {
    console,
    document,
    now: Date.parse(nowIso),
    Map,
    Set,
    URL,
    crypto: {randomUUID: (() => { let next = 0; return () => `request-${++next}`; })()},
    setInterval(callback, delay) {
      const id = nextInterval++;
      intervals.set(id, {callback, delay});
      return id;
    },
    clearInterval(id) {
      intervals.delete(id);
    },
    activityResponse: null,
    fetch: async (url, options = {}) => {
      fetchCalls.push({url, options});
      if (String(url).endsWith('/activity') && context.activityResponse) {
        return {ok: true, status: 200, json: async () => context.activityResponse};
      }
      return {ok: true, status: 200, json: async () => ({})};
    },
  };
  vm.createContext(context);
  vm.runInContext('Date.now = () => now;', context);
  require('./workbench_scripts.cjs')(context);
  const run = source => vm.runInContext(source, context);
  run(`state.team='t'; state.actor='local-operator'; state.lead='lead'; state.generation=1;
    state.participants=[{id:'local-operator',name:'用户'},{id:'lead',name:'负责人',role_id:'lead',status:'running'},
      {id:'qa',name:'质量审核',role_id:'qa',status:'running'}];
    state.questions=[]; state.goals=[]; state.assignments={}; state.promotions={}; state.promotable=[];
    state.deliveryTasks=[]; state.deliveryLoad=null; state.executionDirty=false; state.activityVersion=1;`);

  function advanceTo(iso) {
    context.now = Date.parse(iso);
    for (const interval of [...intervals.values()]) interval.callback();
  }

  return {context, document, intervals, fetchCalls, run, advanceTo};
}

function renderMessageWork(workbench, work, options = {}) {
  workbench.context.work = work;
  workbench.context.message = {
    id: 'source',
    sender_id: options.sender_id || 'local-operator',
    kind: 'assignment',
    text: '实现任务',
    created_at: '2026-12-19T03:59:00Z',
  };
  workbench.run(`state.goals=[{id:'goal',source_message_id:'source',status:'active',revision:1}];
    state.workflow={source:work}; var rendered=renderMessage(message);
    document.body.replaceChildren(rendered);`);
  return workbench.run('rendered');
}

function renderExecutionWork(workbench, work, options = {}) {
  workbench.context.executionWork = work;
  workbench.run(`state.deliveryTasks=[{id:'task1',goal_id:'goal1',goal_status:'${options.goal_status || 'active'}',
    owner_id:'lead',reviewer_id:'qa',revision:1,status:'pending_review',request:null,execution:executionWork}];
    state.deliveryDrafts=new Map(); renderDeliveries();`);
  return workbench.document.getElementById('execution-task1');
}

function activityOf(node) {
  return findByClass(node, 'model-activity');
}

function fieldText(node, name) {
  const field = findAll(node, item => item.getAttribute('data-activity-field') === name)[0];
  return field ? field.textContent : null;
}

function modelActivity(overrides = {}) {
  return {
    phase: 'reasoning',
    started_at: '2026-12-19T04:00:00Z',
    last_output_at: '2026-12-19T04:01:00Z',
    idle_timeout_seconds: 180,
    prolonged: false,
    repetitive: false,
    ...overrides,
  };
}

for (const [phase, label] of [
  ['waiting', '等待模型首个有效响应'],
  ['reasoning', '模型正在推理'],
  ['answer', '模型正在生成回答'],
  ['tool', '模型正在生成工具参数'],
]) {
  const wb = createWorkbench('2026-12-19T04:00:10Z');
  const node = renderMessageWork(wb, {
    status: 'running',
    detail: '安全执行说明。',
    role_id: 'lead',
    model_activity: modelActivity({
      phase,
      last_output_at: phase === 'waiting' ? null : '2026-12-19T04:00:09Z',
      raw_content: 'RAW_MODEL_CONTENT_SECRET',
      tool_arguments: 'RAW_TOOL_ARGUMENTS_SECRET',
    }),
  });
  const text = allText(node);
  assert(text.includes(label), `模型阶段 ${phase} 必须显示明确中文状态`);
  assert(text.includes('安全执行说明。'), '已有安全状态说明仍应保留');
  assert(!text.includes('RAW_MODEL_CONTENT_SECRET'), '不得展示原始模型内容');
  assert(!text.includes('RAW_TOOL_ARGUMENTS_SECRET'), '不得展示原始工具参数');
  assert(!/NaN|Invalid Date|undefined/.test(text), '耗时和余量不得出现无效占位文本');
  assert(activityOf(node), '模型活动必须渲染为独立状态块');
}

{
  const wb = createWorkbench('2026-12-19T04:02:06Z');
  let node = renderMessageWork(wb, {
    status: 'running',
    detail: '等待模型返回。',
    model_activity: modelActivity({
      phase: 'waiting',
      started_at: '2026-12-19T12:00:00+08:00',
      last_output_at: null,
    }),
  });
  let text = allText(node);
  assert(text.includes('等待模型首个有效响应'));
  assert(text.includes('已等待 126 秒'), '应按绝对时刻计算已等待时长');
  assert(text.includes('等待输出还剩 54 秒'), '180 秒阈值下已等 126 秒应剩 54 秒');
  assert(text.includes('超过 180 秒无有效输出将自动恢复'), '应说明自动恢复边界');
  assert(!text.includes('失败'), '等待恢复过程不应被表述为失败');

  const utc = createWorkbench('2026-12-19T04:02:06Z');
  node = renderMessageWork(utc, {
    status: 'running',
    detail: '等待模型返回。',
    model_activity: modelActivity({
      phase: 'waiting',
      started_at: '2026-12-19T04:00:00Z',
      last_output_at: null,
    }),
  });
  assert(allText(node).includes('已等待 126 秒'), '不同时区书写的同一时刻应得到相同时长');

  const prolonged = createWorkbench('2026-12-19T04:07:01Z');
  node = renderMessageWork(prolonged, {
    status: 'running',
    detail: '仍在等待。',
    model_activity: modelActivity({
      phase: 'reasoning',
      started_at: '2026-12-19T12:00:00+08:00',
      last_output_at: '2026-12-19T12:07:00+08:00',
      prolonged: true,
    }),
  });
  text = allText(node);
  assert(text.includes('模型正在推理') && text.includes('本次响应用时较长') && !text.includes('长时间无有效输出'),
    '持续七分钟且一秒前刚有输出时，不能误报为停滞');
  const panel = activityOf(node);
  assert(panel.className.includes('prolonged'), '长时状态应有独立视觉标记');
  assert(text.includes('已持续 7 分 1 秒') && text.includes('等待输出还剩 179 秒'));
  assert(!panel.className.includes('blocked') && !panel.className.includes('failed'),
    '长推理视觉样式不得等同于阻塞或失败');
}

{
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  const node = renderMessageWork(wb, {
    status: 'running',
    detail: '模型正在整理结果。',
    model_activity: modelActivity({
      phase: 'reasoning',
      started_at: '2026-12-19T12:00:00+08:00',
      last_output_at: '2026-12-19T12:01:00+08:00',
      idle_timeout_seconds: 180,
    }),
  });
  const panel = activityOf(node);
  assert(panel, '运行中应显示模型活动块');
  assert.equal(fieldText(panel, 'elapsed'), '已持续 90 秒');
  assert.equal(fieldText(panel, 'idle'), '距上次有效输出 30 秒');
  assert.equal(fieldText(panel, 'remaining'), '等待输出还剩 150 秒 · 超过 180 秒无有效输出将自动恢复');
  assert.equal(wb.intervals.size, 1, '应只注册一个共享秒级计时器');
  assert.equal([...wb.intervals.values()][0].delay, 1000);

  const elapsedNode = findAll(panel, item => item.getAttribute('data-activity-field') === 'elapsed')[0];
  const idleNode = findAll(panel, item => item.getAttribute('data-activity-field') === 'idle')[0];
  const remainingNode = findAll(panel, item => item.getAttribute('data-activity-field') === 'remaining')[0];
  const beforeFetch = wb.fetchCalls.length;
  const focused = new Element('input');
  wb.document.body.append(focused);
  wb.document.activeElement = focused;

  wb.advanceTo('2026-12-19T04:01:31Z');
  assert.equal(fieldText(panel, 'elapsed'), '已持续 91 秒');
  assert.equal(fieldText(panel, 'idle'), '距上次有效输出 31 秒');
  assert.equal(fieldText(panel, 'remaining'), '等待输出还剩 149 秒 · 超过 180 秒无有效输出将自动恢复');
  assert.strictEqual(activityOf(node), panel, '每秒更新不得重建活动容器');
  assert.strictEqual(findAll(panel, item => item.getAttribute('data-activity-field') === 'elapsed')[0], elapsedNode,
    '秒级更新应原位修改时长文本');
  assert.strictEqual(findAll(panel, item => item.getAttribute('data-activity-field') === 'idle')[0], idleNode);
  assert.strictEqual(findAll(panel, item => item.getAttribute('data-activity-field') === 'remaining')[0], remainingNode);
  assert.strictEqual(wb.document.activeElement, focused, '逐秒更新不得导致焦点丢失');
  assert.equal(wb.fetchCalls.length, beforeFetch, '逐秒更新不得触发网络请求');
  assert.equal(wb.intervals.size, 1, '多个活动视图仍复用一个计时器');

  wb.advanceTo('2026-12-19T04:04:00Z');
  assert.equal(fieldText(panel, 'elapsed'), '已持续 240 秒');
  assert.equal(fieldText(panel, 'idle'), '距上次有效输出 180 秒');
  assert.equal(fieldText(panel, 'remaining'), '无有效输出已满 180 秒，系统将自动恢复');
  wb.advanceTo('2026-12-19T04:04:01Z');
  assert.equal(fieldText(panel, 'remaining'), '已超过 180 秒无有效输出，系统将自动恢复');
  assert(!allText(panel).includes('失败'), '达到自动恢复时限仍不得显示失败结论');
  assert(!allText(panel).includes('-'), '过限后不得显示负剩余时间');
}

{
  const wb = createWorkbench('2026-12-19T04:01:20Z');
  let node = renderMessageWork(wb, {
    status: 'running',
    detail: '仍在生成。',
    model_activity: modelActivity({
      phase: 'answer',
      last_output_at: '2026-12-19T04:01:10Z',
      prolonged: true,
      repetitive: true,
      repeated_text: 'REPEATED_RAW_SECRET',
    }),
  });
  let text = allText(node);
  assert(text.includes('模型正在生成回答'));
  assert(text.includes('本次响应用时较长'));
  assert(text.includes('模型输出重复'));
  assert(!text.includes('REPEATED_RAW_SECRET'), '重复检测不得展示原始输出内容');

  const wbClean = createWorkbench('2026-12-19T04:01:20Z');
  node = renderMessageWork(wbClean, {
    status: 'running',
    detail: '仍在生成。',
    model_activity: modelActivity({phase: 'tool', last_output_at: '2026-12-19T04:01:10Z'}),
  });
  text = allText(node);
  assert(!text.includes('本次响应用时较长'));
  assert(!text.includes('模型输出重复'));
  assert(text.includes('模型正在生成工具参数'));
}

{
  const wb = createWorkbench('2026-12-19T04:02:15Z');
  const node = renderMessageWork(wb, {
    status: 'running',
    detail: '正在核对结果。',
    model_activity: modelActivity({
      phase: 'reasoning',
      started_at: '2026-12-19T04:00:00Z',
      last_output_at: '2026-12-19T04:02:05Z',
    }),
    last_progress: {
      at: '2026-12-19T12:02:00+08:00',
      detail: '  已保存测试报告，等待审核。  ',
    },
  });
  let text = allText(node);
  assert(text.includes('最近进展：已保存测试报告，等待审核。'), '应展示后端提供的固定安全摘要');
  assert(text.includes('15 秒前'), '最近进展应显示相对时长');
  const progress = findByClass(node, 'activity-progress');
  assert(progress, '最近进展应有独立可更新的容器');
  wb.advanceTo('2026-12-19T04:02:16Z');
  assert(allText(progress).includes('16 秒前'), '最近进展时长应逐秒原位更新');
  assert.strictEqual(findByClass(node, 'activity-progress'), progress);
}

{
  const wb = createWorkbench('2026-12-19T04:10:00Z');
  const node = renderMessageWork(wb, {
    status: 'retrying',
    detail: '已保存进度，系统将自动继续。',
    next_attempt_at: '2026-12-19T04:10:54Z',
    model_activity: modelActivity({
      phase: 'reasoning',
      started_at: '2026-12-19T04:09:00Z',
      last_output_at: null,
      raw_content: 'STALE_RECOVERY_CONTENT',
    }),
    last_progress: {at: '2026-12-19T04:09:50Z', detail: '已保留当前修改。'},
  });
  let text = allText(node);
  assert(text.includes('正在恢复') && text.includes('系统正在恢复'), '恢复态必须明确区别于模型生成');
  assert(text.includes('剩余 54 秒'), '应展示距离下一次自动尝试的剩余时间');
  assert(text.includes('下一次尝试'), '应保留绝对的下一次尝试时间语义');
  assert(!text.includes('模型正在推理'), '恢复时应抑制旧模型活动投影');
  assert(!text.includes('STALE_RECOVERY_CONTENT'), '恢复态不得展示旧原始内容');
  assert(text.includes('已保留当前修改。'), '恢复期间仍可展示最近安全进展');
  const recovery = findByClass(node, 'recovering');
  assert(recovery, '恢复态应有独立可更新的容器');
  assert.equal(fieldText(recovery, 'recovery'), '剩余 54 秒');
  assert.equal(wb.intervals.size, 1, '恢复倒计时应复用共享计时器');

  wb.advanceTo('2026-12-19T04:10:54Z');
  assert.equal(fieldText(recovery, 'recovery'), '已到计划尝试时间，即将继续');
  assert(!allText(recovery).includes('剩余 0 秒'), '到期时不得显示剩余 0 秒');
  assert(!allText(node).includes('失败'));
  wb.advanceTo('2026-12-19T04:10:55Z');
  assert.equal(fieldText(recovery, 'recovery'), '已到计划尝试时间，即将继续');

  const malformed = createWorkbench('2026-12-19T04:10:00Z');
  const missingTarget = renderMessageWork(malformed, {
    status: 'retrying',
    detail: '等待系统继续。',
    next_attempt_at: 'not-a-time',
  });
  text = allText(missingTarget);
  assert(text.includes('系统正在恢复') && text.includes('等待系统自动继续'));
  assert(!/NaN|Invalid Date|not-a-time/.test(text), '非法恢复时间不得出现在界面');
}

{
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  const node = renderExecutionWork(wb, {
    status: 'running',
    detail: '正在实现页面。',
    model_activity: modelActivity({
      phase: 'tool',
      started_at: '2026-12-19T04:00:00Z',
      last_output_at: '2026-12-19T04:01:00Z',
    }),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '已生成路由草稿。'},
  });
  let text = allText(node);
  assert(text.includes('模型正在生成工具参数'));
  assert(text.includes('已持续 90 秒') && text.includes('等待输出还剩 150 秒'));
  assert(text.includes('已生成路由草稿。') && text.includes('10 秒前'));

  const recovering = createWorkbench('2026-12-19T04:10:00Z');
  const recoveryNode = renderExecutionWork(recovering, {
    status: 'retrying',
    detail: '等待自动恢复。',
    next_attempt_at: '2026-12-19T04:10:54Z',
    model_activity: modelActivity({phase: 'answer'}),
  });
  text = allText(recoveryNode);
  assert(text.includes('系统正在恢复') && text.includes('剩余 54 秒'));
  assert(!text.includes('模型正在生成回答'), '执行恢复投影不得显示旧阶段');
}

for (const status of [
  'finished', 'completed', 'delivered', 'failed', 'cancelled', 'timed_out',
  'paused', 'blocked', 'waiting_human', 'waiting_approval', 'waiting_environment',
  'waiting_dependencies', 'queued',
]) {
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  const message = renderMessageWork(wb, {
    status,
    detail: '当前安全状态。',
    model_activity: modelActivity({
      phase: 'answer',
      prolonged: true,
      raw_content: 'STALE_TERMINAL_SECRET',
    }),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '不应显示的旧进展。'},
  });
  let text = allText(message);
  assert(!text.includes('模型正在生成回答'), `${status} 不得显示旧模型阶段`);
  assert(!text.includes('本次响应用时较长'), `${status} 不得显示旧长时提示`);
  assert(!text.includes('不应显示的旧进展。'), `${status} 不得显示旧最近进展`);
  assert(!text.includes('STALE_TERMINAL_SECRET'));

  const execution = renderExecutionWork(wb, {
    status: 'running',
    detail: '不应渲染的终态执行。',
    model_activity: modelActivity(),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '终态执行旧进展。'},
  }, {goal_status: 'completed'});
  text = allText(execution);
  assert(!text.includes('模型正在推理') && !text.includes('终态执行旧进展。'),
    '目标终态的执行投影不得显示旧活动');

  const pausedExecution = renderExecutionWork(wb, {
    status: 'paused',
    detail: '模型服务已暂停。',
    model_activity: modelActivity(),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '暂停执行旧进展。'},
  });
  text = allText(pausedExecution);
  assert(!text.includes('模型正在推理') && !text.includes('暂停执行旧进展。'),
    '暂停的任务执行不得显示旧活动');
}

{
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  wb.context.work = {
    status: 'finished',
    detail: '历史运行记录。',
    records: [{role_id: 'lead', at: '2026-12-19T04:00:00Z', detail: '曾保存进度。'}],
    model_activity: modelActivity(),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '历史旧进展。'},
  };
  wb.context.message = {
    id: 'source', sender_id: 'local-operator', kind: 'assignment', text: '任务', created_at: '2026-12-19T03:59:00Z',
  };
  wb.run(`state.goals=[{id:'goal',source_message_id:'source',status:'completed',revision:1}];
    state.workflow={source:work}; var historical=renderMessage(message);`);
  const text = allText(wb.run('historical'));
  assert(text.includes('历史运行记录') && text.includes('曾保存进度。'));
  assert(!text.includes('模型正在推理') && !text.includes('历史旧进展。'));
}

{
  const invalidActivities = [
    undefined,
    null,
    {},
    {phase: 'raw_phase_secret', started_at: '2026-12-19T04:00:00Z', last_output_at: null, idle_timeout_seconds: 180},
    modelActivity({started_at: 'bad-time'}),
    modelActivity({started_at: null}),
    modelActivity({idle_timeout_seconds: 0}),
    modelActivity({idle_timeout_seconds: -5}),
    modelActivity({idle_timeout_seconds: '180'}),
    modelActivity({idle_timeout_seconds: null}),
  ];
  for (const activity of invalidActivities) {
    const wb = createWorkbench('2026-12-19T04:01:30Z');
    const node = renderMessageWork(wb, {
      status: 'running',
      detail: '已有安全说明。',
      model_activity: activity,
    });
    const text = allText(node);
    assert(text.includes('已有安全说明。'), '无效模型投影不能破坏原有工作流卡片');
    assert(!text.includes('raw_phase_secret') && !/NaN|Invalid Date|undefined|Infinity/.test(text),
      '无效模型投影不得制造原始内容或无效文本');
    assert(!findByClass(node, 'model-activity'), '无效模型投影应停用活动层');
  }

  const fallback = createWorkbench('2026-12-19T04:01:30Z');
  const fallbackNode = renderMessageWork(fallback, {
    status: 'running',
    detail: '有效说明。',
    model_activity: modelActivity({
      started_at: '2026-12-19T04:01:00Z',
      last_output_at: 'not-a-time',
      idle_timeout_seconds: 180,
    }),
  });
  const fallbackText = allText(fallbackNode);
  assert(fallbackText.includes('已持续 30 秒'));
  assert(!fallbackText.includes('距上次有效输出'), '非法最近输出时间应回退为首个响应等待起点');
  assert(fallbackText.includes('等待输出还剩 150 秒'));

  const future = createWorkbench('2026-12-19T04:00:00Z');
  const futureNode = renderMessageWork(future, {
    status: 'running',
    detail: '时钟偏差说明。',
    model_activity: modelActivity({
      started_at: '2026-12-19T04:00:05Z',
      last_output_at: '2026-12-19T04:00:06Z',
      idle_timeout_seconds: 180,
    }),
  });
  const futureText = allText(futureNode);
  assert(futureText.includes('已持续 0 秒') && futureText.includes('等待输出还剩 180 秒'));
  assert(!futureText.includes('-'), '未来时间戳不得产生负时长');

  for (const lastProgress of [
    null,
    {},
    {at: 'bad-time', detail: '不应显示'},
    {at: null, detail: '不应显示'},
    {at: '2026-12-19T04:01:20Z', detail: '   '},
    {at: '2026-12-19T04:01:20Z', detail: {raw: '不应显示'}},
  ]) {
    const wb = createWorkbench('2026-12-19T04:01:30Z');
    const node = renderMessageWork(wb, {
      status: 'running',
      detail: '安全说明。',
      last_progress: lastProgress,
    });
    assert(!allText(node).includes('最近进展：'), '无效最近进展不得显示');
    assert(!allText(node).includes('不应显示'));
  }

  const progressOnly = createWorkbench('2026-12-19T04:01:30Z');
  const progressNode = renderMessageWork(progressOnly, {
    status: 'running',
    detail: '无详细流式阶段。',
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '已核对接口。'},
  });
  assert(allText(progressNode).includes('最近进展：已核对接口。') && allText(progressNode).includes('10 秒前'),
    '没有模型阶段时仍可单独展示安全最近进展');
}

{
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  const initialWork = {
    status: 'running',
    detail: '模型正在处理。',
    model_activity: modelActivity(),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '已读取任务说明。'},
  };
  const node = renderMessageWork(wb, initialWork);
  wb.run(`state.generation=7; state.team='t'; state.questionsDirty=false;
    state.deliveryTasks=[]; state.deliveryLoad=null; state.executionDirty=false;
    state.messages=[]; state.goals=[]; state.workflow={source:work}; state.view='chat';
    state.environmentRequests=[]; state.assignments={}; state.promotable=[]; state.promotions={};
    var renderMessagesCalls=0, renderGoalsCalls=0, renderNavigationCalls=0;
    renderMessages=()=>{renderMessagesCalls++};
    renderGoals=()=>{renderGoalsCalls++};
    renderNavigation=()=>{renderNavigationCalls++};`);
  const beforeFetch = wb.fetchCalls.length;
  wb.advanceTo('2026-12-19T04:01:32Z');
  assert.equal(wb.fetchCalls.length, beforeFetch, '秒级计时不得调用 /activity 或其他接口');
  assert.equal(wb.run('renderMessagesCalls + renderGoalsCalls + renderNavigationCalls'), 0,
    '秒级计时不得触发工作台整页或列表重绘');
  assert.equal(fieldText(activityOf(node), 'elapsed'), '已持续 92 秒');
  assert(allText(node).includes('12 秒前'));

  wb.context.activityResponse = {
    members: [
      {id: 'lead', name: '负责人', role_id: 'lead', status: 'running'},
      {id: 'qa', name: '质量审核', role_id: 'qa', status: 'running'},
    ],
    assignments: {},
    version: 1,
    promotable: [],
    promotions: {},
    environment_requests: [],
    workflow: {
      source: {
        status: 'running',
        detail: '模型正在处理。',
        model_activity: modelActivity({
          phase: 'answer',
          started_at: '2026-12-19T04:00:00Z',
          last_output_at: '2026-12-19T04:01:31Z',
        }),
        last_progress: {at: '2026-12-19T04:01:31Z', detail: '已开始生成最终回答。'},
      },
    },
  };
  const previousPanel = activityOf(node);
  await wb.run('refreshActivity()');
  assert.equal(wb.run('renderMessagesCalls'), 0, '仅活动投影变化时不得全量重建群聊消息');
  assert.equal(wb.run('renderGoalsCalls'), 0, '仅活动投影变化时不得全量重建目标区');
  assert.equal(wb.run(`state.workflow.source.model_activity.phase`), 'answer');
  const refreshed = activityOf(node);
  assert(refreshed && refreshed !== previousPanel, '仅活动块应被更新，外层消息节点保持不变');
  assert.equal(fieldText(refreshed, 'elapsed'), '已持续 92 秒', '轮询更新后应保留绝对起始时刻');
  assert.equal(fieldText(refreshed, 'idle'), '距上次有效输出 1 秒');
  assert.equal(fieldText(refreshed, 'remaining'), '等待输出还剩 179 秒 · 超过 180 秒无有效输出将自动恢复');
  assert(allText(node).includes('模型正在生成回答'));
  assert(allText(node).includes('已开始生成最终回答。'));
  wb.advanceTo('2026-12-19T04:01:33Z');
  assert.equal(wb.intervals.size, 1, '替换活动块后仍只保留一个共享计时器');
  assert.equal(fieldText(refreshed, 'elapsed'), '已持续 93 秒');
  assert.equal(fieldText(refreshed, 'idle'), '距上次有效输出 2 秒');
  assert.equal(fieldText(refreshed, 'remaining'), '等待输出还剩 178 秒 · 超过 180 秒无有效输出将自动恢复');

  await wb.run('refreshActivity()');
  assert.equal(wb.run('renderMessagesCalls'), 0, '未变化的轮询结果不应重复触发重绘');
  assert.equal(wb.run('renderGoalsCalls'), 0);

  wb.context.activityResponse = {
    ...wb.context.activityResponse,
    workflow: {
      source: {
        status: 'retrying',
        detail: '已保存进度，系统将自动继续。',
        next_attempt_at: '2026-12-19T04:02:26Z',
      },
    },
  };
  await wb.run('refreshActivity()');
  assert.equal(wb.run('renderMessagesCalls'), 1, '状态结构变化仍须走现有群聊刷新机制');
  assert.equal(wb.run('renderGoalsCalls'), 1, '状态结构变化仍须走现有目标区刷新机制');
}

{
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  const node = renderMessageWork(wb, {
    status: 'running',
    detail: '模型处理中。',
    model_activity: modelActivity(),
    last_progress: {at: '2026-12-19T04:01:20Z', detail: '已更新进展。'},
  });
  const panel = activityOf(node);
  assert.equal(panel.getAttribute('role'), 'group');
  assert(panel.getAttribute('aria-label'));
  const state = findByClass(panel, 'activity-state');
  assert(state && state.getAttribute('role') === 'status', '只有状态标题应作为礼貌播报区');
  for (const name of ['elapsed', 'idle', 'remaining', 'progress-age', 'recovery']) {
    const field = findAll(node, item => item.getAttribute('data-activity-field') === name)[0];
    if (!field) continue;
    assert.equal(field.getAttribute('aria-live'), null, '逐秒变化的时长不得作为 live region');
    assert.equal(field.getAttribute('role'), null, '逐秒变化的时长不得设置 status role');
  }
  const css = fs.readFileSync(path.join(__dirname, '../collaboration_runtime/static/workbench.css'), 'utf8');
  assert.match(css, /\.model-activity\b/, '应提供模型活动专用样式');
  assert.match(css, /\.model-activity[\s\S]{0,8000}font-variant-numeric:\s*tabular-nums/,
    '动态时长应使用等宽数字避免抖动');
  assert.match(css, /@media \(max-width: 760px\) \{[\s\S]*?\.model-activity/,
    '窄屏应提供模型活动的布局适配');
  assert.match(css, /\.model-activity\.prolonged\b/, '长时等待应有独立且非失败的视觉样式');
}

{
  const wb = createWorkbench();
  renderMessageWork(wb, {status: 'running', model_activity: modelActivity({phase: 'reasoning'})});
  wb.document.body.replaceChildren();
  wb.advanceTo('2026-12-19T04:00:01Z');
  assert.equal(wb.intervals.size, 0, '首个计时周期前切换团队也必须释放旧视图和定时器');
}

{
  // The summary can keep showing a human question throughout a second member's stream.
  const wb = createWorkbench('2026-12-19T04:01:30Z');
  const node = renderExecutionWork(wb, {status: 'reviewing', model_activity: modelActivity()});
  const workflow = {source: {status: 'waiting_human', detail: '正在等待你回答问题。'}};
  wb.context.activityResponse = {members: wb.run('agents()'), assignments: {}, version: 1, workflow};
  wb.context.nextExecution = {status: 'reviewing', model_activity: modelActivity({
    phase: 'tool', last_output_at: '2026-12-19T04:01:29Z',
  })};
  wb.run(`state.workflow = activityResponse.workflow;
    const originalAPI = api;
    var labelFetches = 0;
    api = async path => {
      if (!path.endsWith('/delivery-requests')) return originalAPI(path);
      labelFetches++;
      return {tasks: nextExecution ? [{...state.deliveryTasks[0], execution: nextExecution}] : []};
    };`);
  assert(allText(node).includes('模型正在推理'));
  await wb.run('refreshActivity()');
  assert.equal(wb.run('labelFetches'), 1, '等待人工答复不能遮蔽另一角色的工作阶段');
  assert(allText(node).includes('模型正在生成工具参数'));
  assert.equal(fieldText(activityOf(node), 'idle'), '距上次有效输出 1 秒');
  assert.equal(wb.run('state.workflow.source.status'), 'waiting_human');
  wb.context.nextExecution = null;
  await wb.run('refreshActivity()');
  assert(!activityOf(node), '并行工作结束后及时清除计时');
  await wb.run('refreshActivity()');
  assert.equal(wb.run('labelFetches'), 2, '无活跃工作时不重复刷新任务卡片');
}

console.log('stream workbench contract: PASS');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
