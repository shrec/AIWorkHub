"use strict";

const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const retention = require("../runtime-retention");

function writeJson(filePath, value) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, `${JSON.stringify(value)}\n`);
}

function generation(storageRoot, name, createdAt) {
  const root = path.join(storageRoot, "runtime", "generations", name);
  fs.mkdirSync(path.join(root, "runtime", "aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(root, "runtime", "aiworkhub", "server.py"), name.repeat(3));
  writeJson(path.join(root, "manifest.json"), {
    schema_id: retention.GENERATION_SCHEMA,
    version: name.split("-")[0],
    fingerprint: name.slice(-64).padStart(64, "a").slice(0, 64),
    created_at: createdAt,
  });
  return root;
}

function fixture() {
  const storageRoot = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-runtime-retention-"));
  const nowMs = Date.parse("2026-07-30T00:00:00.000Z");
  const names = [
    `0.7.4-${"1".repeat(64)}`,
    `0.7.5-${"2".repeat(64)}`,
    `0.7.6-${"3".repeat(64)}`,
    `0.7.7-${"4".repeat(64)}`,
    `0.8.0-${"5".repeat(64)}`,
  ];
  names.forEach((name, index) => generation(
    storageRoot,
    name,
    new Date(nowMs - (20 - index) * 86400000).toISOString(),
  ));
  writeJson(path.join(storageRoot, "runtime", "current.json"), {
    schema_id: retention.GENERATION_SCHEMA,
    generation: names[4],
  });
  writeJson(path.join(storageRoot, "runtime", "retention.json"), {
    schema_id: retention.RETENTION_MARKER_SCHEMA,
    enabled_at: new Date(nowMs - 10 * 86400000).toISOString(),
  });
  return { storageRoot, nowMs, names };
}

{
  const value = fixture();
  try {
    const preview = retention.scan({ ...value, isPidAlive: () => false });
    assert.equal(preview.ok, true);
    assert.equal(preview.generation_count, 5);
    assert.deepEqual(preview.candidates.map((item) => item.name), value.names.slice(0, 2));
    assert.equal(preview.protected_count, 3);
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const value = fixture();
  try {
    fs.rmSync(path.join(value.storageRoot, "runtime", "retention.json"));
    const preview = retention.scan({ ...value, isPidAlive: () => false });
    assert.equal(preview.rollout_ready, false);
    assert.equal(preview.candidate_count, 0, "pre-feature generations need one full safety window");
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const value = fixture();
  try {
    const leases = path.join(value.storageRoot, "runtime", "generations", value.names[0], "leases");
    fs.mkdirSync(leases, { recursive: true });
    fs.writeFileSync(path.join(leases, "unknown.json"), "not-json\n");
    const preview = retention.scan({ ...value, isPidAlive: () => false });
    assert.deepEqual(preview.candidates.map((item) => item.name), [value.names[1]]);
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const value = fixture();
  try {
    const lease = retention.acquireLease({
      generationRoot: path.join(value.storageRoot, "runtime", "generations", value.names[0]),
      windowId: "window_test",
      pid: process.pid,
    });
    const preview = retention.scan({ ...value, isPidAlive: () => true });
    assert.deepEqual(preview.candidates.map((item) => item.name), [value.names[1]]);
    lease.dispose();
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const value = fixture();
  try {
    const preview = retention.scan({ ...value, isPidAlive: () => false });
    const moved = retention.quarantine({
      ...value,
      isPidAlive: () => false,
      previewDigest: preview.preview_digest,
      confirm: true,
    });
    assert.equal(moved.quarantined, 2);
    assert.equal(retention.listBatches(value).count, 1);
    assert.ok(!fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[0])));
    const restored = retention.restore({
      storageRoot: value.storageRoot,
      batchId: moved.batch_id,
      confirm: true,
    });
    assert.equal(restored.restored, 2);
    assert.ok(fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[0])));
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const value = fixture();
  try {
    const preview = retention.scan({ ...value, isPidAlive: () => false });
    const moved = retention.quarantine({ ...value, isPidAlive: () => false, previewDigest: preview.preview_digest, confirm: true });
    assert.throws(
      () => retention.purge({ storageRoot: value.storageRoot, batchId: moved.batch_id, confirm: true, nowMs: value.nowMs }),
      /runtime_retention_undo_window_active/,
    );
    const purged = retention.purge({ storageRoot: value.storageRoot, batchId: moved.batch_id, confirm: true, nowMs: value.nowMs + retention.UNDO_MS + 1 });
    assert.equal(purged.purged, true);
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

// autoPrune: the unattended prune reuses scan, quarantine and purge. It keeps the
// current, latest KEEP_GENERATIONS and leased generations, keeps a batch inside
// its undo window, purges it after UNDO_MS, and a second run is a no-op.
{
  const value = fixture();
  try {
    const first = retention.autoPrune({ ...value, isPidAlive: () => false });
    assert.equal(first.quarantined, 2);
    assert.deepEqual(first.errors, []);
    assert.equal(first.purged_batches, 0);
    assert.ok(!fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[0])));
    assert.ok(!fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[1])));
    for (const name of value.names.slice(2)) {
      assert.ok(fs.existsSync(path.join(value.storageRoot, "runtime", "generations", name)), `kept ${name}`);
    }
    const inside = retention.autoPrune({
      storageRoot: value.storageRoot,
      nowMs: value.nowMs + retention.UNDO_MS - 1,
      isPidAlive: () => false,
    });
    assert.equal(inside.purged_batches, 0);
    assert.equal(retention.listBatches(value).count, 1);
    const expired = retention.autoPrune({
      storageRoot: value.storageRoot,
      nowMs: value.nowMs + retention.UNDO_MS + 1,
      isPidAlive: () => false,
    });
    assert.equal(expired.purged_batches, 1);
    assert.ok(expired.purged_bytes > 0);
    assert.equal(retention.listBatches(value).count, 0);
    const again = retention.autoPrune({
      storageRoot: value.storageRoot,
      nowMs: value.nowMs + retention.UNDO_MS + 1,
      isPidAlive: () => false,
    });
    assert.deepEqual(again, { quarantined: 0, purged_batches: 0, purged_bytes: 0, errors: [] });
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const value = fixture();
  try {
    const lease = retention.acquireLease({
      generationRoot: path.join(value.storageRoot, "runtime", "generations", value.names[0]),
      windowId: "window_test",
      pid: process.pid,
    });
    const result = retention.autoPrune({ ...value, isPidAlive: () => true });
    assert.equal(result.quarantined, 1);
    assert.ok(fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[0])));
    assert.ok(!fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[1])));
    lease.dispose();
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

