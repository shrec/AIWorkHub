"use strict";

// B850: static contract checks for the cross-repository dashboard authority
// fix. Opening/selecting a repository must never bootstrap it and must
// never read task data from a legacy path; an uninitialized repository must
// show an empty UNINITIALIZED dashboard with exactly one explicit
// "Initialize AIWorkHub" action bound to one bounded MCP tool. These checks
// read source text (the same pattern as extension-static.test.js) rather
// than loading the `vscode` module, so they run standalone under plain
// Node.

const assert = require("assert");
const fs = require("fs");
const path = require("path");

const extRoot = path.resolve(__dirname, "..");
const pySrcRoot = path.resolve(extRoot, "..", "src", "aiworkhub");

const readExt = (rel) => fs.readFileSync(path.join(extRoot, rel), "utf8");
const readPy = (rel) => fs.readFileSync(path.join(pySrcRoot, rel), "utf8");

const ext = require("./helpers/source-text").extensionSource();
const app = require("./helpers/source-text").appSource();

function assertAbsent(haystack, values, label) {
  const hits = values.filter((value) => haystack.includes(value));
  assert.deepStrictEqual(hits, [], `${label}: found forbidden pattern(s) ${hits.join(", ")}`);
}

function assertPresent(haystack, values, label) {
  const missing = values.filter((value) => !haystack.includes(value));
  assert.deepStrictEqual(missing, [], `${label}: missing required pattern(s) ${missing.join(", ")}`);
}

// ── 1. Activation / repository selection: no bootstrap, no filesystem write,
//      no directory-existence storage-ready heuristic. ─────────────────────
assertAbsent(
  ext,
  ["function bootstrapRepository", "bootstrapRepository(folder", "bootstrapRepository(match"],
  "activation_time_bootstrap forbidden pattern present",
);
const readRepositoryManifestInfoMatch = ext.match(
  /function readRepositoryManifestInfo\(root, label\) \{[\s\S]*?\r?\n\}\r?\n/,
);
assert.ok(readRepositoryManifestInfoMatch, "readRepositoryManifestInfo function body not found");
assert.ok(
  readRepositoryManifestInfoMatch[0].includes(".isDirectory()"),
  "readRepositoryManifestInfo must validate the repository manifest path as a directory",
);
// NF1278: private request-home validation is not repository storage readiness.
// Verify this exact security boundary before allowing its one directory check.
function assertNoDirectoryOnlyStorageReady(source) {
  const manifest = source.match(
    /function readRepositoryManifestInfo\(root, label\) \{[\s\S]*?\r?\n\}\r?\n/,
  );
  assert.ok(manifest, "readRepositoryManifestInfo function body not found");
  const journals = [...source.matchAll(
    /^function createVscodeLmActivityJournal\(request\) \{[\s\S]*?\r?\n\}\r?\n/gm,
  )];
  assert.strictEqual(journals.length, 1, "exact journal function boundary required");
  const journal = journals[0][0];
  const privateHomeGuard = 'if (!parent.isDirectory() || (process.platform !== "win32" && ((parent.mode & 0o077n) || ' +
    '(typeof process.getuid === "function" && parent.uid !== BigInt(process.getuid()))))) ' +
    'throw new Error("vscode_lm_activity_owner_invalid");';
  assert.ok(journal.replace(/\s+/g, " ").includes(privateHomeGuard),
    "journal exception requires rejecting non-directory, nonprivate or foreign-owned home");
  assert.strictEqual((journal.match(/\.isDirectory\(\)/g) || []).length, 1,
    "journal exception permits exactly one private-home directory check");
  assertAbsent(journal, ["storage_ready", "bootstrapRepository", "initializeStorage"],
    "journal exception must not initialize or determine repository readiness");
  // NF-2026-02841: the exchange client directory walk refuses any component that
  // is a link/junction or not a directory. That refusal is link safety, not
  // storage readiness, so this exact boundary may hold its one directory check.
  const exchanges = [...source.matchAll(
    /^function exchangeClientDir\(root, create, parts = EXCHANGE_DIR_PARTS\) \{[\s\S]*?\r?\n\}\r?\n/gm,
  )];
  assert.strictEqual(exchanges.length, 1, "exact exchange function boundary required");
  const exchange = exchanges[0][0];
  assert.strictEqual((exchange.match(/\.isDirectory\(\)/g) || []).length, 1,
    "exchange exception permits exactly one link-safety directory check");
  const exchangeDirectoryLine = exchange.match(/^.*\.isDirectory\(\).*$/m)[0];
  assert.ok(exchangeDirectoryLine.includes("found.info.isSymbolicLink()"),
    "exchange exception requires its directory check on the line rejecting a symbolic link");
  const exchangeLinkGuard = 'if (found.unreadable || found.info.isSymbolicLink() || !found.info.isDirectory()) { ' +
    'return { state: "unsafe" };';
  assert.ok(exchange.replace(/\s+/g, " ").includes(exchangeLinkGuard),
    "exchange exception requires the directory check to refuse the component as unsafe");
  assertAbsent(exchange, ["storage_ready", "bootstrapRepository", "initializeStorage"],
    "exchange exception must not initialize or determine repository readiness");
  assertAbsent(
    source.replace(manifest[0], "").replace(journal, "").replace(exchange, ""),
    [".isDirectory()"],
    "directory_only_storage_ready forbidden pattern present outside validated manifest/journal/exchange",
  );
}
assertNoDirectoryOnlyStorageReady(ext);

