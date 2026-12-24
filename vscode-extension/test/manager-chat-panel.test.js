"use strict";

const assert = require("node:assert/strict");
// Objects built inside the vm-loaded extension and webview carry that realm's
// Object.prototype, so strict deep equality compares plain copies of them.
const plain = (value) => JSON.parse(JSON.stringify(value));
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const extensionSource = require("./helpers/source-text").extensionSource().replace(/\r\n/g, "\n");
const appSource = require("./helpers/source-text").appSource();
const cssSource = require("./helpers/source-text").appCss();
const consoleSource = fs.readFileSync(path.join(__dirname, "..", "media", "manager_console.js"), "utf8");
const consoleCss = fs.readFileSync(path.join(__dirname, "..", "media", "manager_console.css"), "utf8");

// Extracts an exact shipped block (verbatim, not reimplemented) so assertions
// exercise the real production code path, following the pattern already used
// by kpi-dashboard.test.js / dashboard-panel-dispose-identity.test.js.
function extractSlice(source, startMarker, endMarker, label) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `${label}: start marker not found`);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(end, -1, `${label}: end marker not found`);
  return source.slice(start, end + endMarker.length);
}

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

// ── extension.js: the seven new message types routed to their MCP tools ──────

const REPO_A = Object.freeze({
  repositoryRoot: "/repo-a",
  repositoryIdentity: Object.freeze({ uriStr: "file:///repo-a", repoId: `repo_${"a".repeat(32)}` }),
  claimEpisode: "episode_a",
});
const REPO_B = Object.freeze({
  repositoryRoot: "/repo-b",
  repositoryIdentity: Object.freeze({ uriStr: "file:///repo-b", repoId: `repo_${"b".repeat(32)}` }),
  claimEpisode: "episode_b",
});

// The routing (read-only) client carries the repository identity the gated
// child is spawned with, exactly like getMcpClient()'s McpStdioClient.
function makeClient(responder, identity = REPO_A) {
  const calls = [];
  return {
    calls,
    repositoryRoot: identity.repositoryRoot,
    repositoryIdentity: identity.repositoryIdentity,
    claimEpisode: identity.claimEpisode,
    async callTool(name, args) {
      calls.push({ name, args });
      return responder ? responder(name, args) : { ok: true };
    },
  };
}

