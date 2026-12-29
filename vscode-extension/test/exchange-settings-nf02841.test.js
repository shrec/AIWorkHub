"use strict";

// NF-2026-02841 / NF-2026-02935: the one writer of a repository's own
// .aiworkhub/runtime/exchange/client.json -- the only home of that repository's
// exchange url, label and token, never a VS Code setting or SecretStorage --
// merges only the keys it is given, keeps the Python client's hub_id and every
// other key, refuses a value the Python client would refuse before anything is
// read or written, and writes atomically, owner-only and only inside a real
// exchange directory. Its URL and token rules answer the shared fixture as the
// Python client does. The dashboard and token-command paths are covered by
// exchange-dashboard-settings-nf02935.test.js.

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
  writeExchangeClientConfig,
  exchangeUrlUsable,
  exchangeTokenValid,
  restrictExchangeFileAcl,
  setExchangeAclStepForTest,
  EXCHANGE_DIR_PARTS,
  EXCHANGE_MACHINE_DIR_PARTS,
  EXCHANGE_SHARED_KEY,
  EXCHANGE_CLIENT_FILE_NAME,
  EXCHANGE_CLIENT_FILE_MODE,
  EXCHANGE_CLIENT_MAX_BYTES,
  EXCHANGE_ACL_TIMEOUT_MS,
} = extensionModule.__testInternals;

// The machine file lives under os.homedir() (USERPROFILE on Windows, HOME elsewhere,
// read at call time): point both at a folder of this file's own for the whole file and
// restore them when the process ends, so no test here reads or writes the real home.
const HOME_SANDBOX = fs.mkdtempSync(path.join(os.tmpdir(), "nf02841-home-"));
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

test("writes url, label and token, owner-only on POSIX", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    assert.strictEqual(writeExchangeClientConfig(root, { url: SERVER_URL, label: "lab hub", token: TOKEN }), "written");
    assert.deepStrictEqual(readClient(root), { url: SERVER_URL, label: "lab hub", token: TOKEN });
    if (POSIX) assert.strictEqual(fs.statSync(clientFile(root)).mode & 0o777, 0o600);
    assert.deepStrictEqual(
      fs.readdirSync(path.dirname(clientFile(root))),
      ["client.json"],
      "the temp file was renamed into place",
    );
  });
});

test("merges only the keys it is given: hub_id, untouched fields and every other key are kept", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    writeClient(root, { url: "http://old-host", label: "old", token: TOKEN, hub_id: HUB_ID, note: 1 });
    assert.strictEqual(writeExchangeClientConfig(root, { url: SERVER_URL, label: "" }), "written");
    assert.deepStrictEqual(readClient(root), { url: SERVER_URL, label: "", token: TOKEN, hub_id: HUB_ID, note: 1 });
    const other = `nf02841-${"b3".repeat(16)}`;
    assert.strictEqual(writeExchangeClientConfig(root, { token: other }), "written");
    assert.deepStrictEqual(readClient(root), { url: SERVER_URL, label: "", token: other, hub_id: HUB_ID, note: 1 });
    // A key given as undefined is not given at all.
    assert.strictEqual(writeExchangeClientConfig(root, { url: undefined, label: undefined, token: undefined }), "unchanged");
    if (POSIX) assert.strictEqual(fs.statSync(clientFile(root)).mode & 0o777, 0o600);
  });
});

test("an empty url turns an existing file off and keeps its token; nothing to store creates nothing", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (fresh) => {
    await withRepo(async (existing) => {
      writeClient(existing, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
      assert.strictEqual(writeExchangeClientConfig(fresh, { url: "", label: "" }), "skipped");
      assert.strictEqual(writeExchangeClientConfig(fresh, { token: "" }), "skipped");
      assert.ok(!fs.existsSync(path.join(fresh, ".aiworkhub", "runtime")), "nothing to store creates no file");
      assert.strictEqual(writeExchangeClientConfig(existing, { url: "", label: "lab" }), "written");
      assert.deepStrictEqual(readClient(existing), { url: "", label: "lab", token: TOKEN, hub_id: HUB_ID });
      // An empty token removes the token and nothing else.
      assert.strictEqual(writeExchangeClientConfig(existing, { token: "" }), "written");
      assert.deepStrictEqual(readClient(existing), { url: "", label: "lab", token: "", hub_id: HUB_ID });
    });
  });
});

