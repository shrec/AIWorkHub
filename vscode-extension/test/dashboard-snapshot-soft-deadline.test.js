"use strict";

// NF-2026-02323: a slow but live dashboard reader never produces a sticky
// "Dashboard snapshot delayed" banner. Past its soft budget a request stays
// pending; its late reply is painted (replacing the banner); Retry keeps a live
// answered reader; only a dead/failed or hung reader is stopped and respawned;
// and a refresh joins an in-flight full snapshot instead of stacking frames.
// Fake child process and fake Webview only: no Python, no provider CLI.

const test = require("node:test");
const assert = require("node:assert");
const Module = require("module");
const path = require("path");
const { EventEmitter } = require("events");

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
const { constants } = internals;
const SNAPSHOT_TOOL = "aiworkhub_dashboard_snapshot";
const BUDGET_MS = constants.MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS;
const CAP_MS = constants.DASHBOARD_LATE_REPLY_CAP_MS;
const TIMEOUT_REASON = constants.DASHBOARD_REQUEST_TIMEOUT_REASON;

// setImmediate is not mocked, so this drains promise continuations while the
// mocked setTimeout clock stays frozen.
async function flush() {
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
}

function fakeChild() {
  const child = {
    // No pid: treeKillMcpChild never shells out to taskkill for a fake.
    pid: undefined,
    exitCode: null,
    signalCode: null,
    killed: false,
    kills: 0,
    frames: [],
    stdin: {
      write(frame, callback) {
        child.frames.push(JSON.parse(frame));
        if (callback) callback(null);
        return true;
      },
    },
    kill() {
      child.kills += 1;
      child.killed = true;
      return true;
    },
  };
  return child;
}

function makeClient() {
  const client = new internals.DashboardProcessClient(
    "/work/repo",
    null,
    { uriStr: "file:///work/repo", repoId: "repo_soft_deadline" },
    "episode_soft_deadline",
  );
  const child = fakeChild();
  // A warm reader that has answered before.
  client.child = child;
  client.childAnswered = true;
  client.spawned = [];
  client._spawn = async function spawnFake() {
    const next = fakeChild();
    this.child = next;
    this.spawnCount += 1;
    this.childAnswered = false;
    this.childFailure = "";
    this.spawned.push(next);
  };
  client._convergeBackgroundServices = () => {};
  client.stops = [];
  const realStop = client.stop.bind(client);
  client.stop = (reason) => {
    client.stops.push(reason);
    return realStop(reason);
  };
  return { client, child };
}

function reply(client, child, id, result) {
  client._onStdout(child, Buffer.from(`${JSON.stringify({ id, result })}\n`, "utf8"));
}

// `painted` simulates a refresh after the first full paint; binding first keeps
// bindClient from resetting it on a fresh view.
function makeView(client, painted = false) {
  const messages = [];
  const view = new internals.ViewState((message) => messages.push(message));
  view.bindClient(client);
  view.fullSnapshotPainted = painted;
  return { view, messages };
}

const types = (messages) => messages.map((message) => message.type);

test("budget constants: the hard cap outlasts every soft budget", () => {
  assert.strictEqual(TIMEOUT_REASON, "dashboard_reader_timeout");
  assert.ok(internals.DASHBOARD_PROCESS_TOOLS.has(SNAPSHOT_TOOL));
  assert.ok(CAP_MS > BUDGET_MS && CAP_MS > constants.DASHBOARD_PROCESS_COLD_START_TIMEOUT_MS);
});

test("(a) a reply after the budget is painted, and the banner was posted first", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1_000_000 });
  const { client, child } = makeClient();
  const { view, messages } = makeView(client, true);

  const pushed = internals.pushSnapshotOnce(view, { client });
  await flush();
  assert.strictEqual(child.frames.length, 1);
  assert.deepStrictEqual(child.frames[0].arguments, { full: true });

  t.mock.timers.tick(BUDGET_MS);
  await flush();
  assert.deepStrictEqual(types(messages), ["snapshotDelayed"]);
  assert.strictEqual(messages[0].reason, TIMEOUT_REASON);
  assert.strictEqual(client.pending.size, 1, "the timed-out request must stay pending");

  reply(client, child, child.frames[0].id, { snapshot_mode: "full", marker: "late-full-snapshot" });
  await pushed;
  assert.deepStrictEqual(types(messages), ["snapshotDelayed", "snapshot"]);
  assert.strictEqual(messages[1].payload.marker, "late-full-snapshot");
  assert.strictEqual(view.fullSnapshotPainted, true);
  assert.ok(view.snapshotDeltaCache, "the late full payload becomes the delta base");
  assert.strictEqual(view.snapshotDeltaCache.payload.marker, "late-full-snapshot");
  assert.strictEqual(view.fullSnapshotFlight, null);
  assert.strictEqual(client.pending.size, 0);
  assert.deepStrictEqual(client.stops, []);
  assert.strictEqual(child.kills, 0, "a slow live reader is never killed by the soft budget");
});

