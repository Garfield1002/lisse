#!/usr/bin/env node
/* Runs every conformance/*.json case that has a frozen `core` through the JS evaluator, as
 * tests/test_conformance.py does for Python: env, fuel, effects, host, execute, caller, trace.
 * Prints a summary; exits non-zero on any failure.
 *
 *   node js/check.js            all cases
 *   node js/check.js --batch    read [{core, fuel, env}] JSON on stdin, print [{ok: dumps} | {fault, message}]
 */
"use strict";
const fs = require("fs");
const path = require("path");
require("./twig.js");
const T = globalThis.twig2;

const TRACE_CODES = ["denied", "not_found", "failed", "conflict"];

function runCase(c, hosts) {
  const host = c.host !== undefined ? T.fixtureHost(hosts[c.host]) : null;
  const budget = new T.Budget({ fuel: c.fuel !== undefined ? c.fuel : 1000000, effects: c.effects !== undefined ? c.effects : 1000 });
  let out;
  try {
    let v = T.evaluate(c.core, { env: c.env, host, budget });
    if (c.execute) v = T.execute(v, host, c.caller, budget);
    out = { ok: T.encode(v) };
  } catch (e) {
    if (!(e instanceof T.Fault)) throw e;
    out = { fault: e.code, message: e.message, cause: e.cause };
  }
  const trace = host ? host.trace.map(t => [t.cmd, typeof t.result === "string" && TRACE_CODES.includes(t.result) ? t.result : "ok"]) : null;
  return [out, trace];
}

function main() {
  const dir = path.join(__dirname, "..", "conformance");
  const files = fs.readdirSync(dir).filter(f => f.endsWith(".json")).sort();
  let pass = 0, fail = 0, skipped = 0;
  for (const f of files) {
    const data = JSON.parse(fs.readFileSync(path.join(dir, f), "utf8"));
    const hosts = data.hosts || {};
    data.cases.forEach((c, i) => {
      if (c.core === undefined) { skipped++; return; }
      const label = f + "#" + i + ": " + String(c.src || JSON.stringify(c.core)).slice(0, 100);
      let problem = null;
      try {
        const [out, trace] = runCase(c, hosts);
        if ("expect" in c) {
          if (!("ok" in out)) problem = "got fault " + out.fault + ": " + out.message + (out.cause ? "\n    " + (out.cause.stack || out.cause) : "");
          else if (T.dumps(out.ok) !== T.dumps(c.expect)) problem = "got    " + T.dumps(out.ok) + "\n    expect " + T.dumps(c.expect);
        } else if ("fault" in c) {
          if (out.fault !== c.fault) problem = "expected fault " + c.fault + ", got " + ("ok" in out ? T.dumps(out.ok) : out.fault + ": " + out.message);
        } else problem = "a case needs expect or fault";
        if (!problem && "trace" in c && JSON.stringify(trace) !== JSON.stringify(c.trace))
          problem = "trace " + JSON.stringify(trace) + " != " + JSON.stringify(c.trace);
      } catch (e) {
        problem = "crashed: " + (e && e.stack || e);
      }
      if (problem) { fail++; console.log("FAIL " + label + "\n    " + problem); } else pass++;
    });
  }
  console.log(pass + " passed, " + fail + " failed, " + skipped + " skipped (no core: parse errors)");
  process.exit(fail ? 1 : 0);
}

function batch() {
  const cases = JSON.parse(fs.readFileSync(0, "utf8"));
  const out = cases.map(c => {
    const budget = new T.Budget({ fuel: c.fuel !== undefined ? c.fuel : 1000000 });
    const r = T.run(c.core, { env: c.env, budget });
    return "ok" in r ? { ok: T.dumps(r.ok) } : { fault: r.fault.code, message: r.fault.message };
  });
  process.stdout.write(JSON.stringify(out));
}

if (process.argv.includes("--batch")) batch(); else main();
