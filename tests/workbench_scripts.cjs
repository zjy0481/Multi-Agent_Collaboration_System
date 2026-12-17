// Load the same scripts, in the same order, as the workbench without starting a browser session.
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

module.exports = function loadWorkbench(context) {
  const root = path.resolve(__dirname, "../collaboration_runtime/static");
  const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
  context.document.addEventListener = () => {};
  context.document.createElementNS = (_, tag) => context.document.createElement(tag);
  context.setTimeout = context.clearTimeout = () => {};
  for (const [, file] of html.matchAll(/<script defer src="\/static\/([\w.-]+\.js)"/g)) {
    vm.runInContext(fs.readFileSync(path.join(root, file), "utf8"), context, {filename: file});
  }
};
