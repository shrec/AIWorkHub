"use strict";

// NF-2026-02910: cards waiting without a manager decision reach the owner.
//
// * host (extension.js): paintFullSnapshot forwards callback_delivery --
//   wake_path and owner_escalations from dispatcher_health -- to the Webview
//   as data, and raises one VS Code warning per refresh with new records;
//   notified identities persist in workspaceState across a window reload.
// * Webview (media/app.js): one banner while the wake path is missing or a
//   record is listed, built with createElement/textContent only.
//
// Run: node --test vscode-extension/test/owner-escalation-banner.test.js

const assert = require("assert");
const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const test = require("node:test");
const vm = require("vm");

const root = path.resolve(__dirname, "..");
const extension = fs.readFileSync(path.join(root, "extension.js"), "utf8");
const app = fs.readFileSync(path.join(root, "media", "app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "media", "app.css"), "utf8");

function between(source, begin, end) {
  const start = source.indexOf(begin);
  const stop = source.indexOf(end, start + begin.length);
  assert.ok(start >= 0 && stop > start, `cannot extract ${begin}`);
  return source.slice(start, stop);
}

function sliceFunction(source, name, next) {
  return between(source, `function ${name}(`, `function ${next}(`);
}

const hostBlock = between(extension, "// Owner escalation notice (host).", "// End owner escalation notice.");
const displayText = between(extension, "function hubMailDisplayText(", "async function notifyHubMailRequest(");
const sanitize = sliceFunction(extension, "sanitizeWebviewPayload", "redactLiveOutputHostPaths");
const paint = sliceFunction(extension, "paintFullSnapshot", "paintLateSnapshotReply");
// The per-slice post planner and the digest helpers it calls (NF-2026-02966).
const digestBlock = between(extension, "function isPlainSnapshotObject(", "function snapshotSectionDigests(");
const planBlock = between(extension, "const SYSTEM_LOG_SLICE_KEYS = ", "function paintFullSnapshot(");
const appBlock = between(app, "// Owner escalation banner (read-only).", "// End owner escalation banner.");

const hostile = '<img src=x onerror="alert(1)">';
const plain = (value) => JSON.parse(JSON.stringify(value));
const tick = () => new Promise((resolve) => setImmediate(resolve));

function record(taskId, state = "review_ready", extra = {}) {
  return {
    escalation_id: `${taskId}-${state}`.toLowerCase(),
    task_id: taskId,
    state,
    request_id: "req-1",
    waiting_since: "2026-12-20T10:00:00+00:00",
    ...extra,
  };
}

function snapshot(records, wake = { state: "live" }, tasks = {}, extra = {}) {
  return { tasks, callback_delivery: { ok: true, wake_path: wake, owner_escalations: records, ...extra } };
}

// ---- static contract --------------------------------------------------------

test("the facts come from the existing snapshot: no poll, timer or extra call", () => {
  for (const [name, text] of [["host block", hostBlock], ["paintFullSnapshot", paint], ["banner block", appBlock]]) {
    for (const banned of ["setInterval", "setTimeout", "callTool", "_callToolRaw", "postMessage({ type: \"request"]) {
      assert.ok(!text.includes(banned), `${name} must not add ${banned}`);
    }
  }
  assert.ok(/notifyOwnerEscalations\(payload\);/.test(paint), "the full-snapshot paint raises the notice");
  assert.ok(extension.includes('id="owner-escalation-alert"'), "the banner markup is missing");
  assert.ok(app.includes('ownerEscalationAlert: document.querySelector("#owner-escalation-alert")'));
  // NF-2026-02966: renderSnapshot renders each panel through runSnapshotPanel with
  // the read-tracked view, so the banner call takes `view`, not `snapshot`.
  assert.ok(between(app, "function renderSnapshot(", "applyHistorySnapshot(snapshot);").includes("renderOwnerEscalationBanner(view)"));
  assert.ok(css.includes(".source-alert.owner-escalation-alert"));
  for (const sink of ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "setAttribute("]) {
    assert.ok(!appBlock.includes(sink), `the banner must not use ${sink}`);
  }
});

// ---- host harness -----------------------------------------------------------

function makeMemento() {
  const data = new Map();
  return {
    data,
    get: (key) => data.get(key),
    update: (key, value) => {
      data.set(key, plain(value));
      return Promise.resolve();
    },
  };
}

// One extension host. A second call with the same memento is a window reload:
// fresh module state, the same workspaceState.
function host(memento) {
  const sandbox = {
    warnings: [],
    commands: [],
    choice: undefined,
    EXT_ID: "aiworkhub",
    extensionContext: { workspaceState: memento },
    debugTrace: () => {},
    debugErrorFields: () => ({}),
    OUTBOUND_TYPES: { snapshot: "snapshot" },
    crypto,
    systemLogSnapshot: () => ({}),
    runtimeRetentionSnapshotFields: () => ({}),
    noteDashboardSnapshotPainted: () => {},
    markDashboardFirstConnect: () => {},
  };
  sandbox.vscode = {
    window: {
      showWarningMessage: (message, ...actions) => {
        sandbox.warnings.push({ message, actions });
        return Promise.resolve(sandbox.choice);
      },
    },
    commands: {
      executeCommand: (id) => {
        sandbox.commands.push(id);
        return Promise.resolve();
      },
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(
    [displayText, sanitize, digestBlock, planBlock, hostBlock, paint, "this.paintFullSnapshot = paintFullSnapshot;"].join("\n"),
    sandbox,
  );
  return sandbox;
}

function view() {
  const state = { posted: [], snapshotRequestSeq: 1, fullSnapshotPainted: false };
  state.stillBoundTo = () => true;
  state.postMessage = (message) => state.posted.push(message);
  return state;
}

function refresh(sandbox, payload, target = view()) {
  assert.strictEqual(sandbox.paintFullSnapshot(target, {}, payload, { requestSeq: target.snapshotRequestSeq }), true);
  return target;
}

test("one record raises one warning naming the card by title and state, with an Open Dashboard action", async () => {
  const sandbox = host(makeMemento());
  sandbox.choice = "Open Dashboard";
  const records = [record("T-1")];
  const target = refresh(sandbox, snapshot(records, { state: "live" }, { review: [{ task_id: "T-1", title: "Fix the parser" }] }));

  assert.strictEqual(sandbox.warnings.length, 1);
  const [{ message, actions }] = sandbox.warnings;
  assert.ok(message.includes('"Fix the parser" (review_ready)'), message);
  assert.ok(message.startsWith("AIWorkHub: 1 card waits without a manager decision"), message);
  assert.deepStrictEqual(plain(actions), ["Open Dashboard"]);
  await tick();
  assert.deepStrictEqual(sandbox.commands, ["aiworkhub.openDashboard"]);

  // Forwarded to the Webview as data, unchanged.
  const [posted] = target.posted;
  assert.strictEqual(posted.type, "snapshot");
  assert.deepStrictEqual(plain(posted.payload.callback_delivery.owner_escalations), records);
});

test("a dismissed notice opens nothing", async () => {
  const sandbox = host(makeMemento());
  refresh(sandbox, snapshot([record("T-1")]));
  await tick();
  assert.strictEqual(sandbox.warnings.length, 1);
  assert.deepStrictEqual(sandbox.commands, []);
});

test("the same record never notifies twice: next refresh, second view, failed check, reload", () => {
  const memento = makeMemento();
  const first = host(memento);
  const payload = snapshot([record("T-1")]);
  refresh(first, payload);
  refresh(first, payload); // the next refresh
  refresh(first, payload, view()); // the sidebar paints the same refresh
  assert.strictEqual(first.warnings.length, 1);

  // A failed check lists nothing; it never makes the old record new again.
  refresh(first, snapshot([], { state: "unknown" }, {}, { owner_escalations_error: "unavailable:RuntimeError" }));
  refresh(first, payload);
  assert.strictEqual(first.warnings.length, 1);

  const reloaded = host(memento);
  refresh(reloaded, payload);
  assert.strictEqual(reloaded.warnings.length, 0, "a reload must not repeat the notice");

  // A new record next to the old one notifies about the new one only.
  refresh(reloaded, snapshot([record("T-1"), record("T-2", "blocked")]));
  assert.strictEqual(reloaded.warnings.length, 1);
  const { message } = reloaded.warnings[0];
  assert.ok(message.includes('"T-2" (blocked)') && !message.includes("T-1"), message);
});

test("several new records in one refresh fold into one notification", () => {
  const sandbox = host(makeMemento());
  const records = ["A", "B", "C", "D", "E"].map((id) => record(`T-${id}`, id === "B" ? "validation_failed" : "review_ready"));
  refresh(sandbox, snapshot(records));
  assert.strictEqual(sandbox.warnings.length, 1);
  const { message } = sandbox.warnings[0];
  assert.ok(message.startsWith("AIWorkHub: 5 cards wait without a manager decision"), message);
  assert.ok(message.includes('"T-B" (validation_failed)'), message);
  assert.ok(message.endsWith(" and 2 more."), message);
});

test("an older server without the fields shows nothing and throws nothing", () => {
  const sandbox = host(makeMemento());
  for (const payload of [
    { tasks: {} },
    { callback_delivery: null },
    { callback_delivery: { ok: true } },
    { callback_delivery: { owner_escalations: "not-a-list" } },
    { callback_delivery: { owner_escalations: [null, 7, {}] } },
  ]) {
    refresh(sandbox, payload);
  }
  assert.strictEqual(sandbox.warnings.length, 0);
});

test("a title with markup or control characters reaches the notice as plain text", () => {
  const sandbox = host(makeMemento());
  refresh(sandbox, snapshot([record("T-X")], { state: "live" }, { blocked: [{ task_id: "T-X", title: `${hostile}\u0007` }] }));
  const { message } = sandbox.warnings[0];
  assert.ok(message.includes(`"${hostile}"`), message);
  assert.ok(!message.includes("\u0007"));
});

// ---- Webview harness ------------------------------------------------------------

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "#fragment").toUpperCase();
    this.children = [];
    this.className = "";
    this.hidden = false;
    this._text = "";
  }
  set innerHTML(_value) { throw new Error("innerHTML is forbidden in the owner escalation banner"); }
  get innerHTML() { throw new Error("innerHTML is forbidden in the owner escalation banner"); }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  append(...nodes) { for (const node of nodes) this.children.push(node); }
  replaceChildren(...nodes) { this.children = []; this._text = ""; this.append(...nodes); }
  descendants() { return this.children.flatMap((child) => [child, ...child.descendants()]); }
}

