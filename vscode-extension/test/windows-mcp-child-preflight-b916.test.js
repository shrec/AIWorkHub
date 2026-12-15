// B916: Windows MCP child interpreter preflight tests.
//
// Strategy: real fs + real child_process.spawnSync; each "Python" stub is a
// tiny per-file node script whose exit code and stderr are baked into the
// script body.  Only vscode is mocked (via Module._load, before extension.js
// executes) -- builtins fs/child_process remain real so venv stubs test the
// true preflight code path.

"use strict";

const { test, describe, beforeEach, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const childProcess = require("node:child_process");

// ── Mock vscode before extension.js loads ────────────────────────────────
const Module = require("module");
// Per-test pythonPath seen by the mocked vscode configuration; "" keeps the default.
let configuredPythonPath = "";
const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "vscode") {
    return {
      workspace: {
        getConfiguration: () => ({ get: () => configuredPythonPath }),
        workspaceFolders: [],
      },
      window: {
        createOutputChannel: () => ({
          appendLine: () => { },
          show: () => { },
          dispose: () => { },
        }),
        showInformationMessage: () => { },
        showQuickPick: () => Promise.resolve(null),
      },
      Uri: { file: (p) => ({ fsPath: p, toString: () => p }) },
      EventEmitter: class {},
      CancellationTokenSource: class {},
      ProgressLocation: { Notification: 15 },
    };
  }
  return origLoad.apply(this, arguments);
};

const { __testInternals } = require("../extension.js");
const findPythonCommand = __testInternals.findPythonCommand;
const findPythonCommandForLaunch = __testInternals.findPythonCommandForLaunch;
const _preflightPythonCandidate = __testInternals._preflightPythonCandidate;
const _buildPreflightDiagnostic = __testInternals._buildPreflightDiagnostic;

// ── Helpers ──────────────────────────────────────────────────────────────

/** Write a node script whose behaviour is baked into the file body. */
function writePythonStub(filePath, exitCode, stderrText) {
  // Absolute interpreter keeps these fixtures independent of PATH so the
  // two all-fallback-failure tests can deliberately hide host Python.  The
  // release workflow installs aiworkhub before running extension tests;
  // without this isolation its real `python` becomes a valid fallback and
  // correctly returns no diagnostic, making the negative test environment-
  // dependent.
  const lines = [`#!${process.execPath}`];
  // Ignore -c "import ..." args -- just exit with the baked code.
  if (stderrText) {
    lines.push(`process.stderr.write(${JSON.stringify(String(stderrText))});`);
  }
  lines.push(`process.exit(${Number(exitCode)});`);
  fs.writeFileSync(filePath, lines.join("\n") + "\n", { mode: 0o755 });
}

/** Create a .venv or venv tree under root with Scripts/python.exe. */
function createWindowsVenv(root, venvName, exitCode, stderr) {
  const scriptsDir = path.join(root, venvName, "Scripts");
  fs.mkdirSync(scriptsDir, { recursive: true });
  writePythonStub(path.join(scriptsDir, "python.exe"), exitCode, stderr);
}

/** Temp project root under os.tmpdir(). */
function createTempRoot() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "b916-"));
  const root = path.join(base, "project");
  fs.mkdirSync(root, { recursive: true });
  return {
    root,
    rm() { try { fs.rmSync(base, { recursive: true, force: true }); } catch (_) {} },
  };
}

// ── Low-level: _preflightPythonCandidate ─────────────────────────────────

// These fixtures are executable Node scripts carrying a Python-like filename.
// They deliberately simulate Windows candidate paths while running on a POSIX
// host; native Windows cannot execute a shebang script named ``python.exe``.
const posixStubOnly = process.platform === "win32"
  ? "POSIX executable-stub fixture; native Windows has a real-interpreter smoke below"
  : false;

