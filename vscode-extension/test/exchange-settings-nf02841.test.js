"use strict";

// NF-2026-02841: the exchange settings writer keeps each initialized workspace
// folder's .aiworkhub/runtime/exchange/client.json in step with the
// aiworkhub.exchange.serverUrl / aiworkhub.exchange.label settings and the
// token held in VS Code secret storage, keeping the Python client's hub_id.

const assert = require("assert");
const childProcess = require("child_process");
const fs = require("fs");
const Module = require("module");
const os = require("os");
const path = require("path");
const test = require("node:test");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const defaultConfiguration = () => ({ get: () => "", inspect: () => ({}), update: async () => {} });
const fakeVscode = {
  workspace: {
    workspaceFolders: [],
    getConfiguration: defaultConfiguration,
    registerWebviewPanelSerializer: () => ({ dispose: () => {} }),
    registerWebviewViewProvider: () => ({ dispose: () => {} }),
  },
  window: {
    createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }),
    setStatusBarMessage: () => {},
    showErrorMessage: () => {},
    showInformationMessage: () => {},
    showQuickPick: async () => undefined,
    showInputBox: async () => undefined,
  },
  commands: { registerCommand: () => ({ dispose: () => {} }) },
  Uri: { joinPath: (...parts) => ({ fsPath: parts.map((p) => p.fsPath || p).join("/") }) },
  ViewColumn: { Active: 1 },
  ConfigurationTarget: { Global: 1 },
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let extensionModule;
try {
  delete require.cache[extensionPath];
  extensionModule = require(extensionPath);
} finally {
  Module._load = originalLoad;
}

const {
  syncExchangeClientConfigs,
  writeExchangeClientConfig,
  setExchangeTokenCommand,
  exchangeUrlUsable,
  exchangeTokenValid,
  exchangeWorkspaceFoldersChanged,
  exchangeSyncLogLines,
  restrictExchangeFileAcl,
  setExchangeAclStepForTest,
  EXCHANGE_TOKEN_SECRET_KEY,
  EXCHANGE_DIR_PARTS,
  EXCHANGE_CLIENT_FILE_NAME,
  EXCHANGE_CLIENT_FILE_MODE,
  EXCHANGE_CLIENT_MAX_BYTES,
  EXCHANGE_ACL_TIMEOUT_MS,
} = extensionModule.__testInternals;

// The one table of URL and token cases, and the client file's vocabulary; the Python
// client's test asserts both as well.
const FIXTURE = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, "..", "..", "tests", "fixtures", "exchange_url_cases.json"), "utf8"),
);
const FIXTURE_CASES = FIXTURE.cases;

const TOKEN = `nf02841-${"a1".repeat(16)}`;
const SERVER_URL = "http://exchange-host:9";
const HUB_ID = "0123456789abcdef";
const CLIENT_PARTS = [...FIXTURE.client_file.dir_parts, FIXTURE.client_file.name];
const POSIX = process.platform !== "win32";

// NF-2026-02841 (as NF-2026-02558 for the Python key files): the AppContainer
// validation lane refuses two things the writer needs, each measured once below on a
// fresh temp directory. No real path resolves there (realpath fails EPERM), so the
// containment check refuses every existing exchange directory with
// "unsafe_path"; and a freshly created file cannot be opened for WRITE_DAC, so the
// icacls step exits 5 and a win32 write fails closed with "acl_failed:icacls_exit_5". Both are
// production's fail-closed answers. Only those exact causes skip the tests they block;
// any other outcome -- success, another cause, POSIX, an exception -- runs them.
const REALPATH_LANE_CAUSE = "EPERM";
const ACL_LANE_CAUSE = "icacls_exit_5";