function webview(tasks = []) {
  const banner = new MockNode("section");
  banner.hidden = true;
  const sandbox = {
    elements: { ownerEscalationAlert: banner },
    state: { tasks },
    document: { createElement: (tag) => new MockNode(tag) },
  };
  vm.createContext(sandbox);
  vm.runInContext(
    [
      sliceFunction(app, "createElement", "asArray"),
      sliceFunction(app, "asArray", "numberValue"),
      between(app, "function numberValue(", "const NO_MEASUREMENT_STATES"),
      appBlock,
      "this.render = renderOwnerEscalationBanner;",
    ].join("\n"),
    sandbox,
  );
  return { banner, render: sandbox.render };
}

const items = (banner) => banner.descendants().filter((node) => node.tagName === "LI").map((node) => node.textContent);

test("the banner shows the waiting counts and the oldest waiting time, and goes once both are clear", () => {
  const { banner, render } = webview([{ task_id: "T-1", title: "Fix the parser" }]);
  const wake = { state: "missing", waiting_callbacks: 3, waiting_cards: 2, oldest_waiting_at: "2026-12-20T09:30:00+00:00" };
  render(snapshot([record("T-1")], wake));

  assert.strictEqual(banner.hidden, false);
  const text = banner.textContent;
  assert.ok(text.includes("No live wake path: 2 card(s) and 3 callback(s) waiting"), text);
  assert.ok(text.includes("1 card(s) waiting past the escalation threshold"), text);
  assert.ok(text.includes("oldest waiting since 2026-12-20T09:30:00+00:00"), text);
  assert.deepStrictEqual(items(banner), ["Fix the parser · review_ready · waiting since 2026-12-20T10:00:00+00:00"]);

  // The card is decided and the watcher is back: the next refresh clears it.
  render(snapshot([], { state: "live" }));
  assert.strictEqual(banner.hidden, true);
  assert.strictEqual(banner.children.length, 0);
});

