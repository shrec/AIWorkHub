"use strict";

// The Claude advisor is a per-project choice (NF-2026-01075). Its source of
// truth is the bound repository's host-local .aiworkhub/config/claude_advisor.json,
// which every claude_cli worker launch re-reads from the canonical root. The
// dashboard reads and writes only that file. The user-global VS Code setting
// aiworkhub.claudeAdvisorModel only seeds a repository that has no file yet.
// Static checks read source text; the behavioural checks load extension.js
// with a stubbed `vscode` module (the extension-static.test.js pattern). The
// two-window reproduction lives in claude-advisor-per-project.test.js.

const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const Module = require("module");

const root = path.resolve(__dirname, "..");
const pkg = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
const ext = require("./helpers/source-text").extensionSource();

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
// NF-2026-01075: the setting is only the seed of a per-project choice.
assert.match(setting.description, /per-project choice/);
assert.match(setting.description, /\.aiworkhub\/config\/claude_advisor\.json/);
assert.match(setting.description, /only seeds a repository that has no such file yet/);
assert.match(setting.description, /never overwrites an existing one/);

// ── 2. extension.js seeds -- never overwrites -- the bound repository's file on
//      activation, a repository switch, the dashboard initialize rebind and a
//      configuration change; nothing republishes the VS Code setting. ──
const bodyOf = (signature) => {
  const start = ext.indexOf(signature);
  assert.ok(start >= 0, `${signature} not found`);
  return ext.slice(start, ext.indexOf("\n}\n", start));
};
assert.ok(!ext.includes("publishClaudeAdvisorSetting"), "the unconditional publisher must be gone");
const activateBody = bodyOf("async function activate(context) {");
const listenerStart = activateBody.indexOf("onDidChangeConfiguration(async (event) =>");
assert.ok(listenerStart >= 0, "configuration listener not found");
const listenerBody = activateBody.slice(listenerStart, activateBody.indexOf("}));", listenerStart));
const advisorHandler = listenerBody.indexOf("claudeAdvisorConfigurationChanged(event);");
assert.ok(advisorHandler >= 0, "the listener must hand an advisor change to claudeAdvisorConfigurationChanged");
assert.ok(
  advisorHandler < listenerBody.indexOf(
    "if (!event.affectsConfiguration(`${EXT_ID}.enableVscodeLmBridge`)) return;",
  ),
  "the LM-bridge early return must not swallow an advisor change",
);
const handlerBody = bodyOf("function claudeAdvisorConfigurationChanged(event) {");
assert.ok(handlerBody.includes(
  'if (!event.affectsConfiguration(`${EXT_ID}.claudeAdvisorModel`)) return "unaffected";',
));
assert.ok(
  handlerBody.includes("return seedClaudeAdvisorSetting(activeRepoIdentity);"),
  "a configuration change may only seed the window's bound repository",
);
const bindStart = activateBody.indexOf("activeRepoIdentity = { ...repo, label: activeRepoLabel };");
assert.ok(bindStart >= 0, "activation repository bind not found");
assert.ok(
  activateBody.indexOf("seedClaudeAdvisorSetting(activeRepoIdentity);", bindStart) > bindStart,
  "activation must seed the bound repository",
);
const switchStart = ext.indexOf("activeRepoIdentity = { ...selectedRepo, label: activeRepoLabel };");
assert.ok(switchStart >= 0, "repository switch bind not found");
const switchSeed = ext.indexOf("seedClaudeAdvisorSetting(activeRepoIdentity);", switchStart);
assert.ok(
  switchSeed > switchStart && switchSeed < ext.indexOf("\n}\n", switchStart),
  "a repository switch must seed the newly bound repository",
);
// The dashboard initialize rebind -- manifest-missing to the real repo_id --
// seeds too, so a freshly initialized repository needs no window reload.
const rebindStart = ext.indexOf("activeRepoIdentity = { ...refreshedRepo, label: activeRepoLabel };");
assert.ok(rebindStart >= 0, "dashboard initialize rebind not found");
const rebindSeed = ext.indexOf("seedClaudeAdvisorSetting(activeRepoIdentity);", rebindStart);
assert.ok(
  rebindSeed > rebindStart && rebindSeed < ext.indexOf("getDashboardClient();", rebindStart),
  "the initialize rebind must seed the freshly initialized repository",
);
// A repository without an exchange client.json joins this computer's server at all
// three bind sites, right after the advisor seed -- and not on a configuration change.
const JOIN_CALL = "joinSharedExchange(activeRepoIdentity);";
assert.strictEqual(ext.split(JOIN_CALL).length - 1, 3, "joinSharedExchange is called at exactly the three bind sites");
const activateSeed = activateBody.indexOf("seedClaudeAdvisorSetting(activeRepoIdentity);", bindStart);
const activateJoin = activateBody.indexOf(JOIN_CALL, bindStart);
assert.ok(activateJoin > activateSeed && activateSeed > bindStart, "activation joins right after its seed");
const switchJoin = ext.indexOf(JOIN_CALL, switchStart);
assert.ok(
  switchJoin > switchSeed && switchJoin < ext.indexOf("\n}\n", switchStart),
  "a repository switch joins the newly bound repository right after its seed",
);
const rebindJoin = ext.indexOf(JOIN_CALL, rebindStart);
assert.ok(
  rebindJoin > rebindSeed && rebindJoin < ext.indexOf("getDashboardClient();", rebindStart),
  "the initialize rebind joins the freshly initialized repository right after its seed",
);
assert.ok(!handlerBody.includes("joinSharedExchange"), "a configuration change never joins");
// NF-2026-02935: neither the initialize rebind nor the configuration listener syncs
// exchange settings any more -- a repository's exchange client.json is written only
// by the dashboard's Exchange server block and the token command.
assert.ok(!ext.includes("runExchangeClientSync"), "no exchange settings sync may remain");
assert.ok(!listenerBody.includes(".exchange"), "the configuration listener must not watch an exchange setting");
assert.ok(ext.includes('const CLAUDE_ADVISOR_SETTING_SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1"'));
// One B850-guarded locator, one bounded reader, one writer; a seed never replaces.
// The guard is initializedRepositoryRoot, which the exchange client.json shares
// (NF-2026-02935), so the two per-repository files never disagree on "bound".
const guardBody = bodyOf("function initializedRepositoryRoot(repoIdentity) {");
assert.ok(guardBody.includes('REAL_REPO_ID_RE.test(readRepositoryManifestInfo(root, "").repoId)'), "the B850 guard");
const locatorBody = bodyOf("function claudeAdvisorSettingFile(repoIdentity) {");
assert.ok(locatorBody.includes("const root = initializedRepositoryRoot(repoIdentity);"), "the locator uses the shared guard");
assert.ok(locatorBody.includes('path.join(root, ".aiworkhub", "config", "claude_advisor.json")'));
assert.ok(
  bodyOf("function exchangeDashboardSettings(repoIdentity) {").includes("initializedRepositoryRoot(repoIdentity)")
    && bodyOf("async function setExchangeTokenCommand() {").includes("initializedRepositoryRoot(activeRepoIdentity)"),
  "the exchange reader and token command resolve the bound repository through the same guard",
);
const seedBody = bodyOf("function seedClaudeAdvisorSetting(repoIdentity) {");
assert.ok(seedBody.includes('if (readClaudeAdvisorSettingFile(file).exists) return "kept";'), "a seed never replaces a file");
// A failed write logs a literal error code, never the fs error: its message
// names absolute paths, which must reach neither the trace nor the output channel.
const writerBody = bodyOf("function writeClaudeAdvisorSettingFile(file, model) {");
assert.ok(writerBody.includes("atomicWriteJson(file, { schema_id: CLAUDE_ADVISOR_SETTING_SCHEMA_ID, model });"));
assert.ok(!writerBody.includes("sanitizeErrorMessage(err)"), "the fs error must not reach the output channel");
assert.ok(!writerBody.includes("debugErrorFields(err)"), "the fs error must not reach the debug trace");
assert.ok(writerBody.includes('debugTrace("claude_advisor.write_failed", { code });'));
assert.ok(writerBody.includes(': "write_failed";'), "an unrecognized error code must log write_failed");

