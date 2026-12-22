"use strict";

// Route-record publication on snapshot push writes under HOME; keep it scratch.
require("./isolated-test-env").enterIsolatedTest();
const assert = require("assert");
const fs = require("fs");
const Module = require("module");
const os = require("os");
const path = require("path");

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

(async () => {
  const messages = [];
  const calls = [];
  let convergenceCalls = 0;
  const client = {
    repositoryIdentity: { uriStr: "file:///work/repo", repoId: "repo_test" },
    claimEpisode: "episode_progressive_snapshot",
    recovery: { open: false },
    callTool: async (_name, args, timeoutMs) => {
      calls.push({ args, timeoutMs });
      return args.full
        ? { snapshot_mode: "full", status_counts: { active: 2 }, outcome_counts: { accepted: 3, rejected: 1 }, tasks: { pending: [{ task_id: "T1" }] } }
        : { snapshot_mode: "summary", status_counts: { active: 2 }, outcome_counts: { accepted: 3, rejected: 1 } };
    },
    _convergeBackgroundServices: () => { convergenceCalls += 1; },
  };
  const view = new extension.__testInternals.ViewState((message) => messages.push(message));
  view.bindClient(client);

  await extension.__testInternals.pushSnapshotOnce(view, { client });

  assert.deepStrictEqual(calls.map((call) => call.args), [{ full: false }, { full: true }]);
  assert.strictEqual(
    calls[0].timeoutMs,
    extension.__testInternals.constants.MCP_REQUEST_TIMEOUT_MS,
  );
  assert.strictEqual(
    calls[1].timeoutMs,
    extension.__testInternals.constants.MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS,
  );
  assert.deepStrictEqual(
    messages
      .filter((message) => message.type === "snapshotSummary" || message.type === "snapshot")
      .map((message) => [message.type, message.payload.snapshot_mode]),
    [["snapshotSummary", "summary"], ["snapshot", "full"]],
  );
  // NF-2026-02966: ensure_started moved off the snapshot push path onto its own timer.
  assert.strictEqual(convergenceCalls, 0);
  assert.strictEqual(messages.find((message) => message.type === "snapshot").slice_mode, "full");
  assert.deepStrictEqual(messages[0].payload.outcome_counts, { accepted: 3, rejected: 1 });

  // NF-2026-00633: once this view holds a full snapshot, a refresh issues
  // exactly one full call and never rebuilds the summary.
  calls.length = 0;
  messages.length = 0;
  for (let push = 0; push < 3; push += 1) {
    await extension.__testInternals.pushSnapshotOnce(view, { client });
  }
  assert.deepStrictEqual(calls.map((call) => call.args), [{ full: true }, { full: true }, { full: true }]);
  assert.deepStrictEqual(
    messages
      .filter((message) => message.type === "snapshotSummary" || message.type === "snapshot")
      .map((message) => message.type),
    ["snapshot", "snapshot", "snapshot"],
  );
  // NF-2026-02966: the payload never changed, so each refresh is a delta that
  // carries no slice; the snapshot push path never starts background services.
  assert.deepStrictEqual(
    messages.filter((message) => message.type === "snapshot").map((message) => [message.slice_mode, Object.keys(message.payload)]),
    [["delta", []], ["delta", []], ["delta", []]],
  );
  assert.strictEqual(convergenceCalls, 0);

  // A failed first full snapshot leaves the view summary-first on the retry.
  {
    const failingCalls = [];
    let failFull = true;
    const failingClient = {
      ...client,
      callTool: async (_name, args) => {
        failingCalls.push(args);
        if (args.full && failFull) throw new Error("mcp_request_timeout");
        return args.full ? { snapshot_mode: "full" } : { snapshot_mode: "summary" };
      },
    };
    const failingView = new extension.__testInternals.ViewState(() => {});
    failingView.bindClient(failingClient);
    await extension.__testInternals.pushSnapshotOnce(failingView, { client: failingClient });
    failFull = false;
    await extension.__testInternals.pushSnapshotOnce(failingView, { client: failingClient });
    await extension.__testInternals.pushSnapshotOnce(failingView, { client: failingClient });
    assert.deepStrictEqual(failingCalls, [
      { full: false }, { full: true },
      { full: false }, { full: true },
      { full: true },
    ]);
  }

  // Rebinding the view to another repository paints summary-first again, and
  // its first snapshot is a full post: every panel renders after a reconnect.
  calls.length = 0;
  messages.length = 0;
  const otherRepoClient = {
    ...client,
    repositoryIdentity: { uriStr: "file:///work/other", repoId: "repo_other" },
  };
  await extension.__testInternals.pushSnapshotOnce(view, { client: otherRepoClient });
  assert.deepStrictEqual(calls.map((call) => call.args), [{ full: false }, { full: true }]);
  {
    const rebound = messages.filter((message) => message.type === "snapshot");
    assert.strictEqual(rebound.length, 1);
    assert.strictEqual(rebound[0].slice_mode, "full");
    assert.deepStrictEqual(
      Object.keys(rebound[0].payload).sort(),
      ["outcome_counts", "snapshot_mode", "status_counts", "system_log_cursor", "system_log_since", "system_logs", "tasks"]
        .concat(Object.keys(rebound[0].payload).filter((key) => key === "extension_runtime_storage"))
        .sort(),
    );
  }

  // A reloaded Webview (inbound "ready") forgets its slices: the next post is full again.
  messages.length = 0;
  view.postedSliceDigests = null;
  await extension.__testInternals.pushSnapshotOnce(view, { client: otherRepoClient });
  assert.strictEqual(messages.find((message) => message.type === "snapshot").slice_mode, "full");

  console.log("dashboard progressive snapshot: ok");

  // NF-2026-02962: every snapshot push refreshes coordinator route ownership,
  // but a push whose ownership is unchanged performs zero route-record writes;
  // a real ownership change (mux ready, repo switch) writes each record once.
  {
    const internals = extension.__testInternals;
    const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-route-push-"));
    const instancesDir = path.join(scratch, "mux", "instances");
    fs.mkdirSync(instancesDir, { recursive: true });
    const muxEnvName = internals.constants.APP_SERVER_MUX_SIDEBAND_DIR_ENV;
    const originalMuxDirEnv = process.env[muxEnvName];
    process.env[muxEnvName] = path.join(scratch, "mux");
    const repoFor = (name, seed) => {
      const root = path.join(scratch, name);
      fs.mkdirSync(root, { recursive: true });
      return { root, repoId: `repo_${seed.repeat(8).slice(0, 32)}`, repoName: name, label: name };
    };
    const repoA = repoFor("alpha", "d2962");
    const repoB = repoFor("beta", "e2962");
    const sharedDir = path.resolve(internals.sharedRepoRouteDir());
    const routingSegment = `${path.sep}routing${path.sep}`;
    // Every route-record write is atomicWriteJson's single rename onto its target.
    const writes = [];
    const originalRename = fs.renameSync;
    fs.renameSync = function countingRename(from, to) {
      const target = path.resolve(String(to));
      const routeRecord = path.dirname(target) === sharedDir
        || ([repoA.root, repoB.root].some((root) => target.startsWith(path.resolve(root) + path.sep))
          && target.includes(routingSegment));
      if (routeRecord) writes.push(target);
      return originalRename.apply(this, arguments);
    };
    const routeView = new internals.ViewState(() => {});
    const push = () => internals.pushSnapshotOnce(routeView, { client });
    const takeWrites = () => writes.splice(0, writes.length);
    const VERIFIED_UUID = "44444444-4444-4444-8444-444444444444";
    try {
      internals.bindActiveRepoIdentityForTest(repoA);
      await push();
      const firstWrites = takeWrites();
      assert.strictEqual(firstWrites.length, 3,
        `the first push publishes the repo-local, window and shared records: ${JSON.stringify(firstWrites)}`);
      assert.strictEqual(new Set(firstWrites).size, 3, "each route record is written exactly once");
      assert.ok(firstWrites.includes(path.resolve(internals.routeStatePath(repoA.root))));
      assert.ok(firstWrites.includes(path.join(sharedDir, `${repoA.repoId}.json`)));

      const statsBefore = internals.routeRecordWriteStats();
      for (let repeat = 0; repeat < 3; repeat += 1) await push();
      assert.deepStrictEqual(takeWrites(), [], "unchanged route ownership must perform zero route-record writes");
      const statsAfter = internals.routeRecordWriteStats();
      assert.strictEqual(statsAfter.written, statsBefore.written, "the write counter must not move on unchanged pushes");
      assert.ok(statsAfter.skipped >= statsBefore.skipped + 9,
        `three unchanged pushes must record each of the 3 route records as a cache skip: ${JSON.stringify(statsAfter)}`);

      // Mux ready: exactly one fresh, ready, extension-owned instance.
      const now = Date.now() / 1000;
      fs.writeFileSync(path.join(instancesDir, "one.json"), JSON.stringify({
        instance_id: "one",
        generation_id: "gen-one",
        repo_id: repoA.repoId,
        pid: 999999,
        parent_pid: process.pid,
        pid_start_time: 1,
        socket_path: path.join(scratch, "one.sock"),
        capability_path: path.join(scratch, "one.cap"),
        owned_thread_ids: [VERIFIED_UUID],
        active_thread_id: VERIFIED_UUID,
        active_thread_observed_at: now,
        heartbeat_at: now,
        owner_lease_seconds: 90,
        ready: true,
      }), { encoding: "utf8", mode: 0o600 });
      await push();
      const readyWrites = takeWrites();
      assert.strictEqual(readyWrites.length, 3, "a mux-ready ownership change rewrites every route record");
      assert.strictEqual(new Set(readyWrites).size, 3, "each changed route record is written exactly once");
      const onDisk = JSON.parse(fs.readFileSync(internals.routeStatePath(repoA.root), "utf8"));
      assert.strictEqual(onDisk.targets.codex.route.thread_id, VERIFIED_UUID);
      assert.strictEqual(internals.readSharedRepoRouteRecord(repoA.repoId).targets.codex.route.thread_id, VERIFIED_UUID);

      for (let repeat = 0; repeat < 2; repeat += 1) await push();
      assert.deepStrictEqual(takeWrites(), [], "an unchanged verified route must perform zero route-record writes");

      // Repo switch: the newly bound repository publishes its own records once.
      internals.bindActiveRepoIdentityForTest(repoB);
      await push();
      const switchWrites = takeWrites();
      assert.strictEqual(switchWrites.length, 3, "a repo switch publishes the new repository's route records");
      assert.strictEqual(new Set(switchWrites).size, 3);
      assert.ok(switchWrites.every((file) => file.startsWith(path.resolve(repoB.root) + path.sep)
        || file === path.join(sharedDir, `${repoB.repoId}.json`)));
      await push();
      assert.deepStrictEqual(takeWrites(), [], "an unchanged switched route must perform zero route-record writes");
    } finally {
      fs.renameSync = originalRename;
      internals.bindActiveRepoIdentityForTest(null);
      if (originalMuxDirEnv === undefined) {
        delete process.env[muxEnvName];
      } else {
        process.env[muxEnvName] = originalMuxDirEnv;
      }
      fs.rmSync(scratch, { recursive: true, force: true });
    }
  }

  console.log("dashboard snapshot route-record write suppression: ok");

  const OPENCODE_IDENTITIES = ["opencode/glm-4.5-free", "openai/gpt-4o"];
  const SETTINGS_TOOL = "aiworkhub_dashboard_settings";
  const SNAPSHOT_TOOL = "aiworkhub_dashboard_snapshot";
  const settingsPayload = {
    catalog: {
      workers: [
        {
          provider: "opencode",
          adapter: "opencode_cli",
          model: "opencode/glm-4.5-free",
          vendor_provider: "opencode",
          declared_adapter: "opencode_cli",
          catalog_enabled: true,
          effective_enabled: true,
          inventory_only: true,
          discovered_from_opencode: true,
        },
        {
          provider: "openai",
          adapter: "opencode_cli",
          model: "openai/gpt-4o",
          vendor_provider: "openai",
          declared_adapter: "opencode_cli",
          catalog_enabled: true,
          effective_enabled: true,
          inventory_only: true,
          discovered_from_opencode: true,
        },
      ],
      opencode_discovered_model_count: 2,
    },
  };

  function makeRaceClient(calls, fullGate, onFullSnapshot) {
    let fullResolved = false;
    return {
      repositoryIdentity: { uriStr: "file:///work/repo", repoId: "repo_test" },
      claimEpisode: "episode_request_settings_race",
      recovery: { open: false },
      callTool: async (name, args, timeoutMs) => {
        calls.push({ name, args, timeoutMs, fullResolved });
        if (name === SNAPSHOT_TOOL) {
          if (args && args.full) {
            if (onFullSnapshot) onFullSnapshot();
            await fullGate;
            fullResolved = true;
            return {
              snapshot_mode: "full",
              status_counts: { active: 2 },
              outcome_counts: { accepted: 3, rejected: 1 },
              opencode_identities: OPENCODE_IDENTITIES.slice(),
              tasks: { pending: [{ task_id: "T1" }] },
            };
          }
          return {
            snapshot_mode: "summary",
            status_counts: { active: 2 },
            outcome_counts: { accepted: 3, rejected: 1 },
          };
        }
        if (name === SETTINGS_TOOL) {
          return settingsPayload;
        }
        throw new Error(`unexpected tool ${name}`);
      },
      _convergeBackgroundServices: () => {},
    };
  }

  {
    const calls = [];
    const messages = [];
    let releaseFull;
    const fullGate = new Promise((resolve) => { releaseFull = resolve; });
    let sawFullSnapshot;
    const fullStarted = new Promise((resolve) => { sawFullSnapshot = resolve; });
    const client = makeRaceClient(calls, fullGate, sawFullSnapshot);
    const view = new extension.__testInternals.ViewState((message) => messages.push(message));
    view.bindClient(client);
    const inFlight = extension.__testInternals.pushSnapshotOnce(view, { client }).finally(() => {
      if (view.snapshotInFlight === inFlight) view.snapshotInFlight = null;
    });
    view.snapshotInFlight = inFlight;
    await fullStarted;
    const oldRequestSettings = (async () => {
      const payload = await client.callTool(SETTINGS_TOOL, {});
      view.postMessage({ type: "settings", payload });
    })();
    await Promise.resolve();
    assert.ok(calls.some((call) => call.name === SETTINGS_TOOL && call.fullResolved === false));
    releaseFull();
    await Promise.all([inFlight, oldRequestSettings]);
    const types = messages.map((message) => message.type);
    assert.ok(types.indexOf("settings") >= 0 && types.indexOf("snapshot") >= 0);
    assert.ok(types.indexOf("settings") < types.indexOf("snapshot"));
  }

  {
    const calls = [];
    const messages = [];
    let releaseFull;
    const fullGate = new Promise((resolve) => { releaseFull = resolve; });
    let sawFullSnapshot;
    const fullStarted = new Promise((resolve) => { sawFullSnapshot = resolve; });
    const client = makeRaceClient(calls, fullGate, sawFullSnapshot);
    const view = new extension.__testInternals.ViewState((message) => messages.push(message));
    view.bindClient(client);
    const inFlight = extension.__testInternals.pushSnapshotOnce(view, { client }).finally(() => {
      if (view.snapshotInFlight === inFlight) view.snapshotInFlight = null;
    });
    view.snapshotInFlight = inFlight;
    await fullStarted;
    const settingsDone = extension.__testInternals.pushSettings(view, { client });
    await Promise.resolve();
    assert.ok(!calls.some((call) => call.name === SETTINGS_TOOL));
    releaseFull();
    await Promise.all([inFlight, settingsDone]);
    const settingsCalls = calls.filter((call) => call.name === SETTINGS_TOOL);
    assert.strictEqual(settingsCalls.length, 1);
    assert.deepStrictEqual(settingsCalls[0].args, {});
    assert.strictEqual(settingsCalls[0].fullResolved, true);
    assert.deepStrictEqual(
      messages
        .filter((message) => message.type === "snapshotSummary" || message.type === "snapshot" || message.type === "settings")
        .map((message) => message.type),
      ["snapshotSummary", "snapshot", "settings"],
    );
    const settingsMessage = messages.find((message) => message.type === "settings");
    assert.deepStrictEqual(
      settingsMessage.payload.catalog.workers.map((row) => row.model),
      OPENCODE_IDENTITIES,
    );
    assert.strictEqual(settingsMessage.payload.catalog.opencode_discovered_model_count, 2);
  }

  {
    const calls = [];
    const client = makeRaceClient(calls, Promise.resolve());
    const view = new extension.__testInternals.ViewState(() => {});
    view.bindClient(client);
    assert.strictEqual(view.snapshotInFlight, null);
    await extension.__testInternals.pushSettings(view, { client });
    assert.deepStrictEqual(calls.map((call) => call.name), [SETTINGS_TOOL]);
  }

  console.log("dashboard requestSettings snapshot ordering: ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
