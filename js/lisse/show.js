/* show(v): a value as Lisse source text where it has one, for people (the REPL, the docs, error reports). Mirrors
 * lisse/show.py; `encode` is the faithful, portable form. */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});

  const HELPERS = new Set(["some", "ok", "err", "known", "unknown"]);
  const KEYWORDS = new Set(["let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do",
    "strict"]);
  const MAX_DEPTH = 100;

  function show(v, depth = 0) {
    const { Tagged, NOPAY, numstr, norm, describe, json_str } = L.values;
    const { Type, type_str } = L.types;
    const { RefValue } = L.host;
    if (depth > MAX_DEPTH) return "…";
    if (v === null) return "null";
    if (typeof v === "boolean") return v ? "true" : "false";
    if (typeof v === "number") return numstr(norm(v));
    if (typeof v === "string") return json_str(v);
    if (Array.isArray(v)) return "[" + v.map(x => show(x, depth + 1)).join(", ") + "]";
    if (v instanceof Map) return "{" + Array.from(v, ([k, x]) => `${key(k)}: ${show(x, depth + 1)}`).join(", ") + "}";
    if (v instanceof Tagged) {
      if (v.value === NOPAY) return v.tag === "none" ? v.tag : "#" + v.tag;
      return `${HELPERS.has(v.tag) ? v.tag : "#" + v.tag}(${show(v.value, depth + 1)})`;
    }
    if (v instanceof Type) return type_str(v);
    if (v instanceof RefValue) return `ref(${json_str(v.type)}, ${json_str(v.ref)})`;
    return `<${describe(v)}>`;
  }

  function key(k) {
    return /^[A-Za-z_][A-Za-z0-9_]*$/.test(k) && !KEYWORDS.has(k) ? k : L.values.json_str(k);
  }

  L.show = { show, key };
})();
