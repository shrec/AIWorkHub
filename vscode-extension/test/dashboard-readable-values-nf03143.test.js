"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");

const appSource = require("./helpers/source-text").appSource();

// Every assertion runs or inspects the shipped media/app.js, never a copy.
function functionSource(name) {
  const start = appSource.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `function ${name} not found in app.js`);
  const end = appSource.indexOf("\n}\n", start);
  assert.notEqual(end, -1, `end of function ${name} not found in app.js`);
  return appSource.slice(start, end + 2);
}

test("cost tiles print through formatMoney", () => {
  assert.ok(appSource.includes("formatMoney(headline.cost_per_review_ready_usd)"));
  assert.ok(appSource.includes("formatMoney(headline.cost_usd || 0)"));
  assert.ok(!appSource.includes("Number(headline.cost_usd || 0).toFixed"));
  assert.ok(!appSource.includes("Number(headline.cost_per_review_ready_usd).toFixed"));
});

test("the header says 'Synced just now' for a fresh snapshot and keeps older texts", () => {
  const match = appSource.match(/  const syncedAgo = [^\n]*\n  elements\.lastSync\.textContent = [^\n]*\n/);
  assert.ok(match, "the header sync lines must be extractable");
  const render = (age) => {
    const context = { elements: { lastSync: { textContent: "" } }, formatRelativeTime: () => age };
    vm.createContext(context);
    vm.runInContext(`globalThis.run = function (snapshot) {\n${match[0]}};`, context);
    context.run({ generated_at: "2026-01-01T00:00:00Z" });
    return context.elements.lastSync.textContent;
  };
  assert.equal(render("Now"), "Synced just now");
  assert.equal(render("5m ago"), "Synced 5m ago");
  assert.equal(render("3d ago"), "Synced 3d ago");
  assert.equal(render("Unknown"), "Synced Unknown");
  assert.match(functionSource("formatRelativeTime"), /return "Now";/);
});

test("raw states print one shared label without an underscore", () => {
  const context = {};
  vm.createContext(context);
  vm.runInContext(
    `${functionSource("stateLabelText")}\nglobalThis.stateLabelText = stateLabelText;`,
    context,
  );
  assert.equal(context.stateLabelText("review_ready"), "Review ready");
  assert.equal(context.stateLabelText("accepted"), "Accepted");
  assert.equal(context.stateLabelText("exited_without_review"), "Exited without review");
  assert.equal(context.stateLabelText(""), "");
  for (const needle of [
    "stateLabelText(item.status || \"captured\")",
    "stateLabelText(entry.status || \"proposed\")",
    "stateLabelText(item.status || \"proposed\")",
    "stateLabelText(item.validation_status || \"review\")",
    "stateLabelText(stateName)",
  ]) {
    assert.ok(appSource.includes(needle), `badge must print through the shared label: ${needle}`);
  }
  // CSS classes keep the raw state.
  assert.ok(appSource.includes("`status-badge status-${String(entry.status || \"proposed\")}`"));
});

test("an accepted run is drawn as passed", () => {
  assert.ok(appSource.includes('["review_ready", "accepted", "exited"].includes(stateName)'));
});

