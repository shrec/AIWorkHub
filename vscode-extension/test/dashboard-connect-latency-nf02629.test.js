"use strict";

// NF-2026-02629, dashboard connect latency slice 1.
// (1) MEASURE: the dashboard first-connect receipt carries six monotonic marks
//     in order, positive phase durations, a total and a dominant phase, and is
//     logged exactly once per dashboard client generation -- never per poll.
//     Driven through the real DashboardProcessClient spawn/stdout path,
//     pushSnapshotOnce and paintFullSnapshot with a fake child process.
// (2) BACK OFF WHEN HIDDEN: the shipped manager chat and live output poll code
//     from media/app.js, run against a fake document, posts nothing while
//     document.visibilityState is "hidden"; the visible edge requests once and
//     re-arms. No Python, no VS Code, no provider CLI.

const test = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const childProcess = require("child_process");
const fs = require("node:fs");
const Module = require("node:module");
const os = require("node:os");
const path = require("node:path");
const vm = require("node:vm");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const originalLoad = Module._load;
const fakeVscode = {
  workspace: {
    workspaceFolders: [],
    getConfiguration: () => ({ get: () => 10000, inspect: () => ({}) }),
  },
  window: {
    createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }),
  },
  Uri: { joinPath: (...parts) => ({ fsPath: parts.map((part) => part.fsPath || part).join("/") }) },
  ViewColumn: { Active: 1 },
  ConfigurationTarget: { Global: 1 },
};

Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};

let extension;
try {
  extension = require(extensionPath);
} finally {
  Module._load = originalLoad;
}

const internals = extension.__testInternals;
const RECEIPT_PREFIX = "dashboard_first_connect_timings ";
// Objects built inside the vm-loaded webview code carry that realm's
// Object.prototype, so strict deep equality compares plain copies of them.
const plain = (value) => JSON.parse(JSON.stringify(value));