function probeLaneCauses() {
  const none = { realpath: null, acl: null };
  if (POSIX) return none;
  let dir = "";
  try {
    dir = fs.mkdtempSync(path.join(os.tmpdir(), "nf02841-lane-probe-"));
    let realpath = null;
    try {
      fs.realpathSync(dir);
    } catch (err) {
      realpath = (err && err.code) || "unknown";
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
const REALPATH_LANE_SKIP = LANE_CAUSES.realpath === REALPATH_LANE_CAUSE
  && "NF-2026-02841: the AppContainer validation lane resolves no real path (EPERM), so "
    + "the containment check refuses the exchange directory with unsafe_path; host/CI run "
    + "this test";
const ACL_LANE_SKIP = LANE_CAUSES.acl === ACL_LANE_CAUSE
  && "NF-2026-02841: the AppContainer validation lane denies WRITE_DAC on a new file "
    + "(icacls_exit_5), so client.json cannot be made owner-only there and the write "
    + "fails closed with acl_failed:icacls_exit_5; host/CI run this test";
// A win32 write meets the containment check first, then the ACL step.
const WRITE_LANE_SKIP = REALPATH_LANE_SKIP || ACL_LANE_SKIP;

function settings(values) {
  return {
    get: (key, fallback) => (Object.prototype.hasOwnProperty.call(values, key) ? values[key] : fallback),
  };
}

function secretStore(initial = {}) {
  const entries = { ...initial };
  const reads = [];
  return {
    entries,
    reads,
    get: async (key) => {
      reads.push(key);
      return entries[key];
    },
    store: async (key, value) => {
      entries[key] = value;
    },
    delete: async (key) => {
      delete entries[key];
    },
  };
}

async function withRepo(body, { initialized = true } = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "nf02841-exchange-"));
  if (initialized) fs.mkdirSync(path.join(root, ".aiworkhub"));
  try {
    return await body(root);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

function clientFile(root) {
  return path.join(root, ...CLIENT_PARTS);
}

function readClient(root) {
  return JSON.parse(fs.readFileSync(clientFile(root), "utf8"));
}

function writeClient(root, payload) {
  fs.mkdirSync(path.dirname(clientFile(root)), { recursive: true });
  fs.writeFileSync(clientFile(root), typeof payload === "string" ? payload : JSON.stringify(payload));
}

/** Every regular file under `dir` whose text holds `needle`. */
function filesHolding(dir, needle) {
  const found = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) found.push(...filesHolding(full, needle));
    else if (entry.isFile() && fs.readFileSync(full, "utf8").includes(needle)) found.push(full);
  }
  return found;
}

test("writes url, label and the token from secret storage, owner-only on POSIX", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const secrets = secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN });
    const results = await syncExchangeClientConfigs({
      roots: [root],
      config: settings({ "exchange.serverUrl": `  ${SERVER_URL}  `, "exchange.label": " lab hub " }),
      secrets,
    });
    assert.deepStrictEqual(results, { [root]: "written" });
    assert.deepStrictEqual(readClient(root), { url: SERVER_URL, label: "lab hub", token: TOKEN });
    assert.deepStrictEqual(secrets.reads, [EXCHANGE_TOKEN_SECRET_KEY]);
    if (POSIX) assert.strictEqual(fs.statSync(clientFile(root)).mode & 0o777, 0o600);
    assert.deepStrictEqual(
      fs.readdirSync(path.dirname(clientFile(root))),
      ["client.json"],
      "the temp file was renamed into place",
    );
  });
});

test("keeps hub_id and every other key the file already holds", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    writeClient(root, { url: "http://old-host", label: "old", token: "old-token-0123456789", hub_id: HUB_ID, note: 1 });
    const results = await syncExchangeClientConfigs({
      roots: [root],
      config: settings({ "exchange.serverUrl": SERVER_URL }),
      secrets: secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN }),
    });
    assert.deepStrictEqual(results, { [root]: "written" });
    assert.deepStrictEqual(readClient(root), {
      url: SERVER_URL,
      label: "",
      token: TOKEN,
      hub_id: HUB_ID,
      note: 1,
    });
    if (POSIX) assert.strictEqual(fs.statSync(clientFile(root)).mode & 0o777, 0o600);
  });
});

test("an empty url creates nothing, turns an existing file off and clears its token", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (fresh) => {
    await withRepo(async (existing) => {
      writeClient(existing, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
      const secrets = secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN });
      const results = await syncExchangeClientConfigs({
        roots: [fresh, existing],
        config: settings({ "exchange.serverUrl": "   ", "exchange.label": "lab" }),
        secrets,
      });
      assert.deepStrictEqual(results, { [fresh]: "skipped", [existing]: "written" });
      assert.ok(!fs.existsSync(path.join(fresh, ".aiworkhub", "runtime")), "OFF creates no file");
      assert.deepStrictEqual(readClient(existing), { url: "", label: "lab", token: "", hub_id: HUB_ID });
      assert.deepStrictEqual(secrets.reads, [], "the token is not read while the exchange is off");
    });
  });
});

test("without secret storage the file's own token is kept", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    writeClient(root, { url: "", token: TOKEN, hub_id: HUB_ID });
    const results = await syncExchangeClientConfigs({
      roots: [root],
      config: settings({ "exchange.serverUrl": SERVER_URL }),
      secrets: undefined,
    });
    assert.deepStrictEqual(results, { [root]: "written" });
    assert.deepStrictEqual(readClient(root), { url: SERVER_URL, token: TOKEN, hub_id: HUB_ID, label: "" });
  });
});