// In-memory mutants: never write altered production files or touch storage.
assert.throws(() => assertNoDirectoryOnlyStorageReady(
  ext + "\nfunction fakeReadiness(p) { return fs.statSync(p).isDirectory(); }\n",
), /directory_only_storage_ready/);
assert.throws(() => assertNoDirectoryOnlyStorageReady(ext.replace(
  "function getActiveRepositoryRoot(context) {",
  "function getActiveRepositoryRoot(context) { fs.statSync(context).isDirectory();",
)), /directory_only_storage_ready/);
assert.ok(ext.includes("function exchangeClientDir(root, create, parts = EXCHANGE_DIR_PARTS) {"),
  "mutation must modify the verified exchange boundary");
assert.throws(() => assertNoDirectoryOnlyStorageReady(ext.replace(
  "function exchangeClientDir(root, create, parts = EXCHANGE_DIR_PARTS) {",
  "function exchangeClientDir(root, create, parts = EXCHANGE_DIR_PARTS) { fs.statSync(root).isDirectory();",
)), /exchange exception permits exactly one/);
for (const [before, after] of [
  ["!parent.isDirectory() || ", ""],
  ["(parent.mode & 0o077n)", "false"],
  ["parent.uid !== BigInt(process.getuid())", "false"],
  ["function createVscodeLmActivityJournal(request)", "function renamedJournal(request)"],
  ["const parent = fs.lstatSync(home, { bigint: true });", "const parent = fs.lstatSync(home, { bigint: true }); parent.isDirectory();"],
]) {
  assert.ok(ext.includes(before), "mutation must modify the verified production boundary");
  assert.throws(() => assertNoDirectoryOnlyStorageReady(ext.replace(before, after)),
    /journal exception|exact journal function boundary/);
}
const journalForDuplicate = ext.match(
  /^function createVscodeLmActivityJournal\(request\) \{[\s\S]*?\r?\n\}\r?\n/m,
)[0];
assert.throws(() => assertNoDirectoryOnlyStorageReady(ext + "\n" + journalForDuplicate),
  /exact journal function boundary/);

// getActiveRepositoryRoot must remain the single resolution path used by
// activation, selectRepositoryCommand, and getMcpClient -- and it must never
// call a bootstrap/initialize routine itself.
const activeRepoFnMatch = ext.match(/function getActiveRepositoryRoot\(context\) \{[\s\S]*?\r?\n}\r?\n/);
assert.ok(activeRepoFnMatch, "getActiveRepositoryRoot function body not found");
assertAbsent(
  activeRepoFnMatch[0],
  ["bootstrapRepository(", "fs.mkdirSync", "fs.writeFileSync", "atomicWriteJson("],
  "getActiveRepositoryRoot must perform no filesystem write",
);

