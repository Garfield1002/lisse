/* Modules (spec/modules.md): records of top-level bindings, resolved through a loader the embedder supplies. Port of
 * lisse/modules.py, without DirectoryLoader (no file system in a browser) and without surface source (no parser:
 * a loader gives module envelopes {"lisse": 1, "module": E}; a string is refused with the fault `module`).
 *
 * A program's free names that are neither its own values, the host's, nor the standard library's are looked up as
 * modules: `foo` is the module `foo`; `a.b.f` (a literal path) may be the module `a.b`. Dependencies are found the
 * same way in each module, loaded first (depth-first, in name order), each once per runtime; a cycle is refused.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Global, cp_compare } = L.values;
  const { prepare, CoreError, VERSION } = L.core;
  const { is_rec, rec_keys, rec_has, rec_get } = L.plans.H;

  const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;

  function module_fault(msg) { return new Fault("module", msg); }

  /* A module name: identifiers joined by dots (a, a.b). */
  function valid_name(name) {
    const { KEYWORDS } = L.host;
    const { SPECIAL } = L.core;
    return typeof name === "string" && name.split(".").every(s => NAME.test(s) && !KEYWORDS.has(s) &&
      !SPECIAL.has(s) && s !== "_");
  }

  // --------------------------------------------------------------------------------------------------- loaders

  /* Modules from a table: name -> module envelope {"lisse": 1, "module": E} (a Map or a plain object). Call it as
     loader(name); it is a function, as any loader is. */
  function DictLoader(modules) {
    const table = new Map(modules instanceof Map ? modules : Object.entries(modules));
    const loader = name => (table.has(name) ? table.get(name) : null);
    loader.modules = table;
    return loader;
  }

  // ------------------------------------------------------------------------------------------------- discovery

  function _get_head(x) { return x instanceof Global && (x.name === "get" || x.name === "lisse:get"); }

  /* Map {root: Map(path key -> path array)} for a prepared expression: every free (Global) name, with the literal
     field paths read from it (`a.b.c` gives [a], [a, b], [a, b, c]). */
  function free_paths(e) {
    const out = new Map();
    const add = path => {
      let m = out.get(path[0]);
      if (m === undefined) out.set(path[0], m = new Map());
      m.set(JSON.stringify(path), path);
    };
    const work = [e];
    while (work.length) {
      const x = work.pop();
      if (x instanceof Global) add([x.name]);
      else if (Array.isArray(x)) {
        if (x.length && x[0] === "quote") continue;
        if (x.length === 3 && _get_head(x[0])) {
          const path = _path(x);
          if (path !== null) add(path);
        }
        work.push(...x);
      } else if (is_rec(x)) {
        for (const k of rec_keys(x)) work.push(rec_get(x, k));
      }
    }
    return out;
  }

  function _path(x) {
    const keys = [];
    while (Array.isArray(x) && x.length === 3 && _get_head(x[0])) {
      const k = x[2];
      if (!(Array.isArray(k) && k.length === 2 && k[0] === "quote" && typeof k[1] === "string")) return null;
      keys.push(k[1]);
      x = x[1];
    }
    if (!(x instanceof Global)) return null;
    return [x.name].concat(keys.reverse());
  }

  function _cmp_tuple(a, b) {          // Python's tuple order on tuples of strings
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
      const c = cp_compare(a[i], b[i]);
      if (c) return c;
    }
    return a.length - b.length;
  }

  // -------------------------------------------------------------------------------------------------- resolver

  /* The modules of one runtime. loader(name) -> envelope or null. reserved(name) tells a name that is not a
     module's (host or library). evaluate(prepared, bindings) evaluates a module's expression. */
  class Modules {
    constructor(loader, reserved, evaluate) {
      if (typeof loader !== "function") throw new TypeError("modules: a loader is a function name -> envelope | null");
      this.loader = loader;
      this.reserved = reserved;
      this.evaluate = evaluate;
      this.sources = new Map();     // name -> source/envelope or null (asked once)
      this.compiled = new Map();    // name -> prepared expression
      this.loaded = new Map();      // name -> record
      this.deps = new Map();        // name -> sorted module names it reads
    }

    exists(name) {
      if (!this.sources.has(name)) {
        let src = this.loader(name);
        if (src === undefined) src = null;
        if (src !== null && typeof src !== "string" && !is_rec(src))
          throw new TypeError(`modules: the loader gave ${src === null ? "null" : typeof src} for ${name}`);
        this.sources.set(name, src);
      }
      return this.sources.get(name) !== null;
    }

    compile(name) {
      const e = this.compiled.get(name);
      if (e !== undefined) return e;
      const src = this.sources.get(name);
      let ast;
      if (typeof src === "string") {
        throw module_fault(`module ${name}: surface source needs the parser, which this implementation doesn't ` +
          "have (no parser): give a module envelope {\"lisse\": 1, \"module\": E}");
      } else {
        const ks = rec_keys(src);
        const ver = rec_get(src, "lisse");
        if (!(ks.length === 2 && rec_has(src, "lisse") && rec_has(src, "module")) || !Number.isInteger(ver) ||
          ver !== VERSION)
          throw module_fault(`module ${name}: a module envelope is {"lisse": ${VERSION}, "module": E}`);
        ast = rec_get(src, "module");
      }
      let pe;
      try {
        pe = prepare(ast);
      } catch (ex) {
        if (ex instanceof CoreError) throw module_fault(`module ${name}: not canonical: ${ex.message}`);
        throw ex;
      }
      this.compiled.set(name, pe);
      return pe;
    }

    /* For an expression: [Map {root: binding plan}, the sorted module names it needs]. A plan is ["module", name]
       or ["ns", Map(path key -> [path, name])] (a namespace: modules under a prefix that is no module itself).
       exclude: names that are the evaluation's own values (a Map or a Set). */
    plan(e, exclude = new Set()) {
      const plans = new Map(), needed = new Set();
      const fp = free_paths(e);
      for (const root of Array.from(fp.keys()).sort(cp_compare)) {
        if (exclude.has(root) || this.reserved(root) || !valid_name(root)) continue;
        const paths = Array.from(fp.get(root).values()).sort((p, q) => (p.length - q.length) || _cmp_tuple(p, q));
        const found = new Map();      // module name -> its path
        for (const path of paths) {
          const hits = [];
          for (let i = 1; i <= path.length; i++) {
            const n = path.slice(0, i).join(".");
            if (this.exists(n)) hits.push(n);
          }
          if (hits.length > 1) throw module_fault(`modules ${hits.join(" and ")} conflict: ${hits[0]} would hide ${hits[1]}`);
          if (hits.length) found.set(hits[0], hits[0].split("."));
        }
        if (found.has(root)) {
          plans.set(root, ["module", root]);
          needed.add(root);
        } else if (found.size) {
          const subs = Array.from(found.entries()).map(([n, p]) => [p, n]);
          for (const [p] of subs) {  // a namespace's modules can't sit under one another (checked per path above)
            for (const [q] of subs) {
              if (p !== q && q.length >= p.length && p.every((s, i) => q[i] === s))
                throw module_fault(`modules ${p.join(".")} and ${q.join(".")} conflict`);
            }
          }
          plans.set(root, ["ns", subs]);
          for (const [, n] of subs) needed.add(n);
        }
      }
      return [plans, Array.from(needed).sort(cp_compare)];
    }

    /* Map {root: module record, or namespace record of module records} for plans. */
    bindings(plans) {
      const out = new Map();
      for (const [root, [kind, info]] of plans) {
        if (kind === "module") out.set(root, this.loaded.get(info));
        else {
          const ns = new Map();
          for (const [path, name] of info.slice().sort((a, b) => _cmp_tuple(a[0], b[0]))) {
            let node = ns;
            for (const seg of path.slice(1, -1)) {
              if (!node.has(seg)) node.set(seg, new Map());
              node = node.get(seg);
            }
            node.set(path[path.length - 1], this.loaded.get(name));
          }
          out.set(root, ns);
        }
      }
      return out;
    }

    /* Load modules (and what they need), depth-first in name order; each once. */
    load(names) {
      const stack = names.slice().reverse().map(n => [n, null]);
      const active = [];
      while (stack.length) {
        let [name, plans] = stack.pop();
        if (this.loaded.has(name)) continue;
        if (plans === null) {
          if (active.includes(name)) {
            const cycle = active.slice(active.indexOf(name)).concat([name]);
            throw module_fault(`a dependency cycle: ${cycle.join(" -> ")}`);
          }
          if (!this.exists(name)) throw module_fault(`no module ${name}`);
          const e = this.compile(name);
          let needed;
          [plans, needed] = this.plan(e);
          this.deps.set(name, needed);
          active.push(name);
          stack.push([name, plans]);
          for (const n of needed.slice().reverse()) if (!this.loaded.has(n)) stack.push([n, null]);
          continue;
        }
        for (const n of this.deps.get(name)) {
          if (!this.loaded.has(n)) {      // it was on the active path when pushed: a cycle
            const cycle = active.includes(n) ? active.slice(active.indexOf(n)).concat([n]) : [name, n];
            throw module_fault(`a dependency cycle: ${cycle.join(" -> ")}`);
          }
        }
        let rec;
        try {
          rec = this.evaluate(this.compiled.get(name), this.bindings(plans));
        } catch (f) {
          if (!(f instanceof Fault) || f.code === "cancelled" || f.code === "internal") throw f;
          throw new Fault(f.code, `in module ${name}: ${f.message}`);
        }
        if (!(rec instanceof Map)) throw module_fault(`module ${name} is not a record of bindings`);
        this.loaded.set(name, rec);
        active.pop();
      }
      return names.map(n => this.loaded.get(n));
    }
  }

  L.modules = { NAME, module_fault, valid_name, DictLoader, _get_head, free_paths, _path, Modules };
})();
