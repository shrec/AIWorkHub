"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");

const fakeVscode = {
  workspace: { workspaceFolders: [], getConfiguration: () => ({ get: (_key, fallback) => fallback }) },
  window: {},
  Uri: {},
  EventEmitter: class {},
  CancellationTokenSource: class {},
  ProgressLocation: { Notification: 15 },
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
const extensionPath = path.resolve(__dirname, "..", "extension.js");
delete require.cache[extensionPath];
const { __testInternals } = require(extensionPath);
Module._load = originalLoad;

__testInternals.clearSystemLogs();
__testInternals.recordSystemLog("[runtime] ready");
__testInternals.recordSystemLog("[mcp stderr] warning: opaque_abcdefghijklmnopqrstuvwxyz123456");
__testInternals.recordSystemLog("[mcp stderr] Processing request of type CallToolRequest");
let entries = __testInternals.systemLogSnapshot();
assert.equal(entries.length, 3);
assert.equal(entries[0].component, "mcp stderr");
assert.equal(entries[0].level, "info");
assert.equal(entries[1].level, "warning");
assert.ok(entries[1].message.includes("[REDACTED]"));
assert.equal(entries[2].component, "runtime");
assert.ok(!entries[1].message.includes("opaque_abcdefghijklmnopqrstuvwxyz123456"));

__testInternals.clearSystemLogs();
__testInternals.recordSystemLog(
  "ERROR mcp tool=aiworkhub_agent_launch_task failed error=launch_dispatch_timeout_exceeded duration_ms=22",
);
entries = __testInternals.systemLogSnapshot();
assert.equal(entries.length, 1);
assert.ok(entries[0].message.includes("tool=aiworkhub_agent_launch_task"));
assert.ok(entries[0].message.includes("error=launch_dispatch_timeout_exceeded"));
assert.ok(!entries[0].message.includes("[REDACTED]"));

__testInternals.clearSystemLogs();
// Built from two parts: this file must hold no key-shaped literal, which GitHub push
// protection refuses on form alone.
const fakeToken = "sk_live_" + "abcdefghijklmnopqrstuvwxyz0123";
__testInternals.recordSystemLog(`ERROR mcp tool=Abcdefghij0123456789ABCDEFGHIJ failed token=${fakeToken}`);
entries = __testInternals.systemLogSnapshot();
assert.ok(entries[0].message.includes("tool=[REDACTED]"));
assert.ok(entries[0].message.includes("token=[REDACTED]"));
assert.ok(!entries[0].message.includes(fakeToken));
__testInternals.clearSystemLogs();
__testInternals.recordSystemLog("[runtime] ready");
__testInternals.recordSystemLog("[mcp stderr] warning: opaque_abcdefghijklmnopqrstuvwxyz123456");
__testInternals.recordSystemLog("[mcp stderr] Processing request of type CallToolRequest");

for (let index = 0; index < 240; index += 1) {
  __testInternals.recordSystemLog(`[mcp] event ${index}`);
}
entries = __testInternals.systemLogSnapshot();
assert.equal(entries.length, 243);
assert.equal(entries[0].message, "event 239");

const app = require("./helpers/source-text").appSource();
const css = require("./helpers/source-text").appCss();
const extension = require("./helpers/source-text").extensionSource();
assert.ok(app.includes("function renderSystemLogs"));
assert.ok(app.includes('type: "copySystemLogs"'));
assert.ok(app.includes('type: "clearSystemLogs"'));
assert.ok(css.includes(".system-log-terminal"));
assert.ok(extension.includes('id="system-log-dialog"'));
assert.ok(extension.includes('id="last-system-log"'));
assert.ok(extension.includes('id="ai-memory-dialog"'));
assert.ok(extension.includes('"requestSystemLogs"'));
assert.ok(app.includes('type: "requestSystemLogs"'));

// Host side: a view receives only entries newer than its cursor.
__testInternals.clearSystemLogs();
__testInternals.recordSystemLog("[mcp] first");
__testInternals.recordSystemLog("[mcp] second");
const firstPaint = __testInternals.systemLogDelta(0, -1);
assert.equal(firstPaint.since, 0);
assert.deepEqual(firstPaint.entries.map((entry) => entry.message), ["second", "first"]);
__testInternals.recordSystemLog("[mcp] third");
const nextPaint = __testInternals.systemLogDelta(firstPaint.cursor, firstPaint.epoch);
assert.equal(nextPaint.since, firstPaint.cursor);
assert.deepEqual(nextPaint.entries.map((entry) => entry.message), ["third"]);
assert.equal(__testInternals.systemLogDelta(nextPaint.cursor, nextPaint.epoch).entries.length, 0);

// Webview side: run the real render functions against a minimal DOM.
function fakeList() {
  const list = {
    children: [],
    replaceChildren(...nodes) {
      this.children = nodes.flatMap((node) => (node.isFragment ? node.children : [node]));
    },
    insertBefore(fragment) {
      this.children = [...fragment.children, ...this.children];
    },
    get firstChild() {
      return this.children[0] || null;
    },
    get childElementCount() {
      return this.children.length;
    },
    get lastElementChild() {
      const owner = this;
      return { remove() { owner.children.pop(); } };
    },
  };
  return list;
}
const renderSource = app.slice(
  app.indexOf("const SYSTEM_LOG_VIEW_LIMIT"),
  app.indexOf("function renderMemoryEntries"),
);
assert.ok(renderSource.includes("function renderSystemLogs"));
const posted = [];
const webviewState = { systemLogs: [], systemLogCursor: -1 };
const webviewElements = { systemLogList: fakeList(), systemLogCount: {}, lastSystemLog: {} };
const renderSystemLogs = new Function(
  "state", "elements", "createElement", "asArray", "document", "vscode",
  `${renderSource}\nreturn renderSystemLogs;`,
)(
  webviewState,
  webviewElements,
  (tag, className, text) => ({ tag, className, text, append() {} }),
  (value) => (Array.isArray(value) ? value : []),
  { createDocumentFragment: () => ({ isFragment: true, children: [], appendChild(node) { this.children.push(node); } }) },
  { postMessage: (message) => posted.push(message) },
);
const logEntry = (n) => ({ sequence: n, timestamp: new Date().toISOString(), level: "info", component: "mcp", message: `e${n}` });
const rows = () => webviewElements.systemLogList.children;

renderSystemLogs({ system_logs: [logEntry(3), logEntry(2), logEntry(1)], system_log_since: 0, system_log_cursor: 3 });
assert.equal(rows().length, 3);
assert.equal(webviewElements.systemLogCount.textContent, "3 events");
const paintedRows = rows().slice();

// A delta appends only the new rows; existing rows are the same objects.
renderSystemLogs({ system_logs: [logEntry(5), logEntry(4)], system_log_since: 3, system_log_cursor: 5 });
assert.equal(rows().length, 5);
assert.deepEqual(rows().slice(2), paintedRows);
assert.equal(webviewElements.systemLogCount.textContent, "5 events");
assert.ok(webviewElements.lastSystemLog.textContent.endsWith("e5"));

// Re-rendering an already applied payload changes nothing.
renderSystemLogs({ system_logs: [logEntry(5), logEntry(4)], system_log_since: 3, system_log_cursor: 5 });
assert.equal(rows().length, 5);
assert.deepEqual(posted, []);

// A delta that does not continue from this view's cursor asks for a resync.
renderSystemLogs({ system_logs: [logEntry(9)], system_log_since: 7, system_log_cursor: 9 });
assert.equal(rows().length, 5);
assert.deepEqual(posted, [{ type: "requestSystemLogs" }]);

// A full replacement (resync or clear) rebuilds the list.
renderSystemLogs({ system_logs: [logEntry(12)], system_log_since: 0, system_log_cursor: 12 });
assert.equal(rows().length, 1);
renderSystemLogs({ system_logs: [], system_log_since: 0, system_log_cursor: 13 });
assert.equal(rows().length, 1);
assert.equal(rows()[0].text, "No system events yet");
assert.equal(webviewElements.systemLogCount.textContent, "0 events");

console.log("system log dashboard contract: ok");