// ── 3. Behaviour: the VS Code setting fails closed and only seeds a repository
//      with no file yet; the reader judges a file the way every claude_cli
//      worker launch does; nothing bootstraps an uninitialized repository. ──
// The exchange block reads this computer's file under os.homedir(): point both
// variables at a folder of this test's own and restore them when the process ends, so
// nothing here reads or writes the real home folder.
const homeSandbox = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-advisor-home-"));
const realHome = { HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE };
process.env.HOME = homeSandbox;
process.env.USERPROFILE = homeSandbox;
process.on("exit", () => {
  for (const [key, value] of Object.entries(realHome)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  fs.rmSync(homeSandbox, { recursive: true, force: true });
});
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
const {
  claudeAdvisorModelSetting,
  claudeAdvisorSettingFile,
  readClaudeAdvisorSettingFile,
  claudeAdvisorRepositoryModel,
  seedClaudeAdvisorSetting,
  claudeAdvisorConfigurationChanged,
  bindActiveRepoIdentityForTest,
} = internals;
for (const [name, value] of Object.entries({
  claudeAdvisorModelSetting,
  claudeAdvisorSettingFile,
  readClaudeAdvisorSettingFile,
  claudeAdvisorRepositoryModel,
  seedClaudeAdvisorSetting,
  claudeAdvisorConfigurationChanged,
  bindActiveRepoIdentityForTest,
})) {
  assert.strictEqual(typeof value, "function", `${name} must be exported for tests`);
}
assert.strictEqual(internals.publishClaudeAdvisorSetting, undefined, "the unconditional publisher must be gone");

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

const repoId = `repo_${"0123456789abcdef".repeat(2)}`;
const initializeRepo = (repo) => {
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
  return { root: repo, repoId };
};
const advisorFileOf = (repo) => path.join(repo, ".aiworkhub", "config", "claude_advisor.json");
const expected = (model) => ({ schema_id: "aiworkhub.claude_advisor_setting.v1", model });
const inodeOf = (file) => fs.statSync(file, { bigint: true }).ino;
const advisorChange = { affectsConfiguration: (key) => key === "aiworkhub.claudeAdvisorModel" };

const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-advisor-"));
try {
  const repo = path.join(sandbox, "repo");
  const identity = initializeRepo(repo);
  const settingFile = advisorFileOf(repo);
  const published = () => JSON.parse(fs.readFileSync(settingFile, "utf8"));
  assert.strictEqual(claudeAdvisorSettingFile(identity), settingFile);

  // A repository without a file reads "off" -- what its next worker sees.
  assert.deepStrictEqual(readClaudeAdvisorSettingFile(settingFile), { exists: false, model: "off" });
  assert.strictEqual(claudeAdvisorRepositoryModel(identity), "off");

  // The VS Code setting seeds a repository that has no file yet ...
  configured = "opus";
  assert.strictEqual(seedClaudeAdvisorSetting(identity), "seeded");
  assert.deepStrictEqual(published(), expected("opus"));
  assert.strictEqual(claudeAdvisorRepositoryModel(identity), "opus");

  // ... and never overwrites one: neither a re-seed nor a configuration change.
  const seededInode = inodeOf(settingFile);
  configured = "sonnet";
  assert.strictEqual(seedClaudeAdvisorSetting(identity), "kept");
  bindActiveRepoIdentityForTest(identity);
  assert.strictEqual(claudeAdvisorConfigurationChanged(advisorChange), "kept");
  assert.strictEqual(claudeAdvisorConfigurationChanged({ affectsConfiguration: () => false }), "unaffected");
  assert.deepStrictEqual(published(), expected("opus"));
  assert.strictEqual(inodeOf(settingFile), seededInode, "a kept file must not even be rewritten");

  // An unknown setting value seeds "off" (fail closed).
  fs.rmSync(settingFile);
  configured = "mythos";
  assert.strictEqual(seedClaudeAdvisorSetting(identity), "seeded");
  assert.deepStrictEqual(published(), expected("off"));

  // A file that is malformed, oversized, of another schema or outside the enum
  // reads "off", as the worker's reader judges it -- and it is still the
  // repository's own file, which no seed replaces.
  configured = "opus";
  for (const [label, text] of [
    ["truncated JSON", '{"schema_id": "aiworkhub.claude_advisor_setting.v1", "model": "op'],
    ["byte-order mark", `\uFEFF${JSON.stringify(expected("opus"))}`],
    ["foreign schema", JSON.stringify({ schema_id: "aiworkhub.other.v1", model: "opus" })],
    ["model outside the enum", JSON.stringify(expected("haiku"))],
    ["non-string model", JSON.stringify(expected(["opus"]))],
    ["array payload", JSON.stringify([expected("opus")])],
    ["oversized", JSON.stringify({ ...expected("opus"), pad: "x".repeat(4096) })],
  ]) {
    fs.writeFileSync(settingFile, text, "utf8");
    assert.deepStrictEqual(readClaudeAdvisorSettingFile(settingFile), { exists: true, model: "off" }, label);
    assert.strictEqual(claudeAdvisorRepositoryModel(identity), "off", label);
    assert.strictEqual(seedClaudeAdvisorSetting(identity), "kept", label);
    assert.strictEqual(fs.readFileSync(settingFile, "utf8"), text, `${label}: a seed must not replace the file`);
  }
  // A directory in the file's place exists too: unreadable, "off", kept.
  fs.rmSync(settingFile);
  fs.mkdirSync(path.join(settingFile, "occupied"), { recursive: true });
  assert.deepStrictEqual(readClaudeAdvisorSettingFile(settingFile), { exists: true, model: "off" });
  assert.strictEqual(seedClaudeAdvisorSetting(identity), "kept");
  assert.ok(fs.statSync(settingFile).isDirectory(), "a seed must leave an occupied target alone");

  // B850: seeding is never a bootstrap -- an uninitialized repository is untouched.
  const bare = path.join(sandbox, "bare");
  fs.mkdirSync(bare);
  const bareIdentity = { root: bare, repoId: "manifest-missing" };
  assert.strictEqual(claudeAdvisorSettingFile(bareIdentity), null);
  assert.strictEqual(seedClaudeAdvisorSetting(bareIdentity), "uninitialized");
  assert.strictEqual(claudeAdvisorRepositoryModel(bareIdentity), "off");
  assert.ok(!fs.existsSync(path.join(bare, ".aiworkhub")), "an uninitialized repository must not be written");
  assert.strictEqual(seedClaudeAdvisorSetting(null), "uninitialized");
  assert.strictEqual(seedClaudeAdvisorSetting({ root: "" }), "uninitialized");
  bindActiveRepoIdentityForTest(null);
  assert.strictEqual(claudeAdvisorConfigurationChanged(advisorChange), "uninitialized");
} finally {
  fs.rmSync(sandbox, { recursive: true, force: true });
}

// ── 4. Dashboard Settings: the Features tab select posts updateClaudeAdvisorModel;
//      extension.js validates it and writes ONLY the bound repository's
//      claude_advisor.json -- never configuration.update, never .vscode. ──
const app = require("./helpers/source-text").appSource();
assert.ok(app.includes('type: "updateClaudeAdvisorModel"'), "app.js must post updateClaudeAdvisorModel");
assert.ok(app.includes("payload.claude_advisor"), "app.js must render from the payload's claude_advisor");
assert.ok(app.includes('createElement("strong", "", "Claude advisor")'), "the select row must be labelled Claude advisor");
assert.ok(
  app.indexOf('createElement("strong", "", "Exchange server")') > app.indexOf('createElement("strong", "", "Claude advisor")'),
  "the per-repository Exchange server block sits beside the advisor in the Features tab (NF-2026-02935)",
);
assert.ok(ext.includes('  "updateClaudeAdvisorModel",\n'), "the inbound type must be registered");
assert.ok(ext.includes('case "updateClaudeAdvisorModel":'), "the message switch must route the update");
const updaterBody = bodyOf("async function updateClaudeAdvisorModel(view, model, options = {}) {");
for (const forbidden of [".update(", "ConfigurationTarget", "getConfiguration", ".vscode", "atomicWriteJson("]) {
  assert.ok(!updaterBody.includes(forbidden), `the dashboard path must not contain ${forbidden}`);
}
assert.ok(
  updaterBody.includes("const file = claudeAdvisorSettingFile(activeRepoIdentity);")
    && updaterBody.includes("writeClaudeAdvisorSettingFile(file, model)"),
  "the dashboard writes the bound repository's file through the one guarded writer",
);
const pushSettingsBody = bodyOf("async function pushSettings(view) {");
assert.ok(
  pushSettingsBody.includes("model: claudeAdvisorRepositoryModel(activeRepoIdentity)"),
  "the settings payload must report the bound repository's file",
);
assert.ok(!pushSettingsBody.includes("claudeAdvisorModelSetting()"), "the settings payload must not report the VS Code setting");
// NF-2026-02935: beside the advisor, the payload reports the bound repository's own
// exchange client.json (url, label, token_stored) through the same B850 guard.
assert.ok(
  pushSettingsBody.includes("exchange: exchangeDashboardSettings(activeRepoIdentity)"),
  "the settings payload must report the bound repository's exchange client.json beside the advisor",
);

const { updateClaudeAdvisorModel, pushSettings } = internals;
assert.strictEqual(typeof updateClaudeAdvisorModel, "function");
assert.strictEqual(typeof pushSettings, "function");

(async () => {
  const GLOBAL = 1;
  vscodeStub.ConfigurationTarget = { Global: GLOBAL, Workspace: 2, WorkspaceFolder: 3 };
  const updates = [];
  vscodeStub.workspace = {
    getConfiguration(section) {
      assert.strictEqual(section, "aiworkhub");
      return {
        get: (key, fallback) => (key === "claudeAdvisorModel" ? configured : fallback),
        update: async (key, value, target) => {
          updates.push([key, value, target]);
          if (key === "claudeAdvisorModel") configured = value;
        },
      };
    },
  };
  const makeView = () => {
    const posted = [];
    return {
      posted,
      snapshotInFlight: null,
      bindClient() {},
      stillBoundTo: () => true,
      postMessage: (message) => posted.push(message),
    };
  };
  const client = { callTool: async () => ({ ok: true, revision: 3, features: { context_graph: true } }) };
  const advisorPayload = (view) => {
    const message = view.posted.find((posted) => posted.payload && posted.payload.claude_advisor);
    assert.ok(message, "the settings payload must be posted");
    return message.payload.claude_advisor;
  };
  const uninitialized = "claude_advisor_update_failed: repository_uninitialized";

  const dashboardSandbox = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-advisor-dashboard-"));
  try {
    const repo = path.join(dashboardSandbox, "repo");
    const identity = initializeRepo(repo);
    const settingFile = advisorFileOf(repo);
    const published = () => JSON.parse(fs.readFileSync(settingFile, "utf8"));
    bindActiveRepoIdentityForTest(identity);

    // pushSettings reports the bound repository's file, not the VS Code setting.
    fs.mkdirSync(path.dirname(settingFile), { recursive: true });
    fs.writeFileSync(settingFile, JSON.stringify(expected("sonnet")));
    configured = "opus";
    let view = makeView();
    await pushSettings(view, { client });
    const settingsMessage = view.posted.find((message) => message.payload && message.payload.features);
    assert.ok(settingsMessage, "pushSettings must post the settings payload");
    assert.deepStrictEqual(settingsMessage.payload.claude_advisor, { model: "sonnet", options: ["off", "opus", "sonnet"] });
    assert.strictEqual(settingsMessage.payload.revision, 3);
    // NF-2026-02935: the same payload carries the repository's own exchange block
    // beside the advisor -- never a token -- and reading it creates no file.
    assert.deepStrictEqual(settingsMessage.payload.exchange, {
      server_url: "",
      label: "",
      token_stored: false,
      repository_bound: true,
      shared: true,
      sync: null,
    });
    assert.ok(
      !fs.existsSync(path.join(repo, ".aiworkhub", "runtime", "exchange")),
      "reading the settings must not create an exchange directory",
    );

    // A valid choice writes the bound repository's file and republishes the
    // settings. configuration.update is never called -- at Global or any target.
    configured = "off";
    view = makeView();
    await updateClaudeAdvisorModel(view, "opus", { client });
    assert.deepStrictEqual(updates, [], "the dashboard must perform no configuration.update");
    assert.strictEqual(configured, "off", "the VS Code setting must stay untouched");
    assert.deepStrictEqual(published(), expected("opus"));
    assert.strictEqual(advisorPayload(view).model, "opus");
    assert.ok(view.posted.some((message) => (
      message.type === "notification" && message.message === "Claude advisor set to opus for this repository"
    )));
    assert.ok(!view.posted.some((message) => message.type === "error"), "a valid update must post no error");
    assert.ok(!fs.existsSync(path.join(repo, ".vscode")), "the dashboard must never write workspace settings");

    // Anything outside the enum is refused before the file is touched.
    const beforeInvalid = fs.readFileSync(settingFile, "utf8");
    const beforeInode = inodeOf(settingFile);
    for (const invalid of ["haiku", "", "OPUS", null, undefined, 1, ["opus"]]) {
      view = makeView();
      await updateClaudeAdvisorModel(view, invalid, { client });
      assert.deepStrictEqual(
        view.posted.map((message) => message.message),
        ["invalid_claude_advisor_update"],
        `invalid ${String(invalid)} must post invalid_claude_advisor_update only`,
      );
    }
    assert.strictEqual(fs.readFileSync(settingFile, "utf8"), beforeInvalid, "a rejected update leaves the file unchanged");
    assert.strictEqual(inodeOf(settingFile), beforeInode, "a rejected update must not rewrite the file");
    assert.deepStrictEqual(updates, []);

    // A failed write posts only a literal error code -- never the fs error,
    // whose message names absolute paths -- and leaves the target as it was: a
    // non-empty directory holds the setting file's place, so the rename cannot land.
    fs.rmSync(settingFile);
    fs.mkdirSync(path.join(settingFile, "occupied"), { recursive: true });
    view = makeView();
    await updateClaudeAdvisorModel(view, "sonnet", { client });
    const failure = view.posted.find((message) => message.type === "error");
    assert.ok(failure, "a failed write must post an error");
    assert.match(failure.message, /^claude_advisor_update_failed: (?:[A-Z][A-Z0-9_]{0,31}|write_failed)$/);
    assert.ok(!failure.message.includes(dashboardSandbox), "the error must not name the repository path");
    assert.strictEqual(advisorPayload(view).model, "off", "the dashboard then shows what the worker reads");
    assert.ok(!view.posted.some((message) => message.type === "notification"), "a failed write must not confirm");
    assert.ok(fs.statSync(settingFile).isDirectory(), "a failed write must leave the target untouched");
    assert.deepStrictEqual(
      fs.readdirSync(path.dirname(settingFile)).filter((name) => name.endsWith(".tmp")),
      [],
      "a failed write must not leave a temp file behind",
    );
    fs.rmSync(settingFile, { recursive: true });

    // B850: with no initialized repository bound the update is refused and
    // nothing is bootstrapped.
    const bare = path.join(dashboardSandbox, "bare");
    fs.mkdirSync(bare);
    bindActiveRepoIdentityForTest({ root: bare, repoId: "manifest-missing" });
    view = makeView();
    await updateClaudeAdvisorModel(view, "opus", { client });
    assert.ok(view.posted.some((message) => message.type === "error" && message.message === uninitialized));
    assert.strictEqual(advisorPayload(view).model, "off");
    // NF-2026-02935: the exchange block shares the B850 guard -- nothing to edit here.
    assert.strictEqual(
      view.posted.find((message) => message.payload && message.payload.exchange).payload.exchange.repository_bound,
      false,
      "an uninitialized repository has no exchange settings to edit",
    );
    assert.ok(!fs.existsSync(path.join(bare, ".aiworkhub")), "an uninitialized repository must not be written");
    bindActiveRepoIdentityForTest(null);
    view = makeView();
    await updateClaudeAdvisorModel(view, "opus", { client });
    assert.ok(view.posted.some((message) => message.type === "error" && message.message === uninitialized));
    assert.deepStrictEqual(updates, [], "no path may fall back to configuration.update");
  } finally {
    fs.rmSync(dashboardSandbox, { recursive: true, force: true });
  }

  console.log("AIWorkHub claude advisor setting checks passed");
})().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
