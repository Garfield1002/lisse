/* Types as values (spec/types.md): immutable type descriptors, type constructors, runtime contracts. Mirrors
 * lisse/types.py.
 *
 * A type descriptor is a `Type(ctor, args)`. Type constructors (`List`, `Option`, `Record`, ...) are `TypeCtor` values:
 * callable (`List(Int)`), usable where a type is expected as their default instantiation (`List` = `List(Any)`), and
 * the computational ones carry their dictionary as members (`Option.pure`). `as_type` turns what may stand for a type
 * into a descriptor: a record of types is a closed record type, a list of types a tuple type, `null` the Null type.
 *
 * Contracts: `check(value, T)` returns the value (a function wrapped by a higher-order contract) or faults `contract`.
 * "Plain" types are checked by an iterative loop; the rest by a generator native (`%check`) that delegates every
 * sub-check to the machine, so recursive types over deep data never use the host stack. One top-level check shares
 * a `Ctx`: (value, type) results are memoised and a pair met again while it is being checked is a recursive type that
 * makes no progress (fault `type`). Paths ("xs[2].a") are linked pairs [parent, segment], made text only for a
 * failure message. A mismatch is a Fault marked `mismatch`; any other fault is not, so `conforms` and union
 * alternatives never swallow it.
 *
 * Representation: Record args are [fields (a FrozenMap, code-point key order), optional (a Set), open (Bool)];
 * Tag args [name, T or null]; Fn args [[param types], result]; Ref args [interface or null, Set of accepted types].
 * Every helper is iterative.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NOPAY, Native, describe, is_int, kind, quote, equal, cp_compare, cp_len, cp_slice } = L.values;
  const { Call, TailCall } = L.machine;

  const PRIMS = ["Any", "Null", "Bool", "Num", "Int", "Str", "Type"];
  const NO_EQ = "a type with a refinement or a lazy part has no equality (it holds a function)";

  // Python's MappingProxyType: a Map that refuses changes once built (still `instanceof Map`)
  class FrozenMap extends Map {
    constructor(entries) {
      super();
      if (entries) for (const [k, v] of entries) super.set(k, v);
      this._frozen = true;
    }
    set(k, v) {
      if (this._frozen) throw new TypeError("a type's fields are immutable");
      return super.set(k, v);
    }
    delete() { throw new TypeError("a type's fields are immutable"); }
    clear() { throw new TypeError("a type's fields are immutable"); }
  }

  function set_eq(a, b) {
    if (a.size !== b.size) return false;
    for (const x of a) if (!b.has(x)) return false;
    return true;
  }

  function sorted_keys(m) { return Array.from(m.keys()).sort(cp_compare); }

  function in_set(s, x) { return s instanceof Set ? s.has(x) : Array.isArray(s) ? s.includes(x) : false; }

  class Type {
    constructor(ctor, args = []) {
      args = Array.from(args);
      if (ctor === "Record" && args[0] instanceof Map && !(args[0] instanceof FrozenMap))
        args[0] = new FrozenMap(args[0]);                  // type values are immutable, fields too
      if (ctor === "Record" && args.length > 1 && !(args[1] instanceof Set)) args[1] = new Set(args[1]);
      this.ctor = ctor;
      this.args = Object.freeze(args);
      const subs = _subtypes(this);
      this.has_fn = ctor === "Refine" || ctor === "Lazy" || subs.some(a => a.has_fn);
      this.has_union = ctor === "Union" || subs.some(a => a.has_union);
      this.plain = !["Refine", "Lazy", "Fn", "Extension"].includes(ctor) && subs.every(a => a.plain) &&
        (ctor !== "Union" || !subs.some(a => a.has_union));
    }

    equal_parts(other) {
      if (this.has_fn || (other !== null && typeof other === "object" && other.has_fn === true))
        throw new Fault("no_equality", NO_EQ);
      if (other instanceof TypeCtor) {
        if (other.min > 0) return false;
        other = other.default();
      }
      if (!(other instanceof Type) || this.ctor !== other.ctor) return false;
      const a = this.args, b = other.args;
      if (this.ctor === "Record") {
        const [fa, oa, pa] = a, [fb, ob, pb] = b;
        const ka = sorted_keys(fa), kb = sorted_keys(fb);
        if (ka.length !== kb.length || ka.some((k, i) => k !== kb[i]) || !set_eq(oa, ob) || pa !== pb) return false;
        return ka.map(k => [fa.get(k), fb.get(k)]);
      }
      if (this.ctor === "Tag") {
        if (a[0] !== b[0] || (a[1] === null) !== (b[1] === null)) return false;
        return a[1] === null ? [] : [[a[1], b[1]]];
      }
      if (this.ctor === "Nominal") return a[0] === b[0] ? [[a[1], b[1]]] : false;
      if (this.ctor === "Ref") return a[0] === b[0] && set_eq(new Set(a[1]), new Set(b[1])) ? [] : false;
      if (this.ctor === "Fn") {
        if (a[0].length !== b[0].length) return false;
        return a[0].map((x, i) => [x, b[0][i]]).concat([[a[1], b[1]]]);
      }
      if (a.length !== b.length) return false;
      return a.map((x, i) => [x, b[i]]);
    }

    toString() { return type_str(this); }
  }
  Type.KIND = Type.prototype.KIND = "type";

  class NominalType extends Type {
    /* nominal(id, T): a type, and the constructor of its values (calling it brands a checked value). */
    apply(machine, args, named) {
      if ((named && named.size) || args.length !== 1) throw new Fault("arity", `${this.args[0]} takes one value`);
      return new TailCall(BRAND, [this, args[0]]);
    }

    params_of() { return [["value", true]]; }
  }

  function same_nominal(a, b) {
    /* Is a brand of nominal type `a` a value of nominal type `b`? Same identity and representation. A representation
       without equality (a refinement) is the same only as the very same type value. */
    if (a === b) return true;
    if (a.args[0] !== b.args[0]) return false;
    try {
      return equal(a.args[1], b.args[1]);
    } catch (f) {
      if (f instanceof Fault && f.code === "no_equality") return false;
      throw f;
    }
  }

  class Branded {
    /* A value of a nominal type: its type and the checked representation. Branding grants no authority. */
    constructor(type_, value) {
      this.type = type_;
      this.value = value;
    }

    get id() { return this.type.args[0]; }

    equal_parts(other) { return same_nominal(this.type, other.type) ? [[this.value, other.value]] : false; }
  }
  Branded.KIND = Branded.prototype.KIND = "branded";

  class Contracted {
    /* A function wrapped by an Fn contract: checks its arguments when called and its result when it returns. */
    constructor(fn, type_, label) {
      this.fn = fn;
      this.type = type_;
      this.label = label;
      this.ps = null;
    }

    apply(machine, args, named) {
      return new TailCall(CALL_CONTRACTED, [this, Array.from(args), named || new Map()]);
    }

    params_of() {
      // computed once per layer (from the inner layer's, cached the same way), so N layers cost O(N) to build and to
      // call; iterative over uncached layers of contracts (and partials of them), like the Python
      if (this.ps !== null) return this.ps.map(p => [p[0], p[1]]);
      const params_of = L.stdlib.params_of;
      const Partial = L.values.Partial;
      const layers = [];
      let f = this;
      while ((f instanceof Contracted && f.ps === null) || (f instanceof Partial && f.fn instanceof Contracted)) {
        layers.push(f);
        f = f.fn;
      }
      let cur = f instanceof Contracted ? f.ps : params_of(f);
      for (let j = layers.length - 1; j >= 0; j--) {
        const layer = layers[j];
        if (layer instanceof Partial) {
          cur = cur.filter(([n]) => !layer.bound.has(n));
          continue;
        }
        const g = layer.fn;
        const base = g !== null && typeof g === "object" && "bound" in g ? g.fn : g;
        // a host command's own parameters are its record's fields, not its one positional argument
        const names = base !== null && typeof base === "object" && typeof base.field_types === "function" ? []
          : cur.map(p => p[0]);
        const n = layer.type.args[0].length;
        const out = [];
        for (let i = 0; i < n; i++) out.push(Object.freeze([i < names.length ? names[i] : `arg${i}`, true]));
        cur = layer.ps = Object.freeze(out);
      }
      return cur.map(p => [p[0], p[1]]);
    }
  }
  Contracted.KIND = Contracted.prototype.KIND = "function";

  function _subtypes(t) {
    const c = t.ctor, a = t.args;
    if (c === "Record") return Array.from(a[0].values());
    if (c === "Tag") return a[1] === null || a[1] === undefined ? [] : [a[1]];
    if (c === "Nominal") return [a[1]];
    if (c === "Fn") return Array.from(a[0]).concat([a[1]]);
    if (c === "Lazy") return [];
    if (c === "Refine") return [a[0]];
    return a.filter(x => x instanceof Type);
  }

  const PRIM = new Map(PRIMS.map(n => [n, new Type(n)]));
  const ANY = PRIM.get("Any");

  class TypeCtor {
    /* A type constructor value: callable, a type by its default instantiation, maybe a dictionary. max: null for
       no maximum. */
    constructor(name, min_, max_, build, pnames, dictionary = null) {
      this.name = name;
      this.min = min_;
      this.max = max_ === undefined ? null : max_;
      this.build = build;
      this.pnames = pnames;
      this.dict = dictionary === undefined ? null : dictionary;
    }

    apply(machine, args, named) {
      if (named && named.size) throw new Fault("arg", `${this.name} takes its type arguments by position`);
      if (!(this.min <= args.length && args.length <= (this.max !== null ? this.max : args.length)))
        throw new Fault("arity", `${this.name} takes ${this.min}` + (this.max === this.min ? "" :
          this.max !== null ? ` to ${this.max}` : " or more") + " arguments");
      return this.build(Array.from(args));
    }

    default() {
      if (this.min > 0) throw new Fault("type", `${this.name} needs arguments to be a type`);
      return this.build([]);
    }

    member(name) {
      const MISSING = L.stdlib.MISSING;
      const d = this.dict;
      if (d === null) return MISSING;
      if (d instanceof Map) return d.has(name) ? d.get(name) : MISSING;
      return Object.prototype.hasOwnProperty.call(d, name) ? d[name] : MISSING;
    }

    dictionary() {
      if (this.dict === null) throw new Fault("type", `${this.name} is not a computational dictionary`);
      return this.dict;
    }

    params_of() { return this.pnames.map(p => [p, false]); }

    equal_parts(other) {
      if (other instanceof TypeCtor) return other.name === this.name ? [] : false;
      if (this.min > 0 || !(other instanceof Type)) return false;
      return [[this.default(), other]];
    }

    toString() { return this.name; }
  }
  TypeCtor.KIND = TypeCtor.prototype.KIND = "type";
  TypeCtor.DESCRIBE = TypeCtor.prototype.DESCRIBE = "type constructor";

  function _leaf_type(v, what) {
    if (v instanceof Type) return v;
    if (v instanceof TypeCtor) return v.default();
    if (v === null) return PRIM.get("Null");
    throw new Fault("type", `expected ${what}, got ${describe(v)}`);
  }

  function is_container(c) { return c instanceof Map || Array.isArray(c); }

  function as_type(v, what = "a type") {
    /* What may stand for a type -> a descriptor (fault `type` otherwise). Iterative over nested records/lists. */
    if (!is_container(v)) return _leaf_type(v, what);
    const done = new Map();                    // container -> descriptor; values are immutable, never cyclic
    const stack = [v];
    const conv = c => (is_container(c) ? done.get(c) : _leaf_type(c, what));
    while (stack.length) {
      const x = stack[stack.length - 1];
      if (done.has(x)) {
        stack.pop();
        continue;
      }
      const kids = x instanceof Map ? Array.from(x.values()) : x;
      const todo = kids.filter(c => is_container(c) && !done.has(c));
      if (todo.length) {
        for (const c of todo) stack.push(c);      // never spread: a list may be longer than the argument limit
        continue;
      }
      stack.pop();
      if (x instanceof Map) {
        const fields = new Map();
        for (const k of sorted_keys(x)) fields.set(k, conv(x.get(k)));
        done.set(x, new Type("Record", [fields, new Set(), false]));
      } else {
        done.set(x, new Type("Tuple", x.map(conv)));
      }
    }
    return done.get(v);
  }

  function is_type_like(v) {
    const stack = [v], seen = new Set();
    while (stack.length) {
      const x = stack.pop();
      if (is_container(x)) {
        if (seen.has(x)) continue;
        seen.add(x);
      }
      if (x instanceof Type || x instanceof TypeCtor) {
        if (x instanceof TypeCtor && x.min > 0) return false;
        continue;
      }
      if (x === null) continue;
      if (x instanceof Map) for (const c of x.values()) stack.push(c);     // never spread (the argument limit)
      else if (Array.isArray(x)) for (const c of x) stack.push(c);
      else return false;
    }
    return true;
  }

  // --------------------------------------------------------------------------------------------------- type text

  function _pieces(t) {
    /* The text of t as strings and sub-types, in order (sub-types expanded by type_str). */
    const c = t.ctor, a = t.args;
    if (PRIMS.includes(c)) return [c];
    if (["List", "Map", "Option", "Known", "Extension"].includes(c)) return [c + "<", a[0], ">"];
    if (c === "Ref") return a[0] === null ? ["Ref"] : ["Ref<" + a[0] + ">"];
    if (c === "Result") return ["Result<", a[0], ", ", a[1], ">"];
    if (c === "Nominal") return [a[0]];
    if (c === "Lazy") return ["lazy"];
    if (c === "Refine") return ["refine(", a[0], ")"];
    if (c === "Tag") return a[1] === null ? ["#" + a[0]] : ["#" + a[0] + "(", a[1], ")"];

    const joined = (items, sep) => {
      const out = [];
      items.forEach((x, i) => {
        if (i) out.push(sep);
        if (Array.isArray(x)) for (const y of x) out.push(y); else out.push(x);
      });
      return out;
    };
    if (c === "Tuple") return ["["].concat(joined(Array.from(a), ", "), ["]"]);
    if (c === "Union") return joined(Array.from(a), " | ");
    if (c === "Fn") return ["("].concat(joined(Array.from(a[0]), ", "), [") -> ", a[1]]);
    if (c === "Record") {
      const [fields, opt, open_] = a;
      const items = sorted_keys(fields).map(k => [`${_key(k)}${in_set(opt, k) ? "?" : ""}: `, fields.get(k)]);
      if (open_) items.push(["..."]);
      return ["{"].concat(joined(items, ", "), ["}"]);
    }
    return [c];
  }

  function type_str(t, limit = null) {
    /* The text of a type; with `limit`, cut after about that many characters (for messages). */
    const out = [], stack = [t];
    let n = 0;
    while (stack.length) {
      const x = stack.pop();
      if (typeof x === "string") {
        out.push(x);
        n += cp_len(x);
        if (limit !== null && limit !== undefined && n > limit) return cp_slice(out.join(""), 0, limit) + "…";
      } else {
        const ps = _pieces(x);
        for (let i = ps.length - 1; i >= 0; i--) stack.push(ps[i]);
      }
    }
    return out.join("");
  }

  function _key(k) {
    return /^[A-Za-z_][A-Za-z0-9_]*$/.test(k) ? k : '"' + k + '"';
  }

  // --------------------------------------------------------------------------------------------------- contracts

  function path_str(path) {
    const segs = [];
    while (path !== null && path !== undefined) {
      segs.push(path[1]);
      path = path[0];
    }
    return segs.reverse().join("");
  }

  class Mismatch extends Fault {
    /* A contract mismatch. Its message is made only when read: union alternatives and conforms make and drop many. */
    constructor(label, t, v, path) {
      super("contract", null);
      this._parts = [label, t, v, path];
      this._message = null;
    }

    get message() {
      if (this._message === null || this._message === undefined) {
        const [label, t, v, path] = this._parts;
        this._message = `${label}${path_str(path)}: expected ${type_str(t, 200)}, got ${describe(v)}`;
      }
      return this._message;
    }

    set message(m) { this._message = m; }     // Fault's constructor assigns it (null: made when read)

    toString() { return "contract: " + this.message; }
  }
  Mismatch.prototype.mismatch = true;
  Mismatch.prototype.name = "Mismatch";

  // [name, required] pairs as a call sees them. A host command (or one with some fields bound by `@`) is called
  // with one record, not one argument per field: one parameter, required when a field still is (0 or 1 arguments).
  function _call_params(value, params_of) {
    const base = value instanceof L.values.Partial ? value.fn : value;
    if (base !== null && typeof base === "object" && (typeof base.field_types === "function" || base.open_record)) {
      return [["input", params_of(value).some(p => p[1])]];
    }
    return params_of(value);
  }

  function mismatch(label, t, v, path = null) { return new Mismatch(label, t, v, path); }

  function is_mismatch(f) { return f !== null && typeof f === "object" && f.mismatch === true; }

  function unmark(f) {
    /* A fault raised by user code inside a check (predicate, thunk): never a mismatch of the enclosing check. */
    return is_mismatch(f) ? new Fault(f.code, f.message) : f;
  }

  // Python's `except Fault`: anything else (a JS error, a bug) passes through untouched
  function only_faults(ex) {
    if (!(ex instanceof Fault)) throw ex;
    return ex;
  }

  const TAGS = new Map([["Option", ["some", "none"]], ["Result", ["ok", "err"]], ["Known", ["known", "unknown"]]]);

  function _tag_ok(v, c) {
    const [yes, no] = TAGS.get(c);
    return (v.tag === yes && v.has_value) || (v.tag === no && v.has_value === (c !== "Option"));
  }

  // pair sets keyed by identity: Python's set of (id(a), id(b)) (primitives compare by value: same outcome)
  function pair_add(seen, a, b) {
    let s = seen.get(a);
    if (s === undefined) seen.set(a, s = new Set());
    if (s.has(b)) return false;
    s.add(b);
    return true;
  }

  function plain_check(v, t, path = null) {
    /* Check a plain type iteratively. -> null, or [type, value, path] of the first mismatch (depth first, left to
       right). A union's alternatives are union-free, so the recursion for them is one level deep. */
    const work = [[v, t, path]];
    const seen = new Map();          // containers already checked against a type: shared parts once
    while (work.length) {
      [v, t, path] = work.pop();
      const c = t.ctor, a = t.args;
      const k = kind(v);
      if (c === "Any") continue;
      if (k === "list" || k === "record" || k === "tagged") {
        if (!pair_add(seen, v, t)) continue;
      }
      let ok;
      if (c === "Null") ok = v === null;
      else if (c === "Bool") ok = k === "bool";
      else if (c === "Num") ok = k === "num";
      else if (c === "Int") ok = is_int(v);
      else if (c === "Str") ok = k === "str";
      else if (c === "Type") ok = is_type_like(v);
      else if (c === "List") {
        ok = k === "list";
        if (ok && a[0].ctor !== "Any")
          for (let i = v.length - 1; i >= 0; i--) work.push([v[i], a[0], [path, `[${i}]`]]);
      } else if (c === "Map") {
        ok = k === "record";
        if (ok && a[0].ctor !== "Any") {
          const ks = sorted_keys(v);
          for (let i = ks.length - 1; i >= 0; i--) work.push([v.get(ks[i]), a[0], [path, `.${ks[i]}`]]);
        }
      } else if (c === "Tuple") {
        ok = k === "list" && v.length === a.length;
        if (ok) for (let i = v.length - 1; i >= 0; i--) work.push([v[i], a[i], [path, `[${i}]`]]);
      } else if (c === "Record") {
        const [fields, opt, open_] = a;
        ok = k === "record";
        if (ok) for (const f of fields.keys()) if (!v.has(f) && !in_set(opt, f)) { ok = false; break; }
        if (ok && !open_) for (const f of v.keys()) if (!fields.has(f)) { ok = false; break; }
        if (ok) {
          const ks = sorted_keys(fields);
          for (let i = ks.length - 1; i >= 0; i--)
            if (v.has(ks[i])) work.push([v.get(ks[i]), fields.get(ks[i]), [path, `.${ks[i]}`]]);
        }
      } else if (TAGS.has(c)) {
        ok = k === "tagged" && _tag_ok(v, c);
        if (ok && v.tag === TAGS.get(c)[0]) work.push([v.value, a[0], [path, ".value"]]);
        else if (ok && c === "Result") work.push([v.value, a[1], [path, ".error"]]);
      } else if (c === "Tag") {
        ok = k === "tagged" && v.tag === a[0] && (v.has_value === (a[1] !== null));
        if (ok && a[1] !== null) work.push([v.value, a[1], [path, ".value"]]);
      } else if (c === "Union") {
        ok = a.some(alt => plain_check(v, alt) === null);
      } else if (c === "Nominal") {
        ok = k === "branded" && same_nominal(v.type, t);
      } else if (c === "Ref") {
        ok = ref_ok(v, t);
      } else {
        throw new Fault("internal", `plain_check on ${c}`);
      }
      if (!ok) return [t, v, path];
    }
    return null;
  }

  class Ctx {
    /* One top-level check: its label, memoised (value, type) results, forced Lazy types, and a count of the Fn
       checks made so far (a result that needed one names its position in its contracts: it is never reused). */
    constructor(label) {
      this.label = label;
      this.memo = new Map();          // value -> Map(type -> [value, type, state, result or fault])
      this.forced = new Map();        // Lazy type -> its forced descriptor
      this.fns = 0;
    }
  }
  Ctx.KIND = Ctx.prototype.KIND = "internal";

  const BUSY = 0, DONE = 1, BAD = 2;

  function* check_gen(value, type_, label) {
    const t = as_type(type_);
    label = label === NOPAY ? "value" : label;
    if (typeof label !== "string") throw new Fault("type", "check: the label is a Str");
    if (t.plain) {
      const err = plain_check(value, t);
      if (err) throw mismatch(label, ...err);
      return value;
    }
    return new TailCall(CHECK_IN, [value, t, new Ctx(label), null]);
  }

  function memo_get(ctx, value, t) {
    const m = ctx.memo.get(value);
    return m === undefined ? undefined : m.get(t);
  }
  function memo_set(ctx, value, t, e) {
    let m = ctx.memo.get(value);
    if (m === undefined) ctx.memo.set(value, m = new Map());
    m.set(t, e);
  }
  function memo_del(ctx, value, t) {
    const m = ctx.memo.get(value);
    if (m !== undefined) {
      m.delete(t);
      if (!m.size) ctx.memo.delete(value);
    }
  }

  function* check_in_gen(value, t, ctx, path) {
    if (t.plain) {
      const err = plain_check(value, t, path);
      if (err) throw mismatch(ctx.label, ...err);
      return value;
    }
    let e = memo_get(ctx, value, t);
    if (e !== undefined) {
      if (e[2] === BUSY)
        throw new Fault("type", `the recursive type ${type_str(t, 200)} makes no progress (it needs itself to check ` +
          `${describe(value)})`);
      if (e[2] === BAD) {
        const f = e[3];
        throw f instanceof Mismatch ? mismatch(ctx.label, t, value, path) : f;
      }
      if (e[3] === value) return value;
      // a wrapped result (a function under an Fn contract) names its position: check again for this one
      memo_del(ctx, value, t);
    }
    e = [value, t, BUSY, null];
    memo_set(ctx, value, t, e);
    const fns = ctx.fns;
    let r;
    try {
      r = yield* _check_body(value, t, ctx, path);
    } catch (ex) {
      const f = only_faults(ex);
      if (is_mismatch(f)) {
        e[2] = BAD;
        e[3] = f;
      } else {
        memo_del(ctx, value, t);
      }
      throw f;
    }
    if (ctx.fns !== fns) {
      // its result depends on the path (an Fn contract's label), even when it is the value itself (already wrapped
      // by a contract with this very label): met again elsewhere, it is checked again. Plain data stays linear.
      memo_del(ctx, value, t);
    } else {
      e[2] = DONE;
      e[3] = r;
    }
    return r;
  }

  function _same_list(value, out) {
    for (let i = 0; i < value.length; i++) if (value[i] !== out[i]) return out;
    return value;
  }

  function _same_record(value, out) {
    for (const [k, v] of value) if (out.get(k) !== v) return out;
    return value;
  }

  function _same_tagged(value, v) { return v === value.value ? value : new Tagged(value.tag, v); }

  function _sub(value, t, ctx, path) { return new Call(CHECK_IN, [value, t, ctx, path]); }

  function* _check_body(value, t, ctx, path) {
    const c = t.ctor, a = t.args;
    const k = kind(value);
    if (c === "Refine") {
      const v = yield _sub(value, a[0], ctx, path);
      let r;
      try {
        r = yield new Call(a[1], [v]);
      } catch (ex) {
        throw unmark(only_faults(ex));
      }
      if (r !== true && r !== false)
        throw new Fault("type", `a refinement predicate must give a Bool, got ${describe(r)}`);
      if (!r) throw mismatch(ctx.label, t, value, path);
      return v;
    }
    if (c === "Lazy") {
      let ft = ctx.forced.get(t);
      if (ft === undefined) {
        try {
          ft = yield new Call(a[0], []);
        } catch (ex) {
          throw unmark(only_faults(ex));
        }
        ft = as_type(ft);
        ctx.forced.set(t, ft);
      }
      return yield _sub(value, ft, ctx, path);
    }
    if (c === "Fn") {
      const { is_fn, params_of } = L.stdlib;
      if (!is_fn(value)) throw mismatch(ctx.label, t, value, path);
      const ps = _call_params(value, params_of);
      const n = a[0].length;
      const required = ps.filter(p => p[1]).length;
      const rest = value !== null && typeof value === "object" && Boolean(value.rest);
      if (!(required <= n && (rest || n <= ps.length))) {
        const f = new Fault("contract", `${ctx.label}${path_str(path)}: expected a function of ${n} parameter` +
          `${n !== 1 ? "s" : ""}, got one of ${required}` + (required === ps.length ? "" : ` to ${ps.length}`));
        f.mismatch = true;
        throw f;
      }
      ctx.fns++;
      const label = ctx.label + path_str(path);
      if (value instanceof Contracted && value.label === label && _same_type(value.type, t))
        return value;           // already wrapped by this very contract: wrapping it again checks nothing more
      return new Contracted(value, t, label);
    }
    if (c === "List") {
      if (k !== "list") throw mismatch(ctx.label, t, value, path);
      const out = [];
      for (let i = 0; i < value.length; i++) out.push(yield _sub(value[i], a[0], ctx, [path, `[${i}]`]));
      return _same_list(value, out);
    }
    if (c === "Map") {
      if (k !== "record") throw mismatch(ctx.label, t, value, path);
      const out = new Map();
      for (const [key, x] of Array.from(value)) out.set(key, yield _sub(x, a[0], ctx, [path, `.${key}`]));
      return _same_record(value, out);
    }
    if (c === "Tuple") {
      if (k !== "list" || value.length !== a.length) throw mismatch(ctx.label, t, value, path);
      const out = [];
      for (let i = 0; i < value.length; i++) out.push(yield _sub(value[i], a[i], ctx, [path, `[${i}]`]));
      return _same_list(value, out);
    }
    if (c === "Record") {
      const [fields, opt, open_] = a;
      let ok = k === "record";
      if (ok) for (const f of fields.keys()) if (!value.has(f) && !in_set(opt, f)) { ok = false; break; }
      if (ok && !open_) for (const f of value.keys()) if (!fields.has(f)) { ok = false; break; }
      if (!ok) throw mismatch(ctx.label, t, value, path);
      const out = new Map();
      for (const [key, x] of Array.from(value))
        out.set(key, fields.has(key) ? yield _sub(x, fields.get(key), ctx, [path, `.${key}`]) : x);
      return _same_record(value, out);
    }
    if (TAGS.has(c)) {
      if (k !== "tagged" || !_tag_ok(value, c)) throw mismatch(ctx.label, t, value, path);
      const [yes] = TAGS.get(c);
      if (value.tag === yes) return _same_tagged(value, yield _sub(value.value, a[0], ctx, [path, ".value"]));
      if (c === "Result") return _same_tagged(value, yield _sub(value.value, a[1], ctx, [path, ".error"]));
      return value;
    }
    if (c === "Tag") {
      if (k !== "tagged" || value.tag !== a[0] || value.has_value !== (a[1] !== null))
        throw mismatch(ctx.label, t, value, path);
      return _same_tagged(value, yield _sub(value.value, a[1], ctx, [path, ".value"]));
    }
    if (c === "Union") {
      for (const alt of a) {               // the first alternative that checks, each tried once
        if (alt.plain) {
          if (plain_check(value, alt) === null) return value;
          continue;
        }
        try {
          return yield _sub(value, alt, ctx, path);
        } catch (ex) {
          if (!is_mismatch(only_faults(ex))) throw ex;
        }
      }
      throw mismatch(ctx.label, t, value, path);
    }
    if (c === "Nominal") {
      if (k !== "branded" || !same_nominal(value.type, t)) throw mismatch(ctx.label, t, value, path);
      return value;
    }
    if (c === "Extension") {
      if (k === "pure")            // a Pure checked as an Extension is one: its context is decided by the type
        return yield* _check_body(new L.values.Extension(["pure", value.value]), t, ctx, path);
      if (k !== "extension") throw mismatch(ctx.label, t, value, path);
      if (a[0].ctor === "Any") return value;
      // a higher-order contract, like Fn: the result is checked when the plan runs
      if (value.node[0] === "check" && _same_type(value.node[1], a[0]))
        return value;            // already checked against this type when it runs: once is enough
      return new L.values.Extension(["check", a[0], value, ctx.label + path_str(path)]);
    }
    if (c === "Ref") {
      if (!ref_ok(value, t)) throw mismatch(ctx.label, t, value, path);
      return value;
    }
    throw new Fault("internal", `check on ${c}`);
  }

  function _same_type(a, b) {
    /* Do types a and b check exactly the same thing? Identical, or the same constructor with pairwise-same
       arguments; a part without equality (a refinement, a Lazy type, a function) is the same only as the very same
       object. So Fn([P], P) built twice from the same P is the same type. Iterative: types nest to any depth. */
    const work = [[a, b]];
    while (work.length) {
      const [x, y] = work.pop();
      if (x === y) continue;
      if (x instanceof Type) {
        if (!(y instanceof Type) || x.ctor !== y.ctor || x.ctor === "Refine" || x.ctor === "Lazy") return false;
        work.push([x.args, y.args]);
      } else if (Array.isArray(x)) {
        if (!Array.isArray(y) || x.length !== y.length) return false;
        for (let i = 0; i < x.length; i++) work.push([x[i], y[i]]);
      } else if (x instanceof Map) {
        if (!(y instanceof Map) || x.size !== y.size) return false;
        for (const [k, v] of x) {
          if (!y.has(k)) return false;
          work.push([v, y.get(k)]);
        }
      } else if (x instanceof Set) {
        // names: sets of anything else are the same only when identical
        if (!(y instanceof Set) || ![...x].every(e => typeof e === "string") || !set_eq(x, y)) return false;
      } else {
        return false;           // unequal strings, numbers, null, a function or anything else: identity only
      }
    }
    return true;
  }

  function ref_ok(v, t) {
    /* Ref<I>: a resource reference whose type is I or, by the host's declared metadata, implements I (the frozen
       set of such resource types, taken from the host's domain when the type was made). */
    if (kind(v) !== "ref") return false;
    const [iface, accepted, amb] = t.args;
    if (iface === null || v.type === iface || in_set(accepted, v.type)) return true;
    if (amb && amb.has(v.type))     // a short name two providers declare, one of them accepted here (spec/extension.md §5.1)
      throw new Fault("ambiguous", `the resource type ${quote(v.type)} is ambiguous: several providers declare it ` +
        `(name one of ${amb.get(v.type)}; Ref<${iface}> expected)`);
    return false;
  }

  function* conforms_gen(value, type_) {
    const t = as_type(type_);
    if (t.plain) return plain_check(value, t) === null;
    try {
      yield new Call(CHECK_IN, [value, t, new Ctx("value"), null]);
    } catch (ex) {
      if (is_mismatch(only_faults(ex))) return false;
      throw ex;
    }
    return true;
  }

  function* call_contracted_gen(c, args, named) {
    /* Call a Contracted: arguments checked (parameter i against the contract's type i), then the result. */
    const ps = c.params_of();
    const names = ps.map(p => p[0]);
    for (const key of named.keys()) if (!names.includes(key)) throw new Fault("arg", `no parameter ${quote(key)}`);
    const full = [];
    let j = 0;
    for (const n of names) {
      if (named.has(n)) full.push(named.get(n));
      else {
        if (j >= args.length) throw new Fault("arity", `missing argument ${n}`);
        full.push(args[j++]);
      }
    }
    if (j < args.length) throw new Fault("arity", `expected ${names.length} arguments`);
    const [ptypes, ret] = c.type.args;
    const checked = [];
    for (let i = 0; i < full.length; i++)
      checked.push(yield new Call(CHECK, [full[i], ptypes[i], `${c.label}: argument ${i + 1}`]));
    const r = yield new Call(c.fn, checked);
    return new TailCall(CHECK, [r, ret, `${c.label}: result`]);
  }

  function* brand_gen(t, value) {
    const v = yield new Call(CHECK, [value, t.args[1], t.args[0]]);
    return new Branded(t, v);
  }

  const CHECK = new Native("check", [["value", true], ["type", true], ["label", false]], check_gen, true);
  const CHECK_IN = new Native("%check", [["value", true], ["type", true], ["ctx", true], ["path", true]],
    check_in_gen, true);
  const CONFORMS = new Native("conforms", [["value", true], ["type", true]], conforms_gen, true);
  const CALL_CONTRACTED = new Native("call_contracted", [["fn", true], ["args", true], ["named", true]],
    call_contracted_gen, true);
  const BRAND = new Native("brand", [["type", true], ["value", true]], brand_gen, true);

  // ------------------------------------------------------------------------------------------------ constructors

  function _t(name, n) {
    return args => {
      args = args.concat(new Array(Math.max(0, n - args.length)).fill(ANY));
      return new Type(name, args.map(x => as_type(x)));
    };
  }

  function _variadic(name) {
    return args => new Type(name, args.map(x => as_type(x)));
  }

  function _record(args) {
    if (!args.length) return new Type("Record", [new Map(), new Set(), true]);
    const fields = args[0];
    if (!(fields instanceof Map))
      throw new Fault("type", `Record: the fields are a record of types, got ${describe(fields)}`);
    const opts = args.length > 1 ? args[1] : new Map();
    if (!(opts instanceof Map) || !Array.from(opts.keys()).every(k => k === "optional" || k === "open"))
      throw new Fault("type", "Record: options are {optional?: [names], open?: Bool}");
    const optional = opts.has("optional") ? opts.get("optional") : [];
    if (!Array.isArray(optional) || !optional.every(x => typeof x === "string" && fields.has(x)))
      throw new Fault("type", "Record: optional is a list of the record's field names");
    const open_ = opts.has("open") ? opts.get("open") : false;
    if (open_ !== true && open_ !== false) throw new Fault("type", "Record: open is a Bool");
    const out = new Map();
    for (const k of sorted_keys(fields)) out.set(k, as_type(fields.get(k)));
    return new Type("Record", [out, new Set(optional), open_]);
  }

  function _tag(args) {
    if (!args.length) throw new Fault("arity", "Tag takes a tag name");
    if (typeof args[0] !== "string" || !args[0]) throw new Fault("type", "Tag: the name is a non-empty Str");
    return new Type("Tag", [args[0], args.length > 1 ? as_type(args[1]) : null]);
  }

  function _fn(args) {
    if (!args.length) return new Type("Fn", [Object.freeze([ANY]), ANY]);   // Fn = Fn<Any, Any>: one parameter
    let params = args[0];
    params = Array.isArray(params) ? params.map(x => as_type(x)) : [as_type(params)];
    return new Type("Fn", [Object.freeze(params), args.length > 1 ? as_type(args[1]) : ANY]);
  }

  function _lazy(args) {
    if (!args.length || !L.stdlib.is_fn(args[0]))
      throw new Fault("type", "Lazy takes a function of no arguments that returns the type");
    return new Type("Lazy", [args[0]]);
  }

  function ctors(dicts) {
    /* name -> TypeCtor for the library (dicts: the standard computational dictionaries by name, a Map). */
    const get = n => {
      const d = dicts instanceof Map ? dicts.get(n) : dicts[n];
      return d === undefined ? null : d;
    };
    return new Map([
      ["List", new TypeCtor("List", 0, 1, _t("List", 1), ["T"], get("List"))],
      ["Map", new TypeCtor("Map", 0, 1, _t("Map", 1), ["T"])],
      ["Option", new TypeCtor("Option", 0, 1, _t("Option", 1), ["T"], get("Option"))],
      ["Known", new TypeCtor("Known", 0, 1, _t("Known", 1), ["T"], get("Known"))],
      ["Result", new TypeCtor("Result", 0, 2, _t("Result", 2), ["T", "E"], get("Result"))],
      ["Tuple", new TypeCtor("Tuple", 0, null, _variadic("Tuple"), [])],
      ["Union", new TypeCtor("Union", 1, null, _variadic("Union"), [])],
      ["Record", new TypeCtor("Record", 0, 2, _record, ["fields", "options"])],
      ["Tag", new TypeCtor("Tag", 1, 2, _tag, ["name", "T"])],
      ["Fn", new TypeCtor("Fn", 0, 2, _fn, ["params", "returns"])],
      ["Lazy", new TypeCtor("Lazy", 1, 1, _lazy, ["thunk"])],
      ["Extension", new TypeCtor("Extension", 0, 1, _t("Extension", 1), ["T"], get("Extension"))],
    ]);
  }

  L.types = {
    PRIMS, NO_EQ, FrozenMap, Type, NominalType, same_nominal, Branded, Contracted, _subtypes, PRIM, ANY, TypeCtor,
    _leaf_type, as_type, is_type_like, _pieces, type_str, _key, path_str, Mismatch, mismatch, unmark, TAGS, _tag_ok,
    plain_check, Ctx, BUSY, DONE, BAD, check_gen, check_in_gen, _same_list, _same_record, _same_tagged, _sub,
    _check_body, _same_type, ref_ok, conforms_gen, call_contracted_gen, brand_gen, CHECK, CHECK_IN, CONFORMS,
    CALL_CONTRACTED, BRAND, _t, _variadic, _record, _tag, _fn, _lazy, ctors,
  };
})();
