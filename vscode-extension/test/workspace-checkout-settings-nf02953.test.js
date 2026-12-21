"use strict";

// NF-2026-02953: the dashboard's "Workspace checkout" settings row. A repository's
// worker_checkout and validation_checkout live ONLY in its own
// <repo>/.aiworkhub/config/project.json -- never in VS Code settings.json or a
// system folder. Settings > Features shows two selects (Worker tree: repository
// default / sparse / full; Validation and review trees: full / sparse) and posts
// updateCheckoutSettings; extension.js writes only those two keys atomically,
// keeps every other key, and removes worker_checkout for "repository default".
// The behavioural checks load extension.js with a stubbed `vscode` module, as
// exchange-dashboard-settings-nf02935.test.js does, and run the row and the
// settings click handler of media/app.js against a minimal fake DOM.

const assert = require("assert");
const fs = require("fs");
const Module = require("module");
const os = require("os");
const path = require("path");
const test = require("node:test");

const extensionRoot = path.resolve(__dirname, "..");
const extensionPath = path.join(extensionRoot, "extension.js");
const ext = fs.readFileSync(extensionPath, "utf8");
const app = fs.readFileSync(path.join(extensionRoot, "media", "app.js"), "utf8");

const fakeVscode = {
  workspace: { workspaceFolders: [], getConfiguration: () => ({ get: (_key, fallback) => fallback }) },
  window: { showErrorMessage: () => {}, setStatusBarMessage: () => {}, showInputBox: async () => undefined },
  commands: { registerCommand: () => ({ dispose: () => {} }) },
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let internals;
try {
  delete require.cache[extensionPath];
  internals = require(extensionPath).__testInternals;
} finally {
  Module._load = originalLoad;
}
const {
  bindActiveRepoIdentityForTest,
  checkoutDashboardSettings,
  handleInboundMessage,
  pushSettings,
  updateCheckoutSettings,
  writeCheckoutConfig,
  CHECKOUT_CONFIG_PARTS,
} = internals;

const REPO_IDS = [`repo_${"0123456789abcdef".repeat(2)}`, `repo_${"fedcba9876543210".repeat(2)}`];
const DEFAULTS = Object.freeze({ worker_checkout: "", validation_checkout: "full", repository_bound: true, invalid_keys: [] });
const client = { callTool: async () => ({ ok: true, revision: 7, features: { context_graph: true } }) };

/** A repository initialized the way the dashboard's B850 guard requires: a
 * project manifest that names a real repo_id. */
function initializeRepo(root, repoId) {
  fs.mkdirSync(path.join(root, ".aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(root, ".aiworkhub", "project.json"), JSON.stringify({
    schema_id: "aiworkhub.project_manifest.v1",
    manifest_version: 1,
    layout_version: 1,
    repo_id: repoId,
    repo_name: "checkout",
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
  return { root, repoId };
}

async function withSandbox(body) {
  const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "nf02953-checkout-"));
  try {
    return await body(sandbox);
  } finally {
    bindActiveRepoIdentityForTest(null);
    fs.rmSync(sandbox, { recursive: true, force: true });
  }
}

const configFileOf = (root) => path.join(root, ...CHECKOUT_CONFIG_PARTS);
const readConfig = (root) => JSON.parse(fs.readFileSync(configFileOf(root), "utf8"));

function writeConfig(root, payload) {
  fs.mkdirSync(path.dirname(configFileOf(root)), { recursive: true });
  fs.writeFileSync(configFileOf(root), typeof payload === "string" ? payload : JSON.stringify(payload));
}

/** The names of every file under .aiworkhub/config, temp files included. */
const configDirListing = (root) => {
  const dir = path.dirname(configFileOf(root));
  return fs.existsSync(dir) ? fs.readdirSync(dir).sort() : [];
};

/** A dashboard view that keeps every message exactly as the webview receives it. */
function makeView() {
  const posted = [];
  return {
    posted,
    snapshotInFlight: null,
    bindClient() {},
    stillBoundTo: () => true,
    postMessage: (message) => posted.push(JSON.parse(JSON.stringify(message))),
  };
}

/** The workspace checkout block of the last settings payload `view` received. */
function checkoutOf(view) {
  const settings = view.posted.filter((message) => message.payload && message.payload.workspace_checkout);
  assert.ok(settings.length, "the settings payload must carry the workspace checkout block");
  return settings[settings.length - 1].payload.workspace_checkout;
}

const errorsOf = (view) => view.posted.filter((message) => message.type === "error").map((message) => message.message);

test("updateCheckoutSettings is registered in the inbound allowlist and routed", () => {
  const allowlist = ext.match(/const ALLOWED_INBOUND_MESSAGE_TYPES = new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(allowlist, "the inbound allowlist must be found");
  const handler = ext.match(/function handleInboundMessage\(view, message\) \{[\s\S]*?\n\}\n/);
  assert.ok(handler, "the inbound handler must be found");
  assert.ok(allowlist[1].includes('  "updateCheckoutSettings",\n'));
  assert.ok(handler[0].includes(
    '    case "updateCheckoutSettings":\n      updateCheckoutSettings(view, message.worker_checkout, message.validation_checkout);\n      break;',
  ));
  // Routed for real: an invalid update is refused before any file is touched.
  const view = makeView();
  handleInboundMessage(view, { type: "updateCheckoutSettings", worker_checkout: "everything", validation_checkout: "full" });
  assert.deepStrictEqual(view.posted, [{ type: "error", message: "invalid_checkout_settings_update" }]);
  handleInboundMessage(view, { type: "updateCheckoutSetting", worker_checkout: "", validation_checkout: "full" });
  assert.strictEqual(view.posted.length, 1, "an unregistered type must be dropped");
});

test("the settings payload carries the current worker_checkout and validation_checkout of the bound project.json", async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    // No project.json: the defaults, with the row editable.
    let view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(checkoutOf(view), DEFAULTS);
    // The values the Python readers see are the values shown.
    writeConfig(repo.root, { worker_checkout: "full", validation_checkout: "sparse", worker_materialize: ["a/**"] });
    view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(checkoutOf(view), { ...DEFAULTS, worker_checkout: "full", validation_checkout: "sparse" });
    // A value the Python reader refuses is shown as the default and named, never trusted.
    writeConfig(repo.root, { worker_checkout: "", validation_checkout: "huge" });
    assert.deepStrictEqual(checkoutDashboardSettings(repo), {
      ...DEFAULTS, invalid_keys: ["worker_checkout", "validation_checkout"],
    });
  });
});

