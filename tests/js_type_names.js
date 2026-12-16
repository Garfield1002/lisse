#!/usr/bin/env node
/* The scenarios of tests/test_type_names.py's comparison, in JavaScript: two providers declaring the same short
 * resource type name (spec/extension.md §5.1). Prints the observations as JSON; the Python test compares them with
 * its own. */
"use strict";
const path = require("path");
const L = require(path.join(__dirname, "..", "js", "lisse.js"));
const { Fault, Tagged, NOPAY } = L.values;
const { Provider, Runtime } = L;
const { RefValue } = L.host;

function show(v) {
  if (v === null || typeof v === "boolean" || typeof v === "number" || typeof v === "string") return v;
  if (Array.isArray(v)) return v.map(show);
  if (v instanceof Map) {
    const o = {};
    for (const [k, x] of v) o[k] = show(x);
    return o;
  }
  if (v instanceof Tagged) return v.value !== NOPAY ? { $tag: v.tag, value: show(v.value) } : { $tag: v.tag };
  if (v instanceof RefValue) return { $ref: [v.type, show(v.ref)] };
  return { $other: String(v && v.constructor && v.constructor.name) };
}

function outcome(f) {
  try {
    return { value: show(f()) };
  } catch (e) {
    if (e instanceof Fault) return { fault: e.code };
    if (e instanceof Error && !(e instanceof TypeError)) return { error: "ValueError" };
    throw e;
  }
}

function session_provider(ns, log) {
  const p = new Provider(`t.${ns}`, { namespace: ns });
  p.resource_type("Session", { canonicalize: i => i.toLowerCase(),
    parent: i => (i.includes("@") ? new RefValue("Host", i.split("@").pop()) : null) });
  p.resource_type("Host");
  p.effect("use", { input: "{of: Ref<Session>}", output: "{seen: Str, back: Ref<Session>, host: Bool}",
    authorization: { action: `${ns}.use`, target: "of" } }, (ctx, a) => {
    const of = a.get("of");
    log.push([ns, of.type, of.ref]);
    return new Map([["seen", of.type], ["back", new RefValue("Session", of.ref + "!")],
      ["host", ctx.allows(`${ns}.host`, new RefValue("Host", "h"))]]);
  });
  p.effect("make", { input: "{}", output: "Ref<Session>", authorization: { action: `${ns}.make` } },
    () => new RefValue("Session", "made"));
  p.implements("Session", "t:Usable", { use: "use" });
  return p;
}

function peeker(id, ns, input) {
  const x = new Provider(id, { namespace: ns });
  x.effect("peek", { input, output: "Str", authorization: { action: "peek", target: "of" } },
    (ctx, a) => a.get("of").type);
  return x;
}

const SOURCES = JSON.parse(require("fs").readFileSync(0, "utf8"));

const out = {};
for (const which of ["two", "one"]) {
  const log = [];
  const rt = new Runtime();
  rt.register(session_provider("git", log));
  if (which === "two") rt.register(session_provider("ssh", log));
  const seen = [];
  const ctx = rt.create_context("alice", req => {
    seen.push(req.get("resources").map(r => r.type));
    return "allow";
  });
  const obs = [];
  for (const src of SOURCES) {
    obs.push(outcome(() => {
      const m = rt.run(src);
      return m instanceof L.values.Extension ? rt.execute(m, ctx) : m;
    }));
  }
  const bad = peeker("t.x", "x", "{of: Ref<Session>}");
  obs.push(outcome(() => (rt.register(bad), "registered")));
  const good = peeker("t.y", "y", "{of: Ref<git:Session>}");
  good.implements("git:Session", "t:Peekable", { peek: "peek" });
  obs.push(outcome(() => (rt.register(good), "registered")));
  obs.push(outcome(() => rt.execute(rt.run('do Extension { d <- interfaces.resolve("t:Peekable", ' +
    'ref("git:Session", "a")); <- d.peek({}) }'), ctx)));
  const colon = new Provider("t.z", { namespace: "z" });
  colon.resource_type("a:B");
  obs.push(outcome(() => (rt.register(colon), "registered")));
  // unregistering ssh: Session is git's alone again (unique short names are canonical)
  obs.push(outcome(() => (which === "two" ? (rt.unregister("t.ssh"), "unregistered") : "unregistered")));
  obs.push(outcome(() => rt.execute(rt.run('git.use({of: ref("Session", "C")})'), ctx)));
  obs.push(outcome(() => rt.run('resource.info("git:Session")')));
  out[which] = { obs, log, seen };
}
process.stdout.write(JSON.stringify(out));
