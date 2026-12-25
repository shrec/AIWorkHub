"use strict";

// NF-2026-02522: the manager console never silently empties. A webview reload restores the bound
// session's checkpoint from webview state, a no-session status keeps the transcript and the poll, a
// session swap / backwards cursor / New session keeps the previous transcript as a block with a
// notice, and pending echoes still never cross sessions. Drives the shipped app.js and
// manager_console.js slices (the loadWebviewSlice pattern of manager-chat-panel.test.js) with a
// vscode stub whose getState returns the previous instance's last setState, so a reload is real.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const plain = (value) => JSON.parse(JSON.stringify(value));
const appSource = require("./helpers/source-text").appSource().replace(/\r\n/g, "\n");
const consoleSource = fs.readFileSync(path.join(__dirname, "..", "media", "manager_console.js"), "utf8").replace(/\r\n/g, "\n");

function extractSlice(source, startMarker, endMarker, label) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `${label}: start marker not found`);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(end, -1, `${label}: end marker not found`);
  return source.slice(start, end + endMarker.length);
}

function makeFakeElement(tag) {
  return {
    tag,
    tagName: String(tag).toUpperCase(),
    className: "",
    textContent: "",
    hidden: false,
    disabled: false,
    value: "",
    open: false,
    attrs: {},
    children: [],
    listeners: {},
    classList: { toggle() {} },
    scrollTop: 0,
    scrollHeight: 0,
    setAttribute(name, value) { this.attrs[name] = String(value); },
    appendChild(child) { this.children.push(child); return child; },
    insertBefore(child, reference) {
      if (reference === null) { this.children.push(child); return child; }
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
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) {
      this.children = nodes.length === 1 && nodes[0] && nodes[0].__isFragment ? nodes[0].children.slice() : nodes;
    },
    addEventListener(type, handler) { (this.listeners[type] = this.listeners[type] || []).push(handler); },
    show() { this.open = true; },
    showModal() { this.open = true; },
    close() { this.open = false; },
  };
}

function flattenNodes(node, out = []) {
  out.push(node);
  for (const child of node.children || []) flattenNodes(child, out);
  return out;
}

// The webview state store a reload carries over: setState keeps a JSON copy (what VS Code stores),
// getState hands the next instance exactly that.
function makeStore() {
  return { value: undefined, writes: 0 };
}

