"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { test } = require("node:test");

const root = path.resolve(__dirname, "..");
const extensionPath = path.join(root, "extension.js");
const extension = fs.existsSync(extensionPath) ? fs.readFileSync(extensionPath, "utf8").replace(/\r\n/g, "\n") : null;
const app = fs.readFileSync(path.join(root, "media", "app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "media", "app.css"), "utf8");

test("context viewer markers exist in extension.js and app.js", () => {
  if (extension !== null) {
    for (const marker of [
      'id="open-system-log"',
      'id="open-sessions"',
      'id="open-ai-memory"',
      'id="open-kb"',
      'id="open-operations"',
      'id="open-tool-use"',
      'id="open-settings"',
      'id="sessions-dialog"',
      'id="kb-dialog"',
      'id="settings-dialog"',
      'id="header-context-graph"',
      'id="operations-dialog"',
    ]) {
      assert.ok(extension.includes(marker), `missing context viewer marker: ${marker}`);
    }

    assert.ok(extension.includes('sessions: "aiworkhub_dashboard_sessions"'));
    assert.ok(extension.includes('kb: "aiworkhub_dashboard_kb"'));
    assert.ok(extension.includes('settings: "aiworkhub_dashboard_settings"'));
    assert.ok(extension.includes('SETTINGS_UPDATE_TOOL = "aiworkhub_dashboard_settings_update"'));
    assert.ok(extension.includes('MODEL_SETTINGS_UPDATE_TOOL = "aiworkhub_dashboard_model_settings_update"'));
    assert.ok(extension.includes('SOURCE_GRAPH_SETTINGS_UPDATE_TOOL = "aiworkhub_dashboard_source_graph_settings_update"'));
  }
  assert.ok(app.includes("function renderSessions(payload)"));
  assert.ok(app.includes("function renderKb(payload)"));
  assert.ok(app.includes('type: "requestSessions"'));
  assert.ok(app.includes('type: "requestKb"'));
  assert.ok(app.includes('type: "requestSettings"'));
  assert.ok(app.includes('type: "updateFeatureSetting"'));
  assert.ok(app.includes('type: "updateModelSetting"'));
  assert.ok(app.includes("function renderSettings(payload"));
  assert.ok(app.includes('["context_graph", elements.headerContextGraph'));
  assert.ok(app.includes('type: "updateSourceGraphLanguage"'));
  assert.ok(app.includes("data-source-graph-language"));
  assert.ok(app.includes('state.settingsTab'));
  assert.ok(app.includes('dataset.settingsTab'));
  assert.ok(app.includes('"retention", "Retention"'));
  assert.ok(app.includes('["models", "Models"]'));
  assert.ok(app.includes("live VS Code/Copilot model"));
  assert.ok(app.includes("discovered in VS Code · no task capability assigned"));
  assert.ok(app.includes('"telemetry", "Telemetry"'));
  assert.ok(css.includes(".diagnostic-icon-button svg"));
  assert.ok(css.includes(".settings-row"));
  assert.ok(css.includes(".settings-tabs"));
  assert.ok(css.includes(".diagnostic-dialog.settings-dialog"));
  // NF-2026-00518: the frame fills the viewport-bounded dialog; layout detail
  // is asserted in settings-dialog-layout-nf00518.test.js.
  assert.ok(/\.settings-frame \{[^}]*flex: 1 1 auto;[^}]*min-height: 0;/.test(css));
  assert.ok(css.includes("scrollbar-gutter: stable"));
  assert.ok(css.includes(".settings-metric-grid"));
  assert.ok(css.includes(".settings-model-provider"));
});

test("model setting updates preserve slash-qualified OpenCode model identities", async () => {
  const source = extension.match(
    /async function updateModelSetting[\s\S]*?\n}\n\nasync function updateSourceGraphLanguage/,
  )[0].replace(/\n\nasync function updateSourceGraphLanguage$/, "");
  const calls = [];
  const messages = [];
  const client = {
    async callTool(tool, args) {
      calls.push({ tool, args });
      return { ok: true };
    },
  };
  const updateModelSetting = vm.runInNewContext(
    `(${source.replace("async function updateModelSetting", "async function")})`,
    {
      MODEL_SETTINGS_UPDATE_TOOL: "aiworkhub_dashboard_model_settings_update",
      OUTBOUND_TYPES: { error: "error", notification: "notification" },
      // NF-2026-02287: dashboard actions go to the isolated dashboard process,
      // never to the MCP client.
      getDashboardClient: () => client,
      getMcpClient: () => { throw new Error("dashboard action must not reach the MCP client"); },
      pushSettings: async () => {},
      sanitizeErrorMessage: (err) => String(err),
    },
  );
  const view = {
    bindClient() {},
    stillBoundTo: () => true,
    postMessage: (message) => messages.push(message),
  };

  await updateModelSetting(view, "opencode", "opencode_cli", "openai/gpt-5.6-sol", true, 5);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(calls)), [{
    tool: "aiworkhub_dashboard_model_settings_update",
    args: {
      provider: "opencode",
      adapter: "opencode_cli",
      model: "openai/gpt-5.6-sol",
      enabled: true,
      expected_revision: 5,
    },
  }]);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(messages)), [
    { type: "notification", message: "openai/gpt-5.6-sol enabled" },
  ]);

  await updateModelSetting(view, "opencode", "opencode_cli", "openai/gpt\n5.6-sol", true, 5);
  assert.strictEqual(calls.length, 1, "control characters must still be rejected locally");
  assert.deepStrictEqual(JSON.parse(JSON.stringify(messages.at(-1))), {
    type: "error",
    message: "invalid_model_setting_update",
  });
});

test("app.js implements identity-based focus/scroll restore for the Models modal", () => {
  assert.ok(app.includes("function settingsControlIdentity"));
  assert.ok(app.includes("function settingsControlProvider"));
  assert.ok(app.includes("function settingsControlSection"));
  assert.ok(app.includes("function restoreSettingsFocus"));
  assert.ok(app.includes("elements.settingsList.contains(document.activeElement)"));
  assert.ok(app.includes("elements.settingsDialog.scrollTop"));
  assert.ok(app.includes("document.scrollingElement"));
  assert.ok(app.includes("restoreSettingsFocus(previousIdentity)"));
});

