"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const { test } = require("node:test");

const css = fs
  .readFileSync(path.join(__dirname, "..", "media", "app.css"), "utf8")
  .replace(/\r\n/g, "\n");

const FALLBACK_HEAD = "@media (max-height: 560px), (max-width: 900px) {";

// Split off the max-height fallback so base rules are checked without it.
function splitFallback() {
  const start = css.indexOf(FALLBACK_HEAD);
  if (start < 0) {
    return { base: css, fallback: "" };
  }
  let depth = 0;
  let end = -1;
  for (let i = start + FALLBACK_HEAD.length - 1; i < css.length; i += 1) {
    if (css[i] === "{") depth += 1;
    if (css[i] === "}") {
      depth -= 1;
      if (depth === 0) {
        end = i + 1;
        break;
      }
    }
  }
  assert.ok(end > start, "unterminated max-height media block");
  return { base: css.slice(0, start) + css.slice(end), fallback: css.slice(start, end) };
}

function ruleBody(source, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\>]/g, "\\$&");
  const match = source.match(new RegExp(`(?:^|\\n)${escaped} \\{([^}]*)\\}`));
  assert.ok(match, `missing rule: ${selector}`);
  return match[1];
}

test("body is a fixed-height flex column that does not scroll", () => {
  const { base } = splitFallback();
  const body = ruleBody(base, "body");
  assert.ok(/height:\s*100vh;/.test(body), "body needs height: 100vh");
  assert.ok(!/min-height:\s*100vh/.test(body), "body must not keep min-height: 100vh");
  assert.ok(/display:\s*flex;/.test(body), "body needs display: flex");
  assert.ok(/flex-direction:\s*column;/.test(body), "body needs flex-direction: column");
  assert.ok(/overflow:\s*hidden;/.test(body), "body needs overflow: hidden");
});

test("only the workspace region scrolls", () => {
  const { base } = splitFallback();
  const workspace = ruleBody(base, "main > .workspace");
  assert.ok(/overflow:\s*auto;/.test(workspace), "workspace needs overflow: auto");
  assert.ok(/min-height:\s*0;/.test(workspace), "workspace needs min-height: 0");
  const main = ruleBody(base, "main");
  assert.ok(/min-height:\s*0;/.test(main), "main needs min-height: 0");
  assert.ok(/flex-direction:\s*column;/.test(main), "main needs flex-direction: column");
  assert.ok(/flex:\s*none;/.test(ruleBody(base, ".app-header")), "header must not grow");
});

test("workspace grid rows size to content so the inspector cannot overlap the list", () => {
  const { base } = splitFallback();
  const workspace = ruleBody(base, "main > .workspace");
  assert.ok(
    /grid-auto-rows:\s*max-content;/.test(workspace),
    "workspace needs grid-auto-rows: max-content"
  );
  assert.ok(/align-content:\s*start;/.test(workspace), "workspace needs align-content: start");
});

test("the shell chain between body and main stays bounded", () => {
  const { base } = splitFallback();
  const shell = ruleBody(base, ".dashboard-shell");
  assert.ok(/min-height:\s*0;/.test(shell), "shell needs min-height: 0");
  assert.ok(/flex:\s*1 1 auto;/.test(shell), "shell must fill the body flex column");
  assert.ok(/min-height:\s*0;/.test(ruleBody(base, ".dashboard-column")));
});

test("short viewports fall back to normal page scroll", () => {
  const { fallback } = splitFallback();
  assert.ok(fallback.length > 0, "missing @media (max-height: 560px) block");
  assert.ok(/overflow:\s*visible;/.test(fallback), "fallback must restore overflow: visible");
  assert.ok(/min-height:\s*100vh;/.test(fallback), "fallback restores body min-height");
  assert.ok(/main > \.workspace \{[^}]*overflow:\s*visible;/.test(fallback));
});
