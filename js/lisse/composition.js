/* Composition (spec/composition.md): the handle table (§2), nested invocations from providers (§3), authority modes
 * and grants (§4), and the standard operations of the `resource` and `handle` modules. Mixed into Hosting. Port of
 * lisse/composition.py.
 *
 * Everything here is trusted host code. A provider reaches it through its EffectContext (in process: JavaScript has
 * no provider processes); Lisse code through the standard modules' `native` records.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NONE, NOPAY, Extension, describe, well_formed, norm, cp_compare } = L.values;
  const T = L.types;
  const R = L.refs;
  const { Invocation, State, as_plan, steps, to_host, H } = L.plans;
  const { is_rec, rec_keys, rec_get, is_thenable } = H;
  const { Context, Execution, Operation, StreamHandle, Watch, TaskPromise, Handle, Bytes, END, _then } = L.extension;
  const HS = L.hosting;
  const { _std, _std_ops, std_env, HANDLE_TYPE, refusal, _iface_id, _State, _abandon } = HS;

  function _principal(ctx) {
    return ctx instanceof Context ? ctx.principal : (typeof ctx === "string" ? ctx : null);
  }

  const _key = ref => JSON.stringify([ref.type, R.key(ref.ref)]);
  const _gkey = (provider, op) => JSON.stringify([provider, op]);

  // ------------------------------------------------------------------------------------------- the handle table

  /* A handle the host tracks: a provider's runtime resource or an exported live handle. Lifetime, ownership and
     access are independent (spec/composition.md §2). lifetime: ["execution", ex] | ["context", ctx or null]. */
  class Entry {
    constructor(kind, ref, obj, provider, owner, lifetime) {
      this.kind = kind;
      this.ref = ref;
      this.obj = obj;
      this.provider = provider;
      this.owner = owner;
      this.owner_principal = _principal(owner);
      this.lifetime = lifetime;
      this.shared = new Set();
      this.released = false;
    }

    accessible(ctx) {
      if (this.released) return false;
      this._claim(ctx);
      if (this.owner !== null && this.owner !== undefined && ctx === this.owner) return true;
      const p = _principal(ctx);
      return p !== null && this.shared.has(p);
    }

    /* A transferred handle is owned by the first context of the new owner to use it (C3). */
    _claim(ctx) {
      if (this.owner === null && ctx instanceof Context && !ctx.closed && ctx.principal === this.owner_principal) {
        this.owner = ctx;
        if (this.lifetime[0] === "context" && this.lifetime[1] === null) this.lifetime = ["context", ctx];
      }
    }

    is_owner(ctx) {
      if (this.released) return false;
      this._claim(ctx);
      return this.owner !== null && this.owner !== undefined && this.owner === ctx;
    }

    info() {
      return new Map([["kind", this.kind], ["lifetime", this.lifetime[0]], ["owner", this.owner_principal || ""],
        ["shared", Array.from(this.shared).sort(cp_compare)]]);
    }
  }

  class HandleTable {
    constructor() {
      this.entries = new Map();
      this.seq = 0;
    }

    get(ref) {
      const e = this.entries.get(_key(ref));
      return e === undefined || e.released ? null : e;
    }

    add(e) {
      this.entries.set(_key(e.ref), e);
      return e;
    }

    /* Remove and give the entries pred(entry) holds for. */
    take(pred) {
      const out = Array.from(this.entries.values()).filter(pred);
      for (const e of out) this.entries.delete(_key(e.ref));
      return out;
    }

    /* Remove and give the entries whose lifetime is `lifetime` (kind, owner object, compared by identity). */
    ending(lifetime) {
      return this.take(e => e.lifetime[0] === lifetime[0] && e.lifetime[1] === lifetime[1]);
    }

    remove(e) { this.entries.delete(_key(e.ref)); }
  }

  // ------------------------------------------------------------------------------------------ host data <-> Lisse

  /* A provider's argument (host data, possibly holding live handles it was given) as a Lisse value. */
  function _host_in(rt, x, ex, depth = 0) {
    const RefValue = L.host.RefValue;
    if (depth > 256) throw new Fault("limit", "an argument nests too deeply");
    if (x === null || typeof x === "boolean") return x;
    if (typeof x === "string") return well_formed(x);
    if (typeof x === "number") return norm(x);
    if (Array.isArray(x)) return x.map(y => _host_in(rt, y, ex, depth + 1));
    if (x instanceof Uint8Array) return new Bytes(x);
    if (x instanceof Bytes) return x;
    if (x instanceof RefValue) return new RefValue(x.type, R.from_host(x.ref, "a reference"));
    if (x instanceof Tagged) return x.value !== NOPAY ? new Tagged(x.tag, _host_in(rt, x.value, ex, depth + 1)) : x;
    if (x instanceof Handle) {
      if (!ex.sees(x)) throw new Fault("closed", "a live handle of another execution");
      if (x instanceof StreamHandle)
        return rt.machine.call(std_env().get("stream").get(x.direction === "reader" ? "reader_of" : "writer_of"), [x]);
      return x;
    }
    if (is_rec(x)) {
      const out = new Map();
      for (const k of rec_keys(x).sort(cp_compare)) out.set(well_formed(k), _host_in(rt, rec_get(x, k), ex, depth + 1));
      return out;
    }
    throw new Fault("type", `a provider passed a JavaScript ${H.js_type(x)}, not Lisse data`);
  }

  /* A Lisse value for a provider: a stream dictionary is its handle; the rest is a host copy. */
  function _out_host(v) {
    if (v instanceof Map && v.get("handle") instanceof StreamHandle) return v.get("handle");
    if (Array.isArray(v)) return v.map(_out_host);
    if (v instanceof Map) return new Map(Array.from(v, ([k, x]) => [k, _out_host(x)]));
    if (v instanceof Bytes || v instanceof Handle) return v;
    return to_host(v);
  }

  function _deny_all(request) { return "deny"; }

  /* Python's fnmatch.fnmatchcase (a whole-string glob: * ? [seq] [!seq]; no escapes), as a RegExp: host.js's. */
  function _glob(pat) {
    return L.host._fn_regex(pat);
  }

  // ------------------------------------------------------------------------------------------------- the mixin

  const Composition = {

    // administration -------------------------------------------------------------------------------------------

    /* Give a provider operation authority of its own (spec/composition.md §4.1): used only by invocations that
       operation makes with authority "provider", decided by `policy` alone (Lisse source, a canonical AST, a Lisse
       function or a JavaScript function). */
    grant(provider_id, operation, policy) {
      if (!this.providers.has(provider_id)) throw new Error(`no provider ${JSON.stringify(provider_id)}`);
      const p = this.providers.get(provider_id);
      if (!p.effects.has(operation) && !(p.composites && p.composites.has(operation)))
        throw new Error(`${provider_id} has no operation ${JSON.stringify(operation)}`);
      if (typeof policy === "string") policy = this.run(policy);
      else if (typeof policy !== "function" && !L.stdlib.is_fn(policy) && (Array.isArray(policy) || is_rec(policy)))
        policy = this.evaluate(policy);
      const ctx = new Context(this, `provider:${provider_id}`, policy);
      ctx.grant = [provider_id, operation];
      const k = _gkey(provider_id, operation);
      const old = this.grants.get(k);
      if (old !== undefined) old.set_policy(_deny_all);
      this.grants.set(k, ctx);
      return ctx;
    },

    /* Withdraw a grant: from the next decision, also for invocations in flight and handles obtained with it. */
    revoke(provider_id, operation) {
      const k = _gkey(provider_id, operation);
      const ctx = this.grants.get(k);
      if (ctx !== undefined) {
        this.grants.delete(k);
        ctx.set_policy(_deny_all);
      }
    },

    _close_context(ctx) {
      for (const e of this.table.ending(["context", ctx])) for (const r of this._release_entry(e)) _abandon(r);
    },

    // the handle table -----------------------------------------------------------------------------------------

    _runtime_types(provider_id) {
      const out = new Set();
      for (const [t, i] of this.rinfo) if (i.runtime && i.provider === provider_id) out.add(t);
      return out;
    },

    /* Record the runtime resources of provider_id a result holds (made now: owned by the deciding context, for
       this execution). */
    _adopt(provider_id, v, ex, state) {
      const types = this._runtime_types(provider_id);
      if (!types.size) return;
      const RefValue = L.host.RefValue;
      const owner = this._authority(ex, state);
      const work = [v];
      while (work.length) {
        const x = work.pop();
        if (Array.isArray(x)) work.push(...x);
        else if (x instanceof Map) work.push(...x.values());
        else if (x instanceof Tagged && x.value !== NOPAY) work.push(x.value);
        else if (x instanceof RefValue) {
          if (types.has(x.type) && this.table.get(x) === null)
            this.table.add(new Entry("resource", x, null, provider_id, owner, ["execution", ex]));
          work.push(...R.nested(x.ref));
        }
      }
    },

    /* End a handle: a runtime resource's provider is told; a live handle is closed (a writer aborted). Gives the
       promises of asynchronous releases. tables: {rinfo, names} to read the resource type's release and names from
       (unregister gives the ones its provider was registered with; null: the current ones). */
    _release_entry(e, tables = null) {
      e.released = true;
      const out = [];
      try {
        let r = null;
        if (e.kind === "resource") {
          const t = tables === null ? this : tables;
          const info = t.rinfo.get(e.ref.type);
          const f = info !== undefined ? info.release : null;
          if (f !== null && f !== undefined)
            r = f(typeof e.ref.ref !== "string" ? t.names.to_local(info.provider, R.to_host(e.ref.ref)) : e.ref.ref);
        } else {
          const h = e.obj;
          if (h instanceof StreamHandle && !h.closed) {
            h.closed = true;
            r = h.direction === "writer" ? (typeof h.end.abort === "function" ? h.end.abort() : null) : h.end.close();
          } else if (h instanceof Watch && !h.closed) {
            h.release();
            h.closed = true;
          } else if (h instanceof _State) h.closed = true;
        }
        if (is_thenable(r)) {
          r.then(undefined, () => {});
          out.push(r);
        }
      } catch (ex) { /* released regardless */ }
      return out;
    },

    // authority --------------------------------------------------------------------------------------------------

    _nested_state(ectx, authority, enter = true) {
      const st = ectx._state !== null && ectx._state !== undefined ? ectx._state : new State();
      const frame = { provider: ectx._op.provider, operation: ectx._op.name, principal: ectx.principal };
      if (authority === null || authority === undefined || authority === "caller") return enter ? st.enter(frame) : st;
      const frames = st.frames.concat(enter ? [frame] : []);
      if (authority === "provider") {
        const g = this.grants.get(_gkey(ectx._op.provider, ectx._op.local));
        if (g === undefined)
          throw new Fault("denied", `${ectx._op.name} has no authority of its own (the administrator grants it with ` +
            "runtime.grant)");
        return new State([], [], g, frames, "provider");
      }
      if (is_rec(authority) && rec_keys(authority).length === 1 && rec_keys(authority)[0] === "restrict") {
        const pol = this._grant_policy(rec_get(authority, "restrict"));
        const base = enter ? st.enter(frame) : st;
        return base.restrict(pol, "delegated");
      }
      throw new Fault("arg", "authority is \"caller\", \"provider\" or {\"restrict\": {actions?, resources?, under?}}");
    },

    /* A restriction stated as data (spec/composition.md §4.1): a JavaScript policy. */
    _grant_policy(g) {
      const RefValue = L.host.RefValue;
      if (!is_rec(g) || !rec_keys(g).every(k => ["actions", "resources", "under"].includes(k)))
        throw new Fault("arg", "a restriction is {actions?: [glob], resources?: [Ref], under?: [Ref]}");
      const get = k => { const v = rec_get(g, k); return v === undefined ? null : v; };
      const actions = get("actions");
      if (actions !== null && !(Array.isArray(actions) && actions.every(a => typeof a === "string")))
        throw new Fault("arg", "a restriction's actions are a list of globs");
      const globs = actions === null ? null : actions.map(_glob);
      const refs = k => {
        const v = get(k);
        if (v === null) return null;
        if (!Array.isArray(v) || !v.every(r => r instanceof RefValue))
          throw new Fault("arg", `a restriction's ${k} is a list of references`);
        const out = new Set();
        for (const r of v) {
          let c;
          try {
            c = this._canonical(r);
          } catch (f) {
            if (!(f instanceof Fault)) throw f;
            continue;                 // a reference that isn't valid allows nothing
          }
          out.add(_key(c));
        }
        return out;
      };
      const resources = refs("resources"), under = refs("under");
      return request => {
        if (globs !== null && !globs.some(re => re.test(request.get("action")))) return "deny";
        const rs = request.get("resources"), locs = request.get("locations");
        for (let i = 0; i < Math.min(rs.length, locs.length); i++) {
          if (resources !== null && !resources.has(_key(rs[i]))) return "deny";
          if (under !== null && !locs[i].some(c => under.has(_key(c)))) return "deny";
        }
        if ((resources !== null || under !== null) && !rs.length) return "deny";
        return "allow";
      };
    },

    // nested calls -----------------------------------------------------------------------------------------------

    _ctx_allows(ectx, action, ref, args, via, authority) {
      const RefValue = L.host.RefValue;
      const ex = ectx._exec, op = ectx._op;
      let st, vias = [];
      try {
        if (!(ref instanceof RefValue)) ref = new RefValue(ref[0], R.from_host(ref[1], "a reference"));
        ref = this.names.from_local(op.provider, ref);      // its own short names: its own types
        st = this._nested_state(ectx, authority, false);
        const own = this.rtypes.has(ref.type) && this.rtypes.get(ref.type)[0] === op.provider && !R.nested(ref.ref).length;
        ref = own ? ref : this._canonical(ref);
        this._usable(ref, this._authority(ex, st));
        for (let v of via || []) {
          v = this.names.from_local(op.provider, v instanceof RefValue ? v : new RefValue(v[0], v[1]));
          const mine = this.rtypes.has(v.type) && this.rtypes.get(v.type)[0] === op.provider && !R.nested(v.ref).length;
          vias.push(mine ? v : this._canonical(v));     // its own references as it gives them (E7)
        }
      } catch (f) {
        if (!(f instanceof Fault) || f.fatal) throw f;
        return false;
      }
      const d = this._decide(ex, st, op, args !== null && args !== undefined ? args : new Map(), [ref], action,
        !!(via && via.length), vias);
      return d === "allow";
    },

    _run_ext(ex, m, st) {
      m = as_plan(m);
      if (!(m instanceof Extension)) throw new Fault("type", `expected an Extension, got ${describe(m)}`);
      if (ex.is_async) return this._drive_async(steps(this.machine, m, st), ex);
      return this._drive_sync(steps(this.machine, m, st), ex);
    },

    _nested_invoke(ectx, name, args, authority) {
      const ex = ectx._exec;
      if (ex.done) throw new Fault("cancelled", "the execution has ended");
      if (typeof name !== "string") throw new Fault("type", "an operation is named by its full name (\"ns.op\")");
      const st = this._nested_state(ectx, authority);
      const pid = ectx._op.provider;
      const vals = _host_in(this, this.names.from_local(pid, args), ex);
      const op = this.ops.get(name);
      let r;
      if (op !== undefined && op.command === null) {       // a composite: given the record, as a native operation is
        const dot = name.lastIndexOf(".");
        const fn = this._env.get(name.slice(0, dot)).get(name.slice(dot + 1));
        r = this._run_ext(ex, this.machine.call(fn, [vals]), st);
      } else {
        if (_std_ops().has(name) || op === undefined) throw new Fault("no_command", `this host has no provider operation ${name}`);
        r = this._request(new Invocation(name, vals, st), ex);
      }
      return _then(r, v => this.names.to_local(pid, _out_host(v)));
    },

    _nested_resolve(ectx, iface, ref) {
      const RefValue = L.host.RefValue;
      iface = _iface_id(iface);
      if (!(ref instanceof RefValue)) throw new Fault("type", `resolve: expected a Ref, got ${describe(ref)}`);
      const found = this.registry.find(iface, this._tname(this.names.from_local(ectx._op.provider, ref).type));
      if (found === null) throw new Fault("no_implementation", `nothing implements ${iface} for ${ref.type}`);
      const out = new Map();
      for (const k of Array.from(found[1].keys()).sort(cp_compare)) {
        const opname = found[1].get(k);
        const op = this.ops.get(opname);
        const bind = op.command === null ? new Map([["of", ref]]) : (op.targets.length ? new Map([[op.targets[0], ref]]) : new Map());
        out.set(k, new Map([["bind", bind], ["operation", opname]]));
      }
      return out;
    },

    _entered(ectx) {
      return ectx._state !== null && ectx._state !== undefined
        ? ectx._state.enter({ provider: ectx._op.provider, operation: ectx._op.name, principal: ectx.principal })
        : new State();
    },

    _nested_discover(ectx, iface, args) {
      const ex = ectx._exec;
      const st = this._entered(ectx);
      const r = _std_ops().get("interfaces.discover").handler(this, ex, st,
        new Map([["args", _host_in(this, this.names.from_local(ectx._op.provider, args), ex)], ["interface", iface]]));
      const by_handler = new Map();
      for (const [n, o] of this.ops) if (o.command === null) by_handler.set(o.handler, n);
      return _then(r, ds => ds.map(d => new Map(Array.from(d, ([k, v]) =>
        [k, typeof v.field_types === "function" ? v.name : (by_handler.get(v) || "")]))));
    },

    _nested_std(ectx, name, args) {
      const ex = ectx._exec;
      const st = this._entered(ectx);
      const std = _std_ops().get(name);
      const pid = ectx._op.provider;
      const a = this.machine.call(T.CHECK, [_host_in(this, this.names.from_local(pid, args), ex), std.command.input,
        `${name}: input`]);
      return _then(std.handler(this, ex, st, a), v => this.names.to_local(pid, _out_host(v)));
    },

    _stream_of(ex, h) {
      if (h instanceof Map && h.get("handle") instanceof StreamHandle) h = h.get("handle");
      if (!(h instanceof StreamHandle) || !ex.sees(h)) throw new Fault("closed", "not a stream of this execution");
      return h;
    },

    _nested_stream(ectx, method, h, other = null) {
      const ex = ectx._exec;
      h = this._stream_of(ex, h);
      const st = ectx._state, ops = _std_ops();
      if (method === "read") {
        return _then(ops.get("stream.read").handler(this, ex, st, new Map([["stream", h]])), o => {
          if (o === NONE || (o instanceof Tagged && o.value === NOPAY)) return END;
          return o.value instanceof Bytes ? o.value : this.names.to_local(ectx._op.provider, _out_host(o.value));
        });
      }
      if (method === "write")
        return ops.get("stream.write").handler(this, ex, st,
          new Map([["item", _host_in(this, this.names.from_local(ectx._op.provider, other), ex)], ["stream", h]]));
      if (method === "close") return ops.get("stream.close").handler(this, ex, st, new Map([["stream", h]]));
      if (method === "abort") {
        if (h.closed) return null;
        h.closed = true;
        const f = h.direction === "writer" ? h.end.abort : h.end.close;
        return typeof f === "function" ? f.call(h.end) : null;
      }
      if (method === "pipe")
        return ops.get("stream.pipe").handler(this, ex, st, new Map([["sink", this._stream_of(ex, other)], ["source", h]]));
      throw new Fault("arg", `no stream method ${method}`);
    },

    _nested_watch(ectx, w, after) {
      const ex = ectx._exec;
      if (!(w instanceof Watch) || !ex.sees(w)) throw new Fault("closed", "not a watch of this execution");
      const ops = _std_ops();
      const out = v => this.names.to_local(ectx._op.provider, _out_host(v));
      if (after === null || after === undefined)
        return out(ops.get("watch.snapshot").handler(this, ex, ectx._state, new Map([["watch", w]])));
      return _then(ops.get("watch.next").handler(this, ex, ectx._state, new Map([["after", after], ["watch", w]])),
        out);
    },

    // composites and provider authority in Lisse -----------------------------------------------------------------

    /* A composite operation's function: its source is evaluated with an `extension.as_provider` bound to a token
       only the host holds (so only the composite's own code reaches its grant, lexically: a callback the caller
       gives it was made outside and never does), and wrapped so what it gives runs one invocation deeper in the
       provenance. */
    _composite(src, provider_id, local, full) {
      const tok = new _FrameToken(provider_id, local, full);
      const ext = std_env().get("extension");
      const mine = new Map(this._env.get("extension"));
      mine.set("as_provider", this.machine.call(ext.get("_as_provider_of"),
        [tok, _std_ops().get("extension.as_provider").command]));
      const values = { extension: mine };
      const fn = typeof src === "string" ? this.run(src, values) : this.evaluate(src, values);
      return this.machine.call(ext.get("_framed"), [fn, tok, _std_ops().get("std.frame").command]);
    },

    _implements(rtype, iface) {
      const info = this.rinfo.get(rtype);
      return this.registry.impls.has(JSON.stringify([iface, rtype])) ||
        (info !== undefined && (info.interfaces || []).includes(iface));
    },
  };

  for (const [k, f] of Object.entries(Composition)) {
    Object.defineProperty(HS.Hosting.prototype, k, { value: f, writable: true, configurable: true });
  }

  class _FrameToken extends Handle {
    constructor(provider, local, full) {
      super();
      this.provider = provider;
      this.local = local;
      this.full = full;
    }
  }
  _FrameToken.prototype.DESCRIBE = "Frame";

  // ---------------------------------------------------------------------------------------- standard operations

  _std("std.frame", (rt, ex, st, a) => {
    const tok = a.get("token");
    if (!(tok instanceof _FrameToken)) throw new Fault("type", "a frame needs the host's token");
    const ctx = rt._authority(ex, st);
    if (st && st.restrictions.length && rt.grants.has(_gkey(tok.provider, tok.local))) {
      // a composite with a grant of its own may act outside the restrictions around it (extension.as_provider drops
      // them: authorities never merge), so they decide its entry, as an operation (its declared readonly and
      // action); without a grant every invocation it makes is decided under them anyway
      const op = rt.ops.get(tok.full);
      if (op === undefined || rt._decide(ex, st, op, new Map(), [], null, false, [], false, true) !== "allow")
        throw new Fault("denied", `${tok.full} is denied by a restriction around it (it has authority of its own)`);
    }
    const frame = { provider: tok.provider, operation: tok.full, principal: _principal(ctx), token: tok };
    return rt._run_ext(ex, a.get("computation"), (st || new State()).enter(frame));
  });

  _std("extension.as_provider", (rt, ex, st, a) => {
    const tok = a.get("token");
    if (!(tok instanceof _FrameToken))
      throw new Fault("denied", "extension.as_provider: only a provider's composite operation has authority of its own");
    if (st === null || st === undefined || !st.frames.some(f => f.token === tok))
      throw new Fault("denied", `extension.as_provider: ${tok.full}'s authority is used only while it runs`);
    const g = rt.grants.get(_gkey(tok.provider, tok.local));
    if (g === undefined)
      throw new Fault("denied", `${tok.full} has no authority of its own (the administrator grants it with runtime.grant)`);
    return rt._run_ext(ex, a.get("computation"), new State([], [], g, st.frames, "provider"));
  });

  function _ref_arg(v, what) {
    if (!(v instanceof L.host.RefValue)) throw new Fault("type", `${what}: expected a Ref, got ${describe(v)}`);
    return v;
  }

  function _std_located(rt, ex, ref, then) {
    const [c, chain] = rt._locate(ref);
    rt._usable(c, rt._authority(ex, null));
    return then(c, chain);
  }

  _std("resource.parent", (rt, ex, st, a) =>
    _std_located(rt, ex, _ref_arg(a.get("ref"), "resource.parent"),
      (c, chain) => (chain.length > 1 ? new Tagged("some", chain[1]) : NONE)));

  _std("resource.ancestors", (rt, ex, st, a) =>
    _std_located(rt, ex, _ref_arg(a.get("ref"), "resource.ancestors"), (c, chain) => chain.slice(1)));

  _std("resource.within", (rt, ex, st, a) => {
    const ref = _ref_arg(a.get("ref"), "resource.within"), root = _ref_arg(a.get("root"), "resource.within");
    const [, chain] = rt._locate(ref);
    const k = _key(rt._canon(root));
    return chain.some(x => _key(x) === k);
  });

  function _conversions_for(rt, c) {
    const out = [];
    for (const [to, cands] of rt.conv)
      if (cands.some(([, src]) => src === c.type || rt._implements(c.type, src))) out.push(to);
    return out.sort(cp_compare);
  }

  _std("resource.convert", (rt, ex, st, a) => {
    const ref = _ref_arg(a.get("ref"), "resource.convert"), to = rt._tname(a.get("to"));
    const c = rt._canon(ref);
    let cands = (rt.conv.get(to) || []).filter(([, src]) => src === c.type || rt._implements(c.type, src));
    if (cands.length > 1) {
      let want;
      for (const t of rt.names.spellings(to)) {
        want = rt.registry.preferred("convert:" + t, c.type);
        if (want !== undefined) break;
      }
      cands = cands.filter(x => x[0] === want);
      if (cands.length !== 1) throw new Fault("ambiguous", `several conversions of ${c.type} to ${to} and no preference`);
    }
    if (!cands.length) throw new Fault("no_implementation", `nothing converts ${c.type} to ${to}`);
    return rt._canon(new L.host.RefValue(to, new Map([["of", c]])));
  });

  _std("resource.conversions", (rt, ex, st, a) => _conversions_for(rt, rt._canon(_ref_arg(a.get("ref"), "resource.conversions"))));

  // handles ----------------------------------------------------------------------------------------------------

  /* A decided standard operation on a handle: the entry, after the owner/access rule and the policy. */
  function _handle_op(rt, ex, st, name, action, ref, args, owner_only = true) {
    const ctx = rt._authority(ex, st);
    const op = new Operation(name, "std", action, ["ref"], false, null, null);
    ref = new L.host.RefValue(rt._tname(ref.type), ref.ref);     // a qualified spelling names the same handle
    const info = rt.rinfo.get(ref.type);
    const e = info !== undefined && info.runtime ? rt.table.get(ref) : null;
    if (e === null || !(owner_only ? e.is_owner(ctx) : e.accessible(ctx))) throw new Fault("denied", refusal(op, "deny"));
    const full = new Map(args).set("ref", ref);
    rt._check(ex, st, op, new Map(Array.from(full.keys()).sort(cp_compare).map(k => [k, full.get(k)])), [e.ref]);
    return [e, ctx];
  }

  _std("handle.promote", (rt, ex, st, a) => {
    const ref = _ref_arg(a.get("ref"), "handle.promote");
    if (a.get("lifetime") !== "context") throw new Fault("arg", "handle.promote: the lifetime is \"context\"");
    const [e, ctx] = _handle_op(rt, ex, st, "handle.promote", "handle.promote", ref, new Map([["lifetime", a.get("lifetime")]]));
    if (!(ctx instanceof Context)) throw new Fault("unsupported", "handle.promote: the execution has no context");
    rt.table.remove(e);
    e.lifetime = ["context", ctx];
    rt.table.add(e);
    if (e.kind === "live") e.obj.promoted = true;
    return null;
  });

  _std("handle.share", (rt, ex, st, a) => {
    const [e] = _handle_op(rt, ex, st, "handle.share", "handle.share", _ref_arg(a.get("ref"), "handle.share"),
      new Map([["principal", a.get("principal")]]));
    e.shared.add(a.get("principal"));
    return null;
  });

  _std("handle.unshare", (rt, ex, st, a) => {
    const [e] = _handle_op(rt, ex, st, "handle.unshare", "handle.share", _ref_arg(a.get("ref"), "handle.unshare"),
      new Map([["principal", a.get("principal")]]));
    e.shared.delete(a.get("principal"));
    return null;
  });

  /* A transferred live handle: the new owner's object over the same stream end, cell or state; the old owner's
     object is closed (without ending what it held), so the old owner loses it, as with a resource handle. */
  function _moved(h) {
    const moved = Object.assign(Object.create(Object.getPrototypeOf(h)), h);
    moved.promoted = true;                  // its lifetime is the new owner's context's
    h.promoted = true;                      // never closed, released or aborted by its old execution's end
    h.closed = true;
    return moved;
  }

  _std("handle.transfer", (rt, ex, st, a) => {
    const [e] = _handle_op(rt, ex, st, "handle.transfer", "handle.transfer", _ref_arg(a.get("ref"), "handle.transfer"),
      new Map([["principal", a.get("principal")]]));
    rt.table.remove(e);
    e.owner = null;
    e.owner_principal = a.get("principal");
    e.shared.delete(a.get("principal"));
    e.lifetime = ["context", null];         // the receiving principal's context that claims it (C3)
    if (e.kind === "live") e.obj = _moved(e.obj);
    rt.table.add(e);
    return null;
  });

  _std("handle.release", (rt, ex, st, a) => {
    const [e] = _handle_op(rt, ex, st, "handle.release", "handle.release", _ref_arg(a.get("ref"), "handle.release"), new Map());
    rt.table.remove(e);
    const waits = rt._release_entry(e);
    if (waits.length && ex.is_async) return Promise.allSettled(waits).then(() => null);
    for (const w of waits) _abandon(w);
    return null;
  });

  _std("handle.info", (rt, ex, st, a) => {
    const [e] = _handle_op(rt, ex, st, "handle.info", "handle.read", _ref_arg(a.get("ref"), "handle.info"), new Map(), false);
    return e.info();
  });

  _std("handle.export", (rt, ex, st, a) => {
    let h = a.get("handle");
    if (h instanceof Map && h.get("handle") instanceof StreamHandle) h = h.get("handle");
    if (h instanceof TaskPromise) throw new Fault("unsupported", "handle.export: a promise belongs to its execution");
    if (!(h instanceof StreamHandle || h instanceof Watch || h instanceof _State) || !ex.sees(h))
      throw new Fault("type", `handle.export: expected a live handle of this execution, got ${describe(h)}`);
    if (h.closed) throw new Fault("closed", "handle.export: the handle is closed");
    const ctx = rt._authority(ex, st);
    rt.table.seq += 1;
    const ref = new L.host.RefValue(HANDLE_TYPE, rt.table.seq);
    const op = new Operation("handle.export", "std", "handle.export", ["ref"], false, null, null);
    rt._check(ex, st, op, new Map([["ref", ref]]), [ref]);
    rt.table.add(new Entry("live", ref, h, null, ctx, ["execution", ex]));
    return ref;
  });

  _std("handle.import", (rt, ex, st, a) => {
    const [e] = _handle_op(rt, ex, st, "handle.import", "handle.import", _ref_arg(a.get("ref"), "handle.import"),
      new Map(), false);
    if (e.kind !== "live") throw new Fault("type", "handle.import: not a live handle (use the resource's operations)");
    const h = e.obj;
    if (h.closed) throw new Fault("closed", "handle.import: the handle is closed");
    if (!ex.sees(h)) ex.imported.push(h);
    if (h instanceof StreamHandle)
      return rt.machine.call(std_env().get("stream").get(h.direction === "reader" ? "reader_of" : "writer_of"), [h]);
    return h;
  });

  L.composition = { Composition, HandleTable, Entry, _host_in, _out_host, _glob, _FrameToken };
})();