test("a decided card with a missing wake path keeps only the wake-path banner", () => {
  const { banner, render } = webview();
  render(snapshot([], { state: "missing", waiting_callbacks: 1, waiting_cards: 1, oldest_waiting_at: "2026-12-20T09:00:00+00:00" }));
  assert.strictEqual(banner.hidden, false);
  assert.deepStrictEqual(items(banner), []);
  assert.ok(!banner.textContent.includes("escalation threshold"));
});

test("a live wake path with nothing escalated shows no banner", () => {
  const { banner, render } = webview();
  for (const state of ["live", "idle", "unknown"]) {
    render(snapshot([], { state }));
    assert.strictEqual(banner.hidden, true, state);
  }
});

test("an escalated card with a live wake path still shows the banner", () => {
  const { banner, render } = webview();
  render(snapshot([record("T-9", "blocked")], { state: "live" }));
  assert.strictEqual(banner.hidden, false);
  assert.ok(!banner.textContent.includes("No live wake path"));
  assert.ok(banner.textContent.includes("oldest waiting since 2026-12-20T10:00:00+00:00"));
});

test("missing fields render nothing and throw nothing", () => {
  const { banner, render } = webview();
  for (const value of [null, {}, { callback_delivery: null }, { callback_delivery: { ok: true } },
    { callback_delivery: { owner_escalations: "x", wake_path: "missing" } }]) {
    render(value);
    assert.strictEqual(banner.hidden, true);
  }
});

