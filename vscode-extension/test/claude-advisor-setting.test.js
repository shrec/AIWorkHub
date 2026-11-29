"use strict";

// aiworkhub.claudeAdvisorModel: the package.json declaration, the activation +
// configuration-change publisher in extension.js, and the file it writes --
// the bound repository's host-local .aiworkhub/config/claude_advisor.json,
// which every claude_cli worker launch re-reads from the canonical root.
// Static checks read source text; the behavioural checks load extension.js
// with a stubbed `vscode` module (the extension-static.test.js pattern).

const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const Module = require("module");

const root = path.resolve(__dirname, "..");
const pkg = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
const ext = fs.readFileSync(path.join(root, "extension.js"), "utf8");

// ── 1. package.json contributes the setting beside enableVscodeLmBridge. ──
const properties = pkg.contributes.configuration.properties;
const setting = properties["aiworkhub.claudeAdvisorModel"];
assert.ok(setting, "aiworkhub.claudeAdvisorModel must be contributed");
assert.strictEqual(setting.type, "string");
assert.deepStrictEqual(setting.enum, ["off", "opus", "sonnet"]);
assert.strictEqual(setting.default, "off");
assert.strictEqual(setting.scope, "window");
assert.ok(Array.isArray(setting.enumDescriptions), "each choice needs an enumDescription");
assert.strictEqual(setting.enumDescriptions.length, setting.enum.length);
assert.match(setting.description, /claude_cli/);
assert.match(setting.description, /extra advisor tokens/);
assert.match(setting.description, /weaker/);

// ── 2. extension.js publishes on activation and on a configuration change. ──
const activateStart = ext.indexOf("async function activate(context) {");
assert.ok(activateStart >= 0, "activate() not found");
const activateBody = ext.slice(activateStart, ext.indexOf("\n}\n", activateStart));
const listenerStart = activateBody.indexOf("onDidChangeConfiguration(async (event) =>");
assert.ok(listenerStart >= 0, "configuration listener not found");
const listenerBody = activateBody.slice(listenerStart, activateBody.indexOf("}));", listenerStart));
const advisorCheck = listenerBody.indexOf(
  "if (event.affectsConfiguration(`${EXT_ID}.claudeAdvisorModel`)) {",
);
assert.ok(advisorCheck >= 0, "the listener must react to aiworkhub.claudeAdvisorModel");
assert.ok(
  listenerBody.indexOf("publishClaudeAdvisorSetting(activeRepoIdentity);", advisorCheck) > advisorCheck,
  "a claudeAdvisorModel change must publish the setting",
);
assert.ok(
  advisorCheck < listenerBody.indexOf(
    "if (!event.affectsConfiguration(`${EXT_ID}.enableVscodeLmBridge`)) return;",
  ),
  "the LM-bridge early return must not swallow an advisor change",
);
const bindStart = activateBody.indexOf("activeRepoIdentity = { ...repo, label: activeRepoLabel };");
assert.ok(bindStart >= 0, "activation repository bind not found");
assert.ok(
  activateBody.indexOf("publishClaudeAdvisorSetting(activeRepoIdentity);", bindStart) > bindStart,
  "activation must publish the setting for the bound repository",
);
// The dashboard initialize rebind -- manifest-missing to the real repo_id --
// publishes too, so a freshly initialized repository needs no window reload.
const rebindStart = ext.indexOf("activeRepoIdentity = { ...refreshedRepo, label: activeRepoLabel };");
assert.ok(rebindStart >= 0, "dashboard initialize rebind not found");
const rebindPublish = ext.indexOf("publishClaudeAdvisorSetting(activeRepoIdentity);", rebindStart);
assert.ok(
  rebindPublish > rebindStart && rebindPublish < ext.indexOf("getDashboardClient();", rebindStart),
  "the initialize rebind must publish the setting for the freshly initialized repository",
);
assert.ok(ext.includes('const CLAUDE_ADVISOR_SETTING_SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1"'));
assert.ok(ext.includes('atomicWriteJson(path.join(root, ".aiworkhub", "config", "claude_advisor.json"), {'));
// A failed write logs a literal error code, never the fs error: its message
// names absolute paths, which must reach neither the trace nor the output channel.
const publisherStart = ext.indexOf("function publishClaudeAdvisorSetting(repoIdentity) {");
assert.ok(publisherStart >= 0, "publishClaudeAdvisorSetting() not found");
const publisherBody = ext.slice(publisherStart, ext.indexOf("\n}\n", publisherStart));
assert.ok(!publisherBody.includes("sanitizeErrorMessage(err)"), "the fs error must not reach the output channel");
assert.ok(!publisherBody.includes("debugErrorFields(err)"), "the fs error must not reach the debug trace");
assert.ok(publisherBody.includes('debugTrace("claude_advisor.publish_failed", { code });'));
assert.ok(publisherBody.includes(': "write_failed";'), "an unrecognized error code must log write_failed");

