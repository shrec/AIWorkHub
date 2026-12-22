"""NF-2026-02628: a dashboard webview orphaned by an extension-host restart must not lie.

After VS Code restarts the extension host without a window reload, the dashboard
webview survives in the renderer with no host listener: requestTaskDetail showed
"Loading task" forever and the last snapshot kept looking live.

Contract checked here (app.js loaded under the shared DOM shim, fake timers):
* requestTaskDetail arms a watchdog whose bound exceeds the host's 60 s
  TASK_DETAIL_REQUEST_TIMEOUT_MS; with no matching reply it clears Loading and
  names the recovery ('AIWorkHub: Open Dashboard' / Reload Window).
* A matching taskDetail cancels it; a reply for another task does not; a new
  selection replaces it, and an older watchdog never paints over a newer one.
  A late matching reply after the watchdog fired still renders.
* With auto refresh on, silence for a bounded multiple of the refresh interval
  raises a stale/disconnected banner; the next host message clears it.
* extension.js startOrphanedDashboardRecovery (extracted verbatim) closes an
  active orphaned dashboard tab and reopens the panel, and leaves a revived one alone.

The DOM shim is sliced from test_live_output_poll_rearm.py (its single
definition); the message listener and timers are captured from that shim's
window before app.js loads. One node invocation covers this file.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from test_live_output_poll_rearm import _HARNESS_JS as _OWNER_HARNESS_JS

VSCODE_EXT_DIR = Path(__file__).resolve().parents[1] / "vscode-extension"
APP_JS = VSCODE_EXT_DIR / "media" / "app.js"
EXTENSION_JS = VSCODE_EXT_DIR / "extension.js"

_SHIM_START = "class FakeElement {"
_SHIM_LOAD = 'const fs = require("fs");'
_SHIM_END = "const api = global.__AIWORKHUB_LIVE_OUTPUT_FORMATTING__;"
# The owner's DOM shim (fake elements, document, window) and its app.js loader,
# sliced from the owner harness (not copied) so a clock can be installed between them.
_DOM_SHIM_JS = _OWNER_HARNESS_JS[_OWNER_HARNESS_JS.index(_SHIM_START):_OWNER_HARNESS_JS.index(_SHIM_LOAD)]
_APP_LOADER_JS = _OWNER_HARNESS_JS[_OWNER_HARNESS_JS.index(_SHIM_LOAD):_OWNER_HARNESS_JS.index(_SHIM_END)]

_HARNESS_JS = r"""
"use strict";
const assert = require("assert");
const APP_JS = process.env.APP_JS;
const EXTENSION_JS = process.env.EXTENSION_JS;
""" + _DOM_SHIM_JS + r"""
// -- Fake clock with a real clearTimeout, installed before app.js loads ----------
const clock = { now: 1700000000000, seq: 0, pending: new Map() };
const fakeSetTimeout = (fn, delay) => {
  clock.seq += 1;
  clock.pending.set(clock.seq, { fn, delay: Number(delay || 0), at: clock.now + Number(delay || 0) });
  return clock.seq;
};
const fakeClearTimeout = (id) => { clock.pending.delete(id); };
function advance(ms) {
  const end = clock.now + ms;
  for (let guard = 0; guard < 100000; guard++) {
    let next = null;
    for (const [id, t] of clock.pending) {
      if (t.at <= end && (next === null || t.at < next[1].at)) next = [id, t];
    }
    if (next === null) { clock.now = end; return; }
    clock.pending.delete(next[0]);
    clock.now = next[1].at;
    next[1].fn();
  }
  throw new Error("fake clock: runaway timer chain");
}
Date.now = () => clock.now;
global.window.setTimeout = fakeSetTimeout;
global.window.clearTimeout = fakeClearTimeout;
let messageListener = null;
global.window.addEventListener = (type, fn) => { if (type === "message") messageListener = fn; };
""" + _APP_LOADER_JS + r"""
const api = global.__AIWORKHUB_LIVE_OUTPUT_FORMATTING__;
assert(api, "formatter/test hook exposed");
assert.strictEqual(typeof messageListener, "function", "app.js registered its host message listener");
const el = (s) => document.querySelector(s);
const hostSends = (message) => messageListener({ data: message });