{
  const storageRoot = fs.mkdtempSync(path.join(os.tmpdir(), "aiworkhub-runtime-retention-"));
  try {
    fs.mkdirSync(path.join(storageRoot, "runtime"), { recursive: true });
    fs.writeFileSync(path.join(storageRoot, "runtime", "generations"), "not-a-directory\n");
    const result = retention.autoPrune({ storageRoot, isPidAlive: () => false });
    assert.equal(result.quarantined, 0);
    assert.deepEqual(result.errors, ["scan:runtime_generations_root_invalid"]);
  } finally {
    fs.rmSync(storageRoot, { recursive: true, force: true });
  }
}

// A transient Windows rename refusal must not lose the manifest: once a generation
// has moved, a manifest that still says "planned" can no longer restore it.
{
  const value = fixture();
  const originalRename = fs.renameSync;
  let refused = 0;
  fs.renameSync = (from, to) => {
    if (path.basename(to) === "manifest.json" && refused < 2) {
      refused += 1;
      throw Object.assign(new Error("EPERM: operation not permitted, rename"), { code: "EPERM" });
    }
    return originalRename(from, to);
  };
  try {
    const preview = retention.scan({ ...value, isPidAlive: () => false });
    const moved = retention.quarantine({ ...value, isPidAlive: () => false, previewDigest: preview.preview_digest, confirm: true });
    assert.equal(refused, 2);
    assert.equal(retention.restore({ storageRoot: value.storageRoot, batchId: moved.batch_id, confirm: true }).restored, 2);
  } finally {
    fs.renameSync = originalRename;
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
}

console.log("runtime retention lifecycle: ok");

// NF-2026-02223: the worker-thread scan is the same scan, byte for byte.
(async () => {
  const value = fixture();
  try {
    const options = { storageRoot: value.storageRoot, nowMs: value.nowMs };
    const viaWorker = await retention.scanAsync(options);
    const onThread = retention.scan(options);
    assert.deepStrictEqual(viaWorker, onThread);
    assert.equal(viaWorker.preview_digest, onThread.preview_digest);
    assert.deepEqual(viaWorker.candidates.map((item) => item.name), value.names.slice(0, 2));
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
  console.log("runtime retention scanAsync: ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});

// autoPruneAsync runs the same autoPrune on a worker thread and must agree with it.
(async () => {
  const value = fixture();
  try {
    const result = await retention.autoPruneAsync({ storageRoot: value.storageRoot, nowMs: value.nowMs });
    assert.equal(result.quarantined, 2);
    assert.deepEqual(result.errors, []);
    assert.ok(!fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[0])));
    assert.ok(fs.existsSync(path.join(value.storageRoot, "runtime", "generations", value.names[4])));
  } finally {
    fs.rmSync(value.storageRoot, { recursive: true, force: true });
  }
  console.log("runtime retention autoPruneAsync: ok");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
