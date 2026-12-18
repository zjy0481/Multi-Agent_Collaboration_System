const vm = require('node:vm');
const assert = require('node:assert/strict');

class E {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.textContent = '';
    this.style = {};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute() {}
  addEventListener() {}
  focus() {}
  querySelector() { return new E(); }
}
const elements = new Map();
const document = {
  getElementById(id) { if (!elements.has(id)) elements.set(id, new E()); return elements.get(id); },
  createElement(tag) { return new E(tag); },
};
const calls = [];
const context = vm.createContext({
  document, console, Map, Set, URL,
  crypto: {randomUUID: (() => { let next = 0; return () => `request-${++next}`; })()},
  fetch: async (url, options) => {
    calls.push([url, options]);
    return {ok: true, status: 200, json: async () => ({message_id: 'new'})};
  },
});
require('./workbench_scripts.cjs')(context);
const run=s=>vm.runInContext(s,context);
run(`state.team='t';state.actor='local-operator';state.lead='lead';state.generation=1;state.promotable=['m'];state.promotions={};state.workflow={};state.participants=[{id:'local-operator',name:'用户'}];`);
const msg={id:'m',sender_id:'local-operator',kind:'chat',text:'请开发系统',created_at:'2026-01-01T00:00:00Z'};
context.msg=msg;
function texts(node) {
  return [node.textContent, ...node.children.flatMap(texts)];
}
assert(texts(run('renderMessage(msg)')).includes('转为任务'), '允许转换的群聊应提供入口');
run(`state.promotions={m:'new'}`);
assert(!texts(run('renderMessage(msg)')).includes('转为任务'), '已转换消息不应重复提供入口');
run(`state.promotions={}; msg.recipient_id='lead'`);
assert(!texts(run('renderMessage(msg)')).includes('转为任务'), '私聊不能提供入口');
run(`msg={id:'a',sender_id:'local-operator',kind:'assignment',text:'任务',created_at:'2026-01-01T00:00:00Z'};state.goals=[];state.assignments={};state.workflow={a:{status:'blocked',detail:'已保留成果',next_attempt_at:null,records:[{role_id:'lead',detail:'执行中断'}]}}`);
let output=texts(run('renderMessage(msg)'));
assert(output.includes('已保留成果'), '任务应显示运行问题');
assert(output.some(t => t.includes('执行中断')), '任务应提供运行记录');
assert(!output.some(t=>t.includes('下一次尝试')), '未排定恢复不得提示重试时间');
run(`state.goals=[{source_message_id:'a',status:'completed'}]`);
output=texts(run('renderMessage(msg)'));
assert(!output.includes('已保留成果'), '终态不得被运行状态覆盖');

run(`state.goals=[{source_message_id:'a',status:'completed',terminal:{frozen:{final_versions:[{artifact_id:'x',version:1,source_path:'release/app.zip'}]}}}]`);
output=texts(run('renderMessage(msg)'));
assert(output.includes('最终成果'), '群聊任务完成后应显示冻结成果');
assert(output.some(t=>t.includes('release/app.zip')), '成果卡应显示实际文件');

assert(output.some(t => t.includes('未附浏览器环境验收记录')), '旧成果不能推断浏览器验收通过');
run(`state.goals[0].terminal.frozen.validation_summary={checks:2,assertions:7,browser_checks:1,covered_versions:1}`);
output=texts(run('renderMessage(msg)')).join(' ');
assert(output.includes('7 项断言') && output.includes('浏览器环境 1 次'), '只展示已绑定最终版本的验证摘要');
assert(!output.includes('未附浏览器环境验收记录'));

// The summary derives only from frozen facts. No guessed "all passed" label.
run(`state.goals=[{source_message_id:'a', status:'failed', terminal:{frozen:{
  required_deliveries:[{name:'预订服务', accepted:true},{name:'并发验收',accepted:false}],
  final_versions:[{source_path:'stale.zip', version:3}]
}}}]`);
output=texts(run('renderMessage(msg)')).join(' ');
assert(output.includes('并发验收') && output.includes('未验收') && !output.includes('stale.zip'),
  '失败时应标明未验收项，不能误发历史文件');
