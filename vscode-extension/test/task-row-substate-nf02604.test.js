"use strict";

// NF-2026-02604: a PROCESSING card's row says what it is doing. The task table
// rendered only task.stale and task.validation_status in its Signal cell, so a
// card whose finalizer had been queued for a host slot for 40 minutes read
// "None / 1h ago". The server already merges liveness_state and
// validation_progress into every row; these tests hold that the row now shows
// them, and that a row without them renders exactly as before.
//
// The block under test is extracted VERBATIM from the shipped media/app.js
// (marker-delimited, as history-charts.test.js does), so the assertions
// exercise the real production path, not a parallel copy.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const root = path.resolve(__dirname, "..");
const appSource = fs.readFileSync(path.join(root, "media", "app.js"), "utf8");
const dashboardSource = fs.readFileSync(
  path.join(root, "..", "src", "aiworkhub", "dashboard_static", "dashboard.js"),
  "utf8",
);

const START = "// ═══ TASK_ROW_SUBSTATE_BEGIN";
const END = "// ═══ TASK_ROW_SUBSTATE_END";

function sliceBetween(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `source must declare ${startMarker}`);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, `source must still declare ${endMarker} after ${startMarker}`);
  return source.slice(start, end);
}

// ── A DOM small enough to reason about; textContent is the only text sink ──
function makeElement(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    title: "",
    children: [],
    get childNodes() { return this.children; },
    appendChild(child) { this.children.push(child); return child; },
  };
}

function load(source, helpers) {
  const api = {};
  const harness = `
    "use strict";
    function createElement(tag, className, text) {
      const element = document.createElement(tag);
      if (className) { element.className = className; }
      if (text !== undefined && text !== null) { element.textContent = String(text); }
      return element;
    }
    ${helpers}
    ${source}
    api.taskLiveSubstate = taskLiveSubstate;
    api.taskActivityTimestamp = taskActivityTimestamp;
    if (typeof renderTaskSignals === "function") api.renderTaskSignals = renderTaskSignals;
  `;
  vm.runInNewContext(harness, { api, document: { createElement: makeElement }, Date, Map, Number, String });
  return api;
}

const appApi = load(
  sliceBetween(appSource, START, END),
  sliceBetween(appSource, "function validationClass(value)", "// The row's second line"),
);
const dashboardApi = load(
  sliceBetween(dashboardSource, "const TASK_SUBSTATE_MAX_CHARS", "function renderTaskTable()"),
  "",
);

const badgeTexts = (stack) => stack.children.map((node) => [node.className, node.textContent]);

const WAITING = "validating 3 command(s), 540.0s · neighbours waiting for host slot (3/3 held) 9m";

test("a finalizing row with progress shows its stage as a live badge", () => {
  const stack = appApi.renderTaskSignals({
    task_id: "t1",
    liveness_state: "finalizing",
    validation_progress: WAITING,
  });
  assert.equal(stack.children.length, 1);
  const [badge] = stack.children;
  assert.equal(badge.className, "signal-badge substate live");
  assert.equal(badge.textContent, `finalizing · ${WAITING}`);
  assert.match(badge.textContent, /neighbours waiting for host slot \(3\/3 held\) 9m/);
  assert.equal(badge.title, badge.textContent, "the full sub-state stays readable in the tooltip");
});

test("progress without a liveness state still reads as finalizing", () => {
  const live = appApi.taskLiveSubstate({ validation_progress: "validating 2 command(s), 3.0s · neighbours running 140 tests" });
  assert.equal(live.text, "finalizing · validating 2 command(s), 3.0s · neighbours running 140 tests");
});

test("a row without liveness renders exactly as before: None", () => {
  const stack = appApi.renderTaskSignals({ task_id: "t2" });
  assert.deepEqual(badgeTexts(stack), [["cell-secondary", "None"]]);
  assert.equal(appApi.taskLiveSubstate({ task_id: "t2" }), null);
});

test("stale and validation badges are kept beside the live badge", () => {
  const stack = appApi.renderTaskSignals({
    stale: true,
    validation_status: "failed",
    liveness_state: "alive",
  });
  assert.deepEqual(badgeTexts(stack), [
    ["signal-badge stale", "stale"],
    ["signal-badge fail", "failed"],
    ["signal-badge substate live", "worker running"],
  ]);
  // Without liveness, the old two badges and nothing else.
  assert.deepEqual(badgeTexts(appApi.renderTaskSignals({ stale: true, validation_status: "passed" })), [
    ["signal-badge stale", "stale"],
    ["signal-badge pass", "passed"],
  ]);
});

