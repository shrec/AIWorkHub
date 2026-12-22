"use strict";

// NF-2026-01731: an idle refresh asks for only the changed snapshot sections
// and falls back to one plain full request on any digest miss or merge error.

const assert = require("assert");
const Module = require("module");
const path = require("path");
const test = require("node:test");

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

// Pinned in tests/test_dashboard_idle_burn_nf01731.py: the server's
// _snapshot_section_digest must agree byte-for-byte.
const CROSS_LANGUAGE_SAMPLE = { b: [1, 2.5, "é ✓", null, true], a: { z: 1, y: "x\n\"q\"" }, n: 3 };
const CROSS_LANGUAGE_DIGEST = "ad9978065bfeb578a6a0c5ec2b201e594d04cc018d28635ea5ba304b9feddf32";

function fullSnapshot(overrides = {}) {
  return {
    schema_version: 1,
    snapshot_mode: "full",
    status_counts: { pending: 1, active: 1 },
    tasks: { pending: [{ task_id: "T-NF01731" }] },
    agent_processes: { processes: [{ request_id: "r1" }, { request_id: "r2" }] },
    ...overrides,
  };
}

function digestsOf(payload) {
  const digests = {};
  for (const key of Object.keys(payload)) digests[key] = internals.snapshotSectionDigest(payload[key]);
  return digests;
}

// A server double that speaks the delta channel the way snapshot_view does.
function makeClient({ converged = true, reply } = {}) {
  const calls = [];
  const state = { current: fullSnapshot() };
  const client = {
    repositoryIdentity: { uriStr: "file:///work/repo", repoId: "repo_delta" },
    claimEpisode: "episode_delta",
    recovery: { open: false },
    runtimePreflight: converged ? { matches: true, missing: [], runtimeVersion: "x" } : undefined,
    callTool: async (name, args) => {
      calls.push({ name, args: JSON.parse(JSON.stringify(args)) });
      if (reply) {
        const custom = reply(args, state, calls.length);
        if (custom !== undefined) return custom;
      }
      const known = args.previous && args.previous.section_digests;
      if (!known) return JSON.parse(JSON.stringify(state.current));
      const digests = digestsOf(state.current);
      const changed = {};
      for (const [key, digest] of Object.entries(digests)) {
        if (known[key] !== digest) changed[key] = state.current[key];
      }
      return { snapshot_mode: "delta", section_digests: digests, changed_sections: changed };
    },
    _convergeBackgroundServices: () => {},
  };
  return { client, calls, state };
}

function makeView(client) {
  const messages = [];
  const view = new internals.ViewState((message) => messages.push(message));
  view.bindClient(client);
  return { view, messages };
}

// The snapshot the Webview holds after each snapshot post: a full post replaces
// it, a slice delta merges its changed slices into it and drops its removed ones.
function postedSnapshots(messages) {
  let held = null;
  return messages.filter((message) => message.type === "snapshot").map((message) => {
    if (message.slice_mode === "delta") {
      held = { ...held, ...message.payload };
      for (const key of message.removed_slices) delete held[key];
    } else {
      held = message.payload;
    }
    return held;
  });
}

function snapshotPosts(messages) {
  return messages.filter((message) => message.type === "snapshot");
}

test("canonical section digest matches the server's pinned digest", () => {
  assert.strictEqual(internals.snapshotSectionDigest(CROSS_LANGUAGE_SAMPLE), CROSS_LANGUAGE_DIGEST);
  assert.strictEqual(
    internals.canonicalSnapshotJson({ b: 1, a: [true, null] }),
    "{\"a\":[true,null],\"b\":1}",
  );
});

test("an idle refresh sends digests and merges an empty delta into the held snapshot", async () => {
  const { client, calls } = makeClient();
  const { view, messages } = makeView(client);

  await internals.pushSnapshotNoRetry(view, { client });
  await internals.pushSnapshotNoRetry(view, { client });

  assert.deepStrictEqual(calls[0].args, { full: true });
  assert.deepStrictEqual(calls[1].args, {
    full: true,
    previous: { section_digests: digestsOf(fullSnapshot()) },
  });
  const [first, second] = postedSnapshots(messages);
  assert.strictEqual(second.snapshot_mode, "full");
  assert.deepStrictEqual(second.tasks, first.tasks);
  assert.deepStrictEqual(second.agent_processes, first.agent_processes);
});

