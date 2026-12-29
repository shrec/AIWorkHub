"use strict";

// NF-2026-02935: a repository's Exchange url, label and token live ONLY in its own
// git-ignored <repo>/.aiworkhub/runtime/exchange/client.json = {url, label, token,
// hub_id} -- the file src/aiworkhub/exchange_client.py reads -- never in VS Code
// settings.json or SecretStorage. The dashboard's Settings > Features "Exchange
// server" block edits the bound repository's url and label (inbound
// updateExchangeSettings) and runs the masked token command (inbound
// exchangeSetToken); the webview only ever learns whether a token is stored.
// Static checks read source text; the behavioural checks load extension.js with a
// stubbed `vscode` module, as claude-advisor-setting.test.js does, and run the
// Exchange block and the settings click handler of media/app.js against a
// minimal fake DOM.

const assert = require("assert");
const fs = require("fs");
const Module = require("module");
const os = require("os");
const path = require("path");
const test = require("node:test");

const extensionRoot = path.resolve(__dirname, "..");
const extensionPath = path.join(extensionRoot, "extension.js");
const ext = require("./helpers/source-text").extensionSource();
const app = require("./helpers/source-text").appSource();
const pkg = JSON.parse(fs.readFileSync(path.join(extensionRoot, "package.json"), "utf8"));

// What the stubbed VS Code window saw: error and status-bar messages, input
// prompts, and every configuration key anything read.
const seen = { errors: [], statuses: [], prompts: [], configurationKeys: [] };
let inputAnswer;
const fakeVscode = {
  workspace: {
    workspaceFolders: [],
    getConfiguration: () => ({
      get: (key, fallback) => {
        seen.configurationKeys.push(String(key));
        return fallback;
      },
    }),
  },
  window: {
    showErrorMessage: (message) => {
      seen.errors.push(String(message));
    },
    setStatusBarMessage: (message) => {
      seen.statuses.push(String(message));
    },
    showInputBox: async (options) => {
      seen.prompts.push(options);
      return inputAnswer;
    },
  },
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
  exchangeDashboardSettings,
  exchangeLabelValid,
  exchangeSetTokenFromDashboard,
  handleInboundMessage,
  initializedRepositoryRoot,
  joinSharedExchange,
  pushSettings,
  restrictExchangeFileAcl,
  setExchangeTokenCommand,
  updateExchangeSettings,
  EXCHANGE_DIR_PARTS,
  EXCHANGE_MACHINE_DIR_PARTS,
  EXCHANGE_CLIENT_FILE_NAME,
} = internals;

// This computer's file lives under os.homedir() (USERPROFILE on Windows, HOME elsewhere,
// read at call time): point both at a folder of this file's own for the whole file and
// restore them when the process ends, so no test here reads or writes the real home.
const HOME_SANDBOX = fs.mkdtempSync(path.join(os.tmpdir(), "nf02935-home-"));
const REAL_HOME = { HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE };
process.env.HOME = HOME_SANDBOX;
process.env.USERPROFILE = HOME_SANDBOX;
process.on("exit", () => {
  for (const [key, value] of Object.entries(REAL_HOME)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  fs.rmSync(HOME_SANDBOX, { recursive: true, force: true });
});

const SERVER_URL = "http://exchange-host:9";
const OTHER_URL = "https://other-exchange:8443/hub";
const TOKEN = `nf02935-${"b2".repeat(16)}`;
const OTHER_TOKEN = `nf02935-${"c3".repeat(16)}`;
const HUB_ID = "0123456789abcdef";
const REPO_IDS = [`repo_${"0123456789abcdef".repeat(2)}`, `repo_${"fedcba9876543210".repeat(2)}`];
const POSIX = process.platform !== "win32";
const UNBOUND = Object.freeze({ server_url: "", label: "", token_stored: false, repository_bound: false, shared: false, sync: null });
const client = { callTool: async () => ({ ok: true, revision: 7, features: { context_graph: true } }) };

// The AppContainer validation lane refuses two things the writer needs, each measured
// once below on a fresh temp directory (exchange-settings-nf02841.test.js measures the
// same lane): a real path may not resolve (realpath fails EPERM), so the containment
// check answers unsafe_path; and a new file cannot be opened for WRITE_DAC, so icacls
// exits 5 and a write fails closed with acl_failed:icacls_exit_5. Only those exact
// causes skip the tests they block; any other outcome -- success, another cause,
// POSIX, an exception -- runs them.
function probeLaneCauses() {
  const none = { realpath: null, acl: null };
  if (POSIX) return none;
  let dir = "";
  try {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), "nf02935-lane-probe-"));
    let realpath = null;
    try {
      fs.realpathSync(dir);
    } catch (err) {
      realpath = (err && err.code) || null;
    }
    const probe = path.join(dir, "probe.json");
    fs.closeSync(fs.openSync(probe, "wx", 0o600));
    return { realpath, acl: restrictExchangeFileAcl(probe) };
  } catch (_err) {
    return none; // an unknown outcome never skips
  } finally {
    if (dir) {
      try {
        fs.rmSync(dir, { recursive: true, force: true });
      } catch (_cleanupErr) {
        // Best-effort cleanup of the probe's temp directory.
      }
    }
  }
}
const LANE_CAUSES = probeLaneCauses();
const LANE_SKIP = LANE_CAUSES.realpath === "EPERM"
  && "NF-2026-02935: the AppContainer validation lane resolves no real path (EPERM), so the "
    + "containment check refuses the exchange directory with unsafe_path; host/CI run this test";
// A win32 write meets the containment check first, then the ACL step.
const WRITE_LANE_SKIP = LANE_SKIP || (LANE_CAUSES.acl === "icacls_exit_5"
  && "NF-2026-02935: the AppContainer validation lane denies WRITE_DAC on a new file "
    + "(icacls_exit_5), so the write fails closed; host/CI run this test");

/** A repository initialized the way the dashboard's B850 guard requires: a
 * project manifest that names a real repo_id. */
