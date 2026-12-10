#!/usr/bin/env node
/* The scenarios of tests/test_js_extension.py, in JavaScript: the same programs (canonical ASTs, read from stdin with
 * the providers' encoded types) and the same providers, giving the same observations. Prints {scenario: [...]}.
 * Run by tests/test_js_extension.py, which compares the output with Python's. */
"use strict";
const fs = require("fs");
const path = require("path");
const L = require(path.join(__dirname, "..", "js", "lisse.js"));
const { Fault, Tagged, Extension, NOPAY } = L.values;
const { Provider, Cell, Reader, Writer, END, Bytes, RetainedLog, Runtime } = L;
const { RefValue } = L.host;
const { Handle } = L.extension;

const DATA = JSON.parse(fs.readFileSync(0, "utf8"));
const AST = DATA.sources;
const ty = src => {
  if (!(src in DATA.types)) throw new Error("no encoded type for " + src);
  return DATA.types[src];
};
const sleep = ms => new Promise(r => setTimeout(r, ms));
const enc = s => new TextEncoder().encode(s);

// ------------------------------------------------------------------------------------------------- observations

function show(v) {
  if (v === null || typeof v === "boolean" || typeof v === "number" || typeof v === "string") return v;
  if (Array.isArray(v)) return v.map(show);
  if (v instanceof Map) {
    const o = {};
    for (const [k, x] of v) o[k] = show(x);
    return o;
  }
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
  try {
    return { value: show(f()) };
  } catch (e) {
    if (e instanceof Fault) return { fault: e.code };
    if (e instanceof TypeError) return { error: "TypeError" };
    throw e;
  }
}

async function aoutcome(f) {
  try {
    return { value: show(await f()) };
  } catch (e) {
    if (e instanceof Fault) return { fault: e.code };
    throw e;
  }
}

function tracked(p) {          // a promise with .done once settled (asyncio's task.done())
  const t = p.then(v => { t.done = true; return v; }, e => { t.done = true; throw e; });
  t.done = false;
  return t;
}

// ----------------------------------------------------------------------------------------------- the providers

function normpath(p) {          // posixpath.normpath("/" + p.lstrip("/"))
  const out = [];
  for (const seg of p.replace(/^\/+/, "").split("/")) {
    if (seg === "" || seg === ".") continue;
    if (seg === "..") out.pop();
    else out.push(seg);
  }
  return "/" + out.join("/");
}

class ListReader extends Reader {
  constructor(items, log = null) {
    super();
    this.items = items[Symbol.iterator]();
    this.i = 0;
    this.log = log;
    this.closed = false;
  }

  read() {
    if (this.log !== null) this.log.push(this.i);
    this.i += 1;
    const n = this.items.next();
    return n.done ? END : n.value;
  }

  close() { this.closed = true; }
}

function files_provider(tree, log) {
  const p = new Provider("org.example.files", { namespace: "files" });
  p.resource_type("File", { canonicalize: normpath });
  p.effect("read", { input: ty("{of: Ref<File>}"), output: ty("Str"),
    authorization: { action: "content.read", target: "of" } }, (ctx, a) => {
    const of = a.get("of");
    log.push(["files.read", of.ref]);
    if (!(of.ref in tree)) throw new Fault("not_found", `no file ${of.ref}`);
    return tree[of.ref];
  });
  p.effect("write", { input: ty("{of: Ref<File>, text: Str}"), output: ty("Null"),
    authorization: { action: "content.write", target: "of" } }, (ctx, a) => {
    log.push(["files.write", a.get("of").ref]);
    tree[a.get("of").ref] = a.get("text");
    return null;
  });
  p.effect("search", { input: ty("{query: Str}"), output: ty("List<{ref: Any, title: Str}>"),
    authorization: { action: "search" }, domain: true }, (ctx, a) => {
    const out = [];
    for (const path of Object.keys(tree).sort(L.values.cp_compare)) {
      if (!ctx.allows("content.read", new RefValue("File", path))) continue;
      log.push(["files.search.open", path]);
      if (tree[path].includes(a.get("query"))) out.push({ ref: { type: "File", ref: path }, title: path });
    }
    return out;
  });
  p.effect("open", { input: ty("{of: Ref<File>}"), output: ty("Any"),
    authorization: { action: "content.read", target: "of" } }, (ctx, a) => {
    const of = a.get("of");
    log.push(["files.open", of.ref]);
    return new ListReader(Array.from(tree[of.ref]).map(c => new Bytes(enc(c))));
  });
  p.implements("File", "std.content:Readable", { get: "read" });
  p.implements("File", "std.search:Searchable", { search: "search" });
  return p;
}

