"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");


class FakeElement {
  constructor(tagName) {
    this.tagName = tagName;
    this.className = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.open = false;
    this._textContent = "";
    this._innerHTML = "";
    this.value = "";
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
  }

  append(...nodes) {
    for (const node of nodes) {
      this.appendChild(node);
    }
  }

  appendChild(node) {
    if (node && node.__fragment) {
      for (const child of node.children) {
        this.children.push(child);
      }
      return node;
    }
    this.children.push(node);
    return node;
  }

  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }

  addEventListener() {}

  setAttribute(name, value) {
    this[name] = String(value);
  }

  querySelector() {
    return new FakeElement("div");
  }

  querySelectorAll() {
    return [];
  }

  focus() {}

  get textContent() {
    const childText = this.children.map((child) => child && child.textContent ? child.textContent : "").join("");
    return `${this._textContent}${childText}`;
  }

  set textContent(value) {
    this._textContent = String(value);
    this.children = [];
  }

  get innerHTML() {
    return this._innerHTML;
  }

  set innerHTML(value) {
    this._innerHTML = String(value);
    this.value = this._innerHTML
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .replace(/&amp;/g, "&");
  }
}

class FakeDocument {
  constructor() {
    this.elements = new Map();
  }

  createElement(tagName) {
    return new FakeElement(tagName);
  }

  // The chat's row builders write model and tool text as text nodes.
  createTextNode(text) {
    const node = new FakeElement("#text");
    node.textContent = text;
    return node;
  }

  createDocumentFragment() {
    const fragment = new FakeElement("#fragment");
    fragment.__fragment = true;
    return fragment;
  }

  querySelector(selector) {
    if (!this.elements.has(selector)) {
      this.elements.set(selector, new FakeElement("div"));
    }
    return this.elements.get(selector);
  }

  querySelectorAll() {
    return [];
  }

  addEventListener() {}
}

function loadFormatter() {
  const document = new FakeDocument();
  global.document = document;
  global.window = {
    setTimeout: () => 0,
    clearTimeout: () => {},
    addEventListener: () => {},
  };
  global.acquireVsCodeApi = () => ({
    getState: () => ({}),
    setState: () => {},
    postMessage: () => {},
  });
  global.Intl = Intl;
  // Two classic scripts in one global scope, in the order the webview loads them: app.js
  // top-level bindings (state, elements, createElement) stay visible to manager_console.js.
  for (const name of ["manager_console.js", "app.js"]) {
    const file = path.join(__dirname, "../media", name);
    const text = name === "app.js" ? require("./helpers/source-text").appSource() : fs.readFileSync(file, "utf8");
    vm.runInThisContext(text, { filename: file });
  }
  return {
    api: global.__AIWORKHUB_LIVE_OUTPUT_FORMATTING__,
    document,
  };
}

const { api, document } = loadFormatter();
  // NF-2026-01380: manager_console.js + app.js are already loaded in this global
  // scope by loadFormatter(), so the webview binding is reachable directly.
  assert.strictEqual(typeof timelineEventFromObject, "function", "timelineEventFromObject must be loaded by loadFormatter");
  const reasoning = timelineEventFromObject({ type: "aiworkhub_tool_activity", kind: "reasoning", text: "token sk_abcdefghijklmnopq" }, "{}");
  assert.strictEqual(reasoning.kind, "event");
  assert.strictEqual(reasoning.title, "Reasoning");
  assert.strictEqual(reasoning.label, "reasoning");
  assert.strictEqual(typeof reasoning.activityOutput, "string");
  assert.ok(!reasoning.activityOutput.includes("sk_abcdefghijklmnopq"), "reasoning row must redact secrets");
  const assistant = timelineEventFromObject({ type: "aiworkhub_tool_activity", kind: "assistant_text", text: "hello sk_abcdefghijklmnopq" }, "{}");
  assert.strictEqual(assistant.kind, "event");
  assert.strictEqual(assistant.title, "Assistant");
  assert.strictEqual(assistant.label, "assistant");
  assert.strictEqual(assistant.state, "running");
  assert.ok(assistant.message.includes("hello"), "assistant row must carry the text");
  assert.ok(!assistant.activityOutput.includes("sk_abcdefghijklmnopq"), "assistant row must redact secrets");
  const tool = timelineEventFromObject({ type: "aiworkhub_tool_activity", kind: "tool", tool_name: "read", tool_state: "completed", tool_transport: "native", call_id: "call-1", sequence: 1, input_preview: "in", output_preview: "out", preview_truncated: false }, "{}");
  assert.strictEqual(tool.kind, "event");
  assert.strictEqual(tool.title, "Tool activity");
  assert.strictEqual(tool.label, "read");
  assert.ok(tool.message.includes("native") && tool.message.includes("call-1") && tool.message.includes("sequence 1"));
  assert.strictEqual(tool.activityInput, "in");
  assert.strictEqual(tool.activityOutput, "out");