function initializeRepo(root, repoId) {
  fs.mkdirSync(path.join(root, ".aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(root, ".aiworkhub", "project.json"), JSON.stringify({
    schema_id: "aiworkhub.project_manifest.v1",
    manifest_version: 1,
    layout_version: 1,
    repo_id: repoId,
    repo_name: "exchange",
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

// Each test starts and ends with no machine file of its own under HOME_SANDBOX.
const resetMachineFolder = () => fs.rmSync(path.join(HOME_SANDBOX, ".aiworkhub"), { recursive: true, force: true });

async function withSandbox(body) {
  resetMachineFolder();
  const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "nf02935-exchange-"));
  try {
    return await body(sandbox);
  } finally {
    bindActiveRepoIdentityForTest(null);
    inputAnswer = undefined;
    resetMachineFolder();
    fs.rmSync(sandbox, { recursive: true, force: true });
  }
}

const clientFileOf = (root) => path.join(root, ...EXCHANGE_DIR_PARTS, EXCHANGE_CLIENT_FILE_NAME);
const readClient = (root) => JSON.parse(fs.readFileSync(clientFileOf(root), "utf8"));

function writeClient(root, payload) {
  fs.mkdirSync(path.dirname(clientFileOf(root)), { recursive: true });
  fs.writeFileSync(clientFileOf(root), typeof payload === "string" ? payload : JSON.stringify(payload));
}

// This computer's client.json, <home>/.aiworkhub/exchange/client.json.
const machineFile = () => path.join(HOME_SANDBOX, ...EXCHANGE_MACHINE_DIR_PARTS, EXCHANGE_CLIENT_FILE_NAME);
const readMachine = () => JSON.parse(fs.readFileSync(machineFile(), "utf8"));

function writeMachine(payload) {
  fs.mkdirSync(path.dirname(machineFile()), { recursive: true });
  fs.writeFileSync(machineFile(), typeof payload === "string" ? payload : JSON.stringify(payload));
}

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

/** The exchange block of the last settings payload `view` received. */
function exchangeOf(view) {
  const settings = view.posted.filter((message) => message.payload && message.payload.exchange);
  assert.ok(settings.length, "the settings payload must carry the exchange block");
  return settings[settings.length - 1].payload.exchange;
}

const errorsOf = (view) => view.posted.filter((message) => message.type === "error").map((message) => message.message);

test("the Exchange lives only in the repository's client.json: no configuration key, SecretStorage or settings sync", () => {
  const properties = pkg.contributes.configuration.properties;
  assert.deepStrictEqual(Object.keys(properties).filter((key) => key.startsWith("aiworkhub.exchange")), []);
  assert.ok(
    pkg.contributes.commands.some((command) => (
      command.command === "aiworkhub.exchangeSetToken" && command.title === "AIWorkHub: Set Exchange Server API Key"
    )),
    "the API key command stays contributed under its user-visible name",
  );
  assert.ok(
    ext.includes("vscode.commands.registerCommand(`${EXT_ID}.exchangeSetToken`, () => setExchangeTokenCommand())"),
    "the token command stays registered and needs no extension context",
  );
  for (const gone of [
    "syncExchangeClientConfigs",
    "runExchangeClientSync",
    "exchangeWorkspaceFoldersChanged",
    "exchangeSyncLogLines",
    "exchangeSettingText",
    "EXCHANGE_TOKEN_SECRET_KEY",
    "context.secrets",
    "secrets.store(",
    "secrets.get(",
    "secrets.delete(",
    "secrets.onDidChange",
    "onDidChangeWorkspaceFolders",
    "affectsConfiguration(`${EXT_ID}.exchange`)",
    "exchange.serverUrl",
    "exchange.label",
  ]) {
    assert.ok(!ext.includes(gone), `extension.js must not contain ${gone}`);
  }
  for (const gone of ["syncExchangeClientConfigs", "exchangeWorkspaceFoldersChanged", "exchangeSyncLogLines", "EXCHANGE_TOKEN_SECRET_KEY"]) {
    assert.strictEqual(internals[gone], undefined, `${gone} must not be exported`);
  }
});

test("updateExchangeSettings and exchangeSetToken are registered in the inbound allowlist and routed", () => {
  const allowlist = ext.match(/const ALLOWED_INBOUND_MESSAGE_TYPES = new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(allowlist, "the inbound allowlist must be found");
  const handler = ext.match(/function handleInboundMessage\(view, message\) \{[\s\S]*?\n\}\n/);
  assert.ok(handler, "the inbound handler must be found");
  for (const [type, route] of [
    ["updateExchangeSettings", "updateExchangeSettings(view, message.server_url, message.label, message.shared);"],
    ["exchangeSetToken", "exchangeSetTokenFromDashboard(view);"],
  ]) {
    assert.ok(allowlist[1].includes(`  "${type}",\n`), `${type} must be registered`);
    assert.ok(handler[0].includes(`    case "${type}":\n      ${route}\n      break;`), `${type} must be routed`);
  }
  for (const name of ["updateExchangeSettings", "exchangeSetTokenFromDashboard", "exchangeDashboardSettings"]) {
    assert.strictEqual(typeof internals[name], "function", `${name} must be exported for tests`);
  }
  // Routed for real: an invalid update reaches updateExchangeSettings and is refused
  // before any file or dashboard client is touched; an unregistered type is dropped.
  const view = makeView();
  handleInboundMessage(view, { type: "updateExchangeSettings", server_url: "ftp://exchange-host", label: "" });
  assert.deepStrictEqual(view.posted, [{ type: "error", message: "invalid_exchange_settings_update" }]);
  handleInboundMessage(view, { type: "updateExchangeSetting", server_url: SERVER_URL, label: "" });
  assert.strictEqual(view.posted.length, 1, "an unregistered type must be dropped");
});

test("the label rule: at most 64 characters, none of them a control character", () => {
  for (const label of ["", "lab hub", "x".repeat(64), "\u00e9".repeat(64), "\u{1F6F0}".repeat(64), "hub/\u03b1-\u03b2"]) {
    assert.strictEqual(exchangeLabelValid(label), true, JSON.stringify(label));
  }
  for (const label of [
    "x".repeat(65), "\u{1F6F0}".repeat(65), "lab\nhub", "lab\u0000", "lab\u0007", "lab\u007f", "lab\u0085", "\t",
    null, undefined, 64, ["lab"],
  ]) {
    assert.strictEqual(exchangeLabelValid(label), false, JSON.stringify(label));
  }
  // The Python client's own bound is looser, so every label written here is one it reads.
  const pythonClient = fs.readFileSync(path.resolve(extensionRoot, "..", "src", "aiworkhub", "exchange_client.py"), "utf8");
  const pythonLimit = Number((/^MAX_LABEL_CHARS = (\d+)$/m.exec(pythonClient) || [])[1]);
  assert.ok(pythonLimit >= 64, `exchange_client.MAX_LABEL_CHARS is ${pythonLimit}`);
});

test("updateExchangeSettings unticked writes the bound repository's own url and label, keeping the token, hub_id and every other key", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    // A repository with no client.json: nothing to store while ticked creates nothing ...
    let view = makeView();
    await updateExchangeSettings(view, "", "", true, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.ok(!fs.existsSync(path.join(repo.root, ".aiworkhub", "runtime")), "an empty ticked Save creates no file");
    // ... but an explicit untick is written, so the repository stays off.
    view = makeView();
    await updateExchangeSettings(view, "", "", false, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.deepStrictEqual(readClient(repo.root), { shared: false, url: "", label: "" });
    fs.rmSync(path.join(repo.root, ".aiworkhub", "runtime"), { recursive: true });
    // ... and a url creates client.json, owner-only, with the flag, url and label alone.
    view = makeView();
    await updateExchangeSettings(view, `  ${SERVER_URL}  `, " lab hub ", false, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.deepStrictEqual(readClient(repo.root), { shared: false, url: SERVER_URL, label: "lab hub" });
    if (POSIX) assert.strictEqual(fs.statSync(clientFileOf(repo.root)).mode & 0o777, 0o600);
    assert.deepStrictEqual(exchangeOf(view), { server_url: SERVER_URL, label: "lab hub", token_stored: false, repository_bound: true, shared: false, sync: null });
    assert.ok(view.posted.some((message) => (
      message.type === "notification" && message.message === "Exchange server saved for this repository"
    )));
    assert.ok(!fs.existsSync(path.join(HOME_SANDBOX, ".aiworkhub")), "an unticked Save never creates this computer's file");

    // The Python client's hub_id, the stored token and any other key survive a write.
    writeClient(repo.root, { url: SERVER_URL, label: "lab hub", token: TOKEN, hub_id: HUB_ID, note: 1 });
    view = makeView();
    await updateExchangeSettings(view, OTHER_URL, "", false, { client });
    assert.deepStrictEqual(readClient(repo.root), { url: OTHER_URL, label: "", token: TOKEN, hub_id: HUB_ID, note: 1, shared: false });
    assert.deepStrictEqual(exchangeOf(view), { server_url: OTHER_URL, label: "", token_stored: true, repository_bound: true, shared: false, sync: null });
    // An empty url turns the exchange off and leaves the stored token alone.
    view = makeView();
    await updateExchangeSettings(view, "", "lab", false, { client });
    assert.deepStrictEqual(readClient(repo.root), { url: "", label: "lab", token: TOKEN, hub_id: HUB_ID, note: 1, shared: false });
    assert.ok(view.posted.some((message) => (
      message.type === "notification" && message.message === "Exchange turned off for this repository"
    )));
    // Saving the same values again rewrites nothing.
    const before = fs.readFileSync(clientFileOf(repo.root), "utf8");
    const inode = fs.statSync(clientFileOf(repo.root), { bigint: true }).ino;
    view = makeView();
    await updateExchangeSettings(view, "", "lab", false, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.strictEqual(fs.readFileSync(clientFileOf(repo.root), "utf8"), before);
    assert.strictEqual(fs.statSync(clientFileOf(repo.root), { bigint: true }).ino, inode, "an unchanged Save must not rewrite the file");
    assert.deepStrictEqual(fs.readdirSync(path.dirname(clientFileOf(repo.root))), ["client.json"], "no temp file is left");
  });
});

test("two repositories keep independent exchange settings", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const first = initializeRepo(path.join(sandbox, "first"), REPO_IDS[0]);
    const second = initializeRepo(path.join(sandbox, "second"), REPO_IDS[1]);
    writeClient(first.root, { hub_id: HUB_ID });
    bindActiveRepoIdentityForTest(first);
    await updateExchangeSettings(makeView(), SERVER_URL, "first hub", false, { client });
    bindActiveRepoIdentityForTest(second);
    await updateExchangeSettings(makeView(), OTHER_URL, "second hub", false, { client });
    inputAnswer = TOKEN;
    assert.strictEqual(await setExchangeTokenCommand(), "stored");
    assert.deepStrictEqual(readClient(first.root), { hub_id: HUB_ID, shared: false, url: SERVER_URL, label: "first hub" });
    assert.deepStrictEqual(readClient(second.root), { shared: false, url: OTHER_URL, label: "second hub", token: TOKEN });
    // Each window's dashboard shows its own repository's file.
    for (const [repo, expected] of [
      [first, { server_url: SERVER_URL, label: "first hub", token_stored: false, repository_bound: true, shared: false, sync: null }],
      [second, { server_url: OTHER_URL, label: "second hub", token_stored: true, repository_bound: true, shared: false, sync: null }],
    ]) {
      bindActiveRepoIdentityForTest(repo);
      const view = makeView();
      await pushSettings(view, { client });
      assert.deepStrictEqual(exchangeOf(view), expected);
    }
  });
});

