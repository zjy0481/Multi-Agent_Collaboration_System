// Run from the project root with playwright-core on NODE_PATH and Chrome installed.
const { chromium } = require("playwright-core");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { createInterface } = require("node:readline");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const root = path.resolve(__dirname, "..");
const tmp = path.join(root, ".tmp");
fs.mkdirSync(tmp, { recursive: true });
const run = fs.mkdtempSync(path.join(tmp, "browser-run-"));
const env = { ...process.env, TEMP: run, TMP: run, TMPDIR: run, PYTHONUTF8: "1" };
const python = process.env.PYTHON || (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const server = spawn(python, ["-B", "tests/workbench_browser_fixture.py"], {
  cwd: root, env, windowsHide: true, stdio: ["ignore", "pipe", "inherit"],
});
const port = once(createInterface({ input: server.stdout }), "line");
const operator = "test-operator-token";
const roles = [
  { role_id: "lead", name: "项目经理", prompt: "协调项目" },
  { role_id: "author", name: "内容编辑", prompt: "撰写报告" },
  { role_id: "reviewer", name: "质量审核", prompt: "审核内容" },
];
const errors = [];
let browser, url;
async function pageFor(token = operator, size = { width: 1420, height: 900 }) {
  const context = await browser.newContext({ baseURL: url, viewport: size, locale: "zh-CN" });
  const page = await context.newPage();
  page.setDefaultTimeout(4000);
  page.on("pageerror", e => errors.push(e.message));
  await page.goto("/");
  await page.locator("#token").fill(token);
  await page.locator("#login-form button").click();
  await page.locator("#workspace").waitFor();
  return page;
}
async function request(route, body, token = operator, method = body ? "POST" : "GET") {
  const response = await fetch(url + route, {
    method, headers: { Authorization: "Bearer " + token, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  assert(response.ok, route + " " + response.status);
  return response.json();
}
async function capture(page, name) {
  if (process.env.SCREENSHOTS) await page.screenshot({ path: path.join(run, name + ".png") });
}
async function check(name, test) {
  try {
    await test();
    console.log("PASS", name);
  } catch (e) {
    errors.push(name + " " + e.message);
    console.error(name, e.message);
  }
}
const file = (name, text) => ({ name, mimeType: "text/plain", buffer: Buffer.from(text) });
const id = () => crypto.randomUUID();
const button = (page, name) => page.getByRole("button", { name, exact: true });
const selectText = locator => locator.evaluate(node => {
  const selection = getSelection();
  const range = document.createRange();
  range.selectNodeContents(node);
  selection.removeAllRanges();
  selection.addRange(range);
});

async function main() {
  console.log("Browser checks", run);
  const [number] = await Promise.race([port, once(server, "exit").then(() => { throw Error("fixture failed"); })]);
  url = "http://127.0.0.1:" + Number(number);
  browser = await chromium.launch({ channel: "chrome", headless: true, env, artifactsDir: run });
  for (let attempt = 0; attempt < 80; attempt++) {
    try { if ((await fetch(url + "/health")).ok) break; } catch {}
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  await check("empty workspace, manual team, live member addition", async () => {
    const page = await pageFor();
    await capture(page, "empty");
    await page.locator("#start-team").click();
    await page.locator("#team-name").fill("手动建队");
    await page.locator("#role-name").fill("项目经理");
    assert.match(await page.locator("#role-id").inputValue(), /^[a-z][a-z0-9_-]+$/);
    await page.locator("#role-prompt").fill(roles[0].prompt);
    await page.locator("#append-role").click();
    await page.locator("#role-name").fill("作者");
    await page.locator("#role-prompt").fill("撰写文案");
    await capture(page, "editor");
    await page.locator("#save-team").click();
    await page.locator("#conversations").getByText("作者", { exact: true }).waitFor();
    await page.locator("#manage-members").click();
    await page.locator("#member-list").getByText("项目经理", { exact: true }).click();
    await page.locator("#member-list").getByText(roles[0].prompt).waitFor();
    await capture(page, "members");
    await page.locator("#add-member").click();
    await page.locator("#role-name").fill("插画师");
    await page.locator("#role-prompt").fill("画插画");
    await page.locator("#save-team").click();
    await page.locator("#conversations").getByText("插画师", { exact: true }).waitFor();
    await page.close();
  });
  const team = await request("/v1/teams", { name: "产品研发组", request_id: id(), roles });
  const base = "/v1/teams/" + team.team_id;
  const [lead, author, reviewer] = team.members.map(m => m.member_id);
  const [leadKey, authorKey, reviewerKey] = await Promise.all([lead, author, reviewer].map(async mid =>
    (await request(base + "/members/" + mid + "/credential", {})).token));
  async function openTeam() {
    const page = await pageFor();
    await page.locator("#teams").selectOption(team.team_id);
    await page.locator("#conversations").getByText("内容编辑", { exact: true }).waitFor();
    return page;
  }
  await check("a delayed anonymous 401 cannot clear a fresh login in another tab", async () => {
    const context = await browser.newContext({ baseURL: url });
    try {
      const first = await context.newPage(), second = await context.newPage();
      first.setDefaultTimeout(5000);
      second.setDefaultTimeout(5000);
      let held;
      const intercepted = new Promise(resolve => { held = resolve; });
      await first.route("**/v1/teams", route => held(route), { times: 1 });
      await first.goto("/");
      const old = await intercepted;
      await second.goto("/");
      await second.locator("#token").fill(operator);
      await second.locator("#login-form button").click();
      await first.locator("#workspace").waitFor();
      await first.locator("#text").fill("登录后的草稿");
      const handled = first.waitForResponse(response => response.status() === 401);
      await old.fulfill({status: 401, json: {detail: "Invalid local credential"}});
      await (await handled).finished();
      await first.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))));
      assert(await first.locator("#workspace").isVisible());
      assert.equal(await first.locator("#text").inputValue(), "登录后的草稿");
    } finally { await context.close(); }
  });
  await check("draft isolation, recipient hint and narrow screen navigation", async () => {
    const page = await openTeam();
    await page.locator("#assign").click();
    await page.locator("#text").fill("本周计划@");
    await page.locator("#mention-menu").getByText("内容编辑", {exact: true}).click();
    await page.locator("#conversations button").filter({hasText: "质量审核"}).click();
    assert.equal(await page.locator("#text").inputValue(), "");
    assert(await page.locator("#assign").isHidden());
    await page.locator("#text").fill("单独确认");
    await page.locator("#group").click();
    assert.equal(await page.locator("#text").inputValue(), "本周计划");
    assert.match(await page.locator("#route").textContent(), /Lead/);
    await page.setViewportSize({width: 360, height: 740});
    await capture(page, "mobile-group");
    await page.locator("#menu").click();
    await page.locator("#conversations button").filter({hasText: "质量审核"}).click();
    assert.equal(await page.locator("#text").inputValue(), "单独确认");
    await page.locator("#menu").click();
    await page.locator("#new-team").click();
    await page.locator("#team-name").fill("窄屏建队");
    await page.locator("#role-name").fill("产品经理");
    await page.locator("#role-prompt").fill("汇总进度与风险");
    await page.locator("#append-role").click();
    await page.locator("#role-id").fill("agent");
    await page.locator("#role-name").fill("交付负责人");
    await page.locator("#role-prompt").fill("跟踪项目");
    await page.locator("#save-team").click();
    await page.locator("#editor-error").getByText(/重复/).waitFor();
    await capture(page, "mobile-editor");
    assert(await page.locator("#editor-fields").evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await page.locator("#remove-role").click();
    assert.equal(await page.locator("#role-prompt").inputValue(), "汇总进度与风险");
    await page.close();
  });
  await check("group assignment, mentions, supplement, private chat, unread and mobile", async () => {
    const page = await openTeam();
    await capture(page, "group");
    await page.locator("#assign").click();
    await page.locator("#task-file").setInputFiles(file("task.md", "整理本周的研发进度和下一阶段的风险。"));
    await page.locator("#text").press("End");
    await page.locator("#text").pressSequentially("@");
    await page.locator("#mention-menu").getByText("项目经理", { exact: true }).click();
    await page.locator("#send").click();
    await button(page, "补充要求").click();
    await page.locator("#text").fill("请补充可复现的测试结果。");
    await page.locator("#steer-active").check();
    await page.locator("#send").click();
    await page.locator("#messages").getByText("请补充可复现的测试结果。", { exact: true }).waitFor();
    const messages = (await request(base + "/snapshot")).messages;
    const task = messages.find(m => m.kind === "assignment"), update = messages.find(m => m.kind === "supplement");
    assert.equal(task.text, "整理本周的研发进度和下一阶段的风险。");
    assert.deepEqual(task.mentions, [lead]);
    assert.equal(update.reply_to, task.id);
    assert(update.active_input?.length);
    await request(base + "/messages", { request_id: id(), text: "请看初稿。", recipient_id: "local-operator" }, authorKey);
    const contact = page.locator("#conversations button").filter({ hasText: "内容编辑" });
    await contact.locator(".unread").waitFor();
    await capture(page, "chat");
    await contact.click();
    await button(page, "引用").click();
    await page.locator("#text").fill("稍后回复");
    await page.locator("#send").click();
    await page.locator("#messages").getByText("稍后回复", { exact: true }).waitFor();
    assert.equal((await request(base + "/snapshot")).messages.at(-1).recipient_id, author);
    assert.equal(await contact.locator(".unread").count(), 0);
    await page.setViewportSize({ width: 390, height: 844 });
    await capture(page, "mobile");
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.close();
  });
  await check("legacy team opt-in, live observer, filters, reload, revoke, member isolation", async () => {
    const page = await openTeam();
    const send = (token, target, text) => request(base + "/messages",
      { request_id: id(), recipient_id: target, text }, token);
    await send(authorKey, reviewer, "开启前的消息");
    await page.locator("#observe").click();
    await page.locator("#observe-future").click();
    await page.locator("#observe-filters").waitFor();
    await send(authorKey, reviewer, "请核对报告第 2 节的测试数据。");
    await send(reviewerKey, author, "已经核对，建议补充样本范围。");
    await send(leadKey, reviewer, "请安排复核。");
    const log = page.locator("#timeline");
    await log.getByText("请安排复核。").waitFor();
    assert(!(await log.textContent()).includes("开启前的消息"));
    await page.locator("#filter-pair").selectOption({ index: 1 });
    assert.equal(await log.locator(".exchange").count(), 2);
    await page.reload();
    await page.locator("#teams").selectOption(team.team_id);
    await page.locator("#observe").click();
    await log.getByText("请安排复核。").waitFor();
    await capture(page, "observe");
    const settings = await request(base + "/observation");
    await request(base + "/observation", { mode: "off", expected_revision: settings.revision }, operator, "PUT");
    await page.locator("#observe-future").waitFor();
    assert(!(await log.textContent()).includes("请安排复核。"));
    await page.locator("#observe-history").click();
    await log.getByText("开启前的消息").waitFor();
    const second = await page.context().newPage();
    await second.goto("/");
    await second.locator("#workspace").waitFor();
    await second.locator("#logout").click();
    await second.locator("#token").waitFor();
    await page.locator("#token").waitFor();
    assert.equal(await log.textContent(), "");
    await second.close();
    await page.locator("#token").fill(authorKey);
    await page.locator("#login-form button").click();
    await page.locator("#workspace").waitFor();
    assert(await page.locator("#observe").isHidden());
    assert(await page.locator("#new-team").isHidden());
    assert.equal(await log.textContent(), "");
    await page.close();
  });
  await check("private progress can wake only its own recipient", async () => {
    const page = await openTeam();
    try {
      await page.locator("#conversations button").filter({hasText: "内容编辑"}).click();
      await page.locator("#kind").selectOption("progress");
      assert(await page.locator("#mention").isVisible());
      await page.locator("#mention").click();
      assert.equal(await page.locator("#mention-menu button").count(), 1);
      await page.locator("#mention-menu").getByText("内容编辑", {exact: true}).click();
      await page.locator("#text").fill("同步进展并提醒");
      await page.locator("#send").click();
      await page.locator("#messages").getByText("同步进展并提醒", {exact: true}).waitFor();
      const message = (await request(base + "/snapshot")).messages.at(-1);
      assert.equal(message.recipient_id, author);
      assert.deepEqual(message.mentions, [author]);
      assert.equal(message.kind, "progress");
    } finally { await page.close(); }
  });
  await check("a closed chat stream reconnects and replays missed messages once", async () => {
    const page = await openTeam();
    try {
      await page.route("**" + base + "/events?*", route => route.fulfill({status: 503}), {times: 1});
      const unavailable = page.waitForResponse(response => response.status() === 503);
      await page.reload();
      await unavailable;
      await request(base + "/messages", {request_id: id(), text: "临时断线期间的消息", kind: "progress"}, leadKey);
      const missed = page.locator("#messages").getByText("临时断线期间的消息", {exact: true});
      await missed.waitFor({timeout: 6500});
      assert.equal(await missed.count(), 1);
      await page.locator("#connection").getByText("实时连接").waitFor();
    } finally { await page.close(); }
  });
  await check("stream and snapshot outages recover without a click", async () => {
    const page = await openTeam();
    try {
      let attempts = 0;
      const fail = route => route.fulfill({status: 503, json: {detail: "temporary outage"}});
      await page.route("**/observation/events?*", fail, {times: 1});
      await page.route("**/observation", route => ++attempts === 2 ? fail(route) : route.continue());
      await page.locator("#observe").click();
      await page.locator("#observe-filters").waitFor();
      await page.locator("#observe-filters").waitFor({state: "hidden", timeout: 7000});
      await page.locator("#observe-filters").waitFor({timeout: 10000});
      assert(attempts >= 3);
      await selectText(page.locator("#timeline").getByText("请安排复核。"));
      await request(base + "/messages", {request_id: id(), recipient_id: author, text: "已恢复观察"}, reviewerKey);
      await page.locator("#timeline").getByText("已恢复观察").waitFor();
      assert.equal(await page.locator("#timeline").getByText("已恢复观察").count(), 1);
      assert.equal(await page.evaluate(() => String(getSelection())), "请安排复核。");
    } finally { await page.close(); }
  });
  await check("real scheduler, private clarification, answer, resume and formal event filters", async () => {
    const page = await openTeam();
    await page.locator("#assign").click();
    await page.locator("#text").fill("整理摘要");
    await page.locator("#send").click();
    await page.locator("#inbox").click({timeout: 10000});
    await page.locator("#questions").getByText("摘要需要多长？").waitFor();
    await page.locator("#questions button").click();
    await page.locator("#text").fill("两百字");
    await page.locator("#text").press("Enter");
    await page.locator("#messages").getByText("已收到长度要求：两百字").waitFor({timeout: 10000});
    const snap = await request(base + "/snapshot");
    assert.equal(snap.goals[0].status, "active");
    assert(snap.questions[0].answer_message_id);
    await page.locator("#observe").click();
    await page.locator("#observe-filters").waitFor();
    const terms = {owner_id: author, reviewer_id: reviewer, commitment_ids: [],
      input_version_ids: [], dependency_ids: [], deliverables: ["撰写本周摘要"], acceptance_criteria: ["两百字"]};
    const proposal = await request(base + "/proposals", {
      request_id: id(), goal_id: snap.goals[0].id, scope_id: id(), terms,
    }, leadKey);
    const path = "/v1/proposals/" + proposal.proposal_id;
    for (const token of [leadKey, authorKey, reviewerKey])
      await request(path + "/confirm", {request_id: id(), expected_version: 1}, token);
    const assignment = await request(path + "/assign", {request_id: id(), expected_version: 1}, leadKey);
    const log = page.locator("#timeline");
    await log.getByText(/登记任务/).waitFor();
    assert(!(await log.textContent()).includes("两百字"));
    await capture(page, "workflow");
    const notice = (await request(base + "/snapshot", null, authorKey)).messages.find(m => m.text === "任务已登记");
    await request(base + "/messages", {request_id: id(), recipient_id: lead, text: "核对派工",
      reply_to: notice.id, kind: "correction"}, authorKey);
    await log.getByText("核对派工").waitFor();
    await page.locator("#filter-task").selectOption(assignment.task_id);
    assert.equal(await log.locator(".exchange").count(), 1);
    await page.locator("#filter-task").selectOption("goal/" + snap.goals[0].id);
    assert.equal(await log.locator(".exchange").count(), 1);
    await page.locator('[data-filter="event"]').click();
    assert.equal(await log.locator(".exchange").count(), 0);
    await page.locator("#filter-task").selectOption(assignment.task_id);
    assert.equal(await log.locator(".decision").count(), 5);
    await page.setViewportSize({width: 360, height: 740});
    assert(await page.locator("#observe-filters").evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await capture(page, "mobile-observe");
    await page.setViewportSize({width: 1420, height: 900});
    await page.locator("#tasks-tab").click();
    await page.locator("#goals").getByText("活动中").waitFor();
    await page.locator("#delivery-list").getByText(new RegExp(assignment.task_id.slice(0,8))).waitFor();
    await capture(page, "active");
    await page.close();
  });
  await check("an open timeline follows late goal registration without losing the selected filters", async () => {
    const page = await openTeam();
    try {
      await page.locator("#observe").click();
      await page.locator('[data-filter="chat"]').click();
      await page.locator("#filter-member").selectOption(author);
      const task = await request(base + "/messages", {request_id: id(), kind: "assignment", text: "等待登记"});
      await request(base + "/messages", {request_id: id(), reply_to: task.message_id,
        recipient_id: author, text: "登记前的讨论"}, leadKey);
      const discussion = page.locator("#timeline").getByText("登记前的讨论");
      await discussion.waitFor();
      const goal = await request(base + "/goals", {request_id: id(), source_message_id: task.message_id}, leadKey);
      await page.locator("#filter-task").selectOption("goal/" + goal.goal_id);
      assert.equal(await page.locator("#filter-member").inputValue(), author);
      assert.equal(await page.locator('[data-filter="chat"]').getAttribute("aria-pressed"), "true");
      assert.equal(await page.locator("#timeline .exchange").count(), 1);
      assert(await discussion.isVisible());
    } finally { await page.close(); }
  });
  await check("long history opens at latest and does not steal the reader's position", async () => {
    const page = await openTeam();
    try {
      await request(base + "/messages", {request_id: id(), text: "历史\n".repeat(60) + "最后一行",
        kind: "progress"}, leadKey);
      await page.reload();
      const list = page.locator("#messages");
      await list.getByText(/最后一行/).waitFor();
      await page.waitForFunction(() => {
        const el = document.getElementById("messages");
        return el.scrollHeight > el.clientHeight && el.scrollHeight - el.clientHeight - el.scrollTop <= 2;
      }, null, {timeout: 1500});
      await list.evaluate(el => { el.scrollTop = 30; });
      await selectText(list.getByText(/最后一行/));
      await request(base + "/messages", {request_id: id(), text: "新的进度", kind: "progress"}, leadKey);
      await list.getByText("新的进度", {exact: true}).waitFor();
      assert(Math.abs(await list.evaluate(el => el.scrollTop) - 30) < 2);
      assert.match(await page.evaluate(() => String(getSelection())), /最后一行/);
    } finally { await page.close(); }
  });
  await check("roster preview, edit, creation and task view", async () => {
    const page = await openTeam();
    await page.locator("#new-team").click();
    await page.locator("#roster-file").setInputFiles(file("invalid.md", "bad roster"));
    await page.locator("#editor-error").getByText(/2/).waitFor();
    const sample = path.join(root, "test samples/scenario_1_software_engineering 2/01_role_initialization.md");
    await page.locator("#roster-file").setInputFiles(sample);
    await page.waitForFunction(() => document.getElementById("role-id").value === "lead");
    await page.locator("#role-prompt").fill("编辑后提交");
    await page.locator("#save-team").click();
    await page.locator("#editor").waitFor({ state: "hidden" });
    await page.waitForFunction(() => document.getElementById("teams").selectedOptions[0].textContent.includes("Scenario 1"));
    const created = await request("/v1/teams/" + await page.locator("#teams").inputValue());
    assert.equal(created.members.length, 4);
    assert.equal(created.members[0].prompt, "编辑后提交");
    await page.locator("#tasks-tab").click();
    await page.locator("#goals").waitFor();
    await capture(page, "tasks");
    await page.close();
  });
  await check("all remaining sample rosters and task imports", async () => {
    const page = await openTeam();
    const dirs = ["scenario_2_newsroom 2", "scenario_3_securities_fund 2"].map(n => path.join(root, "test samples", n));
    if (process.env.EXTRA_ROSTER_DIR) dirs.push(process.env.EXTRA_ROSTER_DIR);
    for (const dir of dirs) {
      const roster = path.join(dir, "01_role_initialization.md");
      const task = path.join(dir, fs.existsSync(path.join(dir, "02_task_1.md")) ? "02_task_1.md" : "02_task.md");
      const prior = await page.locator("#teams").inputValue();
      await page.locator("#new-team").click();
      await page.locator("#roster-file").setInputFiles(roster);
      await page.waitForFunction(() => document.getElementById("role-list").children.length === 4);
      await page.locator("#save-team").click();
      await page.waitForFunction(old => document.getElementById("teams").value !== old
        && document.getElementById("conversations").children.length === 4, prior);
      const selected = await page.locator("#teams").inputValue();
      const created = await request("/v1/teams/" + selected);
      assert(created.members.every(m => fs.readFileSync(roster, "utf8").includes(m.prompt)));
      await page.locator("#task-file").setInputFiles(task);
      await page.waitForFunction(() => document.getElementById("kind").value === "assignment");
      assert.equal(await page.locator("#text").inputValue(), fs.readFileSync(task, "utf8").replace(/\r\n/g, "\n"));
      assert.equal((await request("/v1/teams/" + selected + "/snapshot")).messages.length, 0);
    }
    await page.close();
  });
  assert.deepEqual(errors, []);
}

main().catch(e => { console.error(e); process.exitCode = 1; }).finally(async () => {
  await browser?.close();
  server.kill();
});
