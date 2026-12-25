"use strict";

// NF-2026-03134: the modern dashboard view beside the classic one. The real
// getHtmlForWebview output is parsed into small DOM fakes and the real
// media/modern.js runs against it in node:vm (there is no jsdom). The fakes
// model the browser behaviour the view depends on: a native showModal that
// throws on an open dialog, a close event that arrives late, and click
// dispatch with a capture phase through every ancestor.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const Module = require("node:module");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const extensionRoot = path.resolve(__dirname, "..");
const extensionPath = path.join(extensionRoot, "extension.js");
const modernSource = fs.readFileSync(path.join(extensionRoot, "media", "modern.js"), "utf8");
const modernCss = fs.readFileSync(path.join(extensionRoot, "media", "modern.css"), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
const appCss = fs.readFileSync(path.join(extensionRoot, "media", "app.css"), "utf8");

function mockUri(fsPath, query = "") {
  return {
    fsPath,
    query,
    with(changes) { return mockUri(changes.fsPath || fsPath, changes.query ?? query); },
    toString() { return `vscode-webview-resource:${fsPath}${query ? `?${query}` : ""}`; },
  };
}

const fakeVscode = {
  workspace: { workspaceFolders: [], getConfiguration: () => ({ get: () => 10000, inspect: () => ({}) }) },
  window: { createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }) },
  Uri: { joinPath: (...parts) => mockUri(path.join(...parts.map((part) => part.fsPath || part))) },
  ViewColumn: { Active: 1 },
  ConfigurationTarget: { Global: 1 },
};

const originalLoad = Module._load;
Module._load = function patchedLoad(request, parent, isMain) {
  if (request === "vscode") return fakeVscode;
  return originalLoad.call(this, request, parent, isMain);
};
let extension;
try {
  extension = require(extensionPath);
} finally {
  Module._load = originalLoad;
}
const internals = extension.__testInternals;
const webview = { cspSource: "https://example.vscode-cdn.net", asWebviewUri: (uri) => uri };
const extensionUri = { fsPath: extensionRoot };
const htmlFor = (view) => internals.getHtmlForWebview(webview, extensionUri, view);

