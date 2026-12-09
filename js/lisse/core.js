/* The canonical AST (spec/core.md): validation, preparation and free variables. Mirrors lisse/core.py.
 *
 * A canonical expression is JSON (objects as Maps or plain objects on input):
 *     number, true/false, null      itself
 *     "name"                        an identifier
 *     {"k": e, ...}                 a record; values evaluated in code-point order of the keys
 *     ["quote", data]               data, unevaluated
 *     ["fn", [param...], body]      a closure; ["fn", params, body, {"returns": T}] with a return contract
 *     ["let", {"x": e...}, body]    non-recursive binding
 *     ["letrec", {"f": e...}, body] recursive binding
 *     ["if", c, a, b]               conditional (c must be a Bool)
 *     ["match", e, [pat, body]...]  pattern matching
 *     [f, a...]                     application (f any expression), arguments left to right
 *
 * The prepared AST (prepare's result) is the interpreter's copy: every JSON object in it is a Map (records, let
 * groups, parameter objects, fn options, record patterns, quoted data), keys in code-point order; a free identifier
 * is a Global, a bound one a string.
 *
 * Everything here is iterative, so a deeply nested AST can't exhaust the host stack.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, ValueError, norm, SAFE, Global, cp_compare, has_lone_surrogate, is_plain_object, type_name,
    py_repr_str, numstr, dumps } = L.values;

  const VERSION = 1;
  const SPECIAL = new Set(["quote", "fn", "let", "letrec", "if", "match"]);
  const PATTERN_HEADS = new Set(["quote", "list", "tag", "check", "as"]);

  class CoreError extends ValueError {
    constructor(message) {
      super(message);
    }
  }
  CoreError.prototype.name = "CoreError";

  const STD_PREFIX = "lisse:";     // lisse:NAME is always the standard library's NAME: it can't be bound

  // --------------------------------------------------------------------------------------------- JSON object access
  // Input objects may be Maps (loads) or plain objects (JSON.parse); the output is always Maps.

  function is_obj(e) { return e instanceof Map || is_plain_object(e); }
  function obj_keys(e) { return e instanceof Map ? Array.from(e.keys()) : Object.keys(e); }
  function obj_get(e, k) { return e instanceof Map ? e.get(k) : e[k]; }
  function obj_has(e, k) { return e instanceof Map ? e.has(k) : Object.prototype.hasOwnProperty.call(e, k); }
  function set_slot(holder, slot, v) {
    if (holder instanceof Map) holder.set(slot, v); else holder[slot] = v;
  }

  function repr(v) {                // Python's repr, near enough for messages
    if (typeof v === "string") return py_repr_str(v);
    if (v === null || v === undefined) return "None";
    if (v === true) return "True";
    if (v === false) return "False";
    if (typeof v === "number") return numstr(v);
    try { return dumps(v); } catch (ex) { return type_name(v); }
  }

  function _ident(s, what = "a name", binding = true) {
    if (typeof s !== "string" || s === "") throw new CoreError(what + " must be a non-empty string");
    if (has_lone_surrogate(s)) throw new CoreError("a lone surrogate in " + what);
    if (SPECIAL.has(s)) throw new CoreError(repr(s) + " is a special form, not a name");
    if (binding && s.startsWith(STD_PREFIX))
      throw new CoreError(repr(s) + " can't be bound: lisse:NAME always means the standard library's NAME");
    return s;
  }

  function _key(s) {
    if (typeof s !== "string") throw new CoreError("a record key is a string");
    if (has_lone_surrogate(s)) throw new CoreError("a lone surrogate in a key");
    return s;
  }

  function _num(x) {
    if (!Number.isFinite(x)) throw new CoreError("not a finite number");
    try {
      return norm(x);
    } catch (ex) {
      if (ex instanceof Fault) throw new CoreError("a number out of range");
      throw ex;
    }
  }

  function prepare(expr, bound = []) {
    /* Validate a canonical expression and return the interpreter's copy of it: numbers normalised, record keys
       (and let/letrec groups) in code-point order, identifiers no binder binds marked Global. `bound`: names the
       caller will bind around it (they stay ordinary identifiers). Throws CoreError. */
    const out = [null];
    // tasks: [role, node, container, slot]; role in expr | pat | data
    const tasks = [["expr", expr, out, 0]];
    while (tasks.length) {
      const [role, e, box, slot] = tasks.pop();
      if (role === "data") set_slot(box, slot, _data(e, tasks));
      else if (role === "expr") set_slot(box, slot, _expr(e, tasks));
      else if (role === "pat") set_slot(box, slot, _pat(e, tasks));
      else throw new CoreError("internal: role " + role);
    }
    return _mark_globals(out[0], new Set(bound));
  }

  function not_json(e) { return new CoreError("not JSON: " + type_name(e)); }

  function _data(e, tasks) {
    if (e instanceof Global) e = e.name;       // Python's Global is a str: an already prepared AST reads as JSON
    if (e === null || typeof e === "boolean") return e;
    if (typeof e === "number") return _num(e);
    if (typeof e === "string") {
      if (has_lone_surrogate(e)) throw new CoreError("a lone surrogate in a string");
      return e;
    }
    if (Array.isArray(e)) {
      const nw = new Array(e.length).fill(null);
      for (let i = 0; i < e.length; i++) tasks.push(["data", e[i], nw, i]);
      return nw;
    }
    if (is_obj(e)) {
      const nw = new Map();
      for (const k of _sorted_keys(e)) {
        nw.set(k, null);
        tasks.push(["data", obj_get(e, k), nw, k]);
      }
      return nw;
    }
    throw not_json(e);
  }

  function _sorted_keys(e) {
    const ks = obj_keys(e);
    for (const k of ks) _key(k);
    return ks.sort(cp_compare);
  }

  function _record(e, tasks, role = "expr") {
    const nw = new Map();
    for (const k of _sorted_keys(e)) {
      nw.set(k, null);
      tasks.push([role, obj_get(e, k), nw, k]);
    }
    return nw;
  }

  function _expr(e, tasks) {
    if (e instanceof Global) e = e.name;
    if (e === null || typeof e === "boolean") return e;
    if (typeof e === "number") return _num(e);
    if (typeof e === "string") return _ident(e, "an identifier", false);
    if (is_obj(e)) return _record(e, tasks);
    if (!Array.isArray(e)) throw not_json(e);
    if (!e.length)
      throw new CoreError("an empty array is not an expression (an empty list is [\"list\"] or [\"quote\", []])");
    const h = e[0];
    if (typeof h === "string" && SPECIAL.has(h)) return _special(h, e, tasks);
    const nw = new Array(e.length).fill(null);
    for (let i = 0; i < e.length; i++) tasks.push(["expr", e[i], nw, i]);
    return nw;
  }

  function _need(ok, msg) {
    if (!ok) throw new CoreError(msg);
  }

  function subset(e, allowed) { return obj_keys(e).every(k => allowed.includes(k)); }

  function _special(h, e, tasks) {
    if (h === "quote") {
      _need(e.length === 2, "quote takes one datum");
      const nw = ["quote", null];
      tasks.push(["data", e[1], nw, 1]);
      return nw;
    }
    if (h === "if") {
      _need(e.length === 4, "if is [\"if\", condition, then, else]");
      const nw = ["if", null, null, null];
      for (const i of [1, 2, 3]) tasks.push(["expr", e[i], nw, i]);
      return nw;
    }
    if (h === "let" || h === "letrec") {
      _need(e.length === 3 && is_obj(e[1]), `${h} is ["${h}", {name: expr, ...}, body]`);
      for (const k of obj_keys(e[1])) {
        _ident(k, "a bound name");
        _need(k !== "_", `${h} can't bind _`);
      }
      const nw = [h, _record(e[1], tasks), null];
      tasks.push(["expr", e[2], nw, 2]);
      return nw;
    }
    if (h === "fn") {
      _need(e.length === 3 || e.length === 4,
        "fn is [\"fn\", [params...], body] or [\"fn\", [params...], body, {returns: T}]");
      _need(Array.isArray(e[1]), "fn parameters are a list");
      const params = [], seen = new Set();
      for (let p of e[1]) {
        if (p instanceof Global) p = p.name;
        let name;
        if (typeof p === "string") {
          name = _ident(p, "a parameter name");
          params.push(name);
        } else {
          _need(is_obj(p) && obj_has(p, "name") && subset(p, ["name", "type", "default"]),
            "a parameter is a name or {name, type?, default?}");
          name = _ident(obj_get(p, "name"), "a parameter name");
          const q = new Map([["name", name]]);
          for (const k of ["default", "type"]) {
            if (obj_has(p, k)) {
              q.set(k, null);
              tasks.push(["expr", obj_get(p, k), q, k]);
            }
          }
          params.push(q);
        }
        _need(name === "_" || !seen.has(name), `parameter ${name} is given twice`);
        seen.add(name);
      }
      const nw = ["fn", params, null];
      tasks.push(["expr", e[2], nw, 2]);
      if (e.length === 4) {
        _need(is_obj(e[3]) && subset(e[3], ["returns"]), "fn options are {returns: T}");
        const opts = new Map();
        if (obj_has(e[3], "returns")) {
          opts.set("returns", null);
          tasks.push(["expr", obj_get(e[3], "returns"), opts, "returns"]);
        }
        nw.push(opts);
      }
      return nw;
    }
    if (h === "match") {
      _need(e.length >= 3, "match is [\"match\", expr, [pattern, body]...] with at least one arm");
      const nw = ["match", null];
      tasks.push(["expr", e[1], nw, 1]);
      for (const arm of e.slice(2)) {
        _need(Array.isArray(arm) && arm.length === 2, "a match arm is [pattern, body]");
        const a = [null, null];
        tasks.push(["pat", arm[0], a, 0]);
        tasks.push(["expr", arm[1], a, 1]);
        nw.push(a);
      }
      return nw;
    }
    throw new CoreError("internal: special " + h);
  }

  function _pat(p, tasks) {
    if (p instanceof Global) p = p.name;
    if (p === null || typeof p === "boolean") return p;
    if (typeof p === "number") return _num(p);
    if (typeof p === "string") return _ident(p, "a pattern name");
    if (is_obj(p)) return _record(p, tasks, "pat");
    _need(Array.isArray(p) && p.length && typeof p[0] === "string" && PATTERN_HEADS.has(p[0]),
      "a pattern is a name, _, a literal, [\"quote\", d], [\"list\", p...], {k: p}, [\"tag\", name, p?], " +
      "[\"check\", T, p] or [\"as\", name, p]");
    const h = p[0];
    if (h === "quote") {
      _need(p.length === 2, "a quote pattern takes one datum");
      const nw = ["quote", null];
      tasks.push(["data", p[1], nw, 1]);
      return nw;
    }
    if (h === "list") {
      const nw = ["list"].concat(new Array(p.length - 1).fill(null));
      for (let i = 1; i < p.length; i++) tasks.push(["pat", p[i], nw, i]);
      return nw;
    }
    if (h === "tag") {
      _need(p.length === 2 || p.length === 3, "a tag pattern is [\"tag\", name] or [\"tag\", name, pattern]");
      _need(typeof p[1] === "string" && p[1] !== "", "a tag name is a non-empty string");
      _key(p[1]);
      const nw = p.length === 3 ? ["tag", p[1], null] : ["tag", p[1]];
      if (p.length === 3) tasks.push(["pat", p[2], nw, 2]);
      return nw;
    }
    if (h === "check") {
      _need(p.length === 3, "a check pattern is [\"check\", type, pattern]");
      const nw = ["check", null, null];
      tasks.push(["expr", p[1], nw, 1]);
      tasks.push(["pat", p[2], nw, 2]);
      return nw;
    }
    _need(p.length === 3, "an as pattern is [\"as\", name, pattern]");
    _ident(p[1], "a pattern name");
    _need(p[1] !== "_", "as needs a name");
    const nw = ["as", p[1], null];
    tasks.push(["pat", p[2], nw, 2]);
    return nw;
  }

  function pattern_names(p) {
    /* The names a (prepared) pattern binds, in order; also checks none is bound twice. */
    const names = [], work = [p];
    while (work.length) {
      const q = work.pop();
      if (typeof q === "string") {
        if (q !== "_") names.push(q);
      } else if (q instanceof Map) {
        const vs = Array.from(q.values());
        for (let i = vs.length - 1; i >= 0; i--) work.push(vs[i]);
      } else if (Array.isArray(q)) {
        const h = q[0];
        if (h === "list") {
          for (let i = q.length - 1; i >= 1; i--) work.push(q[i]);
        } else if (h === "tag" && q.length === 3) work.push(q[2]);
        else if (h === "check") work.push(q[2]);
        else if (h === "as") {
          names.push(q[1]);
          work.push(q[2]);
        }
      }
    }
    if (names.length !== new Set(names).size) throw new CoreError("a name is bound twice in one pattern");
    return names;
  }

  function param_name(p) { return typeof p === "string" ? p : p.get("name"); }

  // ----------------------------------------------------------------------------------------------- scope walking

  const FORBIDDEN = Object.freeze({ toString() { return "FORBIDDEN"; } });   // a parameter a type/default may not read

  function _walk(root, bound, on_ident) {
    /* Visit every identifier of a prepared expression with its innermost binder: on_ident(holder, slot, name,
       binder) where binder is null (free), true (bound) or FORBIDDEN. A Global counts as its name. Linear in the
       size of the AST: scopes are a stack of live binders per name, entered and left through markers on the work
       stack. */
    const live = new Map();
    const enter = (names, tag = true) => {
      for (const n of names) {
        let s = live.get(n);
        if (s === undefined) live.set(n, s = []);
        s.push(tag);
      }
    };
    const leave = names => { for (const n of names) live.get(n).pop(); };
    enter(bound, true);
    const box = [root];
    const work = [["node", box, 0]];
    while (work.length) {
      const task = work.pop();
      const k = task[0];
      if (k === "enter") { enter(task[1], task[2]); continue; }
      if (k === "leave") { leave(task[1]); continue; }
      if (k === "bind") { const s = live.get(task[1]); s[s.length - 1] = true; continue; }
      const holder = task[1], slot = task[2];
      const e = holder instanceof Map ? holder.get(slot) : holder[slot];
      if (typeof e === "string" || e instanceof Global) {
        const name = typeof e === "string" ? e : e.name;
        const stack = live.get(name);
        on_ident(holder, slot, name, stack && stack.length ? stack[stack.length - 1] : null);
      } else if (e instanceof Map) {
        const ks = Array.from(e.keys());
        for (let i = ks.length - 1; i >= 0; i--) work.push(["node", e, ks[i]]);
      } else if (Array.isArray(e)) {
        const h = e[0];
        if (h === "quote") continue;
        if (h === "if") {
          for (const i of [3, 2, 1]) work.push(["node", e, i]);
        } else if (h === "let") {
          const names = Array.from(e[1].keys());
          work.push(["leave", names], ["node", e, 2], ["enter", names, true]);
          for (let i = names.length - 1; i >= 0; i--) work.push(["node", e[1], names[i]]);
        } else if (h === "letrec") {
          const names = Array.from(e[1].keys());
          work.push(["leave", names], ["node", e, 2]);
          for (let i = names.length - 1; i >= 0; i--) work.push(["node", e[1], names[i]]);
          work.push(["enter", names, true]);
        } else if (h === "fn") {
          // every parameter starts FORBIDDEN (a type/default may not read itself or a later one); binding
          // parameter i turns its entry into an ordinary binder. Linear in the number of parameters.
          const names = e[1].map(param_name);
          const real = names.filter(n => n !== "_");
          const seq = [["enter", real, FORBIDDEN]];
          e[1].forEach((p, i) => {
            if (p instanceof Map) {
              for (const kk of ["default", "type"]) if (p.has(kk)) seq.push(["node", p, kk]);
            }
            if (names[i] !== "_") seq.push(["bind", names[i]]);
          });
          seq.push(["node", e, 2]);
          if (e.length === 4 && e[3].has("returns")) seq.push(["node", e[3], "returns"]);
          seq.push(["leave", real]);
          for (let i = seq.length - 1; i >= 0; i--) work.push(seq[i]);
        } else if (h === "match") {
          const seq = [["node", e, 1]];
          for (const arm of e.slice(2)) {
            const names = pattern_names(arm[0]);
            for (const [hd, sl] of _pattern_slots(arm[0])) seq.push(["node", hd, sl]);
            seq.push(["enter", names, true], ["node", arm, 1], ["leave", names]);
          }
          for (let i = seq.length - 1; i >= 0; i--) work.push(seq[i]);
        } else {
          for (let i = e.length - 1; i >= 0; i--) work.push(["node", e, i]);
        }
      }
    }
    return box[0];
  }

  function free_vars(e, bound = []) {
    /* The identifiers (names, as strings) a prepared expression reads that are not bound inside it (or in
       `bound`). A Set. */
    const out = new Set();
    _walk(e, bound, (holder, slot, name, binder) => {
      if (binder === null && name !== "_") out.add(name);
    });
    return out;
  }

  function _mark_globals(root, bound) {
    /* Replace, in place, every identifier no enclosing binder binds by a Global; refuse a parameter type or
       default that reads its own parameter or a later one. */
    return _walk(root, bound, (holder, slot, name, binder) => {
      if (binder === null) set_slot(holder, slot, new Global(name));
      else if (binder === FORBIDDEN)
        throw new CoreError(`a parameter's type or default reads ${name}, which is not an earlier parameter`);
    });
  }

  function _pattern_slots(p) {
    /* [holder, slot] of each type expression inside a pattern's check sub-patterns. */
    const out = [], work = [p];
    while (work.length) {
      const q = work.pop();
      if (q instanceof Map) {
        for (const v of q.values()) work.push(v);
      } else if (Array.isArray(q)) {
        const h = q[0];
        if (h === "list") {
          for (let i = 1; i < q.length; i++) work.push(q[i]);
        } else if (h === "tag" && q.length === 3) work.push(q[2]);
        else if (h === "check") {
          out.push([q, 1]);
          work.push(q[2]);
        } else if (h === "as") work.push(q[2]);
      }
    }
    out.reverse();
    return out;
  }

  function load_program(j) {
    /* A program envelope {"lisse": 1, "expr": E} -> the prepared expression. Throws CoreError. */
    _need(is_obj(j) && obj_has(j, "lisse"), "a program is {\"lisse\": version, \"expr\": expression}");
    const v = obj_get(j, "lisse");
    _need(typeof v === "number" && Number.isInteger(v) && v === VERSION,
      `unsupported canonical version ${repr(v)} (this evaluator reads ${VERSION})`);
    const ks = obj_keys(j);
    _need(ks.length === 2 && ks.includes("lisse") && ks.includes("expr"),
      "a program is {\"lisse\": version, \"expr\": expression}");
    return prepare(obj_get(j, "expr"));
  }

  L.core = {
    VERSION, SPECIAL, PATTERN_HEADS, CoreError, Global, STD_PREFIX, _ident, _key, _num, prepare, _data, _sorted_keys,
    _record, _expr, _need, _special, _pat, pattern_names, param_name, FORBIDDEN, _walk, free_vars, _mark_globals,
    _pattern_slots, load_program, SAFE,
    // JS helpers: reading input JSON objects that may be Maps or plain objects
    is_obj, obj_keys, obj_get, obj_has, repr,
  };
})();