describe("_preflightPythonCandidate", { skip: posixStubOnly }, () => {
  let tmp;
  beforeEach(() => { tmp = createTempRoot(); });
  afterEach(() => tmp.rm());

  test("ok when child exits 0", () => {
    const stub = path.join(tmp.root, "good");
    writePythonStub(stub, 0);
    const r = _preflightPythonCandidate(stub, []);
    assert.ok(r.ok);
  });

  test("not ok with exitCode on non-zero exit", () => {
    // Use a temp stub that exits 3 (avoids node -e/-c conflict).
    const stub = path.join(tmp.root, "bad");
    writePythonStub(stub, 3, "some error output");
    const r = _preflightPythonCandidate(stub, []);
    assert.ok(!r.ok);
    assert.equal(r.exitCode, 3);
  });

  test("error on spawn failure", () => {
    const r = _preflightPythonCandidate("/nonexistent/xyzzy_no_such_file_42", []);
    assert.ok(!r.ok);
    assert.ok(r.error && r.error.length > 0);
  });
});

// ── Sanitisation ─────────────────────────────────────────────────────────

describe("sanitisation", { skip: posixStubOnly }, () => {
  test("redacts 24+ char tokens in stderr", () => {
    const stub = path.join(os.tmpdir(), "b916-sanitise-stub");
    writePythonStub(stub, 1, "err: x_abcdefghijklmnopqrstuvwx_01 extra");
    try {
      const r = _preflightPythonCandidate(stub, []);
      assert.ok(r.stderrTail.includes("[REDACTED]"));
      assert.ok(!r.stderrTail.includes("x_abcdefghij"));
    } finally {
      try { fs.unlinkSync(stub); } catch (_) {}
    }
  });
});

// ── _buildPreflightDiagnostic ────────────────────────────────────────────

describe("_buildPreflightDiagnostic", () => {
  test("empty for [] or all-ok", () => {
    assert.equal(_buildPreflightDiagnostic([]), "");
    assert.equal(_buildPreflightDiagnostic([{ ok: true, candidate: "py" }]), "");
  });

  test("includes failed, omits ok", () => {
    const d = _buildPreflightDiagnostic([
      { ok: false, candidate: "a", exitCode: 1, stderrTail: "E1" },
      { ok: true, candidate: "b" },
      { ok: false, candidate: "c", error: "ENOENT" },
    ]);
    assert.ok(d.includes("Python interpreter preflight diagnostics"));
    assert.ok(d.includes("a:") && d.includes("E1"));
    assert.ok(d.includes("c:") && d.includes("ENOENT"));
    assert.ok(!d.includes("b:"), "ok candidate should not appear");
  });

  test("caps at ~1200 chars", () => {
    const diags = Array.from({ length: 30 }, (_, i) => ({
      ok: false, candidate: `py${i}`, stderrTail: "X".repeat(200),
    }));
    const r = _buildPreflightDiagnostic(diags);
    assert.ok(r.length <= 1300, `got ${r.length}`);
    assert.ok(r.includes("truncated"));
  });
});

// ── Linux non-regression ─────────────────────────────────────────────────

describe("findPythonCommand (Linux)", () => {
  const orig = process.platform;
  beforeEach(() => { Object.defineProperty(process, "platform", { value: "linux" }); });
  afterEach(() => { Object.defineProperty(process, "platform", { value: orig }); });

  test("existence-based selection keeps bare python3 when PATH has it", () => {
    const bin = path.join(os.tmpdir(), "b916-posix-bin");
    const seams = { env: { PATH: bin }, homedir: "", storageDir: "", existsSync: (p) => p === path.join(bin, "python3") };
    const r = findPythonCommand("/nonexistent/path/99", { seams });
    assert.equal(r.command, "python3");
    assert.deepEqual(r.argsPrefix, []);
  });

  test("no python3 anywhere is python_not_found, never an unverified python3", () => {
    const seams = { env: { PATH: "" }, homedir: "", storageDir: "", existsSync: () => false };
    const r = findPythonCommand("/nonexistent/path/99", { seams });
    assert.equal(r.command, null);
    assert.match(r.reason, /^python_not_found:/);
  });
});

// ── Windows findPythonCommand (real temp dirs, real spawnSync) ───────────

