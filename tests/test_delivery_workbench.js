const vm = require('vm'), assert = require('assert');
class E {
  constructor(tag='div') { this.tag=tag; this.children=[]; this.value=''; this.hidden=false; this.disabled=false; this.textContent=''; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children=[...items]; }
  setAttribute() {}
  addEventListener() {}
}
const nodes=new Map();
const document={getElementById(id){ if(!nodes.has(id)) nodes.set(id,new E()); return nodes.get(id); }, createElement(tag){return new E(tag);}};
let requests=[];
const fetch=async (url, options={}) => { requests.push({url,options}); return {ok:true,status:200,json:async()=>options.method==='POST'?{id:'request-1',status:'queued'}:{tasks:[]}}; };
const context=vm.createContext({document,fetch,crypto:{randomUUID:()=> 'unique-id'},console,Map,Set,URL,EventSource:function(){}});
require('./workbench_scripts.cjs')(context);
(async()=>{
  await vm.runInContext(`(async()=>{
    state.team='team'; state.actor='local-operator'; state.generation=1;
    state.deliveryTasks=[{id:'task12345',goal_id:'goal',goal_status:'active',owner_id:'owner',reviewer_id:'reviewer',revision:2,status:'ready',request:null}];
    renderDeliveries();
    const row=$('delivery-list').children[0];
    if (row.children[0].textContent.indexOf('task1234')<0) throw Error('missing task');
    const action=row.children.find(x=>x.tag==='details');
    if (!action || action.open || !action.children[0].textContent.includes('提前送审')) throw Error('manual action is not optional');
    const fields=action.children.filter(x=>x.tag==='textarea' || x.tag==='input');
    fields[0].value='out/a.txt\\nout/b.txt'; fields[0].oninput(); fields[1].value='check'; fields[1].oninput();
    await action.children.find(x=>x.tag==='button').onclick();
  })()`,context);
  const post=requests.find(r=>r.options.method==='POST');
  const body=JSON.parse(post.options.body);
  assert.deepStrictEqual(body.paths,['out/a.txt','out/b.txt']); assert.strictEqual(body.expected_revision,2); assert.strictEqual(body.note,'check'); assert.strictEqual(body.request_id,'unique-id');
  assert(post.url.endsWith('/teams/team/tasks/task12345/delivery-requests'));
  vm.runInContext(`state.deliveryTasks=[{id:"task12345",goal_id:"g",goal_status:"active",owner_id:"owner",
    reviewer_id:"reviewer",revision:2,status:"ready",execution:{status:"replanning",detail:"正在安排下一步"}}];
    renderDeliveries();`,context);
  const text = node => [node.textContent, ...node.children.map(text)].join(" ");
  const delivery = text(document.getElementById("delivery-list"));
  assert.match(delivery, /重新规划/);
  assert.match(delivery, /正在安排下一步/);
  assert.match(delivery, /尚未提交/);
  vm.runInContext(`state.goals=[{id:"active",source_message_id:"source",status:"active",revision:1,delivery_plan:[
    {key:"code",name:"开发",owner_id:"dev",reviewer_id:"lead",state:"confirming",depends_on:[],required:true},
    {key:"test",name:"测试",owner_id:"qa",reviewer_id:"lead",state:"registered",depends_on:["code"],status:"waiting_dependencies",required:true},
    {key:"release",name:"发布",owner_id:"pkg",reviewer_id:"lead",state:"waiting_registration",depends_on:["test"],required:true}
  ]}]; renderGoals();`,context);
  const plan = text(document.getElementById("goals"));
  assert.match(plan, /开发.*待确认/);
  assert.match(plan, /测试.*等待.*版本/);
  assert.match(plan, /发布.*等待.*测试.*登记/);
  assert.match(plan, /负责人.*主审/);
  assert(!plan.includes("undefined"));
  vm.runInContext(`state.environmentRequests=[{dependency:"docker",action:"请启动 Docker Desktop",affected:2,
    condition:"系统复检后自动继续",next_check_at:"2026-12-18T09:11:22Z",expires_at:"2026-12-18T10:00:00Z"}];
    renderAttention();`,context);
  assert.equal(document.getElementById("attention").textContent,"1");
  const environment = text(document.getElementById("environment-list"));
  assert.match(environment,/启动 Docker/);
  assert.match(environment,/自动继续/);
  assert.match(environment,/2 项/);
  vm.runInContext("state.environmentRequests=[]; renderAttention();",context);
  assert(document.getElementById("environment-section").hidden);
  assert.equal(document.getElementById("attention").textContent,"");
  vm.runInContext(`resetDeliveries(); state.deliveryTasks=[{id:'task12345',goal_id:'goal',goal_status:'active',owner_id:'owner',
    reviewer_id:'reviewer',revision:2,status:'waiting_dependencies',request:null}]; renderDeliveries();
    if($('delivery-list').children[0].children.some(x=>x.tag==='details'||x.tag==='button'))
      throw Error('unavailable manual controls should not distract the user');`,context);
  await vm.runInContext(`(async () => {
    state.workflow = {};
    state.actor = 'local-operator';
    state.team = 'team';
    state.generation = 10;
    state.questionsDirty = false;
    const task = state.deliveryTasks[0];
    renderMessages = renderGoals = renderNavigation = renderAttention = () => {};
    let queries = 0;
    const notices = [];
    notice = message => notices.push(message);
    api = async path => {
      if (path.endsWith('/activity'))
        return {members: [], assignments: {}, version: 1, workflow: {a: {status: 'replanning'}}};
      if (!path.endsWith('/delivery-requests')) throw Error('Unexpected request');
      if (!queries++) throw Error('temporary failure');
      return {tasks: [{...task, execution: {status: 'replanning', detail: '重新安排中'}}]};
    };
    for (let i = 0; i < 3; i++) {
      await refreshActivity();
      await Promise.resolve();
    }
    if (queries !== 2) throw Error('A lost execution refresh must retry once even with an unchanged workflow');
    if (state.deliveryTasks[0].execution?.detail !== '重新安排中')
      throw Error('Execution state must survive a local re-render');
    if (notices.some(message => message.includes('temporary failure')))
      throw Error('Transient refresh errors should not replace user notices');
    // The first full fetch can fail before the page has cached any tasks.
    resetDeliveries();
    notices.length = 0;
    queries = 0;
    await refreshDeliveries(state.team, state.generation);
    if (!$('delivery-section').hidden && $('delivery-list').children.length)
      throw Error('A failed initial fetch must not fabricate tasks');
    await refreshActivity();
    await Promise.resolve();
    if (queries !== 2 || state.deliveryTasks[0]?.id !== task.id)
      throw Error('Recover an initial failure even with no cached tasks or workflow change');
    if (notices.length) throw Error('Do not put temporary server errors in user notices');

    // A newer full read supersedes a stale reply, including a late error.
    let rejectOld;
    api = () => new Promise((_, reject) => { rejectOld = reject; });
    const old = refreshDeliveries(state.team, state.generation);
    api = async () => ({tasks: [{...task, revision: 3}]});
    await refreshDeliveries(state.team, state.generation);
    rejectOld(new Error('stale'));
    await old;
    if (state.deliveryTasks[0].revision !== 3 || !$('delivery-refresh-state').hidden)
      throw Error('A stale error overwrote current task state');
  })()`, context);
  vm.runInContext(`state.actor='member'; renderDeliveries(); if (!$('delivery-section').hidden) throw Error('member can see operator area');`,context);
  console.log('delivery workbench smoke: PASS');
})().catch(e=>{console.error(e);process.exitCode=1;});