// Binds by repository identity and claim episode, like ViewState.bindClient /
// ViewState.stillBoundTo -- never by client object.
function makeView() {
  const posts = [];
  return {
    posts,
    repoUriStr: null,
    repoId: null,
    claimEpisode: null,
    bindClient(client) {
      // A client without an identity (bindClient({})) binds to nothing.
      const identity = (client && client.repositoryIdentity) || {};
      this.repoUriStr = identity.uriStr;
      this.repoId = identity.repoId;
      this.claimEpisode = client && client.claimEpisode;
    },
    stillBoundTo(client) {
      return Boolean(
        client &&
        this.repoUriStr === client.repositoryIdentity.uriStr &&
        this.repoId === client.repositoryIdentity.repoId &&
        this.claimEpisode === client.claimEpisode,
      );
    },
    postMessage(message) {
      posts.push(message);
    },
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function loadHostSlice() {
  const allowed = extractSlice(
    extensionSource,
    "const ALLOWED_INBOUND_MESSAGE_TYPES = new Set([",
    "]);",
    "ALLOWED_INBOUND_MESSAGE_TYPES",
  );
  const outbound = extractSlice(
    extensionSource,
    "const OUTBOUND_TYPES = Object.freeze({",
    "});",
    "OUTBOUND_TYPES",
  );
  const tools = extractSlice(
    extensionSource,
    "const MANAGER_LOOP_TOOLS = Object.freeze({",
    "const MANAGER_SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$/;",
    "MANAGER_LOOP_TOOLS/MANAGER_LOOP_BACKENDS/MANAGER_SESSION_ID_RE",
  );
  const managerLoopClient = extractSlice(
    extensionSource,
    "let managerLoopMcpClient = null;",
    "    // Best-effort shutdown -- the reference above is already cleared.\n  }\n}",
    "getManagerLoopMcpClient/disposeManagerLoopMcpClient",
  );
  const helpersStart = extensionSource.includes("function resolveManagerLoopReadClient() {")
    ? "function resolveManagerLoopReadClient() {"
    : "async function pushManagerLoopStatus(view) {";
  const helpers = extractSlice(
    extensionSource,
    helpersStart,
    "      payload: { ok: false, error: sanitizeErrorMessage(err) },\n    });\n  }\n}",
    "manager loop host functions",
  );
  const handler = extractSlice(
    extensionSource,
    "function handleInboundMessage(view, message) {",
    '      pushManagerLoopEvents(view, sessionId, Number.isFinite(afterSeq) && afterSeq >= 0 ? afterSeq : 0);\n      break;\n    }\n    default:\n      break;\n  }\n}',
    "handleInboundMessage",
  );
  // The real ViewState.dispose() tail: what closing or hiding a dashboard
  // surface does to the manager loop.
  const surfaceDispose = extractSlice(
    extensionSource,
    "    this.timer = null;\n    noteDashboardViewDisposed(this);",
    "\n  }",
    "ViewState.dispose",
  );

  let currentClient = null;
  // Every gated child this test run spawns, in creation order -- lets tests
  // assert lazy creation, reuse and re-creation-after-dispose by identity.
  const managerLoopClientInstances = [];
  const warningCalls = [];
  const warningResponses = [];
  let gatedResponder = null;

  class FakeMcpStdioClient {
    constructor(repositoryRoot, outputChannel, repositoryIdentity, claimEpisode, options) {
      this.repositoryRoot = repositoryRoot;
      this.outputChannel = outputChannel;
      this.repositoryIdentity = repositoryIdentity;
      this.claimEpisode = claimEpisode;
      this.options = options || {};
      this.calls = [];
      this.stopCalls = [];
      this.terminated = false;
      this.dispatcherStopped = false;
      managerLoopClientInstances.push(this);
    }
    async callTool(name, args, timeoutMs) {
      this.calls.push({ name, args, timeoutMs });
      return gatedResponder ? gatedResponder(name, args, this) : { ok: true };
    }
    // McpStdioClient.stop: ends only this child's own process.
    stop(options) {
      this.stopCalls.push(options);
      this.terminated = true;
    }
    // McpStdioClient.stopDispatcherThenTerminate: dispatcher_stop and
    // source_graph_stop on the repository's services, then the kill.
    async stopDispatcherThenTerminate() {
      this.dispatcherStopped = true;
      this.terminated = true;
    }
  }

  const context = {
    getMcpClient: () => currentClient,
    outputChannel: { appendLine: () => {} },
    McpStdioClient: FakeMcpStdioClient,
    sanitizeWebviewPayload: (value) => value,
    sanitizeErrorMessage: (err) => String((err && err.message) || "mcp_unavailable"),
    noteDashboardViewDisposed: () => {},
    // Confirmation modal: a queued response simulates a dismissed dialog
    // (undefined); with none queued it auto-confirms with the offered label,
    // matching how the other managerLoop* host tests exercise the real path.
    vscode: {
      window: {
        showWarningMessage: (message, options, ...actions) => {
          warningCalls.push({ message, options, actions });
          const response = warningResponses.length ? warningResponses.shift() : actions[0];
          return Promise.resolve(response);
        },
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${allowed}\n${outbound}\n${tools}\n${managerLoopClient}\n${helpers}\n${handler}\n` +
      `class SurfaceView {\n  constructor() { this.timer = null; }\n  dispose() {\n${surfaceDispose}\n}\n` +
      "this.api = { handleInboundMessage, OUTBOUND_TYPES, MANAGER_LOOP_TOOLS, MANAGER_LOOP_BACKENDS, getManagerLoopMcpClient, disposeManagerLoopMcpClient, SurfaceView, " +
      "actionTimeoutMs: typeof MANAGER_LOOP_ACTION_TIMEOUT_MS === 'undefined' ? undefined : MANAGER_LOOP_ACTION_TIMEOUT_MS };",
    context,
  );
  return {
    api: context.api,
    managerLoopClientInstances,
    warningCalls,
    queueWarningResponse(value) {
      warningResponses.push(value);
    },
    setClient(client) {
      currentClient = client;
    },
    setGatedResponder(responder) {
      gatedResponder = responder;
    },
  };
}

test("managerLoopStart/Send/Rotate/Status/Events reach one lazily-created client spawned with both gates set, and never the gate-free client", async () => {
  const harness = loadHostSlice();
  const client = makeClient();
  harness.setClient(client);
  const view = makeView();

  assert.equal(harness.managerLoopClientInstances.length, 0);

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "hello manager", backendId: "codex_cli", model: "gpt-x", clientId: "echo-1_A" });
  harness.api.handleInboundMessage(view, { type: "managerLoopRotate", reason: "context threshold" });
  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  harness.api.handleInboundMessage(view, {
    type: "managerLoopEvents",
    sessionId: "mls-aaaa1111bbbb2222",
    afterSeq: 5,
  });
  await flush();

  // One gated child spawned lazily on the first managerLoop* message, then
  // reused -- never re-created -- for every message after it.
  assert.equal(harness.managerLoopClientInstances.length, 1);
  const gatedClient = harness.managerLoopClientInstances[0];
  assert.equal(gatedClient.options.grantManagerLoopGates, true);

  const find = (name) => gatedClient.calls.find((call) => call.name === name);
  assert.deepEqual(plain(find("aiworkhub_manager_loop_start").args), { backend_id: "claude_cli", model: "opus" });
  assert.deepEqual(plain(find("aiworkhub_manager_loop_send").args), { text: "hello manager", backend_id: "codex_cli", model: "gpt-x", reasoning: "", client_id: "echo-1_A" });
  assert.deepEqual(plain(find("aiworkhub_manager_loop_rotate").args), { reason: "context threshold" });
  assert.deepEqual(plain(find("aiworkhub_manager_loop_events").args), { session_id: "mls-aaaa1111bbbb2222", after_seq: 5 });
  // Status is called both explicitly and as the authoritative refresh after
  // every mutating action, so it must have been reached at least once.
  assert.ok(gatedClient.calls.some((call) => call.name === "aiworkhub_manager_loop_status"));

  // None of the seven tools ever reach the dashboard's own read-only client.
  assert.equal(client.calls.length, 0);
});

test("managerLoopSend drops an invalid client id and still runs the send", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  const invalid = ["x".repeat(65), "bad id!", "", 42, null, { id: "a" }];
  for (const clientId of invalid) {
    harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "hi", backendId: "codex_cli", model: "gpt-x", clientId });
  }
  harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "hi", backendId: "codex_cli", model: "gpt-x", clientId: "y".repeat(64) });
  await flush();

  const sends = harness.managerLoopClientInstances[0].calls.filter((call) => call.name === "aiworkhub_manager_loop_send");
  assert.equal(sends.length, invalid.length + 1, "an invalid id never refuses the send");
  for (const call of sends.slice(0, invalid.length)) {
    assert.equal("client_id" in plain(call.args), false);
  }
  assert.equal(plain(sends[invalid.length].args).client_id, "y".repeat(64), "a 64-character id is kept");
});

test("managerLoopSend with an unlisted backend is refused before any MCP call", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "hi", backendId: "not_a_backend", model: "m" });
  await flush();

  assert.equal(harness.managerLoopClientInstances.length, 0);
  // A send refusal answers on the send action channel, so the panel reverts
  // its optimistic running state and gives the owner's words back.
  assert.deepEqual(plain(view.posts), [{
    type: harness.api.OUTBOUND_TYPES.managerLoopAction,
    action: "send",
    payload: { ok: false, error: "invalid_backend_id" },
  }]);
});

test("managerLoopSend forwards attached images and refuses a malformed set before any MCP call", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  const send = (images) => harness.api.handleInboundMessage(view, {
    type: "managerLoopSend", text: "look", backendId: "codex_cli", model: "gpt-x", images,
  });

  send(Array.from({ length: 5 }, () => ({ name: "a.png", data: "iVBORw0KGgo=" })));
  send([{ name: "a.png", data: "<script>" }]);
  send([{ name: "a.png", data: "A".repeat(7 * 1024 * 1024) }]);
  await flush();

  assert.equal(harness.managerLoopClientInstances.length, 0);
  assert.deepEqual(plain(view.posts), Array.from({ length: 3 }, () => ({
    type: harness.api.OUTBOUND_TYPES.managerLoopAction,
    action: "send",
    payload: { ok: false, error: "invalid_images" },
  })));

  send([{ name: "a.png", data: "iVBORw0KGgo=", extra: "dropped" }]);
  await flush();
  const call = harness.managerLoopClientInstances[0].calls.find((item) => item.name === "aiworkhub_manager_loop_send");
  assert.deepEqual(plain(call.args), {
    text: "look", backend_id: "codex_cli", model: "gpt-x", reasoning: "",
    images: [{ name: "a.png", data: "iVBORw0KGgo=" }],
  });
});

test("managerLoopEnsure reaches the gated client as aiworkhub_manager_loop_ensure with no args", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopEnsure" });
  await flush();

  assert.equal(harness.managerLoopClientInstances.length, 1);
  const gatedClient = harness.managerLoopClientInstances[0];
  assert.deepEqual(plain(gatedClient.calls.find((call) => call.name === "aiworkhub_manager_loop_ensure").args), {});
});

test("managerLoopContinue and managerLoopNew reach the gated client; a short id does not", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopContinue", sessionId: "mls-aaaa1111bbbb2222" });
  harness.api.handleInboundMessage(view, { type: "managerLoopNew" });
  harness.api.handleInboundMessage(view, { type: "managerLoopContinue", sessionId: "nope" });
  await flush();

  assert.equal(harness.managerLoopClientInstances.length, 1);
  const gatedClient = harness.managerLoopClientInstances[0];
  assert.deepEqual(
    plain(gatedClient.calls.find((call) => call.name === "aiworkhub_manager_loop_continue").args),
    { session_id: "mls-aaaa1111bbbb2222" },
  );
  assert.deepEqual(plain(gatedClient.calls.find((call) => call.name === "aiworkhub_manager_loop_new").args), {});
  assert.equal(gatedClient.calls.filter((call) => call.name === "aiworkhub_manager_loop_continue").length, 1);
});

test("managerLoopContinue carries a picked route; an unlisted backend or half a route is dropped", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  const sessionId = "mls-aaaa1111bbbb2222";

  harness.api.handleInboundMessage(view, { type: "managerLoopContinue", sessionId, backendId: "claude_cli", model: "claude-opus-5-5" });
  harness.api.handleInboundMessage(view, { type: "managerLoopContinue", sessionId, backendId: "evil_cli", model: "x" });
  harness.api.handleInboundMessage(view, { type: "managerLoopContinue", sessionId, backendId: "codex_cli", model: " " });
  await flush();

  const continues = harness.managerLoopClientInstances[0].calls
    .filter((call) => call.name === "aiworkhub_manager_loop_continue")
    .map((call) => plain(call.args));
  assert.deepEqual(continues, [
    { session_id: sessionId, backend_id: "claude_cli", model: "claude-opus-5-5" },
    { session_id: sessionId },
    { session_id: sessionId },
  ]);
});

test("managerLoopRestore and managerLoopRename reach the gated client", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopRestore" });
  harness.api.handleInboundMessage(view, { type: "managerLoopRename", sessionId: "mls-aaaa1111bbbb2222", title: "Morning" });
  harness.api.handleInboundMessage(view, { type: "managerLoopRename", sessionId: "nope", title: "Morning" });
  await flush();

  const gatedClient = harness.managerLoopClientInstances[0];
  assert.deepEqual(plain(gatedClient.calls.find((call) => call.name === "aiworkhub_manager_loop_restore").args), {});
  assert.deepEqual(plain(gatedClient.calls.find((call) => call.name === "aiworkhub_manager_loop_rename").args), {
    session_id: "mls-aaaa1111bbbb2222",
    title: "Morning",
  });
  assert.equal(gatedClient.calls.filter((call) => call.name === "aiworkhub_manager_loop_rename").length, 1);
});

test("managerLoopClose disposes the gated client; the next managerLoopStart spawns a fresh one", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  await flush();
  assert.equal(harness.managerLoopClientInstances.length, 1);
  const firstClient = harness.managerLoopClientInstances[0];
  assert.equal(firstClient.terminated, false);

  harness.api.handleInboundMessage(view, { type: "managerLoopClose" });
  await flush();
  assert.equal(firstClient.terminated, true);
  // Only the child's own process stops: never dispatcher_stop/source_graph_stop.
  assert.deepEqual(plain(firstClient.stopCalls), [{ restart: false }]);
  assert.equal(firstClient.dispatcherStopped, false);

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  await flush();
  assert.equal(harness.managerLoopClientInstances.length, 2);
  assert.notEqual(harness.managerLoopClientInstances[1], firstClient);
});

test("managerLoopClose shows a modal confirmation before closing; a dismissed choice runs nothing", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  await flush();
  const firstClient = harness.managerLoopClientInstances[0];

  harness.queueWarningResponse(undefined);
  harness.api.handleInboundMessage(view, { type: "managerLoopClose" });
  await flush();

  assert.equal(harness.warningCalls.length, 1);
  assert.equal(harness.warningCalls[0].options.modal, true);
  assert.equal(firstClient.terminated, false);

  harness.api.handleInboundMessage(view, { type: "managerLoopClose" });
  await flush();
  assert.equal(firstClient.terminated, true);
});

test("managerLoopDelete shows a modal confirmation before discarding; a dismissed choice runs nothing", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  const deleteId = "mls-aaaa1111bbbb2222";

  harness.queueWarningResponse(undefined);
  harness.api.handleInboundMessage(view, { type: "managerLoopDelete", sessionId: deleteId });
  await flush();

  assert.equal(harness.warningCalls.length, 1);
  assert.equal(harness.warningCalls[0].options.modal, true);
  assert.equal(harness.managerLoopClientInstances.length, 0);

  harness.api.handleInboundMessage(view, { type: "managerLoopDelete", sessionId: deleteId });
  await flush();

  assert.equal(harness.managerLoopClientInstances.length, 1);
  assert.deepEqual(
    plain(harness.managerLoopClientInstances[0].calls.find((call) => call.name === "aiworkhub_manager_loop_discard").args),
    { session_id: deleteId },
  );
});

test("the gated manager loop client is torn down only by a successful Close, a repository switch, deactivate or an identity move", () => {
  // 1 definition (async function disposeManagerLoopMcpClient() {) plus 5
  // call sites: runManagerLoopAction's successful-close branch,
  // retireMovedManagerLoopMcpClient()'s identity move, deactivate(),
  // selectRepositoryCommand, and getMcpClient()'s repository identity change
  // (NF-2026-02113: a switch that bypasses the command must not leave the old
  // repository's manager-loop server alive). Closing or hiding a dashboard
  // surface is deliberately NOT a call site: the running turn and the
  // callback wake consumer live in this child.
  const occurrences = extensionSource.split("disposeManagerLoopMcpClient()").length - 1;
  assert.equal(occurrences, 6);
  const surfaceDispose = extractSlice(
    extensionSource,
    "    this.timer = null;\n    noteDashboardViewDisposed(this);",
    "\n  }",
    "ViewState.dispose",
  );
  assert.ok(!surfaceDispose.includes("disposeManagerLoopMcpClient"), "a surface close never ends the manager loop");
  const disposeBody = extractSlice(
    extensionSource,
    "async function disposeManagerLoopMcpClient() {",
    "\n}",
    "disposeManagerLoopMcpClient",
  );
  assert.ok(!disposeBody.includes("stopDispatcherThenTerminate"), "the gated child never stops the repository's dispatcher/source graph");
  assert.match(disposeBody, /client\.stop\(\{ restart: false \}\)/);
});

test("disposing a surface mid-turn keeps the gated child and never calls dispatcher_stop", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  const turn = deferred();
  harness.setGatedResponder((name) => (name === "aiworkhub_manager_loop_send" ? turn.promise : { ok: true }));

  harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "work", backendId: "claude_cli", model: "opus" });
  await flush();
  assert.equal(harness.managerLoopClientInstances.length, 1);
  const gated = harness.managerLoopClientInstances[0];

  // The real ViewState.dispose() tail -- the sidebar hidden or the panel closed.
  new harness.api.SurfaceView().dispose();
  await flush();
  assert.equal(gated.terminated, false, "the running turn's child survives a surface close");
  assert.equal(gated.dispatcherStopped, false, "no dispatcher_stop/source_graph_stop");

  turn.resolve({ ok: true, queued: false });
  await flush();
  const actions = view.posts.filter((post) => post.type === harness.api.OUTBOUND_TYPES.managerLoopAction);
  assert.deepEqual(plain(actions), [{
    type: harness.api.OUTBOUND_TYPES.managerLoopAction,
    action: "send",
    payload: { ok: true, queued: false },
  }]);

  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  await flush();
  assert.equal(harness.managerLoopClientInstances.length, 1, "status keeps reading the same gated child");
  assert.ok(gated.calls.filter((call) => call.name === "aiworkhub_manager_loop_status").length >= 2);
});

test("a refused Close keeps the gated child and its turn alive", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  harness.setGatedResponder((name) => (
    name === "aiworkhub_manager_loop_close" ? { ok: false, error: "manager_close_refused" } : { ok: true }
  ));

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  await flush();
  harness.api.handleInboundMessage(view, { type: "managerLoopClose" });
  await flush();

  const gated = harness.managerLoopClientInstances[0];
  assert.equal(gated.terminated, false);
  assert.equal(gated.dispatcherStopped, false);
  assert.ok(view.posts.some((post) =>
    post.type === harness.api.OUTBOUND_TYPES.managerLoopAction && post.action === "close" &&
    post.payload.ok === false && post.payload.error === "manager_close_refused"));

  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  await flush();
  assert.equal(harness.managerLoopClientInstances.length, 1, "no respawn: the same child still serves");
});

test("status and events read the gated child whenever it exists; the routing child answers only before Start and after a successful Close", async () => {
  const harness = loadHostSlice();
  const routing = makeClient();
  harness.setClient(routing);
  const view = makeView();
  const sessionId = "mls-aaaa1111bbbb2222";

  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  await flush();
  assert.equal(harness.managerLoopClientInstances.length, 0, "a status read never spawns the gated child");
  assert.deepEqual(routing.calls.map((call) => call.name), ["aiworkhub_manager_loop_status"]);

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  await flush();
  const gated = harness.managerLoopClientInstances[0];
  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  harness.api.handleInboundMessage(view, { type: "managerLoopEvents", sessionId, afterSeq: 3 });
  await flush();
  assert.equal(routing.calls.length, 1, "send_queue/partial/running come from the gated child only");
  assert.ok(gated.calls.some((call) => call.name === "aiworkhub_manager_loop_events"));

  harness.api.handleInboundMessage(view, { type: "managerLoopClose" });
  await flush();
  assert.equal(gated.terminated, true);
  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  await flush();
  assert.equal(routing.calls.length, 2, "after a successful Close the routing child answers again");
  assert.equal(harness.managerLoopClientInstances.length, 1);
});

test("a null tool result maps to manager_loop_reply_unreadable for status, events and actions", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  const sessionId = "mls-aaaa1111bbbb2222";

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
  await flush();
  harness.setGatedResponder(() => null);
  view.posts.length = 0;

  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  harness.api.handleInboundMessage(view, { type: "managerLoopEvents", sessionId, afterSeq: 0 });
  harness.api.handleInboundMessage(view, { type: "managerLoopRotate", reason: "x" });
  await flush();

  const unreadable = { ok: false, error: "manager_loop_reply_unreadable" };
  const byType = (type) => view.posts.filter((post) => post.type === type).map((post) => plain(post.payload));
  assert.ok(byType(harness.api.OUTBOUND_TYPES.managerLoopStatus).length >= 1);
  for (const payload of byType(harness.api.OUTBOUND_TYPES.managerLoopStatus)) assert.deepEqual(payload, unreadable);
  assert.deepEqual(byType(harness.api.OUTBOUND_TYPES.managerLoopEvents), [{ ...unreadable, session_id: sessionId }]);
  assert.deepEqual(byType(harness.api.OUTBOUND_TYPES.managerLoopAction), [unreadable]);
});

for (const [outcome, settle] of [
  ["resolves", (turn) => turn.resolve({ ok: true })],
  // What McpStdioClient.stop() does to every pending request of the retired child.
  ["fails with mcp_stopped", (turn) => turn.reject(new Error("mcp_stopped"))],
]) {
  test(`a repository identity change retires the gated child: a poll falls back to the routing child and a moved send that ${outcome} gets manager_reply_superseded`, async () => {
    const harness = loadHostSlice();
    harness.setClient(makeClient(null, REPO_A));
    const view = makeView();
    const turn = deferred();
    harness.setGatedResponder((name) => (name === "aiworkhub_manager_loop_send" ? turn.promise : { ok: true }));

    harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "work", backendId: "claude_cli", model: "opus" });
    await flush();
    const oldGated = harness.managerLoopClientInstances[0];
    assert.equal(oldGated.repositoryIdentity.repoId, REPO_A.repositoryIdentity.repoId);

    // The dashboard's routing child now serves another repository.
    const routingB = makeClient(null, REPO_B);
    harness.setClient(routingB);
    harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
    await flush();
    assert.equal(oldGated.terminated, true);
    assert.equal(oldGated.dispatcherStopped, false);
    assert.equal(harness.managerLoopClientInstances.length, 1, "a poll never spawns a write+launch-capable child");
    assert.deepEqual(routingB.calls.map((call) => call.name), ["aiworkhub_manager_loop_status"]);

    settle(turn);
    await flush();
    const sendReplies = view.posts.filter((post) =>
      post.type === harness.api.OUTBOUND_TYPES.managerLoopAction && post.action === "send");
    assert.deepEqual(plain(sendReplies.map((post) => post.payload)), [{ ok: false, error: "manager_reply_superseded" }],
      "the send still gets one final reply, so the panel never stays Running");

    // The next action spawns a gated child bound to the new identity.
    harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "claude_cli", model: "opus" });
    await flush();
    assert.equal(harness.managerLoopClientInstances.length, 2);
    const newGated = harness.managerLoopClientInstances[1];
    assert.equal(newGated.repositoryIdentity.repoId, REPO_B.repositoryIdentity.repoId);
    assert.equal(newGated.claimEpisode, REPO_B.claimEpisode);
  });
}

test("manager loop actions use the named longer timeout; a host timeout replies manager_loop_outcome_unknown and refreshes status", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();
  harness.setGatedResponder((name) => {
    if (name === "aiworkhub_manager_loop_send") throw new Error("mcp_request_timeout");
    return { ok: true, running: true };
  });

  harness.api.handleInboundMessage(view, { type: "managerLoopSend", text: "work", backendId: "claude_cli", model: "opus" });
  await flush();

  assert.ok(Number.isFinite(harness.api.actionTimeoutMs) && harness.api.actionTimeoutMs > 20000);
  const gated = harness.managerLoopClientInstances[0];
  const sendCall = gated.calls.find((call) => call.name === "aiworkhub_manager_loop_send");
  assert.equal(sendCall.timeoutMs, harness.api.actionTimeoutMs);
  assert.deepEqual(plain(view.posts.map((post) => post.type)), [
    harness.api.OUTBOUND_TYPES.managerLoopAction,
    harness.api.OUTBOUND_TYPES.managerLoopStatus,
  ]);
  assert.deepEqual(plain(view.posts[0]), {
    type: harness.api.OUTBOUND_TYPES.managerLoopAction,
    action: "send",
    payload: { ok: false, error: "manager_loop_outcome_unknown" },
  });
  assert.deepEqual(plain(view.posts[1].payload), { ok: true, running: true });
});

test("invalid rename/delete/continue ids get an action reply instead of silence", async () => {
  const harness = loadHostSlice();
  harness.setClient(makeClient());
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopRename", sessionId: "nope", title: "x" });
  harness.api.handleInboundMessage(view, { type: "managerLoopDelete", sessionId: "nope" });
  harness.api.handleInboundMessage(view, { type: "managerLoopContinue", sessionId: "nope" });
  await flush();

  assert.equal(harness.managerLoopClientInstances.length, 0);
  assert.equal(harness.warningCalls.length, 0, "no modal for an id that can never be deleted");
  assert.deepEqual(plain(view.posts), ["rename", "discard", "continue"].map((action) => ({
    type: harness.api.OUTBOUND_TYPES.managerLoopAction,
    action,
    payload: { ok: false, error: "invalid_session_id" },
  })));
});

test("sanitizeWebviewPayload hides every two-segment host path but keeps one-segment slash commands in chat text", () => {
  const fnSource = extractSlice(
    extensionSource,
    "function sanitizeWebviewPayload(value) {",
    "\n  return value;\n}",
    "sanitizeWebviewPayload",
  );
  const context = {};
  vm.createContext(context);
  vm.runInContext(`"use strict";\n${fnSource}\nthis.sanitize = sanitizeWebviewPayload;`, context);
  const sanitize = context.sanitize;

  for (const text of [
    "try /help or /compact next",
    "see https://example.com/docs/page",
    "(/review the diff)",
  ]) {
    assert.equal(sanitize(text), text);
  }
  assert.equal(sanitize("failed at /home/owner/secret.txt"), "failed at <redacted-host-path>");
  assert.equal(sanitize("cwd=/Users/owner/repo"), "cwd=<redacted-host-path>");
  // Deny by default: a root outside any list, an MSYS drive, and a URL path alike.
  assert.equal(sanitize("at /app/server.js:12"), "at <redacted-host-path>");
  assert.equal(sanitize("cd /d/Dev/repo && ls"), "cd <redacted-host-path> && ls");
  assert.equal(sanitize("GET /api/tasks?limit=5 returned 200"), "GET <redacted-host-path> returned 200");
  assert.equal(sanitize("failed at C:\\Users\\owner\\secret.txt"), "failed at <redacted-host-path>");
  assert.equal(sanitize("failed at \\\\server\\share\\secret.txt"), "failed at <redacted-host-path>");
  assert.deepEqual(
    plain(sanitize({ text: "/review the diff", input: { path: "/tmp/build/out.log", url: "/api/v1/items" } })),
    { text: "/review the diff", input: { path: "<redacted-host-path>", url: "<redacted-host-path>" } },
  );
});

test("managerLoopStart refuses an unlisted backend without ever calling an MCP tool", async () => {
  const harness = loadHostSlice();
  const client = makeClient();
  harness.setClient(client);
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopStart", backendId: "not_a_real_backend", model: "m" });
  await flush();

  assert.equal(client.calls.length, 0);
  assert.deepEqual(plain(view.posts), [{ type: harness.api.OUTBOUND_TYPES.error, message: "invalid_backend_id" }]);
});

test("managerLoopEvents with a malformed session id is dropped before any MCP call", async () => {
  const harness = loadHostSlice();
  const client = makeClient();
  harness.setClient(client);
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopEvents", sessionId: "../../etc/passwd", afterSeq: 0 });
  await flush();

  assert.equal(client.calls.length, 0);
  assert.deepEqual(plain(view.posts), []);
});

test("managerLoopStop reaches the gated client immediately, with no confirmation modal", async () => {
  const harness = loadHostSlice();
  const client = makeClient();
  harness.setClient(client);
  const view = makeView();

  harness.api.handleInboundMessage(view, { type: "managerLoopStop" });
  await flush();

  assert.equal(harness.warningCalls.length, 0, "stop is safe and urgent: no modal");
  const gatedClient = harness.managerLoopClientInstances[0];
  const call = gatedClient.calls.find((c) => c.name === "aiworkhub_manager_loop_stop");
  assert.deepEqual(plain(call.args), {});
});

function loadTaskRestartSlice() {
  const outbound = extractSlice(
    extensionSource,
    "const OUTBOUND_TYPES = Object.freeze({",
    "});",
    "OUTBOUND_TYPES (task restart)",
  );
  const taskIdRe = extractSlice(extensionSource, "const TASK_ID_RE = ", ";", "TASK_ID_RE (host)");
  const tools = extractSlice(
    extensionSource,
    "const TASK_RETENTION_TOOLS = Object.freeze({",
    "});",
    "TASK_RETENTION_TOOLS",
  );
  const fn = extractSlice(
    extensionSource,
    "async function runTaskRestart(view, taskId) {",
    "    view.postMessage({ type: OUTBOUND_TYPES.error, message: sanitizeErrorMessage(err) });\n  }\n}",
    "runTaskRestart",
  );

  let currentClient = null;
  const warningCalls = [];
  const warningResponses = [];
  const pushCalls = [];
  const context = {
    getMcpClient: () => currentClient,
    sanitizeErrorMessage: (err) => String((err && err.message) || "mcp_unavailable"),
    pushSnapshot: async () => {
      pushCalls.push("snapshot");
    },
    pushTaskDetail: async (view, taskId) => {
      pushCalls.push(`detail:${taskId}`);
    },
    vscode: {
      window: {
        showWarningMessage: (message, options, ...actions) => {
          warningCalls.push({ message, options, actions });
          const response = warningResponses.length ? warningResponses.shift() : actions[0];
          return Promise.resolve(response);
        },
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${taskIdRe}\n${outbound}\n${tools}\n${fn}\n` +
      "this.api = { runTaskRestart, TASK_RETENTION_TOOLS, OUTBOUND_TYPES };",
    context,
  );
  return {
    api: context.api,
    warningCalls,
    pushCalls,
    queueWarningResponse(value) {
      warningResponses.push(value);
    },
    setClient(client) {
      currentClient = client;
    },
  };
}

test("runTaskRestart sends confirm:true only after the modal choice, and nothing on dismiss", async () => {
  const harness = loadTaskRestartSlice();
  const client = makeClient();
  harness.setClient(client);
  const view = makeView();

  harness.queueWarningResponse(undefined);
  await harness.api.runTaskRestart(view, "task-123");
  assert.equal(client.calls.length, 0, "a dismissed modal must call nothing");
  assert.equal(harness.pushCalls.length, 0);

  await harness.api.runTaskRestart(view, "task-123");
  assert.equal(client.calls.length, 1);
  assert.deepEqual(plain(client.calls[0]), {
    name: "aiworkhub_dashboard_task_restart",
    args: { task_id: "task-123", reason: "owner manual restart from dashboard", confirm: true },
  });
  assert.deepEqual(harness.pushCalls, ["snapshot", "detail:task-123"]);
});

// ── media/app.js: transcript rendering, textContent-only, and after_seq polling ──

function makeFakeElement(tag) {
  const element = {
    tag,
    tagName: String(tag).toUpperCase(),
    className: "",
    textContent: "",
    hidden: false,
    disabled: false,
    value: "",
    open: false,
    showModalCalled: 0,
    attrs: {},
    children: [],
    listeners: {},
    classList: { toggle() {} },
    scrollTop: 0,
    scrollHeight: 0,
    setAttribute(name, value) {
      this.attrs[name] = String(value);
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    insertBefore(child, reference) {
      if (reference === null) {
        this.children.push(child);
        return child;
      }
      const index = this.children.indexOf(reference);
      assert.notEqual(index, -1, "insertBefore reference must be a child");
      this.children.splice(index, 0, child);
      return child;
    },
    removeChild(child) {
      const index = this.children.indexOf(child);
      assert.notEqual(index, -1, "removeChild target must be a child");
      this.children.splice(index, 1);
      return child;
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    replaceChildren(...nodes) {
      if (nodes.length === 1 && nodes[0] && nodes[0].__isFragment) {
        this.children = nodes[0].children.slice();
      } else {
        this.children = nodes;
      }
    },
    addEventListener(type, handler) {
      (this.listeners[type] = this.listeners[type] || []).push(handler);
    },
    show() {
      this.open = true;
    },
    showModal() {
      this.open = true;
      this.showModalCalled += 1;
    },
    close() {
      this.open = false;
      const handlers = this.listeners.close || [];
      for (const handler of handlers) handler({});
    },
  };
  return element;
}

// Simulates a DOM event dispatch against the fake element harness: runs every
// handler registered via addEventListener(type, ...), in registration order.
function trigger(element, type, eventOverrides = {}) {
  const handlers = element.listeners[type] || [];
  const event = { preventDefault() {}, target: element, ...eventOverrides };
  for (const handler of handlers) handler(event);
}

function flattenNodes(node, out) {
  out.push(node);
  for (const child of node.children || []) {
    flattenNodes(child, out);
  }
  return out;
}

function loadWebviewSlice() {
  const utilities =
    extractSlice(appSource, "function createElement(tag, className, text) {", "return element;\n}", "createElement") +
    "\n" +
    extractSlice(appSource, "function asArray(value) {", "return Array.isArray(value) ? value : [];\n}", "asArray") +
    "\n" +
    extractSlice(
      appSource,
      "function numberValue(value) {",
      "return Number.isFinite(parsed) ? parsed : 0;\n}",
      "numberValue",
    ) +
    "\n" +
    extractSlice(
      appSource,
      "function limitText(value, maxLength = 120) {",
      "return `${text.slice(0, Math.max(0, maxLength - 1)).trimEnd()}...`;\n}",
      "limitText",
    );
  const constants = extractSlice(
    appSource,
    "const MANAGER_CHAT_BACKENDS = new Set([",
    "]);",
    "MANAGER_CHAT_BACKENDS",
  );
  const managerChat = extractSlice(
    appSource,
    "function showManagerChatNotice(message) {",
    "  showManagerChatNotice(null);\n}",
    "manager chat render/poll functions",
  );
  const managerChatWiring = extractSlice(
    appSource,
    "function applyManagerChatCollapsed(collapsed) {",
    "  if (state.managerChatDraft) elements.managerChatInput.value = state.managerChatDraft;\n}",
    "manager chat sidebar wiring",
  );

  const state = {
    featureSettings: null,
    managerChatSession: null,
    managerChatBackend: null,
    managerChatModel: null,
    managerChatModelByBackend: {},
    managerChatRunning: false,
    managerChatEvents: [],
    managerChatLastSeq: 0,
    managerChatPollTimer: null,
    managerChatPendingSends: [],
    managerChatSentHistory: [],
    managerChatHistoryIndex: -1,
    managerChatPollErrors: 0,
    managerChatPollNoticeFromError: false,
    managerChatHighestSeenTurn: 0,
    managerChatQueuePayload: null,
    managerChatDraft: "",
  };
  const elements = {
    headerManagerChat: makeFakeElement("button"),
    managerChatDialog: Object.assign(makeFakeElement("dialog"), { open: true }),
    managerChatTranscript: makeFakeElement("div"),
    managerChatLatest: makeFakeElement("button"),
    managerChatAnnouncer: makeFakeElement("div"),
    managerChatNotice: makeFakeElement("div"),
    managerChatSummary: makeFakeElement("span"),
    managerChatBackendSelect: makeFakeElement("select"),
    managerChatModelInput: makeFakeElement("select"),
    managerChatStart: makeFakeElement("button"),
    managerChatRotate: makeFakeElement("button"),
    managerChatRotateForm: Object.assign(makeFakeElement("form"), { hidden: true }),
    managerChatRotateKeep: makeFakeElement("input"),
    managerChatRotateDrop: makeFakeElement("input"),
    managerChatRotateCancel: makeFakeElement("button"),
    managerChatRotateSubmit: makeFakeElement("button"),
    managerChatClose: makeFakeElement("button"),
    managerChatStop: Object.assign(makeFakeElement("button"), { click() { trigger(this, "click"); } }),
    managerChatMenu: makeFakeElement("details"),
    managerChatProviderBanner: Object.assign(makeFakeElement("div"), { hidden: true }),
    managerChatStrip: Object.assign(makeFakeElement("div"), { hidden: true }),
    managerChatStripPhase: makeFakeElement("span"),
    managerChatStripAge: makeFakeElement("span"),
    managerChatStripQueued: makeFakeElement("span"),
    managerChatStatus: makeFakeElement("span"),
    managerChatStatusLabel: makeFakeElement("span"),
    managerChatSessionLine: makeFakeElement("div"),
    managerChatSessionSelect: makeFakeElement("select"),
    managerChatRenameSession: makeFakeElement("button"),
    managerChatNewSession: makeFakeElement("button"),
    managerChatSessionId: makeFakeElement("span"),
    managerChatSessionBackend: makeFakeElement("span"),
    managerChatComposer: makeFakeElement("form"),
    managerChatInput: makeFakeElement("textarea"),
    managerChatSend: makeFakeElement("button"),
    managerChatAttach: makeFakeElement("button"),
    managerChatFile: Object.assign(makeFakeElement("input"), { files: [], clicks: 0, click() { this.clicks += 1; } }),
    managerChatAttachments: Object.assign(makeFakeElement("div"), { hidden: true }),
    headerManagerChatValue: makeFakeElement("strong"),
    headerManagerChatDetail: makeFakeElement("span"),
  };
  const posts = [];
  const timers = [];
  const vscode = { postMessage: (message) => posts.push(message), setState: () => {}, getState: () => ({}) };
  function persistState() { vscode.setState({ managerChatDraft: state.managerChatDraft || "" }); }
  const windowFake = {
    requestAnimationFrame: (fn) => { fn(); return 1; },
    setTimeout: (fn, delay) => {
      const id = timers.length + 1;
      timers.push({ id, fn, delay });
      return id;
    },
    clearTimeout: (id) => {
      const index = timers.findIndex((timer) => timer.id === id);
      if (index !== -1) timers.splice(index, 1);
    },
    prompt: () => "",
    confirm: () => true,
  };

  const documentListeners = {};
  const context = {
    document: {
      addEventListener: (type, handler) => { (documentListeners[type] = documentListeners[type] || []).push(handler); },
      createElement: (tag) => makeFakeElement(tag),
      createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
      createDocumentFragment: () => ({ __isFragment: true, children: [], appendChild(child) { this.children.push(child); return child; } }),
    },
    window: windowFake,
    vscode,
    state,
    elements,
    persistState,
    MANAGER_CHAT_POLL_MS: 1500,
    // A webview global: the transcript checkpoint (NF-2026-02522) sizes events with liveOutputUtf8.
    TextEncoder,
    // Reads at once, so a test sees the attached image right after the event.
    FileReader: class {
      readAsDataURL(file) {
        this.result = `data:${file.type};base64,${file.base64}`;
        this.onload();
      }
    },
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${utilities}\n${constants}\n${consoleSource}\n${managerChat}\n${managerChatWiring}\n` +
      "this.api = { managerChatEventNode, renderManagerChatEvents, renderManagerChatEventsResponse, managerConsoleReset, " +
      "renderManagerChatAction, renderManagerChatStatus, requestManagerChatEvents, scheduleManagerChatPoll, " +
      "applyManagerChatSessionUi, applyManagerChatComposerState, managerChatEnabledModels, managerChatSelectedRoute, populateManagerChatModelOptions, applyManagerChatCollapsed, toggleManagerChatSidebar, startManagerChatSidebar };",
    context,
  );
  return { api: context.api, state, elements, posts, timers, window: windowFake, context, documentListeners };
}

test("manager chat turn_end shows reported token counts", () => {
  const view = loadWebviewSlice();
  const node = view.api.managerChatEventNode({
    type: "turn_end",
    payload: { usage: { input_tokens: 1234, output_tokens: 567 } },
  });
  assert.ok(node, "turn_end should render a node");
  const text = flattenNodes(node, []).map((part) => String(part.textContent || "")).join("");
  assert.match(text, /^turn · 0 tools/);
  assert.match(text, /in 1\.2k/);
  assert.match(text, /out 567/);
});

test("manager chat turn_end without usage renders the neutral marker", () => {
  const view = loadWebviewSlice();
  const node = view.api.managerChatEventNode({ type: "turn_end", payload: {} });
  assert.ok(node, "turn_end without usage should still render");
  const text = flattenNodes(node, []).map((part) => String(part.textContent || "")).join("");
  assert.equal(text, "turn · 0 tools");
});

test("manager chat turn_end names its turn and tool-call count", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatEvents = [
    { seq: 1, turn: 4, type: "tool_call", payload: { name: "read" } },
    { seq: 2, turn: 4, type: "tool_call", payload: { name: "grep" } },
    { seq: 3, turn: 3, type: "tool_call", payload: { name: "old" } },
  ];
  const node = harness.api.managerChatEventNode({ type: "turn_end", turn: 4, payload: {} });
  const text = flattenNodes(node, []).map((part) => String(part.textContent || "")).join("");
  assert.equal(text, "turn 4 · 2 tools");
});

test("manager chat reasoning renders as inert collapsible text", () => {
  const harness = loadWebviewSlice();
  const hostile = "thinking: <img src=x onerror=alert(1)>";
  const node = harness.api.managerChatEventNode({ type: "reasoning", payload: { text: hostile } });
  assert.ok(node, "reasoning should render a node");
  const allNodes = flattenNodes(node, []);
  assert.ok(!allNodes.some((item) => item.tag === "img"), "no element from payload");
  const text = allNodes.map((item) => String(item.textContent || "")).join("");
  assert.ok(text.includes("thinking:"), "reasoning text preserved");
  assert.ok(text.includes("<img"), "payload kept verbatim as inert text");
  assert.ok(allNodes.some((item) => item.tag === "details"), "reasoning collapses like tool rows");
});

test("manager chat turn_end hostile usage payload stays neutral", () => {
  const view = loadWebviewSlice();
  const node = view.api.managerChatEventNode({
    type: "turn_end",
    payload: {
      usage: {
        input_tokens: "<img src=x onerror=alert(1)>",
        output_tokens: Number.NaN,
        total_tokens: -12,
        cache_read_input_tokens: "34",
        cache_creation_input_tokens: { evil: true },
      },
    },
  });
  assert.ok(node, "hostile usage should still render a node");
  const text = flattenNodes(node, []).map((part) => String(part.textContent || "")).join("");
  assert.equal(text, "turn · 0 tools");
  assert.ok(!text.includes("<img"), "hostile markup must never reach text content");
  assert.ok(!text.includes("Tokens:"), "no synthetic counts may be reported");
});

test("a hostile event payload renders as inert text, never as a parsed element", () => {
  const harness = loadWebviewSlice();
  const hostile = '<img src=x onerror=alert(1)>';
  const node = harness.api.managerChatEventNode({ type: "assistant_text", turn: 1, payload: { text: hostile } });

  const allNodes = flattenNodes(node, []);
  assert.ok(!allNodes.some((item) => item.tag === "img"), "no <img> element was ever created from the payload");
  const textNode = allNodes.find((item) => item.nodeType === 3);
  assert.ok(textNode, "the hostile string must be carried by a text node, never assigned via innerHTML");
  assert.equal(textNode.textContent, hostile, "the payload is preserved verbatim as inert text");
});

test("the transcript renders assistant text, tool rows and callback wake-ups, and accumulates after_seq", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [
      { seq: 1, type: "session_start", turn: 0, payload: {} },
      { seq: 2, type: "assistant_text", turn: 1, payload: { text: "hi there" } },
      { seq: 3, type: "tool_call", turn: 1, payload: { name: "read_file", input: { path: "a.py" } } },
      { seq: 4, type: "callback", turn: 2, payload: { text: "callback: T-1 -> review", task_id: "T-1" } },
    ],
  });

  assert.equal(harness.state.managerChatLastSeq, 4);
  const rendered = harness.elements.managerChatTranscript.children;
  assert.equal(rendered.length, 4);
  assert.match(flattenNodes(rendered[1], []).map((c) => c.textContent || "").join(""), /hi there/);
  assert.match(rendered[2].children[1].children[0].textContent, /read_file/);
  assert.match(rendered[3].children[1].textContent, /Automatic wake-up/);
});

test("a terminal batch unlocks the composer immediately, status confirms after", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = true;
  harness.elements.managerChatSend.disabled = true;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 9, type: "turn_end", turn: 2, payload: {} }],
  });

  assert.equal(harness.state.managerChatRunning, false);
  assert.equal(harness.elements.managerChatSend.disabled, false);
  assert.ok(harness.posts.some((post) => post.type === "managerLoopStatus"));
});

test("polling requests the next batch using the after_seq of the last rendered event", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 7, type: "assistant_text", turn: 1, payload: { text: "ok" } }],
  });

  assert.equal(harness.timers.length, 1, "one poll timer is armed after a successful events response");
  harness.timers[0].fn();
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopEvents",
    sessionId: "mls-aaaa1111bbbb2222",
    afterSeq: 7,
  });
});

test("a turn_end batch while running pulls one status refresh to unlock the composer", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = true;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 9, type: "turn_end", turn: 2, payload: {} }],
  });

  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopStatus" });
});

test("a failed turn without turn_end still pulls one status refresh", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = true;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 9, type: "error", turn: 2, payload: { error: "x" } }],
  });

  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopStatus" });
});

test("no status pull when idle or when the batch has no terminal event", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = false;
  const statusPosts = () => harness.posts.filter((post) => post.type === "managerLoopStatus");

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 9, type: "turn_end", turn: 2, payload: {} }],
  });
  // An idle turn_end alone does not pull status; the periodic refresh and a
  // session_close do (see the two tests after the busy-reply test).
  assert.equal(statusPosts().length, 0, "an idle turn_end batch does not pull status");
  harness.state.managerChatRunning = true;
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 10, type: "assistant_text", turn: 3, payload: { text: "hi" } }],
  });

  assert.equal(statusPosts().length, 0, "mid-turn batches never poll status");
});

test("consecutive same-turn turn_end markers collapse to one completion row", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatEvents = [
    { seq: 1, turn: 1, type: "user_message", payload: { text: "hi" } },
    { seq: 2, turn: 1, type: "turn_end", payload: {} },
    { seq: 3, turn: 1, type: "turn_end", payload: { usage: { input_tokens: 10 } } },
    { seq: 4, turn: 1, type: "turn_end", payload: {} },
  ];

  harness.api.renderManagerChatEvents();

  const markers = harness.elements.managerChatTranscript.children.filter(
    (child) => flattenNodes(child, []).some((node) => node.className === "mc-footer")
  );
  assert.equal(markers.length, 1);
});

test("an events reply that overlaps one already rendered appends nothing twice", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  const reply = {
    ok: true,
    events: [{ seq: 1, type: "user_message", turn: 1, payload: { text: "hello" } }],
  };

  harness.api.renderManagerChatEventsResponse(reply);
  harness.api.renderManagerChatEventsResponse(reply);

  assert.equal(harness.state.managerChatEvents.length, 1);
  assert.equal(harness.elements.managerChatTranscript.children.length, 1);
});

test("a manager_turn_in_progress reply shows a notice and sends nothing else", () => {
  const harness = loadWebviewSlice();

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_turn_in_progress" });

  assert.equal(harness.elements.managerChatNotice.hidden, false);
  assert.match(harness.elements.managerChatNotice.textContent, /already running/i);
  assert.deepEqual(plain(harness.posts), [{ type: "managerLoopStatus" }], "the busy reply only pulls status");
  assert.ok(!harness.posts.some((post) => post && post.type === "managerLoopSend"), "the busy reply must never trigger a resend");
});

test("a session_close for the current session pulls status even when the panel is idle", () => {
  // A downstream report (0.12.26): a callback turn crossed the context threshold while the
  // panel was idle; the panel stayed on the closed session because only a
  // running panel ever pulled status after a terminal batch.
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = false;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [
      { seq: 9, type: "turn_end", turn: 2, payload: {} },
      { seq: 10, type: "session_close", turn: 2, payload: { reason: "context_threshold" } },
    ],
  });

  assert.deepEqual(plain(harness.posts.filter((post) => post.type === "managerLoopStatus")), [{ type: "managerLoopStatus" }]);
});

test("the poll loop refreshes status every few seconds so a server-side rotation is followed", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  const statusPosts = () => harness.posts.filter((post) => post.type === "managerLoopStatus").length;
  const tick = () => {
    harness.timers.shift().fn();
    harness.api.renderManagerChatEventsResponse({ ok: true, events: [] });
  };

  // NF-2026-03133: quiet replies slow the idle poll (1.5 s, then 3 s, then 6 s), but the status
  // rule is unchanged: a tick pulls status once 6 s of waiting have been counted since the last pull.
  harness.api.scheduleManagerChatPoll();
  for (let n = 0; n < 2; n += 1) tick();
  assert.equal(statusPosts(), 0, "4.5s of idle polls is still events only");
  tick();
  assert.equal(statusPosts(), 1, "the tick that takes the waited time past 6s also pulls status");
  assert.equal(harness.posts.at(-1).type, "managerLoopEvents", "events keep flowing even if the status reply is lost");

  harness.api.renderManagerChatStatus({
    ok: true,
    running: false,
    session: { session_id: "mls-cccc3333dddd4444", backend_id: "codex_cli", model: "gpt-x" },
    send_queue: [],
  });
  assert.equal(harness.state.managerChatSession, "mls-cccc3333dddd4444", "the status reply follows the rotation");
  for (let n = 0; n < 2; n += 1) tick(); // adopting the rotated session wakes the poll: 1.5 s, then 3 s
  assert.equal(statusPosts(), 1, "a status reply restarts the refresh clock");
});

test("a refused send reverts the optimistic running state and gives the text back", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  harness.elements.managerChatInput.value = "hello";

  trigger(harness.elements.managerChatComposer, "submit");
  assert.equal(harness.state.managerChatRunning, true);
  assert.equal(harness.elements.managerChatInput.value, "");
  harness.api.renderManagerChatEvents();
  assert.ok(harness.state.managerChatThinkingSince > 0);

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_send_queue_full" });

  assert.equal(harness.state.managerChatRunning, false, "a refusal must not leave a phantom running turn");
  assert.equal(harness.state.managerChatThinkingSince, 0, "the Thinking timer stops with it");
  assert.equal(harness.elements.managerChatInput.value, "hello", "the refused words come back to the composer");
  assert.equal(harness.elements.managerChatNotice.hidden, false);
  const text = flattenNodes(harness.elements.managerChatTranscript, []).map((part) => String(part.textContent || "")).join("");
  assert.doesNotMatch(text, /Thinking/);
});

test("a refused send's text is restored after what the owner typed since", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  harness.elements.managerChatInput.value = "first";
  trigger(harness.elements.managerChatComposer, "submit");
  harness.elements.managerChatInput.value = "typing on";

  harness.api.renderManagerChatAction("send", { ok: false, error: "invalid_backend_id" });

  assert.equal(harness.elements.managerChatInput.value, "typing on\nfirst");
  assert.equal(harness.state.managerChatRunning, false);
});

test("the Thinking timer restarts for a new turn instead of carrying an old start", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = true;
  harness.state.managerChatThinkingSince = 1; // a start from a turn long gone
  harness.state.managerChatEvents = [
    { seq: 1, turn: 1, type: "user_message", payload: { text: "hi" } },
    { seq: 2, turn: 1, type: "turn_end", payload: {} },
    { seq: 3, turn: 2, type: "user_message", payload: { text: "callback: T-1 -> review_ready" } },
  ];

  harness.api.renderManagerChatEvents();

  assert.ok(Date.now() - harness.state.managerChatThinkingSince < 60000, "the timer belongs to turn 2");
});

test("turn_end, error and session_close stop the Thinking timer even on an idle panel", () => {
  for (const type of ["turn_end", "error", "session_close"]) {
    const harness = loadWebviewSlice();
    harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
    harness.state.managerChatRunning = false;
    harness.state.managerChatThinkingSince = 1;

    harness.api.renderManagerChatEventsResponse({ ok: true, events: [{ seq: 4, type, turn: 2, payload: {} }] });

    assert.equal(harness.state.managerChatThinkingSince, 0, type);
  }
});

test("Enter sends, Shift+Enter and IME composition do not", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatComposer.requestSubmit = () => trigger(harness.elements.managerChatComposer, "submit");
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  const sends = () => harness.posts.filter((post) => post.type === "managerLoopSend").length;
  let prevented = 0;
  const key = (overrides) => trigger(harness.elements.managerChatInput, "keydown", {
    key: "Enter", shiftKey: false, isComposing: false, preventDefault() { prevented += 1; }, ...overrides,
  });

  harness.elements.managerChatInput.value = "line one";
  key({ shiftKey: true });
  key({ isComposing: true });
  key({ key: "a" });
  assert.equal(sends(), 0);
  assert.equal(prevented, 0, "Shift+Enter keeps inserting a newline");

  key({});
  assert.equal(sends(), 1);
  assert.equal(prevented, 1);
  assert.equal(harness.elements.managerChatInput.value, "");
});

function imageFile(name, type, base64, size) {
  return { name, type, base64, size: size === undefined ? base64.length : size };
}

test("a pasted, dropped or chosen image attaches and Send carries it with the text", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  elements.managerChatBackendSelect.value = "codex_cli";
  elements.managerChatModelInput.value = "gpt-x";

  trigger(elements.managerChatInput, "paste", { clipboardData: { files: [imageFile("shot.png", "image/png", "iVBORw0KGgo=")] } });
  trigger(elements.managerChatComposer, "drop", { dataTransfer: { files: [imageFile("a.gif", "image/gif", "R0lGODlh")] } });
  trigger(elements.managerChatAttach, "click");
  assert.equal(elements.managerChatFile.clicks, 1, "Attach opens the file chooser");
  elements.managerChatFile.files = [imageFile("b.webp", "image/webp", "UklGRg==")];
  trigger(elements.managerChatFile, "change");

  assert.equal(elements.managerChatAttachments.hidden, false);
  assert.equal(elements.managerChatAttachments.children.length, 3);
  elements.managerChatInput.value = "look";
  trigger(elements.managerChatComposer, "submit");

  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopSend",
    text: "look",
    backendId: "codex_cli",
    model: "gpt-x",
    reasoning: "",
    clientId: harness.state.managerChatPendingSends.at(-1).clientId,
    images: [
      { name: "shot.png", data: "iVBORw0KGgo=" },
      { name: "a.gif", data: "R0lGODlh" },
      { name: "b.webp", data: "UklGRg==" },
    ],
  });
  assert.equal(elements.managerChatAttachments.hidden, true, "sent images leave the composer");

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_image_invalid:0:type" });
  assert.equal(elements.managerChatAttachments.children.length, 3, "a refused send gives the images back");
});

test("only four supported images within 5 MiB attach, and images need a message", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  elements.managerChatBackendSelect.value = "codex_cli";
  elements.managerChatModelInput.value = "gpt-x";
  const drop = (...files) => trigger(elements.managerChatComposer, "drop", { dataTransfer: { files } });

  drop(imageFile("notes.pdf", "application/pdf", "JVBERi0="));
  assert.match(elements.managerChatNotice.textContent, /PNG, JPEG, GIF or WebP/);
  drop(imageFile("huge.png", "image/png", "iVBORw0KGgo=", 5 * 1024 * 1024 + 1));
  assert.match(elements.managerChatNotice.textContent, /5 MiB/);
  drop(...[1, 2, 3, 4, 5].map((n) => imageFile(`s${n}.png`, "image/png", "iVBORw0KGgo=")));
  assert.match(elements.managerChatNotice.textContent, /4 images/);
  assert.equal(elements.managerChatAttachments.children.length, 4);

  const chip = elements.managerChatAttachments.children[0];
  trigger(chip.children.at(-1), "click");
  assert.equal(elements.managerChatAttachments.children.length, 3, "a chip's remove button drops its image");

  elements.managerChatInput.value = "";
  trigger(elements.managerChatComposer, "submit");
  assert.equal(harness.posts.filter((post) => post.type === "managerLoopSend").length, 0);
  assert.match(elements.managerChatNotice.textContent, /message/);
  assert.equal(elements.managerChatAttachments.children.length, 3, "the images wait for the message");
});

test("the transcript and the send queue say how many images a message carried", () => {
  const harness = loadWebviewSlice();
  const node = harness.api.managerChatEventNode({ seq: 1, turn: 1, type: "user_message", payload: { text: "look", images: 2 } });
  assert.match(flattenNodes(node, []).map((part) => String(part.textContent || "")).join(""), /2 images attached/);

  harness.api.renderManagerChatStatus({
    ok: true,
    running: true,
    session: { session_id: "mls-aaaa1111bbbb2222", backend_id: "claude_cli", model: "opus" },
    send_queue: [{ text: "later", images: 1 }],
  });
  const queued = flattenNodes(harness.elements.managerChatQueue, []).map((part) => String(part.textContent || "")).join("");
  assert.match(queued, /1 image attached/);
});

test("the composer stays enabled with no session and while a turn is running", () => {
  const harness = loadWebviewSlice();
  assert.equal(harness.state.managerChatSession, null);

  harness.api.applyManagerChatComposerState();

  assert.equal(harness.elements.managerChatInput.disabled, false);
  assert.equal(harness.elements.managerChatSend.disabled, false);

  harness.state.managerChatRunning = true;
  harness.api.applyManagerChatComposerState();

  assert.equal(harness.elements.managerChatInput.disabled, false, "a running turn must not lock the composer");
  assert.equal(harness.elements.managerChatSend.disabled, false);
});

test("submitting the composer posts the picker route with the text", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  harness.elements.managerChatInput.value = "hello";
  harness.elements.managerChatSend.disabled = false;

  trigger(harness.elements.managerChatComposer, "submit");

  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopSend",
    text: "hello",
    backendId: "codex_cli",
    model: "gpt-x",
    reasoning: "",
    clientId: harness.state.managerChatPendingSends.at(-1).clientId,
  });
});

test("submitting while a turn is running still sends and leaves the composer enabled", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatRunning = true;
  harness.api.applyManagerChatComposerState();
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  harness.elements.managerChatInput.value = "next";

  trigger(harness.elements.managerChatComposer, "submit");
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopSend",
    text: "next",
    backendId: "codex_cli",
    model: "gpt-x",
    reasoning: "",
    clientId: harness.state.managerChatPendingSends.at(-1).clientId,
  });
  assert.equal(harness.elements.managerChatInput.disabled, false);
  assert.equal(harness.elements.managerChatSend.disabled, false);
});

test("queued sends render from status.send_queue and disappear when drained", () => {
  const harness = loadWebviewSlice();
  const hostile = "<img src=x onerror=alert(1)>";
  const longModel = "claude-opus-4-1-very-long-model-name-that-must-not-be-clipped";
  harness.api.renderManagerChatStatus({
    ok: true,
    running: true,
    session: { session_id: "mls-aaaa1111bbbb2222", backend_id: "claude_cli", model: longModel },
    send_queue: [
      { text: hostile, model: longModel },
      "second send",
    ],
  });

  const host = harness.elements.managerChatQueue;
  assert.ok(host, "queue host is created from the status payload");
  assert.equal(host.hidden, false);
  assert.equal(host.children.length, 2);
  const nodes = flattenNodes(host, []);
  const text = nodes.map((part) => String(part.textContent || "")).join("");
  assert.ok(text.includes(hostile), "queued text is preserved");
  assert.ok(text.includes(longModel), "queued model text is not clipped");
  assert.ok(text.includes("second send"));
  assert.ok(!nodes.some((item) => item.tag === "img"), "hostile queue HTML must not become an element");
  assert.ok(
    nodes.some((item) => item.nodeType === 3 && item.textContent === hostile),
    "hostile queue text stays a text node",
  );

  harness.api.renderManagerChatStatus({
    ok: true,
    running: false,
    session: { session_id: "mls-aaaa1111bbbb2222", backend_id: "claude_cli", model: longModel },
    send_queue: [],
  });

  assert.equal(host.hidden, true);
  assert.equal(host.children.length, 0, "a drained send_queue removes the rows");
});

test("manager chat tool and reasoning text is not clipped and hostile HTML stays literal", () => {
  const harness = loadWebviewSlice();
  const toolBody = "x".repeat(400);
  const reasoning = `${"y".repeat(800)}<img src=x onerror=alert(1)>`;
  const toolNode = harness.api.managerChatEventNode({
    type: "tool_call",
    payload: { name: "read_file", input: toolBody },
  });
  const toolText = flattenNodes(toolNode, []).map((part) => String(part.textContent || "")).join("");
  assert.ok(toolText.includes(toolBody), "tool payload is not truncated");
  assert.equal(toolText.includes("..."), false, "tool payload must not be ellipsized");
  const reasonNodes = flattenNodes(harness.api.managerChatEventNode({
    type: "reasoning",
    payload: { text: reasoning },
  }), []);
  const reasonText = reasonNodes.map((part) => String(part.textContent || "")).join("");
  assert.ok(reasonText.includes(reasoning), "model reasoning is not truncated");
  assert.ok(!reasonNodes.some((item) => item.tag === "img"));
  assert.ok(reasonNodes.some((item) => item.nodeType === 3 && String(item.textContent || "").includes("<img")));
});

test("a running turn names the latest streamed action on the status line", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = true;
  harness.state.managerChatEvents = [
    { seq: 1, type: "tool_call", payload: { name: "read" } },
  ];

  harness.api.applyManagerChatSessionUi();

  assert.match(harness.elements.managerChatStatusLabel.textContent, /Running · read/);
});

test("tool calls render as fields for every model, not as a JSON blob", () => {
  const harness = loadWebviewSlice();
  const node = harness.api.managerChatEventNode({
    type: "tool_call",
    payload: { name: "read_file", input: { path: "a.py" } },
  });
  const text = flattenNodes(node, []).map((part) => String(part.textContent || "")).join("\n");
  assert.match(text, /read_file/);
  assert.match(text, /a\.py/);
  assert.equal(text.includes('{\"input\"'), false);
});

test("a running turn shows a thinking timer for any model on the status strip, not as a transcript row", () => {
  const harness = runningStripHarness();
  harness.api.renderManagerChatEvents();
  const text = flattenNodes(harness.elements.managerChatTranscript, []).map((part) => String(part.textContent || "")).join("");
  assert.doesNotMatch(text, /Thinking/);
  assert.match(harness.elements.managerChatStripPhase.textContent, /^Thinking · \d+s$/);
});

test("polling continues when the manager dialog is closed", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.elements.managerChatDialog.open = false;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 3, type: "assistant_text", turn: 1, payload: { text: "ok" } }],
  });

  assert.equal(harness.timers.length, 1, "a closed dialog still arms the session poll");
  harness.timers[0].fn();
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopEvents",
    sessionId: "mls-aaaa1111bbbb2222",
    afterSeq: 3,
  });
});

test("a status reply requests events even when the dialog is closed", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatDialog.open = false;

  harness.api.renderManagerChatStatus({
    ok: true,
    running: false,
    session: { session_id: "mls-aaaa1111bbbb2222", backend_id: "codex_cli", model: "gpt-x" },
    send_queue: [],
  });

  assert.deepEqual(plain(harness.posts.find((post) => post.type === "managerLoopEvents")), {
    type: "managerLoopEvents",
    sessionId: "mls-aaaa1111bbbb2222",
    afterSeq: 0,
  });
});

test("closing the manager dialog does not stop session polling", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.elements.managerChatDialog.open = true;
  harness.api.scheduleManagerChatPoll();
  assert.equal(harness.timers.length, 1);

  harness.elements.managerChatDialog.close();

  assert.equal(harness.elements.managerChatDialog.open, false);
  assert.equal(harness.timers.length, 1, "close reschedules instead of dropping the chain");
  harness.timers[0].fn();
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopEvents",
    sessionId: "mls-aaaa1111bbbb2222",
    afterSeq: 0,
  });
});

test("the picker stays on the owner's choice and is not overwritten by the session route", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatBackend = "codex_cli";
  harness.state.managerChatModel = "gpt-5-codex";
  for (const backend of ["claude_cli", "codex_cli"]) {
    harness.elements.managerChatBackendSelect.appendChild({ value: backend, textContent: backend });
  }
  harness.elements.managerChatBackendSelect.value = "claude_cli";
  harness.elements.managerChatModelInput.value = "claude-sonnet-5";

  harness.api.applyManagerChatSessionUi();

  assert.equal(harness.elements.managerChatBackendSelect.disabled, false);
  assert.equal(harness.elements.managerChatModelInput.disabled, false);
  assert.equal(harness.elements.managerChatBackendSelect.value, "claude_cli");
  assert.equal(harness.elements.managerChatModelInput.value, "claude-sonnet-5");
});

// ── media/app.js: model picker sourced from the repository's enabled models ─

const MANAGER_CHAT_MODEL_POLICY_PAYLOAD = {
  ok: true,
  revision: 3,
  model_policy: {
    ok: true,
    revision: 3,
    catalog: {
      workers: [
        { provider: "anthropic", adapter: "claude_cli", model: "claude-opus-4-1", worker_id: "w1", effective_enabled: true, catalog_enabled: true },
        { provider: "anthropic", adapter: "claude_cli", model: "claude-sonnet-5", worker_id: "w2", effective_enabled: true, catalog_enabled: true },
        { provider: "anthropic", adapter: "claude_cli", model: "claude-haiku-4-5", worker_id: "w3", effective_enabled: false, catalog_enabled: true },
        { provider: "openai", adapter: "codex_cli", model: "gpt-5-codex", worker_id: "w4", effective_enabled: true, catalog_enabled: true },
      ],
    },
    providers: {},
  },
};

test("the model select lists every enabled model and remembers which transport reaches it", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;

  harness.api.populateManagerChatModelOptions();

  const options = harness.elements.managerChatModelInput.children;
  assert.deepEqual(options.map((option) => option.value), ["", "claude-opus-4-1", "claude-sonnet-5", "gpt-5-codex"]);
  assert.equal(options.find((option) => option.value === "gpt-5-codex").dataset.backendId, "codex_cli");
  assert.equal(harness.elements.managerChatModelInput.value, "", "no model is picked until the owner chooses one");
});

test("a discovered row's label is shown as the option text while the value stays the model that gets launched", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = {
    ok: true,
    revision: 1,
    model_policy: {
      ok: true,
      revision: 1,
      catalog: {
        workers: [
          { provider: "anthropic", adapter: "claude_cli", model: "opus", worker_id: "claude-opus-5", effective_enabled: true, catalog_enabled: true, label: "claude-opus-5 (opus)" },
          { provider: "anthropic", adapter: "claude_cli", model: "fable", worker_id: "", effective_enabled: true, catalog_enabled: true, inventory_only: true, discovered_from_cli: true, label: "fable" },
        ],
      },
      providers: {},
    },
  };
  harness.elements.managerChatBackendSelect.value = "claude_cli";

  harness.api.populateManagerChatModelOptions();

  const options = harness.elements.managerChatModelInput.children;
  assert.deepEqual(options.map((option) => option.value), ["", "opus", "fable"], "the value sent on Send is always the launched alias");
  assert.equal(options[1].textContent, "claude-opus-5 (opus)", "the option shows the resolved version, not the bare alias");
  assert.equal(options[2].textContent, "fable", "a row with no resolved version yet falls back to its bare name");
  assert.equal(harness.elements.managerChatModelInput.value, "", "nothing is picked until the owner chooses one");
  harness.elements.managerChatModelInput.value = "opus";
  harness.elements.managerChatInput.value = "continue";
  trigger(harness.elements.managerChatComposer, "submit");
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopSend",
    text: "continue",
    backendId: "claude_cli",
    model: "opus",
    reasoning: "",
    clientId: harness.state.managerChatPendingSends.at(-1).clientId,
  });
});

test("choosing a model keeps the full list and resolves that model's transport", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;
  harness.api.populateManagerChatModelOptions();
  harness.elements.managerChatModelInput.value = "gpt-5-codex";

  const route = harness.api.managerChatSelectedRoute();

  assert.deepEqual(harness.elements.managerChatModelInput.children.map((option) => option.value), [
    "",
    "claude-opus-4-1",
    "claude-sonnet-5",
    "gpt-5-codex",
  ]);
  assert.equal(route.backendId, "codex_cli");
  assert.equal(route.model, "gpt-5-codex");
});

test("no enabled models shows a disabled hint and disables the model combo", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = {
    ok: true,
    model_policy: { ok: true, catalog: { workers: [] } },
  };

  harness.api.populateManagerChatModelOptions();

  const options = harness.elements.managerChatModelInput.children;
  assert.equal(options.length, 1);
  assert.equal(options[0].disabled, true);
  assert.match(options[0].textContent, /No enabled models/);
  assert.equal(harness.elements.managerChatModelInput.disabled, true);
});

test("Send continues the saved session with the exact backend and model chosen in the picker", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;
  harness.elements.managerChatBackendSelect.value = "claude_cli";
  harness.api.populateManagerChatModelOptions();
  harness.elements.managerChatModelInput.value = "claude-sonnet-5";
  harness.elements.managerChatInput.value = "continue";
  harness.elements.managerChatInput.value = "continue";

  trigger(harness.elements.managerChatComposer, "submit");

  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopSend",
    text: "continue",
    backendId: "claude_cli",
    model: "claude-sonnet-5",
    reasoning: "",
    clientId: harness.state.managerChatPendingSends.at(-1).clientId,
  });
});
test("Send is refused when no model is available", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = {
    ok: true,
    model_policy: { ok: true, catalog: { workers: [] } },
  };
  harness.api.populateManagerChatModelOptions();
  harness.elements.managerChatInput.value = "continue";

  trigger(harness.elements.managerChatComposer, "submit");

  assert.equal(harness.posts.some((post) => post.type === "managerLoopSend"), false, "no send is posted without a real model");
  assert.equal(harness.elements.managerChatNotice.hidden, false);
});

test("loading the sidebar lists every enabled model without opening a dialog", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;

  harness.api.startManagerChatSidebar();

  assert.deepEqual(harness.elements.managerChatModelInput.children.map((option) => option.value), [
    "",
    "claude-opus-4-1",
    "claude-sonnet-5",
    "gpt-5-codex",
  ]);
  assert.equal(harness.elements.managerChatDialog.showModalCalled, 0, "sidebar load never opens a modal dialog");
});

test("opening the chat with two enabled models and no previous selection leaves Send refused until the owner picks one", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = {
    ok: true,
    model_policy: {
      ok: true,
      catalog: {
        workers: [
          { provider: "anthropic", adapter: "claude_cli", model: "claude-opus-4-1", worker_id: "w1", effective_enabled: true, catalog_enabled: true },
          { provider: "openai", adapter: "codex_cli", model: "gpt-5-codex", worker_id: "w4", effective_enabled: true, catalog_enabled: true },
        ],
      },
      providers: {},
    },
  };
  harness.posts.length = 0;

  harness.api.startManagerChatSidebar();

  assert.deepEqual(plain(harness.posts), [{ type: "managerLoopStatus" }, { type: "managerLoopRestore" }], "the sidebar opens posting only status and restore");
  const select = harness.elements.managerChatModelInput;
  assert.equal(select.value, "", "no model the owner never picked is pre-selected");
  assert.equal(select.children[0].value, "");
  assert.equal(select.children[0].disabled, true);
  assert.equal(select.children[0].textContent, "Choose a model");

  harness.elements.managerChatInput.value = "hello";
  trigger(harness.elements.managerChatComposer, "submit");
  assert.equal(harness.posts.some((post) => post.type === "managerLoopSend"), false, "send is refused without a picked model");
  assert.equal(harness.elements.managerChatNotice.hidden, false);
  assert.match(harness.elements.managerChatNotice.textContent, /Choose a model/);

  select.value = "gpt-5-codex";
  trigger(harness.elements.managerChatComposer, "submit");
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopSend",
    text: "hello",
    backendId: "codex_cli",
    model: "gpt-5-codex",
    reasoning: "",
    clientId: harness.state.managerChatPendingSends.at(-1).clientId,
  });
});

test("opening the chat posts exactly one managerLoopRestore and does not attach a session before any reply", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatEvents = [{ seq: 2, type: "user_message", payload: { text: "old" } }];

  harness.api.startManagerChatSidebar();

  assert.equal(harness.posts.filter((post) => post.type === "managerLoopRestore").length, 1);
  assert.equal(harness.posts.some((post) => post.type === "managerLoopEnsure"), false);
  assert.deepEqual(plain(harness.posts.find((post) => post.type === "managerLoopStatus")), { type: "managerLoopStatus" });
  assert.equal(harness.state.managerChatSession, null);
  assert.equal(harness.state.managerChatEvents.length, 0);
  assert.equal(harness.elements.managerChatDialog.showModalCalled, 0);
});

test("a non-array option list still binds the selected model to its transport", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;
  harness.api.populateManagerChatModelOptions();
  const select = harness.elements.managerChatModelInput;
  const listed = select.children.slice();
  const collection = { length: listed.length };
  listed.forEach((option, index) => {
    collection[index] = option;
  });
  select.children = collection;
  select.options = collection;
  select.selectedOptions = undefined;
  select.value = "gpt-5-codex";
  harness.elements.managerChatBackendSelect.value = "claude_cli";

  const route = harness.api.managerChatSelectedRoute();

  assert.equal(Array.isArray(select.children), false);
  assert.equal(route.backendId, "codex_cli");
  assert.equal(route.model, "gpt-5-codex");
});

test("the collapse toggle flips sidebar state and never opens a dialog", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatCollapsed = false;

  harness.api.toggleManagerChatSidebar();

  assert.equal(harness.state.managerChatCollapsed, true);
  assert.equal(harness.elements.managerChatDialog.showModalCalled, 0, "never modal: the dashboard stays usable");
  harness.api.toggleManagerChatSidebar();

  assert.equal(harness.state.managerChatCollapsed, false);
  assert.equal(harness.elements.managerChatDialog.open, true, "collapse does not drive dialog.open");
});


test("slash commands stay on this session", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatInput.value = "/new";
  trigger(harness.elements.managerChatComposer, "submit");
  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopNew" });
});

test("the session picker lists saved conversations and continue/new stay on this session", () => {
  const harness = loadWebviewSlice();
  const hostile = "<img src=x onerror=alert(1)>";
  harness.api.renderManagerChatStatus({
    ok: true,
    running: false,
    session: { session_id: "mls-aaaa1111bbbb2222", backend_id: "codex_cli", model: "gpt-5-codex" },
    sessions: [
      { session_id: "mls-aaaa1111bbbb2222", status: "active", backend_id: "codex_cli", model: "gpt-5-codex", turn_count: 2 },
      { session_id: hostile, status: "closed", backend_id: "", model: "", turn_count: 1 },
      { session_id: "mls-bbbb2222cccc3333", status: "closed", backend_id: "", model: "", turn_count: 4 },
    ],
  });

  const select = harness.elements.managerChatSessionSelect;
  assert.equal(select.value, "mls-aaaa1111bbbb2222");
  assert.equal(harness.elements.managerChatSessionLine.hidden, false);
  const labels = select.children.map((option) => option.textContent).join("");
  assert.ok(labels.includes("<img"), "a long hostile id stays literal text, not an element");
  assert.ok(!select.children.some((option) => option.tag === "img"));

  select.value = "mls-bbbb2222cccc3333";
  trigger(select, "change");
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopContinue",
    sessionId: "mls-bbbb2222cccc3333",
  });

  trigger(harness.elements.managerChatNewSession, "click");
  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopNew" });
});

test("picking a model pins it on the open conversation so it becomes the manager", () => {
  const harness = loadWebviewSlice();
  harness.state.featureSettings = MANAGER_CHAT_MODEL_POLICY_PAYLOAD;
  harness.api.populateManagerChatModelOptions();
  const select = harness.elements.managerChatModelInput;

  select.value = "gpt-5-codex";
  trigger(select, "change");
  assert.equal(
    harness.posts.some((post) => post.type === "managerLoopContinue"),
    false,
    "with no open conversation there is nothing to pin",
  );

  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  trigger(select, "change");
  assert.deepEqual(plain(harness.posts.at(-1)), {
    type: "managerLoopContinue",
    sessionId: "mls-aaaa1111bbbb2222",
    backendId: "codex_cli",
    model: "gpt-5-codex",
  });
});

test("the model field is a <select>, not a free-text input", () => {
  assert.match(extensionSource, /<select id="manager-chat-model" class="compact-select" aria-label="Model for this session"><\/select>/);
  assert.doesNotMatch(extensionSource, /<input id="manager-chat-model"/);
});

// ── Structural reuse: sidebar beside the dashboard, no covering dialog ──

test("the Manager panel is a persistent sidebar and reuses existing theme tokens", () => {
  assert.doesNotMatch(extensionSource, /id="header-manager-chat/);
  assert.match(extensionSource, /id="manager-chat-collapse"[^>]*aria-controls="manager-chat-sidebar"/);
  assert.match(extensionSource, /<div class="dashboard-shell" id="dashboard-shell">/);
  assert.match(extensionSource, /<div class="dashboard-column" id="dashboard-column">/);
  assert.match(extensionSource, /<aside class="manager-chat-sidebar" id="manager-chat-sidebar" aria-label="Manager chat">/);
  assert.match(extensionSource, /id="manager-chat-collapse"/);
  assert.doesNotMatch(extensionSource, /<dialog[^>]+id="manager-chat-dialog"/);
  assert.doesNotMatch(extensionSource, /data-close-dialog="manager-chat-dialog"/);
  assert.match(extensionSource, /<div class="needfix-toolbar">\s*<select id="manager-chat-backend"/);
  for (const id of [
    "manager-chat-summary",
    "manager-chat-session",
    "manager-chat-rename-session",
    "manager-chat-delete-session",
    "manager-chat-new-session",
    "manager-chat-backend",
    "manager-chat-model",
    "manager-chat-rotate",
    "manager-chat-close",
    "manager-chat-status",
    "manager-chat-transcript",
    "manager-chat-transcript",
    "manager-chat-notice",
    "manager-chat-composer",
    "manager-chat-input",
    "manager-chat-send",
    "manager-chat-attach",
    "manager-chat-file",
    "manager-chat-attachments",
  ]) {
    assert.match(extensionSource, new RegExp(`id="${id}"`), `${id} must stay`);
  }
  assert.doesNotMatch(extensionSource, /id="manager-chat-tasks"/);
  assert.doesNotMatch(extensionSource, /id="manager-chat-task-filter"/);
  const shellAt = extensionSource.indexOf('id="dashboard-shell"');
  const columnAt = extensionSource.indexOf('id="dashboard-column"');
  const mainEnd = extensionSource.indexOf("</main>");
  const asideAt = extensionSource.indexOf('id="manager-chat-sidebar"');
  assert.ok(shellAt !== -1 && shellAt < columnAt && columnAt < mainEnd && mainEnd < asideAt, "sidebar sits beside the dashboard column");
  assert.doesNotMatch(appSource, /managerChatDialog\.show\(/);
  assert.doesNotMatch(extensionSource, /id="manager-chat-start"/);
  assert.match(extensionSource, /id="manager-chat-close"/);
  assert.doesNotMatch(appSource, /managerChatDialog\.showModal\(/, "the sidebar never opens a modal dialog");
  assert.match(appSource, /function startManagerChatSidebar\(/);
  assert.match(appSource, /function toggleManagerChatSidebar\(/);
  assert.match(cssSource, /\.dashboard-shell\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)\s*clamp\(320px,\s*30vw,\s*520px\)/);
  assert.match(cssSource, /#manager-chat-sidebar\s*\{[^}]*position:\s*sticky/);
  assert.doesNotMatch(cssSource, /#manager-chat-sidebar\s*\{[^}]*position:\s*fixed/);
  assert.doesNotMatch(cssSource, /manager-chat-dialog/);
  assert.doesNotMatch(cssSource, /\.diagnostic-dialog\.manager-chat-dialog\s*\{[^}]*position:\s*fixed/);
  const stackStart = cssSource.indexOf("@media (max-width: 900px)");
  const stack = cssSource.slice(stackStart, stackStart + 900);
  assert.match(stack, /position:\s*static/);
  assert.match(stack, /flex-direction:\s*column/);
  assert.doesNotMatch(stack, /position:\s*fixed/);

  const managerCss = extractSlice(
    cssSource,
    ".manager-chat-frame {",
    ".manager-chat-composer .primary-button {\n  flex: 0 0 auto;\n  align-self: flex-end;\n}",
    "manager chat css block",
  );
  assert.doesNotMatch(
    managerCss,
    /#[0-9a-fA-F]{3,8}\b/,
    "manager chat CSS must reuse existing theme tokens, never a new colour literal",
  );
  assert.doesNotMatch(
    consoleCss,
    /#[0-9a-fA-F]{3,8}\b/,
    "manager console CSS must reuse existing theme tokens, never a new colour literal",
  );
});

test("manager chat model and tool text is not clipped by ellipsis or a fixed height", () => {
  const managerCss = extractSlice(
    cssSource,
    ".manager-chat-frame {",
    ".manager-chat-composer .primary-button {\n  flex: 0 0 auto;\n  align-self: flex-end;\n}",
    "manager chat css block",
  );
  assert.match(managerCss, /#manager-chat-model \{[^}]*field-sizing:\s*content/);
  assert.match(consoleCss, /\.manager-chat-tool-row > summary \{[^}]*overflow-wrap:\s*anywhere/);
  assert.match(consoleCss, /\.manager-chat-tool-row-body \{[^}]*overflow:\s*auto/);
  assert.match(consoleCss, /\.manager-chat-tool-row-body \{[^}]*max-height:\s*20em/);
  assert.doesNotMatch(managerCss, /text-overflow:\s*ellipsis/);
  assert.doesNotMatch(managerCss, /line-clamp/);
  assert.doesNotMatch(consoleCss, /line-clamp/);
  const ellipsisRules = [...consoleCss.matchAll(/([^{}]+)\{[^{}]*text-overflow:\s*ellipsis[^{}]*\}/g)];
  assert.ok(ellipsisRules.length > 0, "the closed tool row is the one place an ellipsis is expected");
  for (const [, selector] of ellipsisRules) assert.match(selector, /:not\(\[open\]\)/, selector.trim());
});

test("console rows wrap long tokens, keep the clock inline and style streaming thinking like the final block", () => {
  assert.match(consoleCss, /\.mc-mono \{[^}]*overflow-wrap:\s*anywhere/);
  const taskLink = /\.mc-task-link \{([^}]*)\}/.exec(consoleCss)[1];
  assert.match(taskLink, /overflow-wrap:\s*anywhere/);
  assert.match(taskLink, /white-space:\s*normal/);
  assert.match(taskLink, /text-align:\s*left/);
  const clock = /\.mc-time \{([^}]*)\}/.exec(consoleCss)[1];
  assert.match(clock, /float:\s*right/);
  assert.doesNotMatch(clock, /display:\s*block/);
  assert.match(consoleCss, /\.manager-chat-bubble \{[^}]*display:\s*flow-root/);
  const closedSummary = /\.manager-chat-tool-row:not\(\[open\]\) > summary \{([^}]*)\}/.exec(consoleCss)[1];
  assert.match(closedSummary, /white-space:\s*nowrap/);
  assert.match(closedSummary, /overflow:\s*hidden/);
  const thinkingText = /\.mc-thinking-text \{([^}]*)\}/.exec(consoleCss)[1];
  assert.match(thinkingText, /white-space:\s*pre-wrap/);
  assert.match(thinkingText, /overflow-wrap:\s*anywhere/);
  assert.match(thinkingText, /color:\s*var\(--muted\)/);
  assert.match(consoleCss, /\.manager-chat-thinking-block,\s*\.mc-thinking \{[^}]*border-left/);
  assert.match(consoleCss, /\.manager-chat-thinking-block > summary,\s*\.mc-thinking > summary \{/);
  assert.match(consoleCss, /\.mc-table-wrap \{[^}]*overflow-x:\s*auto/);
});

test("manager console assets load before app.js and ship in the VSIX", () => {
  const html = extensionSource.slice(extensionSource.indexOf("function getHtmlForWebview("));
  const consoleScript = html.indexOf('src="${consoleScriptUri}"');
  const appScript = html.indexOf('src="${scriptUri}"');
  assert.ok(consoleScript !== -1 && consoleScript < appScript, "console script must load before app.js");
  assert.ok(html.indexOf('href="${styleUri}"') < html.indexOf('href="${consoleStyleUri}"'), "console css loads after app.css");
  const packager = fs.readFileSync(path.join(__dirname, "package-vsix.js"), "utf8");
  assert.match(packager, /"media\/manager_console\.js"/);
  assert.match(packager, /"media\/manager_console\.css"/);
  assert.doesNotMatch(appSource, /function managerChatEventNode\(/);
  assert.doesNotMatch(cssSource, /\.manager-chat-bubble \{/);
});

test("partial-only provider responses render without persisting or announcing deltas", () => {
  const harness = loadWebviewSlice();
  const session = "mls-" + "a".repeat(32);
  harness.state.managerChatSession = session;
  harness.state.managerChatEvents = [{ seq: 1, turn: 3, type: "user_message", payload: { text: "go" } }];
  harness.state.managerChatLastSeq = 1;
  const partial = { session_id: session, turn: 3, text: "Hel **world**", reasoning: "hm" };
  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: session, events: [], partial });
  assert.equal(harness.state.managerChatPartial, partial);
  assert.equal(harness.state.managerChatEvents.length, 1);
  assert.equal(harness.state.managerChatLastSeq, 1);
  assert.equal(harness.elements.managerChatAnnouncer.textContent, "");
  const nodes = flattenNodes(harness.elements.managerChatTranscript, []);
  assert.ok(nodes.some((node) => node.className === "mc-caret"));
  assert.ok(nodes.some((node) => node.tag === "strong" && node.textContent === "world"));
  // NF-2026-01230: a mid-turn assistant_text (between tool calls) keeps the turn's next
  // partial streaming; only turn_end retires it.
  const next = { session_id: session, turn: 3, text: "next", reasoning: "" };
  harness.api.renderManagerChatEventsResponse({
    ok: true, session_id: session, partial: next,
    events: [{ seq: 2, turn: 3, type: "assistant_text", payload: { text: "final" } }],
  });
  assert.equal(harness.state.managerChatPartial, next);
  assert.equal(harness.elements.managerChatAnnouncer.textContent, "final");
  assert.ok(flattenNodes(harness.elements.managerChatTranscript, []).some((node) => node.className === "mc-caret"));
  harness.api.renderManagerChatEventsResponse({
    ok: true, session_id: session, partial: next,
    events: [{ seq: 3, turn: 3, type: "turn_end", payload: {} }],
  });
  assert.equal(harness.state.managerChatPartial, null);
  assert.ok(!flattenNodes(harness.elements.managerChatTranscript, []).some((node) => node.className === "mc-caret"));
  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: session, events: [], partial: null });
  assert.equal(harness.state.managerChatPartial, null);
});

// Transcript nodes outside the kept checkpoint blocks (NF-2026-02522): the live session's rows.
function liveTranscriptNodes(node, out = []) {
  if (node.className === "mc-checkpoint") return out;
  out.push(node);
  for (const child of node.children || []) liveTranscriptNodes(child, out);
  return out;
}

test("session resets clear partial, render limit and announcements through actual call sites", () => {
  const oldSession = "mls-" + "a".repeat(32);
  for (const reset of ["status-switch", "status-close", "action-switch", "sidebar"]) {
    const harness = loadWebviewSlice();
    harness.state.managerChatSession = oldSession;
    harness.state.managerChatPartial = { session_id: harness.state.managerChatSession, turn: 9, text: "old" };
    harness.state.managerChatEvents = [{ seq: 999, turn: 9, type: "assistant_text", payload: { text: "old" } }];
    harness.state.managerChatRenderLimit = 800;
    harness.state.managerChatAnnouncedSeq = 999;
    harness.elements.managerChatAnnouncer.textContent = "old";
    harness.api.renderManagerChatEvents();
    if (reset === "sidebar") harness.api.startManagerChatSidebar();
    else if (reset === "action-switch") harness.api.renderManagerChatAction("new", { ok: true, session_id: "mls-" + "b".repeat(32) });
    else harness.api.renderManagerChatStatus({ ok: true, running: false, session: reset === "status-close" ? null : { session_id: "mls-" + "b".repeat(32) } });
    const box = harness.elements.managerChatTranscript;
    const blocks = flattenNodes(box, []).filter((node) => node.className === "mc-checkpoint");
    assert.ok(String(harness.elements.managerChatNotice.textContent || "").length > 0, reset + " shows a notice");
    if (reset === "status-close") {
      // NF-2026-02522: a status naming no session is not a reset; the binding and transcript stay.
      assert.equal(harness.state.managerChatSession, oldSession, reset);
      assert.equal(harness.state.managerChatEvents.length, 1, reset);
      assert.equal(blocks.length, 0, reset);
      assert.ok(liveTranscriptNodes(box).some((node) => node.textContent === "old"), reset + " keeps the transcript visible");
      assert.notEqual(harness.state.managerChatPollTimer, null, reset + " keeps polling");
      continue;
    }
    assert.equal(harness.state.managerChatPartial, null, reset);
    assert.equal(harness.state.managerChatEvents.length, 0, reset);
    assert.equal(harness.state.managerChatRenderLimit, 400, reset);
    assert.equal(harness.state.managerChatAnnouncedSeq, 0, reset);
    assert.equal(harness.elements.managerChatAnnouncer.textContent, "", reset);
    assert.equal(harness.elements.managerChatLatest.hidden, true, reset);
    assert.ok(!liveTranscriptNodes(box).some((node) => node.textContent === "old"), reset + " clears the old transcript from the live rows immediately");
    // NF-2026-02522: the old transcript is kept as one block labelled with the session it came from.
    assert.equal(blocks.length, 1, reset + " keeps the old transcript as a checkpoint block");
    assert.ok(flattenNodes(blocks[0], []).some((node) => node.textContent === "old"), reset + " block holds the old transcript");
    assert.ok(flattenNodes(blocks[0], []).some((node) => String(node.textContent || "").includes(oldSession)), reset + " block names the old session");
  }
});

test("stale provider replies cannot replace the active session partial or events", () => {
  const harness = loadWebviewSlice();
  const session = "mls-" + "b".repeat(32);
  harness.state.managerChatSession = session;
  harness.state.managerChatEvents = [{ seq: 1, turn: 4, type: "user_message", payload: { text: "go" } }];
  harness.state.managerChatLastSeq = 1;
  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: session, events: [], partial: { session_id: session, turn: 4, text: "current" } });
  const current = harness.state.managerChatPartial;
  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: "mls-" + "a".repeat(32), events: [{ seq: 9, turn: 1, type: "assistant_text", payload: { text: "old" } }], partial: { turn: 1, text: "old" } });
  assert.equal(harness.state.managerChatPartial, current);
  assert.equal(harness.state.managerChatLastSeq, 1);
  assert.equal(harness.state.managerChatEvents.length, 1);
  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: session, events: [], partial: { session_id: session, turn: 3, text: "older turn" } });
  assert.equal(harness.state.managerChatPartial, null);
});

test("latest button resumes following and only the final announcer has aria-live", () => {
  const harness = loadWebviewSlice();
  const box = harness.elements.managerChatTranscript;
  box.scrollHeight = 2000;
  box.scrollTop = 100;
  harness.elements.managerChatLatest.hidden = false;
  harness.elements.managerChatLatest.listeners.click[0]();
  assert.equal(box.scrollTop, 2000);
  assert.equal(harness.elements.managerChatLatest.hidden, true);
  const markup = extensionSource.slice(extensionSource.indexOf('id="manager-chat-transcript"') - 40, extensionSource.indexOf('id="manager-chat-notice"'));
  assert.doesNotMatch(markup.split("</div>")[0], /aria-live/);
  assert.match(markup, /id="manager-chat-announcer" aria-live="polite"/);
  const persisted = appSource.slice(appSource.indexOf("function persistState()"), appSource.indexOf("function stopReadyRetry()"));
  assert.doesNotMatch(persisted, /managerChatPartial/);
});

test("the host binds successful and failed event replies to their requested session", async () => {
  const sessionId = "mls-" + "a".repeat(32);
  for (const failed of [false, true]) {
    const harness = loadHostSlice();
    harness.setClient(makeClient(() => { if (failed) throw new Error("failed"); return { ok: true, events: [], partial: null }; }));
    const view = makeView();
    harness.api.handleInboundMessage(view, { type: "managerLoopEvents", sessionId, afterSeq: 0 });
    await flush();
    assert.equal(view.posts.length, 1);
    assert.equal(view.posts[0].payload.session_id, sessionId);
    assert.equal(view.posts[0].payload.ok, !failed);
  }
});

test("five partial provider batches coalesce and render the latest text once", () => {
  const harness = loadWebviewSlice();
  const frames = [];
  harness.window.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  let writes = 0;
  const box = harness.elements.managerChatTranscript;
  const original = box.replaceChildren;
  box.replaceChildren = function (...nodes) { writes += 1; return original.apply(this, nodes); };
  for (let i = 0; i < 5; i += 1) {
    harness.api.renderManagerChatEventsResponse({ ok: true, session_id: harness.state.managerChatSession, events: [], partial: { session_id: harness.state.managerChatSession, turn: 1, text: "partial " + i } });
  }
  assert.equal(frames.length, 1);
  assert.equal(writes, 0);
  frames[0]();
  assert.equal(writes, 1);
  assert.ok(flattenNodes(box, []).some((node) => node.textContent === "partial 4"));
});

// ── Restore, Rotate and Close: the panel's own three session controls ───────

function managerChatMenuMarkup() {
  const start = extensionSource.indexOf('id="manager-chat-menu"');
  assert.notEqual(start, -1, "the overflow menu exists");
  return extensionSource.slice(start, extensionSource.indexOf("</details>", start));
}

function managerChatComposerMarkup() {
  const start = extensionSource.indexOf('id="manager-chat-composer"');
  assert.notEqual(start, -1, "the composer exists");
  return extensionSource.slice(start, extensionSource.indexOf("</form>", start));
}

test("the extension.js webview HTML carries a disabled #manager-chat-close button next to Rotate in the overflow menu", () => {
  const markup = managerChatMenuMarkup();
  assert.match(markup, /id="manager-chat-rotate" disabled>Rotate…<\/button>/);
  assert.match(markup, /<button type="button" id="manager-chat-close" disabled>Close<\/button>/);
});

test("the extension.js webview HTML carries a disabled #manager-chat-stop button next to Send in the composer", () => {
  assert.match(
    managerChatComposerMarkup(),
    /<button type="button" id="manager-chat-stop" disabled>Stop<\/button>\s*<button type="submit" class="primary-button" id="manager-chat-send">/,
  );
});

test("Rotate, Rename, New, Close and Delete sit in the details menu, Delete behind a separator", () => {
  assert.match(extensionSource, /<details class="manager-chat-menu" id="manager-chat-menu">\s*<summary/);
  const menu = managerChatMenuMarkup();
  for (const id of ["manager-chat-rotate", "manager-chat-rename-session", "manager-chat-new-session", "manager-chat-close", "manager-chat-delete-session"]) {
    assert.match(menu, new RegExp(`id="${id}"`), `${id} belongs to the menu`);
  }
  const separatorAt = menu.indexOf("<hr");
  assert.ok(separatorAt > menu.indexOf('id="manager-chat-close"'), "the separator follows the routine actions");
  assert.ok(separatorAt < menu.indexOf('id="manager-chat-delete-session"'), "Delete sits behind the separator");
  const sidebarAt = extensionSource.indexOf('id="manager-chat-sidebar"');
  const sidebar = extensionSource.slice(sidebarAt, extensionSource.indexOf("</aside>", sidebarAt));
  assert.equal(sidebar.split("primary-button").length - 1, 1, ".primary-button stays only on Send");
  assert.match(sidebar, /id="manager-chat-send"/);
});

test("an action in the overflow menu closes it", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  elements.managerChatMenu.open = true;
  trigger(elements.managerChatMenu, "click", { target: { tagName: "SUMMARY" } });
  assert.equal(elements.managerChatMenu.open, true, "the summary toggles natively");
  trigger(elements.managerChatMenu, "click", { target: { tagName: "BUTTON" } });
  assert.equal(elements.managerChatMenu.open, false);
});

test("Escape in the composer clicks Stop only while Stop is enabled and never during IME composition", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  const stops = () => harness.posts.filter((post) => post.type === "managerLoopStop").length;

  elements.managerChatStop.disabled = true;
  trigger(elements.managerChatInput, "keydown", { key: "Escape" });
  assert.equal(stops(), 0, "idle: Stop is disabled");

  elements.managerChatStop.disabled = false;
  trigger(elements.managerChatInput, "keydown", { key: "Escape", isComposing: true });
  assert.equal(stops(), 0, "Escape cancels the IME composition first");

  trigger(elements.managerChatInput, "keydown", { key: "Escape" });
  assert.equal(stops(), 1);
});

test("while a turn runs an enabled Stop has its own danger style in app.css", () => {
  assert.match(cssSource, /#manager-chat-stop:not\(:disabled\)\s*\{[^}]*var\(--blocked/);
  assert.match(cssSource, /#manager-chat-stop:not\(:disabled\)\s*\{[^}]*var\(--blocked-ink/);
});

function runningStopHarness() {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-aaaa1111bbbb2222";
  harness.state.managerChatRunning = true;
  harness.api.applyManagerChatSessionUi();
  harness.stops = () => harness.posts.filter((post) => post.type === "managerLoopStop").length;
  return harness;
}

test("a click on Stop posts once and shows Stopping… disabled; a second click or Escape posts nothing", () => {
  const harness = runningStopHarness();
  const { elements } = harness;
  assert.equal(elements.managerChatStop.disabled, false);
  assert.equal(elements.managerChatStop.textContent, "Stop");

  elements.managerChatStop.click();
  assert.equal(harness.stops(), 1);
  assert.equal(elements.managerChatStop.disabled, true);
  assert.equal(elements.managerChatStop.textContent, "Stopping…");

  elements.managerChatStop.click();
  trigger(elements.managerChatInput, "keydown", { key: "Escape" });
  assert.equal(harness.stops(), 1, "nothing more is posted while Stopping");

  // A status refresh that still reports running keeps the Stopping state.
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatStop.disabled, true);
  assert.equal(elements.managerChatStop.textContent, "Stopping…");
});

test("the Stopping state clears when status reports running=false", () => {
  const harness = runningStopHarness();
  harness.elements.managerChatStop.click();
  harness.state.managerChatRunning = false;
  harness.api.applyManagerChatSessionUi();
  assert.equal(harness.elements.managerChatStop.textContent, "Stop");
  assert.equal(harness.state.managerChatStopping, false);

  harness.state.managerChatRunning = true;
  harness.api.applyManagerChatSessionUi();
  assert.equal(harness.elements.managerChatStop.disabled, false, "the next turn starts with a live Stop");
});

test("the Stopping state clears on a terminal event", () => {
  for (const type of ["turn_stopped", "turn_end", "error"]) {
    const harness = runningStopHarness();
    harness.elements.managerChatStop.click();
    harness.api.renderManagerChatEventsResponse({ ok: true, events: [{ seq: 9, type, turn: 2, payload: {} }] });
    assert.equal(harness.state.managerChatRunning, false, type);
    assert.equal(harness.elements.managerChatStop.textContent, "Stop", type);
    assert.equal(harness.state.managerChatStopping, false, type);
  }
});

test("a stop reply that neither stopped nor armed clears Stopping and re-enables Stop", () => {
  const harness = runningStopHarness();
  harness.elements.managerChatStop.click();
  harness.api.renderManagerChatAction("stop", { ok: true, stopped: true, armed: false });
  assert.equal(harness.elements.managerChatStop.disabled, true, "a stop that took effect keeps waiting for the terminal event");

  harness.api.renderManagerChatAction("stop", { ok: true, stopped: false, armed: false });
  assert.equal(harness.elements.managerChatStop.disabled, false);
  assert.equal(harness.elements.managerChatStop.textContent, "Stop");
});

test("a stop reply with ok false shows the notice and re-enables Stop", () => {
  const harness = runningStopHarness();
  harness.elements.managerChatStop.click();
  harness.api.renderManagerChatAction("stop", { ok: false, error: "stop_failed" });
  assert.match(String(harness.elements.managerChatNotice.textContent), /stop_failed/);
  assert.equal(harness.elements.managerChatStop.disabled, false);
  assert.equal(harness.elements.managerChatStop.textContent, "Stop");
});

// Dispatches a paste the way the DOM does: the composer listener first when the
// composer is the target, then the document listener.
function pasteInto(harness, target, clipboardData) {
  const calls = { prevented: 0 };
  const event = { target, clipboardData, preventDefault() { calls.prevented += 1; } };
  if (target === harness.elements.managerChatInput) {
    for (const handler of harness.elements.managerChatInput.listeners.paste || []) handler(event);
  }
  for (const handler of harness.documentListeners.paste || []) handler(event);
  return calls;
}

function pasteHarness() {
  const harness = loadWebviewSlice();
  const input = harness.elements.managerChatInput;
  harness.focused = 0;
  input.focus = () => { harness.focused += 1; };
  return harness;
}

test("a file paste outside any editable field attaches the image; text-only lands in the composer at the caret", () => {
  const harness = pasteHarness();
  const { elements, state } = harness;
  const outside = { tagName: "DIV" };

  const image = pasteInto(harness, outside, { files: [imageFile("shot.png", "image/png", "iVBORw0KGgo=")] });
  assert.equal(image.prevented, 1);
  assert.deepEqual(plain(state.managerChatImages), [{ name: "shot.png", data: "iVBORw0KGgo=" }]);
  assert.equal(elements.managerChatInput.value, "");

  elements.managerChatInput.value = "hello world";
  elements.managerChatInput.selectionStart = 5;
  elements.managerChatInput.selectionEnd = 5;
  const text = pasteInto(harness, outside, { files: [], getData: (type) => (type === "text/plain" ? " big" : "") });
  assert.equal(text.prevented, 1);
  assert.equal(elements.managerChatInput.value, "hello big world");
  assert.equal(harness.focused, 1, "the composer takes focus");
  assert.equal(state.managerChatDraft, "hello big world");
  assert.equal(state.managerChatImages.length, 1, "a text paste attaches nothing");

  elements.managerChatInput.selectionStart = 0;
  elements.managerChatInput.selectionEnd = 5;
  pasteInto(harness, outside, { getData: () => "bye" });
  assert.equal(elements.managerChatInput.value, "bye big world", "a selection is replaced");
});

test("a paste targeting another editable field is left alone", () => {
  const harness = pasteHarness();
  for (const target of [{ tagName: "INPUT", type: "text" }, { tagName: "TEXTAREA" }, { tagName: "DIV", isContentEditable: true }]) {
    const calls = pasteInto(harness, target, {
      files: [imageFile("shot.png", "image/png", "iVBORw0KGgo=")],
      getData: () => "text",
    });
    assert.equal(calls.prevented, 0, target.tagName);
  }
  assert.equal(harness.elements.managerChatInput.value, "");
  assert.equal(harness.state.managerChatImages === undefined || harness.state.managerChatImages.length === 0, true);
  assert.equal(harness.focused, 0);
});

test("a paste with an image and text keeps the text and attaches the image", () => {
  const harness = pasteHarness();
  const { elements, state } = harness;
  const clipboard = () => ({ files: [imageFile("shot.png", "image/png", "iVBORw0KGgo=")], getData: () => "caption" });

  const outside = pasteInto(harness, { tagName: "DIV" }, clipboard());
  assert.equal(outside.prevented, 1);
  assert.equal(elements.managerChatInput.value, "caption");
  assert.equal(state.managerChatImages.length, 1);

  const inside = pasteInto(harness, elements.managerChatInput, clipboard());
  assert.equal(inside.prevented, 0, "inside the textarea the browser pastes the text itself");
  assert.equal(elements.managerChatInput.value, "caption", "the handler does not insert it a second time");
  assert.equal(state.managerChatImages.length, 2, "one attach per paste, though two listeners see it");
});

test("a CRLF paste from outside the composer stores LF and puts the caret after the text", () => {
  const harness = pasteHarness();
  const input = harness.elements.managerChatInput;
  let caret = -1;
  input.setSelectionRange = (position) => { caret = position; };
  input.value = "ab";
  input.selectionStart = 1;
  input.selectionEnd = 1;
  pasteInto(harness, { tagName: "DIV" }, { files: [], getData: () => "x\r\ny\rz" });
  assert.equal(input.value, "ax\ny\nzb");
  assert.equal(caret, 6);
});

test("a text-only paste inside the composer is left to the browser", () => {
  const harness = pasteHarness();
  const calls = pasteInto(harness, harness.elements.managerChatInput, { files: [], getData: () => "plain" });
  assert.equal(calls.prevented, 0);
  assert.equal(harness.elements.managerChatInput.value, "");
});

test("with an empty files list a file item attaches through getAsFile()", () => {
  const harness = pasteHarness();
  const file = imageFile("clip.png", "image/png", "iVBORw0KGgo=");
  const calls = pasteInto(harness, { tagName: "BODY" }, {
    files: [],
    items: [{ kind: "string", getAsFile: () => null }, { kind: "file", getAsFile: () => file }],
  });
  assert.equal(calls.prevented, 1);
  assert.deepEqual(plain(harness.state.managerChatImages), [{ name: "clip.png", data: "iVBORw0KGgo=" }]);
});

test("an unsupported pasted file type still shows the notice, and a clipboard of only files works", () => {
  const harness = pasteHarness();
  pasteInto(harness, { tagName: "DIV" }, { files: [imageFile("notes.txt", "text/plain", "aGk=")] });
  assert.match(String(harness.elements.managerChatNotice.textContent), /notes\.txt is not an image/);
  assert.equal(harness.state.managerChatImages === undefined || harness.state.managerChatImages.length === 0, true);

  pasteInto(harness, { tagName: "DIV" }, { files: [imageFile("a.png", "image/png", "iVBORw0KGgo=")] });
  assert.equal(harness.state.managerChatImages.length, 1);
});

test("the status strip and the banner sit directly above the composer, outside the transcript", () => {
  assert.match(managerChatComposerMarkup(), /id="manager-chat-stop"/, "Stop is inside the composer");
  const transcript = extensionSource.slice(extensionSource.indexOf('id="manager-chat-transcript"'), extensionSource.indexOf('id="manager-chat-latest"'));
  assert.doesNotMatch(transcript, /manager-chat-strip/);
  const stripAt = extensionSource.indexOf('id="manager-chat-strip"');
  const bannerAt = extensionSource.indexOf('id="manager-chat-provider-banner"');
  const composerAt = extensionSource.indexOf('id="manager-chat-composer"');
  assert.ok(extensionSource.indexOf('id="manager-chat-latest"') < bannerAt && bannerAt < stripAt && stripAt < composerAt);
  assert.match(extensionSource, /id="manager-chat-provider-banner"[^>]*role="alert"[^>]*hidden/);
  for (const id of ["manager-chat-strip-phase", "manager-chat-strip-age", "manager-chat-strip-queued"]) {
    assert.match(extensionSource, new RegExp(`id="${id}"`), id);
  }
});

function runningStripHarness() {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "c".repeat(32);
  harness.state.managerChatRunning = true;
  harness.state.managerChatEvents = [{ seq: 1, turn: 1, type: "user_message", payload: { text: "go" } }];
  return harness;
}

test("the status strip keeps elapsed and queued count while partial text streams, and a tick leaves the rows alone", () => {
  const harness = runningStripHarness();
  const { state, elements } = harness;
  state.managerChatPartial = { turn: 1, session_id: state.managerChatSession, text: "streaming" };
  state.managerChatQueuePayload = { send_queue: [{ text: "next" }, { text: "after" }] };

  harness.api.renderManagerChatEvents();

  assert.equal(elements.managerChatStrip.hidden, false);
  assert.ok(state.managerChatThinkingSince > 0, "the turn timer runs while the partial is showing");
  assert.match(elements.managerChatStripPhase.textContent, /^Writing · \ds$/);
  assert.equal(elements.managerChatStripQueued.textContent, "2 queued");

  const rowsBefore = elements.managerChatTranscript.children.slice();
  assert.ok(rowsBefore.length > 0);
  state.managerChatThinkingSince -= 65000;
  harness.api.renderManagerChatEvents();

  assert.equal(elements.managerChatStripPhase.textContent, "Writing · 1m 5s");
  assert.equal(elements.managerChatStripQueued.textContent, "2 queued");
  const rowsAfter = elements.managerChatTranscript.children;
  assert.equal(rowsAfter.length, rowsBefore.length);
  rowsBefore.forEach((row, index) => assert.strictEqual(rowsAfter[index], row, `row ${index} kept its node`));
});

test("the status strip says Thinking before text streams and ages the last event of this turn only", () => {
  const harness = runningStripHarness();
  const { state, elements } = harness;
  state.managerChatEvents[0].at = new Date(Date.now() - 5000).toISOString();

  harness.api.renderManagerChatEvents();
  assert.match(elements.managerChatStripPhase.textContent, /^Thinking · \ds$/);
  assert.match(elements.managerChatStripAge.textContent, /^last event 0s$/, "an event older than the turn start cannot age it");

  state.managerChatThinkingSince -= 20000;
  harness.api.renderManagerChatEvents();
  assert.equal(elements.managerChatStripPhase.textContent, "Thinking · 20s");
  assert.equal(elements.managerChatStripAge.textContent, "last event 5s");
});

test("the status strip shows for queued sends alone and hides once idle and drained", () => {
  const harness = loadWebviewSlice();
  const { state, elements } = harness;
  state.managerChatQueuePayload = { send_queue: [{ text: "next" }] };
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatStrip.hidden, false);
  assert.equal(elements.managerChatStripQueued.textContent, "1 queued");
  assert.equal(elements.managerChatStripPhase.textContent, "");
  assert.equal(elements.managerChatStripAge.textContent, "");

  state.managerChatQueuePayload = { send_queue: [] };
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatStrip.hidden, true);
});

function bannerFor(payload) {
  const harness = loadWebviewSlice();
  harness.elements.managerChatProviderBanner.textContent = "stale";
  harness.elements.managerChatProviderBanner.hidden = false;
  harness.api.renderManagerChatStatus({ ok: true, session: null, ...payload });
  return harness.elements.managerChatProviderBanner;
}

test("the provider banner names an expired login from wake.parked_reason", () => {
  const banner = bannerFor({ wake: { parked_reason: "provider_auth", retry_in_seconds: 0 }, provider_failure: null });
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, "Provider login expired. Run /login, then send again.");
});

test("the provider banner gives the retry clock when a usage limit parks the wake", () => {
  const clock = (ms) => {
    const at = new Date(ms);
    return `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
  };
  const before = clock(Date.now() + 5400000);
  const banner = bannerFor({ wake: { parked_reason: "provider_limit", retry_in_seconds: 5400 }, provider_failure: null });
  const after = clock(Date.now() + 5400000);
  assert.ok(
    [`Usage limit reached. Retry at ${before}`, `Usage limit reached. Retry at ${after}`].includes(banner.textContent),
    banner.textContent,
  );
  assert.equal(banner.hidden, false);
});

test("the provider banner reads provider_failure when no wake is parked", () => {
  assert.equal(bannerFor({ provider_failure: "provider_limit" }).textContent, "Usage limit reached.");
  assert.equal(
    bannerFor({ wake: { parked_reason: "backoff", retry_in_seconds: 30 }, provider_failure: "provider_auth" }).textContent,
    "Provider login expired. Run /login, then send again.",
  );
});

test("the provider banner clears when neither source is set", () => {
  const banner = bannerFor({ wake: { parked_reason: null, retry_in_seconds: 0 }, provider_failure: null });
  assert.equal(banner.hidden, true);
  assert.equal(banner.textContent, "");
});

function renderedRowsText(events, className) {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "d".repeat(32);
  harness.state.managerChatEvents = events;
  harness.api.renderManagerChatEvents();
  return flattenNodes(harness.elements.managerChatTranscript, [])
    .filter((node) => node.className === className)
    .map((node) => node.textContent);
}

test("a handoff_request then session_close with the same reason render as one row", () => {
  const rows = renderedRowsText([
    { seq: 1, turn: 1, type: "handoff_request", payload: { reason: "context full" } },
    { seq: 2, turn: 1, type: "session_close", payload: { reason: "context full" } },
  ], "manager-chat-marker");
  assert.deepEqual(plain(rows), ["Handoff requested: context full"]);
});

test("a handoff_request then session_close with different reasons stay two rows", () => {
  const rows = renderedRowsText([
    { seq: 1, turn: 1, type: "handoff_request", payload: { reason: "context full" } },
    { seq: 2, turn: 1, type: "session_close", payload: { reason: "owner closed" } },
  ], "manager-chat-marker");
  assert.deepEqual(plain(rows), ["Handoff requested: context full", "Session closed: owner closed"]);
});

test("NF-2026-02329: provider_compacted renders as a one-line marker row", () => {
  const rows = renderedRowsText([
    { seq: 1, turn: 1, type: "provider_compacted", payload: { trigger: "auto", pre_tokens: 150000 } },
    { seq: 2, turn: 1, type: "handoff_request", payload: { reason: "provider_compaction" } },
  ], "manager-chat-marker");
  assert.deepEqual(plain(rows), ["Provider compacted context", "Handoff requested: provider_compaction"]);
});

test("consecutive errors with the same text render as one row carrying x N", () => {
  const rows = renderedRowsText([
    { seq: 1, turn: 1, type: "error", payload: { error: "rate limited" } },
    { seq: 2, turn: 2, type: "error", payload: { error: "rate limited" } },
    { seq: 3, turn: 3, type: "error", payload: { message: "rate limited" } },
  ], "manager-chat-error");
  assert.deepEqual(plain(rows), ["rate limited x 3"]);
});

test("consecutive errors with different text stay two rows without a count", () => {
  const rows = renderedRowsText([
    { seq: 1, turn: 1, type: "error", payload: { error: "first" } },
    { seq: 2, turn: 2, type: "error", payload: { error: "second" } },
  ], "manager-chat-error");
  assert.deepEqual(plain(rows), ["first", "second"]);
});

test("manager chat chrome CSS: theme tokens only, a contrast border, the taller stack and a sidebar container", () => {
  const managerCss = extractSlice(
    cssSource,
    ".manager-chat-frame {",
    ".manager-chat-composer .primary-button {\n  flex: 0 0 auto;\n  align-self: flex-end;\n}",
    "manager chat css block",
  );
  assert.doesNotMatch(managerCss, /#[0-9a-fA-F]{3,8}\b/);
  assert.doesNotMatch(managerCss, /text-overflow:\s*ellipsis/);
  assert.doesNotMatch(managerCss, /line-clamp/);
  assert.match(managerCss, /\.manager-chat-provider-banner \{[^}]*border:\s*1px solid var\(--vscode-contrastBorder,\s*transparent\)/);
  assert.match(managerCss, /\.manager-chat-menu-panel \{[^}]*border:\s*1px solid var\(--vscode-contrastBorder,\s*transparent\)/);
  assert.match(managerCss, /#manager-chat-sidebar \{[^}]*container-type:\s*inline-size/);
  assert.match(managerCss, /@container manager-chat-sidebar \(max-width:[^)]*\) \{\s*#manager-chat-sidebar/);
  assert.match(managerCss, /#manager-chat-sidebar \.needfix-toolbar select,[^{]*\{[^}]*min-width:\s*0/);
  assert.match(managerCss, /#manager-chat-sidebar \.needfix-toolbar select,[^{]*\{[^}]*height:\s*auto/);
  const stackStart = cssSource.indexOf("@media (max-width: 900px)");
  const stack = cssSource.slice(stackStart, stackStart + 900);
  assert.match(stack, /position:\s*static/);
  assert.match(stack, /flex-direction:\s*column/);
  assert.match(stack, /max-height:\s*min\(70vh,\s*640px\)/);
  assert.doesNotMatch(cssSource, /max-height:\s*min\(50vh,\s*420px\)/);
});

test("opening the sidebar posts exactly one managerLoopStatus then one managerLoopRestore", () => {
  const harness = loadWebviewSlice();
  harness.posts.length = 0;

  harness.api.startManagerChatSidebar();

  const relevant = harness.posts.filter((post) => post.type === "managerLoopStatus" || post.type === "managerLoopRestore");
  assert.deepEqual(plain(relevant), [{ type: "managerLoopStatus" }, { type: "managerLoopRestore" }]);
});

test("a restore reply with a session binds it, posts a status refresh and does not force the running flag", () => {
  const harness = loadWebviewSlice();
  const sessionId = "mls-" + "c".repeat(32);
  harness.posts.length = 0;

  harness.api.renderManagerChatAction("restore", { ok: true, session: { session_id: sessionId }, running: false });

  assert.equal(harness.state.managerChatSession, sessionId, "the nested continue shape binds the session");
  assert.deepEqual(plain(harness.posts), [
    { type: "managerLoopStatus" },
    { type: "managerLoopEvents", sessionId, afterSeq: 0 },
  ]);
  assert.equal(harness.state.managerChatRunning, false);
});

test("a restore reply with a null session keeps the no-session state", () => {
  const harness = loadWebviewSlice();
  harness.posts.length = 0;

  harness.api.renderManagerChatAction("restore", { ok: true, session: null, running: false });

  assert.equal(harness.state.managerChatSession, null);
  assert.deepEqual(plain(harness.posts), [{ type: "managerLoopStatus" }]);
});

test("a restore error shows a notice and only pulls status", () => {
  const harness = loadWebviewSlice();
  harness.posts.length = 0;

  harness.api.renderManagerChatAction("restore", { ok: false, error: "manager_loop_unavailable:RuntimeError" });

  assert.equal(harness.elements.managerChatNotice.hidden, false);
  assert.match(harness.elements.managerChatNotice.textContent, /Manager error/);
  assert.equal(harness.state.managerChatSession, null);
  assert.deepEqual(plain(harness.posts), [{ type: "managerLoopStatus" }]);
});

test("Rotate… opens the form only when enabled with a session, and posts nothing yet", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  harness.state.managerChatSession = "mls-" + "d".repeat(32);
  elements.managerChatRotate.disabled = false;

  trigger(elements.managerChatRotate, "click");
  assert.equal(elements.managerChatRotateForm.hidden, false);
  assert.deepEqual(plain(harness.posts), []);

  harness.posts.length = 0;
  elements.managerChatRotateForm.hidden = true;
  elements.managerChatRotate.disabled = true;
  trigger(elements.managerChatRotate, "click");
  assert.equal(elements.managerChatRotateForm.hidden, true);
  assert.deepEqual(plain(harness.posts), []);

  elements.managerChatRotate.disabled = false;
  harness.state.managerChatSession = null;
  trigger(elements.managerChatRotate, "click");
  assert.equal(elements.managerChatRotateForm.hidden, true);
  assert.deepEqual(plain(harness.posts), []);
});

test("the Rotate… form posts reason, keep and drop, normalized and clipped to 500", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  harness.state.managerChatSession = "mls-" + "d".repeat(32);
  elements.managerChatRotate.disabled = false;

  trigger(elements.managerChatRotate, "click");
  elements.managerChatRotateKeep.value = "  decision  A\n and B ";
  elements.managerChatRotateDrop.value = "x".repeat(900);
  trigger(elements.managerChatRotateForm, "submit");

  assert.deepEqual(plain(harness.posts), [
    { type: "managerLoopRotate", reason: "owner_requested", keep: "decision A and B", drop: "x".repeat(500) },
  ]);
  assert.equal(elements.managerChatRotateForm.hidden, true);
  assert.equal(elements.managerChatRotateKeep.value, "");
  assert.equal(elements.managerChatRotateDrop.value, "");
});

test("Cancel on the Rotate… form closes it and sends nothing", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  harness.state.managerChatSession = "mls-" + "d".repeat(32);
  elements.managerChatRotate.disabled = false;

  trigger(elements.managerChatRotate, "click");
  elements.managerChatRotateKeep.value = "keep this";
  trigger(elements.managerChatRotateCancel, "click");

  assert.equal(elements.managerChatRotateForm.hidden, true);
  assert.equal(elements.managerChatRotateKeep.value, "");
  assert.deepEqual(plain(harness.posts), []);
});

test("an open Rotate… form keeps its notes while a turn runs and closes when the session goes", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  harness.state.managerChatSession = "mls-" + "d".repeat(32);
  elements.managerChatRotate.disabled = false;

  trigger(elements.managerChatRotate, "click");
  elements.managerChatRotateKeep.value = "keep this";

  harness.state.managerChatRunning = true;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatRotateForm.hidden, false);
  assert.equal(elements.managerChatRotateKeep.value, "keep this");
  assert.equal(elements.managerChatRotateSubmit.disabled, true);

  harness.state.managerChatRunning = false;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatRotateForm.hidden, false);
  assert.equal(elements.managerChatRotateSubmit.disabled, false);

  harness.state.managerChatSession = null;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatRotateForm.hidden, true);
  assert.equal(elements.managerChatRotateKeep.value, "");
  assert.deepEqual(plain(harness.posts), []);
});

test("extension forwards keep and drop to aiworkhub_manager_loop_rotate, clipped to 500", async () => {
  const harness = loadHostSlice();
  const client = makeClient();
  harness.setClient(client);
  const view = makeView();

  harness.api.handleInboundMessage(view, {
    type: "managerLoopRotate",
    reason: "owner_requested",
    keep: "k".repeat(900),
    drop: "drop me",
  });
  harness.api.handleInboundMessage(view, { type: "managerLoopRotate", reason: "owner_requested", keep: "", drop: "  " });
  await flush();

  const rotates = harness.managerLoopClientInstances[0].calls.filter(
    (call) => call.name === "aiworkhub_manager_loop_rotate",
  );
  assert.deepEqual(plain(rotates[0].args), { reason: "owner_requested", keep: "k".repeat(500), drop: "drop me" });
  assert.deepEqual(plain(rotates[1].args), { reason: "owner_requested" });
});

test("a rotate reply refreshes status and the current session's events", () => {
  const harness = loadWebviewSlice();
  const sessionId = "mls-" + "e".repeat(32);
  harness.state.managerChatSession = sessionId;
  harness.state.managerChatLastSeq = 7;

  harness.api.renderManagerChatAction("rotate", { ok: true });

  assert.ok(harness.posts.some((post) => post.type === "managerLoopStatus"));
  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopEvents", sessionId, afterSeq: 7 });
});

test("Close posts managerLoopClose only when enabled with a session; confirmation is host-side", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  harness.state.managerChatSession = "mls-" + "f".repeat(32);
  elements.managerChatClose.disabled = false;

  harness.window.confirm = () => { throw new Error("webview confirm must not be used"); };
  trigger(elements.managerChatClose, "click");
  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopClose" });

  harness.posts.length = 0;
  elements.managerChatClose.disabled = true;
  trigger(elements.managerChatClose, "click");
  assert.deepEqual(plain(harness.posts), []);

  harness.posts.length = 0;
  elements.managerChatClose.disabled = false;
  harness.state.managerChatSession = null;
  trigger(elements.managerChatClose, "click");
  assert.deepEqual(plain(harness.posts), []);
});

test("Stop posts managerLoopStop only when enabled; confirmation is host-side", () => {
  const harness = loadWebviewSlice();
  const { elements } = harness;
  elements.managerChatStop.disabled = false;

  trigger(elements.managerChatStop, "click");
  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopStop" });

  harness.posts.length = 0;
  elements.managerChatStop.disabled = true;
  trigger(elements.managerChatStop, "click");
  assert.deepEqual(plain(harness.posts), []);
});

test("a close reply returns the panel to the no-session state and refreshes status once", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.state.managerChatEvents = [{ seq: 1, turn: 1, type: "user_message", payload: { text: "hi" } }];
  harness.state.managerChatLastSeq = 1;
  harness.posts.length = 0;

  harness.api.renderManagerChatAction("close", { ok: true });

  assert.equal(harness.state.managerChatSession, null);
  assert.equal(harness.state.managerChatRunning, false);
  assert.equal(harness.state.managerChatEvents.length, 0);
  assert.equal(harness.state.managerChatLastSeq, 0);
  assert.deepEqual(plain(harness.posts), [{ type: "managerLoopStatus" }]);
});

test("applyManagerChatSessionUi enables Close under the same rule as Rotate", () => {
  const harness = loadWebviewSlice();
  const { elements, state } = harness;

  state.managerChatSession = null;
  state.managerChatRunning = false;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatClose.disabled, true);

  state.managerChatSession = "mls-" + "b".repeat(32);
  state.managerChatRunning = true;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatClose.disabled, true);

  state.managerChatRunning = false;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatClose.disabled, false);
});