describe("findPythonCommand (Windows)", { skip: posixStubOnly }, () => {
  const orig = process.platform;
  let tmp;

  beforeEach(() => {
    Object.defineProperty(process, "platform", { value: "win32" });
    tmp = createTempRoot();
  });
  afterEach(() => {
    Object.defineProperty(process, "platform", { value: orig });
    try { tmp.rm(); } catch (_) {}
  });

  test("selects .venv when preflight passes", () => {
    createWindowsVenv(tmp.root, ".venv", 0);
    const r = findPythonCommand(tmp.root);
    assert.ok(r.command.includes(".venv"), `got ${r.command}`);
    assert.equal(r.preflightDiagnostic, null);
  });

  test("falls back to venv when .venv broken", () => {
    createWindowsVenv(tmp.root, ".venv", 1, "ImportError: aiworkhub.server");
    createWindowsVenv(tmp.root, "venv", 0);
    const r = findPythonCommand(tmp.root);
    assert.ok(r.command.includes("venv") && !r.command.includes(".venv"),
      `got ${r.command}`);
    assert.equal(r.preflightDiagnostic, null);
  });

  test("falls back to system when both repo venvs broken", () => {
    createWindowsVenv(tmp.root, ".venv", 1, "ImportError");
    createWindowsVenv(tmp.root, "venv", 1, "ImportError");
    const previousPath = process.env.PATH;
    process.env.PATH = tmp.root;
    let r;
    try {
      r = findPythonCommand(tmp.root);
    } finally {
      process.env.PATH = previousPath;
    }
    // NF-2026-02716: no verified interpreter -- named reason plus diagnostic.
    assert.equal(r.command, null);
    assert.match(r.reason, /^python_not_found:/);
    assert.ok(r.preflightDiagnostic && r.preflightDiagnostic.length > 0,
      "expected diagnostic");
    const diag = r.preflightDiagnostic;
    assert.ok(diag.includes("Python interpreter preflight diagnostics"), diag);
    assert.ok(diag.includes(".venv") || diag.includes("venv"), diag);
  });

  test("path with spaces", () => {
    const spaced = path.join(tmp.root, "my project with spaces");
    fs.mkdirSync(spaced, { recursive: true });
    createWindowsVenv(spaced, ".venv", 0);
    const r = findPythonCommand(spaced);
    assert.ok(r.command.includes(".venv"), `got ${r.command}`);
    assert.equal(r.preflightDiagnostic, null);
  });

  test("bounded diagnostic when every candidate fails", () => {
    createWindowsVenv(tmp.root, ".venv", 1, "ImportError: cannot import aiworkhub");
    createWindowsVenv(tmp.root, "venv", 127, "some other error");
    const previousPath = process.env.PATH;
    process.env.PATH = tmp.root;
    let r;
    try {
      r = findPythonCommand(tmp.root);
    } finally {
      process.env.PATH = previousPath;
    }
    assert.equal(r.command, null, "a venv that fails preflight is never launched");
    assert.ok(r.preflightDiagnostic);
    assert.ok(r.preflightDiagnostic.length <= 1300);
    assert.ok(r.preflightDiagnostic.includes(".venv") || r.preflightDiagnostic.includes("venv"));
  });
});

test("Windows configuration resolution skips synchronous preflight", () => {
  const originalPlatform = process.platform;
  const originalSpawnSync = childProcess.spawnSync;
  let spawnCalls = 0;
  Object.defineProperty(process, "platform", { value: "win32" });
  childProcess.spawnSync = () => {
    spawnCalls += 1;
    throw new Error("configuration resolution must not spawn");
  };
  const hostless = { env: {}, homedir: "", storageDir: "" };
  const pathBin = path.join(os.tmpdir(), "b916-path-bin");
  try {
    // NF-2026-02716: nothing verified on disk/PATH is a named reason, never `py`.
    const missing = findPythonCommand("C:\\missing-repository", { preflight: false, seams: hostless });
    assert.equal(missing.command, null);
    assert.match(missing.reason, /^python_not_found:/);
    // The bare py launcher is kept only when PATH really carries it.
    const launcher = findPythonCommand("C:\\missing-repository", {
      preflight: false,
      seams: { ...hostless, env: { PATH: pathBin }, existsSync: (p) => p === path.join(pathBin, "py.exe") },
    });
    assert.equal(launcher.command, "py");
    assert.deepEqual(launcher.argsPrefix, ["-3"]);
    assert.equal(spawnCalls, 0);
  } finally {
    childProcess.spawnSync = originalSpawnSync;
    Object.defineProperty(process, "platform", { value: originalPlatform });
  }
});