assert(api, "formatter test hook is exposed");

function lines(...events) {
  return events.map((event) => typeof event === "string" ? event : JSON.stringify(event)).join("\n");
}

{
  const events = api.timelineEventsFromText(lines(
    { type: "item.started", item: { type: "command_execution", command: "python3 /tmp/worktree/secret/run.py --key sk_test_abcdefghijklmnopqrstuvwxyz" } },
    { type: "item.completed", item: { type: "command_execution", command: "python3 /tmp/worktree/secret/run.py" }, duration_ms: 1530 },
    { type: "result", result: "verdict: pass", duration_ms: 2050, num_turns: 3, usage: { input_tokens: 1000, output_tokens: 250 }, total_cost_usd: 0.0123 },
  ));
  assert.strictEqual(events.length, 3);
  assert.strictEqual(events[0].state, "running");
  assert.strictEqual(events[1].state, "completed");
  assert.strictEqual(events[2].kind, "result");
  assert(events[2].metrics.join(" ").includes("3 turns"));
  assert(!events[0].label.includes("/tmp/worktree"));
  assert(!events[0].label.includes("sk_test"));
}

{
  const events = api.timelineEventsFromText(lines(
    { type: "assistant", message: { content: "starting" } },
    { type: "tool_use", name: "Bash", input: { command: "node test.js" } },
    { type: "tool_result", result: { output: "ok" }, duration_ms: 42 },
    { type: "warning", warning: "stderr: retrying" },
  ));
  assert.strictEqual(events.length, 4);
  assert.strictEqual(events[1].label, "Bash");
  assert.strictEqual(events[2].message, "ok");
  assert.strictEqual(events[3].kind, "warning");
}

{
  const events = api.timelineEventsFromText(lines(
    "{not valid json",
    "plain <img src=x onerror=alert(1)> line",
    { type: "error", error: "failed <script>alert(1)</script>" },
  ));
  assert.strictEqual(events.length, 3);
  assert.strictEqual(events[0].kind, "text");
  assert(events[1].message.includes("<img"));
  assert.strictEqual(events[2].kind, "error");
}

{
  const repeated = JSON.stringify({ type: "item.started", item: { type: "command", command: "echo hi" } });
  const events = api.timelineEventsFromText(`${repeated}\n${repeated}\n`);
  assert.strictEqual(events.length, 1);
}

{
  api.renderFormattedLiveOutput(lines(
    { type: "item.started", item: { type: "command_execution", command: "echo hi" } },
    { type: "result", result: "done", duration_ms: 10, usage: { input_tokens: 1, output_tokens: 2 } },
  ));
  const rendered = document.querySelector("#detail-live-output-container").textContent;
  // NF-2026-02222: the command is a chat command row; the unrecognised result keeps its compact row.
  assert(rendered.includes("echo hi"));
  assert(rendered.includes("Raw event"));
  assert(rendered.includes("done"));
  assert(rendered.indexOf("echo hi") < rendered.indexOf("done"), "chronological: the oldest event renders first");
}

