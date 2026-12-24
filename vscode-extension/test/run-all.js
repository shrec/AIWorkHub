"use strict";

const fs = require("fs");
const path = require("path");
const { runIsolatedTest } = require("./isolated-test-env");

// NF-2026-01644: one hung file used to hold the whole suite until the 1800 s
// validation timeout without naming itself, so every file now runs under a bound.
const TEST_TIMEOUT_ENV = "AIWORKHUB_EXTENSION_TEST_TIMEOUT_MS";
const DEFAULT_TEST_TIMEOUT_MS = 300000;

function testTimeoutMs(raw) {
  if (raw === undefined) return DEFAULT_TEST_TIMEOUT_MS;
  const value = /^[0-9]+$/.test(raw) ? Number(raw) : NaN;
  if (!Number.isSafeInteger(value) || value <= 0) {
    console.error(`${TEST_TIMEOUT_ENV} must be a positive integer of milliseconds, got ${JSON.stringify(raw)}`);
    process.exit(1);
    return null;
  }
  return value;
}

// NF-2026-01986: a suite-level timeout tail used to say only "timeout"; one
// start line and one done line per file let that tail name the slow file.
function startLine(test) {
  return `[run-all] start ${test}`;
}

function doneLine(test, ms) {
  return `[run-all] done ${test} ${ms}ms`;
}

// Discovery errors still end the run at once. Returns null when the run was refused.
function discover(testRoot) {
  const tests = fs.readdirSync(testRoot, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith(".test.js"))
    .map((entry) => entry.name)
    .sort();
  if (tests.length === 0) {
    console.error("AIWorkHub extension test discovery found no *.test.js files");
    process.exit(1);
    return null;
  }
  if (!tests.includes("package-vsix-scratch.test.js")) {
    console.error("AIWorkHub extension test discovery missing package-vsix-scratch.test.js");
    process.exit(1);
    return null;
  }
  return tests;
}

// Runs one file through the synchronous isolation helper. Returns { code: 0 } or
// { code, message }; the message texts are the ones the suite has always printed.
function runFile(test, absolute, runTest, timeoutMs) {
  let result;
  try {
    result = runTest([absolute], { timeoutMs });
  } catch (error) {
    // A descendant that outlived a timed-out child can still hold its scratch. runIsolatedTest
    // attaches the child's own result to that failure, so the hung file is still named as such.
    if (error.result && error.result.error && error.result.error.code === "ETIMEDOUT") {
      return { code: 1, message: `${test} timed out after ${timeoutMs}ms (scratch cleanup failed: ${error.message})` };
    }
    return { code: 1, message: `${test} could not run in isolation: ${error.message}` };
  }
  if (result.error && result.error.code === "ETIMEDOUT") {
    return { code: 1, message: `${test} timed out after ${timeoutMs}ms` };
  }
  if (result.error) return { code: 1, message: `Failed to start ${test}: ${result.error.message}` };
  if (result.status !== 0) {
    return { code: result.status || 1, message: `${test} failed with exit code ${result.status}` };
  }
  return { code: 0 };
}

// Every failure line is printed again as one block at the very end: the stored gate output keeps
// only its tail. The exit code is the first failure's code in file order. Returns that code.
function report(tests, failures) {
  if (failures.length === 0) {
    console.log(`AIWorkHub extension test discovery passed (${tests.length} files)`);
    return 0;
  }
  for (const failure of failures) console.error(failure.message);
  return failures[0].code;
}

// Sequential, synchronous and in-process: extension-teardown-nf1644 and run-all-isolation evaluate
// this source in a vm context with a fake process, so main() needs only fs.readdirSync and the
// isolation helper. A failing file no longer stops the run.
function main(testRoot = __dirname, runTest = runIsolatedTest, log = console.log) {
  const timeoutMs = testTimeoutMs(process.env[TEST_TIMEOUT_ENV]);
  if (timeoutMs === null) return 1;
  const tests = discover(testRoot);
  if (tests === null) return 1;
  const failures = [];
  for (const test of tests) {
    log(startLine(test));
    const started = Date.now();
    const outcome = runFile(test, path.join(testRoot, test), runTest, timeoutMs);
    log(doneLine(test, Date.now() - started));
    if (outcome.message) {
      console.error(outcome.message);
      failures.push(outcome);
    }
  }
  const code = report(tests, failures);
  if (code !== 0) process.exit(code);
  return code;
}

// Pool size comes from the machine, never a constant. It takes a quarter of the cores: the suite
// also runs beside other gates, and 4 of 16 cores measured fast enough while leaving headroom.
function poolSize() {
  return Math.max(1, Math.floor(require("os").availableParallelism() / 4));
}

function writeBlock(content) {
  if (content.length === 0) return;
  console.log(content.endsWith("\n") ? content.slice(0, -1) : content);
}

function readIfPresent(file) {
  try {
    return fs.readFileSync(file, "utf8");
  } catch (error) {
    if (!error || error.code !== "ENOENT") throw error;
    return "";
  }
}

