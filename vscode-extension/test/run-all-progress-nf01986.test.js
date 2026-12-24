// NF-2026-01986: run-all.js names every file it starts and finishes, so a
// suite-level timeout tail names the slow file. The runner is stubbed, so no
// test file actually runs and nothing is written.

"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");

const runAll = require("./run-all.js");

const fs = require("node:fs");

const testRoot = __dirname;
const LISTING = ["alpha.test.js", "helper.js", "package-vsix-scratch.test.js", "zeta.test.js"];

// A fixed listing keeps the test independent of which files a (sparse) checkout holds.
function withStubbedExit(fn) {
  const originalExit = process.exit;
  const originalError = console.error;
  const originalReaddirSync = fs.readdirSync;
  const errors = [];
  process.exit = (code) => {
    const err = new Error(`process.exit(${code})`);
    err.exitCode = code;
    throw err;
  };
  console.error = (message) => { errors.push(String(message)); };
  fs.readdirSync = (dir, options) => {
    if (dir !== testRoot) return originalReaddirSync(dir, options);
    return LISTING.map((name) => ({ name, isFile: () => true }));
  };
  try {
    return { value: fn(), errors };
  } catch (err) {
    if (err && err.exitCode !== undefined) return { exitCode: err.exitCode, errors };
    throw err;
  } finally {
    process.exit = originalExit;
    console.error = originalError;
    fs.readdirSync = originalReaddirSync;
  }
}

test("start and done lines have the documented shape", () => {
  assert.equal(runAll.startLine("a.test.js"), "[run-all] start a.test.js");
  assert.equal(runAll.doneLine("a.test.js", 42), "[run-all] done a.test.js 42ms");
});

test("every file gets a start line before it runs and a done line after", () => {
  const lines = [];
  const ran = [];
  const runner = (argv) => {
    const name = path.basename(argv[0]);
    lines.push(`RUN ${name}`);
    ran.push(name);
    return { status: 0 };
  };
  const originalLog = console.log;
  console.log = () => {};
  let outcome;
  try {
    outcome = withStubbedExit(() => runAll.main(testRoot, runner, (line) => lines.push(line)));
  } finally {
    console.log = originalLog;
  }
  assert.equal(outcome.exitCode, undefined, JSON.stringify(outcome.errors));
  assert.deepEqual(ran, ["alpha.test.js", "package-vsix-scratch.test.js", "zeta.test.js"]);
  for (const name of ran) {
    const start = lines.indexOf(`[run-all] start ${name}`);
    const runAt = lines.indexOf(`RUN ${name}`);
    const done = lines.findIndex((line) => new RegExp(`^\\[run-all\\] done ${name.replace(/\./g, "\\.")} \\d+ms$`).test(line));
    assert.ok(start >= 0 && start < runAt && runAt < done, `${name}: ${start} ${runAt} ${done}`);
  }
});

// Collects what main() prints with console.log (the closing line) without touching the real output.
function withCapturedLog(fn) {
  const originalLog = console.log;
  const printed = [];
  console.log = (line) => { printed.push(String(line)); };
  try {
    return { ...fn(), printed };
  } finally {
    console.log = originalLog;
  }
}

function timedOut() {
  const error = new Error("spawnSync node ETIMEDOUT");
  error.code = "ETIMEDOUT";
  return { status: null, error };
}

test("a failing file no longer stops the run and keeps the old exit code and message", () => {
  const lines = [];
  const ran = [];
  const runner = (argv) => {
    ran.push(path.basename(argv[0]));
    return { status: 3 };
  };
  const outcome = withCapturedLog(() => withStubbedExit(() => runAll.main(testRoot, runner, (line) => lines.push(line))));
  assert.equal(outcome.exitCode, 3);
  assert.deepEqual(ran, ["alpha.test.js", "package-vsix-scratch.test.js", "zeta.test.js"], "every file ran");
  const messages = ran.map((name) => `${name} failed with exit code 3`);
  assert.deepEqual(outcome.errors, [...messages, ...messages], "each failure once while running, again as the closing block");
  assert.deepEqual(outcome.printed, [], "no pass line when a file failed");
  assert.equal(lines[0], `[run-all] start ${ran[0]}`);
  assert.match(lines[1], new RegExp(`^\\[run-all\\] done ${ran[0].replace(/\./g, "\\.")} \\d+ms$`));
  assert.equal(lines.length, 6);
});

test("a timed-out file keeps the old timeout message and the run goes on", () => {
  const lines = [];
  const ran = [];
  const runner = (argv) => {
    ran.push(path.basename(argv[0]));
    return timedOut();
  };
  const outcome = withCapturedLog(() => withStubbedExit(() => runAll.main(testRoot, runner, (line) => lines.push(line))));
  assert.equal(outcome.exitCode, 1);
  assert.equal(ran.length, 3);
  assert.equal(outcome.errors.length, 6);
  assert.match(outcome.errors[0], new RegExp(`^${ran[0].replace(/\./g, "\\.")} timed out after \\d+ms$`));
  assert.deepEqual(outcome.errors.slice(3), outcome.errors.slice(0, 3));
  assert.ok(lines[1].startsWith(`[run-all] done ${ran[0]} `));
});