test("an invalid update is refused as invalid_exchange_settings_update and writes nothing", async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    const original = JSON.stringify({ url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
    writeClient(repo.root, original);
    for (const [serverUrl, label] of [
      ["ftp://exchange-host", ""],
      [`${SERVER_URL}/?query`, ""],
      [`${SERVER_URL}#fragment`, ""],
      ["http://user@exchange-host", ""],
      ["http://exchange-host:65536", ""],
      ["exchange-host:9", ""],
      ["http://exchange host", ""],
      [SERVER_URL, "x".repeat(65)],
      [SERVER_URL, "lab\nhub"],
      [SERVER_URL, "lab\u0007hub"],
      [SERVER_URL, "lab\u0085hub"],
      [undefined, ""],
      [null, ""],
      [9, ""],
      [SERVER_URL, undefined],
      [SERVER_URL, null],
      [SERVER_URL, ["lab"]],
    ]) {
      const view = makeView();
      await updateExchangeSettings(view, serverUrl, label, false, { client });
      assert.deepStrictEqual(
        view.posted,
        [{ type: "error", message: "invalid_exchange_settings_update" }],
        `${JSON.stringify(serverUrl)} / ${JSON.stringify(label)} must post invalid_exchange_settings_update only`,
      );
    }
    assert.strictEqual(fs.readFileSync(clientFileOf(repo.root), "utf8"), original, "a refused update leaves client.json untouched");
    // A non-boolean `shared` -- from the webview or any caller -- is refused before any file
    // is touched, this computer's file included, and never reaches a write.
    writeMachine({ url: SERVER_URL, token: TOKEN });
    const machineOriginal = fs.readFileSync(machineFile(), "utf8");
    for (const shared of [undefined, null, "true", "false", 1, 0, [], {}]) {
      const view = makeView();
      await updateExchangeSettings(view, SERVER_URL, "lab", shared, { client });
      assert.deepStrictEqual(
        view.posted,
        [{ type: "error", message: "invalid_exchange_settings_update" }],
        `shared ${JSON.stringify(shared)} must post invalid_exchange_settings_update only`,
      );
    }
    const inbound = makeView();
    handleInboundMessage(inbound, { type: "updateExchangeSettings", server_url: SERVER_URL, label: "lab", shared: "true" });
    assert.deepStrictEqual(inbound.posted, [{ type: "error", message: "invalid_exchange_settings_update" }]);
    assert.strictEqual(fs.readFileSync(machineFile(), "utf8"), machineOriginal, "a refused update leaves the machine file untouched");
    assert.strictEqual(fs.readFileSync(clientFileOf(repo.root), "utf8"), original);
    assert.deepStrictEqual(fs.readdirSync(path.dirname(clientFileOf(repo.root))), ["client.json"]);
  });
});

test("with no initialized repository bound the update and the token command are refused and nothing is written", async () => {
  await withSandbox(async (sandbox) => {
    // .aiworkhub without a manifest is still uninitialized (B850): it is never written.
    const bare = path.join(sandbox, "bare");
    fs.mkdirSync(path.join(bare, ".aiworkhub"), { recursive: true });
    for (const identity of [{ root: bare, repoId: "manifest-missing" }, { root: "" }, null]) {
      bindActiveRepoIdentityForTest(identity);
      assert.strictEqual(initializedRepositoryRoot(identity), null);
      const view = makeView();
      await updateExchangeSettings(view, SERVER_URL, "lab", false, { client });
      assert.deepStrictEqual(errorsOf(view), ["exchange_settings_update_failed: repository_uninitialized"]);
      assert.deepStrictEqual(exchangeOf(view), UNBOUND);
      assert.ok(!view.posted.some((message) => message.type === "notification"), "a refused update must not confirm");
      assert.deepStrictEqual(exchangeDashboardSettings(identity), UNBOUND);
      // Ticked, it is refused the same way and nothing is written for this computer either.
      const sharedView = makeView();
      await updateExchangeSettings(sharedView, SERVER_URL, "lab", true, { client });
      assert.deepStrictEqual(errorsOf(sharedView), ["exchange_settings_update_failed: repository_uninitialized"]);
      assert.ok(!fs.existsSync(path.join(HOME_SANDBOX, ".aiworkhub")), "no machine file is created");

      seen.prompts.length = 0;
      seen.errors.length = 0;
      inputAnswer = TOKEN;
      assert.strictEqual(await setExchangeTokenCommand(), "repository_uninitialized");
      assert.deepStrictEqual(seen.prompts, [], "no token is asked for without a bound repository");
      assert.strictEqual(seen.errors.length, 1);
      assert.ok(seen.errors[0].includes("API key") && !/token/i.test(seen.errors[0]), seen.errors[0]);
    }
    assert.deepStrictEqual(fs.readdirSync(path.join(bare, ".aiworkhub")), [], "an uninitialized repository must not be written");
  });
});