// One child process per file: `node run-all.js --one <file>`. Its stdout and stderr go to one
// temporary file, not a pipe (pipes can fail in the AppContainer validation lane).
function runChild(test, index, scratch, log) {
  const { spawn } = require("child_process");
  const outputFile = path.join(scratch, `${index}.out`);
  const failureFile = path.join(scratch, `${index}.failure`);
  log(startLine(test));
  const started = Date.now();
  return new Promise((resolve) => {
    let settled = false;
    const finish = (code, signal, startError) => {
      if (settled) return;
      settled = true;
      log(doneLine(test, Date.now() - started));
      writeBlock(readIfPresent(outputFile));
      let outcome = { code: 0 };
      if (startError) {
        outcome = { code: 1, message: `Failed to start ${test}: ${startError.message}` };
      } else if (code !== 0) {
        let message = readIfPresent(failureFile);
        if (!message) {
          message = code === null ? `${test} was stopped by signal ${signal}` : `${test} failed with exit code ${code}`;
        }
        outcome = { code: code || 1, message };
      }
      if (outcome.message) console.error(outcome.message);
      resolve(outcome);
    };
    let fd = null;
    try {
      fd = fs.openSync(outputFile, "a");
      const child = spawn(process.execPath, [__filename, "--one", test, "--failure-file", failureFile], {
        stdio: ["ignore", fd, fd], shell: false, windowsHide: true,
      });
      child.once("error", (error) => finish(null, null, error));
      child.once("close", (code, signal) => finish(code, signal, null));
    } catch (error) {
      finish(null, null, error);
    } finally {
      if (fd !== null) fs.closeSync(fd);
    }
  });
}

// Dynamic pool: a finished child immediately makes room for the next file. Outcomes keep file order.
function runPool(tests, size, scratch, log) {
  const outcomes = new Array(tests.length);
  let next = 0;
  let running = 0;
  return new Promise((resolve) => {
    const launch = () => {
      while (running < size && next < tests.length) {
        const index = next;
        next += 1;
        running += 1;
        runChild(tests[index], index, scratch, log).then((outcome) => {
          outcomes[index] = outcome;
          running -= 1;
          launch();
          if (running === 0 && next >= tests.length) resolve(outcomes);
        });
      }
    };
    launch();
  });
}

async function runProgram() {
  const timeoutMs = testTimeoutMs(process.env[TEST_TIMEOUT_ENV]);
  if (timeoutMs === null) return;
  const tests = discover(__dirname);
  if (tests === null) return;
  const os = require("os");
  const failures = [];
  let scratch = null;
  try {
    scratch = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-run-all-"));
    const outcomes = await runPool(tests, poolSize(), scratch, console.log);
    for (const outcome of outcomes) if (outcome.message) failures.push(outcome);
  } catch (error) {
    const message = `run-all could not run the pool: ${error.message}`;
    console.error(message);
    failures.push({ code: 1, message });
  } finally {
    if (scratch !== null) {
      try {
        fs.rmSync(scratch, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
      } catch (error) {
        const message = `run-all scratch cleanup failed: ${error.message}`;
        console.error(message);
        failures.push({ code: 1, message });
      }
    }
  }
  process.exitCode = report(tests, failures);
}

// `--one <file name>` runs exactly one file that discovery itself lists; anything else is refused.
function runOne(args) {
  const failureFile = args.length === 3 && args[1] === "--failure-file" ? args[2] : null;
  if (args.length === 0 || !(args.length === 1 || failureFile !== null)) {
    console.error("usage: node run-all.js [--one <file name>]");
    process.exitCode = 2;
    return;
  }
  const timeoutMs = testTimeoutMs(process.env[TEST_TIMEOUT_ENV]);
  if (timeoutMs === null) return;
  const tests = discover(__dirname);
  if (tests === null) return;
  const name = args[0];
  if (!tests.includes(name)) {
    console.error(`${name} is not a test file listed by discovery`);
    process.exitCode = 2;
    return;
  }
  const outcome = runFile(name, path.join(__dirname, name), runIsolatedTest, timeoutMs);
  if (outcome.message) {
    if (failureFile !== null) fs.writeFileSync(failureFile, outcome.message);
    else console.error(outcome.message);
  }
  process.exitCode = outcome.code;
}

function cli(args) {
  if (args.length === 0) {
    runProgram().catch((error) => {
      console.error(`run-all failed: ${error.message}`);
      process.exitCode = 1;
    });
  } else if (args[0] === "--one") {
    runOne(args.slice(1));
  } else {
    console.error("usage: node run-all.js [--one <file name>]");
    process.exitCode = 2;
  }
}

// extension-teardown-nf1644 evaluates this source in a vm sandbox without a CommonJS `module`:
// there main() runs sequentially. As a program the files run in the pool; when required, nothing runs.
if (typeof module === "undefined") {
  main();
} else if (require.main === module) {
  cli(process.argv.slice(2));
}

if (typeof module !== "undefined") module.exports = { main, startLine, doneLine, testTimeoutMs };
if (typeof module !== "undefined") Object.assign(module.exports, { poolSize, discover, report });
