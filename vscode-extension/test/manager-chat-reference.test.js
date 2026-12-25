"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const appSource = require("./helpers/source-text").appSource().replace(/\r\n/g, "\n");
const extensionSource = require("./helpers/source-text").extensionSource().replace(/\r\n/g, "\n");

const plain = (value) => JSON.parse(JSON.stringify(value));

function slice(source, start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert.ok(from !== -1 && to !== -1, `slice ${start}`);
  return source.slice(from, to + end.length);
}

// ---- Find widget and message plumbing ----

test("the dashboard panel is created with both retainContextWhenHidden and enableFindWidget", () => {
  const call = slice(extensionSource, "vscode.window.createWebviewPanel(\n    PANEL_VIEW_TYPE,", "\n  );");
  const literal = /(\{[^{}]*\})\s*\)\s*;?\s*$/.exec(call.replace(/\/\/[^\n]*/g, ""));
  assert.ok(literal, "options literal");
  const options = vm.runInNewContext(`(${literal[1]})`);
  assert.equal(options.retainContextWhenHidden, true);
  assert.equal(options.enableFindWidget, true);
});

test("the pick type is allowlisted, the reply type exists and the case dispatches to the helper", () => {
  const allowed = slice(extensionSource, "const ALLOWED_INBOUND_MESSAGE_TYPES = new Set([", "]);");
  const set = vm.runInNewContext(`${allowed}\nALLOWED_INBOUND_MESSAGE_TYPES`);
  assert.ok(set.has("managerChatPickReference"));
  assert.ok(set.has("openRepoFile"));
  const outbound = slice(extensionSource, "const OUTBOUND_TYPES = Object.freeze({", "});");
  assert.equal(vm.runInNewContext(`${outbound}\nOUTBOUND_TYPES`).managerChatReference, "managerChatReference");
  assert.ok(extensionSource.includes("case \"managerChatPickReference\":\n      pickManagerChatReference(view);"));
  assert.ok(appSource.includes("case \"managerChatReference\":\n      applyManagerChatReference(message.reference);"));
});

// ---- Webview ----

function loadWebview(initialValue = "") {
  const posted = [];
  const persisted = [];
  const input = {
    value: initialValue,
    selectionStart: initialValue.length,
    selectionEnd: initialValue.length,
    focused: 0,
    setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; },
    focus() { this.focused += 1; },
  };
  const state = { managerChatDraft: "", managerChatHistoryIndex: 3 };
  const context = {
    elements: { managerChatInput: input },
    state,
    persistState: () => persisted.push(state.managerChatDraft),
    vscode: { postMessage: (message) => posted.push(plain(message)) },
  };
  vm.createContext(context);
  const paste = slice(appSource, "function insertManagerChatPasteText(rawText) {", "  persistState();\n}");
  const reference = slice(appSource, "// Index of the typed \"@\" that waits", "insertManagerChatPasteText(`${reference} `);\n}");
  vm.runInContext(`${paste}\n${reference}\nthis.api = { requestManagerChatReference, applyManagerChatReference, pending: () => managerChatPendingReferenceIndex };`, context);
  const type = (char, event = {}) => {
    const start = input.selectionStart;
    input.value = input.value.slice(0, start) + char + input.value.slice(input.selectionEnd);
    input.selectionStart = input.selectionEnd = start + char.length;
    context.api.requestManagerChatReference({ inputType: "insertText", data: char, isComposing: false, ...event });
  };
  return { api: context.api, input, posted, persisted, state, type };
}

test("the input listener hands every input event to the trigger", () => {
  const listener = slice(appSource, "elements.managerChatInput.addEventListener(\"input\", (event) => {", "requestManagerChatReference(event);");
  assert.ok(listener.includes("persistState();"));
});

test("a typed @ at the start or after whitespace posts exactly one pick request", () => {
  for (const [prefix, expectedIndex] of [["", 0], ["hello ", 6], ["line\n", 5], ["a\t", 2]]) {
    const web = loadWebview(prefix);
    web.type("@");
    assert.deepEqual(web.posted, [{ type: "managerChatPickReference" }], JSON.stringify(prefix));
    assert.equal(web.api.pending(), expectedIndex);
  }
});