test("a changed section replaces only that section of the held snapshot", async () => {
  const { client, calls, state } = makeClient();
  const { view, messages } = makeView(client);

  await internals.pushSnapshotNoRetry(view, { client });
  state.current = fullSnapshot({ status_counts: { pending: 2, active: 2 } });
  const { payload } = await internals.pushSnapshotNoRetry(view, { client });

  assert.deepStrictEqual(payload, state.current);
  assert.deepStrictEqual(postedSnapshots(messages)[1].status_counts, { pending: 2, active: 2 });
  // The next refresh offers the merged payload's digests.
  await internals.pushSnapshotNoRetry(view, { client });
  assert.deepStrictEqual(calls[2].args.previous.section_digests, digestsOf(state.current));
});

test("a digest miss falls back to one plain full request", async () => {
  const { client, calls, state } = makeClient({
    reply: (args, current, callNumber) => {
      if (callNumber !== 2) return undefined;
      const digests = digestsOf(current.current);
      // Claims tasks is unchanged under a digest the view does not hold.
      digests.tasks = "0".repeat(64);
      return { snapshot_mode: "delta", section_digests: digests, changed_sections: {} };
    },
  });
  const { view, messages } = makeView(client);

  await internals.pushSnapshotNoRetry(view, { client });
  const { posted, payload } = await internals.pushSnapshotNoRetry(view, { client });

  assert.strictEqual(posted, true);
  assert.strictEqual(calls.length, 3);
  assert.ok(calls[1].args.previous);
  assert.deepStrictEqual(calls[2].args, { full: true });
  assert.deepStrictEqual(payload, state.current);
  assert.strictEqual(postedSnapshots(messages).length, 2);
});

test("a malformed delta falls back to one plain full request", async () => {
  const { client, calls } = makeClient({
    reply: (_args, _state, callNumber) => (callNumber === 2 ? { snapshot_mode: "delta" } : undefined),
  });
  const { view } = makeView(client);

  await internals.pushSnapshotNoRetry(view, { client });
  const { payload } = await internals.pushSnapshotNoRetry(view, { client });

  assert.deepStrictEqual(calls.map((call) => Boolean(call.args.previous)), [false, true, false]);
  assert.strictEqual(payload.snapshot_mode, "full");
});

test("a full reply to a delta request replaces the held snapshot", async () => {
  const { client, calls, state } = makeClient({
    reply: (_args, current, callNumber) => (
      callNumber === 2 ? JSON.parse(JSON.stringify(current.current)) : undefined
    ),
  });
  const { view } = makeView(client);

  await internals.pushSnapshotNoRetry(view, { client });
  state.current = fullSnapshot({ tasks: { pending: [] } });
  const { payload } = await internals.pushSnapshotNoRetry(view, { client });
  await internals.pushSnapshotNoRetry(view, { client });

  assert.strictEqual(calls.length, 3);
  assert.deepStrictEqual(payload, state.current);
  assert.deepStrictEqual(calls[2].args.previous.section_digests, digestsOf(state.current));
});

test("a runtime that has not converged is never asked for a delta", async () => {
  const { client, calls } = makeClient({ converged: false });
  const { view } = makeView(client);

  for (let push = 0; push < 3; push += 1) {
    await internals.pushSnapshotOnce(view, { client });
  }

  assert.deepStrictEqual(calls.map((call) => call.args), [{ full: false }, { full: true }, { full: true }, { full: true }]);
  assert.strictEqual(view.snapshotDeltaCache, null);
});

test("a repository switch drops the held snapshot", async () => {
  const { client, calls } = makeClient();
  const { view } = makeView(client);

  await internals.pushSnapshotNoRetry(view, { client });
  const other = { ...client, repositoryIdentity: { uriStr: "file:///work/other", repoId: "repo_other" } };
  await internals.pushSnapshotNoRetry(view, { client: other });

  assert.deepStrictEqual(calls[1].args, { full: true });
});

// NF-2026-02966: per-slice digests. A push sanitizes and posts only the slices
// whose digest changed, and the Webview re-renders only the panels that read one.