// ── 2. Exactly one bounded initialize MCP tool, wired to the fixed message
//      enum and never auto-invoked. ─────────────────────────────────────────
assertPresent(
  ext,
  [
    'const INITIALIZE_TOOL = "aiworkhub_dashboard_initialize"',
    '"initializeStorage"',
    "async function pushInitializeStorage(view)",
    "REAL_REPO_ID_RE",
    'case "initializeStorage":',
    "pushInitializeStorage(view)",
  ],
  "initialize MCP tool wiring",
);
const pushInitializeMatch = ext.match(/async function pushInitializeStorage\(view\) \{[\s\S]*?\r?\n}\r?\n/);
assert.ok(pushInitializeMatch, "pushInitializeStorage function body not found");
assertPresent(
  pushInitializeMatch[0],
  [
    "const initializedClient = getMcpClient()",
    "view.bindClient(initializedClient)",
    "client: initializationClient",
    "authoritative: true",
    "convergeBackgroundServices: false",
    "SOURCE_GRAPH_DAEMON_TOOLS.ensureStarted",
    "sourceGraphStart.daemon_started !== true",
    "flushSystemLogs()",
  ],
  "post-init Source Graph convergence",
);
assert.ok(
  pushInitializeMatch[0].indexOf("client: initializationClient")
    < pushInitializeMatch[0].indexOf("const initializedClient = getMcpClient()"),
  "post-init storage snapshot must render on the initializing child before Windows MCP process rebind",
);
// NF-2026-02935: initializing a repository writes no exchange client.json -- only
// the dashboard's Exchange server block and the token command write it -- and no
// exchange settings path initializes or bootstraps a repository: with nothing
// initialized bound it is refused as repository_uninitialized.
assertAbsent(
  pushInitializeMatch[0],
  ["runExchangeClientSync", "writeExchangeClientConfig", "setExchangeTokenCommand", "updateExchangeSettings"],
  "the initialize handler must not write exchange settings",
);
for (const signature of [
  "function writeExchangeClientConfig(root, updates, parts = EXCHANGE_DIR_PARTS) {",
  "function exchangeDashboardSettings(repoIdentity) {",
  "async function setExchangeTokenCommand() {",
  "async function updateExchangeSettings(view, serverUrl, label, shared, options = {}) {",
  "async function exchangeSetTokenFromDashboard(view, options = {}) {",
]) {
  const start = ext.indexOf(signature);
  assert.ok(start >= 0, `${signature} not found`);
  const body = ext.slice(start, ext.indexOf("\n}\n", start));
  assertAbsent(
    body,
    ["bootstrapRepository", "initializeStorage", "pushInitializeStorage", "INITIALIZE_TOOL", "storage_ready", "fs.mkdirSync"],
    `${signature} must never initialize or bootstrap a repository`,
  );
}
for (const signature of ["async function setExchangeTokenCommand() {", "async function updateExchangeSettings("]) {
  const start = ext.indexOf(signature);
  assert.ok(
    ext.slice(start, ext.indexOf("\n}\n", start)).includes("initializedRepositoryRoot(activeRepoIdentity)")
      && ext.slice(start, ext.indexOf("\n}\n", start)).includes('"repository_uninitialized"'),
    `${signature} must refuse an uninitialized repository through the B850 guard`,
  );
}
// The initialize tool must be excluded from the read-only contract list
// checked by pushRuntimeInfo (EXPECTED_DASHBOARD_TOOL_NAMES), i.e. it must
// not be one of the DASHBOARD_TOOLS values.
const dashboardToolsMatch = ext.match(/const DASHBOARD_TOOLS = Object\.freeze\(\{[\s\S]*?\}\);/);
assert.ok(dashboardToolsMatch, "DASHBOARD_TOOLS block not found");
assert.ok(
  !dashboardToolsMatch[0].includes("aiworkhub_dashboard_initialize"),
  "aiworkhub_dashboard_initialize must not be part of the read-only DASHBOARD_TOOLS contract",
);

