/* Reference ids (spec/composition.md §1.1): a reference's id is a *reference datum*: a Str, Num, Bool, Null, Bytes,
 * a List or record of reference data, or another reference. One module so every boundary (Lisse values, host data,
 * the value envelope, show) reads and writes ids the same way. Port of lisse/refs.py.
 *
 * In JavaScript an id is a Lisse value: records are Maps (keys in code-point order), lists Arrays, Bytes the Bytes
 * class, references RefValues. Host data may also give plain objects and Uint8Arrays (read by from_host).
 */
(function () {
  "use strict";
  const L = globalThis.Lisse || (globalThis.Lisse = {});
  const { Fault, describe, well_formed, norm, cp_compare, json_str, numstr } = L.values;

  const ID_DEPTH = 64;      // how deep a reference id may nest (records, lists and references inside it)

  const Bytes_ = () => L.extension.Bytes;
  const Ref_ = () => L.host.RefValue;
  const is_plain = x => L.values.is_plain_object(x);

  function sorted(keys) { return Array.from(keys).sort(cp_compare); }

  /* A Lisse value as a reference id: a fresh copy (ids are immutable data), or the fault `type`. */
  function check_id(x, what = "ref(type, id)", depth = 0) {
    if (depth > ID_DEPTH) throw new Fault("type", `${what}: a reference id nests more than ${ID_DEPTH} levels`);
    if (x === null || typeof x === "boolean" || typeof x === "string") return x;
    if (typeof x === "number") return norm(x);
    if (Array.isArray(x)) return x.map(y => check_id(y, what, depth + 1));
    if (x instanceof Map) {
      const out = new Map();
      for (const k of sorted(x.keys())) out.set(k, check_id(x.get(k), what, depth + 1));
      return out;
    }
    const Bytes = Bytes_(), RefValue = Ref_();
    if (x instanceof Bytes) return x;
    if (x instanceof RefValue) return new RefValue(x.type, check_id(x.ref, what, depth + 1));
    throw new Fault("type", `${what}: an id is reference data (Str, Num, Bool, Null, Bytes, a List or record of them, ` +
      `or a Ref), got ${describe(x)}`);
  }

  /* Host data (a handler's, a canonicalizer's) as a reference id: Uint8Arrays become Bytes, RefValues stay references
     (their ids read the same way), plain objects are records. Anything else is the host's fault (contract). */
  function from_host(x, where, depth = 0) {
    if (depth > ID_DEPTH) throw new Fault("contract", `${where}: a reference id nests more than ${ID_DEPTH} levels`);
    if (x === null || typeof x === "boolean") return x;
    if (typeof x === "string") return well_formed(x);
    if (typeof x === "number") {
      try {
        return norm(x);
      } catch (e) {
        throw new Fault("contract", `${where}: a reference id holds a number Lisse can't represent`);
      }
    }
    if (Array.isArray(x)) return x.map(y => from_host(y, where, depth + 1));
    const Bytes = Bytes_(), RefValue = Ref_();
    if (x instanceof Map || is_plain(x)) {
      const keys = x instanceof Map ? Array.from(x.keys()) : Object.keys(x);
      const out = new Map();
      for (const k of keys) {
        if (typeof k !== "string") throw new Fault("contract", `${where}: a reference id's record keys are strings`);
        out.set(well_formed(k), from_host(x instanceof Map ? x.get(k) : x[k], where, depth + 1));
      }
      return new Map(sorted(out.keys()).map(k => [k, out.get(k)]));
    }
    if (x instanceof Uint8Array) return new Bytes(x);
    if (x instanceof Bytes) return x;
    if (x instanceof RefValue) {
      if (typeof x.type !== "string" || !x.type)
        throw new Fault("contract", `${where}: a nested reference's type is a non-empty Str`);
      return new RefValue(well_formed(x.type), from_host(x.ref, where, depth + 1));
    }
    throw new Fault("contract", `${where}: a reference id is reference data, got a JavaScript ` +
      `${x === undefined ? "undefined" : (x && x.constructor && x.constructor.name) || typeof x}`);
  }

  /* A copy of an id for host code (records and lists rebuilt; Bytes as Bytes, references as RefValues). */
  function to_host(x) {
    if (Array.isArray(x)) return x.map(to_host);
    if (x instanceof Map) return new Map(Array.from(x, ([k, v]) => [k, to_host(v)]));
    const RefValue = Ref_();
    if (x instanceof RefValue) return new RefValue(x.type, to_host(x.ref));
    return x;
  }

  /* A string equal for equal ids (for caches and handle tables). */
  function key(x) {
    if (Array.isArray(x)) return "L[" + x.map(key).join(",") + "]";
    if (x instanceof Map) return "R{" + sorted(x.keys()).map(k => json_str(k) + ":" + key(x.get(k))).join(",") + "}";
    if (typeof x === "boolean") return x ? "T" : "F";
    if (typeof x === "number") return "N" + numstr(norm(x));
    if (typeof x === "string") return "S" + json_str(x);
    const Bytes = Bytes_(), RefValue = Ref_();
    if (x instanceof Bytes) return "b" + Array.from(x.data, b => b.toString(16).padStart(2, "0")).join("");
    if (x instanceof RefValue) return "ref(" + json_str(x.type) + "," + key(x.ref) + ")";
    return "0";
  }

  /* The references inside an id (depth first, outermost first). */
  function nested(x, out = []) {
    if (Array.isArray(x)) for (const y of x) nested(y, out);
    else if (x instanceof Map) for (const k of sorted(x.keys())) nested(x.get(k), out);
    else if (x instanceof Ref_()) out.push(x);
    return out;
  }

  /* The id with each reference r directly inside it (not inside another reference) replaced by f(r). */
  function replace_nested(x, f) {
    if (Array.isArray(x)) return x.map(y => replace_nested(y, f));
    if (x instanceof Map) return new Map(Array.from(x, ([k, v]) => [k, replace_nested(v, f)]));
    if (x instanceof Ref_()) return f(x);
    return x;
  }

  // ------------------------------------------------------------------------------------------- the value envelope

  /* An id in the value format (spec/values.md): strings, numbers, booleans and null as themselves, lists as lists,
     records always as {"$record": {...}} (never read as a marker), references as {"$ref": ...}. Bytes have no value
     encoding (unencodable). JSON objects are Maps (as encoding.js writes them). */
  function encode(x) {
    if (x === null || typeof x === "boolean" || typeof x === "number") return x;
    if (typeof x === "string") return well_formed(x);
    if (Array.isArray(x)) return x.map(encode);
    if (x instanceof Map) {
      const inner = new Map();
      for (const k of sorted(x.keys())) inner.set(k, encode(x.get(k)));
      return new Map([["$record", inner]]);
    }
    if (x instanceof Ref_())
      return new Map([["$ref", new Map([["ref", encode(x.ref)], ["type", well_formed(x.type)]])]]);
    throw new Fault("unencodable", "a reference whose id holds Bytes can't be encoded (it can cross the provider protocol)");
  }

  /* encode's inverse (JSON objects as Maps or plain objects); bad(message) throws the decoder's fault. */
  function decode(j, bad, depth = 0) {
    const { is_rec, rec_keys, rec_get } = L.plans.H;
    if (depth > ID_DEPTH) bad("a reference id nests too deeply");
    if (j === null || typeof j === "boolean" || typeof j === "string") return j;
    if (typeof j === "number") return norm(j);
    if (Array.isArray(j)) return j.map(y => decode(y, bad, depth + 1));
    if (is_rec(j)) {
      const ks = rec_keys(j);
      if (ks.length === 1 && ks[0] === "$record" && is_rec(rec_get(j, "$record"))) {
        const r = rec_get(j, "$record");
        const out = new Map();
        for (const k of sorted(rec_keys(r))) out.set(k, decode(rec_get(r, k), bad, depth + 1));
        return out;
      }
      if (ks.length === 1 && ks[0] === "$ref" && is_rec(rec_get(j, "$ref"))) {
        const v = rec_get(j, "$ref");
        const vk = sorted(rec_keys(v));
        if (vk.length === 2 && vk[0] === "ref" && vk[1] === "type" && typeof rec_get(v, "type") === "string" &&
          rec_get(v, "type"))
          return new (Ref_())(rec_get(v, "type"), decode(rec_get(v, "ref"), bad, depth + 1));
      }
    }
    bad("a reference id is reference data");
  }

  /* An id as Lisse source text (show). */
  function text(x) {
    if (typeof x === "string" || x === null || typeof x === "boolean" || typeof x === "number") return (typeof L.show === "function" ? L.show : L.show.show)(x);
    if (Array.isArray(x)) return "[" + x.map(text).join(", ") + "]";
    if (x instanceof Map) return "{" + sorted(x.keys()).map(k => `${json_str(k)}: ${text(x.get(k))}`).join(", ") + "}";
    const Bytes = Bytes_(), RefValue = Ref_();
    if (x instanceof Bytes) return `<bytes ${x.data.length}>`;
    if (x instanceof RefValue) return `ref(${json_str(x.type)}, ${text(x.ref)})`;
    return `<${describe(x)}>`;
  }

  L.refs = { ID_DEPTH, check_id, from_host, to_host, key, nested, replace_nested, encode, decode, text };
})();
