#!/usr/bin/env node
/* Runs the conformance suite (conformance/*.json, see tools/conformance.py) through the JavaScript implementation:
 * every case with a canonical core must give its frozen result (value encoding, fault code, trace). Cases that are
 * parse errors have no core and are Python-only.
 *
 *   node js/check.js              all cases; exit 1 on any failure
 *   node js/check.js FILE...      only those files (e.g. plans.json)
 *   node js/check.js --batch      read [{core, env?}] JSON on stdin, print [{value} | {fault} | {slow: true}]
 */
"use strict";
const fs = require("fs");
const path = require("path");
const L = require("./lisse.js");
const V = L.values;

let STEP_CAP = 4000;            // polls (of POLL_EVERY steps): past it a case is too slow (tools/conformance.py)

class TooSlow extends Error {}

function capped_poll() {
  // a fatal fault (nothing in Lisse catches `cancelled`), told apart from a case's own faults by its message
  let n = 0;
  return () => {
    n += 1;
    if (n > STEP_CAP) throw new V.Fault("cancelled", CAP_MESSAGE);
  };
}
const CAP_MESSAGE = "the conformance step cap";

function run(c, hosts) {
  /* -> {value} | {fault} (and trace for a host case), like tools/conformance.py run(). */
  const host = c.host !== undefined ? L.host.fixture_host(hosts[c.host]) : null;
  let modules = null;
  if (c.modules) {
    const table = {};
    for (const [n, m] of Object.entries(c.modules)) table[n] = { lisse: 1, module: m.core };
    modules = L.modules.DictLoader(table);
  }
  const rt = new L.runtime.Runtime(host, { poll: capped_poll(), modules });
  const out = {};
  try {
    const env = new Map();
    for (const [k, v] of Object.entries(c.env || {})) env.set(k, rt.decode({ lisse: 1, value: v }));
    let v = rt.evaluate(c.core, env);
    if (c.execute) v = rt.execute(v, c.caller === undefined ? null : c.caller, c.effects === undefined ? null : c.effects);
    out.value = rt.encode(v);
  } catch (e) {
    if (e instanceof V.Fault && e.code === "cancelled" && e.message === CAP_MESSAGE) throw new TooSlow();
    if (!(e instanceof V.Fault)) throw e;
    out.fault = e.code;
  }
  if (host !== null) out.trace = host.trace.map(t => [t.cmd, t.ok ? "ok" : t.result]);
  return out;
}

function label(c) {
  return (c.src !== undefined ? c.src : JSON.stringify(c.core)).slice(0, 100);
}

function main(argv) {
  const dir = path.join(__dirname, "..", "conformance");
  const only = argv.filter(a => a.endsWith(".json"));
  const files = fs.readdirSync(dir).filter(f => f.endsWith(".json") && (!only.length || only.includes(f))).sort();
  let pass = 0, fail = 0, skipped = 0;
  for (const f of files) {
    const d = JSON.parse(fs.readFileSync(path.join(dir, f), "utf8"));
    for (const c of d.cases) {
      if (c.core === undefined) { skipped++; continue; }
      let got, problem = null;
      try {
        got = run(c, d.hosts || {});
      } catch (e) {
        problem = e instanceof TooSlow ? "too slow" : "crashed: " + String(e && e.stack || e).slice(0, 600);
      }
      if (problem === null) {
        for (const k of ["value", "fault", "trace"]) {
          const a = got[k] === undefined ? "absent" : V.dumps(got[k]);
          const b = c[k] === undefined ? "absent" : V.dumps(c[k]);
          if (a !== b) { problem = `${k}: got ${a.slice(0, 300)}, frozen ${b.slice(0, 300)}`; break; }
        }
      }
      if (problem === null) pass++;
      else {
        fail++;
        console.log(`FAIL ${f}: ${label(c)}\n  ${problem}`);
      }
    }
  }
  console.log(`${pass} passed, ${fail} failed, ${skipped} without a core (parse errors: Python only)`);
  return fail === 0 ? 0 : 1;
}

function batch() {
  const cases = JSON.parse(fs.readFileSync(0, "utf8"));
  const parts = [];
  for (const c of cases) {
    let r;
    try {
      r = run(c, {});
    } catch (e) {
      if (e instanceof TooSlow) r = { slow: true };
      else r = { crash: String(e && e.stack || e).slice(0, 600) };
    }
    parts.push(V.dumps(r));
  }
  process.stdout.write("[" + parts.join(",\n") + "]\n");
  return 0;
}

const args = process.argv.slice(2);
const cap = args.indexOf("--cap");
if (cap >= 0) STEP_CAP = Number(args[cap + 1]);
process.exitCode = args.includes("--batch") ? batch() : main(args);