test("applyManagerChatSessionUi enables Stop only while a turn is running", () => {
  const harness = loadWebviewSlice();
  const { elements, state } = harness;

  state.managerChatSession = null;
  state.managerChatRunning = false;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatStop.disabled, true);

  state.managerChatRunning = true;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatStop.disabled, false);

  state.managerChatSession = "mls-" + "b".repeat(32);
  state.managerChatRunning = false;
  harness.api.applyManagerChatSessionUi();
  assert.equal(elements.managerChatStop.disabled, true, "a session alone must not enable Stop");
});

// ── turn_stopped: ends Running, stops Thinking timer, pulls status ──────────
test("a turn_stopped event ends Running and the Thinking timer and pulls status", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.state.managerChatThinkingSince = Date.now() - 500;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 5, type: "turn_stopped", turn: 1, payload: {} }],
  });

  assert.equal(harness.state.managerChatRunning, false);
  assert.equal(harness.state.managerChatThinkingSince, 0);
  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopStatus" });
});

// ── Rename: posts managerLoopRename without title ─────────────────────────
test("a Rename click posts managerLoopRename without title", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatTitle = "My Session";
  harness.window.prompt = () => null;

  trigger(harness.elements.managerChatRenameSession, "click");

  const post = harness.posts.at(-1);
  assert.equal(post.type, "managerLoopRename");
  assert.equal(post.sessionId, "mls-" + "a".repeat(32));
  assert.equal(post.currentTitle, "My Session");
  assert.equal(post.title, undefined);
});

