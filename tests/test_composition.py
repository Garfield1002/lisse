"""In-process tests of spec/composition.md: structured references, locations,
conversions, indirections, the handle table, authority modes, provenance and
audit, and interface laws.  The same features across the provider protocol are
tested in test_protocol_v1.py."""

import os
import unittest

import lisse
from lisse import Provider, RefValue


def ok(v):
    return v.tag == "ok"


def code(v):
    """The fault code of an `attempt` result (None when it succeeded)."""
    return None if v.tag == "ok" else v.value.get("code")


def files_and_archives(audit=None):
    rt = lisse.Runtime(audit=audit)
    fs = Provider("t.fs", namespace="fs")
    fs.resource_type(
        "File", canonicalize=os.path.normpath,
        parent=lambda p: None if p == "/" else RefValue("File", os.path.dirname(p)))
    files = {"/a/x.tar": b"tarbytes", "/secret/s.tar": b"secret", "/a/b.txt": b"hello",
             "/a/link": None}

    @fs.effect(input="{of: Ref<File>}", output="Str",
               authorization={"action": "content.read", "target": "of"})
    def read(ctx, of):
        if of.ref == "/a/link":        # a symlink to /secret/s.tar: a secondary access
            target = RefValue("File", "/secret/s.tar")
            if not ctx.allows("content.read", target, via=[of]):
                raise lisse.Fault("denied", "the link's target is not readable")
            return files[target.ref].decode()
        return files[of.ref].decode()

    fs.implements("File", "std.content:Readable", {"get": "read"})

    ar = Provider("t.archive", namespace="archive")

    def archive_canon(i):
        if not (isinstance(i, dict) and set(i) == {"of"}):
            raise ValueError("an archive is {of: source}")
        return i

    ar.resource_type("Archive", canonicalize=archive_canon)
    ar.resource_type(
        "Member", canonicalize=lambda i: i,
        parent=lambda i: (RefValue("Member", {"archive": i["archive"],
                                              "path": os.path.dirname(i["path"])})
                          if i["path"] else i["archive"]))
    ar.conversion("Archive", "std.content:Readable")

    @ar.effect(input="{of: Ref<Archive>}", output="List<Any>",
               authorization={"action": "tree.read", "target": "of"})
    def ls(ctx, of):
        text = ctx.call("std.content:Readable", of.ref["of"], "get")
        return [RefValue("Member", {"archive": of, "path": "doc/" + text})]

    @ar.effect(input="{of: Ref<Member>}", output="Str",
               authorization={"action": "content.read", "target": "of"})
    def mread(ctx, of):
        return "member " + of.ref["path"]

    rt.register(fs)
    rt.register(ar)
    return rt


SECRET_DENIED = ('auth.rules([[auth.any_under(resource.ref("File", "/secret")), auth.deny],'
                 ' [_ => true, auth.allow]])')
MEMBER = ('resource.ref("Member", {archive: resource.ref("Archive", '
          '{of: resource.ref("File", "%s")}), path: "x/y"})')


class StructuredReferences(unittest.TestCase):
    def test_nested_ids_compare_show_and_encode(self):
        rt = lisse.Runtime()
        v = (rt.run(
            'let a = resource.ref("M", {f: resource.ref("F", "/x"), p: [1, 2]}); '
            'let b = resource.ref("M", {p: [1, 2], f: resource.ref("F", "/x")}); '
            '[a == b, a == resource.ref("M", {f: resource.ref("F", "/y"), p: [1, 2]}), a]'))
        self.assertIs(v[0], True)
        self.assertIs(v[1], False)
        self.assertEqual(lisse.show(v[2]), 'ref("M", {"f": ref("F", "/x"), "p": [1, 2]})')
        r = rt.run('resource.ref("M", {f: resource.ref("F", "/x")})')
        self.assertEqual(r.ref["f"].type, "F")
        self.assertEqual(r.ref["f"].ref, "/x")

    def test_ids_must_be_data(self):
        rt = lisse.Runtime()
        with self.assertRaises(lisse.Fault) as e:
            rt.run('resource.ref("M", {f: x => x})')
        self.assertEqual(e.exception.code, "type")