test("the NeedFix list leaves out a status badge that repeats the work-state label", () => {
  const context = {};
  vm.createContext(context);
  vm.runInContext(
    `const NEEDFIX_WORK_STATE_LABELS = { closed: "Closed", in_work: "In work" };\n` +
      `${functionSource("needfixWorkStateLabel")}\n${functionSource("stateLabelText")}\n` +
      "globalThis.same = (workState, status) => needfixWorkStateLabel(workState) === stateLabelText(status);",
    context,
  );
  assert.equal(context.same("closed", "closed"), true);
  assert.equal(context.same("in_work", "in_work"), true);
  assert.equal(context.same("in_work", "review_ready"), false);
  assert.match(appSource, /if \(statusLabel !== workStateLabel\) \{/);
});

function loadStoredText() {
  const keys = appSource.match(/const STORED_LEAD_KEYS = \[[^\]]*\];/);
  assert.ok(keys, "STORED_LEAD_KEYS must be declared");
  const calls = [];
  const context = {
    createElement: (tag, className, text) => ({ tag, className, textContent: text }),
    appendNeedfixObject: (parent, title, value, open) => calls.push({ title, value, open }),
  };
  vm.createContext(context);
  vm.runInContext(
    `${functionSource("parseJsonLike")}\n${keys[0]}\n${functionSource("appendStoredText")}\n` +
      "globalThis.appendStoredText = appendStoredText;",
    context,
  );
  const render = (text) => {
    calls.length = 0;
    const article = { children: [], appendChild(node) { this.children.push(node); } };
    context.appendStoredText(article, text);
    return { children: article.children, calls: calls.slice() };
  };
  return render;
}

test("a stored learning_commit object shows its lesson and the rest under a closed 'All fields'", () => {
  const render = loadStoredText();
  const stored = { schema_id: "learning_commit", commit_id: "abc", lesson: "Keep counters distinct.", invariant: "x" };
  const { children, calls } = render(JSON.stringify(stored));
  assert.equal(children.length, 1);
  assert.equal(children[0].className, "memory-value");
  assert.equal(children[0].textContent, "Keep counters distinct.");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].title, "All fields");
  assert.equal(calls[0].open, false);
  assert.equal(JSON.stringify(calls[0].value), JSON.stringify(stored));
});

test("lead fields fall back in order and empty strings are skipped", () => {
  const render = loadStoredText();
  const { children } = render(JSON.stringify({ lesson: "  ", summary: "", root_cause: "The cause." }));
  assert.equal(children[0].textContent, "The cause.");
});

test("a review_decision object without a lesson shows its decision", () => {
  const render = loadStoredText();
  const stored = {
    schema_id: "review_decision",
    review_id: "r-1",
    evidence_sha256: "f".repeat(64),
    decision: "accept",
    failure_category: null,
  };
  const { children, calls } = render(JSON.stringify(stored));
  assert.equal(children.length, 1);
  assert.equal(children[0].textContent, "accept");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].open, false);
});

test("plain text, arrays and invalid JSON print exactly as before", () => {
  const render = loadStoredText();
  for (const text of ["plain note", "[1,2,3]", '["a"]', '{"broken": ', "", undefined]) {
    const { children, calls } = render(text);
    assert.equal(calls.length, 0, `no object view for ${JSON.stringify(text)}`);
    assert.equal(children.length, 1);
    assert.equal(children[0].className, "memory-value");
    assert.equal(children[0].textContent, String(text || ""));
  }
});

test("stored content goes in through textContent only", () => {
  const render = loadStoredText();
  const markup = "<img src=x onerror=alert(1)>";
  const { children } = render(JSON.stringify({ lesson: markup }));
  assert.equal(children[0].textContent, markup);
  assert.ok(!/innerHTML/.test(functionSource("appendStoredText")));
  for (const field of ["entry.value", "entry.content", "entry.body"]) {
    assert.ok(appSource.includes(`appendStoredText(article, ${field});`), `${field} must use the shared helper`);
  }
});

test("the detail heading keeps the task id as text and carries the title in data-title", () => {
  const detail = functionSource("renderTaskDetail");
  assert.ok(detail.includes("elements.detailHeading.textContent = card.task_id || state.selectedTaskId;"));
  assert.ok(detail.includes("if (card.title) elements.detailHeading.dataset.title = String(card.title);"));
  assert.ok(detail.includes("else delete elements.detailHeading.dataset.title;"));
  for (const name of ["clearTaskDetail", "requestTaskDetail"]) {
    assert.ok(
      functionSource(name).includes("delete elements.detailHeading.dataset.title;"),
      `${name} must remove the previous task title`,
    );
  }
});