test("user@host, a pasted @, IME composition and other characters post nothing", () => {
  const cases = [
    ["user", "@", {}],
    ["", "@", { inputType: "insertFromPaste" }],
    ["", "@", { inputType: "insertCompositionText" }],
    ["", "@", { isComposing: true }],
    ["", "a", {}],
    ["", " ", {}],
    ["", "@@", { data: "@@" }],
    ["", "@", { data: null }],
  ];
  for (const [prefix, char, event] of cases) {
    const web = loadWebview(prefix);
    web.type(char, event);
    assert.deepEqual(web.posted, [], JSON.stringify([prefix, char, event]));
    assert.equal(web.api.pending(), null);
  }
  const web = loadWebview("");
  web.api.requestManagerChatReference(undefined);
  assert.deepEqual(web.posted, []);
});

test("a new trigger replaces the pending index", () => {
  const web = loadWebview("");
  web.type("@");
  web.type(" ");
  web.type("@");
  assert.equal(web.posted.length, 2);
  assert.equal(web.api.pending(), 2);
});

test("a picked reference replaces exactly the typed @ and adds one space", () => {
  const web = loadWebview("see ");
  web.type("@");
  web.type("x"); // typing on does not cancel the pending pick
  web.input.selectionStart = web.input.selectionEnd = web.input.value.length;
  web.api.applyManagerChatReference("src/a.js:2-3");
  assert.equal(web.input.value, "see src/a.js:2-3 x");
  assert.equal(web.input.selectionStart, "see src/a.js:2-3 ".length);
  assert.equal(web.input.selectionEnd, web.input.selectionStart);
  assert.equal(web.input.focused, 1);
  assert.equal(web.state.managerChatDraft, "see src/a.js:2-3 x");
  assert.equal(web.state.managerChatHistoryIndex, -1);
  assert.deepEqual(web.persisted, ["see src/a.js:2-3 x"]);
  assert.equal(web.api.pending(), null);
});

test("a path with whitespace is inserted as-is", () => {
  const web = loadWebview("");
  web.type("@");
  web.api.applyManagerChatReference("docs/My File.md");
  assert.equal(web.input.value, "docs/My File.md ");
});

test("a moved @ inserts at the caret and leaves the old text alone", () => {
  const web = loadWebview("");
  web.type("@");
  web.input.value = "edited";
  web.input.selectionStart = web.input.selectionEnd = 6;
  web.api.applyManagerChatReference("a.js");
  assert.equal(web.input.value, "editeda.js ");
  assert.equal(web.input.selectionStart, "editeda.js ".length);
  assert.equal(web.api.pending(), null);
});

test("a cancelled pick keeps the text and only focuses the input", () => {
  const web = loadWebview("");
  web.type("@");
  web.api.applyManagerChatReference(null);
  assert.equal(web.input.value, "@");
  assert.equal(web.input.focused, 1);
  assert.deepEqual(web.persisted, []);
  assert.equal(web.api.pending(), null);
});

test("a reference without a pending pick changes nothing", () => {
  const web = loadWebview("text");
  web.api.applyManagerChatReference("a.js");
  web.api.applyManagerChatReference(null);
  assert.equal(web.input.value, "text");
  assert.equal(web.input.focused, 0);
  assert.deepEqual(web.persisted, []);
  // The pending index is cleared by an answer, so a second answer is ignored too.
  web.input.value = "@";
  web.input.selectionStart = web.input.selectionEnd = 1;
  web.api.requestManagerChatReference({ inputType: "insertText", data: "@", isComposing: false });
  web.api.applyManagerChatReference("a.js");
  web.api.applyManagerChatReference("b.js");
  assert.equal(web.input.value, "a.js ");
});

// ---- Host ----

function makeRepo() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "nf03174-"));
  const root = path.join(base, "repo");
  fs.mkdirSync(path.join(root, "src"), { recursive: true });
  fs.mkdirSync(path.join(root, "docs"));
  fs.writeFileSync(path.join(root, "src", "a.js"), "a\nb\nc\nd\n");
  fs.writeFileSync(path.join(root, "docs", "My File.md"), "doc\n");
  fs.writeFileSync(path.join(base, "outside.txt"), "x\n");
  return { base, root };
}