run(`state.goals=[{source_message_id:'a',status:'completed',terminal:{frozen:{
  required_deliveries:[{name:'服务',accepted:true}],effective_task_ids:['x','y'],accepted_task_ids:['x'],
  final_versions:[{artifact_id:'z',version_id:'z1',source_path:'GUIDE.md',version:1}]
}}}]`);
output=texts(run('renderMessage(msg)')).join(' ');
assert(output.includes('必交项已验收') && output.includes('1 项其他任务未验收'), '必须区分必交项和其他工作');
assert(!output.includes('版本 ID'), '群聊不应直接展开内部版本号');
run(`state.goals=[]; state.assignments={a:'failed'}; state.workflow={a:{status:'retrying',detail:'已保留进度',
 next_attempt_at:'2026-01-01T01:00:00Z', records:[]}}`);
assert.equal(run('assignmentStatus(msg)'), '正在恢复', '恢复中的任务不应同时显示执行失败');
run(`state.participants.push({role_id:'qa',id:'review',name:'质量审核'});
 state.workflow.a.role_id='qa'`);
assert(texts(run('renderMessage(msg)')).includes('质量审核 · 正在恢复'), '当前工作应直接标明实际处理角色');
run(`state.participants.pop(); state.workflow.a.status='waiting_human'`);
assert.equal(run('assignmentStatus(msg)'), '等待答复');
const source = require('node:fs').readFileSync(require('node:path').join(__dirname,'../collaboration_runtime/static/index.html'),'utf8');
assert(source.includes('下达任务'), '首次入口应明确标为下达任务');
assert.equal(run(`taskSuggestion('请开发一个可用的预订系统')`), true, '明确派工应建议切换');
assert.equal(run(`taskSuggestion('你好，今天怎么样？')`), false, '普通聊天不应提示派工');
run(`msg={id:'sys',sender_id:'lead',recipient_id:'local-operator',kind:'progress',text:'平台执行通知：正式任务未能完成（已用尽本回合的步骤预算）。已保存检查点。请协调操作者续跑，或按现有委托流程调整安排。 续跑接口：POST /v1/sessions/abc/turns/def/retry',created_at:'2026-01-01T00:00:00Z'}`);
output=texts(run('renderMessage(msg)'));
assert(!output.some(t=>t.includes('POST /v1/')), '旧系统通知不应暴露续跑命令');
run(`msg.kind='chat'; msg.text='讨论 POST /v1/sessions/abc/turns/def/retry'`);
assert(texts(run('renderMessage(msg)')).some(t=>t.includes('POST /v1/')), '普通聊天必须保留原文');
// Terminal facts remain authoritative while bounded activity stays available as history.
run(`msg={id:'hist',sender_id:'local-operator',kind:'assignment',text:'任务',created_at:'2026-01-01T00:00:00Z'};
state.workflow={hist:{status:'retrying',detail:'系统将自动继续',records:[{role_id:'lead',detail:'已保存进度'}]}};
state.goals=[{source_message_id:'hist',status:'completed'}]`);
output=texts(run('renderMessage(msg)'));
assert(output.includes('历史运行记录') && output.some(t => t.includes('已保存进度')), '终态仍应提供历史记录');
assert(!output.includes('系统将自动继续'), '终态不能显示恢复状态');
run(`state.goals=[]; state.assignments={hist:'cancelled'};
state.workflow={hist:{status:'finished',detail:'历史运行记录。',records:[{role_id:'lead',detail:'曾等待答复。'}]}};
state.messages=[msg]; renderGoals()`);
output=texts(document.getElementById('goals'));
assert(output.includes('历史运行记录') && output.some(t=>t.includes('曾等待答复')), '登记前取消的布置仍应显示历史');
assert(!output.includes('运行状态'), '登记前取消的布置不能显示当前运行状态');
output=texts(run('renderMessage(msg)'));
assert(output.includes('历史运行记录') && !output.includes('运行状态'), '聊天卡片也应显示终态历史');
run("state.assignments.hist = 'registration_failed'");
output = texts(run("renderMessage(msg)"));
assert(output.some(s => s.includes("登记失败")) && output.includes("历史运行记录"), "未登记失败也应有终态和历史");
assert(!output.includes("补充要求"), "登记已失败的布置不能继续补充");