test("an uninitialized folder is left alone", async () => {
  await withRepo(async (plain) => {
    const values = { url: SERVER_URL, label: "", token: TOKEN };
    assert.strictEqual(writeExchangeClientConfig(plain, values), "not_initialized");
    assert.ok(!fs.existsSync(path.join(plain, ".aiworkhub")), "no .aiworkhub is created");
  }, { initialized: false });
});

test("a damaged client.json is left alone and reported by cause", { skip: REALPATH_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    for (const [damaged, result] of [["{not json", "existing_invalid_json"], ["[1]", "existing_not_an_object"]]) {
      writeClient(root, damaged);
      const values = { url: SERVER_URL, label: "", token: TOKEN };
      assert.strictEqual(writeExchangeClientConfig(root, values), result);
      assert.strictEqual(fs.readFileSync(clientFile(root), "utf8"), damaged, "never overwritten");
    }
  });
});

test("a url that is not http(s) turns the exchange off instead of keeping the old server", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const bad = { url: "ftp://exchange-host", label: "", token: TOKEN };
    assert.strictEqual(writeExchangeClientConfig(root, bad), "invalid_url");
    assert.ok(!fs.existsSync(clientFile(root)), "no file is created for an unusable url");
    writeClient(root, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
    assert.strictEqual(writeExchangeClientConfig(root, bad), "reset_invalid_url");
    assert.deepStrictEqual(readClient(root), { url: "", label: "", token: "", hub_id: HUB_ID });
    assert.deepStrictEqual(exchangeSyncLogLines({ [root]: "reset_invalid_url" }), [
      "[exchange] client.json reset to off: invalid server URL",
    ]);
    // An empty "?" or "#" is refused like any other query or fragment.
    for (const url of [`${SERVER_URL}/?`, `${SERVER_URL}#`]) {
      assert.strictEqual(writeExchangeClientConfig(root, { url, label: "", token: TOKEN }), "reset_invalid_url");
    }
  });
});

test("the token command stores the masked entry in secret storage and client.json follows", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const prompts = [];
    let answer = ` ${TOKEN} `;
    fakeVscode.window.showInputBox = async (options) => {
      prompts.push(options);
      return answer;
    };
    fakeVscode.workspace.workspaceFolders = [{ uri: { fsPath: root } }];
    fakeVscode.workspace.getConfiguration = () => settings({ "exchange.serverUrl": SERVER_URL });
    const secrets = secretStore();
    try {
      assert.strictEqual(await setExchangeTokenCommand({ secrets }), "stored");
      assert.strictEqual(prompts[0].password, true);
      assert.strictEqual(prompts[0].validateInput(TOKEN), null);
      assert.strictEqual(prompts[0].validateInput(""), null);
      assert.strictEqual(typeof prompts[0].validateInput("too short"), "string");
      assert.strictEqual(secrets.entries[EXCHANGE_TOKEN_SECRET_KEY], TOKEN);
      assert.strictEqual(readClient(root).token, TOKEN);
      assert.match(readClient(root).url, /^http:\/\/exchange-host:9$/);

      answer = "";
      assert.strictEqual(await setExchangeTokenCommand({ secrets }), "removed");
      assert.ok(!(EXCHANGE_TOKEN_SECRET_KEY in secrets.entries));
      assert.strictEqual(readClient(root).token, "");

      answer = undefined;
      assert.strictEqual(await setExchangeTokenCommand({ secrets }), "cancelled");
      assert.strictEqual(await setExchangeTokenCommand({}), "secrets_unavailable");
    } finally {
      fakeVscode.window.showInputBox = async () => undefined;
      fakeVscode.workspace.workspaceFolders = [];
      fakeVscode.workspace.getConfiguration = defaultConfiguration;
    }
  });
});

test("the URL and token predicates answer the shared fixture exactly as the Python client does", () => {
  // tests/fixtures/exchange_url_cases.json is the one table: tests/test_exchange_client_nf02841.py
  // asserts the same rows against exchange_client._base_url and its token rule. A token
  // row may carry `repeat`: its token is the text repeated that many times.
  const urls = FIXTURE_CASES.filter((row) => "url" in row);
  const tokens = FIXTURE_CASES.filter((row) => "token" in row);
  assert.ok(urls.length > 0 && tokens.length > 0);
  assert.strictEqual(urls.length + tokens.length, FIXTURE_CASES.length);
  for (const row of urls) {
    assert.strictEqual(exchangeUrlUsable(row.url), row.valid, `url ${JSON.stringify(row.url)}`);
  }
  for (const row of tokens) {
    const token = row.token.repeat(row.repeat || 1);
    assert.strictEqual(exchangeTokenValid(token), row.valid, `token of length ${token.length}`);
  }
});