test("dashboard assets use content identities and retained panels rebuild HTML before reveal", () => {
  const helperSource = extension.match(/function dashboardAssetUri\([\s\S]*?\n\}/)[0];
  const dashboardAssetUri = vm.runInNewContext(
    `(${helperSource.replace("function dashboardAssetUri", "function")})`,
    {
      crypto: require("crypto"),
      fs,
      vscode: {
        Uri: {
          joinPath(base, fileName) {
            const asset = {
              fsPath: path.join(base.fsPath, fileName),
              with(change) {
                return { ...asset, query: change.query };
              },
            };
            return asset;
          },
        },
      },
    },
  );
  const webview = {
    asWebviewUri(uri) {
      return `webview://asset/${path.basename(uri.fsPath)}?${uri.query}`;
    },
  };
  const mediaUri = { fsPath: path.join(root, "media") };
  const scriptUri = dashboardAssetUri(webview, mediaUri, "app.js");
  const styleUri = dashboardAssetUri(webview, mediaUri, "app.css");
  assert.match(scriptUri, /^webview:\/\/asset\/app\.js\?v=[a-f0-9]{16}$/);
  assert.match(styleUri, /^webview:\/\/asset\/app\.css\?v=[a-f0-9]{16}$/);
  assert.notStrictEqual(scriptUri, styleUri);
  assert.ok(extension.includes('<link rel="stylesheet" href="${styleUri}">'));
  assert.ok(extension.includes('src="${scriptUri}"'));
  const revealBranch = extension.match(/if \(panel\) \{[\s\S]*?panel\.reveal\([\s\S]*?return;/)[0];
  assert.ok(revealBranch.indexOf("panel.webview.html = getHtmlForWebview") < revealBranch.indexOf("panel.reveal"));
});

test("native settings dialog is a viewport-bounded flex column with list-only scrolling", () => {
  const dialogRule = css.match(/\.diagnostic-dialog\.settings-dialog \{([^}]*)\}/)[1];
  assert.doesNotMatch(dialogRule, /display:\s*grid/);
  assert.match(dialogRule, /display:\s*flex/);
  assert.match(dialogRule, /flex-direction:\s*column/);
  assert.doesNotMatch(dialogRule, /overflow:\s*hidden/);
  assert.match(dialogRule, /max-height:\s*min\(650px, calc\(100vh - 60px\)\)/);
  const frameRule = css.match(/(?:^|\n)\.settings-frame \{([^}]*)\}/)[1];
  assert.match(frameRule, /display:\s*flex/);
  assert.match(frameRule, /flex:\s*1 1 auto/);
  assert.match(frameRule, /min-height:\s*0/);
  assert.match(frameRule, /flex-direction:\s*column/);
  assert.match(css, /\.settings-frame > \.dialog-heading,\s*\.settings-frame > \.settings-footnote\s*\{[^}]*flex:\s*0 0 auto/s);
  assert.match(css, /\.settings-frame > \.settings-list\s*\{[^}]*flex:\s*1 1 auto/s);
  const listRule = css.match(/(?:^|\n)\.settings-list \{([^}]*)\}/)[1];
  assert.match(listRule, /min-height:\s*0/);
  assert.match(listRule, /height:\s*auto/);
  assert.match(listRule, /overflow-y:\s*auto/);
  assert.match(extension, /<dialog class="diagnostic-dialog settings-dialog"[^>]*>\s*<div class="settings-frame">\s*<div class="dialog-heading">[\s\S]*Repository Settings[\s\S]*Close[\s\S]*<div class="settings-list"[^>]*>[\s\S]*<div class="settings-footnote">/);
});

test("app.css keeps the settings dialog bounded, single-scroll and wrap-safe", () => {
  assert.ok(css.includes(".diagnostic-dialog.settings-dialog"));
  assert.ok(css.includes("width: min(880px, calc(100vw - 40px))"));
  assert.doesNotMatch(css, /\.settings-dialog[^}]*height:\s*calc\(100% - 92px\)/s);
  assert.ok(css.includes("height: min(650px, calc(100vh - 60px))"));
  assert.ok(css.includes(".settings-list {"));
  assert.ok(css.includes("height: auto"));
  assert.ok(css.includes(".settings-state"));
  assert.ok(css.includes(".settings-copy strong"));
  assert.ok(css.includes("overflow-wrap: anywhere"));
  assert.ok(css.includes(".settings-metric-grid,"));
  assert.ok(css.includes(".settings-language-grid { grid-template-columns: 1fr; }"));
});

test("narrow wrapped settings footer stays inside the frame and leaves only the list scrollable", () => {
  const dialogHeight = 300;
  const headerHeight = 68;
  const wrappedFooterHeight = 96;
  const listContentHeight = 520;
  const listHeight = Math.max(0, dialogHeight - headerHeight - wrappedFooterHeight);
  const footerBottom = headerHeight + listHeight + wrappedFooterHeight;

  assert.strictEqual(listHeight, 136);
  assert.strictEqual(footerBottom, dialogHeight);
  assert.ok(listContentHeight > listHeight, "fixture must require list scrolling");
  assert.match(css, /@media \(max-width: 620px\)[\s\S]*?\.settings-footnote\s*\{[^}]*overflow-wrap:\s*anywhere/);
  const footnoteRule = css.match(/(?:^|\r?\n\r?\n)\.settings-footnote \{([^}]*)\}/)[1];
  assert.match(footnoteRule, /min-height:\s*40px/);
  assert.doesNotMatch(footnoteRule, /(?:^|\n)\s*height:\s*40px/);
  assert.doesNotMatch(css, /\.settings-dialog[^}]*overflow:\s*(?:auto|scroll|hidden)/s);
});

