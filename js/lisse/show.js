/* show(v): a value as Lisse source text where it has one, for people (the REPL, the docs, error reports). Mirrors
 * lisse/show.py; `encode` is the faithful, portable form. */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});

  const HELPERS = new Set(["some", "ok", "err", "known", "unknown"]);
  const KEYWORDS = new Set(["let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do",
    "strict"]);
  const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
  const MAX_DEPTH = 100;

  /* limit: about how many characters to write at most; past it, the rest is `…` (a value may share its parts, so
     its text can be exponentially longer than the value). */
  function show(v, limit = null) {
    return _show(v, 0, [limit === null || limit === undefined ? Infinity : limit]);
  }

  function _show(v, depth, budget) {
    const { Tagged, NOPAY, numstr, norm, describe, json_str } = L.values;
    const { Type, type_str } = L.types;
    const { RefValue } = L.host;
    if (depth > MAX_DEPTH || budget[0] <= 0) return "…";
    if (Array.isArray(v)) return "[" + _items(v, x => _show(x, depth + 1, budget), budget) + "]";
    if (v instanceof Map)
      return "{" + _items(v, ([k, x]) => `${_spend(key(k), budget)}: ${_show(x, depth + 1, budget)}`, budget) + "}";
    if (v instanceof Tagged) {
      const name = HELPERS.has(v.tag) ? v.tag : "#" + v.tag;
      if (!NAME.test(v.tag)) {                          // not writable as #name
        const head = "tag(" + json_str(v.tag);
        return v.value === NOPAY ? _spend(head + ")", budget)
          : _spend(head + ", ", budget) + _show(v.value, depth + 1, budget) + ")";
      }
      if (v.value === NOPAY) return _spend(v.tag === "none" ? "none" : "#" + v.tag, budget);
      return _spend(name + "(", budget) + _show(v.value, depth + 1, budget) + ")";
    }
    let s;
    if (v === null) s = "null";
    else if (typeof v === "boolean") s = v ? "true" : "false";
    else if (typeof v === "number") s = Number.isFinite(v) ? numstr(norm(v)) : "<Num>";
    else if (typeof v === "string") s = json_str(v);
    else if (v instanceof Type) s = budget[0] === Infinity ? type_str(v) : type_str(v, Math.max(budget[0], 1));
    else if (v instanceof RefValue) s = L.refs.text(v);
    else if (v !== undefined && v !== null && v.KIND === "digest") s = `<digest ${v.algorithm}>`;
    else s = `<${describe(v)}>`;
    return _spend(s, budget);
  }

  function _items(xs, one, budget) {
    const out = [];
    for (const x of xs) {
      if (budget[0] <= 0) {
        out.push("…");
        break;
      }
      out.push(one(x));
      budget[0] -= 2;
    }
    return out.join(", ");
  }

  function _spend(s, budget) {
    if (L.values.cp_len(s) > budget[0])        // a long string, key or type: cut it too
      s = L.values.cp_slice(s, 0, Math.max(budget[0], 0)) + "…";
    budget[0] -= L.values.cp_len(s);
    return s;
  }

  function key(k) {
    return NAME.test(k) && !KEYWORDS.has(k) && k !== "_" ? k : L.values.json_str(k);
  }

  L.show = { show, key };
})();