test("Windows launch preflight yields the extension-host event loop", async () => {
  const originalPlatform = process.platform;
  const originalSpawnSync = childProcess.spawnSync;
  const originalExecFile = childProcess.execFile;
  let eventLoopYielded = false;
  let spawnCalls = 0;
  let execCalls = 0;
  Object.defineProperty(process, "platform", { value: "win32" });
  childProcess.spawnSync = () => {
    spawnCalls += 1;
    throw new Error("launch resolution must not block");
  };
  childProcess.execFile = (command, args, options, callback) => {
    execCalls += 1;
    setImmediate(() => callback(null, "", ""));
  };
  setImmediate(() => { eventLoopYielded = true; });
  try {
    const resolved = await findPythonCommandForLaunch("C:\\missing-repository");
    assert.equal(resolved.command, "py");
    assert.deepEqual(resolved.argsPrefix, ["-3"]);
    assert.equal(spawnCalls, 0);
    assert.equal(execCalls, 1);
    assert.equal(eventLoopYielded, true);
  } finally {
    childProcess.execFile = originalExecFile;
    childProcess.spawnSync = originalSpawnSync;
    Object.defineProperty(process, "platform", { value: originalPlatform });
  }
});

test("concurrent Windows launch resolutions share one in-flight preflight", async () => {
  const originalPlatform = process.platform;
  const originalExecFile = childProcess.execFile;
  const spawned = [];
  Object.defineProperty(process, "platform", { value: "win32" });
  childProcess.execFile = (command, _args, _options, callback) => {
    spawned.push(command);
    setImmediate(() => callback(null, "", ""));
  };
  try {
    const root = "C:\\shared-launch-b916";
    const [first, second] = await Promise.all([
      findPythonCommandForLaunch(root),
      findPythonCommandForLaunch(root),
    ]);
    assert.deepEqual(spawned, ["py"]);
    assert.equal(first.command, "py");
    assert.deepEqual(second, first);
  } finally {
    childProcess.execFile = originalExecFile;
    Object.defineProperty(process, "platform", { value: originalPlatform });
  }
});

test("settled Windows launch resolution is not cached, including after failure", async () => {
  const originalPlatform = process.platform;
  const originalExecFile = childProcess.execFile;
  const spawned = [];
  let outcome = "fail";
  Object.defineProperty(process, "platform", { value: "win32" });
  // NF-2026-02716: host discovery (registry, %LOCALAPPDATA%, uv, globalStorage)
  // is neutralised so only the py/python preflights reach execFile.
  __testInternals.setPythonDiscoverySeamsForTest({
    env: {},
    homedir: "",
    storageDir: "",
    execAsync: async () => ({ ok: false, stdout: "", error: "discovery_disabled" }),
  });
  childProcess.execFile = (command, _args, _options, callback) => {
    spawned.push(command);
    setImmediate(() => {
      if (outcome === "fail") callback(new Error("spawn py ENOENT"), "", "");
      else callback(null, "", "");
    });
  };
  try {
    const root = "C:\\settled-launch-b916";
    const failed = await findPythonCommandForLaunch(root);
    assert.equal(spawned.length, 2, "py and python both spawn when both fail");
    assert.equal(failed.command, null, "a failed launcher is never returned as the last candidate");
    assert.match(failed.reason, /^python_not_found:/);
    assert.ok(failed.preflightDiagnostic, "failure keeps its diagnostic");
    outcome = "ok";
    const recovered = await findPythonCommandForLaunch(root);
    assert.equal(spawned.length, 3, "a call after failure spawns again");
    assert.equal(recovered.command, "py");
    assert.equal(recovered.preflightDiagnostic, null);
    await findPythonCommandForLaunch(root);
    assert.equal(spawned.length, 4, "a call after success spawns again");
  } finally {
    __testInternals.setPythonDiscoverySeamsForTest(null);
    childProcess.execFile = originalExecFile;
    Object.defineProperty(process, "platform", { value: originalPlatform });
  }
});