test("the token never appears in any webview payload or message", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    writeClient(repo.root, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
    bindActiveRepoIdentityForTest(repo);
    seen.errors.length = 0;
    seen.statuses.length = 0;
    const view = makeView();
    await pushSettings(view, { client });
    // Not vacuous: the payload does report the stored token -- as a boolean alone.
    assert.deepStrictEqual(exchangeOf(view), { server_url: SERVER_URL, label: "lab", token_stored: true, repository_bound: true, shared: false, sync: null });
    await updateExchangeSettings(view, SERVER_URL, "lab 2", false, { client });
    await updateExchangeSettings(view, "ftp://exchange-host", "", false, { client });
    inputAnswer = OTHER_TOKEN;
    assert.strictEqual(await exchangeSetTokenFromDashboard(view, { client }), "stored");
    assert.strictEqual(readClient(repo.root).token, OTHER_TOKEN);
    assert.strictEqual(exchangeOf(view).token_stored, true);
    inputAnswer = "";
    assert.strictEqual(await exchangeSetTokenFromDashboard(view, { client }), "removed");
    assert.strictEqual(readClient(repo.root).token, "");
    assert.strictEqual(exchangeOf(view).token_stored, false);
    // A client.json the dashboard cannot read reports its cause, never its bytes.
    writeClient(repo.root, `{"token": "${TOKEN}", `);
    await pushSettings(view, { client });
    assert.deepStrictEqual(exchangeOf(view), {
      server_url: "", label: "", token_stored: false, repository_bound: true, shared: false, sync: null, file_error: "existing_invalid_json",
    });
    const everything = JSON.stringify([view.posted, seen.errors, seen.statuses]);
    for (const token of [TOKEN, OTHER_TOKEN]) {
      assert.ok(!everything.includes(token), "the token must never reach the webview or a VS Code message");
    }
  });
});

test("the token command writes the masked entry into the bound repository's client.json; empty removes it", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    writeClient(repo.root, { url: SERVER_URL, label: "lab", hub_id: HUB_ID });
    bindActiveRepoIdentityForTest(repo);
    seen.prompts.length = 0;
    inputAnswer = ` ${TOKEN} `;
    assert.strictEqual(await setExchangeTokenCommand(), "stored");
    const prompt = seen.prompts[0];
    assert.strictEqual(prompt.password, true, "the API key prompt must be masked");
    assert.strictEqual(prompt.title, "AIWorkHub: Set Exchange Server API Key");
    assert.ok(prompt.prompt.includes("API key") && !/token/i.test(`${prompt.title} ${prompt.prompt}`), prompt.prompt);
    assert.strictEqual(prompt.validateInput(TOKEN), null);
    assert.strictEqual(prompt.validateInput(""), null, "an empty entry removes the token");
    assert.strictEqual(typeof prompt.validateInput("too short"), "string");
    assert.deepStrictEqual(readClient(repo.root), { url: SERVER_URL, label: "lab", hub_id: HUB_ID, token: TOKEN });
    assert.strictEqual(seen.statuses[seen.statuses.length - 1], "AIWorkHub: Exchange API key stored for this repository.");
    if (POSIX) assert.strictEqual(fs.statSync(clientFileOf(repo.root)).mode & 0o777, 0o600);
    inputAnswer = "";
    assert.strictEqual(await setExchangeTokenCommand(), "removed");
    assert.deepStrictEqual(readClient(repo.root), { url: SERVER_URL, label: "lab", hub_id: HUB_ID, token: "" });
    assert.strictEqual(seen.statuses[seen.statuses.length - 1], "AIWorkHub: Exchange API key removed for this repository.");
    inputAnswer = undefined;
    const before = fs.readFileSync(clientFileOf(repo.root), "utf8");
    assert.strictEqual(await setExchangeTokenCommand(), "cancelled");
    assert.strictEqual(fs.readFileSync(clientFileOf(repo.root), "utf8"), before, "a cancelled prompt writes nothing");
    // A token may be stored before any url: the Python client reads a missing url as off.
    // A repository with no client.json yet shares this computer's file, so the key goes there.
    const fresh = initializeRepo(path.join(sandbox, "fresh"), REPO_IDS[1]);
    bindActiveRepoIdentityForTest(fresh);
    inputAnswer = TOKEN;
    assert.strictEqual(await setExchangeTokenCommand(), "stored");
    assert.deepStrictEqual(readMachine(), { token: TOKEN });
    assert.ok(!fs.existsSync(clientFileOf(fresh.root)), "the repository file is not the one in use");
    assert.strictEqual(seen.statuses[seen.statuses.length - 1], "AIWorkHub: Exchange API key stored for this computer.");
    assert.deepStrictEqual(exchangeDashboardSettings(fresh), { server_url: "", label: "", token_stored: true, repository_bound: true, shared: true, sync: null });
    // The same for a repository that keeps its own server and has no url yet.
    const own = initializeRepo(path.join(sandbox, "own"), REPO_IDS[0]);
    writeClient(own.root, { shared: false });
    bindActiveRepoIdentityForTest(own);
    assert.strictEqual(await setExchangeTokenCommand(), "stored");
    assert.deepStrictEqual(readClient(own.root), { shared: false, token: TOKEN });
    assert.deepStrictEqual(exchangeDashboardSettings(own), { server_url: "", label: "", token_stored: true, repository_bound: true, shared: false, sync: null });
  });
});

// ── media/app.js: the Exchange block of renderSettings and the settings click
//    handler, run against a minimal fake DOM. ──
const EXCHANGE_BLOCK_START = app.indexOf("  const exchange = payload.exchange");
// The Exchange block ends where NF-2026-02953's Workspace checkout block begins.
const EXCHANGE_BLOCK_END = app.indexOf("  // NF-2026-02953: the workspace checkout is a per-repository setting too.", EXCHANGE_BLOCK_START);
const CLICK_START = app.indexOf('elements.settingsList.addEventListener("click", (event) => {');
const CLICK_END = app.indexOf("\n});\n", CLICK_START);

