/* Runtime values, faults, numbers, equality and canonical JSON text (spec/core.md §values). Mirrors lisse/values.py.
 *
 * Plain data: null, booleans, numbers (normalised: see norm), strings (code points), Arrays (treated as immutable),
 * Maps (records, string keys, kept in code-point key order where Lisse builds them). Everything else is a small class.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});

  const SAFE = 2 ** 53 - 1;
  const MAX_FLOAT_INT = 2 ** 1024 - 2 ** 970;   // not representable as a double: kept for parity (never reached)
  const QUOTE_MAX = 200;

  // Faults that attempt() never catches: the embedder's cancellation and effect limit, and interpreter safety violations.
  const FATAL = new Set(["cancelled", "effects", "internal", "bad_core"]);

  // ------------------------------------------------------------------------------------------- code-point strings
  // Lisse strings are sequences of code points; JS strings are UTF-16. A well-formed string's code point is one unit
  // or one surrogate pair.

  const HAS_SURROGATE = /[\uD800-\uDFFF]/;
  const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

  function cp_len(s) {
    if (!HAS_SURROGATE.test(s)) return s.length;
    let n = 0;
    for (const _ of s) n++;      // eslint-disable-line no-unused-vars
    return n;
  }

  function cp_array(s) { return Array.from(s); }

  function cp_slice(s, a, b) {      // Python's s[a:b] for 0 <= a <= b (b may be undefined: to the end)
    if (!HAS_SURROGATE.test(s)) return s.slice(a, b);
    return Array.from(s).slice(a, b).join("");
  }

  function has_lone_surrogate(s) { return LONE_SURROGATE.test(s); }

  // code point order (UTF-16 unit order puts U+E000..U+FFFF after astral characters; this fixes it)
  function fixUnit(c) { return c >= 0xD800 ? (c <= 0xDFFF ? c + 0x2000 : c - 0x800) : c; }

  function cp_compare(a, b) {
    if (a === b) return 0;
    const n = Math.min(a.length, b.length);
    for (let i = 0; i < n; i++) {
      const x = a.charCodeAt(i), y = b.charCodeAt(i);
      if (x !== y) return fixUnit(x) < fixUnit(y) ? -1 : 1;
    }
    return a.length < b.length ? -1 : a.length > b.length ? 1 : 0;
  }

  function sorted_keys(m) {          // a Map's (or plain object's) keys in code-point order
    const ks = m instanceof Map ? Array.from(m.keys()) : Object.keys(m);
    return ks.sort(cp_compare);
  }

  // Python's ValueError: the base of CoreError and of loads' errors
  class ValueError extends Error {}
  ValueError.prototype.name = "ValueError";

  class Fault extends Error {
    /* A runtime failure. Not a value: attempt() reifies a catchable one as err({code, message}). origin is
     * "program" for a fault a program raised with fail() (spec/composition.md §7.1), null for host and language
     * faults: attempt() then gives err({code, message, origin: "program"}). */
    constructor(code, message, origin = null) {
      super();
      this.code = code;
      this.message = message;
      this.origin = origin === undefined ? null : origin;
    }

    get fatal() { return FATAL.has(this.code); }

    as_record() {
      const r = new Map([["code", this.code], ["message", this.message]]);
      if (this.origin !== null && this.origin !== undefined) r.set("origin", this.origin);
      return r;
    }

    toString() { return this.code + ": " + this.message; }
  }
  Fault.prototype.name = "Fault";

  function quote(s) {
    s = String(s);
    return cp_len(s) <= QUOTE_MAX ? s : cp_slice(s, 0, QUOTE_MAX) + "…";
  }

  // ------------------------------------------------------------------------------------------------ value classes

  function marker(name) { return Object.freeze({ toString() { return name; } }); }

  const NOPAY = marker("NOPAY");   // a tag without a payload; also "argument not given" for optional native parameters

  class Tagged {
    constructor(tag, value = NOPAY) {
      this.tag = tag;
      this.value = value;
    }

    get has_value() { return this.value !== NOPAY; }

    toString() { return this.value === NOPAY ? "#" + this.tag : "#" + this.tag + "(" + String(this.value) + ")"; }
  }

  const NONE = new Tagged("none");

  const ABSENT = marker("ABSENT");   // a parameter part (type, default, return type) that was not written

  class Param {
    /* A function parameter: a name ("_" binds nothing), and optional type and default *expressions* (canonical
       ASTs), evaluated lazily in the closure's scope extended with the earlier parameters. */
    constructor(name, type_ = ABSENT, default_ = ABSENT) {
      this.name = name;
      this.type = type_;
      this.default = default_;
    }

    get simple() { return this.type === ABSENT && this.default === ABSENT; }
  }

  class Closure {
    /* A lexical closure over a canonical body. ret: a return-type expression or ABSENT. node: the ["fn", ...] AST it
       was made from (for encoding). */
    constructor(params, body, ret, env, node) {
      this.params = params;
      this.body = body;
      this.ret = ret;
      this.env = env;
      this.node = node;
      this.simple = ret === ABSENT && params.every(p => p.simple);
    }
  }

  class Native {
    /* A function implemented by the interpreter. params: [[name, required], ...]. impl(...args) gets one argument per
       parameter (NOPAY for an optional one not given); it returns a value, a TailCall/TailEval, or (gen) is a
       generator function whose generator yields Call/Eval requests (see machine.js). */
    constructor(name, params, impl, gen, rest = false) {
      this.name = name;
      this.params = params;
      this.impl = impl;
      this.gen = gen;
      this.rest = rest;
    }

    toString() { return "<native " + this.name + ">"; }
  }

  class Partial {
    /* f @ bound: never nested (binding a partial merges into one). bound: a Map. */
    constructor(fn, bound) {
      this.fn = fn;
      this.bound = bound;
    }
  }

  const FUNCTIONS = [Closure, Native, Partial];

  function is_function(v) {          // Python's isinstance(v, FUNCTIONS)
    return v instanceof Closure || v instanceof Native || v instanceof Partial;
  }

  class Extension {
    /* A description of a computation that may interact with the host (spec/effects.md). Immutable; building one
       performs nothing. node is one of
         ["pure", value]            ["invoke", command_name, args]   ["map", plan, f]    ["bind", plan, f]
         ["all", [plan, ...]]       ["attempt", plan]                ["check", type, plan, label] */
    constructor(node) { this.node = node; }

    toString() { return "<plan " + this.node[0] + ">"; }
  }
  Extension.KIND = Extension.prototype.KIND = "extension";
  Extension.DESCRIBE = Extension.prototype.DESCRIBE = "Extension";

  class Pure {
    /* pure(value) in a context not known yet: what `traverse` and `sequence` give for an empty list when no
       dictionary is passed (spec/dictionaries.md §2). Every dictionary operation of the library, a do block's binding
       and the executor resolve it with the dictionary they work in (`d.pure(value)`), so it stands for that
       dictionary's pure wherever it meets one; a user's dictionary called directly receives it as it is. */
    constructor(value) { this.value = value; }

    equal_parts(other) { return other instanceof Pure ? [[this.value, other.value]] : false; }

    toString() { return "<pure>"; }
  }
  Pure.KIND = Pure.prototype.KIND = "pure";
  Pure.DESCRIBE = Pure.prototype.DESCRIBE = "Pure";

  // An identifier no enclosing binder binds, in a prepared AST (core.js exports it; Python's core.Global, a str
  // subclass). Defined here so dumps can write it as its name, as Python's json does for the str subclass.
  class Global {
    constructor(name) { this.name = name; }
    toString() { return this.name; }
    toJSON() { return this.name; }
  }

  function kind(v) {
    if (v === null) return "null";
    const t = typeof v;
    if (t === "boolean") return "bool";
    if (t === "number") return "num";
    if (t === "string") return "str";
    if (Array.isArray(v)) return "list";
    if (v instanceof Map) return "record";
    if (v instanceof Tagged) return "tagged";
    if (is_function(v)) return "function";
    const k = v !== undefined && v !== null ? v.KIND : undefined;
    if (k) return k;
    throw new Fault("internal", "not a Lisse value: " + type_name(v));
  }

  function type_name(v) {
    if (v === undefined) return "undefined";
    if (v === null) return "null";
    if (typeof v !== "object" && typeof v !== "function") return typeof v;
    return (v.constructor && v.constructor.name) || "object";
  }

  const DESCRIBE_KIND = { null: "Null", bool: "Bool", str: "Str", list: "List", record: "Record" };

  function describe(v) {
    /* A short name of a value's type for messages: Int, Num, Str, List, #some, function, ... */
    const k = kind(v);
    if (k === "num") return is_int(v) ? "Int" : "Num";
    if (k === "tagged") return "#" + v.tag;
    const d = v !== null && typeof v === "object" ? v.DESCRIBE : undefined;
    if (d) return d;
    return Object.prototype.hasOwnProperty.call(DESCRIBE_KIND, k) ? DESCRIBE_KIND[k] : k;
  }

  // ------------------------------------------------------------------------------------------------------ numbers

  function is_num(v) { return typeof v === "number"; }

  function is_int(v) { return Number.isInteger(v) && Math.abs(v) <= SAFE; }

  function norm(x) {
    /* One representation per number: no -0, inf or NaN (a double is already JS's one representation). */
    if (!Number.isFinite(x)) throw new Fault("overflow", "number overflow");
    return x === 0 ? 0 : x;
  }

  function numstr(x) {
    /* A number as JS's String(x) writes it (Python's numstr emulates this; -0 is "0" in both). */
    return String(x);
  }

  function well_formed(s) {
    // A JS string can't tell a lone surrogate next to its partner from an astral character: only lone ones are
    // replaced (Python's str holds surrogate code points separately, so it replaces every one).
    if (!HAS_SURROGATE.test(s) || !LONE_SURROGATE.test(s)) return s;
    let out = "";
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      if (c >= 0xD800 && c <= 0xDBFF) {
        const d = i + 1 < s.length ? s.charCodeAt(i + 1) : 0;
        if (d >= 0xDC00 && d <= 0xDFFF) { out += s[i] + s[i + 1]; i++; } else out += "�";
      } else if (c >= 0xDC00 && c <= 0xDFFF) out += "�";
      else out += s[i];
    }
    return out;
  }

  // ----------------------------------------------------------------------------------------------------- equality

  const NO_EQUALITY = ["function", "extension", "digest"];   // digest: an intrinsic state (intrinsics.js)
  const SHARED = ["list", "record", "tagged", "type", "branded"];

  function equal(a, b) {
    /* Deep structural equality. Values of different kinds are unequal; reaching a function or a plan on either
       side is the fault no_equality. Comparison goes left to right, depth first, and stops at the first difference.
       Iterative: any nesting depth. */
    const work = [[a, b]];
    const seen = new Map();          // container pairs already compared: shared parts (DAGs) once
    while (work.length) {
      [a, b] = work.pop();
      const ka = kind(a), kb = kind(b);
      if (SHARED.includes(ka) && SHARED.includes(kb)) {
        let s = seen.get(a);
        if (s === undefined) seen.set(a, s = new Set());
        if (s.has(b)) continue;      // its outcome is already decided by its first occurrence
        s.add(b);
      }
      for (const k of [ka, kb]) {
        if (NO_EQUALITY.includes(k)) throw new Fault("no_equality", k + "s have no equality");
      }
      if ((ka === "type" && a.has_fn === true) || (kb === "type" && b.has_fn === true))
        throw new Fault("no_equality", "a type with a refinement or a lazy part has no equality (it holds a function)");
      if (ka !== kb) return false;
      if (ka === "null") continue;
      if (ka === "bool" || ka === "num" || ka === "str") {
        if (a !== b) return false;
        continue;
      }
      if (ka === "list") {
        if (a.length !== b.length) return false;
        for (let i = a.length - 1; i >= 0; i--) work.push([a[i], b[i]]);
        continue;
      }
      if (ka === "record") {
        const ks = sorted_keys(a), kb2 = sorted_keys(b);
        if (ks.length !== kb2.length || ks.some((k, i) => k !== kb2[i])) return false;
        for (let i = ks.length - 1; i >= 0; i--) work.push([a.get(ks[i]), b.get(ks[i])]);
        continue;
      }
      if (ka === "tagged") {
        if (a.tag !== b.tag || a.has_value !== b.has_value) return false;
        if (a.has_value) work.push([a.value, b.value]);
        continue;
      }
      if (typeof a.equal_parts !== "function") throw new Fault("no_equality", ka + "s have no equality");
      const r = a.equal_parts(b);       // false, or a list of pairs still to compare
      if (r === false) return false;
      for (let i = r.length - 1; i >= 0; i--) work.push(r[i]);
    }
    return true;
  }

  // ----------------------------------------------------------------------------------------------- canonical text

  function json_str(s) {
    /* Python's json.dumps(s, ensure_ascii=False): escapes " \ and control characters, nothing else (a lone
       surrogate is written as it is). */
    let out = '"';
    let start = 0;
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      if (c >= 0x20 && c !== 0x22 && c !== 0x5C) continue;
      out += s.slice(start, i);
      start = i + 1;
      switch (c) {
        case 0x22: out += '\\"'; break;
        case 0x5C: out += "\\\\"; break;
        case 0x0A: out += "\\n"; break;
        case 0x0D: out += "\\r"; break;
        case 0x09: out += "\\t"; break;
        case 0x08: out += "\\b"; break;
        case 0x0C: out += "\\f"; break;
        default: out += "\\u" + c.toString(16).padStart(4, "0");
      }
    }
    return out + s.slice(start) + '"';
  }

  class _Lit {
    constructor(s) { this.s = s; }
  }

  function dumps(j) {
    /* Canonical JSON text: keys sorted by code point, no spaces, numbers as JS writes them. Iterative. Objects may
       be Maps or plain objects. */
    const out = [], work = [j];
    while (work.length) {
      const x = work.pop();
      if (x instanceof _Lit) out.push(x.s);
      else if (x === null) out.push("null");
      else if (x === true || x === false) out.push(x ? "true" : "false");
      else if (typeof x === "number") out.push(numstr(norm(x)));
      else if (typeof x === "string") out.push(json_str(x));
      else if (x instanceof Global) out.push(json_str(x.name));
      else if (Array.isArray(x)) {
        const parts = [new _Lit("[")];
        for (let i = 0; i < x.length; i++) {
          if (i) parts.push(new _Lit(","));
          parts.push(x[i]);
        }
        parts.push(new _Lit("]"));
        for (let i = parts.length - 1; i >= 0; i--) work.push(parts[i]);
      } else if (x instanceof Map || is_plain_object(x)) {
        const parts = [new _Lit("{")];
        const ks = sorted_keys(x);
        for (let i = 0; i < ks.length; i++) {
          parts.push(new _Lit((i ? "," : "") + json_str(ks[i]) + ":"));
          parts.push(x instanceof Map ? x.get(ks[i]) : x[ks[i]]);
        }
        parts.push(new _Lit("}"));
        for (let i = parts.length - 1; i >= 0; i--) work.push(parts[i]);
      } else {
        throw new TypeError("Object of type " + type_name(x) + " is not JSON serializable");
      }
    }
    return out.join("");
  }

  function is_plain_object(j) {
    if (j === null || typeof j !== "object" || Array.isArray(j) || j instanceof Map) return false;
    const p = Object.getPrototypeOf(j);
    return p === null || p === Object.prototype;
  }

  class DuplicateKey extends ValueError {}
  DuplicateKey.prototype.name = "DuplicateKey";

  function py_repr_str(s) {
    // Python's repr of a str, near enough for messages
    const q = s.includes("'") && !s.includes('"') ? '"' : "'";
    return q + s.replace(/\\/g, "\\\\").replace(q === "'" ? /'/g : /"/g, "\\" + q)
      .replace(/\n/g, "\\n").replace(/\r/g, "\\r").replace(/\t/g, "\\t") + q;
  }

  const ESCAPES = new Map([['"', '"'], ["\\", "\\"], ["/", "/"], ["b", "\b"], ["f", "\f"], ["n", "\n"], ["r", "\r"],
    ["t", "\t"]]);
  const WS = new Set([0x20, 0x09, 0x0A, 0x0D]);
  const NUMBER_RE = /(-?(?:0|[1-9][0-9]*))(\.[0-9]+)?([eE][-+]?[0-9]+)?/y;
  const INT_MAX_STR_DIGITS = 4300;     // Python's int() limit: a longer integer literal is a ValueError there too

  function loads(text) {
    /* JSON text -> JSON (objects as Maps, in input order), refusing duplicate keys (JSON parsers disagree on them)
       and non-finite constants. Python's json module's grammar and errors; iterative (any nesting depth). */
    if (typeof text !== "string") throw new TypeError("the JSON object must be str, not " + type_name(text));
    const n = text.length;
    let i = 0;

    function fail(msg, pos) {
      let line = 1;
      for (let k = 0; k < pos; k++) if (text.charCodeAt(k) === 0x0A) line++;
      const col = pos - (pos > 0 ? text.lastIndexOf("\n", pos - 1) : -1);
      throw new ValueError(msg + ": line " + line + " column " + col + " (char " + pos + ")");
    }
    function ws() { while (i < n && WS.has(text.charCodeAt(i))) i++; }

    function string() {             // text[i] is the opening quote
      const begin = i;
      i++;
      let out = "", start = i;
      for (;;) {
        if (i >= n) fail("Unterminated string starting at", begin);
        const c = text.charCodeAt(i);
        if (c === 0x22) { out += text.slice(start, i); i++; return out; }
        if (c < 0x20) fail("Invalid control character at", i);
        if (c !== 0x5C) { i++; continue; }
        out += text.slice(start, i);
        if (i + 1 >= n) fail("Unterminated string starting at", begin);
        const e = text[i + 1];
        const simple = ESCAPES.get(e);
        if (simple !== undefined) {
          out += simple;
          i += 2;
        } else if (e === "u") {
          const hex = text.slice(i + 2, i + 6);
          if (!/^[0-9a-fA-F]{4}$/.test(hex)) fail("Invalid \\uXXXX escape", i + 1);
          out += String.fromCharCode(parseInt(hex, 16));
          i += 6;
        } else {
          fail("Invalid \\escape", i);
        }
        start = i;
      }
    }

    function scalar() {
      if (i >= n) fail("Expecting value", i);
      const c = text[i];
      if (c === '"') return string();
      if (text.startsWith("null", i)) { i += 4; return null; }
      if (text.startsWith("true", i)) { i += 4; return true; }
      if (text.startsWith("false", i)) { i += 5; return false; }
      if (text.startsWith("NaN", i)) throw new ValueError("not JSON: NaN");
      if (text.startsWith("Infinity", i)) throw new ValueError("not JSON: Infinity");
      if (text.startsWith("-Infinity", i)) throw new ValueError("not JSON: -Infinity");
      NUMBER_RE.lastIndex = i;
      const m = NUMBER_RE.exec(text);
      if (!m) fail("Expecting value", i);
      i += m[0].length;
      if (m[2] === undefined && m[3] === undefined) {
        const digits = m[1].length - (m[1][0] === "-" ? 1 : 0);
        if (digits > INT_MAX_STR_DIGITS)
          throw new ValueError("Exceeds the limit (" + INT_MAX_STR_DIGITS + " digits) for integer string conversion: "
            + "value has " + digits + " digits");
        const v = Number(m[1]);
        return v === 0 ? 0 : v;     // a Python int: no -0
      }
      return Number(m[0]);          // a Python float: may be inf (1e400) or -0.0, as json.loads gives
    }

    // explicit stack of open containers: {list} or {pairs, key}
    const stack = [];
    let result;
    ws();
    outer:
    for (;;) {
      // parse one value at i
      let v;
      ws();
      if (i < n && text[i] === "[") {
        i++;
        ws();
        if (i < n && text[i] === "]") { i++; v = []; } else { stack.push({ list: [] }); continue outer; }
      } else if (i < n && text[i] === "{") {
        i++;
        ws();
        if (i < n && text[i] === "}") { i++; v = new Map(); } else {
          if (i >= n || text[i] !== '"') fail("Expecting property name enclosed in double quotes", i);
          const k = string();
          ws();
          if (i >= n || text[i] !== ":") fail("Expecting ':' delimiter", i);
          i++;
          stack.push({ pairs: [], key: k });
          continue outer;
        }
      } else {
        v = scalar();
      }
      // close containers while v completes them
      for (;;) {
        if (!stack.length) { result = v; break outer; }
        const top = stack[stack.length - 1];
        if (top.list) {
          top.list.push(v);
          ws();
          if (i < n && text[i] === ",") { i++; continue outer; }
          if (i < n && text[i] === "]") { i++; stack.pop(); v = top.list; continue; }
          fail("Expecting ',' delimiter", i);
        } else {
          top.pairs.push(top.key, v);
          ws();
          if (i < n && text[i] === ",") {
            i++;
            ws();
            if (i >= n || text[i] !== '"') fail("Expecting property name enclosed in double quotes", i);
            top.key = string();
            ws();
            if (i >= n || text[i] !== ":") fail("Expecting ':' delimiter", i);
            i++;
            continue outer;
          }
          if (i < n && text[i] === "}") {
            i++;
            stack.pop();
            v = new Map();          // as Python's object_pairs_hook: duplicates refused when the object is complete
            for (let k = 0; k < top.pairs.length; k += 2) {
              if (v.has(top.pairs[k])) throw new DuplicateKey("duplicate key " + py_repr_str(top.pairs[k]));
              v.set(top.pairs[k], top.pairs[k + 1]);
            }
            continue;
          }
          fail("Expecting ',' delimiter", i);
        }
      }
    }
    ws();
    if (i !== n) fail("Extra data", i);
    return result;
  }

  // The poll of the machine running now (set by Machine._run): a native whose one call can take long (a regular
  // expression, a glob) calls poll_now() as it works, so a deadline or a cancellation stops it.
  const RUNNING = { poll: null };

  function poll_now() {
    if (RUNNING.poll !== null && RUNNING.poll !== undefined) RUNNING.poll();
  }

  L.values = {
    RUNNING, poll_now, SAFE, MAX_FLOAT_INT, QUOTE_MAX, FATAL, Fault, ValueError, quote, NOPAY, Tagged, NONE, ABSENT, Param, Closure,
    Native, Partial, FUNCTIONS, is_function, Extension, Pure, Global, kind, describe, is_num, is_int, norm, numstr, well_formed,
    NO_EQUALITY, SHARED, equal, dumps, DuplicateKey, loads, _Lit,
    // JS helpers (no Python counterpart): code-point strings and ordering
    cp_compare, cp_len, cp_array, cp_slice, has_lone_surrogate, sorted_keys, is_plain_object, json_str, type_name,
    py_repr_str,
  };
})();