// Similar notices from different tasks must remain independently visible.
run(`state.view='chat'; state.peer=null; state.messages=[
  {id:'n1',sender_id:'lead',kind:'progress',notice_kind:'operation',text:'操作完成',created_at:'2026-01-01T00:00:00Z'},
  {id:'n2',sender_id:'lead',kind:'progress',notice_kind:'operation',text:'操作完成',created_at:'2026-01-01T00:00:01Z'}];
var noticeRows=[]; timelineWriter=()=>({row:key=>noticeRows.push(key),finish:()=>{}});`);
run('renderMessages()');
assert.equal(run(`noticeRows.filter(key => key.includes(':notices:')).length`), 0, '不同任务通知不能折叠');

run(`noticeRows=[]; state.messages=state.messages.map(m=>({...m,notice_kind:undefined,reply_to:'same-thread'}));
renderMessages()`);
assert.equal(run(`noticeRows.filter(key => key.includes(':notices:')).length`), 1, '同一引用下重复进展可以折叠');
run(`noticeRows=[];state.messages[1].mentions=['qa'];renderMessages()`);
assert.equal(run(`noticeRows.filter(key => key.includes(':notices:')).length`), 0, '点名请求必须逐条展示');

run(`var scopedNotice={id:'handoff',sender_id:'lead',kind:'progress',notice_kind:'task.assigned',
  mentions:['qa'],text:'任务已登记',created_at:'2026-01-01T00:00:00Z'};`);
assert(run("renderMessage(scopedNotice).className").includes("formal-notice"));
assert(!run("renderMessage({...scopedNotice,notice_kind:undefined}).className").includes("formal-notice"));
assert(!run("renderMessage({...scopedNotice,recipient_id:'qa'}).className").includes("formal-notice"));

// A closed question remains in the conversation but no longer offers an answer.
run(`msg={id:'q',sender_id:'lead',kind:'question',text:'问题',created_at:'2026-01-01T00:00:00Z'};
state.questions=[{question_id:'q',answer_message_id:null,closed_at:'2026-01-01T00:01:00Z'}]`);
assert(!texts(run('renderMessage(msg)')).includes('答复'), '已关闭问题不能继续答复');
// Closing an answer also releases current and saved reply drafts, preserving text.
run(`state.reply='q'; state.pending={request_id:'old'};
state.drafts=new Map([['lead',{reply:'q',text:'保留草稿',pending:{request_id:'old'}}]]);
applyQuestions([{question_id:'q',closed_at:'2026-01-01'}])`);
assert.equal(run('state.reply'), null);
assert.equal(run(`state.drafts.get('lead').reply`), null);
assert.equal(run(`state.drafts.get('lead').text`), '保留草稿');