// ── 3. The Webview HTML exposes exactly one Initialize AIWorkHub button. ───
const initButtonMatches = ext.match(/id="initialize-button"/g) || [];
assert.strictEqual(initButtonMatches.length, 1, "exactly one Initialize AIWorkHub button must be present");
assert.ok(ext.includes(">Initialize AIWorkHub<"), "Initialize AIWorkHub button label missing");

// ── 4. app.js: the storage gate renders from snapshot.storage (server-
//      verified authority), and the button posts the fixed message only. ──
assertPresent(
  app,
  [
    "function renderStorageState(snapshot)",
    "snapshot.storage",
    'vscode.postMessage({ type: "initializeStorage" });',
    "elements.initializeButton",
  ],
  "app.js storage-gate wiring",
);
const initializeMessageMatches = app.match(/vscode\.postMessage\(\{ type: "initializeStorage" \}\);/g) || [];
assert.strictEqual(initializeMessageMatches.length, 1, "the UI must contain exactly one initializeStorage post");

const storageStateMatch = app.match(
  /function renderStorageState\(snapshot\) \{[\s\S]*?\r?\n\}\r?\n\s*function renderSnapshot/,
);
assert.ok(storageStateMatch, "renderStorageState function body not found");
const storageStateSource = storageStateMatch[0].replace(/\r?\n\s*function renderSnapshot$/, "");

const initializeListenerMatch = app.match(
  /elements\.initializeButton\.addEventListener\("click", \(\) => \{[\s\S]*?\r?\n\}\);/,
);
assert.ok(initializeListenerMatch, "initializeStorage click handler not found");
const initializeListenerSource = initializeListenerMatch[0];

function createStorageHarness() {
  const elements = {
    uninitializedAlert: { hidden: null },
    uninitializedAlertHeading: { textContent: "" },
    uninitializedAlertMessage: { textContent: "" },
    initializeButton: { hidden: null, disabled: null, textContent: "" },
  };
  const connections = [];
  const render = new Function(
    "elements",
    "setConnection",
    `${storageStateSource}; return renderStorageState;`,
  )(elements, (...args) => connections.push(args));
  return { elements, connections, render: (storage) => render({ storage }) };
}

function createActionHarness(label) {
  let click = null;
  let scheduled = null;
  const messages = [];
  const button = {
    disabled: false,
    textContent: label,
    addEventListener(type, handler) {
      assert.strictEqual(type, "click");
      click = handler;
    },
  };
  new Function("elements", "vscode", "window", initializeListenerSource)(
    { initializeButton: button },
    { postMessage: (message) => messages.push(message) },
    { setTimeout: (handler, ms) => { scheduled = { handler, ms }; } },
  );
  return { button, click: () => click(), messages, scheduled: () => scheduled };
}

function exerciseStorageState(storage) {
  const harness = createStorageHarness();
  const ready = harness.render(storage);
  return { ready, elements: harness.elements, connections: harness.connections };
}

const readyStorage = exerciseStorageState({ ready: true, reason: "ready", not_initialized: false });
assert.strictEqual(readyStorage.ready, true);
assert.strictEqual(readyStorage.elements.uninitializedAlert.hidden, true);
assert.strictEqual(readyStorage.elements.initializeButton.hidden, true);
assert.strictEqual(readyStorage.elements.initializeButton.disabled, true);
assert.strictEqual(readyStorage.elements.uninitializedAlertMessage.textContent, "");

