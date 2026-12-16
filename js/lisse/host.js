/* Hosts (spec/embedding.md): what an embedder registers, and a mock host for tests and demos. Port of lisse/host.py.
 *
 * A `Host` is a table of commands (name, input record type, output type, handler) and an authorization hook. Lisse
 * code sees the commands as ordinary records of functions, nested by the dots of their names (`content.get` is the
 * field `get` of the record `content`). Calling one builds a plan; only `Runtime.execute` reaches the handler, and
 * only after `authorize(call)` allows it.
 *
 * A command's types are Lisse source text ("{path: Str}"), Lisse type values (anything the library's `as_type`
 * accepts: a Type, a type constructor, a record or list of types), or encoded types: a plain object {"$type": D}
 * (spec/values.md §3).
 *
 *   const host = new Host({authorize: call => call.context === "alice"});
 *   host.command("files.read", "{path: Str}", "Str", call => read(call.args.get("path")));
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, describe, quote, Native, cp_compare, well_formed } = L.values;
  const T = L.types;
  const { Command, H } = L.plans;
  const { is_rec, rec_keys, rec_has, rec_get, is_plain, js_type, is_thenable, lib_has } = H;

  const { KEYWORDS } = L.parser;    // command and module names avoid them

  /* What a handler (and `authorize`) receives: the command's name, its checked arguments (plain data is a copy),
     and the execution context the embedder passed to `execute`, unchanged throughout. */
  class HostCall {
    constructor(name, args, context) {
      this.name = name;
      this.args = args;
      this.context = context;
    }
  }

  function _err(msg) { return new Error(msg); }      // Python's ValueError

  /* commands: register with `command(name, input, output, handler)`. input is a record type (default: the closed
     empty record `{}`): a command takes one record. output defaults to Any.

     authorize(call) -> true | false decides each actual invocation (spec §29). It is required: a host that
     authorizes in its handlers instead says so with `authorize: allow_all`. */
  class Host {
    constructor({ authorize, domain = null } = {}) {
      if (typeof authorize !== "function")
        throw new TypeError("authorize must be a function of the call giving true or false (allow_all to opt out)");
      this.commands = new Map();       // name -> [Command, handler]
      this.authorize = authorize;
      this.domain = this.ref_type = null;
      if (domain !== null && domain !== undefined) this._set_domain(domain);   // command types may name Ref<I>
    }

    // ---------------------------------------------------------------------------------------------- registration

    /* command(name, input, output, handler); with no handler, returns a function taking it (Python's decorator
       form). Returns the handler. */
    command(name, input = null, output = null, handler = null) {
      if (handler === null || handler === undefined) return fn => (this.command(name, input, output, fn), fn);
      if (typeof handler !== "function") throw new TypeError("a command's handler must be callable");
      _check_name(name);
      const top = name.split(".")[0];
      if (lib_has(top) || top.startsWith("lisse:")) throw _err(`command ${quote(name)}: ${quote(top)} is a standard library name`);
      if (this.domain !== null && (top === "ref" || top === "Ref"))
        throw _err(`command ${quote(name)}: ${quote(top)} is this host's reference constructor (it has a domain)`);
      for (const other of this.commands.keys()) {
        if (other.startsWith(name + ".") || name.startsWith(other + "."))
          throw _err(`command ${quote(name)} and ${quote(other)}: a name can't be both a command and a namespace`);
      }
      if (this.commands.has(name)) throw _err(`command ${quote(name)} is already registered`);
      const env = this.domain !== null ? new Map([["ref", REF], ["Ref", this.ref_type]]) : null;
      const it = read_type(input !== null && input !== undefined ? input : new Map(), `${name}: input`, env);
      if (it.ctor !== "Record")
        throw _err(`${name}: the input type must be a record type (a command takes one record), got ${T.type_str(it, 100)}`);
      const ot = read_type(output !== null && output !== undefined ? output : T.ANY, `${name}: output`, env);
      this.commands.set(name, [new Command(name, it, ot), handler]);
      return handler;
    }

    /* domain: {resource_type: [interface, ...]} (a plain object or a Map): what each resource type implements. */
    _set_domain(domain) {
      const ok = is_rec(domain) && rec_keys(domain).every(k => {
        const v = rec_get(domain, k);
        return typeof k === "string" && Array.isArray(v) && v.every(i => typeof i === "string");
      });
      if (!ok) throw _err("a domain is {resource_type: [interface, ...]} with string names");
      this.domain = new Map(rec_keys(domain).sort(cp_compare).map(k => [k, Array.from(new Set(rec_get(domain, k))).sort(cp_compare)]));
      const snap = new Map();          // its own frozen snapshot
      for (const [k, v] of this.domain) snap.set(k, new Set(v));
      this.ref_type = ref_ctor(snap);
    }

    // ------------------------------------------------------------------------------------------- what Lisse sees

    /* The host's environment (a Map): namespaces (records of commands), top-level commands, and ref/Ref if a
       domain was declared. */
    values() {
      const env = new Map();
      for (const name of Array.from(this.commands.keys()).sort(cp_compare)) {
        const cmd = this.commands.get(name)[0];
        const path = name.split(".");
        const last = path.pop();
        let node = env;
        for (const seg of path) {
          if (!node.has(seg)) node.set(seg, new Map());
          node = node.get(seg);
        }
        node.set(last, cmd);
      }
      if (this.domain !== null) {
        env.set("ref", REF);
        env.set("Ref", this.ref_type);
      }
      return env;
    }

    // ------------------------------------------------------------------------------------------------ invocation

    command_named(name) {
      const entry = this.commands.get(name);
      return entry === undefined ? null : entry[0];
    }

    /* Authorize, then run the handler. Returns its result (maybe a promise) or throws a Fault. A handler's own
       exception is the command failing (fault `failed`), never the interpreter's. */
    invoke(call) {
      const entry = this.commands.get(call.name);
      if (entry === undefined) throw new Fault("no_command", `no command ${quote(call.name)}`);
      this.check(call);
      try {
        return entry[1](call);
      } catch (ex) {
        if (ex instanceof Fault) throw ex;
        throw new Fault("failed", `${call.name} failed: ${_exname(ex)}: ${_exmsg(ex)}`);
      }
    }

    /* Authorize one invocation (a command's, or a standard operation the host judges: time.now): nothing if
       `authorize` allows it, else the fault denied (internal if authorize fails or gives something else). */
    check(call) {
      let ok;
      try {
        ok = this.authorize(call);
      } catch (ex) {     // a failing authorizer (a Fault too) stops the plan: fatal, never an allow
        throw _own(new Fault("internal", `authorize failed: ${_exname(ex)}: ${_exmsg(ex)}`));
      }
      if (ok !== true) {
        if (ok !== false) {
          if (is_thenable(ok)) ok.then(undefined, () => {});      // never awaited: don't leave it unhandled
          throw _own(new Fault("internal", `authorize must give true or false, got ${js_type(ok)}`));
        }
        throw new Fault("denied", `${call.name} is not allowed here`);
      }
    }
  }

  function _exname(ex) { return ex instanceof Error ? ex.name : js_type(ex); }
  function _exmsg(ex) { return ex instanceof Error ? ex.message : String(ex); }

  function _own(f) {
    f.lisse_own = true;              // raised by Lisse's host machinery, not by host code: kept as it is
    return f;
  }

  /* An authorizer that allows every invocation: for hosts whose handlers do their own authorization. */
  function allow_all(call) { return true; }

  const IDENT = /^[A-Za-z_][A-Za-z0-9_]*$/;

  function _check_name(name) {
    const SPECIAL = L.core.SPECIAL;
    if (typeof name !== "string" || !name.split(".").every(seg => IDENT.test(seg) && !KEYWORDS.has(seg) &&
      !SPECIAL.has(seg) && seg !== "_"))
      throw _err(`a command name is dotted identifiers, none a keyword (content.get), got ${JSON.stringify(name)}`);
  }

  /* A type given by the embedder: a Lisse type value, Lisse source text evaluated in the standard library (plus
     env: the host's ref/Ref when it has a domain), or an encoded type {"$type": D} (a plain object), decoded with
     env. */
  function read_type(t, what, env = null) {
    if (typeof t === "string") {
      try {
        t = L.init.evaluate(L.parser.parse(t), null, env);
      } catch (ex) {
        if (ex instanceof Fault || ex instanceof L.parser.ParseError)
          throw _err(`${what}: ${L.parser.py_repr(t)} is not a type (${String(ex)})`);
        throw ex;
      }
    } else if (is_plain(t) && Object.keys(t).length === 1 && Object.prototype.hasOwnProperty.call(t, "$type")) {
      try {
        const base = L.init.standard_env(env);
        t = L.encoding.decode({ lisse: L.core.VERSION, value: t }, base, env || new Map(), null);
      } catch (ex) {
        if (ex instanceof Fault) throw _err(`${what}: not a type (${ex.message})`);
        throw ex;
      }
    }
    try {
      return T.as_type(t);
    } catch (ex) {
      if (ex instanceof Fault) throw _err(`${what}: not a type (${ex.message})`);
      throw ex;
    }
  }

  // ------------------------------------------------------------------------------------------- resource references

  /* ref(type, id): the identity of a resource. A reference is data: it grants nothing. */
  class RefValue {
    constructor(type_, ref) {
      this.type = type_;
      this.ref = ref;
    }

    member(name) {
      return name === "type" ? this.type : name === "ref" ? this.ref : L.stdlib.MISSING;
    }

    equal_parts(other) { return [[this.type, other.type], [this.ref, other.ref]]; }

    toString() { return L.refs.text(this); }
  }
  RefValue.prototype.KIND = "ref";
  RefValue.prototype.DESCRIBE = "Ref";

  function _ref(type, ref) {
    if (typeof type !== "string" || !type) throw new Fault("type", "ref(type, id): the resource type is a non-empty Str");
    return new RefValue(type, L.refs.check_id(ref));
  }

  const REF = new Native("ref", [["type", true], ["ref", true]], _ref, false);

  /* Ref (any reference) or Ref(I) (a reference whose type is I or implements I, by `domain`: Map type -> Set). */
  /* Ref (any reference) or Ref(I) (a reference whose type is I or implements I, by `domain`). names (a runtime's
     resource type names, spec/extension.md §5.1): I, when it spells a resource type, is read as its canonical name
     (an ambiguous short name is the fault `ambiguous`), and the accepted types are accepted under every spelling. */
  function ref_ctor(domain, names = null) {
    function build(args) {
      if (!args.length || args[0] === T.ANY || (args[0] instanceof T.Type && args[0].ctor === "Any"))
        return new T.Type("Ref", [null, new Set()]);
      if (typeof args[0] !== "string" || !args[0]) throw new Fault("type", `Ref takes an interface name, got ${describe(args[0])}`);
      const i = names === null ? args[0] : (names.resolve(args[0]) || args[0]);
      const kinds = [];
      for (const [k, ifaces] of domain) if (ifaces.has(i)) kinds.push(k);
      if (names === null) return new T.Type("Ref", [i, new Set(kinds)]);
      // the ambiguous short names of the accepted types: a reference spelled so is the fault `ambiguous`
      const amb = new Map();
      for (const k of kinds) {
        const s = names.short_of(k);
        if (s !== null) amb.set(s, names.ambiguous.get(s).join(", "));
      }
      const accepted = new Set(kinds.flatMap(k => names.spellings(k)));
      return new T.Type("Ref", amb.size ? [i, accepted, amb] : [i, accepted]);
    }
    return new T.TypeCtor("Ref", 0, 1, build, ["interface"]);
  }

  // ----------------------------------------------------------------------------------------------------- fnmatch

  /* Python's fnmatch.fnmatchcase(name, pat): * ? [seq] [!seq], a [ without its ] literal; code points. */
  function fnmatchcase(name, pat) {
    return _fn_regex(pat).test(name);
  }

  const _fn_cache = new Map();

  function _fn_regex(pat) {
    let re = _fn_cache.get(pat);
    if (re !== undefined) return re;
    const p = Array.from(pat), n = p.length;
    const esc = c => "\\u{" + c.codePointAt(0).toString(16) + "}";
    let out = "", lastStar = false, i = 0;
    while (i < n) {
      const c = p[i++];
      if (c === "*") {
        if (!lastStar) out += ".*";
        lastStar = true;
        continue;
      }
      lastStar = false;
      if (c === "?") out += ".";
      else if (c === "[") {
        let j = i;
        if (j < n && p[j] === "!") j++;
        if (j < n && p[j] === "]") j++;
        while (j < n && p[j] !== "]") j++;
        if (j >= n) {
          out += esc("[");
          continue;
        }
        // CPython's chunking: chunks of literal characters; between two chunks, a range from the last character
        // of one to the first of the next. Empty ranges are dropped.
        let chunks;
        const stuff0 = p.slice(i, j);
        if (!stuff0.includes("-")) chunks = [stuff0];
        else {
          chunks = [];
          let k = p[i] === "!" ? i + 2 : i + 1;
          let a = i;
          while (true) {
            let f = -1;
            for (let q = k; q < j; q++) if (p[q] === "-") { f = q; break; }
            if (f < 0) break;
            chunks.push(p.slice(a, f));
            a = f + 1;
            k = f + 3;
          }
          const chunk = p.slice(a, j);
          if (chunk.length) chunks.push(chunk);
          else chunks[chunks.length - 1] = chunks[chunks.length - 1].concat(["-"]);
          for (let k2 = chunks.length - 1; k2 > 0; k2--) {
            const prev = chunks[k2 - 1], cur = chunks[k2];
            if (prev.length && cur.length && cp_compare(prev[prev.length - 1], cur[0]) > 0) {
              chunks[k2 - 1] = prev.slice(0, -1).concat(cur.slice(1));
              chunks.splice(k2, 1);
            }
          }
        }
        i = j + 1;
        const flat = chunks.map(ch => ch.join("")).join("-");
        if (flat === "") {
          out += "(?!)";
          continue;
        }
        if (flat === "!") {
          out += ".";
          continue;
        }
        let neg = false;
        if (chunks[0].length && chunks[0][0] === "!") {
          neg = true;
          chunks[0] = chunks[0].slice(1);
        }
        // tokens: characters, and RANGE between chunks; read as Python's re reads the set
        const toks = [];
        chunks.forEach((ch, ci) => {
          if (ci > 0) toks.push(null);
          for (const x of ch) toks.push(x);
        });
        let set = "";
        for (let t = 0; t < toks.length; t++) {
          const x = toks[t];
          if (x === null) {
            set += esc("-");
            continue;
          }
          if (t + 2 < toks.length && toks[t + 1] === null && toks[t + 2] !== null) {
            set += esc(x) + "-" + esc(toks[t + 2]);
            t += 2;
          } else set += esc(x);
        }
        out += set ? "[" + (neg ? "^" : "") + set + "]" : (neg ? "." : "(?!)");
      } else out += esc(c);
    }
    re = new RegExp("^(?:" + out + ")$", "su");
    _fn_cache.set(pat, re);
    return re;
  }

  // Python's str() of an argument value, for grant conditions `cmd(field=value)`
  function _py_str(v) {
    if (v === undefined || v === null) return "None";
    if (v === true) return "True";
    if (v === false) return "False";
    if (typeof v === "string") return v;
    if (typeof v === "number") {
      if (Number.isInteger(v) && Math.abs(v) <= Number.MAX_SAFE_INTEGER) return String(v);
      return L.values.numstr(v);
    }
    try { return L.values.dumps(v); } catch (e) { return String(v); }
  }

  // ----------------------------------------------------------------------------------------------------- mock host

  /* A host for tests and demos. grants: {caller: [pattern, ...]} (a plain object or a Map): the execution context is
     a caller name, allowed a command whose name matches a pattern (fnmatch), optionally `name(field=value)` to
     require an argument's value. Every invocation that reaches the host is recorded in `trace` as
     {caller, cmd, args, ok, result} (result: the value if ok, else the fault's code). */
  class MockHost extends Host {
    constructor(grants = null, domain = null) {
      super({ authorize: call => this._allowed(call), domain });
      this.grants = grants !== null && grants !== undefined ? grants : new Map();
      this.trace = [];
    }

    _patterns(caller) {
      const g = this.grants;
      if (g instanceof Map) return g.has(caller) ? g.get(caller) : [];
      if (typeof caller === "string" && Object.prototype.hasOwnProperty.call(g, caller)) return g[caller];
      return [];
    }

    _allowed(call) {
      for (const pat of this._patterns(call.context)) {
        const at = pat.indexOf("(");
        const name = at < 0 ? pat : pat.slice(0, at);
        const cond = at < 0 ? "" : pat.slice(at + 1);
        if (!fnmatchcase(call.name, name)) continue;
        if (cond) {
          const c = cond.replace(/\)+$/, "");
          const eq = c.indexOf("=");
          const field = eq < 0 ? c : c.slice(0, eq);
          const want = eq < 0 ? "" : c.slice(eq + 1);
          if (!(call.args instanceof Map) || _py_str(call.args.get(field)) !== want) continue;
        }
        return true;
      }
      return false;
    }

    _record(call, ok, result) {
      this.trace.push({ caller: call.context, cmd: call.name, args: call.args, ok, result });
    }

    invoke(call) {
      let r;
      try {
        r = super.invoke(call);
      } catch (f) {
        if (f instanceof Fault) this._record(call, false, f.code);
        throw f;
      }
      if (is_thenable(r)) return new _Traced(this, call, r);
      this._record(call, true, r);
      return r;
    }

    async traced(call, aw) {
      let r;
      try {
        r = await aw;
      } catch (ex) {
        if (ex instanceof Fault) {
          this._record(call, false, ex.code);
          throw ex;
        }
        this._record(call, false, "failed");
        throw new Fault("failed", `${call.name} failed: ${_exname(ex)}: ${_exmsg(ex)}`);
      }
      this._record(call, true, r);
      return r;
    }
  }

  /* A handler's promise, traced when awaited; close() traces it as not_awaited (a sync execute refuses a promise
     without awaiting it). */
  class _Traced {
    constructor(host, call, aw) {
      this.host = host;
      this.call = call;
      this.aw = aw;
      this.p = null;
    }

    then(onok, onerr) {
      if (this.p === null) this.p = this.host.traced(this.call, this.aw);
      return this.p.then(onok, onerr);
    }

    close() {
      if (typeof this.aw.close === "function") this.aw.close();
      else this.aw.then(undefined, () => {});      // never awaited: don't leave a rejection unhandled
      this.host._record(this.call, false, "not_awaited");
    }
  }

  // plain JSON (plain objects) -> Lisse data (Maps), iteratively; for matching fixture responses with dumps
  function _lisse_data(j) {
    const out = [null];
    const work = [[j, out, 0]];
    while (work.length) {
      const [x, box, slot] = work.pop();
      const put = v => { if (box instanceof Map) box.set(slot, v); else box[slot] = v; };
      if (Array.isArray(x)) {
        const nw = new Array(x.length).fill(null);
        put(nw);
        x.forEach((y, i) => work.push([y, nw, i]));
      } else if (is_rec(x)) {
        const nw = new Map();
        const ks = rec_keys(x);
        for (const k of ks) nw.set(k, null);
        put(nw);
        for (const k of ks) work.push([rec_get(x, k), nw, k]);
      } else put(x);
    }
    return out[0];
  }

  /* A MockHost from a JSON description (conformance/plans.json "hosts"): each command answers from `responses`
     ([[args, result]...], matched by equality), else `returns`, else fails with `fails` [code, message]. */
  function fixture_host(spec) {
    const { dumps } = L.values;
    const g = (o, k, d) => (o !== null && o !== undefined && rec_has(o, k) ? rec_get(o, k) : d);
    let domain = g(spec, "domain", null);
    if (domain !== null) {
      const types = g(domain, "types", {});
      const dm = new Map();
      for (const k of rec_keys(types)) dm.set(k, Array.from(g(rec_get(types, k), "implements", [])));
      domain = dm;
    }
    const h = new MockHost(g(spec, "grants", new Map()), domain);

    function handler(c) {
      const table = new Map();
      for (const [a, r] of g(c, "responses", [])) table.set(dumps(_lisse_data(a)), r);
      return call => {
        const key = dumps(call.args);
        if (table.has(key)) return table.get(key);
        if (rec_has(c, "returns")) return rec_get(c, "returns");
        const [code, msg] = g(c, "fails", ["failed", "no response"]);
        throw new Fault(code, msg);
      };
    }

    const commands = g(spec, "commands", {});
    for (const name of rec_keys(commands)) {
      const c = rec_get(commands, name);
      h.command(name, g(c, "input", "{}"), g(c, "output", "Any"), handler(c));
    }
    return h;
  }

  L.host = { KEYWORDS, HostCall, Host, _own, allow_all, _check_name, read_type, RefValue, _ref, REF, ref_ctor,
    fnmatchcase, _fn_regex, _py_str, MockHost, _Traced, fixture_host };
})();
