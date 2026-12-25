"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const appSource = require("./helpers/source-text").appSource();
const extensionSource = require("./helpers/source-text").extensionSource().replace(/\r\n/g, "\n");
const consoleSource = fs.readFileSync(path.join(__dirname, "..", "media", "manager_console.js"), "utf8");

const plain = (value) => JSON.parse(JSON.stringify(value));

function slice(source, start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  assert.ok(from !== -1 && to !== -1, `slice ${start}`);
  return source.slice(from, to + end.length);
}

function fakeElement(tag) {
  return {
    tag, className: "", textContent: "", children: [], attrs: {}, listeners: {},
    setAttribute(name, value) { this.attrs[name] = String(value); },
    appendChild(child) { this.children.push(child); return child; },
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
  };
}

function loadWebview() {
  const posted = [];
  const context = {
    document: {
      createElement: (tag) => fakeElement(tag),
      createTextNode: (value) => ({ tag: "#text", textContent: String(value), children: [] }),
    },
    vscode: { postMessage: (message) => posted.push(message) },
    window: {},
  };
  vm.createContext(context);
  const utilities = slice(appSource, "function createElement(tag, className, text) {", "return element;\n}");
  vm.runInContext(`${utilities}\n${consoleSource}\nthis.api = { managerConsoleInline, managerConsoleRepoTarget };`, context);
  return { api: context.api, posted };
}

function render(api, text) {
  const parent = fakeElement("p");
  api.managerConsoleInline(parent, text);
  return parent;
}

function click(link) {
  let prevented = 0;
  link.listeners.click[0]({ preventDefault() { prevented += 1; } });
  return prevented;
}

test("repository-relative targets render as mc-links that post openRepoFile", () => {
  const cases = [
    ["src/x.py", "src/x.py", null, null],
    ["src/x.py#L42", "src/x.py", 42, null],
    ["src/x.py#L42-L51", "src/x.py", 42, 51],
    ["src/x.py#L42-51", "src/x.py", 42, 51],
    ["src/x.py:42", "src/x.py", 42, null],
    ["src/x.py:42-51", "src/x.py", 42, 51],
    ["docs/My%20File.md", "docs/My File.md", null, null],
  ];
  for (const [target, expectedPath, line, endLine] of cases) {
    const { api, posted } = loadWebview();
    const parent = render(api, `[a](${target})`);
    assert.equal(parent.children.length, 1, target);
    const link = parent.children[0];
    assert.equal(link.tag, "a");
    assert.equal(link.className, "mc-link");
    assert.equal(link.attrs.href, "#");
    assert.ok(link.attrs.title.startsWith(expectedPath), target);
    assert.equal(click(link), 1, `${target} prevents default`);
    assert.deepEqual(plain(posted), [{ type: "openRepoFile", path: expectedPath, line, endLine }], target);
  }
});

test("unsafe or non-path targets stay plain text and post nothing", () => {
  const targets = ["javascript:alert(1)", "vscode:x", "/etc/x", "C:/x", "../x", "a/../../x", "//host/x", "#top", "%2e%2e/x", "a%2F..%2Fx", "x%ZZ", "\\\\host\\x", "src/x.py#L0", "src/x.py#frag"];
  for (const target of targets) {
    const { api, posted } = loadWebview();
    const parent = render(api, `[a](${target})`);
    // The inline pattern stops a target at the first ')', so a trailing ')' is a second text node.
    assert.ok(parent.children.every((child) => child.tag === "#text"), target);
    assert.equal(parent.children.map((child) => child.textContent).join(""), `a (${target})`);
    assert.deepEqual(posted, [], target);
  }
});

test("http and https targets render as before", () => {
  const { api, posted } = loadWebview();
  for (const target of ["http://example.com/a", "https://example.com/b#L3"]) {
    const link = render(api, `[a](${target})`).children[0];
    assert.equal(link.tag, "a");
    assert.equal(link.className, "mc-link");
    assert.equal(link.attrs.href, target);
    assert.equal(link.listeners.click, undefined);
  }
  assert.deepEqual(posted, []);
});

test("the new inbound type is allowlisted, an unknown one is not, and the case dispatches to the helper", () => {
  const allowed = slice(extensionSource, "const ALLOWED_INBOUND_MESSAGE_TYPES = new Set([", "]);");
  const set = vm.runInNewContext(`${allowed}\nALLOWED_INBOUND_MESSAGE_TYPES`);
  assert.ok(set.has("openRepoFile"));
  assert.ok(set.has("copyText"));
  assert.ok(!set.has("openRepoFileX"));
  const handler = slice(extensionSource, "function handleInboundMessage(view, message) {", "switch (message.type) {");
  assert.ok(handler.includes("!ALLOWED_INBOUND_MESSAGE_TYPES.has(message.type)"));
  assert.ok(extensionSource.includes("case \"openRepoFile\":\n      openRepoFile(view, message);"));
});

// Host side: the real openRepoFile against a real temporary repository.

