"use strict";

// NF-2026-03005: the dashboard Settings > Features panel shows the bound
// repository's reviewer-launch and validation timeouts and posts
// updateTimeoutSettings with BOTH numbers on change. The shipped media/app.js
// code (the render block and the settings "change" handler) runs here against a
// minimal fake DOM, the same technique as exchange-dashboard-settings-nf02935.test.js.

const assert = require("assert");
const test = require("node:test");

const app = require("./helpers/source-text").appSource();

const RENDER_START = app.indexOf("  const timeouts = payload.timeouts");
const RENDER_END = app.indexOf("  // NF-2026-02935: the Exchange server is a per-repository", RENDER_START);
const CHANGE_HEADER = 'elements.settingsList.addEventListener("change", (event) => {\n';
const CHANGE_START = app.indexOf(CHANGE_HEADER);
const CHANGE_END = app.indexOf("\n});\n", CHANGE_START);

function fakeElement(tag) {
  return {
    tag,
    className: "",
    textContent: "",
    value: "",
    type: "",
    min: "",
    max: "",
    step: "",
    dataset: {},
    attributes: {},
    children: [],
    setAttribute(name, value) {
      this.attributes[name] = String(value);
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    appendChild(node) {
      this.children.push(node);
      return node;
    },
  };
}

// The same contract as app.js's own createElement helper.
function fakeCreateElement(tag, className, text) {
  const element = fakeElement(tag);
  if (className) element.className = className;
  if (text !== undefined && text !== null) element.textContent = String(text);
  return element;
}

function renderTimeouts(timeouts) {
  assert.ok(RENDER_START > 0 && RENDER_END > RENDER_START, "the timeouts render block must be found");
  const sections = { features: fakeElement("section") };
  new Function("payload", "sections", "createElement", "document", app.slice(RENDER_START, RENDER_END))(
    { timeouts },
    sections,
    fakeCreateElement,
    { createElement: fakeElement },
  );
  const all = [];
  const walk = (node) => {
    all.push(node);
    for (const child of node.children) walk(child);
  };
  for (const child of sections.features.children) walk(child);
  return all;
}

const inputOf = (elements, key) => elements.find((element) => element.dataset.timeoutSetting === key);

test("a payload with timeouts renders the two number inputs with those values", () => {
  const elements = renderTimeouts({ reviewer_launch_seconds: 450, validation_seconds: 900 });
  const reviewer = inputOf(elements, "reviewer_launch_seconds");
  const validation = inputOf(elements, "validation_seconds");
  assert.ok(reviewer && validation, "both inputs must render");
  assert.strictEqual(reviewer.type, "number");
  assert.strictEqual(validation.type, "number");
  assert.strictEqual(reviewer.value, "450");
  assert.strictEqual(validation.value, "900");
  for (const input of [reviewer, validation]) {
    assert.strictEqual(input.min, "10");
    assert.strictEqual(input.max, "86400");
    assert.strictEqual(input.step, "1");
    assert.ok(input.attributes["aria-label"], "each input has an aria-label");
  }
  assert.ok(elements.some((element) => element.dataset.timeoutSettings === "true"), "the row carries data-timeout-settings");
  for (const element of elements) {
    assert.ok(!("innerHTML" in element) && !("outerHTML" in element), "the block must not set markup");
  }
});

test("a payload without timeouts renders no timeouts row", () => {
  assert.deepStrictEqual(renderTimeouts(undefined), []);
  assert.deepStrictEqual(renderTimeouts("300"), []);
});

test("a change on either input posts updateTimeoutSettings carrying both numbers", () => {
  assert.ok(CHANGE_START > 0 && CHANGE_END > CHANGE_START, "the settings change handler must be found");
  const body = app.slice(CHANGE_START + CHANGE_HEADER.length, CHANGE_END);
  const elements = renderTimeouts({ reviewer_launch_seconds: 300, validation_seconds: 600 });
  const reviewer = inputOf(elements, "reviewer_launch_seconds");
  const validation = inputOf(elements, "validation_seconds");
  const handler = new Function("event", "elements", "vscode", "state", "setSettingsPending", "settingsControlIdentity", body);
  const settingsList = {
    querySelector(selector) {
      const match = /^\[data-timeout-setting="([a-z_]+)"\]$/.exec(selector);
      return match ? inputOf(elements, match[1]) || null : null;
    },
  };
  const posted = [];
  const vscode = { postMessage: (message) => posted.push(message) };
  const fire = (changed) => handler(
    { target: { closest: (selector) => (selector === "[data-timeout-setting]" ? changed : null) } },
    { settingsList },
    vscode,
    { featureSettings: null },
    () => {},
    () => "",
  );

  reviewer.value = "450";
  fire(reviewer);
  validation.value = "1200";
  fire(validation);
  assert.deepStrictEqual(posted, [
    { type: "updateTimeoutSettings", reviewer_launch_seconds: 450, validation_seconds: 600 },
    { type: "updateTimeoutSettings", reviewer_launch_seconds: 450, validation_seconds: 1200 },
  ]);
});