function mail_provider(account, mails, log) {
  const p = new Provider(`org.example.mail.${account}`, { namespace: `mail_${account}` });
  p.effect("search", { input: ty("{query: Str}"), output: ty("List<{ref: Any, title: Str}>"),
    authorization: { action: "search" }, domain: true }, (ctx, a) => {
    log.push([`mail.${account}.search`, a.get("query")]);
    const out = [];
    mails.forEach((m, i) => { if (m.includes(a.get("query"))) out.push({ ref: { type: "Mail", ref: `${account}/${i}` }, title: m }); });
    return out;
  });
  p.implements("Mailbox", "std.search:Searchable", { search: "search" });
  return p;
}

class W {
  constructor(poll = null) {
    this.log = [];
    this.approvals = [];
    this.answer = true;
    this.tree = { "/public/a.md": "research notes", "/public/b.md": "shopping", "/private/c.md": "research secret" };
    this.rt = new Runtime(null, { poll });
    this.rt.register(files_provider(this.tree, this.log));
    this.rt.register(mail_provider("work", ["research plan", "lunch"], this.log));
    this.rt.register(mail_provider("personal", ["research diary"], this.log));
    this.ctx = this.rt.create_context("agent", this.ev("policy"), req => this.approve(req));
  }

  approve(request) {
    this.approvals.push(request);
    return this.answer;
  }

  ev(key) { return this.rt.evaluate(AST[key]); }

  out(key, ctx = null) { return outcome(() => this.rt.execute(this.ev(key), ctx || this.ctx)); }

  aout(key, ctx = null) { return aoutcome(() => this.rt.execute_async(this.ev(key), ctx || this.ctx)); }

  logs() { return this.log.map(e => Array.from(e)); }
}

function simple(ns, name, fn, { output = "Any", input = "{}", ...kw } = {}) {
  const p = new Provider(`org.example.${ns}`, { namespace: ns });
  p.effect(name, { input: ty(input), output: ty(output), ...kw }, fn);
  return p;
}

function* naturals() {
  for (let i = 0; ; i++) yield i;
}

// --------------------------------------------------------------------------------------------------- scenarios

const S = {};

S.perm_deny = async () => {
  const w = new W();
  return [w.out("read_private"), w.out("read_alias"), w.logs(), w.out("map_upper")];
};

S.perm_ask_sudo = async () => {
  const w = new W();
  const r = [w.out("write_x"), w.out("sudo_three"), w.approvals.length];
  const a = w.approvals[0];
  return r.concat([a.get("principal"), a.get("operation"), a.get("effects").get("known").length,
    a.get("effects").get("dynamic"), ["/public/x", "/public/y", "/public/z"].map(k => w.tree[k])]);
};

S.perm_more = async () => {
  const w = new W();
  const r = [w.out("sudo_dynamic"), w.tree["/public/out"], w.out("sudo_private"), w.approvals.length];
  w.answer = false;
  r.push(w.out("sudo_pure"));
  w.answer = "yes";
  r.push(w.out("sudo_pure"));
  r.push(w.out("sudo_pure", w.rt.create_context("agent", w.ev("policy"))));
  return r;
};

S.perm_scopes_and_restrict = async () => {
  const w = new W();
  const r = ["scope1", "scope2", "scope3"].map(k => w.out(k));
  r.push("/public/x" in w.tree);
  return r.concat(["restrict1", "restrict2", "restrict3", "restrict4", "restrict5"].map(k => w.out(k)));
};

S.perm_fail_closed = async () => {
  const w = new W();
  const r = ["bad1", "bad2", "bad3", "bad4", "bad5"].map(k => w.out("read_public", w.rt.create_context("agent", w.ev(k))));
  r.push(w.out("read_public", w.rt.create_context("agent", req => { throw new RangeError("division by zero"); })));
  r.push(w.out("read_public", w.rt.create_context("agent", req => "allow")));
  return r.concat([w.logs()]);
};