// ── Minimal DOM fakes ──────────────────────────────────────────────────────
function selectorParts(selector) {
  return selector.match(/#[\w-]+|\.[\w-]+|\[[^\]]+\]|^[a-zA-Z][\w-]*/g) || [];
}

function matches(el, selector) {
  if (!(el instanceof FakeElement)) return false;
  const parts = selectorParts(selector.trim());
  return parts.length > 0 && parts.every((part) => {
    if (part[0] === "#") return el.id === part.slice(1);
    if (part[0] === ".") return el.classList.contains(part.slice(1));
    if (part[0] === "[") {
      const inner = part.slice(1, -1);
      const eq = inner.indexOf("=");
      if (eq === -1) return el.hasAttribute(inner);
      return el.getAttribute(inner.slice(0, eq)) === inner.slice(eq + 1).replace(/^["']|["']$/g, "");
    }
    return el.tagName === part.toUpperCase();
  });
}

function walk(root, out = []) {
  for (const child of root.children) {
    out.push(child);
    walk(child, out);
  }
  return out;
}

class FakeClassList {
  constructor(el) { this.el = el; }
  get set() { return new Set((this.el.getAttribute("class") || "").split(/\s+/).filter(Boolean)); }
  write(set) { this.el.setAttribute("class", Array.from(set).join(" ")); }
  add(...names) { const set = this.set; names.forEach((n) => set.add(n)); this.write(set); }
  remove(...names) { const set = this.set; names.forEach((n) => set.delete(n)); this.write(set); }
  contains(name) { return this.set.has(name); }
  toggle(name, force) {
    const next = force === undefined ? !this.contains(name) : Boolean(force);
    if (next) this.add(name);
    else this.remove(name);
    return next;
  }
}

class FakeElement {
  constructor(doc, tag) {
    this.ownerDocument = doc;
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = new Map();
    this.listeners = [];
    this.text = "";
    this.classList = new FakeClassList(this);
    this.style = {};
  }
  get id() { return this.getAttribute("id") || ""; }
  set id(value) { this.setAttribute("id", value); }
  get className() { return this.getAttribute("class") || ""; }
  set className(value) { this.setAttribute("class", value); }
  get hidden() { return this.hasAttribute("hidden"); }
  set hidden(value) { if (value) this.setAttribute("hidden", ""); else this.removeAttribute("hidden"); }
  get open() { return this.hasAttribute("open"); }
  set open(value) { if (value) this.setAttribute("open", ""); else this.removeAttribute("open"); }
  get type() { return this.getAttribute("type") || ""; }
  set type(value) { this.setAttribute("type", value); }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this.text + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this.text = String(value);
  }
  setAttribute(name, value) { this.attrs.set(String(name).toLowerCase(), String(value)); }
  getAttribute(name) { const key = String(name).toLowerCase(); return this.attrs.has(key) ? this.attrs.get(key) : null; }
  hasAttribute(name) { return this.attrs.has(String(name).toLowerCase()); }
  removeAttribute(name) { this.attrs.delete(String(name).toLowerCase()); }
  appendChild(node) { return this.insertBefore(node, null); }
  insertBefore(node, ref) {
    if (ref && ref.parentNode !== this) throw new Error("NotFoundError: reference is not a child");
    if (node.contains(this)) throw new Error("HierarchyRequestError");
    if (node.parentNode) node.parentNode.children.splice(node.parentNode.children.indexOf(node), 1);
    const index = ref ? this.children.indexOf(ref) : this.children.length;
    this.children.splice(index, 0, node);
    node.parentNode = this;
    return node;
  }
  contains(node) {
    for (let cur = node; cur; cur = cur.parentNode) if (cur === this) return true;
    return false;
  }
  closest(selector) {
    for (let cur = this; cur instanceof FakeElement; cur = cur.parentNode) if (matches(cur, selector)) return cur;
    return null;
  }
  querySelectorAll(selector) { return walk(this).filter((el) => matches(el, selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  addEventListener(type, handler, options) {
    this.listeners.push({ type, handler, capture: options === true || Boolean(options && options.capture) });
  }
  click() { return dispatch(this, "click"); }
  focus() {}
  replaceChildren(...nodes) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this.text = "";
    nodes.forEach((node) => this.appendChild(node));
  }
  show() { this.open = true; }
  showModal() {
    if (this.open) throw new Error("InvalidStateError: the dialog is already open");
    this.open = true;
  }
  close() {
    if (!this.open) return;
    this.open = false;
    this.ownerDocument.pendingCloses.push(this);
  }
}

class FakeDocument {
  constructor() {
    this.root = new FakeElement(this, "#document");
    this.listeners = [];
    this.pendingCloses = [];
  }
  get documentElement() { return this.root.children.find((el) => el.tagName === "HTML"); }
  get body() { return this.documentElement.children.find((el) => el.tagName === "BODY"); }
  createElement(tag) { return new FakeElement(this, tag); }
  createElementNS(namespace, tag) { return new FakeElement(this, tag); }
  getElementById(id) { return walk(this.root).find((el) => el.id === id) || null; }
  querySelectorAll(selector) { return this.root.querySelectorAll(selector); }
  querySelector(selector) { return this.root.querySelector(selector); }
  addEventListener(type, handler, options) { FakeElement.prototype.addEventListener.call(this, type, handler, options); }
  // The close event of a dialog arrives as a later task, as in a browser.
  flushCloses() {
    while (this.pendingCloses.length) dispatch(this.pendingCloses.shift(), "close");
  }
}

function dispatch(target, type, extra = {}) {
  const doc = target.ownerDocument;
  const event = Object.assign({
    type, target, defaultPrevented: false, stopped: false, immediate: false,
    stopPropagation() { this.stopped = true; },
    stopImmediatePropagation() { this.stopped = true; this.immediate = true; },
    preventDefault() { this.defaultPrevented = true; },
  }, extra);
  const ancestors = [];
  for (let cur = target.parentNode; cur && cur !== doc.root; cur = cur.parentNode) ancestors.unshift(cur);
  const run = (node, phase) => {
    for (const entry of node.listeners.slice()) {
      if (entry.type !== type || (phase === "capture" && !entry.capture) || (phase === "bubble" && entry.capture)) continue;
      entry.handler.call(node, event);
      if (event.immediate) return;
    }
  };
  const steps = [[doc, "capture"], ...ancestors.map((n) => [n, "capture"]), [target, "capture"], [target, "bubble"],
    ...ancestors.slice().reverse().map((n) => [n, "bubble"]), [doc, "bubble"]];
  for (let i = 0; i < steps.length; i += 1) {
    run(steps[i][0], steps[i][1]);
    const next = steps[i + 1];
    if (event.stopped && !(next && next[0] === steps[i][0])) break;
  }
  return event;
}

const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"]);

function parseHtml(html) {
  const doc = new FakeDocument();
  const stack = [doc.root];
  const tagRe = /<!--[\s\S]*?-->|<!doctype[^>]*>|<\/([a-zA-Z][\w-]*)\s*>|<([a-zA-Z][\w-]*)((?:\s+[^\s=/>]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*(\/?)>/gi;
  let last = 0;
  let m;
  while ((m = tagRe.exec(html))) {
    stack[stack.length - 1].text += html.slice(last, m.index).trim();
    last = tagRe.lastIndex;
    if (m[1]) {
      const name = m[1].toUpperCase();
      for (let i = stack.length - 1; i > 0; i -= 1) {
        if (stack[i].tagName === name) { stack.length = i; break; }
      }
      continue;
    }
    if (!m[2]) continue;
    const el = doc.createElement(m[2]);
    const attrRe = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
    let a;
    while ((a = attrRe.exec(m[3] || ""))) el.setAttribute(a[1], a[2] ?? a[3] ?? a[4] ?? "");
    stack[stack.length - 1].appendChild(el);
    if (el.tagName === "SCRIPT") {
      // Script text is raw: the inline source holds markup strings with ids.
      const end = html.indexOf("</script>", tagRe.lastIndex);
      tagRe.lastIndex = end + "</script>".length;
      last = tagRe.lastIndex;
      continue;
    }
    if (!VOID_TAGS.has(m[2].toLowerCase()) && !m[4]) stack.push(el);
  }
  return doc;
}

function idCounts(doc) {
  const counts = new Map();
  for (const el of walk(doc.root)) if (el.id) counts.set(el.id, (counts.get(el.id) || 0) + 1);
  return counts;
}

// Boots the modern view the way the webview does: the inline foundation
// script has bound its backdrop close before modern.js; app.js binds the
// close buttons and its own backdrop closes after it.
function bootModern() {
  const doc = parseHtml(htmlFor("modern"));
  const before = new Map(walk(doc.root).filter((el) => el.id).map((el) => [el.id, el]));
  const foundation = doc.getElementById("coding-foundation-dialog");
  foundation.addEventListener("click", (event) => { if (event.target === foundation) foundation.close(); });
  // The window the extension posts snapshots to: deliver() sends one "message" event.
  const win = {
    listeners: [],
    addEventListener(type, handler) { this.listeners.push({ type, handler }); },
    deliver(data) {
      for (const entry of this.listeners.filter((item) => item.type === "message")) entry.handler({ type: "message", data });
    },
  };
  doc.defaultView = win;
  vm.runInNewContext(modernSource, { document: doc });
  for (const button of doc.querySelectorAll("[data-close-dialog]")) {
    button.addEventListener("click", () => doc.getElementById(button.getAttribute("data-close-dialog")).close());
  }
  for (const dialog of doc.querySelectorAll("dialog")) {
    dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
  }
  return { doc, before, win };
}

const normalizeNonce = (html) => html.replace(/nonce-[^']+'/g, "nonce-X'").replace(/nonce="[^"]*"/g, 'nonce="X"');

// ── Host side ──────────────────────────────────────────────────────────────
test("with no stored choice the page is the classic one plus only the New view button", () => {
  internals.bindExtensionContextForTest(null);
  const html = internals.getHtmlForWebview(webview, extensionUri);
  assert.doesNotMatch(html, /modern\.js|modern\.css/);
  const toggles = html.match(/<button[^>]*id="dashboard-view-toggle"[^>]*>[^<]*<\/button>/g) || [];
  assert.equal(toggles.length, 1, "exactly one view toggle");
  assert.match(toggles[0], /data-view-target="modern"/);
  assert.match(toggles[0], />New view<\/button>$/);
  assert.match(html, /aria-expanded="true">Hide status<\/button>\s*<button class="primary-button" id="dashboard-view-toggle"/);
  assert.equal(normalizeNonce(html), normalizeNonce(htmlFor("classic")));

  // ONE markup: modern differs only by its two assets and the toggle label.
  const modern = normalizeNonce(htmlFor("modern"));
  const stripped = modern
    .replace(/\n<link rel="stylesheet" href="[^"]*modern\.css\?v=[a-f0-9]{16}">/, "")
    .replace(/\n {2}<script nonce="X" src="[^"]*modern\.js\?v=[a-f0-9]{16}"><\/script>/, "")
    .replace('data-view-target="classic" title="Switch the dashboard layout">Classic view<',
      'data-view-target="modern" title="Switch the dashboard layout">New view<');
  assert.notEqual(stripped, modern);
  assert.equal(stripped, normalizeNonce(html));
});

test("the modern assets load in order with the page nonce", () => {
  const html = htmlFor("modern");
  const nonces = new Set(Array.from(html.matchAll(/nonce="([^"]+)"/g), (m) => m[1]));
  assert.equal(nonces.size, 1, "one nonce for every script");
  const at = (re) => html.search(re);
  assert.ok(at(/href="[^"]*manager_console\.css/) < at(/href="[^"]*modern\.css/), "modern.css after manager_console.css");
  const inlineEnd = html.indexOf("</script>");
  const modernJs = at(/<script nonce="[^"]+" src="[^"]*modern\.js/);
  assert.ok(inlineEnd < modernJs, "modern.js after the inline foundation script");
  assert.ok(modernJs < at(/src="[^"]*manager_console\.js/), "modern.js before manager_console.js");
  assert.ok(at(/src="[^"]*manager_console\.js/) < at(/src="[^"]*app\.js/), "app.js stays last");
  assert.match(html, /data-view-target="classic"[^>]*>Classic view<\/button>/);
});

test("the stored choice is read from globalState, guarded, and survives a reload", () => {
  const key = internals.DASHBOARD_VIEW_STATE_KEY;
  try {
    internals.bindExtensionContextForTest({ globalState: { get: (name, fallback) => (name === key ? "modern" : fallback) } });
    assert.match(internals.getHtmlForWebview(webview, extensionUri), /modern\.js/);
    internals.bindExtensionContextForTest({ globalState: { get: () => "dark" } });
    assert.doesNotMatch(internals.getHtmlForWebview(webview, extensionUri), /modern\.js/);
    internals.bindExtensionContextForTest({});
    assert.doesNotMatch(internals.getHtmlForWebview(webview, extensionUri), /modern\.js/);
  } finally {
    internals.bindExtensionContextForTest(null);
  }
  assert.equal(internals.storedDashboardView(null), "classic");
  assert.equal(internals.storedDashboardView({ globalState: { get: () => "classic" } }), "classic");
  // openDashboardCommand and reviveDashboardPanel render without an override,
  // so the stored choice applies to both.
  const source = fs.readFileSync(extensionPath, "utf8");
  assert.equal((source.match(/ownedPanel\.webview\.html = getHtmlForWebview\(ownedPanel\.webview, extensionUri\);/g) || []).length, 2);
  assert.match(source, /panel\.webview\.html = getHtmlForWebview\(panel\.webview, extensionUri\);/);
});

test("setDashboardView is allowed, validated, stored and re-renders the panel at once", () => {
  const source = fs.readFileSync(extensionPath, "utf8");
  const allow = source.match(/const ALLOWED_INBOUND_MESSAGE_TYPES = new Set\(\[([\s\S]*?)\]\);/)[1];
  assert.match(allow, /"setDashboardView"/);
  const key = internals.DASHBOARD_VIEW_STATE_KEY;
  const store = new Map();
  const updates = [];
  const context = {
    extensionUri,
    globalState: {
      get: (name, fallback) => (store.has(name) ? store.get(name) : fallback),
      update: (name, value) => { updates.push([name, value]); store.set(name, value); return Promise.resolve(); },
    },
  };
  const view = {};
  const panel = { __aiworkhubViewState: view, webview: { ...webview, html: "" } };
  assert.equal(internals.applyDashboardViewChoice("modern", context, panel, view), "modern");
  assert.deepEqual(updates, [[key, "modern"]]);
  assert.match(panel.webview.html, /modern\.js/);
  const rendered = panel.webview.html;
  for (const bad of ["Modern", "", null, undefined, 7, "dark", {}]) {
    assert.equal(internals.applyDashboardViewChoice(bad, context, panel, view), null);
  }
  assert.equal(updates.length, 1, "refused values are never stored");
  assert.equal(panel.webview.html, rendered, "refused values never re-render");
  try {
    internals.bindExtensionContextForTest(context);
    assert.match(internals.getHtmlForWebview(webview, extensionUri), /modern\.js/, "choice survives a reload");
    internals.handleInboundMessage(view, { type: "setDashboardView", view: "classic" });
    assert.deepEqual(updates.at(-1), [key, "classic"]);
    internals.handleInboundMessage(view, { type: "setDashboardView", view: "sideways" });
    assert.equal(updates.length, 2);
  } finally {
    internals.bindExtensionContextForTest(null);
  }
  // A panel owned by another controller is not rewritten; no globalState is fine.
  const other = { __aiworkhubViewState: {}, webview: { ...webview, html: "kept" } };
  assert.equal(internals.applyDashboardViewChoice("modern", context, other, view), "modern");
  assert.equal(other.webview.html, "kept");
  const bare = { __aiworkhubViewState: view, webview: { ...webview, html: "" } };
  assert.equal(internals.applyDashboardViewChoice("classic", { extensionUri }, bare, view), "classic");
  assert.doesNotMatch(bare.webview.html, /modern\.js/);
  assert.match(bare.webview.html, />New view<\/button>/);
});

test("the view toggle posts only setDashboardView with an allowed value", () => {
  assert.match(internals.codingFoundationDashboardSource(), /bindDashboardViewToggle\(document, null, \["classic","modern"\]\);/);
  const doc = parseHtml(htmlFor("classic"));
  const posts = [];
  const host = { acquireVsCodeApi: () => ({ postMessage: (message) => posts.push(message) }) };
  assert.equal(internals.bindDashboardViewToggle(doc, host, internals.DASHBOARD_VIEWS), true);
  const toggle = doc.getElementById("dashboard-view-toggle");
  toggle.click();
  assert.deepEqual(posts, [{ type: "setDashboardView", view: "modern" }]);
  toggle.setAttribute("data-view-target", "bogus");
  toggle.click();
  assert.equal(posts.length, 1);
  assert.equal(internals.bindDashboardViewToggle({ getElementById: () => null }, host, internals.DASHBOARD_VIEWS), false);
});

// ── Webview side ───────────────────────────────────────────────────────────
const ELEMENT_MAP = {
  ".modern-topbar": ["repo-label", "connection-state", "last-sync", "auto-refresh", "refresh-interval", "refresh-button",
    "dashboard-view-toggle"],
  ".modern-health": ["header-storage", "header-source-graph", "header-context-graph", "header-preflight"],
  ".modern-coordination": ["identity-alert", "identity-info", "identity-manager-check", "identity-route-check",
    "identity-callback-check", "callback-observability", "wave-mini-roadmap-info"],
  ".modern-nav": ["header-needfix", "header-roadmap", "header-mail", "header-history", "header-session-manager",
    "header-ai-memory", "header-kb", "open-sessions", "open-ai-memory", "open-kb", "header-development-rules",
    "header-skills", "header-tool-recipes", "header-semantic-edit-coverage", "open-system-log", "open-operations",
    "open-tool-use", "open-settings", "modern-nav-tasks"],
  "#modern-tasks-page": ["metric-active", "metric-pending", "metric-processing", "metric-review", "metric-blocked",
    "metric-stale", "metric-accepted", "metric-rejected", "metric-archived", "metric-superseded", "metric-finished",
    "metric-tokens", "metric-cost", "wave-mini-roadmap-info", "wave-mini-roadmap-content", "filtered-count",
    "status-filters", "task-search", "topic-filter", "runner-filter", "sort-order", "task-table", "table-empty",
    "table-loading"],
  ".modern-notices": ["source-alert", "offline-alert", "reload-alert", "uninitialized-alert", "owner-escalation-alert"],
  ".modern-bottom": ["last-system-log", "open-needfix", "open-roadmap", "open-history", "extension-version", "mcp-runtime-version"],
  ".modern-pane[data-pane=\"details\"]": ["detail-heading", "detail-status", "detail-content", "detail-live-output-block"],
  ".modern-pane[data-pane=\"chat\"]": ["manager-chat-sidebar"],
  "#modern-pages": ["history-dialog", "system-log-dialog", "ai-memory-dialog", "sessions-dialog", "kb-dialog",
    "needfix-dialog", "roadmap-dialog", "mail-dialog", "settings-dialog", "coding-foundation-dialog", "operations-dialog"],
};
const STRUCTURAL_LEFTOVERS = new Set(["dashboard-shell", "dashboard-column", "header-insights", "toast"]);

test("every id of the classic page exists exactly once, as the same node, inside the modern shell", () => {
  const classicIds = Array.from(idCounts(parseHtml(htmlFor("classic"))).keys());
  assert.ok(classicIds.length > 200, `expected the full dashboard, got ${classicIds.length} ids`);
  const { doc, before } = bootModern();
  const counts = idCounts(doc);
  const shell = doc.getElementById("modern-shell");
  for (const id of classicIds) {
    assert.equal(counts.get(id), 1, `#${id} must exist exactly once`);
    assert.equal(doc.getElementById(id), before.get(id), `#${id} must be moved, never copied`);
    if (!STRUCTURAL_LEFTOVERS.has(id)) assert.ok(shell.contains(doc.getElementById(id)), `#${id} is unreachable`);
  }
  for (const [id, count] of counts) assert.equal(count, 1, `duplicate #${id}`);
  for (const [selector, ids] of Object.entries(ELEMENT_MAP)) {
    const region = doc.querySelector(selector);
    assert.ok(region && shell.contains(region), `missing region ${selector}`);
    for (const id of ids) {
      const chain = [];
      for (let cur = doc.getElementById(id); cur && cur !== doc.root; cur = cur.parentNode) chain.push(cur.id || cur.className || cur.tagName);
      assert.ok(region.contains(doc.getElementById(id)), `#${id} must be in ${selector}; it is in ${chain.join(" < ")}`);
    }
  }
  assert.ok(doc.querySelector(".modern-bottom").contains(doc.querySelector(".readonly-badge")));
  assert.ok(doc.querySelector(".modern-pane[data-pane=\"details\"]").contains(doc.querySelector(".inspector")));
  assert.equal(doc.body.children[0].className, "skip-link", ".skip-link stays first");
  assert.equal(doc.getElementById("toast").parentNode, doc.body, "#toast stays as it is");
  assert.ok(doc.documentElement.classList.contains("modern-view"));
  const operations = doc.getElementById("operations-dialog");
  assert.equal(operations.querySelectorAll("[role=tab]").length, 11, "operations keeps its 11 tabs");
  assert.equal(operations.querySelector(".storage-action-bar").querySelectorAll("button").length, 5);
  assert.ok(!doc.querySelector(".inspector").contains(operations), "operations-dialog left the inspector");
  for (const dialog of doc.querySelectorAll("dialog")) assert.equal(dialog.parentNode.id, "modern-pages");
});

const PAGE_ENTRY = {
  "history-dialog": "header-history", "system-log-dialog": "open-system-log", "ai-memory-dialog": "open-ai-memory",
  "sessions-dialog": "open-sessions", "kb-dialog": "open-kb", "needfix-dialog": "header-needfix",
  "roadmap-dialog": "header-roadmap", "mail-dialog": "header-mail", "settings-dialog": "open-settings",
  "coding-foundation-dialog": "header-development-rules", "operations-dialog": "open-operations",
};

test("every dialog opens as a page inside the window", () => {
  const { doc } = bootModern();
  const tasksPage = doc.getElementById("modern-tasks-page");
  const nav = doc.querySelector(".modern-nav");
  const openDialogs = () => doc.querySelectorAll("dialog").filter((d) => d.open);
  const current = () => nav.querySelectorAll("[aria-current]");
  const dialogs = doc.querySelectorAll("dialog");
  assert.equal(dialogs.length, 11);
  assert.equal(current()[0].id, "modern-nav-tasks");
  for (const dialog of dialogs) {
    dialog.showModal();
    assert.deepEqual(openDialogs(), [dialog], `${dialog.id} is the one open page`);
    assert.equal(tasksPage.hidden, true);
    assert.equal(current().length, 1);
    assert.equal(current()[0].id, PAGE_ENTRY[dialog.id]);
    assert.equal(current()[0].getAttribute("aria-current"), "page");
    assert.doesNotThrow(() => dialog.showModal(), "showModal on the open page must not throw");
    assert.deepEqual(openDialogs(), [dialog]);
    dialog.querySelector(".dialog-close").click();
    doc.flushCloses();
    assert.deepEqual(openDialogs(), []);
    assert.equal(tasksPage.hidden, false, "closing brings the Tasks page back");
    assert.equal(current()[0].id, "modern-nav-tasks");
  }

  // Replacing one page with another ends with the second open, even after the
  // late close event of the first.
  const kb = doc.getElementById("kb-dialog");
  const mail = doc.getElementById("mail-dialog");
  kb.showModal();
  mail.showModal();
  doc.flushCloses();
  assert.deepEqual(openDialogs(), [mail]);
  assert.equal(tasksPage.hidden, true);
  assert.equal(current()[0].id, "header-mail");

  // Choosing Tasks brings the Tasks page back.
  doc.getElementById("modern-nav-tasks").click();
  doc.flushCloses();
  assert.deepEqual(openDialogs(), []);
  assert.equal(tasksPage.hidden, false);

  // A click on the dialog itself (the former backdrop) does not close the page.
  const foundation = doc.getElementById("coding-foundation-dialog");
  foundation.showModal();
  dispatch(foundation, "click");
  doc.flushCloses();
  assert.equal(foundation.open, true);
  dispatch(doc.getElementById("coding-foundation-dialog-body"), "click");
  assert.equal(foundation.open, true);

  // Escape inside the page closes it, as the modal did.
  const settings = doc.getElementById("settings-dialog");
  settings.showModal();
  dispatch(doc.getElementById("settings-list"), "keydown", { key: "Escape" });
  doc.flushCloses();
  assert.equal(settings.open, false);
  assert.equal(tasksPage.hidden, false);

  // The nav entry that opened a page is the marked one.
  const operations = doc.getElementById("operations-dialog");
  doc.getElementById("open-tool-use").addEventListener("click", () => { if (!operations.open) operations.showModal(); });
  doc.getElementById("open-tool-use").click();
  assert.equal(current()[0].id, "open-tool-use");
  doc.getElementById("header-skills").addEventListener("click", () => { if (!foundation.open) foundation.showModal(); });
  doc.getElementById("header-skills").click();
  doc.flushCloses();
  assert.deepEqual(openDialogs(), [foundation]);
  assert.equal(current()[0].id, "header-skills");
});

test("a pipeline tile chooses the matching status filter button", () => {
  const { doc } = bootModern();
  const clicked = [];
  for (const button of doc.getElementById("status-filters").querySelectorAll("[data-status]")) {
    button.addEventListener("click", () => clicked.push(button.getAttribute("data-status")));
  }
  doc.getElementById("metric-pending").parentNode.click();
  doc.getElementById("metric-active").parentNode.click();
  dispatch(doc.getElementById("metric-stale").parentNode, "keydown", { key: "Enter" });
  assert.deepEqual(clicked, ["pending", "all", "stale"]);
});

test("the right panel has Details and Manager chat; choosing a task shows Details on Transcript", () => {
  const { doc } = bootModern();
  const tabs = doc.querySelectorAll(".modern-tab");
  assert.deepEqual(tabs.map((tab) => tab.textContent), ["Details", "Manager chat"]);
  const pane = (name) => doc.querySelector(`.modern-pane[data-pane="${name}"]`);
  const subtab = (name) => doc.querySelector(`.modern-subtab[data-subtab="${name}"]`);
  assert.ok(pane("details").classList.contains("is-active"));
  assert.equal(subtab("transcript").getAttribute("aria-selected"), "true");
  assert.deepEqual(doc.querySelectorAll(".modern-subtab").map((tab) => tab.textContent),
    ["Transcript", "Overview", "Result", "Context"]);

  const blockIds = ["detail-live-output-block", "detail-ai-infra-block", "detail-evidence-block", "detail-writes-block",
    "detail-content", "detail-empty", "detail-loading", "detail-objective", "detail-metadata"];
  const hiddenBefore = blockIds.map((id) => doc.getElementById(id).hidden);
  const off = (node) => node.classList.contains("is-modern-off");
  const resultBlock = doc.getElementById("detail-result").parentNode;
  subtab("overview").click();
  assert.ok(off(doc.getElementById("detail-live-output-block")));
  assert.ok(!off(doc.getElementById("detail-objective")) && !off(doc.getElementById("detail-writes-block")));
  assert.ok(off(resultBlock));
  subtab("result").click();
  assert.ok(!off(resultBlock) && off(doc.getElementById("detail-metadata")));
  subtab("context").click();
  assert.ok(!off(doc.getElementById("detail-ai-infra-block")) && !off(doc.getElementById("detail-evidence-block")));
  assert.deepEqual(blockIds.map((id) => doc.getElementById(id).hidden), hiddenBefore, "app.js owns hidden");
  assert.ok(!off(doc.getElementById("detail-task-actions")), "actions stay above the sub-tabs");
  const content = doc.getElementById("detail-content");
  assert.equal(content.children[0].id, "detail-task-actions");
  assert.ok(content.children[1].classList.contains("modern-subtabs"));

  tabs[1].click();
  assert.ok(pane("chat").classList.contains("is-active") && !pane("details").classList.contains("is-active"));
  const row = doc.createElement("tr");
  const cell = doc.createElement("td");
  row.appendChild(cell);
  doc.getElementById("task-table-body").appendChild(row);
  cell.click();
  assert.ok(pane("details").classList.contains("is-active"), "choosing a task shows Details");
  assert.equal(subtab("transcript").getAttribute("aria-selected"), "true");
  assert.ok(!off(doc.getElementById("detail-live-output-block")), "on Transcript");

  const widen = doc.querySelector(".modern-widen");
  widen.click();
  assert.ok(doc.getElementById("modern-shell").classList.contains("is-wide"));
  widen.click();
  assert.ok(!doc.getElementById("modern-shell").classList.contains("is-wide"));
});

test("the manager chat is today's sidebar moved whole and modern.js never touches the model options", () => {
  const { doc, before } = bootModern();
  const sidebar = doc.getElementById("manager-chat-sidebar");
  assert.equal(sidebar.parentNode, doc.querySelector(".modern-pane[data-pane=\"chat\"]"));
  for (const id of ["manager-chat-model", "manager-chat-reasoning", "manager-chat-session", "manager-chat-menu",
    "manager-chat-rotate-form", "manager-chat-context", "manager-chat-budget", "manager-chat-hairline", "manager-chat-attachments",
    "manager-chat-provider-banner", "manager-chat-attach", "manager-chat-stop", "manager-chat-send"]) {
    assert.equal(doc.getElementById(id), before.get(id), `#${id} is the same node`);
    assert.ok(sidebar.contains(doc.getElementById(id)), `#${id} stays inside the sidebar`);
  }
  assert.doesNotMatch(modernSource, /manager-chat-(model|reasoning|session)|\boptions?\b|selectedIndex/);
  assert.doesNotMatch(modernSource, /cloneNode|innerHTML|outerHTML|insertAdjacentHTML|acquireVsCodeApi|postMessage/);
  for (const m of modernSource.matchAll(/\.id = "([^"]+)"/g)) assert.match(m[1], /^modern-/);
  for (const m of modernSource.matchAll(/(\w+)\.hidden\s*=/g)) assert.equal(m[1], "tasksPage", "only its own page uses hidden");
});

const hasPanel = (doc) => doc.getElementById("modern-shell").classList.contains("has-panel");
const paneActive = (doc, name) => doc.querySelector(`.modern-pane[data-pane="${name}"]`).classList.contains("is-active");
const chooseTask = (doc) => {
  const row = doc.createElement("tr");
  const cell = doc.createElement("td");
  row.appendChild(cell);
  doc.getElementById("task-table-body").appendChild(row);
  cell.click();
};
// app.js owns the collapse button: this fake flips aria-expanded as its handler does.
const watchCollapse = (doc, expanded) => {
  const collapse = doc.getElementById("manager-chat-collapse");
  const seen = { clicks: 0, collapse };
  collapse.setAttribute("aria-expanded", expanded);
  collapse.addEventListener("click", () => {
    seen.clicks += 1;
    collapse.setAttribute("aria-expanded", String(collapse.getAttribute("aria-expanded") !== "true"));
  });
  return seen;
};
const fireDocument = (doc, type) => {
  for (const entry of doc.listeners.filter((item) => item.type === type)) entry.handler.call(doc, { type });
};

test("the right panel is closed at the start, opens for a chosen task and closes with Close", () => {
  const { doc } = bootModern();
  assert.equal(hasPanel(doc), false, "the shell starts without has-panel");
  chooseTask(doc);
  assert.equal(hasPanel(doc), true, "choosing a task opens the panel");
  assert.ok(paneActive(doc, "details"), "on Details");
  assert.equal(doc.querySelector(".modern-subtab[data-subtab=\"transcript\"]").getAttribute("aria-selected"), "true", "on Transcript");
  doc.querySelector(".modern-close-panel").click();
  assert.equal(hasPanel(doc), false, "Close removes has-panel");
});

test("the Manager chat toggle opens the chat and clicks the collapse button only when its state disagrees", () => {
  const { doc } = bootModern();
  const toggle = doc.querySelector(".modern-chat-toggle");
  assert.ok(toggle && doc.querySelector(".header-actions").contains(toggle), "the toggle sits in the header actions");
  const seen = watchCollapse(doc, "false");
  toggle.click();
  assert.equal(hasPanel(doc), true);
  assert.ok(paneActive(doc, "chat"));
  assert.equal(toggle.getAttribute("aria-pressed"), "true");
  assert.equal(seen.clicks, 1, "a collapsed chat is expanded through app.js");
  assert.equal(seen.collapse.getAttribute("aria-expanded"), "true");
  toggle.click();
  assert.equal(hasPanel(doc), false);
  assert.equal(toggle.getAttribute("aria-pressed"), "false");
  assert.equal(seen.clicks, 2, "an expanded chat is collapsed through app.js");
  seen.collapse.setAttribute("aria-expanded", "true");
  toggle.click();
  assert.equal(hasPanel(doc), true);
  assert.equal(seen.clicks, 2, "an already expanded chat is not clicked again");
});

test("an open page hides a Details panel but keeps an opened chat", () => {
  const { doc } = bootModern();
  const kb = doc.getElementById("kb-dialog");
  chooseTask(doc);
  assert.equal(hasPanel(doc), true);
  kb.showModal();
  assert.equal(hasPanel(doc), false, "Details give way to the page");
  kb.querySelector(".dialog-close").click();
  doc.flushCloses();
  assert.equal(hasPanel(doc), true, "Details return with the Tasks page");
  watchCollapse(doc, "false");
  doc.querySelector(".modern-chat-toggle").click();
  assert.ok(paneActive(doc, "chat"));
  kb.showModal();
  assert.equal(hasPanel(doc), true, "the chat stays beside the page");
  assert.ok(paneActive(doc, "chat"));
});

test("DOMContentLoaded opens the chat when app.js left it expanded", () => {
  const { doc } = bootModern();
  const seen = watchCollapse(doc, "false");
  fireDocument(doc, "DOMContentLoaded");
  assert.equal(hasPanel(doc), false, "a collapsed chat stays closed");
  seen.collapse.setAttribute("aria-expanded", "true");
  fireDocument(doc, "DOMContentLoaded");
  assert.equal(hasPanel(doc), true);
  assert.ok(paneActive(doc, "chat"));
  assert.equal(doc.querySelector(".modern-chat-toggle").getAttribute("aria-pressed"), "true");
  assert.equal(seen.clicks, 0, "the persisted state is followed, not toggled");
});

test("a snapshot message with daily decisions draws 14 bars; without them the trend stays off", () => {
  const { doc, win } = bootModern();
  const trend = doc.querySelector(".modern-trend");
  assert.ok(trend.classList.contains("is-modern-off"), "off until there is data");
  for (const data of [
    { type: "other", payload: {} },
    { type: "snapshot", payload: {} },
    { type: "snapshot", payload: { generated_at: "2026-03-20T12:00:00Z", history_series: {} } },
    { type: "snapshot", payload: { history_series: { daily_decisions: { days: [] } } } },
  ]) {
    win.deliver(data);
    assert.ok(trend.classList.contains("is-modern-off"), `still off for ${JSON.stringify(data)}`);
  }
  win.deliver({
    type: "snapshot",
    payload: {
      generated_at: "2026-03-20T12:00:00Z",
      history_series: {
        daily_decisions: {
          days: [
            { day: "2026-03-19", work_card: { accepted: 3, rejected: 1 } },
            { day: "2026-03-20", work_card: { accepted: 5 } },
          ],
        },
      },
    },
  });
  assert.ok(!trend.classList.contains("is-modern-off"));
  const bars = trend.querySelectorAll(".modern-trend-bar");
  assert.equal(bars.length, 14);
  assert.equal(bars.at(-1).style.height, "100%");
  assert.equal(bars.at(-2).style.height, "60%");
  assert.equal(bars[0].style.height, "0%");
  const total = trend.querySelector(".modern-trend-label").children.find((node) => node.tagName === "STRONG");
  assert.equal(total.textContent, "8 in 14 days");
});

test("the NeedFix capture form folds into a closed New entry, and nav entries lead with an icon", () => {
  const { doc } = bootModern();
  const capture = doc.getElementById("needfix-capture-form");
  const fold = capture.parentNode;
  assert.equal(fold.tagName, "DETAILS");
  assert.ok(fold.classList.contains("modern-capture"));
  assert.equal(fold.open, false, "closed until opened");
  assert.equal(fold.children[0].tagName, "SUMMARY");
  assert.equal(fold.children[0].textContent, "New entry");
  assert.ok(doc.getElementById("needfix-dialog").contains(fold));
  for (const id of ["modern-nav-tasks", "header-needfix", "header-roadmap", "header-history", "header-mail", "header-skills",
    "header-tool-recipes", "header-development-rules", "header-semantic-edit-coverage"]) {
    const entry = doc.getElementById(id);
    assert.ok(doc.querySelector(".modern-nav").contains(entry), `#${id} is in the nav`);
    assert.equal(entry.firstChild && entry.firstChild.tagName, "SVG", `#${id} starts with an svg`);
  }
});

test("a click on a health card that opens a page marks that page's own nav entry", () => {
  const { doc } = bootModern();
  const operations = doc.getElementById("operations-dialog");
  const card = doc.getElementById("header-storage");
  assert.ok(doc.querySelector(".modern-health").contains(card));
  card.addEventListener("click", () => { if (!operations.open) operations.showModal(); });
  card.click();
  const current = doc.querySelector(".modern-nav").querySelectorAll("[aria-current]");
  assert.equal(current.length, 1);
  assert.equal(current[0].id, "open-operations", "the System entry is marked, not the health card");
});

test("modern.css uses the whole window, the theme variables and the narrow layouts", () => {
  const declarations = modernCss.replace(/@media[^{]*\{/g, "");
  for (const m of declarations.matchAll(/max-width:\s*([^;]+);/g)) assert.equal(m[1].trim().replace(/\s*!important$/, ""), "none");
  for (const m of declarations.matchAll(/box-shadow:\s*([^;]+);/g)) assert.equal(m[1].trim(), "none");
  for (const m of declarations.matchAll(/transition:\s*([^;]+);/g)) assert.equal(m[1].trim(), "background-color 120ms");
  assert.doesNotMatch(modernCss, /gradient|animation|@keyframes/);
  for (const m of declarations.matchAll(/:\s*([^;{}]+);/g)) {
    assert.doesNotMatch(m[1], /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(|\b(white|black)\b/, `literal colour in "${m[1]}"`);
  }
  const rootBlock = appCss.match(/:root \{([\s\S]*?)\n\}/)[1];
  const allowed = new Set(["--vscode-editor-font-family", "--vscode-font-family"]);
  for (const m of rootBlock.matchAll(/(--[\w-]+):/g)) allowed.add(m[1]);
  // Custom properties modern.css declares itself (--hover, --chosen, --tile-tone).
  for (const m of modernCss.matchAll(/(--[\w-]+)\s*:/g)) allowed.add(m[1]);
  for (const m of modernCss.matchAll(/var\((--[\w-]+)/g)) assert.ok(allowed.has(m[1]), `${m[1]} is not an app.css theme variable`);
  assert.match(modernCss, /\n\.modern-body \{\s*display: grid;\s*grid-template-columns: 224px minmax\(0, 1fr\);/);
  assert.match(modernCss, /\.modern-shell\.has-panel \.modern-body \{\s*grid-template-columns: 224px minmax\(0, 1fr\) clamp\(360px, 30vw, 600px\);/);
  assert.match(modernCss, /\.modern-shell\.has-panel\.is-wide \.modern-body \{\s*grid-template-columns: 224px minmax\(0, 1fr\) 50vw;/);
  assert.match(modernCss, /\.modern-view #modern-pages > dialog \{[^}]*width: 100%;[^}]*max-width: none;[^}]*position: static;|\.modern-view #modern-pages > dialog \{[^}]*position: static;[^}]*width: 100%;[^}]*max-width: none;/);
  assert.match(modernCss, /\.modern-view \.is-modern-off \{\s*display: none !important;/);
  assert.match(modernCss, /\.modern-view #dashboard-shell,\s*\.modern-view #header-insights-toggle,\s*\.modern-view #manager-chat-collapse \{\s*display: none;/,
    "the insights toggle and the chat collapse button are one grouped rule");
  assert.match(modernCss, /:where\(\.modern-view\) button \{[^}]*background: var\(--surface-subtle\);[^}]*color: var\(--ink\);/,
    "an unclassed button never keeps the browser's own face");
  const rail = modernCss.match(/@media \(max-width: 1000px\) \{([\s\S]*?)\n\}/);
  assert.ok(rail, "missing the 1000px icon rail");
  assert.match(rail[1], /grid-template-columns: 48px minmax\(0, 1fr\);/);
  const narrow = modernCss.match(/@media \(max-width: 760px\) \{([\s\S]*?)\n\}/);
  assert.ok(narrow, "missing the 760px layout");
  assert.match(narrow[1], /\.modern-shell\.has-panel \.modern-pages \{\s*display: none;/, "an open panel takes the page's place");
  assert.match(narrow[1], /grid-template-columns: 48px minmax\(0, 1fr\);/);
  // The table drops its least useful column first, by the width of the page area.
  assert.match(modernCss, /container: modern-page \/ inline-size;/);
  for (const [width, column] of [[1200, 5], [1000, 6], [875, 3], [770, 4], [600, 7], [440, 8]]) {
    assert.match(modernCss, new RegExp(`@container modern-page \\(width < ${width}px\\) \\{[^@]*:nth-child\\(${column}\\) \\{ display: none; \\}`),
      `column ${column} leaves below ${width}px`);
  }
  assert.doesNotMatch(modernCss, /@media \(max-width: (600|420)px\)/, "columns follow the page area, not the window");
  assert.doesNotMatch(modernCss, /\[hidden\]\s*\{[^}]*display:(?!\s*none)/, "never overrides app.js hidden");
});

test("the VSIX packages modern.js and modern.css", () => {
  const packager = fs.readFileSync(path.join(__dirname, "package-vsix.js"), "utf8");
  assert.match(packager, /"media\/modern\.js"/);
  assert.match(packager, /"media\/modern\.css"/);
});
