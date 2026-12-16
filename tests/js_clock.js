#!/usr/bin/env node
/* The scenarios of tests/test_clock.py (read from stdin), in JavaScript: prints {scenario: observation}, which the
 * test compares with Python's. */
"use strict";
const fs = require("fs");
const path = require("path");
const L = require(path.join(__dirname, "..", "js", "lisse.js"));
const { Fault, Tagged, NOPAY } = L.values;
const { Runtime } = L;
const { Host, MockHost, allow_all } = L.host;

const { scenarios, t0 } = JSON.parse(fs.readFileSync(0, "utf8"));

function show(v) {
  if (v instanceof Map) {
    const o = {};
    for (const [k, x] of v) o[k] = show(x);
    return o;
  }
  if (Array.isArray(v)) return v.map(show);
  if (v instanceof Tagged) return v.value !== NOPAY ? { $tag: v.tag, value: show(v.value) } : { $tag: v.tag };
  return v;
}

function clock_of(spec) {
  if (spec === "count") {
    let n = 0;
    return () => (n += 1);
  }
  if (spec === "raise") return () => { throw new Error("no clock"); };
  if (spec === "str") return () => "noon";
  if (spec === "nan") return () => NaN;
  if (spec === "huge") return () => 1e20;
  return () => spec;
}

function observe(sc) {
  const audit = [];
  const clock = clock_of("clock" in sc ? sc.clock : t0);
  const host = sc.host || "none";
  let rt, ctx = null;
  const opts = { clock, audit: a => audit.push(a) };
  if (host === "mock") rt = new Runtime(new MockHost({ alice: ["time.*"] }), opts);
  else if (host === "allow_all") rt = new Runtime(new Host({ authorize: allow_all }), opts);
  else rt = new Runtime(null, opts);
  if (host !== "none") ctx = sc.principal;
  else if (sc.policy) ctx = rt.create_context("agent", sc.policy);
  const plan = rt.run(sc.program);
  if (sc.inspect) return { inspect: show(rt.inspect(plan)) };
  let out;
  try {
    out = { value: show(rt.execute(plan, ctx)) };
  } catch (e) {
    if (!(e instanceof Fault)) throw e;
    out = { fault: e.code };
  }
  out.audit = audit.filter(a => a.get("operation") === "time.now").map(a => [a.get("operation"), a.get("action"), a.get("decision")]);
  return out;
}

const out = {};
for (const [name, sc] of Object.entries(scenarios)) out[name] = observe(sc);
console.log(JSON.stringify(out));