// ── Minimal, dependency-free DOM harness ───────────────────────────────────
// Executes the real vscode-extension/media/app.js inside a vm context so the
// Models modal's actual render/focus/scroll code runs under test, without
// installing jsdom or any other package. Only the handful of DOM primitives
// app.js actually touches are implemented; anything else auto-vivifies a
// generic stub so unrelated render paths never crash the load.
function toCamel(kebab) {
  return kebab.replace(/-([a-z0-9])/g, (_, c) => c.toUpperCase());
}

function makeTextNode(text) {
  return { textContent: String(text), parentNode: null, children: [], tagName: null, dataset: {} };
}

function selectorParts(selector) {
  const parts = [];
  const re = /(#[^.#[\s]+)|(\.[^.#[\s]+)|(\[[^\]]+\])|([a-zA-Z][\w-]*)/g;
  let m;
  while ((m = re.exec(selector))) parts.push(m[0]);
  return parts;
}

function attrValue(el, attr) {
  if (attr.startsWith("data-")) return el.dataset ? el.dataset[toCamel(attr.slice(5))] : undefined;
  return el._attrs ? el._attrs[attr] : undefined;
}

function matchesPart(el, part) {
  if (!el) return false;
  if (part[0] === "#") return el.id === part.slice(1);
  if (part[0] === ".") return Boolean(el.classList) && el.classList.contains(part.slice(1));
  if (part[0] === "[") {
    const inner = part.slice(1, -1);
    const eq = inner.indexOf("=");
    if (eq === -1) return attrValue(el, inner.trim()) !== undefined;
    const attr = inner.slice(0, eq).trim();
    const value = inner.slice(eq + 1).trim().replace(/^['"]|['"]$/g, "");
    return attrValue(el, attr) === value;
  }
  return Boolean(el.tagName) && el.tagName.toLowerCase() === part.toLowerCase();
}

function matchesSelector(el, selector) {
  const parts = selectorParts(selector);
  return parts.length > 0 && parts.every((part) => matchesPart(el, part));
}

function queryAll(root, selector) {
  const results = [];
  const walk = (node) => {
    for (const child of node.children || []) {
      if (matchesSelector(child, selector)) results.push(child);
      walk(child);
    }
  };
  walk(root);
  return results;
}

class FakeClassList {
  constructor(el) {
    this.el = el;
    this.set = new Set();
  }
  add(...names) { names.forEach((n) => this.set.add(n)); }
  remove(...names) { names.forEach((n) => this.set.delete(n)); }
  toggle(name, force) {
    const has = this.set.has(name);
    const next = force === undefined ? !has : Boolean(force);
    if (next) this.set.add(name);
    else this.set.delete(name);
    return next;
  }
  contains(name) { return this.set.has(name); }
}

class FakeFragment {
  constructor() {
    this.__isFragment = true;
    this.children = [];
  }
  appendChild(node) { node.parentNode = this; this.children.push(node); return node; }
  append(...nodes) { nodes.forEach((n) => this.appendChild(typeof n === "string" ? makeTextNode(n) : n)); }
}

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.parentNode = null;
    this._attrs = {};
    this.dataset = {};
    this._listeners = {};
    this._text = "";
    this.classList = new FakeClassList(this);
    this.id = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.type = "";
    this.open = false;
    this.style = {};
    this.scrollTop = 0;
    this.scrollHeight = 0;
  }
  get className() { return Array.from(this.classList.set).join(" "); }
  get childNodes() { return this.children; }
  set className(value) {
    this.classList.set = new Set(String(value || "").split(/\s+/).filter(Boolean));
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(value) {
    this.children.forEach((c) => { c.parentNode = null; });
    this.children = [];
    this._text = value == null ? "" : String(value);
  }
  setAttribute(name, value) { this._attrs[name] = String(value); }
  getAttribute(name) { return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null; }
  removeChildRef(node) { this.children = this.children.filter((c) => c !== node); }
  appendChild(node) {
    if (node && node.__isFragment) {
      const kids = node.children.slice();
      node.children = [];
      kids.forEach((k) => this.appendChild(k));
      return node;
    }
    if (node && node.parentNode && typeof node.parentNode.removeChildRef === "function") {
      node.parentNode.removeChildRef(node);
    }
    node.parentNode = this;
    this.children.push(node);
    return node;
  }
  append(...nodes) { nodes.forEach((n) => this.appendChild(typeof n === "string" ? makeTextNode(n) : n)); }
  prepend(...nodes) {
    nodes.reverse().forEach((n) => {
      const node = typeof n === "string" ? makeTextNode(n) : n;
      node.parentNode = this;
      this.children.unshift(node);
    });
  }
  replaceChildren(...nodes) {
    this.children.forEach((c) => { c.parentNode = null; });
    this.children = [];
    this._text = "";
    nodes.forEach((n) => this.appendChild(typeof n === "string" ? makeTextNode(n) : n));
  }
  remove() { if (this.parentNode) this.parentNode.removeChildRef(this); }
  contains(node) {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentNode;
    }
    return false;
  }
  closest(selector) {
    let cur = this;
    while (cur) {
      if (matchesSelector(cur, selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  matches(selector) { return matchesSelector(this, selector); }
  querySelector(selector) { return queryAll(this, selector)[0] || null; }
  querySelectorAll(selector) { return queryAll(this, selector); }
  addEventListener(type, handler) { (this._listeners[type] ||= []).push(handler); }
  removeEventListener(type, handler) {
    if (this._listeners[type]) this._listeners[type] = this._listeners[type].filter((h) => h !== handler);
  }
  // Test-only: invokes handlers registered via addEventListener, simulating a
  // delegated DOM event (`event.target` is the descendant that "received" it).
  _trigger(type, target) {
    const evt = { type, target: target || this, currentTarget: this, preventDefault() {}, stopPropagation() {} };
    for (const handler of this._listeners[type] || []) handler(evt);
    return evt;
  }
  focus() { FAKE_DOC._activeElement = this; }
  blur() { if (FAKE_DOC._activeElement === this) FAKE_DOC._activeElement = FAKE_DOC.body; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  scrollIntoView() {}
}

let FAKE_DOC = null;

class FakeDocument {
  constructor() {
    this.body = new FakeElement("body");
    this.documentElement = new FakeElement("html");
    this.scrollingElement = this.documentElement;
    this._idRegistry = new Map();
    this._activeElement = this.body;
    this._listeners = {};
    FAKE_DOC = this;
  }
  get activeElement() { return this._activeElement; }
  createElement(tag) { return new FakeElement(tag); }
  createTextNode(text) { return makeTextNode(text); }
  createDocumentFragment() { return new FakeFragment(); }
  getElementById(id) {
    if (!this._idRegistry.has(id)) {
      const el = new FakeElement("div");
      el.id = id;
      this._idRegistry.set(id, el);
    }
    return this._idRegistry.get(id);
  }
  querySelector(selector) {
    if (selector[0] === "#") return this.getElementById(selector.slice(1));
    return this.body.querySelector(selector);
  }
  querySelectorAll(selector) {
    if (selector[0] === "#") {
      const el = this.querySelector(selector);
      return el ? [el] : [];
    }
    return this.body.querySelectorAll(selector);
  }
  addEventListener(type, handler) { (this._listeners[type] ||= []).push(handler); }
}

function buildDomHarness() {
  const document = new FakeDocument();
  const productionSeed = document.createElement("div");
  productionSeed.className = "panel-state";
  productionSeed.textContent = "Loading settings";
  document.getElementById("settings-list").appendChild(productionSeed);
  const sandbox = {
    document,
    console,
    setTimeout: () => 0,
    clearTimeout: () => {},
  };
  sandbox.window = sandbox;
  sandbox.__windowListeners = {};
  sandbox.addEventListener = (type, handler) => { (sandbox.__windowListeners[type] ||= []).push(handler); };
  sandbox.__posted = [];
  sandbox.acquireVsCodeApi = () => ({
    postMessage: (msg) => { sandbox.__posted.push(msg); },
    getState: () => sandbox.__state || {},
    setState: (s) => { sandbox.__state = s; },
  });
  const context = vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(root, "media", "manager_console.js"), "utf8"), context, { filename: "manager_console.js" });
  vm.runInContext(app, context, { filename: "app.js" });
  const run = (code) => vm.runInContext(code, context);
  run(`(() => {
    const dialog = elements.settingsDialog;
    const heading = document.createElement("div");
    heading.className = "dialog-heading settings-frame-heading";
    const titleWrap = document.createElement("div");
    const title = document.createElement("h2");
    title.textContent = "Repository Settings";
    titleWrap.append(title, elements.settingsSummary);
    const close = document.createElement("button");
    close.type = "button";
    close.dataset.closeDialog = "settings-dialog";
    close.textContent = "Close";
    heading.append(titleWrap, close);
    const footnote = document.createElement("div");
    footnote.className = "settings-footnote";
    footnote.textContent = "Repository-local settings";
    dialog.replaceChildren(heading, elements.settingsList, footnote);
  })();`);
  return { context, run, document };
}

function baseModelPolicyPayload(workers, providers) {
  return {
    ok: true,
    revision: 3,
    features: { source_graph: true, session_manager: true, ai_memory: true, knowledge_base: true, context_graph: false },
    model_policy: {
      ok: true,
      revision: 5,
      providers,
      catalog: { discovered_model_count: workers.length, workers },
    },
    source_graph_policy: {
      ok: true,
      revision: 1,
      enabled_count: 1,
      language_count: 1,
      languages: [{ id: "js", label: "JavaScript", capability: "semantic", extensions: [".js"], enabled: true }],
    },
    retention_policy: {
      logs_days: 7, terminal_runs_days: 30, archived_tasks_days: 90,
      source_graph_generations: 3, worktree_max_bytes: 1000000,
    },
  };
}

const WORKERS_WITH_GLM = [
  { provider: "openai", adapter: "vscode_lm", model: "gpt-a", worker_id: "w1", effective_enabled: true, catalog_enabled: true },
  { provider: "openai", adapter: "vscode_lm", model: "gpt-b", worker_id: "w2", effective_enabled: true, catalog_enabled: true },
  { provider: "glm", adapter: "vscode_lm", model: "glm-4", worker_id: "w3", effective_enabled: true, catalog_enabled: true },
  { provider: "glm", adapter: "vscode_lm", model: "glm-4-air", worker_id: "w4", effective_enabled: true, catalog_enabled: true },
];

function renderPayload(run, workers, providers) {
  const payload = baseModelPolicyPayload(workers, providers);
  run(`renderSettings(${JSON.stringify(payload)});`);
}

// Each run() call compiles as its own vm script sharing the harness's global
// lexical scope, so top-level `const`/`let` names collide across repeated
// calls. Wrapping every multi-statement snippet in an IIFE keeps them scoped.
function focusModelsTab(run) {
  run(`(() => {
    const tabButton = Array.from(elements.settingsList.querySelectorAll("[data-settings-tab]"))
      .find((b) => b.dataset.settingsTab === "models");
    elements.settingsList._trigger("click", tabButton);
  })();`);
}

function focusRoute(run, provider, model) {
  run(`(() => {
    const route = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelProvider === ${JSON.stringify(provider)} && i.dataset.modelName === ${JSON.stringify(model)});
    route.focus();
  })();`);
}

test("Models modal preserves active control identity, Models tab and scroll across repeated re-renders", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, glm: true };

  renderPayload(run, WORKERS_WITH_GLM, providers);
  focusModelsTab(run);
  assert.strictEqual(run("state.settingsTab"), "models");

  for (let iteration = 0; iteration < 2; iteration += 1) {
    // Focus the glm-4 route checkbox and establish distinct scroll positions
    // at every level the fix is responsible for (settings-list, the dialog
    // itself, and the page behind it).
    focusRoute(run, "glm", "glm-4");
    run("elements.settingsList.scrollTop = 120; elements.settingsList.scrollHeight = 5000;");
    run("elements.settingsDialog.scrollTop = 7;");
    run("document.scrollingElement.scrollTop = 33;");

    renderPayload(run, WORKERS_WITH_GLM, providers);

    assert.strictEqual(run("state.settingsTab"), "models", "settings tab must not reset on re-render");
    assert.strictEqual(
      run('Array.from(elements.settingsList.querySelectorAll("[data-settings-panel]")).find((s) => s.dataset.settingsPanel === "models").hidden'),
      false,
      "Models panel must remain visible after re-render",
    );
    assert.strictEqual(run("elements.settingsList.children.length > 0"), true, "settings list must not render blank");
    assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelProvider"), "glm");
    assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelName"), "glm-4");
    assert.strictEqual(run("elements.settingsList.scrollTop"), 120);
    assert.strictEqual(run("elements.settingsDialog.scrollTop"), 7);
    assert.strictEqual(run("document.scrollingElement.scrollTop"), 33);
  }
});

test("Models modal falls back to a surviving provider control when the focused route disappears", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, glm: true };
  renderPayload(run, WORKERS_WITH_GLM, providers);

  focusRoute(run, "glm", "glm-4");
  run("elements.settingsList.scrollTop = 45; elements.settingsList.scrollHeight = 5000;");

  const workersWithoutGlm4 = WORKERS_WITH_GLM.filter((w) => w.model !== "glm-4");
  renderPayload(run, workersWithoutGlm4, providers);

  assert.strictEqual(run("elements.settingsList.children.length > 0"), true);
  // The exact glm-4 row is gone; the fallback must still land on a real,
  // currently visible control that belongs to the same surviving provider
  // (either the provider switch itself or a sibling route) -- never nothing.
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelProvider"), "glm");
  assert.strictEqual(
    run('Boolean(document.activeElement && elements.settingsList.contains(document.activeElement))'),
    true,
    "fallback control must be a real node still attached to the settings list",
  );
  assert.strictEqual(run("elements.settingsList.scrollTop"), 45);
});