function fakeElement(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    value: "",
    type: "",
    placeholder: "",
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

/** Every element the Exchange block appends to the Features tab, depth first. */
function renderExchangeBlock(exchange) {
  assert.ok(EXCHANGE_BLOCK_START > 0 && EXCHANGE_BLOCK_END > EXCHANGE_BLOCK_START, "the Exchange block must be found");
  const sections = { features: fakeElement("section") };
  new Function("payload", "sections", "createElement", "document", app.slice(EXCHANGE_BLOCK_START, EXCHANGE_BLOCK_END))(
    { exchange },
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

test("the Exchange server block renders beside the Claude advisor from the payload, never as markup", () => {
  const advisorRow = app.indexOf('createElement("strong", "", "Claude advisor")');
  const exchangeRow = app.indexOf('createElement("strong", "", "Exchange server")');
  assert.ok(
    advisorRow > 0 && advisorRow < EXCHANGE_BLOCK_START && exchangeRow < EXCHANGE_BLOCK_END,
    "the Exchange block follows the Claude advisor block in the Features tab",
  );
  const block = app.slice(EXCHANGE_BLOCK_START, EXCHANGE_BLOCK_END);
  assert.ok(block.includes("sections.features.append(row);"));
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML/.test(block), "values are never parsed as markup");
  assert.ok(!/\.token(?!_stored)/.test(block), "the webview never reads a token");
  assert.deepStrictEqual(renderExchangeBlock(undefined), [], "no Exchange block without the payload's exchange");

  const hostile = '<img src=x onerror="alert(1)">';
  const bound = renderExchangeBlock({ server_url: SERVER_URL, label: hostile, token_stored: true, repository_bound: true, shared: true });
  const byData = (elements, key) => elements.find((element) => element.dataset[key] === "true");
  assert.ok(byData(bound, "exchangeSettings"), "the row carries data-exchange-settings");
  assert.strictEqual(byData(bound, "exchangeUrl").value, SERVER_URL);
  assert.strictEqual(byData(bound, "exchangeLabel").value, hostile, "a label is shown verbatim, as a value");
  assert.strictEqual(byData(bound, "exchangeLabel").maxLength, 64);
  for (const key of ["exchangeUrl", "exchangeLabel", "exchangeShared", "exchangeSave", "exchangeSetToken"]) {
    assert.strictEqual(byData(bound, key).disabled, false, `${key} is enabled for a bound repository`);
  }
  // The box is a real labelled checkbox between the label input and Save, reflecting `shared`.
  const sharedBox = byData(bound, "exchangeShared");
  assert.strictEqual(sharedBox.tag, "input");
  assert.strictEqual(sharedBox.type, "checkbox");
  assert.strictEqual(sharedBox.checked, true);
  const sharedLabel = bound.find((element) => element.tag === "label");
  assert.ok(sharedLabel && sharedLabel.children.includes(sharedBox), "a label element wraps the checkbox");
  assert.ok(sharedLabel.children.some((child) => child.textContent === "Use this server for every repository on this computer"));
  const controlOrder = bound.filter((element) => element.dataset.exchangeLabel || element.tag === "label" || element.dataset.exchangeSave);
  assert.deepStrictEqual(controlOrder.map((element) => element.tag), ["input", "label", "button"], "the box sits between the label input and Save");
  for (const shared of [false, undefined, "true", 1]) {
    const unticked = renderExchangeBlock({ ...UNBOUND, repository_bound: true, shared });
    assert.strictEqual(byData(unticked, "exchangeShared").checked, false, `shared ${JSON.stringify(shared)} is not ticked`);
  }
  // The row says in one short sentence what ticked and unticked mean.
  assert.ok(bound.some((element) => /Ticked.*unticked/.test(element.textContent)), "the row explains the box");
  const texts = bound.map((element) => element.textContent);
  for (const text of ["Exchange server", "API key: stored", "Save", "Set API key", "Use this server for every repository on this computer"]) {
    assert.ok(texts.includes(text), `the block shows ${text}`);
  }
  for (const element of bound) {
    assert.ok(!("innerHTML" in element) && !("outerHTML" in element), "the Exchange block must not set markup");
  }

  const noToken = renderExchangeBlock({ ...UNBOUND, repository_bound: true });
  assert.ok(noToken.some((element) => element.textContent === "API key: not stored"));
  const unbound = renderExchangeBlock({ ...UNBOUND });
  for (const key of ["exchangeUrl", "exchangeLabel", "exchangeShared", "exchangeSave", "exchangeSetToken"]) {
    assert.strictEqual(byData(unbound, key).disabled, true, `${key} is disabled with no repository bound`);
  }
  assert.ok(
    unbound.some((element) => element.textContent.startsWith("Initialize AIWorkHub in this repository")),
    "an unbound dashboard says why the block is disabled",
  );
  const unreadable = renderExchangeBlock({ ...UNBOUND, repository_bound: true, file_error: "existing_invalid_json" });
  assert.ok(unreadable.some((element) => element.textContent === "API key: unknown"), "an unreadable client.json never claims no API key");
  assert.ok(unreadable.some((element) => element.textContent.includes("(existing_invalid_json)")));
  // A machine file that cannot be read is named as this computer's, not as the repository's client.json.
  const machineUnreadable = renderExchangeBlock({ ...UNBOUND, repository_bound: true, shared: true, file_error: "machine_invalid_json" });
  const machineLine = machineUnreadable.find((element) => element.textContent.includes("(machine_invalid_json)"));
  assert.ok(machineLine && machineLine.textContent.includes("this computer"), "the message names this computer's file");
  assert.ok(!machineLine.textContent.startsWith("client.json"), "it is not the repository's client.json");
  assert.ok(machineUnreadable.some((element) => element.textContent === "API key: unknown"));
  // The block calls the credential an API key wherever it shows it; client.json keeps the key "token".
  for (const element of [...bound, ...noToken, ...unbound, ...unreadable]) {
    const visible = [element.textContent, element.placeholder, ...Object.values(element.attributes)].join(" ");
    assert.ok(!/token/i.test(visible), `the Exchange block says API key, never token: ${visible}`);
  }
});

test("Save posts updateExchangeSettings from its row's inputs and Set API key posts exchangeSetToken, nothing else", () => {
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
  const sharedBox = { checked: true };
  const inputs = {
    "[data-exchange-url]": { value: `  ${SERVER_URL}  ` },
    "[data-exchange-label]": { value: " lab hub " },
    "[data-exchange-shared]": sharedBox,
  };
  const row = { querySelector: (selector) => inputs[selector] || null };
  const save = { disabled: false, closest: (selector) => (selector === "[data-exchange-settings]" ? row : null) };

  handler({ target: targetMatching({ "[data-exchange-save]": save }) });
  assert.deepStrictEqual(posted, [{ type: "updateExchangeSettings", server_url: SERVER_URL, label: "lab hub", shared: true }]);
  sharedBox.checked = false;
  handler({ target: targetMatching({ "[data-exchange-save]": save }) });
  assert.deepStrictEqual(posted[1], { type: "updateExchangeSettings", server_url: SERVER_URL, label: "lab hub", shared: false });
  handler({ target: targetMatching({ "[data-exchange-set-token]": {} }) });
  assert.deepStrictEqual(posted[2], { type: "exchangeSetToken" });
  save.disabled = true;
  handler({ target: targetMatching({ "[data-exchange-save]": save }) });
  assert.strictEqual(posted.length, 3, "a disabled Save posts nothing");
  save.disabled = false;
  delete inputs["[data-exchange-shared]"];
  handler({ target: targetMatching({ "[data-exchange-save]": save }) });
  assert.strictEqual(posted.length, 3, "a Save without its box posts nothing");
  handler({ target: targetMatching({}) });
  assert.strictEqual(posted.length, 3, "a click elsewhere posts nothing");
  // These are the only posts of the two types anywhere in app.js.
  assert.strictEqual((app.match(/type: "updateExchangeSettings"/g) || []).length, 1);
  assert.strictEqual((app.match(/type: "exchangeSetToken"/g) || []).length, 1);
});

test("nothing read a VS Code configuration key for the Exchange", () => {
  assert.deepStrictEqual(seen.configurationKeys.filter((key) => /exchange/i.test(key)), []);
});

// Manager correction: the exchange url and label skip the webview host-path
// redaction (a path-like label came back from the next Save as
// "<redacted-host-path>"), and a url longer than EXCHANGE_URL_MAX_CHARS is
// refused before client.json is touched.
test("a path-like label round-trips unredacted and an over-long url is refused", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    const view = makeView();
    await updateExchangeSettings(view, SERVER_URL, "/team/hub", false, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.strictEqual(readClient(repo.root).label, "/team/hub");
    assert.strictEqual(exchangeOf(view).label, "/team/hub", "the dashboard must show the stored label, never a redaction");
    const before = fs.readFileSync(clientFileOf(repo.root), "utf8");
    await updateExchangeSettings(view, `${SERVER_URL}/${"a".repeat(2100)}`, "", false, { client });
    assert.deepStrictEqual(errorsOf(view), ["invalid_exchange_settings_update"]);
    assert.strictEqual(fs.readFileSync(clientFileOf(repo.root), "utf8"), before);
  });
});

