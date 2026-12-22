"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const extension = fs.readFileSync(path.join(root, "extension.js"), "utf8");
const app = fs.readFileSync(path.join(root, "media/app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "media/app.css"), "utf8");

for (const token of [
  'class="header-insights"',
  'id="tab-storage"',
  'id="panel-storage"',
  'id="storage-list"',
  'id="header-storage"',
  'id="header-storage-managed"',
  'id="header-storage-free"',
  'id="header-session-manager"',
  'id="header-ai-memory"',
  'id="header-kb"',
  'id="header-preflight"',
  'id="storage-cleanup-preview"',
  'id="storage-registration-prune"',
  'id="terminal-log-cleanup-preview"',
  'id="runtime-cleanup-preview"',
  'id="reload-alert-title"',
  'snapshotDelayed: "snapshotDelayed"',
  "MCP_DASHBOARD_SNAPSHOT_TIMEOUT_MS",
]) {
  assert.ok(extension.includes(token), `missing dashboard storage UI token: ${token}`);
}
assert.ok(
  extension.indexOf('class="header-actions"') < extension.indexOf('class="header-insights"'),
  "storage and Source Graph cards must live in a dedicated row below the main header controls"
);
for (const token of [
  "function formatBytes(value)",
  "function renderStorage(snapshot)",
  "snapshot.storage_usage",
  "Safe reclaimable",
  'panel("storage", (view) => renderStorage(view));',
  "elements.headerStorageManaged.textContent",
  "snapshot.project_context_telemetry",
  "elements.headerSessionManagerValue",
  "elements.headerAiMemoryValue",
  "elements.headerKbValue",
  "context matches",
  "matches · ${formatBytes(bytes)} returned",
  "elements.headerPreflightValue",
  "snapshot.environment_preflight",
  'coverageStatus === "degraded"',
  '"Degraded"',
  "secure routes",
  "unavailable",
  "platform/policy excluded",
  "eligible_route_count",
  "provider_summary",
  "Repository components",
  "Retention dry run",
  "This repository only",
  "requestStorageCleanup",
  "requestStorageRegistrationPrune",
  "Stale registrations",
  "requestStorageRestore",
  "requestStoragePurge",
  "Quarantine batches",
  "Terminal log retention",
  "requestTerminalLogCleanup",
  "requestTerminalLogRestore",
  "requestTerminalLogPurge",
  "Extension runtime cache",
  "requestRuntimeCleanup",
  "requestRuntimeRestore",
  "requestRuntimePurge",
  'elements.reloadAlertTitle.textContent = payload.repairAttempted',
  '"Runtime repair failed"',
  'case "snapshotDelayed"',
  'setConnection("degraded", "Snapshot delayed")',
  "MCP connection remains available",
]) {
  assert.ok(app.includes(token), `missing storage renderer token: ${token}`);
}
assert.ok(
  extension.includes('await pushRuntimeInfo(view);') && extension.includes('await pushSnapshot(view);'),
  "dashboard Retry must advance runtime repair and refresh the snapshot",
);
const dashboardStatic = fs.readFileSync(
  path.join(root, "..", "src", "aiworkhub", "dashboard_static", "dashboard.js"),
  "utf8",
);
for (const [name, source] of [["app.js", app], ["dashboard.js", dashboardStatic]]) {
  for (const token of [
    "retention_preview",
    "over_limit_bytes",
    "Over the ${formatBytes(retention.max_bytes)} cap by ${formatBytes(",
    " · over cap by ${formatBytes(",
    'removeAttribute("title")',
  ]) {
    assert.ok(source.includes(token), `${name} is missing the storage over-cap wiring: ${token}`);
  }
}
assert.ok(
  /function applyStorageOverCap[\s\S]*?setTileHealth\(card, "warn"\)/.test(app),
  "app.js applyStorageOverCap must call setTileHealth(card, \"warn\")",
);
assert.ok(
  app.includes("applyStorageOverCap(elements.headerStorage, storage);"),
  "app.js must apply the over-cap state on both header storage render paths",
);
assert.strictEqual(
  app.split("applyStorageOverCap(elements.headerStorage, storage);").length - 1,
  2,
  "app.js must apply the over-cap state in the full and summary header renders",
);
assert.ok(!css.includes("storage-over-cap"), "dead storage-over-cap styling must not return");
assert.ok(css.includes(".storage-row"), "storage dashboard styling is missing");
assert.ok(css.includes(".storage-section-title"), "storage section styling is missing");
assert.ok(css.includes(".storage-batch-row"), "storage quarantine styling is missing");
// This used to be `css.includes("grid-template-columns: repeat(6")`, which
// never touched the AI-infrastructure strip at all -- it matched
// `.summary-strip { grid-template-columns: repeat(6, ...) }` further down the
// file. The strip it names is `.header-insights`, and it now sizes
// intrinsically: the cards share one full-width row whenever a row can hold
// them, and wrap instead of overflowing when it cannot, without a breakpoint.
const headerInsights = css.match(/\.header-insights \{([^}]*)\}/);
assert.ok(headerInsights, "the AI infrastructure strip must exist");
assert.ok(
  /grid-template-columns:\s*repeat\(auto-fit,\s*minmax\(min\(100%,\s*\d+px\),\s*1fr\)\)/.test(headerInsights[1]),
  "AI infrastructure cards must fill one row intrinsically, not at a fixed column count",
);
const insightCard = css.match(/\.header-insight-card \{([^}]*)\}/);
assert.ok(insightCard, "the AI infrastructure card rule must exist");
assert.ok(/align-items:\s*center/.test(insightCard[1]), "AI infrastructure cards must be centered");
console.log("storage dashboard contract: ok");