test("a push where one slice changed sanitizes and posts only that slice", async () => {
  const { client, state } = makeClient();
  const { view, messages } = makeView(client);
  const counts = {};
  internals.setSnapshotSliceSanitizeObserver((key) => { counts[key] = (counts[key] || 0) + 1; });
  try {
    await internals.pushSnapshotNoRetry(view, { client });
    for (const key of ["schema_version", "snapshot_mode", "status_counts", "tasks", "agent_processes"]) {
      assert.strictEqual(counts[key], 1, `${key} is sanitized once on the full post`);
    }
    for (const key of Object.keys(counts)) delete counts[key];

    state.current = fullSnapshot({ status_counts: { pending: 2, active: 2 } });
    await internals.pushSnapshotNoRetry(view, { client });

    assert.strictEqual(counts.status_counts, 1);
    for (const key of ["schema_version", "snapshot_mode", "tasks", "agent_processes"]) {
      assert.strictEqual(counts[key], undefined, `${key} did not change and is not sanitized again`);
    }
  } finally {
    internals.setSnapshotSliceSanitizeObserver(null);
  }

  const [full, delta] = snapshotPosts(messages);
  assert.strictEqual(full.slice_mode, "full");
  assert.strictEqual(delta.slice_mode, "delta");
  assert.deepStrictEqual(delta.payload.status_counts, { pending: 2, active: 2 });
  for (const key of ["tasks", "agent_processes", "schema_version", "snapshot_mode"]) {
    assert.ok(!(key in delta.payload), `${key} is not posted again`);
  }
  assert.deepStrictEqual(delta.removed_slices, []);

  // What the Webview holds equals a fresh view's full post of the same payload.
  const fresh = makeClient();
  fresh.state.current = state.current;
  const freshView = makeView(fresh.client);
  await internals.pushSnapshotNoRetry(freshView.view, { client: fresh.client });
  assert.deepStrictEqual(postedSnapshots(messages)[1], postedSnapshots(freshView.messages)[0]);
});

test("an unchanged push still posts an empty delta and a dropped slice is named", async () => {
  const { client, state } = makeClient();
  const { view, messages } = makeView(client);
  await internals.pushSnapshotNoRetry(view, { client });
  await internals.pushSnapshotNoRetry(view, { client });
  const { agent_processes: _dropped, ...withoutAgents } = fullSnapshot();
  state.current = withoutAgents;
  await internals.pushSnapshotNoRetry(view, { client });

  const [, unchanged, removal] = snapshotPosts(messages);
  assert.strictEqual(unchanged.slice_mode, "delta");
  assert.deepStrictEqual(Object.keys(unchanged.payload).filter((key) => !key.startsWith("system_log")), []);
  assert.deepStrictEqual(removal.removed_slices, ["agent_processes"]);
  assert.ok(!("agent_processes" in postedSnapshots(messages)[2]));
});

test("a reloaded or rebound Webview gets a full post again", async () => {
  const { client } = makeClient();
  const { view, messages } = makeView(client);
  await internals.pushSnapshotNoRetry(view, { client });
  await internals.pushSnapshotNoRetry(view, { client });
  // Inbound "ready"/"refresh"/"retry" and a visibility change all drop the posted digests.
  view.postedSliceDigests = null;
  await internals.pushSnapshotNoRetry(view, { client });
  const other = { ...client, repositoryIdentity: { uriStr: "file:///work/other", repoId: "repo_other" } };
  await internals.pushSnapshotNoRetry(view, { client: other });

  assert.deepStrictEqual(
    snapshotPosts(messages).map((message) => message.slice_mode),
    ["full", "delta", "full", "full"],
  );
  const posts = snapshotPosts(messages);
  assert.deepStrictEqual(Object.keys(posts[2].payload), Object.keys(posts[0].payload));
});

test("background services start from their own timer, never from the snapshot push", async () => {
  let converged = 0;
  const { client } = makeClient();
  client._convergeBackgroundServices = () => { converged += 1; };
  const { view } = makeView(client);

  internals.stopBackgroundConvergenceTimer();
  assert.strictEqual(internals.isBackgroundConvergenceTimerActive(), false);
  assert.strictEqual(internals.runBackgroundConvergenceTick(), false, "no tick work before a snapshot painted");
  await internals.pushSnapshotNoRetry(view, { client });
  await internals.pushSnapshotOnce(view, { client });
  assert.strictEqual(converged, 0);
  assert.strictEqual(internals.runBackgroundConvergenceTick(), true);

  internals.startBackgroundConvergenceTimer();
  assert.strictEqual(internals.isBackgroundConvergenceTimerActive(), true);
  internals.stopBackgroundConvergenceTimer();
  assert.strictEqual(internals.isBackgroundConvergenceTimerActive(), false);
});

// The shipped renderSnapshot/applySnapshotMessage block of media/app.js, run
// against stub panel renderers that record every DOM write they make.
const fs = require("fs");
const vm = require("vm");
const appSource = fs.readFileSync(path.resolve(__dirname, "..", "media", "app.js"), "utf8");

