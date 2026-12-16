#!/usr/bin/env node
/* The scenarios of tests/test_lisse_providers.py, in JavaScript: extensions written in Lisse offering interfaces
 * (composites as interface implementations, declarations, restrictions and grants, discovery, implements_any,
 * LisseProvider). Prints {scenario: true | "what went wrong"}; run by tests/test_lisse_providers.py. */
"use strict";
const path = require("path");
const L = require(path.join(__dirname, "..", "js", "lisse.js"));
const { Fault } = L.values;
const { Provider, LisseProvider, Runtime } = L;

const TEXTS = { "1": "pizza recipe", "2": "train times" };
const SEARCH = 'x => Extension.map(a.get({of: x.of}), t => if contains(t, x.query) then [x.of] else [])';

function docs_provider(writes = null) {
  const a = new Provider("t.a", { namespace: "a" });
  a.resource_type("Doc");
  a.resource_type("Folder", { interfaces: ["std.fs:Listable"] });
  a.effect("get", { input: "{of: Ref<Doc>}", output: "Str", authorization: { action: "doc.read", target: "of" },
    readonly: true }, (ctx, args) => TEXTS[args.get("of").ref]);
  a.effect("put", { input: "{of: Ref<Doc>, text: Str}", output: "Null",
    authorization: { action: "doc.write", target: "of" } }, (ctx, args) => {
    if (writes) writes.push([args.get("of").ref, args.get("text")]);
    return null;
  });
  a.implements("Doc", "std.content:Readable", { get: "get" });
  return a;
}

function notes_provider() {
  const n = new Provider("t.n", { namespace: "n" });
  n.resource_type("Note");
  n.effect("probe", { input: "{of: Ref<Note>, query?: Str}", output: "Any",
    authorization: { action: "note.probe", target: "of" }, readonly: true }, (ctx, args) => args);
  n.implements("Note", "t.probe:Probe", { probe: "probe" });
  return n;
}

function search_provider(decl = {}) {
  const s = new Provider("t.s", { namespace: "s" });
  const d = Object.assign({}, decl);
  const src = d.source || SEARCH;
  delete d.source;
  s.composite("search", src, d);
  s.composite("probe", "x => extension.pure(x)");
  s.composite("touch", 'x => a.put({of: x.of, text: "touched"})');
  s.implements("Doc", "std.search:Searchable", { search: "search" });
  s.implements("Doc", "t.probe:Probe", { probe: "probe" });
  s.implements("Doc", "t.touch:Touch", { touch: "touch" });
  return s;
}

function lister() {
  const c = new Provider("t.count", { namespace: "cnt" });
  c.composite("count", "x => extension.pure(x.of.type)");
  c.implements_any("std.fs:Listable", "t.count:Counted", { count: "count" });
  return c;
}

function runtime(providers, opts = {}) {
  const rt = new Runtime(null, opts);
  for (const p of providers) rt.register(p);
  return rt;
}

const resolve = (iface, typ, id) => `interfaces.resolve("${iface}", resource.ref("${typ}", "${id}"))`;

function plain(v) {
  if (v instanceof L.host.RefValue) return [v.type, v.ref];
  if (v instanceof Map) {
    const o = {};
    for (const k of Array.from(v.keys()).sort()) o[k] = plain(v.get(k));
    return o;
  }
  if (Array.isArray(v)) return v.map(plain);
  if (v instanceof L.values.Tagged) return "#" + v.tag;
  return v;
}

function run(rt, src, ctx) {
  return plain(rt.execute(rt.run(src), ctx || rt.create_context("u", "auth.allow_all")));
}

function code(f) {
  try {
    f();
  } catch (e) {
    if (e instanceof Fault) return e.code;
    if (e instanceof Error) return "error:" + e.constructor.name;
    throw e;
  }
  return null;
}