// ── 3. Behaviour: the publisher writes {schema_id, model}, fails closed on an
//      unknown value, and never bootstraps an uninitialized repository. ──
const vscodeStub = {};
const extensionPath = path.join(root, "extension.js");
const internals = (() => {
  delete require.cache[extensionPath];
  const originalLoad = Module._load;
  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === "vscode") return vscodeStub;
    return originalLoad.call(this, request, parent, isMain);
  };
  try {
    return require(extensionPath).__testInternals;
  } finally {
    Module._load = originalLoad;
  }
})();
const { claudeAdvisorModelSetting, publishClaudeAdvisorSetting } = internals;
assert.strictEqual(typeof claudeAdvisorModelSetting, "function");
assert.strictEqual(typeof publishClaudeAdvisorSetting, "function");

let configured = "off";
vscodeStub.workspace = {
  getConfiguration(section) {
    assert.strictEqual(section, "aiworkhub");
    return { get: (key, fallback) => (key === "claudeAdvisorModel" ? configured : fallback) };
  },
};
for (const [value, expected] of [
  ["off", "off"],
  ["opus", "opus"],
  ["sonnet", "sonnet"],
  ["haiku", "off"],
  [true, "off"],
  [undefined, "off"],
]) {
  configured = value;
  assert.strictEqual(claudeAdvisorModelSetting(), expected, String(value));
}

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-advisor-"));
try {
  const repoId = `repo_${"0123456789abcdef".repeat(2)}`;
  const repo = path.join(sandbox, "repo");
  fs.mkdirSync(path.join(repo, ".aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(repo, ".aiworkhub", "project.json"), JSON.stringify({
    schema_id: "aiworkhub.project_manifest.v1",
    manifest_version: 1,
    layout_version: 1,
    repo_id: repoId,
    repo_name: "advisor",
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
  const settingFile = path.join(repo, ".aiworkhub", "config", "claude_advisor.json");
  const published = () => JSON.parse(fs.readFileSync(settingFile, "utf8"));
  const expected = (model) => ({ schema_id: "aiworkhub.claude_advisor_setting.v1", model });

  configured = "opus";
  assert.strictEqual(publishClaudeAdvisorSetting({ root: repo, repoId }), true);
  assert.deepStrictEqual(published(), expected("opus"));

  configured = "sonnet";
  assert.strictEqual(publishClaudeAdvisorSetting({ root: repo, repoId }), true);
  assert.deepStrictEqual(published(), expected("sonnet"));

  configured = "mythos";
  assert.strictEqual(publishClaudeAdvisorSetting({ root: repo, repoId }), true);
  assert.deepStrictEqual(published(), expected("off"));

  // B850: publishing is never a bootstrap -- an uninitialized repository is untouched.
  const bare = path.join(sandbox, "bare");
  fs.mkdirSync(bare);
  configured = "opus";
  assert.strictEqual(publishClaudeAdvisorSetting({ root: bare, repoId: "manifest-missing" }), false);
  assert.ok(!fs.existsSync(path.join(bare, ".aiworkhub")), "an uninitialized repository must not be written");
  assert.strictEqual(publishClaudeAdvisorSetting(null), false);
  assert.strictEqual(publishClaudeAdvisorSetting({ root: "" }), false);

  // A failed write returns false and leaves the target as it was: a non-empty
  // directory holds the setting file's place, so the atomic rename cannot land.
  fs.rmSync(settingFile);
  fs.mkdirSync(path.join(settingFile, "occupied"), { recursive: true });
  configured = "opus";
  assert.strictEqual(publishClaudeAdvisorSetting({ root: repo, repoId }), false);
  assert.ok(fs.statSync(settingFile).isDirectory(), "a failed publish must leave the target untouched");
  assert.deepStrictEqual(
    fs.readdirSync(path.dirname(settingFile)).filter((name) => name.endsWith(".tmp")),
    [],
    "a failed publish must not leave a temp file behind",
  );
} finally {
  fs.rmSync(sandbox, { recursive: true, force: true });
}

console.log("AIWorkHub claude advisor setting checks passed");