test("a token may be stored before any url: the Python client reads a missing url as off", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    assert.strictEqual(writeExchangeClientConfig(root, { token: TOKEN }), "written");
    assert.deepStrictEqual(readClient(root), { token: TOKEN });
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

test("a value the Python client would refuse is refused before anything is read or written", async () => {
  await withRepo(async (root) => {
    const bad = { url: "ftp://exchange-host", label: "", token: TOKEN };
    assert.strictEqual(writeExchangeClientConfig(root, bad), "invalid_url");
    assert.ok(!fs.existsSync(path.join(root, ".aiworkhub", "runtime")), "no file is created for an unusable url");
    // An existing file keeps its server: a refused url no longer turns it off.
    const original = JSON.stringify({ url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
    writeClient(root, original);
    // An empty "?" or "#" is refused like any other query or fragment.
    for (const url of ["ftp://exchange-host", `${SERVER_URL}/?`, `${SERVER_URL}#`, 9]) {
      assert.strictEqual(writeExchangeClientConfig(root, { url, label: "lab" }), "invalid_url");
    }
    for (const label of ["x".repeat(65), "lab\nhub", "lab\u0007", null]) {
      assert.strictEqual(writeExchangeClientConfig(root, { label }), "invalid_label");
    }
    for (const token of ["too short", `${TOKEN} `, 7]) {
      assert.strictEqual(writeExchangeClientConfig(root, { url: SERVER_URL, token }), "invalid_token");
    }
    assert.strictEqual(fs.readFileSync(clientFile(root), "utf8"), original, "a refused value never touches the file");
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

test("a link under the exchange directory is never written through", async (t) => {
  await withRepo(async (root) => {
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "nf02841-outside-"));
    try {
      fs.mkdirSync(path.join(root, ".aiworkhub", "runtime"));
      const link = path.join(root, ".aiworkhub", "runtime", "exchange");
      try {
        // A junction on win32 (no privilege needed), a directory symlink elsewhere.
        fs.symlinkSync(outside, link, "junction");
      } catch (err) {
        t.skip(`sandbox_capability_denied:symlink:${err && err.code}`);
        return;
      }
      // Inside the AppContainer lane neither lstat nor the lane's realpath
      // preload reports the junction, so no process there can refuse it.
      if (!fs.lstatSync(link).isSymbolicLink() && fs.realpathSync(link) === path.resolve(link)) {
        t.skip("sandbox_capability_denied:link_not_visible");
        return;
      }
      const values = { url: SERVER_URL, label: "", token: TOKEN };
      assert.strictEqual(writeExchangeClientConfig(root, values), "unsafe_path");
      assert.deepStrictEqual(fs.readdirSync(outside), [], "nothing lands at the link's target");
    } finally {
      fs.rmSync(outside, { recursive: true, force: true });
    }
  });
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
  // One machine file per computer, <home>/.aiworkhub/exchange/client.json, and the key
  // that makes a repository use it.
  assert.strictEqual(EXCHANGE_SHARED_KEY, vocabulary.shared_key);
  assert.deepStrictEqual([...EXCHANGE_MACHINE_DIR_PARTS], vocabulary.machine_dir_parts);
  assert.strictEqual(EXCHANGE_SHARED_KEY, "shared");
  assert.deepStrictEqual([...EXCHANGE_MACHINE_DIR_PARTS], [".aiworkhub", "exchange"]);
});

test("a failing owner-only step writes no token and leaves no temp file, on every platform", { skip: REALPATH_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const seen = [];
    const previous = setExchangeAclStepForTest((tmp) => {
      seen.push(fs.readFileSync(tmp, "utf8"));
      return "injected_cause";
    });
    let result;
    try {
      result = writeExchangeClientConfig(root, { url: SERVER_URL, token: TOKEN });
    } finally {
      setExchangeAclStepForTest(previous);
    }
    assert.strictEqual(result, "acl_failed:injected_cause");
    assert.deepStrictEqual(seen, [""], "the step ran on the still-empty temp file");
    assert.deepStrictEqual(fs.readdirSync(path.dirname(clientFile(root))), [], "temp deleted, no client.json");
    assert.deepStrictEqual(filesHolding(root, TOKEN), [], "no token on disk");
  });
});

test("a write that changes nothing rewrites nothing: no temp file, owner-only step or rename", { skip: REALPATH_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    const steps = [];
    const previous = setExchangeAclStepForTest((tmp) => {
      steps.push(path.basename(tmp));
      return null;
    });
    const write = (label) => writeExchangeClientConfig(root, { url: SERVER_URL, label, token: TOKEN });
    try {
      // Equal parsed content in other bytes (compact JSON) is left exactly as it is.
      writeClient(root, { url: SERVER_URL, label: "lab", token: TOKEN, hub_id: HUB_ID });
      const compact = fs.readFileSync(clientFile(root), "utf8");
      assert.strictEqual(write("lab"), "unchanged");
      assert.strictEqual(fs.readFileSync(clientFile(root), "utf8"), compact, "not rewritten");
      assert.deepStrictEqual(steps, [], "no temp file reached the owner-only step");
      // A changed label is written once; writing the same values again changes nothing.
      assert.strictEqual(write("lab 2"), "written");
      assert.strictEqual(steps.length, 1);
      const written = fs.readFileSync(clientFile(root), "utf8");
      assert.strictEqual(write("lab 2"), "unchanged");
      assert.strictEqual(steps.length, 1, "the unchanged write ran no owner-only step");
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
      assert.strictEqual(writeExchangeClientConfig(root, { url: SERVER_URL, label: "", token: TOKEN }), "written");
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

// ── The machine file and the shared key: the same writer, another folder. ──
const MACHINE_TOKEN = `nf02841-${"c4".repeat(16)}`;
const machineFile = (home) => path.join(home, ...EXCHANGE_MACHINE_DIR_PARTS, EXCHANGE_CLIENT_FILE_NAME);
const writeMachine = (home, updates) => writeExchangeClientConfig(home, updates, EXCHANGE_MACHINE_DIR_PARTS);
const readMachine = (home) => JSON.parse(fs.readFileSync(machineFile(home), "utf8"));

test("the machine file is written under the home folder: url and token, owner-only, other keys kept, no .aiworkhub needed", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (home) => {
    assert.ok(!fs.existsSync(path.join(home, ".aiworkhub")), "the home folder starts without .aiworkhub");
    assert.strictEqual(writeMachine(home, { url: "", token: "" }), "skipped");
    assert.ok(!fs.existsSync(path.join(home, ".aiworkhub")), "nothing to store creates nothing");
    assert.strictEqual(writeMachine(home, { url: SERVER_URL, token: TOKEN }), "written");
    assert.deepStrictEqual(readMachine(home), { url: SERVER_URL, token: TOKEN });
    if (POSIX) assert.strictEqual(fs.statSync(machineFile(home)).mode & 0o777, 0o600);
    assert.deepStrictEqual(fs.readdirSync(path.dirname(machineFile(home))), ["client.json"], "the temp file was renamed into place");
    assert.ok(!fs.existsSync(path.join(home, ".aiworkhub", "runtime")), "the machine folder is not the repository's");
    // Other keys survive a write, and an unchanged write rewrites nothing.
    fs.writeFileSync(machineFile(home), JSON.stringify({ url: SERVER_URL, token: TOKEN, note: 1 }));
    assert.strictEqual(writeMachine(home, { url: "https://other-exchange:8443/hub" }), "written");
    assert.deepStrictEqual(readMachine(home), { url: "https://other-exchange:8443/hub", token: TOKEN, note: 1 });
    assert.strictEqual(writeMachine(home, { url: "https://other-exchange:8443/hub" }), "unchanged");
    // A machine file keeps whatever it holds under "shared": it is only a repository's key.
    fs.writeFileSync(machineFile(home), JSON.stringify({ url: SERVER_URL, shared: "yes" }));
    assert.strictEqual(writeMachine(home, { token: MACHINE_TOKEN }), "written");
    assert.deepStrictEqual(readMachine(home), { url: SERVER_URL, shared: "yes", token: MACHINE_TOKEN });
  }, { initialized: false });
});

test("the machine file's values are checked like a repository's, and no home folder is a named refusal", async () => {
  await withRepo(async (home) => {
    assert.strictEqual(writeMachine(home, { url: "ftp://exchange-host" }), "invalid_url");
    assert.strictEqual(writeMachine(home, { token: "too short" }), "invalid_token");
    assert.strictEqual(writeMachine(home, { shared: "yes" }), "invalid_shared");
    assert.strictEqual(writeMachine("", { url: SERVER_URL }), "machine_unavailable");
    assert.ok(!fs.existsSync(path.join(home, ".aiworkhub")), "a refused value creates nothing");
  }, { initialized: false });
});

test("a damaged machine file is left alone and reported by cause", { skip: REALPATH_LANE_SKIP }, async () => {
  await withRepo(async (home) => {
    fs.mkdirSync(path.dirname(machineFile(home)), { recursive: true });
    for (const [damaged, result] of [["{not json", "existing_invalid_json"], ["[1]", "existing_not_an_object"]]) {
      fs.writeFileSync(machineFile(home), damaged);
      assert.strictEqual(writeMachine(home, { url: SERVER_URL }), result);
      assert.strictEqual(fs.readFileSync(machineFile(home), "utf8"), damaged, "never overwritten");
    }
  }, { initialized: false });
});

test("a link in place of the machine folder is never written through", async (t) => {
  await withRepo(async (home) => {
    const outside = fs.mkdtempSync(path.join(os.tmpdir(), "nf02841-outside-"));
    try {
      const link = path.join(home, ".aiworkhub");
      try {
        fs.symlinkSync(outside, link, "junction");
      } catch (err) {
        t.skip(`sandbox_capability_denied:symlink:${err && err.code}`);
        return;
      }
      if (!fs.lstatSync(link).isSymbolicLink() && fs.realpathSync(link) === path.resolve(link)) {
        t.skip("sandbox_capability_denied:link_not_visible");
        return;
      }
      assert.strictEqual(writeMachine(home, { url: SERVER_URL, token: TOKEN }), "unsafe_path");
      assert.deepStrictEqual(fs.readdirSync(outside), [], "nothing lands at the link's target");
    } finally {
      fs.rmSync(outside, { recursive: true, force: true });
    }
  }, { initialized: false });
});

test("a repository's shared key is a boolean: written as given, a non-boolean refused, an explicit off written", { skip: WRITE_LANE_SKIP }, async () => {
  await withRepo(async (root) => {
    assert.strictEqual(writeExchangeClientConfig(root, { shared: "yes" }), "invalid_shared");
    assert.strictEqual(writeExchangeClientConfig(root, { shared: 1 }), "invalid_shared");
    assert.ok(!fs.existsSync(path.join(root, ".aiworkhub", "runtime")), "a refused value creates nothing");
    // shared:false is a value, so an explicit off is written even with nothing else.
    assert.strictEqual(writeExchangeClientConfig(root, { shared: false, url: "", label: "" }), "written");
    assert.deepStrictEqual(readClient(root), { shared: false, url: "", label: "" });
    assert.strictEqual(writeExchangeClientConfig(root, { shared: true }), "written");
    assert.deepStrictEqual(readClient(root), { shared: true, url: "", label: "" });
    assert.strictEqual(writeExchangeClientConfig(root, { shared: true }), "unchanged");
    // A file whose shared key is not a boolean is left alone, whatever is written to it.
    const original = JSON.stringify({ url: SERVER_URL, shared: "yes", hub_id: HUB_ID });
    writeClient(root, original);
    assert.strictEqual(writeExchangeClientConfig(root, { label: "lab" }), "existing_invalid_shared");
    assert.strictEqual(writeExchangeClientConfig(root, { shared: true }), "existing_invalid_shared");
    assert.strictEqual(fs.readFileSync(clientFile(root), "utf8"), original, "never overwritten");
  });
});