test("different Windows launch roots or pythonPath values do not share a preflight", async () => {
  const originalPlatform = process.platform;
  const originalExecFile = childProcess.execFile;
  const spawned = [];
  const tmp = createTempRoot();
  const pyA = path.join(tmp.root, "a-python.exe");
  const pyB = path.join(tmp.root, "b-python.exe");
  writePythonStub(pyA, 0);
  writePythonStub(pyB, 0);
  Object.defineProperty(process, "platform", { value: "win32" });
  childProcess.execFile = (command, _args, _options, callback) => {
    spawned.push(command);
    setImmediate(() => callback(null, "", ""));
  };
  try {
    await Promise.all([
      findPythonCommandForLaunch("C:\\root-left-b916"),
      findPythonCommandForLaunch("C:\\root-right-b916"),
    ]);
    assert.equal(spawned.length, 2, "different roots never share a preflight");
    configuredPythonPath = pyA;
    const pendingA = findPythonCommandForLaunch("C:\\same-root-b916");
    configuredPythonPath = pyB;
    const pendingB = findPythonCommandForLaunch("C:\\same-root-b916");
    const [resolvedA, resolvedB] = await Promise.all([pendingA, pendingB]);
    assert.equal(resolvedA.command, pyA);
    assert.equal(resolvedB.command, pyB);
    assert.deepEqual(spawned.slice(2), [pyA, pyB]);
  } finally {
    configuredPythonPath = "";
    childProcess.execFile = originalExecFile;
    Object.defineProperty(process, "platform", { value: originalPlatform });
    tmp.rm();
  }
});

test(
  "native Windows resolves and preflights the installed system Python",
  { skip: process.platform !== "win32" },
  (t) => {
    // Piped-stdio spawnSync livelocks libuv in the windows_appcontainer sandbox; probe it pipe-free first.
    const probe = childProcess.spawnSync(
      process.execPath,
      ["-e", "require('child_process').spawnSync(process.execPath, ['-e', ''], { stdio: 'pipe', timeout: 30000 })"],
      { stdio: "ignore", timeout: 60000, shell: false },
    );
    if (probe.error || probe.status !== 0) {
      const reason = `pipe-stdio child spawn did not complete (status=${probe.status}, signal=${probe.signal}, error=${probe.error && probe.error.code}); libuv pipe livelock in this sandbox, real-interpreter preflight cannot run`;
      t.skip(reason);
      console.log(`SKIP native Windows system Python preflight: ${reason}`);
      return;
    }
    const repoRoot = path.resolve(__dirname, "..", "..");
    const resolved = findPythonCommand(repoRoot);
    if (!resolved.command) {
      // NF-2026-02716: no interpreter verified on this host is a named reason, not a py fallback.
      assert.match(resolved.reason, /^python_not_found:/);
      t.skip(`no verified interpreter on this host: ${resolved.reason}`);
      return;
    }
    const preflight = _preflightPythonCandidate(resolved.command, resolved.argsPrefix || []);
    // Skippable only when the interpreter spawned and its sole failure is the missing aiworkhub module.
    const missingAiworkhubOnly = !preflight.ok
      && preflight.error === undefined
      && Number.isInteger(preflight.exitCode)
      && typeof preflight.stderrTail === "string"
      && /No module named '?aiworkhub/.test(preflight.stderrTail);
    if (missingAiworkhubOnly) {
      const candidate = [resolved.command, ...(resolved.argsPrefix || [])].join(" ");
      const reason = `resolved interpreter "${candidate}" spawned (exit ${preflight.exitCode}) but the aiworkhub module is not installed in this environment`;
      t.skip(reason);
      console.log(`SKIP native Windows system Python preflight: ${reason}`);
      return;
    }
    assert.ok(preflight.ok, JSON.stringify({ resolved, preflight }));
  },
);

// ── NF-2026-01986: preflight deadline and distinct timeout diagnostic ────

