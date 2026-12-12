/* Modules (spec/modules.md): records of top-level bindings, resolved through a loader the embedder supplies. Port of
 * lisse/modules.py: a loader gives surface source (parsed by js/lisse/parser.js) or a module envelope
 * {"lisse": 1, "module": E}. DirectoryLoader needs Node (a browser has no file system).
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
  // read at load time: init.js later replaces L.machine (the module) by the API's machine() function
  const { POLL_EVERY } = L.machine;

  const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
  const MAX_NAME = 1024;     // characters in a module name: a longer path is read as fields, never asked of a loader

  function module_fault(msg) { return new Fault("module", msg); }

  /* One part of a module name: an identifier, not a keyword, special form or `_`. */
  function _segment(s) {
    return typeof s === "string" && NAME.test(s) && !L.parser.KEYWORDS.has(s) && !L.core.SPECIAL.has(s) && s !== "_";
  }

  /* A module name: identifiers joined by dots (a, a.b), at most MAX_NAME characters. */
  function valid_name(name) {
    return typeof name === "string" && name.length <= MAX_NAME && name.split(".").every(_segment);
  }

  // --------------------------------------------------------------------------------------------------- loaders

  /* Modules from a table: name -> surface source (a string) or a module envelope {"lisse": 1, "module": E} (a Map
     or a plain object). Call it as loader(name); it is a function, as any loader is. */
  function DictLoader(modules) {
    const table = new Map(modules instanceof Map ? modules : Object.entries(modules));
    const loader = name => (table.has(name) ? table.get(name) : null);
    loader.modules = table;
    return loader;
  }

  /* Modules from a directory (Node only): `a.b` is ROOT/a/b.lis. Only names made of identifiers are looked up, and
     a file that resolves (through links) outside ROOT is refused: a program can't name a path. Read as Python's
     open(encoding="utf-8") reads: strict UTF-8, a BOM kept, \r\n and \r as \n, at most MAX_SOURCE + 1 characters
     (enough for the parser to refuse it). Call it as loader(name). */
  function DirectoryLoader(root) {
    if (typeof require !== "function") throw new TypeError("DirectoryLoader needs Node's file system");
    const fs = require("fs"), path = require("path");
    const realpath = p => {         // os.path.realpath: a path that doesn't exist is resolved as far as it can be
      try {
        return fs.realpathSync(p);
      } catch (e) {
        return path.resolve(p);
      }
    };
    const base = realpath(root);
    const MAX_SOURCE = L.parser.MAX_SOURCE;
    const loader = name => {
      if (!valid_name(name))
        return null;
      const real = realpath(path.join(base, ...name.split(".")) + ".lis");
      const inside = real === base || real.startsWith(base.endsWith(path.sep) ? base : base + path.sep);
      let file = false;
      try {
        file = inside && fs.statSync(real).isFile();
      } catch (e) { /* not a file */ }
      if (!file)
        return null;
      try {
        return _read_source(fs, real, MAX_SOURCE + 1);
      } catch (ex) {                  // the message names the module, never the host path
        throw module_fault(`module ${name}: its file can't be read (${_py_error_name(ex)})`);
      }
    };
    loader.root = base;
    return loader;
  }

  function _read_source(fs, file, chars) {
    const limit = chars * 4;          // UTF-8: at most 4 bytes a character
    const buf = Buffer.alloc(limit);
    const fd = fs.openSync(file, "r");
    let n = 0;
    try {
      for (let got = -1; got !== 0 && n < limit; n += got) got = fs.readSync(fd, buf, n, limit - n, null);
    } finally {
      fs.closeSync(fd);
    }
    const text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true })
      .decode(buf.subarray(0, n), { stream: n === limit })     // cut mid-character only past the limit
      .replace(/\r\n?/g, "\n");
    let k = 0, count = 0;
    while (k < text.length && count < chars) {
      const c = text.charCodeAt(k);
      k += c >= 0xD800 && c <= 0xDBFF && k + 1 < text.length ? 2 : 1;
      count++;
    }
    return text.slice(0, k);
  }

  function _py_error_name(ex) {       // what Python's open() and read() would raise
    if (ex instanceof TypeError && ex.code === "ERR_ENCODING_INVALID_ENCODED_DATA") return "UnicodeDecodeError";
    const names = { ENOENT: "FileNotFoundError", EACCES: "PermissionError", EPERM: "PermissionError",
      EISDIR: "IsADirectoryError", ENOTDIR: "NotADirectoryError" };
    return names[ex && ex.code] || "OSError";
  }

  // ------------------------------------------------------------------------------------------------- discovery

  function _get_head(x) { return x instanceof Global && (x.name === "get" || x.name === "lisse:get"); }

  function _quoted_str(k) { return Array.isArray(k) && k.length === 2 && k[0] === "quote" && typeof k[1] === "string"; }

  /* Map {root: trie} for a prepared expression: every free (Global) name, with the literal field paths read from it
     as a trie Map {segment: trie} (`a.b.c` gives a -> b -> c). A path stops at the first segment that is no
     identifier (a["b c"]), or where the name would pass MAX_NAME: what follows is read as plain fields. Each get
     chain is walked once, from its outermost get, so this is linear in the size of e. tick() is called once per
     node. Never spreads an array into arguments: a node may have any number of elements. */
  function free_paths(e, tick = null) {
    const out = new Map();
    const work = [e];
    while (work.length) {
      let x = work.pop();
      if (tick !== null) tick();
      if (x instanceof Global) {
        if (!out.has(x.name)) out.set(x.name, new Map());
      } else if (Array.isArray(x)) {
        if (x.length && x[0] === "quote") continue;
        if (x.length === 3 && _get_head(x[0])) {
          let keys = [];            // the literal keys read below the last computed one, outermost first
          while (Array.isArray(x) && x.length === 3 && _get_head(x[0])) {
            if (tick !== null) tick();
            work.push(x[0]);
            if (_quoted_str(x[2])) keys.push(x[2][1]);
            else {
              work.push(x[2]);
              keys = [];
            }
            x = x[1];
          }
          if (x instanceof Global) _add_path(out, x.name, keys);
          else work.push(x);
        } else {
          for (const c of x) work.push(c);
        }
      } else if (is_rec(x)) {
        for (const k of rec_keys(x)) work.push(rec_get(x, k));
      }
    }
    return out;
  }

  /* keys: outermost first, so the path is read from the end. */
  function _add_path(out, root, keys) {
    let node = out.get(root);
    if (node === undefined) out.set(root, node = new Map());
    let size = root.length;
    for (let i = keys.length - 1; i >= 0; i--) {
      const s = keys[i];
      size += 1 + s.length;
      if (!_segment(s) || size > MAX_NAME) break;
      let next = node.get(s);
      if (next === undefined) node.set(s, next = new Map());
      node = next;
    }
  }

  function _cmp_tuple(a, b) {          // Python's tuple order on tuples of strings
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
      const c = cp_compare(a[i], b[i]);
      if (c) return c;
    }
    return a.length - b.length;
  }

  // -------------------------------------------------------------------------------------------------- resolver

  /* The modules of one runtime. loader(name) -> source, envelope or null. reserved(name) tells a name that is not a
     module's (host or library). evaluate(prepared, bindings) evaluates a module's expression. poll: the
     embedder's, called regularly while finding modules and before each call to the loader. */
  class Modules {
    constructor(loader, reserved, evaluate, poll = null) {
      if (typeof loader !== "function") throw new TypeError("modules: a loader is a function name -> source | envelope | null");
      this.loader = loader;
      this.reserved = reserved;
      this.evaluate = evaluate;
      this.poll = poll === undefined ? null : poll;
      this.ticks = 0;
      this.sources = new Map();     // name -> source/envelope or null (asked once)
      this.compiled = new Map();    // name -> prepared expression
      this.loaded = new Map();      // name -> record
      this.deps = new Map();        // name -> sorted module names it reads (modules loaded successfully)
    }

    tick() {
      this.ticks += 1;
      if (this.poll !== null && this.ticks % POLL_EVERY === 0) this.poll();
    }

    exists(name) {
      if (!this.sources.has(name)) {
        if (this.poll !== null) this.poll();
        let src;
        try {
          src = this.loader(name);
        } catch (ex) {
          if (ex instanceof Fault) {
            if (ex.code === "cancelled" || ex.code === "internal" || ex.code === "module") throw ex;
            throw module_fault(`module ${name}: the loader failed (${ex.code})`);
          }
          // its text may hold host details (paths): only its kind is reported
          const kind = ex !== null && typeof ex === "object" && ex.constructor && typeof ex.constructor.name === "string"
            ? ex.constructor.name : typeof ex;
          throw module_fault(`module ${name}: the loader failed (${kind})`);
        }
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
        const { parse_module, ParseError } = L.parser;
        try {
          ast = parse_module(src);
        } catch (ex) {
          if (ex instanceof ParseError) throw module_fault(`module ${name}: ${ex.line}:${ex.col}: ${ex.message}`);
          throw ex;
        }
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
       or ["ns", [[path, name], ...]] (a namespace: modules under a prefix that is no module itself). Every literal
       path's prefixes are asked of the loader (each trie node once, depth-first, children in name order); a module
       under another module is a conflict. exclude: names that are the evaluation's own values (a Map or a Set). */
    plan(e, exclude = new Set()) {
      const plans = new Map(), needed = new Set();
      const fp = free_paths(e, () => this.tick());
      for (const root of Array.from(fp.keys()).sort(cp_compare)) {
        if (exclude.has(root) || this.reserved(root) || !valid_name(root)) continue;
        const found = [];             // [path, name]
        const stack = [[root, fp.get(root), null]];     // name, its trie node, the module above it (or null)
        while (stack.length) {
          let [name, kids, above] = stack.pop();
          this.tick();
          if (this.exists(name)) {
            if (above !== null) throw module_fault(`modules ${above} and ${name} conflict: ${above} would hide ${name}`);
            found.push([name.split("."), name]);
            above = name;
          }
          const segs = Array.from(kids.keys()).sort(cp_compare);
          for (let i = segs.length - 1; i >= 0; i--) stack.push([name + "." + segs[i], kids.get(segs[i]), above]);
        }
        if (found.length === 1 && found[0][1] === root) plans.set(root, ["module", root]);
        else if (found.length) plans.set(root, ["ns", found]);
        for (const [, n] of found) needed.add(n);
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

    /* The record of module `name` (a valid name), found as a program reading the literal path `name` would find
       it: if a prefix of it is a module too (`a` for `a.b`), that is a conflict. */
    module(name) {
      const parts = name.split(".");
      const above = [];
      for (let i = 1; i < parts.length; i++) {
        const p = parts.slice(0, i).join(".");
        if (this.exists(p)) above.push(p);
      }
      if (!this.exists(name)) throw module_fault(`no module ${name}`);
      if (above.length) throw module_fault(`modules ${above[0]} and ${name} conflict: ${above[0]} would hide ${name}`);
      return this.load([name])[0];
    }

    /* Load modules (and what they need), depth-first in name order; each once. */
    load(names) {
      const stack = names.slice().reverse().map(n => [n, null]);
      const active = [], on_path = new Set(), deps = new Map();
      while (stack.length) {
        let [name, plans] = stack.pop();
        if (this.loaded.has(name)) continue;
        if (plans === null) {
          if (on_path.has(name)) {
            const cycle = active.slice(active.indexOf(name)).concat([name]);
            throw module_fault(`a dependency cycle: ${cycle.join(" -> ")}`);
          }
          if (!this.exists(name)) throw module_fault(`no module ${name}`);
          const e = this.compile(name);
          let needed;
          [plans, needed] = this.plan(e);
          deps.set(name, needed);
          active.push(name);
          on_path.add(name);
          stack.push([name, plans]);
          for (let i = needed.length - 1; i >= 0; i--) if (!this.loaded.has(needed[i])) stack.push([needed[i], null]);
          continue;
        }
        for (const n of deps.get(name)) {
          if (!this.loaded.has(n)) {      // it was on the active path when pushed: a cycle
            const cycle = on_path.has(n) ? active.slice(active.indexOf(n)).concat([n]) : [name, n];
            throw module_fault(`a dependency cycle: ${cycle.join(" -> ")}`);
          }
        }
        let rec;
        try {
          rec = this.evaluate(this.compiled.get(name), this.bindings(plans));
        } catch (f) {
          if (!(f instanceof Fault) || f.code === "cancelled" || f.code === "internal") throw f;
          throw new Fault(f.code, `in module ${name}: ${f.message}`, f.origin);
        }
        if (!(rec instanceof Map)) throw module_fault(`module ${name} is not a record of bindings`);
        this.loaded.set(name, rec);
        this.deps.set(name, deps.get(name));     // only now: a module that failed to load isn't reported
        on_path.delete(active.pop());
      }
      return names.map(n => this.loaded.get(n));
    }
  }

  L.modules = { NAME, MAX_NAME, module_fault, valid_name, DictLoader, DirectoryLoader, _get_head, free_paths, Modules };
})();
