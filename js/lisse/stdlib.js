/* The standard library's native functions and the standard computational dictionaries (spec/stdlib.md).
 * Mirrors lisse/stdlib.py name for name (see js/README.md).
 *
 * Each native has named parameters (so `@` binds them and `sig` shows them). A native that calls Lisse functions is a
 * generator (function*) yielding Call requests to the machine (see machine.js), so it never re-enters the host stack.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NONE, NOPAY, ABSENT, Closure, Native, Partial, Extension, Pure, describe, is_num, is_int, norm, equal,
    numstr, quote, SAFE, cp_compare } = L.values;
  const { Call, Eval, TailCall, Env, fn_name, make_closure } = L.machine;
  const { prepare, free_vars } = L.core;
  const T = L.types;

  const LIB = new Map();          // name -> Native (or a plain value, e.g. none)

  const GeneratorFunction = Object.getPrototypeOf(function* () {}).constructor;
  function is_generator_function(fn) { return fn instanceof GeneratorFunction; }

  function native(name, params = "", rest = false) {
    /* Register a native. params: space-separated names; a leading ? marks an optional one. */
    const spec = [];
    for (const p of params.split(/\s+/)) {
      if (p) spec.push([p.replace(/^\?+/, ""), !p.startsWith("?")]);
    }
    return function deco(fn) {
      LIB.set(name, new Native(name, spec, fn, is_generator_function(fn), rest));
      return fn;
    };
  }

  // ----------------------------------------------------------------------------------------------- JS helpers
  // Python duck typing (hasattr / getattr) on a value of any kind.
  function method(v, name) {
    if (v === null || v === undefined || (typeof v !== "object" && typeof v !== "function")) return null;
    const m = v[name];
    return typeof m === "function" ? m : null;
  }
  function rec_get(d, k) { return d.has(k) ? d.get(k) : null; }   // Python's d.get(k) (None when missing)
  function sorted_strs(it) { return Array.from(it).sort(cp_compare); }
  function sorted_map(m) {           // dict(sorted(m.items()))
    const out = new Map();
    for (const k of sorted_strs(m.keys())) out.set(k, m.get(k));
    return out;
  }
  function intersect(xs, names) {    // free_vars(e) & names
    const out = new Set();
    for (const x of xs) if (names.has(x)) out.add(x);
    return out;
  }
  function env_of(names, bound) {    // {d: bound[d] for d in deps}
    const vs = new Map();
    for (const d of names) vs.set(d, bound.get(d));
    return vs;
  }

  // Strings are code-point sequences (Python str), JS strings UTF-16; Lisse strings are well-formed.
  const HAS_SURROGATE = /[\uD800-\uDFFF]/;
  function cp_len(s) {
    if (!HAS_SURROGATE.test(s)) return s.length;
    let n = 0;
    for (const _ of s) n++;          // eslint-disable-line no-unused-vars
    return n;
  }
  function cp_at(s, i) {
    if (!HAS_SURROGATE.test(s)) return s[i];
    let j = 0;
    for (const c of s) {
      if (j === i) return c;
      j++;
    }
    return undefined;
  }
  function num_cmp(a, b) { return a < b ? -1 : a > b ? 1 : 0; }
  function key_cmp(a, b) {           // the order Python's sorted() gives: numbers by value, strings by code point
    return typeof a === "string" ? cp_compare(a, b) : num_cmp(a, b);
  }

  // ------------------------------------------------------------------------------------------------------- helpers

  function _list(name, v) {
    if (!Array.isArray(v)) throw new Fault("type", `${name}: expected a List, got ${describe(v)}`);
    return v;
  }

  function _str(name, v) {
    if (typeof v !== "string") throw new Fault("type", `${name}: expected a Str, got ${describe(v)}`);
    return v;
  }

  function _rec(name, v) {
    if (!(v instanceof Map)) throw new Fault("type", `${name}: expected a Record, got ${describe(v)}`);
    return v;
  }

  function _num(name, v) {
    if (!is_num(v)) throw new Fault("type", `${name}: expected a Num, got ${describe(v)}`);
    return v;
  }

  function _nat(name, v) {
    if (!is_int(v) || v < 0) throw new Fault("type", `${name}: expected a non-negative Int, got ${describe(v)}`);
    return v;
  }

  function is_fn(v) {
    return v instanceof Closure || v instanceof Native || v instanceof Partial || method(v, "apply") !== null;
  }

  function _fn(name, v) {
    if (!is_fn(v)) throw new Fault("type", `${name}: expected a function, got ${describe(v)}`);
    return v;
  }

  function _pred(name, r) {
    if (r !== true && r !== false) throw new Fault("type", `${name}: the function must give a Bool, got ${describe(r)}`);
    return r;
  }

  function _sort_keys(name, keys) {
    if (keys.length && !(keys.every(k => is_num(k)) || keys.every(k => typeof k === "string")))
      throw new Fault("type", `${name}: keys must be all numbers or all strings`);
  }

  function _opt(v) {
    return v === NOPAY ? NONE : new Tagged("some", v);
  }

  // ------------------------------------------------------------------------------------------------ arithmetic

  function arith(op, a, b) {
    if (op === "add") {
      if (typeof a === "string" && typeof b === "string") return a + b;
      if (Array.isArray(a) && Array.isArray(b)) return a.concat(b);
    }
    if (!(is_num(a) && is_num(b))) {
      if (op === "add")
        throw new Fault("type", `add: expected two numbers, strings or lists, got ${describe(a)} and ${describe(b)}`);
      throw new Fault("type", `${op}: expected two numbers, got ${describe(a)} and ${describe(b)}`);
    }
    if ((op === "div" || op === "mod") && b === 0) throw new Fault("div_zero", "division by zero");
    // Python computes exactly on ints and with one IEEE operation otherwise; on operands within ±SAFE (ints) or
    // doubles, one IEEE operation gives the same value wherever the result is within ±SAFE, and a value past it
    // either way (rounding is monotonic and 2^53 is a double), which is the fault overflow below.
    let r;
    if (op === "add") r = a + b;
    else if (op === "sub") r = a - b;
    else if (op === "mul") r = a * b;
    else if (op === "div") r = a / b;
    else if (is_int(a) && is_int(b)) {
      r = Math.abs(a) % Math.abs(b);
      r = a < 0 ? -r : r;
    } else r = a % b;              // math.fmod: JS % on doubles is the exact fmod
    if (!(-SAFE <= r && r <= SAFE)) throw new Fault("overflow", "number overflow");
    return norm(r);
  }

  for (const op of ["add", "sub", "mul", "div", "mod"]) native(op, "a b")((a, b) => arith(op, a, b));

  native("neg", "x")(function b_neg(x) {
    if (!is_num(x)) throw new Fault("type", `neg: expected a number, got ${describe(x)}`);
    return x !== 0 ? norm(-x) : 0;
  });

  native("not", "x")(function b_not(x) {
    if (x !== true && x !== false) throw new Fault("type", `not: expected a Bool, got ${describe(x)}`);
    return !x;
  });

  function compare(op, a, b) {
    let c;
    if (is_num(a) && is_num(b)) c = num_cmp(a, b);
    else if (typeof a === "string" && typeof b === "string") c = cp_compare(a, b);
    else throw new Fault("type", `${op}: expected two numbers or two strings, got ${describe(a)} and ${describe(b)}`);
    return { lt: c < 0, lte: c <= 0, gt: c > 0, gte: c >= 0 }[op];
  }

  for (const op of ["lt", "lte", "gt", "gte"]) native(op, "a b")((a, b) => compare(op, a, b));

  native("eq", "a b")((a, b) => equal(a, b));
  native("neq", "a b")((a, b) => !equal(a, b));

  // ------------------------------------------------------------------------------------------- data construction

  native("list", "", true)(function b_list(items) {
    return items;
  });

  native("tag", "name ?value")(function b_tag(name, value) {
    if (typeof name !== "string" || name === "") throw new Fault("type", `tag: the name is a non-empty Str, got ${describe(name)}`);
    return new Tagged(name, value);
  });

  native("is_tag", "value name")(function b_is_tag(value, name) {
    _str("is_tag", name);
    return value instanceof Tagged && value.tag === name;
  });

  for (const [t, p] of [["some", "value"], ["ok", "value"], ["err", "error"], ["known", "value"], ["unknown", "reason"]])
    native(t, p)(v => new Tagged(t, v));
  LIB.set("none", NONE);

  // ------------------------------------------------------------------------------------------------------ access

  const MISSING = Object.freeze({ MISSING: true });

  function index(v, i, soft = false) {
    /* v[i] / v.i: a record field, a list element or a string's code point. */
    if (v instanceof Map) {
      if (typeof i !== "string") throw new Fault("type", `a record key is a string, got ${describe(i)}`);
      if (v.has(i)) return v.get(i);
      if (soft) return MISSING;
      throw new Fault("no_field", `no field ${quote(i)}` + (v.size ? ` (has ${sorted_strs(v.keys()).slice(0, 10).join(", ")})` : ""));
    }
    if (Array.isArray(v) || typeof v === "string") {
      if (!is_int(i)) throw new Fault("type", `an index is an integer, got ${describe(i)}`);
      const n = Array.isArray(v) ? v.length : cp_len(v);
      if (0 <= i && i < n) return Array.isArray(v) ? v[i] : cp_at(v, i);
      if (soft) return MISSING;
      throw new Fault("index", `index ${i} out of range (length ${n})`);
    }
    const getter = method(v, "member");
    if (getter !== null && typeof i === "string") {
      const r = getter.call(v, i);
      if (r !== MISSING) return r;
      if (soft) return MISSING;
      throw new Fault("no_field", `${describe(v)} has no member ${quote(i)}`);
    }
    if (v instanceof Tagged) throw new Fault("type", `field ${quote(i)} of ${describe(v)}: use match, ?. or ??`);
    throw new Fault("type", `field ${quote(i)} of ${describe(v)}`);
  }

  native("get", "value key")(function b_get(value, key) {
    return index(value, key);
  });

  function _get_opt(v, k) {
    if (v === null) return NONE;
    const r = index(v, k, true);
    return r === MISSING ? NONE : new Tagged("some", r);
  }

  native("get_opt", "value key")(function b_get_opt(value, key) {
    /* value?.key: on a plain value or an Option, an Option (some(field) / none); on Known and Result it maps inside
     * the context; none, null, unknown and err pass through. */
    const c = value instanceof Tagged ? context_name(value) : null;
    if (c === null) return _get_opt(value, key);
    if (value.tag === "none" || value.tag === "unknown" || value.tag === "err") return value;
    if (value.tag === "some") return _get_opt(value.value, key);
    return new Tagged(value.tag, _get_opt(value.value, key));
  });

  native("or_else", "value default")(function b_or_else(value, default_) {
    /* value ?? default (default is a zero-argument function, called only when needed). */
    if (value === null) return new TailCall(default_, []);
    if (value instanceof Tagged && context_name(value) !== null) {
      if (value.tag === "none" || value.tag === "unknown" || value.tag === "err") return new TailCall(default_, []);
      return value.value;
    }
    return value;
  });

  // ---------------------------------------------------------------------------------------- functions and partials

  function params_of(f) {
    /* [[name, required]] of a function's still-unbound named parameters. */
    if (f instanceof Closure) return f.params.filter(p => p.name !== "_").map(p => [p.name, p.default === ABSENT]);
    if (f instanceof Native) return f.params.map(p => [p[0], p[1]]);
    if (f instanceof Partial) return params_of(f.fn).filter(([n]) => !f.bound.has(n));
    const ps = method(f, "params_of");
    if (ps !== null) return ps.call(f);
    if (method(f, "apply") !== null) return [];
    throw new Fault("type", `expected a function, got ${describe(f)}`);
  }

  native("bind", "fn values")(function* b_bind(fn, values) {
    /* fn @ values: bind named parameters; never calls fn. A bound value is checked now against its parameter's
     * type when that type's dependencies (earlier parameters) are all bound; otherwise when the function is called. */
    _fn("bind", fn);
    _rec("bind", values);
    if (!values.size) return fn;
    const [base, bound] = fn instanceof Partial ? [fn.fn, new Map(fn.bound)] : [fn, new Map()];
    const open_names = new Set(params_of(fn).map(([n]) => n));
    // a composite operation with no declared input takes any record (spec/extension.md §4.2): any field binds
    const any_field = !!(base && base.open_record) && base.input === null;
    for (const k of values.keys()) {
      if (bound.has(k)) throw new Fault("rebind", `${quote(k)} is already bound`);
      if (!open_names.has(k) && !any_field) {
        const have = params_of(fn).map(([n]) => n).join(", ") || "none";
        throw new Fault("arg", `${fn_name(fn)} has no parameter ${quote(k)} (parameters: ${have})`);
      }
    }
    for (const [k, v] of values) bound.set(k, v);
    if (base instanceof Closure) {
      // In parameter order, so a type's dependencies are seen with their checked values. A parameter is settled
      // once bound and checked (or untyped); a type is evaluated only when its dependencies are all settled.
      const names = new Set(base.params.filter(p => p.name !== "_").map(p => p.name));
      const settled = new Set(), checked = new Set(values.keys());   // checked: bound in, or checked during, this call
      for (const p of base.params) {
        if (!bound.has(p.name)) continue;
        if (p.type === ABSENT) {
          settled.add(p.name);
          continue;
        }
        const deps = intersect(free_vars(p.type), names);
        if (![...deps].every(d => settled.has(d))) continue;
        if (values.has(p.name) || [...deps].some(d => checked.has(d))) {
          const t = yield new Eval(p.type, new Env(env_of(deps, bound), base.env));
          bound.set(p.name, yield new Call(T.CHECK, [bound.get(p.name), t, `parameter ${p.name}`]));
          checked.add(p.name);
        }
        settled.add(p.name);
      }
    } else if (method(base, "field_types") !== null) {     // a host command: its parameters are its input record's fields
      const types = base.field_types();
      for (const k of sorted_strs(values.keys()))
        bound.set(k, yield new Call(T.CHECK, [bound.get(k), types.get(k), `${base.name}: ${k}`]));
    } else if (base && base.open_record && base.input !== null) {     // a composite with a declared input
      const types = base.input.args[0];
      for (const k of sorted_strs(values.keys()))
        bound.set(k, yield new Call(T.CHECK, [bound.get(k), types.get(k), `${base.name}: ${k}`]));
    } else if (base instanceof T.Contracted) {
      const names = base.params_of().map(([n]) => n);
      const ks = [...values.keys()].sort((a, b) => names.indexOf(a) - names.indexOf(b));
      for (const k of ks)
        bound.set(k, yield new Call(T.CHECK, [bound.get(k), base.type.args[0][names.indexOf(k)],
          `${base.label}: parameter ${k}`]));
    }
    return new Partial(base, sorted_map(bound));
  });

  native("id", "x")(function b_id(x) {
    return x;
  });

  const _COMPOSE = prepare(["fn", ["x"], ["f", ["g", "x"]]], ["f", "g"]);

  native("compose", "f g")(function b_compose(f, g) {
    _fn("compose", f), _fn("compose", g);
    return make_closure(_COMPOSE, new Env(new Map([["f", f], ["g", g]]), null));
  });

  const ATTEMPT_HOOKS = new Map();   // value class -> (value -> result)

  native("attempt", "action")(function* b_attempt(action) {
    /* attempt(() => e): ok(value), or err({code, message}) for a catchable fault. attempt(plan): a plan whose
     * failures, when it runs, become err(...) (Extension<Result>). */
    const hook = action !== null && action !== undefined ? ATTEMPT_HOOKS.get(action.constructor) : undefined;
    if (hook !== undefined) return hook(action);
    _fn("attempt", action);
    let v;
    try {
      v = yield new Call(action, []);
    } catch (f) {
      if (!(f instanceof Fault) || f.fatal) throw f;
      return new Tagged("err", f.as_record());
    }
    return new Tagged("ok", v);
  });

  const RESERVED = new Set(["denied"]);   // with values.FATAL: codes only the host and the interpreter raise

  native("fail", "error")(function b_fail(error) {
    /* fail({code, message?}): raise a catchable fault with that code, marked origin "program" (attempt gives
     * err({code, message, origin: "program"})). The host's reserved codes (denied, the fatal ones) are the fault
     * arg. Other fields (an origin caught by attempt) are ignored. spec/composition.md §7.1. */
    if (!(error instanceof Map))
      throw new Fault("type", `fail: expected a record {code: Str, message?: Str}, got ${describe(error)}`);
    const code = error.has("code") ? error.get("code") : undefined;
    const message = error.has("message") ? error.get("message") : "";
    if (typeof code !== "string")
      throw new Fault("type", `fail: the code is a Str, got ${code === undefined ? "none" : describe(code)}`);
    if (typeof message !== "string") throw new Fault("type", `fail: the message is a Str, got ${describe(message)}`);
    if (!code) throw new Fault("arg", "fail: the code is a non-empty Str");
    if (RESERVED.has(code) || L.values.FATAL.has(code)) throw new Fault("arg", `fail: ${quote(code)} is reserved for the host`);
    throw new Fault(code, message, "program");
  });

  // ----------------------------------------------------------------------------------- computational dictionaries

  const TAG_CONTEXT = new Map([["some", "Option"], ["none", "Option"], ["ok", "Result"], ["err", "Result"],
    ["known", "Known"], ["unknown", "Known"]]);
  const SUCCESS = new Map([["Option", "some"], ["Result", "ok"], ["Known", "known"]]);
  const CONTEXT_OF = [];          // extra (value -> context name or null) rules, e.g. plans
  const DICTS = new Map();        // context name -> the dictionary record
  const DICT_NAMES = new Map();   // dictionary (by identity) -> name, for messages

  function context_name(v) {
    if (Array.isArray(v)) return "List";
    if (v instanceof Tagged) {
      const c = TAG_CONTEXT.get(v.tag);        // only well-formed variants are computations
      if (c !== undefined && v.has_value === (v.tag !== "none")) return c;
      return null;
    }
    for (const rule of CONTEXT_OF) {
      const c = rule(v);
      if (c !== null && c !== undefined) return c;
    }
    return null;
  }

  function need(v, ctx, what) {
    const c = context_name(v);
    if (c === null) {
      if (what === "do: a statement")
        throw new Fault("context", `a statement in a do block must be a computation, got ${describe(v)}: use let`);
      throw new Fault("context", `${what}: expected a computation` + (ctx ? ` in ${ctx}` : "") + `, got ${describe(v)}`);
    }
    if (ctx !== null && c !== ctx) throw new Fault("context", `${what}: a ${c} where a ${ctx} was expected (convert it explicitly)`);
    return c;
  }

  function resolve(v, ctx, what) {
    /* v as a computation of the standard dictionary ctx: a Pure becomes ctx's pure, anything else is checked. */
    if (v instanceof Pure) return DICTS.get(ctx).get("pure").impl(v.value);
    need(v, ctx, what);
    return v;
  }

  function dict_name(d) {
    return DICT_NAMES.has(d) ? DICT_NAMES.get(d) : "this dictionary";
  }

  function _tagged_dict(name) {
    const s = SUCCESS.get(name);

    function pure(value) {
      return new Tagged(s, value);
    }

    function* map_(m, f) {
      m = resolve(m, name, `${name}.map`);
      if (m.tag !== s) return m;
      const r = yield new Call(f, [m.value]);
      return new Tagged(s, r);
    }

    function* flat_map(m, f) {
      m = resolve(m, name, `${name}.flat_map`);
      if (m.tag !== s) return m;
      let r = yield new Call(f, [m.value]);
      r = resolve(r, name, `${name}.flat_map's function result`);
      return r;
    }

    function product(a, b) {
      a = resolve(a, name, `${name}.product`);
      b = resolve(b, name, `${name}.product`);
      if (a.tag !== s) return a;
      if (b.tag !== s) return b;
      return new Tagged(s, [a.value, b.value]);
    }

    function* apply(mf, mx) {
      const r = product(mf, mx);
      if (r.tag !== s) return r;
      const y = yield new Call(r.value[0], [r.value[1]]);
      return new Tagged(s, y);
    }

    function has(value) {
      return context_name(value) === name || value instanceof Pure;
    }
    return { pure, map: map_, flat_map, product, apply, has };
  }

  function _list_dict() {
    function pure(value) {
      return [value];
    }

    function* map_(m, f) {
      m = resolve(m, "List", "List.map");
      const out = [];
      for (const x of m) out.push(yield new Call(f, [x]));
      return out;
    }

    function* flat_map(m, f) {
      m = resolve(m, "List", "List.flat_map");
      const out = [];
      for (const x of m) {
        let r = yield new Call(f, [x]);
        r = resolve(r, "List", "List.flat_map's function result");
        for (const y of r) out.push(y);
      }
      return out;
    }

    function* product(a, b) {
      a = resolve(a, "List", "List.product");
      b = resolve(b, "List", "List.product");
      const out = [];
      for (const x of a) {
        for (const y of b) {
          out.push([x, y]);
          if (out.length % TICK_EVERY === 0) yield new Call(_TICK, []);
        }
      }
      return out;
    }

    function* apply(mf, mx) {
      mf = resolve(mf, "List", "List.apply");
      mx = resolve(mx, "List", "List.apply");
      const out = [];
      for (const f of mf) for (const x of mx) out.push(yield new Call(f, [x]));
      return out;
    }

    function has(value) {
      return Array.isArray(value) || value instanceof Pure;
    }
    return { pure, map: map_, flat_map, product, apply, has };
  }

  const _DICT_PARAMS = { pure: "value", map: "m f", flat_map: "m f", product: "a b", apply: "mf mx", has: "value" };

  function js_param_names(fn) {
    /* inspect.signature(fn).parameters for a plain JS function: its declared parameter names. */
    const src = Function.prototype.toString.call(fn);
    const m = /^[^(]*\(([^)]*)\)/.exec(src) || /^\s*(?:async\s*)?([A-Za-z_$][\w$]*)\s*=>/.exec(src);
    if (!m) return [];
    return m[1].split(",").map(p => p.replace(/=.*$/s, "").trim()).filter(p => p);
  }

  function register_dict(name, impls) {
    const d = new Map();
    for (const op of sorted_strs(Object.keys(impls))) {
      const fn = impls[op];
      const spec = Object.prototype.hasOwnProperty.call(_DICT_PARAMS, op)
        ? _DICT_PARAMS[op].split(" ").filter(p => p).map(p => [p, true])
        : js_param_names(fn).map(p => [p, true]);
      d.set(op, new Native(`${name}.${op}`, spec, fn, is_generator_function(fn)));
    }
    DICTS.set(name, d);
    DICT_NAMES.set(d, name);
    LIB.set(name, d);
    return d;
  }

  function _plan_dict() {
    /* Extension: each operation builds a node; nothing runs until a host executes the plan (spec/effects.md). */
    function pure(value) {
      return new Extension(["pure", value]);
    }

    function map_(m, f) {
      m = resolve(m, "Extension", "Extension.map");
      return new Extension(["map", m, _fn("Extension.map", f)]);
    }

    function flat_map(m, f) {
      m = resolve(m, "Extension", "Extension.flat_map");
      return new Extension(["bind", m, _fn("Extension.flat_map", f)]);
    }

    function product(a, b) {
      a = resolve(a, "Extension", "Extension.product");
      b = resolve(b, "Extension", "Extension.product");
      return new Extension(["all", [a, b]]);
    }

    function sequence(ms) {
      if (!Array.isArray(ms)) throw new Fault("type", `Extension.sequence: expected a list of plans, got ${describe(ms)}`);
      return new Extension(["all", ms.map(m => resolve(m, "Extension", "Extension.sequence"))]);
    }

    function has(value) {
      return value instanceof Extension || value instanceof Pure;
    }

    /* m, run under the current context intersected with policy (a Request -> Decision function): it can only remove
       authority (spec/extension.md §3). */
    function restrict(policy, m) {
      m = resolve(m, "Extension", "Extension.restrict");
      return new Extension(["restrict", _fn("Extension.restrict", policy), m]);
    }

    /* m, run in an elevated scope if the host approves it when execution reaches it: ask becomes allowed, deny
       stays denied; the scope ends with m. */
    function sudo(m) {
      m = resolve(m, "Extension", "Extension.sudo");
      return new Extension(["sudo", m]);
    }
    return { pure, map: map_, flat_map, product, sequence, has, restrict, sudo };
  }

  _DICT_PARAMS.sequence = "ms";
  _DICT_PARAMS.restrict = "policy m";
  _DICT_PARAMS.sudo = "m";
  CONTEXT_OF.push(v => (v instanceof Extension ? "Extension" : null));
  ATTEMPT_HOOKS.set(Extension, p => new Extension(["attempt", p]));      // attempt(plan): Extension<Result>, failures caught when run

  for (const n of ["Option", "Result", "Known"]) register_dict(n, _tagged_dict(n));
  register_dict("List", _list_dict());
  register_dict("Extension", _plan_dict());

  function dict_of(ctx, what) {
    /* A dictionary argument: a record with the operations (a standard one or a user's). */
    if (ctx instanceof Map) return ctx;
    const getter = method(ctx, "dictionary");
    if (getter !== null) return getter.call(ctx);
    throw new Fault("type", `${what}: expected a computational dictionary (Option, Result, Known, List, Extension or a ` +
      `record of operations), got ${describe(ctx)}`);
  }

  const PRELUDE_PUBLIC = new Set();  // names the prelude added to LIB
  const PRELUDE = new Map();         // private prelude functions (lisse/prelude.lis), filled in by init.js
  const DERIVABLE = { map: ["flat_map", "pure"], product: ["flat_map"], apply: ["flat_map"] };

  function _own(d, op) {
    /* The dictionary's own operation op (null counts as absent); a non-function is the fault `context`. */
    const f = rec_get(d, op);
    if (f !== null && !is_fn(f)) throw new Fault("context", `${dict_name(d)}'s ${op} is not a function (${describe(f)})`);
    return f;
  }

  function _op(d, op, what) {
    /* A dictionary's operation, or one derived: apply from product and map (natively, so a malformed product is a
     * `context` fault), sequence natively, the rest from pure and flat_map (prelude). */
    const f = _own(d, op);
    if (f !== null) return f;
    if (op === "apply" && rec_get(d, "product") !== null) return new Partial(_APPLY_VIA_PRODUCT, new Map([["d", d]]));
    if (op === "sequence") return new Partial(LIB.get("sequence"), new Map([["ctx", d]]));
    const needs = Object.prototype.hasOwnProperty.call(DERIVABLE, op) ? DERIVABLE[op] : null;
    if (needs && needs.every(n => d.has(n)) && (d.has("map") || d.has("pure")) && PRELUDE.size)
      return new Partial(PRELUDE.get("derive_" + op), new Map([["d", d]]));
    throw new Fault("context", `${what}: ${dict_name(d)} has no ${op}` +
      (needs ? " (and no pure and flat_map to derive it from)" : ""));
  }

  native("operation", "ctx name")(function b_operation(ctx, name) {
    /* A dictionary's operation by name, derived from pure and flat_map when the dictionary has none. */
    if (typeof name !== "string") throw new Fault("type", `operation: the name is a Str, got ${describe(name)}`);
    return _op(dict_of(ctx, "operation"), name, "operation");
  });

  function context_dict(v, what) {
    return DICTS.get(need(v, null, what));
  }

  native("context_of", "value")(function b_context_of(value) {
    const c = context_name(value);
    return c === null ? null : DICTS.get(c);
  });

  native("context_for", "value")(function b_context_for(value) {
    /* The dictionary of a computation (the first one bound in a do block fixes the block's context). */
    if (value instanceof Pure)
      throw new Fault("context", "do: the first computation bound has no context yet (traverse or sequence of an empty " +
        "list): name the block's, do Extension { ... }, or pass it, traverse(xs, f, Extension)");
    return context_dict(value, "do: a statement");
  });

  native("in_context", "ctx value")(function* b_in_context(ctx, value) {
    /* value, checked to be a computation of ctx when ctx can tell (a final `<- e` in a do block). */
    const d = dict_of(ctx, "do");
    if (value instanceof Pure) return new TailCall(_op(d, "pure", "do"), [value.value]);
    const has = rec_get(d, "has");
    if (has === null) return value;
    const ok = yield new Call(has, [value]);
    if (ok !== true && ok !== false) throw new Fault("type", `do: ${dict_name(d)}'s has must give a Bool, got ${describe(ok)}`);
    if (ok !== true) throw new Fault("context", `do: a ${context_name(value) || describe(value)} where a ${dict_name(d)} was expected`);
    return value;
  });

  native("as_dictionary", "ctx")(function b_as_dictionary(ctx) {
    /* ctx, if it is a computational dictionary (do C { ... } checks C with it). */
    dict_of(ctx, "do");
    return ctx;
  });

  native("pure", "ctx value")(function b_pure(ctx, value) {
    const d = dict_of(ctx, "pure");
    return new TailCall(_op(d, "pure", "pure"), [value]);
  });

  function* _resolved(d, vs, what) {
    /* vs with each Pure made d's pure (a generator: a user's pure is Lisse code). */
    const out = [];
    for (const v of vs) out.push(v instanceof Pure ? yield new Call(_op(d, "pure", what), [v.value]) : v);
    return out;
  }

  function _context(vs, ctx, what) {
    /* The dictionary of a generic operation: ctx when given, else that of the first argument with a context (a Pure
       has none); null when every argument is a Pure. */
    if (!(ctx === NOPAY || ctx === null)) return dict_of(ctx, what);
    for (const v of vs) if (!(v instanceof Pure)) return context_dict(v, what);
    return null;
  }

  function _generic(op, nfn) {
    return function* impl(m, f, ctx) {
      if (nfn !== null) _fn(op, f);
      const d = _context(nfn ? [m] : [m, f], ctx, op);
      if (d === null) {         // by the laws, in every context: map(pure x, f) = pure(f(x)), flat_map(pure x, f) = f(x),
        if (op === "map")       // product(pure x, pure y) = pure([x, y])
          return new Pure(yield new Call(f, [m.value]));
        if (op === "flat_map") return new TailCall(f, [m.value]);
        return new Pure([m.value, f.value]);
      }
      const args = yield* _resolved(d, [m, f], op);
      return new TailCall(_op(d, op, op), args);
    };
  }

  native("map", "m f ?ctx")(_generic("map", 1));
  native("flat_map", "m f ?ctx")(_generic("flat_map", 1));
  native("product", "a b ?ctx")(_generic("product", null));

  native("apply", "mf mx ?ctx")(function* b_apply(mf, mx, ctx) {
    const d = _context([mf, mx], ctx, "apply");
    if (d === null) return new Pure(yield new Call(mf.value, [mx.value]));       // apply(pure f, pure x) = pure(f(x))
    const args = yield* _resolved(d, [mf, mx], "apply");
    return new TailCall(_op(d, "apply", "apply"), args);
  });

  function _pair(what, v) {
    if (!Array.isArray(v) || v.length !== 2)
      throw new Fault("context", `${what}: the dictionary's product must give pairs [a, b], got ${describe(v)}`);
    return v;
  }

  function _apply_pair(pair) {
    const [f, x] = _pair("apply", pair);
    return new TailCall(f, [x]);
  }

  function _snoc(pair) {
    /* The derived sequence accumulates a chain [previous, x] (null when empty): constant work per element. */
    const [xs, x] = _pair("sequence", pair);
    if (!(xs === null || (Array.isArray(xs) && xs.length === 2)))
      throw new Fault("context", `sequence: the dictionary must carry the accumulated values, got ${describe(xs)}`);
    return [xs, x];
  }

  function _unchain(chain) {
    const out = [];
    while (chain !== null) {
      if (!Array.isArray(chain) || chain.length !== 2)
        throw new Fault("context", `sequence: the dictionary must carry the accumulated values, got ${describe(chain)}`);
      out.push(chain[1]);
      chain = chain[0];
    }
    out.reverse();
    return out;
  }

  function* _apply_via_product(d, mf, mx) {
    const pair = yield new Call(_op(d, "product", "apply"), [mf, mx]);
    return new TailCall(_op(d, "map", "apply"), [pair, _APPLY_PAIR]);
  }

  const _APPLY_PAIR = new Native("apply_pair", [["pair", true]], _apply_pair, false);
  const _SNOC = new Native("snoc", [["pair", true]], _snoc, false);
  const _UNCHAIN = new Native("unchain", [["chain", true]], _unchain, false);
  const _APPLY_VIA_PRODUCT = new Native("apply", [["d", true], ["mf", true], ["mx", true]], _apply_via_product, true);
  const _TICK = new Native("tick", [], () => null, false);
  const TICK_EVERY = 256;            // a long native loop yields to the machine this often, so `poll` can cancel it

  native("sequence", "ms ?ctx")(function* b_sequence(ms, ctx) {
    if (!Array.isArray(ms)) throw new Fault("type", `sequence: expected a list of computations, got ${describe(ms)}`);
    const d = _context(ms, ctx, "sequence");
    if (d === null) return new Pure(ms.map(m => m.value));    // no element tells the context (none, or only Pure ones)
    if (ms.some(m => m instanceof Pure)) ms = yield* _resolved(d, ms, "sequence");
    let own = !(ctx === NOPAY || ctx === null) ? _own(d, "sequence") : null;
    if (own !== null) return new TailCall(own, [ms]);
    if (!ms.length) return new TailCall(_op(d, "pure", "sequence"), [[]]);
    const name = DICT_NAMES.has(d) ? DICT_NAMES.get(d) : null;
    if (SUCCESS.has(name) || name === "List") {
      for (const m of ms) need(m, name, "sequence");
      if (name === "List") {
        let rows = [null], n = 0;           // rows as [previous, x] chains (no copying), flattened at the end
        for (const m of ms) {
          const fresh = [];
          for (const r of rows) {
            for (const x of m) {
              fresh.push([r, x]);
              n += 1;
              if (n % TICK_EVERY === 0) yield new Call(_TICK, []);
            }
          }
          rows = fresh;
        }
        return rows.map(_unchain);
      }
      const s = SUCCESS.get(name);
      for (const m of ms) if (m.tag !== s) return m;      // the first failure, left to right (as product does)
      return new Tagged(s, ms.map(m => m.value));
    }
    own = _own(d, "sequence");
    if (own !== null) return new TailCall(own, [ms]);
    // derived: fold with product and map (no dependence between elements), accumulating a chain
    let acc = yield new Call(_op(d, "pure", "sequence"), [null]);
    for (const m of ms) {
      const pair = yield new Call(_op(d, "product", "sequence"), [acc, m]);
      acc = yield new Call(_op(d, "map", "sequence"), [pair, _SNOC]);
    }
    return new TailCall(_op(d, "map", "sequence"), [acc, _UNCHAIN]);
  });

  native("traverse", "xs f ?ctx")(function* b_traverse(xs, f, ctx) {
    _fn("traverse", f);
    if (!Array.isArray(xs)) throw new Fault("type", `traverse: expected a list, got ${describe(xs)}`);
    const ms = [];
    for (const x of xs) ms.push(yield new Call(f, [x]));
    return new TailCall(LIB.get("sequence"), ctx !== NOPAY ? [ms, ctx] : [ms]);
  });

  native("to_result", "value error")(function b_to_result(value, error) {
    if (value instanceof Tagged && ["Option", "Known"].includes(context_name(value))) {
      if (value.tag === "some" || value.tag === "known") return new Tagged("ok", value.value);
      return new Tagged("err", error);
    }
    throw new Fault("type", `to_result: expected an Option or a Known, got ${describe(value)}`);
  });

  native("to_option", "value")(function b_to_option(value) {
    if (value instanceof Tagged && ["Result", "Known"].includes(context_name(value))) {
      if (value.tag === "ok" || value.tag === "known") return new Tagged("some", value.value);
      return NONE;
    }
    throw new Fault("type", `to_option: expected a Result or a Known, got ${describe(value)}`);
  });

  // ------------------------------------------------------------------------------------------------- collections

  native("len", "value")(function b_len(value) {
    if (typeof value === "string") return cp_len(value);
    if (Array.isArray(value)) return value.length;
    if (value instanceof Map) return value.size;
    throw new Fault("type", `len: expected a Str, List or Record, got ${describe(value)}`);
  });

  native("filter", "xs f")(function* b_filter(xs, f) {
    const out = [];
    for (const x of _list("filter", xs)) if (_pred("filter", yield new Call(f, [x]))) out.push(x);
    return out;
  });

  native("reduce", "xs init f")(function* b_reduce(xs, init, f) {
    let acc = init;
    for (const x of _list("reduce", xs)) acc = yield new Call(f, [acc, x]);
    return acc;
  });

  native("sort_by", "xs f")(function* b_sort_by(xs, f) {
    const keys = [];
    for (const x of _list("sort_by", xs)) keys.push(yield new Call(f, [x]));
    _sort_keys("sort_by", keys);
    const order = xs.map((_, i) => i).sort((i, j) => key_cmp(keys[i], keys[j]));   // stable, as sorted()
    return order.map(i => xs[i]);
  });

  native("sort", "xs")(function b_sort(xs) {
    _sort_keys("sort", _list("sort", xs));
    return xs.slice().sort(key_cmp);
  });

  native("reverse", "xs")(xs => _list("reverse", xs).slice().reverse());

  native("take", "xs n")(function b_take(xs, n) {
    _nat("take", n);
    return _list("take", xs).slice(0, n);
  });

  native("drop", "xs n")(function b_drop(xs, n) {
    _list("drop", xs);
    return xs.slice(_nat("drop", n));
  });

  native("zip", "a b")(function b_zip(a, b) {
    const n = Math.min(_list("zip", a).length, _list("zip", b).length);
    const out = [];
    for (let i = 0; i < n; i++) out.push([a[i], b[i]]);
    return out;
  });

  native("any", "xs f")(function* b_any(xs, f) {
    for (const x of _list("any", xs)) if (_pred("any", yield new Call(f, [x]))) return true;
    return false;
  });

  native("all", "xs f")(function* b_all(xs, f) {
    for (const x of _list("all", xs)) if (!_pred("all", yield new Call(f, [x]))) return false;
    return true;
  });

  native("count", "xs ?f")(function* b_count(xs, f) {
    _list("count", xs);
    if (f === NOPAY) return xs.length;
    let n = 0;
    for (const x of xs) if (_pred("count", yield new Call(f, [x]))) n += 1;
    return n;
  });

  native("sum", "xs")(function b_sum(xs) {
    let total = 0;
    for (const x of _list("sum", xs)) total = arith("add", total, _num("sum", x));
    return total;
  });

  function _minmax(name, xs, sign) {      // Python's min/max: the first least (greatest) element
    _sort_keys(name, _list(name, xs));
    if (!xs.length) return _opt(NOPAY);
    let best = xs[0];
    for (let i = 1; i < xs.length; i++) if (sign * key_cmp(xs[i], best) < 0) best = xs[i];
    return _opt(best);
  }

  native("min", "xs")(xs => _minmax("min", xs, 1));
  native("max", "xs")(xs => _minmax("max", xs, -1));

  native("group_by", "xs f")(function* b_group_by(xs, f) {
    const out = new Map();
    for (const x of _list("group_by", xs)) {
      const k = yield new Call(f, [x]);
      if (typeof k !== "string") throw new Fault("type", `group_by: keys are strings, got ${describe(k)}`);
      if (!out.has(k)) out.set(k, []);
      out.get(k).push(x);
    }
    return sorted_map(out);
  });

  native("unique", "xs")(function b_unique(xs) {
    // strings, numbers and booleans are found by hashing: linear for the usual lists of keys; other values are
    // compared (equal) with the other non-scalar values kept so far. NaN equals nothing: never hashed
    const out = [], scalars = new Set(), others = [];
    for (const x of _list("unique", xs)) {
      const t = typeof x;
      if (x === null || t === "string" || t === "boolean" || (t === "number" && x === x)) {
        const k = x === null ? "n" : t[0] + (t === "number" && Object.is(x, -0) ? "0" : String(x));
        if (scalars.has(k)) continue;
        scalars.add(k);
      } else {
        if (others.some(y => equal(x, y))) continue;
        others.push(x);
      }
      out.push(x);
    }
    return out;
  });

  native("range", "a ?b")(function b_range(a, b) {
    const [lo, hi] = b === NOPAY ? [0, a] : [a, b];
    if (!(is_int(lo) && is_int(hi))) throw new Fault("type", "range: expected integers");
    const out = [];
    for (let i = lo; i < hi; i++) out.push(i);
    return out;
  });

  native("find", "xs f")(function* b_find(xs, f) {
    for (const x of _list("find", xs)) if (_pred("find", yield new Call(f, [x]))) return new Tagged("some", x);
    return NONE;
  });

  native("first", "xs")(xs => (_list("first", xs).length ? new Tagged("some", xs[0]) : NONE));
  native("last", "xs")(xs => (_list("last", xs).length ? new Tagged("some", xs[xs.length - 1]) : NONE));

  native("concat", "xss")(function b_concat(xss) {
    const out = [];
    for (const xs of _list("concat", xss)) for (const x of _list("concat", xs)) out.push(x);
    return out;
  });

  native("keys", "r")(r => sorted_strs(_rec("keys", r).keys()));
  native("values", "r")(r => sorted_strs(_rec("values", r).keys()).map(k => r.get(k)));
  native("entries", "r")(r => sorted_strs(_rec("entries", r).keys()).map(k => [k, r.get(k)]));

  native("merge", "a b")(function b_merge(a, b) {
    const out = new Map(_rec("merge", a));
    for (const [k, v] of _rec("merge", b)) out.set(k, v);
    return sorted_map(out);
  });

  function _names(name, ks) {
    if (!Array.isArray(ks) || !ks.every(k => typeof k === "string")) throw new Fault("type", `${name}: expected a list of strings`);
    return ks;
  }

  native("pick", "r keys")(function b_pick(r, keys) {
    _rec("pick", r);
    const out = new Map();
    for (const k of sorted_strs(_names("pick", keys).filter(k => r.has(k)))) out.set(k, r.get(k));
    return out;
  });

  native("omit", "r keys")(function b_omit(r, keys) {
    const drop = new Set(_names("omit", keys));
    const out = new Map();
    for (const [k, v] of _rec("omit", r)) if (!drop.has(k)) out.set(k, v);
    return out;
  });

  native("has", "r key")(function b_has(r, key) {
    _str("has", key);
    return _rec("has", r).has(key);
  });

  // ------------------------------------------------------------------------------------------------------ strings
  // toLowerCase/toUpperCase are Python's str.lower/upper (full case mappings, final sigma) up to the Unicode version
  // of the engine (docs/PORTABILITY.md).

  native("lower", "s")(s => _str("lower", s).toLowerCase());
  native("upper", "s")(s => _str("upper", s).toUpperCase());
  const TRIM = " \t\n\r\x0b\x0c";
  native("trim", "s")(function b_trim(s) {
    _str("trim", s);
    let i = 0, j = s.length;
    while (i < j && TRIM.includes(s[i])) i++;
    while (j > i && TRIM.includes(s[j - 1])) j--;
    return s.slice(i, j);
  });

  // On well-formed strings, matching a well-formed needle by UTF-16 units is matching by code points (a match can't
  // start inside a surrogate pair), so split/includes/startsWith/endsWith are Python's.
  native("split", "s sep")(function b_split(s, sep) {
    _str("split", s);
    return _str("split", sep) === "" ? Array.from(s) : s.split(sep);
  });

  native("join", "xs sep")(function b_join(xs, sep) {
    const parts = _list("join", xs).map(x => _str("join", x));
    return parts.join(_str("join", sep));
  });

  native("contains", "v x")(function b_contains(v, x) {
    if (typeof v === "string") return v.includes(_str("contains", x));
    if (Array.isArray(v)) return v.some(y => equal(x, y));
    throw new Fault("type", `contains: expected a Str or a List, got ${describe(v)}`);
  });

  native("starts_with", "s prefix")(function b_starts_with(s, prefix) {
    _str("starts_with", prefix);
    return _str("starts_with", s).startsWith(prefix);
  });

  native("ends_with", "s suffix")(function b_ends_with(s, suffix) {
    _str("ends_with", suffix);
    return _str("ends_with", s).endsWith(suffix);
  });

  native("replace", "s old new")(function b_replace(s, old, new_) {
    _str("replace", s), _str("replace", old), _str("replace", new_);
    if (old === "") throw new Fault("arg", "replace: the text to replace is empty");
    return s.split(old).join(new_);        // not String.replace: no $ patterns
  });

  native("str", "v")(function b_str(v) {
    if (typeof v === "string") return v;
    if (v === null) return "null";
    if (v === true || v === false) return v ? "true" : "false";
    if (is_num(v)) return numstr(v);
    throw new Fault("type", `str: expected a number, string, bool or null, got ${describe(v)}`);
  });

  // ------------------------------------------------------------------------------------------------------ numbers

  function _round_half_away(x) {
    return x >= 0 ? Math.floor(x + 0.5) : -Math.floor(-x + 0.5);
  }

  native("round", "x")(x => (is_int(x) ? x : norm(_round_half_away(_num("round", x)))));
  native("floor", "x")(x => norm(Math.floor(_num("floor", x))));
  native("ceil", "x")(x => norm(Math.ceil(_num("ceil", x))));
  native("abs", "x")(x => norm(Math.abs(_num("abs", x))));

  native("clamp", "x lo hi")(function b_clamp(x, lo, hi) {
    _num("clamp", x), _num("clamp", lo), _num("clamp", hi);
    if (lo > hi) throw new Fault("arg", "clamp: lo > hi");
    return Math.min(Math.max(x, lo), hi);
  });

  // ------------------------------------------------------------------------------------------------------- types

  function entries_of(m) { return m instanceof Map ? Array.from(m.entries()) : Object.entries(m); }

  LIB.set("check", T.CHECK);
  LIB.set("conforms", T.CONFORMS);
  for (const [name, t] of entries_of(T.PRIM)) LIB.set(name, t);
  for (const [name, ctor] of entries_of(T.ctors(DICTS))) {
    LIB.set(name, ctor);
    if (ctor.dict !== null && ctor.dict !== undefined) DICT_NAMES.set(ctor.dict, name);
  }

  native("refine", "type predicate")(function b_refine(type, predicate) {
    /* The values of `type` for which `predicate` (pure, giving a Bool) holds. */
    _fn("refine", predicate);
    return new T.Type("Refine", [T.as_type(type), predicate]);
  });

  native("nominal", "id type")(function b_nominal(id, type) {
    /* A nominal type: values made by calling it, identified by `id` over the representation `type`. */
    if (typeof id !== "string" || !id) throw new Fault("type", "nominal: the identity is a non-empty Str");
    return new T.NominalType("Nominal", [id, T.as_type(type)]);
  });

  native("unbrand", "value")(function b_unbrand(value) {
    if (!(value instanceof T.Branded)) throw new Fault("type", `unbrand: expected a nominal value, got ${describe(value)}`);
    return value.value;
  });

  native("type_of_brand", "value")(function b_brand_id(value) {
    return value instanceof T.Branded ? value.id : null;
  });

  native("type_name", "type")(function b_type_name(type) {
    /* The text of a type, cut (with …) past TYPE_NAME_MAX characters: a shared type can be exponentially long. */
    return T.type_str(T.as_type(type), TYPE_NAME_MAX);
  });

  const TYPE_NAME_MAX = 1000000;

  native("sig", "fn")(function* b_sig(fn) {
    /* {params: [{name, type, required}], returns}: a function's still-unbound parameters, in order. A type that
     * depends on parameters not bound yet is #unresolved({needs: [names]}). */
    _fn("sig", fn);
    const [base, bound] = fn instanceof Partial ? [fn.fn, fn.bound] : [fn, new Map()];
    const params = [];
    let returns = T.ANY;
    const param = (name, required, type) => new Map([["name", name], ["required", required], ["type", type]]);
    if (base instanceof Closure) {
      const names = new Set(base.params.filter(p => p.name !== "_").map(p => p.name));
      for (const p of base.params) {
        if (bound.has(p.name)) continue;
        let t;
        if (p.type === ABSENT) t = T.ANY;
        else {
          const deps = intersect(free_vars(p.type), names);
          const missing = sorted_strs([...deps].filter(d => !bound.has(d)));
          t = missing.length ? new Tagged("unresolved", new Map([["needs", missing]]))
            : T.as_type(yield new Eval(p.type, new Env(env_of(deps, bound), base.env)));
        }
        params.push(param(p.name, p.default === ABSENT, t));
      }
      if (base.ret !== ABSENT) {
        const deps = intersect(free_vars(base.ret), names);
        const missing = sorted_strs([...deps].filter(d => !bound.has(d)));
        returns = missing.length ? new Tagged("unresolved", new Map([["needs", missing]]))
          : T.as_type(yield new Eval(base.ret, new Env(env_of(deps, bound), base.env)));
      }
    } else if (base instanceof T.Contracted) {
      const ps = base.params_of(), ts = base.type.args[0];
      for (let i = 0; i < Math.min(ps.length, ts.length); i++)
        if (!bound.has(ps[i][0])) params.push(param(ps[i][0], true, ts[i]));
      returns = base.type.args[1];
    } else if (method(base, "field_types") !== null) {
      const types = base.field_types();
      for (const [name, req] of params_of(base))
        if (!bound.has(name)) params.push(param(name, req, types.get(name)));
      returns = new T.Type("Extension", [base.output]);
    } else if (base && base.open_record) {          // a composite: its declared input's fields
      const types = base.input !== null ? base.input.args[0] : new Map();
      for (const [name, req] of params_of(base))
        if (!bound.has(name)) params.push(param(name, req, types.get(name)));
      returns = new T.Type("Extension", [base.output !== null ? base.output : T.ANY]);
    } else {
      for (const [name, req] of params_of(base))
        if (!bound.has(name)) params.push(param(name, req, T.ANY));
    }
    return new Map([["params", params], ["returns", returns]]);
  });

  L.stdlib = {
    LIB, native, is_fn, params_of, MISSING, index, need, context_name, context_dict, dict_name, dict_of, arith,
    compare, register_dict, TAG_CONTEXT, SUCCESS, CONTEXT_OF, DICTS, DICT_NAMES, _DICT_PARAMS, ATTEMPT_HOOKS,
    PRELUDE, PRELUDE_PUBLIC, DERIVABLE, _own, _op, _APPLY_PAIR, _SNOC, _UNCHAIN, _APPLY_VIA_PRODUCT, _TICK,
    TICK_EVERY, TYPE_NAME_MAX, _list, _str, _rec, _num, _nat, _fn, _pred, _sort_keys, _opt,
  };
})();