function loadWebview(store) {
  const utilities = [
    extractSlice(appSource, "function createElement(tag, className, text) {", "return element;\n}", "createElement"),
    extractSlice(appSource, "function asArray(value) {", "return Array.isArray(value) ? value : [];\n}", "asArray"),
    extractSlice(appSource, "function numberValue(value) {", "return Number.isFinite(parsed) ? parsed : 0;\n}", "numberValue"),
    extractSlice(appSource, "function limitText(value, maxLength = 120) {", "return `${text.slice(0, Math.max(0, maxLength - 1)).trimEnd()}...`;\n}", "limitText"),
    // The shipped persistState: a key it forgets would be wiped by the next draft or collapse write.
    extractSlice(appSource, "function persistState() {", "  });\n}", "persistState"),
  ].join("\n");
  const constants = extractSlice(appSource, "const MANAGER_CHAT_BACKENDS = new Set([", "]);", "MANAGER_CHAT_BACKENDS");
  const managerChat = extractSlice(appSource, "function showManagerChatNotice(message) {", "  showManagerChatNotice(null);\n}", "manager chat render/poll functions");
  const wiring = extractSlice(
    appSource,
    "function applyManagerChatCollapsed(collapsed) {",
    "  if (state.managerChatDraft) elements.managerChatInput.value = state.managerChatDraft;\n}",
    "manager chat sidebar wiring",
  );

  const persisted = store.value || {};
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
    managerChatDraft: String(persisted.managerChatDraft || ""),
    // As app.js seeds them from vscode.getState().
    managerChatCheckpoint: persisted.managerChatCheckpoint || null,
    managerChatArchive: Array.isArray(persisted.managerChatArchive) ? persisted.managerChatArchive : [],
  };
  const elements = {
    headerManagerChat: makeFakeElement("button"),
    managerChatDialog: Object.assign(makeFakeElement("dialog"), { open: true }),
    managerChatTranscript: makeFakeElement("div"),
    managerChatLatest: makeFakeElement("button"),
    managerChatAnnouncer: makeFakeElement("div"),
    managerChatNotice: Object.assign(makeFakeElement("div"), { hidden: true }),
    managerChatSummary: makeFakeElement("span"),
    managerChatBackendSelect: makeFakeElement("select"),
    managerChatModelInput: makeFakeElement("select"),
    managerChatStart: makeFakeElement("button"),
    managerChatRotate: makeFakeElement("button"),
    managerChatClose: makeFakeElement("button"),
    managerChatStop: makeFakeElement("button"),
    managerChatMenu: makeFakeElement("details"),
    managerChatProviderBanner: Object.assign(makeFakeElement("div"), { hidden: true }),
    managerChatStrip: Object.assign(makeFakeElement("div"), { hidden: true }),
    managerChatBudget: Object.assign(makeFakeElement("button"), { hidden: true }),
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
    managerChatFile: Object.assign(makeFakeElement("input"), { files: [], click() {} }),
    managerChatAttachments: Object.assign(makeFakeElement("div"), { hidden: true }),
    headerManagerChatValue: makeFakeElement("strong"),
    headerManagerChatDetail: makeFakeElement("span"),
  };
  const posts = [];
  const timers = [];
  const vscode = {
    postMessage: (message) => posts.push(message),
    setState: (value) => {
      store.value = JSON.parse(JSON.stringify(value));
      store.writes += 1;
    },
    getState: () => store.value,
  };
  const context = {
    document: {
      addEventListener() {},
      createElement: (tag) => makeFakeElement(tag),
      createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
      createDocumentFragment: () => ({ __isFragment: true, children: [], appendChild(child) { this.children.push(child); return child; } }),
    },
    window: {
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
    },
    vscode,
    state,
    elements,
    MANAGER_CHAT_POLL_MS: 1500,
    // A webview global: checkpoint bytes are measured with liveOutputUtf8 (TextEncoder).
    TextEncoder,
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${utilities}\n${constants}\n${consoleSource}\n${managerChat}\n${wiring}\n` +
      "this.api = { renderManagerChatStatus, renderManagerChatEventsResponse, renderManagerChatAction, renderManagerChatEvents, " +
      "resetManagerChatSession, startManagerChatSidebar, managerChatLocalEcho };",
    context,
  );
  return { api: context.api, state, elements, posts, timers, context };
}

const SESSION_1 = "mls-" + "1".repeat(32);
const SESSION_2 = "mls-" + "2".repeat(32);
const SESSION_3 = "mls-" + "3".repeat(32);

function status(harness, running, sessionId) {
  harness.api.renderManagerChatStatus({
    ok: true,
    running,
    session: sessionId ? { session_id: sessionId, backend_id: "codex_cli", model: "gpt-x" } : null,
    send_queue: [],
  });
}

function page(harness, sessionId, events, lastSeq = events.length ? events.at(-1).seq : 0) {
  harness.api.renderManagerChatEventsResponse({ ok: true, session_id: sessionId, last_seq: lastSeq, events });
}

const user = (seq, text, turn = 1) => ({ seq, turn, type: "user_message", payload: { text } });
const said = (seq, text, turn = 1) => ({ seq, turn, type: "assistant_text", payload: { text } });

const transcriptText = (harness) => flattenNodes(harness.elements.managerChatTranscript).map((node) => String(node.textContent || "")).join("\n");
const checkpointBlocks = (harness) => flattenNodes(harness.elements.managerChatTranscript).filter((node) => node.className === "mc-checkpoint");
const postsOf = (harness, type) => harness.posts.filter((post) => post.type === type);
const liveTimer = (harness) => harness.timers.find((timer) => timer.id === harness.state.managerChatPollTimer);
const constant = (harness, name) => vm.runInContext(name, harness.context);
const setClock = (harness, ms) => { vm.runInContext("Date", harness.context).now = () => ms; };

test("a webview reload renders the checkpoint before any events reply and resumes polling from its last_seq", () => {
  const store = makeStore();
  const first = loadWebview(store);
  first.api.startManagerChatSidebar();
  status(first, true, SESSION_1);
  // A pending echo is never part of the checkpoint: only settled, polled events are.
  first.api.managerChatLocalEcho("still sending", 0);
  page(first, SESSION_1, [
    user(1, "plan the release"),
    said(2, "Reading the roadmap now."),
    said(3, "Three tasks are still open."),
  ]);
  assert.equal(first.state.managerChatEvents.filter((event) => event.local === "pending").length, 1, "the echo is still live");

  const saved = store.value.managerChatCheckpoint;
  assert.equal(saved.session_id, SESSION_1);
  assert.equal(saved.last_seq, 3);
  assert.deepEqual(saved.events.map((event) => event.seq), [1, 2, 3]);
  assert.ok(saved.events.every((event) => !event.local), "no local echo is checkpointed");

  // Reload: a new webview instance seeded from the previous instance's last setState.
  const second = loadWebview(store);
  second.api.startManagerChatSidebar();
  assert.equal(store.value.managerChatCheckpoint.session_id, SESSION_1, "opening the panel neither clears nor overwrites the checkpoint");
  assert.equal(second.elements.managerChatNotice.hidden, true, "a fresh open has nothing to announce");
  second.posts.length = 0;

  status(second, true, SESSION_1);
  const text = transcriptText(second);
  assert.match(text, /plan the release/, "the transcript is intact before any events reply");
  assert.match(text, /Three tasks are still open\./);
  assert.doesNotMatch(text, /still sending/);
  assert.equal(second.state.managerChatLastSeq, 3);
  assert.deepEqual(plain(postsOf(second, "managerLoopEvents")), [{ type: "managerLoopEvents", sessionId: SESSION_1, afterSeq: 3 }], "no replay from 0");

  page(second, SESSION_1, [said(4, "Release notes drafted.")]);
  assert.deepEqual(plain(second.state.managerChatEvents.map((event) => event.seq)), [1, 2, 3, 4], "the next page appends, nothing doubles");
  assert.match(transcriptText(second), /Release notes drafted\./);
});

test("a compaction-style rotation keeps the transcript: no-session status, a new session id, then a backwards cursor", () => {
  const harness = loadWebview(makeStore());
  status(harness, true, SESSION_1);
  page(harness, SESSION_1, [user(1, "first question"), said(2, "first answer"), said(3, "more of the first answer")]);

  // The backend restarts or compacts: status names no session for a while.
  status(harness, false, null);
  assert.equal(harness.state.managerChatSession, SESSION_1, "a no-session status is not a reset");
  assert.match(transcriptText(harness), /first answer/);
  assert.equal(harness.elements.managerChatNotice.hidden, false);
  assert.match(harness.elements.managerChatNotice.textContent, /Manager session unavailable - transcript kept/);
  const tick = liveTimer(harness);
  assert.ok(tick, "polling did not stop on the no-session status");
  harness.posts.length = 0;
  tick.fn();
  assert.equal(postsOf(harness, "managerLoopEvents").length, 1, "the poll keeps running");
  assert.ok(liveTimer(harness), "and re-arms");

  // The compaction's successor session appears.
  status(harness, true, SESSION_2);
  assert.equal(harness.state.managerChatSession, SESSION_2);
  const [kept] = checkpointBlocks(harness);
  assert.ok(kept, "the old transcript stays as a checkpoint block");
  assert.match(kept.children[0].textContent, new RegExp(SESSION_1));
  assert.equal(kept.open, true, "an unrequested switch keeps the old transcript visible");
  assert.match(transcriptText(harness), /more of the first answer/);
  assert.match(harness.elements.managerChatNotice.textContent, /Manager session changed - previous transcript kept above/);

  page(harness, SESSION_2, [said(1, "continuing after compaction"), said(2, "step two")]);
  const box = harness.elements.managerChatTranscript;
  assert.equal(box.children[0].className, "mc-checkpoint", "the kept block sits above the new session's rows");
  assert.match(transcriptText(harness), /continuing after compaction/);

  // The new session's log is truncated: its cursor goes backwards.
  harness.posts.length = 0;
  page(harness, SESSION_2, [], 1);
  assert.deepEqual(plain(postsOf(harness, "managerLoopEvents")), [{ type: "managerLoopEvents", sessionId: SESSION_2, afterSeq: 0 }]);
  assert.match(harness.elements.managerChatNotice.textContent, /Manager log restarted - previous transcript kept above/);
  const text = transcriptText(harness);
  assert.match(text, /first answer/, "the first session's transcript is still there");
  assert.match(text, /step two/, "and so is what the truncated log lost");
  assert.deepEqual(plain(harness.state.managerChatArchive.map((block) => block.session_id)), [SESSION_1, SESSION_2]);

  page(harness, SESSION_2, [said(1, "the shorter log")]);
  assert.match(transcriptText(harness), /the shorter log/);
  assert.equal(harness.state.managerChatLastSeq, 1, "the restart did not resume from a cursor the backend no longer has");
});

test("a forced provider-session swap on an action reply keeps the last checkpoint and its notice", () => {
  const store = makeStore();
  const harness = loadWebview(store);
  status(harness, false, SESSION_1);
  page(harness, SESSION_1, [user(1, "check the queue"), said(2, "queue is empty")]);

  harness.api.renderManagerChatAction("send", { ok: true, session_id: SESSION_2, running: true });
  assert.equal(harness.state.managerChatSession, SESSION_2);
  assert.match(transcriptText(harness), /queue is empty/, "the previous session's transcript is restored above");
  assert.equal(harness.elements.managerChatNotice.hidden, false, "the action reply does not clear the kept-transcript notice");
  assert.match(harness.elements.managerChatNotice.textContent, /previous transcript kept above/);
  assert.equal(store.value.managerChatArchive[0].session_id, SESSION_1, "the kept block is in webview state");

  // A status that also names the swapped-in session changes nothing further.
  status(harness, true, SESSION_2);
  assert.equal(checkpointBlocks(harness).length, 1);
});

test("the owner's explicit New session clears the live view but keeps the prior transcript recoverable with a notice", () => {
  const store = makeStore();
  const harness = loadWebview(store);
  status(harness, false, SESSION_1);
  page(harness, SESSION_1, [user(1, "old conversation"), said(2, "old reply")]);

  harness.api.resetManagerChatSession();
  assert.equal(harness.state.managerChatSession, null);
  assert.equal(harness.state.managerChatEvents.length, 0, "the live view is cleared");
  assert.match(harness.elements.managerChatNotice.textContent, /Session cleared - previous transcript kept above/);
  const [block] = checkpointBlocks(harness);
  assert.ok(block, "nothing ends as a silent empty panel");
  assert.equal(block.open, false, "the owner's own reset collapses the kept block");
  assert.match(transcriptText(harness), /old reply/);
  assert.equal(store.value.managerChatArchive.at(-1).session_id, SESSION_1);

  // The New-session action reply binds the new session and keeps its notice too.
  harness.api.renderManagerChatAction("new", { ok: true, session_id: SESSION_2 });
  assert.match(harness.elements.managerChatNotice.textContent, /Session cleared - previous transcript kept above/);
  page(harness, SESSION_2, [said(1, "fresh start")]);
  harness.api.renderManagerChatAction("new", { ok: true, session_id: SESSION_3 });
  assert.equal(harness.state.managerChatSession, SESSION_3);
  assert.match(harness.elements.managerChatNotice.textContent, /Session cleared - previous transcript kept above/);
  assert.deepEqual(plain(harness.state.managerChatArchive.map((block) => block.session_id)), [SESSION_1, SESSION_2]);
});

test("a reload that meets a no-session status still renders the saved checkpoint and keeps polling", () => {
  const store = makeStore();
  const first = loadWebview(store);
  status(first, true, SESSION_1);
  page(first, SESSION_1, [user(1, "ship the fix"), said(2, "Patch is under review."), said(3, "Waiting on CI.")]);

  const second = loadWebview(store);
  second.api.startManagerChatSidebar();
  status(second, false, null);
  const text = transcriptText(second);
  assert.match(text, /Patch is under review\./, "the checkpoint renders although status names no session");
  assert.match(text, /Waiting on CI\./);
  assert.equal(second.state.managerChatSession, SESSION_1, "the checkpoint's session stays bound");
  assert.equal(second.state.managerChatLastSeq, 3, "the cursor resumes from the checkpoint's last_seq");
  assert.match(second.elements.managerChatNotice.textContent, /Manager session unavailable - transcript kept/);
  assert.ok(liveTimer(second), "polling did not stop");
});

test("a reload that meets a status naming another session keeps the saved transcript as a block with the notice", () => {
  const store = makeStore();
  const first = loadWebview(store);
  status(first, true, SESSION_1);
  page(first, SESSION_1, [user(1, "migrate the schema"), said(2, "Migration script written."), said(3, "Running the dry run.")]);
  assert.equal(store.value.managerChatCheckpoint.session_id, SESSION_1);

  // Reload while the backend rotated to another session: the saved session is not the one status names.
  const second = loadWebview(store);
  second.api.startManagerChatSidebar();
  second.posts.length = 0;
  status(second, true, SESSION_2);

  assert.equal(second.state.managerChatSession, SESSION_2, "the live view is the session status names");
  const [kept] = checkpointBlocks(second);
  assert.ok(kept, "the saved session's transcript is kept as a block, not overwritten");
  assert.match(kept.children[0].textContent, new RegExp(SESSION_1));
  const keptText = flattenNodes(kept).map((node) => String(node.textContent || "")).join("\n");
  assert.match(keptText, /Migration script written\./);
  assert.match(keptText, /Running the dry run\./);
  assert.equal(second.elements.managerChatNotice.hidden, false, "the switch is announced");
  assert.match(second.elements.managerChatNotice.textContent, /Manager session changed - previous transcript kept above/);
  assert.deepEqual(plain(second.state.managerChatArchive.map((block) => block.session_id)), [SESSION_1]);
  assert.equal(store.value.managerChatArchive[0].session_id, SESSION_1, "the kept block survives the next reload");
  assert.notEqual(store.value.managerChatCheckpoint && store.value.managerChatCheckpoint.session_id, SESSION_1, "A's checkpoint moved into the block");
  assert.deepEqual(plain(postsOf(second, "managerLoopEvents")), [{ type: "managerLoopEvents", sessionId: SESSION_2, afterSeq: 0 }], "B's log is fetched from 0");

  page(second, SESSION_2, [said(1, "new session reply")]);
  assert.equal(second.elements.managerChatTranscript.children[0].className, "mc-checkpoint", "the kept block sits above B's rows");
  assert.match(transcriptText(second), /new session reply/);
});

test("the unavailable marker is cleared by New session, so a later status keeps the reset notice", () => {
  const harness = loadWebview(makeStore());
  status(harness, true, SESSION_1);
  page(harness, SESSION_1, [user(1, "hello"), said(2, "hi there")]);
  status(harness, false, null);
  assert.match(harness.elements.managerChatNotice.textContent, /Manager session unavailable/);

  harness.api.resetManagerChatSession();
  assert.equal(harness.state.managerChatSessionUnavailable, false, "the reset clears the unavailable marker");
  status(harness, false, SESSION_2);
  assert.equal(harness.elements.managerChatNotice.hidden, false, "a later status does not clear an unrelated notice");
  assert.match(harness.elements.managerChatNotice.textContent, /Session cleared - previous transcript kept above/);
});

test("leaving a session drops its checkpoint, so adopting it again does not show the transcript twice", () => {
  const store = makeStore();
  const harness = loadWebview(store);
  status(harness, false, SESSION_1);
  page(harness, SESSION_1, [user(1, "only once"), said(2, "rendered a single time")]);
  const count = () => transcriptText(harness).split("rendered a single time").length - 1;
  const shown = count();
  assert.ok(shown > 0);

  harness.api.resetManagerChatSession();
  assert.equal(store.value.managerChatCheckpoint, null, "the left session's checkpoint goes with the archive step");
  assert.equal(count(), shown, "the kept block shows the transcript");
  status(harness, false, SESSION_1);
  assert.equal(count(), shown, "re-adopting the left session does not restore it a second time");
  assert.equal(harness.state.managerChatLastSeq, 0);
});

test("pending echoes of session A never render as live pending rows in session B, nor in A's kept block", () => {
  const harness = loadWebview(makeStore());
  status(harness, false, SESSION_1);
  page(harness, SESSION_1, [said(1, "A settled reply")]);
  harness.api.managerChatLocalEcho("typed in A", 0);
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 1);

  status(harness, false, SESSION_2);
  assert.equal(harness.state.managerChatEvents.filter((event) => event.local === "pending").length, 0, "no A echo in B");
  const text = transcriptText(harness);
  assert.doesNotMatch(text, /typed in A/);
  assert.match(text, /A settled reply/, "A's settled transcript is kept");
  assert.ok(harness.state.managerChatArchive.every((block) => block.events.every((event) => !event.local)));
});

test("the checkpoint is bounded by event count and bytes and lives only in webview state", () => {
  const store = makeStore();
  const harness = loadWebview(store);
  const limit = constant(harness, "MANAGER_CHAT_EVENT_LOG_LIMIT");
  const byteCap = constant(harness, "MANAGER_CHAT_CHECKPOINT_BYTES");
  const bytesOf = (events) => events.reduce((sum, event) => sum + Buffer.byteLength(JSON.stringify(event), "utf8"), 0);
  status(harness, false, SESSION_1);

  page(harness, SESSION_1, Array.from({ length: limit + 25 }, (_, index) => said(index + 1, `m${index + 1}`)));
  let saved = store.value.managerChatCheckpoint;
  assert.ok(saved.events.length <= limit, "at most MANAGER_CHAT_EVENT_LOG_LIMIT events");
  assert.equal(saved.events.at(-1).seq, limit + 25, "the newest events stay");
  assert.equal(saved.last_seq, limit + 25);

  // Multi-byte text counts as UTF-8 bytes; the oldest events leave first.
  const big = (seq) => said(seq, "é中😀".repeat(12000) + seq);
  const bigStore = makeStore();
  const sized = loadWebview(bigStore);
  status(sized, false, SESSION_2);
  page(sized, SESSION_2, Array.from({ length: 10 }, (_, index) => big(index + 1)));
  saved = bigStore.value.managerChatCheckpoint;
  assert.ok(saved.events.length > 0 && saved.events.length < 10, "the byte cap trims the checkpoint");
  assert.ok(bytesOf(saved.events) <= byteCap, "the checkpoint stays within MANAGER_CHAT_CHECKPOINT_BYTES");
  assert.equal(saved.events.at(-1).seq, 10);
  assert.ok(
    [...harness.posts, ...sized.posts].every((post) => !JSON.stringify(post).includes("managerChatCheckpoint")),
    "the checkpoint never leaves the webview: no host message (and so no repository file) carries it",
  );

  // Kept blocks are bounded as well.
  const blocksCap = constant(sized, "MANAGER_CHAT_ARCHIVE_BLOCKS");
  const archiveCap = constant(sized, "MANAGER_CHAT_ARCHIVE_BYTES");
  const many = loadWebview(makeStore());
  for (let index = 0; index < blocksCap + 3; index += 1) {
    const session = "mls-" + String(index).padStart(32, "a");
    status(many, false, session);
    page(many, session, [said(1, `session ${index}`)]);
  }
  status(many, false, SESSION_3);
  assert.equal(many.state.managerChatArchive.length, blocksCap);
  assert.ok(bytesOf(many.state.managerChatArchive.flatMap((block) => block.events)) <= archiveCap);
});

test("checkpoint writes are throttled and a dirty one is written by a later reply", () => {
  const store = makeStore();
  const harness = loadWebview(store);
  const wait = constant(harness, "MANAGER_CHAT_CHECKPOINT_WRITE_MS");
  setClock(harness, 1_000_000);
  status(harness, true, SESSION_1);
  page(harness, SESSION_1, [user(1, "go")]);
  assert.equal(store.value.managerChatCheckpoint.last_seq, 1);

  setClock(harness, 1_000_000 + 10);
  page(harness, SESSION_1, [said(2, "partial work")]);
  assert.equal(store.value.managerChatCheckpoint.last_seq, 1, "a second page inside the window waits");

  setClock(harness, 1_000_000 + wait + 10);
  page(harness, SESSION_1, [], 2);
  assert.equal(store.value.managerChatCheckpoint.last_seq, 2, "the next reply after the window writes it");
  assert.deepEqual(store.value.managerChatCheckpoint.events.map((event) => event.seq), [1, 2]);
});

test("a malformed saved checkpoint is refused and the log is replayed from 0", () => {
  const store = makeStore();
  store.value = { managerChatCheckpoint: { session_id: SESSION_1, last_seq: "9", events: "not a list" }, managerChatArchive: "nope" };
  const harness = loadWebview(store);
  harness.api.startManagerChatSidebar();
  harness.posts.length = 0;
  status(harness, false, SESSION_1);
  assert.deepEqual(plain(postsOf(harness, "managerLoopEvents")), [{ type: "managerLoopEvents", sessionId: SESSION_1, afterSeq: 0 }]);
  assert.equal(harness.state.managerChatEvents.length, 0);
  assert.equal(checkpointBlocks(harness).length, 0);
});

test("one event larger than the whole checkpoint cap is skipped and the older events are still checkpointed", () => {
  const store = makeStore();
  const harness = loadWebview(store);
  const byteCap = constant(harness, "MANAGER_CHAT_CHECKPOINT_BYTES");
  status(harness, false, SESSION_1);
  page(harness, SESSION_1, [user(1, "small question"), said(2, "small answer"), said(3, "x".repeat(byteCap + 1))]);
  const saved = store.value.managerChatCheckpoint;
  assert.equal(saved.last_seq, 3);
  assert.deepEqual(saved.events.map((event) => event.seq), [1, 2], "only the oversized event is left out");

  const reloaded = loadWebview(store);
  reloaded.api.startManagerChatSidebar();
  status(reloaded, true, SESSION_1);
  assert.match(transcriptText(reloaded), /small answer/, "a reload does not restore an empty view");
});
