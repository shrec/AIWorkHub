"use strict";

// NF-2026-03396: the Tool Use page prints real call outcomes (calls - failures
// of calls), never the gates' evidence counter successful_call_count_by_tool.

const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");

const appSource = require("./helpers/source-text").appSource();

// Extracts the shipped outcome label and renderToolUse verbatim from app.js so
// the assertions exercise the production code, not a test-only copy.
function shippedRenderSource() {
  const start = appSource.indexOf("function toolCallOutcomeLabel(");
  const end = appSource.indexOf("\nfunction kpiPercent(", start);
  assert.notEqual(start, -1, "toolCallOutcomeLabel not found in app.js");
  assert.notEqual(end, -1, "end of renderToolUse not found in app.js");
  return appSource.slice(start, end);
}

function fakeElement(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    title: "",
    style: {},
    children: [],
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this.children.push(node); return node; },
    replaceChildren(...nodes) { this.children = nodes; },
  };
}

function collectText(node, out = []) {
  if (!node) return out;
  if (node.textContent) out.push(node.textContent);
  for (const child of node.children || []) collectText(child, out);
  return out;
}

function renderRows(telemetry) {
  const harness = `
    "use strict";
    function numberValue(value) {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : 0;
    }
    function formatCount(value) { return String(numberValue(value)); }
    function formatBytes(value) { return numberValue(value) + " B"; }
    function createElement(tag, className, text) {
      const element = document.createElement(tag);
      if (className) { element.className = className; }
      if (text !== undefined && text !== null) { element.textContent = String(text); }
      return element;
    }
    const elements = { toolUseList: document.createDocumentFragment() };
    ${shippedRenderSource()}
    renderToolUse({ source_graph_telemetry: telemetry });
    result.value = elements.toolUseList;
  `;
  const result = { value: null };
  const context = vm.createContext({
    document: {
      createElement: (tag) => fakeElement(tag),
      createDocumentFragment: () => fakeElement("fragment"),
    },
    telemetry,
    result,
  });
  vm.runInContext(harness, context);
  return collectText(result.value);
}

function toolRowText(telemetry, toolName) {
  const texts = renderRows(telemetry);
  const index = texts.indexOf(toolName);
  assert.notEqual(index, -1, `${toolName} row not rendered`);
  return texts[index + 1];
}

const GATE_COUNTER_ONLY = { source_graph: 83, validation_command: 0 };

test("source_graph with 2 failed of 248 calls shows 246/248 successful, not the gate counter", () => {
  const text = toolRowText({
    gated_tasks: 1,
    tool_call_counts: { source_graph: 248 },
    tool_success_counts: { source_graph: 83 },
    tool_failure_counts: { source_graph: 2 },
    tool_failure_unmeasured_calls: {},
  }, "source_graph");
  assert.match(text, /^246\/248 successful · 2 failed · /);
  assert.doesNotMatch(text, /83\/248/);
});

test("validation_command with 51 calls and no failures shows 51/51", () => {
  const text = toolRowText({
    gated_tasks: 1,
    tool_call_counts: { validation_command: 51 },
    tool_success_counts: GATE_COUNTER_ONLY,
    tool_failure_counts: {},
    tool_failure_unmeasured_calls: {},
  }, "validation_command");
  assert.match(text, /^51\/51 successful · /);
  assert.doesNotMatch(text, /failed/);
});

test("a run without a failure number is reported as not measured, never as zero failures", () => {
  const unmeasured = toolRowText({
    gated_tasks: 1,
    tool_call_counts: { source_graph: 10 },
    tool_success_counts: { source_graph: 10 },
    tool_failure_counts: {},
    tool_failure_unmeasured_calls: { source_graph: 10 },
  }, "source_graph");
  assert.match(unmeasured, /^failures not measured · /);
  assert.doesNotMatch(unmeasured, /successful/);

  // A snapshot that predates the rollup field entirely is also unmeasured.
  const legacy = toolRowText({
    gated_tasks: 1,
    tool_call_counts: { source_graph: 10 },
    tool_success_counts: { source_graph: 10 },
  }, "source_graph");
  assert.match(legacy, /^failures not measured · /);
  assert.doesNotMatch(legacy, /successful/);
});

test("a mix of measured and unmeasured runs names the unmeasured calls", () => {
  const text = toolRowText({
    gated_tasks: 2,
    tool_call_counts: { source_graph: 12 },
    tool_failure_counts: { source_graph: 1 },
    tool_failure_unmeasured_calls: { source_graph: 4 },
  }, "source_graph");
  assert.match(text, /^7\/8 successful · 1 failed · 4 calls not measured for failures · /);
});
