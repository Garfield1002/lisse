"use strict";
const path = require("path");
const L = require((process.env.LROOT || path.join(__dirname, "..", "..")) + "/js/lisse.js");
const { Fault, Tagged, Extension, NOPAY } = L.values;
const { RefValue } = L.host;
const { Handle, Bytes } = L.extension;
function show(v) {
  if (v === null || typeof v === "boolean" || typeof v === "number" || typeof v === "string") return v;
  if (Array.isArray(v)) return v.map(show);
  if (v instanceof Map) { const o = {}; for (const [k, x] of v) o[k] = show(x); return o; }
  if (v instanceof Tagged) return v.value !== NOPAY ? { $tag: v.tag, value: show(v.value) } : { $tag: v.tag };
  if (v instanceof Bytes) return { $bytes: Array.from(v.data) };
  if (v instanceof Uint8Array) return { $raw: Array.from(v) };
  if (v instanceof RefValue) return { $ref: [v.type, v.ref] };
  if (v instanceof Handle) return { $handle: v.DESCRIBE };
  if (L.stdlib.is_fn(v)) return "$fn";
  if (v instanceof Extension) return "$extension";
  return { $other: String(v && v.constructor && v.constructor.name) };
}
function outcome(f) {
  try { return { value: show(f()) }; } catch (e) { if (e instanceof Fault) return { fault: e.code, msg: e.message.slice(0, 100) }; throw e; }
}
async function aoutcome(f) {
  try { return { value: show(await f()) }; } catch (e) { if (e instanceof Fault) return { fault: e.code, msg: e.message.slice(0, 100) }; throw e; }
}
function load(p) { const d = JSON.parse(require("fs").readFileSync(p, "utf8")); return d; }
function simple(D, ns, name, fn, { output = "Any", input = "{}", ...kw } = {}) {
  const p = new L.Provider(`org.example.${ns}`, { namespace: ns });
  p.effect(name, { input: D.types[input], output: D.types[output], ...kw }, fn);
  return p;
}
const sleep = ms => new Promise(r => setTimeout(r, ms));
module.exports = { L, show, outcome, aoutcome, load, simple, sleep, Fault, Tagged, RefValue, Bytes };
