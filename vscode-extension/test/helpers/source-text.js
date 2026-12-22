"use strict";

// One reader for the dashboard source text the static tests assert on. The entry
// file (extension.js, media/app.js, media/app.css) may be split into modules
// (src/**/*.js, media/app/*.js, media/app/*.css); each helper returns the entry
// text followed by every module in deterministic sorted order. While no module
// directory exists the result is exactly the entry file text.

const fs = require("fs");
const path = require("path");

const defaultRoot = path.resolve(__dirname, "..", "..");

// Sorted by POSIX-style relative path so the order is identical on every platform.
function listFiles(directory, extension, recursive) {
  if (!fs.existsSync(directory)) return [];
  const found = [];
  const walk = (current, prefix) => {
    for (const entry of fs.readdirSync(current, { withFileTypes: true })) {
      const relative = prefix ? `${prefix}/${entry.name}` : entry.name;
      if (entry.isDirectory()) {
        if (recursive) walk(path.join(current, entry.name), relative);
      } else if (entry.isFile() && entry.name.endsWith(extension)) {
        found.push(relative);
      }
    }
  };
  walk(directory, "");
  return found.sort().map((relative) => path.join(directory, ...relative.split("/")));
}

function joinSources(entryPath, modulePaths) {
  // A missing entry file throws: an unreadable source must fail the test, never read as empty.
  const parts = [fs.readFileSync(entryPath, "utf8")];
  for (const modulePath of modulePaths) parts.push(fs.readFileSync(modulePath, "utf8"));
  return parts.join("\n");
}

function extensionSource(root = defaultRoot) {
  return joinSources(path.join(root, "extension.js"), listFiles(path.join(root, "src"), ".js", true));
}

function appSource(root = defaultRoot) {
  return joinSources(path.join(root, "media", "app.js"), listFiles(path.join(root, "media", "app"), ".js", false));
}

function appCss(root = defaultRoot) {
  return joinSources(path.join(root, "media", "app.css"), listFiles(path.join(root, "media", "app"), ".css", false));
}

module.exports = { extensionSource, appSource, appCss };