test("the first file exiting 3 and the third timing out are both listed last, the exit code is 3", () => {
  const ran = [];
  const runner = (argv) => {
    ran.push(path.basename(argv[0]));
    if (ran.length === 1) return { status: 3 };
    if (ran.length === 3) return timedOut();
    return { status: 0 };
  };
  const outcome = withCapturedLog(() => withStubbedExit(() => runAll.main(testRoot, runner, () => {})));
  assert.equal(outcome.exitCode, 3);
  assert.deepEqual(ran, ["alpha.test.js", "package-vsix-scratch.test.js", "zeta.test.js"]);
  assert.equal(outcome.errors.length, 4);
  const block = outcome.errors.slice(2);
  assert.equal(block[0], "alpha.test.js failed with exit code 3");
  assert.match(block[1], /^zeta\.test\.js timed out after \d+ms$/);
  assert.deepEqual(outcome.errors.slice(0, 2), block, "the closing block repeats today's lines");
  assert.deepEqual(outcome.printed, []);
});

test("the pass line with the file count appears only when every file passed", () => {
  const ran = [];
  const outcome = withCapturedLog(() => withStubbedExit(() => runAll.main(testRoot, (argv) => {
    ran.push(path.basename(argv[0]));
    return { status: 0 };
  }, () => {})));
  assert.equal(outcome.exitCode, undefined);
  assert.deepEqual(outcome.errors, []);
  assert.deepEqual(outcome.printed, ["AIWorkHub extension test discovery passed (3 files)"]);
  assert.equal(ran.length, 3, "each file runs exactly once");
});

test("a start failure and an isolation failure are reported and the run goes on", () => {
  const ran = [];
  const runner = (argv) => {
    ran.push(path.basename(argv[0]));
    if (ran.length === 1) return { status: null, error: Object.assign(new Error("spawn EACCES"), { code: "EACCES" }) };
    if (ran.length === 2) throw new Error("test_scratch_symlink_or_non_directory");
    return { status: 0 };
  };
  const outcome = withCapturedLog(() => withStubbedExit(() => runAll.main(testRoot, runner, () => {})));
  assert.equal(outcome.exitCode, 1);
  assert.equal(ran.length, 3);
  assert.equal(outcome.errors[0], "Failed to start alpha.test.js: spawn EACCES");
  assert.equal(outcome.errors[1], "package-vsix-scratch.test.js could not run in isolation: test_scratch_symlink_or_non_directory");
  assert.deepEqual(outcome.errors.slice(2), outcome.errors.slice(0, 2));
});

test("the pool size is a quarter of the machine's parallelism, at least one", () => {
  const os = require("node:os");
  const original = os.availableParallelism;
  try {
    for (const [cores, expected] of [[1, 1], [3, 1], [4, 1], [8, 2], [16, 4], [34, 8]]) {
      os.availableParallelism = () => cores;
      assert.equal(runAll.poolSize(), expected, `${cores} cores`);
    }
  } finally {
    os.availableParallelism = original;
  }
});

// --- run as a program: a small fixture suite beside a copy of run-all.js ---

const os = require("node:os");
const { spawnSync } = require("node:child_process");

const STUB_ISOLATION = `"use strict";
const { spawnSync } = require("child_process");
exports.runIsolatedTest = (args, options = {}) => spawnSync(process.execPath, args, {
  stdio: options.stdio || "inherit", timeout: options.timeoutMs, windowsHide: true, shell: false,
});
`;

function lineWriter(name, count, delayMs) {
  // Each fixture prints its own numbered lines with pauses, so an interleaving would show.
  return `"use strict";
let i = 0;
const timer = setInterval(() => {
  i += 1;
  console.log("LINE ${name} " + i);
  if (i === ${count}) { clearInterval(timer); process.exit(0); }
}, ${delayMs});
`;
}

function buildSuite(files) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "run-all-fixture-"));
  const dir = path.join(root, "test");
  fs.mkdirSync(dir);
  fs.copyFileSync(path.join(__dirname, "run-all.js"), path.join(dir, "run-all.js"));
  fs.writeFileSync(path.join(dir, "isolated-test-env.js"), STUB_ISOLATION);
  for (const [name, body] of Object.entries(files)) fs.writeFileSync(path.join(dir, name), body);
  return { root, dir };
}

