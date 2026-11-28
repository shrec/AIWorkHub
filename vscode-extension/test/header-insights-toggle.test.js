"use strict";

const assert = require("assert");
const Module = require("module");
const path = require("path");
const vm = require("vm");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
const extensionRoot = path.dirname(extensionPath);
const originalLoad = Module._load;

function mockUri(fsPath, query = "") {
  return {
    fsPath,
    query,
    with(changes) {
      return mockUri(changes.fsPath || fsPath, changes.query ?? query);
    },
    toString() {
      return `vscode-webview-resource:${fsPath}${query ? `?${query}` : ""}`;
    },
  };
}

const fakeVscode = {
  workspace: {
    workspaceFolders: [],
    getConfiguration: () => ({ get: () => 10000, inspect: () => ({}) }),
  },
  window: {
    createOutputChannel: () => ({ appendLine: () => {}, dispose: () => {} }),
  },
  Uri: {
    joinPath: (...parts) => mockUri(path.join(...parts.map((part) => part.fsPath || part))),
  },
  ViewColumn: { Active: 1 },
  ConfigurationTarget: { Global: 1 },
};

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

// The inline webview source must ship the toggle wiring.
assert.match(
  internals.codingFoundationDashboardSource(),
  /bindHeaderInsightsToggle\(document, headerInsightsStateStore\(\)\);/,
);

// Webview API double: one acquire only, like VS Code.
function fakeWebviewHost(initialState) {
  let state = initialState;
  let acquired = false;
  const host = {
    acquireVsCodeApi() {
      if (acquired) throw new Error("An instance of the VS Code API has already been acquired");
      acquired = true;
      return Object.freeze({
        postMessage: (message) => host.posted.push(message),
        getState: () => state,
        setState: (next) => {
          state = next;
          return next;
        },
      });
    },
    posted: [],
    state: () => state,
  };
  return host;
}

function fakeElement() {
  const listeners = {};
  return {
    attrs: {},
    hidden: false,
    style: { display: "" },
    textContent: "",
    setAttribute(name, value) {
      this.attrs[name] = String(value);
    },
    getAttribute(name) {
      return this.attrs[name];
    },
    addEventListener(type, handler) {
      (listeners[type] = listeners[type] || []).push(handler);
    },
    click() {
      (listeners.click || []).forEach((handler) => handler({}));
    },
  };
}

function fakeDocument() {
  const nodes = { "header-insights": fakeElement(), "header-insights-toggle": fakeElement() };
  return { nodes, getElementById: (id) => nodes[id] || null };
}

// Default is expanded; clicks alternate and persist; app.js's whole-object
// setState keeps the flag; a reload re-applies it.
{
  const host = fakeWebviewHost(undefined);
  const store = internals.headerInsightsStateStore(host);
  const doc = fakeDocument();
  const section = doc.nodes["header-insights"];
  const button = doc.nodes["header-insights-toggle"];
  const binding = internals.bindHeaderInsightsToggle(doc, store);
  assert.ok(binding);
  assert.strictEqual(binding.isCollapsed(), false);
  assert.strictEqual(section.hidden, false);
  assert.strictEqual(button.attrs["aria-expanded"], "true");
  assert.strictEqual(button.textContent, "Hide status");

  button.click();
  assert.strictEqual(section.hidden, true);
  assert.strictEqual(section.style.display, "none");
  assert.strictEqual(button.attrs["aria-expanded"], "false");
  assert.strictEqual(button.textContent, "Show status");
  assert.strictEqual(host.state().headerInsightsCollapsed, true);

  // app.js acquires after the inline script and gets the shared handle.
  const appApi = host.acquireVsCodeApi();
  appApi.setState({ selectedTaskId: "t1", status: "all" });
  assert.deepStrictEqual(host.state(), { selectedTaskId: "t1", status: "all", headerInsightsCollapsed: true });
  appApi.postMessage({ type: "ready" });
  assert.deepStrictEqual(host.posted, [{ type: "ready" }]);

  // Re-render keeps the collapsed state.
  section.hidden = false;
  section.style.display = "";
  binding.reapply();
  assert.strictEqual(section.hidden, true);
  assert.strictEqual(button.attrs["aria-expanded"], "false");

  // Reload: a fresh webview with the persisted state starts collapsed.
  const reloaded = fakeWebviewHost(host.state());
  const reloadedDoc = fakeDocument();
  internals.bindHeaderInsightsToggle(reloadedDoc, internals.headerInsightsStateStore(reloaded));
  assert.strictEqual(reloadedDoc.nodes["header-insights"].hidden, true);
  assert.strictEqual(reloadedDoc.nodes["header-insights-toggle"].textContent, "Show status");

  button.click();
  assert.strictEqual(section.hidden, false);
  assert.strictEqual(section.style.display, "");
  assert.strictEqual(button.attrs["aria-expanded"], "true");
  assert.strictEqual(button.textContent, "Hide status");
  assert.strictEqual("headerInsightsCollapsed" in host.state(), false);
  assert.strictEqual(host.state().selectedTaskId, "t1", "expanding must keep app.js state");
}

