"use strict";

// NF-2026-03133: an idle window asks less often. The manager chat poll slows
// from 1500 ms to 10 s while nothing changes, and the background convergence
// and dispatcher watchdog timers back off from 15 s to 60 s while healthy.
// Any sign of life returns each of them to its fast delay at once.

const assert = require("assert");
const fs = require("fs");
const Module = require("module");
const path = require("path");
const vm = require("vm");
const { test, mock } = require("node:test");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const extensionSource = fs.readFileSync(extensionPath, "utf8").replace(/\r\n/g, "\n");
const appSource = require("./helpers/source-text").appSource().replace(/\r\n/g, "\n");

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

const flush = () => new Promise((resolve) => setImmediate(resolve));

// ── media/app.js: the shipped manager chat poll code under a virtual clock ──

function extractSlice(source, startMarker, endMarker, label) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `${label}: start marker not found`);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(end, -1, `${label}: end marker not found`);
  return source.slice(start, end + endMarker.length);
}

const SESSION_ID = `mls-${"a".repeat(32)}`;
const OTHER_SESSION_ID = `mls-${"b".repeat(32)}`;

function loadChatHarness(stateOverrides = {}) {
  const slices = [
    extractSlice(
      appSource,
      "function webviewHidden() {",
      'document.addEventListener("visibilitychange", resumeManagerChatPoll);',
      "manager chat poll",
    ),
    extractSlice(
      appSource,
      "function renderManagerChatEventsResponse(payload) {",
      "// Status is the authority on running and the send queue, so every action reply pulls it exactly once,",
      "events reply",
    ),
    extractSlice(
      appSource,
      "function renderManagerChatAction(action, payload) {",
      "  scheduleManagerChatPoll();\n  return true;\n}",
      "action and bind reply",
    ),
    extractSlice(
      appSource,
      "function managerChatAdoptSession(sessionId, options = {}) {",
      "  if (kept > 0) showManagerChatNotice(options.notice || MANAGER_CHAT_SWITCH_NOTICE);\n}",
      "adopt session",
    ),
    extractSlice(
      appSource,
      "function managerChatConnectionLost(error) {",
      "  showManagerChatNotice(null);\n  applyManagerChatSessionUi();\n}",
      "connection lost and restored",
    ),
  ];
  const listeners = {};
  const document = {
    visibilityState: "visible",
    addEventListener(type, handler) {
      (listeners[type] = listeners[type] || []).push(handler);
    },
  };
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
    managerChatSession: SESSION_ID,
    managerChatLastSeq: 0,
    managerChatPollTimer: null,
    managerChatRunning: false,
    managerChatPollErrors: 0,
    managerChatEvents: [],
    managerChatHighestSeenTurn: 0,
    managerChatCheckpoint: null,
    ...stateOverrides,
  };
  const context = {
    document,
    window,
    state,
    vscode: { postMessage: (message) => posts.push(message) },
    MANAGER_CHAT_POLL_MS: 1500,
    MANAGER_CHAT_SWITCH_NOTICE: "switched",
    MANAGER_CHAT_RESTART_NOTICE: "restarted",
    MANAGER_CONSOLE_TERMINAL_TYPES: new Set(["turn_end"]),
    numberValue: (value) => Number(value) || 0,
    asArray: (value) => (Array.isArray(value) ? value : []),
    managerChatMergeEvents: (events) => events,
    managerChatWithThinkingNotes: (events) => events,
    managerChatEmptyTurnEnd: () => null,
    managerChatMaybeWriteCheckpoint: () => {},
    managerConsolePartialIsCurrent: () => false,
    managerConsoleScheduleRender: () => {},
    managerConsoleReset: () => {},
    showManagerChatNotice: () => {},
    applyManagerChatSessionUi: () => {},
    managerChatApplyActionReply: () => {},
    managerChatPendingEchoes: () => [],
    managerChatKeepTranscript: () => 0,
    managerChatCheckpointFor: () => null,
    managerChatWriteCheckpoint: () => {},
    renderManagerChatEvents: () => {},
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${slices.join("\n")}\n` +
      "this.api = { scheduleManagerChatPoll, renderManagerChatEventsResponse, renderManagerChatAction, " +
      "managerChatBindReply, managerChatAdoptSession, managerChatPollDelay };",
    context,
  );
  const harness = {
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
    // One successful events reply with nothing new.
    quietReply() {
      context.api.renderManagerChatEventsResponse({ ok: true, session_id: state.managerChatSession, events: [], last_seq: 0 });
    },
    // The delay of the one armed poll timer.
    pendingDelay() {
      assert.equal(timers.length, 1, "exactly one poll timer is armed");
      return timers[0].delay;
    },
  };
  return harness;
}

// A harness whose idle poll has backed off to its 10 s ceiling.
function backedOffHarness(stateOverrides) {
  const harness = loadChatHarness(stateOverrides);
  harness.api.scheduleManagerChatPoll();
  for (let index = 0; index < 4; index += 1) harness.quietReply();
  assert.equal(harness.pendingDelay(), 10000, "precondition: the idle poll is backed off");
  return harness;
}

test("an idle panel's poll delay goes 1500, 3000, 6000, 10000, 10000 ms on empty events replies", () => {
  const harness = loadChatHarness();
  harness.api.scheduleManagerChatPoll();
  const delays = [harness.pendingDelay()];
  for (let index = 0; index < 4; index += 1) {
    harness.quietReply();
    delays.push(harness.pendingDelay());
  }
  assert.deepEqual(delays, [1500, 3000, 6000, 10000, 10000]);
  harness.quietReply();
  assert.equal(harness.pendingDelay(), 10000, "the cap holds");
});

test("a new event returns the next poll to the fast delay", () => {
  const harness = backedOffHarness();
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: SESSION_ID,
    events: [{ seq: 1, type: "assistant_message", turn: 0 }],
    last_seq: 1,
  });
  assert.equal(harness.pendingDelay(), 1500);
});

test("a running turn keeps 400 ms and clears the quiet count", () => {
  const harness = backedOffHarness();
  harness.state.managerChatRunning = true;
  harness.quietReply();
  assert.equal(harness.pendingDelay(), 400);
  assert.equal(harness.state.managerChatQuietReplies, 0);
});

test("an action reply returns the next poll to the fast delay", () => {
  const harness = backedOffHarness();
  harness.api.renderManagerChatAction("send", { ok: true, session_id: SESSION_ID });
  assert.equal(harness.state.managerChatQuietReplies, 0, "the action reply is a sign of life");
  harness.api.scheduleManagerChatPoll();
  assert.equal(harness.pendingDelay(), 1500);
});

test("a bound reply re-arms the poll at the fast delay in the same call", () => {
  const harness = backedOffHarness();
  const before = harness.posts.length;
  assert.equal(harness.api.managerChatBindReply({ ok: true, session_id: SESSION_ID }), true);
  assert.equal(harness.pendingDelay(), 1500);
  assert.deepEqual(
    harness.posts.slice(before).map((message) => message.type),
    ["managerLoopEvents"],
    "the events request goes out at once",
  );
});

test("adopting another session returns the next poll to the fast delay", () => {
  const harness = backedOffHarness();
  harness.api.managerChatAdoptSession(OTHER_SESSION_ID);
  assert.equal(harness.state.managerChatSession, OTHER_SESSION_ID);
  harness.api.scheduleManagerChatPoll();
  assert.equal(harness.pendingDelay(), 1500);
});

test("the visible edge returns the next poll to the fast delay", () => {
  const harness = backedOffHarness();
  harness.setVisibility("hidden");
  harness.advance(20000);
  assert.equal(harness.timers.length, 0, "a hidden tick does not re-arm");
  harness.setVisibility("visible");
  assert.equal(harness.state.managerChatQuietReplies, 0);
  harness.advance(1);
  harness.quietReply();
  assert.equal(harness.pendingDelay(), 3000, "counting starts over from the first quiet reply");
});

test("a failed reply is not a quiet one: the failure back-off keeps its own base", () => {
  const harness = backedOffHarness();
  harness.api.renderManagerChatEventsResponse({ ok: false, session_id: SESSION_ID, error: "boom" });
  assert.equal(harness.state.managerChatQuietReplies, 0);
  assert.equal(harness.pendingDelay(), 3000, "1500 ms doubled once by one failure");
});

test("the send handler wakes the poll and re-arms it in the same call", () => {
  const marker = "if (!state.managerChatRunning) state.managerChatRunningOptimistic = true;";
  const at = appSource.indexOf(marker);
  assert.notEqual(at, -1, "send handler marker found");
  const tail = appSource.slice(at, at + 600);
  const wake = tail.indexOf("managerChatPollWake();");
  const arm = tail.indexOf("scheduleManagerChatPoll();");
  assert.ok(wake !== -1 && arm > wake, "wake, then re-arm at the fast delay");
});

// ── extension.js: the shared re-arming timer under fake timers ──────────────

// Advances to just before `ms`, proves no tick ran, then crosses it and proves one did.
async function expectTickAfter(ms, calls) {
  const before = calls.length;
  mock.timers.tick(ms - 1);
  await flush();
  assert.equal(calls.length, before, `no tick before ${ms} ms`);
  mock.timers.tick(1);
  await flush();
  assert.equal(calls.length, before + 1, `one tick at ${ms} ms`);
}

function withFakeTimers(body) {
  return async () => {
    mock.timers.enable({ apis: ["setTimeout"] });
    try {
      await body();
    } finally {
      mock.timers.reset();
    }
  };
}

test("the shared timer runs at 15, 30, 60, 60 s while healthy and returns to 15 s after one unhealthy or throwing tick", withFakeTimers(async () => {
  const results = [true, true, true, true, false, "throw", true, true];
  const calls = [];
  const timer = internals.createRearmingTimer(async () => {
    calls.push(1);
    const next = results.shift();
    if (next === "throw") throw new Error("tick failed");
    return next;
  }, 15000, 60000);
  timer.start();
  try {
    for (const delay of [15000, 30000, 60000, 60000, 60000, 15000, 15000, 30000]) {
      await expectTickAfter(delay, calls);
    }
  } finally {
    timer.stop();
  }
  assert.equal(timer.isActive(), false);
}));

test("a tick that finishes after stop does not re-arm the shared timer", withFakeTimers(async () => {
  let release;
  const calls = [];
  const timer = internals.createRearmingTimer(() => {
    calls.push(1);
    return new Promise((resolve) => { release = resolve; });
  }, 15000, 60000);
  timer.start();
  await expectTickAfter(15000, calls);
  timer.stop();
  release(true);
  await flush();
  mock.timers.tick(10 * 60000);
  await flush();
  assert.equal(calls.length, 1, "no second tick after stop");
  assert.equal(timer.isActive(), false);
}));

// ── extension.js: background convergence and the dispatcher watchdog ────────

function convergeClient(results) {
  const calls = [];
  return {
    calls,
    _convergeBackgroundServices() {
      calls.push(1);
      const next = results.length ? results.shift() : true;
      if (next === "reject") return Promise.reject(new Error("converge failed"));
      return Promise.resolve(next);
    },
  };
}

test("background convergence ticks at 15, 30, 60, 60 s while both services answer, and 15 s after any other tick", withFakeTimers(async () => {
  internals.stopBackgroundConvergenceTimer();
  const client = convergeClient([true, true, true, true, false, "reject", true, true]);
  internals.noteDashboardSnapshotPainted(client);
  internals.startBackgroundConvergenceTimer();
  try {
    for (const delay of [15000, 30000, 60000, 60000, 60000, 15000, 15000, 30000]) {
      await expectTickAfter(delay, client.calls);
    }
  } finally {
    internals.stopBackgroundConvergenceTimer();
  }
  assert.equal(internals.isBackgroundConvergenceTimerActive(), false);
}));

test("a different painted client resets the convergence delay to 15 s; the same client does not", withFakeTimers(async () => {
  internals.stopBackgroundConvergenceTimer();
  const first = convergeClient([]);
  const second = convergeClient([]);
  internals.noteDashboardSnapshotPainted(first);
  internals.startBackgroundConvergenceTimer();
  try {
    await expectTickAfter(15000, first.calls);
    await expectTickAfter(30000, first.calls); // the next wait is now 60 s
    internals.noteDashboardSnapshotPainted(first);
    await expectTickAfter(60000, first.calls); // the same client keeps the long wait; the next is 60 s again
    internals.noteDashboardSnapshotPainted(second);
    await expectTickAfter(15000, second.calls);
    await expectTickAfter(30000, second.calls);
  } finally {
    internals.stopBackgroundConvergenceTimer();
  }
}));

test("a convergence tick that finishes after stop does not re-arm", withFakeTimers(async () => {
  internals.stopBackgroundConvergenceTimer();
  let release;
  const calls = [];
  internals.noteDashboardSnapshotPainted({
    _convergeBackgroundServices() {
      calls.push(1);
      return new Promise((resolve) => { release = resolve; });
    },
  });
  internals.startBackgroundConvergenceTimer();
  await expectTickAfter(15000, calls);
  internals.stopBackgroundConvergenceTimer();
  release(true);
  await flush();
  mock.timers.tick(10 * 60000);
  await flush();
  assert.equal(calls.length, 1);
  assert.equal(internals.isBackgroundConvergenceTimerActive(), false);
}));

test("the dispatcher watchdog uses the same helper and schedule; null or a non-ok health is unhealthy", async () => {
  assert.equal(await internals.runDispatcherWatchdogTimerTick(), false, "no repository: nothing to converge, not healthy");
  assert.equal(internals.dispatcherWatchdogTimer.currentDelayMs(), 15000);
  assert.match(
    extensionSource,
    /const dispatcherWatchdogTimer = createRearmingTimer\(\n\s+runDispatcherWatchdogTimerTick,\n\s+DISPATCHER_WATCHDOG_INTERVAL_MS,\n\s+BACKGROUND_SERVICES_MAX_INTERVAL_MS,\n\);/,
  );
  assert.match(
    extensionSource,
    /const backgroundConvergenceTimer = createRearmingTimer\(\n\s+runBackgroundConvergenceTimerTick,\n\s+BACKGROUND_CONVERGENCE_INTERVAL_MS,\n\s+BACKGROUND_SERVICES_MAX_INTERVAL_MS,\n\);/,
  );
  assert.equal(extensionSource.includes("dispatcherWatchdogTimer = setInterval"), false);
  assert.equal(extensionSource.includes("backgroundConvergenceTimer = setInterval"), false);
  assert.equal(extensionSource.split("const BACKGROUND_SERVICES_MAX_INTERVAL_MS = 60 * 1000;").length, 2, "one ceiling constant");
});

test("the dispatcher watchdog timer is the shared timer: it starts, stops and stays inactive after stop", withFakeTimers(async () => {
  internals.dispatcherWatchdogTimer.stop();
  internals.dispatcherWatchdogTimer.start();
  assert.equal(internals.dispatcherWatchdogTimer.isActive(), true);
  internals.dispatcherWatchdogTimer.stop();
  assert.equal(internals.dispatcherWatchdogTimer.isActive(), false);
  mock.timers.tick(10 * 60000);
  await flush();
  assert.equal(internals.dispatcherWatchdogTimer.isActive(), false);
}));

test("converge resolves to true only when both replies are ok", async () => {
  const { McpStdioClient } = internals;
  assert.equal(typeof McpStdioClient, "function", "the MCP client class is exposed to tests");
  const make = (dispatcherReply, sourceGraphReply) => {
    const client = Object.create(McpStdioClient.prototype);
    client.outputChannel = { appendLine: () => {} };
    client.backgroundConvergencePromise = null;
    client.ensureDispatcherStarted = async () => {
      if (dispatcherReply === "throw") throw new Error("no dispatcher");
      return dispatcherReply;
    };
    client._callToolRaw = async () => {
      if (sourceGraphReply === "throw") throw new Error("no source graph");
      return sourceGraphReply;
    };
    return client;
  };
  assert.equal(await make({ ok: true }, { ok: true })._convergeBackgroundServices(), true);
  assert.equal(await make({ ok: true }, { ok: false })._convergeBackgroundServices(), false);
  assert.equal(await make({ ok: false }, { ok: true })._convergeBackgroundServices(), false);
  assert.equal(await make(null, { ok: true })._convergeBackgroundServices(), false);
  assert.equal(await make("throw", { ok: true })._convergeBackgroundServices(), false);
  assert.equal(await make({ ok: true }, "throw")._convergeBackgroundServices(), false, "a throw never rejects");
});