// File-descriptor capture, as run-all-isolation does: pipes can livelock in the validation sandbox.
function runProgramCaptured(dir, args, extraEnv) {
  const tmpBase = fs.mkdtempSync(path.join(os.tmpdir(), "run-all-tmp-"));
  const outPath = path.join(tmpBase, "stdout.txt");
  const errPath = path.join(tmpBase, "stderr.txt");
  const scratchParent = path.join(tmpBase, "scratch-parent");
  fs.mkdirSync(scratchParent);
  const outFd = fs.openSync(outPath, "w");
  const errFd = fs.openSync(errPath, "w");
  let result;
  try {
    const env = { ...process.env, TMPDIR: scratchParent, TMP: scratchParent, TEMP: scratchParent, ...extraEnv };
    result = spawnSync(process.execPath, [path.join(dir, "run-all.js"), ...args], {
      env, stdio: ["ignore", outFd, errFd], encoding: "utf8", windowsHide: true, shell: false, timeout: 60000,
    });
  } finally {
    fs.closeSync(outFd);
    fs.closeSync(errFd);
  }
  const captured = {
    status: result.status,
    stdout: fs.readFileSync(outPath, "utf8").split(/\r?\n/),
    stderr: fs.readFileSync(errPath, "utf8").split(/\r?\n/).filter(Boolean),
    leftovers: fs.readdirSync(scratchParent),
  };
  fs.rmSync(tmpBase, { recursive: true, force: true });
  return captured;
}

function maxOverlap(stdout) {
  let running = 0;
  let max = 0;
  for (const line of stdout) {
    if (/^\[run-all\] start /.test(line)) running += 1;
    if (/^\[run-all\] done /.test(line)) running -= 1;
    max = Math.max(max, running);
  }
  return max;
}

test("run as a program: every file runs, failures end the output, files overlap, output is never mixed", () => {
  const files = {
    "package-vsix-scratch.test.js": "console.log('LINE package-vsix-scratch 1');\n",
    "a-fail.test.js": "console.log('LINE a-fail 1'); process.exit(3);\n",
    "b-pass.test.js": lineWriter("b-pass", 6, 80),
    "c-hang.test.js": "setInterval(() => {}, 1000);\n",
    "d-pass.test.js": lineWriter("d-pass", 6, 80),
  };
  const { root, dir } = buildSuite(files);
  try {
    const run = runProgramCaptured(dir, [], { AIWORKHUB_EXTENSION_TEST_TIMEOUT_MS: "2500" });
    assert.equal(run.status, 3, "the exit code is the first failure's code in file order");
    for (const name of Object.keys(files)) {
      assert.equal(run.stdout.filter((line) => line === `[run-all] start ${name}`).length, 1, `${name} started exactly once`);
      assert.equal(run.stdout.filter((line) => line.startsWith(`[run-all] done ${name} `)).length, 1, `${name} done once`);
    }
    assert.ok(!run.stdout.some((line) => line.includes("discovery passed")), "no pass line after a failure");
    const messages = ["a-fail.test.js failed with exit code 3", "c-hang.test.js timed out after 2500ms"];
    assert.deepEqual(run.stderr, [...messages, ...messages], "each failure once while running, then as the closing block");
    // The output of one file is one unmixed block.
    for (const name of ["b-pass", "d-pass"]) {
      const at = run.stdout.map((line, index) => (line.startsWith(`LINE ${name} `) ? index : -1)).filter((index) => index >= 0);
      assert.equal(at.length, 6, name);
      assert.equal(at[5] - at[0], 5, `${name} lines are contiguous`);
    }
    if (runAll.poolSize() >= 2) {
      assert.ok(maxOverlap(run.stdout) >= 2, "at least two files overlap in time");
    }
    assert.deepEqual(run.leftovers, [], "the temporary output directory is gone after a red run");
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("run as a program: a green run prints the pass line with the file count and leaves no scratch", () => {
  const { root, dir } = buildSuite({
    "package-vsix-scratch.test.js": "console.log('ok');\n",
    "a.test.js": lineWriter("a", 3, 50),
    "b.test.js": lineWriter("b", 3, 50),
  });
  try {
    const run = runProgramCaptured(dir, [], {});
    assert.equal(run.status, 0, JSON.stringify(run));
    assert.ok(run.stdout.includes("AIWorkHub extension test discovery passed (3 files)"));
    assert.deepEqual(run.stderr, []);
    assert.deepEqual(run.leftovers, [], "the temporary output directory is gone after a green run");
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("--one runs a listed file and refuses a name that discovery does not list", () => {
  const { root, dir } = buildSuite({
    "package-vsix-scratch.test.js": "console.log('ok');\n",
    "a-fail.test.js": "process.exit(3);\n",
    "helper.js": "process.exit(0);\n",
  });
  try {
    const failing = runProgramCaptured(dir, ["--one", "a-fail.test.js"], {});
    assert.equal(failing.status, 3);
    assert.deepEqual(failing.stderr, ["a-fail.test.js failed with exit code 3"]);
    for (const name of ["missing.test.js", "helper.js", "../a-fail.test.js", ""]) {
      const refused = runProgramCaptured(dir, ["--one", name], {});
      assert.notEqual(refused.status, 0, `refused: ${JSON.stringify(name)}`);
      assert.equal(refused.stdout.filter((line) => line.startsWith("[run-all]")).length, 0);
    }
    assert.notEqual(runProgramCaptured(dir, ["--one"], {}).status, 0, "no name is refused");
    assert.notEqual(runProgramCaptured(dir, ["--other"], {}).status, 0, "an unknown argument is refused");
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});