S.perm_revocation_and_table = async () => {
  const w = new W();
  const r = [w.out("read_public")];
  w.ctx.set_policy(w.ev("deny_all"));
  r.push(w.out("read_public"));
  for (const a of ["allow", "ask", "deny"]) for (const b of ["allow", "ask", "deny"]) r.push(w.ev(`x_${a}_${b}`).tag);
  return r;
};

S.forgery = async () => {
  const w = new W();
  const { dumps } = L.values;
  let m = w.ev("sudo_write_x");
  let e = w.rt.encode(m);
  let back = w.rt.decode(e);
  w.answer = false;
  const r = [dumps(e), outcome(() => w.rt.execute(back, w.ctx)), "/public/x" in w.tree];
  m = w.ev("restrict2");
  e = w.rt.encode(m);
  back = w.rt.decode(e);
  r.push(dumps(e), dumps(w.rt.encode(back)) === dumps(e), outcome(() => w.rt.execute(back, w.ctx)));
  for (const bad of [["restrict", 1, { $extension: ["pure", 1] }], ["sudo", 1], ["sudo"]])
    r.push(outcome(() => w.rt.decode({ lisse: 1, value: { $extension: bad } })));
  r.push(outcome(() => w.rt.decode({ lisse: 1, value: { $context: { principal: "root" } } })));
  r.push(w.out("forged_record"), w.out("secret_ref"));
  const other = new Runtime();
  r.push(w.out("pure1", other.create_context("root", other.evaluate(AST.allow_all))));
  return r;
};

S.search = async () => {
  const w = new W();
  let r = [w.out("search"), w.logs(), w.approvals.length];
  w.log.length = 0;
  r.push(w.out("sudo_search"), w.logs());
  w.log.length = 0;
  r.push(w.out("mail_personal"), w.out("sudo_mail_personal"), w.logs());
  const notes = simple("notes", "search", (ctx, a) => [{ ref: { type: "Note", ref: "1" }, title: "research idea" }],
    { output: "List<{ref: Any, title: Str}>", input: "{query: Str}", domain: true });
  notes.implements("Note", "std.search:Searchable", { search: "search" });
  w.rt.register(notes);
  r.push(w.out("search"));
  const broken = simple("broken", "search", (ctx, a) => { throw new Error("disk on fire"); },
    { output: "List<Any>", input: "{query: Str}", domain: true });
  broken.implements("X", "std.search:Searchable", { search: "search" });
  w.rt.register(broken);
  r.push(w.out("search"));
  return r;
};

S.interfaces = async () => {
  const w = new W();
  const r = ["resolve_public", "resolve_private", "resolve_none"].map(k => w.out(k));
  const other = simple("reader2", "get", (ctx, a) => "from reader2", { output: "Str", input: "{of: Ref<File>}",
    authorization: { action: "content.read", target: "of" } });
  other.implements("File", "std.content:Readable", { get: "get" });
  w.rt.register(other);
  r.push(w.out("resolve_public"));
  w.rt.prefer("std.content:Readable", "File", "org.example.reader2");
  r.push(w.out("resolve_public"));
  return r.concat(["iface_id", "uri1", "uri2", "uri3", "uri4", "uri5", "uri6"].map(k => show(w.ev(k))));
};

S.streams = async () => {
  const w = new W();
  const r = [w.out("open_collect")];
  const log = [];
  w.rt.register(simple("nums", "count", ctx => new ListReader(naturals(), log)));
  r.push(w.out("incremental"), log.length, w.out("concat"), w.out("state_ops"));
  const sink = [];
  const src_end = new ListReader([enc("ab"), enc("cd")]);
  class Sink extends Writer {
    write(item) { sink.push(item); }

    close() { sink.push("closed"); }
  }
  const p = simple("pipe", "source", ctx => src_end);
  p.effect("target", { output: ty("Any") }, ctx => new Sink());
  w.rt.register(p);
  r.push(w.out("copy"), show(sink));
  const rd = w.rt.execute(w.ev("pipe_source"), w.ctx);
  r.push(src_end.closed, outcome(() => w.rt.execute(w.rt.call(rd.get("read")), w.ctx)));
  w.rt.register(simple("admin", "revoke", c => { w.ctx.set_policy(w.ev("revoke_reads")); return null; }, { output: "Null" }));
  r.push(w.out("revoke_stream"));
  w.ctx.set_policy(w.ev("policy"));
  w.rt.register(simple("secret", "open", ctx => new ListReader([1, 2, 3]), { authorization: { action: "secret.read" } }));
  w.ctx.set_policy(w.ev("secret_ask"));
  r.push(w.out("elevated_handle1"), w.out("elevated_handle2"));
  return r;
};

