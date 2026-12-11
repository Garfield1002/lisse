/* The extension standard library's trusted side (spec/extension.md): execution contexts and policies, providers and
 * their operations (the JavaScript SDK), interface registration, live handles (promises, watches, streams) and the
 * pieces the runtime's standard operations use. Port of lisse/extension.py.
 *
 * Trust: everything here is administrative or provider code (trusted). Lisse code reaches it only through Extension
 * values that a host executes, and every protected invocation is decided here, against the context the host gave
 * `execute`, never against anything a computation carries.
 *
 * JavaScript differences (docs/PORTABILITY.md): a provider's types may also be Lisse type values or encoded types
 * ({"$type": D}) besides source text; a handler receives its arguments as one Map (`handler(ctx, args)`), and may
 * return a value or a Promise; binary data is a Uint8Array (Python's bytes) or a Bytes.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NOPAY } = L.values;
  const T = L.types;
  const { H } = L.plans;
  const { is_rec, rec_keys, rec_get } = H;

  // --------------------------------------------------------------------------------------------------- decisions

  const ALLOW = new Tagged("allow"), ASK = new Tagged("ask"), DENY = new Tagged("deny");
  const RANK = { allow: 0, ask: 1, deny: 2 };
  const NAMES = ["allow", "ask", "deny"];

  /* A policy's answer -> "allow" | "ask" | "deny". Anything that isn't exactly one of the three (another tag, a
     payload, a string from Lisse, an error) is deny: policies fail closed. */
  function decision_name(v) {
    if (v instanceof Tagged && v.value === NOPAY && Object.prototype.hasOwnProperty.call(RANK, v.tag)) return v.tag;
    return "deny";
  }

  /* The intersection of decisions: deny wins, then ask, then allow (GROVY_PLAN §8). */
  function intersect(...names) {
    let r = 0;
    for (const n of names) r = Math.max(r, RANK[n]);
    return NAMES[r];
  }

  // ---------------------------------------------------------------------------------------------------- contexts

  /* An execution context: who a computation runs for, the administrator's policy, and how elevation is approved.
     Opaque to Lisse: no Lisse value holds one, and none can be decoded (spec/extension.md E2). Made by
     `Runtime.create_context` (administrative). `set_policy` replaces the policy (revocation: it applies from the
     next decision, to handles already handed out too). */
  class Context {
    constructor(runtime, principal, policy, approve = null) {
      if (typeof principal !== "string" || !principal) throw new TypeError("a context's principal is a non-empty string");
      if (approve !== null && approve !== undefined && typeof approve !== "function")
        throw new TypeError("approve is a function (request -> boolean) or null (elevation is never approved)");
      this._runtime = runtime;
      this.principal = principal;
      this.approve = approve === undefined ? null : approve;
      this.set_policy(policy);
    }

    set_policy(policy) {
      _check_policy(policy);
      this._policy = policy;
    }

    get policy() { return this._policy; }

    toString() { return `<context ${this.principal}>`; }
  }

  function _check_policy(p) {
    if (!(L.stdlib.is_fn(p) || typeof p === "function"))
      throw new TypeError("a policy is a Lisse function or a JavaScript function: request -> allow | ask | deny");
  }

  /* One policy's decision on a request (a Lisse record), failing closed: a fault, an exception, or an answer that
     isn't a Decision is deny. Fatal faults (cancelled, ...) still stop the execution. */
  function evaluate_policy(machine, policy, request) {
    let out;
    try {
      if (typeof policy === "function") {                     // the administrator's JavaScript policy
        out = policy(request);
        if (H.is_thenable(out)) out.then(undefined, () => {});    // a promise is no Decision: deny, never unhandled
        if (typeof out === "string" && Object.prototype.hasOwnProperty.call(RANK, out)) out = new Tagged(out);
      } else out = machine.call(policy, [request]);
    } catch (f) {
      if (f instanceof Fault && f.fatal) throw f;
      return "deny";
    }
    return decision_name(out);
  }

  // ------------------------------------------------------------------------------------------------ live handles

  /* A live, host-local value (a promise, a watch, a stream): identity, no structure, never encoded (encoding one is
     the fault unencodable). Equal only to itself. */
  class Handle {
    equal_parts(other) { return other === this ? [] : false; }

    toString() { return `<${this.DESCRIBE.toLowerCase()}>`; }
  }
  Handle.prototype.KIND = "handle";
  Handle.prototype.DESCRIBE = "Handle";

  /* Binary data (immutable): a Uint8Array of its own. Lisse code mostly passes it along; providers move bulk data
     natively. */
  class Bytes {
    constructor(data) {
      if (data instanceof Bytes) data = data.data;
      if (!(data instanceof Uint8Array)) throw new TypeError("Bytes are made from a Uint8Array");
      this.data = Uint8Array.from(data);
      Object.freeze(this);
    }

    equal_parts(other) {
      const a = this.data, b = other.data;
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
      return [];
    }

    toString() { return `<bytes ${this.data.length}>`; }
  }
  Bytes.prototype.KIND = "bytes";
  Bytes.prototype.DESCRIBE = "Bytes";

  function is_raw(x) { return x instanceof Uint8Array; }     // Python's bytes/bytearray

  /* One eventual outcome: ok (a value), err (a fault) or cancelled; settled at most once. Observation (await,
     poll) is the Lisse side's; settlement is the runtime's (the task). Exported as `Promise`, like Python's. */
  class TaskPromise extends Handle {
    constructor(execution) {
      super();
      this.execution = execution;
      this.task = null;
      this.outcome = null;    // ["ok", v] ["err", f] ["cancelled"]
    }

    settle(outcome) {
      if (this.outcome === null) this.outcome = outcome;
    }
  }
  TaskPromise.prototype.DESCRIBE = "Promise";

  /* The publishing side of a Watch (held by a provider): a current value and a revision that grows with every
     change. Watchers see the latest value (changes may be coalesced); `publish` never blocks. */
  class Cell {
    constructor(value = null) {
      this.value = value;
      this.revision = 0;
      this._waiters = [];
    }

    publish(value) {
      this.value = value;
      this.revision += 1;
      const waiters = this._waiters;
      this._waiters = [];
      for (const w of waiters) w();
    }

    /* A promise resolved once the revision is past `after`; .cancel() withdraws it (it never settles then). */
    changed(after) {
      let wake = null;
      const p = new Promise(resolve => {
        const check = () => {
          if (this.revision > after) resolve();
          else {
            wake = check;
            this._waiters.push(check);
          }
        };
        check();
      });
      p.cancel = () => {
        const i = this._waiters.indexOf(wake);
        if (i >= 0) this._waiters.splice(i, 1);
      };
      return p;
    }
  }

  /* A watch handed to a computation: a cell, and the authorization it was obtained under (re-decided at every
     delivery: revocation and ended elevation stop it). */
  class Watch extends Handle {
    constructor(cell, auth = null) {
      super();
      this.cell = cell;
      this.auth = auth;
      this.closed = false;
    }
  }
  Watch.prototype.DESCRIBE = "Watch";

  /* A provider's readable stream: `read()` gives the next item (a Lisse value, Bytes, or a Uint8Array) or `END`, or
     a Promise of one. `close()` releases it. Demand-driven: nothing is read until asked for. */
  class Reader {
    read() { throw new Error("Reader.read is not implemented"); }

    close() { return null; }
  }

  /* A provider's writable stream: `write(item)`, `close()`; either may return a Promise. */
  /* A provider's writable stream: write(item), close() (finish: commit what was written), abort() (release without
     committing: called instead of close for a writer its execution ended without closing, as when a copy failed
     half-way); any may return a Promise. */
  class Writer {
    write(item) { throw new Error("Writer.write is not implemented"); }

    close() { return null; }

    abort() { return null; }
  }

  const END = Object.freeze({ toString() { return "<end>"; } });

  /* A retained byte stream (a provider's): appended data, of which the last `retain` bytes are kept. Readers start
     at an offset and read {offset, data} items; data dropped before a reader got to it is reported as an item
     #gap({from, to}), never skipped silently. A following reader waits for appended data instead of ending. */
  class RetainedLog {
    constructor(retain = 1 << 20) {
      if (!Number.isSafeInteger(retain) || retain < 1) throw new RangeError("retain is a positive integer (bytes)");
      this.retain = retain;
      this.buf = new Uint8Array(0);
      this.start = 0;
      this.closed = false;
      this._waiters = [];
    }

    get end() { return this.start + this.buf.length; }

    append(data) {
      if (data instanceof Bytes) data = data.data;
      if (!(data instanceof Uint8Array)) throw new TypeError("a retained log appends a Uint8Array");
      let buf = new Uint8Array(this.buf.length + data.length);
      buf.set(this.buf, 0);
      buf.set(data, this.buf.length);
      const over = buf.length - this.retain;
      if (over > 0) {
        buf = buf.slice(over);
        this.start += over;
      }
      this.buf = buf;
      this._wake();
    }

    /* No more data: following readers end once they have read everything. */
    close() {
      this.closed = true;
      this._wake();
    }

    _wake() {
      const waiters = this._waiters;
      this._waiters = [];
      for (const w of waiters) w();
    }

    _more(pos) {
      let wake = null;
      const p = new Promise(resolve => {
        const check = () => {
          if (pos < this.end || this.closed) resolve();
          else {
            wake = check;
            this._waiters.push(check);
          }
        };
        check();
      });
      p.cancel = () => {
        const i = this._waiters.indexOf(wake);
        if (i >= 0) this._waiters.splice(i, 1);
      };
      return p;
    }

    /* {start, end}: the offsets of the oldest retained byte and of the next byte to be appended (what
       std.stream:Retained's bounds() gives). */
    bounds() { return new Map([["end", this.end], ["start", this.start]]); }

    /* A Reader from offset (default: the oldest retained byte). */
    reader(offset = null, follow = false, chunk = 65536) {
      return new _RetainedReader(this, offset === null || offset === undefined ? this.start : offset, follow, chunk);
    }
  }

  class _RetainedReader extends Reader {
    constructor(log, pos, follow, chunk) {
      super();
      if (!Number.isSafeInteger(pos) || pos < 0) throw new Fault("arg", "a retained stream's offset is a non-negative Int");
      this.log = log;
      this.pos = pos;
      this.follow = follow;
      this.chunk = chunk;
    }

    _next() {
      const log = this.log;
      if (this.pos < log.start) {
        const gap = new Tagged("gap", new Map([["from", this.pos], ["to", log.start]]));
        this.pos = log.start;
        return gap;
      }
      if (this.pos < log.end) {
        const i = this.pos - log.start;
        const data = log.buf.slice(i, i + this.chunk);
        const item = new Map([["data", new Bytes(data)], ["offset", this.pos]]);
        this.pos += data.length;
        return item;
      }
      return null;
    }

    read() {
      const x = this._next();
      if (x !== null) return x;
      if (!this.follow || this.log.closed) return END;
      let waiting = null;
      const wait = async () => {
        while (true) {
          waiting = this.log._more(this.pos);
          await waiting;
          const y = this._next();
          if (y !== null) return y;
          if (this.log.closed) return END;
        }
      };
      const p = wait();
      p.cancel = () => { if (waiting !== null) waiting.cancel(); };
      return p;
    }
  }

  /* A live stream end handed to a computation, with the authorization it was obtained under and its lifetime
     (closed when the execution ends). */
  class StreamHandle extends Handle {
    constructor(end, auth = null, direction = "reader") {
      super();
      this.end = end;
      this.auth = auth;
      this.closed = false;
      this.direction = direction;
    }
  }
  StreamHandle.prototype.DESCRIBE = "Stream";

  // ------------------------------------------------------------------------------------------ operation metadata

  /* What the runtime knows of an operation besides its Command: who provides it, what it does (action), which
     arguments name the resources it targets, whether it is a domain operation, and its handler. */
  class Operation {
    constructor(name, provider, action, targets, domain, handler, command, version = "", doc = "", local = null) {
      this.name = name;
      this.provider = provider;
      this.action = action;
      this.targets = Object.freeze(Array.from(targets));
      this.domain = domain;
      this.handler = handler;
      this.command = command;
      this.version = version;
      this.doc = doc;
      this.local = local;       // the name inside its provider
    }
  }

  /* The authorization a live handle was obtained under: re-decided at each use. */
  class Auth {
    constructor(op, args, state, context) {
      this.op = op;
      this.args = args;
      this.state = state;
      this.context = context;
    }
  }

  // ------------------------------------------------------------------------------------------------------ the SDK

  /* A provider: a native library's operations, resource types and interface implementations, registered with a
     runtime by the administrator (`runtime.register(provider)`). id is a stable identity ("org.example.files");
     namespace is where its operations appear in Lisse (default: the id's last segment).

       const files = new Provider("org.example.files", {namespace: "files"});
       files.effect("read", {input: {"$type": ...}, output: {"$type": "Str"},
                             authorization: {action: "content.read", target: "of"}},
                    (ctx, args) => read(args.get("of").ref));
       files.resource_type("File", {canonicalize: path => normalize(path)});
       files.implements("File", "std.content:Readable", {get: "read"});
  */
  class Provider {
    constructor(id, { namespace = null, version = "0" } = {}) {
      if (typeof id !== "string" || !id) throw new TypeError("a provider id is a non-empty string");
      this.id = id;
      this.version = version;
      this.namespace = namespace !== null && namespace !== undefined ? namespace : id.split(".").pop();
      this.effects = new Map();          // local name -> {input, output, action, targets, domain, handler, doc}
      this.pures = new Map();            // local name -> {input, output, handler, doc}
      this.resource_types = new Map();   // name -> {canonicalize, interfaces}
      this.implementations = [];         // [resource_type, interface_id, Map {op: local name}]
      this.composites = new Map();       // name -> a Lisse function's source text (or its canonical AST)
    }

    /* An operation whose calls build Extensions; handler(ctx, args) runs only when an execution reaches the
       invocation and the context allows it (args: a Map). authorization: {action, target: arg name or a list of
       them}. domain: true marks a domain operation (it receives ctx.allows to restrict itself). With no handler,
       returns a function taking it. */
    effect(name, { input = new Map(), output = T.ANY, authorization = null, domain = false, doc = "" } = {},
      handler = null) {
      if (handler === null || handler === undefined)
        return fn => (this.effect(name, { input, output, authorization, domain, doc }, fn), fn);
      if (typeof handler !== "function") throw new TypeError("a handler is a function");
      const n = name || handler.name;
      const auth = authorization || {};
      let targets = rec_get(auth, "target");
      targets = targets === undefined ? [] : typeof targets === "string" ? [targets] : Array.from(targets);
      const action = rec_get(auth, "action");
      this._new(n);
      this.effects.set(n, { input, output, action: action !== undefined ? action : `${this.id}/${n}`, targets,
        domain: !!domain, handler, doc });
      return handler;
    }

    /* A pure native function, run during ordinary evaluation: handler(args) -> data (args: a Map). The provider
       promises it has no effect (installed providers are trusted to keep it). */
    pure(name, { input = new Map(), output = T.ANY, doc = "" } = {}, handler = null) {
      if (handler === null || handler === undefined) return fn => (this.pure(name, { input, output, doc }, fn), fn);
      if (typeof handler !== "function") throw new TypeError("a handler is a function");
      const n = name || handler.name;
      this._new(n);
      this.pures.set(n, { input, output, handler, doc });
      return handler;
    }

    /* A resource type this provider defines. canonicalize(id) -> the canonical id (throw to refuse it): what
       policies see and handlers receive, so `a/../b` and `b` can't be told apart by mistake. */
    resource_type(name, { canonicalize = null, interfaces = [] } = {}) {
      if (typeof name !== "string" || !name) throw new TypeError("a resource type is a non-empty string");
      this.resource_types.set(name, { canonicalize, interfaces: Array.from(interfaces) });
    }

    /* Register an implementation of interface (its stable id, "std.content:Readable") for resource_type, which may
       be another provider's: operations maps the interface's operation names to this provider's. */
    implements(resource_type, iface, operations) {
      if (typeof iface !== "string" || !iface) throw new TypeError("an interface is named by its stable id (a non-empty string)");
      const ops = new Map();
      for (const k of rec_keys(operations)) ops.set(k, rec_get(operations, k));
      this.implementations.push([resource_type, iface, ops]);
    }

    _new(n) {
      if (this.effects.has(n) || this.pures.has(n)) throw new Error(`${this.id}: ${JSON.stringify(n)} is already declared`);
    }
  }

  /* What a handler receives (trusted, from the runtime, never from the caller): the principal, the operation,
     `allows(action, ref)` for a domain operation to restrict itself to the authorized domain, and `cancelled`. */
  class EffectContext {
    constructor(runtime, execution, op, state) {
      this._rt = runtime;
      this._exec = execution;
      this._op = op;
      this._state = state;
      this.principal = execution.context instanceof Context ? execution.context.principal : null;
      this.operation = op.name;
    }

    /* Would the current context allow `action` on resource `ref` (a RefValue or [type, id])? A reference to a
       resource type of another provider is canonicalized first (anything that can't be validated is refused); a
       provider's own references are taken as it gives them. */
    allows(action, ref, args = null) {
      const RefValue = L.host.RefValue;
      if (!(ref instanceof RefValue)) ref = new RefValue(ref[0], ref[1]);
      const rtypes = this._rt.rtypes;
      try {
        const own = rtypes.has(ref.type) && rtypes.get(ref.type)[0] === this._op.provider;
        ref = own ? ref : this._rt._canonical(ref);
        if (own && !rtypes.has(ref.type)) return false;
      } catch (f) {
        if (f instanceof Fault) return false;
        throw f;
      }
      const d = this._rt._decide(this._exec, this._state, this._op, args !== null ? args : new Map(), [ref], action);
      return d === "allow";
    }

    get cancelled() { return this._exec.done; }
  }

  // ------------------------------------------------------------------------------------------------ executions

  /* One run of `execute`: its context, its effect budget, its tasks and live handles (all ended with it). */
  class Execution {
    constructor(context, max_effects) {
      this.context = context;
      this.count = 0;
      this.max = max_effects;
      this.tasks = [];
      this.handles = [];
      this.done = false;
      this.is_async = false;
    }

    own(h) {
      this.handles.push(h);
      return h;
    }
  }

  // -------------------------------------------------------------------------------------------------- registry

  /* Interface implementations: (interface id, resource type) -> [[provider id, Map {op: operation name}]], and the
     administrator's preferences where there are several. Keys are [iface, rtype] pairs, held as JSON text. */
  class Registry {
    constructor() {
      this.impls = new Map();
      this.prefer = new Map();
    }

    add(iface, rtype, provider, ops) {
      const k = JSON.stringify([iface, rtype]);
      if (!this.impls.has(k)) this.impls.set(k, []);
      this.impls.get(k).push([provider, ops]);
    }

    find(iface, rtype) {
      const k = JSON.stringify([iface, rtype]);
      let cands = this.impls.get(k) || [];
      if (cands.length > 1) {
        const want = this.prefer.get(k);
        cands = cands.filter(c => c[0] === want);
        if (cands.length !== 1)
          throw new Fault("ambiguous", `several implementations of ${iface} for ${rtype} and no preference ` +
            "(the administrator chooses one with runtime.prefer)");
      }
      return cands.length ? cands[0] : null;
    }

    all_of(iface) {
      const cmp = L.values.cp_compare;
      const keys = Array.from(this.impls.keys()).map(k => JSON.parse(k));
      keys.sort((a, b) => cmp(a[0], b[0]) || cmp(a[1], b[1]));
      const out = [];
      for (const [i, r] of keys) {
        if (i !== iface) continue;
        const cands = Array.from(this.impls.get(JSON.stringify([i, r])));
        cands.sort((a, b) => cmp(a[0], b[0]));      // stable, as Python's sorted by provider id
        for (const [p, ops] of cands) out.push([r, p, ops]);
      }
      return out;
    }
  }

  L.extension = { ALLOW, ASK, DENY, RANK, NAMES, decision_name, intersect, Context, _check_policy, evaluate_policy,
    Handle, Bytes, is_raw, Promise: TaskPromise, TaskPromise, Cell, Watch, Reader, Writer, END, RetainedLog,
    _RetainedReader, StreamHandle, Operation, Auth, Provider, EffectContext, Execution, Registry, is_rec };
})();