// NF-2026-02938: the client's own sync (exchange_client.sync) records its last outcome in
// sync_status.json beside client.json; the dashboard shows {ok, at, error} from it and
// never the token or a path.
const syncStatusFileOf = (root) => path.join(path.dirname(clientFileOf(root)), "sync_status.json");

test("the settings payload carries exchange.sync {ok, at, error} from sync_status.json, never the token", { skip: LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    writeClient(repo.root, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
    bindActiveRepoIdentityForTest(repo);
    // No status yet: nothing to show.
    assert.strictEqual(exchangeDashboardSettings(repo).sync, null);

    const at = "2026-12-21T10:00:00Z";
    fs.writeFileSync(syncStatusFileOf(repo.root), JSON.stringify({
      ok: true, at, error: null, pulled: 3, new: 1, token: TOKEN, path: "/home/user/repo",
    }));
    assert.deepStrictEqual(exchangeDashboardSettings(repo).sync, { ok: true, at, error: "" });
    const view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(exchangeOf(view), {
      server_url: SERVER_URL, label: "lab", token_stored: true, repository_bound: true, shared: false, sync: { ok: true, at, error: "" },
    });
    assert.ok(!JSON.stringify(view.posted).includes(TOKEN), "the token must never reach the webview");

    fs.writeFileSync(syncStatusFileOf(repo.root), JSON.stringify({ ok: false, at, error: "exchange_unreachable", pulled: 0, new: 0 }));
    assert.deepStrictEqual(exchangeDashboardSettings(repo).sync, { ok: false, at, error: "exchange_unreachable" });
    // An error that is not a bare code (a path, a sentence) is never passed on.
    fs.writeFileSync(syncStatusFileOf(repo.root), JSON.stringify({ ok: false, at, error: "failed at /home/user/repo" }));
    assert.deepStrictEqual(exchangeDashboardSettings(repo).sync, { ok: false, at, error: "exchange_sync_failed" });
    // Unusable status files read as no status.
    for (const garbage of ["{not json", "[]", JSON.stringify({ at }), JSON.stringify({ ok: "yes" }), "x".repeat(70 * 1024)]) {
      fs.writeFileSync(syncStatusFileOf(repo.root), garbage);
      assert.strictEqual(exchangeDashboardSettings(repo).sync, null, garbage.slice(0, 20));
    }
    fs.rmSync(syncStatusFileOf(repo.root));
    fs.mkdirSync(syncStatusFileOf(repo.root));
    assert.strictEqual(exchangeDashboardSettings(repo).sync, null, "a directory is not a status file");
  });
});

test("the Exchange block shows the last sync: Connected, Not connected: <code>, or nothing", () => {
  const syncLines = (sync) => renderExchangeBlock({ ...UNBOUND, repository_bound: true, sync })
    .filter((element) => element.dataset.exchangeSync !== undefined);
  assert.deepStrictEqual(syncLines(null), []);
  assert.deepStrictEqual(syncLines(undefined), []);
  assert.deepStrictEqual(syncLines({ ok: "yes" }), []);
  const at = "2026-12-21T10:00:00Z";
  const [connected] = syncLines({ ok: true, at, error: "" });
  assert.strictEqual(connected.textContent, `Connected \u00b7 last sync ${new Date(at).toLocaleString()}`);
  const [undated] = syncLines({ ok: true, at: "", error: "" });
  assert.strictEqual(undated.textContent, "Connected");
  const [refused] = syncLines({ ok: false, at, error: "exchange_unreachable" });
  assert.strictEqual(refused.textContent, "Not connected: exchange_unreachable");
  // An unreadable client.json shows no sync line: its own error is what matters.
  const unreadable = renderExchangeBlock({ ...UNBOUND, repository_bound: true, file_error: "existing_invalid_json", sync: { ok: true, at, error: "" } });
  assert.ok(!unreadable.some((element) => element.dataset.exchangeSync !== undefined));
});

// ── One Exchange server per computer: <home>/.aiworkhub/exchange/client.json, used by
//    every repository whose client.json says "shared": true. ──
const SHARED_SAVED = "Exchange server saved for every repository on this computer that shares it";
const SHARED_OFF = "Exchange turned off for every repository on this computer that shares it";
const notificationsOf = (view) => view.posted.filter((message) => message.type === "notification").map((message) => message.message);
const rawOf = (file) => fs.readFileSync(file, "utf8");
const escapedPath = (value) => JSON.stringify(value).slice(1, -1);

