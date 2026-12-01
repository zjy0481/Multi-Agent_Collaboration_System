const fs = require('fs'), vm = require('vm'), assert = require('assert');
class E {
  constructor(tag = 'div') { this.tag = tag; this.children = []; this.textContent = ''; this.value = ''; this.selectedOptions = []; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = [...items]; }
  setAttribute() {}
  addEventListener() {}
  querySelectorAll() { return []; }
}
const nodes = new Map();
const document = {getElementById(id) { if (!nodes.has(id)) nodes.set(id, new E()); return nodes.get(id); }, createElement(tag) { return new E(tag); }};
let stream, requests = 0;
class EventSource { constructor() { this.handlers = {}; stream = this; } addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); } emit(type, data) { for (const fn of this.handlers[type] || []) fn({data: JSON.stringify(data)}); } }
const context = vm.createContext({document, EventSource, fetch: async () => { requests++; throw Error('unexpected fetch'); }, crypto: {randomUUID: () => 'id'}, console, Map, Set, URL});
vm.runInContext(fs.readFileSync('collaboration_runtime/static/workbench.js', 'utf8').replace('loadTeams().catch((e) => notice(e.message));', ''), context);
vm.runInContext(`state.team='team'; state.actor='member'; state.generation=1; state.goals=[{id:'g',source_message_id:'m',status:'queued',revision:1}]; connect('',1); render();`, context);
const goal = (status, extra = {}) => ({id:'g', source_message_id:'m', revision:2, status, ...extra});
stream.emit('goal.activated', {goal: goal('active')});
assert.strictEqual(nodes.get('goals').children[0].children[0].textContent, '活动中');
stream.emit('goal.acceptance_updated', {goal: goal('active', {revision:3})});
assert.strictEqual(nodes.get('goals').children[0].children[2].textContent, '修订 3');
vm.runInContext(`state.actor='local-operator'`, context);
const preview = {artifact_id:'preview/a', version:1, version_id:'pv', source_path:'draft/first.md'};
stream.emit('goal.preview_published', {goal: goal('active', {candidate_previews:[preview]})});
let previewRow = nodes.get('goals').children[0];
assert.strictEqual(previewRow.children[0].textContent, '活动中');
assert.strictEqual(previewRow.children[3].textContent, '候选预览（未验收）');
assert.strictEqual(previewRow.children[4].children[0].children[0].href, '/v1/artifacts/preview%2Fa/versions/1');
assert.strictEqual(previewRow.children[4].children[0].children[0].download, 'first.md');
assert.strictEqual(requests, 0);
vm.runInContext(`state.actor='member'`, context);
stream.emit('goal.completed', {goal: goal('completed', {terminal:{frozen:{final_versions:[{artifact_id:'a/b', version:2, version_id:'v', source_path:'out/final.md'}]}}}), supplement_statuses: []});
let row = nodes.get('goals').children[0];
assert.strictEqual(row.children[0].textContent, '已完成');
assert.strictEqual(row.children[3].textContent, '最终成果');
assert.strictEqual(row.children[4].children[0].children[0].href, '/v1/artifacts/a%2Fb/versions/2');
vm.runInContext(`state.actor='local-operator'; state.goals[0].candidate_previews=[{artifact_id:'preview/a',version:1,version_id:'pv',source_path:'draft/first.md'}]; render();`, context);
row = nodes.get('goals').children[0];
assert.strictEqual(row.children[3].textContent, '候选预览（未验收）');
assert.strictEqual(row.children[5].textContent, '最终成果');
vm.runInContext(`state.actor='member'`, context);
stream.emit('goal.completed', {goal: goal('completed', {terminal:{}})});
row = nodes.get('goals').children[0];
assert.strictEqual(row.children.length, 3); // Compact authorized projection exposes no version.
assert.strictEqual(requests, 0);
console.log('goal workbench smoke: PASS');
