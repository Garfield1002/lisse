#!/usr/bin/env node
/* Runs the conformance suite (conformance/*.json, see tools/conformance.py) through the JavaScript implementation:
 * every case's `src` (and its modules' sources) must parse to its frozen canonical core exactly (js/lisse/parser.js, fresh
 * `%` names included), or, for a `parse_error` case, fail with a ParseError whose message holds the expected text;
 * every case with a core must give its frozen result (value encoding, fault code, trace).
 *
 *   node js/check.js              all cases; exit 1 on any failure
 *   node js/check.js FILE...      only those files (e.g. plans.json)
 *   node js/check.js --batch      read [{core, env?}] JSON on stdin, print [{value} | {fault} | {slow: true}]
 *   node js/check.js --parse      read [[kind, src]] JSON on stdin (kind "expr" or "module"), print a line per
 *                                 source: its AST, or its parse error (tests/test_js_parser.py)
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

function ast_text(x) {
  /* A canonical AST as JSON text, objects (Maps or plain objects) in their own key order. Iterative: a left-nested
     chain (1 + 1 + ... + 1) is as deep as it is long. */
  const out = [], work = [x];
  const LIT = Symbol("text");
  while (work.length) {
    const y = work.pop();
    if (Array.isArray(y) && y[0] === LIT) out.push(y[1]);
    else if (Array.isArray(y)) {
      work.push([LIT, "]"]);
      for (let k = y.length - 1; k >= 0; k--) {
        work.push(y[k]);
        if (k) work.push([LIT, ","]);
      }
      out.push("[");
    } else if (y !== null && typeof y === "object") {
      const ks = y instanceof Map ? Array.from(y.keys()) : Object.keys(y);
      work.push([LIT, "}"]);
      for (let k = ks.length - 1; k >= 0; k--) {
        work.push(y instanceof Map ? y.get(ks[k]) : y[ks[k]]);
        work.push([LIT, (k ? "," : "") + JSON.stringify(ks[k]) + ":"]);
      }
      out.push("{");
    } else out.push(typeof y === "number" ? V.numstr(y) : JSON.stringify(y));
  }
  return out.join("");
}

function parse_problem(c, cm) {
  /* What is wrong with the JS parser on case c (cm: the same case read with Maps, in key order), or null. */
  const P = L.parser;
  const sources = [["expr", c.src, cm.get("core"), c.parse_error]];
  if (cm.has("modules"))
    for (const [n, m] of cm.get("modules")) sources.push(["module " + n, m.get("src"), m.get("core"), undefined]);
  for (const [what, src, core, expected] of sources) {
    if (src === undefined) continue;
    let ast;
    try {
      ast = what === "expr" ? P.parse(src) : P.parse_module(src);
    } catch (e) {
      if (!(e instanceof P.ParseError)) return `${what}: the parser crashed: ${String(e && e.stack || e).slice(0, 600)}`;
      if (expected !== undefined && e.message.includes(expected)) continue;
      return `${what}: ParseError ${String(e)}` + (expected !== undefined ? `, expected ${JSON.stringify(expected)}` : "");
    }
    if (expected !== undefined) return `${what}: parsed, expected the parse error ${JSON.stringify(expected)}`;
    const a = ast_text(ast), b = ast_text(core);
    if (a !== b) return `${what}: parsed to ${a.slice(0, 300)}, frozen core ${b.slice(0, 300)}`;
  }
  return null;
}

function label(c) {
  return (c.src !== undefined ? c.src : JSON.stringify(c.core)).slice(0, 100);
}

function main(argv) {
  const dir = path.join(__dirname, "..", "conformance");
  const only = argv.filter(a => a.endsWith(".json"));
  const files = fs.readdirSync(dir).filter(f => f.endsWith(".json") && (!only.length || only.includes(f))).sort();
  let pass = 0, fail = 0, parsed = 0, parse_errors = 0;
  for (const f of files) {
    const text = fs.readFileSync(path.join(dir, f), "utf8");
    const d = JSON.parse(text);
    const dm = V.loads(text).get("cases");         // the same cases with Maps: object keys in file order
    d.cases.forEach((c, k) => {
      let got, problem = parse_problem(c, dm[k]);
      if (c.src !== undefined) {
        if (c.parse_error !== undefined) parse_errors++;
        else parsed++;
      }
      if (problem === null && c.core !== undefined) {
        try {
          got = run(c, d.hosts || {});
        } catch (e) {
          problem = e instanceof TooSlow ? "too slow" : "crashed: " + String(e && e.stack || e).slice(0, 600);
        }
      }
      if (problem === null && c.core !== undefined) {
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
    });
  }
  console.log(`${pass} passed, ${fail} failed (sources parsed to their frozen core: ${parsed}; parse errors ` +
    `matched: ${parse_errors})`);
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

function parse_batch() {
  /* One line per source: "ast " and the AST's JSON text (ast_text, any depth), or {"error": [message, line, col]}
     or {"crash": text} as JSON. */
  const P = L.parser;
  const items = JSON.parse(fs.readFileSync(0, "utf8"));
  const lines = [];
  for (const [kind, src] of items) {
    let r;
    try {
      r = "ast " + ast_text(kind === "module" ? P.parse_module(src) : P.parse(src));
    } catch (e) {
      r = e instanceof P.ParseError ? JSON.stringify({ error: [e.message, e.line, e.col] })
        : JSON.stringify({ crash: String(e && e.stack || e).slice(0, 600) });
    }
    lines.push(r);
  }
  process.stdout.write(lines.join("\n") + "\n");
  return 0;
}

const args = process.argv.slice(2);
const cap = args.indexOf("--cap");
if (cap >= 0) STEP_CAP = Number(args[cap + 1]);
process.exitCode = args.includes("--batch") ? batch() : args.includes("--parse") ? parse_batch() : main(args);
