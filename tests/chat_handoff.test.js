const assert = require("node:assert/strict");
const vm = require("node:vm");
const context = vm.createContext({document: {}, Map, Set, URL, console});
require("./workbench_scripts.cjs")(context);
const run = text => vm.runInContext(text, context);
for (const request of [
  "Please develop a meeting room booking application.",
  "Develop a web-based meeting room reservation system.",
  "Your team needs to build a booking system.",
  "Implement the following requirements:\n1. Reserve a room.",
  "请开发一个会议室预约系统",
  "帮我实现一个测试页面",
  "开发一套预约系统",
  "请先开发预订系统",
  "Your task is to develop a reservation app.",
  "Team, please build a simple website.",
  "We need the team to create an application.",
]) {
  context.request = request;
  assert.equal(run("taskSuggestion(request)"), true, request);
  assert.equal(run("messageBody(request, {kind:'chat', mentions:[]}, null).kind"), "chat", request);
}
for (const request of [
  "How is the development going?",
  "Thanks for building the app.",
  "Can you explain the implementation?",
  "Do you have a plan?",
  "你好，今天怎么样？",
  "请问开发进度如何？",
  "开发进度如何？",
]) {
  context.request = request;
  assert.equal(run("taskSuggestion(request)"), false, request);
}
console.log("chat task suggestion: PASS");
