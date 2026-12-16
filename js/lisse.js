/* Lisse in JavaScript: the entry. In Node, `const lisse = require("./js/lisse.js")`; in a browser, load the files
 * of js/lisse/ with <script> tags in the order below, then use globalThis.Lisse. See js/README.md. */
"use strict";
const ORDER = ["values", "core", "parser", "machine", "types", "stdlib", "plans", "encoding", "host", "refs", "extension",
  "intrinsics", "textlib", "hosting", "composition", "runtime", "modules", "prelude", "std", "show", "init"];
for (const name of ORDER) require("./lisse/" + name + ".js");
module.exports = globalThis.Lisse;