test("a title with markup is rendered as text", () => {
  const { banner, render } = webview([{ task_id: "T-X", title: hostile }]);
  render(snapshot([record("T-X", hostile)], { state: "live" }));
  assert.ok(banner.textContent.includes(`${hostile} · ${hostile}`));
  assert.ok(banner.descendants().every((node) => node.tagName !== "IMG"), "no element may be built from card text");
});

test("a long listing is bounded and counts the hidden records", () => {
  const { banner, render } = webview();
  const records = Array.from({ length: 6 }, (_, i) => record(`T-${i}`));
  render(snapshot(records, { state: "live" }, {}, { owner_escalations_hidden: 2 }));
  const listed = items(banner);
  assert.strictEqual(listed.length, 6);
  assert.strictEqual(listed[5], "and 3 more");
  assert.ok(banner.textContent.includes("8 card(s) waiting past the escalation threshold"));
});

test("host to Webview: the posted snapshot renders the banner", () => {
  const sandbox = host(makeMemento());
  const target = refresh(sandbox, snapshot([record("T-1")], { state: "missing", waiting_callbacks: 1, waiting_cards: 1 }));
  const { banner, render } = webview();
  render(target.posted[0].payload);
  assert.strictEqual(banner.hidden, false);
  assert.deepStrictEqual(items(banner), ["T-1 · review_ready · waiting since 2026-12-20T10:00:00+00:00"]);
});