test("Save writes only the two keys atomically, keeps every other key, and repository default removes worker_checkout", async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    // A repository with no project.json gets one holding the two chosen values.
    let view = makeView();
    await updateCheckoutSettings(view, "sparse", "full", { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.deepStrictEqual(readConfig(repo.root), { worker_checkout: "sparse", validation_checkout: "full" });
    assert.deepStrictEqual(checkoutOf(view), { ...DEFAULTS, worker_checkout: "sparse" });
    assert.ok(view.posted.some((message) => (
      message.type === "notification" && message.message === "Workspace checkout saved for this repository"
    )));
    assert.deepStrictEqual(configDirListing(repo.root), ["project.json"], "no temp file is left behind");

    // Every other key survives, in its place; nothing else is touched.
    writeConfig(repo.root, {
      schema: 3, worker_materialize: ["src/**"], worker_checkout: "sparse", nested: { keep: [1, 2] }, tail: null,
    });
    view = makeView();
    await updateCheckoutSettings(view, "full", "sparse", { client });
    assert.deepStrictEqual(readConfig(repo.root), {
      schema: 3, worker_materialize: ["src/**"], worker_checkout: "full", nested: { keep: [1, 2] }, tail: null,
      validation_checkout: "sparse",
    });
    assert.deepStrictEqual(Object.keys(readConfig(repo.root)).slice(0, 5), ["schema", "worker_materialize", "worker_checkout", "nested", "tail"]);

    // Repository default removes worker_checkout and nothing else.
    view = makeView();
    await updateCheckoutSettings(view, "", "full", { client });
    assert.deepStrictEqual(readConfig(repo.root), {
      schema: 3, worker_materialize: ["src/**"], nested: { keep: [1, 2] }, tail: null, validation_checkout: "full",
    });
    assert.deepStrictEqual(checkoutOf(view), DEFAULTS);

    // Equal content is not rewritten.
    const before = fs.readFileSync(configFileOf(repo.root), "utf8");
    const mtime = fs.statSync(configFileOf(repo.root)).mtimeMs;
    assert.strictEqual(writeCheckoutConfig(repo.root, { worker_checkout: "", validation_checkout: "full" }), "unchanged");
    assert.strictEqual(fs.readFileSync(configFileOf(repo.root), "utf8"), before);
    assert.strictEqual(fs.statSync(configFileOf(repo.root)).mtimeMs, mtime);
    assert.deepStrictEqual(configDirListing(repo.root), ["project.json"]);
  });
});