test("Models modal falls back to the Models tab when the entire provider disappears", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, glm: true };
  renderPayload(run, WORKERS_WITH_GLM, providers);

  focusModelsTab(run);
  focusRoute(run, "glm", "glm-4");

  const openaiOnlyWorkers = WORKERS_WITH_GLM.filter((w) => w.provider !== "glm");
  renderPayload(run, openaiOnlyWorkers, { openai: true });

  assert.strictEqual(run("elements.settingsList.children.length > 0"), true, "modal must not go blank");
  assert.strictEqual(run("state.settingsTab"), "models", "tab selection itself must survive the fallback");
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.settingsTab"), "models");
});

test("Settings dialog renders a nonblank loading shell before the first settings payload", () => {
  const { run } = buildDomHarness();

  run('elements.openSettings._trigger("click", elements.openSettings);');

  assert.strictEqual(run("elements.settingsDialog.open"), true);
  assert.strictEqual(run("elements.settingsSummary.textContent"), "Loading repository feature settings");
  assert.strictEqual(run("elements.settingsList.children.length > 0"), true);
  assert.match(run("elements.settingsList.textContent"), /Loading repository feature settings/);
  assert.strictEqual(run('elements.settingsList.getAttribute("aria-busy")'), null);
  // The manager-chat sidebar now starts unconditionally on load and posts its
  // own status messages (e.g. managerLoopStatus) before any settings-dialog
  // interaction; this test predates that feature and only cares about the
  // settings-dialog handshake, so it filters to those message types. The
  // invariant that still matters -- requestSettings posted at most once while
  // opening the dialog -- is exactly what this filtered equality enforces.
  assert.deepStrictEqual(
    run('__posted.map((msg) => msg.type).filter((type) => type === "ready" || type === "requestSettings")'),
    ["ready", "requestSettings"],
  );
});

