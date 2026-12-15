"use strict";

// NF-2026-02716: the extension finds or provisions Python itself, and neither
// an MCP launch nor a runtime repair ever falls back to a command it did not
// verify (the old unconditional `py -3` spawned ENOENT on hosts without the
// launcher). Every host input -- platform, env, filesystem, registry, spawn,
// globalStorage -- is an injected seam: no real registry, PATH or interpreter
// is consulted, so the contract is identical on Windows, Linux and macOS CI.

const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const Module = require("node:module");
const childProcess = require("node:child_process");

const fakeVscode = {
  workspace: { workspaceFolders: [], getConfiguration: () => ({ get: () => "" }) },
  window: { createOutputChannel: () => ({ appendLine: () => {}, show: () => {}, dispose: () => {} }) },
  Uri: { file: (p) => ({ fsPath: p, toString: () => p }) },
  EventEmitter: class {},
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let internals;
try {
  internals = require("../extension.js").__testInternals;
} finally {
  Module._load = originalLoad;
}

const ROOT = path.join(path.sep, "work", "project");
const STORAGE = path.join(path.sep, "global-storage", "shrec.aiworkhub");
const BIN = path.join(path.sep, "host", "bin");
const LOCALAPPDATA = "C:\\Users\\dev\\AppData\\Local";
const SYSTEMROOT = "C:\\Windows";
const PYTHON_DIR = path.win32.join(LOCALAPPDATA, "Programs", "Python");
const MEMORY_SCHEMA = "aiworkhub.python_interpreter_memory.v1";
const WINDOWS_VENV = path.join(ROOT, ".venv", "Scripts", "python.exe");

// An in-memory host. `passing` names the interpreters whose preflight succeeds;
// every other preflight fails the way a missing command does.
function fakeHost({
  platform = "win32", files = [], dirs = {}, texts = {}, env = {},
  storageDir = STORAGE, configured = "", passing = [], exec = null,
} = {}) {
  const state = {
    files: new Set(files),
    dirs: new Map(Object.entries(dirs)),
    texts: new Map(Object.entries(texts)),
    passing: new Set(passing),
    preflights: [],
    execs: [],
    removed: [],
  };
  const preflight = (command) => {
    state.preflights.push(command);
    return state.passing.has(command)
      ? { ok: true, candidate: command }
      : { ok: false, candidate: command, error: `spawn ${command} ENOENT` };
  };
  const seams = {
    platform,
    env: { PATH: "", ...env },
    homedir: "",
    storageDir,
    configured,
    existsSync: (candidate) => state.files.has(candidate),
    readdirSync: (dir) => {
      if (!state.dirs.has(dir)) {
        const err = new Error(`ENOENT: ${dir}`);
        err.code = "ENOENT";
        throw err;
      }
      return [...state.dirs.get(dir)];
    },
    readText: (file) => {
      if (!state.texts.has(file)) throw new Error(`ENOENT: ${file}`);
      return state.texts.get(file);
    },
    writeText: (file, text) => { state.texts.set(file, text); },
    removeFile: (file) => {
      state.removed.push(file);
      state.texts.delete(file);
    },
    preflightSync: (command) => preflight(command),
    preflightAsync: async (command) => preflight(command),
    execAsync: async (command, args, options) => {
      state.execs.push({ command, args, options });
      return exec ? exec(command, args, options, state) : { ok: false, stdout: "", error: "not_stubbed" };
    },
  };
  return { seams, state };
}

function memoryFile() {
  return path.join(STORAGE, internals.PYTHON_MEMORY_FILE);
}

function memoryRecord(command, argsPrefix = []) {
  return JSON.stringify({ schema_id: MEMORY_SCHEMA, command, argsPrefix, recorded_at: "2026-12-01T00:00:00.000Z" });
}

const REG_HKCU = [
  "",
  "HKEY_CURRENT_USER\\Software\\Python\\PythonCore\\3.11",
  "    DisplayName    REG_SZ    Python 3.11 (64-bit)",
  "",
  "HKEY_CURRENT_USER\\Software\\Python\\PythonCore\\3.11\\InstallPath",
  "    (Default)    REG_SZ    E:\\Tools\\Python311\\",
  "    ExecutablePath    REG_SZ    E:\\Tools\\Python311\\python.exe",
  "",
  "HKEY_CURRENT_USER\\Software\\Python\\PythonCore\\3.13\\InstallPath",
  "    (Default)    REG_SZ    D:\\Py313\\",
  "",
].join("\r\n");

test("PEP 514 registry install is used with no venv and no py/python on PATH", async () => {
  const exe313 = "D:\\Py313\\python.exe";
  const { seams, state } = fakeHost({
    env: { SystemRoot: SYSTEMROOT },
    files: [exe313, "E:\\Tools\\Python311\\python.exe"],
    passing: [exe313, "E:\\Tools\\Python311\\python.exe"],
    exec: (_command, args) => (args[1] === "HKCU\\Software\\Python\\PythonCore"
      ? { ok: true, stdout: REG_HKCU }
      : { ok: false, stdout: "", error: "1" }),
  });
  const resolved = await internals.findPythonCommandForLaunch(ROOT, { seams });
  assert.equal(resolved.command, exe313, "newest registered 3.x wins");
  assert.deepEqual(resolved.argsPrefix, []);
  assert.equal(resolved.preflightDiagnostic, null);
  assert.deepEqual(state.preflights, ["py", "python", exe313], "every candidate goes through preflight");
  assert.equal(state.execs.length, 1, "HKLM is not queried once HKCU yields an interpreter");
  assert.equal(state.execs[0].command, path.win32.join(SYSTEMROOT, "System32", "reg.exe"));
  assert.deepEqual(state.execs[0].args, ["query", "HKCU\\Software\\Python\\PythonCore", "/s"]);
});

test("registry parser reads InstallPath defaults, newest first, and ignores Python 2", () => {
  const listing = [
    "HKEY_LOCAL_MACHINE\\Software\\Python\\PythonCore\\2.7\\InstallPath",
    "    (Default)    REG_SZ    C:\\Python27\\",
    "HKEY_LOCAL_MACHINE\\Software\\Python\\PythonCore\\3.9\\InstallPath",
    "    (Standard)    REG_SZ    C:\\Python39\\",
    "HKEY_LOCAL_MACHINE\\Software\\Python\\PythonCore\\3.10-32\\InstallPath",
    "    ExecutablePath    REG_SZ    C:\\Python310-32\\python.exe",
  ].join("\n");
  assert.deepEqual(internals._parseRegistryPythonInstalls(listing), [
    "C:\\Python310-32\\python.exe",
    "C:\\Python39\\python.exe",
  ]);
  assert.deepEqual(internals._parseRegistryPythonInstalls(""), []);
});

test("%LOCALAPPDATA% install is used on launch and, spawn-free, for configuration", async () => {
  const exe311 = path.win32.join(PYTHON_DIR, "Python311", "python.exe");
  const exe312 = path.win32.join(PYTHON_DIR, "Python312", "python.exe");
  const { seams, state } = fakeHost({
    env: { LOCALAPPDATA },
    dirs: { [PYTHON_DIR]: ["Python311", "Launcher", "Python312"] },
    files: [exe311, exe312],
    passing: [exe311, exe312],
  });
  const launched = await internals.findPythonCommandForLaunch(ROOT, { seams });
  assert.equal(launched.command, exe312);
  assert.ok(state.preflights.includes(exe312));

  const preflightsBefore = state.preflights.length;
  const execsBefore = state.execs.length;
  const configured = internals.findPythonCommand(ROOT, { preflight: false, seams });
  assert.deepEqual(configured, { command: exe312, argsPrefix: [] });
  assert.equal(state.preflights.length, preflightsBefore, "configuration resolution never preflights");
  assert.equal(state.execs.length, execsBefore, "configuration resolution never spawns");
});

test("configuration mode keeps the bare py launcher only when PATH really has it", () => {
  const { seams } = fakeHost({ env: { PATH: BIN }, files: [path.join(BIN, "py.exe")] });
  assert.deepEqual(internals.findPythonCommand(ROOT, { preflight: false, seams }), { command: "py", argsPrefix: ["-3"] });
});

test("the remembered interpreter is tried first and dropped when its preflight fails", async () => {
  const kept = "E:\\Kept\\python.exe";
  const working = fakeHost({ files: [kept], passing: [kept, "py"], texts: { [memoryFile()]: memoryRecord(kept) } });
  const first = await internals.findPythonCommandForLaunch(ROOT, { seams: working.seams });
  assert.equal(first.command, kept);
  assert.deepEqual(working.state.preflights, [kept], "nothing else is probed when the remembered one passes");

  const stale = fakeHost({ files: [kept], passing: ["py"], texts: { [memoryFile()]: memoryRecord(kept) } });
  const resolved = await internals.findPythonCommandForLaunch(ROOT, { seams: stale.seams });
  assert.equal(stale.state.preflights[0], kept, "remembered interpreter is preflighted first");
  assert.deepEqual(stale.state.removed, [memoryFile()], "a failed remembered interpreter is forgotten");
  assert.deepEqual(resolved, { command: "py", argsPrefix: ["-3"], preflightDiagnostic: null });

  assert.equal(internals.rememberWorkingPython(resolved, stale.seams), true);
  assert.deepEqual(JSON.parse(stale.state.texts.get(memoryFile())).command, "py");
  assert.ok(memoryFile().startsWith(STORAGE + path.sep), "memory lives in globalStorage");
});

test("a repository venv keeps precedence over the remembered interpreter and is never remembered", async () => {
  const kept = "E:\\Kept\\python.exe";
  const { seams, state } = fakeHost({
    files: [kept, WINDOWS_VENV],
    passing: [kept, WINDOWS_VENV],
    texts: { [memoryFile()]: memoryRecord(kept) },
  });
  const resolved = await internals.findPythonCommandForLaunch(ROOT, { seams });
  assert.equal(resolved.command, WINDOWS_VENV);
  assert.equal(state.preflights[0], WINDOWS_VENV);
  assert.equal(internals.rememberWorkingPython(resolved, seams), false);
  assert.equal(JSON.parse(state.texts.get(memoryFile())).command, kept);
});

test("with nothing discoverable resolution names python_not_found and never returns py", async () => {
  const { seams } = fakeHost({ env: { SystemRoot: SYSTEMROOT, LOCALAPPDATA } });
  const launched = await internals.findPythonCommandForLaunch(ROOT, { seams });
  assert.equal(launched.command, null);
  assert.deepEqual(launched.argsPrefix, []);
  assert.match(launched.reason, /^python_not_found:uv_unavailable:tried=/);
  for (const source of ["venv", "path", "registry", "localappdata", "uv", "managed", "provision"]) {
    assert.ok(launched.tried.includes(source), `${source} listed in ${launched.tried.join(",")}`);
  }
  assert.ok(launched.triedCandidates.includes("py") && launched.triedCandidates.includes("python"));
  assert.ok(launched.preflightDiagnostic.includes("ENOENT"), "per-candidate failures stay in the diagnostic");

  const configured = internals.findPythonCommand(ROOT, { preflight: false, seams });
  assert.equal(configured.command, null);
  assert.match(configured.reason, /^python_not_found:no_verified_interpreter:/);

  const synced = internals.findPythonCommand(ROOT, { seams });
  assert.equal(synced.command, null);

  const posix = fakeHost({ platform: "linux" });
  const posixLaunch = await internals.findPythonCommandForLaunch(ROOT, { seams: posix.seams });
  assert.equal(posixLaunch.command, null, "no unverified python3 either");
  assert.match(posixLaunch.reason, /^python_not_found:uv_unavailable:/);
  assert.ok(posixLaunch.tried.includes("prefix"));
});

test("POSIX python3 on PATH keeps the existing bare-name selection", async () => {
  const { seams, state } = fakeHost({ platform: "linux", env: { PATH: BIN }, files: [path.join(BIN, "python3")] });
  assert.deepEqual(await internals.findPythonCommandForLaunch(ROOT, { seams }), { command: "python3", argsPrefix: [] });
  assert.deepEqual(internals.findPythonCommand(ROOT, { preflight: false, seams }), { command: "python3", argsPrefix: [] });
  assert.deepEqual(state.preflights, []);
});

test("provisioning installs a uv-managed interpreter into globalStorage only", async () => {
  const uvExe = path.join(BIN, "uv.exe");
  const managed = path.join(STORAGE, internals.MANAGED_PYTHON_DIRNAME);
  const installName = "cpython-3.12.7-windows-x86_64-none";
  const installed = path.join(managed, installName, "python.exe");
  const { seams, state } = fakeHost({
    env: { PATH: BIN },
    files: [uvExe],
    exec: (_command, args, _options, hostState) => {
      if (args[0] === "python" && args[1] === "install") {
        hostState.dirs.set(managed, [installName, "bin"]);
        hostState.files.add(installed);
        hostState.passing.add(installed);
        return { ok: true, stdout: "" };
      }
      return { ok: false, stdout: "", error: "1" };
    },
  });
  const resolved = await internals.findPythonCommandForLaunch(ROOT, { seams });
  assert.equal(resolved.command, installed);
  assert.equal(resolved.preflightDiagnostic, null);
  const find = state.execs.find((entry) => entry.args[1] === "find");
  assert.ok(find && find.command === uvExe, "uv python find runs before provisioning");
  const install = state.execs.find((entry) => entry.args[1] === "install");
  assert.equal(install.command, uvExe);
  assert.deepEqual(install.args, ["python", "install", "3.12", "--install-dir", managed]);
  assert.equal(install.options.env.UV_PYTHON_INSTALL_DIR, managed);
  for (const key of ["UV_PYTHON_INSTALL_DIR", "UV_PYTHON_BIN_DIR", "UV_CACHE_DIR"]) {
    assert.ok(install.options.env[key].startsWith(STORAGE + path.sep), `${key} stays in globalStorage`);
  }
  assert.equal(install.options.env.UV_PYTHON_INSTALL_REGISTRY, "0");
  assert.equal(install.options.env.UV_PYTHON_INSTALL_BIN, "0");
  assert.equal(internals.rememberWorkingPython(resolved, seams), true);
});

test("provisioning reports a named reason when it cannot run or fails", async () => {
  const uvExe = path.join(BIN, "uv.exe");
  const noStorage = fakeHost({ env: { PATH: BIN }, files: [uvExe], storageDir: "" });
  const unavailable = await internals.findPythonCommandForLaunch(ROOT, { seams: noStorage.seams });
  assert.match(unavailable.reason, /^python_not_found:provision_unavailable_no_storage:/);
  assert.ok(!noStorage.state.execs.some((entry) => entry.args[1] === "install"));

  const failing = fakeHost({ env: { PATH: BIN }, files: [uvExe] });
  const failed = await internals.findPythonCommandForLaunch(ROOT, { seams: failing.seams });
  assert.equal(failed.command, null);
  assert.match(failed.reason, /^python_not_found:provision_failed:/);
});

test("a uv.cmd/uv.bat shim earlier on PATH never hides uv.exe (execFile has no shell)", async () => {
  const shims = path.join(path.sep, "host", "shims");
  const uvExe = path.join(BIN, "uv.exe");
  const { seams, state } = fakeHost({
    env: { PATH: [shims, BIN].join(path.delimiter) },
    files: [path.join(shims, "uv.cmd"), path.join(shims, "uv.bat"), uvExe],
  });
  await internals.findPythonCommandForLaunch(ROOT, { seams });
  const uvCalls = state.execs.filter((entry) => entry.args[0] === "python");
  assert.ok(uvCalls.length > 0, "uv was consulted");
  for (const entry of uvCalls) assert.equal(entry.command, uvExe);
});

test("runtime repair re-runs discovery and picks up an interpreter that appeared after a failure", async () => {
  const exe = path.win32.join(PYTHON_DIR, "Python313", "python.exe");
  const host = fakeHost({ env: { LOCALAPPDATA }, storageDir: "" });
  const originalSpawn = childProcess.spawn;
  const spawned = [];
  childProcess.spawn = (command) => {
    spawned.push(command);
    throw new Error("nf02716_spawn_captured");
  };
  internals.setPythonDiscoverySeamsForTest(host.seams);
  const client = new internals.McpStdioClient(ROOT, { appendLine: () => {} }, { repoId: "repo_test" }, "episode");
  try {
    await assert.rejects(client.ensureStarted(), (err) => {
      assert.match(err.message, /^python_not_found:/);
      assert.ok(!/ENOENT/.test(err.message), err.message);
      return true;
    });
    const first = await client.attemptRuntimeRepair("mcp_version_mismatch");
    assert.equal(first.attempted, true);
    assert.equal(first.repaired, false);
    assert.match(first.reason, /^python_not_found:/, "the runtime status carries the named reason");
    assert.deepEqual(spawned, [], "nothing unverified is spawned");

    host.state.dirs.set(PYTHON_DIR, ["Python313"]);
    host.state.files.add(exe);
    host.state.passing.add(exe);
    const second = await client.attemptRuntimeRepair("mcp_version_mismatch");
    assert.equal(second.attempted, true);
    assert.deepEqual(spawned, [exe], "the second attempt re-ran discovery");
  } finally {
    childProcess.spawn = originalSpawn;
    internals.setPythonDiscoverySeamsForTest(null);
  }
});

test("an explicitly configured bare pythonPath wins over a different remembered interpreter", async () => {
  const kept = "E:\\Kept\\python.exe";
  const windows = fakeHost({
    configured: "python3",
    files: [kept],
    passing: ["python3", kept],
    texts: { [memoryFile()]: memoryRecord(kept) },
  });
  const launched = await internals.findPythonCommandForLaunch(ROOT, { seams: windows.seams });
  assert.equal(launched.command, "python3", "the user's explicit setting is honoured");
  assert.equal(windows.state.preflights[0], "python3", "the configured name is probed first");
  assert.ok(!windows.state.preflights.includes(kept), "the remembered interpreter is not consulted");

  const posixKept = path.join(path.sep, "opt", "kept", "python3");
  const posix = fakeHost({
    platform: "linux",
    configured: "python3",
    env: { PATH: BIN },
    files: [path.join(BIN, "python3"), posixKept],
    passing: [posixKept],
    texts: { [memoryFile()]: memoryRecord(posixKept) },
  });
  assert.deepEqual(await internals.findPythonCommandForLaunch(ROOT, { seams: posix.seams }), { command: "python3", argsPrefix: [] });
  assert.deepEqual(internals.findPythonCommand(ROOT, { preflight: false, seams: posix.seams }), { command: "python3", argsPrefix: [] });

  // The remembered interpreter stays the fallback when the configured one fails its probe.
  const failing = fakeHost({ configured: "python3", files: [kept], passing: [kept], texts: { [memoryFile()]: memoryRecord(kept) } });
  const fallback = await internals.findPythonCommandForLaunch(ROOT, { seams: failing.seams });
  assert.equal(fallback.command, kept);
  assert.deepEqual(failing.state.preflights.slice(0, 2), ["python3", kept]);
});

test("Windows bare-name PATH lookup honours PATHEXT: python.exe as given and a py.cmd shim", () => {
  const { seams } = fakeHost({ env: { PATH: BIN }, files: [path.join(BIN, "python.exe"), path.join(BIN, "py.cmd")] });
  assert.equal(internals._findExecutableOnPath("python.exe", seams), path.join(BIN, "python.exe"), "no python.exe.exe");
  assert.equal(internals._findExecutableOnPath("python", seams), path.join(BIN, "python.exe"));
  assert.equal(internals._findExecutableOnPath("py", seams), path.join(BIN, "py.cmd"), ".cmd shim is found");
  assert.equal(internals._findExecutableOnPath("py.cmd", seams), path.join(BIN, "py.cmd"));
  assert.equal(internals._findExecutableOnPath("python3", seams), "");

  const configured = fakeHost({ configured: "python.exe", env: { PATH: BIN }, files: [path.join(BIN, "python.exe")] });
  assert.deepEqual(internals.findPythonCommand(ROOT, { preflight: false, seams: configured.seams }), { command: "python.exe", argsPrefix: [] });

  const posix = fakeHost({ platform: "linux", env: { PATH: BIN }, files: [path.join(BIN, "python3")] });
  assert.equal(internals._findExecutableOnPath("python3", posix.seams), path.join(BIN, "python3"), "POSIX names are used as given");
});

test("uv python find results outside uv-managed installs are refused and never remembered", async () => {
  const uvExe = path.join(BIN, "uv.exe");
  const uvDir = path.join(path.sep, "uv-home", "python");
  const otherVenv = path.join(path.sep, "other", "repo", ".venv", "Scripts", "python.exe");
  const venvInUvDir = path.join(uvDir, "envs", "scratch", "Scripts", "python.exe");
  const inWorkspace = path.join(ROOT, ".uv-python", "cpython-3.12.7-windows-x86_64-none", "python.exe");
  const scenarios = [
    { executable: otherVenv, dir: uvDir, cfg: path.join(path.sep, "other", "repo", ".venv", "pyvenv.cfg"), cause: "uv_result_not_uv_managed" },
    { executable: venvInUvDir, dir: uvDir, cfg: path.join(uvDir, "envs", "scratch", "pyvenv.cfg"), cause: "uv_result_is_virtualenv" },
    { executable: inWorkspace, dir: path.join(ROOT, ".uv-python"), cfg: null, cause: "uv_result_in_workspace" },
    { executable: otherVenv, dir: "", cfg: null, cause: "uv_python_dir_unknown" },
  ];
  for (const scenario of scenarios) {
    const { seams, state } = fakeHost({
      env: { PATH: BIN },
      files: [uvExe, scenario.executable, ...(scenario.cfg ? [scenario.cfg] : [])],
      passing: [scenario.executable],
      exec: (_command, args) => {
        if (args[1] === "find") return { ok: true, stdout: `${scenario.executable}\n` };
        if (args[1] === "dir") return scenario.dir ? { ok: true, stdout: `${scenario.dir}\n` } : { ok: false, stdout: "", error: "1" };
        return { ok: false, stdout: "", error: "1" };
      },
    });
    const resolved = await internals.findPythonCommandForLaunch(ROOT, { seams });
    assert.equal(resolved.command, null, `${scenario.cause}: refused`);
    assert.match(resolved.reason, /^python_not_found:provision_failed:/);
    assert.ok(!state.preflights.includes(scenario.executable), `${scenario.cause}: never probed`);
    assert.ok(resolved.preflightDiagnostic.includes(scenario.cause), resolved.preflightDiagnostic);
    assert.ok(!state.texts.has(memoryFile()), `${scenario.cause}: nothing remembered`);
  }

  const managed = path.join(uvDir, "cpython-3.12.7-windows-x86_64-none", "python.exe");
  const { seams, state } = fakeHost({
    env: { PATH: BIN },
    files: [uvExe, managed],
    passing: [managed],
    exec: (_command, args) => {
      if (args[1] === "find") return { ok: true, stdout: `${managed}\r\n` };
      if (args[1] === "dir") return { ok: true, stdout: `${uvDir}\r\n` };
      return { ok: false, stdout: "", error: "1" };
    },
  });
  const accepted = await internals.findPythonCommandForLaunch(ROOT, { seams });
  assert.equal(accepted.command, managed, "a uv-managed install is accepted");
  assert.ok(!state.execs.some((entry) => entry.args[1] === "install"), "no provisioning once uv found one");
  assert.equal(internals.rememberWorkingPython(accepted, seams), true);
  assert.equal(JSON.parse(state.texts.get(memoryFile())).command, managed);
});
