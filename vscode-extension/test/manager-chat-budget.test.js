"use strict";

// NF-2026-03156: Manager Chat shows what it costs and lets the owner set the limits. The shipped
// manager_console.js (header, footer, hairline), media/app.js (settings row, change handler,
// provider banner, refused send) and extension.js (allowlist, switch, manager_chat.json
// reader and writer) run here against minimal fakes, as the neighbouring panel tests do.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const Module = require("node:module");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const sources = require("./helpers/source-text");
const appSource = sources.appSource().replace(/\r\n/g, "\n");
const extSource = sources.extensionSource().replace(/\r\n/g, "\n");
const consoleSource = fs.readFileSync(path.join(__dirname, "..", "media", "manager_console.js"), "utf8").replace(/\r\n/g, "\n");
const pythonSource = fs.readFileSync(path.join(__dirname, "..", "..", "src", "aiworkhub", "manager_chat_budget.py"), "utf8");

function slice(source, start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert.ok(from !== -1 && to !== -1, `slice ${start}`);
  return source.slice(from, to + end.length);
}


// ── manager_console.js: header, footer, hairline ────────────────────────────────

function fakeElement(tag) {
  return {
    tag, tagName: String(tag).toUpperCase(), className: "", textContent: "", children: [], attrs: {}, listeners: {}, style: {}, hidden: false,
    classList: { values: new Set(), toggle(name, on) { on ? this.values.add(name) : this.values.delete(name); } },
    setAttribute(name, value) { this.attrs[name] = String(value); },
    appendChild(child) { this.children.push(child); return child; },
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  };
}

function loadConsole(events = []) {
  const elements = {
    managerChatTranscript: fakeElement("div"),
    managerChatHairline: fakeElement("div"),
    managerChatContext: fakeElement("span"),
    managerChatBudget: fakeElement("button"),
  };
  elements.managerChatHairline.children.push(fakeElement("span"));
  const context = {
    document: { createElement: (tag) => fakeElement(tag), createTextNode: (text) => ({ tag: "#text", textContent: String(text), children: [] }) },
    state: { managerChatEvents: events, managerChatSession: "mls-fixture", managerChatRunning: false },
    elements,
    window: { requestAnimationFrame: () => 1, setTimeout: () => 0, clearTimeout: () => {} },
    vscode: { postMessage: () => {} },
    Date,
  };
  vm.createContext(context);
  const utilities = [
    slice(appSource, "const TASK_ID_RE = ", ";\n"),
    slice(appSource, "function createElement(tag, className, text) {", "return element;\n}"),
    slice(appSource, "function asArray(value) {", "return Array.isArray(value) ? value : [];\n}"),
    slice(appSource, "function numberValue(value) {", "return Number.isFinite(parsed) ? parsed : 0;\n}"),
    slice(appSource, "function limitText(value, maxLength = 120) {", "return `${text.slice(0, Math.max(0, maxLength - 1)).trimEnd()}...`;\n}"),
  ].join("\n");
  vm.runInContext(
    `${utilities}\n${consoleSource}\nthis.api = { managerConsoleFooterText, managerConsoleApplyHairline, managerConsoleApplyBudget, managerConsoleBudgetOf, managerChatEventNode };`,
    context,
  );
  return { api: context.api, elements, state: context.state };
}

const BUDGET = { session_usd: 1.239, session_unpriced_turns: 0, last_turn_usd: 0.12, day: "2026-12-25", day_usd: 8.1, day_unpriced_turns: 0, month_usd: 12.3, session_limit_usd: 5, day_limit_usd: 20, rotate_at_tokens: 150000, state: "ok" };

test("the header shows the session and day spend with their limits, only the amounts without limits, and hides without a budget", () => {
  const { api, elements, state } = loadConsole();
  const button = elements.managerChatBudget;
  api.managerConsoleApplyBudget();
  assert.equal(button.hidden, true, "no budget object: hidden");
  assert.equal(button.textContent, "");
  state.managerChatBudget = BUDGET;
  api.managerConsoleApplyBudget();
  assert.equal(button.hidden, false);
  assert.equal(button.textContent, "$1.24 / $5 · today $8.10 / $20");
  state.managerChatBudget = { ...BUDGET, session_limit_usd: null, day_limit_usd: null };
  api.managerConsoleApplyBudget();
  assert.equal(button.textContent, "$1.24 · today $8.10");
  state.managerChatBudget = { ...BUDGET, session_limit_usd: 2.5 };
  api.managerConsoleApplyBudget();
  assert.equal(button.textContent, "$1.24 / $2.50 · today $8.10 / $20");
  state.managerChatBudget = "nonsense";
  api.managerConsoleApplyBudget();
  assert.equal(button.hidden, true, "a malformed budget is not shown");
  state.managerChatBudget = [BUDGET];
  api.managerConsoleApplyBudget();
  assert.equal(button.hidden, true);
});

