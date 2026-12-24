const assert = require("assert");
const childProcess = require("child_process");
const EventEmitter = require("events");
const fs = require("fs");
const Module = require("module");
const os = require("os");
const path = require("path");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const packageVersion = require(path.resolve(__dirname, "..", "package.json")).version;
const calledTools = [];

function writeRepo(root, repoId, repoName) {
  fs.mkdirSync(path.join(root, ".aiworkhub"), { recursive: true });
  fs.writeFileSync(
    path.join(root, ".aiworkhub", "project.json"),
    JSON.stringify({
      schema_id: "aiworkhub.project_manifest.v1",
      manifest_version: 1,
      layout_version: 1,
      repo_id: repoId,
      repo_name: repoName,
      layout: {
        durable: {
          tasking: "tasking",
          source_graph: "source_graph",
          sessions: "sessions",
          memory: "memory",
          kb: "kb",
          config: "config",
        },
        runtime: { path: "runtime", durable: false, ignored: true },
      },
    }) + "\n",
    "utf8",
  );
}

class FakeChild extends EventEmitter {
  constructor() {
    super();
    this.killed = false;
    this.stdout = new EventEmitter();
    this.stderr = new EventEmitter();
    this.stdin = {
      write: (payload, cb) => {
        for (const line of String(payload).split("\n")) {
          if (!line.trim()) continue;
          this._message(JSON.parse(line));
        }
        if (cb) cb();
      },
    };
  }

  kill() {
    if (this.killed) return;
    this.killed = true;
    setImmediate(() => this.emit("exit", null, "SIGTERM"));
  }

  _send(result, id) {
    this.stdout.emit("data", Buffer.from(JSON.stringify({ jsonrpc: "2.0", id, result }) + "\n"));
  }

  _message(message) {
    if (message.method === "initialize") {
      this._send({ protocolVersion: "2024-11-05", capabilities: {}, serverInfo: { name: "fake" } }, message.id);
      return;
    }
    if (message.method === "notifications/initialized") {
      return;
    }
    if (message.method === "tools/list") {
      this._send({ tools: [
        "aiworkhub_dashboard_snapshot",
        "aiworkhub_dashboard_task_detail",
        "aiworkhub_dashboard_health",
        "aiworkhub_dashboard_task_live_output",
        "aiworkhub_dashboard_memory",
        "aiworkhub_dashboard_sessions",
        "aiworkhub_dashboard_kb",
        "aiworkhub_dashboard_settings",
      ].map((name) => ({ name })) }, message.id);
      return;
    }
    if (message.method !== "tools/call") {
      this._send({}, message.id);
      return;
    }
    calledTools.push(message.params && message.params.name);
    this._send({
      content: [{
        type: "text",
        text: JSON.stringify({
          ok: true,
          dispatcher_started: true,
          server_version: packageVersion,
        }),
      }],
    }, message.id);
  }
}

function loadExtensionHost(repoRoot) {
  delete require.cache[extensionPath];
  const originalLoad = Module._load;
  const fakeVscode = {
    workspace: {
      workspaceFolders: [{ name: path.basename(repoRoot), uri: { fsPath: repoRoot, toString: () => `file://${repoRoot}` } }],
      getConfiguration: () => ({ get: () => "", inspect: () => ({}), update: async () => {} }),
    },
    window: {
      createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }),
      setStatusBarMessage: () => {},
      showErrorMessage: () => {},
      showInformationMessage: () => {},
      showQuickPick: async () => null,
      registerWebviewPanelSerializer: () => ({ dispose: () => {} }),
      registerWebviewViewProvider: () => ({ dispose: () => {} }),
      createWebviewPanel: () => null,
    },
    commands: {
      registerCommand: () => ({ dispose: () => {} }),
    },
    Uri: {
      joinPath: (...parts) => ({ fsPath: parts.map((p) => p.fsPath || p).join("/") }),
    },
    ViewColumn: { Active: 1 },
    ConfigurationTarget: { Global: 1 },
  };
  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === "vscode") return fakeVscode;
    return originalLoad.call(this, request, parent, isMain);
  };
  try {
    const extension = require(extensionPath);
    const context = {
      extensionUri: { fsPath: path.resolve(__dirname, "..") },
      extension: { packageJSON: { version: packageVersion } },
      subscriptions: [],
      workspaceState: { update: () => {}, get: () => undefined },
    };
    return { extension, context };
  } finally {
    Module._load = originalLoad;
  }
}

