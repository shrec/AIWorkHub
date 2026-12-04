"use strict";

// NF-2026-01181. The Development Rules header card owns a window, like Skills,
// Tool Recipes and Semantic Edit. These tests execute the SHIPPED webview source
// (codingFoundationDashboardSource) as well as the exported functions, because a
// helper missing from the shipped list is a ReferenceError only the webview sees.

const assert = require("assert");
const Module = require("module");
const path = require("path");
const test = require("node:test");
const vm = require("vm");

const extensionPath = path.resolve(__dirname, "..", "extension.js");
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
const generated = internals.codingFoundationDashboardSource();

function mockNode(initial) {
  const listeners = {};
  const node = Object.assign({
    tagName: "",
    className: "",
    title: "",
    open: false,
    attrs: {},
    dataset: {},
    style: {},
    children: [],
    ownText: "",
    listeners,
    setAttribute(name, next) {
      this.attrs[name] = next;
    },
    getAttribute(name) {
      return this.attrs[name];
    },
    addEventListener(type, fn) {
      listeners[type] = listeners[type] || [];
      listeners[type].push(fn);
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    click() {
      for (const fn of listeners.click || []) fn({ target: this, currentTarget: this });
    },
    showModal() {
      this.open = true;
    },
    close() {
      this.open = false;
    },
  }, initial || {});
  Object.defineProperty(node, "textContent", {
    get() {
      let text = node.ownText;
      for (const child of node.children) text += child.textContent;
      return text;
    },
    set(value) {
      node.ownText = String(value);
      node.children = [];
    },
    enumerable: true,
    configurable: true,
  });
  return node;
}

function descendants(node, out) {
  const acc = out || [];
  for (const child of node.children) {
    acc.push(child);
    descendants(child, acc);
  }
  return acc;
}

const fakeDocument = { createElement: (tag) => mockNode({ tagName: String(tag).toUpperCase() }) };

function harness() {
  const rules = mockNode({ attrs: { "data-state": "pending" } });
  const dialog = mockNode();
  const body = mockNode();
  const summary = mockNode();
  const nodes = {
    "header-development-rules": rules,
    "header-development-rules-value": mockNode(),
    "header-development-rules-detail": mockNode(),
    "coding-foundation-dialog": dialog,
    "coding-foundation-dialog-title": mockNode(),
    "coding-foundation-dialog-summary": summary,
    "coding-foundation-dialog-body": body,
  };
  let onMessage = null;
  vm.runInNewContext(generated, {
    document: {
      getElementById: (id) => nodes[id] || null,
      createElement: fakeDocument.createElement,
    },
    window: {
      addEventListener(type, listener) {
        if (type === "message") onMessage = listener;
      },
    },
  });
  return {
    rules,
    dialog,
    body,
    summary,
    nodes,
    send(payload, type = "snapshot") {
      onMessage({ data: { type, payload } });
    },
  };
}

const SCRIPT_TITLE = "<script>alert(1)</script>";

function measuredProjection(overrides) {
  return Object.assign({
    schema_id: internals.CODING_FOUNDATION_SCHEMAS.development_rules,
    state: "measured",
    ownership: "full",
    version: "1.0.0",
    digest_prefix: "59908f438934",
    declared_rule_count: 20,
    resolved_rule_count: 13,
    violation_evidence_state: "no_sample",
    manifest_path: ".aiworkhub/config/development_rules.json",
    languages: ["python", "javascript"],
    rules_total: 3,
    rules_truncated: false,
    quality_checks: [{
      id: "single_definition_boundary",
      scan_root: "src",
      pattern_count: 2,
      current_total: 4,
      reference_total: 5,
    }],
    rules: [
      {
        id: "cache_discipline",
        title: SCRIPT_TITLE,
        kind: "forbidden_pattern",
        severity: "error",
        languages: "python",
        paths: "src/**/*.py",
        applicable: true,
      },
      {
        id: "hot_path_allocation",
        title: "hot_path_allocation",
        kind: "performance",
        applicable: false,
      },
      { id: "coding_baseline", title: "coding_baseline", kind: "coding_convention", severity: "warning" },
    ],
  }, overrides || {});
}

test("languages sentence discloses a language total larger than the shown list", () => {
  const model = internals.codingFoundationRulesModel(measuredProjection({
    languages: ["python", "javascript", "typescript", "go", "rust", "java", "ruby", "kotlin"],
    languages_total: 11,
  }));
  const text = internals.codingFoundationRulesWindow(fakeDocument, null, model).textContent;
  assert.match(text, /showing 8 of 11/);
});

test("a 20-row projection renders 20 table rows with no truncation caption", () => {
  const rows = Array.from({ length: 20 }, (_, index) => ({
    id: `rule_${String(index).padStart(3, "0")}`,
    title: `rule ${index}`,
    kind: "forbidden_pattern",
    severity: "error",
    applicable: true,
  }));
  const model = internals.codingFoundationRulesModel(measuredProjection({
    rules: rows,
    rules_total: 20,
    rules_truncated: false,
    declared_rule_count: 20,
  }));
  const root = internals.codingFoundationRulesWindow(fakeDocument, null, model);
  const tableRows = descendants(root).filter((node) => node.className === "coding-foundation-rules-row");
  assert.equal(tableRows.length, 20);
  assert.doesNotMatch(root.textContent, /Showing the first/);
});

const absentProjection = {
  schema_id: internals.CODING_FOUNDATION_SCHEMAS.development_rules,
  state: "no_sample",
  ownership: "summary",
  reason: "manifest_absent",
  manifest_path: ".aiworkhub/config/development_rules.json",
};

test("header card is a dialog button like the other three", () => {
  const markup = internals.codingFoundationHeaderMarkup();
  assert.match(
    markup,
    /<button class="header-insight-card" id="header-development-rules" data-state="pending" type="button" data-foundation-kind="development_rules" aria-haspopup="dialog" aria-controls="coding-foundation-dialog"/,
  );
  assert.doesNotMatch(markup, /<div class="header-insight-card" id="header-development-rules"/);
});

test("absent manifest reads No manifest with the path, not No sample", () => {
  const model = internals.codingFoundationCardModel("development_rules", absentProjection);
  assert.strictEqual(model.state, "no_sample");
  assert.strictEqual(model.value, "No manifest");
  assert.strictEqual(model.detail, ".aiworkhub/config/development_rules.json");
  assert.doesNotMatch(model.value + model.detail, /No sample|No evidence/);
  const plain = internals.codingFoundationCardModel("development_rules", {
    schema_id: internals.CODING_FOUNDATION_SCHEMAS.development_rules,
    state: "no_sample",
  });
  assert.strictEqual(plain.value, "No sample");
  assert.strictEqual(plain.detail, "No evidence");
});

test("rules window lists every projected row and the manifest facts as text", () => {
  const model = internals.codingFoundationRulesModel(measuredProjection());
  const root = internals.codingFoundationRulesWindow(fakeDocument, null, model);
  const text = root.textContent;
  for (const id of ["cache_discipline", "hot_path_allocation", "coding_baseline"]) {
    assert.ok(text.includes(id), id);
  }
  assert.ok(text.includes("Version 1.0.0"));
  assert.ok(text.includes("59908f438934"));
  assert.ok(text.includes("20 declared"));
  assert.ok(text.includes("13 applicable"));
  assert.ok(text.includes(".aiworkhub/config/development_rules.json"));
  assert.ok(text.includes("Languages: python, javascript"));
  assert.ok(text.includes("single_definition_boundary"));
  assert.ok(text.includes("paths: src/**/*.py"));
  const rows = descendants(root).filter((node) => node.className === "coding-foundation-rules-row");
  assert.strictEqual(rows.length, 3);
  assert.ok(rows[0].textContent.includes("error"));
  assert.ok(rows[0].textContent.includes("yes"));
  assert.ok(rows[1].textContent.includes("no"));
  assert.ok(rows[1].textContent.includes("not declared"));
  assert.ok(rows[2].textContent.includes("unknown"));
});

test("a rule title containing a script tag renders as text", () => {
  const model = internals.codingFoundationRulesModel(measuredProjection());
  const root = internals.codingFoundationRulesWindow(fakeDocument, null, model);
  assert.ok(root.textContent.includes(SCRIPT_TITLE));
  const nodes = descendants(root);
  assert.ok(nodes.every((node) => node.tagName !== "SCRIPT"));
  assert.ok(nodes.every((node) => !("innerHTML" in node) && !("outerHTML" in node)));
});

test("no_sample violation evidence is not measured, never 0 violations", () => {
  const model = internals.codingFoundationRulesModel(measuredProjection());
  const text = internals.codingFoundationRulesWindow(fakeDocument, null, model).textContent;
  assert.match(text, /not measured/);
  assert.doesNotMatch(text, /\b0 violations?\b/);
  const measured = internals.codingFoundationRulesModel(
    measuredProjection({ violation_evidence_state: "measured", violation_count: 2 }),
  );
  assert.match(internals.codingFoundationRulesWindow(fakeDocument, null, measured).textContent, /2 violations recorded/);
});

test("a truncated rule list says how many of the total it shows", () => {
  const model = internals.codingFoundationRulesModel(
    measuredProjection({ rules_total: 20, rules_truncated: true }),
  );
  const text = internals.codingFoundationRulesWindow(fakeDocument, null, model).textContent;
  assert.match(text, /Showing the first 3 of 20 rules/);
});

test("absent manifest window says no rules, who is affected, and the path", () => {
  const model = internals.codingFoundationRulesModel(absentProjection);
  assert.strictEqual(model.absent, true);
  const text = internals.codingFoundationRulesWindow(fakeDocument, null, model).textContent;
  assert.match(text, /No development rules are declared/);
  assert.match(text, /Workers and reviewers receive no repository rules/);
  assert.ok(text.includes(".aiworkhub/config/development_rules.json"));
});

test("a summary projection yields no model so it cannot blank the rows", () => {
  const summary = measuredProjection({ ownership: "summary" });
  delete summary.rules;
  assert.strictEqual(internals.codingFoundationRulesModel(summary), null);
  assert.strictEqual(internals.codingFoundationRulesModel(undefined), null);
});

test("shipped source: clicking the card opens the dialog with the rules window", () => {
  const view = harness();
  view.send({ development_rules: measuredProjection() });
  assert.strictEqual(view.nodes["header-development-rules-value"].textContent, "20 rules");
  assert.strictEqual((view.rules.listeners.click || []).length, 1);
  view.rules.click();
  assert.strictEqual(view.dialog.open, true);
  assert.ok(view.body.textContent.includes("cache_discipline"));
  assert.ok(view.body.textContent.includes(SCRIPT_TITLE));
  assert.match(view.body.textContent, /not measured/);
  assert.ok(descendants(view.body).every((node) => node.tagName !== "SCRIPT"));
  // A summary refresh must not blank the rows the full snapshot brought.
  const summary = measuredProjection({ ownership: "summary" });
  delete summary.rules;
  view.send({ development_rules: summary }, "snapshotSummary");
  assert.ok(view.body.textContent.includes("cache_discipline"));
});

test("shipped source: an absent manifest opens the no-manifest window", () => {
  const view = harness();
  view.send({ development_rules: absentProjection });
  assert.strictEqual(view.nodes["header-development-rules-value"].textContent, "No manifest");
  assert.strictEqual(
    view.nodes["header-development-rules-detail"].textContent,
    ".aiworkhub/config/development_rules.json",
  );
  view.rules.click();
  assert.strictEqual(view.dialog.open, true);
  assert.match(view.body.textContent, /Workers and reviewers receive no repository rules/);
  assert.ok(view.body.textContent.includes(".aiworkhub/config/development_rules.json"));
  // The manifest appearing later replaces the no-manifest window.
  view.send({ development_rules: measuredProjection() });
  assert.ok(view.body.textContent.includes("cache_discipline"));
  assert.doesNotMatch(view.body.textContent, /No development rules are declared/);
});

test("shipped source carries the rules helpers", () => {
  for (const name of [
    "CODING_FOUNDATION_RULES_COLUMNS",
    "function codingFoundationRulesModel",
    "function codingFoundationRulesRow",
    "function codingFoundationRulesWindow",
  ]) {
    assert.ok(generated.includes(name), name);
  }
});
