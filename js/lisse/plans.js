/* Plans (spec/effects.md): host commands as functions that build plans, inspection, and the executor.
 * Port of lisse/plans.py (the reference): same names, same order of checks, same fault codes.
 *
 * Purity is structural. A `Command` value holds only a name and its declared types, never the host's handler, and the
 * standard library has no way to run a plan, so evaluating Lisse code can't perform an effect. Only `execute` (called
 * by the embedder, see runtime.js) interprets a plan, and every invocation goes through the host it is given.
 *
 * The executor is a loop over an explicit stack of plan frames, written as a generator that yields each invocation to
 * a driver and receives its result (or has the fault thrown in). The sync and async drivers (runtime.js) share it.
 * Continuations (`map`, `flat_map`) are pure Lisse functions, run by the machine one at a time.
 *
 * Host data (what a handler returns) is JSON-like JavaScript data: null, booleans, numbers, strings, arrays, and
 * records as either a Map or a plain object; Tagged values and references are read too (see from_host).
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NOPAY, NONE, Extension, Pure, Native, describe, norm, quote, well_formed, equal, cp_compare } = L.values;
  const { Call, TailCall, Paused, now, POLL_EVERY } = L.machine;
  const S = L.stdlib;
  const T = L.types;

  // ------------------------------------------------------------------------------------------ JSON-like helpers
  // Shared by plans, encoding, host, runtime and modules: a record from outside Lisse (host data, an encoding, a
  // conformance file) is a Map or a plain object; a Lisse record is always a Map.

  function is_plain(x) {
    if (x === null || typeof x !== "object" || Array.isArray(x)) return false;
    const p = Object.getPrototypeOf(x);
    return p === Object.prototype || p === null;
  }

  function is_rec(x) { return x instanceof Map || is_plain(x); }

  function rec_keys(x) { return x instanceof Map ? Array.from(x.keys()) : Object.keys(x); }

  function rec_has(x, k) {
    return x instanceof Map ? x.has(k) : Object.prototype.hasOwnProperty.call(x, k);
  }

  function rec_get(x, k) { return x instanceof Map ? x.get(k) : (rec_has(x, k) ? x[k] : undefined); }

  function rec_size(x) { return x instanceof Map ? x.size : Object.keys(x).length; }

  // Python's type(x).__name__, for messages about foreign JavaScript data
  function js_type(x) {
    if (x === null) return "null";
    if (x === undefined) return "undefined";
    if (typeof x === "object" || typeof x === "function") return (x.constructor && x.constructor.name) || typeof x;
    return typeof x;
  }

  function is_thenable(x) {
    return x !== null && (typeof x === "object" || typeof x === "function") && typeof x.then === "function";
  }

  // the standard library table, whatever stdlib.js keeps it in
  function lib() { return L.stdlib.LIB; }
  function lib_has(name) { const l = lib(); return l instanceof Map ? l.has(name) : Object.prototype.hasOwnProperty.call(l, name); }
  function lib_get(name) { const l = lib(); return l instanceof Map ? l.get(name) : (lib_has(name) ? l[name] : undefined); }
  function lib_set(name, v) { const l = lib(); if (l instanceof Map) l.set(name, v); else l[name] = v; }
  function lib_names() { const l = lib(); return l instanceof Map ? Array.from(l.keys()) : Object.keys(l); }

  // named arguments as a Map (the machine passes a Map, or nothing)
  function named_map(named) {
    if (named === null || named === undefined) return new Map();
    if (named instanceof Map) return named;
    return new Map(Object.entries(named));
  }

  const H = { is_plain, is_rec, rec_keys, rec_has, rec_get, rec_size, js_type, is_thenable, lib_has, lib_get, lib_set,
    lib_names, named_map };

  // ------------------------------------------------------------------------------------------------------ commands

  /* A host command: a function of one record (its input) that returns the plan invoking it. Its parameters are the
     input record's fields, so `@` binds them by name (checked against their declared types when bound). */
  class Command {
    constructor(name, input_, output) {
      this.name = name;
      this.input = input_;
      this.output = output;
    }

    apply(machine, args, named) {
      return new TailCall(INVOKE, [this, Array.from(args), named || new Map()]);
    }

    params_of() {
      const [fields, opt] = this.input.args;
      return rec_keys(fields).map(k => [k, !opt.has(k)]);
    }

    field_types() { return this.input.args[0]; }

    toString() { return "<command " + this.name + ">"; }
  }
  Command.prototype.KIND = "function";

  function* _invoke_gen(cmd, args, named) {
    if (args.length > 1) throw new Fault("arity", `${cmd.name} takes one record (${args.length} arguments given)`);
    const rec = args.length ? args[0] : new Map();
    if (!(rec instanceof Map)) throw new Fault("type", `${cmd.name} takes a record, got ${describe(rec)}`);
    named = named_map(named);
    for (const k of rec.keys()) {
      if (named.has(k)) throw new Fault("rebind", `${quote(k)} is already bound`);
    }
    const merged = new Map(named);
    for (const [k, v] of rec) merged.set(k, v);
    let full = new Map(Array.from(merged.keys()).sort(cp_compare).map(k => [k, merged.get(k)]));
    full = yield new Call(T.CHECK, [full, cmd.input, `${cmd.name}: input`]);
    return new Extension(["invoke", cmd.name, full]);
  }

  const INVOKE = new Native("invoke", [["command", true], ["args", true], ["named", true]], _invoke_gen, true);

  /* A provider's composite operation (spec/extension.md §4.2) as a value: a Lisse function `fn` (framed: what it
     gives runs as the composite's invocation) called the way an operation is, with one record. Fields bound by `@`
     (an interface's `of`, by interfaces.resolve) merge into the record it is given, as a command's do, so a
     composite implementing an interface receives `{of, ...args}` exactly as a native operation would. Called with
     one argument and nothing bound, it gets that argument as it is; with none, `{}`. `input` (a record type, or
     null) is checked against the record; `output` (or null) against the result of the Extension it returns. */
  class Composite {
    constructor(name, fn, input_ = null, output = null) {
      this.name = name;
      this.fn = fn;
      this.input = input_;
      this.output = output;
    }

    apply(machine, args, named) {
      return new TailCall(COMPOSITE_CALL, [this, Array.from(args), named || new Map()]);
    }

    params_of() {
      if (this.input === null || this.input.ctor !== "Record") return [];
      const [fields, opt] = this.input.args;
      return rec_keys(fields).map(k => [k, !opt.has(k)]);
    }

    toString() { return "<composite " + this.name + ">"; }
  }
  Composite.prototype.KIND = "function";
  Composite.prototype.open_record = true;      // `@` binds any field name (its input is a record, maybe undeclared)

  function* _composite_gen(c, args, named) {
    if (args.length > 1) throw new Fault("arity", `${c.name} takes one record (${args.length} arguments given)`);
    named = named_map(named);
    let arg;
    if (named.size) {
      const rec = args.length ? args[0] : new Map();
      if (!(rec instanceof Map)) throw new Fault("type", `${c.name} takes a record, got ${describe(rec)}`);
      for (const k of rec.keys()) {
        if (named.has(k)) throw new Fault("rebind", `${quote(k)} is already bound`);
      }
      const merged = new Map(named);
      for (const [k, v] of rec) merged.set(k, v);
      arg = new Map(Array.from(merged.keys()).sort(cp_compare).map(k => [k, merged.get(k)]));
    } else {
      arg = args.length ? args[0] : new Map();
    }
    if (c.input !== null) arg = yield new Call(T.CHECK, [arg, c.input, `${c.name}: input`]);
    if (c.output === null) return new TailCall(c.fn, [arg]);
    const plan = as_plan(yield new Call(c.fn, [arg]));
    if (!(plan instanceof Extension))
      throw new Fault("type", `${c.name}: a composite gives an Extension, got ${describe(plan)}`);
    return new Extension(["check", c.output, plan, `${c.name}: output`]);
  }

  const COMPOSITE_CALL = new Native("composite", [["composite", true], ["args", true], ["named", true]],
    _composite_gen, true);

  // ---------------------------------------------------------------------------------------------------- inspection

  /* {known: [{cmd, args}...], dynamic}: the invocations visible without running anything, in execution order;
     dynamic is true when a continuation may add more (a flat_map: what it does depends on a result). */
  /* v, or the Extension it stands for when it is a Pure (a pure value whose context is decided where it runs). */
  function as_plan(v) {
    return v instanceof Pure ? new Extension(["pure", v.value]) : v;
  }

  const SEALED = new Set(["std.frame", "extension.as_provider"]);  // invocations effects reports without their arguments

  function* b_effects(plan) {
    plan = as_plan(plan);
    if (!(plan instanceof Extension)) throw new Fault("type", `effects: expected an Extension, got ${describe(plan)}`);
    const known = [];
    let dynamic = false;
    const work = [plan], seen = new Set();
    let n = 0;
    while (work.length) {
      const node = work.pop().node;
      const h = node[0];
      n += 1;
      if (n % S.TICK_EVERY === 0) yield new Call(S._TICK, []);
      if (h === "invoke" && SEALED.has(node[1])) {
        // a composite's invocation: what it runs holds its provider's token, so it isn't shown (it would let a
        // program run the composite's grant-bearing plans outside it); it may do anything
        known.push(new Map([["cmd", node[1]], ["args", new Map()]]));
        dynamic = true;
      } else if (h === "invoke") {
        known.push(new Map([["cmd", node[1]], ["args", node[2]]]));
        if (!dynamic) {               // an operation given computations (async.spawn, ...) may run anything
          const scan = [node[2]];
          while (scan.length && !dynamic) {
            const x = scan.pop();
            if (x instanceof Extension) dynamic = true;
            else if ((x instanceof Map || Array.isArray(x) || x instanceof Tagged) && !seen.has(x)) {
              seen.add(x);            // shared across the whole walk: each container once (linear)
              n += 1;
              if (n % S.TICK_EVERY === 0) yield new Call(S._TICK, []);
              if (x instanceof Map) for (const y of x.values()) scan.push(y);
              else if (Array.isArray(x)) for (const y of x) scan.push(y);
              else if (x.value !== NOPAY) scan.push(x.value);
            }
          }
        }
      } else if (h === "map" || h === "attempt" || h === "sudo") work.push(node[1]);
      else if (h === "restrict") work.push(node[2]);
      else if (h === "check") work.push(node[2]);
      else if (h === "bind") {
        dynamic = true;
        work.push(node[1]);
      } else if (h === "all") {
        for (let i = node[1].length - 1; i >= 0; i--) work.push(node[1][i]);
      }
    }
    return new Map([["known", known], ["dynamic", dynamic]]);
  }

  lib_set("effects", new Native("effects", [["m", true]], b_effects, true));

  // ------------------------------------------------------------------------------------------------------ executor

  /* What the executor asks its driver to perform: one invocation (input already checked), in `state` (the
     restrictions and elevation scopes around it: see extension.js). */
  class Invocation {
    constructor(name, args, state = null) {
      this.name = name;
      this.args = args;
      this.state = state;
    }
  }

  /* What the executor asks its driver when it reaches sudo(m): may m run elevated? The driver sends back true or
     false (anything else is false). */
  const SLICE = 0.01;      // seconds of pure work an asynchronous execution does before it lets other work run

  /* The time slice of one asynchronous driver (spec/embedding.md §5): pure work stops at the first check after
     `deadline` (now(), seconds); the driver calls reset() whenever it has let the event loop run. */
  class Turn {
    constructor(slice) {
      this.slice = slice;
      this.reset();
    }

    reset() { this.deadline = now() + this.slice; }

    spent() { return now() >= this.deadline; }
  }

  /* What the executor yields when its turn's slice is spent: the driver sends back null once other work ran. */
  const PAUSE = Object.freeze({ toString() { return "PAUSE"; } });

  /* machine.call(f, args), pausing (yield PAUSE) whenever the turn's slice is spent. */
  function* _call(machine, f, args, turn) {
    if (turn === null) return machine.call(f, args);
    let r = machine.call_sliced(f, args, turn.deadline);
    while (r instanceof Paused) {
      let ok = false;
      try {
        yield PAUSE;
        ok = true;
      } finally {
        if (!ok) r.close();         // closed (cancelled) or a fault thrown in while paused: the run is abandoned
      }
      r = machine.resume(r, turn.deadline);
    }
    return r;
  }

  class Approval {
    constructor(plan, state) {
      this.plan = plan;
      this.state = state;
    }
  }

  /* The part of the execution context a computation itself changes: restrictions (policies pushed by restrict,
     innermost last) and elevation scopes (pushed by approved sudos). Immutable: restrict and sudo make new ones. */
  class State {
    /* authority: the context deciding (null: the execution's); frames: the provenance, outermost first (objects
       {provider, operation, principal} and, for composites, a token); mode: "context" | "delegated" | "provider"
       (spec/composition.md §4) */
    constructor(restrictions = [], scopes = [], authority = null, frames = [], mode = "context") {
      this.restrictions = Object.freeze(Array.from(restrictions));
      this.scopes = Object.freeze(Array.from(scopes));
      this.authority = authority === undefined ? null : authority;
      this.frames = Object.freeze(Array.from(frames));
      this.mode = mode;
    }

    restrict(policy, mode = null) {
      return new State(this.restrictions.concat([policy]), this.scopes, this.authority, this.frames, mode || this.mode);
    }

    elevate(scope) { return new State(this.restrictions, this.scopes.concat([scope]), this.authority, this.frames, this.mode); }

    /* The same authority, one invocation deeper in the provenance. */
    enter(frame) { return new State(this.restrictions, this.scopes, this.authority, this.frames.concat([frame]), this.mode); }

    /* True when an approved elevation scope encloses this point and hasn't ended. */
    elevated() { return this.scopes.some(sc => sc.active); }
  }

  /* An approved elevation. Active from approval until its sudo's computation completes, fails or is cancelled;
     whatever holds it afterwards (a task, a handle, a continuation run later) sees it ended. */
  class Scope {
    constructor(principal = null) {
      this.active = true;
      this.principal = principal;
    }

    end() { this.active = false; }
  }

  /* Run a plan: yields Invocation and Approval requests; the driver sends back each result (an invocation's already
     read and checked against the command's output type) or throws its fault in. Returns the plan's result. A
     failure stops the plan at once (no rollback, no later effect) unless an `attempt` node encloses it. Every
     elevation scope opened here ends when its sudo node is left, however it is left (a result, a fault, the driver
     closing this generator with return()). Given a turn, it also yields PAUSE when the turn's slice is spent. */
  function* steps(machine, plan, state = null, turn = null) {
    plan = as_plan(plan);
    if (!(plan instanceof Extension)) throw new Fault("type", `execute: expected an Extension, got ${describe(plan)}`);
    const stack = [];   // frames: ["map", f] ["bind", f] ["attempt", state] ["check", T, label] ["all", plans, i, acc]
    //                             ["ctx", saved_state, scope|null]
    let cur = state !== null && state !== undefined ? state : new State();
    let p = plan, val = null, running = true;
    const poll = machine.poll;
    try {
      while (true) {
        try {
          while (true) {
            machine.steps += 1;        // plan steps and continuation steps share the machine's poll counter
            if ((poll !== null && poll !== undefined || turn !== null) && machine.steps % POLL_EVERY === 0) {
              if (poll !== null && poll !== undefined) poll();
              if (turn !== null && turn.spent()) yield PAUSE;
            }
            if (running) {
              const node = p.node;
              const h = node[0];
              if (h === "pure") {
                val = node[1];
                running = false;
              } else if (h === "invoke") {
                val = yield new Invocation(node[1], node[2], cur);
                running = false;
              } else if (h === "map" || h === "bind") {
                stack.push([h, node[2]]);
                p = node[1];
              } else if (h === "all") {
                if (node[1].length) {
                  stack.push(["all", node[1], 1, []]);
                  p = node[1][0];
                } else {
                  val = [];
                  running = false;
                }
              } else if (h === "attempt") {
                stack.push(["attempt", cur]);
                p = node[1];
              } else if (h === "check") {
                stack.push(["check", node[1], node[3]]);
                p = node[2];
              } else if (h === "restrict") {
                stack.push(["ctx", cur, null]);
                cur = cur.restrict(node[1]);
                p = node[2];
              } else if (h === "sudo") {
                const ok = yield new Approval(node[1], cur);
                if (ok !== true) throw new Fault("denied", "elevation (sudo) was not approved");
                const scope = new Scope();
                stack.push(["ctx", cur, scope]);
                cur = cur.elevate(scope);
                p = node[1];
              } else {
                throw new Fault("internal", `unknown plan node ${h}`);
              }
              continue;
            }
            if (!stack.length) return val;
            const fr = stack.pop();
            const h = fr[0];
            if (h === "map") {
              val = yield* _call(machine, fr[1], [val], turn);
            } else if (h === "bind") {
              const q = as_plan(yield* _call(machine, fr[1], [val], turn));
              if (!(q instanceof Extension)) throw new Fault("context", `an Extension continuation gave ${describe(q)}, not an Extension`);
              p = q;
              running = true;
            } else if (h === "all") {
              fr[3].push(val);
              if (fr[2] < fr[1].length) {
                p = fr[1][fr[2]];
                running = true;
                fr[2] += 1;
                stack.push(fr);
              } else {
                val = fr[3];
              }
            } else if (h === "attempt") {
              val = new Tagged("ok", val);
            } else if (h === "ctx") {
              cur = fr[1];
              if (fr[2] !== null) fr[2].end();
            } else {
              val = yield* _call(machine, T.CHECK, [val, fr[1], fr[2] + " (when the plan ran)"], turn);
            }
          }
        } catch (fault) {
          if (!(fault instanceof Fault)) throw fault;
          if (fault.fatal) throw fault;
          while (stack.length && stack[stack.length - 1][0] !== "attempt") {
            const fr = stack.pop();
            if (fr[0] === "ctx" && fr[2] !== null) fr[2].end();
          }
          if (!stack.length) throw fault;
          cur = stack.pop()[1];
          val = new Tagged("err", fault.as_record());
          running = false;
        }
      }
    } finally {
      for (const fr of stack) {       // however the generator ends: no scope outlives it
        if (fr[0] === "ctx" && fr[2] !== null) fr[2].end();
      }
    }
  }

  // ------------------------------------------------------------------------------------------- host boundary codec

  const HOST_DEPTH = 256;   // a codec limit on host JSON nesting (fault `limit`), not a language limit
  const ENCODED = ["$tag", "$record", "$fn", "$builtin", "$cmd", "$partial", "$contract", "$extension", "$context",
    "$namespace", "$ref", "$handle", "$type", "$brand"];
  const _CLAIMS = { Known: ["Known"], Option: ["Option", "Null"], Result: ["Result"] };

  /* A copy of a value for the host (a command's arguments, a result handed to the embedder): records, lists, tagged
     values, references, branded values and plans are rebuilt, so host code mutating them can't change a Lisse value
     or a plan. Functions and type values are passed as they are. Each shared part is copied once (sharing is kept),
     iteratively, calling poll every POLL_EVERY parts. */
  function to_host(v, poll) {
    const RefValue = L.host.RefValue;
    const memo = new Map(), vals = [];
    let n = 0;
    const work = [[true, v]];
    while (work.length) {
      const [enter, x] = work.pop();
      if (enter) {
        n += 1;
        if (poll !== null && poll !== undefined && n % POLL_EVERY === 0) poll();
        if (x instanceof RefValue) {
          vals.push(new RefValue(x.type, L.refs.to_host(x.ref)));
          continue;
        }
        const kids = _parts(x);
        if (kids === null) vals.push(x);
        else if (memo.has(x)) vals.push(memo.get(x));
        else {
          work.push([false, x]);
          for (let i = kids.length - 1; i >= 0; i--) work.push([true, kids[i]]);
        }
        continue;
      }
      const k = _parts(x).length;
      const parts = k ? vals.splice(vals.length - k, k) : [];
      let c;
      if (x instanceof Map) {
        c = new Map();
        let i = 0;
        for (const key of x.keys()) c.set(key, parts[i++]);
      } else if (Array.isArray(x)) c = parts;
      else if (x instanceof Tagged) c = parts.length ? new Tagged(x.tag, parts[0]) : new Tagged(x.tag);
      else if (x instanceof T.Branded) c = new T.Branded(x.type, parts[0]);
      else if (x instanceof Extension) c = new Extension(parts);
      memo.set(x, c);
      vals.push(c);
    }
    return vals[0];
  }

  function _parts(x) {
    if (x instanceof Map) return Array.from(x.values());
    if (Array.isArray(x)) return x;
    if (x instanceof Tagged) return x.value !== NOPAY ? [x.value] : [];
    if (x instanceof T.Branded) return [x.value];
    if (x instanceof Extension) return Array.from(x.node);   // its name, data, sub-plans, lists of plans
    return null;
  }

  /* Host data -> a new Lisse value, read by the declared type t (Twig decision 2, spec §41): under Option<T> null is
     none, under Known<T> {"$unknown": r} is unknown(r), under Result<T, E> {"$err": e} is err(e); the outer wrapper
     is added (some, known, ok) otherwise. Plain JSON under Any stays plain (legacy forms are read). Nothing is
     invented: JSON that could mean two things is the fault `arg` ("ambiguous"). Data that isn't Lisse data is the
     fault `contract`. The result shares nothing with the host's data and is checked by the caller. */
  function from_host(machine, j, t, where) {
    const r = new _Reader(machine, where);
    try {
      return r.read(j, t, where, 0);
    } catch (e) {
      if (e instanceof RangeError && !(e instanceof Fault))
        throw new Fault("limit", `${where}: host data nested too deeply for this host's stack`);
      throw e;
    }
  }

  const _BUSY = Object.freeze({ busy: true });

  function _is_container(j) { return is_rec(j) || Array.isArray(j) || j instanceof Tagged; }

  class _Reader {
    constructor(machine, where) {
      this.m = machine;
      this.memo = new Map();      // container -> Map(type -> {v} | Fault | _BUSY): shared types read once per datum
      this.forced = new Map();    // Lazy type -> its type
      this.anymemo = new Map();   // container -> value read under Any
    }

    force(t) {
      let ft = this.forced.get(t);
      if (ft === undefined) {
        ft = T.as_type(this.m.call(t.args[0], []));
        this.forced.set(t, ft);
      }
      return ft;
    }

    read(j, t, where, d) {
      if (d > HOST_DEPTH) throw new Fault("limit", `${where}: host data nested deeper than ${HOST_DEPTH}`);
      if (!_is_container(j)) return this._read(j, t, where, d);
      let byType = this.memo.get(j);
      if (byType === undefined) {
        byType = new Map();
        this.memo.set(j, byType);
      }
      const hit = byType.get(t);
      if (hit !== undefined) {
        if (hit === _BUSY) throw new Fault("type", `${where}: a recursive type that makes no progress`);
        if (hit instanceof Fault) throw hit;
        return hit.v;
      }
      byType.set(t, _BUSY);
      let v;
      try {
        v = this._read(j, t, where, d);
      } catch (f) {
        if (f instanceof Fault && !f.fatal) byType.set(t, f);
        throw f;
      }
      byType.set(t, { v });
      return v;
    }

    _read(j, t, where, d) {
      const c = t.ctor;
      if (c === "Lazy") return this.read(j, this.force(t), where, d + 1);
      if (is_rec(j) && any_encoded(j)) {
        throw new Fault("contract", `${where}: the host sent an encoded value ` +
          `(${rec_keys(j).filter(k => ENCODED.includes(k)).join(", ")}); reading encodings from a host isn't supported yet`);
      }
      if (c === "Any") return this.any(j, where, d);
      if (c === "Known") {
        if (_legacy(j, "$unknown")) {
          this.unambiguous(t.args[0], "Known", where);
          return new Tagged("unknown", this.any(rec_get(j, "$unknown"), where, d + 1));
        }
        if (j instanceof Tagged) return this.tagged(j, where, d);
        return new Tagged("known", this.read(j, t.args[0], where, d + 1));
      }
      if (c === "Option") {
        if (j === null) {
          this.unambiguous(t.args[0], "Option", where);
          return NONE;
        }
        if (j instanceof Tagged) return this.tagged(j, where, d);
        return new Tagged("some", this.read(j, t.args[0], where, d + 1));
      }
      if (c === "Result") {
        if (_legacy(j, "$err")) {
          this.unambiguous(t.args[0], "Result", where);
          return new Tagged("err", this.read(rec_get(j, "$err"), t.args[1], where + ".error", d + 1));
        }
        if (j instanceof Tagged) return this.tagged(j, where, d);
        return new Tagged("ok", this.read(j, t.args[0], where, d + 1));
      }
      if (c === "List" && Array.isArray(j)) return j.map((x, i) => this.read(x, t.args[0], `${where}[${i}]`, d + 1));
      if (c === "Tuple" && Array.isArray(j) && j.length === t.args.length)
        return j.map((x, i) => this.read(x, t.args[i], `${where}[${i}]`, d + 1));
      if (c === "Map" && is_rec(j)) return this.record(j, () => t.args[0], where, d);
      if (c === "Record" && is_rec(j)) {
        const fields = t.args[0];
        return this.record(j, k => (rec_has(fields, k) ? rec_get(fields, k) : T.ANY), where, d);
      }
      if (c === "Refine") return this.read(j, t.args[0], where, d + 1);
      if (c === "Nominal") {
        const v = this.read(j, t.args[1], where, d + 1);
        try {                                   // the host declared it: branded once its representation checks
          return this.m.call(T.BRAND, [t, v]);
        } catch (f) {
          if (f instanceof Fault && f.code === "contract")
            throw new Fault("contract", `${where} (the host's fault): ${f.message}`);
          throw f;
        }
      }
      if (c === "Ref" && is_rec(j) && rec_size(j) === 2 && rec_has(j, "type") && rec_has(j, "ref"))
        return _ref_from(rec_get(j, "type"), rec_get(j, "ref"), where);
      if (c === "Union") {
        const reads = [];
        for (const alt of t.args) {
          let v;
          try {
            v = this.read(j, alt, where, d + 1);
          } catch (f) {
            if (!(f instanceof Fault) || f.fatal || f.code === "limit" || f.ambiguous) throw f;
            continue;
          }
          if (this.m.call(T.CONFORMS, [v, alt]) === true && !reads.some(w => _same(v, w))) reads.push(v);
        }
        if (reads.length > 1)
          throw _ambiguous(`${where}: ambiguous: the host's data reads as more than one of ${T.type_str(t, 200)}`);
        if (reads.length) return reads[0];
      }
      return this.any(j, where, d);                     // the contract says what's wrong with it
    }

    record(j, field_type, where, d) {
      const out = new Map();
      for (const k of _sorted_keys(j)) {
        const key = _key(k, where);
        if (out.has(key))
          throw new Fault("contract", `${where}: two keys from the host are the same string once made ` +
            "well-formed (lone surrogates)");
        out.set(key, this.read(rec_get(j, k), field_type(k), `${where}.${key}`, d + 1));
      }
      return out;
    }

    /* A Tagged value from a host that speaks Lisse values: validated and copied, its payload read under Any. */
    tagged(j, where, d) {
      if (typeof j.tag !== "string" || !j.tag)
        throw new Fault("contract", `${where}: a tagged value from the host needs a non-empty Str tag`);
      if (j.value === NOPAY) return j.tag === "none" ? NONE : new Tagged(well_formed(j.tag));
      return new Tagged(well_formed(j.tag), this.any(j.value, where + ".value", d + 1));
    }

    unambiguous(inner, outer, where) {
      const hs = this.heads(inner);
      if (_CLAIMS[outer].some(x => hs.has(x)))
        throw _ambiguous(`${where}: ambiguous: untagged data can't tell ${outer}<${T.type_str(inner, 200)}>'s ` +
          "outer variant from an inner one");
    }

    /* The constructors a type may stand for, looking through unions, refinements, nominal types and Lazy. */
    heads(t) {
      const out = new Set(), work = [t], seen = new Set();
      while (work.length) {
        const x = work.pop();
        if (seen.has(x)) continue;
        seen.add(x);
        const c = x.ctor;
        if (c === "Union") for (const u of x.args) work.push(u);      // never spread (the argument limit)
        else if (c === "Refine") work.push(x.args[0]);
        else if (c === "Nominal") work.push(x.args[1]);
        else if (c === "Lazy") work.push(this.force(x));
        else out.add(c);
      }
      return out;
    }

    /* Host data under Any: plain JSON stays plain, legacy forms are read, tagged values and refs are validated and
       copied. Iterative; shared parts read once; cyclic data is the fault `contract`. */
    any(j, where, d) {
      const memo = this.anymemo, active = new Set(), vals = [];
      const work = [[true, j, where, d]];
      while (work.length) {
        const [enter, x, w, dd] = work.pop();
        if (!enter) {
          const [kind_, n, extra] = w;
          const parts = n ? vals.splice(vals.length - n, n) : [];
          let v;
          if (kind_ === "record") {
            v = new Map();
            extra.forEach((k, i) => v.set(k, parts[i]));
          } else if (kind_ === "list") v = parts;
          else v = n ? new Tagged(extra, parts[0]) : (extra === "none" ? NONE : new Tagged(extra));
          memo.set(x, v);
          active.delete(x);
          vals.push(v);
          continue;
        }
        if (dd > HOST_DEPTH) throw new Fault("limit", `${w}: host data nested deeper than ${HOST_DEPTH}`);
        if (_is_container(x)) {
          if (memo.has(x)) {
            vals.push(memo.get(x));
            continue;
          }
          if (active.has(x)) throw new Fault("contract", `${w}: the host returned cyclic data`);
          active.add(x);
          let kids, node;
          if (x instanceof Tagged) {
            if (typeof x.tag !== "string" || !x.tag)
              throw new Fault("contract", `${w}: a tagged value from the host needs a non-empty Str tag`);
            kids = x.value !== NOPAY ? [[x.value, w + ".value"]] : [];
            node = ["tag", kids.length, well_formed(x.tag)];
          } else if (Array.isArray(x)) {
            kids = x.map((y, i) => [y, `${w}[${i}]`]);
            node = ["list", kids.length, null];
          } else if (any_encoded(x)) {
            throw new Fault("contract", `${w}: the host sent an encoded value; reading encodings from a host ` +
              "isn't supported yet");
          } else if (_legacy(x, "$unknown") || _legacy(x, "$err")) {
            const k = rec_keys(x)[0];
            kids = [[rec_get(x, k), w]];
            node = ["tag", 1, k === "$unknown" ? "unknown" : "err"];
          } else {
            const ks = _sorted_keys(x);
            const keys = ks.map(k => _key(k, w));
            if (new Set(keys).size !== keys.length)
              throw new Fault("contract", `${w}: two keys from the host are the same string once made ` +
                "well-formed (lone surrogates)");
            kids = ks.map((k, i) => [rec_get(x, k), `${w}.${keys[i]}`]);
            node = ["record", kids.length, keys];
          }
          work.push([false, x, node, dd]);
          for (let i = kids.length - 1; i >= 0; i--) work.push([true, kids[i][0], kids[i][1], dd + 1]);
          continue;
        }
        vals.push(this.scalar(x, w));
      }
      return vals[0];
    }

    scalar(j, where) {
      if (j === null || j === true || j === false) return j;
      if (typeof j === "string") return well_formed(j);
      if (typeof j === "number") {
        try {
          return norm(j);
        } catch (e) {
          if (!(e instanceof Fault)) throw e;
          throw new Fault("contract", `${where}: the host returned a number Lisse can't represent (${String(j)})`);
        }
      }
      if (j instanceof L.host.RefValue) return _ref_from(j.type, j.ref, where);
      throw new Fault("contract", `${where}: the host returned a JavaScript ${js_type(j)}, not Lisse data`);
    }
  }

  function any_encoded(j) { return ENCODED.some(k => rec_has(j, k)); }

  function _ambiguous(msg) {
    const f = new Fault("arg", msg);
    f.ambiguous = true;      // told apart by this mark, never by the message (which holds host-chosen names)
    return f;
  }

  function _ref_from(type_, ref, where) {
    if (typeof type_ !== "string" || !type_)
      throw new Fault("contract", `${where}: a reference from the host is {type: non-empty Str, ref: reference data}`);
    return new L.host.RefValue(well_formed(type_), L.refs.from_host(ref, where));
  }

  function _same(a, b) {
    try {
      return equal(a, b);
    } catch (e) {
      if (e instanceof Fault) return false;
      throw e;
    }
  }

  // Python: sorted(j.items(), key=_k): string keys in code-point order, a non-string key sorts as "" (stable)
  function _sorted_keys(j) {
    return rec_keys(j).sort((a, b) => cp_compare(typeof a === "string" ? a : "", typeof b === "string" ? b : ""));
  }

  function _key(k, where) {
    if (typeof k !== "string")
      throw new Fault("contract", `${where}: a record key from the host is a string, got ${js_type(k)}`);
    return well_formed(k);
  }

  function _legacy(j, key) { return is_rec(j) && rec_size(j) === 1 && rec_has(j, key); }

  L.plans = { Command, Composite, INVOKE, _invoke_gen, b_effects, Invocation, Approval, State, Scope, as_plan, steps, SLICE, Turn, PAUSE, HOST_DEPTH, ENCODED, to_host, _parts,
    from_host, _Reader, any_encoded, _ambiguous, _ref_from, _same, _key, _legacy, H };
})();