function loadHost(root) {
  const source = extensionSource.slice(
    extensionSource.indexOf("const OPEN_REPO_FILE_PATH_MAX"),
    extensionSource.indexOf("function handleInboundMessage(view, message) {"),
  );
  const shown = [];
  const posts = [];
  const state = { failShow: false };
  class Range { constructor(a, b, c, d) { this.start = { line: a, character: b }; this.end = { line: c, character: d }; } }
  const context = {
    fs, path, Promise, Number,
    OUTBOUND_TYPES: { error: "error" },
    getDashboardClient: () => ({ repositoryRoot: root }),
    vscode: {
      Range,
      Uri: { file: (p) => ({ fsPath: p }) },
      window: {
        showTextDocument: (uri, options) => {
          shown.push({ uri, options });
          return state.failShow ? Promise.reject(new Error("no")) : Promise.resolve({});
        },
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(`${source}\nthis.openRepoFile = openRepoFile;`, context);
  return { open: (message) => context.openRepoFile({ postMessage: (m) => posts.push(plain(m)) }, message), shown, posts, state };
}

function makeRepo() {
  const base = fs.mkdtempSync(path.join(os.tmpdir(), "nf03162-"));
  const root = path.join(base, "repo");
  fs.mkdirSync(path.join(root, "src"), { recursive: true });
  fs.mkdirSync(path.join(root, "docs"));
  fs.writeFileSync(path.join(root, "src", "x.py"), "a\nb\nc\n");
  fs.writeFileSync(path.join(root, "docs", "My File.md"), "doc\n");
  fs.writeFileSync(path.join(base, "secret.txt"), "secret\n");
  return { base, root };
}

test("host opens a valid repository file with the expected selection", async () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    host.open({ type: "openRepoFile", path: "src/x.py", line: 2, endLine: 3 });
    host.open({ type: "openRepoFile", path: "src/x.py", line: 2, endLine: null });
    host.open({ type: "openRepoFile", path: "src/x.py", line: 3, endLine: 1 });
    host.open({ type: "openRepoFile", path: "docs/My File.md" });
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(host.posts, []);
    assert.equal(host.shown.length, 4);
    const real = fs.realpathSync.native(path.join(root, "src", "x.py"));
    assert.equal(host.shown[0].uri.fsPath, real);
    assert.equal(host.shown[0].options.preview, true);
    assert.deepEqual(plain(host.shown[0].options.selection), { start: { line: 1, character: 0 }, end: { line: 2, character: 2147483647 } });
    assert.deepEqual(plain(host.shown[1].options.selection), { start: { line: 1, character: 0 }, end: { line: 1, character: 0 } });
    assert.deepEqual(plain(host.shown[2].options.selection), { start: { line: 2, character: 0 }, end: { line: 2, character: 0 } });
    assert.equal(host.shown[3].options.selection, undefined);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("host refuses bad, missing, directory and outside targets with a short error and never shows a document", () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    const bad = (message, code) => {
      const before = host.posts.length;
      host.open({ type: "openRepoFile", ...message });
      assert.equal(host.posts.length, before + 1, JSON.stringify(message));
      assert.deepEqual(host.posts[before], { type: "error", message: code }, JSON.stringify(message));
    };
    bad({ path: "" }, "open_file_invalid");
    bad({ path: 42 }, "open_file_invalid");
    bad({}, "open_file_invalid");
    bad({ path: "a".repeat(1025) }, "open_file_invalid");
    bad({ path: "src/x.py\0" }, "open_file_invalid");
    bad({ path: "../secret.txt" }, "open_file_invalid");
    bad({ path: "src/../../secret.txt" }, "open_file_invalid");
    bad({ path: path.join(base, "secret.txt") }, "open_file_invalid");
    bad({ path: "/etc/passwd" }, "open_file_invalid");
    bad({ path: "C:/x" }, "open_file_invalid");
    bad({ path: "//host/x" }, "open_file_invalid");
    bad({ path: "javascript:alert(1)" }, "open_file_invalid");
    bad({ path: "src/x.py", line: 0 }, "open_file_invalid");
    bad({ path: "src/x.py", line: 1.5 }, "open_file_invalid");
    bad({ path: "src/x.py", line: "2" }, "open_file_invalid");
    bad({ path: "src/x.py", line: 2, endLine: -1 }, "open_file_invalid");
    bad({ path: "src/missing.py" }, "open_file_not_found");
    bad({ path: "src" }, "open_file_invalid");
    let linked = false;
    try {
      fs.symlinkSync(path.join(base, "secret.txt"), path.join(root, "src", "leak.txt"), "file");
      linked = true;
    } catch (error) { /* symlinks need a privilege on some Windows hosts */ }
    if (linked) bad({ path: "src/leak.txt" }, "open_file_invalid");
    assert.deepEqual(host.shown, []);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});

test("host reports open_file_failed when the editor rejects or the repository root is unavailable", async () => {
  const { base, root } = makeRepo();
  try {
    const host = loadHost(root);
    host.state.failShow = true;
    host.open({ type: "openRepoFile", path: "src/x.py" });
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(host.posts, [{ type: "error", message: "open_file_failed" }]);
    const rootless = loadHost(path.join(base, "no-such-root"));
    rootless.open({ type: "openRepoFile", path: "src/x.py" });
    assert.deepEqual(rootless.posts, [{ type: "error", message: "open_file_failed" }]);
    assert.deepEqual(rootless.shown, []);
  } finally {
    fs.rmSync(base, { recursive: true, force: true });
  }
});
