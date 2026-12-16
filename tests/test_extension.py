"""The extension standard library (spec/extension.md, GROVY_PLAN.md §18 acceptance criteria)."""

import asyncio
import os
import posixpath
import time
import unittest

import lisse
from lisse import Fault
from lisse.extension import Provider, Cell, Reader, Writer, END, Bytes


def files_provider(tree, log):
    """A file provider over a dict {path: text}; every actual access is logged (instrumentation)."""
    p = Provider("org.example.files", namespace="files")
    p.resource_type("File", canonicalize=lambda path: posixpath.normpath("/" + path.lstrip("/")))

    @p.effect(input="{of: Ref<File>}", output="Str", authorization={"action": "content.read", "target": "of"},
              readonly=True)
    def read(ctx, of):
        log.append(("files.read", of.ref))
        if of.ref not in tree:
            raise Fault("not_found", f"no file {of.ref}")
        return tree[of.ref]

    @p.effect(input="{of: Ref<File>, text: Str}", output="Null",
              authorization={"action": "content.write", "target": "of"})
    def write(ctx, of, text):
        log.append(("files.write", of.ref))
        tree[of.ref] = text

    @p.effect(input="{query: Str}", output="List<{ref: Any, title: Str}>", authorization={"action": "search"},
              domain=True, readonly=True)
    def search(ctx, query):
        out = []
        for path in sorted(tree):
            ref = lisse.host.RefValue("File", path)
            if not ctx.allows("content.read", ref):
                continue                    # never opened: the restricted domain
            log.append(("files.search.open", path))
            if query in tree[path]:
                out.append({"ref": {"type": "File", "ref": path}, "title": path})
        return out

    @p.effect(input="{of: Ref<File>}", output="Any", authorization={"action": "content.read", "target": "of"})
    def open(ctx, of):
        log.append(("files.open", of.ref))
        return ListReader([Bytes(c.encode()) for c in tree[of.ref]])

    p.implements("File", "std.content:Readable", {"get": "read"})
    p.implements("File", "std.search:Searchable", {"search": "search"})
    return p


def mail_provider(account, mails, log):
    p = Provider(f"org.example.mail.{account}", namespace=f"mail_{account}")

    @p.effect(input="{query: Str}", output="List<{ref: Any, title: Str}>", authorization={"action": "search"},
              domain=True)
    def search(ctx, query):
        log.append((f"mail.{account}.search", query))
        return [{"ref": {"type": "Mail", "ref": f"{account}/{i}"}, "title": m} for i, m in enumerate(mails)
                if query in m]
    p.implements("Mailbox", "std.search:Searchable", {"search": "search"})
    return p


class ListReader(Reader):
    def __init__(self, items, log=None):
        self.items, self.i, self.log, self.closed = iter(items), 0, log, False

    def read(self):
        if self.log is not None:
            self.log.append(self.i)
        self.i += 1
        return next(self.items, END)

    def close(self):
        self.closed = True


POLICY = '''r => if r.provider == "org.example.mail.personal" then auth.deny
  else if r.provider == "org.example.mail.work" then auth.ask
  else if r.action == "content.write" then auth.ask
  else if r.action == "content.read" then
    (if all(r.resources, x => starts_with(x.ref, "/public/")) then auth.allow else auth.deny)
  else auth.allow'''

SEARCH = '''(query => do Extension {
  providers <- interfaces.discover("std.search:Searchable", {query: query});
  results <- traverse(providers, p => p.search({query: query}), Extension);
  <- Extension.pure(flat_map(results, x => x))
})'''