const manifestMissing = exerciseStorageState({
  ready: false,
  reason: "repository_manifest_missing",
  not_initialized: true,
});
assert.strictEqual(manifestMissing.ready, false);
assert.strictEqual(manifestMissing.elements.uninitializedAlertHeading.textContent, "AIWorkHub is not initialized for this repository");
assert.strictEqual(manifestMissing.elements.initializeButton.hidden, false);
assert.strictEqual(manifestMissing.elements.initializeButton.disabled, false);
assert.strictEqual(manifestMissing.elements.initializeButton.textContent, "Initialize AIWorkHub");
assert.match(manifestMissing.elements.uninitializedAlertMessage.textContent, /Initialize/);
assert.deepStrictEqual(manifestMissing.connections.at(-1), ["degraded", "Uninitialized"]);

const initializeAction = createActionHarness(manifestMissing.elements.initializeButton.textContent);
initializeAction.click();
assert.deepStrictEqual(initializeAction.messages, [{ type: "initializeStorage" }]);
assert.strictEqual(initializeAction.scheduled().ms, 4000);
initializeAction.scheduled().handler();
assert.strictEqual(initializeAction.button.textContent, "Initialize AIWorkHub");

const schemaIncomplete = exerciseStorageState({
  ready: false,
  reason: "canonical_schema_incomplete",
  not_initialized: false,
});
assert.strictEqual(schemaIncomplete.ready, false);
assert.strictEqual(schemaIncomplete.elements.uninitializedAlert.hidden, false);
assert.strictEqual(schemaIncomplete.elements.uninitializedAlertHeading.textContent, "AIWorkHub storage upgrade required");
assert.strictEqual(schemaIncomplete.elements.initializeButton.hidden, false);
assert.strictEqual(schemaIncomplete.elements.initializeButton.disabled, false);
assert.strictEqual(schemaIncomplete.elements.initializeButton.textContent, "Upgrade AIWorkHub storage");
assert.deepStrictEqual(schemaIncomplete.connections.at(-1), ["degraded", "Storage upgrade required"]);

const upgradeAction = createActionHarness(schemaIncomplete.elements.initializeButton.textContent);
upgradeAction.click();
assert.deepStrictEqual(upgradeAction.messages, [{ type: "initializeStorage" }]);
assert.strictEqual(upgradeAction.button.textContent, "Upgrading AIWorkHub storage");
upgradeAction.scheduled().handler();
assert.strictEqual(upgradeAction.button.textContent, "Upgrade AIWorkHub storage");
assert.strictEqual(upgradeAction.messages.length, 1);

for (const storage of [
  { ready: false, reason: "storage_permission_denied", not_initialized: false },
  { ready: false, reason: "malformed_flag", not_initialized: "true" },
  { ready: false, reason: "missing_flag" },
]) {
  const degraded = exerciseStorageState(storage);
  assert.strictEqual(degraded.ready, false);
  assert.strictEqual(degraded.elements.uninitializedAlert.hidden, false);
  assert.strictEqual(degraded.elements.uninitializedAlertHeading.textContent, "AIWorkHub storage is degraded");
  assert.strictEqual(degraded.elements.initializeButton.hidden, true);
  assert.strictEqual(degraded.elements.initializeButton.disabled, true);
  assert.ok(degraded.elements.uninitializedAlertMessage.textContent.includes(storage.reason));
  assert.ok(!degraded.elements.uninitializedAlertMessage.textContent.includes("Initialize"));
  assert.deepStrictEqual(degraded.connections.at(-1), ["degraded", `Storage degraded: ${storage.reason}`]);
}