test("(b) Retry on a live answered child keeps the process and joins the snapshot", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1_000_000 });
  const { client, child } = makeClient();
  const { view, messages } = makeView(client, true);

  const first = internals.pushSnapshotOnce(view, { client });
  await flush();
  t.mock.timers.tick(BUDGET_MS);
  await flush();
  assert.deepStrictEqual(types(messages), ["snapshotDelayed"]);

  client.consecutiveFailures = 2;
  client.retryNotBefore = Date.now() + 5000;
  client.resetForExplicitRetry();
  assert.deepStrictEqual(client.stops, [], "Retry must not stop a live answered reader");
  assert.strictEqual(child.kills, 0, "Retry must not tree-kill a live answered reader");
  assert.strictEqual(client.child, child);
  assert.strictEqual(client.spawnCount, 0, "Retry must not respawn a live answered reader");
  assert.strictEqual(client.pending.size, 1, "Retry keeps the pending snapshot request");
  assert.strictEqual(client.consecutiveFailures, 0);
  assert.strictEqual(client.retryNotBefore, 0);

  const retried = internals.pushSnapshotOnce(view, { client });
  await flush();
  assert.strictEqual(child.frames.length, 1, "the Retry snapshot joins the in-flight request");

  reply(client, child, child.frames[0].id, { snapshot_mode: "full", marker: "after-retry" });
  await Promise.all([first, retried]);
  const painted = messages.filter((message) => message.type === "snapshot");
  assert.strictEqual(painted.length, 1);
  assert.strictEqual(painted[0].payload.marker, "after-retry");
  assert.strictEqual(messages[messages.length - 1].type, "snapshot", "the late paint replaces the banner");
});

test("(c) Retry on a dead or failed child still stops and respawns it", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1_000_000 });

  // Dead child (exit not yet delivered) holding a request past its budget.
  {
    const { client, child } = makeClient();
    const call = client.callTool(SNAPSHOT_TOOL, { full: true }, 1000);
    await flush();
    t.mock.timers.tick(1000);
    const err = await call.then(() => null, (error) => error);
    assert.ok(err, "the budget must reject the caller");
    assert.strictEqual(err.message, TIMEOUT_REASON);
    assert.ok(err.lateReply && typeof err.lateReply.then === "function");

    child.exitCode = 1;
    client.resetForExplicitRetry();
    assert.deepStrictEqual(client.stops, ["dashboard_process_retry"]);
    assert.strictEqual(client.child, null);
    await assert.rejects(err.lateReply, /dashboard_process_retry/);

    const next = client.callTool(SNAPSHOT_TOOL, { full: true }, 1000);
    await flush();
    assert.strictEqual(client.spawned.length, 1, "the next call respawns the reader");
    const respawned = client.spawned[0];
    assert.strictEqual(respawned.frames.length, 1);
    reply(client, respawned, respawned.frames[0].id, { ok: true });
    assert.deepStrictEqual(await next, { ok: true });
  }

  // Live child whose stdin write failed: a recorded process-level failure.
  {
    const { client, child } = makeClient();
    child.stdin.write = (_frame, callback) => {
      callback(new Error("EPIPE"));
      return false;
    };
    await assert.rejects(client.callTool(SNAPSHOT_TOOL, { full: true }, 1000), /dashboard_process_write_failed/);
    client.resetForExplicitRetry();
    assert.deepStrictEqual(client.stops, ["dashboard_process_retry"]);
    assert.strictEqual(child.kills, 1);
    assert.strictEqual(client.child, null);
  }
});