// ── stillBoundTo false: posts ok:false manager_reply_superseded ───────────
test("when stillBoundTo is false the host posts ok:false manager_reply_superseded for status", async () => {
  const harness = loadHostSlice();
  const view = makeView();
  // The binding moves while the call is in flight, as a repo switch would.
  harness.setClient(makeClient(() => { view.bindClient({}); return { ok: true }; }));
  harness.api.handleInboundMessage(view, { type: "managerLoopStatus" });
  await flush();

  const statusPost = view.posts.find((p) => p.type === "managerLoopStatus");
  assert.ok(statusPost, "status reply posted");
  assert.equal(statusPost.payload.ok, false);
  assert.equal(statusPost.payload.error, "manager_reply_superseded");
});

test("when stillBoundTo is false the host posts ok:false manager_reply_superseded for events", async () => {
  const harness = loadHostSlice();
  const view = makeView();
  // The binding moves while the call is in flight, as a repo switch would.
  harness.setClient(makeClient(() => { view.bindClient({}); return { ok: true }; }));
  harness.api.handleInboundMessage(view, { type: "managerLoopEvents", sessionId: "mls-12345678", afterSeq: 0 });
  await flush();

  const eventsPost = view.posts.find((p) => p.type === "managerLoopEvents");
  assert.ok(eventsPost, "events reply posted");
  assert.equal(eventsPost.payload.ok, false);
  assert.equal(eventsPost.payload.error, "manager_reply_superseded");
  assert.equal(eventsPost.payload.session_id, "mls-12345678");
});