// Drains promise continuations without advancing any timer.
async function flush() {
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

// What the real DashboardProcessClient._spawn wires up: stdio streams, exit and
// error events. No pid, so treeKillMcpChild never shells out for this fake.
function fakeChild() {
  const child = new EventEmitter();
  child.pid = undefined;
  child.exitCode = null;
  child.signalCode = null;
  child.killed = false;
  child.kill = () => {
    child.killed = true;
    return true;
  };
  child.frames = [];
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  child.stdin = new EventEmitter();
  child.stdin.write = (frame, callback) => {
    child.frames.push(JSON.parse(frame));
    if (callback) callback(null);
    return true;
  };
  return child;
}

function reply(client, child, frame, result) {
  client._onStdout(child, Buffer.from(`${JSON.stringify({ id: frame.id, result })}\n`, "utf8"));
}

// One scripted reading per recorded mark, in order, so every phase has a known
// duration; any further reading advances by 1 ms.
function scriptedClock(readings) {
  const queue = [...readings];
  let last = 0;
  return () => {
    last = queue.length > 0 ? queue.shift() : last + 1;
    return last;
  };
}

test("first connect logs one ordered six-mark receipt per client generation, never per poll", async () => {
  const lines = [];
  const receiptLines = () => lines.filter((line) => line.startsWith(RECEIPT_PREFIX));
  const children = [];
  const realSpawn = childProcess.spawn;
  // Everything patched or created from here on is undone by the finally, even
  // when the client constructor or the clock binding throws.
  let root = null;
  let client = null;
  try {
    childProcess.spawn = () => {
      const child = fakeChild();
      children.push(child);
      return child;
    };
    // A request-scoped repository root: the real spawn path provisions its
    // repo-local coordinator capability under it.
    root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-nf02629-"));
    client = new internals.DashboardProcessClient(
      root,
      { appendLine: (line) => lines.push(line) },
      { uriStr: "file:///nf02629", repoId: "repo_nf02629" },
      "episode_nf02629",
    );
    client._resolvePython = async () => ({ command: "python", argsPrefix: [] });
    client._convergeBackgroundServices = () => {};
    // activation 0, child spawn 120, first reply 9600, full request 9610,
    // full reply 15010, posted 15060 (ms after activation).
    internals.bindDashboardFirstConnectClockForTest(scriptedClock([1000, 1120, 10600, 10610, 16010, 16060]));
    internals.noteDashboardActivationStart();
    const messages = [];
    const view = new internals.ViewState((message) => messages.push(message));
    view.bindClient(client);

    const first = internals.pushSnapshotOnce(view, { client });
    await flush();
    assert.equal(children.length, 1, "the first snapshot call spawns the dashboard child");
    const child = children[0];
    assert.deepEqual(child.frames.map((frame) => frame.arguments), [{ full: false }]);
    reply(client, child, child.frames[0], { status_counts: {} });
    await flush();
    assert.deepEqual(child.frames.map((frame) => frame.arguments), [{ full: false }, { full: true }]);
    assert.deepEqual(receiptLines(), [], "nothing is logged before the first full snapshot is posted");
    reply(client, child, child.frames[1], { snapshot_mode: "full", marker: "first" });
    await first;
    assert.deepEqual(messages.map((message) => message.type), ["snapshotSummary", "snapshot"]);

    assert.equal(receiptLines().length, 1, "the first full paint logs one receipt");
    const receipt = internals.lastDashboardFirstConnectReceipt();
    assert.deepEqual(JSON.parse(receiptLines()[0].slice(RECEIPT_PREFIX.length)), receipt);
    assert.deepEqual(Object.keys(receipt.marks_ms), [
      "activation_start",
      "child_spawn",
      "child_first_reply",
      "snapshot_request_sent",
      "snapshot_reply_received",
      "snapshot_posted",
    ]);
    assert.deepEqual(Object.keys(receipt.marks_ms), [...internals.DASHBOARD_FIRST_CONNECT_MARKS]);
    assert.deepEqual(Object.values(receipt.marks_ms), [0, 120, 9600, 9610, 15010, 15060]);
    assert.deepEqual(receipt.phases_ms, {
      "activation_start->child_spawn": 120,
      "child_spawn->child_first_reply": 9480,
      "child_first_reply->snapshot_request_sent": 10,
      "snapshot_request_sent->snapshot_reply_received": 5400,
      "snapshot_reply_received->snapshot_posted": 50,
    });
    const durations = Object.values(receipt.phases_ms);
    assert.ok(durations.every((ms) => ms > 0), "every phase duration is positive");
    assert.equal(receipt.total_ms, 15060);
    assert.equal(durations.reduce((sum, ms) => sum + ms, 0), receipt.total_ms);
    assert.equal(receipt.dominant_phase, "child_spawn->child_first_reply");
    assert.equal(receipt.generation, 1);
    assert.equal(receipt.complete, true);
    assert.equal(receipt.ordered, true);

    // A poll on the same child: this generation's marks and log stay closed.
    const poll = internals.pushSnapshotOnce(view, { client });
    await flush();
    assert.equal(child.frames.length, 3);
    reply(client, child, child.frames[2], { snapshot_mode: "full", marker: "poll" });
    await poll;
    assert.equal(messages.filter((message) => message.type === "snapshot").length, 2);
    assert.equal(receiptLines().length, 1, "a poll never logs another receipt");
    assert.equal(internals.lastDashboardFirstConnectReceipt(), receipt);

    // The hidden stop ends this child; the next snapshot respawns it as
    // generation 2, which logs exactly one receipt of its own.
    client.stop("dashboard_process_hidden");
    const respawn = internals.pushSnapshotOnce(view, { client });
    await flush();
    assert.equal(children.length, 2, "the next snapshot respawns the child");
    const next = children[1];
    assert.equal(next.frames.length, 1);
    reply(client, next, next.frames[0], { snapshot_mode: "full", marker: "respawn" });
    await respawn;
    assert.equal(receiptLines().length, 2, "a new client generation logs once");
    const second = internals.lastDashboardFirstConnectReceipt();
    assert.equal(second.generation, 2);
    assert.deepEqual(Object.keys(second.marks_ms), [...internals.DASHBOARD_FIRST_CONNECT_MARKS]);
    assert.equal(second.marks_ms.activation_start, null, "generation 1 consumed the anchor when it logged");
    // Judged on the five marks a respawn can carry, it is complete.
    assert.equal(second.complete, true);
    // A respawned child's first frame is the full request itself, so its first
    // reply follows the request: the receipt says so instead of hiding it.
    assert.equal(second.ordered, false);
    // Its first reply and full reply are one frame, so that phase may be 0 ms.
    assert.ok(Object.values(second.phases_ms).every((ms) => ms >= 0));
    assert.equal(second.total_ms, Object.values(second.phases_ms).reduce((sum, ms) => sum + ms, 0));

    const poll2 = internals.pushSnapshotOnce(view, { client });
    await flush();
    reply(client, next, next.frames[1], { snapshot_mode: "full", marker: "poll-2" });
    await poll2;
    assert.equal(receiptLines().length, 2, "polls on generation 2 never log either");

    // A reloaded view asks for the summary first, so this respawn's five marks
    // fall in canonical order: without the anchor it never had, it is complete
    // and ordered.
    client.stop("dashboard_process_hidden");
    const reloadedMessages = [];
    const reloaded = new internals.ViewState((message) => reloadedMessages.push(message));
    const reload = internals.pushSnapshotOnce(reloaded, { client });
    await flush();
    assert.equal(children.length, 3);
    const third = children[2];
    assert.deepEqual(third.frames.map((frame) => frame.arguments), [{ full: false }]);
    reply(client, third, third.frames[0], { status_counts: {} });
    await flush();
    assert.deepEqual(third.frames.map((frame) => frame.arguments), [{ full: false }, { full: true }]);
    reply(client, third, third.frames[1], { snapshot_mode: "full", marker: "reload" });
    await reload;
    assert.deepEqual(reloadedMessages.map((message) => message.type), ["snapshotSummary", "snapshot"]);
    assert.equal(receiptLines().length, 3);
    const reloadReceipt = internals.lastDashboardFirstConnectReceipt();
    assert.equal(reloadReceipt.generation, 3);
    assert.equal(reloadReceipt.marks_ms.activation_start, null);
    assert.equal(reloadReceipt.complete, true);
    assert.equal(reloadReceipt.ordered, true);
    assert.deepEqual(Object.keys(reloadReceipt.phases_ms), [
      "child_spawn->child_first_reply",
      "child_first_reply->snapshot_request_sent",
      "snapshot_request_sent->snapshot_reply_received",
      "snapshot_reply_received->snapshot_posted",
    ]);
    assert.ok(Object.values(reloadReceipt.phases_ms).every((ms) => ms > 0));
    assert.equal(reloadReceipt.total_ms, Object.values(reloadReceipt.phases_ms).reduce((sum, ms) => sum + ms, 0));

    // A child stopped before its first paint does not consume a fresh
    // activation anchor: the respawn that does connect still carries it.
    internals.noteDashboardActivationStart();
    client.stop("dashboard_process_hidden");
    const reopenedMessages = [];
    const reopened = new internals.ViewState((message) => reopenedMessages.push(message));
    const reopen = internals.pushSnapshotOnce(reopened, { client });
    await flush();
    assert.equal(children.length, 4);
    // Generation 4 is stopped with its summary request still unanswered.
    client.stop("dashboard_process_hidden");
    await flush();
    assert.equal(children.length, 5, "the full request respawns the stopped child");
    const fifth = children[4];
    reply(client, fifth, fifth.frames[0], { snapshot_mode: "full", marker: "reopen" });
    await reopen;
    assert.deepEqual(reopenedMessages.map((message) => message.type), ["snapshot"]);
    assert.equal(receiptLines().length, 4, "the stopped generation logged nothing");
    const anchored = internals.lastDashboardFirstConnectReceipt();
    assert.equal(anchored.generation, 5);
    assert.equal(anchored.marks_ms.activation_start, 0, "the respawn that connects keeps the anchor");
    assert.equal(anchored.complete, true);
  } finally {
    childProcess.spawn = realSpawn;
    internals.bindDashboardFirstConnectClockForTest(null);
    try {
      if (client) client.dispose();
    } finally {
      if (root) fs.rmSync(root, { recursive: true, force: true });
    }
  }
});

// ── media/app.js: the shipped poll code under a fake document ───────────────

const appSource = fs.readFileSync(path.join(__dirname, "..", "media", "app.js"), "utf8");

function extractSlice(source, startMarker, endMarker, label) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `${label}: start marker not found`);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(end, -1, `${label}: end marker not found`);
  return source.slice(start, end + endMarker.length);
}

