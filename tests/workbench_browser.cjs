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
    assert.match(await page.locator("#route").textContent(), /Lead 自动登记/);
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
  await check("budget pause requests preserve drafts, deduplicate decisions and stay operator-only", async () => {
    const budgetTeam = await request("/v1/teams", {
      name: "额度暂停验证",
      request_id: id(),
      roles,
    });
    const budgetBase = "/v1/teams/" + budgetTeam.team_id;
    const [budgetLead, budgetAuthor, budgetReviewer] = budgetTeam.members.map(member => member.member_id);
    const budgetLeadKey = (await request(`${budgetBase}/members/${budgetLead}/credential`, {})).token;
    const activityMembers = budgetTeam.members.map(member => ({
      id: member.member_id,
      name: member.name,
      role_id: member.role_id,
      status: "blocked",
    }));
    const at = seconds => new Date(Date.now() - seconds * 1000).toISOString();
    let budgetRequests = [
      { pause_id: "pause-a", source_message_id: "source-a", reason: "模型决策次数已达到上限（2 次）。" },
      { pause_id: "pause-b", source_message_id: "source-b", reason: "服务商已报告的模型用量达到上限（1000 token）。" },
    ];
    let workflow = {
      "source-a": { status: "blocked", detail: "模型额度已用完，等待决定。" },
      "source-b": { status: "blocked", detail: "模型额度已用完，等待决定。" },
    };
    const environmentRequests = [{
      action: "请启动 Docker Desktop",
      affected: 1,
      condition: "系统复检后继续",
      next_check_at: at(-120),
      expires_at: at(-1800),
    }];
    const approval = {
      approval_id: "approval-budget-1",
      status: "awaiting_approval",
      repository: "https://example.test/repo.git",
      ref: "refs/heads/main",
      sha: "abc123",
      digest: "digest-1",
      member_id: budgetAuthor,
    };
    const deliveryTask = {
      id: "budget-task-1",
      goal_id: "budget-goal-1",
      goal_status: "active",
      owner_id: budgetLead,
      reviewer_id: budgetReviewer,
      revision: 2,
      status: "ready",
      request: null,
      execution: { status: "blocked", detail: "模型额度已用完，等待决定。" },
    };
    const decisionBodies = [];
    let releaseFirstDecision;
    const page = await pageFor();
    try {
      await page.route(`**/v1/teams/${budgetTeam.team_id}/activity`, async route => {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            version: 1,
            members: activityMembers,
            assignments: {},
            workflow,
            environment_requests: environmentRequests,
            budget_requests: budgetRequests,
          }),
        });
      });
      await page.route(`**/v1/teams/${budgetTeam.team_id}/approvals`, async route => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([approval]) });
      });
      await page.route(`**/v1/teams/${budgetTeam.team_id}/delivery-requests`, async route => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ tasks: [deliveryTask] }) });
      });
      await page.route(`**/v1/teams/${budgetTeam.team_id}/budget-requests/*/decision`, async route => {
        const pathname = new URL(route.request().url()).pathname;
        const pauseId = decodeURIComponent(pathname.split("/").at(-2));
        const body = JSON.parse(route.request().postData() || "{}");
        decisionBodies.push({ pauseId, body });
        if (pauseId === "pause-a") {
          await new Promise(resolve => { releaseFirstDecision = resolve; });
          if (body.decision === "continue") {
            budgetRequests = budgetRequests.filter(item => item.pause_id !== pauseId);
            workflow = {
              ...workflow,
              "source-a": { status: "running", detail: "已按当前配置继续处理。" },
            };
          }
        } else if (pauseId === "pause-b" && body.decision === "stop") {
          if (decisionBodies.length === 2) {
            return route.fulfill({ status: 409, json: { detail: "Goal revision changed" } });
          }
          budgetRequests = budgetRequests.filter(item => item.pause_id !== pauseId);
        }
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({ pause_id: pauseId, decision: body.decision }),
        });
      });
      await page.locator("#teams").selectOption(budgetTeam.team_id);
      await page.locator("#conversations").getByText("内容编辑", { exact: true }).waitFor();
      const composerDraft = "保留中的答复草稿";
      const deliveryDraft = "out/preserve.txt";
      await page.locator("#text").fill(composerDraft);
      await page.locator("#tasks-tab").click();
      await page.locator("#budget-section").waitFor({ state: "visible", timeout: 8000 });
      await page.locator("#budget-section .budget-request").nth(1).waitFor();
      await page.locator("#environment-section").waitFor({ state: "visible" });
      await page.locator("#approval-section .approval").waitFor();
      assert.equal(await page.locator("#attention").textContent(), "4");
      const manual = page.locator("#delivery-list .manual-delivery");
      await manual.waitFor();
      await manual.locator("summary").click();
      await manual.locator("textarea").fill(deliveryDraft);
      const budgetText = await page.locator("#budget-requests").innerText();
      assert.match(budgetText, /已暂停新的模型请求。原定截止时间仍然有效。/);
      assert.match(budgetText, /停止会结束本目标/);
      assert.match(budgetText, /其他目标不受影响/);
      assert.doesNotMatch(budgetText, /不会继续消耗额度|决定前会保持暂停|暂停原因：|继续：|停止：|[；;]/);
      await new Promise(resolve => setTimeout(resolve, 250));
      assert.equal(decisionBodies.length, 0, "仅展示额度请求不得替用户提交决定");
      await page.evaluate(() => {
        const button = document.querySelector('[data-budget-pause-id="pause-a"] .budget-continue');
        button.click();
        button.click();
      });
      for (let attempt = 0; attempt < 60 && !releaseFirstDecision; attempt++) {
        await new Promise(resolve => setTimeout(resolve, 25));
      }
      assert(releaseFirstDecision, "继续决定应到达接口");
      assert.equal(decisionBodies.length, 1, "快速重复点击只能提交一次");
      assert.deepEqual(decisionBodies[0], { pauseId: "pause-a", body: { decision: "continue" } });
      await page.waitForFunction(() =>
        document.querySelector('[data-budget-pause-id="pause-a"] .budget-continue')?.disabled === true);
      assert(await page.locator('[data-budget-pause-id="pause-a"] .budget-stop').isDisabled());
      assert.match(await page.locator('[data-budget-pause-id="pause-a"] .budget-status').innerText(), /正在提交决定/);
      await new Promise(resolve => setTimeout(resolve, 100));
      assert.equal(decisionBodies.length, 1);
      releaseFirstDecision();
      await page.locator('[data-budget-pause-id="pause-a"]').waitFor({ state: "detached", timeout: 8000 });
      assert.equal(decisionBodies.length, 1);
      await page.locator('[data-budget-pause-id="pause-b"]').waitFor();
      assert.equal(await page.locator("#text").inputValue(), composerDraft);
      assert.equal(await manual.locator("textarea").inputValue(), deliveryDraft);
      assert.match(await page.locator("#notice").innerText(), /追加一轮额度/);
      await page.setViewportSize({ width: 360, height: 740 });
      await page.locator("#budget-section").scrollIntoViewIfNeeded();
      assert(await page.locator("#budget-section .budget-request").first().evaluate(node =>
        node.scrollWidth <= node.clientWidth + 1));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      const pauseB = page.locator('[data-budget-pause-id="pause-b"]');
      await pauseB.locator(".budget-stop").click();
      assert.equal(decisionBodies.length, 1, "首次点击停止不得直接提交");
      const confirm = pauseB.locator(".budget-confirm");
      await confirm.waitFor();
      assert.match(await confirm.innerText(), /确认停止本目标/);
      assert.match(await confirm.innerText(), /停止会结束本目标/);
      assert.match(await confirm.innerText(), /其他目标不受影响/);
      await confirm.locator(".budget-cancel-stop").click();
      await confirm.waitFor({ state: "detached" });
      assert.equal(decisionBodies.length, 1);
      await pauseB.locator(".budget-stop").click();
      await pauseB.locator(".budget-confirm-stop").click();
      await pauseB.locator(".budget-stop:enabled").waitFor({ timeout: 8000 });
      assert.equal(decisionBodies.length, 2, "刷新不能自动重试刚刚冲突的操作");
      assert.deepEqual(decisionBodies[1], { pauseId: "pause-b", body: { decision: "stop" } });
      await pauseB.locator(".budget-stop").click();
      await pauseB.locator(".budget-confirm-stop").click();
      await page.locator("#budget-section").waitFor({ state: "hidden", timeout: 8000 });
      assert.equal(decisionBodies.length, 3);
      assert.deepEqual(decisionBodies[2], decisionBodies[1]);
      assert.equal(await page.locator("#text").inputValue(), composerDraft);
      assert.equal(await manual.locator("textarea").inputValue(), deliveryDraft);
    } finally {
      releaseFirstDecision?.();
      await page.close();
    }
    const memberPage = await pageFor(budgetLeadKey);
    let memberActivityCalls = 0;
    try {
      await memberPage.route(`**/v1/teams/${budgetTeam.team_id}/activity`, async route => {
        memberActivityCalls++;
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            version: 1,
            members: activityMembers,
            assignments: {},
            workflow,
            environment_requests: environmentRequests,
            budget_requests: [{
              pause_id: "pause-member",
              source_message_id: "source-member",
              reason: "不应向成员展示。",
            }],
          }),
        });
      });
      await memberPage.locator("#teams").selectOption(budgetTeam.team_id);
      await memberPage.locator("#conversations").getByText("内容编辑", { exact: true }).waitFor();
      await memberPage.locator("#tasks-tab").click();
      await memberPage.locator("#results").waitFor({ state: "visible" });
      assert(await memberPage.locator("#budget-section").isHidden());
      assert.equal(await memberPage.locator("#budget-requests .budget-request").count(), 0);
      assert.equal(memberActivityCalls, 0, "成员界面不得请求操作者活动接口");
    } finally {
      await memberPage.close();
    }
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
    await page.locator("#messages p").filter({hasText: /^稍后回复$/}).waitFor();
    await page.locator("#messages .quote").filter({hasText: /^稍后回复$/}).waitFor();
    const thread = (await request(base + "/snapshot")).messages;
    const originals = thread.filter(m => m.text === "稍后回复" && m.recipient_id === author);
    assert.equal(originals.length, 1);
    const replies = thread.filter(m => m.reply_to === originals[0].id);
    assert.deepEqual(replies.map(m => [m.sender_id, m.recipient_id, m.text]), [[author, "local-operator", "Done"]]);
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
    await page.locator("#group").click();
    await button(page, "询问进度").click();
    assert.equal(await page.locator("#kind").inputValue(), "nudge");
    assert((await page.locator("#route").textContent()).includes("仅双方可见"));
    await page.locator("#text").fill("汇报这次测试的进展");
    await page.locator("#send").click();
    await page.locator("#messages .quote").filter({hasText:/^汇报这次测试的进展$/}).waitFor({timeout: 10000});
    const after = await request(base + "/snapshot");
    const nudge = after.messages.find(m => m.kind === "nudge");
    assert.equal(nudge.recipient_id, lead);
    assert.equal(nudge.reply_to, snap.goals[0].source_message_id);
    assert.equal(after.goals.length, 1);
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
    const revision = page.locator("#filter-version");
    assert.equal(await revision.count(), 1, "event revision selector is missing");
    await revision.selectOption({label: "任务修订 1"});
    assert.equal(await log.locator(".decision").count(), 1);
    assert((await log.textContent()).includes("登记任务"));
    await revision.selectOption({label: "委托第 1 版"});
    assert.equal(await log.locator(".decision").count(), 4);
    await page.locator('[data-filter="chat"]').click();
    assert(await revision.isHidden());
    assert.equal(await log.locator(".exchange").count(), 1);
    await page.locator('[data-filter="event"]').click();
    assert.equal(await revision.inputValue(), "");
    assert.equal(await log.locator(".decision").count(), 5);
    await page.setViewportSize({width: 360, height: 740});
    assert(await page.locator("#observe-filters").evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await capture(page, "mobile-observe");
    await page.setViewportSize({width: 1420, height: 900});
    await page.locator("#tasks-tab").click();
    await page.locator("#goals").getByText("活动中").waitFor();
    await page.locator("#delivery-list").getByText(new RegExp(assignment.task_id.slice(0,8))).waitFor();
    const optional = page.locator("#delivery-list .manual-delivery");
    await optional.locator("summary").waitFor();
    assert.equal(await optional.locator("textarea").isVisible(), false);
    await optional.locator("summary").click();
    await optional.locator("textarea").fill("out/current.txt");
    await page.locator("#delivery-refresh").click();
    await optional.locator("textarea").waitFor();
    assert.equal(await optional.locator("textarea").inputValue(), "out/current.txt");
    await optional.locator("summary").click();
    await capture(page, "active");
    await page.close();
  });
  await check("long reasoning, live tool transition and automatic recovery preserve a user's open work", async () => {
    const page = await openTeam();
    try {
      const source = (await request(base + "/snapshot")).goals.find(g => g.status === "active").source_message_id;
      const at = seconds => new Date(Date.now() - seconds * 1000).toISOString();
      const stable = {role_id: "author", status: "running", detail: "正在处理任务。", updated_at: at(425),
        last_progress: {at: at(427), detail: "已检查工作区改动。"},
        records: [{at: at(427), detail: "已检查工作区改动。", role_id: "author", kind: "checked_change"}]};
      const activity = {phase: "reasoning", prolonged: true, repetitive: false,
        started_at: at(420), last_output_at: at(1), idle_timeout_seconds: 180};
      let view = {...stable, model_activity: activity};
      await page.route("**/activity", async route => {
        const response = await route.fetch();
        const data = await response.json();
        await route.fulfill({response, json: {...data, workflow: {...data.workflow, [source]: view}}});
      });
      await page.locator("#tasks-tab").click();
      const live = page.locator(`#goals [data-work-live="${source}"]`);
      await live.getByText("模型正在推理", {exact: true}).waitFor({timeout: 12000});
      assert(!(await live.innerText()).includes("长时间无有效输出"));
      await live.locator("summary").click();
      const history = await live.locator("details").elementHandle();
      const draft = page.locator("#delivery-list .manual-delivery");
      await draft.locator("summary").click();
      await draft.locator("textarea").fill("out/preserve.txt");
      await capture(page, "stream-progress");
      view = {...stable, model_activity: {...activity, phase: "tool", last_output_at: at(0)}};
      await live.getByText("模型正在生成工具参数", {exact: true}).waitFor({timeout: 12000});
      assert(await history.evaluate(el => el.isConnected && el.open));
      assert.equal(await draft.locator("textarea").inputValue(), "out/preserve.txt");
      await page.setViewportSize({width: 360, height: 740});
      await live.locator(".model-activity").scrollIntoViewIfNeeded();
      assert(await live.locator(".model-activity").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      await capture(page, "stream-progress-mobile");
      view = {...stable, status: "retrying", detail: "请求中断，系统将自动继续。", next_attempt_at: at(-30)};
      await live.getByText("系统正在恢复", {exact: true}).waitFor({timeout: 12000});
      assert(!(await live.innerText()).includes("正在生成工具参数"));
      assert.equal(await draft.locator("textarea").inputValue(), "out/preserve.txt");
      await capture(page, "stream-retry-mobile");
    } finally { await page.close(); }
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
      const progress = await request(base + "/messages", {request_id: id(), text: "新的进度", kind: "progress"}, leadKey);
      await list.getByText("新的进度", {exact: true}).waitFor();
      assert(Math.abs(await list.evaluate(el => el.scrollTop) - 30) < 2);
      assert.match(await page.evaluate(() => String(getSelection())), /最后一行/);
      for (let n = 0; n < 3; n++) {
        await request(base + "/messages", {request_id:id(), reply_to:progress.message_id,
          text:"正在准备检查", kind:"progress"}, leadKey);
      }
      const folded = list.locator("details.progress-group");
      await folded.getByText(/3 条进展/).waitFor();
      assert.equal(await folded.locator("article").count(), 3);
      assert(await folded.locator("article").first().isHidden());
      await folded.locator("summary").click();
      assert(await folded.locator("article").first().isVisible());
      await folded.locator("summary").click();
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
  await check("lost answer response checks one receipt and never resends the answer", async () => {
    const group = await request("/v1/teams", {name:"断线恢复", request_id:id(), roles});
    const groupBase = "/v1/teams/" + group.team_id;
    const page = await pageFor();
    try {
      await page.locator("#teams").selectOption(group.team_id);
      await page.locator("#conversations").getByText("内容编辑", {exact:true}).waitFor();
      await request(groupBase + "/messages", {request_id:id(), kind:"assignment", text:"整理摘要"});
      await page.locator("#tasks-tab").click();
      await page.locator("#questions .question button").click({timeout:10000});
      await page.locator("#text").fill("断线后仍是两百字");
      const posts = [], lookups = [];
      await page.route("**" + groupBase + "/messages", async route => {
        posts.push(route.request().postDataJSON());
        const saved = await route.fetch();
        if (!saved.ok()) errors.push("answer did not reach the fixture");
        await route.abort("connectionreset");
      });
      await page.route("**" + groupBase + "/messages/receipt", route => {
        lookups.push(route.request().postDataJSON());
        return route.continue();
      });
      await page.locator("#text").press("Enter");
      await page.locator("#messages").getByText("已收到长度要求：断线后仍是两百字").waitFor({timeout:10000});
      await page.locator("#reply").waitFor({state:"hidden"});
      assert.equal(await page.locator("#text").inputValue(), "");
      assert.equal(posts.length, 1);
      assert.deepEqual(lookups, posts);
      const final = await request(groupBase + "/snapshot");
      const answers = final.messages.filter(m => m.text === "断线后仍是两百字");
      assert.equal(answers.length, 1);
      assert.equal(answers[0].id, final.questions[0].answer_message_id);
      assert.equal(answers[0].reply_to, final.questions[0].question_id);
    } finally { await page.close(); }
  });
  await check("cancelling a live question clears pending replies, preserves history and works after reload", async () => {
    const group = await request("/v1/teams", {name: "取消与等待", request_id: id(), roles});
    const groupBase = "/v1/teams/" + group.team_id;
    const page = await pageFor();
    const open = async () => {
      await page.locator("#teams").selectOption(group.team_id);
      await page.locator("#conversations").getByText("内容编辑", {exact:true}).waitFor();
    };
    try {
      await open();
      for (const registered of [false, true]) {
        const source = await request(groupBase + "/messages", {
          request_id: id(), kind: "assignment", text: registered ? "整理摘要" : "先确认再登记",
        });
        await page.locator("#tasks-tab").click();
        const pending = page.locator("#questions .question");
        await pending.waitFor({timeout:10000});
        const prompt = registered ? "摘要需要多长？" : "是否输出表格？";
        assert((await pending.innerText()).includes(prompt));
        await pending.locator("button").click();
        await page.locator("#reply").waitFor();
        await page.locator("#text").fill("未发送的答复");
        const snap = await request(groupBase + "/snapshot");
        const route = registered ? "/goals/" + snap.goals[0].id : "/assignments/" + source.message_id;
        await request(groupBase + route + "/terminate", {request_id: id(), reason: "撤回需求",
          ...(registered ? {outcome:"cancelled", expected_revision:1} : {})});
        await page.locator("#reply").waitFor({state:"hidden"});
        assert.equal(await page.locator("#text").inputValue(), "未发送的答复");
        assert.equal(await button(page, "答复").count(), 0);
        await page.locator("#messages").getByText(prompt, {exact:true}).waitFor();
        await page.locator("#tasks-tab").click();
        await page.locator("#questions").getByText("暂无待答问题").waitFor();
        await page.reload();
        await open();
        await page.locator("#tasks-tab").click();
        await page.locator("#questions").getByText("暂无待答问题").waitFor();
      }
      const final = await request(groupBase + "/snapshot");
      assert.equal(final.questions.length, 2);
      assert(final.questions.every(q => q.closed_at && !q.answer_message_id));
    } finally { await page.close(); }
  });
  await check("promotion handles a retry, delayed replies, team switch and real frozen downloads", async () => {
    const group = await request("/v1/teams", {name: "四角色回放", request_id: id(),
      roles: [...roles, {role_id:"release", name:"发布负责人", prompt:"交付正式版本"}]});
    const page = await pageFor();
    const open = async () => {
      await page.locator("#teams").selectOption(group.team_id);
      await page.locator("#conversations").getByText("发布负责人", {exact:true}).waitFor();
    };
    const promote = button(page, "转为任务");
    try {
      await open();
      await page.locator("#text").fill("请开发一个预约网页并给出验收记录");
      assert.match(await page.locator("#route").innerText(), /下达任务/);
      await page.locator("#send").click();
      await promote.waitFor({timeout: 7000});
      await page.route("**/messages/*/promote", r => r.fulfill({
        status:409, contentType:"application/json", body:JSON.stringify({detail:"请确认消息状态"})}), {times:1});
      await promote.click();
      await page.locator("#notice").filter({hasText:"可再次尝试"}).waitFor();
      assert(await promote.isEnabled());
      let release, reached;
      const untilRelease = new Promise(resolve => {release = resolve;});
      const intercepted = new Promise(resolve => {reached = resolve;});
      await page.route("**/messages/*/promote", async route => {
        reached();
        await untilRelease;
        await route.fulfill({status:409, contentType:"application/json", body:JSON.stringify({detail:"上个团队的消息"})});
      }, {times:1});
      await promote.click();
      await intercepted;
      assert(await promote.isDisabled());
      await page.locator("#teams").selectOption(team.team_id);
      await page.locator("#conversations").getByText("发布负责人", {exact:true}).waitFor({state:"hidden"});
      release();
      await page.locator("#conversations").getByText("内容编辑", {exact:true}).waitFor();
      assert(!((await page.locator("#notice").textContent()) || "").includes("上个团队"));
      await open();
      await promote.click();
      await page.locator("#messages .promoted").waitFor();
      await page.locator("#messages .assignment").waitFor();
      assert.equal(await promote.count(), 0);
      await page.locator("#tasks-tab").click();
      await page.locator("#goals .workflow").waitFor({timeout: 15000});
      await page.locator("#goals .workflow summary").first().click();
      await capture(page, "recovery");
      await page.locator("#group").click();
      const final = page.locator("#messages .delivered");
      await final.waitFor({timeout: 44000});
      assert.equal(await final.locator("a").count(), 3);
      // The three formal notices belong to different tasks.
      assert.equal(await page.locator("#messages details.progress-group").count(), 0);
      assert.equal(await page.locator("#messages .bubble").getByText("任务已登记", {exact:true}).count(), 3);
      assert.equal(await page.locator("#messages .assignment").count(), 1);
      assert(!(await page.locator("#messages").innerText()).includes("/retry"));
      const [download] = await Promise.all([
        page.waitForEvent("download"), final.locator("a").filter({hasText:"release.txt"}).click(),
      ]);
      assert.equal(download.suggestedFilename(), "release.txt");
      assert.equal(fs.readFileSync(await download.path(), "utf8"), "result 2");
      assert.equal(await page.locator("#messages .formal-notice").count(), 3);
      assert.equal(await page.locator("#messages .formal-notice").getByRole("button", {name:"引用"}).count(), 3);
      await capture(page,"harness-delivery");
      await page.setViewportSize({width:390, height:844});
      await final.scrollIntoViewIfNeeded();
      assert(await final.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await capture(page,"harness-mobile");
      await page.locator("#menu").click();
      await page.locator("#tasks-tab").click();
      await page.locator("#goals .acceptance-summary").waitFor();
      assert((await page.locator("#goals").innerText()).includes("必交项已验收"));
      const history = page.locator("#goals .workflow details");
      await history.getByText("历史运行记录").waitFor({timeout:8000});
      if (!(await history.evaluate(d => d.open))) await history.locator("summary").click();
      const rows = await history.locator("p").allInnerTexts();
      assert(rows.length > 0 && rows.length <= 12);
      assert(!rows.join("").includes("/retry"));
      const data = await request("/v1/teams/" + group.team_id + "/snapshot");
      assert.equal(data.goals.length, 1);
      assert.equal(data.goals[0].status, "completed");
    } finally { await page.close(); }
  });
  await check("real budget decisions resume the same goal and cancel it once", async () => {
    const team = await request("/v1/teams", { name: "额度续跑联测", request_id: id(), roles });
    const base = "/v1/teams/" + team.team_id;
    const page = await pageFor();
    try {
      await page.locator("#teams").selectOption(team.team_id);
      await page.locator("#conversations").getByText("内容编辑", {exact: true}).waitFor();
      const source = await request(base + "/messages", {request_id: id(), kind: "assignment", text: "整理报告"});
      await page.locator("#tasks-tab").click();
      const card = page.locator("#budget-requests .budget-request");
      await card.waitFor({timeout: 10000});
      const first = await card.getAttribute("data-budget-pause-id");
      assert(first);
      const [goal] = (await request(base + "/snapshot")).goals;
      assert.equal(goal.status, "active");
      assert.equal(goal.source_message_id, source.message_id);
      await card.locator(".budget-continue").click();
      await page.waitForFunction(id => {
        const item = document.querySelector("#budget-requests .budget-request");
        return item && item.dataset.budgetPauseId !== id;
      }, first, {timeout: 15000});
      assert.match(await card.innerText(), /450 token/);
      await card.locator(".budget-stop").click();
      await card.locator(".budget-confirm-stop").click();
      await card.waitFor({state: "detached", timeout: 10000});
      const result = await request(base + "/snapshot");
      assert.deepEqual(result.goals.map(g => [g.id, g.status]), [[goal.id, "cancelled"]]);
      assert(!(await request(base + "/activity")).budget_requests);
    } finally { await page.close(); }
  });
  assert.deepEqual(errors, []);
}

main().catch(e => { console.error(e); process.exitCode = 1; }).finally(async () => {
  await browser?.close();
  server.kill();
});