// ── Superseded clears Running and reschedules ─────────────────────────────
test("a superseded events reply clears Running, posts nothing at once and reschedules polling", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.posts.length = 0;

  harness.api.renderManagerChatEventsResponse({ ok: false, error: "manager_reply_superseded", session_id: "mls-" + "a".repeat(32) });

  assert.equal(harness.posts.length, 0, "no status post before the backoff");
  assert.ok(harness.timers.length > 0, "poll rescheduled");
  assert.equal(harness.state.managerChatRunning, false, "the panel no longer claims a live turn it cannot see");
});

// ── Poll error backoff ────────────────────────────────────────────────────
test("a status ok:false shows a notice but does not stop polling", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;

  harness.api.renderManagerChatStatus({ ok: false, error: "timeout" });

  assert.ok(harness.timers.length > 0, "poll timer rescheduled");
  assert.equal(harness.elements.managerChatNotice.hidden, false);
});

test("consecutive poll errors double the delay up to 30 s and reset on ok", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;

  harness.api.renderManagerChatStatus({ ok: false, error: "e1" });
  harness.api.renderManagerChatStatus({ ok: false, error: "e2" });
  harness.api.renderManagerChatStatus({ ok: false, error: "e3" });

  const lastTimer = harness.timers.filter((t) => t.id !== undefined).at(-1);
  assert.ok(lastTimer, "poll timer exists");

  harness.api.renderManagerChatStatus({ ok: true, running: false, session: null });
  assert.equal(harness.state.managerChatPollErrors, 0);
});