test("a folder added after activation gets its client.json from the folder-change handler", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    fakeVscode.workspace.getConfiguration = () => settings({ "exchange.serverUrl": SERVER_URL, "exchange.label": "lab" });
    const secrets = secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN });
    try {
      assert.strictEqual(await exchangeWorkspaceFoldersChanged({ secrets }, { added: [], removed: [] }), null);
      const results = await exchangeWorkspaceFoldersChanged(
        { secrets },
        { added: [{ uri: { fsPath: root } }], removed: [] },
      );
      assert.deepStrictEqual(results, { [root]: "written" });
      assert.deepStrictEqual(readClient(root), { url: SERVER_URL, label: "lab", token: TOKEN });
    } finally {
      fakeVscode.workspace.getConfiguration = defaultConfiguration;
    }
  });
});

test("a link under the exchange directory is never written through", async (t) => {
  await withRepo(async (root) => {
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "nf02841-outside-"));
    try {
      fs.mkdirSync(path.join(root, ".aiworkhub", "runtime"));
      try {
        // A junction on win32 (no privilege needed), a directory symlink elsewhere.
        fs.symlinkSync(outside, path.join(root, ".aiworkhub", "runtime", "exchange"), "junction");
      } catch (err) {
        t.skip(`sandbox_capability_denied:symlink:${err && err.code}`);
        return;
      }
      const values = { url: SERVER_URL, label: "", token: TOKEN };
      assert.strictEqual(writeExchangeClientConfig(root, values), "unsafe_path");
      assert.deepStrictEqual(fs.readdirSync(outside), [], "nothing lands at the link's target");
      assert.deepStrictEqual(exchangeSyncLogLines({ [root]: "unsafe_path" }), [
        "[exchange] client.json not written: unsafe path",
      ]);
    } finally {
      fs.rmSync(outside, { recursive: true, force: true });
    }
  });
});

test("the sync logs a reset to off and an unsafe path by name, every other code in one line", () => {
  assert.deepStrictEqual(
    exchangeSyncLogLines({ a: "written", b: "skipped", c: "not_initialized", d: "superseded" }),
    [],
  );
  assert.deepStrictEqual(
    exchangeSyncLogLines({
      a: "reset_invalid_url", b: "unsafe_path", c: "EACCES", d: "acl_failed:icacls_exit_5", e: "unsafe_path",
    }),
    [
      "[exchange] client.json not written: unsafe path",
      "[exchange] client.json reset to off: invalid server URL",
      "[exchange] client.json not updated: EACCES, acl_failed:icacls_exit_5",
    ],
  );
});

test("the client file vocabulary is the Python client's, as the shared fixture records it", () => {
  // tests/test_exchange_client_nf02841.py asserts exchange_client's own constants against
  // the same record, so the two writers of client.json cannot drift apart.
  const vocabulary = FIXTURE.client_file;
  assert.deepStrictEqual([...EXCHANGE_DIR_PARTS], vocabulary.dir_parts);
  assert.strictEqual(EXCHANGE_CLIENT_FILE_NAME, vocabulary.name);
  assert.strictEqual(EXCHANGE_CLIENT_MAX_BYTES, vocabulary.max_bytes);
  assert.strictEqual(EXCHANGE_CLIENT_FILE_MODE, vocabulary.file_mode);
  assert.strictEqual(EXCHANGE_CLIENT_FILE_MODE, 0o600);
  assert.strictEqual(EXCHANGE_ACL_TIMEOUT_MS, vocabulary.acl_timeout_seconds * 1000);
});

test("an ON sync still awaiting its token never writes over a later OFF sync", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    writeClient(root, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
    let releaseToken;
    const tokenGate = new Promise((resolve) => {
      releaseToken = resolve;
    });
    const lateSecrets = {
      get: async () => {
        await tokenGate;
        return TOKEN;
      },
    };
    const on = syncExchangeClientConfigs({
      roots: [root],
      config: settings({ "exchange.serverUrl": SERVER_URL, "exchange.label": "lab" }),
      secrets: lateSecrets,
    });
    const off = await syncExchangeClientConfigs({
      roots: [root],
      config: settings({ "exchange.serverUrl": "" }),
      secrets: lateSecrets,
    });
    assert.deepStrictEqual(off, { [root]: "written" });
    releaseToken();
    assert.deepStrictEqual(await on, { [root]: "superseded" });
    assert.deepStrictEqual(readClient(root), { url: "", label: "", token: "", hub_id: HUB_ID });
  });
});