{
  global.__AIWORKHUB_LIVE_OUTPUT_FORMATTING__.appendLiveOutputText(lines(
    { type: "item.started", item: { type: "command_execution", command: "echo first" } },
  ) + "\n");
  global.__AIWORKHUB_LIVE_OUTPUT_FORMATTING__.appendLiveOutputText(lines(
    { type: "item.completed", item: { type: "command_execution", command: "echo first" }, duration_ms: 100 },
  ) + "\n");
  const rendered = document.querySelector("#detail-live-output-container").textContent;
  assert(rendered.includes("echo first"));
  // NF-2026-02222: the completed item reported no exit code, so its command chip says failed.
  assert(rendered.includes("failed"));
}

{
  api.startLiveOutputPolling("task-1");
  api.renderLiveOutput({
    ok: true,
    task_id: "task-1",
    output: lines({ type: "warning", warning: "stderr line" }) + "\n",
    stderr_tail: "stderr <b>tail</b>",
    next_cursor: 12,
    liveness_state: "running",
  });
  const stderr = document.querySelector("#detail-live-output-stderr");
  assert.strictEqual(stderr.hidden, false);
  assert(stderr.textContent.includes("stderr <b>tail</b>"));
}

{
  // B896: a Claude CLI stream_event/content_block_delta signature_delta is
  // internal protocol metadata -- it must never appear as a timeline row
  // (not even an "Unrecognized event" placeholder), and its signature
  // payload must never reach the formatted output.
  const events = api.timelineEventsFromText(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "signature_delta", signature: "SUPER_SECRET_SIGNATURE_PAYLOAD_ABCDEF0123456789" } } },
  ));
  assert.strictEqual(events.length, 0, "signature_delta produces no timeline row");
}

{
  // Adjacent text_delta must still render as readable text.
  const events = api.timelineEventsFromText(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "Hello from the model" } } },
  ));
  assert.strictEqual(events.length, 1);
  assert.strictEqual(events[0].kind, "event");
  assert.strictEqual(events[0].message, "Hello from the model");
  assert.notStrictEqual(events[0].title, "Unrecognized event");
}

{
  // signature_delta interleaved with text_delta, result, and error events:
  // only the signature_delta row is dropped; ordering/newest-first and the
  // other rows' formatting are unaffected.
  const events = api.timelineEventsFromText(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "thinking out loud" } } },
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "signature_delta", signature: "SECRET_SIG_PAYLOAD_ZZZZZZZZZZZZZZZZZZZZZZZZ" } } },
    { type: "error", error: "boom" },
    { type: "result", result: "verdict: pass", duration_ms: 5 },
  ));
  assert.strictEqual(events.length, 3, "only the signature_delta row is omitted");
  assert(events.some((event) => event.message === "thinking out loud"));
  assert(events.some((event) => event.kind === "error" && event.message === "boom"));
  assert(events.some((event) => event.kind === "result"));
  assert(!events.some((event) => event.title === "Unrecognized event"));
  for (const event of events) {
    assert(!JSON.stringify(event).includes("SECRET_SIG_PAYLOAD"), "signature payload never leaks into another row");
  }

  api.renderFormattedLiveOutput(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "text_delta", text: "thinking out loud" } } },
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "signature_delta", signature: "SECRET_SIG_PAYLOAD_ZZZZZZZZZZZZZZZZZZZZZZZZ" } } },
    { type: "result", result: "verdict: pass", duration_ms: 5 },
  ));
  const rendered = document.querySelector("#detail-live-output-container").textContent;
  assert(rendered.includes("thinking out loud"));
  assert(rendered.includes("verdict: pass"));
  assert(!rendered.includes("SECRET_SIG_PAYLOAD"), "signature payload absent from the formatted feed");
  assert(!rendered.includes("Unrecognized event"));
  // NF-2026-02222: chronological chat, the earlier streamed text above the later result.
  assert(rendered.indexOf("thinking out loud") < rendered.indexOf("verdict: pass"), "oldest event renders first");
}

