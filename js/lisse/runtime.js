/* The embedding API (spec/embedding.md). Port of lisse/runtime.py (no `parse`/`run`: the parser is Python-only).
 *
 *   const { Runtime, Host } = require("./js/lisse.js");
 *   const host = new Host({authorize: call => call.context === "alice"});
 *   host.command("files.read", inputType, outputType, call => read(call.args.get("path")));
 *   const rt = new Runtime(host);
 *   const plan = rt.evaluate(canonicalAst);          // performs nothing
 *   rt.inspect(plan);                                // Map {known: [...], dynamic: true}
 *   rt.execute(plan, "alice");                       // runs it: every invocation authorized for "alice"
 *   await rt.execute_async(plan, "alice");           // the same, awaiting handlers that return promises
 *
 * Values handed back are Lisse values (records are Maps), copies as in Python (to_host).
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, cp_compare, well_formed, FATAL } = L.values;
  const { Env } = L.machine;
  const T = L.types;
  const { steps, Invocation, from_host, to_host, H } = L.plans;
  const { Host, HostCall } = L.host;
  const { is_rec, rec_keys, rec_has, rec_get, is_thenable, js_type, lib_has, lib_get } = H;

  /* new Runtime(host = null, {poll, modules} = {}). host: a Host (or null: no commands); its environment
     (namespaces, domain) is read once, here. modules: a loader, name -> module envelope | null (spec/modules.md),
     e.g. new DictLoader({...}). */
  class Runtime {
    constructor(host = null, { poll = null, modules = null } = {}) {
      if (host !== null && host !== undefined && !(host instanceof Host)) throw new TypeError("host must be a Lisse Host");
      this.host = host === undefined ? null : host;
      this.poll = poll;
      this._env = this.host !== null ? this.host.values() : new Map();
      this.machine = L.init.machine(this._env, poll);
      this.modules = modules === null || modules === undefined ? null
        : new L.modules.Modules(modules, name => this._reserved(name), (e, b) => this._eval_module(e, b), poll);
    }

    _reserved(name) { return this._env.has(name) || lib_has(name) || name.startsWith("lisse:"); }

    _eval_module(e, bindings) {
      return this.machine.run(e, bindings.size ? new Env(bindings, this.machine.globals, true) : null);
    }

    /* The record of module `name` (loading it, and what it needs, once per runtime). Fault module if it can't be
       found or loaded (a module above it, as `a` is for `a.b`, is a conflict, as in a program reading `a.b.x`). */
    load_module(name) {
      const { valid_name, module_fault } = L.modules;
      if (this.modules === null) throw module_fault("this runtime has no module loader");
      if (!valid_name(name) || this._reserved(name.split(".")[0]))
        throw module_fault(`not a module name: ${JSON.stringify(String(name).slice(0, 100))}`);
      return to_host(this.modules.module(name), this.poll);
    }

    /* Map {name: [module names it reads]} for the modules loaded so far. */
    module_dependencies() {
      const out = new Map();
      if (this.modules !== null) for (const [k, v] of this.modules.deps) out.set(k, Array.from(v));
      return out;
    }

    // ----------------------------------------------------------------------------------------------- pure steps

    /* Evaluate a canonical expression. Pure: a plan it produces is only a description. values: extra free names
       (Lisse values), a Map or a plain object. */
    evaluate(expr, values = null) {
      const { prepare, CoreError } = L.core;
      let e;
      try {
        e = prepare(expr);
      } catch (ex) {
        if (ex instanceof CoreError) throw new Fault("bad_core", ex.message);
        throw ex;
      }
      const bind = new Map();
      if (values !== null && values !== undefined && (values instanceof Map ? values.size : Object.keys(values).length)) {
        const ks = rec_keys(values);
        if (!ks.every(k => typeof k === "string" && k)) throw new Fault("arg", "value names are non-empty strings");
        const clash = ks.filter(k => lib_has(k) || k.startsWith("lisse:")).sort(cp_compare);
        if (clash.length) throw new Fault("arg", `values can't redefine standard names: ${clash.slice(0, 5).join(", ")}`);
        for (const k of ks) bind.set(k, rec_get(values, k));
      }
      if (this.modules !== null) {
        const [plans, needed] = this.modules.plan(e, bind);
        this.modules.load(needed);
        for (const [k, v] of this.modules.bindings(plans)) bind.set(k, v);
      }
      return to_host(this.machine.run(e, bind.size ? new Env(bind, this.machine.globals, true) : null), this.poll);
    }

    /* Evaluate a program envelope {"lisse": 1, "expr": ...} (fault bad_core if it isn't one). */
    evaluate_program(program, values = null) {
      const { load_program, CoreError } = L.core;
      try {
        load_program(program);            // validates the envelope and the expression
      } catch (ex) {
        if (ex instanceof CoreError) throw new Fault("bad_core", ex.message);
        throw ex;
      }
      return this.evaluate(rec_get(program, "expr"), values);
    }

    /* Apply a Lisse function value to arguments (an array of Lisse values), and named ones (a Map or object). */
    call(fn, args = [], named = null) {
      if (named !== null && named !== undefined && !(named instanceof Map)) named = new Map(Object.entries(named));
      if (named instanceof Map && !named.size) named = null;
      return to_host(this.machine.call(fn, Array.from(args), named), this.poll);
    }

    /* A Lisse value -> its encoding {lisse: 1, value, shared?} (spec/values.md), as Lisse data (Maps; dumps gives
       its text). Faults unencodable for a value that can't be written. */
    encode(value) { return L.encoding.encode(value, this.poll); }

    /* An encoding (Maps or plain objects) -> the Lisse value. Untrusted input is fine: anything malformed is the
       fault bad_value. */
    decode(envelope) {
      return L.encoding.decode(envelope, this.machine.globals, this._env, this.machine, this.poll);
    }

    /* {known: [{cmd, args}], dynamic}: the invocations a plan shows without running anything (a copy). */
    inspect(plan) { return to_host(this.machine.call(lib_get("effects"), [plan]), this.poll); }

    // ----------------------------------------------------------------------------------------------- execution

    /* Run a plan for `context` (passed unchanged to authorize and every handler). Returns its result or throws the
       Fault that stopped it. A handler that returns a promise needs execute_async. */
    execute(plan, context = null, max_effects = null) {
      const gen = steps(this.machine, plan), budget = [0, _limit(max_effects)];
      let send = null, thr = null;
      while (true) {
        const req = _advance(gen, send, thr);
        if (!(req instanceof Invocation)) return to_host(req.value, this.poll);    // the embedder's copy
        send = thr = null;
        try {
          try {
            const [cmd, r] = this._start(req, context, budget);
            if (is_thenable(r)) {
              if (typeof r.close === "function") r.close();
              else r.then(undefined, () => {});
              throw new Fault("internal", `${req.name}'s handler is asynchronous: use execute_async`);
            }
            send = this._finish(cmd, r);
          } catch (ex) {
            if (ex instanceof Fault) throw ex;
            throw _internal(ex);
          }
        } catch (f) {
          thr = f;
        }
      }
    }

    /* execute, awaiting handlers that return promises (one invocation at a time, in plan order). */
    async execute_async(plan, context = null, max_effects = null) {
      const gen = steps(this.machine, plan), budget = [0, _limit(max_effects)];
      let send = null, thr = null;
      while (true) {
        const req = _advance(gen, send, thr);
        if (!(req instanceof Invocation)) return to_host(req.value, this.poll);    // the embedder's copy
        send = thr = null;
        try {
          try {
            let [cmd, r] = this._start(req, context, budget);
            if (is_thenable(r)) {
              try {
                r = await r;
              } catch (ex) {
                if (ex instanceof Fault) throw host_fault(ex);
                throw new Fault("failed", `${req.name} failed: ${_exname(ex)}: ${_exmsg(ex)}`);
              }
            }
            send = this._finish(cmd, r);
          } catch (ex) {
            if (ex instanceof Fault) throw ex;
            throw _internal(ex);
          }
        } catch (f) {
          thr = f;
        }
      }
    }

    _start(req, context, budget) {
      budget[0] += 1;
      if (budget[1] !== null && budget[0] > budget[1])
        throw new Fault("effects", `the plan tried more than ${budget[1]} invocations (the embedder's limit)`);
      if (this.poll !== null && this.poll !== undefined) this.poll();
      const cmd = this.host !== null ? this.host.command_named(req.name) : null;
      if (cmd === null) throw new Fault("no_command", `this host has no command ${req.name}`);
      // checked when the plan was built, and again here: a plan may come from elsewhere (a decoded encoding)
      const args = this.machine.call(T.CHECK, [req.args, cmd.input, `${req.name}: input`]);
      try {
        return [cmd, this.host.invoke(new HostCall(req.name, to_host(args, this.poll), context))];
      } catch (f) {
        if (f instanceof Fault) throw host_fault(f);
        throw f;
      }
    }

    _finish(cmd, r) {
      const v = from_host(this.machine, r, cmd.output, `${cmd.name}: output`);
      return this.machine.call(T.CHECK, [v, cmd.output, `${cmd.name}: output (the host's fault)`]);
    }
  }

  const HOST_FATAL_OK = new Set(["cancelled"]);   // the only fatal code a host may raise; the others are Lisse's

  /* A fault from host code, rebuilt as a plain Fault of Lisse data: its code a non-empty Str (else `failed`), its
     message a Str. A host may raise `cancelled`; Lisse's own fatal codes become `failed`. */
  function host_fault(f) {
    if (f.lisse_own && f.constructor === Fault) return f;
    const code = f.code, msg = f.message;
    if (typeof code !== "string" || !code)
      return new Fault("failed", `the host failed with a malformed fault (${js_type(code)} code)`);
    if (FATAL.has(code) && !HOST_FATAL_OK.has(code))
      return new Fault("failed", `the host raised ${code}: ${well_formed(String(msg))}`);
    let m = msg;
    if (typeof m !== "string") {
      try {
        m = String(m);
      } catch (e) {
        m = "(no message)";
      }
    }
    return new Fault(well_formed(code), well_formed(m));
  }

  function _limit(n) {
    if (n !== null && n !== undefined && (!Number.isInteger(n) || n < 0))
      throw new TypeError("max_effects is a non-negative integer or null");
    return n === undefined ? null : n;
  }

  function _exname(ex) { return ex instanceof Error ? ex.name : js_type(ex); }
  function _exmsg(ex) { return ex instanceof Error ? ex.message : String(ex); }

  function _internal(ex) { return new Fault("internal", `internal error (${_exname(ex)}: ${_exmsg(ex)})`); }

  class _Done {
    constructor(value) { this.value = value; }
  }

  function _advance(gen, send, thr) {
    let r;
    try {
      r = thr !== null ? gen.throw(thr) : gen.next(send);
    } catch (ex) {
      if (ex instanceof Fault) throw ex;
      throw _internal(ex);
    }
    return r.done ? new _Done(r.value) : r.value;
  }

  L.runtime = { Runtime, HOST_FATAL_OK, host_fault, _limit, _internal, _Done, _advance };
})();