test("joinSharedExchange joins an initialized repository with no client.json once this computer's file has a usable url", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const first = initializeRepo(path.join(sandbox, "first"), REPO_IDS[0]);
    const second = initializeRepo(path.join(sandbox, "second"), REPO_IDS[1]);
    // Nothing usable on this computer: nothing is written.
    assert.strictEqual(joinSharedExchange(first), "off");
    for (const machineContent of [{ url: "", token: TOKEN }, { url: "ftp://exchange-host" }, { token: TOKEN }, "{not json", "[1]"]) {
      writeMachine(machineContent);
      assert.strictEqual(joinSharedExchange(first), "off", JSON.stringify(machineContent));
      assert.ok(!fs.existsSync(path.join(first.root, ".aiworkhub", "runtime")), "nothing joined");
    }

    // An uninitialized repository is never written, whatever the machine file holds.
    writeMachine({ url: SERVER_URL, token: TOKEN });
    const bare = path.join(sandbox, "bare");
    fs.mkdirSync(path.join(bare, ".aiworkhub"), { recursive: true });
    for (const identity of [{ root: bare, repoId: "manifest-missing" }, { root: "" }, {}, null, undefined]) {
      assert.strictEqual(joinSharedExchange(identity), "uninitialized");
    }
    assert.deepStrictEqual(fs.readdirSync(path.join(bare, ".aiworkhub")), []);

    // Two repositories with no client.json both join, with exactly {"shared": true}, and
    // their dashboards then show the machine url and token_stored.
    for (const repo of [first, second]) {
      assert.strictEqual(joinSharedExchange(repo), "joined");
      assert.deepStrictEqual(readClient(repo.root), { shared: true });
      assert.deepStrictEqual(exchangeDashboardSettings(repo), {
        server_url: SERVER_URL, label: "", token_stored: true, repository_bound: true, shared: true, sync: null,
      });
    }
    const before = rawOf(clientFileOf(first.root));
    const inode = fs.statSync(clientFileOf(first.root), { bigint: true }).ino;
    assert.strictEqual(joinSharedExchange(first), "kept");
    assert.strictEqual(rawOf(clientFileOf(first.root)), before);
    assert.strictEqual(fs.statSync(clientFileOf(first.root), { bigint: true }).ino, inode);

    // Every existing client.json -- valid, malformed, off, with its own url -- is left alone.
    const existing = ["{not json", "[1]", { shared: false }, { url: OTHER_URL, token: OTHER_TOKEN }, { shared: "yes" }, { hub_id: HUB_ID }, { shared: true, label: "l" }];
    for (const [index, content] of existing.entries()) {
      const repo = initializeRepo(path.join(sandbox, `existing-${index}`), REPO_IDS[0]);
      writeClient(repo.root, content);
      const original = rawOf(clientFileOf(repo.root));
      assert.strictEqual(joinSharedExchange(repo), "kept", JSON.stringify(content));
      assert.strictEqual(rawOf(clientFileOf(repo.root)), original, "an existing client.json is never changed");
    }
    // An unsafe exchange folder (a file in its place) is left alone too.
    const odd = initializeRepo(path.join(sandbox, "odd"), REPO_IDS[1]);
    const oddFolder = path.dirname(clientFileOf(odd.root));
    fs.mkdirSync(path.dirname(oddFolder), { recursive: true });
    fs.writeFileSync(oddFolder, "not a folder");
    assert.strictEqual(joinSharedExchange(odd), "kept");
    assert.strictEqual(rawOf(oddFolder), "not a folder");
  });
});

test("ticking the box stores the url once for the computer; the repository keeps its label and the shared flag", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    // Nothing entered and no file anywhere creates nothing.
    let view = makeView();
    await updateExchangeSettings(view, "", "", true, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.ok(!fs.existsSync(path.join(repo.root, ".aiworkhub", "runtime")), "no repository file");
    assert.ok(!fs.existsSync(path.join(HOME_SANDBOX, ".aiworkhub")), "no machine file");
    assert.deepStrictEqual(exchangeOf(view), { ...UNBOUND, repository_bound: true, shared: true });

    view = makeView();
    await updateExchangeSettings(view, `  ${SERVER_URL}  `, " lab hub ", true, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.deepStrictEqual(readMachine(), { url: SERVER_URL });
    assert.deepStrictEqual(readClient(repo.root), { label: "lab hub", shared: true, url: "", token: "" });
    if (POSIX) assert.strictEqual(fs.statSync(machineFile()).mode & 0o777, 0o600);
    assert.deepStrictEqual(exchangeOf(view), {
      server_url: SERVER_URL, label: "lab hub", token_stored: false, repository_bound: true, shared: true, sync: null,
    });
    assert.ok(notificationsOf(view).includes(SHARED_SAVED));
    const posted = JSON.stringify(view.posted);
    assert.ok(!posted.includes(escapedPath(sandbox)) && !posted.includes(escapedPath(HOME_SANDBOX)), "no path reaches the webview");

    // The same values again rewrite nothing; an empty url turns every sharing repository off.
    const inode = fs.statSync(machineFile(), { bigint: true }).ino;
    await updateExchangeSettings(makeView(), SERVER_URL, "lab hub", true, { client });
    assert.strictEqual(fs.statSync(machineFile(), { bigint: true }).ino, inode, "an unchanged Save must not rewrite the file");
    view = makeView();
    await updateExchangeSettings(view, "", "lab hub", true, { client });
    assert.deepStrictEqual(readMachine(), { url: "" });
    assert.ok(notificationsOf(view).includes(SHARED_OFF));
  });
});

test("ticking the box moves the repository's own token to a machine file that has none and keeps one it has", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const mover = initializeRepo(path.join(sandbox, "mover"), REPO_IDS[0]);
    writeClient(mover.root, { url: OTHER_URL, label: "b", token: TOKEN, hub_id: HUB_ID, note: 1 });
    writeMachine({ url: "http://old-host:1", hub_id: HUB_ID, extra: 2 });
    bindActiveRepoIdentityForTest(mover);
    let view = makeView();
    await updateExchangeSettings(view, SERVER_URL, "b", true, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.deepStrictEqual(readMachine(), { url: SERVER_URL, hub_id: HUB_ID, extra: 2, token: TOKEN });
    assert.deepStrictEqual(readClient(mover.root), { url: "", label: "b", token: "", hub_id: HUB_ID, note: 1, shared: true });
    const repositoryText = rawOf(clientFileOf(mover.root));
    assert.ok(!repositoryText.includes(TOKEN) && !repositoryText.includes(OTHER_URL), "no token or url stays in the repository file");
    assert.deepStrictEqual(exchangeOf(view), {
      server_url: SERVER_URL, label: "b", token_stored: true, repository_bound: true, shared: true, sync: null,
    });
    assert.ok(!JSON.stringify(view.posted).includes(TOKEN), "the token never reaches the webview");

    // A token the machine file already has stays; the repository's own is dropped, not copied.
    const keeper = initializeRepo(path.join(sandbox, "keeper"), REPO_IDS[1]);
    writeClient(keeper.root, { url: OTHER_URL, token: OTHER_TOKEN, hub_id: HUB_ID });
    bindActiveRepoIdentityForTest(keeper);
    view = makeView();
    await updateExchangeSettings(view, SERVER_URL, "", true, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.strictEqual(readMachine().token, TOKEN);
    assert.deepStrictEqual(readClient(keeper.root), { url: "", label: "", token: "", hub_id: HUB_ID, shared: true });
    assert.ok(!rawOf(machineFile()).includes(OTHER_TOKEN));

    // A repository token that is not a usable one refuses the tick and writes nothing.
    const broken = initializeRepo(path.join(sandbox, "broken"), REPO_IDS[0]);
    writeClient(broken.root, { url: OTHER_URL, token: "short" });
    bindActiveRepoIdentityForTest(broken);
    writeMachine({ url: "http://old-host:1" }); // no token here, so the repository's would move
    const machineBefore = rawOf(machineFile());
    const brokenBefore = rawOf(clientFileOf(broken.root));
    view = makeView();
    await updateExchangeSettings(view, OTHER_URL, "", true, { client });
    assert.deepStrictEqual(errorsOf(view), ["exchange_settings_update_failed: invalid_token"]);
    assert.strictEqual(rawOf(machineFile()), machineBefore);
    assert.strictEqual(rawOf(clientFileOf(broken.root)), brokenBefore);
  });
});

