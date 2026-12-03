"use strict";

// Every event type the manager loop records renders as its own block with its key fields.
// The renderer is loaded into a vm sandbox with a small DOM stand-in; app.js is not needed.

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(path.join(__dirname, "..", "media", "manager_console.js"), "utf8");

class FakeNode {
  constructor(tag) {
    this.tagName = tag;
    this.children = [];
    this.className = "";
    this.own = "";
    this.attributes = {};
    this.open = false;
  }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener() {}
  remove() {}
  get textContent() { return this.own + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) { this.own = String(value); }
}

function textNode(text) {
  const node = new FakeNode("#text");
  node.own = String(text);
  return node;
}

function loadConsole() {
  const context = {
    TextEncoder,
    document: {
      createElement: (tag) => new FakeNode(tag),
      createTextNode: (text) => textNode(text),
      createDocumentFragment: () => new FakeNode("#fragment"),
    },
    window: { setTimeout: () => 0, clearTimeout: () => {} },
    vscode: { postMessage: () => {} },
    state: { managerChatSession: "mls-test", managerChatTrimmedTurn: 0 },
    elements: {},
    createElement: (tag, className, text) => {
      const node = new FakeNode(tag);
      node.className = className || "";
      if (text !== undefined && text !== null) node.own = String(text);
      return node;
    },
    numberValue: (value) => (typeof value === "number" && Number.isFinite(value) ? value : Number(value) || 0),
    limitText: (text, max) => (String(text).length > max ? `${String(text).slice(0, max)}…` : String(text)),
  };
  vm.createContext(context);
  vm.runInContext(SOURCE, context, { filename: "manager_console.js" });
  return context;
}

function render(context, type, payload, seq = 1, turn = 1) {
  const event = { seq, turn, ts: "2026-11-27T09:00:00Z", type, payload };
  const node = context.managerChatEventNode(event, null);
  assert.ok(node, `${type} returned no block`);
  return node;
}

// One recorded event of each type, with the key fields its visible text must carry.
const CASES = [
  { type: "tool_call", payload: { call_id: "c1", name: "read_file", input: { path: "src/app.py" } }, expect: ["read_file", "src/app.py"] },
  { type: "tool_result", payload: { call_id: "c1", name: "read_file", output: "hello" }, expect: ["read_file", "result", "5 bytes", "hello"] },
  { type: "reasoning", payload: { text: "Weigh the two options first" }, expect: ["Weigh the two options first"] },
  { type: "command", payload: { command: "git status", output_tail: "nothing to commit", exit_code: 0 }, expect: ["git status", "nothing to commit"] },
  { type: "assistant_text", payload: { text: "Done with the review" }, expect: ["Done with the review"] },
  { type: "callback", payload: { task_id: "task-42", state: "done", text: "Task finished" }, expect: ["task task-42", "done", "Task finished"] },
  { type: "turn_end", payload: { usage: { input: 10, output: 5, cache_read: 3, cache_write: 0, context_window: 200, context_fill: 0.4 } }, expect: ["turn 1", "in 10", "out 5", "ctx 40%"] },
  { type: "error", payload: { error: "provider timed out" }, expect: ["provider timed out"] },
  { type: "provider_compacted", payload: {}, expect: ["Provider compacted context"] },
  { type: "handoff_request", payload: { reason: "needs a human decision" }, expect: ["Handoff requested", "needs a human decision"] },
  { type: "session_start", payload: {}, expect: ["Session started"] },
  { type: "session_close", payload: { reason: "owner closed it" }, expect: ["Session closed", "owner closed it"] },
  { type: "queue_dropped", payload: { dropped_queued: 2 }, expect: ["2 queued messages dropped"] },
];

test("each recorded event type renders its own block with its key fields", () => {
  const context = loadConsole();
  for (const item of CASES) {
    const node = render(context, item.type, item.payload);
    const visible = node.textContent;
    const kind = item.type.replace(/_/g, "-");
    assert.ok(node.className.includes(`mc-${kind}`), `${item.type} block class is ${node.className}`);
    assert.ok(visible.trim().length > 0, `${item.type} rendered empty text`);
    for (const field of item.expect) {
      assert.ok(visible.includes(field), `${item.type} text ${JSON.stringify(visible)} lacks ${JSON.stringify(field)}`);
    }
  }
});

test("tool results show their output size in UTF-8 bytes", () => {
  const context = loadConsole();
  // "é" is two bytes in UTF-8, so "héllo" is six bytes.
  const node = render(context, "tool_result", { call_id: "c2", name: "read_file", output: "héllo" });
  assert.ok(node.textContent.includes("6 bytes"), node.textContent);
});

test("tool results collapse into a details row that opens closed", () => {
  const context = loadConsole();
  const node = render(context, "tool_result", { call_id: "c3", name: "grep", output: "match" });
  const row = node.children[1];
  assert.equal(row.tagName, "details");
  assert.equal(row.open, false);
});

test("a turn footer without context fill still renders its usage", () => {
  const context = loadConsole();
  const node = render(context, "turn_end", { usage: { input: 7, output: 2 } });
  assert.ok(node.textContent.includes("in 7"), node.textContent);
  assert.ok(!node.textContent.includes("ctx"), node.textContent);
});

test("a long automatic wake-up text collapses behind its task and state", () => {
  const context = loadConsole();
  const long = "x".repeat(300);
  const node = render(context, "callback", { task_id: "task-9", state: "failed", text: long });
  const row = node.children[1];
  assert.equal(row.tagName, "details");
  const summary = row.children[0];
  assert.ok(summary.textContent.includes("task task-9"), summary.textContent);
  assert.ok(summary.textContent.includes("failed"), summary.textContent);
  assert.ok(row.textContent.includes(long));
});