test("(d) a request past the hard cap marks the reader hung and stops it", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1_000_000 });
  const { client, child } = makeClient();
  const call = client.callTool(SNAPSHOT_TOOL, { full: true }, 1000);
  await flush();
  t.mock.timers.tick(1000);
  const err = await call.then(() => null, (error) => error);
  assert.ok(err && err.lateReply, "the budget rejection carries the late reply");

  t.mock.timers.tick(CAP_MS - 1000 - 1);
  await flush();
  assert.deepStrictEqual(client.stops, [], "below the cap the reader is only slow");
  assert.strictEqual(child.kills, 0);
  assert.strictEqual(client.child, child);

  t.mock.timers.tick(1);
  await flush();
  assert.deepStrictEqual(client.stops, ["dashboard_process_hung"]);
  assert.strictEqual(child.kills, 1);
  assert.strictEqual(client.child, null);
  await assert.rejects(err.lateReply, /dashboard_process_hung/);

  const next = client.callTool(SNAPSHOT_TOOL, { full: true }, 1000);
  await flush();
  assert.strictEqual(client.spawned.length, 1, "the next call respawns a hung reader");
  reply(client, client.spawned[0], client.spawned[0].frames[0].id, { ok: true });
  assert.deepStrictEqual(await next, { ok: true });
});

test("(e) a refresh during an in-flight full snapshot writes no second frame", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1_000_000 });
  const { client, child } = makeClient();
  const { view, messages } = makeView(client);

  // First load: bounded summary, then the slow full snapshot.
  const first = internals.pushSnapshotOnce(view, { client });
  await flush();
  assert.strictEqual(child.frames.length, 1);
  assert.deepStrictEqual(child.frames[0].arguments, { full: false });
  reply(client, child, child.frames[0].id, { snapshot_mode: "summary" });
  await flush();
  assert.strictEqual(child.frames.length, 2);
  assert.deepStrictEqual(child.frames[1].arguments, { full: true });

  // A poll while the full snapshot is on time: no summary, no second full.
  const onTimePoll = internals.pushSnapshotOnce(view, { client });
  await flush();
  assert.strictEqual(child.frames.length, 2, "an on-time in-flight full snapshot is joined");

  t.mock.timers.tick(BUDGET_MS);
  await flush();
  assert.ok(types(messages).includes("snapshotDelayed"));

  // A poll while the full snapshot awaits its late reply.
  const latePoll = internals.pushSnapshotOnce(view, { client });
  await flush();
  assert.strictEqual(child.frames.length, 2, "a late in-flight full snapshot is joined");
  assert.strictEqual(client.pending.size, 1);

  reply(client, child, child.frames[1].id, { snapshot_mode: "full", marker: "joined" });
  await Promise.all([first, onTimePoll, latePoll]);
  const painted = messages.filter((message) => message.type === "snapshot");
  assert.strictEqual(painted.length, 1, "one reply, one paint");
  assert.strictEqual(painted[0].payload.marker, "joined");
  assert.strictEqual(messages[messages.length - 1].type, "snapshot");
  assert.strictEqual(child.frames.length, 2);
  assert.strictEqual(view.fullSnapshotFlight, null);
});

// NF-2026-02965: at most one dashboard reader child serves a repository. A
// fake child that exits (asynchronously) when killed, like a real process.
function exitableChild({ exitsOnKill = true } = {}) {
  const child = new EventEmitter();
  child.pid = undefined;
  child.exitCode = null;
  child.signalCode = null;
  child.killed = false;
  child.kills = 0;
  child.kill = () => {
    child.kills += 1;
    child.killed = true;
    if (exitsOnKill) {
      setImmediate(() => {
        child.exitCode = 1;
        child.emit("exit", 1, null);
      });
    }
    return true;
  };
  return child;
}

test("(f) a second reader spawn for one repository retires the first and claims the slot", async () => {
  internals.dashboardReaderSlots.clear();
  const root = "/work/repo-single-reader";
  const key = internals.dashboardReaderSlotKey(root);
  assert.strictEqual(internals.dashboardReaderSlotKey(`${root}/`), key, "one repository, one slot");

  const { client: first } = makeClient();
  const firstChild = exitableChild();
  first.child = firstChild;
  internals.claimDashboardReaderSlot(root, first, firstChild);
  const { client: second } = makeClient();

  assert.deepStrictEqual(internals.retireDashboardReaderFor(root, second), { retired: true });
  assert.deepStrictEqual(first.stops, ["dashboard_process_superseded"]);
  assert.strictEqual(firstChild.kills, 1);
  assert.strictEqual(first.child, null, "the superseded client holds no reader");
  assert.strictEqual(internals.dashboardReaderSlots.has(key), false);

  const secondChild = exitableChild();
  internals.claimDashboardReaderSlot(root, second, secondChild);
  assert.strictEqual(internals.dashboardReaderSlots.get(key).child, secondChild);
  // The superseded reader's late exit never frees the new holder's slot.
  await flush();
  assert.strictEqual(firstChild.exitCode, 1);
  assert.strictEqual(internals.dashboardReaderSlots.get(key).child, secondChild);
  assert.deepStrictEqual(
    internals.retireDashboardReaderFor("/work/another-repo", second),
    { retired: false },
    "another repository's spawn never touches this reader",
  );
  assert.strictEqual(secondChild.kills, 0);

  secondChild.kill();
  await flush();
  assert.strictEqual(internals.dashboardReaderSlots.has(key), false, "an exited reader releases its slot");
});