test("Settings dialog re-requests settings after a request ends in error", () => {
  const { run } = buildDomHarness();

  // A host-side error is one of the ways a pending requestSettings can end
  // without a "settings" reply; it must not leave the dialog stuck refusing
  // to retry.
  run('__windowListeners.message.forEach((fn) => fn({ data: { type: "error", message: "x" } }));');
  run('elements.openSettings._trigger("click", elements.openSettings);');

  assert.deepStrictEqual(
    run('__posted.map((msg) => msg.type).filter((type) => type === "ready" || type === "requestSettings")'),
    ["ready", "requestSettings", "requestSettings"],
  );
});

test("Models modal preserves pending controls through pending payload, then clears on error and recovery", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, glm: true };
  renderPayload(run, WORKERS_WITH_GLM, providers);
  focusModelsTab(run);
  focusRoute(run, "glm", "glm-4");
  run("elements.settingsDialog.showModal(); elements.settingsList.scrollTop = 88; elements.settingsDialog.scrollTop = 6; document.scrollingElement.scrollTop = 21;");

  run(`(() => {
    const route = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelProvider === "glm" && i.dataset.modelName === "glm-4");
    route.checked = false;
    elements.settingsList._trigger("change", route);
  })();`);

  assert.strictEqual(run("elements.settingsDialog.open"), true);
  assert.strictEqual(run('elements.settingsList.getAttribute("aria-busy")'), "true");
  assert.strictEqual(run("document.activeElement && document.activeElement.disabled"), true);
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.settingsPending"), "true");
  assert.deepStrictEqual(JSON.parse(run("JSON.stringify(__posted.slice(-1)[0])")), {
    type: "updateModelSetting",
    provider: "glm",
    adapter: "vscode_lm",
    model: "glm-4",
    enabled: false,
    expectedRevision: 5,
  });

  run('renderSettings({ ok: true, revision: 6, features: null });');
  assert.strictEqual(run("elements.settingsDialog.open"), true);
  assert.strictEqual(run("state.settingsTab"), "models");
  assert.strictEqual(run("elements.settingsSummary.textContent"), "Loading repository feature settings");
  assert.strictEqual(run("elements.settingsList.children.length > 0"), true);
  assert.match(run("elements.settingsList.textContent"), /Repository model routes/);
  assert.strictEqual(run('elements.settingsList.getAttribute("aria-busy")'), "true");
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelProvider"), "glm");
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelName"), "glm-4");
  assert.strictEqual(run("document.activeElement && document.activeElement.disabled"), true);
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.settingsPending"), "true");
  assert.strictEqual(run("elements.settingsList.scrollTop"), 88);
  assert.strictEqual(run("elements.settingsDialog.scrollTop"), 6);
  assert.strictEqual(run("document.scrollingElement.scrollTop"), 21);

  run('renderSettings({ ok: false, error: "Rejected settings update" });');
  assert.strictEqual(run("elements.settingsDialog.open"), true);
  assert.strictEqual(run("elements.settingsSummary.textContent"), "Rejected settings update");
  assert.match(run("elements.settingsList.textContent"), /Repository model routes/);
  assert.strictEqual(run('elements.settingsList.getAttribute("aria-busy")'), "false");
  assert.strictEqual(run("document.activeElement && document.activeElement.disabled"), false);

  const recovered = baseModelPolicyPayload(WORKERS_WITH_GLM, providers);
  recovered.revision = 7;
  recovered.model_policy.revision = 6;
  run(`renderSettings(${JSON.stringify(recovered)});`);
  assert.strictEqual(run("elements.settingsSummary.textContent"), "Repository-local · revision 7");
  assert.strictEqual(run('elements.settingsList.getAttribute("aria-busy")'), "false");
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelProvider"), "glm");
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelName"), "glm-4");
  assert.strictEqual(run("document.activeElement && document.activeElement.disabled"), false);
});

