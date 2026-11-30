"use strict";

// NF-2026-01075 -- "turning the advisor on in one project turned it on in all
// of them". The dashboard wrote the user-global VS Code setting
// aiworkhub.claudeAdvisorModel (ConfigurationTarget.Global); VS Code delivered
// that change to every window, and each window's configuration listener then
// rewrote ITS bound repository's .aiworkhub/config/claude_advisor.json.
//
// Each VS Code window is an independent module instance of extension.js with
// its own `vscode` stub. All windows share one user-settings store, and a
// configuration.update() on it fires EVERY window's configuration handler --
// the exact broadcast that spread the choice. A file counts as unchanged only
// when its bytes, inode and mtime all survive: atomicWriteJson renames a temp
// file into place, so even a rewrite with identical content replaces the inode.

const test = require("node:test");
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const Module = require("module");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1";
const ADVISOR_KEY = "aiworkhub.claudeAdvisorModel";

// The user-global settings every window reads. configuration.update() at any
// target lands here and is delivered to every open window, as VS Code does.
const userSettings = { claudeAdvisorModel: "off" };
const configurationUpdates = [];
const windows = [];

function broadcastConfigurationChange(changedKey) {
  const event = { affectsConfiguration: (key) => key === changedKey };
  return windows.map((win) => win.internals.claudeAdvisorConfigurationChanged(event));
}

function openWindow(name, repo) {
  const vscodeStub = {
    ConfigurationTarget: { Global: 1, Workspace: 2, WorkspaceFolder: 3 },
    workspace: {
      getConfiguration(section) {
        assert.strictEqual(section, "aiworkhub");
        return {
          get: (key, fallback) => (
            Object.prototype.hasOwnProperty.call(userSettings, key) ? userSettings[key] : fallback
          ),
          update: async (key, value, target) => {
            configurationUpdates.push({ window: name, key, value, target });
            userSettings[key] = value;
            broadcastConfigurationChange(`aiworkhub.${key}`);
          },
        };
      },
    },
  };
  delete require.cache[extensionPath];
  const originalLoad = Module._load;
  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === "vscode") return vscodeStub;
    return originalLoad.call(this, request, parent, isMain);
  };
  let internals;
  try {
    internals = require(extensionPath).__testInternals;
  } finally {
    Module._load = originalLoad;
    delete require.cache[extensionPath];
  }
  assert.ok(!windows.some((other) => other.internals === internals), "each window must be its own module instance");
  internals.bindActiveRepoIdentityForTest(repo.identity);
  const win = { name, repo, internals };
  windows.push(win);
  return win;
}

function makeRepo(sandbox, name, hexDigit) {
  const root = path.join(sandbox, name);
  const repoId = `repo_${hexDigit.repeat(32)}`;
  fs.mkdirSync(path.join(root, ".aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(root, ".aiworkhub", "project.json"), JSON.stringify({
    schema_id: "aiworkhub.project_manifest.v1",
    manifest_version: 1,
    layout_version: 1,
    repo_id: repoId,
    repo_name: name,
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
  }));
  return {
    root,
    identity: { root, repoId, label: name },
    file: path.join(root, ".aiworkhub", "config", "claude_advisor.json"),
  };
}

const advisorFile = (model) => ({ schema_id: SCHEMA_ID, model });
const readAdvisor = (repo) => JSON.parse(fs.readFileSync(repo.file, "utf8"));

function snapshot(repo) {
  const stat = fs.statSync(repo.file, { bigint: true });
  return { bytes: fs.readFileSync(repo.file, "utf8"), ino: stat.ino, mtimeNs: stat.mtimeNs };
}

function makeView() {
  const posted = [];
  return {
    posted,
    snapshotInFlight: null,
    bindClient() {},
    stillBoundTo: () => true,
    postMessage: (message) => posted.push(message),
  };
}

const client = { callTool: async () => ({ ok: true, revision: 1, features: { context_graph: true } }) };

/** The advisor value window `win`'s dashboard shows after a settings push. */
async function dashboardAdvisor(win) {
  const view = makeView();
  await win.internals.pushSettings(view, { client });
  const settings = view.posted.find((message) => message.payload && message.payload.claude_advisor);
  assert.ok(settings, `window ${win.name} must post the settings payload`);
  assert.deepStrictEqual(settings.payload.claude_advisor.options, ["off", "opus", "sonnet"]);
  return settings.payload.claude_advisor.model;
}