test("(g) a reader this client already stopped is not killed again and never blocks its respawn", async () => {
  internals.dashboardReaderSlots.clear();
  const root = "/work/repo-stopped-reader";
  const key = internals.dashboardReaderSlotKey(root);
  const { client } = makeClient();
  const lingering = exitableChild({ exitsOnKill: false });
  internals.claimDashboardReaderSlot(root, client, lingering);
  client.child = lingering;
  // This client's own stop() tree-kills the child, which lingers unexited.
  client.stop("dashboard_process_hidden");
  assert.strictEqual(lingering.kills, 1);

  assert.deepStrictEqual(internals.retireDashboardReaderFor(root, client), { retired: true });
  assert.strictEqual(lingering.kills, 1, "an already-killed reader is not killed again");
  assert.strictEqual(internals.dashboardReaderSlots.has(key), false, "the respawn may claim at once");

  const next = exitableChild();
  internals.claimDashboardReaderSlot(root, client, next);
  lingering.exitCode = 0;
  lingering.emit("exit", 0, null);
  assert.strictEqual(internals.dashboardReaderSlots.get(key).child, next, "a late exit keeps the new claim");
  assert.deepStrictEqual(internals.retireDashboardReaderFor("/work/repo-unclaimed", client), { retired: false });
});

test("(h) the real spawn path supersedes another client's reader and respawns its own at once", async () => {
  const childProcess = require("child_process");
  const fs = require("fs");
  const os = require("os");
  internals.dashboardReaderSlots.clear();
  const spawned = [];
  const realSpawn = childProcess.spawn;
  let root = null;
  const clients = [];
  try {
    childProcess.spawn = () => {
      const child = exitableChild({ exitsOnKill: false });
      child.stdin = { write: (_frame, callback) => { if (callback) callback(null); return true; } };
      child.stdout = new EventEmitter();
      child.stderr = new EventEmitter();
      spawned.push(child);
      return child;
    };
    // A request-scoped repository root: the real spawn path provisions its
    // repo-local coordinator capability under it.
    root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-nf02965-"));
    const makeReal = (tag) => {
      const client = new internals.DashboardProcessClient(
        root,
        null,
        { uriStr: `file:///nf02965-${tag}`, repoId: "repo_nf02965" },
        `episode_nf02965_${tag}`,
      );
      client._resolvePython = async () => ({ command: "python", argsPrefix: [] });
      client._convergeBackgroundServices = () => {};
      clients.push(client);
      return client;
    };
    const first = makeReal("first");
    const second = makeReal("second");
    const key = internals.dashboardReaderSlotKey(root);

    await first.ensureStarted();
    assert.strictEqual(spawned.length, 1);
    assert.strictEqual(internals.dashboardReaderSlots.get(key).child, spawned[0]);

    await second.ensureStarted();
    assert.strictEqual(spawned.length, 2, "the second client spawns its own reader");
    assert.strictEqual(spawned[0].kills, 1, "the superseded reader is killed first");
    assert.strictEqual(first.child, null, "the superseded client holds no reader");
    assert.strictEqual(internals.dashboardReaderSlots.get(key).child, spawned[1]);

    // A hidden stop kills the child, which lingers unexited; the next start
    // respawns at once instead of waiting on that exit.
    second.stop("dashboard_process_hidden");
    await second.ensureStarted();
    assert.strictEqual(spawned.length, 3, "a lingering stopped reader never blocks the respawn");
    assert.strictEqual(spawned[1].kills, 1, "an already-killed reader is not killed again");
    assert.strictEqual(second.child, spawned[2]);
    assert.strictEqual(internals.dashboardReaderSlots.get(key).child, spawned[2]);
  } finally {
    childProcess.spawn = realSpawn;
    for (const client of clients) client.dispose();
    internals.dashboardReaderSlots.clear();
    if (root) fs.rmSync(root, { recursive: true, force: true });
  }
});