{
  // B1007: the exact reported envelope -- {type:"user", message:{role:"user",
  // content:[{tool_use_id, type:"tool_result", content:<string>}]}} -- with
  // content directly on the tool_result item (first-class, no decode needed).
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_bfd9f3aaaaaaaaaaaaaaaaaaaayv", type: "tool_result", content: "1330\t acknowledged_turn_id = current_turn_id\n1331\t session.mark_acknowledged()" }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert.strictEqual(events[0].kind, "event");
  assert.strictEqual(events[0].title, "Tool result");
  assert(events[0].message.includes("1330\t acknowledged_turn_id = current_turn_id"));
  assert(events[0].message.includes("1331\t session.mark_acknowledged()"));
  assert(!events[0].message.includes("tool_use_id"));
  assert(!events[0].message.includes("\"role\""));
  assert(!JSON.stringify({ title: events[0].title, label: events[0].label, message: events[0].message }).includes("tool_result"));
}

{
  // Content-block array form: tool_result.content is an array of blocks.
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_02", type: "tool_result", content: [{ type: "text", text: "line one\nline two" }] }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert(events[0].message.includes("line one"));
  assert(events[0].message.includes("line two"));
}

{
  // Legacy nested tool_result.content form -- recognized one level deep only.
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_03", type: "tool_result", content: { content: "legacy nested body" } }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert(events[0].message.includes("legacy nested body"));
}

{
  // Malformed: no recognizable content -- degrades to the existing generic
  // fallback instead of throwing.
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_04", type: "tool_result" }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert.strictEqual(events[0].kind, "event");
}

{
  // Oversized: deterministic bounded truncation, never the full raw text.
  const big = "x".repeat(20000);
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_05", type: "tool_result", content: big }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert(events[0].message.length < big.length);
  assert(events[0].message.includes("...[truncated]"));
}

{
  // Multi-result: more than one tool_result block in the same content array.
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [
      { tool_use_id: "tool_06a", type: "tool_result", content: "first result body" },
      { tool_use_id: "tool_06b", type: "tool_result", content: "second result body" },
    ] } },
  ));
  assert.strictEqual(events.length, 1);
  assert(events[0].message.includes("first result body"));
  assert(events[0].message.includes("second result body"));
  assert.strictEqual(events[0].title, "Tool result (2)");
}

{
  // JSON-string form: message.content itself arrives as a JSON-encoded
  // string (one bounded decode) rather than a native array.
  const encoded = JSON.stringify([{ tool_use_id: "tool_07", type: "tool_result", content: "decoded from json string" }]);
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: encoded } },
  ));
  assert.strictEqual(events.length, 1);
  assert(events[0].message.includes("decoded from json string"));
}

{
  // Existing redaction still applies to tool_result excerpt text.
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_08", type: "tool_result", content: "read /tmp/worktree/secret/keys.txt token sk_test_abcdefghijklmnopqrstuvwxyz" }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert(!events[0].message.includes("/tmp/worktree"));
  assert(!events[0].message.includes("sk_test"));
}

{
  // Injection-shaped content stays inert: never innerHTML, always textContent.
  const events = api.timelineEventsFromText(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_09", type: "tool_result", content: "<img src=x onerror=alert(1)> <script>alert(2)</script>" }] } },
  ));
  assert.strictEqual(events.length, 1);
  assert(events[0].message.includes("<img"));
  assert(events[0].message.includes("<script>"));

  api.renderFormattedLiveOutput(lines(
    { type: "user", message: { role: "user", content: [{ tool_use_id: "tool_09b", type: "tool_result", content: "<img src=x onerror=alert(1)>" }] } },
  ));
  const container = document.querySelector("#detail-live-output-container");
  assert(container.textContent.includes("<img src=x"));
}

