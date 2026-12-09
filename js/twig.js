/* Twig v2: the JavaScript evaluator (cores only; the parser and the static checker are Python-only).
 *
 * A plain script, no build step and no modules: it sets globalThis.twig2. Written from docs/SPEC.md; where the
 * spec is silent the Python implementation (twig/*.py) was followed, and every such case is in docs/PORTABILITY.md.
 * Function names follow the Python ones (eval.py, builtins.py, monads.py, plans.py, types.py, encoding.py,
 * boundary.py, host.py) so the two can be read side by side.
 *
 * Values: null, boolean, number (normalised IEEE double), string (well-formed UTF-16, measured in code points),
 * Array (list), Map (record, string keys), and the classes below.
 */
(function () {
  "use strict";

  const VERSION = 2;
  const SAFE = 9007199254740991;
  const QUOTE_MAX = 200;
  const DEFAULT_FUEL = 1000000;
  const MAX_SIZE = 1000000;
  const MAX_EVAL_DEPTH = 200;
  const ENV_CHUNK = 16;
  const MAX_DEPTH = 64;            // value nesting: compare, encode, decode
  const MAX_NODES = 1000000;       // encoding backstop
  const MAX_PLAN_DEPTH = 500;
  const MAX_CORE_DEPTH = 100;
  const MAX_CORE_SIZE = 1000000;

  const CATCHABLE = new Set(["type", "no_field", "index", "div_zero", "overflow", "no_match", "arg", "contract",
    "context", "unbound", "no_equality", "rebind", "arity", "failed", "denied", "not_found"]);
  const FATAL = new Set(["fuel", "limit", "depth", "deadline", "effects", "cancelled", "internal", "bad_core"]);

  // ------------------------------------------------------------------------------------------------- faults

  class Fault {
    constructor(code, message) { this.code = code; this.message = message; }
    get fatal() { return FATAL.has(this.code); }
    asRecord() { return new Map([["code", this.code], ["message", this.message]]); }
    toString() { return this.code + ": " + this.message; }
  }

  function hasOwn(o, k) { return o !== null && typeof o === "object" && Object.prototype.hasOwnProperty.call(o, k); }
  function obj() { return Object.create(null); }
  function isPlainObject(j) {
    if (j === null || typeof j !== "object" || Array.isArray(j) || j instanceof Map) return false;
    const p = Object.getPrototypeOf(j);
    return p === null || p === Object.prototype;
  }

  // ------------------------------------------------------------------------------------------------- strings
  // Twig strings are sequences of code points; JS strings are UTF-16. Every string a Twig value holds is
  // well-formed (lone surrogates become U+FFFD on input), so a code point is one unit or one surrogate pair.

  function cpLen(s) {
    let n = s.length;
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      if (c >= 0xD800 && c <= 0xDBFF && i + 1 < s.length) {
        const d = s.charCodeAt(i + 1);
        if (d >= 0xDC00 && d <= 0xDFFF) { n--; i++; }
      }
    }
    return n;
  }

  const HAS_SURROGATE = /[\uD800-\uDFFF]/;

  function cpArray(s) { return Array.from(s); }

  function cpAt(s, i) {     // the i-th code point (i a valid index)
    if (!HAS_SURROGATE.test(s)) return s[i];
    return Array.from(s)[i];
  }

  function wellFormed(s) {
    if (!HAS_SURROGATE.test(s)) return s;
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

  function hasLoneSurrogate(s) { return wellFormed(s) !== s; }

  // code point order (UTF-16 unit order puts U+E000..U+FFFF after astral characters; this fixes it)
  function fixUnit(c) { return c >= 0xD800 ? (c <= 0xDFFF ? c + 0x2000 : c - 0x800) : c; }
  function cmpStr(a, b) {
    if (a === b) return 0;
    const n = Math.min(a.length, b.length);
    for (let i = 0; i < n; i++) {
      const x = a.charCodeAt(i), y = b.charCodeAt(i);
      if (x !== y) return fixUnit(x) < fixUnit(y) ? -1 : 1;
    }
    return a.length < b.length ? -1 : a.length > b.length ? 1 : 0;
  }
  function sortedKeys(it) { return Array.from(it).sort(cmpStr); }

  function quote(s) {
    s = String(s);
    if (cpLen(s) <= QUOTE_MAX) return s;
    return cpArray(s).slice(0, QUOTE_MAX).join("") + "…";
  }

  // ------------------------------------------------------------------------------------------------- values

  const NOPAY = Symbol("nopay");     // a tag without a payload, an absent optional argument

  class Tagged {
    constructor(tag, value = NOPAY) { this.tag = tag; this.value = value; }
    get hasValue() { return this.value !== NOPAY; }
  }
  const NONE = new Tagged("none");

  class Closure { constructor(params, ret, body, env) { this.params = params; this.ret = ret; this.body = body; this.env = env; } }
  class Builtin { constructor(name) { this.name = name; } }
  class Command { constructor(name, sig) { this.name = name; this.sig = sig; } }
  class Partial { constructor(fn, bound) { this.fn = fn; this.bound = bound; } }       // bound: Map
  class Contracted { constructor(fn, type, label) { this.fn = fn; this.type = type; this.label = label; } }
  class Plan { constructor(node) { this.node = node; } }
  class Context { constructor(name) { this.name = name; } }
  class Namespace { constructor(prefix) { this.prefix = prefix; } }
  class Ref { constructor(type, ref) { this.type = type; this.ref = ref; } }
  class Handle { constructor(kind, id) { this.kind = kind; this.id = id; } }

  function isFunction(v) {
    return v instanceof Closure || v instanceof Builtin || v instanceof Command || v instanceof Partial ||
      v instanceof Contracted;
  }
  function isRecord(v) { return v instanceof Map; }

  function kind(v) {
    if (v === null) return "null";
    switch (typeof v) {
      case "boolean": return "bool";
      case "number": return "num";
      case "string": return "str";
    }
    if (Array.isArray(v)) return "list";
    if (v instanceof Map) return "record";
    if (v instanceof Tagged) return "tagged";
    if (isFunction(v)) return "function";
    if (v instanceof Plan) return "plan";
    if (v instanceof Context) return "context";
    if (v instanceof Namespace) return "namespace";
    if (v instanceof Ref) return "ref";
    if (v instanceof Handle) return "handle";
    throw new Fault("internal", "not a twig value: " + typeof v);
  }

  function describe(v) {
    const k = kind(v);
    if (k === "num") return isInt(v) ? "Int" : "Num";
    if (k === "tagged") return "#" + v.tag;
    return { null: "Null", bool: "Bool", str: "Str", list: "List", record: "Record" }[k] || k;
  }

  // ------------------------------------------------------------------------------------------------- numbers

  function isNum(v) { return typeof v === "number"; }
  function isInt(v) { return typeof v === "number" && Number.isSafeInteger(v); }

  function norm(x) {
    if (!Number.isFinite(x)) throw new Fault("overflow", "number overflow");
    if (x === 0) return 0;          // no -0
    return x;
  }

  function numstr(x) { return String(x); }

  // ------------------------------------------------------------------------------------------------ equality

  function equal(a, b, charge, depth = 0) {
    if (depth > 64) throw new Fault("limit", "values nested too deeply to compare");
    if (charge) charge(1);
    const ka = kind(a), kb = kind(b);
    for (const k of [ka, kb]) {
      if (k === "function" || k === "plan" || k === "namespace") throw new Fault("no_equality", k + "s have no equality");
    }
    if (ka !== kb) return false;
    switch (ka) {
      case "null": return true;
      case "bool": case "num": return a === b;
      case "str":
        if (charge) charge(Math.floor(Math.min(cpLen(a), cpLen(b)) / 64));
        return a === b;
      case "list":
        if (a.length !== b.length) return false;
        for (let i = 0; i < a.length; i++) if (!equal(a[i], b[i], charge, depth + 1)) return false;
        return true;
      case "record": {
        const ka2 = sortedKeys(a.keys()), kb2 = sortedKeys(b.keys());
        if (ka2.length !== kb2.length || ka2.some((k, i) => k !== kb2[i])) return false;
        for (const k of ka2) if (!equal(a.get(k), b.get(k), charge, depth + 1)) return false;
        return true;
      }
      case "tagged":
        if (a.tag !== b.tag || a.hasValue !== b.hasValue) return false;
        return !a.hasValue || equal(a.value, b.value, charge, depth + 1);
      case "context": return a.name === b.name;
      case "ref": return a.type === b.type && equal(a.ref, b.ref, charge, depth + 1);
      case "handle": return a.kind === b.kind && a.id === b.id;
    }
    throw new Fault("no_equality", ka + "s have no equality");
  }

  // ------------------------------------------------------------------------------------------ canonical text

  function dumpStr(s) { return JSON.stringify(s); }

  function dumps(j) {
    if (j === null || j === undefined) return "null";
    if (typeof j === "boolean") return j ? "true" : "false";
    if (typeof j === "number") return numstr(norm(j));
    if (typeof j === "string") return dumpStr(j);
    if (Array.isArray(j)) return "[" + j.map(dumps).join(",") + "]";
    if (j instanceof Map) return "{" + sortedKeys(j.keys()).map(k => dumpStr(k) + ":" + dumps(j.get(k))).join(",") + "}";
    return "{" + sortedKeys(Object.keys(j)).map(k => dumpStr(k) + ":" + dumps(j[k])).join(",") + "}";
  }

  function decodeJson(j, depth = 0) {
    if (depth > 64) throw new Fault("limit", "input nested too deeply");
    if (j === null || typeof j === "boolean") return j;
    if (typeof j === "string") return wellFormed(j);
    if (typeof j === "number") {
      if (!Number.isFinite(j)) throw new Fault("arg", "not a finite number");
      return norm(j);
    }
    if (Array.isArray(j)) return j.map(x => decodeJson(x, depth + 1));
    if (j instanceof Map) {
      const out = new Map();
      for (const [k, v] of j) out.set(wellFormed(k), decodeJson(v, depth + 1));
      return out;
    }
    if (isPlainObject(j)) {
      const out = new Map();
      for (const k of Object.keys(j)) out.set(wellFormed(k), decodeJson(j[k], depth + 1));
      return out;
    }
    throw new Fault("arg", "not JSON: " + typeof j);
  }

  // ------------------------------------------------------------------------------------------------- types

  const SCALARS = ["Any", "Null", "Bool", "Num", "Int", "Str", "Stream"];
  const HANDLE_KIND = { Watch: "watch", Promise: "promise", Stream: "stream" };
  const ID_RE = /^[\p{ID_Start}_][\p{ID_Continue}]*$/u;

  function typeKey(k) { return ID_RE.test(k) ? k : '"' + k + '"'; }

  function typeStr(t) {
    if (t === null || t === undefined) return "Any";
    if (typeof t === "string") return t;
    const h = t[0];
    if (["List", "Map", "Option", "Known", "Plan", "Watch", "Promise"].includes(h)) return h + "<" + typeStr(t[1]) + ">";
    if (h === "Result") return "Result<" + typeStr(t[1]) + ", " + typeStr(t[2]) + ">";
    if (h === "Ref") return t[1] === "Any" ? "Ref" : "Ref<" + t[1] + ">";
    if (h === "Tuple") return "[" + t.slice(1).map(typeStr).join(", ") + "]";
    if (h === "Record") {
      const props = t[1], optional = t[2], open = t[3];
      const parts = Object.keys(props).map(k => typeKey(k) + (optional.includes(k) ? "?" : "") + ": " + typeStr(props[k]));
      if (open) parts.push("...");
      return "{" + parts.join(", ") + "}";
    }
    if (h === "Fn") {
      const params = t[1], ret = t[2];
      if (Array.isArray(ret) && ret[0] === "Plan" && params.length === 1)
        return "Callable<" + typeStr(params[0]) + ", " + typeStr(ret[1]) + ">";
      if (params.length === 1) return "Fn<" + typeStr(params[0]) + ", " + typeStr(ret) + ">";
      return "(" + params.map(typeStr).join(", ") + ") -> " + typeStr(ret);
    }
    if (h === "Tag") return "#" + t[1] + (t[2] !== null ? "(" + typeStr(t[2]) + ")" : "");
    if (h === "Union") return t.slice(1).map(typeStr).join(" | ");
    return String(t);
  }

  function recordProps(t) {
    if (Array.isArray(t) && t[0] === "Record") return [t[1], t[2], t[3]];
    return null;
  }

  const TYPE_HEADS = { List: 2, Map: 2, Option: 2, Known: 2, Plan: 2, Watch: 2, Promise: 2, Result: 3, Ref: 2, Tag: 3,
    Fn: 3, Record: 4 };

  function validType(t, depth = 0) {
    if (depth > 50) return false;
    if (typeof t === "string") return SCALARS.includes(t);
    if (!Array.isArray(t) || !t.length || typeof t[0] !== "string") return false;
    const h = t[0];
    if (h === "Tuple" || h === "Union")
      return t.slice(1).every(x => validType(x, depth + 1)) && (h === "Tuple" || t.length > 2);
    if (!hasOwn(TYPE_HEADS, h) || TYPE_HEADS[h] !== t.length) return false;
    if (h === "Ref") return typeof t[1] === "string";
    if (h === "Tag") return typeof t[1] === "string" && (t[2] === null || validType(t[2], depth + 1));
    if (h === "Fn") return Array.isArray(t[1]) && t[1].every(x => validType(x, depth + 1)) && validType(t[2], depth + 1);
    if (h === "Record")
      return isPlainObject(t[1]) && Object.keys(t[1]).every(k => validType(t[1][k], depth + 1)) &&
        Array.isArray(t[2]) && t[2].every(k => typeof k === "string" && hasOwn(t[1], k)) && typeof t[3] === "boolean";
    return t.slice(1).every(x => validType(x, depth + 1));
  }

  class Conformer {
    constructor(cx) { this.cx = cx; }

    fail(where, t, v) { throw new Fault("contract", where + ": expected " + typeStr(t) + ", got " + describe(v)); }

    conform(t, v, where) {
      const cx = this.cx;
      cx.charge(1);
      if (t === null || t === undefined || t === "Any") return v;
      if (typeof t === "string") {
        let ok;
        switch (t) {
          case "Null": ok = v === null; break;
          case "Bool": ok = typeof v === "boolean"; break;
          case "Num": ok = isNum(v); break;
          case "Int": ok = isInt(v); break;
          case "Str": ok = typeof v === "string"; break;
          case "Stream": ok = v instanceof Handle && v.kind === "stream"; break;
          default: throw new Fault("bad_core", "unknown type " + t);
        }
        if (!ok) this.fail(where, t, v);
        return v;
      }
      const h = t[0];
      if (h === "List") {
        if (!Array.isArray(v)) this.fail(where, t, v);
        return this._each(v, (i, x) => this.conform(t[1], x, where + "[" + i + "]"));
      }
      if (h === "Tuple") {
        if (!Array.isArray(v) || v.length !== t.length - 1) this.fail(where, t, v);
        return this._each(v, (i, x) => this.conform(t[i + 1], x, where + "." + i));
      }
      if (h === "Map") {
        if (!isRecord(v)) this.fail(where, t, v);
        const types = new Map();
        for (const k of v.keys()) types.set(k, t[1]);
        return this._fields(v, types, where);
      }
      if (h === "Record") {
        if (!isRecord(v)) this.fail(where, t, v);
        const props = t[1], optional = t[2], open = t[3];
        for (const k of Object.keys(props)) {
          if (!v.has(k) && !optional.includes(k))
            throw new Fault("contract", where + ": missing field " + k + " (" + typeStr(t) + ")");
        }
        if (!open) {
          const extra = [...v.keys()].filter(k => !hasOwn(props, k));
          if (extra.length) throw new Fault("contract", where + ": unexpected field " + sortedKeys(extra)[0] + " (" + typeStr(t) + ")");
        }
        const types = new Map();
        for (const k of v.keys()) if (hasOwn(props, k)) types.set(k, props[k]);
        return this._fields(v, types, where);
      }
      if (h === "Option" || h === "Known" || h === "Result") {
        let tags;
        if (h === "Option") tags = { some: t[1], none: false };
        else if (h === "Known") tags = { known: t[1], unknown: "Any" };
        else tags = { ok: t[1], err: t.length > 2 ? t[2] : "Any" };
        if (!(v instanceof Tagged) || !hasOwn(tags, v.tag)) this.fail(where, t, v);
        const pay = tags[v.tag];
        if (pay === false) {
          if (v.hasValue) this.fail(where, t, v);
          return v;
        }
        if (!v.hasValue) this.fail(where, t, v);
        const inner = this.conform(pay, v.value, where + "." + v.tag);
        return inner === v.value ? v : new Tagged(v.tag, inner);
      }
      if (h === "Tag") {
        if (!(v instanceof Tagged) || v.tag !== t[1] || (t[2] === null) === v.hasValue) this.fail(where, t, v);
        if (t[2] === null) return v;
        const inner = this.conform(t[2], v.value, where + "." + v.tag);
        return inner === v.value ? v : new Tagged(v.tag, inner);
      }
      if (h === "Union") {
        for (const alt of t.slice(1)) {
          try {
            return this.conform(alt, v, where);
          } catch (e) {
            if (!(e instanceof Fault) || e.fatal) throw e;
          }
        }
        this.fail(where, t, v);
      }
      if (h === "Fn") {
        if (!isFunction(v)) this.fail(where, t, v);
        const why = contractFits(v, t);
        if (why) throw new Fault("contract", where + ": " + typeStr(t) + " can't describe this function: " + why);
        if (t[1].every(p => p === "Any") && t[2] === "Any") return v;
        return cx.built(new Contracted(v, t, where));
      }
      if (h === "Plan") {
        if (!(v instanceof Plan)) this.fail(where, t, v);
        return t[1] === "Any" ? v : cx.built(new Plan(["check", t[1], v]));
      }
      if (h === "Ref") {
        if (!(v instanceof Ref)) this.fail(where, t, v);
        if (t[1] !== "Any" && !cx.host.implements(v.type, t[1]))
          throw new Fault("contract", where + ": " + v.type + " doesn't implement " + t[1] + " (Ref<" + t[1] + ">)");
        return v;
      }
      if (hasOwn(HANDLE_KIND, h)) {
        if (!(v instanceof Handle && v.kind === HANDLE_KIND[h])) this.fail(where, t, v);
        return v;
      }
      throw new Fault("bad_core", "unknown type " + h);
    }

    _each(xs, f) {
      let out = null;
      for (let i = 0; i < xs.length; i++) {
        const x = xs[i];
        const y = f(i, x);
        if (y !== x && out === null) out = xs.slice(0, i);
        if (out !== null) out.push(y);
      }
      return out === null ? xs : out;
    }

    _fields(d, types, where) {
      let out = null;
      for (const k of sortedKeys(types.keys())) {
        const y = this.conform(types.get(k), d.get(k), where + "." + k);
        if (y !== d.get(k)) {
          if (out === null) out = new Map(d);
          out.set(k, y);
        }
      }
      return out === null ? d : out;
    }
  }

  // ------------------------------------------------------------------------------------------------- core

  const BINOPS = ["+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">="];
  const FIXED = { lit: 2, partial: 3, ".": 3, "?.": 3, index: 3, "??": 3, and: 3, or: 3, not: 2, neg: 2, if: 4, let: 5,
    is: 3, do: 3, strict: 2, context: 2, fn: 4 };
  for (const op of BINOPS) FIXED[op] = 3;
  const CONTEXTS = ["Option", "Result", "Known", "List", "Plan"];

  class CoreError extends Error {}

  function need(ok, msg) { if (!ok) throw new CoreError(msg); }

  function validate(core) {
    if (!(Array.isArray(core) && core.length === 3 && core[0] === "twig")) throw new CoreError('a core is ["twig", version, expr]');
    if (core[1] !== VERSION) throw new CoreError("unsupported version " + JSON.stringify(core[1]) + " (this evaluator reads " + VERSION + ")");
    valCore(core[2], 0, [0]);
    return core[2];
  }

  function wf(s) { need(!hasLoneSurrogate(s), "a lone surrogate in a name"); return s; }

  function litSize(j) {
    // Python adds len(str(json)): the length of Python's repr of the literal. Only the 1,000,000 cap uses it.
    try { return JSON.stringify(j).length; } catch (e) { return 0; }
  }

  function valCore(e, d, size) {
    need(d <= MAX_CORE_DEPTH, "too deep");
    size[0] += 1;
    need(size[0] <= MAX_CORE_SIZE, "too large");
    if (e === null || typeof e === "boolean") return;
    if (typeof e === "number") { need(Number.isFinite(e), "not a finite number"); return; }
    if (typeof e === "string") {
      size[0] += cpLen(e);
      need(e !== "", "an empty variable name");
      wf(e);
      return;
    }
    need(Array.isArray(e) && e.length > 0 && typeof e[0] === "string", "not an expression: " + String(JSON.stringify(e)).slice(0, 60));
    const h = e[0];
    if (hasOwn(FIXED, h)) need(e.length === FIXED[h], h + " takes " + (FIXED[h] - 1) + " parts");
    switch (h) {
      case "lit": size[0] += litSize(e[1]); return;
      case "list": for (const x of e.slice(1)) valCore(x, d + 1, size); return;
      case "record": {
        const keys = new Set();
        for (const f of e.slice(1)) {
          need(Array.isArray(f) && f.length === 2 && typeof f[0] === "string", "a record field is [key, expr]");
          wf(f[0]);
          need(!keys.has(f[0]), "field " + f[0] + " given twice");
          keys.add(f[0]);
          valCore(f[1], d + 1, size);
        }
        return;
      }
      case "tag":
        need((e.length === 2 || e.length === 3) && typeof e[1] === "string" && e[1] !== "", 'tag is ["tag", name] or ["tag", name, expr]');
        wf(e[1]);
        if (e.length === 3) valCore(e[2], d + 1, size);
        return;
      case "fn": {
        const params = e[1], ret = e[2], body = e[3];
        need(Array.isArray(params), "fn parameters are a list");
        const names = new Set();
        for (const p of params) {
          need(Array.isArray(p) && p.length === 3, "a parameter is [pattern, type, default]");
          for (const n of valPat(p[0], d + 1)) { need(!names.has(n), n + " is bound twice"); names.add(n); }
          need(p[1] === null || validType(p[1]), "a bad parameter type");
          if (p[2] !== null) valCore(p[2], d + 1, size);
        }
        need(ret === null || validType(ret), "a bad return type");
        valCore(body, d + 1, size);
        return;
      }
      case "call":
        need(e.length >= 2, "call needs a function");
        for (const x of e.slice(1)) valCore(x, d + 1, size);
        return;
      case "method":
        need(e.length >= 3 && typeof e[2] === "string", 'method is ["method", recv, name, args...]');
        wf(e[2]);
        valCore(e[1], d + 1, size);
        for (const x of e.slice(3)) valCore(x, d + 1, size);
        return;
      case ".": case "?.":
        need(typeof e[2] === "string" || (Number.isInteger(e[2]) && e[2] >= 0), "a field is a name or an index");
        if (typeof e[2] === "string") wf(e[2]);
        valCore(e[1], d + 1, size);
        return;
      case "let":
        valPat(e[1], d + 1);
        need(e[2] === null || validType(e[2]), "a bad let type");
        valCore(e[3], d + 1, size);
        valCore(e[4], d + 1, size);
        return;
      case "match":
        valCore(e[1], d + 1, size);
        need(e.length >= 3, "a match needs an arm");
        for (const arm of e.slice(2)) {
          need(Array.isArray(arm) && arm.length === 2, "an arm is [pattern, body]");
          valPat(arm[0], d + 1);
          valCore(arm[1], d + 1, size);
        }
        return;
      case "is":
        need(typeof e[2] === "string", "is takes a tag name");
        valCore(e[1], d + 1, size);
        return;
      case "do":
        if (e[1] !== null) valCore(e[1], d + 1, size);
        valStmts(e[2], d + 1, size);
        return;
      case "context":
        need(CONTEXTS.includes(e[1]), "unknown context " + JSON.stringify(e[1]));
        return;
    }
    if (hasOwn(FIXED, h)) { for (const x of e.slice(1)) valCore(x, d + 1, size); return; }
    throw new CoreError("unknown form " + JSON.stringify(h));
  }

  function valStmts(s, d, size) {
    need(d <= MAX_CORE_DEPTH, "too deep");
    need(Array.isArray(s) && s.length > 0 && typeof s[0] === "string", "a do statement is a list");
    const h = s[0];
    if (h === "pure" || h === "cont") {
      need(s.length === 2, h + " takes one expression");
      valCore(s[1], d + 1, size);
    } else if (h === "seq") {
      need(s.length === 3, 'seq is ["seq", expr, rest]');
      valCore(s[1], d + 1, size);
      valStmts(s[2], d + 1, size);
    } else if (h === "bind" || h === "let") {
      need(s.length === 5, h + " is [" + h + ", pattern, type, expr, rest]");
      valPat(s[1], d + 1);
      need(s[2] === null || validType(s[2]), "a bad type");
      valCore(s[3], d + 1, size);
      valStmts(s[4], d + 1, size);
    } else throw new CoreError("unknown do statement " + JSON.stringify(h));
  }

  function valPat(p, d) {
    need(d <= MAX_CORE_DEPTH, "too deep");
    if (typeof p === "string") {
      need(p !== "", "an empty name");
      wf(p);
      return p === "_" ? [] : [p];
    }
    need(Array.isArray(p) && p.length > 0 && typeof p[0] === "string", "a bad pattern");
    const h = p[0];
    let names = [];
    if (h === "tuple") {
      for (const q of p.slice(1)) names = names.concat(valPat(q, d + 1));
    } else if (h === "fields") {
      for (const f of p.slice(1)) {
        need(Array.isArray(f) && f.length === 2 && typeof f[0] === "string", "a pattern field is [key, pattern]");
        names = names.concat(valPat(f[1], d + 1));
      }
    } else if (h === "tag") {
      need((p.length === 2 || p.length === 3) && typeof p[1] === "string", "a bad tag pattern");
      if (p.length === 3) names = names.concat(valPat(p[2], d + 1));
    } else if (h === "lit") {
      need(p.length === 2, "a bad literal pattern");
    } else throw new CoreError("unknown pattern " + JSON.stringify(h));
    need(names.length === new Set(names).size, "a name bound twice in one pattern");
    return names;
  }

  function patNames(p) { return valPat(p, 0); }

  function freeVars(e, bound) {
    const out = new Set();
    fv(e, new Set(bound || []), out);
    return out;
  }

  function union(a, names) { const s = new Set(a); for (const n of names) s.add(n); return s; }

  function fv(e, bound, out) {
    if (typeof e === "string") { if (!bound.has(e)) out.add(e); return; }
    if (!Array.isArray(e) || !e.length) return;
    const h = e[0];
    switch (h) {
      case "lit": case "context": return;
      case "record": for (const f of e.slice(1)) fv(f[1], bound, out); return;
      case "tag": if (e.length === 3) fv(e[2], bound, out); return;
      case "fn": {
        let inner = new Set(bound);
        for (const p of e[1]) {
          if (p[2] !== null) fv(p[2], inner, out);
          inner = union(inner, patNames(p[0]));
        }
        fv(e[3], inner, out);
        return;
      }
      case "method":
        fv(e[1], bound, out);
        for (const x of e.slice(3)) fv(x, bound, out);
        return;
      case ".": case "?.": fv(e[1], bound, out); return;
      case "let":
        fv(e[3], bound, out);
        fv(e[4], union(bound, patNames(e[1])), out);
        return;
      case "match":
        fv(e[1], bound, out);
        for (const [p, body] of e.slice(2)) fv(body, union(bound, patNames(p)), out);
        return;
      case "is": fv(e[1], bound, out); return;
      case "do":
        if (e[1] !== null) fv(e[1], bound, out);
        fvStmts(e[2], bound, out);
        return;
    }
    for (const x of e.slice(1)) fv(x, bound, out);
  }

  function fvStmts(s, bound, out) {
    const h = s[0];
    if (h === "pure" || h === "cont") fv(s[1], bound, out);
    else if (h === "seq") { fv(s[1], bound, out); fvStmts(s[2], bound, out); }
    else { fv(s[3], bound, out); fvStmts(s[4], union(bound, patNames(s[1])), out); }
  }

  // ------------------------------------------------------------------------------------------- budget, host

  function monotonic() {
    if (typeof performance !== "undefined" && performance.now) return performance.now() / 1000;
    return Date.now() / 1000;
  }

  class Budget {
    constructor(opts = {}) {
      this.fuel = opts.fuel !== undefined ? opts.fuel : DEFAULT_FUEL;
      this.startFuel = this.fuel;
      this.effects = opts.effects !== undefined ? opts.effects : 1000;
      this.deadline = opts.deadline !== undefined ? opts.deadline : null;   // an absolute clock() value
      this.maxSize = opts.maxSize !== undefined ? opts.maxSize : MAX_SIZE;
      this.clock = opts.clock || monotonic;
      this._tick = 0;
    }
    get used() { return this.startFuel - this.fuel; }
    charge(n) {
      this.fuel -= n;
      if (this.fuel < 0) throw new Fault("fuel", "out of fuel");
      this._tick += n;
      if (this.deadline !== null && this._tick >= 4096) {
        this._tick = 0;
        this.checkDeadline();
      }
    }
    checkDeadline() {
      if (this.deadline !== null && this.clock() > this.deadline) throw new Fault("deadline", "past the deadline");
    }
    effect() {
      this.effects -= 1;
      if (this.effects < 0) throw new Fault("effects", "too many effects");
      this.checkDeadline();
    }
  }

  function isTypeName(s) { return ["Any", "Null", "Bool", "Num", "Int", "Str", "Stream"].includes(s); }

  class Host {
    /* commands: {name: {input: T, output: T, ...}} (types as text or cores); constants: {name: JSON};
       domain: {types: {name: {implements: [iface...]}}} */
    constructor(commands, constants, domain) {
      this.commands = new Map();
      for (const name of Object.keys(commands || {})) {
        const s = Object.assign(obj(), commands[name] || {});
        for (const k of ["input", "output"]) {
          if (typeof s[k] === "string" && !isTypeName(s[k])) s[k] = parseType(s[k]);
          if (!hasOwn(s, k) || s[k] === undefined) s[k] = "Any";
        }
        this.commands.set(name, s);
      }
      this.constants = new Map();
      for (const k of Object.keys(constants || {})) {
        const v = constants[k];
        this.constants.set(k, isTwigObject(v) ? v : decodeJson(v));
      }
      this.domain = domain || { types: {} };
      this.prefixes = new Set();
      for (const name of this.commands.keys()) {
        const parts = name.split(".");
        for (let i = 1; i < parts.length; i++) this.prefixes.add(parts.slice(0, i).join("."));
      }
    }
    implements(type, iface) {
      const types = hasOwn(this.domain, "types") ? this.domain.types : {};
      const t = hasOwn(types, type) ? types[type] : null;
      return !!t && hasOwn(t, "implements") && t.implements.includes(iface);
    }
    invoke(caller, cmd, args) { throw new Fault("denied", "this host executes nothing (" + cmd + ")"); }
  }

  function envGet(env, name) {
    let n = 0;
    while (env !== null) {
      if (env.n === name) return [true, env.v, n];
      env = env.p;
      n++;
    }
    return [false, null, n];
  }

  function jsonSize(j) {
    if (Array.isArray(j)) { let s = 1; for (const x of j) s += jsonSize(x); return s; }
    if (j !== null && typeof j === "object") {
      let s = 1;
      for (const k of Object.keys(j)) s += cpLen(k) + jsonSize(j[k]);
      return s;
    }
    return 1 + (typeof j === "string" ? cpLen(j) : 0);
  }

  function planSize(cx, node) {
    const h = node[0];
    if (h === "pure") return 1 + cx.size(node[1]);
    if (h === "invoke") return 1 + cpLen(node[1]) + cx.size(node[2]);
    if (h === "map" || h === "bind") return 1 + cx.size(node[1]) + cx.size(node[2]);
    if (h === "all") { let s = 1; for (const p of node[1]) s += cx.size(p); return s; }
    if (h === "attempt") return 1 + cx.size(node[1]);
    return 1 + cx.jsonCached(node[1]) + cx.size(node[2]);
  }

  class Ctx {
    constructor(host, budget) {
      this.host = host || new Host();
      this.budget = budget || new Budget();
      this.depth = 0;
      this.conf = new Conformer(this);
      this._sizes = new Map();
      this._lits = new Map();
      this._json = new Map();
      this._free = new Map();
    }
    jsonCached(j) {
      if (j === null || typeof j !== "object") return jsonSize(j);
      const hit = this._json.get(j);
      if (hit !== undefined) return hit;
      const n = jsonSize(j);
      this.charge(Math.floor(n / 16));
      this._json.set(j, n);
      return n;
    }
    freeOf(c) {
      const hit = this._free.get(c.body);
      if (hit !== undefined && (c.body !== null && typeof c.body === "object")) return hit;
      const fvs = sortedKeys(freeVars(["fn", c.params, c.ret, c.body]));
      this.charge(Math.floor(this.jsonCached(c.body) / 16));
      if (c.body !== null && typeof c.body === "object") this._free.set(c.body, fvs);
      return fvs;
    }
    charge(n = 1) { if (n) this.budget.charge(n); }
    conform(t, v, where) {
      if (t === null || t === undefined || t === "Any") return v;
      return this.conf.conform(t, v, where);
    }
    size(v) {
      if (typeof v === "string") return 1 + cpLen(v);
      if (!(Array.isArray(v) || v instanceof Map || v instanceof Tagged || v instanceof Closure || v instanceof Partial ||
        v instanceof Contracted || v instanceof Plan || v instanceof Ref)) return 1;
      let s = this._sizes.get(v);
      if (s !== undefined) return s;
      if (Array.isArray(v)) { s = 1; for (const x of v) s += this.size(x); }
      else if (v instanceof Map) { s = 1; for (const [k, x] of v) s += cpLen(k) + this.size(x); }
      else if (v instanceof Tagged) s = 1 + cpLen(v.tag) + (v.hasValue ? this.size(v.value) : 0);
      else if (v instanceof Closure) {
        s = 1 + this.jsonCached(v.body);
        for (const p of v.params) s += this.jsonCached(p);
        for (const name of this.freeOf(v)) {
          const [found, val, walked] = envGet(v.env, name);
          this.charge(Math.floor(walked / ENV_CHUNK));
          if (found) s += cpLen(name) + this.size(val);
        }
      } else if (v instanceof Partial) {
        s = 1 + this.size(v.fn);
        for (const [k, x] of v.bound) s += cpLen(k) + this.size(x);
      } else if (v instanceof Contracted) s = 1 + this.jsonCached(v.type) + this.size(v.fn);
      else if (v instanceof Ref) s = 1 + cpLen(v.type) + this.size(v.ref);
      else s = 1 + planSize(this, v.node);
      if (s > this.budget.maxSize) throw new Fault("limit", "value too large");
      this._sizes.set(v, s);
      return s;
    }
    built(v) {
      if (this.size(v) > this.budget.maxSize) throw new Fault("limit", "value too large");
      return v;
    }
  }

  // --------------------------------------------------------------------------------------- name resolution

  function lookup(cx, env, name) {
    let n = 0;
    let e = env;
    while (e !== null) {
      if (e.n === name) { cx.charge(Math.floor(n / ENV_CHUNK)); return e.v; }
      e = e.p;
      n++;
    }
    cx.charge(Math.floor(n / ENV_CHUNK));
    return hostName(cx, name);
  }

  function hostName(cx, name) {
    const h = cx.host;
    if (h.constants.has(name)) return h.constants.get(name);
    if (h.commands.has(name)) return new Command(name, h.commands.get(name));
    if (h.prefixes.has(name)) return new Namespace(name);
    return builtinValue(name);
  }

  function builtinValue(name) {
    if (name === "none") return NONE;
    if (CONTEXTS.includes(name)) return new Context(name);
    if (hasOwn(SIGS, name)) return new Builtin(name);
    throw new Fault("unbound", "unknown name " + quote(name));
  }

  const CONTEXT_OPS = ["pure", "map", "flat_map", "product", "apply", "sequence", "traverse"];

  function member(cx, recv, name) {
    if (recv instanceof Namespace) {
      const full = recv.prefix + "." + name;
      const h = cx.host;
      if (h.commands.has(full)) return new Command(full, h.commands.get(full));
      if (h.prefixes.has(full)) return new Namespace(full);
      throw new Fault("no_field", "no command " + quote(full));
    }
    if (recv instanceof Context) {
      if (!CONTEXT_OPS.includes(name)) throw new Fault("no_field", recv.name + " has no operation " + quote(name));
      return new Partial(new Builtin(name), new Map([["ctx", recv]]));
    }
    throw new Fault("internal", "member of a non-namespace");
  }

  // -------------------------------------------------------------------------------------------- evaluation

  function ev(cx, e, env) {
    cx.depth += 1;
    if (cx.depth > MAX_EVAL_DEPTH) {
      cx.depth -= 1;
      throw new Fault("depth", "evaluation nested too deeply");
    }
    try {
      cx.charge(1);
      if (typeof e === "string") return lookup(cx, env, e);
      if (e === null || typeof e === "boolean") return e;
      if (typeof e === "number") return norm(e);
      const f = FORMS[e[0]];
      return f(cx, e, env);
    } finally {
      cx.depth -= 1;
    }
  }

  function fLit(cx, e, env) {
    let v;
    if (cx._lits.has(e)) v = cx._lits.get(e);
    else { v = decodeJson(e[1]); cx._lits.set(e, v); }
    cx.charge(Math.floor(cx.size(v) / 64));
    return v;
  }

  function fList(cx, e, env) {
    const out = [];
    for (let i = 1; i < e.length; i++) out.push(ev(cx, e[i], env));
    cx.charge(out.length);
    return cx.built(out);
  }

  function fRecord(cx, e, env) {
    const out = new Map();
    for (let i = 1; i < e.length; i++) out.set(wellFormed(e[i][0]), ev(cx, e[i][1], env));
    cx.charge(out.size);
    return cx.built(out);
  }

  function fTag(cx, e, env) {
    if (e.length === 2) return new Tagged(e[1]);
    return cx.built(new Tagged(e[1], ev(cx, e[2], env)));
  }

  function fFn(cx, e, env) { return cx.built(new Closure(e[1], e[2], e[3], env)); }

  function fCall(cx, e, env) {
    const f = ev(cx, e[1], env);
    const args = [];
    for (let i = 2; i < e.length; i++) args.push(ev(cx, e[i], env));
    return call(cx, f, args);
  }

  function fMethod(cx, e, env) {
    const recv = ev(cx, e[1], env);
    const name = e[2];
    const args = [];
    for (let i = 3; i < e.length; i++) args.push(ev(cx, e[i], env));
    if (recv instanceof Namespace || recv instanceof Context) return call(cx, member(cx, recv, name), args);
    if (!hasOwn(SIGS, name))
      throw new Fault("type", describe(recv) + " has no method " + quote(name) + " (a function in a field: (r.f)(x))");
    return call(cx, new Builtin(name), [recv].concat(args));
  }

  function fPartial(cx, e, env) {
    const f = ev(cx, e[1], env);
    const r = ev(cx, e[2], env);
    return partial(cx, f, r);
  }

  function fField(cx, e, env) { return field(cx, ev(cx, e[1], env), e[2]); }

  const MISSING = Symbol("missing");

  function field(cx, v, f, soft = false) {
    if (isRecord(v) && typeof f === "string") {
      if (v.has(f)) return v.get(f);
      if (soft) return MISSING;
      throw new Fault("no_field", "no field " + quote(f) + (v.size ? " (has " + sortedKeys(v.keys()).slice(0, 10).join(", ") + ")" : ""));
    }
    if (Array.isArray(v) && isInt(f)) {
      if (f < v.length) return v[f];
      if (soft) return MISSING;
      throw new Fault("index", "no element " + f + " (length " + v.length + ")");
    }
    if ((v instanceof Namespace || v instanceof Context) && typeof f === "string") return member(cx, v, f);
    if (v instanceof Ref && (f === "type" || f === "ref")) return f === "type" ? v.type : v.ref;
    if (v instanceof Tagged) throw new Fault("type", "." + f + " on " + describe(v) + ": use match, ?. or ??");
    throw new Fault("type", "." + f + " on " + describe(v));
  }

  function index(cx, v, i, soft = false) {
    if (Array.isArray(v)) {
      if (!isInt(i)) throw new Fault("type", "a list index is an integer, got " + describe(i));
      if (0 <= i && i < v.length) return v[i];
      if (soft) return MISSING;
      throw new Fault("index", "index " + i + " out of range (length " + v.length + ")");
    }
    if (isRecord(v)) {
      if (typeof i !== "string") throw new Fault("type", "a record key is a string, got " + describe(i));
      cx.charge(Math.floor(cpLen(i) / 64));
      return field(cx, v, i, soft);
    }
    if (typeof v === "string") {
      if (!isInt(i)) throw new Fault("type", "a string index is an integer, got " + describe(i));
      const n = cpLen(v);
      if (0 <= i && i < n) return cpAt(v, i);
      if (soft) return MISSING;
      throw new Fault("index", "index " + i + " out of range (length " + n + ")");
    }
    throw new Fault("type", "[...] on " + describe(v));
  }

  function fIndex(cx, e, env) {
    const v = ev(cx, e[1], env);
    const i = ev(cx, e[2], env);
    return index(cx, v, i);
  }

  function fOptchain(cx, e, env) { return optField(cx, ev(cx, e[1], env), e[2]); }

  function optField(cx, v, f) {
    const c = v instanceof Tagged ? contextOf(v) : null;
    if (c === null) return getOpt(cx, v, f);
    if (v.tag === "none" || v.tag === "unknown" || v.tag === "err") return v;
    if (v.tag === "some") return getOpt(cx, v.value, f);
    return cx.built(new Tagged(v.tag, getOpt(cx, v.value, f)));
  }

  function getOpt(cx, v, f) {
    if (v === null) return NONE;
    const r = field(cx, v, f, true);
    return r === MISSING ? NONE : cx.built(new Tagged("some", r));
  }

  function fDefault(cx, e, env) {
    const v = ev(cx, e[1], env);
    if (v === null) return ev(cx, e[2], env);
    if (v instanceof Tagged && contextOf(v) !== null) {
      if (v.tag === "none" || v.tag === "unknown" || v.tag === "err") return ev(cx, e[2], env);
      return v.value;
    }
    return v;
  }

  function asBool(v, what) {
    if (typeof v !== "boolean") throw new Fault("type", what + " needs a Bool, got " + describe(v));
    return v;
  }

  function fAnd(cx, e, env) { return asBool(ev(cx, e[1], env), "&&") && asBool(ev(cx, e[2], env), "&&"); }
  function fOr(cx, e, env) { return asBool(ev(cx, e[1], env), "||") || asBool(ev(cx, e[2], env), "||"); }
  function fNot(cx, e, env) { return !asBool(ev(cx, e[1], env), "!"); }

  function fNeg(cx, e, env) {
    const v = ev(cx, e[1], env);
    if (!isNum(v)) throw new Fault("type", "-: expected a number, got " + describe(v));
    return v !== 0 ? norm(-v) : 0;
  }

  function fIf(cx, e, env) { return ev(cx, asBool(ev(cx, e[1], env), "?:") ? e[2] : e[3], env); }

  function arith(cx, op, a, b) {
    if (op === "+") {
      if (typeof a === "string" && typeof b === "string") {
        cx.charge(Math.floor((cpLen(a) + cpLen(b)) / 64) + 1);
        return cx.built(a + b);
      }
      if (Array.isArray(a) && Array.isArray(b)) {
        cx.charge(a.length + b.length);
        return cx.built(a.concat(b));
      }
    }
    if (!(isNum(a) && isNum(b))) {
      if (op === "+") throw new Fault("type", "+: expected two numbers, strings or lists, got " + describe(a) + " and " + describe(b));
      throw new Fault("type", op + ": expected two numbers, got " + describe(a) + " and " + describe(b));
    }
    if ((op === "/" || op === "%") && b === 0) throw new Fault("div_zero", "division by zero");
    let r;
    switch (op) {
      case "+": r = a + b; break;
      case "-": r = a - b; break;
      case "*": r = a * b; break;
      case "/": r = a / b; break;
      default: r = a % b;      // truncates toward zero, like Python's int rule and math.fmod
    }
    if (!(r >= -SAFE && r <= SAFE)) throw new Fault("overflow", "number overflow");
    return norm(r);
  }

  function compare(cx, op, a, b) {
    if (!((isNum(a) && isNum(b)) || (typeof a === "string" && typeof b === "string")))
      throw new Fault("type", op + ": expected two numbers or two strings, got " + describe(a) + " and " + describe(b));
    let c;
    if (typeof a === "string") {
      cx.charge(Math.floor(Math.min(cpLen(a), cpLen(b)) / 64));
      c = cmpStr(a, b);
    } else c = a < b ? -1 : a > b ? 1 : 0;
    switch (op) {
      case "<": return c < 0;
      case "<=": return c <= 0;
      case ">": return c > 0;
      default: return c >= 0;
    }
  }

  function fBinop(cx, e, env) {
    const op = e[0];
    const a = ev(cx, e[1], env);
    const b = ev(cx, e[2], env);
    if (op === "==" || op === "!=") {
      const r = equal(a, b, n => cx.charge(n));
      return op === "==" ? r : !r;
    }
    if (op === "<" || op === "<=" || op === ">" || op === ">=") return compare(cx, op, a, b);
    return arith(cx, op, a, b);
  }

  function fLet(cx, e, env) {
    let v = ev(cx, e[3], env);
    v = cx.conform(e[2], v, "let " + patternLabel(e[1]));
    const env2 = bind(cx, e[1], v, env);
    if (env2 === NO_MATCH) throw new Fault("no_match", "let: the value doesn't match the pattern (" + describe(v) + ")");
    return ev(cx, e[4], env2);
  }

  function fMatch(cx, e, env) {
    const v = ev(cx, e[1], env);
    for (let i = 2; i < e.length; i++) {
      const env2 = bind(cx, e[i][0], v, env);
      if (env2 !== NO_MATCH) return ev(cx, e[i][1], env2);
    }
    throw new Fault("no_match", "no arm matches " + describe(v));
  }

  function fIs(cx, e, env) {
    const v = ev(cx, e[1], env);
    return v instanceof Tagged && v.tag === e[2];
  }

  function fStrict(cx, e, env) { return ev(cx, e[1], env); }
  function fContext(cx, e, env) { return new Context(e[1]); }

  function fDo(cx, e, env) {
    let ctx = null;
    if (e[1] !== null) {
      const c = ev(cx, e[1], env);
      if (!(c instanceof Context)) throw new Fault("type", "do expects a context (Option, Result, Known, List, Plan), got " + describe(c));
      ctx = c.name;
    }
    return runStmts(cx, ctx, e[2], env);
  }

  function runStmts(cx, ctx, s, env) {
    for (;;) {
      cx.charge(1);
      const h = s[0];
      if (h === "let") {
        const v = cx.conform(s[2], ev(cx, s[3], env), "let " + patternLabel(s[1]));
        const env2 = bind(cx, s[1], v, env);
        if (env2 === NO_MATCH) throw new Fault("no_match", "let: the value doesn't match the pattern (" + describe(v) + ")");
        env = env2;
        s = s[4];
        continue;
      }
      if (h === "pure") {
        const v = ev(cx, s[1], env);
        if (ctx === null) throw new Fault("context", "this do block's context is unknown: name it (do Option { ... })");
        return pure(cx, ctx, v);
      }
      const m = ev(cx, h === "cont" || h === "seq" ? s[1] : s[3], env);
      const c = contextOf(m);
      if (c === null) {
        const what = h === "cont" ? "the final <- expression" : "a statement in a do block";
        throw new Fault("context", what + " must be a computation (Option, Result, Known, List, Plan), got " +
          describe(m) + (h !== "cont" ? "; use let" : ""));
      }
      if (ctx === null) ctx = c;
      else if (c !== ctx) throw new Fault("context", "a " + c + " in a do block over " + ctx + " (convert it explicitly)");
      if (h === "cont") return m;
      let pat, ty, rest;
      if (h === "seq") { pat = "_"; ty = null; rest = s[2]; } else { pat = s[1]; ty = s[2]; rest = s[4]; }
      const k = new Closure([[pat, ty, null]], null, ["do", ["context", ctx], rest], env);
      return flatMap(cx, m, k, ctx);
    }
  }

  const FORMS = {
    lit: fLit, list: fList, record: fRecord, tag: fTag, fn: fFn, call: fCall, method: fMethod, partial: fPartial,
    ".": fField, index: fIndex, "?.": fOptchain, "??": fDefault, and: fAnd, or: fOr, not: fNot, neg: fNeg, if: fIf,
    let: fLet, match: fMatch, is: fIs, do: fDo, strict: fStrict, context: fContext,
  };
  for (const op of BINOPS) FORMS[op] = fBinop;

  // ------------------------------------------------------------------------------------------------ patterns

  function patternLabel(p) { return typeof p === "string" ? p : "pattern"; }

  const NO_MATCH = Symbol("no_match");

  function bind(cx, p, v, env) {
    if (typeof p === "string") return p === "_" ? env : { n: p, v: v, p: env };
    const h = p[0];
    if (h === "tuple") {
      if (!Array.isArray(v) || v.length !== p.length - 1) return NO_MATCH;
      for (let i = 1; i < p.length; i++) {
        env = bind(cx, p[i], v[i - 1], env);
        if (env === NO_MATCH) return NO_MATCH;
      }
      return env;
    }
    if (h === "fields") {
      if (!isRecord(v)) return NO_MATCH;
      for (let i = 1; i < p.length; i++) {
        const [k, q] = p[i];
        if (!v.has(k)) return NO_MATCH;
        env = bind(cx, q, v.get(k), env);
        if (env === NO_MATCH) return NO_MATCH;
      }
      return env;
    }
    if (h === "tag") {
      if (!(v instanceof Tagged) || v.tag !== p[1]) return NO_MATCH;
      if (p.length === 3) {
        if (!v.hasValue) return NO_MATCH;
        return bind(cx, p[2], v.value, env);
      }
      return env;
    }
    if (h === "lit") {
      const lit = decodeJson(p[1]);
      if (kind(lit) !== kind(v)) return NO_MATCH;
      return equal(lit, v, n => cx.charge(n)) ? env : NO_MATCH;
    }
    throw new Fault("bad_core", "unknown pattern " + h);
  }

  // ---------------------------------------------------------------------------------------- calling functions

  function call(cx, f, pos, named) {
    named = named || new Map();
    cx.charge(1);
    if (f instanceof Closure) return callClosure(cx, f, pos, named);
    if (f instanceof Builtin) return callBuiltin(cx, f.name, pos, named);
    if (f instanceof Command) return callCommand(cx, f, pos, named);
    if (f instanceof Partial) {
      const m = new Map(f.bound);
      for (const [k, v] of named) m.set(k, v);
      return call(cx, f.fn, pos, m);
    }
    if (f instanceof Contracted) return callContracted(cx, f, pos, named);
    throw new Fault("type", "can't call " + describe(f));
  }

  function callClosure(cx, f, pos, named) {
    const params = f.params;
    if (pos.length > params.length - named.size)
      throw new Fault("arity", "too many arguments: " + pos.length + " given, the function takes " +
        (params.length - named.size) + (named.size ? " more" : ""));
    let env = f.env;
    cx.charge(Math.floor(params.length / 4));
    let next = 0;
    for (let i = 0; i < params.length; i++) {
      const [pat, ty, dflt] = params[i];
      const name = typeof pat === "string" && pat !== "_" ? pat : null;
      let v;
      if (name !== null && named.has(name)) v = named.get(name);
      else if (next < pos.length) v = pos[next++];
      else {
        if (dflt === null) throw new Fault("arity", "missing argument " + (name || i + 1));
        v = ev(cx, dflt, env);
      }
      v = cx.conform(ty, v, "parameter " + (name || i + 1));
      const env2 = pat === "_" ? { n: "_", v: v, p: env } : bind(cx, pat, v, env);
      if (env2 === NO_MATCH) throw new Fault("no_match", "argument " + (i + 1) + " doesn't match its pattern (" + describe(v) + ")");
      env = env2;
    }
    const r = ev(cx, f.body, env);
    return cx.conform(f.ret, r, "the function's result");
  }

  function callCommand(cx, f, pos, named) {
    if (pos.length > 1) throw new Fault("arity", f.name + " takes one record of arguments");
    let args = new Map(named);
    if (pos.length) {
      if (!isRecord(pos[0])) throw new Fault("type", f.name + " takes a record of arguments, got " + describe(pos[0]));
      for (const [k, v] of pos[0]) {
        if (args.has(k)) throw new Fault("rebind", f.name + ": " + k + " is already bound");
        args.set(k, v);
      }
    }
    args = cx.conform(sigGet(f.sig, "input"), args, f.name + " input");
    cx.charge(args.size);
    return cx.built(new Plan(["invoke", f.name, args]));
  }

  function sigGet(sig, k) { return hasOwn(sig, k) ? sig[k] : "Any"; }

  function commandLike(f) {
    while (f instanceof Partial || f instanceof Contracted) f = f.fn;
    return f instanceof Command;
  }

  function contractFits(f, t) {
    const ptypes = t[1];
    if (commandLike(f)) {
      if (ptypes.length !== 1) return "a command takes one record, the contract says " + ptypes.length + " parameters";
      const rp = recordProps(ptypes[0]);
      if (rp !== null && !acceptsAnyName(f)) {
        const names = new Set(paramsOf(f).map(p => p.name));
        const extra = Object.keys(rp[0]).filter(k => !names.has(k));
        if (extra.length) return "the function doesn't take " + extra[0] + " (already bound, or not a parameter)";
      }
      return null;
    }
    const ps = paramsOf(f);
    const required = ps.filter(p => p.required).length;
    if (ptypes.length > ps.length || ptypes.length < required)
      return "the function takes " + required + (ps.length !== required ? " to " + ps.length : "") +
        " arguments, the contract says " + ptypes.length;
    return null;
  }

  function callContracted(cx, f, pos, named) {
    const ptypes = f.type[1], rtype = f.type[2];
    let r;
    if (commandLike(f.fn)) {
      if (ptypes.length !== 1 || pos.length > 1) throw new Fault("contract", f.label + ": a command takes one record (caller's fault)");
      let args = new Map(named);
      if (pos.length) {
        if (!isRecord(pos[0])) throw new Fault("contract", f.label + ": expected a record, got " + describe(pos[0]) + " (caller's fault)");
        for (const [k, v] of pos[0]) {
          if (args.has(k)) throw new Fault("rebind", k + " is already bound");
          args.set(k, v);
        }
      }
      args = cx.conform(ptypes[0], args, f.label + ": argument 1 (caller's fault)");
      r = call(cx, f.fn, [args]);
    } else {
      const names = paramsOf(f.fn).map(p => p.name);
      const slots = [], used = new Set();
      let next = 0;
      for (let i = 0; i < ptypes.length; i++) {
        const name = i < names.length ? names[i] : null;
        let v;
        if (name !== null && named.has(name)) { v = named.get(name); used.add(name); }
        else if (next < pos.length) v = pos[next++];
        else throw new Fault("contract", f.label + ": missing argument " + (name || i + 1) + " (caller's fault)");
        slots.push(cx.conform(ptypes[i], v, f.label + ": argument " + (name || i + 1) + " (caller's fault)"));
      }
      if (next < pos.length || [...named.keys()].some(k => !used.has(k)))
        throw new Fault("contract", f.label + ": expected " + ptypes.length + " argument" + (ptypes.length !== 1 ? "s" : "") + " (caller's fault)");
      r = call(cx, f.fn, slots);
    }
    return cx.conform(rtype, r, f.label + ": result (the function's fault)");
  }

  // ------------------------------------------------------------------------------------ partial application

  function paramsOf(f) {
    if (f instanceof Closure) {
      return f.params.map(([pat, ty, dflt]) => ({
        name: typeof pat === "string" && pat !== "_" ? pat : null, type: ty || "Any", required: dflt === null, default: dflt,
      }));
    }
    if (f instanceof Builtin) return SIGS[f.name].map(([n, req]) => ({ name: n, type: "Any", required: req, default: null }));
    if (f instanceof Command) {
      const rp = recordProps(sigGet(f.sig, "input"));
      if (rp === null) return [];
      const [props, optional] = rp;
      return Object.keys(props).map(k => ({ name: k, type: props[k], required: !optional.includes(k), default: null }));
    }
    if (f instanceof Partial) return paramsOf(f.fn).filter(p => !f.bound.has(p.name));
    if (f instanceof Contracted) {
      if (commandLike(f.fn)) {
        const rp = f.type[1].length === 1 ? recordProps(f.type[1][0]) : null;
        const inner = paramsOf(f.fn);
        if (rp === null) return inner;
        const innerNames = new Set(inner.map(p => p.name));
        return inner.map(p => Object.assign({}, p, { type: hasOwn(rp[0], p.name) ? rp[0][p.name] : p.type }))
          .concat(Object.keys(rp[0]).filter(k => !innerNames.has(k))
            .map(k => ({ name: k, type: rp[0][k], required: !rp[1].includes(k), default: null })));
      }
      return paramsOf(f.fn).slice(0, f.type[1].length).map((p, i) => Object.assign({}, p, { type: f.type[1][i] }));
    }
    throw new Fault("type", describe(f) + " is not a function");
  }

  function acceptsAnyName(f) {
    const base = f instanceof Partial ? f.fn : f;
    if (base instanceof Contracted && commandLike(base.fn)) {
      const rp = base.type[1].length === 1 ? recordProps(base.type[1][0]) : null;
      return acceptsAnyName(base.fn) && (rp === null || rp[2]);
    }
    if (base instanceof Command) {
      const rp = recordProps(sigGet(base.sig, "input"));
      return rp === null || rp[2];
    }
    return false;
  }

  function partial(cx, f, r) {
    if (!isFunction(f)) throw new Fault("type", "@ needs a function on its left, got " + describe(f));
    if (!isRecord(r)) throw new Fault("type", "@ needs a record of named arguments on its right, got " + describe(r));
    if (!r.size) return f;
    const base = f instanceof Partial ? f.fn : f;
    const bound = f instanceof Partial ? new Map(f.bound) : new Map();
    const params = new Map();
    for (const p of paramsOf(base)) if (p.name !== null) params.set(p.name, p);
    const open = acceptsAnyName(base);
    for (const k of sortedKeys(r.keys())) {
      cx.charge(1);
      if (bound.has(k)) throw new Fault("rebind", k + " is already bound");
      if (!params.has(k)) {
        if (open) { bound.set(k, r.get(k)); continue; }
        const names = [...params.keys()].filter(n => !bound.has(n));
        throw new Fault("arg", "the function has no parameter " + quote(k) +
          (names.length ? " (it takes " + names.join(", ") + ")" : " (it takes no named parameters)"));
      }
      bound.set(k, cx.conform(params.get(k).type, r.get(k), "binding " + k));
    }
    return cx.built(new Partial(base, bound));
  }

  function returnsOf(f) {
    if (f instanceof Closure) return f.ret || "Any";
    if (f instanceof Command) return ["Plan", sigGet(f.sig, "output")];
    if (f instanceof Partial) return returnsOf(f.fn);
    if (f instanceof Contracted) return f.type[2];
    return "Any";
  }

  function signature(f) {
    const out = paramsOf(f).map(p => new Map([["name", p.name], ["type", typeStr(p.type)], ["required", p.required]]));
    return new Map([["params", out], ["returns", typeStr(returnsOf(f))]]);
  }

  // ------------------------------------------------------------------------------------------------ monads

  const CONTEXT_OF_TAG = { some: "Option", none: "Option", ok: "Result", err: "Result", known: "Known", unknown: "Known" };
  const SUCCESS = { Option: "some", Result: "ok", Known: "known" };

  function contextOf(v) {
    if (Array.isArray(v)) return "List";
    if (v instanceof Tagged) {
      const c = hasOwn(CONTEXT_OF_TAG, v.tag) ? CONTEXT_OF_TAG[v.tag] : null;
      if (c !== null && v.hasValue === (v.tag !== "none")) return c;
      return null;
    }
    if (v instanceof Plan) return "Plan";
    return null;
  }

  function needCtx(v, ctx, what) {
    const c = contextOf(v);
    if (c === null)
      throw new Fault("context", what + ": expected a computation" + (ctx ? " in " + ctx : "") + ", got " + describe(v));
    if (ctx !== null && c !== ctx) throw new Fault("context", what + ": a " + c + " where a " + ctx + " was expected (convert it explicitly)");
    return c;
  }

  function ctxArg(ctx) {
    if (ctx === NOPAY || ctx === null) return null;
    if (!(ctx instanceof Context)) throw new Fault("type", "expected a context (Option, Result, Known, List, Plan), got " + describe(ctx));
    return ctx.name;
  }

  function call1(cx, f, ...args) { return call(cx, f, args); }

  function pure(cx, ctx, v) {
    cx.charge(1);
    if (ctx === "List") return [v];
    if (ctx === "Plan") return cx.built(new Plan(["pure", v]));
    // pure(null, v): Python crashes here (SUCCESS[None], a fatal internal fault); see PORTABILITY.md, P-pure-null
    if (!hasOwn(SUCCESS, ctx)) throw new Fault("type", "expected a context (Option, Result, Known, List, Plan), got Null");
    return cx.built(new Tagged(SUCCESS[ctx], v));
  }

  function fmap(cx, m, f, ctx = null) {
    const c = needCtx(m, ctx, "map");
    if (c === "List") {
      cx.charge(m.length);
      const out = [];
      for (const x of m) out.push(call1(cx, f, x));
      return cx.built(out);
    }
    if (c === "Plan") return cx.built(new Plan(["map", m, f]));
    if (m.tag === SUCCESS[c]) return cx.built(new Tagged(m.tag, call1(cx, f, m.value)));
    return m;
  }

  function flatMap(cx, m, k, ctx = null) {
    const c = needCtx(m, ctx, "flat_map");
    if (c === "List") {
      const out = [];
      for (const x of m) {
        const r = call1(cx, k, x);
        needCtx(r, "List", "flat_map's function result");
        cx.charge(r.length + 1);
        for (const y of r) out.push(y);
      }
      return cx.built(out);
    }
    if (c === "Plan") return cx.built(new Plan(["bind", m, k]));
    if (m.tag === SUCCESS[c]) {
      const r = call1(cx, k, m.value);
      needCtx(r, c, "flat_map's function result");
      return r;
    }
    return m;
  }

  function product(cx, a, b, ctx = null) {
    const c = needCtx(a, ctx, "product");
    needCtx(b, c, "product");
    if (c === "List") {
      cx.charge(a.length * b.length + 1);
      const out = [];
      for (const x of a) for (const y of b) out.push([x, y]);
      return cx.built(out);
    }
    if (c === "Plan") return cx.built(new Plan(["all", [a, b]]));
    const s = SUCCESS[c];
    if (a.tag !== s) return a;
    if (b.tag !== s) return b;
    return cx.built(new Tagged(s, [a.value, b.value]));
  }

  // apply(mf, mx) = map(product(mf, mx), ([f, x]) => f(x)): the mapper is Twig code, so a Plan stays serializable
  const APPLY_PAIR = new Closure([[["tuple", "f", "x"], null, null]], null, ["call", "f", "x"], null);

  function apply(cx, mf, mx, ctx = null) { return fmap(cx, product(cx, mf, mx, ctx), APPLY_PAIR); }

  function sequence(cx, ms, ctx = null) {
    if (!Array.isArray(ms)) throw new Fault("type", "sequence: expected a list of computations, got " + describe(ms));
    if (!ms.length) {
      if (ctx === null) throw new Fault("context", "can't tell the context of an empty list: pass one, e.g. sequence(xs, Option)");
      return pure(cx, ctx, []);
    }
    const c = needCtx(ms[0], ctx, "sequence");
    for (const m of ms.slice(1)) needCtx(m, c, "sequence");
    cx.charge(ms.length);
    if (c === "Plan") return cx.built(new Plan(["all", ms.slice()]));
    if (c === "List") {
      let rows = [[]];
      for (const m of ms) {
        cx.charge(rows.length * m.length);
        const next = [];
        for (const r of rows) for (const x of m) next.push(r.concat([x]));
        rows = next;
        cx.built(rows);
      }
      return rows;
    }
    const s = SUCCESS[c];
    for (const m of ms) if (m.tag !== s) return m;
    return cx.built(new Tagged(s, ms.map(m => m.value)));
  }

  function traverse(cx, xs, f, ctx = null) {
    if (!Array.isArray(xs)) throw new Fault("type", "traverse: expected a list, got " + describe(xs));
    if (!xs.length && ctx === null)
      throw new Fault("context", "can't tell the context of an empty list: pass one, e.g. traverse(xs, f, Option)");
    cx.charge(xs.length);
    const ms = [];
    for (const x of xs) ms.push(call1(cx, f, x));
    return sequence(cx, ms, ctx);
  }

  // ------------------------------------------------------------------------------------------------ built-ins

  const R = true, O = false;
  const SIGS = {
    some: [["value", R]], ok: [["value", R]], err: [["error", R]], known: [["value", R]],
    unknown: [["reason", R]], ref: [["type", R], ["ref", R]],
    map: [["m", R], ["f", R], ["ctx", O]], flat_map: [["m", R], ["f", R], ["ctx", O]],
    product: [["a", R], ["b", R], ["ctx", O]], apply: [["mf", R], ["mx", R], ["ctx", O]],
    pure: [["ctx", R], ["value", R]], sequence: [["ms", R], ["ctx", O]],
    traverse: [["xs", R], ["f", R], ["ctx", O]],
    attempt: [["action", R]], effects: [["plan", R]], describe: [["plan", R]],
    context_of: [["value", R]], to_result: [["value", R], ["error", R]], to_option: [["value", R]],
    filter: [["xs", R], ["f", R]], reduce: [["xs", R], ["init", R], ["f", R]], sort_by: [["xs", R], ["f", R]],
    sort: [["xs", R]], reverse: [["xs", R]], take: [["xs", R], ["n", R]], drop: [["xs", R], ["n", R]],
    zip: [["a", R], ["b", R]], any: [["xs", R], ["f", R]], all: [["xs", R], ["f", R]],
    count: [["xs", R], ["f", O]], sum: [["xs", R]], min: [["xs", R]], max: [["xs", R]],
    group_by: [["xs", R], ["f", R]], unique: [["xs", R]], range: [["a", R], ["b", O]], len: [["v", R]],
    find: [["xs", R], ["f", R]], first: [["xs", R]], last: [["xs", R]], concat: [["xss", R]],
    keys: [["r", R]], values: [["r", R]], entries: [["r", R]], merge: [["a", R], ["b", R]],
    pick: [["r", R], ["keys", R]], omit: [["r", R], ["keys", R]], has: [["r", R], ["key", R]],
    get: [["v", R], ["key", R]],
    lower: [["s", R]], upper: [["s", R]], trim: [["s", R]], split: [["s", R], ["sep", R]],
    join: [["xs", R], ["sep", R]], contains: [["v", R], ["x", R]], starts_with: [["s", R], ["prefix", R]],
    ends_with: [["s", R], ["suffix", R]], replace: [["s", R], ["old", R], ["new", R]], str: [["v", R]],
    round: [["x", R]], floor: [["x", R]], ceil: [["x", R]], abs: [["x", R]],
    clamp: [["x", R], ["lo", R], ["hi", R]],
    sig: [["f", R]], id: [["x", R]], compose: [["f", R], ["g", R]], encode: [["v", R]],
  };

  function callBuiltin(cx, name, pos, named) {
    const params = SIGS[name];
    if (pos.length > params.length - named.size) throw new Fault("arity", name + ": too many arguments");
    const args = [];
    let next = 0;
    for (const [pname, required] of params) {
      if (named.has(pname)) { args.push(named.get(pname)); continue; }
      const v = next < pos.length ? pos[next++] : NOPAY;
      if (v === NOPAY && required) throw new Fault("arity", name + ": missing argument " + pname);
      args.push(v);
    }
    return IMPL[name](cx, ...args);
  }

  function _list(name, v) { if (!Array.isArray(v)) throw new Fault("type", name + ": expected a List, got " + describe(v)); return v; }
  function _str(name, v) { if (typeof v !== "string") throw new Fault("type", name + ": expected a Str, got " + describe(v)); return v; }
  function _rec(name, v) { if (!isRecord(v)) throw new Fault("type", name + ": expected a Record, got " + describe(v)); return v; }
  function _num(name, v) { if (!isNum(v)) throw new Fault("type", name + ": expected a Num, got " + describe(v)); return v; }
  function _int(name, v) { if (!isInt(v) || v < 0) throw new Fault("type", name + ": expected a non-negative Int, got " + describe(v)); return v; }
  function _fn(name, v) { if (!isFunction(v)) throw new Fault("type", name + ": expected a function, got " + describe(v)); return v; }
  function _pred(name, r) { if (typeof r !== "boolean") throw new Fault("type", name + ": the function must give a Bool, got " + describe(r)); return r; }

  function ceilLog2(n) { return (n - 1).toString(2).length; }     // n > 1

  function sortKeys(cx, name, keys) {
    if (keys.length && !(keys.every(isNum) || keys.every(k => typeof k === "string")))
      throw new Fault("type", name + ": keys must be all numbers or all strings");
    const n = keys.length;
    cx.charge(n > 1 ? n + n * Math.max(1, ceilLog2(n)) : n);
  }

  function cmpKey(a, b) {
    if (typeof a === "string") return cmpStr(a, b);
    return a < b ? -1 : a > b ? 1 : 0;
  }

  function opt(v) { return v === NOPAY ? NONE : new Tagged("some", v); }

  const IMPL = {};
  for (const t of ["some", "ok", "err", "known", "unknown"]) IMPL[t] = (cx, v) => cx.built(new Tagged(t, v));
  IMPL.ref = (cx, t, r) => cx.built(new Ref(_str("ref", t), r));
  IMPL.map = (cx, m, f, ctx) => { _fn("map", f); return fmap(cx, m, f, ctxArg(ctx)); };
  IMPL.flat_map = (cx, m, f, ctx) => { _fn("flat_map", f); return flatMap(cx, m, f, ctxArg(ctx)); };
  IMPL.product = (cx, a, b, ctx) => product(cx, a, b, ctxArg(ctx));
  IMPL.apply = (cx, mf, mx, ctx) => apply(cx, mf, mx, ctxArg(ctx));
  IMPL.pure = (cx, ctx, v) => pure(cx, ctxArg(ctx), v);
  IMPL.sequence = (cx, ms, ctx) => sequence(cx, ms, ctxArg(ctx));
  IMPL.traverse = (cx, xs, f, ctx) => { _fn("traverse", f); return traverse(cx, xs, f, ctxArg(ctx)); };

  IMPL.attempt = (cx, action) => {
    if (action instanceof Plan) return cx.built(new Plan(["attempt", action]));
    _fn("attempt", action);
    try {
      return new Tagged("ok", call1(cx, action));
    } catch (e) {
      if (!(e instanceof Fault) || e.fatal) throw e;
      return new Tagged("err", e.asRecord());
    }
  };
  IMPL.effects = (cx, plan) => {
    if (!(plan instanceof Plan)) throw new Fault("type", "effects: expected a Plan, got " + describe(plan));
    return effects(cx, plan);
  };
  IMPL.describe = (cx, plan) => {
    if (!(plan instanceof Plan)) throw new Fault("type", "describe: expected a Plan, got " + describe(plan));
    return cx.built(decodeJson(chargedEncode(cx, plan)["$plan"]));
  };
  IMPL.context_of = (cx, v) => { const c = contextOf(v); return c === null ? null : new Context(c); };
  IMPL.to_result = (cx, v, error) => {
    if (contextOf(v) === null) throw new Fault("type", "to_result: expected an Option or a Known, got " + describe(v));
    if (v instanceof Tagged && (v.tag === "some" || v.tag === "known")) return new Tagged("ok", v.value);
    if (v instanceof Tagged && (v.tag === "none" || v.tag === "unknown")) return new Tagged("err", error);
    throw new Fault("type", "to_result: expected an Option or a Known, got " + describe(v));
  };
  IMPL.to_option = (cx, v) => {
    if (contextOf(v) === null) throw new Fault("type", "to_option: expected a Result or a Known, got " + describe(v));
    if (v instanceof Tagged && (v.tag === "ok" || v.tag === "known")) return new Tagged("some", v.value);
    if (v instanceof Tagged && (v.tag === "err" || v.tag === "unknown")) return NONE;
    throw new Fault("type", "to_option: expected a Result or a Known, got " + describe(v));
  };
  IMPL.filter = (cx, xs, f) => {
    _list("filter", xs);
    cx.charge(xs.length);
    const out = [];
    for (const x of xs) if (_pred("filter", call1(cx, f, x))) out.push(x);
    return cx.built(out);
  };
  IMPL.reduce = (cx, xs, init, f) => {
    let acc = init;
    for (const x of _list("reduce", xs)) acc = call1(cx, f, acc, x);
    return acc;
  };
  IMPL.sort_by = (cx, xs, f) => {
    const keys = [];
    for (const x of _list("sort_by", xs)) keys.push(call1(cx, f, x));
    sortKeys(cx, "sort_by", keys);
    const order = keys.map((_, i) => i).sort((i, j) => cmpKey(keys[i], keys[j]));
    return cx.built(order.map(i => xs[i]));
  };
  IMPL.sort = (cx, xs) => {
    sortKeys(cx, "sort", _list("sort", xs));
    return cx.built(xs.slice().sort(cmpKey));
  };
  IMPL.reverse = (cx, xs) => { cx.charge(_list("reverse", xs).length); return xs.slice().reverse(); };
  IMPL.take = (cx, xs, n) => {
    _int("take", n);
    cx.charge(Math.min(n, _list("take", xs).length));
    return xs.slice(0, n);
  };
  IMPL.drop = (cx, xs, n) => {
    const len = _list("drop", xs).length;
    cx.charge(Math.max(0, len - _int("drop", n)));
    return xs.slice(n);
  };
  IMPL.zip = (cx, a, b) => {
    const n = Math.min(_list("zip", a).length, _list("zip", b).length);
    cx.charge(3 * n);
    const out = [];
    for (let i = 0; i < n; i++) out.push([a[i], b[i]]);
    return cx.built(out);
  };
  IMPL.any = (cx, xs, f) => { for (const x of _list("any", xs)) if (_pred("any", call1(cx, f, x))) return true; return false; };
  IMPL.all = (cx, xs, f) => { for (const x of _list("all", xs)) if (!_pred("all", call1(cx, f, x))) return false; return true; };
  IMPL.count = (cx, xs, f) => {
    _list("count", xs);
    if (f === NOPAY) return xs.length;
    let n = 0;
    for (const x of xs) if (_pred("count", call1(cx, f, x))) n++;
    return n;
  };
  IMPL.sum = (cx, xs) => {
    let total = 0;
    for (const x of _list("sum", xs)) total = arith(cx, "+", total, _num("sum", x));
    return total;
  };
  function minmax(cx, name, xs, sign) {
    sortKeys(cx, name, _list(name, xs));
    if (!xs.length) return NONE;
    let best = xs[0];
    for (const x of xs.slice(1)) if (cmpKey(x, best) * sign < 0) best = x;
    return opt(best);
  }
  IMPL.min = (cx, xs) => minmax(cx, "min", xs, 1);
  IMPL.max = (cx, xs) => minmax(cx, "max", xs, -1);
  IMPL.group_by = (cx, xs, f) => {
    const out = new Map();
    for (const x of _list("group_by", xs)) {
      const k = call1(cx, f, x);
      if (typeof k !== "string") throw new Fault("type", "group_by: keys are strings, got " + describe(k));
      if (!out.has(k)) out.set(k, []);
      out.get(k).push(x);
    }
    cx.charge(xs.length);
    return cx.built(out);
  };
  IMPL.unique = (cx, xs) => {
    const out = [];
    const ch = n => cx.charge(n);
    for (const x of _list("unique", xs)) {
      if (!out.some(y => equal(x, y, ch))) out.push(x);
    }
    return cx.built(out);
  };
  IMPL.range = (cx, a, b) => {
    const [lo, hi] = b === NOPAY ? [0, a] : [a, b];
    if (!(isInt(lo) && isInt(hi))) throw new Fault("type", "range: expected integers");
    cx.charge(Math.max(0, hi - lo));
    const out = [];
    for (let i = lo; i < hi; i++) out.push(i);
    return cx.built(out);
  };
  IMPL.len = (cx, v) => {
    if (typeof v === "string") return cpLen(v);
    if (Array.isArray(v)) return v.length;
    if (isRecord(v)) return v.size;
    throw new Fault("type", "len: expected a Str, List or Record, got " + describe(v));
  };
  IMPL.find = (cx, xs, f) => {
    for (const x of _list("find", xs)) if (_pred("find", call1(cx, f, x))) return new Tagged("some", x);
    return NONE;
  };
  IMPL.first = (cx, xs) => _list("first", xs).length ? new Tagged("some", xs[0]) : NONE;
  IMPL.last = (cx, xs) => _list("last", xs).length ? new Tagged("some", xs[xs.length - 1]) : NONE;
  IMPL.concat = (cx, xss) => {
    const out = [];
    for (const xs of _list("concat", xss)) for (const x of _list("concat", xs)) out.push(x);
    cx.charge(out.length);
    return cx.built(out);
  };
  IMPL.keys = (cx, r) => { cx.charge(_rec("keys", r).size); return sortedKeys(r.keys()); };
  IMPL.values = (cx, r) => { cx.charge(_rec("values", r).size); return sortedKeys(r.keys()).map(k => r.get(k)); };
  IMPL.entries = (cx, r) => { cx.charge(3 * _rec("entries", r).size); return cx.built(sortedKeys(r.keys()).map(k => [k, r.get(k)])); };
  IMPL.merge = (cx, a, b) => {
    const out = new Map(_rec("merge", a));
    for (const [k, v] of _rec("merge", b)) out.set(k, v);
    cx.charge(out.size);
    return cx.built(out);
  };
  function names(name, ks) {
    if (!Array.isArray(ks) || !ks.every(k => typeof k === "string")) throw new Fault("type", name + ": expected a list of strings");
    return ks;
  }
  IMPL.pick = (cx, r, ks) => {
    _rec("pick", r);
    const out = new Map();
    for (const k of names("pick", ks)) if (r.has(k)) out.set(k, r.get(k));
    cx.charge(ks.length);
    return out;
  };
  IMPL.omit = (cx, r, ks) => {
    const drop = new Set(names("omit", ks));
    const out = new Map();
    for (const [k, v] of _rec("omit", r)) if (!drop.has(k)) out.set(k, v);
    cx.charge(r.size);
    return out;
  };
  IMPL.has = (cx, r, k) => { _str("has", k); return _rec("has", r).has(k); };
  IMPL.get = (cx, v, k) => { const r = index(cx, v, k, true); return r === MISSING ? NONE : new Tagged("some", r); };
  IMPL.lower = (cx, s) => { cx.charge(Math.floor(cpLen(_str("lower", s)) / 64) + 1); return s.toLowerCase(); };
  IMPL.upper = (cx, s) => { cx.charge(Math.floor(cpLen(_str("upper", s)) / 64) + 1); return s.toUpperCase(); };
  const TRIM = " \t\n\r\x0b\x0c";
  IMPL.trim = (cx, s) => {
    cx.charge(Math.floor(cpLen(_str("trim", s)) / 64) + 1);
    let i = 0, j = s.length;
    while (i < j && TRIM.includes(s[i])) i++;
    while (j > i && TRIM.includes(s[j - 1])) j--;
    return s.slice(i, j);
  };
  IMPL.split = (cx, s, sep) => {
    _str("split", s);
    const out = _str("split", sep) === "" ? cpArray(s) : s.split(sep);
    cx.charge(out.length + Math.floor(cpLen(s) / 64));
    return cx.built(out);
  };
  IMPL.join = (cx, xs, sep) => {
    const parts = _list("join", xs).map(x => _str("join", x));
    const out = parts.join(_str("join", sep));
    cx.charge(xs.length + Math.floor(cpLen(out) / 64));
    return cx.built(out);
  };
  IMPL.contains = (cx, v, x) => {
    if (typeof v === "string") {
      cx.charge(Math.floor(cpLen(v) / 64) + 1);
      return v.includes(_str("contains", x));
    }
    if (Array.isArray(v)) {
      const ch = n => cx.charge(n);
      for (const y of v) if (equal(x, y, ch)) return true;
      return false;
    }
    throw new Fault("type", "contains: expected a Str or a List, got " + describe(v));
  };
  IMPL.starts_with = (cx, s, p) => {
    cx.charge(Math.floor(cpLen(_str("starts_with", p)) / 64) + 1);
    return _str("starts_with", s).startsWith(p);
  };
  IMPL.ends_with = (cx, s, p) => {
    cx.charge(Math.floor(cpLen(_str("ends_with", p)) / 64) + 1);
    return _str("ends_with", s).endsWith(p);
  };
  IMPL.replace = (cx, s, old, nw) => {
    _str("replace", s); _str("replace", old); _str("replace", nw);
    if (old === "") throw new Fault("arg", "replace: the text to replace is empty");
    const parts = s.split(old);
    const n = parts.length - 1;
    if (cpLen(s) + n * (cpLen(nw) - cpLen(old)) > cx.budget.maxSize) throw new Fault("limit", "value too large");
    const out = parts.join(nw);
    cx.charge(Math.floor(cpLen(out) / 64) + 1);
    return out;
  };
  IMPL.str = (cx, v) => {
    if (typeof v === "string") return v;
    if (v === null) return "null";
    if (typeof v === "boolean") return v ? "true" : "false";
    if (isNum(v)) return numstr(v);
    throw new Fault("type", "str: expected a number, string, bool or null, got " + describe(v));
  };
  function roundHalfAway(x) { return x >= 0 ? Math.floor(x + 0.5) : -Math.floor(-x + 0.5); }
  IMPL.round = (cx, x) => isInt(x) ? x : norm(roundHalfAway(_num("round", x)));
  IMPL.floor = (cx, x) => norm(Math.floor(_num("floor", x)));
  IMPL.ceil = (cx, x) => norm(Math.ceil(_num("ceil", x)));
  IMPL.abs = (cx, x) => norm(Math.abs(_num("abs", x)));
  IMPL.clamp = (cx, x, lo, hi) => {
    _num("clamp", x); _num("clamp", lo); _num("clamp", hi);
    if (lo > hi) throw new Fault("arg", "clamp: lo > hi");
    const m = x >= lo ? x : lo;          // Python max(x, lo): the first of equals
    return m <= hi ? m : hi;             // Python min(m, hi)
  };
  IMPL.sig = (cx, f) => { _fn("sig", f); return signature(f); };
  IMPL.id = (cx, x) => x;
  IMPL.compose = (cx, f, g) => {
    _fn("compose", f); _fn("compose", g);
    return cx.built(new Closure([["x", null, null]], null, ["call", "f", ["call", "g", "x"]],
      { n: "g", v: g, p: { n: "f", v: f, p: null } }));
  };
  IMPL.encode = (cx, v) => cx.built(decodeJson(chargedEncode(cx, v)));

  function chargedEncode(cx, v) {
    const cap = Math.max(0, Math.min(MAX_NODES, cx.budget.fuel));
    const flags = new Flags(cap);
    let j;
    try {
      j = encode(v, flags);
    } catch (e) {
      if (e instanceof Fault && flags.left < 0 && cap < MAX_NODES) throw new Fault("fuel", "out of fuel");
      throw e;
    }
    cx.charge(2 * (cap - flags.left) + Math.floor(cx.size(v) / 16));
    return j;
  }

  // --------------------------------------------------------------------------------------------------- plans

  function effects(cx, plan) {
    const known = [];
    const dynamic = walk(cx, plan, known, 0);
    return cx.built(new Map([["known", known], ["dynamic", dynamic]]));
  }

  function walk(cx, p, known, depth) {
    if (depth > MAX_PLAN_DEPTH) throw new Fault("depth", "plan nested too deeply");
    cx.charge(1);
    const node = p.node;
    const h = node[0];
    if (h === "pure") return false;
    if (h === "invoke") { known.push(new Map([["cmd", node[1]], ["args", node[2]]])); return false; }
    if (h === "map" || h === "attempt") return walk(cx, node[1], known, depth + 1);
    if (h === "check") return walk(cx, node[2], known, depth + 1);
    if (h === "bind") { walk(cx, node[1], known, depth + 1); return true; }
    if (h === "all") {
      let dyn = false;
      for (const q of node[1]) dyn = walk(cx, q, known, depth + 1) || dyn;
      return dyn;
    }
    throw new Fault("internal", "unknown plan node " + h);
  }

  function executePlan(cx, plan, caller) {
    if (!(plan instanceof Plan)) throw new Fault("type", "execute: expected a Plan, got " + describe(plan));
    return runPlan(cx, plan, caller, 0);
  }

  function runPlan(cx, p, caller, depth) {
    for (;;) {
      if (depth > MAX_PLAN_DEPTH) throw new Fault("depth", "plan nested too deeply");
      cx.charge(1);
      const node = p.node;
      const h = node[0];
      if (h === "pure") return node[1];
      if (h === "invoke") {
        cx.budget.effect();
        const cmd = node[1], args = node[2];
        const sig = cx.host.commands.has(cmd) ? cx.host.commands.get(cmd) : null;
        if (!isRecord(args)) throw new Fault("type", cmd + ": the arguments are a record");
        if (sig !== null) cx.conform(sigGet(sig, "input"), args, cmd + " input");
        let r = cx.host.invoke(caller, cmd, args);
        r = fromHost(r, sig !== null ? sigGet(sig, "output") : "Any", cx.host, cmd + " output");
        if (sig !== null) r = cx.conform(sigGet(sig, "output"), r, cmd + " output (the host's fault)");
        return r;
      }
      if (h === "map") {
        const x = runPlan(cx, node[1], caller, depth + 1);
        return call(cx, node[2], [x]);
      }
      if (h === "bind") {
        const x = runPlan(cx, node[1], caller, depth + 1);
        const q = call(cx, node[2], [x]);
        if (!(q instanceof Plan)) throw new Fault("context", "a Plan continuation gave " + describe(q) + ", not a Plan");
        p = q;
        continue;
      }
      if (h === "all") {
        const out = [];
        for (const q of node[1]) out.push(runPlan(cx, q, caller, depth + 1));
        return cx.built(out);
      }
      if (h === "attempt") {
        try {
          return new Tagged("ok", runPlan(cx, node[1], caller, depth + 1));
        } catch (e) {
          if (!(e instanceof Fault) || e.fatal) throw e;
          return new Tagged("err", e.asRecord());
        }
      }
      if (h === "check") return cx.conform(node[1], runPlan(cx, node[2], caller, depth + 1), "the plan's result");
      throw new Fault("internal", "unknown plan node " + h);
    }
  }

  // ------------------------------------------------------------------------------------------------ encoding

  class Flags {
    constructor(maxNodes = MAX_NODES) { this.authority = false; this.left = maxNodes; }
  }

  function spend(flags, j) {
    flags.left -= jsonSize(j);
    if (flags.left < 0) throw new Fault("limit", "value too large to encode");
  }

  function encode(v, flags, depth = 0) {
    if (!flags) flags = new Flags();
    if (depth > MAX_DEPTH) throw new Fault("limit", "value nested too deeply to encode");
    flags.left -= 1;
    if (flags.left < 0) throw new Fault("limit", "value too large to encode");
    const d = depth + 1;
    if (v === null || typeof v === "boolean" || typeof v === "string") return v;
    if (typeof v === "number") return norm(v);
    if (Array.isArray(v)) return v.map(x => encode(x, flags, d));
    if (v instanceof Map) {
      const out = obj();
      let dollar = false;
      for (const [k, x] of v) {
        out[k] = encode(x, flags, d);
        if (k.startsWith("$")) dollar = true;
      }
      if (dollar) { const w = obj(); w["$record"] = out; return w; }
      return out;
    }
    if (v instanceof Tagged) {
      const out = obj();
      out["$tag"] = v.tag;
      if (v.hasValue) out.value = encode(v.value, flags, d);
      return out;
    }
    if (v instanceof Closure) {
      const fn = ["fn", v.params, v.ret, v.body];
      const env = obj();
      for (const name of sortedKeys(freeVars(fn))) {
        const [found, val] = envGet(v.env, name);
        if (found) env[name] = encode(val, flags, d);
      }
      spend(flags, [v.params, v.ret, v.body]);
      return one("$fn", { params: v.params, ret: v.ret, body: v.body, env: env });
    }
    if (v instanceof Builtin) return one("$builtin", v.name);
    if (v instanceof Command) return one("$cmd", v.name);
    if (v instanceof Partial) {
      const fn = encode(v.fn, flags, d);
      const bound = obj();
      for (const [k, x] of v.bound) bound[k] = encode(x, flags, d);
      return one("$partial", { fn: fn, bound: bound });
    }
    if (v instanceof Contracted) {
      spend(flags, v.type);
      return one("$contract", { type: v.type, label: v.label, fn: encode(v.fn, flags, d) });
    }
    if (v instanceof Plan) return one("$plan", encNode(v.node, flags, d));
    if (v instanceof Context) return one("$context", v.name);
    if (v instanceof Namespace) return one("$namespace", v.prefix);
    if (v instanceof Ref) return one("$ref", { type: v.type, ref: encode(v.ref, flags, d) });
    if (v instanceof Handle) {
      flags.authority = true;
      return one("$handle", { kind: v.kind, id: v.id });
    }
    throw new Fault("internal", "can't encode " + typeof v);
  }

  function one(k, v) {
    const out = obj();
    if (v !== null && typeof v === "object" && !Array.isArray(v) && Object.getPrototypeOf(v) === Object.prototype) {
      const w = obj();
      for (const key of Object.keys(v)) w[key] = v[key];
      v = w;
    }
    out[k] = v;
    return out;
  }

  function encNode(node, flags, d) {
    const h = node[0];
    if (h === "pure") return ["pure", encode(node[1], flags, d)];
    if (h === "invoke") return ["invoke", node[1], encode(node[2], flags, d)];
    if (h === "map" || h === "bind") return [h, encode(node[1], flags, d)["$plan"], encode(node[2], flags, d)];
    if (h === "all") return ["all", node[1].map(p => encode(p, flags, d)["$plan"])];
    if (h === "attempt") return ["attempt", encode(node[1], flags, d)["$plan"]];
    if (h === "check") {
      spend(flags, node[1]);
      return ["check", node[1], encode(node[2], flags, d)["$plan"]];
    }
    throw new Fault("internal", "unknown plan node " + h);
  }

  function pack(v) {
    const f = new Flags();
    const j = encode(v, f);
    return { twig: VERSION, value: j, authority: f.authority };
  }

  function decode(j, host, depth = 0) {
    try {
      return _decode(j, host || null, depth);
    } catch (e) {
      if (e instanceof Fault) throw e;
      if (e instanceof RangeError) throw new Fault("limit", "value nested too deeply to decode");
      throw new Fault("arg", "a malformed encoding (" + ((e && e.name) || "Error") + ")");
    }
  }

  function dneed(ok, msg) { if (!ok) throw new Fault("arg", msg); }

  function _decode(j, host, depth) {
    if (depth > MAX_DEPTH) throw new Fault("limit", "value nested too deeply to decode");
    const d = depth + 1;
    if (j === null || typeof j === "boolean" || typeof j === "number" || typeof j === "string") return decodeJson(j);
    if (Array.isArray(j)) return j.map(x => _decode(x, host, d));
    if (!isPlainObject(j)) throw new Fault("arg", "not JSON: " + typeof j);
    const keys = Object.keys(j);
    const special = keys.filter(k => k.startsWith("$"));
    if (!special.length) {
      const out = new Map();
      for (const k of keys) out.set(wellFormed(k), _decode(j[k], host, d));
      return out;
    }
    const k = special[0];
    const v = j[k];
    if (k === "$record") {
      dneed(keys.length === 1 && isPlainObject(v), "$record holds a record");
      const out = new Map();
      for (const a of Object.keys(v)) out.set(wellFormed(a), _decode(v[a], host, d));
      return out;
    }
    if (k === "$tag") {
      dneed(typeof v === "string" && v !== "" && keys.every(x => x === "$tag" || x === "value"), "a bad $tag");
      const t = wellFormed(v);
      return hasOwn(j, "value") ? new Tagged(t, _decode(j.value, host, d)) : new Tagged(t);
    }
    dneed(keys.length === 1, k + " stands alone");
    if (k === "$fn") {
      dneed(isPlainObject(v) && Object.keys(v).length === 4 && ["params", "ret", "body", "env"].every(x => hasOwn(v, x)), "a bad $fn");
      const fn = ["fn", v.params, v.ret, v.body];
      try {
        valCore(fn, 0, [0]);
      } catch (e) {
        if (e instanceof CoreError) throw new Fault("bad_core", e.message);
        throw e;
      }
      dneed(isPlainObject(v.env), "a $fn's env is a record");
      let env = null;
      for (const name of sortedKeys(Object.keys(v.env))) env = { n: name, v: _decode(v.env[name], host, d), p: env };
      return new Closure(v.params, v.ret, v.body, env);
    }
    if (k === "$builtin") {
      dneed(typeof v === "string" && hasOwn(SIGS, v), "unknown built-in " + JSON.stringify(v));
      return new Builtin(v);
    }
    if (k === "$cmd") {
      dneed(typeof v === "string", "a bad $cmd");
      const sig = (host !== null && host.commands.has(v)) ? host.commands.get(v) : { input: "Any", output: "Any" };
      return new Command(v, sig);
    }
    if (k === "$partial") {
      dneed(isPlainObject(v) && Object.keys(v).length === 2 && hasOwn(v, "fn") && hasOwn(v, "bound") && isPlainObject(v.bound), "a bad $partial");
      let fn = _decode(v.fn, host, d);
      dneed(isFunction(fn), "a $partial's fn is a function");
      let bound = new Map();
      for (const a of Object.keys(v.bound)) bound.set(wellFormed(a), _decode(v.bound[a], host, d));
      if (fn instanceof Partial) {
        dneed(![...bound.keys()].some(x => fn.bound.has(x)), "a $partial rebinds a name its fn already binds");
        const m = new Map(fn.bound);
        for (const [a, x] of bound) m.set(a, x);
        fn = fn.fn; bound = m;
      }
      return bound.size ? new Partial(fn, bound) : fn;
    }
    if (k === "$contract") {
      const t = isPlainObject(v) && hasOwn(v, "type") ? v.type : null;
      dneed(validType(t) && Array.isArray(t) && t[0] === "Fn", "a $contract's type is an Fn type");
      dneed(hasOwn(v, "fn"), "a malformed encoding (KeyError)");
      const fn = _decode(v.fn, host, d);
      dneed(isFunction(fn), "a $contract's fn is a function");
      const label = hasOwn(v, "label") ? v.label : "contract";
      return new Contracted(fn, t, typeof label === "string" ? wellFormed(label) : "contract");
    }
    if (k === "$plan") return new Plan(decNode(v, host, d));
    if (k === "$context") {
      dneed(CONTEXTS.includes(v), "a bad $context");
      return new Context(v);
    }
    if (k === "$namespace") {
      dneed(typeof v === "string", "a bad $namespace");
      return new Namespace(v);
    }
    if (k === "$ref") {
      dneed(isPlainObject(v) && typeof v.type === "string" && hasOwn(v, "ref"), "a bad $ref");
      return new Ref(wellFormed(v.type), _decode(v.ref, host, d));
    }
    if (k === "$handle") {
      dneed(isPlainObject(v) && typeof v.kind === "string", "a bad $handle");
      if (host === null || typeof host.handle !== "function")
        throw new Fault("denied", "a handle can't be decoded without a host that vouches for it");
      const h = host.handle(v.kind, hasOwn(v, "id") ? v.id : null);
      dneed(h instanceof Handle, "the host refused the handle");
      return h;
    }
    throw new Fault("arg", "unknown special form " + k);
  }

  function decNode(n, host, d) {
    dneed(d <= MAX_DEPTH, "plan nested too deeply");
    dneed(Array.isArray(n) && n.length > 0 && typeof n[0] === "string", "a bad plan node");
    const h = n[0];
    if (h === "pure" && n.length === 2) return ["pure", _decode(n[1], host, d)];
    if (h === "invoke" && n.length === 3 && typeof n[1] === "string" && isPlainObject(n[2]))
      return ["invoke", n[1], _decode(n[2], host, d)];
    if ((h === "map" || h === "bind") && n.length === 3) return [h, new Plan(decNode(n[1], host, d + 1)), _decode(n[2], host, d)];
    if (h === "all" && n.length === 2 && Array.isArray(n[1])) return ["all", n[1].map(x => new Plan(decNode(x, host, d + 1)))];
    if (h === "attempt" && n.length === 2) return ["attempt", new Plan(decNode(n[1], host, d + 1))];
    if (h === "check" && n.length === 3 && validType(n[1])) return ["check", n[1], new Plan(decNode(n[2], host, d + 1))];
    throw new Fault("arg", "a bad plan node " + JSON.stringify(h));
  }

  // ------------------------------------------------------------------------------------------- host boundary

  function isTwigObject(j) {
    return j instanceof Tagged || j instanceof Plan || j instanceof Context || j instanceof Namespace || j instanceof Ref ||
      j instanceof Handle || isFunction(j) || j instanceof Map;
  }

  const EXPLICIT = ["$tag", "$record", "$fn", "$builtin", "$cmd", "$partial", "$contract", "$plan", "$context",
    "$namespace", "$ref", "$handle"];

  function explicit(j) { return isPlainObject(j) && EXPLICIT.some(k => hasOwn(j, k)); }
  function legacy(j, key) { return isPlainObject(j) && Object.keys(j).length === 1 && hasOwn(j, key); }

  const CLAIMS = { Known: ["Known"], Option: ["Option", "Null"], Result: ["Result"] };

  function heads(t) {
    if (typeof t === "string") return new Set([t]);
    if (t[0] === "Union") { const out = new Set(); for (const a of t.slice(1)) for (const x of heads(a)) out.add(x); return out; }
    return new Set([t[0]]);
  }

  function unambiguous(inner, outer, where) {
    const hs = heads(inner);
    if (CLAIMS[outer].some(x => hs.has(x)))
      throw new Fault("arg", where + ": ambiguous: untagged JSON can't tell " + outer + "<" + typeStr(inner) + ">'s outer " +
        'variant from an inner one (send it tagged, {"$tag": ...})');
  }

  function fromHost(j, t, host, where = "result", depth = 0) {
    if (depth > 64) throw new Fault("limit", "host value nested too deeply");
    const d = depth + 1;
    if (isTwigObject(j)) return j;
    if (explicit(j)) return decode(j, host);
    if (t === null || t === undefined || typeof t === "string") return anyHost(j, host, d);
    const h = t[0];
    if (h === "Known") {
      if (legacy(j, "$unknown")) {
        unambiguous(t[1], "Known", where);
        return new Tagged("unknown", anyHost(j["$unknown"], host, d));
      }
      return new Tagged("known", fromHost(j, t[1], host, where + ".known", d));
    }
    if (h === "Option") {
      if (j === null) {
        unambiguous(t[1], "Option", where);
        return NONE;
      }
      return new Tagged("some", fromHost(j, t[1], host, where + ".some", d));
    }
    if (h === "Result") {
      if (legacy(j, "$err")) {
        unambiguous(t[1], "Result", where);
        return new Tagged("err", fromHost(j["$err"], t[2], host, where + ".err", d));
      }
      return new Tagged("ok", fromHost(j, t[1], host, where + ".ok", d));
    }
    if (h === "List" && Array.isArray(j)) return j.map((x, i) => fromHost(x, t[1], host, where + "[" + i + "]", d));
    if (h === "Tuple" && Array.isArray(j) && j.length === t.length - 1)
      return j.map((x, i) => fromHost(x, t[i + 1], host, where + "." + i, d));
    if (h === "Map" && isPlainObject(j)) {
      const out = new Map();
      for (const k of Object.keys(j)) out.set(k, fromHost(j[k], t[1], host, where + "." + k, d));
      return out;
    }
    if (h === "Record" && isPlainObject(j)) {
      const props = t[1];
      const out = new Map();
      for (const k of Object.keys(j)) out.set(k, fromHost(j[k], hasOwn(props, k) ? props[k] : "Any", host, where + "." + k, d));
      return out;
    }
    if (h === "Union") {
      const reads = [];
      for (const alt of t.slice(1)) {
        try {
          const v = fromHost(j, alt, host, where, d);
          new Ctx(host).conform(alt, v, "result");
          reads.push(v);
        } catch (e) {
          if (!(e instanceof Fault)) throw e;
          if (e.fatal || (e.code === "arg" && e.message.includes("ambiguous"))) throw e;
        }
      }
      const distinct = [];
      for (const v of reads) {
        const s = dumps(encode(v));
        if (distinct.every(w => dumps(encode(w)) !== s)) distinct.push(v);
      }
      if (distinct.length > 1) throw new Fault("arg", where + ": ambiguous: the JSON reads as more than one of " + typeStr(t));
      if (distinct.length) return distinct[0];
    }
    return anyHost(j, host, d);
  }

  function anyHost(j, host, d) {
    if (d > 64) throw new Fault("limit", "host value nested too deeply");
    if (explicit(j)) return decode(j, host);
    if (legacy(j, "$unknown")) return new Tagged("unknown", anyHost(j["$unknown"], host, d + 1));
    if (legacy(j, "$err")) return new Tagged("err", anyHost(j["$err"], host, d + 1));
    if (Array.isArray(j)) return j.map(x => anyHost(x, host, d + 1));
    if (isPlainObject(j)) {
      const out = new Map();
      for (const k of Object.keys(j)) out.set(k, anyHost(j[k], host, d + 1));
      return out;
    }
    return decodeJson(j);
  }

  // ---------------------------------------------------------------------------------- type text (host tables)
  // Host command tables give types as text ("{of: Str}"), so a host needs this much of the parser.

  const TYPE_NAMES = ["Any", "Null", "Bool", "Num", "Int", "Str", "List", "Map", "Option", "Result", "Known", "Fn",
    "Callable", "Plan", "Ref", "Watch", "Promise", "Stream"];
  const TYPE_ARITY = { Any: 0, Null: 0, Bool: 0, Num: 0, Int: 0, Str: 0, Stream: 0, List: 1, Map: 1, Option: 1, Known: 1,
    Plan: 1, Watch: 1, Promise: 1, Ref: 1, Result: 2, Fn: 2, Callable: 2 };

  function lexType(src) {
    const toks = [];
    let i = 0;
    const ops = ["...", "->", ">=", "<", ">", ",", "|", "[", "]", "{", "}", "(", ")", "?", ":", "="];
    while (i < src.length) {
      const c = src[i];
      let space = false;
      if (/\s/.test(c)) { i++; continue; }
      if (i > 0 && /\s/.test(src[i - 1])) space = true;
      if (/[\p{L}_]/u.test(c)) {
        let j = i + 1;
        while (j < src.length && /[\p{L}\p{N}_]/u.test(src[j])) j++;
        toks.push({ kind: "name", value: src.slice(i, j), space });
        i = j;
        continue;
      }
      if (c === "#") {
        let j = i + 1;
        while (j < src.length && /[\p{L}\p{N}_]/u.test(src[j])) j++;
        toks.push({ kind: "tag", value: src.slice(i + 1, j), space });
        i = j;
        continue;
      }
      if (c === '"' || c === "'") {
        let j = i + 1, s = "";
        while (j < src.length && src[j] !== c) {
          if (src[j] === "\\" && j + 1 < src.length) { s += src[j + 1]; j += 2; } else s += src[j++];
        }
        if (j >= src.length) throw new Fault("arg", "a type: unterminated string");
        toks.push({ kind: "str", value: s, space });
        i = j + 1;
        continue;
      }
      const op = ops.find(o => src.startsWith(o, i));
      if (!op) throw new Fault("arg", "a type: unexpected " + JSON.stringify(c));
      toks.push({ kind: "op", value: op, space });
      i += op.length;
    }
    toks.push({ kind: "eof", value: "", space: false });
    return toks;
  }

  function parseType(src) {
    const toks = lexType(src);
    let i = 0;
    const tok = () => toks[i];
    const at = v => toks[i].kind === "op" && toks[i].value === v;
    const eat = v => { if (at(v)) { i++; return true; } return false; };
    const err = m => { throw new Fault("arg", "a type: " + m); };
    const expect = v => { if (!eat(v)) err("expected " + JSON.stringify(v)); };
    function type() {
      const parts = [atom()];
      while (at("|")) { i++; parts.push(atom()); }
      return parts.length === 1 ? parts[0] : ["Union"].concat(parts);
    }
    function closeAngle() {
      const t = tok();
      if (t.kind === "op" && t.value === ">=") { toks[i] = { kind: "op", value: "=", space: false }; return; }
      expect(">");
    }
    function typeArgs() {
      if (!at("<") || tok().space) return null;
      i++;
      const out = [typeOrIface()];
      while (eat(",")) out.push(typeOrIface());
      closeAngle();
      return out;
    }
    function typeOrIface() {
      const t = tok();
      if (t.kind === "str") { i++; return ["lit", t.value]; }
      if (t.kind === "name" && !TYPE_NAMES.includes(t.value) && toks[i + 1].kind === "op" && toks[i + 1].value === ":") {
        i += 2;
        const n = tok();
        if (n.kind !== "name") err("expected an interface name");
        i++;
        return ["lit", t.value + ":" + n.value];
      }
      return type();
    }
    function atom() {
      const t = tok();
      if (t.kind === "tag") {
        i++;
        if (at("(") && !tok().space) { i++; const p = type(); expect(")"); return ["Tag", t.value, p]; }
        return ["Tag", t.value, null];
      }
      if (t.kind === "name" && t.value === "null") { i++; return "Null"; }
      if (t.kind === "name") {
        if (!TYPE_NAMES.includes(t.value)) err("unknown type " + t.value);
        i++;
        let args = typeArgs() || [];
        const arity = TYPE_ARITY[t.value];
        if (args.length > arity) err(t.value + " takes " + arity + " type parameters");
        while (args.length < arity) args.push("Any");
        if (arity === 0) return t.value;
        if (t.value === "Ref") {
          const a = args[0];
          if (Array.isArray(a) && a[0] === "lit") return ["Ref", a[1]];
          if (a === "Any") return ["Ref", "Any"];
          err("Ref<...> takes an interface name");
        }
        if (t.value === "Fn") return ["Fn", [args[0]], args[1]];
        if (t.value === "Callable") return ["Fn", [args[0]], ["Plan", args[1]]];
        return [t.value].concat(args);
      }
      if (eat("[")) {
        const items = [];
        while (!at("]")) { items.push(type()); if (!eat(",")) break; }
        expect("]");
        return ["Tuple"].concat(items);
      }
      if (eat("{")) {
        const props = {}, optional = [];
        let open = false;
        while (!at("}")) {
          if (eat("...")) { open = true; break; }
          const k = tok();
          if (k.kind !== "name" && k.kind !== "str") err("expected a field name");
          i++;
          if (eat("?")) optional.push(k.value);
          expect(":");
          props[k.value] = type();
          if (!eat(",")) break;
        }
        expect("}");
        return ["Record", props, optional, open];
      }
      if (eat("(")) {
        const items = [];
        while (!at(")")) { items.push(type()); if (!eat(",")) break; }
        expect(")");
        if (eat("->")) return ["Fn", items, type()];
        if (items.length === 1) return items[0];
        err("expected '->' after a parameter list type");
      }
      err("expected a type");
    }
    const t = type();
    if (tok().kind !== "eof") err("unexpected " + JSON.stringify(tok().value));
    return t;
  }

  // --------------------------------------------------------------------------------------------- mock host

  // fnmatch.fnmatchcase: * ? [seq] [!seq]; a [ without its ] is literal
  function fnmatch(name, pat) {
    let re = "";
    let i = 0;
    const n = pat.length;
    const esc = s => s.replace(/[\\^$.*+?()[\]{}|\/-]/g, "\\$&");
    while (i < n) {
      const c = pat[i++];
      if (c === "*") { if (!re.endsWith(".*")) re += "[\\s\\S]*"; }
      else if (c === "?") re += "[\\s\\S]";
      else if (c === "[") {
        let j = i;
        if (j < n && pat[j] === "!") j++;
        if (j < n && pat[j] === "]") j++;
        while (j < n && pat[j] !== "]") j++;
        if (j >= n) { re += "\\["; continue; }
        let stuff = pat.slice(i, j);
        i = j + 1;
        let neg = false;
        if (stuff[0] === "!") { neg = true; stuff = stuff.slice(1); }
        if (!stuff.length) { re += neg ? "[\\s\\S]" : "(?!)"; continue; }
        let set = "";
        for (let k = 0; k < stuff.length; k++) {
          if (k + 2 < stuff.length && stuff[k + 1] === "-") {
            const lo = stuff[k], hi = stuff[k + 2];
            if (lo <= hi) set += esc(lo) + "-" + esc(hi);
            k += 2;
          } else set += esc(stuff[k]);
        }
        re += set ? "[" + (neg ? "^" : "") + set + "]" : (neg ? "[\\s\\S]" : "(?!)");
      } else re += esc(c);
    }
    return new RegExp("^(?:" + re + ")$", "u").test(name);
  }

  // Python's str() of an argument, for grant conditions `cmd(field=value)`
  function pyStr(v) {
    if (v === undefined || v === null) return "None";
    if (typeof v === "boolean") return v ? "True" : "False";
    if (typeof v === "string") return v;
    if (typeof v === "number") {
      if (Number.isSafeInteger(v)) return String(v);
      let [m, e] = v.toExponential().split("e");
      const exp = parseInt(e, 10);
      const digits = m.replace(".", "").replace("-", "");
      const sign = v < 0 ? "-" : "";
      if (exp < -4 || exp >= 16) {
        const mant = digits.length > 1 ? digits[0] + "." + digits.slice(1) : digits;
        return sign + mant + "e" + (exp < 0 ? "-" : "+") + String(Math.abs(exp)).padStart(2, "0");
      }
      if (exp >= 0) {
        const ip = digits.slice(0, exp + 1).padEnd(exp + 1, "0");
        const fp = digits.slice(exp + 1) || "0";
        return sign + ip + "." + fp;
      }
      return sign + "0." + "0".repeat(-exp - 1) + digits;
    }
    return dumps(encode(v));
  }

  class MockHost extends Host {
    constructor(commands, grants, constants, domain) {
      const plain = {};
      const handlers = new Map();
      for (const n of Object.keys(commands)) {
        const c = Object.assign({}, commands[n]);
        handlers.set(n, c.run);
        delete c.run;
        plain[n] = c;
      }
      super(plain, constants, domain);
      this.handlers = handlers;
      this.grants = grants || {};
      this.trace = [];
    }
    allowed(caller, cmd, args) {
      const pats = hasOwn(this.grants, caller) ? this.grants[caller] : [];
      for (const pat of pats) {
        const at = pat.indexOf("(");
        const name = at < 0 ? pat : pat.slice(0, at);
        const cond = at < 0 ? "" : pat.slice(at + 1);
        if (!fnmatch(cmd, name)) continue;
        if (cond) {
          const c = cond.replace(/\)+$/, "");
          const eq = c.indexOf("=");
          const fld = eq < 0 ? c : c.slice(0, eq);
          const want = eq < 0 ? "" : c.slice(eq + 1);
          if (pyStr(args.has(fld) ? args.get(fld) : null) !== want) continue;
        }
        return true;
      }
      return false;
    }
    invoke(caller, cmd, args) {
      if (!this.commands.has(cmd)) {
        this.trace.push({ caller, cmd, args, result: "not_found" });
        throw new Fault("not_found", "no command " + cmd);
      }
      if (!this.allowed(caller, cmd, args)) {
        this.trace.push({ caller, cmd, args, result: "denied" });
        throw new Fault("denied", caller + " may not run " + cmd);
      }
      let r;
      try {
        r = this.handlers.get(cmd)(args);
      } catch (e) {
        if (e instanceof Fault) {
          this.trace.push({ caller, cmd, args, result: e.code });
          throw e;
        }
        this.trace.push({ caller, cmd, args, result: "failed" });
        throw new Fault("failed", cmd + " failed: " + (e && e.message));
      }
      this.trace.push({ caller, cmd, args, result: r });
      return r;
    }
  }

  function fixtureHost(spec) {
    function handler(c) {
      const table = new Map();
      for (const [a, r] of (c.responses || [])) table.set(dumps(a), r);
      return args => {
        const key = dumps(encode(args));
        if (table.has(key)) return table.get(key);
        if (hasOwn(c, "returns")) return c.returns;
        const [code, msg] = c.fails || ["failed", "no response"];
        throw new Fault(code, msg);
      };
    }
    const cmds = {};
    const specCmds = spec.commands || {};
    for (const n of Object.keys(specCmds)) {
      const c = specCmds[n];
      cmds[n] = { input: hasOwn(c, "input") ? c.input : "Any", output: hasOwn(c, "output") ? c.output : "Any", run: handler(c) };
    }
    return new MockHost(cmds, spec.grants || {}, spec.constants || null, spec.domain || null);
  }

  // ------------------------------------------------------------------------------------------------- the API

  function compile(core) {
    try {
      validate(core);
    } catch (e) {
      if (e instanceof CoreError) throw new Fault("bad_core", e.message);
      if (e instanceof RangeError) throw new Fault("bad_core", "too deep");
      throw e;
    }
    return core;
  }

  function internalFault(e, what) {
    if (e instanceof Fault) return e;
    if (e instanceof RangeError) return new Fault("depth", what + " nested too deeply");
    const f = new Fault("internal", "internal error (" + ((e && e.name) || typeof e) + ")");
    f.cause = e;
    return f;
  }

  /* evaluate(core, {env, host, budget, ctx, values}): a Twig value, or throws a Fault.
     env: free variables as encoded JSON (decoded here); values: free variables as Twig values. */
  function evaluate(core, opts = {}) {
    core = compile(core);
    const cx = opts.ctx || new Ctx(opts.host || null, opts.budget || null);
    let envChain = null;
    const env = opts.env || {}, values = opts.values || {};
    if (!isPlainObject(env) || !(isPlainObject(values) || values instanceof Map)) throw new Fault("arg", "env and values are records");
    try {
      for (const k of Object.keys(env)) envChain = { n: k, v: decode(env[k], cx.host), p: envChain };
      const vals = values instanceof Map ? values : new Map(Object.entries(values));
      for (const [k, v] of vals) envChain = { n: k, v: v, p: envChain };
      return ev(cx, core[2], envChain);
    } catch (e) {
      throw internalFault(e, "evaluation");
    }
  }

  function run(core, opts = {}) {
    try {
      const v = evaluate(core, opts);
      return { ok: encode(v) };
    } catch (e) {
      const f = internalFault(e, "evaluation");
      return { fault: { code: f.code, message: f.message } };
    }
  }

  function execute(plan, host, caller, budget, ctx) {
    const cx = ctx || new Ctx(host, budget || null);
    if (cx.host !== host) cx.host = host;
    try {
      return executePlan(cx, plan, caller);
    } catch (e) {
      throw internalFault(e, "plan");
    }
  }

  function decide(core, opts = {}) {
    let v;
    try {
      v = evaluate(core, opts);
    } catch (e) {
      return "indeterminate";
    }
    if (v instanceof Tagged && v.tag === "known" && v.hasValue) v = v.value;
    if (v === true) return "true";
    if (v === false) return "false";
    return "indeterminate";
  }

  globalThis.twig2 = {
    VERSION, Fault, Budget, Host, MockHost, Ctx, Tagged, Closure, Builtin, Command, Partial, Contracted, Plan, Context,
    Namespace, Ref, Handle, NONE, SIGS, CATCHABLE, FATAL,
    validate: core => compile(core), evaluate, run, execute, decide, encode, decode, pack, dumps, decodeJson, fromHost,
    fixtureHost, parseType, typeStr, kind, describe, equal, effects: (plan, opts = {}) => effects(new Ctx(opts.host, opts.budget), plan),
    signature, fnmatch, cmpStr, cpLen,
  };
})();