function retained_world(w, retained) {
  const p = new Provider("org.example.logs", { namespace: "logs" });
  p.effect("tail", { input: ty("{offset: Int, follow: Bool}"), output: ty("Any"), authorization: { action: "log.read" } },
    (ctx, a) => retained.reader(a.get("offset"), a.get("follow"), 4));
  w.rt.register(p);
}

S.retained = async () => {
  const w = new W();
  const log = new RetainedLog(8);
  retained_world(w, log);
  log.append(enc("abcdef"));
  const r = [w.out("tail2")];
  log.append(enc("ghijkl"));
  r.push(w.out("tail0"));
  const w2 = new W();
  const log2 = new RetainedLog(8);
  retained_world(w2, log2);
  log2.append(enc("ab"));
  const task = tracked(w2.aout("tail_follow"));
  await sleep(20);
  const waiting = !task.done;
  log2.append(enc("cd"));
  r.push(waiting, await task);
  return r;
};

S.async_ops = async () => {
  const w = new W();
  const r = [];
  for (const k of ["spawn_await", "all12", "race", "timeout", "spawn_fail", "spawn_cancel", "expired_task"])
    r.push(await w.aout(k));
  r.push("/public/late" in w.tree);
  r.push(await w.aout("orphan_task"));
  await sleep(100);
  r.push("/public/late" in w.tree, w.out("spawn_sync"));
  return r;
};

function watch_world(w, cell) {
  const p = new Provider("org.example.sessions", { namespace: "sessions" });
  p.resource_type("Session");
  p.effect("state", { input: ty("{of: Ref<Session>}"), output: ty("Any"),
    authorization: { action: "session.observe", target: "of" } }, (ctx, a) => cell);
  w.rt.register(p);
}

S.watches = async () => {
  const w = new W();
  const cell = new Cell("idle");
  watch_world(w, cell);
  const r = [w.out("snap_map"), w.out("snap_zip"), w.out("next0")];
  cell.publish("running");
  r.push(await w.aout("next0"));
  const changes = async (key, then) => {
    const task = tracked(w.aout(key));
    await sleep(20);
    const waiting = !task.done;
    then();
    return [waiting, await task];
  };
  r.push(...await changes("next_after", () => { cell.publish("a"); cell.publish("b"); }));
  r.push(...await changes("next_zip", () => cell.publish("c")));
  r.push(...await changes("next_after", () => { w.ctx.set_policy(w.ev("deny_all")); cell.publish("secret"); }));
  return r;
};