const extSrc = fs.readFileSync(EXTENSION_JS, "utf8");
const hostTimeout = /const TASK_DETAIL_REQUEST_TIMEOUT_MS = (\d+);/.exec(extSrc);
assert(hostTimeout, "TASK_DETAIL_REQUEST_TIMEOUT_MS declared in extension.js");
const W = api.TASK_DETAIL_WATCHDOG_MS;
assert.ok(Number.isFinite(W) && W > Number(hostTimeout[1]), `watchdog ${W} ms exceeds host timeout ${hostTimeout[1]} ms`);
console.log("WATCHDOG_BOUND_ABOVE_HOST_TIMEOUT_OK");
const watchdogsPending = () => [...clock.pending.values()].filter((t) => t.delay === W).length;
const RECOVERY = /AIWorkHub: Open Dashboard/;
const RELOAD = /Reload Window/;

// (1) No reply: Loading clears with a recovery error after the bound -- not before.
api.requestTaskDetail("T-A");
assert.strictEqual(el("#detail-loading").hidden, false, "Loading shown while the request is in flight");
advance(W - 1);
assert.strictEqual(el("#detail-loading").hidden, false, "Loading still shown just under the bound");
assert.strictEqual(el("#detail-error").hidden, true, "no error just under the bound");
advance(2);
assert.strictEqual(el("#detail-loading").hidden, true, "watchdog cleared Loading");
assert.strictEqual(el("#detail-error").hidden, false, "watchdog showed the error panel");
assert.ok(RECOVERY.test(el("#detail-error").textContent), el("#detail-error").textContent);
assert.ok(RELOAD.test(el("#detail-error").textContent), el("#detail-error").textContent);
console.log("WATCHDOG_CLEARS_LOADING_WITH_ERROR_OK");

// (1b) A late matching reply after the watchdog fired still renders.
hostSends({ type: "taskDetail", payload: { ok: true, task: { task_id: "T-A", topic: "dashboard" } } });
assert.strictEqual(el("#detail-content").hidden, false, "late matching reply rendered");
assert.strictEqual(el("#detail-error").hidden, true, "late matching reply hid the watchdog error");
console.log("WATCHDOG_LATE_REPLY_RENDERS_OK");

// (2) A matching reply before the bound cancels the watchdog.
api.requestTaskDetail("T-B");
assert.strictEqual(watchdogsPending(), 1, "one watchdog armed for T-B");
advance(1000);
hostSends({ type: "taskDetail", payload: { ok: true, task: { task_id: "T-B", topic: "dashboard" } } });
assert.strictEqual(watchdogsPending(), 0, "matching reply cancelled the watchdog");
advance(W * 2);
assert.strictEqual(el("#detail-error").hidden, true, "no watchdog error after a matching reply");
assert.strictEqual(el("#detail-content").hidden, false, "matching reply stays rendered");
console.log("WATCHDOG_CANCELLED_BY_MATCHING_REPLY_OK");

// (3) A reply for another task does not cancel it.
api.requestTaskDetail("T-C");
hostSends({ type: "taskDetail", payload: { ok: true, task: { task_id: "T-OTHER", topic: "dashboard" } } });
assert.strictEqual(watchdogsPending(), 1, "reply for another task left the watchdog armed");
assert.strictEqual(el("#detail-loading").hidden, false, "reply for another task left Loading up");
advance(W + 1);
assert.strictEqual(el("#detail-loading").hidden, true, "watchdog still fired for T-C");
assert.ok(el("#detail-error").textContent.includes("T-C"), el("#detail-error").textContent);
console.log("WATCHDOG_NOT_CANCELLED_BY_OTHER_TASK_OK");

// (4) A new selection replaces the watchdog; the old one never paints over it.
api.requestTaskDetail("T-D");
advance(Math.floor(W / 2));
api.requestTaskDetail("T-E");
assert.strictEqual(watchdogsPending(), 1, "re-selection leaves exactly one watchdog");
advance(Math.ceil(W / 2) + 1);
assert.strictEqual(el("#detail-loading").hidden, false, "T-D's bound passing did not touch T-E");
assert.strictEqual(el("#detail-error").hidden, true, "no stale T-D error painted over T-E");
advance(Math.floor(W / 2));
assert.strictEqual(el("#detail-loading").hidden, true, "T-E's own watchdog fired at its bound");
assert.ok(el("#detail-error").textContent.includes("T-E"), el("#detail-error").textContent);
console.log("WATCHDOG_REPLACED_ON_NEW_SELECTION_OK");

// (5) Clearing the selection cancels the watchdog.
api.requestTaskDetail("T-F");
api.clearTaskDetail();
assert.strictEqual(watchdogsPending(), 0, "clearTaskDetail cancelled the watchdog");
console.log("WATCHDOG_CANCELLED_BY_CLEAR_OK");

