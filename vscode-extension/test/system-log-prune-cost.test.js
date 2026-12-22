// Recording a system-log line must be O(1): every `[mcp stderr]` chunk and
// every tool call records one. The old pipeline pruned the retained set (a
// 1200-entry, re-serializing pass) AND rewrote the whole ~263 KB file
// synchronously on EVERY line, so 100 lines blocked the extension-host thread
// for seconds -- a host that stops answering VS Code's ping is terminated, and
// every extension in that window dies with it.
//
// Contract pinned here: recording appends to an in-memory ring; the ring is
// trimmed only when it overshoots its cap (batched, never per line); the file
// is written asynchronously, debounced to one write per burst; and what is
// persisted equals what the previous per-line behaviour retained.
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const Module = require("module");

const originalResolve = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  if (request === "vscode") return "vscode-stub";
  return originalResolve.call(this, request, ...rest);
};
require.cache["vscode-stub"] = {
  id: "vscode-stub",
  filename: "vscode-stub",
  loaded: true,
  exports: {
    workspace: { getConfiguration: () => ({ get: (_k, d) => d, update: async () => {} }), workspaceFolders: [] },
    window: { createOutputChannel: () => ({ appendLine() {}, dispose() {} }) },
    commands: { registerCommand: () => ({ dispose() {} }) },
    Uri: { joinPath: () => ({ fsPath: "" }) },
    extensions: { getExtension: () => null },
    ConfigurationTarget: { Global: 1 },
  },
};

const MAX_ENTRIES = 1200;
const MAX_BYTES = 1024 * 1024;
const RETENTION_MS = 7 * 24 * 60 * 60 * 1000;
const FLUSH_DEADLINE_MS = 15000; // generous upper bound; the wait is condition-based, not a fixed sleep
const FLUSH_POLL_MS = 10;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// Avoids the 24+ character token redaction, so lines keep their full width.
const wideText = (chars) => "ab ".repeat(Math.ceil(chars / 3)).slice(0, chars);

// The previous behaviour, verbatim: newest-first greedy fill under the entry,
// byte and retention caps.
function referencePrune(entries) {
  const cutoff = Date.now() - RETENTION_MS;
  const retained = [];
  let totalBytes = 2;
  for (const entry of entries) {
    if (retained.length >= MAX_ENTRIES) break;
    const at = Date.parse(entry.timestamp);
    if (!Number.isFinite(at) || at < cutoff) continue;
    const size = Buffer.byteLength(JSON.stringify(entry), "utf8") + 1;
    if (retained.length > 0 && totalBytes + size > MAX_BYTES) break;
    retained.push(entry);
    totalBytes += size;
  }
  return retained;
}