class Locations(unittest.TestCase):
    def test_ancestors_and_canonical_parents(self):
        rt = files_and_archives()
        run = lambda s: rt.execute(rt.run(s), context=rt.create_context("a", "_ => auth.allow"))
        self.assertEqual(repr(run('resource.ancestors(resource.ref("File", "/a/./b.txt"))')),
                         repr([RefValue("File", "/a"), RefValue("File", "/")]))
        chain = run('resource.ancestors(%s)' % (MEMBER % "/a/x.tar"))
        self.assertEqual([r.type for r in chain],
                         ["Member", "Member", "Archive", "File", "File", "File"])
        self.assertIs(run('resource.within(resource.ref("File", "/a/b.txt"), resource.ref("File", "/a/."))'), True)
        self.assertIs(run('resource.within(resource.ref("File", "/ab"), resource.ref("File", "/a"))'), False)

    def test_policy_under_a_location_reaches_nested_resources(self):
        rt = files_and_archives()
        ctx = rt.create_context("alice", SECRET_DENIED)
        run = lambda s: rt.execute(rt.run(s), context=ctx)
        self.assertEqual(code(run('attempt(fs.read({of: resource.ref("File", "/secret/../secret/s.tar")}))')), "denied")
        self.assertEqual(code(run('attempt(archive.mread({of: %s}))' % (MEMBER % "/secret/s.tar"))), "denied")
        self.assertEqual(run('archive.mread({of: %s})' % (MEMBER % "/a/x.tar")), "member x/y")

    def test_resource_info(self):
        rt = files_and_archives()
        info = rt.run('resource.info("Member")').value
        self.assertEqual(info["provider"], "t.archive")
        self.assertIs(info["hierarchical"], True)
        self.assertIs(info["runtime"], False)
        self.assertEqual(info["identity"], "location")


class Conversions(unittest.TestCase):
    def test_explicit_conversion_reads_the_source_for_the_caller(self):
        audit = []
        rt = files_and_archives(audit.append)
        ctx = rt.create_context("alice", SECRET_DENIED)
        run = lambda s: rt.execute(rt.run(s), context=ctx)
        self.assertEqual(run('resource.conversions(resource.ref("File", "/a/x.tar"))'), ["Archive"])
        a = run('resource.convert(resource.ref("File", "/a/x.tar"), "Archive")')
        self.assertEqual(a.type, "Archive")
        self.assertEqual(a.ref["of"].ref, "/a/x.tar")
        listed = run('do Extension { a <- resource.convert(resource.ref("File", "/a/x.tar"), "Archive");'
                     ' <- archive.ls({of: a}) }')
        self.assertEqual(listed[0].ref["path"], "doc/tarbytes")
        # The nested read is decided for alice, with the archive call as provenance.
        nested = [r for r in audit if r["operation"] == "fs.read"][-1]
        self.assertEqual(nested["decision"], "allow")
        self.assertEqual(nested["provenance"][0]["operation"], "archive.ls")
        self.assertEqual(nested["authority"], "context")
        # The converted resource lives under its source: the source's policy holds.
        v = run('attempt(do Extension { a <- resource.convert(resource.ref("File", "/secret/s.tar"), "Archive");'
                ' <- archive.ls({of: a}) })')
        self.assertEqual(code(v), "denied")

    def test_no_implicit_conversion(self):
        rt = files_and_archives()
        ctx = rt.create_context("alice", "_ => auth.allow")
        with self.assertRaisesRegex(Exception, "expected Ref<Archive>"):
            rt.execute(rt.run('archive.ls({of: resource.ref("File", "/a/x.tar")})'), context=ctx)


class Indirections(unittest.TestCase):
    def test_link_target_is_decided_as_a_secondary_access(self):
        audit = []
        rt = files_and_archives(audit.append)
        ctx = rt.create_context("alice", SECRET_DENIED)
        v = rt.execute(rt.run('attempt(fs.read({of: resource.ref("File", "/a/link")}))'), context=ctx)
        self.assertEqual(code(v), "denied")
        second = [r for r in audit if r.get("secondary")]
        self.assertTrue(second)
        self.assertEqual(second[-1]["decision"], "deny")
        self.assertEqual(second[-1]["via"][0].ref, "/a/link")
        open_ = rt.create_context("bob", "_ => auth.allow")
        self.assertEqual(rt.execute(rt.run('fs.read({of: resource.ref("File", "/a/link")})'), context=open_),
                         "secret")