{
  // NF-2026-00182: live provider reasoning deltas are RENDERED, never dropped.
  // Before: a Copilot CLI / Codex / Claude reasoning delta was dropped (Claude's
  // stream_event content_block_delta reasoning shapes fell through to a
  // contentless "stream event / Structured event: type, event" generic row, and
  // the reasoning text was discarded) -- so a healthy, actively-reasoning worker
  // showed nothing and looked dead. After: each reasoning shape renders one
  // explicit "Reasoning" row carrying the (redacted) reasoning text.
  // Chosen behaviour: RENDER (not "reasoning not shown"), because silence that
  // reads as death is the defect.

  // Anthropic thinking_delta.
  const thinking = api.timelineEventsFromText(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "thinking_delta", thinking: "Checking the mcp config path" } } },
  ));
  assert.strictEqual(thinking.length, 1, "thinking_delta renders one row, never dropped");
  assert.strictEqual(thinking[0].title, "Reasoning");
  assert.strictEqual(thinking[0].state, "running");
  assert(thinking[0].message.includes("Checking the mcp config path"));

  // OpenAI/Copilot-style reasoning_delta on a content_block_delta.
  const reasoningDelta = api.timelineEventsFromText(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "reasoning_delta", text: "Weighing the two candidate fixes" } } },
  ));
  assert.strictEqual(reasoningDelta.length, 1);
  assert.strictEqual(reasoningDelta[0].title, "Reasoning");
  assert(reasoningDelta[0].message.includes("Weighing the two candidate fixes"));

  // Copilot CLI item-stream reasoning: the reasoning text must surface, not a
  // contentless generic summary.
  const itemReasoning = api.timelineEventsFromText(lines(
    { type: "item.started", item: { type: "reasoning", text: "Analyzing the failing test" } },
  ));
  assert.strictEqual(itemReasoning.length, 1);
  assert.strictEqual(itemReasoning[0].title, "Reasoning");
  assert(itemReasoning[0].message.includes("Analyzing the failing test"));
  assert(!itemReasoning[0].message.includes("Structured event"));

  // Redaction still applies to reasoning text (paths/tokens scrubbed).
  const secretReasoning = api.timelineEventsFromText(lines(
    { type: "reasoning", reasoning: "reading /tmp/worktree/secret/keys.txt token sk_test_abcdefghijklmnopqrstuvwxyz" },
  ));
  assert.strictEqual(secretReasoning.length, 1);
  assert.strictEqual(secretReasoning[0].title, "Reasoning");
  assert(!secretReasoning[0].message.includes("/tmp/worktree"));
  assert(!secretReasoning[0].message.includes("sk_test"));

  // A reasoning delta renders visibly in the formatted feed -- no blank panel.
  api.renderFormattedLiveOutput(lines(
    { type: "stream_event", event: { type: "content_block_delta", index: 0, delta: { type: "reasoning_delta", text: "Deciding the launcher path" } } },
  ));
  const rendered = document.querySelector("#detail-live-output-container").textContent;
  assert(rendered.includes("Reasoning"));
  assert(rendered.includes("Deciding the launcher path"));

  const bareStringDelta = api.timelineEventsFromText(lines(
    { type: "reasoning", delta: "Inspecting the canonical task state" },
  ));
  assert.strictEqual(bareStringDelta.length, 1);
  assert.strictEqual(bareStringDelta[0].title, "Reasoning");
  assert(bareStringDelta[0].message.includes("Inspecting the canonical task state"));

  const resultWithAuxiliaryReasoning = api.timelineEventsFromText(lines(
    { type: "result", result: "verified result", reasoning: "auxiliary metadata" },
  ));
  assert.strictEqual(resultWithAuxiliaryReasoning.length, 1);
  assert.strictEqual(resultWithAuxiliaryReasoning[0].kind, "result");
  assert.strictEqual(resultWithAuxiliaryReasoning[0].title, "Result");
  assert(resultWithAuxiliaryReasoning[0].message.includes("verified result"));

  const toolResultWithAuxiliaryReasoning = api.timelineEventsFromText(lines(
    {
      type: "user",
      reasoning: "auxiliary metadata",
      message: {
        role: "user",
        content: [{ type: "tool_result", tool_use_id: "tool_reasoning_guard", content: "tool output" }],
      },
    },
  ));
  assert.strictEqual(toolResultWithAuxiliaryReasoning.length, 1);
  assert.strictEqual(toolResultWithAuxiliaryReasoning[0].title, "Tool result");
  assert.notStrictEqual(toolResultWithAuxiliaryReasoning[0].title, "Reasoning");
  assert(toolResultWithAuxiliaryReasoning[0].message.includes("tool output"));
}

