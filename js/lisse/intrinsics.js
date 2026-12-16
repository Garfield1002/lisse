/* Intrinsics (spec/composition.md §7.2): optional, typed, pure functions this executor provides, in the standard
 * namespace `intrinsic` (names, get, require, signature). Mirrors lisse/intrinsics.py: the same catalogue and the
 * same regular expression engine (a Pike VM: linear time, leftmost-first, captures as a backtracking engine gives
 * them). sha256 and sha1 need Node's crypto (createHash with copy); without it digest.new gives the fault
 * `unsupported` for them (crc32 is always here). Positions are code points, as in Python.
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NONE, Native, describe, quote, poll_now } = L.values;
  const { Bytes } = L.extension;
  const T = L.types;
  const { LIB } = L.stdlib;

  // ------------------------------------------------------------------------------------------------------- digests

  class Digest {
    /* A digest state: opaque and immutable (update gives a new one). No equality, not encodable. */
    constructor(algorithm, state) {
      this.algorithm = algorithm;
      this.state = state;          // a crypto Hash (never updated in place) or a crc32
      Object.freeze(this);
    }

    toString() { return `<digest ${this.algorithm}>`; }
  }
  Digest.prototype.KIND = "digest";
  Digest.prototype.DESCRIBE = "Digest";

  const ALGORITHMS = ["crc32", "sha1", "sha256"];

  let crypto = null;               // Node's crypto, when it can copy a hash state
  try {
    if (typeof require === "function") {
      const c = require("crypto");
      if (c && typeof c.createHash === "function" && typeof c.createHash("sha256").copy === "function") crypto = c;
    }
  } catch (e) {
    crypto = null;
  }

  const CRC_TABLE = (() => {
    const t = new Uint32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1;
      t[n] = c >>> 0;
    }
    return t;
  })();

  function crc32(data, crc) {
    let c = (crc ^ 0xFFFFFFFF) >>> 0;
    for (let i = 0; i < data.length; i++) c = CRC_TABLE[(c ^ data[i]) & 0xFF] ^ (c >>> 8);
    return (c ^ 0xFFFFFFFF) >>> 0;
  }

  function _new(algorithm) {
    if (typeof algorithm !== "string")
      throw new Fault("type", `digest.new: the algorithm is a Str, got ${describe(algorithm)}`);
    if (!ALGORITHMS.includes(algorithm))
      throw new Fault("arg", `digest.new: unknown algorithm ${quote(algorithm)} (crc32, sha1, sha256)`);
    if (algorithm === "crc32") return new Digest("crc32", 0);
    if (crypto === null) throw new Fault("unsupported", `digest.new: ${algorithm} is not available in this executor`);
    return new Digest(algorithm, crypto.createHash(algorithm));
  }

  function _update(d, data) {
    if (d.algorithm === "crc32") return new Digest("crc32", crc32(data.data, d.state));
    const h = d.state.copy();
    h.update(data.data);
    return new Digest(d.algorithm, h);
  }

  function _hex(d) {
    return d.algorithm === "crc32" ? d.state.toString(16).padStart(8, "0") : d.state.copy().digest("hex");
  }

  function _digest_bytes(algorithm, data) { return _hex(_update(_new(algorithm), data)); }

  // ----------------------------------------------------------------------------------------- regular expressions
  // The dialect: see lisse/intrinsics.py (the same parser, compiler and machine, line for line), with its extended
  // dialect (named groups, flags i m s, \b \B \A \z) for the standard namespace `regex` (textlib.js).

  const MAX_REPEAT = 1000;
  const MAX_PROGRAM = 50000;
  const MAX_STATE = 1 << 23;   // instructions x slots: what one step of the machine may hold
  const MAX_NEST = 100;
  const MAX_CP = 0x10FFFF;

  const _D = [[48, 57]];
  const _W = [[48, 57], [65, 90], [95, 95], [97, 122]];
  const _S = [[9, 13], [32, 32]];

  function _complement(rs) {
    const out = [];
    let lo = 0;
    for (const [a, b] of rs) {
      if (a > lo) out.push([lo, a - 1]);
      lo = b + 1;
    }
    if (lo <= MAX_CP) out.push([lo, MAX_CP]);
    return out;
  }

  function _normal(rs) {
    const sorted = rs.slice().sort((x, y) => x[0] - y[0] || x[1] - y[1]);
    const out = [];
    for (const [a, b] of sorted) {
      if (out.length && a <= out[out.length - 1][1] + 1) {
        if (b > out[out.length - 1][1]) out[out.length - 1] = [out[out.length - 1][0], b];
      } else out.push([a, b]);
    }
    return out;
  }

  const _CLASSES = { d: _D, w: _W, s: _S, D: _complement(_D), W: _complement(_W), S: _complement(_S) };
  const _SIMPLE = { n: 10, t: 9, r: 13, f: 12, v: 11 };
  const has = (o, k) => Object.prototype.hasOwnProperty.call(o, k);

  class RegexError extends Error {
    constructor(message, pos = null) {
      super(message);
      this.text = pos === null ? message : `${message} at ${pos}`;
    }
  }

  function _ascii_alnum(c) { return (c >= "0" && c <= "9") || (c >= "a" && c <= "z") || (c >= "A" && c <= "Z"); }

  const cp = c => c.codePointAt(0);

  function _cp_len(s) {
    let n = 0;
    for (const _ of s) n += 1;
    return n;
  }

  let _FOLD = null;

  function _fold_table() {
    /* [[code point, members of its case class]], sorted: see lisse/intrinsics.py _fold_table. */
    if (_FOLD === null) {
      const classes = new Map();
      for (let c = 0; c < 0x20000; c++) {
        if (c >= 0xD800 && c <= 0xDFFF) continue;
        const ch = String.fromCodePoint(c);
        let u = ch.toUpperCase();
        if (_cp_len(u) !== 1) u = ch;
        let low = u.toLowerCase();
        if (_cp_len(low) !== 1) low = u;
        const k = low.codePointAt(0);
        if (!classes.has(k)) classes.set(k, []);
        classes.get(k).push(c);
      }
      const table = [];
      for (const members of classes.values())
        if (members.length > 1) for (const m of members) table.push([m, members]);
      table.sort((x, y) => x[0] - y[0]);
      _FOLD = table;
    }
    return _FOLD;
  }

  function _fold(ranges) {
    /* ranges (normal: sorted, disjoint) closed under case folding. */
    const out = ranges.slice(), n = ranges.length;
    let j = 0;
    for (const [c, members] of _fold_table()) {
      while (j < n && ranges[j][1] < c) j += 1;
      if (j === n) break;
      if (ranges[j][0] <= c) for (const m of members) out.push([m, m]);
    }
    return _normal(out);
  }

  const _ASSERTIONS = ["bol", "eol", "bol_m", "eol_m", "wordb", "nwordb"];
  const _FLAGS = "ims";

  function _is_word(c) { return (c >= 48 && c <= 57) || (c >= 65 && c <= 90) || c === 95 || (c >= 97 && c <= 122); }

  class _Parser {
    constructor(src, extended = false) {
      this.s = Array.from(src);
      this.i = 0;
      this.n = this.s.length;
      this.groups = 0;
      this.ext = extended;
      this.names = new Map();
      this.flags = new Set();
      if (extended) this.leading_flags();
    }

    leading_flags() {
      /* (?ims) at the very start: the flags for the whole pattern. */
      if (!(this.s[0] === "(" && this.s[1] === "?")) return;
      let j = 2;
      while (j < this.n && _FLAGS.includes(this.s[j])) j += 1;
      if (j > 2 && j < this.n && this.s[j] === ")") {
        this.flags = this.read_flags(this.s.slice(2, j), 0);
        this.i = j + 1;
      }
    }

    read_flags(text, at) {
      const out = new Set();
      for (const f of text) {
        if (!_FLAGS.includes(f)) throw new RegexError("unknown flag", at);
        if (out.has(f)) throw new RegexError("repeated flag", at);
        out.add(f);
      }
      return out;
    }

    group_head(at) {
      /* After "(?" in the extended dialect: ["name", name] or ["flags", flags]. */
      const s = this.s;
      if ((s[this.i] === "P" && s[this.i + 1] === "<") || s[this.i] === "<") {
        this.i += s[this.i] === "P" ? 2 : 1;
        const j = this.i;
        while (this.i < this.n && (s[this.i] === "_" || _ascii_alnum(s[this.i]))) this.i += 1;
        const name = s.slice(j, this.i).join("");
        if (!name || (name[0] >= "0" && name[0] <= "9") || this.peek() !== ">")
          throw new RegexError("bad group name", at);
        if (this.names.has(name)) throw new RegexError("repeated group name", at);
        this.i += 1;
        return ["name", name];
      }
      const j = this.i;
      while (this.i < this.n && s[this.i] !== ":" && s[this.i] !== ")") this.i += 1;
      if (this.peek() !== ":") throw new RegexError("unknown group syntax", at);
      const text = s.slice(j, this.i), dash = text.indexOf("-");
      const on = this.read_flags(dash < 0 ? text : text.slice(0, dash), at);
      const off = this.read_flags(dash < 0 ? [] : text.slice(dash + 1), at);
      for (const f of on) if (off.has(f)) throw new RegexError("repeated flag", at);
      this.i += 1;
      const flags = new Set([...this.flags, ...on]);
      for (const f of off) flags.delete(f);
      return ["flags", flags];
    }

    fold(ranges) { return this.flags.has("i") ? _fold(ranges) : ranges; }

    peek() { return this.i < this.n ? this.s[this.i] : null; }

    alt(depth) {
      const branches = [this.cat(depth)];
      while (this.peek() === "|") {
        this.i += 1;
        branches.push(this.cat(depth));
      }
      return branches.length === 1 ? branches[0] : ["alt", branches];
    }

    cat(depth) {
      const items = [];
      while (this.i < this.n && this.s[this.i] !== "|" && this.s[this.i] !== ")") items.push(this.quant(this.atom(depth)));
      return items.length === 1 ? items[0] : ["cat", items];
    }

    atom(depth) {
      const c = this.s[this.i], at = this.i;
      if (c === "(") {
        if (depth >= MAX_NEST) throw new RegexError("groups nested too deeply", at);
        this.i += 1;
        let idx = null;
        const outer = this.flags;
        if (this.peek() === "?") {
          if (this.ext) {
            this.i += 1;
            const [kind, v] = this.group_head(at);
            if (kind === "name") {
              this.groups += 1;
              idx = this.groups;
              this.names.set(v, idx);
            } else this.flags = v;
          } else if (this.s[this.i + 1] !== ":") throw new RegexError("unknown group syntax", at);
          else this.i += 2;
        } else {
          this.groups += 1;
          idx = this.groups;
        }
        const inner = this.alt(depth + 1);
        this.flags = outer;
        if (this.peek() !== ")") throw new RegexError("missing )", at);
        this.i += 1;
        return ["group", idx, inner];
      }
      if ("*+?{".includes(c)) throw new RegexError("nothing to repeat", at);
      if (c === "[") return this.cls();
      this.i += 1;
      if (c === ".") return ["set", this.flags.has("s") ? [] : [[10, 10]], true];
      if (c === "^") return [this.flags.has("m") ? "bol_m" : "bol"];
      if (c === "$") return [this.flags.has("m") ? "eol_m" : "eol"];
      if (c === "\\") {
        const e = this.s[this.i];
        if (this.ext && e !== undefined && "bBAz".includes(e)) {
          this.i += 1;
          return [{ b: "wordb", B: "nwordb", A: "bol", z: "eol" }[e]];
        }
        this.i -= 1;
        const [kind, v] = this.escape();
        return kind === "set" ? ["set", this.fold(v), false] : ["set", this.fold([[v, v]]), false];
      }
      return ["set", this.fold([[cp(c), cp(c)]]), false];
    }

    escape() {
      /* At a backslash: ["set", ranges] or ["one", code point]. */
      const at = this.i;
      if (at + 1 >= this.n) throw new RegexError("trailing \\", at);
      const e = this.s[at + 1];
      this.i += 2;
      if (has(_CLASSES, e)) return ["set", _CLASSES[e]];
      if (has(_SIMPLE, e)) return ["one", _SIMPLE[e]];
      if (_ascii_alnum(e)) throw new RegexError("unknown escape \\" + e, at);
      return ["one", cp(e)];
    }

    number() {
      let v = 0;
      const j = this.i;
      while (this.i < this.n && this.s[this.i] >= "0" && this.s[this.i] <= "9") {
        v = Math.min(v * 10 + cp(this.s[this.i]) - 48, 100000);
        this.i += 1;
      }
      return this.i > j ? v : null;
    }

    quant(atom) {
      const c = this.peek(), at = this.i;
      if (c === null || !"*+?{".includes(c)) return atom;
      if (_ASSERTIONS.includes(atom[0])) throw new RegexError("nothing to repeat", at);
      this.i += 1;
      let lo, hi;
      if (c === "*") [lo, hi] = [0, null];
      else if (c === "+") [lo, hi] = [1, null];
      else if (c === "?") [lo, hi] = [0, 1];
      else {
        lo = this.number();
        if (lo === null) throw new RegexError("bad repetition", at);
        hi = lo;
        if (this.peek() === ",") {
          this.i += 1;
          hi = this.number();
        }
        if (this.peek() !== "}") throw new RegexError("bad repetition", at);
        this.i += 1;
        if (lo > MAX_REPEAT || (hi !== null && hi > MAX_REPEAT))
          throw new RegexError(`repetition count above ${MAX_REPEAT}`, at);
        if (hi !== null && hi < lo) throw new RegexError("bad repetition", at);
      }
      let greedy = true;
      if (this.peek() === "?") {
        this.i += 1;
        greedy = false;
      }
      if (this.i < this.n && "*+?{".includes(this.s[this.i])) throw new RegexError("multiple repeat", this.i);
      return ["rep", atom, lo, hi, greedy];
    }

    cls() {
      const at = this.i;
      this.i += 1;
      let neg = false;
      if (this.peek() === "^") {
        neg = true;
        this.i += 1;
      }
      const ranges = [];
      let first = true;
      for (;;) {
        if (this.i >= this.n) throw new RegexError("missing ]", at);
        if (this.s[this.i] === "]" && !first) {
          this.i += 1;
          break;
        }
        first = false;
        const item_at = this.i;
        const lo = this.item();
        if (lo[0] === "one" && this.peek() === "-" && this.i + 1 < this.n && this.s[this.i + 1] !== "]") {
          this.i += 1;
          const hi = this.item();
          if (hi[0] !== "one" || hi[1] < lo[1]) throw new RegexError("bad range", item_at);
          ranges.push([lo[1], hi[1]]);
        } else if (lo[0] === "one") ranges.push([lo[1], lo[1]]);
        else {
          if (this.peek() === "-" && this.i + 1 < this.n && this.s[this.i + 1] !== "]")
            throw new RegexError("bad range", item_at);        // [\\d-z]
          for (const r of lo[1]) ranges.push(r);
        }
      }
      return ["set", this.fold(_normal(ranges)), neg];
    }

    item() {
      if (this.s[this.i] === "\\") return this.escape();
      this.i += 1;
      return ["one", cp(this.s[this.i - 1])];
    }
  }

  class _Compiler {
    constructor(base) {
      this.prog = [];
      this.encl = [];
      this.loops = [];
      this.slots = base;
    }

    emit(ins) {
      this.prog.push(ins);
      this.encl.push(this.loops.slice());    // the slots of the repetitions this instruction is inside
      if (this.prog.length > MAX_PROGRAM) throw new RegexError("pattern too large");
      return this.prog.length - 1;
    }

    node(x) {
      const k = x[0], prog = this.prog;
      if (k === "set") this.emit(["set", x[1], x[2]]);
      else if (_ASSERTIONS.includes(k)) this.emit([k]);
      else if (k === "cat") for (const y of x[1]) this.node(y);
      else if (k === "alt") {
        const jumps = [], last = x[1].length - 1;
        x[1].forEach((b, i) => {
          if (i < last) {
            const split = this.emit(["split", prog.length + 1, null]);
            this.node(b);
            jumps.push(this.emit(["jmp", null]));
            prog[split][2] = prog.length;
          } else this.node(b);
        });
        for (const j of jumps) prog[j][1] = prog.length;
      } else if (k === "group") {
        if (x[1] === null) this.node(x[2]);
        else {
          this.emit(["save", 2 * x[1]]);
          this.node(x[2]);
          this.emit(["save", 2 * x[1] + 1]);
        }
      } else {
        const [, body, lo, hi, greedy] = x;
        for (let i = 0; i < lo; i++) this.node(body);
        if (hi === lo) return;
        const r = this.slots;
        this.slots += 1;
        this.loops.push(r);
        // an optional iteration records where it starts (mark); one that consumed nothing ends the repetition
        const fix = [];
        const copies = hi === null ? 1 : hi - lo;
        for (let i = 0; i < copies; i++) {
          const split = this.emit(["split", null, null]);
          const start = this.emit(["mark", r]);
          this.node(body);
          fix.push([split, start, this.emit(["check", r, null])]);
          if (hi === null) this.emit(["jmp", split]);
        }
        this.loops.pop();
        const end = prog.length;
        for (const [split, start, check] of fix) {
          prog[split][1] = greedy ? start : end;
          prog[split][2] = greedy ? end : start;
          prog[check][2] = end;
        }
      }
    }
  }

  class Regex {
    constructor(src, extended = false, whole = false) {
      /* extended: the dialect of the namespace `regex`; whole: a match must span the whole text. */
      const p = new _Parser(src, extended);
      let tree = p.alt(0);
      if (p.i < p.n) throw new RegexError("unbalanced )", p.i);
      if (whole) tree = ["cat", [["bol"], ["group", null, tree], ["eol"]]];
      this.names = p.names;
      const c = new _Compiler(2 * (p.groups + 1));
      c.emit(["save", 0]);
      c.node(tree);
      c.emit(["save", 1]);
      c.emit(["match"]);
      if (c.prog.length * c.slots > MAX_STATE) throw new RegexError("pattern too large");
      this.prog = c.prog;
      this.encl = c.encl;
      this.groups = p.groups;
      this.slots = c.slots;
      const first = tree[0] === "cat" ? (tree[1].length ? tree[1][0] : null) : tree;
      this.anchored = first !== null && first[0] === "bol";    // only a match at 0: no later start
    }

    search(text, start, sticky = false, avoid_empty = false) {
      /* text: an array of code points. The leftmost-first match at or after start: its slots, or null (see
         lisse/intrinsics.py Regex.search). sticky: only a match starting at start; avoid_empty: no empty match at
         start. */
      const prog = this.prog, encl = this.encl, n = text.length;
      const anchored = this.anchored || sticky;
      const init = new Array(this.slots).fill(-1);
      let work = 0;

      function add(lst, seen, pc0, caps0, pos) {
        const stack = [[pc0, caps0]];
        while (stack.length) {
          let [pc, caps] = stack.pop();
          if ((++work & 1023) === 0) poll_now();    // a deadline stops a long search
          const ins = prog[pc], op = ins[0];
          let key;
          if (op === "set" || op === "match") key = pc;
          else {
            let k = 0;
            for (const r of encl[pc]) if (caps[r] === pos) k += 1;
            key = -1 - (pc * 128 + k);       // k <= the nesting of repetitions (< 128)
          }
          if (seen.has(key)) continue;
          seen.add(key);
          if (op === "jmp") stack.push([ins[1], caps]);
          else if (op === "split") {
            stack.push([ins[2], caps]);
            stack.push([ins[1], caps]);
          } else if (op === "save" || op === "mark") {
            caps = caps.slice();
            caps[ins[1]] = pos;
            stack.push([pc + 1, caps]);
          } else if (op === "check") stack.push([caps[ins[1]] === pos ? ins[2] : pc + 1, caps]);
          else if (op === "bol") {
            if (pos === 0) stack.push([pc + 1, caps]);
          } else if (op === "eol") {
            if (pos === n) stack.push([pc + 1, caps]);
          } else if (op === "bol_m") {
            if (pos === 0 || text[pos - 1] === 10) stack.push([pc + 1, caps]);
          } else if (op === "eol_m") {
            if (pos === n || text[pos] === 10) stack.push([pc + 1, caps]);
          } else if (op === "wordb" || op === "nwordb") {
            const at = (pos > 0 && _is_word(text[pos - 1])) !== (pos < n && _is_word(text[pos]));
            if (at === (op === "wordb")) stack.push([pc + 1, caps]);
          } else lst.push([pc, caps]);
        }
      }

      let matched = null;
      let pos = start;
      let clist = [];
      add(clist, new Set(), 0, init, pos);
      for (;;) {
        const nlist = [], seen = new Set();
        const c = pos < n ? text[pos] : -1;
        for (const [pc, caps] of clist) {
          const ins = prog[pc];
          if (ins[0] === "match") {
            if (avoid_empty && caps[1] === start) continue;
            matched = caps;
            break;
          }
          if (c >= 0) {
            let inside = false;
            for (const [a, b] of ins[1]) {
              if (a <= c && c <= b) {
                inside = true;
                break;
              }
            }
            if (inside !== ins[2]) add(nlist, seen, pc + 1, caps, pos + 1);
          }
        }
        if (pos >= n) break;
        pos += 1;
        if (matched === null && !anchored) add(nlist, seen, 0, init, pos);
        if (!nlist.length && (matched !== null || anchored)) break;
        clist = nlist;
      }
      return matched;
    }
  }

  let _CACHE = new Map();
  const CACHE_MAX = 256;

  function compile_regex(src, extended = false, whole = false) {
    /* -> a Regex, or throws RegexError. */
    const key = (extended ? (whole ? "w" : "x") : "-") + src;
    let r = _CACHE.get(key);
    if (r === undefined) {
      r = new Regex(src, extended, whole);
      if (_CACHE.size >= CACHE_MAX) _CACHE = new Map();
      _CACHE.set(key, r);
    }
    return r;
  }

  function _regex(pattern, what) {
    try {
      return compile_regex(pattern);
    } catch (e) {
      if (e instanceof RegexError) throw new Fault("arg", `${what}: ${e.text}`);
      throw e;
    }
  }

  function _valid(pattern) {
    try {
      compile_regex(pattern);
    } catch (e) {
      if (e instanceof RegexError) return new Tagged("err", e.text);
      throw e;
    }
    return new Tagged("ok", null);
  }

  function _cps(s) { return Array.from(s, cp); }

  function _test(pattern, text) { return _regex(pattern, "regex.test").search(_cps(text), 0) !== null; }

  function _find(pattern, text, start) {
    const r = _regex(pattern, "regex.find");
    if (start < 0) throw new Fault("arg", "regex.find: the start is a non-negative Int");
    const chars = Array.from(text);
    if (start > chars.length) return NONE;
    const caps = r.search(chars.map(cp), start);
    if (caps === null) return NONE;
    const groups = [];
    for (let g = 1; g <= r.groups; g++) {
      const a = caps[2 * g], b = caps[2 * g + 1];
      groups.push(a >= 0 && b >= 0 ? new Tagged("some", chars.slice(a, b).join("")) : NONE);
    }
    return new Tagged("some", new Map([["end", caps[1]], ["groups", groups], ["start", caps[0]]]));
  }

  // -------------------------------------------------------------------------------------------------------- globs

  function _glob_char(p, j) {
    if (p[j] === "\\" && j + 1 < p.length) return [p[j + 1], j + 2];
    return [p[j], j + 1];
  }

  function _glob_tokens(p) {
    /* ["lit", c] ["one"] ["star"] ["set", ranges, negated]. An unclosed [ is a literal [; a trailing \ itself. */
    const toks = [], n = p.length;
    let i = 0;
    while (i < n) {
      const c = p[i];
      if (c === "\\") {
        toks.push(["lit", i + 1 < n ? p[i + 1] : "\\"]);
        i += 2;
      } else if (c === "*") {
        if (!toks.length || toks[toks.length - 1][0] !== "star") toks.push(["star"]);
        i += 1;
      } else if (c === "?") {
        toks.push(["one"]);
        i += 1;
      } else if (c === "[") {
        let j = i + 1, neg = false, closed = false;
        const ranges = [];
        if (j < n && p[j] === "!") {
          neg = true;
          j += 1;
        }
        let first = true;
        while (j < n) {
          if (p[j] === "]" && !first) {
            closed = true;
            j += 1;
            break;
          }
          first = false;
          let lo, hi;
          [lo, j] = _glob_char(p, j);
          if (j + 1 < n && p[j] === "-" && p[j + 1] !== "]") {
            [hi, j] = _glob_char(p, j + 1);
            ranges.push([cp(lo), cp(hi)]);
          } else ranges.push([cp(lo), cp(lo)]);
        }
        if (closed) {
          toks.push(["set", ranges, neg]);
          i = j;
        } else {
          toks.push(["lit", "["]);
          i += 1;
        }
      } else {
        toks.push(["lit", c]);
        i += 1;
      }
    }
    return toks;
  }

  function _glob_one(t, c) {
    if (t[0] === "one") return true;
    if (t[0] === "lit") return t[1] === c;
    const o = cp(c);
    return t[1].some(([a, b]) => a <= o && o <= b) !== t[2];
  }

  function _glob(pattern, text) {
    const toks = _glob_tokens(Array.from(pattern)), s = Array.from(text);
    let ti = 0, si = 0, star = -1, mark = 0;
    const nt = toks.length, ns = s.length;
    let work = 0;
    while (si < ns) {
      if ((++work & 4095) === 0) poll_now();
      if (ti < nt && toks[ti][0] === "star") {
        star = ti;
        mark = si;
        ti += 1;
      } else if (ti < nt && _glob_one(toks[ti], s[si])) {
        ti += 1;
        si += 1;
      } else if (star >= 0) {
        mark += 1;
        ti = star + 1;
        si = mark;
      } else return false;
    }
    while (ti < nt && toks[ti][0] === "star") ti += 1;
    return ti === nt;
  }

  // -------------------------------------------------------------------------------------------------------- bytes

  function _split_lines(b) {
    const d = b.data, lines = [];
    let from = 0;
    for (let i = 0; i < d.length; i++) {
      if (d[i] === 10) {
        lines.push(new Bytes(d.slice(from, i)));
        from = i + 1;
      }
    }
    return new Map([["lines", lines], ["rest", new Bytes(d.slice(from))]]);
  }

  // ----------------------------------------------------------------------------------------------- the catalogue

  function _is(cls, name) { return new Native(name, [["value", true]], v => v instanceof cls, false); }

  const STR = T.PRIM.get("Str"), INT = T.PRIM.get("Int"), BOOL = T.PRIM.get("Bool"), NULL = T.PRIM.get("Null");
  const BYTES = new T.Type("Refine", [T.ANY, _is(Bytes, "Bytes")]);     // shows as refine(Any) in a contract's message
  const DIGEST = new T.Type("Refine", [T.ANY, _is(Digest, "Digest")]);

  function _fn_t(params, ret) { return new T.Type("Fn", [Object.freeze(params), ret]); }

  function _rec_t(fields) {
    const m = new Map();
    for (const k of Object.keys(fields).sort(L.values.cp_compare)) m.set(k, fields[k]);
    return new T.Type("Record", [m, new Set(), false]);
  }

  const MATCH = _rec_t({ start: INT, end: INT, groups: new T.Type("List", [new T.Type("Option", [STR])]) });

  // name -> [parameter names, implementation, declared type, its source text]
  const CATALOGUE = {
    "digest.new": ["algorithm", _new, _fn_t([STR], DIGEST), "Fn<Str, Digest>"],
    "digest.update": ["digest data", _update, _fn_t([DIGEST, BYTES], DIGEST), "Fn<Digest, Bytes, Digest>"],
    "digest.hex": ["digest", _hex, _fn_t([DIGEST], STR), "Fn<Digest, Str>"],
    "digest.bytes": ["algorithm data", _digest_bytes, _fn_t([STR, BYTES], STR), "Fn<Str, Bytes, Str>"],
    "regex.valid": ["pattern", _valid, _fn_t([STR], new T.Type("Result", [NULL, STR])), "Fn<Str, Result<Null, Str>>"],
    "regex.test": ["pattern text", _test, _fn_t([STR, STR], BOOL), "Fn<Str, Str, Bool>"],
    "regex.find": ["pattern text start", _find, _fn_t([STR, STR, INT], new T.Type("Option", [MATCH])),
      "Fn<Str, Str, Int, Option<{start: Int, end: Int, groups: List<Option<Str>>}>>"],
    "glob.match": ["pattern text", _glob, _fn_t([STR, STR], BOOL), "Fn<Str, Str, Bool>"],
    "bytes.split_lines": ["data", _split_lines,
      _fn_t([BYTES], _rec_t({ lines: new T.Type("List", [BYTES]), rest: BYTES })),
      "Fn<Bytes, {lines: List<Bytes>, rest: Bytes}>"],
  };

  const INTRINSICS = new Map();    // name -> the contracted function
  const SIGNATURES = new Map();
  for (const name of Object.keys(CATALOGUE).sort(L.values.cp_compare)) {
    const [ps, impl, t, sig] = CATALOGUE[name];
    const nat = new Native(name, ps.split(" ").map(p => [p, true]), impl, false);
    INTRINSICS.set(name, new T.Contracted(nat, t, `intrinsic ${name}`));
    SIGNATURES.set(name, sig);
  }

  function _name(name, what) {
    if (typeof name !== "string") throw new Fault("type", `intrinsic.${what}: the name is a Str, got ${describe(name)}`);
    return name;
  }

  function _i_get(name) {
    const f = INTRINSICS.get(_name(name, "get"));
    return f === undefined ? NONE : new Tagged("some", f);
  }

  function _i_require(name) {
    const f = INTRINSICS.get(_name(name, "require"));
    if (f === undefined) throw new Fault("unsupported", `this executor has no intrinsic ${quote(name)}`);
    return f;
  }

  function _i_signature(name) {
    const s = SIGNATURES.get(_name(name, "signature"));
    return s === undefined ? NONE : new Tagged("some", s);
  }

  LIB.set("intrinsic", new Map([
    ["get", new Native("intrinsic.get", [["name", true]], _i_get, false)],
    ["names", new Native("intrinsic.names", [], () => Array.from(INTRINSICS.keys()), false)],
    ["require", new Native("intrinsic.require", [["name", true]], _i_require, false)],
    ["signature", new Native("intrinsic.signature", [["name", true]], _i_signature, false)],
  ]));

  L.intrinsics = { Digest, ALGORITHMS, RegexError, Regex, compile_regex, _fold_table, CATALOGUE, INTRINSICS, SIGNATURES,
    _glob, _split_lines, crc32, has_crypto: () => crypto !== null };
})();