class World(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.tree = {"/public/a.md": "research notes", "/public/b.md": "shopping", "/private/c.md": "research secret"}
        self.rt = lisse.Runtime()
        self.rt.register(files_provider(self.tree, self.log))
        self.rt.register(mail_provider("work", ["research plan", "lunch"], self.log))
        self.rt.register(mail_provider("personal", ["research diary"], self.log))
        self.approvals = []
        self.answer = True
        self.ctx = self.rt.create_context("agent", POLICY, approve=self.approve)

    def approve(self, request):
        self.approvals.append(request)
        return self.answer

    def go(self, src, **kw):
        return self.rt.execute(self.rt.run(src, **kw), context=self.ctx)

    def fault(self, src):
        with self.assertRaises(Fault) as cm:
            self.go(src)
        return cm.exception


class ExtensionMonad(World):
    def test_constructing_performs_nothing(self):
        m = self.rt.run('do Extension { t <- files.read({of: ref("File", "/public/a.md")}); '
                        '<- files.write({of: ref("File", "/public/b.md"), text: t}) }')
        self.assertEqual(self.log, [])
        self.assertEqual(self.rt.inspect(m)["known"][0]["cmd"], "files.read")

    def test_composes_with_do_and_module_functions(self):
        v = self.go('extension.map(files.read({of: ref("File", "/public/a.md")}), upper)')
        self.assertEqual(v, "RESEARCH NOTES")
        v = self.go('do Extension { a <- files.read({of: ref("File", "/public/a.md")}); '
                     'b <- files.read({of: ref("File", "/public/b.md")}); <- extension.pure(a + " " + b) }')
        self.assertEqual(v, "research notes shopping")

    def test_composite_operation_is_an_ordinary_function(self):
        src = ('let backup = (s, d) => do Extension { x <- files.read({of: s}); <- files.write({of: d, text: x}) };'
               ' sudo(backup(ref("File", "/public/a.md"), ref("File", "/public/copy.md")))')
        self.go(src.replace("sudo(", "extension.sudo("))
        self.assertEqual(self.tree["/public/copy.md"], "research notes")

    def test_no_plan_or_callable(self):
        for src in ("Plan.pure(1)", "let f: Callable<Int, Int> = x => x; 1"):
            with self.assertRaises((Fault, lisse.ParseError)):
                self.rt.run(src)


class EmptyTraverseAndUnions(World):
    """An empty traverse needs no dictionary to run as an Extension; a provider's types may use `A | B`."""

    def test_traverse_over_nothing_runs(self):
        src = ('do Extension { hits <- files.search({query: %s}); '
               'texts <- traverse(hits, h => files.read({of: ref("File", h.ref.ref)})); <- Extension.pure(texts) }')
        self.assertEqual(self.go(src % '"zzz"'), [])
        self.assertEqual(self.go(src % '"shopping"'), ["shopping"])
        # an Extension's operations and the executor resolve it wherever it appears
        self.assertEqual(self.go("Extension.map(traverse([], x => files.read({of: x})), len)"), 0)
        self.assertEqual(self.go("traverse([], x => files.read({of: x}))"), [])
        self.assertEqual(self.go("Extension.flat_map(Extension.pure(1), _ => sequence([]))"), [])
        self.assertEqual(self.go("check(sequence([]), Extension<List<Int>>)"), [])
        self.assertEqual(self.rt.inspect(self.rt.run("sequence([])")), {"known": [], "dynamic": False})

    def test_spawned_pure(self):
        v = asyncio.run(self.rt.execute_async(self.rt.run(
            "do Extension { p <- async.spawn(sequence([])); <- async.await(p.promise) }"),
            context=self.ctx))
        self.assertEqual(v, [])

    def test_provider_with_union_types(self):
        p = Provider("org.example.opt", namespace="opt")

        @p.pure(input="{a: Str | Null, b?: Int | Null}", output="Str | Null")
        def pick(a, b=None):
            return a

        @p.effect(input="{names: List<Str | Null>}", output="List<Str> | Null")
        def keep(ctx, names):
            return [n for n in names if n is not None] or None
        rt = lisse.Runtime()
        rt.register(p)
        self.assertEqual(rt.run('[opt.pick(null), opt.pick("x", null), opt.pick("y", 2)]'), [None, "x", "y"])
        ctx = rt.create_context("agent", "r => auth.allow")
        self.assertEqual(rt.execute(rt.run('opt.keep({names: ["a", null]})'), context=ctx), ["a"])
        self.assertIsNone(rt.execute(rt.run('opt.keep({names: [null]})'), context=ctx))
        for src in ("opt.pick(1)", 'opt.pick("x", "2")', "opt.keep({names: [1]})",
                    "opt.keep({})"):                        # a nullable field is still required
            with self.subTest(src=src):
                with self.assertRaises(Fault) as cm:
                    rt.run(src)
                self.assertEqual(cm.exception.code, "contract")


class Permissions(World):
    def test_deny_and_canonical_identity(self):
        self.assertEqual(self.fault('files.read({of: ref("File", "/private/c.md")})').code, "denied")
        # a path that only looks public: canonicalized before the policy sees it
        self.assertEqual(self.fault('files.read({of: ref("File", "/public/../private/c.md")})').code, "denied")
        self.assertNotIn(("files.read", "/private/c.md"), self.log)

    def test_ask_needs_sudo_and_one_scope_covers_many(self):
        self.assertEqual(self.fault('files.write({of: ref("File", "/public/x"), text: "1"})').code, "denied")
        self.go('extension.sudo(do Extension { _ <- files.write({of: ref("File", "/public/x"), text: "1"}); '
                 '_ <- files.write({of: ref("File", "/public/y"), text: "2"}); '
                 '<- files.write({of: ref("File", "/public/z"), text: "3"}) })')
        self.assertEqual(len(self.approvals), 1)
        self.assertEqual([self.tree[k] for k in ("/public/x", "/public/y", "/public/z")], ["1", "2", "3"])
        self.assertEqual(self.approvals[0]["principal"], "agent")
        self.assertEqual(len(self.approvals[0]["effects"]["known"]), 1)     # what is known before running

    def test_sudo_covers_dynamic_continuations(self):
        self.go('extension.sudo(Extension.flat_map(files.read({of: ref("File", "/public/a.md")}), '
                 't => files.write({of: ref("File", "/public/out"), text: t})))')
        self.assertEqual(self.tree["/public/out"], "research notes")

    def test_deny_survives_sudo(self):
        self.assertEqual(self.fault('extension.sudo(files.read({of: ref("File", "/private/c.md")}))').code, "denied")
        self.assertEqual(len(self.approvals), 1)

    def test_refused_approval(self):
        self.answer = False
        self.assertEqual(self.fault('extension.sudo(Extension.pure(1))').code, "denied")
        self.answer = "yes"                 # only True approves
        self.assertEqual(self.fault('extension.sudo(Extension.pure(1))').code, "denied")

    def test_no_approver_means_no_elevation(self):
        ctx = self.rt.create_context("agent", POLICY)
        m = self.rt.run('extension.sudo(Extension.pure(1))')
        with self.assertRaises(Fault) as cm:
            self.rt.execute(m, context=ctx)
        self.assertEqual(cm.exception.code, "denied")

    def test_elevation_ends_with_its_scope(self):
        f = self.fault('do Extension { _ <- extension.sudo(Extension.pure(1)); '
                       '<- files.write({of: ref("File", "/public/x"), text: "1"}) }')
        self.assertEqual(f.code, "denied")
        # a continuation returned out of the scope and run later isn't elevated
        f = self.fault('do Extension { k <- extension.sudo(Extension.pure(() => files.write({of: ref("File", '
                       '"/public/x"), text: "1"}))); <- k() }')
        self.assertEqual(f.code, "denied")
        # nor after a failure inside it is caught
        f = self.fault('do Extension { _ <- attempt(extension.sudo(files.read({of: ref("File", "/nope")}))); '
                       '<- files.write({of: ref("File", "/public/x"), text: "1"}) }')
        self.assertEqual(f.code, "denied")
        self.assertNotIn("/public/x", self.tree)

    def test_restrict_cannot_amplify(self):
        self.assertEqual(self.fault('extension.restrict(auth.allow_all, files.read({of: ref("File", '
                                    '"/private/c.md")}))').code, "denied")
        self.assertEqual(self.fault('extension.restrict(r => auth.deny, files.read({of: ref("File", '
                                    '"/public/a.md")}))').code, "denied")
        # restriction inside sudo: deny stays deny; ask in the restriction is covered by the approval
        self.assertEqual(self.fault('extension.sudo(extension.restrict(auth.deny_all, files.write({of: ref("File", '
                                    '"/public/x"), text: "1"})))').code, "denied")
        self.go('extension.sudo(extension.restrict(_ => auth.ask, files.write({of: ref("File", "/public/x"), '
                 'text: "1"})))')
        # restrict ends with its computation
        self.assertEqual(self.go('do Extension { _ <- extension.restrict(auth.deny_all, Extension.pure(1)); '
                                  '<- files.read({of: ref("File", "/public/a.md")}) }'), "research notes")

    def test_policies_fail_closed(self):
        for bad in ('r => 1 / 0', 'r => "allow"', 'r => tag("allow", 1)', 'r => r.nope', 'r => null'):
            ctx = self.rt.create_context("agent", bad)
            with self.assertRaises(Fault) as cm:
                self.rt.execute(self.rt.run('files.read({of: ref("File", "/public/a.md")})'), context=ctx)
            self.assertEqual(cm.exception.code, "denied", bad)
        ctx = self.rt.create_context("agent", lambda r: 1 / 0)
        with self.assertRaises(Fault):
            self.rt.execute(self.rt.run('files.read({of: ref("File", "/public/a.md")})'), context=ctx)
        self.assertEqual(self.log, [])

    def test_revocation_applies_at_once(self):
        m = self.rt.run('files.read({of: ref("File", "/public/a.md")})')
        self.rt.execute(m, context=self.ctx)
        self.ctx.set_policy(self.rt.run('auth.deny_all'))
        with self.assertRaises(Fault):
            self.rt.execute(m, context=self.ctx)

    def test_intersection_table(self):
        names = ["allow", "ask", "deny"]
        for a in names:
            for b in names:
                v = self.rt.run(f'auth.intersect(auth.{a}, auth.{b})')
                self.assertEqual(v.tag, names[max(names.index(a), names.index(b))])


class Forgery(World):
    def test_serialized_values_carry_no_authority(self):
        m = self.rt.run('extension.sudo(files.write({of: ref("File", "/public/x"), text: "1"}))')
        enc = self.rt.encode(m)
        self.assertNotIn("context", str(enc).lower().replace("$extension", ""))
        back = self.rt.decode(enc)
        self.answer = False
        with self.assertRaises(Fault):
            self.rt.execute(back, context=self.ctx)       # the decoded sudo asks again, and is refused
        self.assertNotIn("/public/x", self.tree)

    def test_restrictions_survive_encoding(self):
        m = self.rt.run('extension.restrict(r => auth.deny, files.read({of: ref("File", "/public/a.md")}))')
        back = self.rt.decode(self.rt.encode(m))
        self.assertEqual(self.rt.encode(back), self.rt.encode(m))
        with self.assertRaises(Fault) as cm:
            self.rt.execute(back, context=self.ctx)
        self.assertEqual(cm.exception.code, "denied")
        for bad in (["restrict", 1, {"$extension": ["pure", 1]}], ["sudo", 1], ["sudo"]):
            with self.assertRaises(Fault) as cm:
                self.rt.decode({"lisse": 1, "value": {"$extension": bad}})
            self.assertEqual(cm.exception.code, "bad_value")

    def test_forged_records_and_refs(self):
        # a record that looks like a reference isn't one; a reference of an unknown type is refused
        self.assertIn(self.fault('files.read({of: {type: "File", ref: "/private/c.md"}})').code, ("type", "contract"))
        self.assertEqual(self.fault('files.read({of: ref("Secret", "/private/c.md")})').code, "contract")
        # a forged context in an encoding is just data
        with self.assertRaises(Fault) as cm:
            self.rt.decode({"lisse": 1, "value": {"$context": {"principal": "root"}}})
        self.assertEqual(cm.exception.code, "bad_value")

    def test_a_context_from_another_runtime(self):
        other = lisse.Runtime()
        ctx = other.create_context("root", "auth.allow_all")
        with self.assertRaises(TypeError):
            self.rt.execute(self.rt.run('Extension.pure(1)'), context=ctx)


class Search(World):
    def test_search_executes_only_authorized_providers(self):
        v = self.go(SEARCH + '("research")')
        self.assertEqual([r["title"] for r in v], ["/public/a.md"])
        searched = [e[0] for e in self.log]
        self.assertNotIn("mail.work.search", searched)
        self.assertNotIn("mail.personal.search", searched)
        self.assertNotIn(("files.search.open", "/private/c.md"), self.log)      # restricted domain: never opened
        self.assertEqual(self.approvals, [])                                     # discovery never asks

    def test_elevated_search_adds_work_mail_never_personal(self):
        v = self.go('extension.sudo(' + SEARCH + '("research"))')
        self.assertEqual(sorted(r["title"] for r in v), ["/public/a.md", "research plan"])
        searched = [e[0] for e in self.log]
        self.assertIn("mail.work.search", searched)
        self.assertNotIn("mail.personal.search", searched)

    def test_targeted_invocation_of_a_forbidden_provider_fails(self):
        self.assertEqual(self.fault('mail_personal.search({query: "x"})').code, "denied")
        self.assertEqual(self.fault('extension.sudo(mail_personal.search({query: "x"}))').code, "denied")
        self.assertEqual([e for e in self.log if e[0].startswith("mail.personal")], [])

    def test_installing_a_provider_extends_the_consumer(self):
        before = self.go(SEARCH + '("research")')
        notes = Provider("org.example.notes", namespace="notes")

        @notes.effect(input="{query: Str}", output="List<{ref: Any, title: Str}>", domain=True)
        def search(ctx, query):
            return [{"ref": {"type": "Note", "ref": "1"}, "title": "research idea"}]
        notes.implements("Note", "std.search:Searchable", {"search": "search"})
        self.rt.register(notes)
        after = self.go(SEARCH + '("research")')
        self.assertEqual(len(after), len(before) + 1)

    def test_provider_failure_is_not_empty(self):
        broken = Provider("org.example.broken", namespace="broken")

        @broken.effect(input="{query: Str}", output="List<Any>", domain=True)
        def search(ctx, query):
            raise RuntimeError("disk on fire")
        broken.implements("X", "std.search:Searchable", {"search": "search"})
        self.rt.register(broken)
        self.assertEqual(self.fault(SEARCH + '("research")').code, "failed")


class Interfaces(World):
    def test_resolve_binds_the_resource(self):
        v = self.go('do Extension { d <- interfaces.resolve("std.content:Readable", ref("File", "/public/a.md")); '
                     '<- d.get() }')
        self.assertEqual(v, "research notes")
        # resolution isn't authorization
        f = self.fault('do Extension { d <- interfaces.resolve("std.content:Readable", ref("File", '
                       '"/private/c.md")); <- d.get() }')
        self.assertEqual(f.code, "denied")

    def test_open_world_and_ambiguity(self):
        other = Provider("org.example.reader2", namespace="reader2")

        @other.effect(input="{of: Ref<File>}", output="Str",
                      authorization={"action": "content.read", "target": "of"})
        def get(ctx, of):
            return "from reader2"
        other.implements("File", "std.content:Readable", {"get": "get"})     # a type it didn't define
        self.rt.register(other)
        src = ('do Extension { d <- interfaces.resolve("std.content:Readable", ref("File", "/public/a.md")); '
               '<- d.get() }')
        self.assertEqual(self.fault(src).code, "ambiguous")                   # never by registration order
        self.rt.prefer("std.content:Readable", "File", "org.example.reader2")
        self.assertEqual(self.go(src), "from reader2")

    def test_unknown_implementation(self):
        self.assertEqual(self.fault('interfaces.resolve("std.nope:X", ref("File", "/public/a.md"))').code,
                         "no_implementation")

    def test_interface_values_and_uri(self):
        v = self.rt.run('interfaces.interface("std.content:Readable", T => {get: Fn<[], Extension<Str>>}).id')
        self.assertEqual(v, "std.content:Readable")
        u = self.rt.run('resource.uri("fs://workstation/home/user/report%20x.pdf")')
        self.assertEqual(u.value["path"], "/home/user/report x.pdf")
        self.assertEqual(self.rt.run('resource.uri("no scheme")').tag, "err")


class Streams(World):
    def test_byte_stream_from_a_provider(self):
        v = self.go('do Extension { r <- files.open({of: ref("File", "/public/b.md")}); '
                     'xs <- stream.collect(r); <- Extension.pure(bytes.text(bytes.concat(xs))) }')
        self.assertEqual(v, "shopping")

    def test_transformations_are_incremental(self):
        log = []
        p = Provider("org.example.nums", namespace="nums")

        @p.effect(output="Any")
        def count(ctx):
            return ListReader(range(10**9), log)            # an effectively infinite stream
        self.rt.register(p)
        v = self.go('do Extension { r <- nums.count({}); t <- stream.take(stream.filter(stream.map(r, x => x * 3),'
                     ' x => x % 2 == 0), 4); <- stream.collect(t) }')
        self.assertEqual(v, [0, 6, 12, 18])
        self.assertLessEqual(len(log), 8)                    # demand-driven: read only what was needed

    def test_concat_and_lists(self):
        v = self.go('do Extension { a <- stream.of_list([1, 2]); b <- stream.of_list([3]); c <- stream.concat(a, b);'
                     ' <- stream.collect(c) }')
        self.assertEqual(v, [1, 2, 3])

    def test_native_copy_and_lifetime(self):
        sink = []
        ends = []

        class Sink(Writer):
            def write(self, item):
                sink.append(item)

            def close(self):
                sink.append("closed")
        p = Provider("org.example.pipe", namespace="pipe")

        @p.effect(output="Any")
        def source(ctx):
            ends.append(ListReader([b"ab", b"cd"]))
            return ends[-1]

        @p.effect(output="Any")
        def target(ctx):
            return Sink()
        self.rt.register(p)
        n = self.go('do Extension { a <- pipe.source({}); b <- pipe.target({}); <- stream.copy(a, b) }')
        self.assertEqual((n, sink), (2, [b"ab", b"cd", "closed"]))      # raw bytes, never Lisse values
        # a stream left open is closed when the execution ends (a fresh one: copy closed the first); using it
        # afterwards is refused
        r = self.go('pipe.source({})')
        self.assertEqual(len(ends), 2)
        self.assertTrue(ends[1].closed)
        with self.assertRaises(Fault) as cm:
            self.rt.execute(self.rt.call(r["read"]), context=self.ctx)
        self.assertEqual(cm.exception.code, "closed")

    def test_revocation_stops_a_stream(self):
        ctx = self.ctx
        rt = self.rt
        p = Provider("org.example.admin", namespace="admin")

        @p.effect(output="Null")
        def revoke(c):
            ctx.set_policy(rt.run('r => if r.action == "content.read" then auth.deny else auth.allow'))
        rt.register(p)
        f = self.fault('do Extension { r <- files.open({of: ref("File", "/public/a.md")}); _ <- r.read(); '
                       '_ <- admin.revoke({}); <- r.read() }')
        self.assertEqual(f.code, "denied")

    def test_elevated_handle_expires_with_the_scope(self):
        p = Provider("org.example.secret", namespace="secret")

        @p.effect(output="Any", authorization={"action": "secret.read"})
        def open(ctx):
            return ListReader([1, 2, 3])
        self.rt.register(p)
        self.ctx.set_policy(self.rt.run('r => if r.action == "secret.read" then auth.ask else auth.allow'))
        f = self.fault('do Extension { r <- extension.sudo(secret.open({})); <- r.read() }')
        self.assertEqual(f.code, "denied")
        self.assertEqual(self.go('extension.sudo(do Extension { r <- secret.open({}); <- r.read() })').value, 1)


class ByteAccess(World):
    """coreutils: a consumer splitting lines across chunks (a chunk may end mid-line or mid-UTF-8 sequence) needs to
    find and cut bytes; before, Bytes had only len, text, from_text and concat (findings/consumers.md)."""

    def test_find_slice_and_lines_across_chunks(self):
        v = self.rt.run('let b = bytes.concat([bytes.from_text("ab\\nc"), bytes.from_text("d\\n")]); '
                        'let nl = bytes.from_text("\\n"); '
                        'match bytes.find(b, nl, 0) { some(i) => [bytes.text(bytes.slice(b, 0, i)), '
                        'bytes.find(b, nl, i + 1), bytes.len(bytes.slice(b, i + 1, 99))], none => [] }')
        self.assertEqual(lisse.show(v), '["ab", some(5), 3]')
        self.assertEqual(self.rt.run('bytes.find(bytes.from_text("ab"), bytes.from_text("x"), 0)').tag, "none")

    def test_byte_values_and_lossy_text(self):
        self.assertEqual(self.rt.run('bytes.to_list(bytes.from_text("é"))'), [195, 169])
        self.assertEqual(self.rt.run('bytes.text(bytes.from_list([104, 105]))'), "hi")
        # a chunk cut inside "é": strict text refuses it, lossy text marks it
        self.assertEqual(self.rt.run('bytes.text_lossy(bytes.from_list([104, 195]))'), "h\ufffd")
        with self.assertRaises(Fault) as c:
            self.rt.run('bytes.text(bytes.from_list([104, 195]))')
        self.assertEqual(c.exception.code, "arg")
        for src, code in (('bytes.from_list([256])', "arg"), ('bytes.slice(bytes.from_text("a"), -1, 1)', "type"),
                          ('bytes.find(bytes.from_text("a"), "a", 0)', "type")):
            with self.assertRaises(Fault) as c:
                self.rt.run(src)
            self.assertEqual(c.exception.code, code, src)


class UnfinishedWriters(World):
    """coreutils (findings/http.md F1): a copy failing half-way, or a writer a program never closed, used to be
    closed when the execution ended, and close is commit: half a download became the file. Now it is aborted."""

    def setUp(self):
        super().setUp()
        self.events = []
        ev = self.events

        class Src(Reader):
            def __init__(self):
                self.items = [b"a", b"b"]

            def read(self):
                if not self.items:
                    raise Fault("failed", "the connection broke")
                return self.items.pop(0)

            def close(self):
                ev.append("src.close")

        class Sink(Writer):
            def write(self, item):
                ev.append(item)

            def close(self):
                ev.append("commit")

            def abort(self):
                ev.append("abort")
        p = Provider("org.example.cut", namespace="cut")
        p.effect("source", output="Any")(lambda ctx: Src())
        p.effect("sink", output="Any")(lambda ctx: Sink())
        self.rt.register(p)

    def test_a_failed_copy_is_aborted(self):
        v = self.go('do Extension { a <- cut.source({}); b <- cut.sink({}); <- attempt(stream.copy(a, b)) }')
        self.assertEqual(v.tag, "err")
        self.assertEqual(self.events, [b"a", b"b", "src.close", "abort"])

    def test_a_writer_left_open_is_aborted_and_a_closed_one_committed(self):
        self.go('do Extension { b <- cut.sink({}); _ <- b.write(bytes.from_text("x")); <- Extension.pure(1) }')
        self.assertEqual(self.events, [b"x", "abort"])
        self.events.clear()
        self.go('do Extension { b <- cut.sink({}); _ <- b.write(bytes.from_text("x")); <- b.close() }')
        self.assertEqual(self.events, [b"x", "commit"])

    def test_async_too(self):
        v = asyncio.run(self.rt.execute_async(self.rt.run(
            'do Extension { a <- cut.source({}); b <- cut.sink({}); <- attempt(stream.copy(a, b)) }'), context=self.ctx))
        self.assertEqual(v.tag, "err")
        self.assertEqual(self.events, [b"a", b"b", "src.close", "abort"])


class StreamFold(World):
    """coreutils: consumers (wc, grep, a hash) fold a byte stream without collecting it; before, stream had collect
    and copy only, and every consumer wrote the loop itself (findings/consumers.md)."""

    def test_fold_stops_early_and_closes(self):
        log = []
        p = Provider("org.example.nums", namespace="nums")

        @p.effect(output="Any")
        def count(ctx):
            return ListReader(range(10**9), log)
        self.rt.register(p)
        v = self.go('do Extension { r <- nums.count({}); <- stream.fold(r, 0, (a, x) => '
                    'if x >= 4 then #stop(a) else #more(a + x)) }')
        self.assertEqual(v, 0 + 1 + 2 + 3)
        self.assertLessEqual(len(log), 6)
        self.assertEqual(self.go('do Extension { r <- stream.of_list(["a", "b"]); '
                                 '<- stream.fold(r, "", (a, x) => #more(a + x)) }'), "ab")


class Retained(World):
    def setUp(self):
        super().setUp()
        self.retained = lisse.RetainedLog(retain=8)
        log = self.retained
        p = Provider("org.example.logs", namespace="logs")

        @p.effect(input="{offset: Int, follow: Bool}", output="Any", authorization={"action": "log.read"})
        def tail(ctx, offset, follow):
            return log.reader(offset, follow, chunk=4)
        self.rt.register(p)

    def items(self, v):
        return [("gap", x.value["from"], x.value["to"]) if isinstance(x, lisse.values.Tagged)
                else (x["offset"], x["data"].data) for x in v]

    def test_offsets_and_gaps(self):
        self.retained.append(b"abcdef")
        v = self.go('do Extension { r <- logs.tail({offset: 2, follow: false}); <- stream.collect(r) }')
        self.assertEqual(self.items(v), [(2, b"cdef")])
        self.retained.append(b"ghijkl")                  # retains the last 8: "efghijkl" from offset 4
        v = self.go('do Extension { r <- logs.tail({offset: 0, follow: false}); <- stream.collect(r) }')
        self.assertEqual(self.items(v), [("gap", 0, 4), (4, b"efgh"), (8, b"ijkl")])

    def test_following_reader_waits_for_data(self):
        self.retained.append(b"ab")

        async def scenario():
            m = self.rt.run('do Extension { r <- logs.tail({offset: 0, follow: true}); t <- stream.take(r, 2); '
                            '<- stream.collect(t) }')
            task = asyncio.ensure_future(self.rt.execute_async(m, context=self.ctx))
            await asyncio.sleep(0.02)
            self.assertFalse(task.done())
            self.retained.append(b"cd")
            return await task
        self.assertEqual(self.items(asyncio.run(scenario())), [(0, b"ab"), (2, b"cd")])


class Async(World):
    def arun(self, src):
        return asyncio.run(self.rt.execute_async(self.rt.run(src), context=self.ctx))

    def test_spawn_await_all_race(self):
        self.assertEqual(self.arun('do Extension { t <- async.spawn(files.read({of: ref("File", "/public/a.md")})); '
                                   '<- async.await(t.promise) }'), "research notes")
        self.assertEqual(self.arun('async.all([Extension.pure(1), Extension.pure(2)])'), [1, 2])
        self.assertEqual(self.arun('async.race([Extension.flat_map(async.sleep(5), _ => Extension.pure(1)), '
                                   'Extension.pure(2)])'), 2)
        with self.assertRaises(Fault) as cm:
            self.arun('async.timeout(Extension.flat_map(async.sleep(5), _ => Extension.pure(1)), 0.01)')
        self.assertEqual(cm.exception.code, "timeout")

    def test_failure_and_cancellation_settle_once(self):
        v = self.arun('do Extension { t <- async.spawn(files.read({of: ref("File", "/nope")})); '
                      'r <- attempt(async.await(t.promise)); <- Extension.pure(r) }')
        self.assertEqual(v.tag, "err")
        v = self.arun('do Extension { t <- async.spawn(Extension.flat_map(async.sleep(5), _ => Extension.pure(1)));'
                      ' _ <- t.cancel(); r <- attempt(async.await(t.promise)); p <- async.poll(t.promise); '
                      '<- Extension.pure([r, p]) }')
        self.assertEqual(v[0].value["code"], "task_cancelled")
        self.assertEqual(v[1].tag, "cancelled")

    def test_tasks_cannot_retain_expired_elevation(self):
        v = self.arun('''do Extension {
          t <- extension.sudo(async.spawn(Extension.flat_map(async.sleep(0.05),
                 _ => files.write({of: ref("File", "/public/late"), text: "x"}))));
          r <- attempt(async.await(t.promise));
          <- Extension.pure(r)
        }''')
        self.assertEqual((v.tag, v.value["code"]), ("err", "denied"))
        self.assertNotIn("/public/late", self.tree)

    def test_tasks_end_with_the_execution(self):
        late = []
        p = Provider("org.example.logp", namespace="logp")
        p.effect("write", input="{text: Str}", output="Null")(lambda ctx, text: late.append(text))
        self.rt.register(p)
        # an allowed write: only the end of the execution stops it, at once (not after the task's sleep)
        t = time.time()
        self.arun('do Extension { _ <- async.spawn(Extension.flat_map(async.sleep(5), _ => logp.write({text: '
                  '"late"}))); _ <- async.sleep(0.01); <- Extension.pure(1) }')
        self.assertLess(time.time() - t, 2)
        self.assertEqual(late, [])
        self.arun('do Extension { t <- async.spawn(logp.write({text: "awaited"})); <- async.await(t.promise) }')
        self.assertEqual(late, ["awaited"])

    def test_sync_execution_refuses_async(self):
        self.assertEqual(self.fault('async.spawn(Extension.pure(1))').code, "unsupported")


class Watches(World):
    def setUp(self):
        super().setUp()
        self.cell = Cell("idle")
        cell = self.cell
        p = Provider("org.example.sessions", namespace="sessions")
        p.resource_type("Session")

        @p.effect(input="{of: Ref<Session>}", output="Any", authorization={"action": "session.observe",
                                                                            "target": "of"})
        def state(ctx, of):
            return cell
        self.rt.register(p)

    def arun(self, src):
        return asyncio.run(self.rt.execute_async(self.rt.run(src), context=self.ctx))

    def test_snapshot_map_zip(self):
        v = self.go('do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                     '<- watch.snapshot(watch.map(w, s => s == "running")) }')
        self.assertEqual(v, {"value": False, "revision": 0})
        v = self.go('do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                     '<- watch.snapshot(watch.zip(w, watch.map(w, upper))) }')
        self.assertEqual(v["value"], ["idle", "IDLE"])

    def test_next_sees_a_change_without_races(self):
        self.cell.publish("running")         # changed before next is asked: delivered at once
        v = self.arun('do Extension { w <- sessions.state({of: ref("Session", "s")}); <- watch.next(w, 0) }')
        self.assertEqual(v, {"value": "running", "revision": 1})

        async def scenario():
            m = self.rt.run('do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                            's <- watch.snapshot(w); <- watch.next(w, s.revision) }')
            task = asyncio.ensure_future(self.rt.execute_async(m, context=self.ctx))
            await asyncio.sleep(0.02)
            self.cell.publish("a")
            self.cell.publish("b")           # coalesced: the latest
            return await task
        self.assertEqual(asyncio.run(scenario())["value"] in ("a", "b"), True)

    def test_revocation_prevents_buffered_delivery(self):
        async def scenario():
            m = self.rt.run('do Extension { w <- sessions.state({of: ref("Session", "s")}); '
                            's <- watch.snapshot(w); <- watch.next(w, s.revision) }')
            task = asyncio.ensure_future(self.rt.execute_async(m, context=self.ctx))
            await asyncio.sleep(0.02)
            self.ctx.set_policy(self.rt.run('auth.deny_all'))
            self.cell.publish("secret")
            return await task
        with self.assertRaises(Fault) as cm:
            asyncio.run(scenario())
        self.assertEqual(cm.exception.code, "denied")


def stream_world(rt, blobs, logs, log):
    """Providers of the std.stream interfaces: blobs (Replayable and Seekable lists of items), build logs
    (Retained) and, from a third provider, Seekable for logs, a type it didn't define. Accesses are logged."""
    b = Provider("org.example.blobs", namespace="blobs")
    b.resource_type("Blob")
    blob_auth = {"action": "blob.read", "target": "of"}

    @b.effect(input="{of: Ref<Blob>}", output="Any", authorization=blob_auth)
    def open(ctx, of):
        log.append(("blobs.open", of.ref))
        return ListReader(blobs[of.ref])

    @b.effect(input="{of: Ref<Blob>, offset: Int}", output="Any", authorization=blob_auth)
    def open_at(ctx, of, offset):
        log.append(("blobs.open_at", of.ref, offset))
        return ListReader(blobs[of.ref][offset:])
    b.implements("Blob", "std.stream:Replayable", {"open": "open"})
    b.implements("Blob", "std.stream:Seekable", {"open_at": "open_at"})

    g = Provider("org.example.builds", namespace="builds")
    g.resource_type("Log")
    log_auth = {"action": "log.read", "target": "of"}

    @g.effect(input="{of: Ref<Log>}", output="{start: Int, end: Int}", authorization=log_auth)
    def bounds(ctx, of):
        log.append(("builds.bounds", of.ref))
        return logs[of.ref].bounds()

    @g.effect(input="{of: Ref<Log>, offset: Int, follow: Bool}", output="Any", authorization=log_auth)
    def tail(ctx, of, offset, follow):
        log.append(("builds.tail", of.ref, offset))
        return logs[of.ref].reader(offset, follow, chunk=4)
    g.implements("Log", "std.stream:Retained", {"bounds": "bounds", "tail": "tail"})

    k = Provider("org.example.logseek", namespace="logseek")

    @k.effect(input="{of: Ref<Log>, offset: Int}", output="Any", authorization=log_auth)
    def seek(ctx, of, offset):
        log.append(("logseek.seek", of.ref, offset))
        return logs[of.ref].reader(offset, False, chunk=4)
    k.implements("Log", "std.stream:Seekable", {"open_at": "seek"})
    for p in (b, g, k):
        rt.register(p)


# a generic consumer, written once for any Seekable resource
FROM = """(r, n) => do Extension {
  d <- interfaces.resolve(stream.Seekable, r);
  s <- d.open_at({offset: n});
  <- stream.collect(s)
}"""


class StreamInterfaces(World):
    """Replayable, Seekable and Retained as interfaces (GROVY_PLAN §13)."""

    def setUp(self):
        super().setUp()
        self.blobs = {"a": [1, 2, 3, 4], "hidden": [9]}
        self.build = lisse.RetainedLog(retain=8)
        stream_world(self.rt, self.blobs, {"build": self.build}, self.log)

    def items(self, v):
        return Retained.items(self, v)

    def test_interfaces_are_values_with_stable_ids(self):
        self.assertEqual(self.rt.run('[stream.Replayable.id, stream.Seekable.id, stream.Retained.id]'),
                         ["std.stream:Replayable", "std.stream:Seekable", "std.stream:Retained"])

    def test_replayable_opens_the_same_items_each_time(self):
        v = self.go('do Extension { d <- interfaces.resolve(stream.Replayable, ref("Blob", "a")); '
                    'r1 <- d.open(); a <- stream.collect(r1); r2 <- d.open(); b <- stream.collect(r2); '
                    '<- Extension.pure([a, b]) }')
        self.assertEqual(v, [[1, 2, 3, 4], [1, 2, 3, 4]])
        self.assertEqual(self.log, [("blobs.open", "a"), ("blobs.open", "a")])

    def test_retained_bounds_tail_and_gaps(self):
        self.build.append(b"abcdef")
        self.build.append(b"ghijkl")                     # keeps the last 8: "efghijkl" from offset 4
        v = self.go('do Extension { d <- interfaces.resolve(stream.Retained, ref("Log", "build")); '
                    'b <- d.bounds(); r <- d.tail({offset: 0, follow: false}); xs <- stream.collect(r); '
                    '<- Extension.pure({bounds: b, items: xs}) }')
        self.assertEqual(v["bounds"], {"start": 4, "end": 12})
        self.assertEqual(self.items(v["items"]), [("gap", 0, 4), (4, b"efgh"), (8, b"ijkl")])

    def test_a_generic_consumer_works_on_every_seekable_provider(self):
        self.build.append(b"abcdef")
        self.assertEqual(self.go(f'({FROM})(ref("Blob", "a"), 2)'), [3, 4])
        self.assertEqual(self.go(f'({FROM})(ref("Blob", "a"), 10)'), [])
        v = self.go(f'({FROM})(ref("Log", "build"), 2)')            # implemented by logseek, not builds
        self.assertEqual(self.items(v), [(2, b"cdef")])
        self.assertEqual(self.log, [("blobs.open_at", "a", 2), ("blobs.open_at", "a", 10),
                                    ("logseek.seek", "build", 2)])

    def test_resolving_is_not_authorization(self):
        self.ctx.set_policy(self.rt.run('r => if any(r.resources, x => x.ref == "hidden") then auth.deny '
                                        'else auth.allow'))
        f = self.fault('do Extension { d <- interfaces.resolve(stream.Replayable, ref("Blob", "hidden")); '
                       'r <- d.open(); <- stream.collect(r) }')
        self.assertEqual(f.code, "denied")
        self.assertEqual(self.fault(f'({FROM})(ref("Blob", "hidden"), 0)').code, "denied")
        self.assertEqual(self.log, [])                  # the provider never opened it

    def test_a_type_without_the_interface_has_no_implementation(self):
        f = self.fault('interfaces.resolve(stream.Retained, ref("Blob", "a"))')
        self.assertEqual(f.code, "no_implementation")

    def test_resolving_an_interface_value_checks_its_shape(self):
        # coreutils: a provider implementing an interface with the wrong types used to be found only when a consumer
        # tripped over its result, far away (findings/consumers.md); the std shapes of no-argument operations were
        # also written Fn<[], R> (one argument, an empty tuple), unnoticed because nothing checked them
        p = Provider("org.example.badseek", namespace="badseek")
        p.resource_type("Tape")

        @p.effect(input="{of: Ref<Tape>}", output="Any", authorization={"action": "read", "target": "of"})
        def rewind(ctx, of):
            return ListReader([1])

        @p.effect(input="{of: Ref<Tape>}", output="Int", authorization={"action": "read", "target": "of"})
        def size(ctx, of):
            return 3
        p.implements("Tape", "std.stream:Seekable", {"open_at": "rewind"})       # no offset
        p.implements("Tape", "std.stream:Replayable", {"open": "size"})          # not a reader
        self.rt.register(p)
        f = self.fault('do Extension { d <- interfaces.resolve(stream.Seekable, ref("Tape", "t")); '
                       '<- d.open_at({offset: 1}) }')
        self.assertEqual(f.code, "contract")                                    # at the call: rewind has no offset
        self.assertEqual(self.log, [])
        p2 = Provider("org.example.half", namespace="half")
        p2.resource_type("Half")
        p2.effect("bounds", input="{of: Ref<Half>}", output="Any",
                  authorization={"action": "read", "target": "of"})(lambda ctx, of: {"start": 0, "end": 0})
        p2.implements("Half", "std.stream:Retained", {"bounds": "bounds"})      # tail missing
        self.rt.register(p2)
        f = self.fault('interfaces.resolve(stream.Retained, ref("Half", "h"))')
        self.assertEqual(f.code, "contract")                                    # at once: an operation is missing
        self.assertIn("std.stream:Retained for Half", f.message)
        # commands are called with one record: the shape's one-record operations accept them
        self.assertEqual(self.go(f'({FROM})(ref("Blob", "a"), 3)'), [4])
        self.assertEqual(self.go('do Extension { d <- interfaces.resolve("std.stream:Replayable", ref("Tape", "t")); '
                                 '<- d.open() }'), 3)                          # by id: unchecked, as before
        f = self.fault('do Extension { d <- interfaces.resolve(interfaces.interface("std.stream:Replayable", '
                       'T => {open: Fn([], Extension<Str>)}), ref("Tape", "t")); <- d.open() }')
        self.assertEqual(f.code, "contract")
        self.assertIn("std.stream:Replayable for Tape.open: result", f.message)
        # the std shapes accept the std providers' (correct) implementations
        self.assertEqual(self.go('do Extension { d <- interfaces.resolve(stream.Replayable, ref("Blob", "a")); '
                                 'r <- d.open(); <- stream.collect(r) }'), [1, 2, 3, 4])
        self.build.append(b"ab")
        v = self.go('do Extension { d <- interfaces.resolve(stream.Retained, ref("Log", "build")); <- d.bounds() }')
        self.assertEqual(v, {"start": 0, "end": 2})

    def test_an_implementation_may_have_more_operations_than_the_shape(self):
        # the interface world is open: only a missing operation is a fault. Checking against the shape's closed
        # record type refused an implementation registered with an extra operation
        p = Provider("org.example.tapes", namespace="tapes")
        p.resource_type("Tape")
        auth = {"action": "read", "target": "of"}
        p.effect("opn", input="{of: Ref<Tape>}", output="Any", authorization=auth)(lambda ctx, of: ListReader([7, 8]))
        p.effect("size", input="{of: Ref<Tape>}", output="Int", authorization=auth)(lambda ctx, of: 2)
        p.implements("Tape", "std.stream:Replayable", {"open": "opn", "size": "size"})
        self.rt.register(p)
        self.assertEqual(self.go('do Extension { d <- interfaces.resolve(stream.Replayable, ref("Tape", "t")); '
                                 'r <- d.open(); xs <- stream.collect(r); n <- d.size(); '
                                 '<- Extension.pure([xs, n]) }'), [[7, 8], 2])       # the extra one is kept
        # the shape's own operations are still checked: missing, or of the wrong type
        f = self.fault('interfaces.resolve(interfaces.interface("std.stream:Replayable", '
                       'T => {open: Fn([], Extension<Any>), rewind: Fn([], Extension<Null>)}), ref("Tape", "t"))')
        self.assertEqual(f.code, "contract")
        f = self.fault('do Extension { d <- interfaces.resolve(interfaces.interface("std.stream:Replayable", '
                       'T => {size: Fn([], Extension<Str>)}), ref("Tape", "t")); <- d.size() }')
        self.assertEqual(f.code, "contract")
        self.assertIn("std.stream:Replayable for Tape.size: result", f.message)


class Discovery(World):
    """interfaces.discover judges the operations the arguments apply to, not the whole interface."""

    def setUp(self):
        super().setUp()
        self.calls = []
        p = Provider("org.example.labels", namespace="labels")
        p.resource_type("Label")

        @p.effect(input="{tag: Str}", output="List<Any>", authorization={"action": "labels.read"}, domain=True)
        def find(ctx, tag):
            self.calls.append(("find", tag))
            return [tag]

        @p.effect(input="{of: Ref<Label>, tag: Str}", output="Null", authorization={"action": "labels.write",
                                                                                    "target": "of"})
        def add(ctx, of, tag):
            self.calls.append(("add", of.ref))
        p.implements("Label", "tags:Taggable", {"find": "find", "add": "add"})
        self.rt.register(p)
        self.ctx.set_policy(self.rt.run('r => if r.action == "labels.write" then auth.deny else auth.allow'))

    def test_an_operation_needing_a_target_doesnt_hide_a_search(self):
        v = self.go('do Extension { ds <- interfaces.discover("tags:Taggable", {tag: "x"}); '
                    'rs <- traverse(ds, d => d.find({tag: "x"}), Extension); <- Extension.pure(rs) }')
        self.assertEqual(v, [["x"]])                      # was []: add({of, tag}) doesn't apply to {tag}
        self.assertEqual(self.calls, [("find", "x")])

    def test_a_refused_operation_that_applies_still_hides_it(self):
        v = self.go('interfaces.discover("tags:Taggable", {of: ref("Label", "a"), tag: "x"})')
        self.assertEqual(v, [])                           # add applies to these and is denied
        self.assertEqual(self.go('interfaces.discover("tags:Taggable", {nothing: 1})'), [])   # nothing applies
        self.assertEqual(self.calls, [])

    def test_the_other_operations_are_still_decided_when_called(self):
        f = self.fault('do Extension { ds <- interfaces.discover("tags:Taggable", {tag: "x"}); '
                       '<- ds[0].add({of: ref("Label", "a"), tag: "x"}) }')
        self.assertEqual(f.code, "denied")
        self.assertEqual(self.calls, [])


class NoExistenceOracle(World):
    """A refused client can't tell a valid reference from an invalid one: not by the fault, not through discover."""

    def setUp(self):
        super().setUp()
        docs = {"/public/a", "/secret/plan-x"}
        p = Provider("org.example.docs", namespace="docs")

        def canon(path):
            if path not in docs:
                raise ValueError("no such document")
            return path
        p.resource_type("Doc", canonicalize=canon)

        @p.effect(input="{of: Ref<Doc>}", output="List<Any>", authorization={"action": "docs.search"}, domain=True)
        def related(ctx, of):
            return []

        @p.effect(input="{of: Ref<Doc>}", output="Str", authorization={"action": "docs.read", "target": "of"})
        def get(ctx, of):
            return of.ref
        p.implements("Doc", "std:Similar", {"related": "related", "get": "get"})
        self.rt.register(p)
        self.ctx.set_policy(self.rt.run(
            'r => if r.action == "docs.read" then (if all(r.resources, x => x.ref == "/public/a") then auth.allow '
            'else auth.deny) else auth.allow'))

    def test_the_fault_is_the_same(self):
        faults = [self.fault(f'docs.get({{of: ref("Doc", "{p}")}})') for p in ("/secret/plan-x", "/secret/plan-y")]
        self.assertEqual([(f.code, f.message) for f in faults], [(faults[0].code, faults[0].message)] * 2)
        self.assertEqual(self.go('docs.get({of: ref("Doc", "/public/a")})'), "/public/a")

    def test_the_fault_is_the_same_under_ask(self):
        self.ctx.set_policy(self.rt.run("_ => auth.ask"))           # 'needs elevation' would say plan-x exists
        faults = [self.fault(f'docs.get({{of: ref("Doc", "{p}")}})') for p in ("/secret/plan-x", "/secret/plan-y")]
        self.assertEqual(faults[0].message, faults[1].message)

    def test_discover_says_the_same(self):
        for p in ("/secret/plan-x", "/secret/plan-y"):        # plan-y was offered: it doesn't exist
            self.assertEqual(self.go(f'interfaces.discover("std:Similar", {{of: ref("Doc", "{p}")}})'), [], p)
        self.assertEqual(len(self.go('interfaces.discover("std:Similar", {of: ref("Doc", "/public/a")})')), 1)


class Review1(World):
    """The first review of the extension library: regressions."""

    def arun(self, src, ctx=None):
        return asyncio.run(self.rt.execute_async(self.rt.run(src), context=ctx or self.ctx))

    def test_1_effects_see_computations_inside_arguments(self):
        enc = {"lisse": 1, "value": {"$extension": ["sudo", {"$extension": ["invoke", "watch.first_change", {
            "a": {"$extension": ["pure", 1]}, "b": {"$extension": ["pure", 2]}}]}]}}
        m = self.rt.decode(enc)
        self.assertTrue(self.rt.inspect(m)["dynamic"])
        self.arun_m(m)
        self.assertTrue(self.approvals[0]["effects"]["dynamic"])      # the approver is told it can do more

    def arun_m(self, m):
        return asyncio.run(self.rt.execute_async(m, context=self.ctx))

    def test_3_revocation_stops_a_waiting_read(self):
        log = lisse.RetainedLog()
        p = Provider("org.example.tail", namespace="tail")

        @p.effect(output="Any", authorization={"action": "log.read"})
        def open(ctx):
            return log.reader(0, True)
        self.rt.register(p)

        async def scenario():
            m = self.rt.run('do Extension { r <- tail.open({}); <- r.read() }')
            task = asyncio.ensure_future(self.rt.execute_async(m, context=self.ctx))
            await asyncio.sleep(0.02)
            self.ctx.set_policy(self.rt.run('auth.deny_all'))
            log.append(b"secret")
            return await task
        with self.assertRaises(Fault) as cm:
            asyncio.run(scenario())
        self.assertEqual(cm.exception.code, "denied")

    def _pipe_world(self, log):
        got = []

        class Sink(Writer):
            def write(self, item):
                got.append(item)
        p = Provider("org.example.pipe2", namespace="pipe2")

        @p.effect(output="Any")
        def source(ctx):
            return log.reader(0, True)

        @p.effect(output="Any")
        def sink(ctx):
            return Sink()
        self.rt.register(p)
        return got

    def test_4_copy_from_a_following_reader_waits_instead_of_spinning(self):
        log = lisse.RetainedLog()
        log.append(b"ab")
        got = self._pipe_world(log)
        src = 'do Extension { a <- pipe2.source({}); b <- pipe2.sink({}); <- stream.copy(a, b) }'
        polls = [0]

        def cap():                                   # the old code spun: fail instead of hanging
            polls[0] += 1
            if polls[0] > 5000:
                raise Fault("cancelled", "spun")
        self.rt.poll = self.rt.machine.poll = cap
        self.assertEqual(self.fault(src).code, "unsupported")         # sync: refused, not spun
        self.rt.poll = self.rt.machine.poll = None

        async def scenario():
            task = asyncio.ensure_future(self.rt.execute_async(self.rt.run(src), context=self.ctx))
            await asyncio.sleep(0.02)
            log.append(b"cd")
            await asyncio.sleep(0.02)
            log.close()
            return await task
        got.clear()
        self.assertEqual(asyncio.run(scenario()), 2)
        self.assertEqual([x["data"] for x in got], [b"ab", b"cd"])    # bytes, never Lisse Bytes or coroutines

    def test_5_live_handles_end_with_their_execution(self):
        cell = Cell("secret")
        p = Provider("org.example.w", namespace="w")

        @p.effect(output="Any")
        def get(ctx):
            return cell
        self.rt.register(p)
        w = self.go('w.get({})')
        guest = self.rt.create_context("guest", "auth.allow_all")
        with self.assertRaises(Fault) as cm:
            self.rt.execute(self.rt.call(self.rt.run('watch.snapshot'), w), context=guest)
        self.assertEqual(cm.exception.code, "closed")

    def test_6_restrictions_never_run_past_the_contexts_refusal(self):
        polls = [0]

        def poll():
            polls[0] += 1
        rt = lisse.Runtime(poll=poll)
        rt.register(files_provider(dict(self.tree), []))
        ctx = rt.create_context("agent", lambda r: "ask")
        m = rt.run('extension.restrict(r => reduce(range(300000), 0, (a, x) => a + x) > 0 && true ? auth.allow : '
                   'auth.allow, files.read({of: ref("File", "/public/a.md")}))'.replace(
                       ' && true ? auth.allow : auth.allow', ' && true'))
        polls[0] = 0
        with self.assertRaises(Fault):
            rt.execute(m, context=ctx)
        self.assertLess(polls[0], 50)

    def test_7_restrict_applies_to_handles_obtained_before_it(self):
        f = self.fault('do Extension { r <- files.open({of: ref("File", "/public/b.md")}); '
                       '<- extension.restrict(auth.deny_all, r.read()) }')
        self.assertEqual(f.code, "denied")

    def test_8_fatal_codes_and_handle_confusion_are_not_forgeable(self):
        m = self.rt.decode({"lisse": 1, "value": {"$extension": ["attempt", {"$extension": [
            "invoke", "async.fail", {"error": {"code": "internal", "message": "x"}}]}]}})
        v = self.rt.execute(m, context=self.ctx)
        self.assertEqual((v.tag, v.value["code"]), ("err", "failed"))
        v = self.go('do Extension { r <- files.open({of: ref("File", "/public/b.md")}); '
                    '<- attempt(stream.writer_of(r.handle).write(1)) }')
        self.assertEqual((v.tag, v.value["code"]), ("err", "type"))

        class Broken(Reader):
            def read(self):
                raise OSError("disk")
        p = Provider("org.example.broken2", namespace="broken2")

        @p.effect(output="Any")
        def open(ctx):
            return Broken()
        self.rt.register(p)
        v = self.go('do Extension { r <- broken2.open({}); <- attempt(r.read()) }')
        self.assertEqual((v.tag, v.value["code"]), ("err", "failed"))

    def test_10_all_fails_fast(self):
        import time
        t = time.time()
        with self.assertRaises(Fault) as cm:
            self.arun('async.all([Extension.flat_map(async.sleep(3), _ => Extension.pure(1)), '
                      'files.read({of: ref("File", "/public/nope")})])')
        self.assertEqual(cm.exception.code, "not_found")
        self.assertLess(time.time() - t, 1.5)

    def test_wire_records_never_read_as_markers(self):
        from lisse.sdk import to_wire, from_wire
        for v in ({"$ref": {"type": "Secret", "ref": "/etc/shadow"}}, {"$bytes": "AA=="}, {"$tag": "x"},
                  {"$record": {}}):
            back = from_wire(to_wire(v))
            self.assertEqual(back, v)
            self.assertIs(type(back), dict)


class Review2(World):
    """The second review of the extension library: regressions."""

    def arun(self, src):
        return asyncio.run(self.rt.execute_async(self.rt.run(src), context=self.ctx))

    def sink_world(self, events, fail_close=False):
        class Src(Reader):
            def __init__(self):
                self.items = [b"a", b"b"]

            def read(self):
                return self.items.pop(0) if self.items else END

            def close(self):
                events.append("src.close")
                if fail_close:
                    raise OSError("close failed")

        class Sink(Writer):
            def write(self, item):
                events.append(item)

            def close(self):
                events.append("sink.close")
        p = Provider("org.example.sw", namespace="sw")

        @p.effect(output="Any")
        def source(ctx):
            return Src()

        @p.effect(output="Any")
        def sink(ctx):
            return Sink()
        self.rt.register(p)

    def test_4_deep_items_and_bytes_anywhere(self):
        events = []
        self.sink_world(events)
        v = self.go('do Extension { w <- sw.sink({}); <- attempt(w.write(reduce(range(5000), {}, (a, i) => {x: a}))) }')
        self.assertEqual(v.tag, "ok")
        self.go('do Extension { w <- sw.sink({}); _ <- w.write([bytes.from_text("a")]); '
                '<- w.write(some(bytes.from_text("b"))) }')
        written = [e for e in events if e != "sink.close"]
        self.assertEqual(written[-2], [b"a"])
        self.assertEqual(written[-1].value, b"b")

    def test_5_effects_is_linear(self):
        import time
        p = Provider("org.example.mailer", namespace="mailer")

        # Any: a List<Str> contract would check the shared list once per call (the test's cost, not effects')
        @p.effect(input="{to: Any}", output="Null")
        def send(ctx, to):
            return None
        self.rt.register(p)
        m = self.rt.run('let xs = map(range(6000), str); extension.sudo(Extension.sequence(map(range(6000), '
                        '_ => mailer.send({to: xs}))))')
        t = time.time()
        self.rt.inspect(m)
        self.assertLess(time.time() - t, 1.0)

    def test_6_a_cancelled_all_cancels_its_tasks(self):
        # the computation goes on after the timeout: the write must not happen meanwhile
        v = self.arun('do Extension { r <- attempt(async.timeout(async.all([Extension.flat_map(async.sleep(0.2), '
                      '_ => files.read({of: ref("File", "/public/a.md")}))]), 0.05)); '
                      '_ <- async.sleep(0.4); <- Extension.pure(r) }')
        self.assertEqual(v.value["code"], "timeout")
        self.assertEqual(self.log, [])                  # the late read never ran

    def test_7_copy_closes_the_sink_even_if_the_source_fails_to_close(self):
        events = []
        self.sink_world(events, fail_close=True)
        v = self.go('do Extension { a <- sw.source({}); b <- sw.sink({}); <- attempt(stream.copy(a, b)) }')
        self.assertEqual(v.value["code"], "failed")
        self.assertIn("sink.close", events)


class Review3(World):
    """The review of the JavaScript port: scenarios no test covered (in both runtimes, tests/test_js_extension.py)."""

    WRITE_LATER = ('async.spawn(Extension.flat_map(async.sleep(0.05), _ => files.write({of: ref("File", "/public/x"), '
                   'text: "1"})))')

    def arun(self, src, ctx=None):
        return asyncio.run(self.rt.execute_async(self.rt.run(src), context=ctx or self.ctx))

    def test_spawned_tasks_keep_the_restrictions(self):
        v = self.arun('do Extension { t <- extension.restrict(auth.deny_all, async.spawn(files.read({of: ref("File", '
                      '"/public/a.md")}))); <- attempt(async.await(t.promise)) }')
        self.assertEqual((v.tag, v.value["code"]), ("err", "denied"))
        self.assertEqual(self.log, [])

    def test_a_scope_ends_when_a_fault_leaves_it(self):
        v = self.arun('do Extension { r <- attempt(extension.sudo(do Extension { t <- ' + self.WRITE_LATER + '; '
                      '_ <- files.read({of: ref("File", "/private/c.md")}); <- Extension.pure(t) })); '
                      '_ <- async.sleep(0.15); <- Extension.pure(match r { ok(_) => "ok", err(e) => e.code }) }')
        self.assertEqual(v, "denied")
        self.assertNotIn("/public/x", self.tree)            # the task outlived the scope: not elevated

    def test_a_scope_ends_when_its_computation_is_cancelled(self):
        v = self.arun('do Extension { r <- async.race([extension.sudo(do Extension { t <- ' + self.WRITE_LATER + '; '
                      '<- async.sleep(5) }), Extension.pure(2)]); _ <- async.sleep(0.15); <- Extension.pure(r) }')
        self.assertEqual(v, 2)
        self.assertNotIn("/public/x", self.tree)

    def test_a_domain_operation_never_counts_ask_as_allowed(self):
        ctx = self.rt.create_context("agent", 'r => if r.action == "content.read" && any(r.resources, x => '
                                     'starts_with(x.ref, "/private/")) then auth.ask else auth.allow',
                                     approve=lambda r: True)
        v = self.rt.execute(self.rt.run('files.search({query: "research"})'), context=ctx)
        self.assertEqual([r["title"] for r in v], ["/public/a.md"])
        self.assertNotIn(("files.search.open", "/private/c.md"), self.log)
        v = self.rt.execute(self.rt.run('extension.sudo(files.search({query: "research"}))'), context=ctx)
        self.assertEqual([r["title"] for r in v], ["/private/c.md", "/public/a.md"])

    def test_copy_is_decided_again_between_read_and_write(self):
        got = []
        rt, ctx = self.rt, self.ctx

        class Src(Reader):
            def __init__(self):
                self.items = [b"a", b"b", b"c"]

            def read(self):
                x = self.items.pop(0) if self.items else END
                if x == b"b":
                    ctx.set_policy(rt.run("auth.deny_all"))      # revoked while the item is in flight
                return x

        class Sink(Writer):
            def write(self, item):
                got.append(item)
        p = Provider("org.example.mid", namespace="mid")
        p.effect("source", output="Any")(lambda c: Src())
        p.effect("sink", output="Any")(lambda c: Sink())
        rt.register(p)
        src = 'do Extension { a <- mid.source({}); b <- mid.sink({}); <- stream.copy(a, b) }'
        self.assertEqual(self.fault(src).code, "denied")
        self.assertEqual(got, [b"a"])
        got.clear()
        ctx.set_policy(rt.run(POLICY))
        with self.assertRaises(Fault) as cm:                     # the asynchronous copy too
            self.arun(src)
        self.assertEqual(cm.exception.code, "denied")
        self.assertEqual(got, [b"a"])


if __name__ == "__main__":
    unittest.main()