const transition = createStorageHarness();
assert.strictEqual(transition.render({ ready: true, reason: "ready", not_initialized: false }), true);
assert.strictEqual(transition.render({ ready: false, reason: "canonical_schema_incomplete", not_initialized: false }), false);
assert.strictEqual(transition.elements.uninitializedAlertHeading.textContent, "AIWorkHub storage upgrade required");
assert.strictEqual(transition.elements.initializeButton.hidden, false);
assert.strictEqual(transition.elements.initializeButton.disabled, false);
assert.strictEqual(transition.elements.initializeButton.textContent, "Upgrade AIWorkHub storage");
assert.strictEqual(transition.render({ ready: false, reason: "repository_manifest_missing", not_initialized: true }), false);
assert.strictEqual(transition.elements.uninitializedAlertHeading.textContent, "AIWorkHub is not initialized for this repository");
assert.strictEqual(transition.elements.initializeButton.hidden, false);
assert.strictEqual(transition.elements.initializeButton.disabled, false);
assert.strictEqual(transition.elements.initializeButton.textContent, "Initialize AIWorkHub");
assert.strictEqual(transition.render({ ready: true, reason: "ready", not_initialized: false }), true);
assert.strictEqual(transition.elements.uninitializedAlert.hidden, true);
assert.strictEqual(transition.elements.uninitializedAlertHeading.textContent, "AIWorkHub storage is degraded");
assert.strictEqual(transition.elements.uninitializedAlertMessage.textContent, "");
assert.strictEqual(transition.elements.initializeButton.hidden, true);
assert.strictEqual(transition.elements.initializeButton.disabled, true);

runIdentityCacheChecks();