test("Repository Settings frame survives open, pending, toggle error and recovery without blank overlay", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, glm: true };

  const frameState = () => JSON.parse(run(`JSON.stringify((() => ({
    open: elements.settingsDialog.open,
    dialogChildren: elements.settingsDialog.children.length,
    listParentIsDialog: elements.settingsList.parentNode === elements.settingsDialog,
    title: elements.settingsDialog.querySelector("h2")?.textContent || "",
    close: elements.settingsDialog.querySelector("[data-close-dialog]")?.textContent || "",
    tabCount: elements.settingsList.querySelectorAll("[data-settings-tab]").length,
    activeTab: state.settingsTab,
    modelsVisible: Boolean(Array.from(elements.settingsList.querySelectorAll("[data-settings-panel]"))
      .find((panel) => panel.dataset.settingsPanel === "models" && panel.hidden === false)),
    text: elements.settingsList.textContent,
    busy: elements.settingsList.getAttribute("aria-busy"),
    scrollTop: elements.settingsList.scrollTop,
    dialogScrollTop: elements.settingsDialog.scrollTop,
    pageScrollTop: document.scrollingElement.scrollTop,
    activeProvider: document.activeElement && document.activeElement.dataset.modelProvider,
    activeModel: document.activeElement && document.activeElement.dataset.modelName,
    activeDisabled: Boolean(document.activeElement && document.activeElement.disabled),
  }))())`));
  const assertFrame = (label) => {
    const frame = frameState();
    assert.strictEqual(frame.open, true, `${label}: dialog must stay open`);
    assert.strictEqual(frame.dialogChildren, 3, `${label}: frame/list/footer geometry must stay stable`);
    assert.strictEqual(frame.listParentIsDialog, true, `${label}: settings list must remain inside dialog root`);
    assert.strictEqual(frame.title, "Repository Settings", `${label}: title must stay visible`);
    assert.strictEqual(frame.close, "Close", `${label}: close affordance must stay visible`);
    assert.ok(frame.tabCount >= 5, `${label}: tabs must stay visible`);
    assert.match(frame.text, /Loading repository feature settings|Repository model routes|Rejected settings update|recovered/, `${label}: body must not be blank`);
    return frame;
  };

  run('elements.openSettings._trigger("click", elements.openSettings);');
  assertFrame("open loading shell");

  run('renderSettings({ ok: true, revision: 4, features: null });');
  assertFrame("first pending payload");

  renderPayload(run, WORKERS_WITH_GLM, providers);
  focusModelsTab(run);
  focusRoute(run, "glm", "glm-4");
  run("elements.settingsList.scrollTop = 77; elements.settingsDialog.scrollTop = 5; document.scrollingElement.scrollTop = 19;");
  let frame = assertFrame("valid payload");
  assert.strictEqual(frame.activeTab, "models");
  assert.strictEqual(frame.modelsVisible, true);
  assert.match(frame.text, /Repository model routes/);

  run(`(() => {
    const route = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelProvider === "glm" && i.dataset.modelName === "glm-4");
    route.checked = false;
    elements.settingsList._trigger("change", route);
  })();`);
  frame = assertFrame("toggle pending");
  assert.strictEqual(frame.busy, "true");
  assert.strictEqual(frame.activeDisabled, true);
  assert.strictEqual(frame.activeProvider, "glm");
  assert.strictEqual(frame.activeModel, "glm-4");

  run('renderSettings({ ok: false, error: "Rejected settings update" });');
  frame = assertFrame("pending error");
  assert.strictEqual(frame.busy, "false");
  assert.strictEqual(frame.activeDisabled, false);
  assert.strictEqual(frame.scrollTop, 77);
  assert.strictEqual(frame.dialogScrollTop, 5);
  assert.strictEqual(frame.pageScrollTop, 19);
  assert.match(frame.text, /Repository model routes/);

  const recovered = baseModelPolicyPayload(WORKERS_WITH_GLM, providers);
  recovered.revision = 7;
  recovered.model_policy.revision = 6;
  run(`renderSettings(${JSON.stringify(recovered)});`);
  frame = assertFrame("recovery");
  assert.strictEqual(frame.activeTab, "models");
  assert.strictEqual(frame.modelsVisible, true);
  assert.strictEqual(frame.activeProvider, "glm");
  assert.strictEqual(frame.activeModel, "glm-4");
  assert.strictEqual(frame.scrollTop, 77);
  assert.strictEqual(frame.dialogScrollTop, 5);
  assert.strictEqual(frame.pageScrollTop, 19);
});