(async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-lease-"));
  // The shared route record is written under os.homedir(); point it at a
  // private directory so the test never writes into the real user home.
  const fakeHome = path.join(tmp, "home");
  fs.mkdirSync(fakeHome, { recursive: true });
  const originalHomeEnv = { HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE };
  process.env.HOME = fakeHome;
  process.env.USERPROFILE = fakeHome;
  const repoA = path.join(tmp, "alpha");
  fs.mkdirSync(repoA);
  const repoId = "repo_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
  writeRepo(repoA, repoId, "alpha");
  const muxDir = path.join(tmp, "mux");
  const muxInstancesDir = path.join(muxDir, "instances");
  fs.mkdirSync(muxInstancesDir, { recursive: true });
  const muxEnvName = "AIWORKHUB_APP_SERVER_MUX_SIDEBAND_DIR";
  const originalMuxDir = process.env[muxEnvName];
  process.env[muxEnvName] = muxDir;

  const originalSpawn = childProcess.spawn;
  const originalExecFile = childProcess.execFile;
  childProcess.spawn = () => new FakeChild();
  childProcess.execFile = (_command, _args, _options, callback) => {
    setImmediate(() => callback(null, "", ""));
  };

  const host = loadExtensionHost(repoA);
  try {
    // The renewal interval must be strictly and substantially shorter than
    // the 15-minute lease TTL -- guards against a future edit accidentally
    // widening it toward (or past) the TTL.
    const { constants } = host.extension.__testInternals;
    assert.ok(constants.WINDOW_ROUTE_RENEWAL_INTERVAL_MS < constants.WINDOW_ROUTE_LEASE_TTL_MS / 2);

    await host.extension.activate(host.context);
    assert.strictEqual(host.extension.__testInternals.isWindowRouteRenewalTimerActive(), true, "timer must start on activate");
    assert.strictEqual(host.extension.__testInternals.isDispatcherWatchdogTimerActive(), true, "dispatcher watchdog must start on activate");

    // Simulate a mux thread appearing after startup convergence. One direct
    // watchdog tick must register/reconcile the dispatcher without reload.
    const threadId = "11111111-1111-4111-8111-111111111111";
    const descriptorPath = path.join(muxInstancesDir, "late.json");
    fs.writeFileSync(descriptorPath, JSON.stringify({
      instance_id: "late",
      generation_id: "late-generation",
      repo_id: repoId,
      pid: 999999,
      parent_pid: process.pid,
      pid_start_time: 1,
      socket_path: path.join(tmp, "late.sock"),
      capability_path: path.join(tmp, "late.cap"),
      owned_thread_ids: [threadId],
      active_thread_id: threadId,
      active_thread_observed_at: Date.now() / 1000,
      heartbeat_at: Date.now() / 1000,
      owner_lease_seconds: 90,
      ready: true,
    }), { encoding: "utf8", mode: 0o600 });
    fs.chmodSync(descriptorPath, 0o600);
    const ensureCallsBefore = calledTools.filter((name) => name === "aiworkhub_dispatcher_ensure_started").length;
    const watchdogHealth = await host.extension.__testInternals.runDispatcherWatchdogTick();
    const ensureCallsAfter = calledTools.filter((name) => name === "aiworkhub_dispatcher_ensure_started").length;
    assert.strictEqual(watchdogHealth.ok, true, "watchdog must converge dispatcher health");
    assert.ok(ensureCallsAfter > ensureCallsBefore, "watchdog must invoke dispatcher ensure after a late verified route appears");

    const routePath = host.extension.__testInternals.windowRouteStatePath(repoA, "");
    const windowRouteDir = path.dirname(routePath);
    const windowFiles = () => fs.readdirSync(windowRouteDir).filter((f) => f.endsWith(".json"));
    assert.strictEqual(windowFiles().length, 1, "exactly one window route file expected after activation");
    const [fileName] = windowFiles();
    const firstRecord = JSON.parse(fs.readFileSync(path.join(windowRouteDir, fileName), "utf8"));

    // Simulate one lease-renewal tick directly (avoids a real multi-minute
    // sleep in the test) and confirm the lease timestamp advances.
    await new Promise((resolve) => setTimeout(resolve, 5));
    host.extension.__testInternals.renewWindowRouteLease();
    const renewedRecord = JSON.parse(fs.readFileSync(path.join(windowRouteDir, fileName), "utf8"));
    assert.notStrictEqual(renewedRecord.updated_at, firstRecord.updated_at, "renewal must refresh updated_at/lease_expires_at");
    assert.ok(
      new Date(renewedRecord.lease_expires_at).getTime() >= new Date(firstRecord.lease_expires_at).getTime(),
      "renewal must not shorten the lease",
    );

    // Reload cycle: deactivate must dispose the timer and remove this
    // window's own route file.
    // Let fire-and-forget dispatcher/source-graph convergence consume the
    // fake child's immediate responses before teardown. Otherwise the test
    // kills its EventEmitter child between two background requests and leaves
    // only the request-deadline timers alive, making the suite appear hung.
    await new Promise((resolve) => setImmediate(resolve));
    await host.extension.deactivate();
    await new Promise((resolve) => setImmediate(resolve));
    assert.strictEqual(host.extension.__testInternals.isWindowRouteRenewalTimerActive(), false, "timer must be disposed on deactivate");
    assert.strictEqual(host.extension.__testInternals.isDispatcherWatchdogTimerActive(), false, "dispatcher watchdog must be disposed on deactivate");
    assert.strictEqual(windowFiles().length, 0, "window route file must be removed on deactivate");

    // Restart safely: activating again must not throw and must restore
    // exactly one timer + one route file, never doubling either.
    await host.extension.activate(host.context);
    assert.strictEqual(host.extension.__testInternals.isWindowRouteRenewalTimerActive(), true, "timer must restart on reactivation");
    assert.strictEqual(host.extension.__testInternals.isDispatcherWatchdogTimerActive(), true, "dispatcher watchdog must restart on reactivation");
    assert.strictEqual(windowFiles().length, 1, "exactly one window route file expected after reactivation");
    host.extension.__testInternals.startWindowRouteRenewalTimer();
    assert.strictEqual(host.extension.__testInternals.isWindowRouteRenewalTimerActive(), true, "starting again must not throw or leave the timer stopped");

    await new Promise((resolve) => setImmediate(resolve));
    await host.extension.deactivate();
    await new Promise((resolve) => setImmediate(resolve));
  } finally {
    for (const [name, value] of Object.entries(originalHomeEnv)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
    if (originalMuxDir === undefined) delete process.env[muxEnvName];
    else process.env[muxEnvName] = originalMuxDir;
    childProcess.execFile = originalExecFile;
    childProcess.spawn = originalSpawn;
  }
  console.log("AIWorkHub window route lease renewal regression passed");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
