"use strict";

// Below 900px the collapsed Manager Chat bar must stay pinned in view so its
// Expand button is reachable at any scroll position; the >900px collapsed rail
// and the expanded narrow layout stay as they were.

const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const CSS = fs.readFileSync(path.join(__dirname, "..", "media", "app.css"), "utf8");

function stripComments(text) {
  return text.replace(/\/\*[\s\S]*?\*\//g, "");
}

// Return the body of the first block opened by `header` at or after `from`,
// matching braces so nested rules stay inside it.
function blockBody(text, header, from = 0) {
  const start = text.indexOf(header, from);
  assert.notStrictEqual(start, -1, `missing block: ${header}`);
  const open = text.indexOf("{", start);
  let depth = 0;
  for (let i = open; i < text.length; i += 1) {
    if (text[i] === "{") depth += 1;
    else if (text[i] === "}") {
      depth -= 1;
      if (depth === 0) return text.slice(open + 1, i);
    }
  }
  assert.fail(`unterminated block: ${header}`);
}

// Collect declarations of every rule whose selector list is exactly `selector`
// (top level of `text` only), later rules overriding earlier ones.
function declarationsFor(text, selector) {
  const decls = {};
  const rule = /([^{}]+)\{([^{}]*)\}/g;
  let match;
  while ((match = rule.exec(text)) !== null) {
    const selectors = match[1].split(",").map((s) => s.trim());
    if (!selectors.includes(selector)) continue;
    for (const part of match[2].split(";")) {
      const idx = part.indexOf(":");
      if (idx === -1) continue;
      decls[part.slice(0, idx).trim()] = part.slice(idx + 1).trim();
    }
  }
  return decls;
}

const css = stripComments(CSS);
const narrow = blockBody(css, "@media (max-width: 900px)");
const narrowStart = css.indexOf("@media (max-width: 900px)");
const topLevel = css.slice(0, narrowStart);

test("collapsed sidebar is pinned to the viewport bottom below 900px", () => {
  const collapsed = declarationsFor(narrow, "#manager-chat-sidebar.is-collapsed");
  assert.strictEqual(collapsed.position, "sticky");
  assert.strictEqual(collapsed.bottom, "0");
  assert.ok(collapsed["z-index"], "collapsed narrow sidebar needs a z-index");
  assert.ok(Number(collapsed["z-index"]) > 0, "z-index must lift it above content");
  assert.strictEqual(collapsed.background, "var(--surface)");
  assert.strictEqual(collapsed["border-top"], "1px solid var(--line)");
  assert.strictEqual(collapsed["max-height"], "44px");
});

test("expanded narrow layout is unchanged", () => {
  const rule = /#manager-chat-sidebar,\s*#manager-chat-sidebar\.is-collapsed\s*\{([^{}]*)\}/.exec(narrow);
  assert.ok(rule, "shared narrow sidebar rule present");
  const body = rule[1];
  assert.match(body, /position:\s*static;/);
  assert.match(body, /max-height:\s*min\(70vh,\s*640px\);/);
  assert.match(body, /height:\s*auto;/);
  // The sticky pin applies only to the collapsed state.
  const plain = /(^|\})\s*#manager-chat-sidebar\s*\{([^{}]*)\}/.exec(narrow);
  assert.strictEqual(plain, null, "no expanded-only narrow override added");
});

test("wide (>900px) collapsed rules are unchanged", () => {
  assert.match(topLevel, /\.dashboard-shell\.is-collapsed\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\)\s*44px;\s*\}/);
  assert.match(
    topLevel,
    /#manager-chat-sidebar\.is-collapsed #manager-chat-collapse\s*\{\s*writing-mode:\s*vertical-rl;\s*\}/,
  );
  const wideCollapsed = declarationsFor(topLevel, "#manager-chat-sidebar.is-collapsed");
  assert.strictEqual(wideCollapsed.position, undefined, "no wide collapsed position override");
  const wide = declarationsFor(topLevel, "#manager-chat-sidebar");
  assert.strictEqual(wide.position, "sticky");
  assert.strictEqual(wide.top, "0");
});
