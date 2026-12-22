"use strict";

const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { extensionSource, appSource, appCss } = require("./helpers/source-text");

const root = path.resolve(__dirname, "..");
const entries = [
  [extensionSource, ["extension.js"], ["src"]],
  [appSource, ["media", "app.js"], ["media", "app"]],
  [appCss, ["media", "app.css"], ["media", "app"]],
];

// While no module directory exists each helper returns exactly the entry file text.
for (const [read, entryParts, moduleParts] of entries) {
  const entry = fs.readFileSync(path.join(root, ...entryParts), "utf8");
  const text = read();
  if (fs.existsSync(path.join(root, ...moduleParts))) {
    assert.ok(text.startsWith(entry), `${entryParts.join("/")}: entry text must come first`);
  } else {
    assert.strictEqual(text, entry, `${entryParts.join("/")}: no module dir means the entry text unchanged`);
  }
}

// With modules present the entry comes first, then the modules in sorted order.
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "source-text-"));
try {
  fs.mkdirSync(path.join(scratch, "src", "b"), { recursive: true });
  fs.mkdirSync(path.join(scratch, "media", "app"), { recursive: true });
  fs.writeFileSync(path.join(scratch, "extension.js"), "E");
  fs.writeFileSync(path.join(scratch, "src", "z.js"), "Z");
  fs.writeFileSync(path.join(scratch, "src", "b", "a.js"), "B");
  fs.writeFileSync(path.join(scratch, "src", "a.js"), "A");
  fs.writeFileSync(path.join(scratch, "media", "app.js"), "M");
  fs.writeFileSync(path.join(scratch, "media", "app.css"), "C");
  fs.writeFileSync(path.join(scratch, "media", "app", "2.js"), "2");
  fs.writeFileSync(path.join(scratch, "media", "app", "1.js"), "1");
  fs.writeFileSync(path.join(scratch, "media", "app", "1.css"), "x");
  assert.strictEqual(extensionSource(scratch), "E\nA\nB\nZ");
  assert.strictEqual(appSource(scratch), "M\n1\n2");
  assert.strictEqual(appCss(scratch), "C\nx");
  assert.throws(() => extensionSource(path.join(scratch, "missing")), /ENOENT/);
} finally {
  fs.rmSync(scratch, { recursive: true, force: true });
}