test("unticking writes the repository's own settings, never touches the machine file and never copies its token", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    writeMachine({ url: SERVER_URL, token: TOKEN });
    const machineBefore = rawOf(machineFile());
    const machineInode = fs.statSync(machineFile(), { bigint: true }).ino;
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    writeClient(repo.root, { shared: true, label: "d", url: "", token: "", hub_id: HUB_ID });
    bindActiveRepoIdentityForTest(repo);
    let view = makeView();
    await updateExchangeSettings(view, OTHER_URL, "d2", false, { client });
    assert.deepStrictEqual(errorsOf(view), []);
    assert.deepStrictEqual(readClient(repo.root), { shared: false, label: "d2", url: OTHER_URL, token: "", hub_id: HUB_ID });
    assert.deepStrictEqual(exchangeOf(view), {
      server_url: OTHER_URL, label: "d2", token_stored: false, repository_bound: true, shared: false, sync: null,
    });
    assert.ok(notificationsOf(view).includes("Exchange server saved for this repository"));

    // The repository's own token is kept; an explicit off is written with an empty url.
    writeClient(repo.root, { shared: false, url: OTHER_URL, token: OTHER_TOKEN, hub_id: HUB_ID });
    await updateExchangeSettings(makeView(), SERVER_URL, "", false, { client });
    assert.deepStrictEqual(readClient(repo.root), { shared: false, url: SERVER_URL, label: "", token: OTHER_TOKEN, hub_id: HUB_ID });
    view = makeView();
    await updateExchangeSettings(view, "", "", false, { client });
    assert.deepStrictEqual(readClient(repo.root), { shared: false, url: "", label: "", token: OTHER_TOKEN, hub_id: HUB_ID });
    assert.ok(notificationsOf(view).includes("Exchange turned off for this repository"));

    // A repository with no client.json yet, unticked with nothing entered, stays off for good.
    const fresh = initializeRepo(path.join(sandbox, "fresh"), REPO_IDS[1]);
    bindActiveRepoIdentityForTest(fresh);
    await updateExchangeSettings(makeView(), "", "", false, { client });
    assert.deepStrictEqual(readClient(fresh.root), { shared: false, url: "", label: "" });
    assert.strictEqual(joinSharedExchange(fresh), "kept");
    assert.deepStrictEqual(readClient(fresh.root), { shared: false, url: "", label: "" });

    assert.strictEqual(rawOf(machineFile()), machineBefore, "the machine file is never touched");
    assert.strictEqual(fs.statSync(machineFile(), { bigint: true }).ino, machineInode);
  });
});

test("an unreadable machine file or a non-boolean shared in the repository is reported by cause and nothing is written", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    const repo = initializeRepo(path.join(sandbox, "repo"), REPO_IDS[0]);
    bindActiveRepoIdentityForTest(repo);
    writeMachine("{not json");
    let view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(exchangeOf(view), { ...UNBOUND, repository_bound: true, shared: true, file_error: "machine_invalid_json" });
    view = makeView();
    await updateExchangeSettings(view, SERVER_URL, "x", true, { client });
    assert.deepStrictEqual(errorsOf(view), ["exchange_settings_update_failed: machine_invalid_json"]);
    assert.strictEqual(rawOf(machineFile()), "{not json");
    assert.ok(!fs.existsSync(path.join(repo.root, ".aiworkhub", "runtime")), "no repository file is created");

    writeMachine({ url: SERVER_URL, token: TOKEN });
    const machineBefore = rawOf(machineFile());
    writeClient(repo.root, { url: OTHER_URL, shared: "yes", token: OTHER_TOKEN });
    const repositoryBefore = rawOf(clientFileOf(repo.root));
    view = makeView();
    await pushSettings(view, { client });
    assert.deepStrictEqual(exchangeOf(view), { ...UNBOUND, repository_bound: true, shared: false, file_error: "existing_invalid_shared" });
    for (const shared of [true, false]) {
      view = makeView();
      await updateExchangeSettings(view, SERVER_URL, "", shared, { client });
      assert.deepStrictEqual(errorsOf(view), ["exchange_settings_update_failed: existing_invalid_shared"]);
    }
    seen.errors.length = 0;
    inputAnswer = TOKEN;
    assert.strictEqual(await setExchangeTokenCommand(), "existing_invalid_shared");
    assert.strictEqual(seen.errors.length, 1);
    assert.strictEqual(rawOf(clientFileOf(repo.root)), repositoryBefore);
    assert.strictEqual(rawOf(machineFile()), machineBefore);
  });
});

test("Set API key writes to the file in use and says whether it is for this computer or this repository", { skip: WRITE_LANE_SKIP }, async () => {
  await withSandbox(async (sandbox) => {
    writeMachine({ url: SERVER_URL });
    const sharing = initializeRepo(path.join(sandbox, "sharing"), REPO_IDS[0]);
    writeClient(sharing.root, { shared: true, label: "s", hub_id: HUB_ID });
    const sharingBefore = rawOf(clientFileOf(sharing.root));
    bindActiveRepoIdentityForTest(sharing);
    seen.prompts.length = 0;
    inputAnswer = ` ${TOKEN} `;
    const view = makeView();
    assert.strictEqual(await exchangeSetTokenFromDashboard(view, { client }), "stored");
    const prompt = seen.prompts[0];
    assert.strictEqual(prompt.password, true);
    assert.strictEqual(prompt.title, "AIWorkHub: Set Exchange Server API Key");
    assert.ok(prompt.prompt.includes("this computer") && !/token|repository's/i.test(prompt.prompt), prompt.prompt);
    assert.deepStrictEqual(readMachine(), { url: SERVER_URL, token: TOKEN });
    assert.strictEqual(rawOf(clientFileOf(sharing.root)), sharingBefore, "the repository file is not the one in use");
    assert.strictEqual(seen.statuses[seen.statuses.length - 1], "AIWorkHub: Exchange API key stored for this computer.");
    assert.deepStrictEqual(exchangeOf(view), {
      server_url: SERVER_URL, label: "s", token_stored: true, repository_bound: true, shared: true, sync: null,
    });
    assert.ok(!JSON.stringify([view.posted, seen.statuses, seen.errors]).includes(TOKEN), "the token never reaches the webview");
    inputAnswer = "";
    assert.strictEqual(await setExchangeTokenCommand(), "removed");
    assert.deepStrictEqual(readMachine(), { url: SERVER_URL, token: "" });
    assert.strictEqual(seen.statuses[seen.statuses.length - 1], "AIWorkHub: Exchange API key removed for this computer.");

    // A repository with its own server keeps its own key, and the machine file stays as it was.
    const machineBefore = rawOf(machineFile());
    const own = initializeRepo(path.join(sandbox, "own"), REPO_IDS[1]);
    writeClient(own.root, { shared: false, url: OTHER_URL });
    bindActiveRepoIdentityForTest(own);
    seen.prompts.length = 0;
    inputAnswer = OTHER_TOKEN;
    assert.strictEqual(await setExchangeTokenCommand(), "stored");
    assert.ok(seen.prompts[0].prompt.includes("this repository") && !/token/i.test(seen.prompts[0].prompt));
    assert.deepStrictEqual(readClient(own.root), { shared: false, url: OTHER_URL, token: OTHER_TOKEN });
    assert.strictEqual(rawOf(machineFile()), machineBefore);
    assert.strictEqual(seen.statuses[seen.statuses.length - 1], "AIWorkHub: Exchange API key stored for this repository.");
  });
});