function snapshotRenderBlock() {
  const start = appSource.indexOf("const snapshotPanelReads = new Map();");
  const marker = appSource.indexOf("function applySnapshotMessage(message) {");
  assert.ok(start >= 0 && marker > start, "snapshot render block markers are missing from media/app.js");
  const end = appSource.indexOf("\n}\n", marker);
  assert.ok(end > marker, "applySnapshotMessage end is missing from media/app.js");
  // The harness supplies its own renderStorageState stub, so drop the shipped one.
  return appSource.slice(start, end + 3).replace(
    /function renderStorageState\(snapshot\) \{[\s\S]*?\r?\n\}\r?\n/,
    "",
  );
}

const SKIPPABLE_PANELS = [
  "managerIdentity", "ownerEscalationBanner", "waveMiniRoadmap", "callbackObservability", "sourceHealth",
  "filterOptions", "taskTable", "topicStats", "runnerStats", "kpis", "usage", "planDag", "workforce",
  "toolUse", "storage", "systemLogs", "returns", "runs", "warnings",
];

function makeWebviewHarness() {
  const dom = {};
  const writes = {};
  const posted = [];
  const write = (name, value) => {
    writes[name] = (writes[name] || 0) + 1;
    dom[name] = JSON.stringify(value === undefined ? null : value);
  };
  const context = {
    state: { snapshot: null, tasks: [], selectedTaskId: "" },
    elements: { offlineAlert: { hidden: false }, topicStats: {}, runnerStats: {} },
    vscode: { postMessage: (message) => posted.push(message) },
    flattenTasks: (snapshot) => (snapshot.tasks && snapshot.tasks.pending) || [],
    renderStorageState: (snapshot) => { write("storageState", snapshot.storage); return true; },
    renderSummary: (snapshot) => write("summary", snapshot.status_counts),
    renderManagerIdentity: (snapshot) => write("managerIdentity", snapshot.manager),
    renderOwnerEscalationBanner: (snapshot) => write("ownerEscalationBanner", snapshot.callback_delivery),
    renderWaveMiniRoadmap: (snapshot) => write("waveMiniRoadmap", snapshot.wave),
    renderCallbackObservability: (snapshot) => write("callbackObservability", snapshot.callback_delivery),
    renderSourceHealth: (snapshot) => write("sourceHealth", snapshot.source_health),
    renderFilterOptions: () => write("filterOptions", context.state.tasks),
    renderTaskTable: () => write("taskTable", context.state.tasks),
    renderStats: (target, value) => write(target === context.elements.topicStats ? "topicStats" : "runnerStats", value),
    renderKpis: (snapshot) => write("kpis", snapshot.kpis),
    renderUsage: (snapshot) => write("usage", snapshot.cost_usage),
    renderPlanDag: (snapshot) => write("planDag", snapshot.plan),
    renderWorkforce: (snapshot) => write("workforce", snapshot.workforce),
    renderToolUse: (snapshot) => write("toolUse", snapshot.tool_use),
    renderStorage: (snapshot) => write("storage", snapshot.storage),
    renderSystemLogs: (snapshot) => write("systemLogs", snapshot.system_logs),
    renderReturns: (snapshot) => write("returns", snapshot.returns),
    renderRuns: (snapshot) => write("runs", snapshot.runs),
    renderWarnings: (snapshot) => write("warnings", snapshot.warnings),
    applyHistorySnapshot: (snapshot) => write("history", snapshot.history),
    renderHeaderSignals: () => write("header", null),
    clearTaskDetail: () => {},
  };
  vm.createContext(context);
  vm.runInContext(
    `${snapshotRenderBlock()}
globalThis.applySnapshotMessage = applySnapshotMessage;
globalThis.markOffline = () => { snapshotRenderDirty = true; };`,
    context,
  );
  const apply = (message) => context.applySnapshotMessage(message);
  const skippableWrites = () => Object.fromEntries(SKIPPABLE_PANELS.map((name) => [name, writes[name] || 0]));
  return { dom, posted, apply, skippableWrites, context };
}

function webviewSnapshot(overrides = {}) {
  return {
    schema_version: 1,
    snapshot_mode: "full",
    status_counts: { pending: 1 },
    storage: { ready: true },
    manager: { id: "m1" },
    callback_delivery: { wake_path: "p" },
    wave: { current: 1 },
    source_health: { ok: true },
    tasks: { pending: [{ task_id: "T1" }] },
    summaries: { topics: { a: 1 }, runners: { b: 2 } },
    kpis: { done: 1 },
    cost_usage: { total: 1 },
    plan: { nodes: [] },
    workforce: { workers: 2 },
    tool_use: { calls: 3 },
    system_logs: [{ line: "x" }],
    returns: { open: 0 },
    runs: { active: 1 },
    warnings: { count: 0 },
    history: { points: [1] },
    ...overrides,
  };
}

