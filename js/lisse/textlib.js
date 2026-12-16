/* Text, regular expressions, number and JSON parsing, civil time (spec/text.md): the standard namespaces `text`,
 * `regex` and `time`, and parse_num, parse_int, parse_json. Mirrors lisse/textlib.py function for function. Positions
 * and lengths are code points (JS strings are UTF-16: a text is read as an array of code points where it matters).
 * Unicode data (normalization, case mappings, categories) is the engine's: the same as Python's up to the Unicode
 * versions of the two (docs/PORTABILITY.md).
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, Tagged, NONE, NOPAY, Native, describe, is_num, is_int, norm, quote, SAFE, poll_now, cp_compare } = L.values;
  const { Call } = L.machine;
  const { LIB, native, _str, _list, _nat } = L.stdlib;
  const { compile_regex, RegexError } = L.intrinsics;

  const GeneratorFunction = Object.getPrototypeOf(function* () {}).constructor;

  function _namespace(ns) {
    /* A registrar of natives in the namespace record LIB[ns] (named "ns.name"). */
    if (!LIB.has(ns)) LIB.set(ns, new Map());
    const record = LIB.get(ns);
    return (name, params = "") => fn => {
      const spec = params.split(/\s+/).filter(p => p).map(p => [p.replace(/^\?/, ""), !p.startsWith("?")]);
      record.set(name, new Native(`${ns}.${name}`, spec, fn, fn instanceof GeneratorFunction));
      // keep the record's keys sorted, as a Lisse record's are
      const sorted = [...record.keys()].sort(cp_compare);
      const copy = new Map(record);
      record.clear();
      for (const k of sorted) record.set(k, copy.get(k));
      return fn;
    };
  }

  function _int(what, v) {
    if (!is_int(v)) throw new Fault("type", `${what}: expected an Int, got ${describe(v)}`);
    return v;
  }

  function _pos(what, v) {
    if (_int(what, v) < 0) throw new Fault("arg", `${what}: a position is not negative, got ${v}`);
    return v;
  }

  const cp = c => c.codePointAt(0);
  const rec = obj => {
    const m = new Map();
    for (const k of Object.keys(obj).sort(cp_compare)) m.set(k, obj[k]);
    return m;
  };

  // One text read as code points, kept for the next call: parsers call regex.match_at on the same text many times.
  let _last_text = null, _last_chars = null, _last_cps = null;
  function _read(text) {
    if (text !== _last_text) {
      _last_chars = Array.from(text);
      _last_cps = _last_chars.map(cp);
      _last_text = text;
    }
    return [_last_chars, _last_cps];
  }

  // ---------------------------------------------------------------------------------------------------- regex

  const regex = _namespace("regex");

  function _rx(what, pattern, whole = false) {
    _str(what, pattern);
    try {
      return compile_regex(pattern, true, whole);
    } catch (e) {
      if (e instanceof RegexError) throw new Fault("arg", `${what}: ${e.text}`);
      throw e;
    }
  }

  function _match(r, chars, caps) {
    const groups = [];
    for (let g = 1; g <= r.groups; g++) {
      const a = caps[2 * g], b = caps[2 * g + 1];
      groups.push(a >= 0 && b >= 0 ? new Tagged("some", chars.slice(a, b).join("")) : NONE);
    }
    const named = new Map();
    for (const name of [...r.names.keys()].sort(cp_compare)) named.set(name, groups[r.names.get(name) - 1]);
    return rec({ start: caps[0], end: caps[1], text: chars.slice(caps[0], caps[1]).join(""), groups, named });
  }

  function _all(r, cps) {
    /* Every non-overlapping match (see lisse/textlib.py _all). */
    const out = [], n = cps.length;
    let pos = 0, avoid = false;
    while (pos <= n) {
      const caps = r.search(cps, pos, false, avoid);
      if (caps === null) break;
      out.push(caps);
      avoid = caps[0] === caps[1];
      pos = caps[1];
    }
    return out;
  }

  regex("valid", "pattern")(function r_valid(pattern) {
    try {
      compile_regex(_str("regex.valid", pattern), true);
    } catch (e) {
      if (e instanceof RegexError) return new Tagged("err", e.text);
      throw e;
    }
    return new Tagged("ok", null);
  });

  regex("test", "pattern text")(function r_test(pattern, text) {
    const r = _rx("regex.test", pattern);
    return r.search(_read(_str("regex.test", text))[1], 0) !== null;
  });

  regex("search", "pattern text ?start")(function r_search(pattern, text, start) {
    const r = _rx("regex.search", pattern);
    const [chars, cps] = _read(_str("regex.search", text));
    start = start === NOPAY ? 0 : _pos("regex.search", start);
    if (start > cps.length) return NONE;
    const caps = r.search(cps, start);
    return caps === null ? NONE : new Tagged("some", _match(r, chars, caps));
  });

  regex("match", "pattern text")(function r_match(pattern, text) {
    const r = _rx("regex.match", pattern, true);
    const [chars, cps] = _read(_str("regex.match", text));
    const caps = r.search(cps, 0);
    return caps === null ? NONE : new Tagged("some", _match(r, chars, caps));
  });

  regex("match_at", "pattern text pos")(function r_match_at(pattern, text, pos) {
    const r = _rx("regex.match_at", pattern);
    const [chars, cps] = _read(_str("regex.match_at", text));
    if (_pos("regex.match_at", pos) > cps.length) return NONE;
    const caps = r.search(cps, pos, true);
    return caps === null ? NONE : new Tagged("some", _match(r, chars, caps));
  });

  regex("find_all", "pattern text")(function r_find_all(pattern, text) {
    const r = _rx("regex.find_all", pattern);
    const [chars, cps] = _read(_str("regex.find_all", text));
    return _all(r, cps).map(caps => _match(r, chars, caps));
  });

  function _template(r, t) {
    /* A replacement text -> [string | group number] (see lisse/textlib.py _template). */
    const s = Array.from(t), n = s.length, out = [];
    let i = 0, lit = "";
    while (i < n) {
      const c = s[i];
      if (c !== "$") {
        lit += c;
        i += 1;
        continue;
      }
      const nxt = i + 1 < n ? s[i + 1] : "";
      if (nxt === "$") {
        lit += "$";
        i += 2;
        continue;
      }
      let ref;
      if (nxt >= "0" && nxt <= "9" && nxt.length === 1) {
        ref = nxt;
        i += 2;
      } else if (nxt === "{") {
        const j = s.indexOf("}", i + 2);
        if (j < 0) throw new Fault("arg", "regex.replace: an unclosed ${ in the replacement");
        ref = s.slice(i + 2, j).join("");
        i = j + 1;
      } else throw new Fault("arg", "regex.replace: a $ in the replacement is $$, $n, ${n} or ${name}");
      let g;
      if (/^[0-9]+$/.test(ref)) {
        g = Number(ref);
        if (g > r.groups) throw new Fault("arg", `regex.replace: no group ${g}`);
      } else if (r.names.has(ref)) g = r.names.get(ref);
      else throw new Fault("arg", `regex.replace: no group named ${quote(ref)}`);
      if (lit) {
        out.push(lit);
        lit = "";
      }
      out.push(g);
    }
    if (lit) out.push(lit);
    return out;
  }

  regex("replace", "pattern text with")(function* r_replace(pattern, text, with_) {
    const r = _rx("regex.replace", pattern);
    _str("regex.replace", text);
    const fn = typeof with_ !== "string";
    const tpl = fn ? null : _template(r, with_);
    const [chars0, cps] = _read(text);
    const chars = chars0;         // the calls below may read other texts: keep this one's
    const out = [];
    let last = 0;
    for (const caps of _all(r, cps)) {
      out.push(chars.slice(last, caps[0]).join(""));
      if (fn) {
        const s = yield new Call(with_, [_match(r, chars, caps)]);
        if (typeof s !== "string") throw new Fault("type", `regex.replace: the function must give a Str, got ${describe(s)}`);
        out.push(s);
      } else {
        for (const part of tpl) {
          if (typeof part === "string") out.push(part);
          else {
            const a = caps[2 * part], b = caps[2 * part + 1];
            if (a >= 0 && b >= 0) out.push(chars.slice(a, b).join(""));
          }
        }
      }
      last = caps[1];
    }
    out.push(chars.slice(last).join(""));
    return out.join("");
  });

  regex("split", "pattern text")(function r_split(pattern, text) {
    const r = _rx("regex.split", pattern);
    const [chars, cps] = _read(_str("regex.split", text));
    const out = [];
    let last = 0;
    for (const caps of _all(r, cps)) {
      out.push(chars.slice(last, caps[0]).join(""));
      last = caps[1];
    }
    out.push(chars.slice(last).join(""));
    return out;
  });

  const _META = "\\.^$|?*+()[]{}-";
  regex("escape", "text")(function r_escape(text) {
    let out = "";
    for (const c of _str("regex.escape", text)) out += _META.includes(c) ? "\\" + c : c;
    return out;
  });

  // ----------------------------------------------------------------------------------------------------- text

  const text_ns = _namespace("text");
  const FORMS = ["NFC", "NFD", "NFKC", "NFKD"];

  text_ns("normalize", "s form")(function t_normalize(s, form) {
    _str("text.normalize", s);
    if (!FORMS.includes(form))
      throw new Fault("arg", `text.normalize: the form is NFC, NFD, NFKC or NFKD, got ${quote(String(form))}`);
    return s.normalize(form);
  });

  const MN = /\p{Mn}/u;
  function _fold_text(s) {
    let a = "";
    for (const c of s.normalize("NFKD")) a += c.toUpperCase().toLowerCase();
    let b = "";
    for (const c of a.normalize("NFKD")) if (!MN.test(c)) b += c;
    return b.normalize("NFC");
  }

  text_ns("fold", "s")(s => _fold_text(_str("text.fold", s)));

  const UPPER = /^[\p{Lu}\p{Lt}]$/u, LOWER = /^\p{Ll}$/u, OTHER = /^[\p{Lm}\p{Lo}]$/u, NUM = /^\p{N}$/u,
    MARK = /^\p{M}$/u;
  function _class(c) {
    if (UPPER.test(c)) return "U";
    if (LOWER.test(c)) return "L";
    if (OTHER.test(c)) return "O";
    if (NUM.test(c)) return "D";
    if (MARK.test(c)) return "M";
    return "X";
  }

  text_ns("words", "s")(function t_words(s) {
    /* See lisse/textlib.py t_words. */
    const out = [];
    let word = [], kinds = [];
    for (const c of _str("text.words", s)) {
      const k = _class(c);
      if (k === "X" || (k === "M" && !word.length)) {
        if (word.length) out.push(word.join(""));
        word = [];
        kinds = [];
        continue;
      }
      if (k === "M") {
        word.push(c);
        continue;
      }
      const prev = kinds.length ? kinds[kinds.length - 1] : null;
      let split = false;
      if (prev !== null) {
        if ((k === "D") !== (prev === "D")) split = true;
        else if (k === "U" && prev === "L") split = true;
        else if (k === "L" && prev === "U" && kinds.length > 1 && kinds[kinds.length - 2] === "U") {
          let i = word.length - 1;
          while (_class(word[i]) === "M") i -= 1;
          out.push(word.slice(0, i).join(""));
          word = word.slice(i);
          kinds = ["U"];
        }
      }
      if (split) {
        out.push(word.join(""));
        word = [];
        kinds = [];
      }
      word.push(c);
      kinds.push(k);
    }
    if (word.length) out.push(word.join(""));
    return out;
  });

  text_ns("slice", "s start ?end")(function t_slice(s, start, end) {
    const chars = Array.from(_str("text.slice", s));
    _int("text.slice", start);
    return (end === NOPAY ? chars.slice(start) : chars.slice(start, _int("text.slice", end))).join("");
  });

  function _u16(s, i) {
    /* The UTF-16 offset of code point index i (i <= the code point length). */
    let j = 0;
    for (let k = 0; k < i; k++) j += s.codePointAt(j) > 0xFFFF ? 2 : 1;
    return j;
  }
  function _cpi(s, j) {
    /* The code point index of UTF-16 offset j. */
    let n = 0;
    for (let k = 0; k < j; k++) {
      const c = s.charCodeAt(k);
      if (!(c >= 0xDC00 && c <= 0xDFFF)) n += 1;
    }
    return n;
  }
  function _cp_len(s) {
    let n = 0;
    for (const _ of s) n += 1;
    return n;
  }

  text_ns("index_of", "s part ?from")(function t_index_of(s, part, from) {
    _str("text.index_of", s), _str("text.index_of", part);
    from = from === NOPAY ? 0 : _pos("text.index_of", from);
    if (from > _cp_len(s)) return NONE;
    const j = s.indexOf(part, _u16(s, from));
    return j < 0 ? NONE : new Tagged("some", _cpi(s, j));
  });

  text_ns("last_index_of", "s part")(function t_last_index_of(s, part) {
    _str("text.last_index_of", s), _str("text.last_index_of", part);
    const j = s.lastIndexOf(part);
    return j < 0 ? NONE : new Tagged("some", _cpi(s, j));
  });

  text_ns("codes", "s")(s => Array.from(_str("text.codes", s), cp));

  text_ns("from_codes", "codes")(function t_from_codes(codes) {
    let out = "";
    for (const c of _list("text.from_codes", codes)) {
      if (!is_int(c) || c < 0 || c > 0x10FFFF || (c >= 0xD800 && c <= 0xDFFF))
        throw new Fault("arg", `text.from_codes: not a Unicode scalar value: ${is_int(c) ? c : describe(c)}`);
      out += String.fromCodePoint(c);
    }
    return out;
  });

  const MAX_TEXT = 1 << 24;

  function _fill(what, fill) {
    if (fill === NOPAY) return " ";
    if (_cp_len(_str(what, fill)) !== 1) throw new Fault("arg", `${what}: the fill is one code point`);
    return fill;
  }

  function _width(what, width) {
    if (_int(what, width) > MAX_TEXT) throw new Fault("arg", `${what}: the text would be longer than ${MAX_TEXT}`);
    return width;
  }

  text_ns("pad_start", "s width ?fill")(function t_pad_start(s, width, fill) {
    _str("text.pad_start", s);
    width = _width("text.pad_start", width);
    fill = _fill("text.pad_start", fill);
    return fill.repeat(Math.max(0, width - _cp_len(s))) + s;
  });

  text_ns("pad_end", "s width ?fill")(function t_pad_end(s, width, fill) {
    _str("text.pad_end", s);
    width = _width("text.pad_end", width);
    fill = _fill("text.pad_end", fill);
    return s + fill.repeat(Math.max(0, width - _cp_len(s)));
  });

  text_ns("repeat", "s n")(function t_repeat(s, n) {
    _str("text.repeat", s);
    _nat("text.repeat", n);
    if (_cp_len(s) * n > MAX_TEXT) throw new Fault("arg", `text.repeat: the text would be longer than ${MAX_TEXT}`);
    return s.repeat(n);
  });

  // -------------------------------------------------------------------------------------------- number parsing

  const NUM_SYNTAX = /^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$/;

  native("parse_num", "s")(function b_parse_num(s) {
    if (!NUM_SYNTAX.test(_str("parse_num", s))) return NONE;
    const v = Number(s);
    return Number.isFinite(v) ? new Tagged("some", norm(v)) : NONE;
  });

  const DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz";

  native("parse_int", "s ?radix")(function b_parse_int(s, radix) {
    _str("parse_int", s);
    radix = radix === NOPAY ? 10 : _int("parse_int", radix);
    if (radix < 2 || radix > 36) throw new Fault("arg", `parse_int: the radix is 2 to 36, got ${radix}`);
    let i = 0, neg = false;
    if (s[0] === "+" || s[0] === "-") {
      neg = s[0] === "-";
      i = 1;
    }
    if (i === s.length) return NONE;
    let v = 0;
    for (; i < s.length; i++) {
      const c = s[i];
      const d = c.charCodeAt(0) < 128 ? DIGITS.indexOf(c.toLowerCase()) : -1;
      if (d < 0 || d >= radix) return NONE;
      if (v > (SAFE - d) / radix) return NONE;
      v = v * radix + d;
    }
    return new Tagged("some", neg && v ? -v : v);
  });

  // ---------------------------------------------------------------------------------------------- JSON parsing

  const MAX_JSON_DEPTH = 256;

  class _JsonError extends Error {}

  class _Json {
    /* A strict JSON reader: see lisse/textlib.py _Json. Positions in messages are code points. */
    constructor(s) {
      this.s = Array.from(s);
      this.i = 0;
      this.n = this.s.length;
      this.steps = 0;
    }

    fail(what) { throw new _JsonError(`${what} at ${this.i}`); }

    ws() {
      while (this.i < this.n && " \t\n\r".includes(this.s[this.i])) this.i += 1;
    }

    at(k) { return this.s.slice(this.i, this.i + k).join(""); }

    value(depth) {
      if ((++this.steps & 1023) === 0) poll_now();
      this.ws();
      if (this.i >= this.n) this.fail("unexpected end");
      const c = this.s[this.i];
      if (c === "{" || c === "[") {
        if (depth >= MAX_JSON_DEPTH) this.fail("nested too deeply");
        return c === "{" ? this.obj(depth) : this.arr(depth);
      }
      if (c === '"') return this.string();
      for (const [word, v] of [["true", true], ["false", false], ["null", null]]) {
        if (this.at(word.length) === word) {
          this.i += word.length;
          return v;
        }
      }
      return this.number();
    }

    obj(depth) {
      this.i += 1;
      const out = new Map();
      this.ws();
      if (this.s[this.i] === "}") {
        this.i += 1;
        return out;
      }
      for (;;) {
        this.ws();
        if (this.s[this.i] !== '"') this.fail("expected a key");
        const k = this.string();
        if (out.has(k)) this.fail(`duplicate key ${quote(k)}`);
        this.ws();
        if (this.s[this.i] !== ":") this.fail("expected :");
        this.i += 1;
        out.set(k, this.value(depth + 1));
        this.ws();
        const c = this.s[this.i];
        this.i += 1;
        if (c === "}") {
          const sorted = new Map();
          for (const key of [...out.keys()].sort(cp_compare)) sorted.set(key, out.get(key));
          return sorted;
        }
        if (c !== ",") {
          this.i -= 1;
          this.fail("expected , or }");
        }
      }
    }

    arr(depth) {
      this.i += 1;
      const out = [];
      this.ws();
      if (this.s[this.i] === "]") {
        this.i += 1;
        return out;
      }
      for (;;) {
        out.push(this.value(depth + 1));
        this.ws();
        const c = this.s[this.i];
        this.i += 1;
        if (c === "]") return out;
        if (c !== ",") {
          this.i -= 1;
          this.fail("expected , or ]");
        }
      }
    }

    string() {
      const s = this.s, n = this.n;
      const SIMPLE = { '"': '"', "\\": "\\", "/": "/", b: "\b", f: "\f", n: "\n", r: "\r", t: "\t" };
      this.i += 1;
      let out = "";
      for (;;) {
        if (this.i >= n) this.fail("unterminated string");
        const c = s[this.i];
        if (c === '"') {
          this.i += 1;
          return out;
        }
        if (c < " ") this.fail("a control character in a string");
        if (c !== "\\") {
          out += c;
          this.i += 1;
          continue;
        }
        const e = s[this.i + 1];
        if (e !== undefined && Object.prototype.hasOwnProperty.call(SIMPLE, e)) {
          out += SIMPLE[e];
          this.i += 2;
          continue;
        }
        if (e !== "u") this.fail("a bad escape");
        let u = this.hex4(this.i + 2);
        this.i += 6;
        if (u >= 0xD800 && u <= 0xDBFF && s[this.i] === "\\" && s[this.i + 1] === "u") {
          const lo = this.hex4(this.i + 2);
          if (lo >= 0xDC00 && lo <= 0xDFFF) {
            this.i += 6;
            u = 0x10000 + ((u - 0xD800) << 10) + (lo - 0xDC00);
          }
        }
        if (u >= 0xD800 && u <= 0xDFFF) this.fail("a lone surrogate");
        out += String.fromCodePoint(u);
      }
    }

    hex4(j) {
      const h = this.s.slice(j, j + 4);
      if (h.length !== 4 || h.some(c => !"0123456789abcdefABCDEF".includes(c))) this.fail("a bad \\u escape");
      return parseInt(h.join(""), 16);
    }

    number() {
      const s = this.s, j = this.i, dig = c => c !== undefined && c >= "0" && c <= "9";
      let i = j;
      if (s[i] === "-") i += 1;
      if (s[i] === "0") i += 1;
      else if (s[i] !== undefined && s[i] >= "1" && s[i] <= "9") while (dig(s[i])) i += 1;
      else this.fail("unexpected character");
      if (s[i] === ".") {
        i += 1;
        const k = i;
        while (dig(s[i])) i += 1;
        if (i === k) this.fail("a bad number");
      }
      if (s[i] === "e" || s[i] === "E") {
        i += 1;
        if (s[i] === "+" || s[i] === "-") i += 1;
        const k = i;
        while (dig(s[i])) i += 1;
        if (i === k) this.fail("a bad number");
      }
      this.i = i;
      const v = Number(s.slice(j, i).join(""));
      if (!Number.isFinite(v)) {
        this.i = j;
        this.fail("a number out of range");
      }
      return norm(v);
    }
  }

  native("parse_json", "s")(function b_parse_json(s) {
    const p = new _Json(_str("parse_json", s));
    try {
      const v = p.value(0);
      p.ws();
      if (p.i !== p.n) p.fail("trailing text");
      return new Tagged("ok", v);
    } catch (e) {
      if (e instanceof _JsonError) return new Tagged("err", e.message);
      throw e;
    }
  });

  // ------------------------------------------------------------------------------------------------------ time

  const time_ns = _namespace("time");
  const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
    "November", "December"];
  const MAX_OFFSET = 1439;
  const MAX_TIME = 8640000000000;
  const fdiv = (a, b) => Math.floor(a / b);
  const fmod = (a, b) => a - Math.floor(a / b) * b;

  function _offset(what, offset) {
    if (offset === NOPAY) return 0;
    if (_int(what, offset) < -MAX_OFFSET || offset > MAX_OFFSET)
      throw new Fault("arg", `${what}: the offset is minutes east of UTC, at most ${MAX_OFFSET} either way`);
    return offset;
  }

  function _civil_from_days(z) {
    z += 719468;
    const era = fdiv(z, 146097);
    const doe = z - era * 146097;
    const yoe = fdiv(doe - fdiv(doe, 1460) + fdiv(doe, 36524) - fdiv(doe, 146096), 365);
    const doy = doe - (365 * yoe + fdiv(yoe, 4) - fdiv(yoe, 100));
    const mp = fdiv(5 * doy + 2, 153);
    const d = doy - fdiv(153 * mp + 2, 5) + 1;
    const m = mp < 10 ? mp + 3 : mp - 9;
    return [yoe + era * 400 + (m <= 2 ? 1 : 0), m, d];
  }

  function _days_from_civil(y, m, d) {
    y -= m <= 2 ? 1 : 0;
    const era = fdiv(y, 400);
    const yoe = y - era * 400;
    const doy = fdiv(153 * (m > 2 ? m - 3 : m + 9) + 2, 5) + d - 1;
    const doe = yoe * 365 + fdiv(yoe, 4) - fdiv(yoe, 100) + doy;
    return era * 146097 + doe - 719468;
  }

  const _leap = y => fmod(y, 4) === 0 && (fmod(y, 100) !== 0 || fmod(y, 400) === 0);
  const _month_days = (y, m) => [31, _leap(y) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1];

  function _seconds(what, t) {
    if (!is_num(t)) throw new Fault("type", `${what}: expected a Num (seconds since 1970), got ${describe(t)}`);
    if (t < -MAX_TIME || t > MAX_TIME) throw new Fault("arg", `${what}: the time is out of range (±${MAX_TIME} seconds)`);
    return Math.floor(t);
  }

  function _civil(t, offset) {
    const s = t + offset * 60;
    const days = fdiv(s, 86400), r = fmod(s, 86400);
    const [y, m, d] = _civil_from_days(days);
    return { year: y, month: m, day: d, hour: fdiv(r, 3600), minute: fmod(fdiv(r, 60), 60), second: fmod(r, 60),
      weekday: fmod(days + 3, 7) + 1, yday: days - _days_from_civil(y, 1, 1) + 1 };
  }

  time_ns("civil", "t ?offset")(function tm_civil(t, offset) {
    return rec(_civil(_seconds("time.civil", t), _offset("time.civil", offset)));
  });

  time_ns("from_civil", "date ?offset")(function tm_from_civil(date, offset) {
    const what = "time.from_civil";
    if (!(date instanceof Map)) throw new Fault("type", `${what}: expected a Record, got ${describe(date)}`);
    offset = _offset(what, offset);
    const vals = {};
    for (const [k, lo, hi, req] of [["year", -271820, 275759, true], ["month", 1, 12, true], ["day", 1, 31, true],
      ["hour", 0, 23, false], ["minute", 0, 59, false], ["second", 0, 59, false]]) {
      if (!date.has(k)) {
        if (req) throw new Fault("arg", `${what}: the date has no ${k}`);
        vals[k] = 0;
        continue;
      }
      const v = _int(what, date.get(k));
      if (v < lo || v > hi) throw new Fault("arg", `${what}: ${k} ${v} is out of range`);
      vals[k] = v;
    }
    if (vals.day > _month_days(vals.year, vals.month))
      throw new Fault("arg", `${what}: day ${vals.day} is past the end of the month`);
    const days = _days_from_civil(vals.year, vals.month, vals.day);
    return days * 86400 + vals.hour * 3600 + vals.minute * 60 + vals.second - offset * 60;
  });

  const p2 = n => String(n).padStart(2, "0");
  const _z = (n, w) => (n < 0 ? "-" : "") + String(Math.abs(n)).padStart(w, "0");
  const _zone = offset => (offset < 0 ? "-" : "+") + p2(fdiv(Math.abs(offset), 60)) + ":" + p2(Math.abs(offset) % 60);
  const ISO = "%Y-%m-%dT%H:%M:%S%Z";

  time_ns("format", "t ?pattern ?offset")(function tm_format(t, pattern, offset) {
    const what = "time.format";
    t = _seconds(what, t);
    pattern = pattern === NOPAY ? ISO : _str(what, pattern);
    offset = _offset(what, offset);
    const c = _civil(t, offset);
    const p = Array.from(pattern), n = p.length;
    let out = "", i = 0;
    while (i < n) {
      const ch = p[i];
      if (ch !== "%") {
        out += ch;
        i += 1;
        continue;
      }
      const d = i + 1 < n ? p[i + 1] : "";
      i += 2;
      const h12 = c.hour % 12 || 12;
      switch (d) {
        case "Y": out += _z(c.year, 4); break;
        case "y": out += p2(fmod(c.year, 100)); break;
        case "m": out += p2(c.month); break;
        case "d": out += p2(c.day); break;
        case "e": out += String(c.day).padStart(2, " "); break;
        case "H": out += p2(c.hour); break;
        case "I": out += p2(h12); break;
        case "p": out += c.hour < 12 ? "AM" : "PM"; break;
        case "M": out += p2(c.minute); break;
        case "S": out += p2(c.second); break;
        case "j": out += String(c.yday).padStart(3, "0"); break;
        case "u": out += String(c.weekday); break;
        case "a": out += DAYS[c.weekday - 1].slice(0, 3); break;
        case "A": out += DAYS[c.weekday - 1]; break;
        case "b": out += MONTHS[c.month - 1].slice(0, 3); break;
        case "B": out += MONTHS[c.month - 1]; break;
        case "s": out += String(t); break;
        case "z": out += _zone(offset); break;
        case "Z": out += offset === 0 ? "Z" : _zone(offset); break;
        case "%": out += "%"; break;
        default: throw new Fault("arg", `time.format: unknown directive %${d}`);
      }
    }
    return out;
  });

  function _digits(s, i, k) {
    const part = s.slice(i, i + k);
    if (part.length !== k || !/^[0-9]+$/.test(part)) return null;
    return Number(part);
  }

  time_ns("parse", "s")(function tm_parse(s) {
    /* See lisse/textlib.py tm_parse. Only ASCII is accepted, so UTF-16 offsets are code points here. */
    _str("time.parse", s);
    const y = _digits(s, 0, 4), mo = _digits(s, 5, 2), d = _digits(s, 8, 2);
    if (y === null || mo === null || d === null || s[4] !== "-" || s[7] !== "-") return NONE;
    let i = 10, h = 0, mi = 0, sec = 0, frac = "", off = 0;
    if (i < s.length && "Tt ".includes(s[i])) {
      h = _digits(s, i + 1, 2);
      mi = _digits(s, i + 4, 2);
      if (h === null || mi === null || s[i + 3] !== ":") return NONE;
      i += 6;
      if (s[i] === ":") {
        sec = _digits(s, i + 1, 2);
        if (sec === null) return NONE;
        i += 3;
        if (s[i] === "." || s[i] === ",") {
          let j = i + 1;
          while (j < s.length && s[j] >= "0" && s[j] <= "9") j += 1;
          frac = s.slice(i + 1, j);
          if (frac.length < 1 || frac.length > 9) return NONE;
          i = j;
        }
      }
      if (i < s.length && (s[i] === "Z" || s[i] === "z")) i += 1;
      else if (i < s.length && (s[i] === "+" || s[i] === "-")) {
        const oh = _digits(s, i + 1, 2);
        const colon = s[i + 3] === ":";
        const om = _digits(s, colon ? i + 4 : i + 3, 2);
        if (oh === null || om === null || oh > 23 || om > 59) return NONE;
        off = (oh * 60 + om) * (s[i] === "-" ? -1 : 1);
        i += colon ? 6 : 5;
      }
    }
    if (i !== s.length || !(mo >= 1 && mo <= 12 && d >= 1 && d <= _month_days(y, mo) && h <= 23 && mi <= 59 && sec <= 59))
      return NONE;
    const t = _days_from_civil(y, mo, d) * 86400 + h * 3600 + mi * 60 + sec - off * 60;
    if (frac) return new Tagged("some", norm(t + Number(frac) / 10 ** frac.length));
    return new Tagged("some", t);
  });

  // time.now: a standard operation (the runtime performs it, judged by the policy: js/lisse/hosting.js), not a native
  {
    const record = LIB.get("time");
    record.set("now", new L.plans.Command("time.now", new L.types.Type("Record", [new Map(), new Set(), false]),
      L.types.PRIM.get("Num")));
    const sorted = [...record].sort((a, b) => cp_compare(a[0], b[0]));     // a Lisse record's keys are sorted
    record.clear();
    for (const [k, v] of sorted) record.set(k, v);
  }

  L.textlib = { _fold_text, _class, MAX_TEXT, MAX_JSON_DEPTH, MAX_TIME };
})();