S.review1 = async () => {
  const w = new W();
  const e = { lisse: 1, value: { $extension: ["sudo", { $extension: ["invoke", "watch.first_change", {
    a: { $extension: ["pure", 1] }, b: { $extension: ["pure", 2] } }] }] } };
  const m = w.rt.decode(e);
  const r = [w.rt.inspect(m).get("dynamic"), await aoutcome(() => w.rt.execute_async(m, w.ctx)),
    w.approvals[0].get("effects").get("dynamic")];
  // 3: revocation stops a waiting read
  const tl = new RetainedLog();
  w.rt.register(simple("tail", "open", ctx => tl.reader(0, true), { authorization: { action: "log.read" } }));
  {
    const task = w.aout("tail_read");
    await sleep(20);
    w.ctx.set_policy(w.ev("deny_all"));
    tl.append(enc("secret"));
    r.push(await task);
  }
  w.ctx.set_policy(w.ev("policy"));
  // 4: copy from a following reader
  const pl = new RetainedLog();
  pl.append(enc("ab"));
  const got = [];
  class Sink extends Writer {
    write(item) { got.push(item); }
  }
  const p = simple("pipe2", "source", ctx => pl.reader(0, true));
  p.effect("sink", { output: ty("Any") }, ctx => new Sink());
  w.rt.register(p);
  let polls = 0;
  const cap = () => {
    polls += 1;
    if (polls > 5000) throw new Fault("cancelled", "spun");
  };
  w.rt.poll = w.rt.machine.poll = cap;
  r.push(w.out("copy2"));
  w.rt.poll = w.rt.machine.poll = null;
  got.length = 0;
  {
    const task = w.aout("copy2");
    await sleep(20);
    pl.append(enc("cd"));
    await sleep(20);
    pl.close();
    r.push(await task, show(got));
  }
  // 5: live handles end with their execution
  const cell = new Cell("secret");
  w.rt.register(simple("w", "get", ctx => cell));
  const wh = w.rt.execute(w.ev("w_get"), w.ctx);
  const guest = w.rt.create_context("guest", w.ev("allow_all"));
  r.push(outcome(() => w.rt.execute(w.rt.call(w.ev("snapshot_fn"), [wh]), guest)));
  // 7, 8
  r.push(w.out("restrict_handle"), w.out("writer_confusion"));
  const dec = w.rt.decode({ lisse: 1, value: { $extension: ["attempt", { $extension: [
    "invoke", "async.fail", { error: { code: "internal", message: "x" } }] }] } });
  r.push(outcome(() => w.rt.execute(dec, w.ctx)));
  class Broken extends Reader {
    read() { throw new Error("disk"); }
  }
  w.rt.register(simple("broken2", "open", ctx => new Broken()));
  r.push(w.out("broken_read"));
  // 10: all fails fast
  const t = Date.now();
  r.push(await w.aout("all_fails_fast"), Date.now() - t < 1500);
  return r;
};

S.review1_polls = async () => {
  let polls = 0;
  const w = new W(() => { polls += 1; });
  const ctx = w.rt.create_context("agent", req => "ask");
  polls = 0;
  const r = w.out("slow_restrict", ctx);
  return [r, polls < 50];
};

S.review2 = async () => {
  const w = new W();
  const events = [];
  const fail = [false];
  class Src extends Reader {
    constructor() {
      super();
      this.items = [enc("a"), enc("b")];
    }

    read() { return this.items.length ? this.items.shift() : END; }

    close() {
      events.push("src.close");
      if (fail[0]) throw new Error("close failed");
    }
  }
  class Sink extends Writer {
    write(item) { events.push(item); }

    close() { events.push("sink.close"); }
  }
  const p = simple("sw", "source", ctx => new Src());
  p.effect("sink", { output: ty("Any") }, ctx => new Sink());
  w.rt.register(p);
  const r = [w.out("deep_write").value.$tag];
  events.length = 0;
  r.push(w.out("bytes_writes"), show(events));
  w.rt.register(simple("mailer", "send", (ctx, a) => null, { output: "Null", input: "{to: Any}" }));
  const m = w.ev("linear_effects");
  const t = Date.now();
  const eff = w.rt.inspect(m);
  r.push(Date.now() - t < 1000, eff.get("known").length, eff.get("dynamic"));
  r.push(await w.aout("cancelled_all"), w.logs());
  fail[0] = true;
  events.length = 0;
  r.push(w.out("copy_fail_close"), show(events));
  return r;
};

S.sdk_extras = async () => {
  const w = new W();
  w.rt.register(simple("slow", "get", async ctx => { await sleep(10); return "slow"; }, { output: "Str" }));
  const u = new Provider("org.example.util", { namespace: "util" });
  u.pure("count", { input: ty("{text: Str}"), output: ty("Int") }, a => Array.from(a.get("text")).length);
  w.rt.register(u);
  return [w.out("async_handler"), await w.aout("async_handler"), outcome(() => w.ev("pure_count")),
    outcome(() => w.ev("pure_bad")), show(w.ev("bytes_ops")), await w.aout("state_ops")];
};

(async () => {
  const out = {};
  for (const [name, f] of Object.entries(S)) {
    try {
      out[name] = await f();
    } catch (e) {
      out[name] = { crashed: String(e && e.stack || e) };
    }
  }
  process.stdout.write(JSON.stringify(out));
})();
