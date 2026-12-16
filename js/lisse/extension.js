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
      this.closed = false;
      this.grant = null;        // [provider id, operation] for a provider's authority (runtime.grant)
      this.set_policy(policy);
    }

    /* End the context (administrative): its context-lifetime handles are released, later executions refused. */
    close() {
      if (!this.closed) {
        this.closed = true;
        this._runtime._close_context(this);
      }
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
  // failed: what a failing policy (a fault, or an answer that isn't a decision) gives: deny, or for a caller that must
  // tell a failure from a refusal (ux.availability) "failed"
  function evaluate_policy(machine, policy, request, failed = "deny") {
    let out;
    try {
      if (typeof policy === "function") {                     // the administrator's JavaScript policy
        out = policy(request);
        if (H.is_thenable(out)) out.then(undefined, () => {});    // a promise is no Decision: deny, never unhandled
        if (typeof out === "string" && Object.prototype.hasOwnProperty.call(RANK, out)) out = new Tagged(out);
      } else out = machine.call(policy, [request]);
    } catch (f) {
      if (f instanceof Fault && f.fatal) throw f;
      return failed;
    }
    const d = decision_name(out);
    return d === "deny" && !(out instanceof Tagged && out.tag === "deny" && out.value === NOPAY) ? failed : d;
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

    release() {
      const f = this.cell.on_release;
      if (typeof f === "function") {
        try {
          f();
        } catch (e) { /* released anyway */ }
      }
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
    constructor(name, provider, action, targets, domain, handler, command, version = "", doc = "", local = null,
      readonly = false) {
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
      this.readonly = !!readonly;   // declared by its provider: it changes nothing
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
      this.composites = new Map();       // name -> a Lisse function's source text (or its AST, or a function), or a
                                         // declaration {source, input, output, readonly, action, doc}: composite
      this.conversions = [];             // {to: type, source: interface id or type}
      this.implementations_any = [];     // [source interface, interface id, Map {op: local name}]: implements_any
    }

    /* An operation whose calls build Extensions; handler(ctx, args) runs only when an execution reaches the
       invocation and the context allows it (args: a Map). authorization: {action, target: arg name or a list of
       them}. domain: true marks a domain operation (it receives ctx.allows to restrict itself). readonly: true
       declares that it changes nothing (policies see request.readonly; experiences read only such operations,
       spec/ux.md §1). With no handler,
       returns a function taking it. */
    effect(name, { input = new Map(), output = T.ANY, authorization = null, domain = false, readonly = false,
      doc = "" } = {}, handler = null) {
      if (handler === null || handler === undefined)
        return fn => (this.effect(name, { input, output, authorization, domain, readonly, doc }, fn), fn);
      if (typeof handler !== "function") throw new TypeError("a handler is a function");
      const n = name || handler.name;
      const auth = authorization || {};
      let targets = rec_get(auth, "target");
      targets = targets === undefined ? [] : typeof targets === "string" ? [targets] : Array.from(targets);
      const action = rec_get(auth, "action");
      this._new(n);
      this.effects.set(n, { input, output, action: action !== undefined ? action : `${this.id}/${n}`, targets,
        domain: !!domain, readonly: !!readonly, handler, doc });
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

    /* A resource type this provider defines (spec/composition.md §1-§2). canonicalize(id) -> the canonical id
       (throw to refuse it): what policies see and handlers receive, so `a/../b` and `b` can't be told apart by
       mistake; ids may be structured (their nested references arrive canonical). parent(canonical id) -> a
       RefValue or null: the location containing it (pure and cheap, like canonicalize). runtime: true: references
       of this type exist only while the host's handle table has them (made by this provider's results);
       release(id) is called when one's lifetime ends. identity: "location" | "object" | "content". */
    resource_type(name, { canonicalize = null, interfaces = [], parent = null, runtime = false, release = null,
      identity = "location" } = {}) {
      if (typeof name !== "string" || !name) throw new TypeError("a resource type is a non-empty string");
      if (!["location", "object", "content"].includes(identity))
        throw new RangeError("identity is 'location', 'object' or 'content'");
      this.resource_types.set(name, { canonicalize, interfaces: Array.from(interfaces), parent, runtime: !!runtime,
        release, identity });
    }

    /* Declare that any reference whose type is (or implements the interface) `source` converts to a reference of
       this provider's type `to`: ref(to, {of: r}) (spec/composition.md §1.5). */
    conversion(to, source) {
      if (typeof to !== "string" || !to || typeof source !== "string" || !source)
        throw new TypeError("conversion(to, source): a resource type and an interface id (or a type)");
      this.conversions.push({ to, source });
    }

    /* Register an implementation of interface (its stable id, "std.content:Readable") for resource_type, which may
       be another provider's: operations maps the interface's operation names to this provider's. */
    implements(resource_type, iface, operations) {
      if (typeof iface !== "string" || !iface) throw new TypeError("an interface is named by its stable id (a non-empty string)");
      const ops = new Map();
      for (const k of rec_keys(operations)) ops.set(k, rec_get(operations, k));
      this.implementations.push([resource_type, iface, ops]);
    }

    /* Register an implementation of interface for every resource type whose domain includes the interface `source`
       (declared by its provider or implemented explicitly), whoever provides it (spec/extension.md §4.1): an
       explicit implementation of interface for a type takes precedence over this one. */
    implements_any(source, iface, operations) {
      for (const [x, what] of [[source, "the source interface"], [iface, "an interface"]])
        if (typeof x !== "string" || !x) throw new TypeError(`${what} is named by its stable id (a non-empty string)`);
      const ops = new Map();
      for (const k of rec_keys(operations)) ops.set(k, rec_get(operations, k));
      this.implementations_any.push([source, iface, ops]);
    }

    /* A composite operation (spec/extension.md §4.2): a Lisse function of one record, `source` (text, its AST or a
       function), run in the runtime's environment with this provider's `extension.as_provider`. input/output
       (types, optional) are checked as an effect's are (output: the result of the Extension it returns). readonly:
       true declares that it changes nothing. action: what a restriction sees (default "<provider id>/<name>"). */
    composite(name, source, { input = null, output = null, readonly = false, action = null, doc = "" } = {}) {
      this._new(name);
      this.composites.set(name, { source, input, output, readonly: !!readonly, action, doc });
    }

    _new(n) {
      if (this.effects.has(n) || this.pures.has(n) || (this.composites && this.composites.has(n)))
        throw new Error(`${this.id}: ${JSON.stringify(n)} is already declared`);
    }
  }

  /* A composite's declaration {source, input, output, readonly, action, doc}, from its source alone (text, AST or
     function) or a declaration (provider.composite's form: a plain object or Map with `source`). */
  function composite_decl(p, name, c) {
    const FIELDS = ["source", "input", "output", "readonly", "action", "doc", "name"];
    let d;
    const isdecl = (c instanceof Map && c.has("source")) ||
      (c !== null && typeof c === "object" && !Array.isArray(c) && !(c instanceof Map) &&
       Object.prototype.hasOwnProperty.call(c, "source"));
    if (isdecl) {
      const get = k => { const v = c instanceof Map ? c.get(k) : c[k]; return v === undefined ? null : v; };
      const keys = c instanceof Map ? Array.from(c.keys()) : Object.keys(c);
      const unknown = keys.filter(k => !FIELDS.includes(k));
      if (unknown.length) throw new Error(`${p.id}: composite ${JSON.stringify(name)}: unknown fields ${unknown.sort().join(", ")}`);
      d = { source: get("source"), input: get("input"), output: get("output"), readonly: get("readonly") === true,
        action: get("action"), doc: get("doc") || "" };
    } else {
      d = { source: c, input: null, output: null, readonly: false, action: null, doc: "" };
    }
    if (d.action !== null && !(typeof d.action === "string" && d.action))
      throw new Error(`${p.id}: composite ${JSON.stringify(name)}: action is a non-empty string`);
    if (typeof d.doc !== "string") throw new Error(`${p.id}: composite ${JSON.stringify(name)}: doc is a string`);
    if (d.action === null) d.action = `${p.id}/${name}`;
    return d;
  }

  /* A provider written in Lisse (spec/extension.md §4.3): its operations are composites, the functions a Lisse module
     exports. module: a module name the runtime's loader resolves; or source: a module's text (`let f = ...; ...`),
     evaluated once per composite (each has its own lexical extension.as_provider). exports: names, or {name:
     {input?, output?, readonly?, action?, doc?}}; every operation named by implements/implements_any is offered too.
     readonly: names declared read-only. implements: [[type, interface, {method: name}]]; implements_any: [[source
     interface, interface, {method: name}]].

       const p = new Lisse.LisseProvider("org.example.search", { namespace: "search", module: "indexing",
         implements: [["File", "std.search:Searchable", { search: "search" }]] });
  */
  class LisseProvider extends Provider {
    constructor(id, { namespace = null, source = null, module = null, exports = [], implements: impls = [],
      implements_any = [], readonly = [], version = "0" } = {}) {
      super(id, { namespace, version });
      if ((source === null) === (module === null))
        throw new TypeError("LisseProvider: give exactly one of source (a module's text) and module (its name)");
      if (module !== null && !(typeof module === "string" && module)) throw new TypeError("LisseProvider: module is a module name");
      if (source !== null && typeof source !== "string") throw new TypeError("LisseProvider: source is a module's text");
      const decls = new Map();
      if (Array.isArray(exports)) for (const n of exports) decls.set(n, {});
      else for (const k of rec_keys(exports)) decls.set(k, rec_get(exports, k));
      for (const [r, i, ops] of impls) {
        this.implements(r, i, ops);
        for (const n of this.implementations[this.implementations.length - 1][2].values())
          if (!decls.has(n)) decls.set(n, {});
      }
      for (const [src, i, ops] of implements_any) {
        this.implements_any(src, i, ops);
        for (const n of this.implementations_any[this.implementations_any.length - 1][2].values())
          if (!decls.has(n)) decls.set(n, {});
      }
      const ro = typeof readonly === "string" ? [readonly] : Array.from(readonly);
      for (const n of ro)
        if (!decls.has(n)) throw new Error(`LisseProvider: ${JSON.stringify(n)} is declared read-only but not offered`);
      const body = source !== null ? L.parser.parse_module(source) : null;
      for (const n of Array.from(decls.keys()).sort()) {
        if (typeof n !== "string" || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(n))
          throw new Error(`LisseProvider: ${JSON.stringify(n)} is not an exported name`);
        const d = decls.get(n) || {};
        const opt = {};
        for (const k of rec_keys(d)) opt[k] = rec_get(d, k);
        if (ro.includes(n)) opt.readonly = true;
        this.composite(n, module !== null ? `${module}.${n}` : ["get", body, ["quote", n]], opt);
      }
    }
  }

  /* What a handler receives (trusted, from the runtime, never from the caller): the principal, the operation,
     `allows(action, ref)` for a domain operation to restrict itself (and for secondary accesses, with `via`),
     `cancelled`, and the composition API (spec/composition.md §3): `invoke`, `resolve`, `call`, `discover`,
     `convert`, host streams (`read`, `write`, `close`, `abort`, `pipe`) and watches (`snapshot`, `next`).

     Every call is an invocation of the same execution, decided by the host under `authority`: "caller" (default:
     the running invocation's own authority), "provider" (the administrator's grant for this operation only:
     runtime.grant) or {restrict: {actions: [glob], resources: [Ref], under: [Ref]}} (the caller's authority and
     that grant). Under execute_async any of them may give a Promise (an asynchronous handler awaits it). Arguments
     are a Map or a plain object; results are Lisse values (records as Maps), a live stream as its StreamHandle. */
  class EffectContext {
    constructor(runtime, execution, op, state) {
      this._rt = runtime;
      this._exec = execution;
      this._op = op;
      this._state = state;
      const ctx = state !== null && state !== undefined && state.authority !== null ? state.authority : execution.context;
      this.principal = ctx instanceof Context ? ctx.principal : (typeof ctx === "string" ? ctx : null);
      this.operation = op.name;
    }

    // authorization -----------------------------------------------------------------------------------------------

    /* Would the current authority allow `action` on resource `ref` (a RefValue or [type, id])? A reference to a
       resource type of another provider is canonicalized first (anything that can't be validated is refused); a
       provider's own references are taken as it gives them. `via` (references the operation went through) makes
       it a secondary access (spec/composition.md §4.4). */
    allows(action, ref, args = null, { via = null, authority = "caller" } = {}) {
      return this._rt._ctx_allows(this, action, ref, args, via, authority);
    }

    allows_each(action, rtype, ids, { via = null, authority = "caller" } = {}) {
      return Array.from(ids, i => this.allows(action, [rtype, i], null, { via, authority }));
    }

    get cancelled() { return this._exec.done; }

    // composition -------------------------------------------------------------------------------------------------

    /* Invoke any operation (its full name, "ns.op"), as the program would: decided, with this invocation in its
       provenance. Gives a Lisse value (host copy), a RefValue, Bytes, a StreamHandle (a live stream) or a Watch. */
    invoke(operation, args = null, authority = "caller") {
      return this._rt._nested_invoke(this, operation, _args(args), authority);
    }

    /* The implementation of `iface` for `ref`: Map {name: Map {operation: full name, bind: Map {arg: ref}}} (invoke
       one with its bind merged into the arguments, or use `call`). */
    resolve(iface, ref) { return this._rt._nested_resolve(this, iface, ref); }

    /* resolve + invoke one operation of the implementation, bound to ref. */
    call(iface, ref, name, args = null, authority = "caller") {
      const d = this.resolve(iface, ref);
      if (!d.has(name))
        throw new Fault("no_implementation", `${iface} for ${ref && ref.type !== undefined ? ref.type : "?"} has no ${name}`);
      const full = new Map(d.get(name).get("bind"));
      for (const [k, v] of _args(args)) full.set(k, v);
      return this.invoke(d.get(name).get("operation"), full, authority);
    }

    discover(iface, args = null) { return this._rt._nested_discover(this, iface, _args(args)); }

    convert(ref, to) {
      if (typeof to === "string") {     // its own short name names its own type (spec/extension.md §5.1)
        const own = this._rt.names.local.get(this._op.provider);
        if (own && own.has(to)) to = own.get(to);
      }
      return this._rt._nested_std(this, "resource.convert", new Map([["ref", ref], ["to", to]]));
    }

    /* The next item of a host stream (a StreamHandle or a stream dictionary), or END. */
    read(stream) { return this._rt._nested_stream(this, "read", stream); }

    write(stream, item) { return this._rt._nested_stream(this, "write", stream, item); }

    close(stream) { return this._rt._nested_stream(this, "close", stream); }

    abort(stream) { return this._rt._nested_stream(this, "abort", stream); }

    /* Copy a host reader into a host writer on the host side (decided per item; closes both); gives the count. */
    pipe(source, sink) { return this._rt._nested_stream(this, "pipe", source, sink); }

    snapshot(watch) { return this._rt._nested_watch(this, watch, null); }

    next(watch, after) { return this._rt._nested_watch(this, watch, after); }
  }

  function _args(a) {
    if (a === null || a === undefined) return new Map();
    if (!is_rec(a)) throw new Fault("type", "the arguments are a record (a Map or a plain object)");
    return new Map(rec_keys(a).map(k => [k, rec_get(a, k)]));
  }

  /* f(r) now, or after awaiting r. */
  function _then(r, f) {
    if (H.is_thenable(r)) return Promise.resolve(r).then(f);
    return f(r);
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
      this.imported = [];       // live handles of other executions imported here (handle.import)
      this.used = new Set();    // the providers whose operations it invoked (unregister refuses them meanwhile)
      this.rt = null;
    }

    own(h) {
      this.handles.push(h);
      return h;
    }

    /* May this execution use live handle h (made here, or imported)? */
    sees(h) { return this.handles.includes(h) || this.imported.includes(h); }
  }

  // -------------------------------------------------------------------------------------------------- registry

  /* Interface implementations: (interface id, resource type) -> [[provider id, Map {op: operation name}]], and the
     administrator's preferences where there are several. Keys are [iface, rtype] pairs, held as JSON text. */
  class Registry {
    constructor() {
      this.impls = new Map();
      this.prefer = new Map();
      this.names = null;          // the runtime's resource type names (TypeNames): preferences under any spelling
    }

    /* The administrator's choice for (key, canonical type rtype), however `prefer` spelled the type. */
    preferred(key, rtype) {
      for (const s of this.names !== null ? this.names.spellings(rtype) : [rtype]) {
        const k = JSON.stringify([key, s]);
        if (this.prefer.has(k)) return this.prefer.get(k);
      }
      return undefined;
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
        const want = this.preferred(iface, rtype);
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
    _RetainedReader, StreamHandle, Operation, Auth, Provider, LisseProvider, composite_decl, EffectContext, Execution, Registry, is_rec, _then };
})();