test("Settings CSS declares stable desktop and narrow modal geometry with list-only scroll", () => {
  assert.ok(css.includes("min-width: min(520px, calc(100vw - 40px))"));
  assert.ok(css.includes("max-height: min(650px, calc(100vh - 60px))"));
  assert.ok(css.includes("width: calc(100vw - 24px)"));
  assert.ok(css.includes("max-height: calc(100vh - 24px)"));
  assert.ok(css.includes("overflow: hidden"));
  assert.ok(css.includes("overflow-y: auto"));
  assert.ok(css.includes("overscroll-behavior: contain"));
});

const WORKERS_WITH_OPENCODE = [
  { provider: "openai", adapter: "vscode_lm", model: "gpt-a", worker_id: "w1", effective_enabled: true, catalog_enabled: true },
  { provider: "opencode", adapter: "opencode_cli", model: "opencode/nano-free", worker_id: "oc-free", effective_enabled: true, catalog_enabled: true, free: true, discovered_from_opencode: true },
  { provider: "openai", adapter: "opencode_cli", model: "openai/gpt-4o", worker_id: "oc-openai", effective_enabled: false, catalog_enabled: true, discovered_from_opencode: true },
  { provider: "anthropic", adapter: "opencode_cli", model: "anthropic/claude-unknown", worker_id: "oc-anthropic", effective_enabled: false, catalog_enabled: true, discovered_from_opencode: true },
];

test("Models tree nests provider families as parents with model routes as children, and never renders them as flat peers", () => {
  const { run } = buildDomHarness();
  renderPayload(run, WORKERS_WITH_GLM, { openai: true, glm: true });
  focusModelsTab(run);

  const familyNames = run(
    'Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]")).map((b) => b.dataset.modelFamilyToggle).sort()',
  );
  assert.deepStrictEqual([...familyNames], ["glm", "openai"]);

  const glmChildModels = run(`(() => {
    const toggle = Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]"))
      .find((b) => b.dataset.modelFamilyToggle === "glm");
    const wrap = toggle.closest(".settings-model-family");
    const children = wrap.querySelector(".settings-model-family-children");
    return Array.from(children.querySelectorAll("input")).map((i) => i.dataset.modelName).sort();
  })()`);
  assert.deepStrictEqual([...glmChildModels], ["glm-4", "glm-4-air"]);

  const flatPeers = run(`(() => {
    const panel = Array.from(elements.settingsList.querySelectorAll("[data-settings-panel]"))
      .find((p) => p.dataset.settingsPanel === "models");
    return panel.children.filter((c) => c.className !== "settings-group-heading" && c.className !== "settings-model-family").length;
  })()`);
  assert.strictEqual(
    flatPeers,
    0,
    "the models panel must contain only the heading and one .settings-model-family wrapper per family; provider and route rows must never sit as flat peers",
  );
});

test("all dynamically discovered OpenCode routes group under one OpenCode parent regardless of upstream provider prefix, preserving exact model identity", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, opencode: true, anthropic: true };
  renderPayload(run, WORKERS_WITH_OPENCODE, providers);
  focusModelsTab(run);

  const familyNames = run(
    'Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]")).map((b) => b.dataset.modelFamilyToggle).sort()',
  );
  assert.deepStrictEqual([...familyNames], ["openai", "opencode"]);

  const opencodeChildModels = run(`(() => {
    const toggle = Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]"))
      .find((b) => b.dataset.modelFamilyToggle === "opencode");
    const wrap = toggle.closest(".settings-model-family");
    const children = wrap.querySelector(".settings-model-family-children");
    return Array.from(children.querySelectorAll("input")).map((i) => i.dataset.modelName).sort();
  })()`);
  assert.deepStrictEqual([...opencodeChildModels], [
    "anthropic/claude-unknown",
    "openai/gpt-4o",
    "opencode/nano-free",
  ]);

  const openaiChildModels = run(`(() => {
    const toggle = Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]"))
      .find((b) => b.dataset.modelFamilyToggle === "openai");
    const wrap = toggle.closest(".settings-model-family");
    const children = wrap.querySelector(".settings-model-family-children");
    return Array.from(children.querySelectorAll("input")).map((i) => i.dataset.modelName);
  })()`);
  assert.deepStrictEqual([...openaiChildModels], ["gpt-a"], "the real openai vscode_lm route must stay under the openai family, not opencode");
});

test("Models tree parent toggle is keyboard-operable, exposes aria-expanded/aria-controls, hides children without removing them, and the collapse state survives a full re-render", () => {
  const { run } = buildDomHarness();
  renderPayload(run, WORKERS_WITH_GLM, { openai: true, glm: true });
  focusModelsTab(run);

  const before = run(`(() => {
    const toggle = Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]"))
      .find((b) => b.dataset.modelFamilyToggle === "glm");
    return { expanded: toggle.getAttribute("aria-expanded"), controls: toggle.getAttribute("aria-controls"), tag: toggle.tagName };
  })()`);
  assert.strictEqual(before.expanded, "true");
  assert.strictEqual(before.tag, "BUTTON", "the disclosure control must be a native, keyboard-operable button");
  assert.ok(before.controls, "aria-controls must reference the children container");

  const clickToggle = () => run(`(() => {
    const toggle = Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]"))
      .find((b) => b.dataset.modelFamilyToggle === "glm");
    elements.settingsList._trigger("click", toggle);
  })();`);
  const state = () => run(`(() => {
    const toggle = Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]"))
      .find((b) => b.dataset.modelFamilyToggle === "glm");
    const wrap = toggle.closest(".settings-model-family");
    const children = wrap.querySelector(".settings-model-family-children");
    return { expanded: toggle.getAttribute("aria-expanded"), hidden: children.hidden, routeCount: children.querySelectorAll("input").length };
  })()`);

  clickToggle();
  let after = state();
  assert.strictEqual(after.expanded, "false");
  assert.strictEqual(after.hidden, true);
  assert.strictEqual(after.routeCount, 2, "collapsed children remain in the DOM, only visually hidden");

  clickToggle();
  after = state();
  assert.strictEqual(after.expanded, "true");
  assert.strictEqual(after.hidden, false);

  clickToggle();
  renderPayload(run, WORKERS_WITH_GLM, { openai: true, glm: true });
  after = state();
  assert.strictEqual(after.expanded, "false", "collapse state must persist across a full settings re-render, not just local DOM state");
  assert.strictEqual(after.hidden, true);
});