async function main() {
  const { __testInternals } = require("../extension.js");
  const {
    recordSystemLog, systemLogSnapshot, systemLogDelta, clearSystemLogs,
    bindSystemLogRepository, systemLogStats, systemLogWriteSettled,
  } = __testInternals;

  // Deterministic wait for the debounced async flush: poll (bounded) until the
  // write counter reaches `target`, then await the in-flight write itself --
  // the counter is bumped before the atomic write lands on disk.
  const awaitFlushed = async (target) => {
    const deadline = Date.now() + FLUSH_DEADLINE_MS;
    while (systemLogStats.writes < target) {
      if (Date.now() > deadline) {
        assert.fail(`system-log flush did not reach ${target} writes within ${FLUSH_DEADLINE_MS} ms (at ${systemLogStats.writes})`);
      }
      await sleep(FLUSH_POLL_MS);
    }
    await systemLogWriteSettled();
  };

  clearSystemLogs();

  // 1. Below the cap nothing is pruned, however many lines are recorded.
  let trimsBefore = systemLogStats.trims;
  for (let i = 0; i < 100; i += 1) recordSystemLog(`[mcp stderr] small ${i}`);
  assert.strictEqual(systemLogStats.trims, trimsBefore, "no prune below the cap");
  clearSystemLogs();

  // 2. Past the cap, pruning is batched: far fewer passes than lines, and the
  //    whole burst stays cheap.
  const LINES = 1500;
  const body = wideText(780);
  trimsBefore = systemLogStats.trims;
  const started = Date.now();
  for (let i = 0; i < LINES; i += 1) recordSystemLog(`[mcp stderr] ${i} ${body}`);
  const elapsed = Date.now() - started;
  const trimsDuringBurst = systemLogStats.trims - trimsBefore;
  assert.ok(trimsDuringBurst >= 1, "the cap was exceeded, so at least one prune must have run");
  assert.ok(
    trimsDuringBurst <= Math.ceil(LINES / 200),
    `prune ran ${trimsDuringBurst} times for ${LINES} lines -- it must be amortized, not per line`,
  );
  assert.ok(elapsed < 5000, `recording ${LINES} lines took ${elapsed} ms -- per-line cost is back`);

  // Caps still hold once the log is read.
  const snapshot = systemLogSnapshot();
  const sizes = snapshot.map((entry) => Buffer.byteLength(JSON.stringify(entry), "utf8") + 1);
  const bytes = 2 + sizes.reduce((sum, size) => sum + size, 0);
  assert.ok(snapshot.length > 0 && snapshot.length <= MAX_ENTRIES, `entry cap violated: ${snapshot.length}`);
  assert.ok(bytes <= MAX_BYTES, `byte cap exceeded: ${bytes}`);
  // Newest-first, contiguous, newest retained, and not trimmed further than the caps demand.
  assert.ok(snapshot[0].message.startsWith(String(LINES - 1)), "newest line must be retained");
  for (let i = 1; i < snapshot.length; i += 1) {
    assert.strictEqual(snapshot[i - 1].sequence - snapshot[i].sequence, 1, "retained entries must be contiguous");
  }
  assert.ok(
    snapshot.length === MAX_ENTRIES || bytes + sizes[sizes.length - 1] - 8 > MAX_BYTES,
    "retained fewer entries than the caps allow",
  );

  // 3. Cursor: only entries newer than the cursor are returned.
  const full = systemLogDelta(0, -1);
  assert.strictEqual(full.since, 0);
  assert.strictEqual(full.entries.length, snapshot.length);
  recordSystemLog("[mcp] after cursor 1");
  recordSystemLog("[mcp] after cursor 2");
  const delta = systemLogDelta(full.cursor, full.epoch);
  assert.deepStrictEqual(delta.entries.map((entry) => entry.message), ["after cursor 2", "after cursor 1"]);
  assert.strictEqual(delta.since, full.cursor);
  assert.strictEqual(systemLogDelta(delta.cursor, delta.epoch).entries.length, 0, "nothing new since the cursor");
  clearSystemLogs();
  assert.strictEqual(systemLogDelta(delta.cursor, delta.epoch).since, 0, "a cleared list invalidates old cursors");

  // 4. Startup merge with the persisted file keeps exactly what the previous
  //    prune kept (retention, entry cap, byte cap, order).
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-system-log-"));
  try {
    fs.mkdirSync(path.join(root, ".aiworkhub", "runtime", "logs"), { recursive: true });
    fs.writeFileSync(path.join(root, ".aiworkhub", "project.json"), "{}\n");
    const logFile = path.join(root, ".aiworkhub", "runtime", "logs", "dashboard-system.json");
    const now = Date.now();
    const persisted = [];
    for (let i = 0; i < 1000; i += 1) {
      persisted.push({
        sequence: 5000 - i,
        timestamp: new Date(now - 60000 - i * 1000).toISOString(),
        level: "info",
        component: "mcp",
        message: `persisted ${i} ${wideText(560)}`,
      });
    }
    persisted[3] = { ...persisted[3], timestamp: "not-a-date" };
    persisted[5] = { ...persisted[5], timestamp: new Date(now - RETENTION_MS - 60000).toISOString() };
    fs.writeFileSync(logFile, JSON.stringify({ entries: persisted }));
    for (let i = 0; i < 300; i += 1) recordSystemLog(`[mcp stderr] startup ${i} ${wideText(600)}`);
    const startup = systemLogSnapshot();
    const expected = referencePrune([...startup, ...persisted]);
    assert.ok(expected.length < startup.length + persisted.length, "the merge must actually need pruning");
    const writesAtBind = systemLogStats.writes;
    bindSystemLogRepository(root);
    assert.deepStrictEqual(systemLogSnapshot(), expected, "merged log differs from the previous behaviour");

    // 5. A burst writes the file once, asynchronously, after the debounce.
    await awaitFlushed(writesAtBind + 1); // let the bind-scheduled flush land
    const syncWrites = [];
    const originals = {};
    for (const name of ["writeFileSync", "renameSync", "appendFileSync"]) {
      originals[name] = fs[name];
      fs[name] = function (...args) {
        syncWrites.push(name);
        return originals[name].apply(this, args);
      };
    }
    const writesBefore = systemLogStats.writes;
    try {
      for (let i = 0; i < 400; i += 1) recordSystemLog(`[mcp stderr] burst ${i} ${wideText(300)}`);
    } finally {
      for (const name of Object.keys(originals)) fs[name] = originals[name];
    }
    assert.deepStrictEqual(syncWrites, [], "no synchronous fs write on the per-line path");
    assert.strictEqual(systemLogStats.writes, writesBefore, "no file write inside the burst itself");
    await awaitFlushed(writesBefore + 1);
    assert.strictEqual(systemLogStats.writes, writesBefore + 1, "one write per burst, not per line");

    // Content after the flush equals the previous behaviour's retained set.
    const onDisk = JSON.parse(fs.readFileSync(logFile, "utf8"));
    assert.deepStrictEqual(onDisk.entries, systemLogSnapshot());
    assert.deepStrictEqual(onDisk.entries, referencePrune(onDisk.entries));
    assert.ok(onDisk.entries[0].message.startsWith("burst 399"), "newest entry first on disk");

    // A second burst is a second write.
    for (let i = 0; i < 50; i += 1) recordSystemLog(`[mcp] second burst ${i}`);
    await awaitFlushed(writesBefore + 2);
    assert.strictEqual(systemLogStats.writes, writesBefore + 2);
    assert.strictEqual(JSON.parse(fs.readFileSync(logFile, "utf8")).entries[0].message, "second burst 49");

    clearSystemLogs();
    assert.deepStrictEqual(JSON.parse(fs.readFileSync(logFile, "utf8")).entries, []);
  } finally {
    clearSystemLogs();
    fs.rmSync(root, { recursive: true, force: true });
  }

  console.log(`system-log-prune-cost: PASS (${LINES} lines in ${elapsed} ms, ${trimsDuringBurst} prunes, ${snapshot.length} retained)`);
}

main()
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  })
  .finally(() => {
    Module._resolveFilename = originalResolve;
  });