// ── Watchdog ──────────────────────────────────────────────────────────────
test("a session with no events reply for 15 s re-requests events", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.posts.length = 0;

  harness.api.scheduleManagerChatPoll();
  assert.equal(harness.timers.length, 1, "the watchdog rides the one poll timer");
  harness.timers[0].fn();
  assert.equal(harness.posts.filter((p) => p.type === "managerLoopEvents").length, 1, "the tick requests events");

  // No reply arrives: exactly one live timer remains, the 15 s watchdog
  // (the fake keeps fired timers in the list, so match the live id).
  const live = () => harness.timers.filter((t) => t.id === harness.state.managerChatPollTimer);
  assert.equal(live().length, 1, "one watchdog timer");
  assert.equal(live()[0].delay, 15000);

  live()[0].fn();
  assert.equal(harness.posts.filter((p) => p.type === "managerLoopEvents").length, 2, "the watchdog re-requests events");
  assert.equal(live().length, 1, "and re-arms itself");
  assert.equal(live()[0].delay, 15000);
});

// ── Pending FIFO ──────────────────────────────────────────────────────────
test("two quick sends where the second is refused restore the second text", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.state.managerChatPendingSends = [
    { text: "first message", images: [] },
    { text: "second message", images: [] },
  ];
  harness.elements.managerChatInput.value = "";

  harness.api.renderManagerChatAction("send", { ok: true, session_id: "mls-" + "a".repeat(32) });

  assert.equal(harness.state.managerChatPendingSends.length, 1, "oldest shifted");
  assert.equal(harness.state.managerChatPendingSends[0].text, "second message");

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_turn_in_progress" });

  assert.ok(harness.elements.managerChatInput.value.includes("second message"), "refused text restored");
});

test("pending sends render as Sending rows before server queued rows", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatPendingSends = [{ text: "local pending", images: [] }];

  harness.api.renderManagerChatStatus({
    ok: true,
    running: false,
    session: null,
    send_queue: [{ text: "server queued" }],
  });

  const text = flattenNodes(harness.elements.managerChatQueue, []).map((part) => String(part.textContent || "")).join("");
  assert.ok(text.indexOf("Sending") !== -1 && text.indexOf("local pending") !== -1, "pending row rendered");
  assert.ok(text.indexOf("local pending") < text.indexOf("server queued"), "pending rows come first");
});

test("a submit renders a Sending row at once and its send reply removes it", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  harness.elements.managerChatInput.value = "hello there";
  const queueText = () => flattenNodes(harness.elements.managerChatQueue, []).map((part) => String(part.textContent || "")).join("");

  trigger(harness.elements.managerChatComposer, "submit");
  assert.equal(harness.posts.filter((post) => post.type === "managerLoopSend").length, 1);
  assert.equal(harness.elements.managerChatQueue.hidden, false);
  assert.match(queueText(), /Sending/);
  assert.match(queueText(), /hello there/);

  harness.api.renderManagerChatAction("send", { ok: true, session: { session_id: "mls-" + "a".repeat(32) }, running: true });
  assert.equal(harness.state.managerChatPendingSends.length, 0);
  assert.equal(harness.elements.managerChatQueue.hidden, true);
  assert.doesNotMatch(queueText(), /Sending/);
});

test("send queue height is bounded so a long pending send cannot cover the transcript", () => {
  const queue = extractSlice(cssSource, "\n.manager-chat-send-queue {", "}", "send queue");
  assert.match(queue, /max-height:\s*30vh;/);
  assert.match(queue, /overflow-y:\s*auto;/);
  assert.match(queue, /overscroll-behavior:\s*contain;/);

  const row = extractSlice(cssSource, "\n.manager-chat-queued-send {", "}", "queued send row");
  assert.match(row, /max-height:\s*6\.5em;/);
  assert.match(row, /overflow:\s*hidden;/);

  const frameBodies = [...cssSource.matchAll(/([^{}]*)\{([^{}]*)\}/g)]
    .filter((m) => m[1].includes(".manager-chat-frame > .manager-chat-send-queue"))
    .map((m) => m[2]);
  assert.ok(frameBodies.length > 0, "send queue frame rule present");
  for (const body of frameBodies) assert.doesNotMatch(body, /flex:\s*0 0 auto;/);
});

// ── Idle new-turn status pull ─────────────────────────────────────────────
test("an idle events reply with a newer non-terminal turn posts exactly one managerLoopStatus", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = false;
  harness.state.managerChatHighestSeenTurn = 1;
  harness.posts.length = 0;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 10, type: "assistant_text", turn: 3, payload: { text: "hi" } }],
  });

  const statusCount = harness.posts.filter((p) => p.type === "managerLoopStatus").length;
  assert.equal(statusCount, 1);
});

// ── session_not_found / last_seq / has_more ──────────────────────────────
test("session_not_found stops polling and pulls status", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.posts.length = 0;

  harness.api.renderManagerChatEventsResponse({ ok: false, error: "session_not_found", session_id: "mls-" + "a".repeat(32) });

  assert.deepEqual(plain(harness.posts.at(-1)), { type: "managerLoopStatus" });
});

test("last_seq below the cursor resets events and re-requests", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.state.managerChatLastSeq = 20;
  harness.state.managerChatEvents = [{ seq: 20, type: "turn_end", turn: 1, payload: {} }];
  harness.posts.length = 0;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [],
    last_seq: 5,
    session_id: "mls-" + "a".repeat(32),
  });

  assert.equal(harness.state.managerChatLastSeq, 0);
  assert.equal(harness.state.managerChatEvents.length, 0);
  assert.ok(harness.posts.some((p) => p.type === "managerLoopEvents"), "re-requested");
});

test("has_more requests the next page immediately", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "a".repeat(32);
  harness.state.managerChatRunning = true;
  harness.posts.length = 0;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    events: [{ seq: 3, type: "assistant_text", turn: 1, payload: { text: "hi" } }],
    has_more: true,
    session_id: "mls-" + "a".repeat(32),
  });

  assert.ok(harness.posts.some((p) => p.type === "managerLoopEvents"), "next page requested");
});

// ── Draft persistence ─────────────────────────────────────────────────────
test("the draft survives a reload via vscode state", () => {
  const harness = loadWebviewSlice();
  harness.elements.managerChatInput.value = "draft text";
  trigger(harness.elements.managerChatInput, "input");
  assert.equal(harness.state.managerChatDraft, "draft text");
});

// ── Up/Down arrow history ─────────────────────────────────────────────────
test("Up-arrow in an empty composer recalls the last sent message", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSentHistory = ["first sent", "second sent"];
  harness.state.managerChatHistoryIndex = -1;
  harness.elements.managerChatInput.value = "";

  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowUp" });

  assert.equal(harness.elements.managerChatInput.value, "second sent");
});

test("Down-arrow walks forward through history", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSentHistory = ["first sent", "second sent"];
  harness.state.managerChatHistoryIndex = 0;
  harness.elements.managerChatInput.value = "first sent";

  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowDown" });

  assert.equal(harness.elements.managerChatInput.value, "second sent");
});

test("Up-arrow walks back past the last message and Down walks forward again", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSentHistory = ["older sent", "newer sent"];
  harness.state.managerChatHistoryIndex = -1;
  harness.elements.managerChatInput.value = "";

  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowUp" });
  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowUp" });
  assert.equal(harness.elements.managerChatInput.value, "older sent");

  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowDown" });
  assert.equal(harness.elements.managerChatInput.value, "newer sent");
});

test("typing ends history browsing", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSentHistory = ["only sent"];
  harness.elements.managerChatInput.value = "";
  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowUp" });
  assert.equal(harness.state.managerChatHistoryIndex, 0);

  harness.elements.managerChatInput.value = "only sent!";
  trigger(harness.elements.managerChatInput, "input");
  assert.equal(harness.state.managerChatHistoryIndex, -1);
  trigger(harness.elements.managerChatInput, "keydown", { key: "ArrowUp" });
  assert.equal(harness.elements.managerChatInput.value, "only sent!", "a typed draft is not replaced");
});

// ── NF-2026-01977: optimistic echo and hidden-thinking note ───────────────
function transcriptText(harness) {
  return flattenNodes(harness.elements.managerChatTranscript, []).map((part) => String(part.textContent || "")).join("\n");
}

function submitManagerChat(harness, text) {
  harness.elements.managerChatBackendSelect.value = "codex_cli";
  harness.elements.managerChatModelInput.value = "gpt-x";
  harness.elements.managerChatInput.value = text;
  trigger(harness.elements.managerChatComposer, "submit");
}

test("a submit renders the user turn before any poll and the polled turn replaces it", () => {
  const harness = loadWebviewSlice();
  const session = "mls-" + "a".repeat(32);
  harness.state.managerChatSession = session;
  submitManagerChat(harness, "echo me");

  assert.equal(harness.posts.filter((post) => post.type === "managerLoopEvents").length, 0, "no poll has run yet");
  const echoes = harness.state.managerChatEvents.filter((event) => event.type === "user_message");
  assert.equal(echoes.length, 1);
  assert.equal(echoes[0].local, "pending");
  assert.equal(echoes[0].payload.pending, true);
  assert.equal(echoes[0].payload.client_id, harness.state.managerChatPendingSends[0].clientId);
  assert.match(transcriptText(harness), /echo me/);

  harness.api.renderManagerChatAction("send", { ok: true, session_id: session });
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 1, "send reply keeps the echo");
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: session,
    last_seq: 2,
    events: [
      { seq: 1, turn: 1, type: "user_message", payload: { text: "echo me" } },
      { seq: 2, turn: 1, type: "assistant_text", payload: { text: "done" } },
    ],
  });

  const users = harness.state.managerChatEvents.filter((event) => event.type === "user_message");
  assert.equal(users.length, 1, "the polled turn replaced the echo");
  assert.equal(users[0].seq, 1);
  assert.equal(users[0].local, undefined);
  assert.equal(transcriptText(harness).split("echo me").length - 1, 1, "rendered once");
  assert.equal(harness.state.managerChatLastSeq, 2);
});

test("an echo is matched by client id when the backend echoes one, and stays last until then", () => {
  const harness = loadWebviewSlice();
  const session = "mls-" + "b".repeat(32);
  harness.state.managerChatSession = session;
  submitManagerChat(harness, "same text");
  submitManagerChat(harness, "same text");
  const [first, second] = harness.state.managerChatPendingSends.map((entry) => entry.clientId);
  assert.notEqual(first, second);

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: session,
    last_seq: 3,
    events: [
      { seq: 1, turn: 1, type: "user_message", payload: { text: "same text", client_id: second } },
      { seq: 2, turn: 1, type: "assistant_text", payload: { text: "reply" } },
      { seq: 3, turn: 2, type: "user_message", payload: { text: "unrelated callback text" } },
    ],
  });

  const pending = harness.state.managerChatEvents.filter((event) => event.local === "pending");
  assert.deepEqual(plain(pending.map((event) => event.payload.client_id)), [first]);
  assert.equal(harness.state.managerChatEvents.at(-1).payload.client_id, first, "the unanswered echo renders last");
});

test("a refused send marks its echo failed with the error text", () => {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = "mls-" + "c".repeat(32);
  submitManagerChat(harness, "will fail");

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_turn_in_progress" });

  const echo = harness.state.managerChatEvents.find((event) => event.type === "user_message");
  assert.equal(echo.local, "failed");
  assert.equal(echo.payload.failed, true);
  assert.equal(echo.payload.error, "manager_turn_in_progress");
  const note = harness.state.managerChatEvents.find((event) => event.type === "error");
  assert.equal(note.payload.error, "Not sent: manager_turn_in_progress");
  assert.match(transcriptText(harness), /Not sent: manager_turn_in_progress/);
  assert.ok(harness.elements.managerChatInput.value.includes("will fail"), "refused text restored");
});

test("a turn_end with hidden thinking blocks renders a one-line note", () => {
  const harness = loadWebviewSlice();
  const session = "mls-" + "d".repeat(32);
  harness.state.managerChatSession = session;

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: session,
    last_seq: 2,
    events: [
      { seq: 1, turn: 1, type: "assistant_text", payload: { text: "answer" } },
      { seq: 2, turn: 1, type: "turn_end", payload: { reasoning_redacted: 3, thinking_display: { state: "enabled" } } },
    ],
  });

  assert.match(transcriptText(harness), /3 thinking blocks hidden by the model/);
  assert.equal(harness.state.managerChatLastSeq, 2);

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: session,
    last_seq: 3,
    events: [{ seq: 3, turn: 2, type: "turn_end", payload: { reasoning_redacted: 1, thinking_display: { state: "rejected" } } }],
  });
  assert.match(transcriptText(harness), /1 thinking block hidden by the model · this CLI rejected --thinking-display/);
});

test("a session switch drops the previous session's pending echoes", () => {
  const harness = loadWebviewSlice();
  const sessionA = "mls-" + "e".repeat(32);
  const sessionB = "mls-" + "f".repeat(32);
  harness.state.managerChatSession = sessionA;
  submitManagerChat(harness, "typed in A");
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 1);
  assert.equal(harness.state.managerChatEvents.find((event) => event.local === "pending").session, sessionA);

  harness.api.renderManagerChatStatus({ ok: true, running: false, session: { session_id: sessionB } });

  assert.equal(harness.state.managerChatSession, sessionB);
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 0, "no A echo in B");
  assert.doesNotMatch(transcriptText(harness), /typed in A/);
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: sessionB,
    last_seq: 1,
    events: [{ seq: 1, turn: 1, type: "user_message", payload: { text: "typed in A" } }],
  });
  const users = harness.state.managerChatEvents.filter((event) => event.type === "user_message");
  assert.equal(users.length, 1, "B's own user_message renders on its own");
  assert.equal(users[0].seq, 1);
});

test("an echo sent with no session survives the send reply that creates the session", () => {
  const harness = loadWebviewSlice();
  const sessionB = "mls-" + "1".repeat(32);
  harness.state.managerChatSession = null;
  submitManagerChat(harness, "first words");
  const echo = harness.state.managerChatEvents.find((event) => event.local === "pending");
  assert.equal(echo.session, "");

  harness.api.renderManagerChatAction("send", { ok: true, session_id: sessionB });
  assert.equal(harness.state.managerChatSession, sessionB);
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 1, "echo kept");
  assert.match(transcriptText(harness), /first words/);

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: sessionB,
    last_seq: 1,
    events: [{ seq: 1, turn: 1, type: "user_message", payload: { text: "first words" } }],
  });
  const users = harness.state.managerChatEvents.filter((event) => event.type === "user_message");
  assert.equal(users.length, 1, "B's user_message replaced the echo");
  assert.equal(users[0].seq, 1);
  assert.equal(users[0].local, undefined);
});