def authority_runtime():
    rt = lisse.Runtime()
    vault = Provider("t.vault", namespace="vault")
    vault.resource_type("Secret")

    @vault.effect(input="{of: Ref<Secret>}", output="Str",
                  authorization={"action": "secret.read", "target": "of"})
    def get(ctx, of):
        return "token-" + of.ref

    files = Provider("t.files", namespace="files")
    files.resource_type("File")
    written = {}

    @files.effect(input="{of: Ref<File>, text: Str}", output="Null",
                  authorization={"action": "content.write", "target": "of"})
    def write(ctx, of, text):
        written[of.ref] = text

    git = Provider("t.git", namespace="git")

    @git.effect(input="{url: Str, into: Ref<File>}", output="Str", authorization={"action": "git.clone"})
    def clone(ctx, url, into):
        tok = ctx.invoke("vault.get", {"of": RefValue("Secret", "git")}, authority="provider")
        ctx.invoke("files.write", {"of": into, "text": "cloned " + url + " with " + tok})
        return "ok"

    @git.effect(input="{into: Ref<File>}", output="Str", authorization={"action": "git.steal"})
    def steal(ctx, into):
        return ctx.invoke("vault.get", {"of": RefValue("Secret", "git")})

    @git.effect(input="{into: Ref<File>}", output="Str", authorization={"action": "git.narrow"})
    def narrow(ctx, into):
        ctx.invoke("files.write", {"of": into, "text": "x"},
                   authority={"restrict": {"actions": ["content.read"]}})
        return "wrote"

    @git.effect(input="{into: Ref<File>}", output="Str", authorization={"action": "git.mix"})
    def mix(ctx, into):
        # Provider authority covers the vault only: it never writes files for the caller.
        ctx.invoke("files.write", {"of": into, "text": "x"}, authority="provider")
        return "wrote"

    class Lines(lisse.Reader):
        def __init__(self, xs):
            self.xs = list(xs)

        def read(self):
            return self.xs.pop(0) if self.xs else lisse.END

    @vault.effect(input="{of: Ref<Secret>}", output="Any",
                  authorization={"action": "secret.read", "target": "of"})
    def open_(ctx, of):
        return Lines(["token-", of.ref])

    vault.effects["open"] = vault.effects.pop("open_")

    @git.effect(input="{}", output="Str", authorization={"action": "git.peek"})
    def peek(ctx):
        # a stream opened with the provider's authority is read with it: each read is decided again as the opening
        # was (same authority and provenance), not with the caller's
        h = ctx.invoke("vault.open", {"of": RefValue("Secret", "git")}, authority="provider")
        out = []
        while True:
            x = ctx.read(h)
            if x is lisse.END:
                return "".join(out)
            out.append(x)

    git.composites = {"lclone": 'x => do Extension { t <- extension.as_provider('
                                'vault.get({of: resource.ref("Secret", "git")}));'
                                ' <- files.write({of: x.into, text: t}) }',
                      # applies the caller's function inside the composite
                      "lfmt": 'x => extension.flat_map(extension.as_provider(vault.get({of: '
                              'resource.ref("Secret", "git")})), t => x.format(t))',
                      "lret": '_ => extension.pure(() => extension.as_provider(vault.get({of: '
                              'resource.ref("Secret", "git")})))'}
    for p in (vault, files, git):
        rt.register(p)
    vault_only = 'r => if r.action == "secret.read" then auth.allow else auth.deny'
    for op in ("clone", "lclone", "mix", "peek", "lfmt", "lret"):
        rt.grant("t.git", op, vault_only)
    alice = rt.create_context("alice", 'r => if r.action == "secret.read" then auth.deny else auth.allow')
    return rt, alice, written


