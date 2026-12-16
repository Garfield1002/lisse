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
  if (v instanceof RefValue) return { $ref: [v.type, show(v.ref)] };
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
    authorization: { action: "content.read", target: "of" }, readonly: true }, (ctx, a) => {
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
    authorization: { action: "search" }, domain: true, readonly: true }, (ctx, a) => {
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
  const ends = [];
  class Sink extends Writer {
    write(item) { sink.push(item); }

    close() { sink.push("closed"); }
  }
  const p = simple("pipe", "source", ctx => (ends.push(new ListReader([enc("ab"), enc("cd")])), ends[ends.length - 1]));
  p.effect("target", { output: ty("Any") }, ctx => new Sink());
  w.rt.register(p);
  r.push(w.out("copy"), show(sink));
  const rd = w.rt.execute(w.ev("pipe_source"), w.ctx);
  r.push(ends.length, ends[ends.length - 1].closed, outcome(() => w.rt.execute(w.rt.call(rd.get("read")), w.ctx)));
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

function stream_world(rt, blobs, logs, log) {
  const b = new Provider("org.example.blobs", { namespace: "blobs" });
  b.resource_type("Blob");
  const blob_auth = { action: "blob.read", target: "of" };
  b.effect("open", { input: ty("{of: Ref<Blob>}"), output: ty("Any"), authorization: blob_auth }, (ctx, a) => {
    log.push(["blobs.open", a.get("of").ref]);
    return new ListReader(blobs[a.get("of").ref]);
  });
  b.effect("open_at", { input: ty("{of: Ref<Blob>, offset: Int}"), output: ty("Any"), authorization: blob_auth }, (ctx, a) => {
    log.push(["blobs.open_at", a.get("of").ref, a.get("offset")]);
    return new ListReader(blobs[a.get("of").ref].slice(a.get("offset")));
  });
  b.implements("Blob", "std.stream:Replayable", { open: "open" });
  b.implements("Blob", "std.stream:Seekable", { open_at: "open_at" });

  const g = new Provider("org.example.builds", { namespace: "builds" });
  g.resource_type("Log");
  const log_auth = { action: "log.read", target: "of" };
  g.effect("bounds", { input: ty("{of: Ref<Log>}"), output: ty("{start: Int, end: Int}"), authorization: log_auth }, (ctx, a) => {
    log.push(["builds.bounds", a.get("of").ref]);
    return logs[a.get("of").ref].bounds();
  });
  g.effect("tail", { input: ty("{of: Ref<Log>, offset: Int, follow: Bool}"), output: ty("Any"), authorization: log_auth }, (ctx, a) => {
    log.push(["builds.tail", a.get("of").ref, a.get("offset")]);
    return logs[a.get("of").ref].reader(a.get("offset"), a.get("follow"), 4);
  });
  g.implements("Log", "std.stream:Retained", { bounds: "bounds", tail: "tail" });

  const k = new Provider("org.example.logseek", { namespace: "logseek" });
  k.effect("seek", { input: ty("{of: Ref<Log>, offset: Int}"), output: ty("Any"), authorization: log_auth }, (ctx, a) => {
    log.push(["logseek.seek", a.get("of").ref, a.get("offset")]);
    return logs[a.get("of").ref].reader(a.get("offset"), false, 4);
  });
  k.implements("Log", "std.stream:Seekable", { open_at: "seek" });
  for (const p of [b, g, k]) rt.register(p);
}

S.stream_interfaces = async () => {
  const w = new W();
  const build = new RetainedLog(8);
  stream_world(w.rt, { a: [1, 2, 3, 4], hidden: [9] }, { build }, w.log);
  build.append(enc("abcdef"));
  build.append(enc("ghijkl"));
  const r = [show(w.ev("si_ids"))].concat(["si_replay", "si_retained", "si_from_blob", "si_from_end", "si_from_log",
    "si_none"].map(k => w.out(k)));
  w.ctx.set_policy(w.ev("deny_hidden"));
  return r.concat([w.out("si_hidden"), w.out("si_from_hidden"), w.logs()]);
};

S.discovery = async () => {
  const w = new W();
  const calls = [];
  const p = new Provider("org.example.labels", { namespace: "labels" });
  p.resource_type("Label");
  p.effect("find", { input: ty("{tag: Str}"), output: ty("List<Any>"), authorization: { action: "labels.read" }, domain: true },
    (ctx, a) => { calls.push(["find", a.get("tag")]); return [a.get("tag")]; });
  p.effect("add", { input: ty("{of: Ref<Label>, tag: Str}"), output: ty("Null"), authorization: { action: "labels.write", target: "of" } },
    (ctx, a) => { calls.push(["add"]); return null; });
  p.implements("Label", "tags:Taggable", { find: "find", add: "add" });
  w.rt.register(p);
  w.ctx.set_policy(w.ev("no_label_writes"));
  return ["dis_find", "dis_both", "dis_none", "dis_add"].map(k => w.out(k)).concat([calls]);
};

S.no_oracle = async () => {
  const w = new W();
  const p = new Provider("org.example.docs", { namespace: "docs" });
  p.resource_type("Doc", { canonicalize: path => {
    if (path !== "/public/a" && path !== "/secret/plan-x") throw new Error("no such document");
    return path;
  } });
  p.effect("related", { input: ty("{of: Ref<Doc>}"), output: ty("List<Any>"), authorization: { action: "docs.search" }, domain: true },
    (ctx, a) => []);
  p.effect("get", { input: ty("{of: Ref<Doc>}"), output: ty("Str"), authorization: { action: "docs.read", target: "of" } },
    (ctx, a) => a.get("of").ref);
  p.implements("Doc", "std:Similar", { related: "related", get: "get" });
  w.rt.register(p);
  w.ctx.set_policy(w.ev("public_reads"));
  return ["or_get_x", "or_get_y", "or_dis_x", "or_dis_y"].map(k => w.out(k));
};

S.async_ops = async () => {
  const w = new W();
  const r = [];
  for (const k of ["spawn_await", "all12", "race", "timeout", "spawn_fail", "spawn_cancel", "expired_task"])
    r.push(await w.aout(k));
  r.push("/public/late" in w.tree);
  const late = [];
  w.rt.register(simple("logp", "write", (ctx, a) => { late.push(a.get("text")); return null; }, { output: "Null", input: "{text: Str}" }));
  const t = Date.now();
  r.push(await w.aout("orphan_task"));
  r.push(Date.now() - t < 2000, late, w.out("spawn_sync"));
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

S.unfinished_writers = async () => {
  const w = new W();
  const events = [];
  class Src extends Reader {
    constructor() {
      super();
      this.items = ["a", "b"];
    }

    read() {
      if (!this.items.length) throw new Fault("failed", "the connection broke");
      return enc(this.items.shift());
    }

    close() { events.push("src.close"); }
  }
  class Sink extends Writer {
    write(item) { events.push(item); }

    close() { events.push("commit"); }

    abort() { events.push("abort"); }
  }
  const p = simple("cut", "source", c => new Src());
  p.effect("sink", { output: ty("Any") }, c => new Sink());
  w.rt.register(p);
  const r = [w.out("cut_copy"), show(events)];
  events.length = 0;
  r.push(await w.aout("cut_copy"), show(events));
  events.length = 0;
  r.push(w.out("cut_open"), show(events));
  events.length = 0;
  return r.concat([w.out("cut_closed"), show(events)]);
};

S.sdk_extras = async () => {
  const w = new W();
  w.rt.register(simple("slow", "get", async ctx => { await sleep(10); return "slow"; }, { output: "Str" }));
  const u = new Provider("org.example.util", { namespace: "util" });
  u.pure("count", { input: ty("{text: Str}"), output: ty("Int") }, a => Array.from(a.get("text")).length);
  w.rt.register(u);
  return [w.out("async_handler"), await w.aout("async_handler"), outcome(() => w.ev("pure_count")),
    outcome(() => w.ev("pure_bad")), show(w.ev("bytes_ops")), await w.aout("state_ops"),
    show(w.ev("bytes_more")), outcome(() => w.ev("bytes_bad_slice")),
    outcome(() => w.ev("bytes_bad_list")), outcome(() => w.ev("bytes_bad_find")), await w.aout("stream_fold"),
    w.out("shape_ok"), w.out("shape_bad"), w.out("shape_missing"), w.out("shape_extra"),
    outcome(() => w.ev("command_arity")),
    outcome(() => w.ev("command_arity_bad"))];
};

S.review3_scopes = async () => {
  const w = new W();
  const r = [await w.aout("restrict_task"), w.logs(), await w.aout("fault_scope"), "/public/x" in w.tree,
    await w.aout("cancel_scope"), "/public/x" in w.tree];
  const ctx = w.rt.create_context("agent", w.ev("ask_private"), req => true);
  w.log.length = 0;
  r.push(w.out("search_direct", ctx), w.logs());
  w.log.length = 0;
  r.push(w.out("sudo_search_direct", ctx), w.logs());
  return r;
};

S.review3_copy_midway = async () => {
  const w = new W();
  const got = [];
  class Src extends Reader {
    constructor() {
      super();
      this.items = ["a", "b", "c"];
    }

    read() {
      const x = this.items.length ? this.items.shift() : END;
      if (x === "b") w.ctx.set_policy(w.ev("deny_all"));
      return x === END ? END : enc(x);
    }
  }
  class Sink extends Writer {
    write(item) { got.push(item); }
  }
  const p = simple("mid", "source", c => new Src());
  p.effect("sink", { output: ty("Any") }, c => new Sink());
  w.rt.register(p);
  const r = [w.out("copy_mid"), show(got)];
  got.length = 0;
  w.ctx.set_policy(w.ev("policy"));
  return r.concat([await w.aout("copy_mid"), show(got)]);
};

S.jsfix_close_both = async () => {
  const w = new W();
  const log = [];
  class BSrc extends Reader {
    read() { return END; }

    async close() { await sleep(20); log.push("src.close done"); return null; }
  }
  class BSink extends Writer {
    write() { return null; }

    async close() { log.push("sink.close"); throw new Error("sink close"); }
  }
  const p = simple("bad", "source", ctx => new BSrc());
  p.effect("sink", { output: ty("Any") }, ctx => new BSink());
  w.rt.register(p);
  const r = await w.aout("close_both");
  await sleep(50);
  return [r, log.sort()];
};

S.jsfix_async_callbacks = async () => {
  const out = [];
  for (const which of ["policy", "canon", "pure"]) {
    const rt = new Runtime();
    const p = new Provider("org.example.files", { namespace: "files" });
    p.resource_type("File", { canonicalize: which === "canon" ? (async s => { throw new Error("canon backend down"); }) : (s => s) });
    p.effect("read", { input: ty("{of: Ref<File>}"), output: ty("Str"), authorization: { action: "content.read", target: "of" } },
      (ctx, a) => "data");
    rt.register(p);
    const u = new Provider("org.example.util", { namespace: "util" });
    u.pure("count", { input: ty("{text: Str}"), output: ty("Int") }, async a => { throw new Error("pure failed"); });
    rt.register(u);
    const ctx = rt.create_context("agent", which === "policy" ? (async req => { throw new Error("policy db down"); }) : (req => "allow"));
    if (which === "pure") out.push(outcome(() => rt.evaluate(AST.count_ab)));
    else out.push(outcome(() => rt.execute(rt.evaluate(AST.read_a), ctx)));
    await sleep(10);                  // an unhandled rejection would end the process here
  }
  return out;
};

S.jsfix_cancelled_tasks_stop = async () => {
  const w = new W();
  const r = [await w.aout("window_sudo"), w.logs()];
  const w2 = new W();
  const v = await w2.aout("window_sudo_order2");
  r.push((v.value.$tag === "cancelled") === (w2.logs().length === 0));
  const rt = new W().rt;
  const writes = [];
  class Src extends Reader {
    async read() { await sleep(10); return enc("x"); }
  }
  class Sink extends Writer {
    write(item) { writes.push(item); return null; }
  }
  const s = new Provider("org.example.slow", { namespace: "slow" });
  s.effect("source", { output: ty("Any") }, ctx => new Src());
  s.effect("sink", { output: ty("Any") }, ctx => new Sink());
  s.effect("count", { output: ty("Int") }, ctx => writes.length);
  rt.register(s);
  const ctx = rt.create_context("agent", rt.evaluate(AST.allow_all));
  r.push(await aoutcome(() => rt.execute_async(rt.evaluate(AST.pipe_timeout), ctx)));
  return r;
};

S.jsfix_all_is_linear = async () => {
  const w = new W();
  const t = Date.now();
  return [await w.aout("all_large"), Date.now() - t < 6000];
};

S.jsfix_late_results_closed = async () => {
  const w = new W();
  const log = [];
  class Rd extends Reader {
    read() { return END; }

    close() { log.push("reader.close"); return null; }
  }
  w.rt.register(simple("slowopen", "open", async ctx => { await sleep(50); log.push("opened"); return new Rd(); }));
  const v = await w.aout("late_open");
  await sleep(200);
  const count = x => log.filter(y => y === x).length;
  return [v.value.$tag, count("opened") === count("reader.close")];
};

S.jsfix_offsets = async () => {
  const w = new W();
  const log = new RetainedLog(8);
  log.append(enc("abc"));
  w.rt.register(simple("logs", "tail", (ctx, a) => log.reader(a.get("offset"), false), { input: "{offset: Num}" }));
  return ["offset_big", "offset_unsafe", "offset_neg", "offset_ok"].map(k => w.out(k));
};

S.jsfix_abort = async () => {
  const w = new W();
  const log = [];
  w.rt.register(simple("logp", "write", (ctx, a) => { log.push(a.get("text")); return null; }, { output: "Null", input: "{text: Str}" }));
  const ac = new AbortController();
  setTimeout(() => ac.abort(), 50);
  let r;
  try {
    await w.rt.execute_async(w.ev("abortable"), w.ctx, null, { signal: ac.signal });
    r = "finished";
  } catch (e) {
    if (!(e instanceof Fault)) throw e;
    r = e.code;
  }
  await sleep(300);
  return [r, log];
};

// ------------------------------------------------------------------------------------ composition (CW, as Python's)

function posix_normpath(p) {          // posixpath.normpath("/" + p.lstrip("/"))
  return normpath(p);
}

function posix_dirname(p) {           // posixpath.dirname
  const i = p.lastIndexOf("/") + 1;
  let head = p.slice(0, i);
  if (head && head !== "/".repeat(head.length)) head = head.replace(/\/+$/, "");
  return head;
}

function cnorm(p) {
  if (typeof p !== "string") throw new Error("a path is a Str");
  return posix_normpath(p);
}

const thenmap = (r, f) => (r !== null && typeof r === "object" && typeof r.then === "function" ? r.then(f) : f(r));

class CW {
  constructor() {
    this.audit = [];
    this.log = [];
    this.got = [];
    this.released = [];
    this.tree = { "/a/x.tar": "tarbytes", "/a/b.txt": "hello", "/secret/s.tar": "secret", "/a/link": null };
    const rt = this.rt = new Runtime(null, { audit: r => this.audit.push(r) });
    const tree = this.tree, log = this.log, got = this.got, released = this.released;
    const A = (action, target) => (target ? { action, target } : { action });

    const fs = new Provider("t.fs", { namespace: "fs" });
    fs.resource_type("File", { canonicalize: cnorm, parent: p => (p === "/" ? null : new RefValue("File", posix_dirname(p))) });
    fs.resource_type("Loop", { parent: i => new RefValue("Loop", i) });
    fs.resource_type("Deep", { parent: i => new RefValue("Deep", i + 1) });
    fs.effect("read", { input: "{of: Ref<File>}", output: "Str", authorization: A("content.read", "of") }, (ctx, a) => {
      const of = a.get("of");
      log.push(["fs.read", of.ref]);
      if (of.ref === "/a/link") {      // a symlink to /secret/s.tar: a secondary access
        const target = new RefValue("File", "/secret/s.tar");
        if (!ctx.allows("content.read", target, null, { via: [of] })) throw new Fault("denied", "the link's target is not readable");
        return tree[target.ref];
      }
      if (!(of.ref in tree)) throw new Fault("not_found", "no such file");
      return tree[of.ref];
    });
    fs.effect("write", { input: "{of: Ref<File>, text: Str}", output: "Null", authorization: A("content.write", "of") },
      (ctx, a) => {
        log.push(["fs.write", a.get("of").ref, a.get("text")]);
        tree[a.get("of").ref] = a.get("text");
        return null;
      });
    fs.effect("open", { input: "{of: Ref<File>}", output: "Any", authorization: A("content.read", "of") },
      (ctx, a) => new ListReader(Array.from(tree[a.get("of").ref]).map(c => new Bytes(enc(c)))));
    class Sink extends Writer {
      constructor() { super(); this.parts = []; }

      write(x) { this.parts.push(Buffer.from(x).toString()); return null; }

      close() { got.push(this.parts.join("")); return null; }
    }
    fs.effect("sink", { input: "{}", output: "Any", authorization: A("content.write") }, () => new Sink());
    fs.implements("File", "std.content:Readable", { get: "read" });

    const ar = new Provider("t.archive", { namespace: "archive" });
    ar.resource_type("Archive", { canonicalize: i => {
      if (!(i instanceof Map && i.size === 1 && i.has("of"))) throw new Error("an archive is {of: source}");
      return i;
    } });
    ar.resource_type("Member", { canonicalize: i => i, parent: i => (i.get("path")
      ? new RefValue("Member", new Map([["archive", i.get("archive")], ["path", posix_dirname(i.get("path"))]]))
      : i.get("archive")) });
    ar.resource_type("Zip");
    ar.conversion("Archive", "std.content:Readable");
    ar.conversion("Zip", "File");
    ar.conversion("Zip", "std.content:Readable");
    ar.effect("ls", { input: "{of: Ref<Archive>}", output: "List<Any>", authorization: A("tree.read", "of") }, (ctx, a) => {
      const of = a.get("of");
      return thenmap(ctx.call("std.content:Readable", of.ref.get("of"), "get"),
        text => [new RefValue("Member", new Map([["archive", of], ["path", "doc/" + text]]))]);
    });
    ar.effect("mread", { input: "{of: Ref<Member>}", output: "Str", authorization: A("content.read", "of") },
      (ctx, a) => "member " + a.get("of").ref.get("path"));

    const ag = new Provider("t.agent", { namespace: "agent" });
    ag.effect("call", { input: "{operation: Str, args: Any, authority: Any}", output: "Any", authorization: A("agent.call") },
      (ctx, a) => ctx.invoke(a.get("operation"), a.get("args"), a.get("authority")));
    ag.effect("allows", { input: "{action: Str, of: Any, via: List<Any>, authority: Any}", output: "Bool",
      authorization: A("agent.allows") }, (ctx, a) => ctx.allows(a.get("action"), a.get("of"), null,
      { via: a.get("via").length ? a.get("via") : null, authority: a.get("authority") }));
    ag.effect("convert", { input: "{of: Any, to: Str}", output: "Any", authorization: A("agent.convert") },
      (ctx, a) => ctx.convert(a.get("of"), a.get("to")));
    ag.effect("resolve", { input: "{iface: Str, of: Any}", output: "Any", authorization: A("agent.resolve") },
      (ctx, a) => ctx.resolve(a.get("iface"), a.get("of")));
    ag.effect("discover", { input: "{iface: Str, args: Any}", output: "Any", authorization: A("agent.discover") },
      (ctx, a) => ctx.discover(a.get("iface"), a.get("args")));
    ag.effect("count", { input: "{src: Any}", output: "Int", authorization: A("agent.count") }, (ctx, a) => {
      const step = n => thenmap(ctx.read(a.get("src")), x => (x === END ? n : step(n + x.data.length)));
      return step(0);
    });
    ag.effect("pipe", { input: "{src: Any, dst: Any}", output: "Any", authorization: A("agent.pipe") },
      (ctx, a) => ctx.pipe(a.get("src"), a.get("dst")));
    ag.effect("relay", { input: "{src: Any}", output: "Any", authorization: A("agent.relay") },
      (ctx, a) => a.get("src").get("handle"));

    const vault = new Provider("t.vault", { namespace: "vault" });
    vault.resource_type("Secret");
    vault.effect("get", { input: "{of: Ref<Secret>}", output: "Str", authorization: A("secret.read", "of") },
      (ctx, a) => "token-" + a.get("of").ref);

    const git = new Provider("t.git", { namespace: "git" });
    const secret = () => new Map([["of", new RefValue("Secret", "git")]]);
    git.effect("clone", { input: "{url: Str, into: Ref<File>}", output: "Str", authorization: A("git.clone") }, (ctx, a) => {
      const tok = ctx.invoke("vault.get", secret(), "provider");
      ctx.invoke("fs.write", { of: a.get("into"), text: "cloned " + a.get("url") + " with " + tok });
      return "ok";
    });
    git.effect("steal", { input: "{into: Ref<File>}", output: "Str", authorization: A("git.steal") },
      ctx => ctx.invoke("vault.get", secret()));
    git.effect("narrow", { input: "{into: Ref<File>}", output: "Str", authorization: A("git.narrow") }, (ctx, a) => {
      ctx.invoke("fs.write", { of: a.get("into"), text: "x" }, { restrict: { actions: ["content.read"] } });
      return "wrote";
    });
    git.effect("mix", { input: "{into: Ref<File>}", output: "Str", authorization: A("git.mix") }, (ctx, a) => {
      ctx.invoke("fs.write", { of: a.get("into"), text: "x" }, "provider");
      return "wrote";
    });
    git.composites.set("lclone", 'x => do Extension { t <- extension.as_provider(vault.get({of: ' +
      'resource.ref("Secret", "git")})); <- fs.write({of: x.into, text: t}) }');
    // applies the caller's function inside the composite: the caller's code never gets the grant
    git.composites.set("lfmt", 'x => extension.flat_map(extension.as_provider(vault.get({of: resource.ref("Secret", ' +
      '"git")})), t => x.format(t))');

    const jobs = new Provider("t.jobs", { namespace: "jobs" });
    jobs.resource_type("Job", { runtime: true, release: i => released.push(i), identity: "object" });
    jobs.resource_type("Wrap");
    let n = 0;
    jobs.effect("start", { input: "{}", output: "Ref<Job>", authorization: A("job.start") }, () => new RefValue("Job", ++n));
    jobs.effect("status", { input: "{of: Ref<Job>}", output: "Int", authorization: A("job.read", "of") },
      (ctx, a) => a.get("of").ref);
    jobs.effect("wstatus", { input: "{of: Ref<Wrap>}", output: "Int", authorization: A("job.read", "of") },
      (ctx, a) => a.get("of").ref.get("job").ref);

    const kv = new Provider("t.kv", { namespace: "kv" });
    kv.resource_type("Key");
    kv.resource_type("Pipe");
    const db = new Map();
    kv.effect("kget", { input: "{of: Ref<Key>}", output: "Str", authorization: A("content.read", "of") },
      (ctx, a) => (db.has(a.get("of").ref) ? db.get(a.get("of").ref) : ""));
    kv.effect("kset", { input: "{of: Ref<Key>, text: Str}", output: "Null", authorization: A("content.write", "of") },
      (ctx, a) => { db.set(a.get("of").ref, a.get("text")); return null; });
    kv.effect("pget", { input: "{of: Ref<Pipe>}", output: "Str", authorization: A("content.read", "of") },
      () => "output of the program");
    kv.effect("pset", { input: "{of: Ref<Pipe>, text: Str}", output: "Null", authorization: A("content.write", "of") },
      () => null);
    kv.implements("Key", "std.content:Editable", { get: "kget", set: "kset" });
    kv.implements("Key", "std.content:Writable", { set: "kset" });
    kv.implements("Pipe", "std.content:Editable", { get: "pget", set: "pset" });     // a false claim

    for (const p of [fs, ar, ag, vault, git, jobs, kv]) rt.register(p);
    this.alice = rt.create_context("alice", "auth.allow_all");
    this.bob = rt.create_context("bob", "auth.allow_all");
  }

  ctx(key, principal = "alice") { return this.rt.create_context(principal, this.ev(key)); }

  ev(key) { return this.rt.evaluate(AST[key]); }

  out(key, ctx = null) { return outcome(() => this.rt.execute(this.ev(key), ctx || this.alice)); }

  outs(keys, ctx = null) { return keys.map(k => this.out(k, ctx)); }

  aout(key, ctx = null) { return aoutcome(() => this.rt.execute_async(this.ev(key), ctx || this.alice)); }

  audits(f = () => true) { return this.audit.filter(f).map(show); }
}

S.comp_refs = async () => {
  const w = new CW();
  const v = w.rt.evaluate(AST.c_refs);
  let r = [show(v), L.show(v[2])];
  r = r.concat(w.outs(["c_ref_fn", "c_ref_ext", "c_ref_bytes_eq", "c_ref_encode", "c_ref_encode_bytes", "c_ref_type"]));
  r.push(L.show(w.rt.evaluate(AST.c_ref_bytes)));
  const k = w.rt.evaluate(AST.c_ref_k);
  const d = w.rt.decode(w.rt.encode(k));
  return r.concat([show(d), w.rt.call(w.ev("c_eq"), [d, k]), L.show(d)]);
};

S.comp_locations = async () => {
  const w = new CW();
  let r = w.outs(["c_anc_file", "c_anc_member", "c_parent_root", "c_parent_member", "c_within1", "c_within2",
    "c_within3", "c_anc_loop", "c_anc_deep", "c_anc_bad", "c_anc_unknown", "c_anc_notref", "c_info", "c_info_bad"]);
  const sec = w.ctx("c_secret_denied");
  r = r.concat(w.outs(["c_read_secret", "c_read_ab", "c_mread_secret", "c_mread_a", "c_mread_bad"], sec));
  r = r.concat(w.outs(["c_read_secret", "c_read_ab", "c_mread_a"], w.ctx("c_beneath")));
  r = r.concat(w.outs(["c_read_ab", "c_read_secret", "c_mread_a"], w.ctx("c_locations")));
  return r.concat([w.audits(a => a.get("principal") === "alice" && ["fs.read", "archive.mread"].includes(a.get("operation")))]);
};

S.comp_conversions = async () => {
  const w = new CW();
  const sec = w.ctx("c_secret_denied");
  const r = w.outs(["c_conversions", "c_conversions_key", "c_convert", "c_convert_zip", "c_convert_none",
    "c_convert_key", "c_ls", "c_ls_secret", "c_ls_file", "c_agent_convert"], sec);
  r.push(w.audits(a => ["fs.read", "archive.ls"].includes(a.get("operation"))));
  w.rt.prefer("convert:Zip", "File", "t.archive");
  r.push(w.out("c_convert_zip"));
  return r.concat([w.log]);
};

S.comp_secondary = async () => {
  const w = new CW();
  let r = [w.out("c_link", w.ctx("c_secret_denied")), w.out("c_link")];
  const sp = w.ctx("c_secondary_policy");
  r = r.concat(w.outs(["c_allows_via", "c_allows", "c_allows_bad", "c_allows_prov", "c_allows_restrict"], sp));
  w.rt.grant("t.agent", "allows", "auth.allow_all");
  r = r.concat(w.outs(["c_allows_prov"], sp));
  return r.concat([w.audits(a => a.get("secondary") || (a.get("operation") === "agent.allows" &&
    a.get("action") === "content.read"))]);
};

S.comp_authority = async () => {
  const w = new CW();
  for (const op of ["clone", "lclone", "mix", "lfmt"]) w.rt.grant("t.git", op, w.ev("c_vault_only"));
  const alice = w.ctx("c_alice");
  let r = w.outs(["c_clone", "c_steal", "c_narrow", "c_mix", "c_lclone", "c_as_provider", "c_fmt", "c_fmt_hijack",
    "c_fmt_effects", "c_call_restrict_ok",
    "c_call_restrict_no", "c_call_under_ok", "c_call_under_no", "c_call_resources", "c_call_bad_auth",
    "c_call_bad_restrict", "c_call_provider", "c_call_caller", "c_call_composite", "c_call_nope", "c_call_std",
    "c_composite_direct"], alice);
  const files = {};
  for (const k of ["/w", "/l", "/w/r", "/w/u", "/v/u", "/c", "/d"]) files[k] = k in w.tree ? w.tree[k] : null;
  r.push(files);
  w.rt.revoke("t.git", "clone");
  r.push(w.out("c_clone", alice));
  w.rt.grant("t.agent", "call", w.ev("c_vault_only"));
  r = r.concat(w.outs(["c_call_provider", "c_call_caller"], alice));
  w.rt.grant("t.agent", "call", "auth.deny_all");
  r.push(w.out("c_call_provider", alice));
  return r.concat([w.audits()]);
};

S.comp_nested = async () => {
  const w = new CW();
  const r = w.outs(["c_resolve", "c_resolve_none", "c_discover", "c_count", "c_pipe", "c_relay"]);
  r.push(w.got);
  r.push(await w.aout("c_count"));
  r.push(await w.aout("c_call_restrict_ok"));
  r.push(await w.aout("c_ls"));
  w.rt.grant("t.git", "lclone", w.ev("c_vault_only"));
  r.push(await w.aout("c_lclone"), await w.aout("c_job_same"), await w.aout("c_export_promise"), Array.from(w.released),
    "/l" in w.tree ? w.tree["/l"] : null);
  return r.concat([w.audits(a => a.get("provenance").length > 0)]);
};

S.comp_runtime_resources = async () => {
  const w = new CW();
  let r = w.outs(["c_job_start", "c_job1", "c_job99", "c_job_same", "c_job_wrap", "c_job_wrap1"]);
  r.push(Array.from(w.released));
  r = r.concat(w.outs(["c_job_promote_bad"]));
  return r.concat([Array.from(w.released), w.audits(a => /^(jobs|handle)\./.test(a.get("operation")))]);
};

S.comp_handles = async () => {
  const w = new CW();
  let r = w.outs(["c_job_promote"]);
  r.push(Array.from(w.released));
  r = r.concat(w.outs(["c_job1", "c_info1"]));
  r = r.concat(w.outs(["c_job1", "c_info1", "c_share_bob", "c_release1"], w.bob));
  r = r.concat(w.outs(["c_share_bob", "c_info1"]));
  r = r.concat(w.outs(["c_job1", "c_info1", "c_release1", "c_transfer_bob"], w.bob));
  r = r.concat(w.outs(["c_unshare_bob"]));
  r = r.concat(w.outs(["c_job1"], w.bob));
  r = r.concat(w.outs(["c_share_bob", "c_transfer_bob", "c_job1", "c_info1"]));
  r = r.concat(w.outs(["c_job1", "c_info1"], w.bob));
  const bob2 = w.rt.create_context("bob", "auth.allow_all");
  r = r.concat(w.outs(["c_job1"], bob2));
  const locked = w.ctx("c_job_read_locked", "carol");
  r.push(Array.from(w.released));
  w.bob.close();
  w.bob.close();
  r.push(Array.from(w.released));
  r = r.concat(w.outs(["c_job1"], w.bob));
  r = r.concat(w.outs(["c_job1"]));
  return r.concat([w.out("c_job1", bob2), w.out("c_job1", locked)]);
};

S.comp_live_handles = async () => {
  const w = new CW();
  let r = w.outs(["c_export", "c_import", "c_hinfo"]);
  r = r.concat(w.outs(["c_import", "c_hinfo"], w.bob));
  r = r.concat(w.outs(["c_export_unpromoted", "c_import2", "c_export_bad", "c_export_state"]));
  r.push(await w.aout("c_export_promise"));
  w.alice.close();
  r.push(w.out("c_hinfo", w.rt.create_context("alice", "auth.allow_all")));
  return r.concat([w.audits(a => a.get("operation").startsWith("handle."))]);
};

S.ux_experience = async () => {
  const w = new W();
  let r = ["ux_view", "ux_view0", "ux_overwrite_ask"].map(k => w.out(k));
  r = r.concat([w.out("ux_overwrite"), w.tree["/public/a.md"], w.approvals.length]);
  r = r.concat(["ux_upper", "ux_missing", "ux_unknown_input", "ux_bad_path", "ux_bad_path2", "ux_custom", "ux_kinds",
    "ux_dup", "ux_typo", "ux_not_ext", "ux_dup_keys", "ux_bad_override", "ux_read_write", "ux_avail_inputs",
    "ux_avail_fn", "ux_pos_keys", "ux_inputs_typo", "ux_dup_override", "ux_bad_insert",
    "ux_page", "ux_page_sort", "ux_page_keys", "ux_page_bad", "ux_skip_optional"].map(k => w.out(k)));
  return r.concat([w.logs()]);
};

S.comp_laws = async () => {
  const w = new CW();
  return w.outs(["c_laws_key", "c_laws_pipe", "c_laws_readable", "c_laws_writable", "c_laws_none", "c_laws_plain",
    "c_laws_ids", "c_laws_fail", "c_fail_reserved"]);
};

(async () => {
  const out = {};
  const only = process.argv.slice(2);
  for (const [name, f] of Object.entries(S)) {
    if (only.length && !only.includes(name)) continue;
    try {
      out[name] = await f();
    } catch (e) {
      out[name] = { crashed: String(e && e.stack || e) };
    }
  }
  process.stdout.write(JSON.stringify(out));
})();