test("state warn and reached both show the warning class and never a reached class; the title names the month, the last turn and unpriced turns", () => {
  const { api, elements, state } = loadConsole();
  const button = elements.managerChatBudget;
  const has = (name) => button.classList.values.has(name);
  state.managerChatBudget = { ...BUDGET, state: "warn" };
  api.managerConsoleApplyBudget();
  assert.ok(has("is-warn") && !has("is-reached"));
  state.managerChatBudget = { ...BUDGET, state: "reached" };
  api.managerConsoleApplyBudget();
  assert.ok(has("is-warn") && !has("is-reached"), "a reached limit is the warning style");
  assert.equal(button.attrs.title, "Day limit reached: $8.10 of $20 spent today\nThis month (2026-12): $12.30\nLast turn: $0.12");
  state.managerChatBudget = { ...BUDGET, state: "ok" };
  api.managerConsoleApplyBudget();
  assert.ok(!has("is-reached") && !has("is-warn"));
  assert.equal(button.attrs.title, "This month (2026-12): $12.30\nLast turn: $0.12");
  state.managerChatBudget = { ...BUDGET, session_unpriced_turns: 1, day_unpriced_turns: 3, last_turn_usd: null };
  api.managerConsoleApplyBudget();
  assert.equal(button.attrs.title, "This month (2026-12): $12.30\n3 turns without a reported price");
  state.managerChatBudget = { ...BUDGET, state: "reached" };
  api.managerConsoleApplyBudget();
  state.managerChatBudget = null;
  api.managerConsoleApplyBudget();
  assert.ok(!has("is-warn"), "a vanished budget drops its class");
});

test("the footer adds the turn cost after the token parts, <$0.01 under a cent, nothing for null; an old stopped=budget is a normal turn end", () => {
  const { api } = loadConsole();
  const end = (payload) => ({ seq: 99, turn: 7, type: "turn_end", payload });
  const tokens = { input: 3100, cache_read: 80000, cache_write: 8000, output: 1200 };
  const base = "turn 7 · 0 tools · in 3.1k · cache 88k · out 1.2k";
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens } })), base, "no cost_usd: byte-exact as before");
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens, cost_usd: null } })), base);
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens, cost_usd: "0.12" } })), base, "a non-number adds nothing");
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens, cost_usd: 0.12 } })), `${base} · $0.12`);
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens, cost_usd: 0.004 } })), `${base} · <$0.01`);
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens, cost_usd: 3 } })), `${base} · $3.00`);
  assert.equal(api.managerConsoleFooterText(end({ usage: { ...tokens, cost_usd: 0.12 }, stopped: "budget" })), `${base} · $0.12`);
  assert.equal(api.managerConsoleFooterText(end({ stopped: "budget" })), "turn 7 · 0 tools");
  assert.equal(api.managerConsoleFooterText(end({ stopped: "user" })), "turn 7 · 0 tools");
});