test("NF-2026-01075: the Claude advisor is a per-project choice across windows", async () => {
  const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-advisor-per-project-"));
  try {
    const repoA = makeRepo(sandbox, "repo-a", "a");
    const repoB = makeRepo(sandbox, "repo-b", "b");

    // Activation: each window seeds its own file-less repository from the
    // VS Code setting.
    userSettings.claudeAdvisorModel = "off";
    const windowA = openWindow("A", repoA);
    const windowB = openWindow("B", repoB);
    assert.strictEqual(windowA.internals.seedClaudeAdvisorSetting(repoA.identity), "seeded");
    assert.strictEqual(windowB.internals.seedClaudeAdvisorSetting(repoB.identity), "seeded");
    assert.deepStrictEqual(readAdvisor(repoA), advisorFile("off"));
    assert.deepStrictEqual(readAdvisor(repoB), advisorFile("off"));

    // The reproduction: the owner turns the advisor on in project A only.
    const beforeA = snapshot(repoB);
    const viewA = makeView();
    await windowA.internals.updateClaudeAdvisorModel(viewA, "opus", { client });
    assert.deepStrictEqual(
      configurationUpdates,
      [],
      "the dashboard must never call configuration.update -- not at Global, not at any target",
    );
    assert.strictEqual(userSettings.claudeAdvisorModel, "off", "the user-global setting must stay untouched");
    assert.deepStrictEqual(readAdvisor(repoA), advisorFile("opus"), "project A's own file carries A's choice");
    assert.deepStrictEqual(snapshot(repoB), beforeA, "project A's choice must not rewrite project B's file");
    assert.ok(
      viewA.posted.some((message) => message.type === "notification" && /opus/.test(message.message)),
      "a valid update must confirm the choice",
    );
    assert.ok(!viewA.posted.some((message) => message.type === "error"), "a valid update must post no error");

    // Each dashboard shows its own bound repository's value.
    assert.strictEqual(await dashboardAdvisor(windowA), "opus");
    assert.strictEqual(await dashboardAdvisor(windowB), "off");

    // And the other way round: project B's choice leaves project A's file alone.
    const beforeB = snapshot(repoA);
    await windowB.internals.updateClaudeAdvisorModel(makeView(), "sonnet", { client });
    assert.deepStrictEqual(readAdvisor(repoB), advisorFile("sonnet"));
    assert.deepStrictEqual(snapshot(repoA), beforeB, "project B's choice must not rewrite project A's file");
    assert.deepStrictEqual(configurationUpdates, []);
    assert.strictEqual(await dashboardAdvisor(windowA), "opus");
    assert.strictEqual(await dashboardAdvisor(windowB), "sonnet");

    // A configuration change -- VS Code delivers it to every window -- with
    // the setting at a third value overwrites neither existing file.
    const settled = [snapshot(repoA), snapshot(repoB)];
    userSettings.claudeAdvisorModel = "off";
    assert.deepStrictEqual(broadcastConfigurationChange(ADVISOR_KEY), ["kept", "kept"]);
    assert.deepStrictEqual([snapshot(repoA), snapshot(repoB)], settled, "a configuration change must overwrite no file");
    assert.deepStrictEqual(
      broadcastConfigurationChange("aiworkhub.enableVscodeLmBridge"),
      ["unaffected", "unaffected"],
      "an unrelated configuration change is no advisor change",
    );

    // Re-activation (a window reload) in both windows keeps both files.
    assert.strictEqual(windowA.internals.seedClaudeAdvisorSetting(repoA.identity), "kept");
    assert.strictEqual(windowB.internals.seedClaudeAdvisorSetting(repoB.identity), "kept");
    assert.deepStrictEqual([snapshot(repoA), snapshot(repoB)], settled, "activation must overwrite no file");
    assert.strictEqual(await dashboardAdvisor(windowA), "opus", "dashboard A still shows A's choice, not the setting");
    assert.strictEqual(await dashboardAdvisor(windowB), "sonnet", "dashboard B still shows B's choice, not the setting");

    // A repository without a file gets the VS Code setting as its seed: from
    // a configuration change delivered to its window ...
    const repoC = makeRepo(sandbox, "repo-c", "c");
    const windowC = openWindow("C", repoC);
    userSettings.claudeAdvisorModel = "sonnet";
    assert.deepStrictEqual(broadcastConfigurationChange(ADVISOR_KEY), ["kept", "kept", "seeded"]);
    assert.deepStrictEqual(readAdvisor(repoC), advisorFile("sonnet"));
    assert.deepStrictEqual([snapshot(repoA), snapshot(repoB)], settled);
    assert.strictEqual(await dashboardAdvisor(windowC), "sonnet");

    // ... and from activation.
    const repoD = makeRepo(sandbox, "repo-d", "d");
    const windowD = openWindow("D", repoD);
    userSettings.claudeAdvisorModel = "opus";
    assert.strictEqual(windowD.internals.seedClaudeAdvisorSetting(repoD.identity), "seeded");
    assert.deepStrictEqual(readAdvisor(repoD), advisorFile("opus"));
    assert.strictEqual(await dashboardAdvisor(windowD), "opus");
    assert.deepStrictEqual([snapshot(repoA), snapshot(repoB)], settled);
    assert.deepStrictEqual(readAdvisor(repoC), advisorFile("sonnet"));

    // The repository is public: nothing may write workspace settings.
    for (const repo of [repoA, repoB, repoC, repoD]) {
      assert.ok(!fs.existsSync(path.join(repo.root, ".vscode")), `${repo.identity.label} must get no .vscode directory`);
    }
    assert.deepStrictEqual(configurationUpdates, []);
  } finally {
    fs.rmSync(sandbox, { recursive: true, force: true });
  }
});