const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const out = {};
function scenario(name, f) {
  try {
    const r = f();
    out[name] = r === true ? true : "returned " + JSON.stringify(r);
  } catch (e) {
    out[name] = "threw " + String(e && e.stack || e).slice(0, 400);
  }
}

function base(audit = null) {
  const writes = [];
  const rt = runtime([docs_provider(writes), notes_provider(), search_provider()],
    audit ? { audit: x => audit.push(x) } : {});
  return { rt, writes };
}

scenario("method receives of and args", () => {
  const { rt } = base();
  return eq(run(rt, `do Extension { d <- ${resolve("t.probe:Probe", "Doc", "1")}; <- d.probe({query: "q"}) }`),
    { of: ["Doc", "1"], query: "q" });
});

scenario("the finding: search through resolve", () => {
  const { rt } = base();
  return eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: "pizza"}) }`),
    [["Doc", "1"]]) &&
    eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "2")}; <- d.search({query: "pizza"}) }`), []);
});

scenario("no-argument method gets {of}", () => {
  const { rt } = base();
  return eq(run(rt, `do Extension { d <- ${resolve("t.probe:Probe", "Doc", "1")}; <- d.probe() }`), { of: ["Doc", "1"] });
});

scenario("native and composite get the same record", () => {
  const { rt } = base();
  const prog = 'r => do Extension { d <- interfaces.resolve("t.probe:Probe", r); <- d.probe({query: "q"}) }';
  return eq(run(rt, `let f = ${prog}; do Extension { x <- f(resource.ref("Doc", "1")); ` +
    'y <- f(resource.ref("Note", "1")); <- extension.pure([x, y]) }'),
    [{ of: ["Doc", "1"], query: "q" }, { of: ["Note", "1"], query: "q" }]);
});

scenario("rebinding of is refused", () => {
  const { rt } = base();
  return ["Doc", "Note"].every(t => code(() => run(rt, `do Extension { d <- ${resolve("t.probe:Probe", t, "1")}; ` +
    '<- d.probe({of: resource.ref("Doc", "2")}) }')) === "rebind");
});

scenario("two arguments: arity", () => {
  const { rt } = base();
  return code(() => run(rt, `do Extension { d <- ${resolve("t.probe:Probe", "Doc", "1")}; <- d.probe({}, {}) }`)) === "arity";
});

scenario("a bound method takes a record", () => {
  const { rt } = base();
  return code(() => run(rt, `do Extension { d <- ${resolve("t.probe:Probe", "Doc", "1")}; <- d.probe(3) }`)) === "type";
});

scenario("direct calls keep their argument", () => {
  const { rt } = base();
  return run(rt, "s.probe(3)") === 3 && eq(run(rt, 's.probe({query: "q"})'), { query: "q" }) &&
    eq(run(rt, "s.probe()"), {});
});

scenario("@ binds any field of an undeclared composite", () => {
  const { rt } = base();
  return eq(run(rt, 'let p = s.probe @ {of: resource.ref("Doc", "1")}; (p @ {query: "q"})()'),
    { of: ["Doc", "1"], query: "q" });
});

scenario("interface contracts wrap composites", () => {
  const { rt } = base();
  const iface = 'interfaces.interface("std.search:Searchable", T => {search: Fn<{query: Str}, Extension<List<Any>>>})';
  return eq(run(rt, `do Extension { d <- interfaces.resolve(${iface}, resource.ref("Doc", "1")); <- d.search({query: "pizza"}) }`),
    [["Doc", "1"]]) &&
    code(() => run(rt, `do Extension { d <- interfaces.resolve(${iface}, resource.ref("Doc", "1")); <- d.search({query: 3}) }`)) === "contract";
});