function everyPanel(count) {
  return Object.fromEntries(SKIPPABLE_PANELS.map((name) => [name, count]));
}

test("renderSnapshot does not touch panels whose slice digest is unchanged", () => {
  const harness = makeWebviewHarness();
  const base = webviewSnapshot();
  assert.strictEqual(harness.apply({ slice_mode: "full", payload: base }), true);
  assert.deepStrictEqual(harness.skippableWrites(), everyPanel(1), "a full snapshot renders every panel");

  // Only kpis changed.
  harness.apply({ slice_mode: "delta", removed_slices: [], payload: { kpis: { done: 2 } } });
  assert.deepStrictEqual(harness.skippableWrites(), { ...everyPanel(1), kpis: 2 });

  // Nothing changed: no skippable panel is touched.
  harness.apply({ slice_mode: "delta", removed_slices: [], payload: {} });
  assert.deepStrictEqual(harness.skippableWrites(), { ...everyPanel(1), kpis: 2 });

  // tasks changed: the task-derived panels follow it, nothing else moves.
  harness.apply({ slice_mode: "delta", removed_slices: [], payload: { tasks: { pending: [{ task_id: "T2" }] } } });
  assert.deepStrictEqual(
    harness.skippableWrites(),
    { ...everyPanel(1), kpis: 2, filterOptions: 2, taskTable: 2 },
  );

  // A dropped slice re-renders its panel with the slice absent.
  harness.apply({ slice_mode: "delta", removed_slices: ["warnings"], payload: {} });
  assert.strictEqual(harness.skippableWrites().warnings, 2);
  assert.strictEqual(harness.dom.warnings, "null");
});

test("the rendered result of any delta sequence equals a full re-render", () => {
  const incremental = makeWebviewHarness();
  incremental.apply({ slice_mode: "full", payload: webviewSnapshot() });
  incremental.apply({ slice_mode: "delta", removed_slices: [], payload: { kpis: { done: 2 }, runs: { active: 5 } } });
  incremental.apply({ slice_mode: "delta", removed_slices: ["warnings"], payload: { tasks: { pending: [] } } });
  incremental.apply({ slice_mode: "delta", removed_slices: [], payload: { summaries: { topics: { a: 9 }, runners: { b: 2 } } } });

  const { warnings: _warnings, ...rest } = webviewSnapshot({
    kpis: { done: 2 },
    runs: { active: 5 },
    tasks: { pending: [] },
    summaries: { topics: { a: 9 }, runners: { b: 2 } },
  });
  const full = makeWebviewHarness();
  full.apply({ slice_mode: "full", payload: rest });

  assert.deepStrictEqual(incremental.dom, full.dom);
});

test("a full snapshot after a reload or an offline notice renders every panel", () => {
  const harness = makeWebviewHarness();
  harness.apply({ slice_mode: "full", payload: webviewSnapshot() });
  harness.apply({ slice_mode: "full", payload: webviewSnapshot() });
  assert.deepStrictEqual(harness.skippableWrites(), everyPanel(2));

  harness.markOffline = harness.context.markOffline;
  harness.markOffline();
  harness.apply({ slice_mode: "delta", removed_slices: [], payload: { kpis: { done: 3 } } });
  assert.deepStrictEqual(harness.skippableWrites(), everyPanel(3), "the snapshot after an offline notice renders every panel");
  harness.apply({ slice_mode: "delta", removed_slices: [], payload: { kpis: { done: 4 } } });
  assert.deepStrictEqual(harness.skippableWrites(), { ...everyPanel(3), kpis: 4 });
});

test("a slice delta with no held snapshot renders nothing and asks for a full post", () => {
  const harness = makeWebviewHarness();
  assert.strictEqual(
    harness.apply({ slice_mode: "delta", removed_slices: [], payload: { kpis: { done: 2 } } }),
    false,
  );
  // The message object is built inside the vm realm, so compare it by value.
  assert.deepStrictEqual(JSON.parse(JSON.stringify(harness.posted)), [{ type: "refresh" }]);
  assert.deepStrictEqual(harness.skippableWrites(), everyPanel(0));
});