run(`renderMessages=()=>{}; refreshActivity=()=>{}; notice=()=>{};state.promotions={};state.team='t /';state.generation=4`);
(async () => {
  run(`state.team='t';state.generation=1;state.peer=null;state.sending=false;state.questions=[{question_id:'race'}];
    state.reply='race';state.pending=null;state.messages=[];state.drafts=new Map();
    $('text').value='已发送的答复';$('text').style={};$('kind').value='chat';$('steer-active').checked=false;
    var resolveSend, originalApi=api; api=()=>new Promise(resolve=>{resolveSend=resolve}); renderComposer=()=>{}; notice=()=>{};`);
  const sending = run(`sendMessage({preventDefault(){}})`);
  run(`applyQuestions([{question_id:'race',answer_message_id:'answer'}]); resolveSend({message_id:'answer'})`);
  await sending;
  assert.equal(run(`$('text').value`), '', '答复成功后即使事件先到也应清除已发送草稿');
  run(`api=originalApi;state.team='t /';state.generation=4`);
  await run(`promoteMessage('m /', {disabled:false})`);
  assert.equal(calls[0][0], '/v1/teams/t%20%2F/messages/m%20%2F/promote');
  assert.equal(calls[0][1].method, 'POST');
  assert.equal(calls[0][1].body, undefined);
  assert.equal(run(`state.promotions['m /']`), 'new');

  run(`var resolveSnapshot; api=()=>new Promise(resolve=>{resolveSnapshot=resolve});
    state.team='old'; state.generation=10; state.questions=[]`);
  const pending = run('refreshQuestions()');
  run(`state.team='new'; state.generation=11; state.questions=[{question_id:'new'}];
    resolveSnapshot({questions:[{question_id:'old',closed_at:'now'}]})`);
  await pending;
  assert.equal(run('state.questions[0].question_id'), 'new', '旧团队响应不能污染新团队');
  run(`state.team='same'; state.generation=12; state.questions=[{question_id:'q1'}]`);
  const racing = run('refreshQuestions()');
  run(`state.questions.push({question_id:'q2'}); state.seq++;
    resolveSnapshot({questions:[{question_id:'q1',closed_at:'now'}]})`);
  await racing;
  assert.equal(run(`state.questions.some(q => q.question_id === 'q2')`), true, '刷新不能丢弃并发收到的问题');

  // A lost HTTP response is reconciled by a single read-only lookup, without another send.
  run(`state.team='t';state.actor='local-operator';state.lead='lead';state.generation=30;state.peer=null;
    state.sending=false;state.questions=[{question_id:'q',answer_message_id:null,closed_at:null}];
    state.reply='q';state.pending=null;state.messages=[];state.drafts=new Map();state.mentions=[];
    $('text').value='原答复正文';$('text').style={};$('kind').value='chat';$('steer-active').checked=false;
    var lostFirst=null,lostLookup=null,lostWrites=0,rejectLost=null,apiBeforeLost=api;
    api=(url,options)=>{const payload=JSON.parse(options.body);
      if(url.endsWith('/messages/receipt')){lostLookup=payload;return Promise.resolve({message_id:'q-answer'});}
      lostWrites++;lostFirst=payload;return new Promise((resolve,reject)=>{rejectLost=reject});};
    renderComposer=()=>{};refreshActivity=()=>{};renderMessages=()=>{};notice=()=>{};`);
  const lostSending = run(`sendMessage({preventDefault(){}})`);
  run(`applyQuestions([{question_id:'q',answer_message_id:'q-answer'}]); rejectLost(new Error('网络中断'))`);
  await lostSending;
  assert.equal(run('lostWrites'), 1, '响应丢失后不能自动重发答复');
  assert.equal(run('JSON.stringify(lostLookup)'), run('JSON.stringify(lostFirst)'), '后台核对原编号和正文');
  assert.equal(run(`$('text').value`), '', '核实服务器回执后自动清理对应草稿');
  assert.equal(run('state.reply'), null, '确认答复后释放旧引用');
  run('api=apiBeforeLost');

  // A same-team SSE rebuild must keep the pending answer and unrelated saved drafts.
  run(`state.team='t';state.actor='local-operator';state.lead='lead';state.generation=40;state.peer=null;
    state.sending=false;state.questions=[{question_id:'q',answer_message_id:null,closed_at:null}];
    state.reply='q';state.pending=null;state.messages=[];
    state.drafts=new Map([['lead',{text:'另一个会话草稿',kind:'chat',mentions:[],reply:null,steer:false,pending:null}]]);
    state.mentions=[];$('text').value='重连前的答复';$('text').style={};$('kind').value='chat';$('steer-active').checked=false;
    var rebuildFirst=null,rebuildRetry=null,rejectRebuild=null;
    api=(url,options)=>{
      if(url.endsWith('/snapshot')) return Promise.resolve({actor_id:'local-operator',lead_id:'lead',
        participants:[{id:'local-operator',name:'用户'}],
        messages:[{id:'q-answer-2',sender_id:'local-operator',kind:'chat',text:'重连前的答复',reply_to:'q',
          created_at:'2026-01-01T00:00:00Z',seq:9}],
        goals:[],tasks:[],questions:[{question_id:'q',answer_message_id:'q-answer-2',closed_at:null}],cursor:'9'});
      const payload=JSON.parse(options.body);
      if(url.endsWith('/messages/receipt')) return Promise.resolve({message_id:null});
      if(!rebuildFirst){rebuildFirst=payload;return new Promise((resolve,reject)=>{rejectRebuild=reject});}
      rebuildRetry=payload;return Promise.resolve({message_id:'q-answer-2'});};
    renderComposer=()=>{};refreshActivity=()=>{};refreshApprovals=()=>{};refreshDeliveries=()=>{};
    renderMessages=()=>{};renderTaskResults=()=>{};render=()=>{};restoreUnread=()=>{};setMenu=()=>{};
    stopObservation=()=>{};resetTaskResults=()=>{};resetDeliveries=()=>{};connect=()=>{};notice=()=>{};`);
  const rebuildSending = run(`sendMessage({preventDefault(){}})`);
  run(`applyQuestions([{question_id:'q',answer_message_id:'q-answer-2'}]); rejectRebuild(new Error('响应丢失'))`);
  await rebuildSending;
  await run(`loadTeam('t', true)`);
  assert.equal(run('state.messages[0].id'), 'q-answer-2', '同团队重载应更新快照消息');
  assert.equal(run(`$('text').value`), '重连前的答复', '同团队 SSE 重建不能清除待核对草稿');
  assert.equal(run('state.reply'), 'q', '同团队 SSE 重建后仍应保留原答复引用');
  assert.equal(run(`state.drafts.get('lead')?.text`), '另一个会话草稿', '同团队重建不能清除其他会话草稿');
  await run(`sendMessage({preventDefault(){}})`);
  assert.equal(run('rebuildRetry.request_id'), run('rebuildFirst.request_id'), '重连后仍须复用原请求编号');
  assert.equal(run('JSON.stringify(rebuildRetry)'), run('JSON.stringify(rebuildFirst)'), '重连后仍须发送原正文和引用');
  assert.equal(run(`$('text').value`), '', '收到原请求回执后清除已确认草稿');
  assert.equal(run(`state.drafts.get('lead')?.text`), '另一个会话草稿', '确认当前草稿不能清除其他会话草稿');

  // The receipt lookup can win the race before the original POST commits.
  for (const edited of [false, true]) {
    run(`state.team='t';state.actor='local-operator';state.generation+=1;state.peer=null;
      state.sending=false;state.questions=[{question_id:'q',answer_message_id:null,closed_at:null}];
      state.reply='q';state.pending=null;state.messages=[];state.mentions=[];
      $('text').value='晚到的回执';$('kind').value='chat';
      var finishLate, earlyLookups=0, rebuildApi=api;
      api=(url,options)=>{
        if(url.endsWith('/snapshot')) return rebuildApi(url,options);
        if(url.endsWith('/messages/receipt')) {earlyLookups++;return Promise.resolve({message_id:null});}
        return new Promise(resolve=>{finishLate=resolve;});};`);
    const late = run(`sendMessage({preventDefault(){}})`);
    await run(`loadTeam('t', true)`);
    assert.ok(run('earlyLookups') > 0);
    if (edited) run(`$('text').value='重连后新写的内容'`);
    run(`finishLate({message_id:'q-answer-2'});api=rebuildApi;`);
    await late;
    assert.equal(run(`$('text').value`), edited ? '重连后新写的内容' : '', '迟到的成功回执只清掉原草稿');
    assert.equal(run('state.pending'), null);
    assert.equal(run('state.sending'), false);
  }

  // If no SSE arrived, a failed POST was truly unsent and retry must still deliver it.
  run(`state.team='t';state.actor='local-operator';state.lead='lead';state.generation=50;state.peer=null;
    state.sending=false;state.questions=[{question_id:'q-live',answer_message_id:null,closed_at:null}];
    state.reply='q-live';state.pending=null;state.messages=[];state.drafts=new Map();state.mentions=[];
    $('text').value='尚未送达的答复';$('text').style={};$('kind').value='chat';$('steer-active').checked=false;
    var unsentFirst=null,unsentRetry=null,rejectUnsent=null;
    api=(url,options)=>{const payload=JSON.parse(options.body);
      if(url.endsWith('/messages/receipt')) return Promise.resolve({message_id:null});
      if(!unsentFirst){unsentFirst=payload;return new Promise((resolve,reject)=>{rejectUnsent=reject});}
      unsentRetry=payload;return Promise.resolve({message_id:'q-live-answer'});};
    renderComposer=()=>{};refreshActivity=()=>{};renderMessages=()=>{};notice=()=>{};`);
  const unsentSending = run(`sendMessage({preventDefault(){}})`);
  run(`rejectUnsent(new Error('网络中断'))`);
  await unsentSending;
  assert.equal(run(`$('text').value`), '尚未送达的答复', '真正未发送成功时必须保留正文');
  assert.equal(run('state.reply'), 'q-live', '真正未发送成功时必须保留答复引用');
  assert.equal(run('state.pending.request_id'), run('unsentFirst.request_id'), '真正未发送成功时应保留原请求编号');
  await run(`sendMessage({preventDefault(){}})`);
  assert.equal(run('unsentRetry.request_id'), run('unsentFirst.request_id'), '无事件确认的重试仍复用原请求编号');
  assert.equal(run('JSON.stringify(unsentRetry)'), run('JSON.stringify(unsentFirst)'), '无事件确认的重试保持原请求正文');
  assert.equal(run(`$('text').value`), '', '真正送达后清除草稿');

  // Editing after a lost response must not silently become an independent group message.
  run(`state.team='t';state.actor='local-operator';state.lead='lead';state.generation=60;state.peer=null;
    state.sending=false;state.questions=[{question_id:'q-edit',answer_message_id:null,closed_at:null}];
    state.reply='q-edit';state.pending=null;state.messages=[];state.drafts=new Map();state.mentions=[];
    $('text').value='原答复';$('text').style={};$('kind').value='chat';$('steer-active').checked=false;
    var editCalls=0,editNotice='',rejectEdit=null;
    api=(url,options)=>{if(url.endsWith('/messages/receipt')) return Promise.reject(new Error('仍离线'));
      editCalls++;return new Promise((resolve,reject)=>{rejectEdit=reject});};
    renderComposer=()=>{};refreshActivity=()=>{};renderMessages=()=>{};notice=text=>{editNotice=text;};`);
  const editSending = run(`sendMessage({preventDefault(){}})`);
  run(`applyQuestions([{question_id:'q-edit',answer_message_id:'q-edit-answer'}]);
    rejectEdit(new Error('网络中断'))`);
  await editSending;
  run(`$('text').value='改成普通聊天'; $('text').style={};`);
  await run(`sendMessage({preventDefault(){}})`);
  assert.equal(run('editCalls'), 1, '已关闭问题的编辑草稿不能绕过引用保护另发普通聊天');
  assert.equal(run(`$('text').value`), '改成普通聊天', '拒绝误发时必须保留用户新编辑的正文');
  assert.equal(run('editNotice').includes('已结束'), true, '应提示用户取消已结束问题的引用');
  // The lookup can finish after the user switches conversations and starts editing elsewhere.
  run(`state.team='t';state.actor='local-operator';state.generation=61;state.peer=null;state.sending=false;
    state.questions=[{question_id:'q-later'}];state.reply='q-later';state.pending=null;state.drafts=new Map();
    $('text').value='先前的答复';$('text').style={};state.mentions=[];var finishLookup,probeStarted;
    var waitProbe=new Promise(resolve=>probeStarted=resolve);
    api=url=>{if(!url.endsWith('/messages/receipt')) return Promise.reject(new Error('网络中断'));
      probeStarted();return new Promise(resolve=>{finishLookup=resolve});};`);
  const later = run(`sendMessage({preventDefault(){}})`);
  await run('waitProbe');
  run(`state.drafts.set(null,draft());clearDraft();state.peer='qa';$('text').value='新私信';
    finishLookup({message_id:'sent'});`);
  await later;
  assert.equal(run(`$('text').value`),'新私信','核对旧答复时不得覆盖其他会话');
  assert.equal(run('state.drafts.has(null)'),false,'只移除已收到回执且未被编辑的原草稿');
  console.log('harness contract: PASS');
})().catch(error => { console.error(error); process.exitCode = 1; });
