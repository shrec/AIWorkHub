"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const appSource = fs.readFileSync(path.join(__dirname, "..", "media", "app.js"), "utf8");
const extensionSource = fs.readFileSync(path.join(__dirname, "..", "extension.js"), "utf8");

// Slice the shipped formatter and the shipped renderSummary counter block out
// of media/app.js so the assertions run the production code, not a copy.
function sliceBetween(source, startMarker, tailMarker) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `marker not found in app.js: ${startMarker}`);
  const tail = source.indexOf(tailMarker, start);
  assert.notEqual(tail, -1, `marker not found in app.js: ${tailMarker}`);
  return { start, tail };
}

const formatterRange = sliceBetween(
  appSource,
  "function numberValue(value) {",
  "function formatCompactNumber(value, locale) {",
);
const FORMATTER_SNIPPET = appSource.slice(
  formatterRange.start,
  appSource.indexOf("\n}\n", formatterRange.tail) + 2,
);

const BLOCK_START = "  const counts = snapshot.status_counts || {};";
const BLOCK_END_PREFIX = "  tokensMetric.title = ";
const blockRange = sliceBetween(appSource, BLOCK_START, BLOCK_END_PREFIX);
const COUNTER_SNIPPET = appSource.slice(
  blockRange.start,
  appSource.indexOf("\n", blockRange.tail),
);

function render(snapshot) {
  const nodes = new Map();
  const nodeFor = (selector) => {
    if (!nodes.has(selector)) nodes.set(selector, { textContent: "", title: "" });
    return nodes.get(selector);
  };
  const context = {
    navigator: { language: "en-US" },
    document: { querySelector: nodeFor },
    elements: { lastSync: { textContent: "" } },
    formatRelativeTime: () => "Now",
  };
  vm.createContext(context);
  vm.runInContext(
    `${FORMATTER_SNIPPET}\nglobalThis.renderCounters = function (snapshot) {\n${COUNTER_SNIPPET}\n};`,
    context,
  );
  context.renderCounters(snapshot);
  return nodes;
}

const EVENT_COUNTS = { accepted: 4454, rejected: 1800, archived: 6206, superseded: 4, finished: 5 };

const WORK_CARD_OUTCOMES = {
  measured: true,
  work_cards: { accepted: 1747, rejected: 540 },
  reviewer_children: { accepted: 2707, rejected: 30 },
  work_card_events: { accepted: 1747, rejected: 1770 },
};

test("Accepted and Rejected prefer distinct work-card counts over decision events", () => {
  const nodes = render({
    outcome_counts: EVENT_COUNTS,
    work_card_outcomes: WORK_CARD_OUTCOMES,
    cost_usage: { totals: { total_tokens: 10 } },
  });
  assert.equal(nodes.get("#metric-accepted").textContent, "1.747k");
  assert.equal(nodes.get("#metric-rejected").textContent, "540");
  const acceptedTitle = nodes.get("#metric-accepted").title;
  assert.match(acceptedTitle, /1747 work cards accepted/);
  assert.match(acceptedTitle, /reviewer children excluded/);
  assert.match(acceptedTitle, /reviewer-child cards accepted: 2707/);
  assert.match(nodes.get("#metric-rejected").title, /Decision events: 1770/);
  // Card-level tiles are untouched.
  assert.equal(nodes.get("#metric-archived").textContent, "6.206k");
  assert.equal(nodes.get("#metric-finished").textContent, "5");
});

test("without work_card_outcomes the tiles fall back to outcome_counts and say they count events", () => {
  const nodes = render({ outcome_counts: EVENT_COUNTS });
  assert.equal(nodes.get("#metric-accepted").textContent, "4.454k");
  assert.equal(nodes.get("#metric-rejected").textContent, "1.8k");
  assert.match(nodes.get("#metric-accepted").title, /4454 accepted decision events/);
  assert.match(nodes.get("#metric-rejected").title, /decision events/);
});

test("an unmeasured work_card_outcomes is unknown, not a silent event count or zero", () => {
  const nodes = render({
    outcome_counts: EVENT_COUNTS,
    work_card_outcomes: {
      measured: false,
      reason: "provider_unavailable",
      work_cards: { accepted: null, rejected: null },
    },
  });
  assert.equal(nodes.get("#metric-accepted").textContent, "—");
  assert.equal(nodes.get("#metric-rejected").textContent, "—");
  assert.match(nodes.get("#metric-accepted").title, /unavailable: provider_unavailable/);
});

test("Archived, Superseded and Finished tiles carry tooltips naming what they count", () => {
  const nodes = render({ outcome_counts: EVENT_COUNTS });
  assert.match(nodes.get("#metric-archived").title, /^6206 cards archived/);
  assert.match(nodes.get("#metric-superseded").title, /^4 cards superseded/);
  assert.match(nodes.get("#metric-finished").title, /^5 accepted cards not yet archived/);
});

test("the Finished tile is relabelled Awaiting archive with a stable id and tooltip", () => {
  assert.match(
    extensionSource,
    /<div class="summary-item status-finished" title="accepted cards not yet archived"><span class="summary-label">Awaiting archive<\/span><strong id="metric-finished">/,
  );
  assert.ok(
    !extensionSource.includes('<span class="summary-label">Finished</span><strong id="metric-finished">'),
    "the old Finished label must be gone from the Outcomes row",
  );
  for (const id of ["metric-accepted", "metric-rejected", "metric-archived", "metric-superseded", "metric-tokens", "metric-cost"]) {
    assert.ok(extensionSource.includes(`id="${id}"`), `${id} markup id must stay stable`);
  }
  const outcomeRow = extensionSource.slice(
    extensionSource.indexOf('aria-label="Task outcome counts"'),
    extensionSource.indexOf('id="metric-tokens"'),
  );
  assert.equal((outcomeRow.match(/class="summary-item[^"]*" title="[^"]+"/g) || []).length, 5);
});

test("unknown usage renders an em dash with unknown text, never 0", () => {
  for (const snapshot of [
    { cost_usage: {} },
    {},
    { cost_usage: { totals: {} } },
    { cost_usage: { totals: { available: false, total_tokens: 0 } } },
    { cost_usage: { totals: { total_tokens: null } } },
    { cost_usage: { totals: { total_tokens: "12" } } },
  ]) {
    const node = render(snapshot).get("#metric-tokens");
    assert.equal(node.textContent, "—", JSON.stringify(snapshot));
    assert.match(node.title, /unknown/i);
  }
  assert.match(extensionSource, /<strong id="metric-tokens">—<\/strong>\s*<span class="summary-note" id="metric-cost">Cost unavailable<\/span>/);
});

test("a real zero usage total still renders 0", () => {
  const node = render({ cost_usage: { totals: { available: true, total_tokens: 0 } } }).get("#metric-tokens");
  assert.equal(node.textContent, "0");
  assert.equal(node.title, "0 tokens");
});
