"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const extension = require("./helpers/source-text").extensionSource();
const app = require("./helpers/source-text").appSource();
const css = require("./helpers/source-text").appCss();

for (const id of ["tab-workforce", "panel-workforce", "workforce-list"]) {
  assert(extension.includes(`id="${id}"`), `missing workforce dashboard element ${id}`);
}
assert(app.includes('workforceList: document.querySelector("#workforce-list")'));
assert(app.includes("function renderWorkforce(snapshot)"));
assert(app.includes("snapshot.workforce_catalog"));
assert(app.includes("Provider quota is never fabricated"));
assert(css.includes(".workforce-row"));
console.log("workforce dashboard contract: ok");