// ── 5. Python: dashboard.py's task list/detail/exact-counts/callback-health
//      surface (DashboardProvider + exact_status_counts + build_snapshot/
//      build_task_detail) must never import/execute AITools/taskdb.py or
//      AITools/taskctl.py, and must gate on verified storage authority.
//      (The pre-existing, separately scoped HTTP /api/archive and
//      /api/restore mutation routes are untouched by this task and are
//      intentionally excluded from this check.) ───────────────────────────
const dashboardPy = readPy("dashboard.py");
const providerClassMatch = dashboardPy.match(/class DashboardProvider:[\s\S]*?\r?\n\r?\ndef /);
assert.ok(providerClassMatch, "DashboardProvider class body not found");
const exactCountsFnMatch = dashboardPy.match(/def exact_status_counts\([\s\S]*?\r?\n\r?\n\r?\n/);
assert.ok(exactCountsFnMatch, "exact_status_counts function body not found");
assertAbsent(
  providerClassMatch[0] + exactCountsFnMatch[0],
  ["from AITools.taskdb import", "from AITools import taskdb", "import AITools.taskdb", "core.list_tasks(", "core.show_task(", "core.callback_outbox_status("],
  "dashboard.py's task list/detail/exact-counts/callback-health surface must never use AITools/taskdb.py or AITools/taskctl.py",
);
assertPresent(
  dashboardPy,
  [
    "task_store.list_tasks(",
    "task_store.get_task(",
    "task_store.exact_status_counts(",
    "task_store.callback_bridge_health(",
    "get_storage_readiness",
    '"storage": storage_state',
  ],
  "dashboard.py canonical task_store wiring",
);

// ── 6. Python: dashboard_mcp_app.py exposes exactly the bounded initialize
//      tool alongside the three read-only tools. ───────────────────────────
const dashboardMcpAppPy = readPy("dashboard_mcp_app.py");
assertPresent(
  dashboardMcpAppPy,
  [
    'INITIALIZE_TOOL_NAME = "aiworkhub_dashboard_initialize"',
    "def initialize_view(",
    "repository_bootstrap.initialize_repository_full(",
    "storage_observability.invalidate(root)",
  ],
  "dashboard_mcp_app.py initialize tool wiring",
);

// ── 7. Python: task_store.py owns its own schema and never imports the
//      repository's own AITools tooling -- it is portable to any repo. ────
const taskStorePy = readPy("task_store.py");
assertAbsent(
  taskStorePy,
  ["import AITools", "from AITools"],
  "task_store.py must be self-contained (no AITools dependency)",
);
assertPresent(
  taskStorePy,
  [
    "def storage_readiness(",
    "def initialize_repository(",
    "Directory existence alone is never sufficient",
    "legacy files are never deleted",
  ],
  "task_store.py canonical authority + fail-closed init",
);

// ── 8. NF-2026-02963: the 400 ms poll must not re-read the manifest or call
//      realpath while the manifest and the workspace folders are unchanged.
//      Declared here, invoked before section 5 so it also runs where the
//      Python sources are not checked out. ───────────────────────────────────
function runIdentityCacheChecks() {
  const Module = require("module");
  const os = require("os");
  const extensionPath = path.join(extRoot, "extension.js");
  const repoRoot = fs.mkdtempSync(path.join(os.tmpdir(), "aiwh-identity-cache-"));
  const otherRoot = fs.mkdtempSync(path.join(os.tmpdir(), "aiwh-identity-other-"));
  const manifestFile = path.join(repoRoot, ".aiworkhub", "project.json");
  const folderFor = (root) => ({
    name: path.basename(root),
    uri: { fsPath: root, toString: () => `file://${root}` },
  });
  const fakeVscode = {
    workspace: {
      workspaceFolders: [folderFor(repoRoot)],
      getConfiguration: () => ({ get: () => "", inspect: () => ({}), update: async () => {} }),
    },
    window: {
      createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }),
      setStatusBarMessage: () => {},
      showErrorMessage: () => {},
      showInformationMessage: () => {},
      registerWebviewPanelSerializer: () => ({ dispose: () => {} }),
      registerWebviewViewProvider: () => ({ dispose: () => {} }),
      createWebviewPanel: () => null,
    },
    commands: { registerCommand: () => ({ dispose: () => {} }) },
    Uri: { joinPath: (...parts) => ({ fsPath: parts.map((p) => p.fsPath || p).join("/") }) },
    ViewColumn: { Active: 1 },
    ConfigurationTarget: { Global: 1 },
  };
  const writeManifest = (repoId, repoName) => {
    fs.mkdirSync(path.dirname(manifestFile), { recursive: true });
    fs.writeFileSync(manifestFile, JSON.stringify({
      schema_id: "aiworkhub.project_manifest.v1",
      manifest_version: 1,
      layout_version: 1,
      repo_id: repoId,
      repo_name: repoName,
      layout: {
        runtime: { path: "runtime", durable: false, ignored: true },
        durable: {
          tasking: "tasking", source_graph: "source_graph", sessions: "sessions",
          memory: "memory", kb: "kb", config: "config",
        },
      },
    }));
  };
  const originalLoad = Module._load;
  delete require.cache[extensionPath];
  Module._load = function patchedLoad(request, parent, isMain) {
    if (request === "vscode") return fakeVscode;
    return originalLoad.call(this, request, parent, isMain);
  };
  let internals;
  try {
    internals = require(extensionPath).__testInternals;
  } finally {
    Module._load = originalLoad;
  }
  const context = { workspaceState: { update: () => {}, get: () => undefined } };
  const counts = { lstat: 0, read: 0, open: 0, realpath: 0 };
  const reset = () => { for (const key of Object.keys(counts)) counts[key] = 0; };
  const original = {
    lstat: fs.lstatSync,
    read: fs.readFileSync,
    open: fs.openSync,
    realpath: fs.realpathSync,
  };
  const nativeRealpath = original.realpath.native;
  const countingRealpath = (target, options) => {
    counts.realpath += 1;
    return original.realpath(target, options);
  };
  // An AppContainer sandbox may deny realpath.native; a stand-in that falls
  // back to the raw path keeps the call count meaningful there.
  countingRealpath.native = (target, options) => {
    counts.realpath += 1;
    try {
      return nativeRealpath(target, options);
    } catch (_err) {
      return target;
    }
  };
  const install = () => {
    fs.lstatSync = (...args) => { counts.lstat += 1; return original.lstat.apply(fs, args); };
    fs.readFileSync = (...args) => { counts.read += 1; return original.read.apply(fs, args); };
    fs.openSync = (...args) => { counts.open += 1; return original.open.apply(fs, args); };
    fs.realpathSync = countingRealpath;
  };
  const uninstall = () => {
    fs.lstatSync = original.lstat;
    fs.readFileSync = original.read;
    fs.openSync = original.open;
    fs.realpathSync = original.realpath;
  };
  const poll = () => {
    install();
    try {
      return internals.getActiveRepositoryRoot(context);
    } finally {
      uninstall();
    }
  };
  const idA = "repo_" + "a".repeat(32);
  const idB = "repo_" + "b".repeat(32);
  try {
    writeManifest(idA, "identity-a");
    reset();
    const first = poll();
    assert.strictEqual(first.repoId, idA, "first poll must resolve the manifest identity");
    assert.strictEqual(first.storageStatus, "pending_verification");
    assert.ok(counts.read >= 1 && counts.realpath >= 1, "first poll must read the manifest and resolve realpath");

    reset();
    for (let index = 0; index < 5; index += 1) {
      const again = poll();
      assert.deepStrictEqual(
        { repoId: again.repoId, repoName: again.repoName, root: again.root, storageReady: again.storageReady },
        { repoId: idA, repoName: "identity-a", root: first.root, storageReady: false },
      );
    }
    assert.strictEqual(counts.read, 0, "unchanged manifest: no manifest read after the first poll");
    assert.strictEqual(counts.open, 0, "unchanged manifest: no manifest open after the first poll");
    assert.strictEqual(counts.realpath, 0, "unchanged manifest: no realpath call after the first poll");
    assert.ok(counts.lstat <= 5, `unchanged manifest: at most one stat per poll, saw ${counts.lstat}`);

    // A caller mutating the returned identity must not poison the cache.
    const mutated = poll();
    mutated.repoId = "tampered";
    assert.strictEqual(poll().repoId, idA);

    // Manifest change (size differs) invalidates on the next poll.
    writeManifest(idB, "identity-b-longer-name");
    reset();
    const changed = poll();
    assert.strictEqual(changed.repoId, idB, "changed manifest must be re-read on the next poll");
    assert.ok(counts.read >= 1, "changed manifest must be read again");

    // Workspace folder change invalidates: an uninitialized folder yields the
    // uninitialized identity, never a fallback to the previous repository.
    fakeVscode.workspace.workspaceFolders = [folderFor(otherRoot)];
    for (let index = 0; index < 2; index += 1) {
      const uninitialized = poll();
      assert.strictEqual(uninitialized.repoId, "manifest-missing");
      assert.strictEqual(uninitialized.storageStatus, "uninitialized");
      assert.strictEqual(uninitialized.storageReady, false);
    }
    fakeVscode.workspace.workspaceFolders = [folderFor(repoRoot)];
    assert.strictEqual(poll().repoId, idB);

    // An explicit invalidation (workspace-folder event) drops the realpath cache.
    reset();
    internals.invalidateRepositoryIdentityCaches();
    assert.strictEqual(poll().repoId, idB);
    assert.ok(counts.realpath >= 1 && counts.read >= 1, "invalidation must force a fresh resolution");

    // A cached realpath expires after the TTL, so a retargeted link folder is
    // resolved again without any workspace-folder event.
    const realNow = Date.now;
    try {
      Date.now = () => realNow() + 60000;
      reset();
      assert.strictEqual(poll().repoId, idB);
      assert.ok(counts.realpath >= 1, "an expired realpath entry must be resolved again");
    } finally {
      Date.now = realNow;
    }

    // A removed manifest is an error state: reported at once and never cached.
    fs.rmSync(manifestFile);
    for (let index = 0; index < 2; index += 1) {
      assert.strictEqual(poll().repoId, "manifest-missing");
    }
  } finally {
    uninstall();
    fs.rmSync(repoRoot, { recursive: true, force: true });
    fs.rmSync(otherRoot, { recursive: true, force: true });
  }
  assertPresent(ext, ["manifestStatSignature", "activeRootRealpathCache", "manifestIdentityCache"],
    "repository identity cache wiring");
}

console.log("AIWorkHub explicit-init / no-legacy-fallback contract checks passed");

module.exports = { assertNoDirectoryOnlyStorageReady };