// (6) Host silence raises the stale banner after the bound; a message clears it.
el("#auto-refresh").checked = true;
el("#refresh-interval").value = "10000";
el("#offline-alert").hidden = true;
el("#connection-label").textContent = "Live";
hostSends({ type: "nf02628Ping" });
const bound = api.hostSilenceBoundMs();
assert.strictEqual(bound, 30000, "bound is a multiple of the selected refresh interval");
advance(bound - 1);
assert.strictEqual(el("#offline-alert").hidden, true, "no banner just under the bound");
advance(2);
assert.strictEqual(el("#offline-alert").hidden, false, "stale banner shown after silence");
assert.ok(/stale/i.test(el("#offline-alert-title").textContent), el("#offline-alert-title").textContent);
assert.ok(RECOVERY.test(el("#offline-alert-message").textContent), el("#offline-alert-message").textContent);
assert.ok(RELOAD.test(el("#offline-alert-message").textContent), el("#offline-alert-message").textContent);
assert.strictEqual(el("#connection-label").textContent, "Disconnected", "header no longer claims Live");
console.log("STALE_BANNER_AFTER_SILENCE_OK");
hostSends({ type: "nf02628Ping" });
assert.strictEqual(el("#offline-alert").hidden, true, "next host message cleared the banner");
assert.strictEqual(el("#connection-label").textContent, "Live", "header restored on the next host message");
console.log("STALE_BANNER_CLEARED_BY_MESSAGE_OK");

// (6b) Auto refresh off: the host is legitimately silent, so no banner.
el("#auto-refresh").checked = false;
hostSends({ type: "nf02628Ping" });
advance(api.hostSilenceBoundMs() * 4);
assert.strictEqual(el("#offline-alert").hidden, true, "no banner while auto refresh is off");
console.log("STALE_BANNER_QUIET_WHEN_AUTO_REFRESH_OFF_OK");