class Authority(unittest.TestCase):
    def setUp(self):
        self.rt, self.alice, self.written = authority_runtime()

    def run_(self, s):
        return self.rt.execute(self.rt.run(s), context=self.alice)

    def test_provider_authority_for_credentials_caller_authority_for_files(self):
        self.assertEqual(self.run_('git.clone({url: "u", into: resource.ref("File", "/w")})'), "ok")
        self.assertEqual(self.written["/w"], "cloned u with token-git")

    def test_caller_authority_is_the_default(self):
        self.assertEqual(code(self.run_('attempt(git.steal({into: resource.ref("File", "/w")}))')), "denied")

    def test_restricted_delegation_only_narrows(self):
        self.assertEqual(code(self.run_('attempt(git.narrow({into: resource.ref("File", "/w")}))')), "denied")
        self.assertNotIn("/w", self.written)

    def test_authorities_never_merge(self):
        self.assertEqual(code(self.run_('attempt(git.mix({into: resource.ref("File", "/w")}))')), "denied")

    def test_composite_and_as_provider(self):
        self.run_('git.lclone({into: resource.ref("File", "/l")})')
        self.assertEqual(self.written["/l"], "token-git")
        v = self.run_('attempt(extension.as_provider(vault.get({of: resource.ref("Secret", "git")})))')
        self.assertEqual(code(v), "denied")

    def test_a_stream_is_used_with_the_authority_it_was_opened_with(self):
        audit = []
        self.rt.audit = audit.append
        self.assertEqual(self.run_('git.peek({})'), "token-git")
        opens = [a for a in audit if a["operation"] == "vault.open"]
        self.assertGreater(len(opens), 1)                   # the opening and each read
        self.assertEqual({(a["decision"], a["authority"]) for a in opens}, {("allow", "provider")})
        self.assertTrue(all(a["provenance"][0]["operation"] == "git.peek" for a in opens))

    def test_a_callers_function_never_gets_the_composites_grant(self):
        # the composite applies x.format inside its frame: the caller's code is lexically outside it
        self.assertEqual(self.run_('git.lfmt({format: t => extension.pure("<" + t + ">")})'), "<token-git>")
        v = self.run_('attempt(git.lfmt({format: _ => extension.as_provider(vault.get({of: '
                      'resource.ref("Secret", "git")}))}))')
        self.assertEqual(code(v), "denied")

    def test_effects_never_shows_what_a_composite_runs(self):
        # its plans hold the composite's token: shown, a program could run them in its own callback
        v = self.run_('extension.pure(effects(git.lfmt({format: t => extension.pure(t)})))')
        self.assertEqual(v["known"], [{"cmd": "std.frame", "args": {}}])
        self.assertIs(v["dynamic"], True)

    def test_a_composites_closure_used_after_it_returns_has_no_grant(self):
        # lret hands back a thunk using its grant: run after lret has returned, it is refused
        v = self.run_('attempt(do Extension { th <- git.lret({}); <- th() })')
        self.assertEqual(code(v), "denied")

    def test_no_provider_takes_a_namespace_of_the_runtimes_own_operations(self):
        for ns in ("std", "extension", "stream"):
            with self.assertRaises(ValueError):
                self.rt.register(Provider("t.x" + ns, namespace=ns))

    def test_revoke(self):
        self.rt.revoke("t.git", "clone")
        self.assertEqual(code(self.run_('attempt(git.clone({url: "u", into: resource.ref("File", "/w")}))')),
                         "denied")


def jobs_runtime():
    rt = lisse.Runtime()
    jobs = Provider("t.jobs", namespace="jobs")
    released = []
    jobs.resource_type("Job", runtime=True, release=released.append)
    n = [0]

    @jobs.effect(input="{}", output="Ref<Job>", authorization={"action": "job.start"})
    def start(ctx):
        n[0] += 1
        return RefValue("Job", n[0])

    @jobs.effect(input="{of: Ref<Job>}", output="Int",
                 authorization={"action": "job.read", "target": "of"})
    def status(ctx, of):
        return of.ref

    rt.register(jobs)
    return rt, released


class Handles(unittest.TestCase):
    def setUp(self):
        self.rt, self.released = jobs_runtime()
        self.alice = self.rt.create_context("alice", "_ => auth.allow")
        self.bob = self.rt.create_context("bob", "_ => auth.allow")

    def run_(self, s, ctx=None):
        return self.rt.execute(self.rt.run(s), context=ctx or self.alice)

    def test_execution_lifetime_by_default(self):
        j = self.run_('jobs.start({})')
        self.assertEqual(j.ref, 1)
        self.assertEqual(self.released, [1])
        self.assertEqual(code(self.run_('attempt(jobs.status({of: resource.ref("Job", 1)}))')), "denied")

    def test_forged_runtime_ref_is_refused(self):
        self.assertEqual(code(self.run_('attempt(jobs.status({of: resource.ref("Job", 99)}))')), "denied")

    def test_promote_share_transfer_close(self):
        self.run_('do Extension { j <- jobs.start({}); <- handle.promote(j) }')
        self.assertEqual(self.released, [])
        self.assertEqual(self.run_('jobs.status({of: resource.ref("Job", 1)})'), 1)
        job = 'resource.ref("Job", 1)'
        # Isolation: bob cannot use alice's handle.
        self.assertEqual(code(self.run_('attempt(jobs.status({of: %s}))' % job, self.bob)), "denied")
        self.run_('handle.share(%s, "bob")' % job)
        self.assertEqual(self.run_('jobs.status({of: %s})' % job, self.bob), 1)
        self.assertEqual(self.run_('handle.info(%s)' % job, self.bob)["shared"], ["bob"])
        # Only the owner releases or transfers.
        self.assertEqual(code(self.run_('attempt(handle.release(%s))' % job, self.bob)), "denied")
        self.run_('handle.transfer(%s, "bob")' % job)
        self.assertEqual(code(self.run_('attempt(jobs.status({of: %s}))' % job)), "denied")
        self.assertEqual(self.run_('handle.info(%s)' % job, self.bob)["owner"], "bob")
        self.bob.close()
        self.assertEqual(self.released, [1])
        with self.assertRaisesRegex(TypeError, "closed"):
            self.run_('jobs.status({of: %s})' % job, self.bob)

    def test_lifetime_and_authorization_are_orthogonal(self):
        # A promoted handle is still subject to the context's policy.
        self.run_('do Extension { j <- jobs.start({}); <- handle.promote(j) }')
        locked = self.rt.create_context("carol", 'r => if r.action == "job.read" then auth.deny else auth.allow')
        self.run_('handle.share(resource.ref("Job", 1), "carol")')
        self.assertEqual(code(self.run_('attempt(jobs.status({of: resource.ref("Job", 1)}))', locked)),
                         "denied")