test("a rotation_request is one quiet system line, never an owner message or raw JSON; old stopped=budget events render without error", () => {
  const { api, elements } = loadConsole();
  const text = "The session is close to its context limit; it finishes this step and a new session continues.";
  const request = { seq: 5, turn: 3, type: "rotation_request", payload: { basis: "tokens", tokens: 151000 } };
  const node = api.managerChatEventNode(request, null);
  assert.ok(node, "the event renders a row");
  const flat = [];
  const walk = (item) => { flat.push(item); (item.children || []).forEach(walk); };
  walk(node);
  const texts = flat.map((item) => item.textContent).filter(Boolean).join("\n");
  assert.ok(texts.includes(text));
  assert.ok(!/basis|151000|\{/.test(texts), "no raw JSON");
  assert.ok(!flat.some((item) => /user/.test(String(item.className))), "not an owner message");
  const stale = { seq: 6, turn: 3, type: "turn_end", payload: { stopped: "budget", usage: { input: 10, output: 5 } } };
  assert.doesNotThrow(() => api.managerChatEventNode(stale, null));
  assert.ok(elements.managerChatTranscript, "fixture intact");
});

test("the hairline measures against the rotation threshold when it can, else keeps today's calculation", () => {
  const { api, elements, state } = loadConsole();
  const line = elements.managerChatHairline;
  const bar = line.children[0];
  state.managerChatEvents = [{ seq: 1, turn: 1, type: "turn_end", payload: { usage: { context_fill: 0.075, context_window: 1000000 } } }];
  state.managerChatBudget = { ...BUDGET, rotate_at_tokens: 150000 };
  api.managerConsoleApplyHairline();
  assert.equal(bar.style.width, "50%");
  assert.equal(line.attrs["aria-valuenow"], "50");
  assert.equal(elements.managerChatContext.textContent, "50%");
  assert.match(line.attrs.title, /75k of 150k tokens/);
  assert.equal(line.hidden, false);
  // 20000 tokens is the smallest threshold: 75000 tokens is capped at 100.
  state.managerChatBudget = { ...BUDGET, rotate_at_tokens: 20000 };
  api.managerConsoleApplyHairline();
  assert.equal(bar.style.width, "100%");
  assert.ok(line.classList.values.has("is-blocked"));
  for (const budget of [{ ...BUDGET, rotate_at_tokens: 0 }, { ...BUDGET, rotate_at_tokens: null }, { state: "ok" }, null]) {
    state.managerChatBudget = budget;
    api.managerConsoleApplyHairline();
    assert.equal(bar.style.width, "8%", "threshold 0, missing or no budget: today's value");
    assert.equal(elements.managerChatContext.textContent, "8%");
    assert.equal(line.attrs.title, "");
  }
  // A usage without a context window cannot be measured in tokens: today's value too.
  state.managerChatBudget = { ...BUDGET, rotate_at_tokens: 150000 };
  state.managerChatEvents = [{ seq: 1, turn: 1, type: "turn_end", payload: { usage: { context_fill: 0.5 } } }];
  api.managerConsoleApplyHairline();
  assert.equal(bar.style.width, "50%");
  assert.equal(elements.managerChatContext.textContent, "50%");
  assert.equal(line.attrs.title, "");
});

// ── media/app.js: the settings row and its change handler ───────────────────────

function fakeNode(tag) {
  return {
    tag, className: "", textContent: "", value: "", type: "", placeholder: "", dataset: {}, attributes: {}, children: [],
    setAttribute(name, value) { this.attributes[name] = String(value); },
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this.children.push(node); return node; },
  };
}