{
  // NF-2026-00224: single live-output poll owner. The server
  // (aiworkhub.process_launcher.read_live_output_for_task) is the sole generator
  // of a task's live output; this poll chain is its sole consumer. Two liveOutput
  // responses for the same selected task (e.g. the initial request plus a manual
  // refresh) must collapse to exactly one pending poll, never two concurrent
  // re-armed chains both posting requestLiveOutput. Instrument the timer to count
  // live poll owners.
  let nextHandle = 1;
  const liveTimers = new Set();
  const priorSetTimeout = global.window.setTimeout;
  const priorClearTimeout = global.window.clearTimeout;
  global.window.setTimeout = () => { const handle = nextHandle; nextHandle += 1; liveTimers.add(handle); return handle; };
  global.window.clearTimeout = (handle) => { liveTimers.delete(handle); };
  try {
    api.startLiveOutputPolling("owner-task");
    const payload = {
      ok: true,
      task_id: "owner-task",
      output: lines({ type: "item.started", item: { type: "command_execution", command: "echo owner" } }) + "\n",
      next_cursor: 7,
      liveness_state: "running",
    };
    api.renderLiveOutput(payload); // first terminal outcome -> arms poll #1
    api.renderLiveOutput(payload); // second response -> must re-use the single owner
    assert.strictEqual(liveTimers.size, 1, "exactly one live-output poll owner after two responses");
    // The ok:false terminal outcome also re-arms (NF-2026-00297) without leaking
    // a second owner.
    api.renderLiveOutput({ ok: false, task_id: "owner-task", reason: "output_unavailable" });
    assert.strictEqual(liveTimers.size, 1, "ok:false re-arm stays single-owner");
  } finally {
    global.window.setTimeout = priorSetTimeout;
    global.window.clearTimeout = priorClearTimeout;
  }
}

{
  const visible = { type: "aiworkhub_tool_activity", request_id: "a".repeat(32), repo_id: "repo_test",
    sequence: 1, kind: "tool", call_id: "call-1", tool_name: "read", tool_state: "completed",
    input_preview: '{"path":"src/a.txt"}', output_preview: "ქართული 😀 <script>" + "visible line ".repeat(220) + "END",
    preview_truncated: false };
  const parsed = api.timelineEventsFromText(lines(visible));
  assert.strictEqual(parsed[0].title, "Tool activity");
  assert.strictEqual(parsed[0].activityInput, visible.input_preview);
  assert.strictEqual(parsed[0].activityOutput, visible.output_preview);
  api.renderFormattedLiveOutput(lines(visible));
  const rendered = document.querySelector("#detail-live-output-container");
  assert(rendered.textContent.includes("ქართული 😀 <script>"));
  assert(rendered.textContent.includes("visible line ".repeat(220)), "bounded payload is fully viewable, not 180/2000-char raw truncation");
  assert(!rendered.innerHTML.includes("<script>"), "tool previews use textContent, never HTML");
  const status = api.timelineEventsFromText(lines({type:"aiworkhub_tool_activity", kind:"status", capture_status:"limited", dropped_events:3}));
  assert(status[0].message.includes("limited"));
  assert(status[0].message.includes("3"));
}
module.exports = { api, document };
console.log("live-output-formatting.test.js: ok");