// Without a webview API the toggle still works, just without persistence.
{
  assert.strictEqual(internals.headerInsightsStateStore({}), null);
  const doc = fakeDocument();
  const binding = internals.bindHeaderInsightsToggle(doc, null);
  assert.strictEqual(binding.toggle(), true);
  assert.strictEqual(doc.nodes["header-insights"].hidden, true);
}

// Collapsing only hides: tiles keep updating while hidden.
{
  const doc = fakeDocument();
  const binding = internals.bindHeaderInsightsToggle(doc, null);
  binding.toggle();
  const slot = (value) => ({
    card: { attrs: {}, dataset: {}, setAttribute(n, v) { this.attrs[n] = v; }, getAttribute(n) { return this.attrs[n]; } },
    value: { textContent: value },
    detail: { textContent: "" },
  });
  const elements = { development_rules: slot("Loading"), skills: slot("Loading"), tool_recipes: slot("Loading"), semantic_edit_coverage: slot("Loading") };
  internals.renderCodingFoundationCards({
    development_rules: {
      schema_id: internals.CODING_FOUNDATION_SCHEMAS.development_rules,
      state: "measured",
      declared_rule_count: 4,
      resolved_rule_count: 3,
      violation_evidence_state: "measured",
      violation_count: 0,
      version: "v1",
    },
  }, elements);
  assert.strictEqual(doc.nodes["header-insights"].hidden, true);
  assert.strictEqual(elements.development_rules.value.textContent, "4 rules");
}

// The exact inline source shipped to the webview runs, wires the click and the
// snapshot re-apply, and hands app.js a working shared API.
{
  const host = fakeWebviewHost({ headerInsightsCollapsed: true });
  const doc = fakeDocument();
  const windowListeners = [];
  const context = {
    document: doc,
    window: { addEventListener: (type, handler) => windowListeners.push({ type, handler }) },
    acquireVsCodeApi: host.acquireVsCodeApi,
  };
  context.globalThis = context;
  vm.runInNewContext(internals.codingFoundationDashboardSource(), context);
  const section = doc.nodes["header-insights"];
  const button = doc.nodes["header-insights-toggle"];
  assert.strictEqual(section.hidden, true, "persisted collapse must be applied on load");
  assert.strictEqual(button.attrs["aria-expanded"], "false");
  section.hidden = false;
  windowListeners
    .filter((entry) => entry.type === "message")
    .forEach((entry) => entry.handler({ data: { type: "snapshot", payload: {} } }));
  assert.strictEqual(section.hidden, true, "snapshot re-render must re-apply the collapse");
  button.click();
  assert.strictEqual(section.hidden, false);
  assert.strictEqual(host.state().headerInsightsCollapsed, undefined);
  const appApi = context.acquireVsCodeApi();
  assert.strictEqual(typeof appApi.setState, "function", "app.js must still obtain an API");
}

// Markup (needs media/ assets for the content-addressed URIs): the toggle sits
// immediately after Refresh and controls the section by id.
const html = internals.getHtmlForWebview(
  { cspSource: "https://example.vscode-cdn.net", asWebviewUri: (uri) => uri },
  { fsPath: extensionRoot },
);
assert.match(
  html,
  /<button class="primary-button" id="refresh-button" type="button">Refresh<\/button>\s*<button class="primary-button" id="header-insights-toggle" type="button" aria-controls="header-insights" aria-expanded="true">Hide status<\/button>/,
  "toggle must be rendered immediately beside Refresh, expanded by default",
);
assert.match(html, /<div class="header-insights" id="header-insights" aria-label="Repository storage and AI infrastructure status">/);
assert.strictEqual((html.match(/id="header-insights"/g) || []).length, 1, "section id must be unique");
assert.strictEqual((html.match(/id="header-insights-toggle"/g) || []).length, 1, "toggle id must be unique");