const SESSION_ID = `mls-${"a".repeat(32)}`;

function loadPollHarness(stateOverrides = {}) {
  const managerChatPoll = extractSlice(
    appSource,
    "function webviewHidden() {",
    'document.addEventListener("visibilitychange", resumeManagerChatPoll);',
    "manager chat poll",
  );
  const liveOutputPoll = extractSlice(
    appSource,
    "function scheduleNextLiveOutputPoll(taskId, delayMs = LIVE_OUTPUT_POLL_MS) {",
    'document.addEventListener("visibilitychange", resumeLiveOutputPoll);',
    "live output poll",
  );
  const listeners = {};
  const document = {
    visibilityState: "visible",
    addEventListener(type, handler) {
      (listeners[type] = listeners[type] || []).push(handler);
    },
  };
  // A virtual clock: advance() runs every timer that falls due, in due order.
  let now = 0;
  let nextTimerId = 1;
  const timers = [];
  const window = {
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.push({ id, fn, delay, due: now + delay });
      return id;
    },
    clearTimeout(id) {
      const index = timers.findIndex((timer) => timer.id === id);
      if (index !== -1) timers.splice(index, 1);
    },
  };
  const posts = [];
  const state = {
    managerChatSession: null,
    managerChatLastSeq: 0,
    managerChatPollTimer: null,
    managerChatRunning: false,
    managerChatPollErrors: 0,
    liveOutputTimer: null,
    liveOutputTaskId: null,
    liveOutputCursor: 0,
    ...stateOverrides,
  };
  const context = {
    document,
    window,
    state,
    vscode: { postMessage: (message) => posts.push(message) },
    MANAGER_CHAT_POLL_MS: 1500,
    LIVE_OUTPUT_POLL_MS: 4000,
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${managerChatPoll}\n${liveOutputPoll}\n` +
      "this.api = { scheduleManagerChatPoll, requestManagerChatEvents, scheduleNextLiveOutputPoll };",
    context,
  );
  return {
    api: context.api,
    state,
    posts,
    timers,
    setVisibility(value) {
      document.visibilityState = value;
      for (const handler of listeners.visibilitychange || []) handler({ type: "visibilitychange" });
    },
    advance(ms) {
      const until = now + ms;
      for (;;) {
        const due = timers
          .filter((timer) => timer.due <= until)
          .sort((a, b) => a.due - b.due || a.id - b.id)[0];
        if (!due) break;
        timers.splice(timers.indexOf(due), 1);
        now = due.due;
        due.fn();
      }
      now = until;
    },
  };
}

test("a hidden webview posts no manager chat poll; the visible edge requests once and re-arms", () => {
  const harness = loadPollHarness({ managerChatSession: SESSION_ID, managerChatLastSeq: 7 });
  const events = () => harness.posts.filter((message) => message.type === "managerLoopEvents");

  harness.api.scheduleManagerChatPoll();
  assert.equal(harness.timers.length, 1, "a visible panel arms the poll");
  harness.setVisibility("hidden");
  // Several idle poll periods plus the 15 s reply watchdog, all while hidden.
  harness.advance(20 * 1500 + 15000);
  // A reply-driven request while hidden is skipped as well.
  harness.api.requestManagerChatEvents();
  assert.deepEqual(events(), [], "a hidden panel posts zero managerLoopEvents requests");
  assert.deepEqual(harness.posts, [], "nor any status read");
  assert.equal(harness.timers.length, 0, "the hidden tick does not re-arm");
  assert.equal(harness.state.managerChatPollTimer, null);

  harness.setVisibility("visible");
  // The visible edge runs the skipped tick at once: one 1 ms timer, nothing posted beside it.
  assert.deepEqual(harness.posts, []);
  assert.equal(harness.timers.length, 1);
  assert.equal(harness.timers[0].delay, 1);
  harness.advance(1);
  assert.deepEqual(
    plain(events()),
    [{ type: "managerLoopEvents", sessionId: SESSION_ID, afterSeq: 7 }],
    "the visible edge requests exactly once, immediately",
  );
  assert.equal(harness.timers.length, 1, "and re-arms the poll");
  assert.equal(harness.timers[0].delay, 15000, "under the tick's reply watchdog");
  assert.equal(harness.state.managerChatPollTimer, harness.timers[0].id);

  // The events reply re-arms the normal cadence, which keeps polling while visible.
  harness.api.scheduleManagerChatPoll();
  assert.equal(harness.timers.length, 1);
  assert.equal(harness.timers[0].delay, 1500, "at the normal cadence");
  harness.advance(1500);
  assert.equal(events().length, 2, "the re-armed poll keeps polling while visible");

  // A visible edge with nothing skipped sends nothing extra.
  harness.setVisibility("visible");
  assert.equal(events().length, 2);
});

test("the visible edge runs the skipped tick: a status pull and an events request under one watchdog", () => {
  const harness = loadPollHarness({ managerChatSession: SESSION_ID, managerChatLastSeq: 7 });

  harness.api.scheduleManagerChatPoll();
  harness.setVisibility("hidden");
  harness.advance(1500);
  assert.deepEqual(harness.posts, [], "the tick that fell due while hidden is skipped");
  assert.equal(harness.state.managerChatPollSuspended, true);
  assert.equal(harness.timers.length, 0);

  harness.setVisibility("visible");
  assert.deepEqual(harness.posts, [], "the visible edge posts nothing of its own");
  assert.equal(harness.timers.length, 1, "it arms only the skipped tick");
  assert.equal(harness.timers[0].delay, 1);
  harness.advance(1);
  // The hidden panel may have missed a server-side session rotation, so the tick
  // pulls status, then requests events, exactly like any other tick.
  assert.deepEqual(plain(harness.posts), [
    { type: "managerLoopStatus" },
    { type: "managerLoopEvents", sessionId: SESSION_ID, afterSeq: 7 },
  ]);
  assert.equal(harness.timers.length, 1, "no second timer is armed besides the tick's watchdog");
  assert.equal(harness.timers[0].delay, 15000);
  assert.equal(harness.state.managerChatPollTimer, harness.timers[0].id);
  assert.equal(harness.state.managerChatPollSuspended, false);
});

test("a hidden webview skips the live output poll; the visible edge sends it once", () => {
  const harness = loadPollHarness({ liveOutputTaskId: "task-1", liveOutputCursor: 42 });
  const requests = () => harness.posts.filter((message) => message.type === "requestLiveOutput");

  harness.api.scheduleNextLiveOutputPoll("task-1");
  harness.setVisibility("hidden");
  harness.advance(10 * 4000);
  assert.deepEqual(requests(), [], "no live output poll while hidden");

  harness.setVisibility("visible");
  assert.deepEqual(plain(requests()), [{ type: "requestLiveOutput", taskId: "task-1", cursor: 42 }]);
  harness.setVisibility("hidden");
  harness.setVisibility("visible");
  assert.equal(requests().length, 1, "a visible edge with nothing skipped sends nothing");
});