function fakeCreateElement(tag, className, text) {
  const element = fakeNode(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = String(text);
  return element;
}

const ROW_START = appSource.indexOf("  const managerChatBudgetSettings = payload.manager_chat");
const ROW_END = appSource.indexOf("  // NF-2026-03005: the reviewer-launch", ROW_START);

function renderRow(managerChat) {
  assert.ok(ROW_START > 0 && ROW_END > ROW_START, "the Manager Chat budget row block must be found");
  const sections = { features: fakeNode("section") };
  new Function("payload", "sections", "createElement", "document", "state", "window", "focusManagerChatBudgetRow", appSource.slice(ROW_START, ROW_END))(
    { manager_chat: managerChat }, sections, fakeCreateElement, { createElement: fakeNode }, {}, { setTimeout: () => 0 }, () => {},
  );
  const all = [];
  const walk = (node) => { all.push(node); for (const child of node.children) walk(child); };
  for (const child of sections.features.children) walk(child);
  return all;
}

const inputOf = (nodes, key) => nodes.find((node) => node.dataset.managerChatSetting === key);

test("the settings row shows the three stored values, empty for an unset key, with one help line per field", () => {
  const nodes = renderRow({ session_limit_usd: 5, day_limit_usd: null, rotate_at_tokens: 0, repository_bound: true });
  assert.ok(nodes.some((node) => node.dataset.managerChatBudget === "true"));
  assert.equal(inputOf(nodes, "session_limit_usd").value, "5");
  assert.equal(inputOf(nodes, "day_limit_usd").value, "");
  assert.equal(inputOf(nodes, "rotate_at_tokens").value, "0");
  for (const key of ["session_limit_usd", "day_limit_usd", "rotate_at_tokens"]) {
    assert.ok(inputOf(nodes, key).attributes["aria-label"], `${key} has an aria-label`);
  }
  const help = nodes.filter((node) => node.tag === "small").map((node) => node.textContent);
  assert.equal(help.length, 3);
  assert.match(help[0], /new session/);
  assert.match(help[1], /warning and work continues in a rotated session/);
  assert.doesNotMatch(help[1], /stops/);
  for (const node of nodes) assert.ok(!("innerHTML" in node) && !("outerHTML" in node), "the row never sets markup");
  assert.deepEqual(renderRow(undefined), [], "no manager_chat block: no row");
  assert.deepEqual(renderRow({ repository_bound: false }), [], "an uninitialized repository has no row to edit");
});

test("a change on any budget input posts the three typed texts", () => {
  const header = 'elements.settingsList.addEventListener("change", (event) => {\n';
  const start = appSource.indexOf(header);
  const end = appSource.indexOf("\n});\n", start);
  assert.ok(start > 0 && end > start, "the settings change handler must be found");
  const handler = new Function("event", "elements", "vscode", "state", "setSettingsPending", "settingsControlIdentity", appSource.slice(start + header.length, end));
  const nodes = renderRow({ session_limit_usd: 5, day_limit_usd: 20, rotate_at_tokens: null, repository_bound: true });
  const settingsList = {
    querySelector(selector) {
      const match = /^\[data-manager-chat-setting="([a-z_]+)"\]$/.exec(selector);
      return match ? inputOf(nodes, match[1]) || null : null;
    },
  };
  const posted = [];
  const fire = (changed) => handler(
    { target: { closest: (selector) => (selector === "[data-manager-chat-setting]" ? changed : null) } },
    { settingsList }, { postMessage: (message) => posted.push(message) }, { featureSettings: null }, () => {}, () => "",
  );
  inputOf(nodes, "day_limit_usd").value = " abc ";
  fire(inputOf(nodes, "day_limit_usd"));
  inputOf(nodes, "session_limit_usd").value = "";
  fire(inputOf(nodes, "session_limit_usd"));
  assert.deepEqual(posted, [
    { type: "updateManagerChatSettings", session_limit_usd: "5", day_limit_usd: "abc", rotate_at_tokens: "" },
    { type: "updateManagerChatSettings", session_limit_usd: "", day_limit_usd: "abc", rotate_at_tokens: "" },
  ], "the text goes to extension.js as typed (trimmed): it decides, nothing becomes null on the way");
});

// ── media/app.js: banner and refused send ───────────────────────────────────────

function makeFakeElement(tag) {
  return {
    tag, tagName: String(tag).toUpperCase(), className: "", textContent: "", hidden: false, disabled: false, value: "", open: false,
    attrs: {}, children: [], listeners: {}, classList: { toggle() {} }, scrollTop: 0, scrollHeight: 0,
    setAttribute(name, value) { this.attrs[name] = String(value); },
    appendChild(child) { this.children.push(child); return child; },
    insertBefore(child, reference) {
      if (reference === null) { this.children.push(child); return child; }
      this.children.splice(this.children.indexOf(reference), 0, child);
      return child;
    },
    removeChild(child) { this.children.splice(this.children.indexOf(child), 1); return child; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes.length === 1 && nodes[0] && nodes[0].__isFragment ? nodes[0].children.slice() : nodes; },
    addEventListener(type, handler) { (this.listeners[type] = this.listeners[type] || []).push(handler); },
    show() { this.open = true; },
    showModal() { this.open = true; },
    close() { this.open = false; },
  };
}

function loadWebview() {
  const utilities = [
    slice(appSource, "function createElement(tag, className, text) {", "return element;\n}"),
    slice(appSource, "function asArray(value) {", "return Array.isArray(value) ? value : [];\n}"),
    slice(appSource, "function numberValue(value) {", "return Number.isFinite(parsed) ? parsed : 0;\n}"),
    slice(appSource, "function limitText(value, maxLength = 120) {", "return `${text.slice(0, Math.max(0, maxLength - 1)).trimEnd()}...`;\n}"),
    slice(appSource, "function persistState() {", "  });\n}"),
  ].join("\n");
  const constants = slice(appSource, "const MANAGER_CHAT_BACKENDS = new Set([", "]);");
  const managerChat = slice(appSource, "function showManagerChatNotice(message) {", "  showManagerChatNotice(null);\n}");
  const wiring = slice(appSource, "function applyManagerChatCollapsed(collapsed) {", "  if (state.managerChatDraft) elements.managerChatInput.value = state.managerChatDraft;\n}");
  const state = {
    featureSettings: null, managerChatSession: null, managerChatBackend: null, managerChatModel: null, managerChatModelByBackend: {},
    managerChatRunning: false, managerChatEvents: [], managerChatLastSeq: 0, managerChatPollTimer: null, managerChatPendingSends: [],
    managerChatSentHistory: [], managerChatHistoryIndex: -1, managerChatPollErrors: 0, managerChatPollNoticeFromError: false,
    managerChatHighestSeenTurn: 0, managerChatQueuePayload: null, managerChatDraft: "", managerChatCheckpoint: null, managerChatArchive: [],
  };
  const names = [
    "headerManagerChat", "managerChatDialog", "managerChatTranscript", "managerChatLatest", "managerChatAnnouncer", "managerChatNotice",
    "managerChatSummary", "managerChatBackendSelect", "managerChatModelInput", "managerChatStart", "managerChatRotate", "managerChatClose",
    "managerChatStop", "managerChatMenu", "managerChatProviderBanner", "managerChatStrip", "managerChatStripPhase", "managerChatStripAge",
    "managerChatStripQueued", "managerChatStatus", "managerChatStatusLabel", "managerChatSessionLine", "managerChatSessionSelect",
    "managerChatRenameSession", "managerChatNewSession", "managerChatSessionId", "managerChatSessionBackend", "managerChatComposer",
    "managerChatInput", "managerChatSend", "managerChatAttach", "managerChatFile", "managerChatAttachments", "headerManagerChatValue",
    "headerManagerChatDetail", "managerChatBudget",
  ];
  const elements = Object.fromEntries(names.map((name) => [name, makeFakeElement("div")]));
  Object.assign(elements.managerChatDialog, { open: true });
  Object.assign(elements.managerChatFile, { files: [], click() {} });
  for (const name of ["managerChatNotice", "managerChatProviderBanner", "managerChatStrip", "managerChatAttachments"]) elements[name].hidden = true;
  const posts = [];
  const context = {
    document: {
      addEventListener() {},
      createElement: (tag) => makeFakeElement(tag),
      createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
      createDocumentFragment: () => ({ __isFragment: true, children: [], appendChild(child) { this.children.push(child); return child; } }),
    },
    window: { requestAnimationFrame: (fn) => { fn(); return 1; }, setTimeout: () => 1, clearTimeout: () => {}, prompt: () => "", confirm: () => true },
    vscode: { postMessage: (message) => posts.push(message), setState: () => {}, getState: () => undefined },
    state, elements, MANAGER_CHAT_POLL_MS: 1500, TextEncoder,
  };
  vm.createContext(context);
  vm.runInContext(
    `"use strict";\n${utilities}\n${constants}\n${consoleSource}\n${managerChat}\n${wiring}\n` +
      "this.api = { renderManagerChatStatus, renderManagerChatAction, managerChatLocalEcho };",
    context,
  );
  return { api: context.api, state, elements, posts };
}

const SESSION = "mls-" + "1".repeat(32);
const statusOf = (extra) => ({ ok: true, running: false, session: { session_id: SESSION, backend_id: "codex_cli", model: "gpt-x" }, send_queue: [], ...extra });

test("a reached day limit leaves the composer enabled, shows no banner and no sentence, and only warns in the header chip", () => {
  const { api, elements } = loadWebview();
  const chipClasses = new Set();
  elements.managerChatBudget.classList = { toggle(name, on) { on ? chipClasses.add(name) : chipClasses.delete(name); } };
  api.renderManagerChatStatus(statusOf({ budget: { ...BUDGET, state: "reached" } }));
  assert.equal(elements.managerChatBudget.textContent, "$1.24 / $5 · today $8.10 / $20", "the status payload feeds the header");
  assert.ok(chipClasses.has("is-warn"), "the chip shows the warning state");
  assert.match(elements.managerChatBudget.attrs.title, /\$8\.10 of \$20 spent today/, "the tooltip names spent and limit");
  assert.equal(elements.managerChatProviderBanner.hidden, true, "no banner");
  assert.equal(elements.managerChatProviderBanner.textContent, "");
  assert.equal(elements.managerChatInput.disabled, false, "the composer stays usable");
  assert.equal(elements.managerChatSend.disabled, false);
  // A wake that an older runtime still parks on the budget is no banner either.
  api.renderManagerChatStatus(statusOf({ wake: { parked_reason: "budget" }, budget: { ...BUDGET, state: "reached" } }));
  assert.equal(elements.managerChatProviderBanner.hidden, true);
  assert.equal(elements.managerChatProviderBanner.textContent, "");
  api.renderManagerChatStatus(statusOf({ budget: { ...BUDGET, state: "ok" } }));
  assert.ok(!chipClasses.has("is-warn"), "the warning leaves with the limit");
});

test("no panel text says that the chat or a turn stopped or will stop because of a budget or limit", () => {
  for (const [name, source] of [["app.js", appSource], ["manager_console.js", consoleSource]]) {
    assert.ok(!source.includes("Today's Manager Chat limit is reached"), `${name}: no refusal sentence`);
    assert.ok(!source.includes("manager_day_budget_reached"), `${name}: no refusal code`);
    assert.ok(!source.includes("managerChatBudgetRefused"), `${name}: no refused state`);
    assert.ok(!/stopped by the budget limit/.test(source), `${name}: no budget stop text`);
    assert.ok(!/chat stops until/.test(source), `${name}: no stop promise`);
  }
  assert.match(appSource, /work continues in a rotated session/);
});

test("a wake parked for another cause and other refusals keep their notice", () => {
  const { api, state, elements } = loadWebview();
  api.renderManagerChatStatus(statusOf({ wake: { parked_reason: "backoff" } }));
  assert.equal(elements.managerChatProviderBanner.hidden, true);
  state.managerChatPendingSends.push({ text: "hello", images: [], clientId: "local-2", wasRunning: false });
  api.renderManagerChatAction("send", { ok: false, error: "manager_turn_in_progress" });
  assert.equal(elements.managerChatNotice.textContent, "A manager turn is already running.");
  assert.equal(elements.managerChatProviderBanner.hidden, true);
});

test("a status without a budget (older runtime) shows nothing new and breaks nothing", () => {
  const { api, state, elements } = loadWebview();
  api.renderManagerChatStatus(statusOf({ budget: BUDGET }));
  assert.equal(elements.managerChatBudget.hidden, false);
  api.renderManagerChatStatus(statusOf({}));
  assert.equal(state.managerChatBudget, null);
  assert.equal(elements.managerChatBudget.hidden, true);
  assert.equal(elements.managerChatBudget.textContent, "");
});

// ── extension.js: allowlist, switch, reader and writer ──────────────────────────

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const fakeVscode = {
  workspace: { workspaceFolders: [], getConfiguration: () => ({ get: (_key, fallback) => fallback }) },
  window: { showErrorMessage: () => {}, setStatusBarMessage: () => {}, showInputBox: async () => undefined },
  commands: { registerCommand: () => ({ dispose: () => {} }) },
};
const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let internals;
try {
  delete require.cache[extensionPath];
  internals = require(extensionPath).__testInternals;
} finally {
  Module._load = originalLoad;
}
const {
  bindActiveRepoIdentityForTest, handleInboundMessage, pushSettings, updateManagerChatSettings, updateTimeoutSettings,
  MANAGER_CHAT_SETTING_SCHEMA_ID, MANAGER_CHAT_SETTING_PARTS, MANAGER_CHAT_SETTING_MAX_BYTES,
  MANAGER_CHAT_LIMIT_USD_MIN, MANAGER_CHAT_LIMIT_USD_MAX, MANAGER_CHAT_ROTATE_MIN, MANAGER_CHAT_ROTATE_MAX,
} = internals;

const REPO_ID = `repo_${"0123456789abcdef".repeat(2)}`;
const client = { callTool: async () => ({ ok: true, revision: 7, features: { context_graph: true } }) };

function initializeRepo(root) {
  fs.mkdirSync(path.join(root, ".aiworkhub"), { recursive: true });
  fs.writeFileSync(path.join(root, ".aiworkhub", "project.json"), JSON.stringify({
    schema_id: "aiworkhub.project_manifest.v1", manifest_version: 1, layout_version: 1, repo_id: REPO_ID, repo_name: "budget",
    layout: {
      durable: { tasking: "tasking", source_graph: "source_graph", sessions: "sessions", memory: "memory", kb: "kb", config: "config" },
      runtime: { path: "runtime", durable: false, ignored: true },
    },
  }));
  return { root, repoId: REPO_ID };
}

async function withRepo(body, { initialized = true } = {}) {
  const sandbox = fs.mkdtempSync(path.join(os.tmpdir(), "nf03156-budget-"));
  try {
    const root = path.join(sandbox, "repo");
    const repo = initialized ? initializeRepo(root) : (fs.mkdirSync(root, { recursive: true }), { root, repoId: REPO_ID });
    bindActiveRepoIdentityForTest(repo);
    return await body(root);
  } finally {
    bindActiveRepoIdentityForTest(null);
    fs.rmSync(sandbox, { recursive: true, force: true });
  }
}

function makeView() {
  const posted = [];
  return { posted, snapshotInFlight: null, bindClient() {}, stillBoundTo: () => true, postMessage: (message) => posted.push(JSON.parse(JSON.stringify(message))) };
}

const fileOf = (root) => path.join(root, ...MANAGER_CHAT_SETTING_PARTS);
const readFile = (root) => JSON.parse(fs.readFileSync(fileOf(root), "utf8"));
const writeFile = (root, payload) => {
  fs.mkdirSync(path.dirname(fileOf(root)), { recursive: true });
  fs.writeFileSync(fileOf(root), typeof payload === "string" ? payload : JSON.stringify(payload));
};
const errorsOf = (view) => view.posted.filter((message) => message.type === "error").map((message) => message.message);
const lastBlock = (view) => {
  const sent = view.posted.filter((message) => message.payload && message.payload.manager_chat);
  assert.ok(sent.length, "the settings payload must carry the manager_chat block");
  return sent[sent.length - 1].payload.manager_chat;
};

test("the message type is in the allowlist and handled by the switch", () => {
  const allowlist = extSource.match(/const ALLOWED_INBOUND_MESSAGE_TYPES = new Set\(\[([\s\S]*?)\]\);/);
  assert.ok(allowlist && allowlist[1].includes('  "updateManagerChatSettings",\n'));
  assert.ok(extSource.includes(
    '    case "updateManagerChatSettings":\n      updateManagerChatSettings(view, message.session_limit_usd, message.day_limit_usd, message.rotate_at_tokens);\n      break;',
  ));
  const view = makeView();
  handleInboundMessage(view, { type: "updateManagerChatSettings", session_limit_usd: "0.5", day_limit_usd: "", rotate_at_tokens: "" });
  assert.equal(view.posted.length, 1, "routed for real: the invalid update is answered at once");
  assert.match(view.posted[0].message, /^invalid_manager_chat_settings_update: session_limit_usd must be empty or 1 to 100000$/);
  handleInboundMessage(view, { type: "updateManagerChatSetting", session_limit_usd: "0.5" });
  assert.equal(view.posted.length, 1, "an unregistered type is dropped");
});

test("the Python reader's file name, schema_id and bounds are the same", () => {
  const pyString = (name) => {
    const match = new RegExp(`^${name}\\s*(?::[^=]+)?=\\s*"([^"]*)"`, "m").exec(pythonSource);
    assert.ok(match, `${name} must be found in manager_chat_budget.py`);
    return match[1];
  };
  const pyNumber = (name) => {
    const match = new RegExp(`^${name}\\s*=\\s*([0-9_]+)\\s*$`, "m").exec(pythonSource);
    assert.ok(match, `${name} must be found in manager_chat_budget.py`);
    return Number(match[1].replace(/_/g, ""));
  };
  const pathMatch = /^SETTING_PATH[^=]*=\s*\(([^)]*)\)/m.exec(pythonSource);
  assert.ok(pathMatch, "SETTING_PATH must be found");
  assert.deepEqual([...MANAGER_CHAT_SETTING_PARTS], [...pathMatch[1].matchAll(/"([^"]+)"/g)].map((match) => match[1]));
  assert.equal(MANAGER_CHAT_SETTING_SCHEMA_ID, pyString("SETTING_SCHEMA_ID"));
  assert.equal(MANAGER_CHAT_SETTING_MAX_BYTES, pyNumber("SETTING_MAX_BYTES"));
  assert.equal(MANAGER_CHAT_LIMIT_USD_MIN, pyNumber("MIN_LIMIT_USD"));
  assert.equal(MANAGER_CHAT_LIMIT_USD_MAX, pyNumber("MAX_LIMIT_USD"));
  assert.equal(MANAGER_CHAT_ROTATE_MIN, pyNumber("MIN_ROTATE_AT_TOKENS"));
  assert.equal(MANAGER_CHAT_ROTATE_MAX, pyNumber("MAX_ROTATE_AT_TOKENS"));
  const keys = /^LIMIT_KEYS\s*=\s*\(([^)]*)\)/m.exec(pythonSource);
  assert.deepEqual([...keys[1].matchAll(/"([^"]+)"/g)].map((match) => match[1]), ["session_limit_usd", "day_limit_usd"]);
  assert.equal(pyString("ROTATE_KEY"), "rotate_at_tokens");
});

test("Save writes exactly the three keys plus schema_id, removes a cleared key and keeps unknown keys", async () => {
  await withRepo(async (root) => {
    let view = makeView();
    await updateManagerChatSettings(view, "5", "20", "150000", { client });
    assert.deepEqual(errorsOf(view), []);
    assert.deepEqual(readFile(root), { schema_id: "aiworkhub.manager_chat_settings.v1", session_limit_usd: 5, day_limit_usd: 20, rotate_at_tokens: 150000 });
    assert.deepEqual(lastBlock(view), { session_limit_usd: 5, day_limit_usd: 20, rotate_at_tokens: 150000, repository_bound: true });
    assert.ok(view.posted.some((message) => message.type === "notification" && /Manager Chat budget saved/.test(message.message)));
    assert.deepEqual(fs.readdirSync(path.dirname(fileOf(root))).sort(), ["manager_chat.json"], "no temp file is left behind");

    // An empty field removes its key; 0 turns the rotation off and is kept as 0; unknown keys stay.
    writeFile(root, { schema_id: "aiworkhub.manager_chat_settings.v1", session_limit_usd: 5, day_limit_usd: 20, rotate_at_tokens: 150000, note: { keep: [1, 2] }, tail: null });
    view = makeView();
    await updateManagerChatSettings(view, "", 7.5, "0", { client });
    assert.deepEqual(readFile(root), { schema_id: "aiworkhub.manager_chat_settings.v1", day_limit_usd: 7.5, rotate_at_tokens: 0, note: { keep: [1, 2] }, tail: null });
    assert.deepEqual(lastBlock(view), { session_limit_usd: null, day_limit_usd: 7.5, rotate_at_tokens: 0, repository_bound: true });

    // Everything empty: only the schema_id and the foreign keys remain.
    view = makeView();
    await updateManagerChatSettings(view, null, "  ", "", { client });
    assert.deepEqual(readFile(root), { schema_id: "aiworkhub.manager_chat_settings.v1", note: { keep: [1, 2] }, tail: null });
  });
});

test("an invalid value is refused with a message and the file is not touched", async () => {
  await withRepo(async (root) => {
    const original = JSON.stringify({ schema_id: "aiworkhub.manager_chat_settings.v1", session_limit_usd: 5, extra: true });
    writeFile(root, original);
    const refused = [
      [0.5, "", "", "session_limit_usd"],
      ["", -1, "", "day_limit_usd"],
      ["abc", "", "", "session_limit_usd"],
      ["", "5 dollars", "", "day_limit_usd"],
      [100001, "", "", "session_limit_usd"],
      ["", "", 100, "rotate_at_tokens"],
      ["", "", "19999", "rotate_at_tokens"],
      ["", "", 1000001, "rotate_at_tokens"],
      ["", "", 25000.5, "rotate_at_tokens"],
      [undefined, "", "", "session_limit_usd"],
      [{}, "", "", "session_limit_usd"],
      [Number.NaN, "", "", "session_limit_usd"],
    ];
    for (const [session, day, rotate, field] of refused) {
      const view = makeView();
      await updateManagerChatSettings(view, session, day, rotate, { client });
      assert.equal(view.posted.length, 1, `${String(session)}/${String(day)}/${String(rotate)} posts one refusal and nothing else`);
      assert.match(view.posted[0].message, new RegExp(`^invalid_manager_chat_settings_update: ${field} must be empty`));
      assert.equal(fs.readFileSync(fileOf(root), "utf8"), original, "the file is byte-identical");
    }
    for (const [session, day, rotate] of [[1, 100000, 20000], ["1", "100000", "1000000"], [1, "", 0]]) {
      const view = makeView();
      await updateManagerChatSettings(view, session, day, rotate, { client });
      assert.deepEqual(errorsOf(view), [], `${session}/${day}/${rotate} is within the bounds`);
    }
  });
});

test("a repository that is not initialized gets the same refusal as the timeouts row, and a malformed file is never overwritten", async () => {
  await withRepo(async (root) => {
    const timeouts = makeView();
    await updateTimeoutSettings(timeouts, 300, 300, { client });
    const budget = makeView();
    await updateManagerChatSettings(budget, "5", "", "", { client });
    const tail = (view) => errorsOf(view)[0].split(": ").slice(1).join(": ");
    assert.equal(tail(timeouts), "repository_uninitialized");
    assert.equal(tail(budget), "repository_uninitialized");
    assert.match(errorsOf(budget)[0], /^manager_chat_settings_update_failed: /);
    assert.ok(!fs.existsSync(path.join(root, ".aiworkhub")), "nothing is bootstrapped");
  }, { initialized: false });
  await withRepo(async (root) => {
    writeFile(root, "{ not json");
    const view = makeView();
    await updateManagerChatSettings(view, "5", "", "", { client });
    assert.match(errorsOf(view)[0], /^manager_chat_settings_update_failed: existing_invalid_json$/);
    assert.equal(fs.readFileSync(fileOf(root), "utf8"), "{ not json");
  });
});

test("the settings payload reads the file as the Python reader judges it", async () => {
  await withRepo(async (root) => {
    const read = async () => {
      const view = makeView();
      await pushSettings(view, { client });
      return lastBlock(view);
    };
    const unset = { session_limit_usd: null, day_limit_usd: null, rotate_at_tokens: null, repository_bound: true };
    assert.deepEqual(await read(), unset);
    writeFile(root, { schema_id: "aiworkhub.manager_chat_settings.v1", session_limit_usd: 0.5, day_limit_usd: 12, rotate_at_tokens: 100 });
    assert.deepEqual(await read(), { ...unset, day_limit_usd: 12 }, "one invalid key never drops the others");
    writeFile(root, { schema_id: "foreign.v1", session_limit_usd: 5 });
    assert.deepEqual(await read(), unset, "a foreign schema reads as unset");
    writeFile(root, " ".repeat(MANAGER_CHAT_SETTING_MAX_BYTES + 1));
    assert.deepEqual(await read(), unset, "an oversized file reads as unset");
  });
  await withRepo(async () => {
    const view = makeView();
    await pushSettings(view, { client });
    assert.equal(lastBlock(view).repository_bound, false, "an uninitialized repository has no row to edit");
  }, { initialized: false });
});