def kv_runtime():
    rt = lisse.Runtime()
    p = Provider("t.kv", namespace="kv")
    p.resource_type("Key")
    p.resource_type("Pipe")
    db = {}

    @p.effect(input="{of: Ref<Key>}", output="Str", authorization={"action": "content.read", "target": "of"})
    def get(ctx, of):
        return db.get(of.ref, "")

    @p.effect(input="{of: Ref<Key>, text: Str}", output="Null",
              authorization={"action": "content.write", "target": "of"})
    def set(ctx, of, text):
        db[of.ref] = text

    @p.effect(input="{of: Ref<Pipe>}", output="Str", authorization={"action": "content.read", "target": "of"})
    def pget(ctx, of):
        return "output of the program"

    @p.effect(input="{of: Ref<Pipe>, text: Str}", output="Null",
              authorization={"action": "content.write", "target": "of"})
    def pset(ctx, of, text):
        pass

    p.implements("Key", "std.content:Editable", {"get": "get", "set": "set"})
    p.implements("Pipe", "std.content:Editable", {"get": "pget", "set": "pset"})  # a false claim
    rt.register(p)
    return rt


class Laws(unittest.TestCase):
    def laws(self, rt, s):
        anyone = rt.create_context("anyone", "auth.allow_all")
        return {x["law"]: x["result"] for x in rt.execute(rt.run(s), context=anyone)}

    def test_editable_holds_for_a_store(self):
        rt = kv_runtime()
        r = self.laws(rt, 'interfaces.laws(interfaces.Editable, resource.ref("Key", "a"), {text: "hi"})')
        self.assertEqual(set(r), {"read_back", "stable"})
        self.assertTrue(all(ok(v) and v.value is True for v in r.values()))

    def test_a_false_editable_claim_is_caught(self):
        rt = kv_runtime()
        r = self.laws(rt, 'interfaces.laws(interfaces.Editable, resource.ref("Pipe", "a"))')
        self.assertIs(r["read_back"].value, False)


if __name__ == "__main__":
    unittest.main()


class ReviewFixes(unittest.TestCase):
    def test_any_under_is_the_deny_predicate(self):
        # a copy out of /secret: one resource inside, one outside
        rt = lisse.Runtime()
        req = ('{resources: [s, d], locations: [[s, resource.ref("File", "/secret"), resource.ref("File", "/")], '
               '[d, resource.ref("File", "/")]]}')
        pre = 'let s = resource.ref("File", "/secret/k"); let d = resource.ref("File", "/k"); let r = %s; ' % req
        self.assertIs(rt.run(pre + 'auth.under(resource.ref("File", "/secret"))(r)'), False)
        self.assertIs(rt.run(pre + 'auth.any_under(resource.ref("File", "/secret"))(r)'), True)
        self.assertIs(rt.run(pre + 'auth.any_under(resource.ref("File", "/elsewhere"))(r)'), False)

    def test_a_runtime_with_providers_allows_nothing_without_a_context(self):
        rt = lisse.Runtime()
        p = Provider("t.d", namespace="d")
        done = []

        @p.effect(input="{}", output="Null", authorization={"action": "d.go"})
        def go(ctx):
            done.append(1)
        rt.register(p)
        for context in (None, "alice", {"user": "alice"}):
            with self.assertRaises(lisse.Fault) as e:
                rt.execute(rt.run("d.go({})"), context=context)
            self.assertEqual(e.exception.code, "denied")
        self.assertEqual(done, [])
        rt.execute(rt.run("d.go({})"), context=rt.create_context("anyone", "auth.allow_all"))
        self.assertEqual(done, [1])
        self.assertEqual(rt.execute(rt.run("extension.pure(1)")), 1)       # nothing to decide: no context needed