scenario("nested invoke gives the record", () => {
  const { rt } = base();
  const c = new Provider("t.c", { namespace: "c" });
  c.effect("via", { input: "{of: Ref<Doc>}", output: "Any", authorization: { action: "c.run" } },
    (ctx, args) => [ctx.invoke("s.probe", { of: args.get("of") }), ctx.invoke("s.probe", { of: args.get("of"), query: "q" })]);
  rt.register(c);
  return eq(run(rt, 'c.via({of: resource.ref("Doc", "1")})'), [{ of: ["Doc", "1"] }, { of: ["Doc", "1"], query: "q" }]);
});

scenario("declared input checked and typed", () => {
  const rt = runtime([docs_provider(), search_provider({ input: "{of: Ref<Doc>, query: Str}" })]);
  return code(() => run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: 3}) }`)) === "contract" &&
    eq(plain(rt.run("map(sig(s.search).params, p => [p.name, p.required])")), [["of", true], ["query", true]]) &&
    code(() => rt.run("s.search @ {colour: 1}")) === "arg";
});

scenario("declared output checked", () => {
  const rt = runtime([docs_provider(), search_provider({ source: "x => extension.pure(42)", output: "List<Ref<Doc>>" })]);
  return code(() => run(rt, 's.search({of: resource.ref("Doc", "1"), query: "q"})')) === "contract";
});

scenario("input not a record type refuses registration", () =>
  code(() => runtime([docs_provider(), search_provider({ input: "Int" })])) === "error:Error");

scenario("composite and effect of one name refused", () => {
  const s = search_provider();
  return code(() => s.composite("search", "x => x")) === "error:Error";
});

scenario("legacy map of sources", () => {
  const s = new Provider("t.old", { namespace: "old" });
  s.composites.set("twice", "x => extension.pure(x * 2)");
  return run(runtime([s]), "old.twice(21)") === 42;
});

scenario("provenance names the composite; not decided as a whole", () => {
  const audit = [];
  const { rt } = base(audit);
  run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: "x"}) }`);
  const gets = audit.filter(a => a.get("operation") === "a.get");
  return gets.length === 1 && eq(gets[0].get("provenance").map(f => f.get("operation")), ["s.search"]) &&
    !audit.some(a => a.get("operation") === "s.search");
});

scenario("a policy refuses what a composite does", () => {
  const { rt } = base();
  const ctx = rt.create_context("v", 'r => if r.operation == "a.get" && any(r.provenance, f => f.operation == "s.search") ' +
    "then auth.deny else auth.allow");
  return run(rt, 'a.get({of: resource.ref("Doc", "1")})', ctx) === "pizza recipe" &&
    code(() => run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: "x"}) }`, ctx)) === "denied";
});

scenario("ux read: ungranted composite, invocations restricted", () => {
  const { rt, writes } = base();
  return eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- ux.read(d.search({query: "pizza"})) }`),
    [["Doc", "1"]]) &&
    code(() => run(rt, `do Extension { d <- ${resolve("t.touch:Touch", "Doc", "1")}; <- ux.read(d.touch()) }`)) === "denied" &&
    writes.length === 0;
});

scenario("ux read: granted composite only if readonly", () => {
  const { rt } = base();
  rt.grant("t.s", "touch", "auth.allow_all");
  rt.grant("t.s", "search", "auth.allow_all");
  const ok1 = code(() => run(rt, `do Extension { d <- ${resolve("t.touch:Touch", "Doc", "1")}; <- ux.read(d.touch()) }`)) === "denied";
  const ok2 = code(() => run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- ux.read(d.search({query: "pizza"})) }`)) === "denied";
  const rt2 = runtime([docs_provider(), search_provider({ readonly: true })]);
  rt2.grant("t.s", "search", "auth.allow_all");
  return ok1 && ok2 && eq(run(rt2, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- ux.read(d.search({query: "pizza"})) }`),
    [["Doc", "1"]]);
});

