"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const { test } = require("node:test");

const root = path.resolve(__dirname, "..");
const css = fs.readFileSync(path.join(root, "media", "app.css"), "utf8").replace(/\r\n/g, "\n");

// Minimal rule extractor: returns {selector, body, conditions[]} for every
// style rule, where conditions lists the enclosing at-rule preludes.
function parseRules(source) {
  const text = source.replace(/\/\*[\s\S]*?\*\//g, "");
  const rules = [];
  const stack = [];
  let buffer = "";
  for (const ch of text) {
    if (ch === "{") {
      stack.push({ prelude: buffer.trim(), body: "" });
      buffer = "";
    } else if (ch === "}") {
      const frame = stack.pop();
      assert.ok(frame, "unbalanced braces in app.css");
      if (!frame.prelude.startsWith("@") && !frame.nested) {
        rules.push({
          selector: frame.prelude.replace(/\s+/g, " "),
          body: buffer,
          conditions: stack.filter((f) => f.prelude.startsWith("@")).map((f) => f.prelude),
        });
      }
      if (stack.length) stack[stack.length - 1].nested = true;
      buffer = "";
    } else if (ch === ";" && stack.length === 0) {
      buffer = "";
    } else {
      buffer += ch;
    }
  }
  assert.strictEqual(stack.length, 0, "unbalanced braces in app.css");
  return rules;
}

function declarations(body) {
  const out = {};
  for (const part of body.split(";")) {
    const index = part.indexOf(":");
    if (index > 0) out[part.slice(0, index).trim()] = part.slice(index + 1).trim();
  }
  return out;
}

function merged(selector, { conditioned = false } = {}) {
  const decl = {};
  for (const rule of parseRules(css)) {
    if (rule.selector !== selector) continue;
    if ((rule.conditions.length > 0) !== conditioned) continue;
    Object.assign(decl, declarations(rule.body));
  }
  return decl;
}

const dialogSelector = ".diagnostic-dialog.settings-dialog";

test("exactly one unconditioned settings-dialog rule set remains", () => {
  const rules = parseRules(css).filter((rule) => rule.selector === dialogSelector);
  const unconditioned = rules.filter((rule) => rule.conditions.length === 0);
  assert.strictEqual(unconditioned.length, 1, "duplicate unconditioned settings-dialog rule sets");
  for (const rule of rules.filter((r) => r.conditions.length > 0)) {
    assert.ok(
      rule.conditions.every((c) => c.startsWith("@media")),
      "conditioned settings-dialog rule must sit in a media query",
    );
  }
});

test("settings dialog is a viewport-bounded flex column", () => {
  const dialog = merged(dialogSelector);
  assert.strictEqual(dialog.display, "flex");
  assert.strictEqual(dialog["flex-direction"], "column");
  assert.ok(/100vh/.test(dialog["max-height"] || ""), "max-height must be bounded by the viewport");
  assert.ok(!/^(auto|scroll)$/.test(dialog.overflow || ""), "the whole dialog must not scroll");
});

test("settings frame fills the dialog with min-height: 0", () => {
  const frame = merged(".settings-frame");
  assert.strictEqual(frame.flex, "1 1 auto");
  assert.strictEqual(frame["min-height"], "0");
  assert.strictEqual(frame.display, "flex");
  assert.strictEqual(frame["flex-direction"], "column");
  assert.ok(!/^(auto|scroll)$/.test(frame.overflow || ""), "the frame must not scroll");
});

test("only the model list scrolls", () => {
  const list = merged(".settings-list");
  assert.strictEqual(list["overflow-y"], "auto");
  assert.strictEqual(merged(".settings-frame > .settings-list").flex, "1 1 auto");
  for (const decl of [merged(dialogSelector), merged(".settings-frame")]) {
    for (const key of ["overflow", "overflow-y"]) {
      assert.ok(!/^(auto|scroll)$/.test(decl[key] || ""), `${key} must not scroll outside the list`);
    }
  }
});

test("narrow-screen media query is preserved", () => {
  const narrow = merged(dialogSelector, { conditioned: true });
  assert.ok(narrow.width, "narrow rule keeps the width override");
  assert.strictEqual(narrow["min-width"], "0");
  assert.ok(/100vh/.test(narrow["max-height"] || ""));
  assert.ok(/@media \(max-width: 620px\)/.test(css));
  assert.ok(/\.settings-footnote \{ overflow-wrap: anywhere; \}/.test(css));
});
