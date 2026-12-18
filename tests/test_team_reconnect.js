const assert = require("node:assert/strict");
const vm = require("node:vm");

class Element {
  constructor() {
    this.children = [];
    this.value = "";
    this.style = {};
    this.classList = {toggle() {}};
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute() {}
}

function workbench() {
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    },
    createElement: () => new Element(),
  };
  const context = vm.createContext({
    document, console, Map, Set, URL,
    Option: function(text, value) { Object.assign(this, {text, value}); },
    sessionStorage: {getItem: () => "old", setItem() {}, removeItem() {}},
    crypto: {randomUUID: () => "id"},
  });
  require("./workbench_scripts.cjs")(context);
  const run = source => vm.runInContext(source, context);
  const timers = [];
  context.setTimeout = callback => timers.push(callback);
  run(`
    const pollActivity = refreshActivity;
    stopObservation = closeEditors = resetTaskResults = resetDeliveries = () => {};
    renderTaskResults = render = restoreUnread = connect = () => {};
    refreshActivity = refreshApprovals = refreshDeliveries = notice = () => {};
    state.team = "old";
    state.actor = "local-operator";
    state.generation++;
    state.drafts = new Map([["x", {text: "秘密"}]]);
    $("text").value = "旧草稿";
  `);
  const calls = [];
  function respond(handler) {
    context.handler = url => { calls.push(url); return handler(url); };
    run("api = handler");
  }
  return {run, calls, timers, respond};
}

function snapshot() {
  return {actor_id: "local-operator", lead_id: "lead", participants: [], messages: [],
    goals: [], questions: [], cursor: 0};
}

async function main() {
  for (const status of [403, 404]) {
    const {run, calls, respond} = workbench();
    respond(async url => {
      if (url === "/v1/teams") return [{name: "新", team_id: "new"}];
      if (url.includes("/old/")) throw Object.assign(new Error("失效"), {status});
      return snapshot();
    });
    await run('loadTeam("old", true, 1)');
    assert.equal(run("state.team"), "new");
    assert.equal(run('$("text").value'), "");
    assert.equal(run("state.drafts.size"), 0);
    assert.equal(calls.filter(url => url.includes("/old/")).length, 1);
  }

  // A temporary outage keeps the current team and draft.
  {
    const {run, timers, respond} = workbench();
    respond(async () => { throw new Error("offline"); });
    await run('loadTeam("old", true, 1)');
    assert.equal(run("state.team"), "old");
    assert.equal(run('$("text").value'), "旧草稿");
    assert.equal(timers.length, 1);
  }

  // A failed list lookup must never resurrect or retry the invalid team.
  {
    const {run, calls, timers, respond} = workbench();
    let lists = 0;
    respond(async url => {
      if (url !== "/v1/teams") throw Object.assign(new Error("gone"), {status: 404});
      if (!lists++) throw new Error("offline");
      return [];
    });
    await run('loadTeam("old", true, 1)');
    assert.equal(run("state.team"), null);
    assert.equal(timers.length, 1);
    await timers[0]();
    assert.equal(run("state.team"), null);
    assert.equal(calls.filter(url => url.includes("/old/")).length, 1);
  }

  // Late success and failure from an old team cannot overwrite the new one.
  for (const lateStatus of [200, 404, 500]) {
    const {run, timers, respond} = workbench();
    let finish;
    respond(async url => {
      if (!url.includes("/old/")) return snapshot();
      return new Promise((resolve, reject) => {
        finish = () => lateStatus === 200 ? resolve({...snapshot(), actor_id: "bad"})
          : reject(Object.assign(new Error("old team"), {status: lateStatus}));
      });
    });
    const late = run('loadTeam("old", true, 1)');
    run("resetTeam()");
    await run('loadTeam("new")');
    finish();
    await late;
    assert.equal(run("state.team"), "new");
    assert.equal(run("state.actor"), "local-operator");
    assert.equal(timers.length, 0);
  }

  // Polling an invalid team invalidates the connection once.
  {
    const {run, calls, respond} = workbench();
    respond(async url => {
      if (url === "/v1/teams") return [];
      throw Object.assign(new Error("gone"), {status: 404});
    });
    await run("pollActivity()");
    await run("pollActivity()");
    assert.equal(run("state.team"), null);
    assert.equal(calls.filter(url => url.includes("/old/")).length, 1);
  }
  console.log("team reconnect: PASS");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