scenario("restriction sees action", () => {
  const seen = [];
  const rt = runtime([docs_provider(), search_provider({ readonly: true, action: "search.query" })], { audit: x => seen.push(x) });
  rt.grant("t.s", "search", "auth.allow_all");
  run(rt, 'extension.restrict(r => if r.action == "search.query" || r.action == "doc.read" then auth.allow else auth.deny, ' +
    's.search({of: resource.ref("Doc", "1"), query: "x"}))');
  const mine = seen.filter(a => a.get("operation") === "s.search").map(a => [a.get("action"), a.get("decision")]);
  return eq(mine, [["search.query", "allow"]]);
});

scenario("effects sealed, availability unknown", () => {
  const { rt } = base();
  return eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- extension.pure(effects(d.search({query: "q"}))) }`),
    { dynamic: true, known: [{ args: {}, cmd: "std.frame" }] }) &&
    run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- ux.availability(ux.action({title: "S", effect: d.search})) }`) === "#unknown";
});

scenario("discovery", () => {
  const { rt } = base();
  const n1 = run(rt, 'Extension.map(interfaces.discover("std.search:Searchable", {query: "q"}), ds => len(ds))');
  rt.grant("t.s", "search", "auth.allow_all");
  const n2 = run(rt, 'Extension.map(ux.read(interfaces.discover("std.search:Searchable", {query: "q"})), ds => len(ds))');
  const rt2 = runtime([docs_provider(), search_provider({ input: "{of: Ref<Doc>, query: Str}" })]);
  const n = args => run(rt2, `Extension.map(interfaces.discover("std.search:Searchable", ${args}), ds => len(ds))`);
  return n1 === 1 && n2 === 0 && n('{of: resource.ref("Doc", "1"), query: "q"}') === 1 && n('{query: "q"}') === 0;
});

scenario("unregister", () => {
  const rt = runtime([docs_provider(), search_provider()]);
  rt.unregister("t.s");
  return code(() => run(rt, resolve("std.search:Searchable", "Doc", "1"))) === "no_implementation";
});