test("a failing owner-only step writes no token and leaves no temp file, on every platform", { skip: REALPATH_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const seen = [];
    const previous = setExchangeAclStepForTest((tmp) => {
      seen.push(fs.readFileSync(tmp, "utf8"));
      return "injected_cause";
    });
    let results;
    try {
      results = await syncExchangeClientConfigs({
        roots: [root],
        config: settings({ "exchange.serverUrl": SERVER_URL }),
        secrets: secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN }),
      });
    } finally {
      setExchangeAclStepForTest(previous);
    }
    assert.ok(results[root].startsWith("acl_failed:"), results[root]);
    assert.deepStrictEqual(results, { [root]: "acl_failed:injected_cause" });
    assert.deepStrictEqual(seen, [""], "the step ran on the still-empty temp file");
    assert.deepStrictEqual(fs.readdirSync(path.dirname(clientFile(root))), [], "temp deleted, no client.json");
    assert.deepStrictEqual(filesHolding(root, TOKEN), [], "no token on disk");
    assert.deepStrictEqual(exchangeSyncLogLines(results), [
      "[exchange] client.json not updated: acl_failed:injected_cause",
    ]);
  });
});

test("a sync that changes nothing rewrites nothing: no temp file, owner-only step or rename", { skip: REALPATH_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const steps = [];
    const previous = setExchangeAclStepForTest((tmp) => {
      steps.push(path.basename(tmp));
      return null;
    });
    const sync = (label) => syncExchangeClientConfigs({
      roots: [root],
      config: settings({ "exchange.serverUrl": SERVER_URL, "exchange.label": label }),
      secrets: secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN }),
    });
    try {
      // Equal parsed content in other bytes (compact JSON) is left exactly as it is.
      writeClient(root, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
      const compact = fs.readFileSync(clientFile(root), "utf8");
      assert.deepStrictEqual(await sync("lab"), { [root]: "unchanged" });
      assert.strictEqual(fs.readFileSync(clientFile(root), "utf8"), compact, "not rewritten");
      assert.deepStrictEqual(steps, [], "no temp file reached the owner-only step");
      assert.deepStrictEqual(exchangeSyncLogLines({ [root]: "unchanged" }), [], "a quiet result");
      // A changed label is written once; syncing the same settings again changes nothing.
      assert.deepStrictEqual(await sync("lab 2"), { [root]: "written" });
      assert.strictEqual(steps.length, 1);
      const written = fs.readFileSync(clientFile(root), "utf8");
      assert.deepStrictEqual(await sync("lab 2"), { [root]: "unchanged" });
      assert.strictEqual(steps.length, 1, "the unchanged sync ran no owner-only step");
      assert.strictEqual(fs.readFileSync(clientFile(root), "utf8"), written);
      assert.deepStrictEqual(readClient(root), { url: SERVER_URL, label: "lab 2", token: TOKEN, hub_id: HUB_ID });
      assert.deepStrictEqual(fs.readdirSync(path.dirname(clientFile(root))), ["client.json"], "no temp file left");
    } finally {
      setExchangeAclStepForTest(previous);
    }
  });
});

test(
  "on win32 client.json carries one explicit ACE, for the current user, and nothing inherited",
  { skip: (POSIX && "POSIX: the 0o600 mode assertions cover owner-only") || WRITE_LANE_SKIP },
  async () => {
    await withRepo(async (root) => {
      const results = await syncExchangeClientConfigs({
        roots: [root],
        config: settings({ "exchange.serverUrl": SERVER_URL }),
        secrets: secretStore({ [EXCHANGE_TOKEN_SECRET_KEY]: TOKEN }),
      });
      assert.deepStrictEqual(results, { [root]: "written" });
      const listed = childProcess.execFileSync(
        path.join(process.env.SystemRoot, "System32", "icacls.exe"),
        ["client.json"],
        { cwd: path.dirname(clientFile(root)), encoding: "utf8", windowsHide: true, timeout: 30000 },
      );
      const aces = listed
        .replace("client.json", "")
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter((line) => line.includes(":("));
      assert.ok(aces.length > 0 && !listed.includes("(I)"), listed);
      const user = os.userInfo().username.toLowerCase();
      for (const ace of aces) {
        const principal = ace.split(":(")[0].toLowerCase();
        assert.ok(principal === user || principal.endsWith(`\\${user}`), listed);
      }
      assert.deepStrictEqual(fs.readdirSync(path.dirname(clientFile(root))), ["client.json"]);
    });
  },
);
