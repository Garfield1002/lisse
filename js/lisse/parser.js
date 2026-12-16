/* Lisse's surface syntax: source text -> the canonical AST (spec/syntax.md: the grammar; spec/core.md: the AST).
 * Port of lisse/parser.py, function for function (see js/README.md).
 *
 * One pass writes canonical nodes directly, hygienically: names it introduces start with `%`, which source can't
 * write, and an operator is a library call (`a + b` is ["add", a, b]) written `lisse:add` where a local binding
 * shadows `add`. A `_` placeholder makes a function of the argument around it: `map(xs, _ + 1)` is
 * `map(xs, %x1 => %x1 + 1)` (see `boundary`).
 *
 * The AST is what Python's json.loads would give, with every JSON object a Map (in insertion order, as Python's
 * dicts): `prepare`, `load_program` and module envelopes take it as it is. Lengths, positions and columns count code
 * points, as Python does: the lexer works on UTF-16 offsets and converts them (`cpos`). A method passed as `parse`
 * is called with the parser as `this` (Python's bound methods).
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { SAFE, norm, ValueError, cp_compare } = L.values;
  const { SPECIAL } = L.core;

  const MAX_SOURCE = 65536, MAX_DEPTH = 100, MAX_STATEMENTS = 250;
  // built-ins: `_` in an argument expands only at their function parameters (FN_PARAMS, by position), and
  // `xs |> take(5)` passes xs first; a local binding of the name turns both off
  const BUILTINS = new Set(`some none ok err known unknown ref map flat_map product apply pure sequence traverse attempt effects
  describe context_of to_result to_option filter reduce sort_by sort reverse take drop zip any all count sum min max
  group_by unique range len find first last concat keys values entries merge pick omit has get lower upper trim split
  join contains starts_with ends_with replace str round floor ceil abs clamp sig id compose encode Option Result Known
  List Extension`.split(/\s+/));
  const FN_PARAMS = new Map([["map", [1]], ["filter", [1]], ["flat_map", [1]], ["sort_by", [1]], ["any", [1]],
    ["all", [1]], ["count", [1]], ["group_by", [1]], ["find", [1]], ["reduce", [2]], ["traverse", [1]],
    ["compose", [0, 1]]]);
  const TAG_HELPERS = new Set(["some", "ok", "err", "known", "unknown"]);
  const ARITY = new Map([["Type", 0], ["Any", 0], ["Null", 0], ["Bool", 0], ["Num", 0], ["Int", 0], ["Str", 0],
    ["Stream", 0], ["List", 1], ["Map", 1], ["Option", 1], ["Known", 1], ["Extension", 1], ["Watch", 1],
    ["Promise", 1], ["Ref", 1], ["Result", 2], ["Fn", 2]]);
  const TYPE_NAMES = new Set(ARITY.keys());
  const KEYWORDS = new Set(["let", "letrec", "and", "if", "then", "else", "match", "is", "true", "false", "null", "do",
    "strict"]);
  const CONSTANTS = new Map([["true", true], ["false", false], ["null", null]]);
  const BINARY = new Map([["||", 3], ["&&", 4], ["==", 5], ["!=", 5], ["<", 6], ["<=", 6], [">", 6], [">=", 6],
    ["|", 7], ["??", 8], ["+", 9], ["-", 9], ["*", 10], ["/", 10], ["%", 10]]);
  const LIB = new Map([["+", "add"], ["-", "sub"], ["*", "mul"], ["/", "div"], ["%", "mod"], ["==", "eq"],
    ["!=", "neq"], ["<", "lt"], ["<=", "lte"], [">", "gt"], [">=", "gte"]]);
  const BLOCKED = new Map([["lambda", "`_` inside `x => ...`: name the outer value instead of `_`"],
    ["type", "`_` in a type: write the function out (x => ...)"],
    ["let", "`_` in a let's value: write the function out (x => ...)"],
    ["do", "`_` as a placeholder inside a do block: name it (x => ...); `_ <- m` ignores a result"],
    ["default", "`_` in a parameter's default"]]);
  const TYPE_TOKENS = new Set([",", "<", ">", ">=", "(", ")", "[", "]", "{", "}", ":", "?", "|", "->", "...", "."]);
  const OPENERS = ["(", "[", "{"], CLOSERS = [")", "]", "}"];
  const MAX_RETURN_TYPE = 64;                   // tokens (a bracket group counts one): how far a lambda's return type is looked for
  const NO = Object.freeze({ NO: true });      // no default (a default may be null)

  // KEYWORDS - {"null"}, TAG_HELPERS | {"none"}
  const KEYWORDS_NOT_NULL = new Set([...KEYWORDS].filter(k => k !== "null"));
  // TYPE_TOKENS - set(OPENERS) - set(CLOSERS)
  const TAG_HELPERS_NONE = new Set([...TAG_HELPERS, "none"]);

  class ParseError extends ValueError {
    /* .message is the bare message (as Python's attribute); String(e) is "line:col: message" (Python's str(e)). */
    constructor(message, line, col) {
      super(`${line}:${col}: ${message}`);
      this.message = message;
      this.line = line;
      this.col = col;
    }

    toString() { return `${this.line}:${this.col}: ${this.message}`; }
  }
  ParseError.prototype.name = "ParseError";

  // ------------------------------------------------------------------------------------- Python's repr, exactly

  const NOT_PRINTABLE = /[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}]/u;

  function hex(n, width) { return n.toString(16).padStart(width, "0"); }

  function py_float_repr(x) {
    // repr(float): the shortest round-trip digits, positional for exponents -4 <= e < 16, else d.ddde+XX
    if (x === 0) return "0.0";
    const sign = x < 0 ? "-" : "";
    const [mant, ex] = Math.abs(x).toExponential().split("e");
    const digits = mant.replace(".", "");
    const decpt = Number(ex) + 1;           // value = 0.DIGITS * 10**decpt
    let out;
    if (decpt <= -4 || decpt > 16) {
      const e = decpt - 1;
      out = digits[0] + (digits.length > 1 ? "." + digits.slice(1) : "") + "e" + (e < 0 ? "-" : "+") +
        String(Math.abs(e)).padStart(2, "0");
    } else if (decpt <= 0) {
      out = "0." + "0".repeat(-decpt) + digits;
    } else if (decpt >= digits.length) {
      out = digits + "0".repeat(decpt - digits.length) + ".0";
    } else {
      out = digits.slice(0, decpt) + "." + digits.slice(decpt);
    }
    return sign + out;
  }

  function py_repr(v) {
    if (v === null || v === undefined) return "None";
    if (v === true) return "True";
    if (v === false) return "False";
    if (typeof v === "number") return Number.isInteger(v) && Math.abs(v) <= SAFE ? String(v) : py_float_repr(v);
    const s = String(v);
    const q = s.includes("'") && !s.includes('"') ? '"' : "'";
    let out = q;
    for (const ch of s) {                   // by code point (a lone surrogate is one)
      const cp = ch.codePointAt(0);
      if (ch === q || ch === "\\") out += "\\" + ch;
      else if (ch === "\t") out += "\\t";
      else if (ch === "\n") out += "\\n";
      else if (ch === "\r") out += "\\r";
      else if (cp < 0x20 || cp === 0x7f) out += "\\x" + hex(cp, 2);
      else if (cp < 0x7f) out += ch;
      else if (!NOT_PRINTABLE.test(ch)) out += ch;
      else if (cp <= 0xff) out += "\\x" + hex(cp, 2);
      else if (cp <= 0xffff) out += "\\u" + hex(cp, 4);
      else out += "\\U" + hex(cp, 8);
    }
    return out + q;
  }

  // ---------------------------------------------------------------------------------------------- code points

  function cp_count(s) {                    // Python's len(s)
    let n = s.length;
    for (let k = 0; k < s.length - 1; k++) {
      const c = s.charCodeAt(k);
      if (c >= 0xD800 && c <= 0xDBFF) {
        const d = s.charCodeAt(k + 1);
        if (d >= 0xDC00 && d <= 0xDFFF) { n--; k++; }
      }
    }
    return n;
  }

  function cp_positions(s) {
    /* UTF-16 offset -> code point offset (identity for a string without surrogates). */
    if (!/[\uD800-\uDFFF]/.test(s)) return u => u;
    const at = new Int32Array(s.length + 1);
    let n = 0;
    for (let k = 0; k < s.length; k++) {
      at[k] = n;
      const c = s.charCodeAt(k);
      if (c >= 0xD800 && c <= 0xDBFF && k + 1 < s.length) {
        const d = s.charCodeAt(k + 1);
        if (d >= 0xDC00 && d <= 0xDFFF) at[++k] = n;
      }
      n++;
    }
    at[s.length] = n;
    return u => at[u];
  }

  function char_at(s, u) { return String.fromCodePoint(s.codePointAt(u)); }     // Python's src[i]

  // ------------------------------------------------------------------------------------------------------- the lexer

  // lisse/parser.py TOKEN (re.X), group for group; `.` there is any character but a newline
  const TOKEN = new RegExp([
    String.raw`(?<space>(?:[ \t\r\n]|\/\/[^\n]*)+)`, String.raw`(?<num>[0-9]+(?:\.[0-9]+)?(?:[eE][+\-]?[0-9]+)?)`,
    String.raw`(?<tag>#[A-Za-z_][A-Za-z0-9_]*)`, String.raw`(?<name>[A-Za-z_][A-Za-z0-9_]*)`,
    String.raw`(?<str>"(?:[^"\\\n]|\\[^\n])*"|'(?:[^'\\\n]|\\[^\n])*')`,
    String.raw`(?<op>\.\.\.|=>|==|!=|<=|>=|&&|\|\||\?\?|\?\.|\|>|<-|->|[()\[\]{},:;.?+\-*\/%<>!=@|])`,
  ].join("|"), "uy");
  const GROUPS = ["space", "num", "tag", "name", "str", "op"];
  const ESCAPES = new Map([["n", "\n"], ["t", "\t"], ["r", "\r"], ["b", "\b"], ["f", "\f"], ["/", "/"],
    ["\\", "\\"], ['"', '"'], ["'", "'"], ["0", "\0"]]);
  const U_ESCAPE = /\\u(?:\{([0-9a-fA-F]{1,6})\}|([0-9a-fA-F]{4}))/y;
  const DIGITS = /[0-9]+/y;
  const MAX_FLOAT_INT_BIG = (1n << 1024n) - (1n << 970n);
  const SAFE_BIG = BigInt(SAFE);

  function match_at(re, s, i) {
    re.lastIndex = i;
    return re.exec(s);
  }

  class Tok {
    // space: whitespace before it (f (x) isn't a call)
    constructor(kind, value, line, col, space) {
      this.kind = kind;
      this.value = value;
      this.line = line;
      this.col = col;
      this.space = space;
    }
  }

  function lex(src) {
    const cpos = cp_positions(src);
    let toks = [], i = 0, line = 1, ls = 0, space = false;
    while (i < src.length) {
      const m = match_at(TOKEN, src, i);
      const at0 = i;

      const err = (msg, at = at0) => {
        throw new ParseError(msg, line, cpos(at) - cpos(ls) + 1);
      };
      if (m === null) {
        err("\"'".includes(src[i]) ? "unterminated string" : src[i] === "#" ? "a tag is # followed by a name"
          : `unexpected character ${py_repr(char_at(src, i))}`);
      }
      let kind = GROUPS.find(g => m.groups[g] !== undefined), text = m[0];
      let value;
      if (kind === "space") {
        if (text.includes("\n")) {
          line += text.split("\n").length - 1;
          ls = i + text.lastIndexOf("\n") + 1;
        }
        i = i + text.length;
        space = true;
        continue;
      }
      if (kind === "num" && toks.length && toks[toks.length - 1].kind === "op" &&
        (toks[toks.length - 1].value === "." || toks[toks.length - 1].value === "?.")) {
        text = match_at(DIGITS, text, 0)[0];                            // t.0.1 is two fields
        value = text.length <= 400 && BigInt(text) <= SAFE_BIG ? Number(text) : err("number too large");
      } else if (kind === "num") {
        const is_float = /[.eE]/.test(text);
        value = is_float ? Number(text) : text.length <= 400 ? BigInt(text) : Infinity;
        if (typeof value === "number" && !Number.isFinite(value) || text.length > 400 ||
          typeof value === "bigint" && value >= MAX_FLOAT_INT_BIG)
          err("number too large");
        value = norm(Number(value));
      } else if (kind === "str") {
        const base = i + 1;
        value = unescape(text.slice(1, -1), (msg, k) => err(msg, base + k));
      } else {
        value = kind === "tag" ? text.slice(1) : text;
        kind = text === "_" ? "under" : kind;
      }
      toks.push(new Tok(kind, value, line, cpos(i) - cpos(ls) + 1, space));
      i = i + text.length;
      space = false;
    }
    return toks.concat([new Tok("eof", null, line, cpos(i) - cpos(ls) + 1, space)]);
  }

  function unescape(s, err) {
    /* err(msg, k): k is a UTF-16 offset in s (the caller converts it to code points with the whole source) */
    const out = [];
    let i = 0, j;
    while ((j = s.indexOf("\\", i)) >= 0) {
      out.push(s.slice(i, j));
      if (s[j + 1] !== "u") {
        out.push(ESCAPES.get(s[j + 1]) || err(`unknown escape \\${char_at(s, j + 1)}`, j));
        i = j + 2;
        continue;
      }
      const m = match_at(U_ESCAPE, s, j) || err("bad \\u escape", j);
      let cp = parseInt(m[1] || m[2], 16);
      i = j + m[0].length;
      const lo = 0xD800 <= cp && cp <= 0xDBFF ? match_at(U_ESCAPE, s, i) : null;
      if (lo && 0xDC00 <= parseInt(lo[1] || lo[2], 16) && parseInt(lo[1] || lo[2], 16) <= 0xDFFF) {  // a surrogate pair
        cp = 0x10000 + ((cp - 0xD800) << 10) + (parseInt(lo[1] || lo[2], 16) - 0xDC00);
        i = i + lo[0].length;
      }
      if (cp > 0x10FFFF || 0xD800 <= cp && cp <= 0xDFFF)
        err(cp > 0x10FFFF ? "bad \\u escape" : "a lone surrogate in a string", j);
      out.push(String.fromCodePoint(cp));
    }
    return out.join("") + s.slice(i);
  }

  function structure(toks) {
    /* -> [match, closes]: match maps each bracket token's index to its partner's; closes maps each '<' that closes
       as type arguments to its '>': one with only tokens a type may hold between, at the same bracket level (inside a
       nested bracket anything goes: `Tree<refine(Int, x => x > 0)>`). One pass, so no lookahead is ever repeated. */
    const match = new Map(), closes = new Map(), opened = [], levels = [[]];
    for (let k = 0; k < toks.length; k++) {
      const t = toks[k];
      const v = t.kind === "op" ? t.value : null;
      if (OPENERS.includes(v)) {
        opened.push(k);
        levels.push([]);
      } else if (CLOSERS.includes(v)) {
        if (opened.length && toks[opened[opened.length - 1]].value === OPENERS[CLOSERS.indexOf(v)]) {
          const o = opened.pop();
          match.set(o, k);
          match.set(k, o);
          levels.pop();                                   // its pending '<' never close
        } else {
          levels[levels.length - 1] = [];                 // a stray closer ends this level
        }
      } else if (v === "<") {
        levels[levels.length - 1].push(k);
      } else if (v === ">" || v === ">=") {
        if (levels[levels.length - 1].length)
          closes.set(levels[levels.length - 1].pop(), k);
      } else if (v !== null && !TYPE_TOKENS.has(v) || v === null && (
        !["name", "str", "num", "tag"].includes(t.kind) || t.kind === "name" && KEYWORDS_NOT_NULL.has(t.value))) {
        levels[levels.length - 1] = [];                   // not a type token: the pending '<' at this level are comparisons
      }
    }
    return [match, closes];
  }

  // ------------------------------------------------------------------------------------------------------ the parser

  class Frame {
    /* Where a `_` may stand: a "boundary" (becomes `%x => ...` once used), "bound" (`_ => ...`: `_` is its
       parameter) or a kind in BLOCKED, where `_` is an error. */
    constructor(kind, name = null) {
      this.kind = kind;
      this.name = name;
    }
  }

  function union(a, b) { return new Set([...a, ...b]); }

  class Parser {
    constructor(src) {
      if (cp_count(src) > MAX_SOURCE)
        throw new ParseError(`the source is over ${MAX_SOURCE} characters`, 1, 1);
      this.toks = lex(src);
      this.i = 0;
      this.frames = [];
      this.n = 0;
      this.depth = 0;
      this.statements = 0;
      [this.pair, this.closes] = structure(this.toks);
      this.lambdas = new Map();   // token index of a '(' -> whether it starts a lambda (see lambda_at)
      this.bound = new Map();       // name -> how many local bindings of it are in scope
      this.extra = new Set();       // names about to be bound, in scope for library references only: a function's
                                    // parameters in its types and defaults, a letrec's names in all its values
      this.called = false;
    }

    // -- tokens
    get tok() { return this.toks[this.i]; }
    get next() { return this.toks[Math.min(this.i + 1, this.toks.length - 1)]; }

    at(value, kind = "op") {
      return this.tok.kind === kind && this.tok.value === value;
    }

    peek(value, glued = false) {     // the next token is the operator value (glued: with no space before)
      return this.next.kind === "op" && this.next.value === value && !(glued && this.next.space);
    }

    eat(value, kind = "op") {
      if (this.at(value, kind)) {
        this.i += 1;
        return true;
      }
      return false;
    }

    err(msg, t = null) {
      t = t || this.tok;
      throw new ParseError(msg, t.line, t.col);
    }

    expect(value, what = null, kind = "op") {
      if (!this.eat(value, kind))
        this.err(what || `expected ${py_repr(value)}, got ${this.tok.kind === "eof" ? "the end" : py_repr(this.tok.value)}`);
    }

    name(what = "a name") {
      const t = this.tok;
      if (t.kind !== "name" || KEYWORDS.has(t.value))
        this.err(`expected ${what}`);
      this.i += 1;
      return this.bindable(t.value, t);
    }

    bindable(name, t = null) {
      if (SPECIAL.has(name))
        this.err(`${py_repr(name)} is reserved: choose another name`, t);
      return name;
    }

    fresh(base) {
      this.n += 1;
      return `%${base}${this.n}`;
    }

    nested(parse, ...a) {
      this.depth += 1;
      if (this.depth > MAX_DEPTH)
        this.err("nested too deeply");
      try {
        return parse.apply(this, a);
      } finally {
        this.depth -= 1;
      }
    }

    items(open_, close, parse) {
      this.expect(open_);
      const out = [];
      while (!this.at(close)) {
        out.push(parse.call(this));
        if (!this.eat(","))
          break;
      }
      this.expect(close);
      return out;
    }

    paren(parse) {
      this.expect("(");
      const e = parse.call(this);
      this.expect(")");
      return e;
    }

    // -- scope: local names shadow BUILTINS, TYPE_NAMES and the library names operators use
    local(name) {
      return (this.bound.get(name) || 0) > 0;
    }

    bind(names, delta = 1) {
      for (const n of names)
        this.bound.set(n, (this.bound.get(n) || 0) + delta);
    }

    scoped(names, parse, ...a) {
      this.bind(names);
      try {
        return parse.apply(this, a);
      } finally {
        this.bind(names, -1);
      }
    }

    lib(name) {
      /* The library's `name`, which no local binding can capture. */
      return this.local(name) || this.extra.has(name) ? "lisse:" + name : name;
    }

    extended(names, parse, ...a) {
      /* parse() with names in scope for library references only. */
      const extra = this.extra;
      this.extra = union(this.extra, names);
      try {
        return parse.apply(this, a);
      } finally {
        this.extra = extra;
      }
    }

    skip(k) {
      /* The index after token k, a bracket group skipped whole. */
      return this.toks[k].kind === "op" && OPENERS.includes(this.toks[k].value)
        ? (this.pair.has(k) ? this.pair.get(k) : k) + 1 : k + 1;
    }

    // -- `_` placeholders
    boundary(parse, passes = false) {
      /* parse(), made `%x => ...` if a `_` inside stands for its parameter. A bare `_` argument of a call passes
         outward (passes): `map(xs, f(_))` is `map(xs, %x => f(%x))`. */
      const f = new Frame("boundary"), start = this.tok;
      const e = this.within(f, parse);
      if (f.name === null)
        return e;
      if (e !== f.name)
        return ["fn", [f.name], e];
      if (passes && this.frames.length)
        return this.placeholder(start);
      this.err("a bare `_` where a function is expected: write the function (x => ...)", start);
    }

    within(frame, parse, ...a) {
      this.frames.push(frame);
      try {
        return parse.apply(this, a);
      } finally {
        this.frames.pop();
      }
    }

    placeholder(t) {
      for (let k = this.frames.length - 1; k >= 0; k--) {
        const f = this.frames[k];
        if (f.kind === "boundary")
          f.name = f.name || this.fresh("x");
        if (f.kind === "boundary" || f.kind === "bound")
          return f.name;
        this.err(BLOCKED.get(f.kind), t);
      }
      this.err("`_` outside any expression", t);
    }

    // -- programs and modules
    program() {
      const e = this.boundary(this.expr);
      if (this.tok.kind !== "eof")
        this.err(`unexpected ${py_repr(this.tok.value)}`);
      return e;
    }

    module() {
      /* let and letrec declarations ending with `;` -> nested lets ending in the record of the names bound. */
      const wraps = [];
      let names = [];
      this.frames.push(new Frame("boundary"));
      while (this.tok.kind !== "eof") {
        if (!this.at("let", "name") && !this.at("letrec", "name"))
          this.err(`a module holds only \`let\` and \`letrec\` declarations, got ${py_repr(this.tok.value)}`);
        const [own, wrap] = this.let_head();
        this.expect(";", "expected ';' after a declaration");
        wraps.push(wrap);
        this.bind(own);
        names = names.concat(own);
      }
      let body = new Map([...new Set(names)].sort(cp_compare).map(n => [n, n]));
      for (let k = wraps.length - 1; k >= 0; k--)
        body = wraps[k](body);
      return body;
    }

    // -- expressions
    expr() {
      return this.nested(this._expr);
    }

    _expr() {
      const t = this.tok;
      if (t.kind === "name" && (t.value === "let" || t.value === "letrec")) {
        const [own, wrap] = this.let_head();
        this.expect(";", "expected ';' after a let's value");
        return wrap(this.scoped(own, this.expr));
      }
      if (t.kind === "name" && (t.value === "do" || t.value === "strict"))
        return t.value === "do" ? this.do() : this.err("`strict` is not available yet");
      const lam = this.try_lambda();
      return lam !== null ? lam : this.pipe();
    }

    let_head() {
      /* `let pat [: T] = e` or `letrec f [: T] = e and ...` -> [names bound, wrap(body)]. */
      if (this.eat("letrec", "name")) {
        const binds = this.extended(this.letrec_names(), this.letrec_binds);
        return [Array.from(binds.keys()), body => ["letrec", binds, body]];
      }
      this.i += 1;
      const [pat, own] = this.pattern();
      return [own, this.let_value(pat)];
    }

    let_value(pat, block = true) {
      /* `[: T] = value` -> wrap(body), with `_ =` binding nothing. */
      const ty = this.eat(":") ? this.type() : null;
      this.expect("=");
      let v = block ? this.within(new Frame("let"), this.expr) : this.expr();
      v = ty === null ? v : [this.lib("check"), v, ty];
      if (pat === "_") {
        const k = this.fresh("_");
        return body => ["let", new Map([[k, v]]), body];
      }
      return typeof pat === "string" ? body => ["let", new Map([[pat, v]]), body] : body => ["match", v, [pat, body]];
    }

    letrec_names() {
      /* The names a letrec binds, read ahead (each value may use them all): the first, and each after an `and`
         of this letrec, not of a let or letrec inside a value (each of those ends at its own `;`). */
      let k = this.i, inner = 0;
      const names = [];
      if (this.toks[k].kind === "name")
        names.push(this.toks[k].value);
      while (this.toks[k].kind !== "eof" && !(this.toks[k].kind === "op" && CLOSERS.includes(this.toks[k].value))) {
        const t = this.toks[k];
        if (this.toks[k - 1].kind === "op" && (this.toks[k - 1].value === "." || this.toks[k - 1].value === "?.")) {
          // a field: o.let, o.and
        } else if (t.kind === "name" && (t.value === "let" || t.value === "letrec")) {
          inner += 1;
        } else if (t.kind === "op" && t.value === ";") {
          if (!inner)
            break;
          inner -= 1;
        } else if (t.kind === "name" && t.value === "and" && !inner && this.toks[k + 1].kind === "name") {
          names.push(this.toks[k + 1].value);
        }
        k = this.skip(k);
      }
      return names;
    }

    letrec_binds() {
      const names = [], out = new Map();     // every name is in scope in every value (see letrec_names)
      try {
        while (true) {
          const t = this.tok, name = this.name();
          if (names.includes(name))
            this.err(`${name} is bound twice`, t);
          names.push(name);
          this.bind([name]);
          out.set(name, this.let_value(name)(null)[1].get(name));
          if (!this.eat("and", "name"))
            return out;
        }
      } finally {
        this.bind(names, -1);
      }
    }

    try_lambda() {
      /* x => e, _ => e, (params) [: T] => e; null (nothing read) if this isn't a lambda. A `(` starts one when its
         `)` is followed by `=>`, or by `:` and a return type then `=>`: decided by looking, never by trying. */
      const t = this.tok;
      if ((t.kind === "name" || t.kind === "under") && this.peek("=>") && !KEYWORDS.has(t.value)) {
        this.i += 2;
        return this.lambda_body([[t.value, t.value !== "_" ? [this.bindable(t.value, t)] : [], null, NO]], null);
      }
      if (!(this.at("(") && this.lambda_at(this.i)))
        return null;
      const head = this.extended(this.param_names(this.i), this.lambda_head);
      this.expect("=>");
      if (head[0].length > 1 && head[0].some(p => p[0] === "_"))
        this.err("`_` is the placeholder's parameter: name the parameters", t);
      return this.lambda_body(head[0], head[1]);
    }

    lambda_at(i) {
      /* Does the '(' at token i start a lambda: a group of parameters, then `=>`, or `:` a return type `=>`? */
      if (!this.lambdas.has(i))
        this.lambdas.set(i, this._lambda_at(i));
      return this.lambdas.get(i);
    }

    _lambda_at(i) {
      const j = this.pair.get(i);
      if (j === undefined || !this.params_at(i, j) || this.toks[j + 1].kind !== "op")
        return false;
      if (this.toks[j + 1].value === "=>")
        return true;
      if (this.toks[j + 1].value !== ":")
        return false;
      let k = j + 2, angle = 0;                 // a return type (what a type may hold), then =>
      for (let n = 0; n < MAX_RETURN_TYPE; n++) {
        const t = this.toks[k];
        const v = t.kind === "op" ? t.value : null;
        if (v === "=>")
          return angle === 0;
        if (OPENERS.includes(v)) {
          if (!this.pair.has(k))
            return false;
        } else if (v === "<") {
          angle += 1;
        } else if (v === ">" || v === ">=") {
          angle -= 1;
          if (angle < 0)
            return false;
        } else if (v !== null) {
          if (!(angle === 0 ? [".", "?.", "@", "|", "->"] : [",", ":", ".", "|", "->"]).includes(v))
            return false;
        } else if (!(["str", "num", "tag"].includes(t.kind) || t.kind === "name" && (!KEYWORDS.has(t.value) ||
          t.value === "null"))) {
          return false;
        }
        k = this.skip(k);
      }
      return false;
    }

    skip_type(k) {
      /* skip(k), and a `<...>` that closes as type arguments skipped whole: `(g: Fn<Int, Int>)`. */
      return this.closes.has(k) ? this.closes.get(k) + 1 : this.skip(k);
    }

    params_at(i, j) {
      /* Do the tokens between the '(' at i and the ')' at j read as parameters: patterns, each with an optional
         `: T` or `= d`? (`(a + 1)` and `(f(a))` don't.) */
      const toks = this.toks;
      let k = i + 1;
      while (k < j) {
        const t = toks[k];
        const v = t.kind === "op" ? t.value : null;
        if (t.kind === "name" && (!KEYWORDS.has(t.value) || CONSTANTS.has(t.value))) {
          k += 1;
          if (TAG_HELPERS.has(t.value) && toks[k].kind === "op" && toks[k].value === "(")
            k = this.skip(k);
        } else if (t.kind === "under" || t.kind === "num" || t.kind === "str") {
          k += 1;
        } else if (v === "-" && toks[k + 1].kind === "num") {
          k += 2;
        } else if (t.kind === "tag") {
          k += 1;
          if (toks[k].kind === "op" && toks[k].value === "(" && !toks[k].space)
            k = this.skip(k);
        } else if (v === "[" || v === "{") {
          k = this.skip(k);
        } else {
          return false;
        }
        if (toks[k].kind === "op" && (toks[k].value === ":" || toks[k].value === "="))
          while (k < j && !(toks[k].kind === "op" && toks[k].value === ","))
            k = this.skip_type(k);
        if (k < j && !(toks[k].kind === "op" && toks[k].value === ","))
          return false;
        k += 1;
      }
      return true;
    }

    param_names(i) {
      /* The names of a lambda's plain parameters (`(a, b: T = d)`), read ahead: each is in scope in every
         parameter's type and default. */
      const names = [], j = this.pair.get(i);
      let k = i + 1;
      while (k < j) {
        const t = this.toks[k], n = this.toks[k + 1];
        if (t.kind === "name" && !KEYWORDS.has(t.value) && n.kind === "op" && [":", "=", ",", ")"].includes(n.value))
          names.push(t.value);
        while (k < j && !(this.toks[k].kind === "op" && this.toks[k].value === ","))
          k = this.skip(k);
        k += 1;
      }
      return names;
    }

    lambda_head() {
      /* -> [[[pattern, names, type, default]...], return type]. */
      const seen = new Set();

      const param = () => {
        const t = this.tok, [pat, own] = this.pattern();
        const both = own.filter(n => seen.has(n));
        if (both.length)
          this.err(`${both.sort(cp_compare)[0]} is bound twice`, t);
        for (const n of own) seen.add(n);
        const ty = this.eat(":") ? this.type() : null;
        return [pat, own, ty, this.eat("=") ? this.within(new Frame("default"), this.nested, this.pipe) : NO];
      };
      const params = this.items("(", ")", param);
      return [params, this.eat(":") ? this.type() : null];
    }

    lambda_body(params, ret) {
      /* ["fn", params, body]: a destructuring parameter is a fresh name the body matches. */
      let out;
      if (params.length === 1 && params[0][0] === "_") {
        const u = this.fresh("x");
        out = ["fn", [param(u, params[0][2], params[0][3])], this.within(new Frame("bound", u), this.expr)];
      } else {
        let body = this.scoped(params.flatMap(p => p[1]), this.within, new Frame("lambda"), this.expr);
        const names = params.map(p => (typeof p[0] === "string" ? p[0] : this.fresh("p")));
        for (let k = params.length - 1; k >= 0; k--) {
          const name = names[k], p = params[k];
          body = name === p[0] ? body : ["match", name, [p[0], body]];
        }
        out = ["fn", params.map((p, k) => param(names[k], p[2], p[3])), body];
      }
      return ret !== null ? out.concat([new Map([["returns", ret]])]) : out;
    }

    pipe() {
      let left = this.ternary();
      while (this.eat("|>")) {
        const lam = this.try_lambda(), t = this.tok;
        if (lam !== null) {
          left = [lam, left];
        } else if (t.kind === "name" && BUILTINS.has(t.value) && !this.local(t.value) && this.peek("(", true)) {
          this.i += 1;                                     // xs |> take(5): xs is the built-in's first argument
          left = this.postfix([t.value, left].concat(this.args(t.value, 1)));
        } else {                                           // x |> g(a) is g(x, a); x |> g is g(x)
          const seen = [];
          const rhs = this.boundary(() => (seen.push(this.postfix(this.primary())), seen[0]));
          left = rhs === seen[0] && this.called ? [rhs[0], left].concat(rhs.slice(1)) : [rhs, left];
        }
      }
      return left;
    }

    ternary() {
      const c = this.binary(0);
      if (!this.eat("?"))
        return c;
      const a = this.try_lambda() || this.nested(() => this.ternary());
      this.expect(":", "expected ':' in c ? a : b");
      return ["if", c, a, this.try_lambda() || this.nested(() => this.ternary())];
    }

    binary(minp) {
      let left = this.unary(), union = null;      // union: the Union(...) node `A | B` built here, extended by `| C`
      while (true) {
        const t = this.tok;
        if (t.kind === "name" && t.value === "is" && minp <= 5) {
          const tag = this.next;
          if (!(tag.kind === "tag" || tag.kind === "name" && TAG_HELPERS_NONE.has(tag.value)))
            this.err("expected a tag after `is` (#name, some, none, ok, err, known, unknown)", tag);
          this.i += 2;
          left = [this.lib("is_tag"), left, ["quote", tag.value]];
          continue;
        }
        if (this.at("<-"))
          this.err("`<-` outside a do block (for a comparison write `a < -1`)");
        if (t.kind !== "op" || (BINARY.has(t.value) ? BINARY.get(t.value) : -1) < minp)
          return left;
        this.i += 1;
        let right = this.nested(p => this.binary(p), BINARY.get(t.value) + (t.value !== "??" ? 1 : 0));   // ?? is right-associative
        if (t.value === "|") {                    // A | B | C is Union(A, B, C), as in a type
          if (left === union)
            union.push(right);
          else
            left = union = [this.lib("Union"), left, right];
        } else if (t.value === "&&" || t.value === "||") {
          right = ["if", right, true, false];
          left = t.value === "&&" ? ["if", left, right, false] : ["if", left, true, right];
        } else {
          left = t.value === "??" ? [this.lib("or_else"), left, ["fn", [], right]]
            : [this.lib(LIB.get(t.value)), left, right];
        }
      }
    }

    unary() {
      if (this.eat("!"))
        return [this.lib("not"), this.nested(() => this.unary())];
      if (!this.eat("-"))
        return this.postfix(this.primary());
      const e = this.nested(() => this.unary());
      if (typeof e === "number")
        return e !== 0 ? norm(-e) : 0;
      return [this.lib("neg"), e];
    }

    args(builtin = null, offset = 0) {
      /* A call's arguments: each a boundary, but a built-in's only at its function parameters. */
      const arg = () => {
        if (builtin === null)
          return this.boundary(this.expr, true);
        return (FN_PARAMS.get(builtin) || []).includes(out.length + offset) ? this.boundary(this.expr) : this.expr();
      };
      const out = [];
      return this.items("(", ")", () => (out.push(arg()), out[out.length - 1]));
    }

    postfix(e) {
      this.called = false;                    // whether the last suffix was a call (for `|>`)
      while (true) {
        const t = this.tok, f = this.next;
        if (t.kind !== "op" || ![".", "?.", "[", "(", "@"].includes(t.value) || t.value === "(" && t.space ||
          t.value === "." && !["name", "num", "under"].includes(f.kind))
          return e;
        this.called = t.value === "(";
        this.i = this.i + 1;
        if (t.value === "." || t.value === "?.") {
          if (!["name", "num"].includes(f.kind) && t.value === "?." || KEYWORDS.has(f.value) && t.value === "?.")
            this.err("expected a field after ?.", f);
          this.i += 1;
          e = [this.lib(t.value === "." ? "get" : "get_opt"), e, f.kind === "num" ? f.value : ["quote", f.value]];
        } else if (t.value === "[") {
          e = [this.lib("get"), e, this.expr()];
          this.expect("]");
        } else if (t.value === "(") {
          this.i -= 1;
          e = [e].concat(this.args(typeof e === "string" && BUILTINS.has(e) && !this.local(e) ? e : null));
          this.called = true;
        } else {
          e = [this.lib("bind"), e, this.primary()];
        }
      }
    }

    primary() {
      const t = this.tok;
      if (["num", "str", "under", "tag"].includes(t.kind) ||
        t.kind === "name" && ["true", "false", "null", "match", "if"].includes(t.value))
        this.i += 1;
      if (t.kind === "num" || t.kind === "str")
        return t.kind === "num" ? t.value : ["quote", t.value];
      if (t.kind === "under")
        return this.placeholder(t);
      if (t.kind === "tag")
        return [this.lib("tag"), ["quote", t.value]].concat(this.at("(") && !this.tok.space ? [this.paren(this.expr)] : []);
      if (t.kind === "name" && CONSTANTS.has(t.value))
        return CONSTANTS.get(t.value);
      if (t.kind === "name" && t.value === "match")
        return this.match();
      if (t.kind === "name" && t.value === "if") {
        const c = this.nested(this.pipe);
        this.expect("then", "expected 'then' after the condition of if", "name");
        const a = this.expr();
        this.expect("else", "expected 'else' (if c then a else b)", "name");
        return ["if", c, a, this.expr()];
      }
      if (t.kind === "name" && ["let", "letrec", "do", "strict"].includes(t.value))
        return this.expr();
      if (t.kind === "name" && !KEYWORDS.has(t.value)) {
        if ((TYPE_NAMES.has(t.value) || /^[A-Z]/.test(t.value)) && this.peek("<", true) &&
          (TYPE_NAMES.has(t.value) && !this.local(t.value) || this.angle_closes(this.i + 1)))
          return this.type_atom();                         // List<Int>, Tree<T>; but N<M is a comparison
        return this.name();
      }
      if (this.at("(")) {
        const lam = this.try_lambda();
        return lam !== null ? lam : this.paren(this.expr);
      }
      if (this.at("["))
        return [this.lib("list")].concat(this.items("[", "]", this.expr));
      if (this.at("{"))
        return this.record();
      this.err(t.kind === "eof" ? "unexpected end of input" : `unexpected ${py_repr(t.value)}`);
    }

    record(typed = false) {
      /* {a: e, b, "c d": e}; with `b?: T` or `...` (or typed) a record type. */
      const fields = new Map(), optional = [], open_ = [];

      const field = () => {
        const t = this.tok;
        if (this.eat("..."))
          return void open_.push(true);
        if (t.kind !== "name" && t.kind !== "str")
          this.err("expected a field name");
        if (fields.has(t.value))
          this.err(`field ${t.value} given twice`);
        this.i += 1;
        if (this.at("?") && (typed || this.peek(":"))) {
          this.i += 1;
          optional.push(t.value);
        }
        if (typed || this.at(":")) {
          this.expect(":");
          fields.set(t.value, typed ? this.type() : this.expr());
        } else if (t.kind !== "name" || KEYWORDS.has(t.value)) {
          this.err("a shorthand field is a name", t);
        } else {
          fields.set(t.value, this.bindable(t.value, t));
        }
      };
      this.items("{", "}", () => (open_.length ? null : field()));
      if (!optional.length && !open_.length)
        return fields;
      return [this.lib("Record"), fields, new Map([["optional", ["quote", optional]], ["open", !!open_.length]])];
    }

    match() {
      const subject = this.expr();

      const arm = () => {
        const [pat, own] = this.pattern();
        this.expect("=>");
        return [pat, this.scoped(own, this.expr)];
      };
      const arms = this.items("{", "}", arm);
      return arms.length ? ["match", subject].concat(arms) : this.err("a match needs at least one arm");
    }

    // -- do blocks: every step calls the block's dictionary, held in a fresh name (C, or the first computation's)
    do() {
      this.i += 1;
      const c = this.fresh("C");
      const ctx = this.tok.kind === "name" ? this.name("a context (Option, Result, Known, List, Extension)")
        : this.at("(") ? this.paren(this.expr) : NO;
      this.expect("{");
      if (this.at("}"))
        this.err("an empty do block: its value and context are unknown");
      const head = ctx === NO ? null : ["let", new Map([[c, [this.lib("as_dictionary"), ctx]]])];
      const body = this.within(new Frame("do"), this.statements_of, c, head !== null);
      this.expect("}");
      return head === null ? body : head.concat([body]);
    }

    statements_of(c, known) {
      const steps = [];
      let own = [], depth = 0, binds = known;          // binds: whether the block's context is known
      try {
        while (true) {
          this.statements = this.statements + 1;
          depth = depth + 1;
          if (this.statements > MAX_STATEMENTS)
            this.err(`a do block of more than ${MAX_STATEMENTS} statements (split it into functions)`);
          const get = this.lib("get");
          let names = [];
          if (this.eat("<-")) {
            const e = this.expr();
            const k = known, ic = this.lib("in_context");
            steps.push(_ => (k ? [ic, c, e] : e));
            binds = this.at("}") || this.err("`<- e` ends a do block");
            break;
          }
          if (this.eat("let", "name")) {
            let pat;
            [pat, names] = this.pattern();
            steps.push(this.let_value(pat, false));
            this.expect(";", "expected ';' after a let in a do block");
          } else {
            const bind = this.try_bind_head();
            const e = this.expr();
            if (bind === null && !this.at(";")) {
              if (!this.at("}"))
                this.err("expected ';' or '}' in a do block");
              const g = get;
              steps.push(_ => [[g, c, ["quote", "pure"]], e]);
              break;
            }
            this.expect(";", "expected ';' after a binding (a do block ends with an expression)");
            if (bind === null && this.at("}"))
              this.err("a do block ends with an expression, not ';'");
            let pat, ty;
            [pat, names, ty] = bind || ["_", [], null];
            steps.push(this.step(c, known, get, e, pat, ty));
            known = binds = true;
          }
          this.bind(names);
          own = own.concat(names);
        }
      } finally {
        this.bind(own, -1);
        this.statements -= depth;
      }
      if (!binds)
        this.err("this do block binds nothing, so its context is unknown: name it (do Option { ... })");
      let node = null;
      for (let k = steps.length - 1; k >= 0; k--)
        node = steps[k](node);
      return node;
    }

    step(c, known, get, m, pat, ty) {
      /* -> wrap(rest): `flat_map(m, pat => rest)` in the block's dictionary; the first step binds it. */
      const tmp = typeof pat === "string" ? pat : this.fresh("p"), cf = known ? null : this.lib("context_for");

      const wrap = rest => {
        const k = ["fn", [param(tmp, ty, NO)], tmp === pat ? rest : ["match", tmp, [pat, rest]]];
        if (known)
          return [[get, c, ["quote", "flat_map"]], m, k];
        const mv = this.fresh("m");
        return ["let", new Map([[mv, m]]), ["let", new Map([[c, [cf, mv]]]), [[get, c, ["quote", "flat_map"]], mv, k]]];
      };
      return wrap;
    }

    try_bind_head() {
      /* `pat [: T] <-` -> [pattern, names, type], or null (nothing read): a statement binds when `<-` comes before
         its `;` (outside brackets `<-` means nothing else), decided by looking, never by trying. */
      let k = this.i;
      while (!(this.toks[k].kind === "eof" || this.toks[k].kind === "op" && [";", "<-"].includes(this.toks[k].value) ||
        this.toks[k].kind === "op" && CLOSERS.includes(this.toks[k].value)))
        k = this.skip(k);
      if (!(this.toks[k].kind === "op" && this.toks[k].value === "<-"))
        return null;
      const [pat, own] = this.pattern();
      const ty = this.eat(":") ? this.extended(typeof pat === "string" ? own : [], this.type) : null;   // it sees the name
      this.expect("<-");
      return [pat, own, ty];
    }

    // -- patterns -> [canonical pattern, the names it binds]
    pattern() {
      const own = [], t = this.tok;
      const pat = this.nested(this._pattern, own);
      if (new Set(own).size < own.length)
        this.err(`${own.find(n => own.indexOf(n) !== own.lastIndexOf(n))} is bound twice in this pattern`, t);
      return [pat, own];
    }

    _pattern(own) {
      const t = this.tok;
      this.i += 1;
      if (t.kind === "under")
        return "_";
      if (t.kind === "tag" || t.kind === "name" && TAG_HELPERS.has(t.value) && this.at("(")) {
        const sub = this.at("(") && (t.kind === "name" || !this.tok.space);     // some (x), but #t (x) is #t
        return ["tag", t.value].concat(sub ? [this.paren(() => this.nested(this._pattern, own))] : []);
      }
      if (t.kind === "name" && ["none", "true", "false", "null"].includes(t.value))
        return t.value === "none" ? ["tag", "none"] : CONSTANTS.get(t.value);
      if (t.kind === "num" || t.kind === "str")
        return t.kind === "num" ? t.value : ["quote", t.value];
      if (t.kind === "op" && t.value === "-" && this.tok.kind === "num") {
        this.i += 1;
        return norm(-this.toks[this.i - 1].value);
      }
      this.i -= 1;
      if (t.kind === "name") {
        own.push(this.name("a name or a pattern"));
        return own[own.length - 1];
      }
      if (this.at("["))
        return ["list"].concat(this.items("[", "]", () => this.nested(this._pattern, own)));
      if (this.at("{")) {
        const fields = this.items("{", "}", () => this.field_pattern(own));
        if (new Set(fields.map(f => f[0])).size < fields.length)
          this.err("a field is matched twice in this pattern", t);
        return new Map(fields);
      }
      this.err("expected a pattern");
    }

    field_pattern(own) {
      const k = this.tok;
      if (k.kind !== "name" && k.kind !== "str")
        this.err("expected a field name");
      this.i += 1;
      if (this.eat(":"))
        return [k.value, this.nested(this._pattern, own)];
      if (k.kind !== "name")
        this.err("a shorthand field is a name", k);
      own.push(this.bindable(k.value, k));
      return [k.value, k.value];
    }

    // -- types: canonical type expressions
    type() {
      return this.within(new Frame("type"), this._type);     // a `_` never escapes a type
    }

    _type() {
      const parts = [this.nested(this.type_atom)];
      while (this.eat("|"))
        parts.push(this.nested(this.type_atom));
      return parts.length === 1 ? parts[0] : [this.lib("Union")].concat(parts);
    }

    angle_closes(i) {
      /* Does the '<' at token i close with a '>', with only tokens a type may hold between? (see structure) */
      return this.closes.has(i);
    }

    type_args() {
      /* <T, ...>; a `>=` after it is split: List<Int>= ... */
      this.i += 1;
      const out = [this.type_or_interface()];
      while (this.eat(","))
        out.push(this.type_or_interface());
      const t = this.tok;
      if (t.kind === "op" && t.value === ">=")
        this.toks[this.i] = new Tok("op", "=", t.line, t.col + 1, false);
      else
        this.expect(">");
      return out;
    }

    type_or_interface() {
      const t = this.tok;
      if (t.kind === "str" || t.kind === "name" && !TYPE_NAMES.has(t.value) && this.peek(":")) {
        this.i += t.kind === "str" ? 1 : 2;
        return ["quote", t.kind === "str" ? t.value : t.value + ":" + this.name("an interface name")];
      }
      return this.type();
    }

    type_atom() {
      const t = this.tok;
      if (t.kind === "tag") {
        this.i += 1;
        return [this.lib("Tag"), ["quote", t.value]].concat(this.at("(") && !this.tok.space ? [this.paren(this.type)] : []);
      }
      if (t.kind === "name" && KEYWORDS_NOT_NULL.has(t.value))
        this.err(`unexpected ${py_repr(t.value)} in a type`);
      if (t.kind === "name" && (t.value === "null" || TYPE_NAMES.has(t.value) && !this.peek("(", true))) {
        this.i += 1;
        return t.value === "null" ? this.lib("Null")
          : this.type_ctor(t, this.at("<") && !this.tok.space ? this.type_args() : []);
      }
      if (t.kind === "name" && !this.peek("(", true) && this.peek("<", true)) {
        this.i += 1;
        return [this.bindable(t.value, t)].concat(this.type_args());     // Tree<T>: a user's type constructor
      }
      if (t.kind === "name")
        return this.postfix(this.primary());                             // Vector(n, T), Port, content.new
      if (this.at("["))
        return [this.lib("Tuple")].concat(this.items("[", "]", () => this.type()));
      if (this.at("{"))
        return this.record(true);
      if (!this.at("("))
        this.err("expected a type");
      const items = this.items("(", ")", () => this.type());
      if (this.eat("->"))
        return [this.lib("Fn"), [this.lib("list")].concat(items), this.type()];
      return items.length === 1 ? items[0] : this.err("expected '->' after a parameter list type");
    }

    type_ctor(t, args) {
      const arity = ARITY.get(t.value);
      if (args.length > arity)
        this.err(`${t.value} takes ${arity} type parameter${arity !== 1 ? "s" : ""}`, t);
      for (let k = args.length; k < arity; k++) args.push(this.lib("Any"));     // List is List<Any>
      if (t.value === "Ref") {                // Ref<Any>, Ref<File>, Ref<"doc:file">, Ref<doc:file>
        let a = args[0];
        if (a !== "Any" && a !== this.lib("Any") && !(Array.isArray(a) && a[0] === "quote"))
          a = typeof a === "string" && !TYPE_NAMES.has(a) ? ["quote", a]
            : this.err("Ref<...> takes an interface name (Ref<content>) or Any", t);
        return [this.lib("Ref"), a];
      }
      if (t.value === "Fn")
        return [this.lib("Fn"), [this.lib("list"), args[0]], args[1]];
      return arity ? [this.lib(t.value)].concat(args) : t.value;
    }
  }

  function param(name, ty, default_) {
    if (ty === null && default_ === NO)
      return name;
    const out = new Map([["name", name]]);
    if (ty !== null) out.set("type", ty);
    if (default_ !== NO) out.set("default", default_);
    return out;
  }

  function is_stack_overflow(ex) {      // V8, JavaScriptCore: RangeError; SpiderMonkey: InternalError
    return ex instanceof RangeError || (ex !== null && typeof ex === "object" && ex.name === "InternalError");
  }

  function _run(src, read) {
    if (typeof src !== "string") throw new TypeError("Lisse source is a string");
    const p = new Parser(src);
    try {
      return read.call(p);
    } catch (ex) {
      if (!is_stack_overflow(ex)) throw ex;
      p.err("nested too deeply for the parser (the host stack ran out)");
    }
  }

  function parse(src) {
    /* Source -> canonical expression. Throws ParseError. */
    return _run(src, Parser.prototype.program);
  }

  function parse_module(src) {
    /* Module source -> the canonical module expression (spec/modules.md). Throws ParseError. */
    return _run(src, Parser.prototype.module);
  }

  L.parser = {
    MAX_SOURCE, MAX_DEPTH, MAX_STATEMENTS, BUILTINS, FN_PARAMS, TAG_HELPERS, ARITY, TYPE_NAMES, KEYWORDS, CONSTANTS,
    BINARY, LIB, BLOCKED, TYPE_TOKENS, OPENERS, CLOSERS, MAX_RETURN_TYPE, NO, ParseError, TOKEN, ESCAPES, U_ESCAPE, Tok, lex, unescape, structure, Frame, Parser,
    param, _run, parse, parse_module,
    py_repr,     // JS helper (no Python counterpart): Python's repr, for messages
  };
})();
