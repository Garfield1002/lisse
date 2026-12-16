/* The hosting API for the extension library (spec/extension.md): what `Runtime` does with providers, contexts,
 * interfaces, live handles and the standard operations. Port of lisse/hosting.py; `Runtime` (runtime.js) extends
 * `Hosting`.
 *
 *   const rt = new Runtime();
 *   rt.register(files);                                    // administrative
 *   const ctx = rt.create_context("agent", policy, approve);
 *   const m = rt.evaluate(ast);                            // evaluation: never executes anything
 *   rt.execute(m, ctx);                                    // or: await rt.execute_async(m, ctx)
 *
 * Asynchrony: Python's asyncio tasks are Promise-driven tasks here. A task is cancelled where it waits (the wait is
 * abandoned at once, and what it waited on is told with its `cancel()` method when it has one: a sleep's timer, a
 * cell's waiter); JavaScript can't stop a provider's promise, so its result is ignored (docs/PORTABILITY.md).
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NONE, NOPAY, Extension, Partial, Native, describe, quote, well_formed, cp_compare, numstr,
    FATAL, is_int } = L.values;
  const T = L.types;
  const S = L.stdlib;
  const { Command, Approval, State, as_plan, steps, Turn, PAUSE, from_host, to_host, _Reader, H } = L.plans;
  const { is_rec, rec_keys, rec_get, is_thenable } = H;
  const { Env, Call, TailCall } = L.machine;       // read at load time: init.js replaces L.machine by its machine()
  const X = L.extension;
  const { composite_decl } = X;
  const { Context, Provider, EffectContext, Execution, Registry, Operation, Auth, Cell, Watch, Reader, Writer, END,
    Bytes, Handle, TaskPromise, StreamHandle, evaluate_policy, intersect, is_raw } = X;

  const STD_NAMESPACES = ["extension", "auth", "bytes", "resource", "interfaces", "async", "watch", "stream", "handle", "ux"];
  const HANDLE_TYPE = "std:Handle";       // references to exported live handles (spec/composition.md §2)
  const CHAIN_MAX = 64;                   // locations above a resource a host follows (spec/composition.md §1.3)
  const NAME_DEPTH = 256;                 // how deep the provider boundary looks for references to rename

  // ------------------------------------------------------------------------------------ resource type names

  /* The names of the registered resource types (spec/extension.md §5.1). A provider declares a short name
     ("Session"); its qualified name is its namespace, a colon and that name ("git:Session", the form interface ids
     have, which `Ref<git:Session>` reads). A type's canonical name, the one canonical references, policies and
     results carry, is its short name while only one registered provider declares that short name, and its
     qualified name otherwise. A spelling is resolved to a canonical name: the qualified name always, the short name
     when it is unique, and, for a provider's own declarations and the data it gives, its own short names first. An
     ambiguous short name is the fault `ambiguous`, naming the qualified alternatives. */
  class TypeNames {
    constructor(providers = []) {
      this.names = new Map([[HANDLE_TYPE, HANDLE_TYPE]]);       // spelling -> canonical name
      this.qualified = new Map([[HANDLE_TYPE, HANDLE_TYPE]]);   // canonical name -> qualified name
      this.owner = new Map();                                   // canonical name -> [provider id, short name]
      this.local = new Map();                                   // provider id -> Map(short name -> canonical name)
      this.ambiguous = new Map();                               // short name -> [qualified names]
      const by_short = new Map();
      for (const p of Array.from(providers).sort((a, b) => cp_compare(a.id, b.id))) {
        this.local.set(p.id, new Map());
        for (const s of p.resource_types.keys()) {
          if (!by_short.has(s)) by_short.set(s, []);
          by_short.get(s).push(p);
        }
      }
      for (const [s, ps] of by_short) {
        for (const p of ps) {
          const q = `${p.namespace}:${s}`;
          const n = ps.length === 1 ? s : q;
          this.names.set(q, n);
          this.names.set(n, n);
          this.qualified.set(n, q);
          this.owner.set(n, [p.id, s]);
          this.local.get(p.id).set(s, n);
        }
        if (ps.length > 1) this.ambiguous.set(s, ps.map(p => `${p.namespace}:${s}`).sort(cp_compare));
      }
    }

    /* The canonical name `name` spells (provider: whose short names come first), null for a name that isn't a
       registered resource type, or the fault `ambiguous`. */
    resolve(name, provider = null) {
      if (provider !== null) {
        const own = this.local.get(provider);
        if (own !== undefined && own.has(name)) return own.get(name);
      }
      const n = this.names.get(name);
      if (n === undefined && this.ambiguous.has(name))
        throw new Fault("ambiguous", `the resource type ${quote(name)} is ambiguous: several providers declare it ` +
          `(name one of ${this.ambiguous.get(name).join(", ")})`);
      return n === undefined ? null : n;
    }

    /* Every name that resolves to canonical name n (outside a provider's own declarations). */
    spellings(n) {
      const q = this.qualified.get(n);
      return q === undefined || q === n ? [n] : [n, q];
    }

    /* The short name of canonical name n when it is ambiguous (n is then qualified), else null. */
    short_of(n) {
      const o = this.owner.get(n);
      return o !== undefined && this.ambiguous.has(o[1]) ? o[1] : null;
    }

    /* TypeNames as one provider reads its declarations (its own short names first). */
    view(provider) {
      return { resolve: name => this.resolve(name, provider), spellings: n => this.spellings(n),
        short_of: n => this.short_of(n), ambiguous: this.ambiguous };
    }

    // the provider boundary: a provider names its own types by their short names, in and out
    /* Host data for `provider`: its own references named by their short names (the others canonical). */
    to_local(provider, x) {
      if (!this.ambiguous.size) return x;
      return this._map(x, 0, t => {
        const o = this.owner.get(t);
        return o !== undefined && o[0] === provider ? o[1] : t;
      });
    }

    /* Host data from `provider`: its own short names read as its own types' canonical names. */
    from_local(provider, x) {
      if (!this.ambiguous.size) return x;
      const own = this.local.get(provider);
      return this._map(x, 0, t => (own !== undefined && own.has(t) ? own.get(t) : t));
    }

    _map(x, depth, f) {
      if (depth > NAME_DEPTH || x === null || typeof x !== "object") return x;
      const RefValue = L.host.RefValue;
      if (Array.isArray(x)) return x.map(y => this._map(y, depth + 1, f));
      if (x instanceof RefValue) return new RefValue(f(x.type), this._map(x.ref, depth + 1, f));
      if (x instanceof Tagged) return x.value !== NOPAY ? new Tagged(x.tag, this._map(x.value, depth + 1, f)) : x;
      if (x instanceof Map) {
        const out = new Map();
        for (const [k, v] of x) out.set(k, this._map(v, depth + 1, f));
        return out;
      }
      if (H.is_plain(x)) {
        const out = {};
        for (const k of Object.keys(x))         // defined, never assigned: a "__proto__" key stays a key
          Object.defineProperty(out, k, { value: this._map(x[k], depth + 1, f), enumerable: true, writable: true,
            configurable: true });
        return out;
      }
      return x;
    }
  }

  /* A state's provenance as Lisse data: [{operation, principal, provider}], outermost first. */
  function _provenance(state) {
    return (state !== null && state !== undefined ? Array.from(state.frames) : []).map(f =>
      new Map([["operation", f.operation], ["principal", f.principal], ["provider", f.provider]]));
  }

  // ------------------------------------------------------------------------------------------- tasks (asyncio)

  /* A task's cancellation, thrown where it waits (Python's asyncio.CancelledError). Never a Fault: nothing in Lisse
     catches it. */
  class Cancelled extends Error {
    constructor() {
      super("cancelled");
      this.name = "Cancelled";
    }
  }

  /* A running computation of `async.spawn` (Python's asyncio.Task): `done` settles when it has finished. */
  class Task {
    constructor() {
      this.cancelled = false;
      this.finished = false;
      this._on_cancel = null;
      this._on_finish = [];
      this.done = null;
    }

    /* f() once the task has finished (at once if it has). */
    on_finish(f) {
      if (this.finished) f();
      else this._on_finish.push(f);
    }

    _finish() {
      this.finished = true;
      const fs = this._on_finish;
      this._on_finish = [];
      for (const f of fs) f();
    }

    cancel() {
      if (this.finished || this.cancelled) return;
      this.cancelled = true;
      const f = this._on_cancel;
      this._on_cancel = null;
      if (f !== null) f();
    }
  }

  /* Leave a pending result: tell it (cancel()) when it can stop, and never leave its rejection unhandled. */
  function _abandon(r) {
    if (r === null || r === undefined) return;
    if (typeof r.cancel === "function") {
      try {
        r.cancel();
      } catch (e) { /* abandoned */ }
    }
    if (typeof r.close === "function" && !(r instanceof Promise)) {
      try {
        r.close();
      } catch (e) { /* abandoned */ }
    } else if (is_thenable(r)) r.then(undefined, () => {});
  }

  /* A promise a synchronous caller refuses (it can't wait): never leave its rejection unhandled. */
  function _refuse(r) {
    if (is_thenable(r)) {
      try {
        r.then(undefined, () => {});
      } catch (e) { /* refused anyway */ }
    }
  }

  /* A promise settled on a later macrotask: awaiting it lets timers, I/O and rendering run, not only microtasks
     (setImmediate in Node; a MessageChannel message in a browser, which setTimeout's 4 ms clamp doesn't slow). */
  const macrotask = typeof setImmediate === "function" ? () => new Promise(resolve => setImmediate(resolve))
    : typeof MessageChannel === "function" ? () => new Promise(resolve => {
      const ch = new MessageChannel();
      ch.port1.onmessage = () => { ch.port1.close(); resolve(); };
      ch.port2.postMessage(null);
    })
      : () => new Promise(resolve => setTimeout(resolve, 0));

  /* await r inside task (or anywhere, task null): a cancellation of the task abandons the wait at once. */
  function _wait(task, r) {
    if (task === null) return r;
    if (task.cancelled) {
      _abandon(r);
      return Promise.reject(new Cancelled());
    }
    return new Promise((resolve, reject) => {
      task._on_cancel = () => {
        _abandon(r);
        reject(new Cancelled());
      };
      Promise.resolve(r).then(v => {
        task._on_cancel = null;
        resolve(v);
      }, e => {
        task._on_cancel = null;
        reject(e);
      });
    });
  }

  const MAX_TIMER = 2147483647;

  /* A promise resolved (to null) after `seconds`; cancel() clears its timer (it never settles then). */
  function sleep(seconds) {
    let timer = null;
    const p = new Promise(resolve => {
      let left = seconds * 1000;
      const arm = () => {
        const ms = Math.min(left, MAX_TIMER);
        left -= ms;
        timer = setTimeout(() => (left > 0 ? arm() : resolve(null)), ms);
      };
      arm();
    });
    p.cancel = () => {
      if (timer !== null) clearTimeout(timer);
    };
    return p;
  }

  const _tick = typeof setImmediate === "function" ? setImmediate : (f => setTimeout(f, 0));
  function yield_loop() { return new Promise(resolve => _tick(resolve)); }      // Python's asyncio.sleep(0)

  // with a cancel(): the cancellation of whoever waits on p runs it
  function cancellable(p, cancel) {
    p.cancel = cancel;
    return p;
  }

  // --------------------------------------------------------------------------------------- standard operations

  /* An operation the runtime performs itself (trusted): handler(runtime, execution, state, args) -> a Lisse value
     or a Promise giving one. Visible to Lisse only through the standard modules' `native` records. */
  class StdOp {
    constructor(command, handler) {
      this.command = command;
      this.handler = handler;
    }
  }

  const STD_OPS = new Map();
  const _STD_DECL = [];

  function _std(name, fn) { _STD_DECL.push([name, fn]); }

  /* Build the standard operations' commands (once). Their input types come from js/lisse/std.js, generated from
     lisse/hosting.py's declarations (tools/js_std.py): the same operations in both, or this fails. */
  /* The namespaces of the runtime's own operations (std.frame, std.get, ...): invocations are routed to them by
     name before any provider's, so no provider may use one. */
  function _std_op_namespaces() {
    return new Set([..._std_ops().keys()].map(name => name.split(".")[0]));
  }

  function _std_ops() {
    if (!STD_OPS.size) {
      const types = L.STD_AST.types;
      const want = Object.keys(types).sort(cp_compare).join(" ");
      const have = _STD_DECL.map(d => d[0]).sort(cp_compare).join(" ");
      if (want !== have) throw new Error(`Lisse: the standard operations differ from Python's (${have} / ${want})`);
      for (const [name, fn] of _STD_DECL)
        STD_OPS.set(name, new StdOp(new Command(name, L.host.read_type(types[name], name), T.ANY), fn));
    }
    return STD_OPS;
  }

  class _State extends Handle {
    constructor(value) {
      super();
      this.value = value;
      this.closed = false;
    }
  }
  _State.prototype.DESCRIBE = "State";

  function _handle(v, cls, what) {
    if (!(v instanceof cls)) throw new Fault("type", `${what}: expected a ${cls.prototype.DESCRIBE}, got ${describe(v)}`);
    return v;
  }

  _std("std.state", (rt, ex, st, a) => ex.own(new _State(a.get("initial"))));

  _std("std.get", (rt, ex, st, a) => _live_state(a.get("state"), "get").value);

  function _live_state(v, what) {
    const h = _handle(v, _State, what);
    if (h.closed) throw new Fault("closed", `${what}: the state ended with its execution`);
    return h;
  }

  _std("std.put", (rt, ex, st, a) => {
    _live_state(a.get("state"), "put").value = a.get("value");
    return null;
  });

  _std("interfaces.resolve", (rt, ex, st, a) => {
    const RefValue = L.host.RefValue;
    const iface = _iface_id(a.get("interface"));
    const ref = a.get("ref");
    if (!(ref instanceof RefValue)) throw new Fault("type", `interfaces.resolve: expected a Ref, got ${describe(ref)}`);
    const found = rt.registry.find(iface, rt._tname(ref.type));
    if (found === null) throw new Fault("no_implementation", `nothing implements ${iface} for ${ref.type}`);
    const ops = found[1];
    const out = new Map();
    for (const k of Array.from(ops.keys()).sort(cp_compare)) {
      const op = rt.ops.get(ops.get(k));
      // a composite operation: given the reference as `of`, like a native one (spec/extension.md §4.2)
      if (op.command === null) out.set(k, new Partial(op.handler, new Map([["of", ref]])));
      else if (op.targets.length) out.set(k, new Partial(op.command, new Map([[op.targets[0], ref]])));
      else out.set(k, op.command);
    }
    return out;
  });

  /* The message of a refused invocation. For an operation with targets, deny, ask and a reference its provider
     refuses all read alike: else a context the policy refuses could tell which references are valid. */
  function refusal(op, d) {
    if (op.targets.length) return `${op.name} is denied by the policy, or needs approved elevation (sudo)`;
    return d === "deny" ? `${op.name} is denied by the policy` : `${op.name} needs approved elevation (sudo)`;
  }

  _std("interfaces.discover", (rt, ex, st, a) => {
    const iface = _iface_id(a.get("interface"));
    const args = a.get("args");
    if (!(args instanceof Map)) throw new Fault("type", `interfaces.discover: the arguments are a record, got ${describe(args)}`);
    const out = [];
    for (const [rtype, provider, ops] of rt.registry.all_of(iface)) {
      let ok = true, applicable = 0;      // judged: the operations these arguments fit; the others are left to their calls
      const names = Array.from(ops.keys()).sort(cp_compare);
      for (const k of names) {
        const op = rt.ops.get(ops.get(k));
        if (op.command === null) {
          // a composite applies when args meet its declared input (any args without one); it isn't decided as a
          // whole (each invocation it makes is), except by the restrictions around it when it has a grant
          if (op.handler.input !== null) {
            try {
              rt.machine.call(T.CHECK, [args, op.handler.input, `${op.name}: input`]);
            } catch (f) {
              if (!(f instanceof Fault) || f.fatal) throw f;
              continue;
            }
          }
          applicable += 1;
          if (rt.grants.has(JSON.stringify([op.provider, op.local])) &&
              rt._decide(ex, st, op, new Map(), [], null, false, [], false, true) !== "allow") {
            ok = false;
            break;
          }
          continue;
        }
        let full, resources;
        try {
          full = rt.machine.call(T.CHECK, [args, op.command.input, `${op.name}: input`]);
        } catch (f) {
          if (!(f instanceof Fault) || f.fatal) throw f;
          continue;                                 // not applicable to these arguments
        }
        applicable += 1;
        try {
          [full, resources] = rt._targets(op, full, rt._authority(ex, st));
        } catch (f) {                               // applicable, and its target refused: as refused as by the
          if (!(f instanceof Fault) || f.fatal) throw f;     // policy (no oracle on which references are valid)
          ok = false;
          break;
        }
        if (rt._decide(ex, st, op, full, resources) !== "allow") {
          ok = false;
          break;
        }
      }
      if (ok && applicable) {
        const d = new Map();
        for (const k of names) {
          const op = rt.ops.get(ops.get(k));
          d.set(k, op.command !== null ? op.command : op.handler);
        }
        out.push(d);
      }
    }
    return out;
  });

  /* What the policy would decide now for an action, without running it (spec/ux.md §3): a domain decision, as
     discover's, audited as hypothetical. Without `plan`: the effect's operation with its bound arguments. With
     `plan` (the Extension the action would run, its inputs given): every invocation `effects(plan)` knows of.
     #unknown when it can't be judged before running. */
  _std("ux.availability", (rt, ex, st, a) => {
    const unknown = new Tagged("unknown");
    const calls = [];
    let dynamic = false;
    if (a.has("plan")) {
      const plan = a.get("plan");
      if (!(plan instanceof Extension)) return unknown;
      let effs;
      try {
        effs = to_host(rt.machine.call(S.LIB.get("effects"), [plan]), rt.poll);
      } catch (e) {
        if (!(e instanceof Fault) || e.fatal) throw e;
        return unknown;
      }
      for (const k of rec_get(effs, "known") || []) {
        const op = rt.ops.get(rec_get(k, "cmd"));
        if (op === undefined || op.command === null) return unknown;    // standard or composite: known once it runs
        const args = rec_get(k, "args");
        calls.push([op, args instanceof Map ? new Map(args) : new Map(), false]);
      }
      dynamic = rec_get(effs, "dynamic") === true;
    } else {
      const f = a.get("effect");
      const base = f instanceof Partial ? f.fn : f;
      const bound = f instanceof Partial ? f.bound : new Map();
      if (!(base instanceof Command)) return unknown;   // a Lisse function: what it invokes is known once it runs
      const op = rt.ops.get(base.name);
      if (op === undefined || op.command === null || op.targets.some(t => !bound.has(t))) return unknown;
      calls.push([op, new Map(bound), base.params_of().some(([name, required]) => required && !bound.has(name))]);
    }
    const out = [];
    for (const [op, args, pending] of calls) {
      let full, resources;
      try {
        [full, resources] = rt._targets(op, args, rt._authority(ex, st));
      } catch (e) {                     // a reference its provider refuses reads as refused (no validity oracle)
        if (!(e instanceof Fault) || e.fatal) throw e;
        out.push("denied");
        continue;
      }
      const d = rt._decide(ex, st, op, full, resources, null, false, [], true, false, pending);
      // a policy reading an input not given yet fails: that failure says nothing (#unknown); a policy that answered
      // deny on what is known did refuse
      out.push(d === "allow" ? "allowed" : d === "ask" ? "ask" : d === "failed" ? "unknown" : "denied");
    }
    for (const d of ["denied", "unknown", "ask"]) if (out.includes(d)) return new Tagged(d);
    return dynamic ? unknown : new Tagged("allowed");
  });

  /* The ux module's pure natives (its `native` record, not public). */
  function _ux_natives() {
    const kind_of = v => {
      if (v instanceof Extension) return "extension";
      if (v instanceof Watch || (v instanceof Tagged && (v.tag === "watch_map" || v.tag === "watch_zip"))) return "watch";
      const base = v instanceof Partial ? v.fn : v;
      if (base instanceof Command) return "operation";
      if (L.values.is_function(v) || v instanceof T.Contracted) return "function";
      return "value";
    };
    const call = (f, args) => {
      if (!Array.isArray(args)) throw new Fault("type", `ux: expected a list of arguments, got ${describe(args)}`);
      return new TailCall(f, Array.from(args));
    };
    const record = entries => {
      if (!Array.isArray(entries)) throw new Fault("type", `ux: expected a list of pairs, got ${describe(entries)}`);
      const out = new Map();
      for (const e of entries) {
        if (!Array.isArray(e) || e.length !== 2 || typeof e[0] !== "string")
          throw new Fault("type", `ux: expected [key, value] pairs, got ${describe(e)}`);
        out.set(e[0], e[1]);
      }
      return out;
    };
    const n = (name, params, fn) => new Native(name, params.split(" ").map(p => [p, true]), fn, false);
    return new Map([["kind_of", n("ux.kind_of", "v", kind_of)], ["call", n("ux.call", "f args", call)],
      ["record", n("ux.record", "entries", record)]]);
  }

  function _iface_id(i) {
    if (typeof i === "string" && i) return i;
    if (i instanceof Map && typeof i.get("id") === "string" && i.get("id")) return i.get("id");
    throw new Fault("type", `an interface is its id or a record {id, shape}, got ${describe(i)}`);
  }

  // streams -----------------------------------------------------------------------------------------------------

  function _live_stream(v, what, direction = null) {
    const h = _handle(v, StreamHandle, what);
    if (h.closed) throw new Fault("closed", `${what}: the stream is closed`);
    if (direction !== null && h.direction !== direction)
      throw new Fault("type", `${what}: this stream is a ${h.direction}, not a ${direction}`);
    return h;
  }

  /* A live handle is used: decide again, under its context's current policy, the restrictions and scopes it was
     obtained under and those around this use (revocation, ended elevation and a later restrict all stop it). */
  function _reauthorize(rt, h, what, st = null) {
    if (h.closed) throw new Fault("closed", `${what}: the handle ended with its execution`);
    if (h.auth === null) return;
    const au = h.auth;
    // the use is decided as the opening was: its authority, provenance and mode kept (spec/composition.md §4)
    const s0 = au.state;
    const state = st === null ? s0 : new State(s0.restrictions.concat(st.restrictions), s0.scopes.concat(st.scopes),
      s0.authority, s0.frames, s0.mode);
    const d = rt._decide(au.context, state, au.op, au.args[0], au.args[1]);
    if (d !== "allow")
      throw new Fault("denied", `${what}: no longer allowed (${d === "ask" ? "elevation ended or needed" : "denied"})`);
  }

  function _live_part(v) { return is_raw(v) || v instanceof Bytes || v instanceof Handle; }

  /* A stream item from a provider: Bytes (or a Uint8Array) and handles as they are, inside records and tags too (a
     retained stream's {offset, data}); other data read like any host data. */
  function _item_in(rt, x) {
    if (is_raw(x)) return new Bytes(x);
    if (x instanceof Bytes || x instanceof Handle) return x;
    if (is_rec(x) && rec_keys(x).some(k => _live_part(rec_get(x, k)))) {
      const out = new Map();
      for (const k of rec_keys(x).sort(cp_compare)) out.set(k, _item_in(rt, rec_get(x, k)));
      return out;
    }
    return from_host(rt.machine, x, T.ANY, "stream item");
  }

  /* The provider whose operation gave live handle h (null: the host's own). */
  function _provider_of(h) {
    return h.auth !== null && h.auth !== undefined ? h.auth.op.provider : null;
  }

  /* An item for a provider's writer: a host copy (to_host) with Bytes as Uint8Arrays, at any depth (iterative). */
  function _item_out(x) {
    if (x instanceof Bytes) return x.data;
    const out = to_host(x);
    const work = [out];
    while (work.length) {
      const y = work.pop();
      const nest = v => v instanceof Map || Array.isArray(v) || v instanceof Tagged;
      if (y instanceof Map) {
        for (const [k, v] of y) {
          if (v instanceof Bytes) y.set(k, v.data);
          else if (nest(v)) work.push(v);
        }
      } else if (Array.isArray(y)) {
        for (let i = 0; i < y.length; i++) {
          const v = y[i];
          if (v instanceof Bytes) y[i] = v.data;
          else if (nest(v)) work.push(v);
        }
      } else if (y instanceof Tagged && y.value !== NOPAY) {
        if (y.value instanceof Bytes) y.value = y.value.data;
        else if (nest(y.value)) work.push(y.value);
      }
    }
    return out;
  }

  function _exname(ex) { return ex instanceof Error ? ex.name : H.js_type(ex); }
  function _exmsg(ex) { return ex instanceof Error ? ex.message : String(ex); }

  /* Call a provider's stream method (a thunk): its faults read as host faults, its exceptions as `failed`. */
  function _provider_call(what, f) {
    try {
      return f();
    } catch (e) {
      if (e instanceof Fault) throw L.runtime.host_fault(e);
      throw new Fault("failed", `${what} failed: ${_exname(e)}: ${_exmsg(e)}`);
    }
  }

  async function _provider_await(what, r) {
    try {
      return await r;
    } catch (e) {
      if (e instanceof Fault) throw L.runtime.host_fault(e);
      throw new Fault("failed", `${what} failed: ${_exname(e)}: ${_exmsg(e)}`);
    }
  }

  /* then(result) now, or a Promise doing it after awaiting r (an asynchronous provider). Under a synchronous
     execution a promise is refused (abandoned, never awaited). */
  function _maybe_await(ex, what, r, then) {
    if (is_thenable(r)) {
      if (!ex.is_async) {
        _abandon(r);
        throw new Fault("unsupported", `${what} would wait: it needs an asynchronous execution (execute_async)`);
      }
      return cancellable((async () => then(await _provider_await(what, r)))(), () => _abandon(r));
    }
    return then(r);
  }

  _std("stream.read", (rt, ex, st, a) => {
    const h = _live_stream(a.get("stream"), "read", "reader");
    _reauthorize(rt, h, "read", st);
    const done = x => {
      _reauthorize(rt, h, "read", st);         // again after any wait: nothing is delivered after revocation
      return x === END ? NONE : new Tagged("some", _item_in(rt, rt.names.from_local(_provider_of(h), x)));
    };
    return _maybe_await(ex, "read", _provider_call("read", () => h.end.read()), done);
  });

  _std("stream.write", (rt, ex, st, a) => {
    const h = _live_stream(a.get("stream"), "write", "writer");
    _reauthorize(rt, h, "write", st);
    const item = rt.names.to_local(_provider_of(h), _item_out(a.get("item")));
    return _maybe_await(ex, "write", _provider_call("write", () => h.end.write(item)), () => null);
  });

  _std("stream.close", (rt, ex, st, a) => {
    const h = _handle(a.get("stream"), StreamHandle, "close");
    if (h.closed) return null;
    h.closed = true;
    return _maybe_await(ex, "close", _provider_call("close", () => h.end.close()), () => null);
  });

  /* Native copy between two host streams: items go from reader to writer without becoming Lisse values (Bytes as
     Uint8Arrays). Every item is authorized after it is read and before it is written (revocation stops the copy).
     Closes both ends; gives the item count. A provider that waits needs an asynchronous execution. */
  _std("stream.pipe", (rt, ex, st, a) => {
    const src = _live_stream(a.get("source"), "copy", "reader");
    const dst = _live_stream(a.get("sink"), "copy", "writer");

    const check = () => {
      _reauthorize(rt, src, "copy", st);
      _reauthorize(rt, dst, "copy", st);
    };

    // close both ends, each whatever the other does; the first failure is thrown after both are closed
    const close_both = () => {
      src.closed = dst.closed = true;
      const out = [];
      let err = null;
      for (const end of [src.end, dst.end]) {
        try {
          out.push(_provider_call("close", () => end.close()));
        } catch (f) {
          if (!(f instanceof Fault)) throw f;
          err = err || f;
        }
      }
      if (err !== null) {
        for (const r of out) if (is_thenable(r)) _abandon(r);
        throw err;
      }
      return out;
    };

    const would_wait = r => {
      _abandon(r);
      return new Fault("unsupported", "copy would wait: it needs an asynchronous execution (execute_async)");
    };

    /* An item from the source's provider for the destination's: each names its own types by short names. */
    const moved = x => (rt.names.ambiguous.size
      ? rt.names.to_local(_provider_of(dst), rt.names.from_local(_provider_of(src), _item_out(x))) : _item_out(x));

    const step_sync = () => {
      let n = 0;
      while (true) {
        check();
        if (rt.poll !== null && rt.poll !== undefined) rt.poll();
        const x = _provider_call("copy", () => src.end.read());
        if (is_thenable(x)) throw would_wait(x);
        if (x === END) break;
        check();
        const item = moved(x);
        const w = _provider_call("copy", () => dst.end.write(item));
        if (is_thenable(w)) throw would_wait(w);
        n += 1;
      }
      for (const r of close_both()) if (is_thenable(r)) _abandon(r);
      return n;
    };

    let pending = null, stopped = false;
    const awake = () => {             // after every wait: a cancelled copy stops (nothing more is read or written)
      if (stopped) throw new Cancelled();
    };
    const step_async = async () => {
      let n = 0;
      while (true) {
        check();
        if (rt.poll !== null && rt.poll !== undefined) rt.poll();
        let x = _provider_call("copy", () => src.end.read());
        if (is_thenable(x)) {
          pending = x;
          x = await _provider_await("copy", x);
          pending = null;
          awake();
        }
        if (x === END) break;
        check();
        const item = moved(x);
        const w = _provider_call("copy", () => dst.end.write(item));
        if (is_thenable(w)) {
          pending = w;
          await _provider_await("copy", w);
          pending = null;
          awake();
        }
        n += 1;
        await yield_loop();                     // let other tasks run between items
        awake();
      }
      // both closes run at once: wait for both, so a failure of either is caught (never left unhandled), and give
      // the first in order, as Python does
      const settled = await Promise.allSettled(close_both().map(r => (is_thenable(r) ? _provider_await("close", r) : r)));
      const bad = settled.find(x => x.status === "rejected");
      if (bad !== undefined) throw bad.reason;
      return n;
    };
    if (!ex.is_async) return step_sync();
    return cancellable(step_async(), () => {
      stopped = true;
      _abandon(pending);
    });
  });

  // watches -----------------------------------------------------------------------------------------------------

  function _state_of(rt, w, what, st) {
    _reauthorize(rt, w, what, st);
    const value = rt.names.from_local(_provider_of(w), w.cell.value);
    return new Map([["revision", w.cell.revision], ["value", from_host(rt.machine, value, T.ANY, what)]]);
  }

  _std("watch.snapshot", (rt, ex, st, a) =>
    _state_of(rt, _handle(a.get("watch"), Watch, "watch.snapshot"), "watch.snapshot", st));

  _std("watch.next", (rt, ex, st, a) => {
    const w = _handle(a.get("watch"), Watch, "watch.next");
    _reauthorize(rt, w, "watch.next", st);
    const after = a.get("after");
    if (w.cell.revision > after) return _state_of(rt, w, "watch.next", st);
    if (!ex.is_async) throw new Fault("unsupported", "watch.next would wait: it needs an asynchronous execution (execute_async)");
    const changed = w.cell.changed(after);
    return cancellable((async () => {
      await changed;
      return _state_of(rt, w, "watch.next", st);     // decided again at delivery: revocation stops buffered changes
    })(), () => changed.cancel());
  });

  /* Run two Extensions concurrently; the first to finish wins, the other is cancelled. */
  _std("watch.first_change", (rt, ex, st, a) => {
    _need_async(ex, "watch.next on a zip");
    a = new Map([["a", as_plan(a.get("a"))], ["b", as_plan(a.get("b"))]]);
    for (const k of ["a", "b"])
      if (!(a.get(k) instanceof Extension))
        throw new Fault("type", `watch.first_change: ${k} is an Extension, got ${describe(a.get(k))}`);
    const pa = rt._spawn(ex, a.get("a"), st), pb = rt._spawn(ex, a.get("b"), st);
    const stop = () => {
      pa.task.cancel();
      pb.task.cancel();
    };
    return cancellable((async () => {
      try {
        await Promise.race([pa.task.done, pb.task.done]);
      } finally {
        stop();
      }
      return null;
    })(), stop);
  });

  // async -------------------------------------------------------------------------------------------------------

  function _need_async(ex, what) {
    if (!ex.is_async) throw new Fault("unsupported", `${what} needs an asynchronous execution (execute_async)`);
  }

  _std("async.spawn", (rt, ex, st, a) => {
    _need_async(ex, "async.spawn");
    const m = as_plan(a.get("computation"));
    if (!(m instanceof Extension)) throw new Fault("type", `async.spawn: expected an Extension, got ${describe(m)}`);
    const p = rt._spawn(ex, m, st);
    return new Map([["cancel", new Partial(STD_OPS.get("async.cancel").command, new Map([["promise", p]]))],
      ["promise", p]]);
  });

  _std("async.await", (rt, ex, st, a) => {
    const p = _handle(a.get("promise"), TaskPromise, "async.await");
    _need_async(ex, "async.await");
    return (async () => {
      if (p.outcome === null) await p.task.done;
      return _outcome(p);
    })();
  });

  function _outcome(p) {
    const o = p.outcome;
    if (o === null || o[0] === "cancelled") throw new Fault("task_cancelled", "the task was cancelled");
    if (o[0] === "err") throw o[1];
    return o[1];
  }

  _std("async.poll", (rt, ex, st, a) => {
    const p = _handle(a.get("promise"), TaskPromise, "async.poll");
    const o = p.outcome;
    if (o === null) return new Tagged("pending");
    if (o[0] === "ok") return new Tagged("ok", o[1]);
    if (o[0] === "err") return new Tagged("err", o[1].as_record());
    return new Tagged("cancelled");
  });

  _std("async.cancel", (rt, ex, st, a) => {
    const p = _handle(a.get("promise"), TaskPromise, "async.cancel");
    if (p.outcome === null) {
      p.settle(["cancelled"]);
      if (p.task !== null) p.task.cancel();
    }
    return null;
  });

  _std("async.await_any", (rt, ex, st, a) => {
    const ps = a.get("promises").map(p => _handle(p, TaskPromise, "async.race"));
    if (!ps.length) throw new Fault("arg", "async.race: no computations");
    _need_async(ex, "async.race");
    return cancellable((async () => {
      if (!ps.some(p => p.outcome !== null)) await _first_finish(ps);
      return ps.findIndex(p => p.outcome !== null);
    })(), () => _cancel_all(ps));
  });

  /* A promise resolved when the first of ps's tasks finishes (one listener per task: linear). */
  function _first_finish(ps) {
    return new Promise(resolve => {
      for (const p of ps) p.task.on_finish(resolve);
    });
  }

  function _cancel_all(ps) {
    for (const p of ps) {
      if (p.outcome === null) {
        p.settle(["cancelled"]);
        if (p.task !== null) p.task.cancel();
      }
    }
  }

  /* Every promise's value, in order; the first failure (in time) cancels the others and is the result. */
  _std("async.join", (rt, ex, st, a) => {
    const ps = a.get("promises").map(p => _handle(p, TaskPromise, "async.all"));
    _need_async(ex, "async.all");
    const failed = () => ps.find(p => p.outcome !== null && p.outcome[0] !== "ok");
    return cancellable((async () => {        // cancelled itself (a timeout, a race): its tasks end with it
      const pending = ps.filter(p => p.outcome === null);
      if (pending.length && failed() === undefined) {
        // wake once all have finished, or at the first that didn't succeed (one listener per task: linear)
        await new Promise(resolve => {
          let left = pending.length;
          for (const p of pending) {
            p.task.on_finish(() => {
              left -= 1;
              if (left === 0 || p.outcome === null || p.outcome[0] !== "ok") resolve();
            });
          }
        });
      }
      const f = failed();
      if (f !== undefined) {
        _cancel_all(ps);
        return _outcome(f);
      }
      return ps.map(_outcome);
    })(), () => _cancel_all(ps));
  });

  _std("async.sleep", (rt, ex, st, a) => {
    _need_async(ex, "async.sleep");
    if (a.get("seconds") < 0) throw new Fault("arg", "async.sleep: seconds can't be negative");
    return sleep(a.get("seconds"));
  });

  _std("async.fail", (rt, ex, st, a) => {
    const e = a.get("error");
    if (e instanceof Map && typeof e.get("code") === "string" && e.get("code") && !FATAL.has(e.get("code")))
      throw new Fault(e.get("code"), typeof e.get("message") === "string" ? e.get("message") : "");
    throw new Fault("failed", "a task failed");
  });

  _std("async.timeout", (rt, ex, st, a) => {
    throw new Fault("timeout", `the computation took more than ${numstr(a.get("seconds"))} s`);
  });

  /* The current time (spec/text.md §7): seconds since 1970-01-01T00:00Z, from the runtime's clock. Judged like a
     provider's operation: action time.read, read-only, by the context's policy and the restrictions around it; on a
     plain Host's runtime, by the restrictions then its authorize. */
  _std("time.now", (rt, ex, st, a) => {
    const { host_fault } = L.runtime;
    const op = new Operation("time.now", "", "time.read", [], false, null, STD_OPS.get("time.now").command, "", "",
      null, true);
    rt._check(ex, st, op, new Map(), []);
    if (!rt._own_host) {
      try {
        rt.host.check(new L.host.HostCall("time.now", to_host(new Map(), rt.poll), ex.context));
      } catch (f) {
        if (f instanceof Fault) throw host_fault(f);
        throw f;
      }
    }
    let t;
    try {
      t = rt.clock();
    } catch (e) {
      if (e instanceof Fault) throw host_fault(e);
      throw new Fault("failed", `time.now failed: ${e instanceof Error ? e.name : typeof e}: ${e instanceof Error ? e.message : String(e)}`);
    }
    const MAX_TIME = L.textlib.MAX_TIME;
    if (typeof t !== "number" || !Number.isFinite(t) || Math.abs(t) > MAX_TIME)
      throw new Fault("failed", `time.now: the clock gave ${String(t).slice(0, 100)}, not seconds since 1970 (at most ±${MAX_TIME})`);
    return t === 0 ? 0 : t;
  });

  // ------------------------------------------------------------------------------------------------ pure natives

  function _bytes(b, what) {
    if (!(b instanceof Bytes)) throw new Fault("type", `${what}: expected Bytes, got ${describe(b)}`);
    return b;
  }

  function _p_len(b) { return _bytes(b, "bytes.len").data.length; }

  function _p_text(b) {
    const data = _bytes(b, "bytes.text").data;
    try {
      return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(data);
    } catch (e) {
      throw new Fault("arg", "bytes.text: not UTF-8");
    }
  }

  function _p_from_text(s) {
    if (typeof s !== "string") throw new Fault("type", `bytes.from_text: expected a Str, got ${describe(s)}`);
    return new Bytes(new TextEncoder().encode(s));      // Lisse strings are well-formed: no lone surrogates
  }

  function _p_concat(bs) {
    if (!Array.isArray(bs)) throw new Fault("type", `bytes.concat: expected a list of Bytes, got ${describe(bs)}`);
    const parts = bs.map(b => _bytes(b, "bytes.concat").data);
    const out = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    let i = 0;
    for (const p of parts) {
      out.set(p, i);
      i += p.length;
    }
    return new Bytes(out);
  }

  function _index(v, what) {
    if (!is_int(v) || v < 0) throw new Fault("type", `${what}: expected a non-negative Int, got ${describe(v)}`);
    return v;
  }

  // the bytes from start up to end (both clamped to the length; end before start: empty)
  function _p_slice(b, start, end) {
    const data = _bytes(b, "bytes.slice").data;
    const s = _index(start, "bytes.slice"), e = _index(end, "bytes.slice");
    return new Bytes(data.slice(Math.min(s, data.length), Math.max(Math.min(e, data.length), Math.min(s, data.length))));
  }

  /* some(index) of needle's first occurrence at or after start, or none (Python's bytes.find). Linear (KMP): a
     native call isn't polled, so it must not do more than a pass over its arguments (a naive search is
     len(b) * len(needle), seconds for a few hundred KB, out of reach of the embedder's poll). */
  function _p_find(b, needle, start) {
    const h = _bytes(b, "bytes.find").data, n = _bytes(needle, "bytes.find").data;
    const s = _index(start, "bytes.find"), m = n.length;
    if (s + m > h.length) return NONE;
    if (m === 0) return new Tagged("some", s);
    const border = new Int32Array(m);       // border[j]: the longest proper border of n[0..j]
    for (let j = 1, k = 0; j < m; j++) {
      while (k > 0 && n[j] !== n[k]) k = border[k - 1];
      if (n[j] === n[k]) k++;
      border[j] = k;
    }
    for (let i = s, k = 0; i < h.length; i++) {
      if (k === 0) {                        // nothing matched yet: skip to the next first byte natively
        i = h.indexOf(n[0], i);
        if (i < 0) return NONE;
      }
      while (k > 0 && h[i] !== n[k]) k = border[k - 1];
      if (h[i] === n[k]) k++;
      if (k === m) return new Tagged("some", i - m + 1);
    }
    return NONE;
  }

  function _p_to_list(b) { return Array.from(_bytes(b, "bytes.to_list").data); }

  function _p_from_list(xs) {
    if (!Array.isArray(xs)) throw new Fault("type", `bytes.from_list: expected a list of Ints, got ${describe(xs)}`);
    for (const x of xs) {
      if (!is_int(x) || x < 0 || x > 255) {
        throw new Fault("arg", `bytes.from_list: a byte is an Int from 0 to 255, got ${describe(x)}`);
      }
    }
    return new Bytes(Uint8Array.from(xs));
  }

  // the text, each invalid UTF-8 sequence (maximal subpart) replaced by U+FFFD
  function _p_text_lossy(b) {
    return new TextDecoder("utf-8", { fatal: false, ignoreBOM: true }).decode(_bytes(b, "bytes.text_lossy").data);
  }

  /* Python's urllib.parse.urlsplit (3.13), for resource.uri: the parts, or throws a ValueError-like Error. */
  function urlsplit(url) {
    url = url.replace(/^[\x00-\x20]+/, "").replace(/[\t\r\n]/g, "");
    let scheme = "", netloc = "", query = "", fragment = "";
    const i = url.indexOf(":");
    if (i > 0 && /^[A-Za-z][A-Za-z0-9+\-.]*$/.test(url.slice(0, i))) {
      scheme = url.slice(0, i).toLowerCase();
      url = url.slice(i + 1);
    }
    if (url.slice(0, 2) === "//") {
      let delim = url.length;
      for (const c of "/?#") {
        const w = url.indexOf(c, 2);
        if (w >= 0) delim = Math.min(delim, w);
      }
      netloc = url.slice(2, delim);
      url = url.slice(delim);
      if (netloc.includes("[") !== netloc.includes("]")) throw new Error("Invalid IPv6 URL");
    }
    let h = url.indexOf("#");
    if (h >= 0) {
      fragment = url.slice(h + 1);
      url = url.slice(0, h);
    }
    h = url.indexOf("?");
    if (h >= 0) {
      query = url.slice(h + 1);
      url = url.slice(0, h);
    }
    return { scheme, netloc, path: url, query, fragment };
  }

  /* Python's urllib.parse.unquote: %XX runs decoded as UTF-8, invalid sequences replaced (U+FFFD). */
  function unquote(s) {
    if (!s.includes("%")) return s;
    const dec = new TextDecoder("utf-8", { ignoreBOM: true });
    let out = "", bytes = [];
    const flush = () => {
      if (bytes.length) out += dec.decode(Uint8Array.from(bytes));
      bytes = [];
    };
    for (let i = 0; i < s.length;) {
      if (s[i] === "%" && /^[0-9A-Fa-f]{2}$/.test(s.slice(i + 1, i + 3))) {
        bytes.push(parseInt(s.slice(i + 1, i + 3), 16));
        i += 3;
      } else {
        flush();
        out += s[i];
        i += 1;
      }
    }
    flush();
    return out;
  }

  /* A URI's parts (pure): {scheme, authority, path, query, fragment}, or err(message). Naming isn't existence,
     validity or authority. */
  function _p_uri(text) {
    if (typeof text !== "string") throw new Fault("type", `resource.uri: expected a Str, got ${describe(text)}`);
    let u;
    try {
      u = urlsplit(text);
    } catch (e) {
      return new Tagged("err", e.message);
    }
    if (!u.scheme) return new Tagged("err", "a URI needs a scheme (scheme://authority/path)");
    return new Tagged("ok", new Map([["authority", u.netloc], ["fragment", u.fragment], ["path", well_formed(unquote(u.path))],
      ["query", u.query], ["scheme", u.scheme]]));
  }

  function _natives() {
    const n = (name, params, fn) => new Native(name, params.split(" ").map(p => [p, true]), fn, false);
    const out = new Map(STD_NAMESPACES.map(ns => [ns, new Map()]));
    out.set("bytes", new Map([["len", n("bytes.len", "b", _p_len)], ["text", n("bytes.text", "b", _p_text)],
      ["from_text", n("bytes.from_text", "s", _p_from_text)], ["concat", n("bytes.concat", "bs", _p_concat)],
      ["slice", n("bytes.slice", "b start end", _p_slice)], ["find", n("bytes.find", "b needle start", _p_find)],
      ["to_list", n("bytes.to_list", "b", _p_to_list)], ["from_list", n("bytes.from_list", "xs", _p_from_list)],
      ["text_lossy", n("bytes.text_lossy", "b", _p_text_lossy)]]));
    out.set("resource", new Map([["uri", n("resource.uri", "text", _p_uri)], ["ref", L.host.REF]]));
    return out;
  }

  // ------------------------------------------------------------------------------------------------- the std env

  let _STD_CACHE = null;

  /* The standard extension namespaces (Lisse records, a Map): natives, plus the modules of lisse/std/*.lis (their
     canonical ASTs in js/lisse/std.js), evaluated once per process (immutable values holding no runtime). */
  function std_env() {
    if (_STD_CACHE !== null) return _STD_CACHE;
    if (L.STD_AST === undefined) throw new Error("Lisse: js/lisse/std.js must be loaded before the runtime is used");
    const { prepare } = L.core;
    const natives = _natives();
    _std_ops();
    const prim = new Map();                         // per namespace: its std operations (the `native` record)
    for (const [name, op] of STD_OPS) {
      const dot = name.indexOf(".");
      let ns = name.slice(0, dot);
      const local = name.slice(dot + 1);
      if (ns === "std") ns = "stream";
      if (!prim.has(ns)) prim.set(ns, new Map());
      prim.get(ns).set(local, op.command);
    }
    if (!prim.has("ux")) prim.set("ux", new Map());
    for (const [k, v] of _ux_natives()) prim.get("ux").set(k, v);
    const env = new Map();
    for (const ns of STD_NAMESPACES) {
      const record = new Map(natives.get(ns) || []);
      const ast = L.STD_AST.modules[ns];
      if (ast !== undefined) {
        const e = prepare(ast);
        const m = L.init.machine(env);
        const mod = m.run(e, new Env(new Map([["native", prim.get(ns) || new Map()]]), m.globals, true));
        for (const [k, v] of mod) record.set(k, v);
      }
      env.set(ns, record);
    }
    env.get("extension").set("_framed", L.init.machine(env).run(prepare(L.STD_AST.framed)));
    env.get("extension").set("_as_provider_of", L.init.machine(env).run(prepare(L.STD_AST.as_provider_of)));
    _STD_CACHE = env;
    return env;
  }

  // ---------------------------------------------------------------------------------------------------- the mixin

  /* Providers, contexts and execution with policies. Runtime (runtime.js) extends it and calls _hosting_init. */
  class Hosting {
    _hosting_init(host) {
      this.providers = new Map();
      this.ops = new Map();
      this.registry = new Registry();
      this.rtypes = new Map();
      this.rinfo = new Map();             // type -> its declaration (and provider)
      this.conv = new Map();              // target type -> [[provider id, source]]
      this.names = new TypeNames();       // resource type names: spelling -> canonical name (spec/extension.md §5.1)
      this.grants = new Map();            // JSON [provider id, local operation] -> its Context (runtime.grant)
      this.table = new L.composition.HandleTable();
      this._live = new Set();             // the executions in flight (each with the providers it used)
      this._canon_cache = new Map();
      this._chain_cache = new Map();
      this.audit = null;
      this._own_host = host === null;
      this._std_env = std_env();
    }

    // ------------------------------------------------------------------------------------------- administration

    /* Install a provider (trusted, administrative): its operations appear in its namespace, its resource types
       join the domain, its implementations join the registry. Registering resets loaded modules. */
    register(provider) {
      if (!(provider instanceof Provider)) throw new TypeError("register takes a Lisse Provider");
      if (!this._own_host) throw new TypeError("this runtime was made with its own Host: providers need new Runtime() without one");
      if (this.providers.has(provider.id)) throw new Error(`provider ${JSON.stringify(provider.id)} is already registered`);
      if (STD_NAMESPACES.includes(provider.namespace) || _std_op_namespaces().has(provider.namespace))
        throw new Error(`provider ${JSON.stringify(provider.id)}: ${JSON.stringify(provider.namespace)} is a standard namespace`);
      for (const p of this.providers.values())
        if (p.namespace === provider.namespace)
          throw new Error(`providers ${JSON.stringify(p.id)} and ${JSON.stringify(provider.id)} both use the namespace ` +
            JSON.stringify(p.namespace));
      for (const rt of provider.resource_types.keys())
        // a provider declares short names; two providers may declare the same one (each type is also named
        // qualified by its provider's namespace, so a short name has no colon: spec/extension.md §5.1)
        if (typeof rt !== "string" || !rt || rt.includes(":"))
          throw new Error(`provider ${JSON.stringify(provider.id)}: a resource type is declared by a short name, ` +
            `without a colon (its qualified name is ${provider.namespace}:NAME), got ${JSON.stringify(rt)}`);
      this.providers.set(provider.id, provider);
      try {
        this._rebuild();
      } catch (e) {
        this.providers.delete(provider.id);
        this._rebuild();
        throw e;
      }
    }

    /* Remove a registered provider (administrative; spec/extension.md §2.1): its operations, pure functions and
       composites, resource types, interface implementations, conversions, the preferences naming it and the grants
       to its operations. Refused (Error, nothing changed) while an execution that used it (invoked one of its
       operations) is in flight, or if the runtime can't be rebuilt without it. The context-lifetime handles it
       issued are released, as closing their context would. Resets loaded modules. Gives back the provider. */
    unregister(provider_id) {
      if (typeof provider_id !== "string" || !this.providers.has(provider_id))
        throw new Error(`no provider ${JSON.stringify(provider_id)}`);
      let busy = 0;
      for (const ex of this._live) if (ex.used.has(provider_id)) busy += 1;
      if (busy) throw new Error(`provider ${JSON.stringify(provider_id)} is in use by ${busy} execution(s) in flight`);
      const gone = this.providers.get(provider_id);
      const FIELDS = ["host", "ops", "rtypes", "registry", "rinfo", "conv", "names", "_canon_cache", "_chain_cache",
        "_env", "machine", "modules"];
      const saved = FIELDS.map(f => this[f]);
      const prefer = new Map(Array.from(this.registry.prefer).filter(([, v]) => v !== provider_id));
      const providers = this.providers;
      this.providers = new Map(Array.from(providers).filter(([k]) => k !== provider_id));
      this.registry = Object.assign(new Registry(), this.registry, { prefer });
      try {
        this._rebuild();
      } catch (e) {                 // all or nothing: the tables as they were (not rebuilt: loaded modules kept)
        this.providers = providers;
        FIELDS.forEach((f, i) => { this[f] = saved[i]; });
        throw e;
      }
      const old = { rinfo: saved[FIELDS.indexOf("rinfo")], names: saved[FIELDS.indexOf("names")] };
      const types = new Set((old.names.local.get(provider_id) || new Map()).values());   // canonical names (§5.1)
      const entries = this.table.take(e => e.provider === provider_id ||
        (e.kind === "resource" && types.has(e.ref.type)) ||
        (e.obj && e.obj.auth && e.obj.auth.op && e.obj.auth.op.provider === provider_id));
      for (const [k, ctx] of Array.from(this.grants)) {
        if (ctx.grant !== null && ctx.grant[0] === provider_id) {
          this.grants.delete(k);
          ctx.set_policy(() => "deny");
        }
      }
      for (const e of entries) for (const r of this._release_entry(e, old)) r.then(undefined, () => {});
      return gone;
    }

    /* Where several providers implement interface for resource_type: use this one (administrative). */
    prefer(iface, resource_type, provider_id) {
      this.registry.prefer.set(JSON.stringify([iface, resource_type]), provider_id);
    }

    /* An execution context (administrative): principal (a string), policy (a Lisse function or a JavaScript function
       request -> allow | ask | deny; Lisse source text, or a canonical AST, is evaluated here), approve(request)
       -> true asked when a computation reaches sudo (null: elevation is never approved). */
    create_context(principal, policy, approve = null) {
      if (typeof policy === "string")
        policy = this.run(policy);
      else if (typeof policy !== "function" && !S.is_fn(policy) && (Array.isArray(policy) || is_rec(policy)))
        policy = this.evaluate(policy);
      return new Context(this, principal, policy, approve);
    }

    /* For p's pure functions: fault no_command once p is no longer registered here (a value made before
       unregister may still hold them). */
    _alive(p) {
      return name => {
        if (this.providers.get(p.id) !== p)
          throw new Fault("no_command", `${name}: its provider ${p.id} is no longer registered`);
      };
    }

    _sorted_providers() {
      return Array.from(this.providers.values()).sort((a, b) => cp_compare(a.id, b.id));
    }

    _rebuild() {
      const { Host, allow_all, ref_ctor, read_type, REF } = L.host;
      const names = new TypeNames(this.providers.values());
      /* A type a provider names in a declaration: its own short names first (null: not a registered type). */
      const declared = (name, p, what) => {
        try {
          return names.resolve(name, p.id);
        } catch (f) {
          if (f instanceof Fault) throw new Error(`${p.id}: ${what}: ${f.message}`);
          throw f;
        }
      };
      const domain = new Map();
      for (const p of this.providers.values())
        for (const [rt, info] of p.resource_types) {
          const n = names.local.get(p.id).get(rt);
          domain.set(n, new Set(info.interfaces.concat([n])));
        }
      const impls = [];
      for (const p of this._sorted_providers())
        for (const [rtype, iface, opmap] of p.implementations) {
          const n = declared(rtype, p, `implements ${iface} for ${JSON.stringify(rtype)}`) || rtype;
          impls.push([p, n, iface, opmap]);
          if (domain.has(n)) domain.get(n).add(iface);
        }
      // implements_any (spec/extension.md §4.1): every type whose domain (declared, or implemented explicitly)
      // includes the source interface, unless an explicit implementation of the interface exists for it
      const explicit = new Set(impls.map(([, n, iface]) => JSON.stringify([iface, n])));
      const base = new Map(Array.from(domain).map(([k, v]) => [k, new Set(v)]));
      const anys = [];
      for (const p of this._sorted_providers())
        for (const [source, iface, opmap] of p.implementations_any || []) {
          anys.push([p, iface, opmap]);
          for (const n of Array.from(base.keys()).sort(cp_compare)) {
            if (base.get(n).has(source) && !explicit.has(JSON.stringify([iface, n]))) {
              impls.push([p, n, iface, opmap]);
              domain.get(n).add(iface);
            }
          }
        }
      const dom = new Map(Array.from(domain).map(([k, v]) => [k, Array.from(v).sort(cp_compare)]));
      const host = new Host({ authorize: allow_all, domain: dom.size ? dom : null });
      const snap = new Map(Array.from(dom).map(([k, v]) => [k, new Set(v)]));
      if (dom.size) host.ref_type = ref_ctor(snap, names);
      const ops = new Map(), rtypes = new Map(), registry = new Registry();
      registry.prefer = this.registry.prefer;
      registry.names = names;
      const pure_env = new Map();
      const by_name = m => Array.from(m.keys()).sort(cp_compare);
      const rinfo = new Map([[HANDLE_TYPE, { provider: "std", parent: null, runtime: true, release: null,
        identity: "object", canonicalize: null, interfaces: [] }]]), conv = new Map();
      rtypes.set(HANDLE_TYPE, ["std", null]);
      for (const p of this._sorted_providers()) {
        for (const [rt, info] of p.resource_types) {
          const n = names.local.get(p.id).get(rt);
          rtypes.set(n, [p.id, info.canonicalize]);
          rinfo.set(n, Object.assign({}, info, { provider: p.id }));
        }
        for (const c of p.conversions || []) {
          if (!p.resource_types.has(c.to))
            throw new Error(`${p.id}: a conversion to ${JSON.stringify(c.to)}, which isn't one of its resource types`);
          const to = names.local.get(p.id).get(c.to);
          const src = declared(c.source, p, `a conversion from ${JSON.stringify(c.source)}`) || c.source;
          if (!conv.has(to)) conv.set(to, []);
          conv.get(to).push([p.id, src]);
        }
        // the provider's signatures read its own short names as its own types (Ref<Session> is its Session)
        const env = dom.size ? new Map([["ref", REF], ["Ref", ref_ctor(snap, names.view(p.id))]]) : null;
        for (const n of by_name(p.effects)) {
          const e = p.effects.get(n);
          const full = `${p.namespace}.${n}`;
          host.command(full, read_type(e.input === null || e.input === undefined ? "{}" : e.input, `${full}: input`, env),
            read_type(e.output === null || e.output === undefined ? "Any" : e.output, `${full}: output`, env), _never);
          ops.set(full, new Operation(full, p.id, e.action, e.targets, e.domain, e.handler, host.command_named(full),
            p.version, e.doc, n, !!e.readonly));
        }
        for (const n of by_name(p.pures)) {
          if (!pure_env.has(p.namespace)) pure_env.set(p.namespace, new Map());
          pure_env.get(p.namespace).set(n, _pure_native(`${p.namespace}.${n}`, p.pures.get(n), env, names, p.id,
            this._alive(p)));
        }
      }
      this.host = host;
      this.ops = ops;
      this.rtypes = rtypes;
      this.registry = registry;
      this.rinfo = rinfo;
      this.conv = conv;
      this.names = names;
      this._canon_cache = new Map();
      this._chain_cache = new Map();
      this._env = host.values();
      for (const [ns, fns] of pure_env) {
        if (!this._env.has(ns)) this._env.set(ns, new Map());
        for (const [k, v] of fns) this._env.get(ns).set(k, v);
      }
      for (const [ns, rec] of this._std_env) {
        if (this._env.has(ns)) throw new Error(`${JSON.stringify(ns)} is a standard namespace`);
        this._env.set(ns, rec);
      }
      this._env.set("resource", new Map(this._env.get("resource")).set("info", _info_native(this)));
      for (const p of this.providers.values()) {       // a provider with only composites: filled in below
        if (p.composites && p.composites.size && !this._env.has(p.namespace)) this._env.set(p.namespace, new Map());
      }
      this.machine = L.init.machine(this._env, this.poll);
      if (this.modules !== null)
        this.modules = new L.modules.Modules(this.modules.loader, name => this._reserved(name),
          (e, b) => this._eval_module(e, b), this.poll);
      for (const p of this._sorted_providers()) {       // composites see the whole environment
        const env = dom.size ? new Map([["ref", REF], ["Ref", ref_ctor(snap, names.view(p.id))]]) : null;
        for (const n of by_name(p.composites)) {
          if (p.effects.has(n) || p.pures.has(n))
            throw new Error(`${p.id}: ${JSON.stringify(n)} is declared both as a composite and as an operation`);
          const d = composite_decl(p, n, p.composites.get(n));
          const full = `${p.namespace}.${n}`;
          const tin = d.input !== null ? read_type(d.input, `${full}: input`, env) : null;
          if (tin !== null && tin.ctor !== "Record") throw new Error(`${full}: a composite's input is a record type`);
          const tout = d.output !== null ? read_type(d.output, `${full}: output`, env) : null;
          const fn = new L.plans.Composite(full, this._composite(d.source, p.id, n, full), tin, tout);
          this._env.get(p.namespace).set(n, fn);
          ops.set(full, new Operation(full, p.id, d.action, [], false, fn, null, p.version, d.doc, n, d.readonly));
        }
      }
      for (const [p, rtype, iface, opmap] of impls) {
        const resolved = new Map();
        for (const [k, local] of opmap) {
          const full = `${p.namespace}.${local}`;
          if (!ops.has(full)) throw new Error(`${p.id}: implements ${iface} with ${JSON.stringify(local)}, which it doesn't declare`);
          resolved.set(k, full);
        }
        registry.add(iface, rtype, p.id, resolved);
      }
      for (const [p, iface, opmap] of anys)       // checked even while no type matches
        for (const local of opmap.values())
          if (!ops.has(`${p.namespace}.${local}`))
            throw new Error(`${p.id}: implements ${iface} with ${JSON.stringify(local)}, which it doesn't declare`);
    }

    // ------------------------------------------------------------------------------------------------- deciding

    /* Canonicalization and location chains (spec/composition.md §1). Python writes them as generators driven
       synchronously or asynchronously (a provider process's functions); JavaScript has no provider processes, so
       they call the providers' functions directly (a function that gives a promise is refused). Both functions are
       pure, so answers are cached per runtime (cleared on register). */
    _canon(ref, depth = 0) {
      const R = L.refs, RefValue = L.host.RefValue;
      if (depth > R.ID_DEPTH) throw new Fault("denied", "a reference nests too deeply");
      const n = this.names.resolve(ref.type);         // its canonical name (an ambiguous short name: the fault)
      const entry = n !== null ? this.rtypes.get(n) : undefined;
      if (entry === undefined) throw new Fault("denied", `${quote(ref.type)} is not a resource type of this host`);
      const k = JSON.stringify([n, R.key(ref.ref)]);
      const hit = this._canon_cache.get(k);
      if (hit !== undefined) return hit;
      const nid = this._nested_canon(ref.ref, depth);
      const canon = entry[1];
      let out;
      if (canon === null || canon === undefined) out = nid;
      else {
        try {
          const pid = entry[0];
          const raw = canon(typeof nid !== "string" ? this.names.to_local(pid, R.to_host(nid)) : nid);
          _refuse(raw);               // a promise is no canonical id (refused below), and never left unhandled
          out = raw === undefined ? null : R.from_host(this.names.from_local(pid, raw), `the canonical ${ref.type}`);
        } catch (e) {
          if (e instanceof Fault && e.fatal) throw e;
          throw new Fault("denied", `the reference ${R.text(ref.ref).slice(0, 200)} isn't a valid ${ref.type}: ${_exmsg(e)}`);
        }
        if (out === null && ref.ref !== null)
          throw new Fault("denied", `the reference ${R.text(ref.ref).slice(0, 200)} has no canonical ${ref.type}`);
        const inner = R.nested(out);
        if (inner.length && R.key(inner) !== R.key(R.nested(nid)))
          // a canonicalizer may rewrite its own part of an id, never the references inside it
          throw new Fault("denied", `the canonical ${ref.type} changed the references inside the id`);
      }
      const v = new RefValue(n, out);
      if (this._canon_cache.size > 4096) this._canon_cache.clear();
      this._canon_cache.set(k, v);
      return v;
    }

    _nested_canon(x, depth) {
      if (Array.isArray(x)) return x.map(y => this._nested_canon(y, depth));
      if (x instanceof Map) {
        const out = new Map();
        for (const k of Array.from(x.keys()).sort(cp_compare)) out.set(k, this._nested_canon(x.get(k), depth));
        return out;
      }
      if (x instanceof L.host.RefValue) return this._canon(x, depth + 1);
      return x;
    }

    /* [cref, its parent, ...] for a canonical reference (nearest first, at most CHAIN_MAX). */
    _chain(cref) {
      const R = L.refs, RefValue = L.host.RefValue;
      const k = JSON.stringify([cref.type, R.key(cref.ref)]);
      const hit = this._chain_cache.get(k);
      if (hit !== undefined) return hit;
      const chain = [cref], seen = new Set([k]);
      let cur = cref;
      while (true) {
        const info = this.rinfo.get(cur.type) || {};
        const pf = info.parent;
        let p;
        if (pf !== null && pf !== undefined) {
          const pid = info.provider;
          try {
            p = pf(typeof cur.ref !== "string" ? this.names.to_local(pid, R.to_host(cur.ref)) : cur.ref);
            _refuse(p);
            p = this.names.from_local(pid, p);
          } catch (e) {
            if (e instanceof Fault && e.fatal) throw e;
            throw new Fault("denied", `the parent of a ${cur.type} couldn't be found: ${_exmsg(e)}`);
          }
          if (p === undefined) p = null;
          if (p !== null) {
            if (!(p instanceof RefValue)) throw new Fault("denied", `the parent of a ${cur.type} is a reference or nothing`);
            p = new RefValue(p.type, R.from_host(p.ref, `the parent of a ${cur.type}`));
          }
        } else if (this.conv.has(cur.type) && cur.ref instanceof Map && cur.ref.get("of") instanceof RefValue)
          p = cur.ref.get("of");        // a converted reference's default parent: its source
        else p = null;
        if (p === null) break;
        p = this._canon(p);
        const pk = JSON.stringify([p.type, R.key(p.ref)]);
        if (seen.has(pk)) throw new Fault("denied", `the locations above a ${cref.type} form a cycle`);
        if (chain.length >= CHAIN_MAX) throw new Fault("limit", `a ${cref.type} is more than ${CHAIN_MAX} locations deep`);
        seen.add(pk);
        chain.push(p);
        cur = p;
      }
      if (this._chain_cache.size > 4096) this._chain_cache.clear();
      this._chain_cache.set(k, chain);
      return chain;
    }

    _locate(ref) {
      const c = this._canon(ref);
      return [c, this._chain(c)];
    }

    /* A reference's validated identity: its type a known resource type, its id (and every reference nested in it)
       what the types' providers say is canonical. Anything else is refused (fault denied: fail closed). */
    _canonical(ref) { return this._canon(ref); }

    /* args with the operation's target references replaced by their canonical identities, and those identities
       (what a policy sees and the handler receives). A runtime resource the deciding context can't use is refused
       like an invalid reference. */
    _targets(op, args, actx = null) {
      const RefValue = L.host.RefValue;
      if (!op.targets.length) return [args, []];
      args = new Map(args);
      const out = [];
      for (const t of op.targets) {
        let v = args.has(t) ? args.get(t) : null;
        if (!(v instanceof RefValue))
          throw new Fault("type", `${op.name}: ${t} names the resource it acts on: a Ref, got ${describe(v)}`);
        try {
          v = this._canonical(v);
          this._usable(v, actx);
        } catch (f) {                 // said as a policy's refusal: a refused client can't tell valid from invalid ids
          if (!(f instanceof Fault) || f.fatal || f.code !== "denied") throw f;
          throw new Fault("denied", refusal(op, "deny"));
        }
        args.set(t, v);
        out.push(v);
      }
      return [args, out];
    }

    /* A runtime resource (and any nested in the id) must be in the handle table, usable by actx. */
    _usable(cref, actx) {
      for (const r of [cref].concat(L.refs.nested(cref.ref))) {
        const info = this.rinfo.get(r.type);
        if (info !== undefined && info.runtime) {
          const e = this.table.get(r);
          if (e === null || !e.accessible(actx)) throw new Fault("denied", `no such ${r.type} here`);
        }
      }
    }

    _authority(ex, state) {
      if (state !== null && state !== undefined && state.authority !== null && state.authority !== undefined)
        return state.authority;
      return ex instanceof Execution ? ex.context : ex;
    }

    /* allow | ask | deny for one actual invocation: every policy of the deciding context and every restriction
       around it, intersected (any failure is deny), then ask is allowed inside an approved, unended elevation scope.
       The request (spec/extension.md §3, spec/composition.md §4) carries the locations, authority mode, provenance
       and, for a secondary access, `via`. */
    _decide(ex, state, op, args, resources, action = null, secondary = false, via = [], hypothetical = false,
      restrictions_only = false, tell_failure = false) {
      // tell_failure: "failed" in place of a deny that came from a policy failing, so ux.availability can tell "the
      // policy refused" from "the policy couldn't judge yet" (audited as deny)
      // restrictions_only: a composite operation with a grant of its own entered (spec/extension.md §4.2): only the
      // restrictions around it decide
      const ctx = this._authority(ex, state);
      if (restrictions_only && !(state && state.restrictions.length)) return "allow";
      const policies = (ctx instanceof Context && !restrictions_only ? [ctx.policy] : [])
        .concat(state ? Array.from(state.restrictions) : []);
      const elevated = !!(state && state.elevated());
      const principal = ctx instanceof Context ? ctx.principal : (typeof ctx === "string" ? ctx : null);
      const audited = d => this._audited(d, principal, op, action, resources, state, secondary, via, hypothetical);
      if (ctx instanceof Context && ctx.closed) return audited("deny");
      // a runtime with providers and no context (null, a name, an object...): no policy to decide, so nothing is
      // allowed; allowing everything takes an explicit rt.create_context(name, "auth.allow_all"). (A plain Host's
      // runtime: its authorize hook decides, after the restrictions here.)
      if (this._own_host && !(ctx instanceof Context) && !restrictions_only) return audited("deny");
      if (!policies.length) return audited("allow");
      let locations;
      try {
        locations = resources.map(r => this._chain(r));
      } catch (f) {
        if (!(f instanceof Fault) || f.fatal) throw f;
        return audited("deny");
      }
      const request = new Map([["action", action !== null && action !== undefined ? action : op.action], ["args", args],
        ["authority", state ? state.mode : "context"], ["elevated", elevated], ["locations", locations],
        ["operation", op.name], ["principal", principal], ["provenance", _provenance(state)], ["provider", op.provider],
        ["readonly", !!op.readonly], ["resources", Array.from(resources)], ["secondary", !!secondary],
        ["via", Array.from(via)]]);
      let d = "allow";
      for (const p of policies) {   // the context's own policy first: past a refusal, no restriction sees the request
        const e = evaluate_policy(this.machine, p, request, tell_failure ? "failed" : "deny");
        if (e === "failed") {
          audited("deny");
          return "failed";
        }
        d = intersect(d, e);
        if (d === "deny" || (d === "ask" && !elevated)) return audited(d);
      }
      if (d === "ask" && elevated) d = "allow";
      return audited(d);
    }

    /* The embedder's audit (Runtime audit option, or rt.audit = f) sees every decision: a Map {principal,
       operation, action, resources, decision, authority, provenance, secondary, via, hypothetical}; hypothetical: asked
       without invoking (ux.availability). Its failures are ignored. */
    _audited(d, principal, op, action, resources, state, secondary, via, hypothetical = false) {
      if (this.audit !== null && this.audit !== undefined) {
        try {
          const r = this.audit(new Map([["action", action !== null && action !== undefined ? action : op.action],
            ["authority", state ? state.mode : "context"], ["decision", d], ["operation", op.name],
            ["principal", principal], ["provenance", _provenance(state)], ["resources", Array.from(resources)],
            ["secondary", !!secondary], ["via", Array.from(via)], ["hypothetical", !!hypothetical]]));
          _refuse(r);
        } catch (e) { /* the audit's own failure decides nothing */ }
      }
      return d;
    }

    // ------------------------------------------------------------------------------------------------ execution

    /* Run an Extension for `context` (a Context from create_context, or, for a plain Host, any value passed to its
       authorize). Returns its result or throws the Fault that stopped it. Asynchronous operations and handlers need
       execute_async. */
    execute(plan, context = null, max_effects = null) {
      const ex = this._execution(context, max_effects, false);
      try {
        return to_host(this._drive_sync(steps(this.machine, plan), ex), this.poll);
      } finally {
        try {
          for (const w of this._end(ex)) _abandon(w);
        } finally {
          this._live.delete(ex);
        }
      }
    }

    /* execute, awaiting asynchronous handlers and operations (tasks spawned by the computation run concurrently;
       all of them end with the execution). */
    async execute_async(plan, context = null, max_effects = null, { signal = null } = {}) {
      const ex = this._execution(context, max_effects, true);
      // the embedder's cancellation (Python: cancelling the coroutine): signal.abort() stops the execution where it
      // waits, and ends it with its tasks and handles; the promise rejects with the fault cancelled
      let main = null, on_abort = null;
      if (signal !== null && signal !== undefined) {
        main = new Task();
        on_abort = () => main.cancel();
        if (signal.aborted) main.cancel();
        else signal.addEventListener("abort", on_abort, { once: true });
      }
      try {
        if (main !== null && main.cancelled) throw new Cancelled();
        const turn = this._turn();
        return to_host(await this._drive_async(steps(this.machine, plan, null, turn), ex, main, null, turn), this.poll);
      } catch (e) {
        if (e instanceof Cancelled) throw new Fault("cancelled", "the execution was aborted by the embedder");
        throw e;
      } finally {
        if (on_abort !== null) signal.removeEventListener("abort", on_abort);
        try {
          const waits = this._end(ex);
          if (waits.length) await Promise.allSettled(waits);    // asynchronous releases (handle table) still run
          const pending = ex.tasks.filter(p => p.task !== null && !p.task.finished).map(p => p.task.done);
          if (pending.length) await Promise.allSettled(pending);
        } finally {
          this._live.delete(ex);        // only now: its releases (of its providers' streams) have run
        }
      }
    }

    _execution(context, max_effects, is_async) {
      if (context instanceof Context && context._runtime !== this) throw new TypeError("this context belongs to another runtime");
      if (context instanceof Context && context.closed) throw new TypeError("this context was closed");
      const ex = new Execution(context === undefined ? null : context, L.runtime._limit(max_effects));
      ex.is_async = is_async;
      ex.rt = this;
      this._live.add(ex);
      return ex;
    }

    /* End an execution: its tasks cancelled, its handles closed, its streams released (a writer left open aborted),
       its handle-table entries released. Gives the promises of asynchronous releases (execute_async awaits them). */
    _end(ex) {
      ex.done = true;
      const waits = [];
      for (const p of ex.tasks) {
        if (p.outcome === null) p.settle(["cancelled"]);
        if (p.task !== null && !p.task.finished) p.task.cancel();
      }
      for (const e of this.table.ending(["execution", ex])) waits.push(...this._release_entry(e));
      for (const h of ex.handles) {
        if (h.promoted) continue;                                 // its lifetime is its context's now (handle.promote)
        if (!(h instanceof StreamHandle)) {
          if (h instanceof Watch && !h.closed) h.release();
          h.closed = true;                                        // watches and state end with their execution too
        } else if (!h.closed) {
          h.closed = true;
          try {
            // a writer the program didn't close wasn't finished (a copy failed half-way): abandon it, never commit
            // it; a reader is just released
            const r = h.direction === "writer" && typeof h.end.abort === "function" ? h.end.abort() :
              h.direction === "writer" ? null : h.end.close();
            if (is_thenable(r)) _abandon(r);
          } catch (e) { /* ending regardless */ }
        }
      }
      return waits;
    }

    _spawn(ex, m, state) {
      const p = new TaskPromise(ex);
      ex.tasks.push(p);
      const task = new Task();
      p.task = task;
      task.done = (async () => {
        await null;                     // started on a later turn, as asyncio's create_task does
        try {
          if (task.cancelled) throw new Cancelled();
          // settled in the step that finishes it (as an asyncio task is): a cancel can't come in between
          const turn = this._turn();
          await this._drive_async(steps(this.machine, m, state, turn), ex, task, v => p.settle(["ok", v]), turn);
        } catch (f) {
          if (f instanceof Fault) p.settle(["err", f]);
          else if (f instanceof Cancelled) p.settle(["cancelled"]);
          else p.settle(["err", L.runtime._internal(f)]);
        } finally {
          task._finish();
        }
      })();
      return p;
    }

    _drive_sync(gen, ex) {
      const { _advance, _Done, _internal } = L.runtime;
      let send = null, thr = null;
      while (true) {
        const req = _advance(gen, send, thr);
        if (req instanceof _Done) return req.value;
        send = thr = null;
        try {
          try {
            const r = req instanceof Approval ? this._approve(req, ex) : this._request(req, ex);
            if (is_thenable(r)) {
              _abandon(r);
              throw new Fault("unsupported", `${req instanceof Approval ? "sudo" : req.name} is asynchronous: use execute_async`);
            }
            send = r;
          } catch (e) {
            if (e instanceof Fault) throw e;
            throw _internal(e);
          }
        } catch (f) {
          thr = f;
        }
      }
    }

    /* A driver's time slice (spec/embedding.md §5), or null when the embedder turned slicing off. */
    _turn() {
      const s = this.slice;
      return s === null || s === undefined ? null : new Turn(s);
    }

    async _drive_async(gen, ex, task = null, settle = null, turn = null) {
      const { _advance, _Done, _internal } = L.runtime;
      let send = null, thr = null;
      try {
        while (true) {
          const req = _advance(gen, send, thr);
          if (req instanceof _Done) {
            if (settle !== null) settle(req.value);
            return req.value;
          }
          send = thr = null;
          if (req === PAUSE) {
            await _wait(task, macrotask());     // the slice is spent: other tasks, timers and I/O run
            if (task !== null && task.cancelled) throw new Cancelled();
            turn.reset();
            continue;
          }
          try {
            try {
              let r = req instanceof Approval ? this._approve(req, ex) : this._request(req, ex);
              if (is_thenable(r)) {
                r = await _wait(task, r);
                if (task !== null && task.cancelled) throw new Cancelled();    // cancelled while it resumed
              }
              if (turn !== null && turn.spent()) {
                // invocations answered without waiting (sync handlers, promises already settled) only let
                // microtasks run: a long run of them yields too
                await _wait(task, macrotask());
                if (task !== null && task.cancelled) throw new Cancelled();
                turn.reset();
              }
              send = r;
            } catch (e) {
              if (e instanceof Fault || e instanceof Cancelled) throw e;
              throw _internal(e);
            }
          } catch (f) {
            if (f instanceof Cancelled) throw f;
            if (task !== null && task.cancelled) throw new Cancelled();    // cancelled while a failed wait resumed
            thr = f;
          }
        }
      } finally {
        gen.return();
      }
    }

    _approve(req, ex) {
      const ctx = ex.context;
      if (!(ctx instanceof Context) || ctx.approve === null) return false;
      let effects;
      try {
        effects = to_host(this.machine.call(S.LIB.get("effects"), [req.plan]), this.poll);
      } catch (f) {
        if (!(f instanceof Fault)) throw f;
        if (f.fatal) throw f;
        effects = new Map([["known", []], ["dynamic", true]]);
      }
      const request = new Map([["principal", ctx.principal], ["operation", "sudo"], ["effects", effects]]);
      let r;
      try {
        r = ctx.approve(request);
      } catch (e) {
        return false;
      }
      if (is_thenable(r)) {
        return (async () => {
          try {
            return (await r) === true;
          } catch (e) {
            return false;
          }
        })();
      }
      return r === true;
    }

    /* One invocation: budget, poll, then a standard operation, a provider's operation (decided by the context) or
       a plain Host's command. Returns the result or a Promise giving it. */
    _request(req, ex) {
      const { host_fault } = L.runtime;
      const { HostCall, RefValue } = L.host;
      if (ex.done) throw new Fault("cancelled", "the execution has ended");
      ex.count += 1;
      if (ex.max !== null && ex.count > ex.max)
        throw new Fault("effects", `the plan tried more than ${ex.max} invocations (the embedder's limit)`);
      if (this.poll !== null && this.poll !== undefined) this.poll();
      const std = _std_ops().get(req.name);
      if (std !== undefined) {
        const args = this.machine.call(T.CHECK, [req.args, std.command.input, `${req.name}: input`]);
        return std.handler(this, ex, req.state, args);
      }
      const cmd = this.host !== null ? this.host.command_named(req.name) : null;
      if (cmd === null) throw new Fault("no_command", `this host has no command ${req.name}`);
      if (this.names.ambiguous.size)
        this._unambiguous(req.args);      // said as such, before a signature's Ref<T> refuses it as a mismatch
      let args = this.machine.call(T.CHECK, [req.args, cmd.input, `${req.name}: input`]);
      let op = this.ops.get(req.name);
      if (op !== undefined) ex.used.add(op.provider);
      if (op === undefined) {                        // a plain Host's command
        op = new Operation(req.name, "", req.name, [], false, null, cmd);
        const resources = Array.from(args.keys()).sort(cp_compare).map(k => args.get(k)).filter(v => v instanceof RefValue);
        this._check(ex, req.state, op, args, resources);
        let r;
        try {
          r = this.host.invoke(new HostCall(req.name, to_host(args, this.poll), ex.context));
        } catch (f) {
          if (f instanceof Fault) throw host_fault(f);
          throw f;
        }
        return this._finish(cmd, r, req.name, null, ex);
      }
      if (op.command === null) throw new Fault("no_command", `${req.name} is a composite: call it as a function`);
      let resources;
      [args, resources] = this._targets(op, args, this._authority(ex, req.state));
      this._check(ex, req.state, op, args, resources);
      const kwargs = new Map();
      for (const [k, v] of args)
        kwargs.set(k, v instanceof Bytes ? v.data : this.names.to_local(op.provider, to_host(v, this.poll)));
      const auth = new Auth(op, [args, resources], req.state, ex.context);
      const ectx = new EffectContext(this, ex, op, req.state);
      let r;
      try {
        r = op.handler(ectx, kwargs);
      } catch (e) {
        if (e instanceof Fault) throw host_fault(e);
        throw new Fault("failed", `${req.name} failed: ${_exname(e)}: ${_exmsg(e)}`);
      }
      return this._finish(cmd, r, req.name, [ex, auth], ex);
    }

    /* The fault `ambiguous` if a reference in Lisse value x names its type by an ambiguous short name. */
    _unambiguous(x) {
      const RefValue = L.host.RefValue;
      const work = [x];
      let seen = 0;
      while (work.length && seen < 100000) {
        const y = work.pop();
        seen += 1;
        if (y instanceof Map) work.push(...y.values());
        else if (Array.isArray(y)) work.push(...y);
        else if (y instanceof Tagged) { if (y.value !== NOPAY) work.push(y.value); }
        else if (y instanceof RefValue) {
          this.names.resolve(y.type);
          work.push(y.ref);
        }
      }
    }

    /* The canonical name a spelling names (itself if it names no registered type; ambiguous: the fault). */
    _tname(name) { return this.names.resolve(name) || name; }

    _check(ex, state, op, args, resources) {
      const d = this._decide(ex, state, op, args, resources);
      if (d === "deny" || d === "ask") throw new Fault("denied", refusal(op, d));
    }

    _finish(cmd, r, name, live, ex) {
      const { host_fault } = L.runtime;
      if (is_thenable(r) && !ex.is_async) {
        _abandon(r);
        throw new Fault("internal", `${name}'s handler is asynchronous: use execute_async`);
      }
      if (is_thenable(r)) {
        let abandoned = false;     // the waiting task was cancelled: a late result is closed, never adopted
        return cancellable((async () => {
          let v;
          try {
            v = await r;
          } catch (e) {
            if (e instanceof Fault) throw host_fault(e);
            throw new Fault("failed", `${name} failed: ${_exname(e)}: ${_exmsg(e)}`);
          }
          if (ex.done || abandoned) {   // the execution ended (or the task was cancelled) while the provider worked
            _discard(v);
            throw new Fault("cancelled", "the execution has ended");
          }
          return this._result(cmd, v, live);
        })(), () => { abandoned = true; _abandon(r); });
      }
      return this._result(cmd, r, live);
    }

    _result(cmd, r, live) {
      if (live !== null) {
        const [ex, auth] = live;
        if (r instanceof StreamHandle) {
          // a host stream given to the provider, handed back: the caller gets that stream (no copy)
          if (!ex.sees(r)) throw new Fault("contract", `${cmd.name}: output (the host's fault): a stream it wasn't given`);
          return this.machine.call(this._std_env.get("stream").get(r.direction === "reader" ? "reader_of" : "writer_of"), [r]);
        }
        if (r instanceof Watch && ex.sees(r)) return r;
        if (r instanceof Reader || r instanceof Writer) {
          const reader = r instanceof Reader;
          const h = ex.own(new StreamHandle(r, auth, reader ? "reader" : "writer"));
          const fn = this._std_env.get("stream").get(reader ? "reader_of" : "writer_of");
          return this.machine.call(fn, [h]);
        }
        if (r instanceof Cell) return ex.own(new Watch(r, auth));
        if (is_raw(r)) r = new Bytes(r);
        if (r instanceof Bytes) return this.machine.call(T.CHECK, [r, cmd.output, `${cmd.name}: output (the host's fault)`]);
      }
      if (live !== null) r = this.names.from_local(live[1].op.provider, r);     // its own short names: its own types
      let v = from_host(this.machine, r, cmd.output, `${cmd.name}: output`);
      v = this.machine.call(T.CHECK, [v, cmd.output, `${cmd.name}: output (the host's fault)`]);
      if (live !== null) this._adopt(live[1].op.provider, v, live[0], live[1].state);
      return v;
    }
  }

  /* resource.info(type): what the domain snapshot says of a resource type (spec/composition.md §1.2). */
  function _info_native(rt) {
    function info(t) {
      if (typeof t !== "string") throw new Fault("type", `resource.info: expected a resource type (Str), got ${describe(t)}`);
      t = rt.names.resolve(t);
      const i = t !== null ? rt.rinfo.get(t) : undefined;
      if (i === undefined) return NONE;
      const ifaces = new Set(i.interfaces || []);
      for (const k of rt.registry.impls.keys()) {
        const [iface, rtype] = JSON.parse(k);
        if (rtype === t) ifaces.add(iface);
      }
      return new Tagged("some", new Map([["hierarchical", (i.parent !== null && i.parent !== undefined) || rt.conv.has(t)],
        ["identity", i.identity || "location"], ["interfaces", Array.from(ifaces).sort(cp_compare)],
        ["provider", i.provider || ""], ["runtime", !!i.runtime], ["name", t],
        ["qualified", rt.names.qualified.has(t) ? rt.names.qualified.get(t) : t]]));
    }
    return new Native("resource.info", [["type", true]], info, false);
  }

  /* Close a provider's live result nobody will own (a stream end), whatever its close does. */
  function _discard(v) {
    if (v instanceof Reader || v instanceof Writer) {
      try {
        _refuse(v.close());
      } catch (e) { /* discarded anyway */ }
    }
  }

  function _never(call) {
    throw new Fault("internal", "a provider's operation is run by the runtime, not through the Host");
  }

  /* A provider's pure function as a Native. env: the signature environment (its Ref reads the provider's own short
     names first); names, provider: the provider boundary's renaming (§5.1); alive: the registration check. */
  function _pure_native(name, e, env, names, provider, alive = null) {
    const { read_type } = L.host;
    const it = read_type(e.input, `${name}: input`, env);
    const ot = read_type(e.output, `${name}: output`, env);
    const fn = e.handler;
    const fields = it.ctor === "Record" ? Array.from(it.args[0].keys()) : [];
    function* gen(...args) {
      if (alive !== null) alive(name);
      let rec = new Map();
      fields.forEach((f, i) => { if (args[i] !== NOPAY) rec.set(f, args[i]); });     // an optional field not given is absent
      rec = yield new Call(T.CHECK, [rec, it, `${name}: input`]);
      const host_args = new Map();
      for (const [k, v] of rec) host_args.set(k, names.to_local(provider, to_host(v)));
      let out;
      try {
        out = names.from_local(provider, fn(host_args));
        _refuse(out);                 // a promise isn't data (the fault contract below), never left unhandled
      } catch (ex) {
        if (ex instanceof Fault) throw ex;
        throw new Fault("failed", `${name} failed: ${_exname(ex)}: ${_exmsg(ex)}`);
      }
      const v = is_raw(out) ? new Bytes(out) : out instanceof Bytes ? out : new _Reader(null, name).any(out, `${name}: output`, 0);
      return yield new Call(T.CHECK, [v, ot, `${name}: output`]);
    }
    return new Native(name, fields.map(f => [f, !it.args[1].has(f)]), gen, true);
  }

  L.hosting = { TypeNames, STD_NAMESPACES, StdOp, STD_OPS, _STD_DECL, _std_ops, _std, std_env, Hosting, Cancelled, Task, sleep,
    urlsplit, unquote, _item_in, _item_out, _reauthorize, _natives, HANDLE_TYPE, CHAIN_MAX, refusal, _iface_id, _State,
    _abandon, _refuse, _info_native, _provenance, _exmsg };
})();