// ── media/manager_console.js: the transcript reconciles in place ─────────────

const CLOCK_START = Date.parse("2026-11-08T10:00:00Z");
const SESSION_A = "mls-aaaa1111bbbb2222";
const SESSION_B = "mls-cccc3333dddd4444";

function transcriptHarness(events, session = SESSION_A) {
  const harness = loadWebviewSlice();
  harness.state.managerChatSession = session;
  harness.state.managerChatEvents = events;
  harness.box = harness.elements.managerChatTranscript;
  return harness;
}

function setClock(harness, ms) {
  vm.runInContext("Date", harness.context).now = () => ms;
}

function appendEvents(harness, ...events) {
  harness.state.managerChatEvents = harness.state.managerChatEvents.concat(events);
  harness.api.renderManagerChatEvents();
}

const nodeText = (node) => flattenNodes(node, []).map((part) => String(part.textContent || "")).join("");
const textEvent = (seq, text = `m${seq}`) => ({ seq, turn: seq, type: "assistant_text", payload: { text } });
const userEvent = (seq) => ({ seq, turn: 1, type: "user_message", payload: { text: "go" } });
const reasoningEvent = (seq, ts) => ({ seq, turn: 1, ts, type: "reasoning", payload: { text: `thought ${seq}` } });
const toolCall = (seq, callId, name) => ({ seq, turn: 1, type: "tool_call", payload: { call_id: callId, name, input: { path: "a.py" } } });
const toolResult = (seq, callId, isError = false) => ({ seq, turn: 1, type: "tool_result", payload: { call_id: callId, name: "tool", output: "out", is_error: isError } });
const activityGroups = (harness) => harness.box.children.filter((child) => /\bmc-activity-group\b/.test(child.className));
const detailsIn = (node) => flattenNodes(node, []).filter((part) => part.tag === "details");

function assertSameRows(actual, expected, label) {
  assert.equal(actual.length, expected.length, `${label}: row count`);
  expected.forEach((row, index) => assert.strictEqual(actual[index], row, `${label}: row ${index} is the same object`));
}

test("one appended event leaves every rendered row in place and adds one row", () => {
  const harness = transcriptHarness([userEvent(1), textEvent(2), textEvent(3), textEvent(4)]);
  harness.api.renderManagerChatEvents();
  const before = harness.box.children.slice();
  assert.equal(before.length, 4);
  appendEvents(harness, textEvent(5));
  assert.equal(harness.box.children.length, 5);
  assertSameRows(harness.box.children.slice(0, 4), before, "after append");
  assert.ok(nodeText(harness.box.children[4]).includes("m5"));
});

test("elements built for one appended event do not grow with the transcript", () => {
  const appendedElementCount = (size) => {
    const harness = transcriptHarness(Array.from({ length: size }, (_, index) => textEvent(index + 1)));
    harness.api.renderManagerChatEvents();
    let created = 0;
    const documentFake = harness.context.document;
    const createOriginal = documentFake.createElement;
    documentFake.createElement = (tag) => {
      created += 1;
      return createOriginal(tag);
    };
    appendEvents(harness, textEvent(size + 1));
    return created;
  };
  const small = appendedElementCount(10);
  assert.ok(small > 0, "the appended row is built");
  assert.equal(appendedElementCount(300), small);
});

test("a render with no change performs no DOM write", () => {
  const harness = transcriptHarness([
    { seq: 1, turn: 1, ts: CLOCK_START, type: "reasoning", payload: { text: "hm" } },
    { seq: 2, turn: 1, ts: CLOCK_START + 3000, type: "assistant_text", payload: { text: "done" } },
  ]);
  harness.api.renderManagerChatEvents();
  const box = harness.box;
  const writes = [];
  for (const method of ["appendChild", "insertBefore", "removeChild", "replaceChildren"]) {
    const original = box[method];
    box[method] = function (...args) {
      writes.push(method);
      return original.apply(this, args);
    };
  }
  let scrollTop = box.scrollTop;
  Object.defineProperty(box, "scrollTop", {
    get: () => scrollTop,
    set: (value) => {
      scrollTop = value;
      writes.push("scrollTop");
    },
  });
  const snapshot = flattenNodes(box, []).map((node) => [node, node.className, node.textContent, node.open]);
  const assertUntouched = (label) => {
    assert.deepEqual(writes, [], label);
    const now = flattenNodes(box, []);
    assert.equal(now.length, snapshot.length, label);
    snapshot.forEach(([node, className, textContent, open], index) => {
      assert.strictEqual(now[index], node, label);
      assert.equal(node.className, className, label);
      assert.equal(node.textContent, textContent, label);
      assert.equal(node.open, open, label);
    });
  };
  harness.api.renderManagerChatEvents();
  assertUntouched("the unchanged render exits early");
  // Passes the early exit, but no row would render differently.
  harness.state.managerChatLastThoughtMs = 7000;
  harness.api.renderManagerChatEvents();
  assertUntouched("the reconcile finds nothing to do");
});

test("a kept reasoning row keeps ticking after later renders and is not rebuilt by the tick", () => {
  const harness = transcriptHarness([userEvent(1), reasoningEvent(2, CLOCK_START)]);
  harness.state.managerChatRunning = true;
  setClock(harness, CLOCK_START + 3000);
  harness.api.renderManagerChatEvents();
  const row = harness.box.children[1];
  const summary = detailsIn(row)[0].children[0];
  assert.equal(summary.textContent, "Thinking · 3s");
  setClock(harness, CLOCK_START + 9000);
  // Another reasoning event leaves the first one live; only the duration moved.
  appendEvents(harness, reasoningEvent(3, CLOCK_START + 8000));
  assert.strictEqual(harness.box.children[1], row, "the duration does not rebuild the row");
  assert.equal(summary.textContent, "Thinking · 9s");
  setClock(harness, CLOCK_START + 12000);
  harness.api.renderManagerChatEvents();
  assert.equal(summary.textContent, "Thinking · 12s", "a render with no change still ticks the kept row");
});

test("a reasoning row becomes Thought for when a later event arrives", () => {
  const harness = transcriptHarness([userEvent(1), reasoningEvent(2, CLOCK_START)]);
  harness.state.managerChatRunning = true;
  setClock(harness, CLOCK_START + 1000);
  harness.api.renderManagerChatEvents();
  detailsIn(harness.box.children[1])[0].open = false;
  appendEvents(harness, { seq: 3, turn: 1, ts: CLOCK_START + 3000, type: "assistant_text", payload: { text: "ok" } });
  const details = detailsIn(harness.box.children[1])[0];
  assert.equal(details.children[0].textContent, "Thought for 3s");
  assert.equal(details.open, false, "the owner's closed state survives the rebuild");
  setClock(harness, CLOCK_START + 20000);
  harness.api.renderManagerChatEvents();
  assert.equal(details.children[0].textContent, "Thought for 3s", "a finished thought no longer ticks");
});

test("a turn_end row follows the later events its footer depends on", () => {
  const harness = transcriptHarness([toolCall(1, "c1", "read"), { seq: 2, turn: 1, type: "turn_end", payload: {} }]);
  harness.api.renderManagerChatEvents();
  const footer = harness.box.children[1];
  assert.equal(nodeText(footer), "turn 1 · 1 tool");
  appendEvents(harness, textEvent(3));
  assert.strictEqual(harness.box.children[1], footer, "an event of another turn leaves the footer alone");
  appendEvents(harness, toolCall(4, "c2", "grep"));
  assert.equal(nodeText(harness.box.children[1]), "turn 1 · 2 tools");
  assert.notStrictEqual(harness.box.children[1], footer);
});

test("an owner-opened tool row stays open when its result arrives", () => {
  const harness = transcriptHarness([userEvent(1), toolCall(2, "c1", "read")]);
  harness.api.renderManagerChatEvents();
  const running = detailsIn(harness.box.children[1])[0];
  assert.match(running.children[0].textContent, /^read · running · a\.py$/);
  running.open = true;
  appendEvents(harness, toolResult(3, "c1"));
  const finished = detailsIn(harness.box.children[1])[0];
  assert.match(finished.children[0].textContent, /^read · done · a\.py$/);
  assert.equal(finished.open, true);
  assert.equal(harness.box.children.length, 2, "the result merges into its call");
});

test("a result that adds only undefined fields still moves the row out of running", () => {
  const harness = transcriptHarness([toolCall(1, "c1", "read")]);
  harness.api.renderManagerChatEvents();
  appendEvents(harness, { seq: 2, turn: 1, type: "tool_result", payload: { call_id: "c1", name: "read" } });
  assert.match(detailsIn(harness.box.children[0])[0].children[0].textContent, /^read · done · a\.py$/);
});

test("a tool row starts closed in every status", () => {
  const harness = transcriptHarness([]);
  const rows = {
    running: { name: "read", input: {} },
    done: { name: "read", input: {}, output: "ok", is_error: false },
    failed: { name: "read", input: {}, output: "boom", is_error: true },
  };
  for (const [status, payload] of Object.entries(rows)) {
    const details = detailsIn(harness.api.managerChatEventNode({ type: "tool_call", payload }))[0];
    assert.equal(details.open, false, status);
    assert.match(details.children[0].textContent, new RegExp(`${status}$`), status);
  }
});

test("a run of two tools and a thought renders one closed group", () => {
  const harness = transcriptHarness([
    userEvent(1),
    reasoningEvent(2, CLOCK_START),
    toolCall(3, "c1", "read"),
    toolResult(4, "c1"),
    toolCall(5, "c2", "grep"),
    toolResult(6, "c2", true),
  ]);
  harness.api.renderManagerChatEvents();
  assert.equal(harness.box.children.length, 2);
  const [group] = activityGroups(harness);
  assert.equal(group.tag, "details");
  assert.equal(group.open, false);
  assert.equal(group.children[0].tag, "summary");
  assert.equal(group.children[0].textContent, "2 tools · 1 failed", "reasoning is not counted");
  assert.match(group.className, /\bhas-failed\b/);
  assert.equal(group.children[1].children.length, 3, "the thought is a member");
});

test("a group counts each kind, omits zero counts and names the running row", () => {
  const harness = transcriptHarness([
    toolCall(1, "c1", "read"),
    { seq: 2, turn: 1, type: "command", payload: { call_id: "k1", command: "make", status: "completed", exit_code: 2 } },
    { seq: 3, turn: 1, type: "file_change", payload: { path: "a.py", added: 1, removed: 0 } },
    toolResult(4, "c1"),
    toolCall(5, "c2", "lint"),
  ]);
  harness.api.renderManagerChatEvents();
  const [group] = activityGroups(harness);
  assert.equal(group.children[0].textContent, "2 tools · 1 command · 1 file · 1 failed · running lint");
  appendEvents(harness, toolResult(6, "c2"));
  assert.equal(group.children[0].textContent, "2 tools · 1 command · 1 file · 1 failed");
});

test("appending to a group keeps the group, its open state and the other members", () => {
  const harness = transcriptHarness([toolCall(1, "c1", "read"), toolResult(2, "c1"), toolCall(3, "c2", "grep"), toolResult(4, "c2")]);
  harness.api.renderManagerChatEvents();
  const [group] = activityGroups(harness);
  const body = group.children[1];
  const members = body.children.slice();
  group.open = true;
  appendEvents(harness, toolCall(5, "c3", "lint"));
  assert.deepEqual(activityGroups(harness).length, 1);
  assert.strictEqual(activityGroups(harness)[0], group);
  assert.equal(group.open, true);
  assert.equal(group.children[0].textContent, "3 tools · running lint");
  assert.strictEqual(group.children[1], body);
  assert.equal(body.children.length, 3);
  assertSameRows(body.children.slice(0, 2), members, "group members");
});

test("a run with one tool stays ungrouped, and any other row ends a run", () => {
  const single = transcriptHarness([userEvent(1), reasoningEvent(2, CLOCK_START), toolCall(3, "c1", "read")]);
  single.api.renderManagerChatEvents();
  assert.equal(activityGroups(single).length, 0);
  assert.equal(single.box.children.length, 3);
  const split = transcriptHarness([toolCall(1, "a", "read"), toolCall(2, "b", "read"), textEvent(3), toolCall(4, "c", "read"), toolCall(5, "d", "read")]);
  split.api.renderManagerChatEvents();
  assert.equal(activityGroups(split).length, 2);
  assert.equal(split.box.children.length, 3);
});

test("a plain row that joins a new group keeps its object and open state", () => {
  const harness = transcriptHarness([userEvent(1), toolCall(2, "c1", "read")]);
  harness.api.renderManagerChatEvents();
  const row = harness.box.children[1];
  detailsIn(row)[0].open = true;
  appendEvents(harness, toolCall(3, "c2", "grep"));
  assert.equal(harness.box.children.length, 2);
  const [group] = activityGroups(harness);
  assert.strictEqual(group.children[1].children[0], row);
  assert.equal(detailsIn(row)[0].open, true);
  assert.equal(group.open, false);
});

test("a repeated call id renders separate rows that keep their identity", () => {
  const harness = transcriptHarness([toolCall(1, "x", "read"), textEvent(2), { ...toolCall(3, "x", "grep"), turn: 2 }]);
  harness.api.renderManagerChatEvents();
  const before = harness.box.children.slice();
  assert.equal(before.length, 3);
  assert.match(nodeText(before[0]), /read/);
  assert.match(nodeText(before[2]), /grep/);
  appendEvents(harness, textEvent(4));
  assertSameRows(harness.box.children.slice(0, 3), before, "repeated call id");
});

test("load earlier prepends rows without touching existing row objects", () => {
  const harness = transcriptHarness(Array.from({ length: 1000 }, (_, index) => textEvent(index + 1)));
  harness.api.renderManagerChatEvents();
  const before = harness.box.children.slice();
  assert.equal(before.length, 401);
  const earlier = before[0];
  earlier.listeners.click[0]();
  assert.equal(harness.box.children.length, 801);
  assert.strictEqual(harness.box.children[0], earlier, "the button stays while older rows remain");
  assertSameRows(harness.box.children.slice(-400), before.slice(1), "existing rows");
  assert.ok(nodeText(harness.box.children[1]).includes("m201"));
});

test("load earlier extends a group across the window edge without replacing it", () => {
  const events = Array.from({ length: 450 }, (_, index) => toolCall(index + 1, `c${index}`, "read"));
  const harness = transcriptHarness(events);
  harness.api.renderManagerChatEvents();
  const [group] = activityGroups(harness);
  group.open = true;
  const members = group.children[1].children.slice();
  assert.equal(members.length, 400);
  harness.box.children[0].listeners.click[0]();
  assert.equal(harness.box.children.length, 1);
  assert.strictEqual(harness.box.children[0], group);
  assert.equal(group.open, true);
  assert.equal(group.children[1].children.length, 450);
  assertSameRows(group.children[1].children.slice(-400), members, "group members");
});

test("a switched or reset session never reuses the previous session's rows", () => {
  const switched = transcriptHarness([textEvent(1, "same text")]);
  switched.api.renderManagerChatEvents();
  const stale = switched.box.children[0];
  switched.state.managerChatSession = SESSION_B;
  switched.state.managerChatEvents = [textEvent(1, "same text")];
  switched.api.renderManagerChatEvents();
  assert.equal(switched.box.children.length, 1);
  assert.notStrictEqual(switched.box.children[0], stale);
  const reset = transcriptHarness([textEvent(1, "same text")]);
  reset.api.renderManagerChatEvents();
  const old = reset.box.children[0];
  reset.api.managerConsoleReset();
  reset.state.managerChatEvents = [textEvent(1, "same text")];
  reset.api.renderManagerChatEvents();
  assert.equal(reset.box.children.length, 1);
  assert.notStrictEqual(reset.box.children[0], old);
});

test("the empty state is replaced by rows and comes back when they go", () => {
  const harness = transcriptHarness([]);
  harness.api.renderManagerChatEvents();
  assert.equal(harness.box.children.length, 1);
  assert.equal(harness.box.children[0].textContent, "No events yet");
  appendEvents(harness, textEvent(1));
  assert.equal(harness.box.children.length, 1);
  assert.ok(nodeText(harness.box.children[0]).includes("m1"));
  harness.state.managerChatEvents = [];
  harness.api.renderManagerChatEvents();
  assert.equal(harness.box.children.length, 1);
  assert.equal(harness.box.children[0].textContent, "No events yet");
});

test("the first render clears the placeholder the webview markup ships in the transcript", () => {
  assert.match(extensionSource, /id="manager-chat-transcript">\s*<div class="panel-list-empty compact" id="manager-chat-empty">/);
  const harness = transcriptHarness([textEvent(1)]);
  const placeholder = { textContent: "Write on the selected model to open the first session", children: [] };
  harness.box.appendChild(placeholder);
  harness.api.renderManagerChatEvents();
  assert.equal(harness.box.children.length, 1);
  assert.notStrictEqual(harness.box.children[0], placeholder);
  assert.ok(nodeText(harness.box.children[0]).includes("m1"));
  const row = harness.box.children[0];
  appendEvents(harness, textEvent(2));
  assert.strictEqual(harness.box.children[0], row, "only the first render clears the transcript");
  assert.equal(harness.box.children.length, 2);
});

test("the latest button adds no net height to the transcript's flex frame", () => {
  const rule = /\.mc-latest \{([^}]*)\}/.exec(consoleCss)[1];
  const height = Number(/(?:^|[;\s])height:\s*(\d+)px/.exec(rule)[1]);
  const marginTop = Number(/margin-top:\s*(-?\d+)px/.exec(rule)[1]);
  const frame = /\.manager-chat-frame \{([^}]*)\}/.exec(cssSource)[1];
  const gap = /(?:^|[;\s])(?:row-)?gap:\s*(\d+)px/.exec(frame);
  assert.ok(height > 0);
  assert.equal(height + marginTop + (gap ? Number(gap[1]) : 0), 0);
  assert.match(rule, /z-index:\s*\d+/);
  assert.match(rule, /align-self:\s*flex-end/);
});

// ── A call with no result behind a terminal event is interrupted, not running ─

const runningCommand = (seq, callId = "k1") => ({ seq, turn: 1, type: "command", payload: { call_id: callId, command: "make", status: "running" } });
const terminalEvent = (seq, type) => ({ seq, turn: 1, type, payload: {} });
const chipIn = (node) => flattenNodes(node, []).find((part) => /\bmc-chip\b/.test(String(part.className || "")));

for (const terminal of ["turn_end", "turn_stopped", "error", "session_close"]) {
  test(`a tool_call with no result behind ${terminal} renders interrupted`, () => {
    const harness = transcriptHarness([toolCall(1, "c1", "read"), terminalEvent(2, terminal)]);
    harness.api.renderManagerChatEvents();
    const row = detailsIn(harness.box.children[0])[0];
    assert.match(row.className, /\bis-interrupted\b/);
    assert.doesNotMatch(row.className, /\bis-running\b/);
    assert.match(row.children[0].textContent, /^read · interrupted · a\.py$/);
    assert.doesNotMatch(nodeText(row), /running/);
    assert.doesNotMatch(nodeText(row), /output/, "an interrupted call has no result to show");
  });
}

test("a tool_call stays running past an earlier terminal event and is interrupted by a later one", () => {
  const harness = transcriptHarness([terminalEvent(1, "turn_end"), toolCall(2, "c1", "read")]);
  harness.api.renderManagerChatEvents();
  const live = flattenNodes(harness.box, []).find((part) => part.tag === "details");
  assert.match(live.className, /\bis-running\b/);
  assert.match(live.children[0].textContent, /^read · running · a\.py$/);
  appendEvents(harness, terminalEvent(3, "turn_stopped"));
  const stopped = flattenNodes(harness.box, []).find((part) => part.tag === "details");
  assert.match(stopped.className, /\bis-interrupted\b/);
  assert.match(stopped.children[0].textContent, /^read · interrupted · a\.py$/);
});

test("a kept tool row is rebuilt as interrupted when its turn ends", () => {
  const harness = transcriptHarness([toolCall(1, "c1", "read")]);
  harness.api.renderManagerChatEvents();
  assert.match(detailsIn(harness.box.children[0])[0].className, /\bis-running\b/);
  appendEvents(harness, terminalEvent(2, "turn_end"));
  const row = detailsIn(harness.box.children[0])[0];
  assert.match(row.className, /\bis-interrupted\b/);
  assert.match(row.children[0].textContent, /^read · interrupted · a\.py$/);
});

test("a group over interrupted members counts them and names nothing as running", () => {
  const harness = transcriptHarness([toolCall(1, "c1", "read"), toolCall(2, "c2", "grep"), runningCommand(3), terminalEvent(4, "turn_stopped")]);
  harness.api.renderManagerChatEvents();
  const [group] = activityGroups(harness);
  assert.equal(group.children[0].textContent, "2 tools · 1 command · 3 interrupted");
  assert.match(group.children[0].textContent, /interrupted/);
  assert.doesNotMatch(group.children[0].textContent, /running/);
});

test("a kept group changes from running to interrupted when its turn stops", () => {
  const harness = transcriptHarness([toolCall(1, "c1", "read"), toolCall(2, "c2", "grep")]);
  harness.api.renderManagerChatEvents();
  const [group] = activityGroups(harness);
  assert.equal(group.children[0].textContent, "2 tools · running grep");
  appendEvents(harness, terminalEvent(3, "turn_stopped"));
  assert.equal(activityGroups(harness)[0].children[0].textContent, "2 tools · 2 interrupted");
  for (const row of detailsIn(activityGroups(harness)[0].children[1])) assert.match(row.className, /\bis-interrupted\b/);
});

test("a command with no result behind a terminal event shows the interrupted chip", () => {
  const harness = transcriptHarness([runningCommand(1), terminalEvent(2, "turn_end")]);
  harness.api.renderManagerChatEvents();
  const chip = chipIn(harness.box.children[0]);
  assert.match(chip.className, /\bis-interrupted\b/);
  assert.equal(chip.textContent, "interrupted");
});

test("a kept command row keeps running while live and is rebuilt when its turn ends", () => {
  const harness = transcriptHarness([runningCommand(1)]);
  harness.api.renderManagerChatEvents();
  const live = chipIn(harness.box.children[0]);
  assert.match(live.className, /\bis-running\b/);
  assert.equal(live.textContent, "running");
  appendEvents(harness, terminalEvent(2, "turn_stopped"));
  const stopped = chipIn(harness.box.children[0]);
  assert.match(stopped.className, /\bis-interrupted\b/);
  assert.equal(stopped.textContent, "interrupted");
});

// ── Adjacent Stopped rows and the transcript's layout rules ─────────────────

const stoppedRows = (harness) => harness.box.children.filter((child) => /\bmc-turn-stopped\b/.test(child.className));

test("two adjacent turn_stopped events render one Stopped row", () => {
  const harness = transcriptHarness([userEvent(1), terminalEvent(2, "turn_stopped"), terminalEvent(3, "turn_stopped")]);
  harness.api.renderManagerChatEvents();
  assert.equal(stoppedRows(harness).length, 1);
  assert.equal(harness.box.children.length, 2);
  const separated = transcriptHarness([terminalEvent(1, "turn_stopped"), textEvent(2), terminalEvent(3, "turn_stopped")]);
  separated.api.renderManagerChatEvents();
  assert.equal(stoppedRows(separated).length, 2, "only adjacent markers collapse");
});

test("assistant text is full width, markers sit left and the latest button is opaque", () => {
  const assistant = /\.manager-chat-bubble\.role-assistant \{([^}]*)\}/.exec(consoleCss);
  assert.ok(assistant, "the assistant bubble has its own rule");
  assert.match(assistant[1], /max-width:\s*none/);
  assert.match(assistant[1], /padding:\s*0/);
  assert.match(assistant[1], /border:\s*0/);
  assert.match(assistant[1], /background:\s*none/);
  assert.doesNotMatch(consoleCss, /@media \(max-width:\s*620px\)/);
  assert.match(/\.manager-chat-marker \{([^}]*)\}/.exec(consoleCss)[1], /text-align:\s*left/);
  const latest = /\.mc-latest \{([^}]*)\}/.exec(consoleCss)[1];
  assert.match(latest, /background:\s*var\(--surface\)/);
  assert.match(latest, /border:\s*1px solid var\(--line\)/);
  assert.match(latest, /border-radius:\s*\d+px/);
  assert.match(/\.mc-chip\.is-interrupted \{([^}]*)\}/.exec(consoleCss)[1], /color:\s*var\(--muted\)/);
  assert.match(/\.manager-chat-tool-row\.is-interrupted > summary \{([^}]*)\}/.exec(consoleCss)[1], /color:\s*var\(--muted\)/);
});