scenario("qualified type names", () => {
  const b = new Provider("t.b", { namespace: "b" });
  b.resource_type("Doc");
  const rt = runtime([docs_provider(), b]);
  const refused = code(() => rt.register(search_provider())) !== null && !rt.providers.has("t.s");
  const s = new Provider("t.s", { namespace: "s" });
  s.composite("search", SEARCH);
  s.implements("a:Doc", "std.search:Searchable", { search: "search" });
  rt.register(s);
  return refused &&
    eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "a:Doc", "1")}; <- d.search({query: "pizza"}) }`), [["a:Doc", "1"]]) &&
    code(() => run(rt, resolve("std.search:Searchable", "b:Doc", "1"))) === "no_implementation";
});

scenario("ambiguous until preferred", () => {
  const s2 = new Provider("t.s2", { namespace: "s2" });
  s2.composite("search", "x => extension.pure([])");
  s2.implements("Doc", "std.search:Searchable", { search: "search" });
  const rt = runtime([docs_provider(), search_provider(), s2]);
  const prog = `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: "p"}) }`;
  const amb = code(() => run(rt, prog)) === "ambiguous";
  rt.prefer("std.search:Searchable", "Doc", "t.s2");
  return amb && eq(run(rt, prog), []);
});

const counted = (rt, typ) => run(rt, `do Extension { d <- ${resolve("t.count:Counted", typ, "x")}; <- d.count() }`);

scenario("implements_any: matching types only", () => {
  const rt = runtime([docs_provider(), lister()]);
  return counted(rt, "Folder") === "Folder" && code(() => counted(rt, "Doc")) === "no_implementation";
});

scenario("implements_any: later types, explicit precedence", () => {
  const rt = runtime([lister()]);
  rt.register(docs_provider());
  const later = counted(rt, "Folder") === "Folder";
  const e = new Provider("t.e", { namespace: "e" });
  e.composite("count", 'x => extension.pure("explicit")');
  e.implements("Folder", "t.count:Counted", { count: "count" });
  rt.register(e);
  return later && counted(rt, "Folder") === "explicit";
});

scenario("implements_any: two are ambiguous; no chaining; domain", () => {
  const c2 = new Provider("t.count2", { namespace: "count2" });
  c2.composite("count", 'x => extension.pure("two")');
  c2.implements_any("std.fs:Listable", "t.count:Counted", { count: "count" });
  const ch = new Provider("t.chain", { namespace: "chain" });
  ch.composite("f", "x => extension.pure(1)");
  ch.implements_any("t.count:Counted", "t.chain:Chained", { f: "f" });
  const rt = runtime([docs_provider(), lister(), c2, ch]);
  const amb = code(() => counted(rt, "Folder")) === "ambiguous";
  rt.prefer("t.count:Counted", "Folder", "t.count2");
  const dom = plain(rt.run('match resource.info("Folder") { #some(i) => i.interfaces, _ => [] }'));
  return amb && counted(rt, "Folder") === "two" && dom.includes("t.count:Counted") &&
    code(() => run(rt, resolve("t.chain:Chained", "Folder", "x"))) === "no_implementation";
});

scenario("implements_any: undeclared operation refused", () => {
  const c = new Provider("t.c", { namespace: "c" });
  c.implements_any("std.nothing:None", "t.x:X", { f: "nope" });
  return code(() => runtime([c])) === "error:Error";
});

const MODULE = `
let search = x => Extension.map(a.get({of: x.of}), t => if contains(t, x.query) then [x.of] else []);
let shout = x => Extension.map(a.get({of: x.of}), t => upper(t));
`;

scenario("LisseProvider from source", () => {
  const p = new LisseProvider("t.ls", { namespace: "ls", source: MODULE, exports: ["shout"], readonly: ["search"],
    implements: [["Doc", "std.search:Searchable", { search: "search" }]] });
  const rt = runtime([docs_provider(), p]);
  return eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: "pizza"}) }`), [["Doc", "1"]]) &&
    run(rt, 'ls.shout({of: resource.ref("Doc", "2")})') === "TRAIN TIMES" &&
    rt.ops.get("ls.search").readonly === true && rt.ops.get("ls.shout").readonly === false;
});

scenario("LisseProvider from a module", () => {
  const p = new LisseProvider("t.ls", { namespace: "ls", module: "searching",
    implements: [["Doc", "std.search:Searchable", { search: "search" }]] });
  const rt = runtime([docs_provider(), p], { modules: new L.DictLoader({ searching: MODULE }) });
  return eq(run(rt, `do Extension { d <- ${resolve("std.search:Searchable", "Doc", "1")}; <- d.search({query: "pizza"}) }`), [["Doc", "1"]]);
});

scenario("LisseProvider bad arguments", () =>
  code(() => new LisseProvider("t.ls", { namespace: "ls" })) === "error:TypeError" &&
  code(() => new LisseProvider("t.ls", { namespace: "ls", source: MODULE, module: "m" })) === "error:TypeError" &&
  code(() => new LisseProvider("t.ls", { namespace: "ls", source: MODULE, readonly: ["search"] })) === "error:Error");

scenario("LisseProvider grant", () => {
  const writes = [];
  const p = new LisseProvider("t.ls", { namespace: "ls",
    source: 'let w = x => extension.as_provider(a.put({of: x.of, text: "g"}));', exports: ["w"] });
  const rt = runtime([docs_provider(writes), p]);
  const ctx = rt.create_context("u", 'r => if r.action == "doc.write" then auth.deny else auth.allow');
  const before = code(() => run(rt, 'ls.w({of: resource.ref("Doc", "1")})', ctx)) === "denied";
  rt.grant("t.ls", "w", "auth.allow_all");
  run(rt, 'ls.w({of: resource.ref("Doc", "1")})', ctx);
  return before && eq(writes, [["1", "g"]]);
});

process.stdout.write(JSON.stringify(out));