test("an invalid value is refused as invalid_checkout_settings_update and writes nothing", async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    // With no project.json: none is created.
    const view = makeView();
    for (const [worker, validation] of [
      ["huge", "full"], ["sparse", "huge"], ["sparse", ""], [" sparse", "full"], ["FULL", "full"],
      [null, "full"], ["full", null], [undefined, undefined], [["full"], "full"], [1, 2],
    ]) {
      await updateCheckoutSettings(view, worker, validation, { client });
    }
    assert.strictEqual(errorsOf(view).length, 10);
    assert.ok(errorsOf(view).every((message) => message === "invalid_checkout_settings_update"));
    assert.deepStrictEqual(configDirListing(repo.root), [], "a refused value creates no file");
    // With one: it is byte for byte what it was.
    writeConfig(repo.root, '{"worker_checkout": "full",   "other": 1}\n');
    const before = fs.readFileSync(configFileOf(repo.root), "utf8");
    await updateCheckoutSettings(view, "bogus", "full", { client });
    assert.strictEqual(fs.readFileSync(configFileOf(repo.root), "utf8"), before);
    assert.deepStrictEqual(configDirListing(repo.root), ["project.json"]);
    // The writer itself refuses the same values by name, before reading or writing.
    assert.strictEqual(writeCheckoutConfig(repo.root, { worker_checkout: "bogus" }), "invalid_worker_checkout");
    assert.strictEqual(writeCheckoutConfig(repo.root, { validation_checkout: "" }), "invalid_validation_checkout");
    assert.strictEqual(fs.readFileSync(configFileOf(repo.root), "utf8"), before);
  });
});

test("a malformed project.json is reported and never overwritten; an uninitialized repository has no row to edit", async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    for (const [content, cause] of [
      ["{ not json", "existing_invalid_json"],
      ["[1, 2]", "existing_not_an_object"],
      ["null", "existing_not_an_object"],
      [`{"pad": "${"x".repeat(70 * 1024)}"}`, "existing_too_large"],
    ]) {
      writeConfig(repo.root, content);
      assert.deepStrictEqual(checkoutDashboardSettings(repo), { ...DEFAULTS, file_error: cause });
      const view = makeView();
      await updateCheckoutSettings(view, "full", "sparse", { client });
      assert.deepStrictEqual(errorsOf(view), [`checkout_settings_update_failed: ${cause}`]);
      assert.strictEqual(fs.readFileSync(configFileOf(repo.root), "utf8"), content, "the malformed file is left as it is");
      assert.strictEqual(checkoutOf(view).file_error, cause);
      assert.deepStrictEqual(configDirListing(repo.root), ["project.json"]);
    }
    // project.json that is a directory is never replaced either.
    fs.rmSync(configFileOf(repo.root));
    fs.mkdirSync(configFileOf(repo.root));
    assert.strictEqual(checkoutDashboardSettings(repo).file_error, "existing_not_a_file");
    assert.strictEqual(writeCheckoutConfig(repo.root, { validation_checkout: "sparse" }), "existing_not_a_file");
    assert.ok(fs.statSync(configFileOf(repo.root)).isDirectory());

    // Nothing bound: no row to edit, nothing written.
    bindActiveRepoIdentityForTest(null);
    let view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(checkoutOf(view), { ...DEFAULTS, repository_bound: false });
    await updateCheckoutSettings(view, "full", "full", { client });
    assert.deepStrictEqual(errorsOf(view), ["checkout_settings_update_failed: repository_uninitialized"]);

    // A repository with no real repo_id in its manifest (B850): the same, and nothing is created.
    const bare = path.join(sandbox, "bare");
    fs.mkdirSync(path.join(bare, ".aiworkhub"), { recursive: true });
    bindActiveRepoIdentityForTest({ root: bare, repoId: "" });
    view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(checkoutOf(view), { ...DEFAULTS, repository_bound: false });
    await updateCheckoutSettings(view, "full", "full", { client });
    assert.deepStrictEqual(errorsOf(view), ["checkout_settings_update_failed: repository_uninitialized"]);
    assert.ok(!fs.existsSync(path.join(bare, ".aiworkhub", "config")), "an uninitialized repository is never bootstrapped");
    assert.strictEqual(writeCheckoutConfig(path.join(sandbox, "missing"), { validation_checkout: "full" }), "not_initialized");
  });
});