test("Models tree preserves focus on a nested OpenCode child route across a full re-render", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, opencode: true, anthropic: true };
  renderPayload(run, WORKERS_WITH_OPENCODE, providers);
  focusModelsTab(run);
  focusRoute(run, "opencode", "opencode/nano-free");

  renderPayload(run, WORKERS_WITH_OPENCODE, providers);

  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelProvider"), "opencode");
  assert.strictEqual(run("document.activeElement && document.activeElement.dataset.modelName"), "opencode/nano-free");
});

test("OpenCode free route is grouped under the OpenCode parent, is checked, and its truth line reports free cost", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, opencode: true, anthropic: true };
  renderPayload(run, WORKERS_WITH_OPENCODE, providers);
  focusModelsTab(run);

  const detail = run(`(() => {
    const input = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelName === "opencode/nano-free");
    const label = input.closest("label");
    return { provider: input.dataset.modelProvider, text: label.textContent, checked: input.checked };
  })()`);
  assert.strictEqual(detail.provider, "opencode");
  assert.match(detail.text, /free/);
  assert.strictEqual(detail.checked, true);
});

test("OpenCode openai/* child starts disabled, warns about shared OpenAI/Codex budget, and toggling posts the opencode policy provider, not the upstream openai identity", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, opencode: true, anthropic: true };
  renderPayload(run, WORKERS_WITH_OPENCODE, providers);
  focusModelsTab(run);

  const before = run(`(() => {
    const input = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelName === "openai/gpt-4o");
    const label = input.closest("label");
    return { checked: input.checked, provider: input.dataset.modelProvider, adapter: input.dataset.modelAdapter, text: label.textContent };
  })()`);
  assert.strictEqual(before.checked, false, "OpenCode openai/* routes must start disabled until the owner explicitly enables them");
  assert.strictEqual(before.provider, "opencode");
  assert.strictEqual(before.adapter, "opencode_cli");
  assert.match(before.text, /OpenAI\/Codex/);

  run(`(() => {
    const input = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelName === "openai/gpt-4o");
    input.checked = true;
    elements.settingsList._trigger("change", input);
  })();`);

  assert.deepStrictEqual(JSON.parse(run("JSON.stringify(__posted.slice(-1)[0])")), {
    type: "updateModelSetting",
    provider: "opencode",
    adapter: "opencode_cli",
    model: "openai/gpt-4o",
    enabled: true,
    expectedRevision: 5,
  });
});

test("a route with no reported cost shows cost unknown and is never labeled free", () => {
  const { run } = buildDomHarness();
  const providers = { openai: true, opencode: true, anthropic: true };
  renderPayload(run, WORKERS_WITH_OPENCODE, providers);
  focusModelsTab(run);

  const text = run(`(() => {
    const input = Array.from(elements.settingsList.querySelectorAll("input"))
      .find((i) => i.dataset.modelName === "anthropic/claude-unknown");
    return input.closest("label").textContent;
  })()`);
  assert.match(text, /cost unknown/);
  assert.doesNotMatch(text, /\bfree\b/);
});

test("empty OpenCode discovery renders no fabricated OpenCode parent, and a model-policy error renders a safe concise state with no stale family rows", () => {
  const { run } = buildDomHarness();
  renderPayload(run, WORKERS_WITH_GLM, { openai: true, glm: true });
  focusModelsTab(run);
  const openCodeToggles = run(
    'Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]")).filter((b) => b.dataset.modelFamilyToggle === "opencode").length',
  );
  assert.strictEqual(openCodeToggles, 0, "no OpenCode routes were discovered, so no OpenCode parent may be fabricated");

  run(`renderSettings({
    ok: true,
    revision: 9,
    features: { source_graph: true, session_manager: true, ai_memory: true, knowledge_base: true, context_graph: false },
    model_policy: { ok: false, error: "opencode discovery unavailable" },
    source_graph_policy: { ok: true, revision: 1, enabled_count: 0, language_count: 0, languages: [] },
    retention_policy: {},
  });`);
  assert.match(run("elements.settingsList.textContent"), /opencode discovery unavailable/);
  assert.strictEqual(
    run('Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]")).length'),
    0,
    "an errored model policy must render no family rows at all",
  );
});

test("a newly discovered OpenCode model identity renders correctly with no hardcoded model names in app.js", () => {
  assert.ok(
    !app.includes("never-seen-before-model-xyz"),
    "future discovered models must render from data alone, never require a source change",
  );
  const { run } = buildDomHarness();
  const NOVEL = [
    {
      provider: "mistral",
      adapter: "opencode_cli",
      model: "mistral/never-seen-before-model-xyz",
      worker_id: "novel",
      effective_enabled: false,
      catalog_enabled: true,
      discovered_from_opencode: true,
    },
  ];
  renderPayload(run, NOVEL, { opencode: true });
  focusModelsTab(run);
  const found = run(
    'Boolean(Array.from(elements.settingsList.querySelectorAll("input")).find((i) => i.dataset.modelName === "mistral/never-seen-before-model-xyz"))',
  );
  assert.strictEqual(found, true);
  const families = run(
    'Array.from(elements.settingsList.querySelectorAll("[data-model-family-toggle]")).map((b) => b.dataset.modelFamilyToggle)',
  );
  assert.deepStrictEqual([...families], ["opencode"]);
});

test("model family children rely on the existing bounded, scrollable settings list rather than introducing new unbounded growth", () => {
  const { run } = buildDomHarness();
  renderPayload(run, WORKERS_WITH_GLM, { openai: true, glm: true });
  focusModelsTab(run);
  const inlineHeightStyles = run(`(() => {
    const wraps = Array.from(elements.settingsList.querySelectorAll(".settings-model-family-children"));
    return wraps.some((w) => w.style && (w.style.height || w.style.maxHeight || w.style.minHeight));
  })()`);
  assert.strictEqual(
    inlineHeightStyles,
    false,
    "family children must not set their own height; the existing bounded/scrollable settings-list geometry stays authoritative",
  );
});
