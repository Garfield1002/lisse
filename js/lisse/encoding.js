/* Runtime values <-> JSON (spec/values.md). Port of lisse/encoding.py (the reference).
 *
 *     encode(v)  ->  {"lisse": 1, "value": V}            (and "shared": [V, ...] when the value has a cycle or shares
 *                                                         a function or plan: {"$shared": i} stands for entry i)
 *
 * The encoding is Lisse data (records are Maps, keys in code-point order), as Python's is: the library function
 * `encode` returns it to Lisse code, and `dumps` gives its canonical text. `decode` reads either form of JSON object
 * (a Map, or a plain object as JSON.parse makes it).
 *
 * Data is written as a tree: equal data encodes equally, whatever sharing the implementation had. Functions, plans and
 * types that hold a function have no equality, so they keep their identity: one that occurs more than once in the
 * written tree, however it is reached, is written once, in `shared`. Both directions are
 * iterative and call `tick` every POLL_EVERY parts. Decoding validates everything: a malformed encoding is the fault
 * `bad_value`, never another exception. Values that can't be written are the fault `unencodable`.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NOPAY, Closure, Native, Partial, Extension, ABSENT, norm, describe, cp_compare, well_formed } =
    L.values;
  const { Global, CoreError, prepare, free_vars, _ident, VERSION } = L.core;
  const { Env, UNINIT, make_closure, POLL_EVERY, Call } = L.machine;
  const T = L.types;
  const H = L.plans.H;
  const { is_rec, rec_keys, rec_has, rec_get, js_type, lib_get, lib_has, lib_names } = H;

  const ENTER = 0, EXIT = 1;
  const SHARABLE = [Closure, Partial, T.Contracted, Extension];       // values with identity (no equality)
  const MARKERS = ["$record", "$tag", "$shared", "$fn", "$lib", "$host", "$command", "$ref", "$partial", "$contract",
    "$type", "$brand", "$extension"];
  const PRIMS = new Set(T.PRIMS);
  const UNARY = ["List", "Map", "Option", "Known", "Extension"];
  const SHARED_MARKERS = ["$fn", "$partial", "$contract", "$extension", "$type"];   // what an entry of `shared` may be
  const NOPARTS = Object.freeze({ noparts: true });   // leaf(): "this value has parts" (null is a leaf: null)

  function sorted(keys) { return Array.from(keys).sort(cp_compare); }

  function is_sharable(x) { return SHARABLE.some(c => x instanceof c); }

  function dict_ops(ctor) {      // a type constructor's dictionary, Map or object, as [op, f] pairs
    const d = ctor.dict;
    if (d === null || d === undefined) return null;
    return d;
  }

  function prim(name) { const P = T.PRIM; return P instanceof Map ? P.get(name) : P[name]; }

  /* value -> its name, for the standard library's functions and type constructors (a dictionary's operation is
     NAME.op). Types and data are not named: they are written out. */
  function _lib_names() {
    const out = new Map();
    const names = sorted(lib_names());
    for (const name of names) {
      const v = lib_get(name);
      if (name.startsWith("lisse:") || !(v instanceof Native || v instanceof Closure || v instanceof Partial ||
        v instanceof T.TypeCtor)) continue;
      if (!out.has(v)) out.set(v, name);
    }
    for (const name of names) {
      const v = lib_get(name);
      if (v instanceof T.TypeCtor && dict_ops(v) !== null && !name.startsWith("lisse:")) {
        const d = dict_ops(v);
        for (const op of sorted(rec_keys(d))) {
          const f = rec_get(d, op);
          if ((f instanceof Native || f instanceof Closure || f instanceof Partial) && !out.has(f)) out.set(f, `${name}.${op}`);
        }
      }
    }
    return out;
  }

  function _lib_value(path) {
    const dot = path.indexOf(".");
    const name = dot < 0 ? path : path.slice(0, dot);
    const op = dot < 0 ? "" : path.slice(dot + 1);
    if (dot >= 0 && !op) return null;
    let v = !name.startsWith("lisse:") && lib_has(name) ? lib_get(name) : undefined;
    if (v === undefined || v === null) return null;
    if (op) {
      const d = v instanceof T.TypeCtor ? dict_ops(v) : null;
      if (d === null || !rec_has(d, op) || op.includes(".")) return null;
      v = rec_get(d, op);
    }
    return (v instanceof Native || v instanceof Closure || v instanceof Partial || v instanceof T.TypeCtor) ? v : null;
  }

  // a JSON object in the encoder's output: a Map with its keys in the order given
  function obj(pairs) { return new Map(pairs); }

  // ------------------------------------------------------------------------------------------------------- encoding

  class _Enc {
    constructor(tick) {
      this.tick = tick;
      this.lib = _lib_names();
      this.ref_native = L.host.REF;
      this.captures = new Map();    // closure -> [[name, value]]
      this.n = 0;
    }

    step() {
      this.n += 1;
      if (this.n % POLL_EVERY === 0) return this.tick();
      return null;
    }

    /* The encoding of a value with no parts, or NOPARTS if x has parts. */
    leaf(x) {
      if (x === null || x === true || x === false) return x;
      if (typeof x === "string") return well_formed(x);   // as for any string from the host: a lone surrogate is U+FFFD
      if (typeof x === "number") return norm(x);
      if ((x instanceof Native || x instanceof Closure || x instanceof Partial || x instanceof T.TypeCtor) && this.lib.has(x))
        return obj([["$lib", this.lib.get(x)]]);
      if (x instanceof Native) {
        if (x === this.ref_native) return obj([["$host", "ref"]]);
        throw new Fault("unencodable", `the function ${x.name} can't be encoded (it is internal to the interpreter)`);
      }
      if (x instanceof T.TypeCtor) {
        if (x.name === "Ref") return obj([["$host", "Ref"]]);
        throw new Fault("unencodable", `the type constructor ${x.name} can't be encoded`);
      }
      const k = x !== undefined && x !== null && typeof x === "object" ? x.KIND : undefined;
      if (k === "ref" && "ref" in x) return obj([["$ref", obj([["ref", L.refs.encode(x.ref)], ["type", well_formed(x.type)]])]]);
      if (k === "function" && typeof x.field_types === "function") return obj([["$command", x.name]]);
      return NOPARTS;
    }

    /* The parts of a value with parts, in the order build() consumes them. */
    parts(x) {
      if (x instanceof Map) return _keys(x).map(k => x.get(k));
      if (Array.isArray(x)) return x;
      if (x instanceof Tagged) return x.value !== NOPAY ? [x.value] : [];
      if (x instanceof Closure) return this.closure_captures(x).map(p => p[1]);
      if (x instanceof Partial) {
        const b = x.bound;
        return [x.fn].concat(sorted(rec_keys(b)).map(k => rec_get(b, k)));
      }
      if (x instanceof T.Contracted) return [x.fn, x.type];
      if (x instanceof T.Type) return _type_parts(x);
      if (x instanceof T.Branded) return [x.type, x.value];
      if (x instanceof Extension) {
        const n = x.node;
        const h = n[0];
        if (h === "pure") return [n[1]];
        if (h === "invoke") return [n[2]];
        if (h === "map" || h === "bind") return [n[1], n[2]];
        if (h === "all") return Array.from(n[1]);
        if (h === "attempt" || h === "sudo") return [n[1]];
        if (h === "restrict") return [n[1], n[2]];
        if (h === "check") return [n[1], n[2]];
        throw new Fault("internal", `unknown plan node ${h}`);
      }
      throw new Fault("unencodable", `a value of kind ${_what(x)} can't be encoded`);
    }

    closure_captures(c) {
      let got = this.captures.get(c);
      if (got === undefined) {
        got = [];
        for (const name of sorted(free_vars(c.node))) {
          const [found, v] = _find(c.env, name);
          if (!found) continue;            // unbound: calling the function faults, and so will the decoded one
          if (v === UNINIT)
            throw new Fault("uninitialized", `can't encode a function capturing ${name} before its recursive ` +
              "definition is complete");
          // the standard library's own (lisse:NAME always is): the decoder has it
          if ((lib_has(name) && lib_get(name) === v) || name.startsWith("lisse:")) continue;
          got.push([name, v]);
        }
        this.captures.set(c, got);
      }
      return got;
    }

    build(x, ps) {
      if (x instanceof Map) {
        const keys = _keys(x).map(well_formed);
        const r = new Map(keys.map((k, i) => [k, ps[i]]));
        return keys.some(k => k.startsWith("$")) ? obj([["$record", r]]) : r;
      }
      if (Array.isArray(x)) return ps;
      if (x instanceof Tagged) {
        const tag = well_formed(x.tag);
        return ps.length ? obj([["$tag", tag], ["value", ps[0]]]) : obj([["$tag", tag]]);
      }
      if (x instanceof Closure) {
        const names = this.closure_captures(x).map(p => p[0]);
        const node = x.node;
        const out = [["body", plain_ast(node[2])], ["captures", new Map(names.map((n, i) => [n, ps[i]]))]];
        if (node.length === 4 && is_rec(node[3]) && rec_has(node[3], "returns"))
          out.push(["params", plain_ast(node[1])], ["returns", plain_ast(rec_get(node[3], "returns"))]);
        else out.push(["params", plain_ast(node[1])]);
        return obj([["$fn", obj(out)]]);
      }
      if (x instanceof Partial) {
        const keys = sorted(rec_keys(x.bound));
        return obj([["$partial", obj([["bound", new Map(keys.map((k, i) => [k, ps[i + 1]]))], ["fn", ps[0]]])]]);
      }
      if (x instanceof T.Contracted)
        return obj([["$contract", obj([["fn", ps[0]], ["label", well_formed(x.label)], ["type", _desc(ps[1])]])]]);
      if (x instanceof T.Type) return obj([["$type", _type_build(x, ps)]]);
      if (x instanceof T.Branded) return obj([["$brand", obj([["type", _desc(ps[0])], ["value", ps[1]]])]]);
      if (x instanceof Extension) {
        const n = x.node;
        const h = n[0];
        if (h === "pure") return obj([["$extension", ["pure", ps[0]]]]);
        if (h === "invoke") return obj([["$extension", ["invoke", n[1], ps[0]]]]);
        if (h === "map" || h === "bind") return obj([["$extension", [h, ps[0], ps[1]]]]);
        if (h === "all") return obj([["$extension", ["all", ps]]]);
        if (h === "attempt") return obj([["$extension", ["attempt", ps[0]]]]);
        if (h === "restrict") return obj([["$extension", ["restrict", ps[0], ps[1]]]]);
        if (h === "sudo") return obj([["$extension", ["sudo", ps[0]]]]);
        return obj([["$extension", ["check", _desc(ps[0]), ps[1], well_formed(n[3])]]]);
      }
      throw new Fault("internal", `can't build ${js_type(x)}`);
    }
  }

  /* A record's keys, in code-point order. A record from the host may have keys that aren't strings. */
  function _keys(r) {
    const raw = Array.from(r.keys());
    if (!raw.every(k => typeof k === "string"))
      throw new Fault("unencodable", "a record whose keys aren't all strings can't be encoded");
    const wf = raw.map(well_formed);
    if (wf.every((k, i) => k === raw[i])) return sorted(raw);
    if (new Set(wf).size !== wf.length)
      throw new Fault("unencodable", "a record with two keys that are the same string once made well-formed " +
        "(lone surrogates) can't be encoded");
    return raw.map((k, i) => [wf[i], k]).sort((a, b) => cp_compare(a[0], b[0])).map(p => p[1]);
  }

  /* A type part's encoding as a descriptor: {"$type": D} is D; a shared type ({"$shared": i}) stays as it is. */
  function _desc(p) { return p instanceof Map && p.size === 1 && p.has("$type") ? p.get("$type") : p; }

  function _what(x) {
    try {
      return describe(x);
    } catch (e) {
      if (e instanceof Fault) return js_type(x);
      throw e;
    }
  }

  function _find(env, name) {
    while (env !== null && env !== undefined) {
      const vs = env.vars;
      if (vs instanceof Map ? vs.has(name) : Object.prototype.hasOwnProperty.call(vs, name))
        return [true, vs instanceof Map ? vs.get(name) : vs[name]];
      env = env.parent;
    }
    return [false, null];
  }

  function _type_parts(t) {
    const c = t.ctor, a = t.args;
    if (PRIMS.has(c) || c === "Ref") return [];
    if (c === "Record") return _keys(a[0]).map(k => rec_get(a[0], k));
    if (c === "Tag") return a[1] === null || a[1] === undefined ? [] : [a[1]];
    if (c === "Fn") return Array.from(a[0]).concat([a[1]]);
    if (c === "Refine") return [a[0], a[1]];
    if (c === "Lazy") return [a[0]];
    if (c === "Nominal") return [a[1]];
    return Array.from(a);
  }

  function _type_build(t, ps) {
    const c = t.ctor, a = t.args;
    const d = ps.map(_desc);
    if (PRIMS.has(c)) return c;
    if (c === "Ref") return a[0] === null || a[0] === undefined ? ["Ref"] : ["Ref", well_formed(a[0])];
    // the names in a type, as any string from the host: a lone surrogate becomes U+FFFD (fields that are then the same
    // name can't be encoded)
    if (c === "Record") {
      const keys = _keys(a[0]).map(well_formed);
      return ["Record", new Map(keys.map((k, i) => [k, d[i]])),
        obj([["open", a[2]], ["optional", sorted(Array.from(a[1], well_formed))]])];
    }
    if (c === "Tag") return ["Tag", well_formed(a[0])].concat(d);
    if (c === "Fn") return ["Fn", d.slice(0, -1), d[d.length - 1]];
    if (c === "Refine") return ["Refine", d[0], ps[1]];
    if (c === "Lazy") return ["Lazy", ps[0]];
    if (c === "Nominal") return ["Nominal", well_formed(a[0]), d[0]];
    return [c].concat(d);
  }

  /* A prepared AST as plain Lisse data (Global markers dropped: a Global is its name; records are Maps),
     iteratively. */
  function plain_ast(e) {
    const out = [null];
    const work = [[e, out, 0]];
    while (work.length) {
      const [x, box, slot] = work.pop();
      const put = v => { if (box instanceof Map) box.set(slot, v); else box[slot] = v; };
      if (x instanceof Global) put(x.name);
      else if (Array.isArray(x)) {
        const nw = new Array(x.length).fill(null);
        put(nw);
        x.forEach((y, i) => work.push([y, nw, i]));
      } else if (is_rec(x)) {
        const nw = new Map();
        const keys = rec_keys(x);
        for (const k of keys) nw.set(k, null);
        put(nw);
        for (const k of keys) work.push([rec_get(x, k), nw, k]);
      } else put(x);
    }
    return out[0];
  }

  /* Does x have identity rather than equality? Functions and plans, and types that hold a function (a refinement or
     a Lazy part, also inside a nominal type): those have no equality, so only the very same value is the same. */
  function identity(x) {
    return is_sharable(x) || (x instanceof T.Type && x.has_fn);
  }

  /* The envelope of v. A generator: it yields what tick() returns every POLL_EVERY parts (a request for the
     machine, from a native) and returns the envelope. */
  function* encode_gen(v, tick) {
    const enc = new _Enc(tick);
    // Pass 1: the value graph. Its nodes are the values with parts (numbered in the order found), each with its parts
    // (the node numbers of those with parts, null for the others).
    const num = new Map(), nodes = [], parts = [], kids = [], todo = [];
    const node = x => {
      if (enc.leaf(x) !== NOPARTS) return null;
      let i = num.get(x);
      if (i === undefined) {
        i = nodes.length;
        num.set(x, i);
        nodes.push(x);
        parts.push(null);
        kids.push(null);
        todo.push(i);
      }
      return i;
    };
    const root = node(v);
    while (todo.length) {
      const i = todo.pop();
      const ps = parts[i] = enc.parts(nodes[i]);
      const ks = [];
      for (const p of ps) {
        const r = enc.step();
        if (r !== null && r !== undefined) yield r;
        ks.push(node(p));
      }
      kids[i] = ks;
    }

    // Pass 2: how often each node occurs in the written tree (see encoding.py), counted up to 2 over the
    // data-to-node edges in topological order.
    const n = nodes.length;
    const ident = nodes.map(identity);
    const occurs = new Array(n).fill(0), indeg = new Array(n).fill(0);
    if (root !== null) occurs[root] = 1;
    for (let i = 0; i < n; i++) {
      for (const k of kids[i]) {
        if (k === null) continue;
        if (ident[i]) occurs[k] = Math.min(2, occurs[k] + 1);
        else indeg[k] += 1;
      }
    }
    const ready = [];
    for (let i = 0; i < n; i++) if (indeg[i] === 0) ready.push(i);
    let done = 0;
    while (ready.length) {
      const i = ready.pop();
      done += 1;
      const r = enc.step();
      if (r !== null && r !== undefined) yield r;
      if (ident[i]) continue;
      for (const k of kids[i]) {
        if (k === null) continue;
        occurs[k] = Math.min(2, occurs[k] + occurs[i]);
        indeg[k] -= 1;
        if (indeg[k] === 0) ready.push(k);
      }
    }
    // Lisse data is immutable, so it has no cycle of its own: host data that contains itself
    if (done !== n)
      throw new Fault("unencodable", "a value that contains itself through data only (host data with a cycle) " +
        "can't be encoded");

    // Pass 3: write. Data is written where it occurs (each node once: the JSON shares it); a value with identity that
    // occurs more than once is written in `shared`, in the order first met, and referred to by index.
    const index = new Map(), bodies = [], memo = new Map(), busy = new Set();

    function* write(root, top0) {
      const vals = [];
      const work = [[ENTER, root, top0]];
      while (work.length) {
        const [op, x, top] = work.pop();
        if (op === EXIT) {
          const i = num.get(x);
          busy.delete(i);
          const k = parts[i].length;
          const got = k ? vals.splice(vals.length - k, k) : [];
          const j = enc.build(x, got);
          if (!top) memo.set(i, j);
          vals.push(j);
          continue;
        }
        const r = enc.step();
        if (r !== null && r !== undefined) yield r;
        const lf = enc.leaf(x);
        if (lf !== NOPARTS) {
          vals.push(lf);
          continue;
        }
        const i = num.get(x);
        if (!top && ident[i] && occurs[i] > 1) {
          let s = index.get(i);
          if (s === undefined) {
            s = bodies.length;
            index.set(i, s);
            bodies.push(x);
          }
          vals.push(obj([["$shared", s]]));
          continue;
        }
        if (!top && memo.has(i)) {
          vals.push(memo.get(i));
          continue;
        }
        if (busy.has(i)) throw new Fault("internal", "the encoder met a value inside itself");   // never loop
        busy.add(i);
        work.push([EXIT, x, top]);
        const ps = parts[i];
        for (let m = ps.length - 1; m >= 0; m--) work.push([ENTER, ps[m], false]);
      }
      return vals[0];
    }

    const value = yield* write(v, false);
    const out_shared = [];
    for (let i = 0; i < bodies.length; i++) out_shared.push(yield* write(bodies[i], true));
    const env = new Map([["lisse", VERSION]]);
    if (out_shared.length) env.set("shared", out_shared);
    env.set("value", value);
    return env;
  }

  /* Run an encode/decode generator outside the machine: each yield is a poll. */
  function drive(gen, poll) {
    while (true) {
      const r = gen.next();
      if (r.done) return r.value;
      if (poll !== null && poll !== undefined) poll();
    }
  }

  function encode(v, poll) { return drive(encode_gen(v, () => true), poll); }

  // ------------------------------------------------------------------------------------------------------- decoding

  function bad(msg) { return new Fault("bad_value", msg); }

  function _need(ok, msg) { if (!ok) throw bad(msg); }

  const LONE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

  function _str(s, what) {
    _need(typeof s === "string", `${what} is a string`);
    _need(!LONE.test(s), `a lone surrogate in ${what}`);
    return s;
  }

  function _repr(v) {          // Python's {v!r}, near enough for a message
    try { return typeof v === "string" ? JSON.stringify(v) : String(JSON.stringify(v)); } catch (e) { return js_type(v); }
  }

  function _same_keys(x, keys) {
    const ks = rec_keys(x);
    return ks.length === keys.length && keys.every(k => rec_has(x, k));
  }

  function _plain_json(x) {    // is x a JSON object: a Map or a plain object
    return is_rec(x);
  }

  /* Decodes one envelope. base: the environment decoded closures resolve their free names in (the standard library
     and the decoding runtime's host values); host_values: those values, for $command and $host. */
  class _Dec {
    constructor(shared, base, host_values, machine) {
      this.shared = shared;
      this.base = base;
      this.host_values = host_values || new Map();
      this.machine = machine;
      this.memo = new Map();      // shared index -> value
      this.busy = new Set();
      this.deferred = [];         // [env vars, captures JSON] of closures not filled in yet
      this.brands = [];           // Branded values to check once every closure is complete
      this.n = 0;
    }

    hv(name) { return rec_has(this.host_values, name) ? rec_get(this.host_values, name) : undefined; }

    /* Decode one JSON value (iteratively). A task is [ENTER, json] or [EXIT, build, k]: build gets the last k decoded
       values. */
    *run(j) {
      const vals = [];
      const work = [[ENTER, j, null]];
      while (work.length) {
        const [op, x, k] = work.pop();
        if (op === EXIT) {
          const got = k ? vals.splice(vals.length - k, k) : [];
          vals.push(x(got));
          continue;
        }
        this.n += 1;
        if (this.n % POLL_EVERY === 0) yield true;
        this.enter(x, vals, work);
      }
      return vals[0];
    }

    enter(x, vals, work) {
      if (x === null || typeof x === "boolean") vals.push(x);
      else if (typeof x === "number") {
        if (!Number.isFinite(x)) throw bad("a number that isn't finite");
        try {
          vals.push(norm(x));
        } catch (e) {
          if (!(e instanceof Fault)) throw e;
          throw bad("a number out of range");
        }
      } else if (typeof x === "string") vals.push(_str(x, "a string"));
      else if (Array.isArray(x)) {
        work.push([EXIT, ps => ps, x.length]);
        for (let i = x.length - 1; i >= 0; i--) work.push([ENTER, x[i], null]);
      } else if (_plain_json(x)) {
        const marks = rec_keys(x).filter(k => typeof k === "string" && k.startsWith("$"));
        if (!marks.length) this.record(x, work);
        else {
          _need(marks.length === 1 && MARKERS.includes(marks[0]), `an unknown or ambiguous marker: ${marks[0]}`);
          this["m_" + marks[0].slice(1)](x, rec_get(x, marks[0]), vals, work);
        }
      } else throw bad(`not JSON: ${js_type(x)}`);
    }

    record(r, work) {
      const raw = rec_keys(r);
      for (const k of raw) _str(k, "a record key");
      const keys = sorted(raw);
      work.push([EXIT, ps => new Map(keys.map((k, i) => [k, ps[i]])), keys.length]);
      for (let i = keys.length - 1; i >= 0; i--) work.push([ENTER, rec_get(r, keys[i]), null]);
    }

    /* Decode items (JSON values), then build(values). */
    sub(work, items, build) {
      work.push([EXIT, build, items.length]);
      for (let i = items.length - 1; i >= 0; i--) work.push([ENTER, items[i], null]);
    }

    only(x, keys, what) { _need(_same_keys(x, keys), `${what} has exactly the keys ${keys.join(", ")}`); }

    // markers ------------------------------------------------------------------------------------------------

    m_record(x, v, vals, work) {
      this.only(x, ["$record"], "$record");
      _need(_plain_json(v), "$record holds a record");
      this.record(v, work);
    }

    m_tag(x, v, vals, work) {
      _need(rec_keys(x).every(k => k === "$tag" || k === "value"), "a tagged value has the keys $tag and value");
      const tag = _str(v, "a tag");
      _need(tag !== "", "a tag is a non-empty string");
      if (rec_has(x, "value")) this.sub(work, [rec_get(x, "value")], ps => new Tagged(tag, ps[0]));
      else vals.push(new Tagged(tag));
    }

    m_shared(x, v, vals, work) {
      this.only(x, ["$shared"], "$shared");
      _need(Number.isInteger(v) && v >= 0 && v < this.shared.length, "$shared names an entry of shared");
      if (this.memo.has(v)) {
        vals.push(this.memo.get(v));
        return;
      }
      _need(!this.busy.has(v), "a cycle that passes through no function's captures");
      const body = this.shared[v];
      // only what the encoder shares: a function, a plan, or a type without equality (data is written in place)
      _need(_plain_json(body) && rec_keys(body).length === 1 && SHARED_MARKERS.includes(rec_keys(body)[0]),
        "an entry of shared is a function, a plan or a type that holds a function");
      _need(!rec_has(body, "$type") || !_plain_json(rec_get(body, "$type")),
        "an entry of shared is a type, not an alias of another entry");
      if (_plain_json(body) && _same_keys(body, ["$fn"])) {
        const c = this.closure(rec_get(body, "$fn"));    // allocated now, completed later: a cycle through it closes
        this.memo.set(v, c);
        vals.push(c);
        return;
      }
      this.busy.add(v);
      const done = ps => {
        _need(!(ps[0] instanceof T.Type) || ps[0].has_fn,
          "an entry of shared is a type only if it holds a function (other types are written in place)");
        this.busy.delete(v);
        this.memo.set(v, ps[0]);
        return ps[0];
      };
      work.push([EXIT, done, 1]);
      work.push([ENTER, body, null]);
    }

    m_fn(x, v, vals, work) {
      this.only(x, ["$fn"], "$fn");
      vals.push(this.closure(v));
    }

    closure(v) {
      _need(_plain_json(v) && rec_has(v, "params") && rec_has(v, "body") && rec_has(v, "captures") &&
        rec_keys(v).every(k => k === "params" || k === "body" || k === "captures" || k === "returns"), "a malformed $fn");
      const caps = rec_get(v, "captures");
      _need(_plain_json(caps), "a $fn's captures are a record");
      let node;
      try {
        for (const k of rec_keys(caps)) _ident(k, "a captured name");
        node = ["fn", rec_get(v, "params"), rec_get(v, "body")];
        if (rec_has(v, "returns")) node.push({ returns: rec_get(v, "returns") });
        node = prepare(node, rec_keys(caps));
      } catch (e) {
        if (e instanceof CoreError) throw bad(`a $fn that isn't canonical: ${e.message}`);
        throw e;
      }
      const env = new Env(new Map(), this.base, true);
      this.deferred.push([env.vars, caps]);
      return make_closure(node, env);
    }

    m_lib(x, v, vals, work) {
      this.only(x, ["$lib"], "$lib");
      const f = typeof v === "string" ? _lib_value(v) : null;
      _need(f !== null, `$lib names no standard function: ${_repr(v)}`.slice(0, 200));
      vals.push(f);
    }

    m_host(x, v, vals, work) {
      this.only(x, ["$host"], "$host");
      _need(v === "ref" || v === "Ref", "$host is ref or Ref");
      const f = this.hv(v);
      _need(v === "ref" ? f === L.host.REF : f instanceof T.TypeCtor && f.name === "Ref",
        `${v} needs a host that declares a reference domain`);
      vals.push(f);
    }

    m_command(x, v, vals, work) {
      this.only(x, ["$command"], "$command");
      _str(v, "a command name");
      let node = this.host_values;
      for (const seg of v.split(".")) {
        node = is_rec(node) && rec_has(node, seg) ? rec_get(node, seg) : null;
      }
      _need(node !== null && node !== undefined && typeof node === "object" && node.name === v &&
        typeof node.field_types === "function", `the host has no command ${_repr(v)}`.slice(0, 200));
      vals.push(node);
    }

    m_ref(x, v, vals, work) {
      this.only(x, ["$ref"], "$ref");
      _need(_plain_json(v) && _same_keys(v, ["type", "ref"]), "$ref has a type and a ref");
      _need(_str(rec_get(v, "type"), "a reference's type") !== "", "a reference's type is a non-empty string");
      vals.push(new L.host.RefValue(rec_get(v, "type"), L.refs.decode(rec_get(v, "ref"), msg => _need(false, msg))));
    }

    m_partial(x, v, vals, work) {
      const { is_fn, params_of } = L.stdlib;
      this.only(x, ["$partial"], "$partial");
      const b = _plain_json(v) ? rec_get(v, "bound") : undefined;
      _need(_plain_json(v) && _same_keys(v, ["fn", "bound"]) && _plain_json(b) && rec_keys(b).length > 0,
        "$partial has a fn and a non-empty bound record");
      const raw = rec_keys(b);
      for (const k of raw) _str(k, "a bound name");
      const keys = sorted(raw);
      const build = ps => {
        const fn = ps[0];
        const values = new Map(keys.map((k, i) => [k, ps[i + 1]]));
        _need(is_fn(fn) && !(fn instanceof Partial), "a $partial's fn is a function (not a partial)");
        const names = new Set(params_of(fn).map(p => p[0]));
        _need(keys.every(k => names.has(k)), "a $partial binds a name its function has no parameter for");
        return new Partial(fn, values);
      };
      this.sub(work, [rec_get(v, "fn")].concat(keys.map(k => rec_get(b, k))), build);
    }

    m_contract(x, v, vals, work) {
      const { is_fn } = L.stdlib;
      this.only(x, ["$contract"], "$contract");
      _need(_plain_json(v) && _same_keys(v, ["fn", "type", "label"]), "$contract has a fn, a type and a label");
      const label = _str(rec_get(v, "label"), "a contract's label");
      const build = ps => {
        const [fn, t] = ps;
        _need(is_fn(fn), "a $contract's fn is a function");
        _need(t instanceof T.Type && t.ctor === "Fn", "a $contract's type is an Fn type");
        return new T.Contracted(fn, t, label);
      };
      work.push([EXIT, build, 2]);
      work.push([ENTER, new Map([["$type", rec_get(v, "type")]]), null]);
      work.push([ENTER, rec_get(v, "fn"), null]);
    }

    m_brand(x, v, vals, work) {
      this.only(x, ["$brand"], "$brand");
      _need(_plain_json(v) && _same_keys(v, ["type", "value"]), "$brand has a type and a value");
      const build = ps => {
        const [t, value] = ps;
        _need(t instanceof T.NominalType, "a $brand's type is a nominal type");
        const b = new T.Branded(t, value);
        this.brands.push(b);         // checked against its representation once the closures are complete
        return b;
      };
      work.push([EXIT, build, 2]);
      work.push([ENTER, rec_get(v, "value"), null]);
      work.push([ENTER, new Map([["$type", rec_get(v, "type")]]), null]);
    }

    m_extension(x, v, vals, work) {
      const { is_fn } = L.stdlib;
      this.only(x, ["$extension"], "$extension");
      _need(Array.isArray(v) && v.length > 0 && typeof v[0] === "string", "a $extension is a node [head, ...]");
      const h = v[0], n = v.length;
      const plan = p => {
        _need(p instanceof Extension, "a plan's part is a plan");
        return p;
      };
      if (h === "pure" && n === 2) {
        this.sub(work, [v[1]], ps => new Extension(["pure", ps[0]]));
      } else if (h === "invoke" && n === 3) {
        const name = _str(v[1], "a command name");
        _need(name !== "", "a command name is non-empty");
        this.sub(work, [v[2]], ps => {
          _need(ps[0] instanceof Map, "an invocation's arguments are a record");
          return new Extension(["invoke", name, ps[0]]);
        });
      } else if ((h === "map" || h === "bind") && n === 3) {
        this.sub(work, [v[1], v[2]], ps => {
          _need(is_fn(ps[1]), `a ${h} node's continuation is a function`);
          return new Extension([h, plan(ps[0]), ps[1]]);
        });
      } else if (h === "all" && n === 2 && Array.isArray(v[1])) {
        this.sub(work, v[1], ps => new Extension(["all", ps.map(plan)]));
      } else if (h === "attempt" && n === 2) {
        this.sub(work, [v[1]], ps => new Extension(["attempt", plan(ps[0])]));
      } else if (h === "sudo" && n === 2) {         // a request for elevation: approval is the host's, never encoded
        this.sub(work, [v[1]], ps => new Extension(["sudo", plan(ps[0])]));
      } else if (h === "restrict" && n === 3) {     // a policy can only remove authority
        this.sub(work, [v[1], v[2]], ps => {
          _need(is_fn(ps[0]), "a restrict node's policy is a function");
          return new Extension(["restrict", ps[0], plan(ps[1])]);
        });
      } else if (h === "check" && n === 4) {
        const label = _str(v[3], "a check's label");
        this.sub(work, [new Map([["$type", v[1]]]), v[2]], ps => {
          _need(ps[0] instanceof T.Type, "a check node's type is a type");
          return new Extension(["check", ps[0], plan(ps[1]), label]);
        });
      } else {
        throw bad(`a malformed plan node ${_repr(String(h).slice(0, 40))}`);
      }
    }

    m_type(x, v, vals, work) {
      this.only(x, ["$type"], "$type");
      this.type_desc(v, vals, work);
    }

    /* A type descriptor: its type parts are descriptors (decoded as $type), its function parts values. */
    type_desc(d, vals, work) {
      const { is_fn } = L.stdlib;
      const guard = build => ps => {
        try {
          return build(ps);
        } catch (f) {
          if (!(f instanceof Fault) || f.code === "bad_value") throw f;
          throw bad(`a malformed type descriptor: ${f.message}`);
        }
      };
      const ty = (ds, build) => {
        work.push([EXIT, guard(build), ds.length]);
        for (let i = ds.length - 1; i >= 0; i--) work.push([ENTER, new Map([["$type", ds[i]]]), null]);
      };
      const fn = (f, what) => {
        _need(is_fn(f), `${what} is a function`);
        return f;
      };
      if (typeof d === "string") {
        _need(PRIMS.has(d), `an unknown type ${_repr(d.slice(0, 40))}`);
        vals.push(prim(d));
        return;
      }
      if (_plain_json(d)) {            // a shared type (one without equality): {"$shared": i}
        _need(_same_keys(d, ["$shared"]), "a type descriptor is a name, [ctor, ...] or {$shared: i}");
        this.sub(work, [d], ps => {
          _need(ps[0] instanceof T.Type, "a $shared type descriptor names a type");
          return ps[0];
        });
        return;
      }
      _need(Array.isArray(d) && d.length > 0 && typeof d[0] === "string", "a type descriptor is a name or [ctor, ...]");
      const c = d[0], a = d.slice(1);
      try {
        if (UNARY.includes(c) && a.length === 1 || c === "Result" && a.length === 2) {
          ty(a, ps => new T.Type(c, ps));
        } else if ((c === "Tuple" || c === "Union") && (c === "Tuple" || a.length)) {
          ty(a, ps => new T.Type(c, ps));
        } else if (c === "Record" && a.length === 2 && _plain_json(a[0]) && _plain_json(a[1])) {
          const raw = rec_keys(a[0]);
          for (const k of raw) _str(k, "a field name");
          const keys = sorted(raw);
          const opts = a[1];
          _need(_same_keys(opts, ["optional", "open"]), "a Record descriptor's options are optional and open");
          const optional = rec_get(opts, "optional");
          // Python: opts["optional"] == sorted(set(opts["optional"])) (a non-string makes sorted() fail: bad_value)
          _need(Array.isArray(optional) && optional.every(s => typeof s === "string") &&
            optional.every((s, i) => i === 0 || cp_compare(optional[i - 1], s) < 0),
          "a Record's optional fields are listed once, in order");
          const open = rec_get(opts, "open");
          ty(keys.map(k => rec_get(a[0], k)), ps => T._record([new Map(keys.map((k, i) => [k, ps[i]])),
            new Map([["optional", Array.from(optional)], ["open", open]])]));
        } else if (c === "Tag" && (a.length === 1 || a.length === 2)) {
          const name = _str(a[0], "a tag name");
          ty(a.slice(1), ps => T._tag([name].concat(ps)));
        } else if (c === "Fn" && a.length === 2 && Array.isArray(a[0])) {
          const k = a[0].length;
          ty(a[0].concat([a[1]]), ps => new T.Type("Fn", [ps.slice(0, k), ps[k]]));
        } else if (c === "Refine" && a.length === 2) {
          work.push([EXIT, ps => new T.Type("Refine", [ps[0], fn(ps[1], "a refinement's predicate")]), 2]);
          work.push([ENTER, a[1], null]);
          work.push([ENTER, new Map([["$type", a[0]]]), null]);
        } else if (c === "Lazy" && a.length === 1) {
          this.sub(work, [a[0]], ps => new T.Type("Lazy", [fn(ps[0], "a Lazy type's thunk")]));
        } else if (c === "Nominal" && a.length === 2) {
          const ident = _str(a[0], "a nominal identity");
          _need(ident !== "", "a nominal identity is non-empty");
          ty([a[1]], ps => new T.NominalType("Nominal", [ident, ps[0]]));
        } else if (c === "Ref" && a.length <= 1) {
          if (!a.length) {
            vals.push(new T.Type("Ref", [null, new Set()]));
            return;
          }
          const iface = _str(a[0], "an interface name");
          const ctor = this.hv("Ref");
          _need(ctor instanceof T.TypeCtor && ctor.name === "Ref", "a Ref type needs a host that declares a reference domain");
          vals.push(ctor.build([iface]));
        } else {
          throw bad(`a malformed type descriptor ${_repr(c.slice(0, 40))}`);
        }
      } catch (f) {
        if (!(f instanceof Fault) || f.code === "bad_value") throw f;
        throw bad(`a malformed type descriptor: ${f.message}`);
      }
    }

    // the end ------------------------------------------------------------------------------------------------

    /* Fill in the closures' captures (which may reach more closures), then check the brands. */
    *finish() {
      while (this.deferred.length) {
        const [vars_, caps] = this.deferred.pop();
        for (const k of sorted(rec_keys(caps))) {
          const v = yield* this.run(rec_get(caps, k));
          if (vars_ instanceof Map) vars_.set(k, v); else vars_[k] = v;
        }
      }
      _need(this.memo.size === this.shared.length, "an entry of shared that nothing refers to");
      if (this.brands.length && (this.machine === null || this.machine === undefined))
        throw bad("a branded value can only be decoded by a runtime (its representation is checked)");
      for (const b of this.brands)
        b.value = this.machine.call(T.CHECK, [b.value, b.type.args[1], b.type.args[0]]);
    }
  }

  function* decode_gen(j, base, host_values, machine) {
    _need(is_rec(j) && rec_has(j, "value") && rec_keys(j).every(k => k === "lisse" || k === "value" || k === "shared"),
      "an encoded value is {lisse: 1, value, shared?}");
    const ver = rec_get(j, "lisse");
    _need(Number.isInteger(ver) && ver === VERSION,
      `unsupported value format version ${String(ver === undefined ? "None" : ver).slice(0, 20)} (this is ${VERSION})`);
    const shared = rec_has(j, "shared") ? rec_get(j, "shared") : [];
    _need(Array.isArray(shared), "shared is a list");
    const d = new _Dec(shared, base, host_values, machine);
    let v;
    try {
      v = yield* d.run(rec_get(j, "value"));
      yield* d.finish();
    } catch (e) {
      if (e instanceof Fault) throw e;
      if (e instanceof RangeError) throw bad("a value nested too deeply");
      if (e instanceof TypeError || e instanceof Error) throw bad(`a malformed encoding (${e.name})`);
      throw e;
    }
    return v;
  }

  function decode(j, base, host_values, machine, poll) {
    return drive(decode_gen(j, base, host_values, machine), poll);
  }

  // ------------------------------------------------------------------------------------------------- the library

  /* A call target that calls the machine's poll at once. A native's Call costs the machine a step or two, and the
     machine polls every POLL_EVERY steps: a tick per POLL_EVERY parts would poll once per million parts. */
  const _POLL_NOW = Object.freeze({
    apply(machine, args, named) {
      if (machine.poll !== null && machine.poll !== undefined) machine.poll();
      return null;
    },
  });

  /* The value's encoding (spec/values.md), as Lisse data: {lisse: 1, value, shared?}. */
  function* b_encode(value) {
    return yield* encode_gen(value, () => new Call(_POLL_NOW, []));
  }

  H.lib_set("encode", new Native("encode", [["value", true]], b_encode, true));

  L.encoding = { ENTER, EXIT, SHARABLE, MARKERS, PRIMS, UNARY, SHARED_MARKERS, _lib_names, _lib_value, _Enc, _find,
    _keys, _desc, _type_parts, _type_build, plain_ast, identity, encode_gen, drive, encode, bad, _need, _str, _Dec,
    decode_gen, decode, _POLL_NOW, b_encode };
})();