test("two repositories keep independent values", async () => {
  await withSandbox(async (sandbox) => {
    const first = initializeRepo(path.join(sandbox, "first"), REPO_IDS[0]);
    const second = initializeRepo(path.join(sandbox, "second"), REPO_IDS[1]);
    bindActiveRepoIdentityForTest(first);
    await updateCheckoutSettings(makeView(), "sparse", "sparse", { client });
    bindActiveRepoIdentityForTest(second);
    await updateCheckoutSettings(makeView(), "full", "full", { client });
    assert.deepStrictEqual(readConfig(first.root), { worker_checkout: "sparse", validation_checkout: "sparse" });
    assert.deepStrictEqual(readConfig(second.root), { worker_checkout: "full", validation_checkout: "full" });
    await updateCheckoutSettings(makeView(), "", "sparse", { client });
    assert.deepStrictEqual(readConfig(second.root), { validation_checkout: "sparse" });
    assert.deepStrictEqual(readConfig(first.root), { worker_checkout: "sparse", validation_checkout: "sparse" });
    assert.deepStrictEqual(checkoutDashboardSettings(first), { ...DEFAULTS, worker_checkout: "sparse", validation_checkout: "sparse" });
    assert.deepStrictEqual(checkoutDashboardSettings(second), { ...DEFAULTS, validation_checkout: "sparse" });
  });
});

test("the Workspace checkout row never uses VS Code configuration", () => {
  const start = ext.indexOf("async function updateCheckoutSettings(");
  const end = ext.indexOf("\n}\n", start);
  assert.ok(start > 0 && end > start, "updateCheckoutSettings must be found");
  assert.ok(!/configuration\.update|getConfiguration|secrets\./.test(ext.slice(start, end)));
  const core = ext.slice(ext.indexOf("function writeCheckoutConfig("), ext.indexOf("function checkoutDashboardSettings("));
  assert.ok(core.includes("atomicWriteJson(path.join(root, ...CHECKOUT_CONFIG_PARTS), payload)"));
  assert.ok(!/writeFileSync|os\.homedir|process\.env/.test(core), "the only writer is atomicWriteJson, under the repository");
});

// ── media/app.js: the Workspace checkout row of renderSettings and the settings
//    click handler, run against a minimal fake DOM. ──
const ROW_START = app.indexOf("  // NF-2026-02953: the workspace checkout is a per-repository setting too.");
const ROW_END = app.indexOf("  const modelPolicy = payload.model_policy", ROW_START);
const CLICK_START = app.indexOf('elements.settingsList.addEventListener("click", (event) => {');
const CLICK_END = app.indexOf("\n});\n", CLICK_START);

function fakeElement(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    value: "",
    type: "",
    disabled: false,
    dataset: {},
    attributes: {},
    children: [],
    setAttribute(name, value) {
      this.attributes[name] = String(value);
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    appendChild(node) {
      this.children.push(node);
      return node;
    },
  };
}