test("liveness states map explicitly; lost adds nothing and unknown is never 'running'", () => {
  assert.equal(appApi.taskLiveSubstate({ liveness_state: "alive" }).text, "worker running");
  assert.equal(appApi.taskLiveSubstate({ liveness_state: "quiet" }).text, "worker quiet");
  assert.equal(appApi.taskLiveSubstate({ liveness_state: "unresponsive" }).tone, "stale");
  assert.equal(appApi.taskLiveSubstate({ liveness_state: "lost" }), null);
  assert.deepEqual(badgeTexts(appApi.renderTaskSignals({ liveness_state: "lost" })), [["cell-secondary", "None"]]);
  const unknown = appApi.taskLiveSubstate({ liveness_state: "Zombie" });
  assert.equal(unknown.text, "worker zombie");
  assert.equal(unknown.tone, "");
});

test("a sub-state is bounded and whitespace-collapsed", () => {
  const live = appApi.taskLiveSubstate({ liveness_state: "finalizing", validation_progress: `a\n${"x".repeat(400)}` });
  assert.ok(live.text.length <= 160);
  assert.doesNotMatch(live.text, /\n/);
});

test("Activity picks the newer of updated_at and last_activity_at", () => {
  const older = "2026-12-11T08:00:00Z";
  const newer = "2026-12-11T09:05:00Z";
  assert.equal(appApi.taskActivityTimestamp({ updated_at: older, last_activity_at: newer }), newer);
  assert.equal(appApi.taskActivityTimestamp({ updated_at: newer, last_activity_at: older }), newer);
  assert.equal(appApi.taskActivityTimestamp({ updated_at: older }), older);
  assert.equal(appApi.taskActivityTimestamp({ last_activity_at: newer }), newer);
  assert.equal(appApi.taskActivityTimestamp({ updated_at: "garbage", last_activity_at: older }), older);
  assert.equal(appApi.taskActivityTimestamp({ updated_at: "garbage" }), "garbage",
    "an unparseable stamp still falls back to today's behaviour");
  assert.equal(appApi.taskActivityTimestamp({}), null);
});

test("the task table uses the extracted helpers, through textContent only", () => {
  const render = appSource.match(/function renderTaskTable\(\) \{([\s\S]*?)\n\}/);
  assert.ok(render, "app.js must still declare renderTaskTable");
  assert.match(render[1], /signalCell\.appendChild\(renderTaskSignals\(task\)\);/);
  assert.match(render[1], /const activityAt = taskActivityTimestamp\(task\);/);
  assert.doesNotMatch(render[1], /task\.updated_at \|\| task\.last_activity_at/,
    "Activity must no longer prefer updated_at blindly");
  assert.doesNotMatch(sliceBetween(appSource, START, END), /innerHTML|insertAdjacentHTML|outerHTML/);
});

test("dashboard.js mirrors the same sub-state and Activity rules", () => {
  const rows = [
    { liveness_state: "finalizing", validation_progress: WAITING },
    { validation_progress: "validating 1 command(s), 0s" },
    { liveness_state: "alive" },
    { liveness_state: "quiet" },
    { liveness_state: "unresponsive" },
    { liveness_state: "lost" },
    { liveness_state: "zombie" },
    {},
  ];
  for (const row of rows) {
    assert.deepEqual(
      JSON.parse(JSON.stringify(dashboardApi.taskLiveSubstate(row))),
      JSON.parse(JSON.stringify(appApi.taskLiveSubstate(row))),
      `dashboard.js disagrees with app.js for ${JSON.stringify(row)}`,
    );
  }
  for (const row of [
    { updated_at: "2026-12-11T08:00:00Z", last_activity_at: "2026-12-11T09:05:00Z" },
    { updated_at: "2026-12-11T09:05:00Z", last_activity_at: "2026-12-11T08:00:00Z" },
    { updated_at: "garbage" },
    {},
  ]) {
    assert.equal(dashboardApi.taskActivityTimestamp(row), appApi.taskActivityTimestamp(row));
  }
  const render = dashboardSource.match(/function renderTaskTable\(\) \{([\s\S]*?)\n\}/);
  assert.ok(render);
  assert.match(render[1], /const live = taskLiveSubstate\(task\);/);
  assert.match(render[1], /const activityAt = taskActivityTimestamp\(task\);/);
  assert.match(render[1], /signal-badge fail/, "the provider-terminal badge is kept");
});