// (7) Host: startOrphanedDashboardRecovery, extracted verbatim from extension.js.
function extractFunction(src, header) {
  const start = src.indexOf(header);
  assert(start >= 0, `${header} is present in extension.js`);
  let depth = 0;
  for (let i = src.indexOf("{", start); i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") { depth--; if (depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error(`${header} body never closes`);
}
const graceMatch = /const ORPHANED_DASHBOARD_GRACE_MS = (\d+);/.exec(extSrc);
assert(graceMatch, "ORPHANED_DASHBOARD_GRACE_MS declared in extension.js");
const recoverySrc = [
  graceMatch[0],
  extractFunction(extSrc, "function isDashboardWebviewTab(tab) {"),
  extractFunction(extSrc, "function startOrphanedDashboardRecovery(context) {"),
].join("\n");
const activateIdx = extSrc.indexOf("registerWebviewPanelSerializer(PANEL_VIEW_TYPE");
const recoveryCallIdx = extSrc.indexOf("context.subscriptions.push(startOrphanedDashboardRecovery(context));");
assert.ok(activateIdx >= 0 && recoveryCallIdx > activateIdx, "activation starts recovery after registering the serializer");

class TabInputWebview { constructor(viewType) { this.viewType = viewType; } }
function makeHost(tabs, initialPanel) {
  const listeners = [];
  const closed = [];
  const opened = [];
  const fakeVscode = {
    TabInputWebview,
    window: {
      tabGroups: {
        all: [{ tabs }],
        onDidChangeTabs(fn) { listeners.push(fn); return { dispose() {} }; },
        close(list) { closed.push(...list); return Promise.resolve(true); },
      },
    },
  };
  const build = new Function(
    "vscode", "PANEL_VIEW_TYPE", "debugTrace", "recordSystemLog", "sanitizeErrorMessage",
    "setTimeout", "clearTimeout", "initialPanel", "opened",
    "let panel = initialPanel;\n" +
    "function openDashboardCommand(uri) { opened.push(uri); panel = { reopened: true }; return Promise.resolve(); }\n" +
    recoverySrc + "\nreturn { startOrphanedDashboardRecovery, getPanel: () => panel };",
  );
  const host = build(
    fakeVscode, "aiworkhub.dashboard", () => {}, () => {}, (e) => String(e),
    fakeSetTimeout, fakeClearTimeout, initialPanel, opened,
  );
  return { host, listeners, closed, opened };
}
const GRACE = Number(graceMatch[1]);
const flush = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
  // An active dashboard tab this host never revived is closed and reopened.
  {
    const orphan = { isActive: true, input: new TabInputWebview("mainThreadWebview-aiworkhub.dashboard") };
    const other = { isActive: true, input: new TabInputWebview("mainThreadWebview-other.view") };
    const h = makeHost([orphan, other], null);
    const sub = h.host.startOrphanedDashboardRecovery({ extensionUri: "ext-uri" });
    advance(GRACE - 1);
    assert.strictEqual(h.closed.length, 0, "no recovery inside the grace bound");
    advance(2);
    await flush(); await flush();
    assert.deepStrictEqual(h.closed, [orphan], "only the orphaned dashboard tab was closed");
    assert.deepStrictEqual(h.opened, ["ext-uri"], "a fresh dashboard panel was opened");
    sub.dispose();
    console.log("HOST_ORPHAN_TAB_REOPENED_OK");
  }
  // A revived panel (or a background tab awaiting lazy deserialize) is left alone.
  {
    const revived = { isActive: true, input: new TabInputWebview("mainThreadWebview-aiworkhub.dashboard") };
    const h = makeHost([revived], { revived: true });
    h.host.startOrphanedDashboardRecovery({ extensionUri: "ext-uri" });
    advance(GRACE * 3);
    await flush();
    assert.strictEqual(h.closed.length + h.opened.length, 0, "revived panel untouched");
    const background = { isActive: false, input: new TabInputWebview("mainThreadWebview-aiworkhub.dashboard") };
    const h2 = makeHost([background], null);
    const sub2 = h2.host.startOrphanedDashboardRecovery({ extensionUri: "ext-uri" });
    advance(GRACE * 3);
    await flush();
    assert.strictEqual(h2.closed.length + h2.opened.length, 0, "background tab untouched");
    sub2.dispose();
    assert.strictEqual([...clock.pending.values()].filter((t) => t.delay === GRACE).length, 0, "dispose leaves no timer");
    console.log("HOST_REVIVED_OR_BACKGROUND_TAB_UNTOUCHED_OK");
  }
  console.log("dashboard-orphaned-webview.harness: ok");
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _run_harness() -> subprocess.CompletedProcess:
    node = shutil.which("node")
    if node is None:
        pytest.skip("required executable 'node' is unavailable in this sandbox")
    return subprocess.run(
        [node, "-"],
        input=_HARNESS_JS,
        # Node 24 on Windows aborts at startup (ncrypto::CSPRNG) without SYSTEMROOT.
        env={
            "APP_JS": str(APP_JS),
            "EXTENSION_JS": str(EXTENSION_JS),
            "PATH": os.environ.get("PATH", ""),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture(scope="module")
def harness() -> subprocess.CompletedProcess:
    result = _run_harness()
    assert result.returncode == 0, f"harness failed\nstdout={result.stdout!r}\nstderr={result.stderr!r}"
    return result


def test_harness_completes_all_claims(harness: subprocess.CompletedProcess) -> None:
    assert "dashboard-orphaned-webview.harness: ok" in harness.stdout


@pytest.mark.parametrize(
    "marker",
    [
        "WATCHDOG_BOUND_ABOVE_HOST_TIMEOUT_OK",
        "WATCHDOG_CLEARS_LOADING_WITH_ERROR_OK",
        "WATCHDOG_LATE_REPLY_RENDERS_OK",
        "WATCHDOG_CANCELLED_BY_MATCHING_REPLY_OK",
        "WATCHDOG_NOT_CANCELLED_BY_OTHER_TASK_OK",
        "WATCHDOG_REPLACED_ON_NEW_SELECTION_OK",
        "WATCHDOG_CANCELLED_BY_CLEAR_OK",
        "STALE_BANNER_AFTER_SILENCE_OK",
        "STALE_BANNER_CLEARED_BY_MESSAGE_OK",
        "STALE_BANNER_QUIET_WHEN_AUTO_REFRESH_OFF_OK",
        "HOST_ORPHAN_TAB_REOPENED_OK",
        "HOST_REVIVED_OR_BACKGROUND_TAB_UNTOUCHED_OK",
    ],
)
def test_claim_marker_printed(harness: subprocess.CompletedProcess, marker: str) -> None:
    assert marker in harness.stdout, harness.stdout


def test_app_js_no_longer_claims_restart_always_deserializes() -> None:
    from _vscode_source import app_source

    source = app_source()
    assert "does NOT\n// always deserialize after an extension-host restart" in source