// The same contract as app.js's own createElement helper.
function fakeCreateElement(tag, className, text) {
  const element = fakeElement(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = String(text);
  return element;
}

/** Every element the row appends to the Features tab, depth first. */
function renderRow(workspaceCheckout) {
  assert.ok(ROW_START > 0 && ROW_END > ROW_START, "the Workspace checkout row must be found");
  const sections = { features: fakeElement("section") };
  new Function("payload", "sections", "createElement", "document", app.slice(ROW_START, ROW_END))(
    { workspace_checkout: workspaceCheckout },
    sections,
    fakeCreateElement,
    { createElement: fakeElement },
  );
  const all = [];
  const walk = (node) => {
    all.push(node);
    for (const child of node.children) walk(child);
  };
  for (const child of sections.features.children) walk(child);
  return all;
}

const byData = (elements, key) => elements.find((element) => element.dataset[key] === "true");

test("the Workspace checkout row renders two selects from the payload, never as markup", () => {
  assert.ok(app.indexOf('createElement("strong", "", "Exchange server")') < ROW_END, "the row follows the Exchange block");
  const block = app.slice(ROW_START, ROW_END);
  assert.ok(block.includes("sections.features.append(row);"));
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML/.test(block), "values are never parsed as markup");
  assert.deepStrictEqual(renderRow(undefined), [], "no row without the payload's workspace_checkout");

  const bound = renderRow({ ...DEFAULTS, worker_checkout: "full", validation_checkout: "sparse" });
  const worker = byData(bound, "checkoutWorker");
  const validation = byData(bound, "checkoutValidation");
  assert.ok(byData(bound, "checkoutSettings"), "the row carries data-checkout-settings");
  assert.strictEqual(worker.tag, "select");
  assert.strictEqual(validation.tag, "select");
  assert.deepStrictEqual(worker.children.map((option) => option.value), ["", "sparse", "full"]);
  assert.deepStrictEqual(validation.children.map((option) => option.value), ["full", "sparse"]);
  assert.strictEqual(worker.value, "full");
  assert.strictEqual(validation.value, "sparse");
  assert.ok(worker.children[0].textContent.includes("repository default"));
  for (const key of ["checkoutWorker", "checkoutValidation", "checkoutSave"]) {
    assert.strictEqual(byData(bound, key).disabled, false, `${key} is enabled for a bound repository`);
  }
  const texts = bound.map((element) => element.textContent);
  for (const text of ["Workspace checkout", "Save"]) assert.ok(texts.includes(text), `the row shows ${text}`);
  for (const element of bound) assert.ok(!("innerHTML" in element) && !("outerHTML" in element));

  const defaults = renderRow({ ...DEFAULTS });
  assert.strictEqual(byData(defaults, "checkoutWorker").value, "");
  assert.strictEqual(byData(defaults, "checkoutValidation").value, "full");

  const unbound = renderRow({ ...DEFAULTS, repository_bound: false });
  for (const key of ["checkoutWorker", "checkoutValidation", "checkoutSave"]) {
    assert.strictEqual(byData(unbound, key).disabled, true, `${key} is disabled with no repository bound`);
  }
  assert.ok(unbound.some((element) => element.textContent.startsWith("Initialize AIWorkHub in this repository")));

  const unreadable = renderRow({ ...DEFAULTS, file_error: "existing_invalid_json" });
  assert.strictEqual(byData(unreadable, "checkoutSave").disabled, true, "nothing is saved over an unreadable project.json");
  assert.ok(unreadable.some((element) => element.textContent.includes("(existing_invalid_json)")));
  const invalid = renderRow({ ...DEFAULTS, invalid_keys: ["worker_checkout"] });
  assert.strictEqual(byData(invalid, "checkoutSave").disabled, false, "an unsupported value is repaired by Save");
  assert.ok(invalid.some((element) => element.textContent.includes("worker_checkout")));
});

test("Save posts updateCheckoutSettings from its row's two selects, nothing else", () => {
  assert.ok(CLICK_START > 0 && CLICK_END > CLICK_START, "the settings click handler must be found");
  let handler = null;
  const posted = [];
  new Function("elements", "vscode", "state", "OPENCODE_FAMILY", app.slice(CLICK_START, CLICK_END + 4))(
    {
      settingsList: {
        addEventListener(type, listener) {
          assert.strictEqual(type, "click");
          handler = listener;
        },
        querySelectorAll: () => [],
      },
    },
    { postMessage: (message) => posted.push(message) },
    {},
    "opencode",
  );
  assert.strictEqual(typeof handler, "function");
  const targetMatching = (matches) => ({ closest: (selector) => matches[selector] || null });
  const selects = { "[data-checkout-worker]": { value: "" }, "[data-checkout-validation]": { value: "sparse" } };
  const row = { querySelector: (selector) => selects[selector] || null };
  const save = { disabled: false, closest: (selector) => (selector === "[data-checkout-settings]" ? row : null) };

  handler({ target: targetMatching({ "[data-checkout-save]": save }) });
  assert.deepStrictEqual(posted, [{ type: "updateCheckoutSettings", worker_checkout: "", validation_checkout: "sparse" }]);
  selects["[data-checkout-worker]"].value = "full";
  handler({ target: targetMatching({ "[data-checkout-save]": save }) });
  assert.deepStrictEqual(posted[1], { type: "updateCheckoutSettings", worker_checkout: "full", validation_checkout: "sparse" });
  save.disabled = true;
  handler({ target: targetMatching({ "[data-checkout-save]": save }) });
  assert.strictEqual(posted.length, 2, "a disabled Save posts nothing");
  handler({ target: targetMatching({}) });
  assert.strictEqual(posted.length, 2, "a click elsewhere posts nothing");
  assert.strictEqual((app.match(/type: "updateCheckoutSettings"/g) || []).length, 1);
});