describe("preflight timeout (NF-2026-01986)", () => {
  const preflightTimeoutMs = __testInternals.preflightTimeoutMs;
  const ENV = __testInternals.PYTHON_PREFLIGHT_TIMEOUT_ENV;
  const DEFAULT = __testInternals.DEFAULT_PYTHON_PREFLIGHT_TIMEOUT_MS;
  const _preflightPythonCandidateAsync = __testInternals._preflightPythonCandidateAsync;
  let savedEnv;
  beforeEach(() => { savedEnv = process.env[ENV]; delete process.env[ENV]; });
  afterEach(() => {
    if (savedEnv === undefined) delete process.env[ENV];
    else process.env[ENV] = savedEnv;
  });

  test("named default is at least 120000 ms", () => {
    assert.equal(ENV, "AIWORKHUB_PYTHON_PREFLIGHT_TIMEOUT_MS");
    assert.ok(DEFAULT >= 120000, `got ${DEFAULT}`);
    assert.equal(preflightTimeoutMs(undefined), DEFAULT);
  });

  test("env override is validated", () => {
    assert.equal(preflightTimeoutMs("250000"), 250000);
    for (const bad of ["0", "-5", "12.5", "abc", "1e9", " 100", "99999999999999999999"]) {
      assert.equal(preflightTimeoutMs(bad), DEFAULT, `value ${JSON.stringify(bad)}`);
    }
  });

  test("sync preflight passes the deadline and reports ETIMEDOUT distinctly", () => {
    const originalSpawnSync = childProcess.spawnSync;
    process.env[ENV] = "180000";
    let seenTimeout;
    childProcess.spawnSync = (_command, _args, options) => {
      seenTimeout = options.timeout;
      const error = new Error("spawnSync python ETIMEDOUT");
      error.code = "ETIMEDOUT";
      return { error, status: null, signal: "SIGTERM" };
    };
    try {
      const r = _preflightPythonCandidate("slow-python", []);
      assert.equal(seenTimeout, 180000);
      assert.equal(r.ok, false);
      assert.equal(r.timedOut, true);
      assert.equal(r.error, "preflight_timeout:180000");
      assert.equal(r.exitCode, undefined);
      const diag = _buildPreflightDiagnostic([r]);
      assert.ok(diag.includes("preflight_timeout:180000"), diag);
    } finally {
      childProcess.spawnSync = originalSpawnSync;
    }
  });

  test("sync preflight uses the default deadline when the env is absent", () => {
    const originalSpawnSync = childProcess.spawnSync;
    let seenTimeout;
    childProcess.spawnSync = (_command, _args, options) => {
      seenTimeout = options.timeout;
      return { error: undefined, status: 0, signal: null };
    };
    try {
      const r = _preflightPythonCandidate("fast-python", []);
      assert.equal(r.ok, true);
      assert.equal(seenTimeout, DEFAULT);
    } finally {
      childProcess.spawnSync = originalSpawnSync;
    }
  });

  test("non-timeout spawn error stays a generic error", () => {
    const originalSpawnSync = childProcess.spawnSync;
    childProcess.spawnSync = () => {
      const error = new Error("spawnSync python ENOENT");
      error.code = "ENOENT";
      return { error, status: null, signal: null };
    };
    try {
      const r = _preflightPythonCandidate("missing-python", []);
      assert.equal(r.ok, false);
      assert.equal(r.timedOut, undefined);
      assert.ok(r.error.includes("ENOENT"));
    } finally {
      childProcess.spawnSync = originalSpawnSync;
    }
  });

  test("async preflight reports a killed-on-deadline child as preflight_timeout", async () => {
    const originalExecFile = childProcess.execFile;
    let seenTimeout;
    childProcess.execFile = (_command, _args, options, callback) => {
      seenTimeout = options.timeout;
      const err = new Error("Command failed");
      err.killed = true;
      err.signal = "SIGTERM";
      err.code = null;
      setImmediate(() => callback(err, "", ""));
    };
    try {
      const r = await _preflightPythonCandidateAsync("slow-python", []);
      assert.equal(seenTimeout, DEFAULT);
      assert.equal(r.ok, false);
      assert.equal(r.timedOut, true);
      assert.equal(r.error, `preflight_timeout:${DEFAULT}`);
    } finally {
      childProcess.execFile = originalExecFile;
    }
  });
});