function loadHost(root) {
  const source = slice(
    extensionSource,
    "const MANAGER_CHAT_REFERENCE_GIT_ARGS",
    "post({ type: OUTBOUND_TYPES.managerChatReference, reference: failed ? null : reference });\n}",
  );
  const posts = [];
  const calls = { exec: [], quickPicks: [], disposed: 0 };
  const config = { stdout: "", execError: null, execThrows: false, clientThrows: false, pickThrows: false, choose: () => undefined, root, active: undefined, visible: [] };
  class CancellationTokenSource {
    constructor() { this.token = { cancelled: false }; }
    cancel() { this.token.cancelled = true; }
    dispose() { calls.disposed += 1; }
  }
  const context = {
    fs, path, Promise, Set, Array, Object, String, Error,
    OUTBOUND_TYPES: { error: "error", managerChatReference: "managerChatReference" },
    getDashboardClient: () => {
      if (config.clientThrows) throw new Error("no client");
      return { repositoryRoot: config.root };
    },
    childProcess: {
      execFile: (command, args, options, callback) => {
        calls.exec.push({ command, args: plain(args), options: plain(options) });
        if (config.execThrows) throw new Error("spawn failed");
        setImmediate(() => (config.execError ? callback(config.execError) : callback(null, config.stdout, "")));
      },
    },
    vscode: {
      CancellationTokenSource,
      window: {
        get activeTextEditor() { return config.active; },
        get visibleTextEditors() { return config.visible; },
        showQuickPick: async (itemsPromise, options, token) => {
          calls.quickPicks.push({ options: plain(options), isPromise: typeof itemsPromise.then === "function" });
          if (config.pickThrows) throw new Error("picker failed");
          const items = await itemsPromise;
          calls.quickPicks[calls.quickPicks.length - 1].items = plain(items);
          if (token.cancelled) return undefined;
          return config.choose(items);
        },
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(`${source}\nthis.pick = pickManagerChatReference;`, context);
  return {
    config, calls, posts,
    pick: () => context.pick({ postMessage: (message) => posts.push(plain(message)) }),
  };
}

function editor(file, start, end, scheme = "file") {
  return {
    document: { uri: { scheme, fsPath: file } },
    selection: { start: { line: start[0], character: start[1] }, end: { line: end[0], character: end[1] } },
  };
}

const NUL_LIST = ["src/a.js", "docs/My File.md", "src/a.js", "", "new/untracked.txt", "src/a.js"].join("\0") + "\0";

test("the quick pick lists git files once each, opens on a promise and answers the pick", async () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    host.config.stdout = NUL_LIST;
    host.config.choose = (items) => items.find((item) => item.reference === "docs/My File.md");
    await host.pick();
    assert.deepEqual(host.calls.exec, [{
      command: "git",
      args: ["-c", "core.quotepath=off", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
      options: { cwd: root, windowsHide: true, shell: false, encoding: "utf8", timeout: 10000, maxBuffer: 64 * 1024 * 1024 },
    }]);
    assert.equal(host.calls.quickPicks.length, 1);
    assert.equal(host.calls.quickPicks[0].isPromise, true);
    assert.equal(host.calls.quickPicks[0].options.matchOnDescription, true);
    assert.equal(typeof host.calls.quickPicks[0].options.placeHolder, "string");
    assert.deepEqual(host.calls.quickPicks[0].items, [
      { label: "a.js", description: "src", reference: "src/a.js" },
      { label: "My File.md", description: "docs", reference: "docs/My File.md" },
      { label: "untracked.txt", description: "new", reference: "new/untracked.txt" },
    ]);
    assert.deepEqual(host.posts, [{ type: "managerChatReference", reference: "docs/My File.md" }]);
    assert.equal(host.calls.disposed, 1);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("the visible editor's selection and file come first and are not repeated", async () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    host.config.stdout = NUL_LIST;
    host.config.active = editor(path.join(root, "src", "a.js"), [1, 0], [2, 1]);
    await host.pick();
    const refs = host.calls.quickPicks[0].items.map((item) => item.reference);
    assert.deepEqual(refs, ["src/a.js:2-3", "src/a.js", "docs/My File.md", "new/untracked.txt"]);
    assert.equal(new Set(refs).size, refs.length);
    assert.ok(!refs.some((ref) => ref.includes("\\")));
    assert.deepEqual(host.posts, [{ type: "managerChatReference", reference: null }]);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("without an active editor the first visible editor is used", async () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    host.config.stdout = "docs/My File.md\0";
    host.config.visible = [editor(path.join(root, "src", "a.js"), [0, 0], [0, 0])];
    await host.pick();
    assert.deepEqual(host.calls.quickPicks[0].items.map((item) => item.reference), ["src/a.js", "docs/My File.md"]);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("selection ranges: column 0 of a later line is excluded, one line gives path:LINE", async () => {
  const { base, root } = makeRepo();
  try {
    const file = path.join(root, "src", "a.js");
    const cases = [
      [[1, 0], [3, 0], "src/a.js:2-3"],
      [[1, 2], [3, 0], "src/a.js:2-3"],
      [[1, 0], [2, 0], "src/a.js:2"],
      [[1, 1], [1, 3], "src/a.js:2"],
      [[0, 0], [0, 4], "src/a.js:1"],
      [[1, 3], [3, 2], "src/a.js:2-4"],
    ];
    for (const [start, end, expected] of cases) {
      const host = loadHost(root);
      host.config.active = editor(file, start, end);
      await host.pick();
      const refs = host.calls.quickPicks[0].items.map((item) => item.reference);
      assert.deepEqual(refs, [expected, "src/a.js"], JSON.stringify([start, end]));
    }
    const empty = loadHost(root);
    empty.config.active = editor(file, [2, 2], [2, 2]);
    await empty.pick();
    assert.deepEqual(empty.calls.quickPicks[0].items.map((item) => item.reference), ["src/a.js"]);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("an editor outside the repository, a non-file or a missing file adds nothing", async () => {
  const { base, root } = makeRepo();
  try {
    const cases = [
      editor(path.join(base, "outside.txt"), [0, 0], [1, 0]),
      editor(path.join(root, "src"), [0, 0], [1, 0]),
      editor(path.join(root, "src", "missing.js"), [0, 0], [1, 0]),
      editor(path.join(root, "src", "a.js"), [0, 0], [1, 0], "untitled"),
      editor(path.join(root, "src", "a.js"), [0, 0], [1, 0], "vscode-userdata"),
      { document: { uri: { scheme: "file" } } },
      { document: undefined },
      undefined,
    ];
    for (const item of cases) {
      const host = loadHost(root);
      host.config.stdout = "docs/My File.md\0";
      host.config.active = item;
      await host.pick();
      assert.deepEqual(host.calls.quickPicks[0].items.map((entry) => entry.reference), ["docs/My File.md"]);
    }
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("a cancelled pick posts a null reference and nothing else", async () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    host.config.stdout = NUL_LIST;
    await host.pick();
    assert.deepEqual(host.posts, [{ type: "managerChatReference", reference: null }]);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("every failure posts reference_list_failed then a null reference and never throws", async () => {
  const { base, root } = makeRepo();
  try {
    const failures = {
      "git exits with an error": (host) => { host.config.execError = new Error("git missing"); },
      "git cannot be spawned": (host) => { host.config.execThrows = true; },
      "the dashboard client is unavailable": (host) => { host.config.clientThrows = true; },
      "no repository root": (host) => { host.config.root = ""; },
      "the picker rejects": (host) => { host.config.pickThrows = true; host.config.stdout = NUL_LIST; },
    };
    for (const [name, arrange] of Object.entries(failures)) {
      const host = loadHost(root);
      arrange(host);
      host.config.choose = () => ({ reference: "must-not-be-used" });
      await host.pick();
      assert.deepEqual(host.posts, [
        { type: "error", message: "reference_list_failed" },
        { type: "managerChatReference", reference: null },
      ], name);
      assert.ok(!JSON.stringify(host.posts).includes(root), name);
    }
    const noRoot = loadHost(root);
    noRoot.config.root = "";
    await noRoot.pick();
    assert.deepEqual(noRoot.calls.exec, [], "git never runs without a repository root");
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});