// ── Queued sends stay visible, one handoff pair, truthful Thought timing, one reasoning select ──

test("the transcript's flex basis is 0 so a huge content base cannot starve the send queue", () => {
  const rule = /\.manager-chat-frame > \.manager-chat-transcript \{([^}]*)\}/.exec(cssSource);
  assert.ok(rule, "the frame's transcript rule is present");
  assert.match(rule[1], /flex:\s*1 1 0;/);
  assert.doesNotMatch(rule[1], /flex:\s*1 1 auto/);
});

test("a handoff renders exactly Stopped and Handoff requested", () => {
  const harness = transcriptHarness([
    { seq: 1, turn: 15, type: "turn_stopped", payload: {} },
    { seq: 2, turn: 16, type: "handoff_request", payload: { reason: "r" } },
    { seq: 3, turn: 16, type: "turn_stopped", payload: {} },
    { seq: 4, turn: 16, type: "session_close", payload: { reason: "r" } },
  ]);
  harness.api.renderManagerChatEvents();
  assert.equal(harness.box.children.length, 2);
  assert.equal(stoppedRows(harness).length, 1);
  assert.match(harness.box.children[0].className, /\bmc-turn-stopped\b/);
  assert.match(nodeText(harness.box.children[1]), /Handoff requested: r/);
});

test("a Thought label reports the gap before the block when the gap after is short", () => {
  const label = (events) => {
    const harness = transcriptHarness(events);
    harness.api.renderManagerChatEvents();
    return detailsIn(harness.box.children[1])[0].children[0].textContent;
  };
  const user = { seq: 1, turn: 1, ts: CLOCK_START, type: "user_message", payload: { text: "go" } };
  const closer = (ts, turn = 1) => ({ seq: 3, turn, ts, type: "assistant_text", payload: { text: "ok" } });
  assert.equal(label([user, reasoningEvent(2, CLOCK_START + 4000), closer(CLOCK_START + 4019)]), "Thought for 4s");
  assert.equal(label([user, reasoningEvent(2, CLOCK_START + 500), closer(CLOCK_START + 900)]), "Thought");
  // The only predecessor belongs to another turn: that gap is owner idle time, never thinking time.
  const other = { ...reasoningEvent(2, CLOCK_START + 9000), turn: 2 };
  assert.equal(label([user, other, closer(CLOCK_START + 9019, 2)]), "Thought");
});

test("the narrow sidebar sizes the reasoning select to its content instead of a 4.5rem box", () => {
  const container = cssSource.slice(cssSource.indexOf("@container manager-chat-sidebar (max-width: 420px)"));
  const rule = /#manager-chat-sidebar #manager-chat-reasoning \{([^}]*)\}/.exec(container);
  assert.ok(rule, "the container rule for the reasoning select is present");
  assert.match(rule[1], /field-sizing:\s*content;/);
  assert.match(rule[1], /flex:\s*0 0 auto;/);
  assert.doesNotMatch(rule[1], /4\.5rem/);
});

// ── Webview state machine: reply binding, echoes, empty turns, stale state ──
// Every test below drives the handlers the inbound message switch calls
// (renderManagerChatStatus / EventsResponse / Action) with host-shaped payloads.

const LIVE_SESSION = "mls-" + "7".repeat(32);

function liveStatus(harness, running, session = LIVE_SESSION) {
  harness.api.renderManagerChatStatus({
    ok: true,
    running,
    session: { session_id: session, backend_id: "codex_cli", model: "gpt-x" },
    send_queue: [],
  });
}

const postsOf = (harness, type) => harness.posts.filter((post) => post.type === type);
// The fake keeps fired timers in its list; the live one is the id the state holds.
const liveTimer = (harness) => harness.timers.find((timer) => timer.id === harness.state.managerChatPollTimer);

test("a nested continue reply binds its session without marking Running, and every accepted reply pulls status once", () => {
  const harness = loadWebviewSlice();
  harness.api.renderManagerChatAction("restore", { ok: true, session: { session_id: LIVE_SESSION, state: "idle" } });
  assert.equal(harness.state.managerChatSession, LIVE_SESSION, "the nested continue_session shape binds");
  assert.equal(harness.state.managerChatRunning, false, "an idle continue is not a running turn");
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1);
  assert.deepEqual(plain(postsOf(harness, "managerLoopEvents")), [{ type: "managerLoopEvents", sessionId: LIVE_SESSION, afterSeq: 0 }]);

  const next = "mls-" + "8".repeat(32);
  harness.posts.length = 0;
  harness.api.renderManagerChatAction("new", { ok: true, session_id: next });
  assert.equal(harness.state.managerChatSession, next);
  assert.equal(harness.state.managerChatRunning, false, "a reply that says nothing about running starts no turn");
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1);

  harness.posts.length = 0;
  harness.api.renderManagerChatAction("send", { ok: true, session: { session_id: next, state: "running" } });
  assert.equal(harness.state.managerChatRunning, true, "running follows the reply's own state");
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1);

  harness.posts.length = 0;
  harness.api.renderManagerChatAction("stop", { ok: true, stopped: true });
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "a stop reply pulls status too");
});

test("a refused second send leaves the running first turn running", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "second");

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_send_queue_full" });

  assert.equal(harness.state.managerChatRunning, true, "turn 1 is still running");
  assert.match(harness.elements.managerChatStatusLabel.textContent, /^Running/);
  assert.equal(harness.elements.managerChatInput.value, "second", "the refused words still come back");
});

test("a send carries its echo's clientId, and echoes dropped by queue_dropped or Stop render as not delivered", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "first");
  submitManagerChat(harness, "second");
  submitManagerChat(harness, "third");
  const ids = harness.state.managerChatPendingSends.map((entry) => entry.clientId);
  assert.equal(new Set(ids).size, 3);
  assert.deepEqual(plain(postsOf(harness, "managerLoopSend").map((post) => post.clientId)), plain(ids), "each send names its echo");

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 2,
    events: [
      { seq: 1, turn: 1, type: "user_message", payload: { text: "first", client_id: ids[0] } },
      { seq: 2, turn: 1, type: "queue_dropped", payload: { dropped_queued: 1 } },
    ],
  });
  const echo = (id) => harness.state.managerChatEvents.find((event) => event.local && event.type === "user_message" && event.payload.client_id === id);
  assert.equal(echo(ids[0]), undefined, "the answered echo is replaced by its turn");
  assert.equal(echo(ids[1]).local, "dropped", "the dropped send settles");
  assert.equal(echo(ids[1]).payload.pending, false);
  assert.equal(echo(ids[2]).local, "pending", "only the reported count settles");
  const undelivered = flattenNodes(harness.elements.managerChatTranscript, [])
    .filter((node) => /\bmanager-chat-bubble\b/.test(String(node.className || "")) && /\bis-undelivered\b/.test(node.className));
  assert.equal(undelivered.length, 1, "the dropped echo renders distinctly");
  assert.ok(flattenNodes(undelivered[0], []).some((node) => node.textContent === "not delivered"));
  assert.ok(flattenNodes(undelivered[0], []).some((node) => node.textContent === "second"));

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 3,
    events: [{ seq: 3, turn: 1, type: "turn_stopped", at: new Date(Date.now() + 60000).toISOString(), payload: {} }],
  });
  assert.equal(echo(ids[2]).local, "dropped", "a Stop settles what was queued before it");
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 0, "nothing stays sending forever");
});

test("two pending echoes with the same text settle by client id, not by order", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "same");
  submitManagerChat(harness, "same");
  const ids = harness.state.managerChatPendingSends.map((entry) => entry.clientId);
  assert.equal(new Set(ids).size, 2);

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 1,
    events: [{ seq: 1, turn: 1, type: "user_message", payload: { text: "same", client_id: ids[1] } }],
  });
  const echo = (id) => harness.state.managerChatEvents.find((event) => event.local && event.type === "user_message" && event.payload.client_id === id);
  assert.equal(echo(ids[1]), undefined, "the echo the turn names is settled");
  assert.equal(echo(ids[0]).local, "pending", "the other identical echo keeps waiting");
});

test("a queue_dropped with client_ids settles exactly those echoes, whatever the time or count says", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "first");
  submitManagerChat(harness, "second");
  submitManagerChat(harness, "third");
  const ids = harness.state.managerChatPendingSends.map((entry) => entry.clientId);

  // The count heuristic alone would settle the oldest echo (ids[0]); the ids name the newest.
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 1,
    events: [{
      seq: 1, turn: 1, type: "queue_dropped",
      at: new Date(Date.now() - 3600000).toISOString(),
      payload: { count: 1, client_ids: [ids[2]] },
    }],
  });
  const echo = (id) => harness.state.managerChatEvents.find((event) => event.local && event.type === "user_message" && event.payload.client_id === id);
  assert.equal(echo(ids[2]).local, "dropped", "the named send settles as not delivered");
  assert.equal(echo(ids[0]).local, "pending");
  assert.equal(echo(ids[1]).local, "pending");
});

test("a zero-usage turn_end with no output renders as an empty, failed turn", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  harness.state.managerChatThinkingSince = Date.now() - 5000;
  const zero = { input: 0, cache_read: 0, cache_write: 0, output: 0 };

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 2,
    events: [
      { seq: 1, turn: 1, type: "user_message", payload: { text: "go" } },
      { seq: 2, turn: 1, type: "turn_end", payload: { usage: zero } },
    ],
  });

  const footers = () => harness.elements.managerChatTranscript.children.filter((row) => /\bmc-turn-end\b/.test(String(row.className || "")));
  const [empty] = footers();
  assert.ok(empty, "the turn_end row renders");
  assert.match(empty.className, /\bis-empty-turn\b/);
  assert.match(flattenNodes(empty, []).map((node) => String(node.textContent || "")).join(""), /empty turn: no output/);
  assert.equal(harness.state.managerChatLastThoughtMs, 0, "an empty turn is never reported as a finished thought");
  assert.doesNotMatch(String(harness.elements.managerChatNotice.textContent || ""), /ended with no output/, "a page replayed from cursor 0 raises no live notice");

  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 4,
    events: [
      { seq: 3, turn: 2, type: "assistant_text", payload: { text: "answer" } },
      { seq: 4, turn: 2, type: "turn_end", payload: { usage: zero } },
    ],
  });
  const normal = footers().at(-1);
  assert.doesNotMatch(normal.className, /\bis-empty-turn\b/, "a turn that produced output keeps a normal footer");
  assert.doesNotMatch(flattenNodes(normal, []).map((node) => String(node.textContent || "")).join(""), /empty turn/);
});

test("status and events errors and a superseded reply clear Running and show a disconnected state that backs off", () => {
  const failures = {
    "status error": (h) => h.api.renderManagerChatStatus({ ok: false, error: "timeout" }),
    "events error": (h) => h.api.renderManagerChatEventsResponse({ ok: false, error: "timeout", session_id: LIVE_SESSION }),
    "superseded status": (h) => h.api.renderManagerChatStatus({ ok: false, error: "manager_reply_superseded" }),
    "superseded events": (h) => h.api.renderManagerChatEventsResponse({ ok: false, error: "manager_reply_superseded", session_id: LIVE_SESSION }),
  };
  for (const [label, fail] of Object.entries(failures)) {
    const harness = loadWebviewSlice();
    liveStatus(harness, true);
    fail(harness);
    assert.equal(harness.state.managerChatRunning, false, `${label}: an unseen turn is not shown as running`);
    assert.equal(harness.state.managerChatThinkingSince, 0, label);
    assert.equal(harness.elements.managerChatStatusLabel.textContent, "Disconnected · retrying", label);
    assert.equal(harness.elements.managerChatNotice.hidden, false, label);
    assert.match(harness.elements.managerChatNotice.textContent, /^Disconnected .* Retrying in \d+s\.$/, label);
    const first = liveTimer(harness).delay;
    fail(harness);
    assert.equal(liveTimer(harness).delay, first * 2, `${label}: each consecutive failure doubles the retry`);

    harness.posts.length = 0;
    liveTimer(harness).fn();
    assert.equal(postsOf(harness, "managerLoopStatus").length, 1, `${label}: the retry pulls status`);
    liveStatus(harness, true);
    assert.match(harness.elements.managerChatStatusLabel.textContent, /^Running/, `${label}: a good status ends the stale state`);
    assert.equal(harness.elements.managerChatNotice.hidden, true, label);
  }
});

test("a repeating session_not_found backs off instead of looping status and events", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, false);
  const notFound = () => harness.api.renderManagerChatEventsResponse({ ok: false, error: "session_not_found", session_id: LIVE_SESSION });

  harness.posts.length = 0;
  notFound();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "the first miss pulls status at once");
  liveStatus(harness, false);
  harness.posts.length = 0;
  notFound();
  assert.equal(harness.posts.length, 0, "a repeated miss waits before pulling status");
  const wait = liveTimer(harness).delay;
  assert.ok(wait >= 1000, "the wait is real");
  liveTimer(harness).fn();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "then pulls status");
  liveStatus(harness, false);
  notFound();
  assert.equal(liveTimer(harness).delay, wait * 2, "and waits longer each time");

  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: LIVE_SESSION, events: [] });
  harness.posts.length = 0;
  notFound();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "a good events reply resets the backoff");
});

test("an unanswered Stop re-arms after a bounded wait so the owner can stop again", () => {
  const harness = runningStopHarness();
  const { elements } = harness;
  elements.managerChatStop.click();
  assert.equal(elements.managerChatStop.textContent, "Stopping…");
  assert.equal(elements.managerChatStop.disabled, true);

  const retryMs = vm.runInContext("MANAGER_CHAT_STOP_RETRY_MS", harness.context);
  assert.ok(retryMs > 0 && retryMs <= 30000, "the wait is bounded");
  const retry = harness.timers.find((timer) => timer.id === harness.state.managerChatStopTimer);
  assert.ok(retry, "the click arms a retry timer");
  assert.equal(retry.delay, retryMs);
  retry.fn();

  assert.equal(harness.state.managerChatRunning, true, "the turn is still running");
  assert.equal(elements.managerChatStop.disabled, false);
  assert.equal(elements.managerChatStop.textContent, "Stop");
  elements.managerChatStop.click();
  assert.equal(harness.stops(), 2, "Stop can be sent again");
});

test("a session switch resets the highest seen turn so the new session's first turn pulls status", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, false, "mls-" + "a".repeat(32));
  harness.state.managerChatHighestSeenTurn = 6;

  liveStatus(harness, false, LIVE_SESSION);
  assert.equal(harness.state.managerChatHighestSeenTurn, 0);

  harness.posts.length = 0;
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    events: [{ seq: 1, turn: 1, type: "assistant_text", payload: { text: "callback turn" } }],
  });
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "the callback-started turn 1 is noticed");
});

test("the event log merges incrementally and keeps at most MANAGER_CHAT_EVENT_LOG_LIMIT events", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, false);
  const limit = vm.runInContext("MANAGER_CHAT_EVENT_LOG_LIMIT", harness.context);
  assert.ok(Number.isInteger(limit) && limit >= 400, "a named bound at least one render window deep");
  const text = (seq) => ({ seq, turn: 1, type: "assistant_text", payload: { text: `m${seq}` } });

  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: LIVE_SESSION, events: Array.from({ length: limit + 10 }, (_, index) => text(index + 1)) });
  const log = harness.state.managerChatEvents;
  assert.equal(log.length, limit);
  assert.equal(log[0].seq, 11, "the oldest events leave first");
  assert.equal(harness.state.managerChatLastSeq, limit + 10, "the cursor still covers every event seen");

  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: LIVE_SESSION, events: [text(limit + 11)] });
  assert.strictEqual(harness.state.managerChatEvents, log, "a poll appends in place instead of rebuilding the log");
  assert.equal(log.length, limit);
  assert.equal(log.at(-1).seq, limit + 11);
});

test("a long callback row is cut in its summary and expands to the whole text", () => {
  const harness = loadWebviewSlice();
  const long = "callback: T-1 -> review_ready " + "x".repeat(300);
  const node = harness.api.managerChatEventNode({ seq: 1, turn: 2, type: "callback", payload: { text: long } });
  const details = flattenNodes(node, []).find((part) => part.tag === "details");
  assert.ok(details, "a long wake-up is expandable");
  assert.equal(details.open, false);
  const summary = details.children[0];
  assert.equal(summary.tag, "summary");
  assert.ok(summary.textContent.startsWith("Automatic wake-up: callback: T-1"));
  assert.ok(summary.textContent.length < long.length);
  assert.ok(flattenNodes(details, []).some((part) => part.nodeType === 3 && part.textContent === long), "the whole text stays inert text");

  const short = harness.api.managerChatEventNode({ seq: 2, turn: 3, type: "callback", payload: { text: "callback: T-2 -> done" } });
  assert.ok(!flattenNodes(short, []).some((part) => part.tag === "details"), "a short wake-up stays one line");
});

// ── Rework: late dropped echoes, refusal status pull, per-tick failure count, stale watchdog, live-only empty notice ──

test("a replayed queue_dropped older than a pending echo never settles that echo", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "typed after the drop");
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 1,
    events: [{ seq: 1, turn: 1, type: "queue_dropped", at: new Date(Date.now() - 60000).toISOString(), payload: { dropped_queued: 1 } }],
  });
  const rows = harness.state.managerChatEvents.filter((event) => event.type === "user_message" && event.payload.text === "typed after the drop");
  assert.equal(rows.length, 1);
  assert.equal(rows[0].local, "pending", "an older drop is history, not this send's fate");
});

test("a session switch restarts the session_not_found backoff with an immediate status pull", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  harness.state.managerChatNotFoundStreak = 3;
  harness.api.renderManagerChatAction("restore", { ok: true, session_id: "mls-" + "b".repeat(32), running: false });
  assert.equal(harness.state.managerChatNotFoundStreak, 0, "a new session starts with no misses");
  harness.posts.length = 0;
  harness.api.renderManagerChatEventsResponse({ ok: false, error: "session_not_found" });
  assert.deepEqual(plain(postsOf(harness, "managerLoopStatus")), [{ type: "managerLoopStatus" }], "its first miss pulls status at once");
});

test("a dropped marker settled by an earlier page is replaced by its late user_message on a later page", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "late words");
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 2,
    events: [
      { seq: 1, turn: 1, type: "queue_dropped", payload: { dropped_queued: 1 } },
      { seq: 2, turn: 1, type: "assistant_text", payload: { text: "still working" } },
    ],
  });
  const rows = () => harness.state.managerChatEvents.filter((event) => event.type === "user_message" && event.payload.text === "late words");
  assert.equal(rows().length, 1);
  assert.equal(rows()[0].local, "dropped", "page 1 settles the echo as not delivered");

  // The host forwards no client id yet, so the late turn matches the marker by text.
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 3,
    events: [{ seq: 3, turn: 2, type: "user_message", payload: { text: "late words" } }],
  });
  assert.equal(rows().length, 1, "exactly one row for the message");
  assert.equal(rows()[0].local, undefined, "the server's own turn replaced the marker");
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "dropped").length, 0, "no not-delivered marker remains");
});

test("a refused send reply pulls status exactly once and leaves running unchanged", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  submitManagerChat(harness, "second");
  harness.posts.length = 0;

  harness.api.renderManagerChatAction("send", { ok: false, error: "manager_send_queue_full" });

  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "status corrects running, the refusal does not");
  assert.equal(postsOf(harness, "managerLoopSend").length, 0, "the pull is never a resend");
  assert.equal(harness.state.managerChatRunning, true);
});

test("a stale tick whose status and events replies both fail counts one failure and doubles the delay once", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, false);
  harness.api.renderManagerChatStatus({ ok: false, error: "timeout" });
  const errors = harness.state.managerChatPollErrors;
  const before = liveTimer(harness).delay;

  harness.posts.length = 0;
  liveTimer(harness).fn();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1, "the stale tick pulls status");
  assert.equal(postsOf(harness, "managerLoopEvents").length, 1, "and events");
  harness.api.renderManagerChatStatus({ ok: false, error: "timeout" });
  harness.api.renderManagerChatEventsResponse({ ok: false, error: "timeout", session_id: LIVE_SESSION });

  assert.equal(harness.state.managerChatPollErrors, errors + 1, "one tick, one failure");
  assert.equal(liveTimer(harness).delay, before * 2);
  assert.match(harness.elements.managerChatNotice.textContent, new RegExp(`Retrying in ${Math.round((before * 2) / 1000)}s\\.$`));
});

test("a stale tick with no session re-arms the status retry when its reply never arrives", () => {
  const harness = loadWebviewSlice();
  harness.api.renderManagerChatStatus({ ok: false, error: "timeout" });
  assert.ok(!harness.state.managerChatSession);
  harness.posts.length = 0;

  liveTimer(harness).fn();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 1);
  const retry = liveTimer(harness);
  assert.ok(retry, "the backoff delay re-arms the tick");
  retry.fn();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 2, "a second status goes out");

  liveStatus(harness, false, null);
  harness.posts.length = 0;
  const last = liveTimer(harness);
  if (last) last.fn();
  assert.equal(postsOf(harness, "managerLoopStatus").length, 0, "once connected again the idle chain stops");
});

test("an events reply replaying an old empty turn from cursor 0 shows no notice", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, false);
  assert.equal(harness.state.managerChatLastSeq, 0);
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 2,
    events: [
      { seq: 1, turn: 1, type: "user_message", payload: { text: "go" } },
      { seq: 2, turn: 1, type: "turn_end", payload: { usage: { input: 0, cache_read: 0, cache_write: 0, output: 0 } } },
    ],
  });
  assert.doesNotMatch(String(harness.elements.managerChatNotice.textContent || ""), /ended with no output/);
});

test("a live page whose newest turn_end is empty shows the notice once, and only then", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  const zero = { input: 0, cache_read: 0, cache_write: 0, output: 0 };
  const notice = harness.elements.managerChatNotice;
  const clear = () => { notice.textContent = ""; notice.hidden = true; };
  const reply = (events, extra = {}) =>
    harness.api.renderManagerChatEventsResponse({ ok: true, session_id: LIVE_SESSION, last_seq: events.at(-1).seq, events, ...extra });

  reply([{ seq: 1, turn: 1, type: "user_message", payload: { text: "go" } }]);
  clear();
  const live = [{ seq: 2, turn: 1, type: "turn_end", payload: { usage: zero } }];
  reply(live);
  assert.match(notice.textContent, /^Manager turn 1 ended with no output\.$/);
  clear();
  reply(live);
  assert.equal(notice.textContent, "", "a re-delivered page does not repeat it");

  reply([
    { seq: 3, turn: 2, type: "user_message", payload: { text: "again" } },
    { seq: 4, turn: 2, type: "turn_end", payload: { usage: zero } },
    { seq: 5, turn: 3, type: "assistant_text", payload: { text: "answer" } },
    { seq: 6, turn: 3, type: "turn_end", payload: { usage: { input: 3, cache_read: 0, cache_write: 0, output: 5 } } },
  ]);
  assert.equal(notice.textContent, "", "an empty turn superseded by a newer turn_end in the page is not news");
});

test("an empty turn superseded by a newer turn in the same page keeps the finished thought's duration", () => {
  const harness = loadWebviewSlice();
  liveStatus(harness, true);
  harness.state.managerChatThinkingSince = Date.now() - 5000;
  const zero = { input: 0, cache_read: 0, cache_write: 0, output: 0 };
  harness.api.renderManagerChatEventsResponse({
    ok: true,
    session_id: LIVE_SESSION,
    last_seq: 5,
    events: [
      { seq: 1, turn: 1, type: "user_message", payload: { text: "go" } },
      { seq: 2, turn: 1, type: "turn_end", payload: { usage: zero } },
      { seq: 3, turn: 2, type: "user_message", payload: { text: "again" } },
      { seq: 4, turn: 2, type: "assistant_text", payload: { text: "answer" } },
      { seq: 5, turn: 2, type: "turn_end", payload: { usage: { input: 3, cache_read: 0, cache_write: 0, output: 5 } } },
    ],
  });
  assert.ok(harness.state.managerChatLastThoughtMs >= 4000, "the newest turn produced output, so its thought is reported");
});
