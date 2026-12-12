"""The git provider (cu-git) driven from Lisse programs under real policies: canonical Commit and Entry references
(no client text reaches git's revision syntax), the generic consumers of lib/cu.lis on commits and blobs with no
glue, a git blob that is an archive (git + archive composed through cp), and the domain search, which reads nothing
the context may not read (the provider's own log of what it read)."""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_archive as ta  # noqa: E402  (build, loader, the blobs provider)
import lisse  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402

CU = ta.CU
GIT = os.path.join(CU, "target", "debug", "cu-git")
BIN_DATA = bytes((i * 7919) % 251 for i in range(300_000))
ENV = dict(os.environ, GIT_AUTHOR_NAME="Ada", GIT_AUTHOR_EMAIL="ada@example.com", GIT_COMMITTER_NAME="Ada",
           GIT_COMMITTER_EMAIL="ada@example.com", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def git(repo, *args, date="2024-01-01T00:00:00Z"):
    env = dict(ENV, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True, env=env).stdout


def write(repo, path, data):
    p = os.path.join(repo, path)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode())


def make_repo(d):
    repo = os.path.join(d, "repo")
    os.makedirs(repo)
    git(repo, "init", "-q", "-b", "main")
    write(repo, "README.md", "hello git\n")
    write(repo, "src/main.rs", 'fn main() {\n    println!("needle in code");\n}\n')
    write(repo, "docs/guide.md", "# Guide\n\nfind the needle here\n")
    write(repo, "secret/keys.txt", "needle: the secret key\n")
    write(repo, "weird *[name].txt", "a literal name\n")
    write(repo, "üñí.txt", "unicode name\n")
    write(repo, "bin.dat", BIN_DATA)
    os.symlink("README.md", os.path.join(repo, "link"))
    buf = os.path.join(d, "a.zip")
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("inside/hello.txt", "hello from a zip in git\n")
        z.writestr("inside/more.txt", "more\n")
    with open(buf, "rb") as f:
        write(repo, "archives/a.zip", f.read())
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first: the initial tree")
    git(repo, "tag", "v1.0")
    write(repo, "README.md", "hello git, again\n")
    git(repo, "commit", "-q", "-am", "second: a needle in a message", date="2024-01-02T00:00:00Z")
    git(repo, "branch", "feature")
    write(repo, "secret/keys.txt", "needle: rotated key\n")
    git(repo, "commit", "-q", "-am", "third: secret rotation needle", date="2024-01-03T00:00:00Z")
    shas = git(repo, "rev-list", "HEAD").split()
    return repo, {"head": shas[0], "second": shas[1], "first": shas[2]}


class Base(unittest.TestCase):
    policy = "auth.allow_all"

    @classmethod
    def setUpClass(cls):
        ta.build()
        cls.dir = tempfile.mkdtemp(prefix="cugit")
        cls.repo, cls.sha = make_repo(cls.dir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self.errlog = tempfile.TemporaryFile()
        self.alog = tempfile.TemporaryFile()
        self.rt = lisse.Runtime(modules=ta.loader)
        self.procs = [ProcessProvider([GIT, self.repo], stderr=self.errlog),
                      ProcessProvider([ta.BIN], stderr=self.alog)]
        for p in self.procs:
            self.rt.register(p)
        self.ctx = self.rt.create_context("alice", self.policy)

    def tearDown(self):
        for p in self.procs:
            p.close()
        self.errlog.close()
        self.alog.close()

    def stderr(self):
        self.errlog.seek(0)
        return self.errlog.read().decode()

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.ctx)

    def fault(self, src, ctx=None):
        with self.assertRaises(lisse.Fault) as c:
            self.go(src, ctx)
        return c.exception


def E(spec):
    return 'ref("Entry", %s)' % lisse.show(spec)


def C(spec):
    return 'ref("Commit", %s)' % lisse.show(spec)


class Canonical(Base):
    def test_policy_sees_hashes(self):
        seen = []
        self.ctx = self.rt.create_context("alice", lambda r: (seen.extend(x.ref for x in r["resources"]), "allow")[1])
        h, s1 = self.sha["head"], self.sha["first"]
        for spec, want in (("HEAD", h), ("main", h), ("refs/heads/main", h), ("v1.0", s1), ("refs/tags/v1.0", s1),
                           ("feature", self.sha["second"]), (h, h)):
            with self.subTest(spec):
                seen.clear()
                self.go(f'cu.stat({C(spec)})')
                self.assertEqual(seen, [want])
        seen.clear()
        self.go(f'cu.cat({E("HEAD:./docs//guide.md")})')
        self.assertEqual(seen[-1], f"{h}:docs/guide.md")

    def test_refused_without_reaching_git_revision_syntax(self):
        h = self.sha["head"]
        for bad in (h[:12], h.upper(), "HEAD^{/needle}", "HEAD~1", "HEAD^", "--all", "v1.0^{}", "@{-1}",
                    "main@{yesterday}", ":/needle", "nosuch", "a..b", "x.lock", "-v", ""):
            with self.subTest(bad):
                self.assertEqual(self.fault(f'cu.stat({C(bad)})').code, "denied")
        for bad in ("HEAD:../x", "HEAD:/abs", "HEAD", "HEAD^{/needle}:README.md", "nosuch:README.md", "HEAD:a\nb"):
            with self.subTest(bad):
                self.assertEqual(self.fault(f'cu.cat({E(bad)})').code, "denied")

    def test_a_hash_is_canonical_without_asking_git(self):
        # 40 hex digits are canonical as written (no existence oracle before the policy); the operation then finds
        # nothing
        ghost = "0" * 40
        self.assertEqual(self.fault(f'cu.stat({C(ghost)})').code, "not_found")
        self.assertEqual(self.fault(f'cu.cat({E(ghost + ":README.md")})').code, "not_found")


class GitCalls(Base):
    """Every git invocation, logged by a wrapper on PATH: canonicalizing a name does the same work whether it is a
    tag, a branch or nothing (no timing oracle for a refused client), and client text never reaches git's revision
    syntax."""

    def setUp(self):
        wrap = os.path.join(self.dir, "bin")
        os.makedirs(wrap, exist_ok=True)
        self.calls = os.path.join(self.dir, "calls.log")
        real = shutil.which("git")
        with open(os.path.join(wrap, "git"), "w") as f:
            f.write("#!/bin/sh\nprintf '%%s\\037' \"$@\" >> %s\necho >> %s\nexec %s \"$@\"\n"
                    % (self.calls, self.calls, real))
        os.chmod(os.path.join(wrap, "git"), 0o755)
        old = os.environ["PATH"]
        os.environ["PATH"] = wrap + os.pathsep + old
        try:
            super().setUp()
        finally:
            os.environ["PATH"] = old
        self.deny = self.rt.create_context("mallory", "auth.deny_all")

    def canon_calls(self, spec):
        open(self.calls, "w").close()
        self.assertEqual(self.fault(f'git.show({{of: {C(spec)}}})', ctx=self.deny).code, "denied")
        with open(self.calls) as f:
            return [l.split("\037")[:-1] for l in f.read().splitlines() if l]

    def test_same_work_for_tag_branch_or_nothing(self):
        shapes = {}
        for spec in ("v1.0", "main", "feature", "nosuch", "refs/tags/v1.0", "refs/heads/nosuch"):
            calls = self.canon_calls(spec)
            self.assertEqual(len(calls), 1, (spec, calls))
            shapes[spec] = [a for a in calls[0] if not a.startswith("refs/")]
        self.assertEqual(len({tuple(v) for v in shapes.values()}), 1, shapes)

    def test_client_text_never_reaches_revision_syntax(self):
        for spec in ("HEAD^{/needle}", "HEAD~1", ":/needle", "v1.0^{}", "main@{0}", "a..b", "x/.hidden", "x.lock/y"):
            self.assertEqual(self.canon_calls(spec), [], spec)
        self.assertEqual(self.canon_calls("0" * 40), [])       # a hash: canonical as written, no call
        calls = self.canon_calls("v1.0")
        self.assertEqual(calls[0][-2:], ["refs/tags/v1.0", "refs/heads/v1.0"])


class Consumers(Base):
    """lib/cu.lis, written once against interfaces, on git commits and blobs: no glue."""

    def test_cat_head_wc_grep_on_blobs(self):
        self.assertEqual(self.go(f'cu.cat({E("HEAD:README.md")})'), "hello git, again\n")
        self.assertEqual(self.go(f'cu.cat({E("v1.0:README.md")})'), "hello git\n")
        self.assertEqual(self.go(f'cu.head({E("HEAD:src/main.rs")}, 1)'), ["fn main() {"])
        self.assertEqual(self.go(f'cu.wc({E("HEAD:docs/guide.md")})')["lines"], 3)
        self.assertEqual(self.go(f'cu.grep({E("HEAD:docs/guide.md")}, "needle")'),
                         [{"n": 3, "text": "find the needle here"}])
        self.assertEqual(self.go(f'cu.content({E("HEAD:bin.dat")})').data, BIN_DATA)

    def test_literal_names_never_pathspecs(self):
        self.assertEqual(self.go(f'cu.cat({E("HEAD:weird *[name].txt")})'), "a literal name\n")
        self.assertEqual(self.go(f'cu.cat({E("HEAD:üñí.txt")})'), "unicode name\n")
        self.assertEqual(self.fault(f'cu.cat({E("HEAD:*.md")})').code, "not_found")
        self.assertEqual(self.fault(f'cu.cat({E("HEAD::(glob)*.md")})').code, "not_found")

    def test_tree_find_du_ls_long_on_a_commit(self):
        tree = self.go(f'cu.tree({C("v1.0")})')
        self.assertIn("docs/", tree)
        self.assertIn("  guide.md", tree)
        self.assertIn("  a.zip", tree)
        found = self.go(f'cu.find({C("HEAD")}, "guide")')
        self.assertEqual([f["ref"].ref for f in found], [f"{self.sha['head']}:docs/guide.md"])
        du = self.go(f'cu.du({C("HEAD")})')
        self.assertEqual(du["unknown"], 0)
        self.assertGreater(du["bytes"], len(BIN_DATA))
        ll = {k["name"]: k for k in self.go(f'cu.ls_long({E("HEAD:")})')}
        self.assertEqual(ll["bin.dat"]["size"].value, len(BIN_DATA))
        self.assertEqual(ll["bin.dat"]["modified"].tag, "unknown")     # git keeps no file times: not guessed
        self.assertEqual(ll["link"]["kind"], "link")
        st = self.go(f'cu.stat({C("v1.0")})')
        self.assertEqual((st["kind"], st["modified"].value), ("dir", 1704067200))

    def test_diff_between_commits(self):
        d = self.go(f'cu.diff({E("v1.0:README.md")}, {E("HEAD:README.md")})')
        self.assertEqual(d["lines"], ["- hello git", "+ hello git, again"])

    def test_grep_tree(self):
        hits = self.go(f'cu.grep_tree({C("HEAD")}, "needle")')
        self.assertEqual(sorted(h["ref"].ref.split(":", 1)[1] for h in hits if not h.get("binary")),
                         ["docs/guide.md", "secret/keys.txt", "src/main.rs"])
        # binary files (a NUL byte) aren't searched, and are said (consumers.md R7)
        self.assertEqual(sorted(h["ref"].ref.split(":", 1)[1] for h in hits if h.get("binary")),
                         ["archives/a.zip", "bin.dat"])

    def test_a_stream_closed_early_leaves_no_process(self):
        # the reader's git cat-file is killed and reaped when the reader is closed (not left blocked, then a zombie)
        self.go(f'cu.head({E("HEAD:bin.dat")}, 1)')         # reads one chunk, then closes the reader
        pid = self.procs[0].proc.pid
        import time
        time.sleep(0.3)
        with open(f"/proc/{pid}/task/{pid}/children") as f:
            self.assertEqual(f.read().split(), [])

    def test_symlinks_are_not_followed(self):
        self.assertIn("symbolic link", self.fault(f'cu.cat({E("HEAD:link")})').message)

    def test_a_zip_in_git_by_conversion(self):
        # git + archive composed: the blob (Openable) converted to an Archive, read by cu-archive through the host
        a = f'ref("Archive", {{of: {E("HEAD:archives/a.zip")}}})'
        self.assertEqual(self.go(f'cu.cat(ref("Member", {{archive: {a}, path: "inside/hello.txt"}}))'),
                         "hello from a zip in git\n")
        self.assertEqual(self.go(f'do Extension {{ x <- resource.convert({E("HEAD:archives/a.zip")}, "Archive"); '
                                 f'<- cu.tree(x) }}'), ["inside/", "  hello.txt", "  more.txt"])

    def test_show_and_log(self):
        s = self.go(f'git.show({{of: {C("HEAD")}}})')
        self.assertEqual(s["message"], "third: secret rotation needle")
        self.assertEqual([p.ref for p in s["parents"]], [self.sha["second"]])
        log = self.go(f'git.log({{of: {C("HEAD")}, n: 2}})')
        self.assertEqual([x["title"] for x in log], ["third: secret rotation needle", "second: a needle in a message"])


class Policies(Base):
    """A context that may not read secret/ nor the third commit: search, log and the consumers never read them."""

    policy = ('r => if any(r.resources, x => contains(x.ref, ":secret") || (x.type == "Commit" && x.ref == "%s")) '
              'then auth.deny else if r.action == "search" || ends_with(r.action, ".read") '
              'then auth.allow else auth.deny')

    def setUp(self):
        self.policy = self.policy % self.sha["head"] if "%s" in self.policy else self.policy
        super().setUp()

    def test_search_reads_nothing_it_may_not(self):
        found = self.go('cu.search("needle")')
        titles = sorted(f["title"] for f in found)
        self.assertIn("second: a needle in a message", titles)
        self.assertIn("docs/guide.md:3: find the needle here", titles)
        self.assertTrue(all("secret" not in t for t in titles), titles)
        log = self.stderr()
        self.assertNotIn(self.sha["head"] + ":secret", log)        # neither listed nor opened
        reads = [l for l in log.splitlines() if l.startswith("read ")]
        self.assertTrue(reads)
        self.assertTrue(all(self.sha["head"] not in l for l in reads))   # the third commit's message never read

    def test_denying_a_commit_does_not_deny_its_files(self):
        # Commit and Entry are separate resources: a policy that denies the commit HEAD still lets its files be
        # read, unless it also matches the Entry ids' grammar (<hash>:path) itself
        self.assertEqual(self.fault(f'git.show({{of: {C("HEAD")}}})').code, "denied")
        self.assertEqual(self.go(f'cu.cat({E("HEAD:README.md")})'), "hello git, again\n")

    def test_log_skips_unreadable_ancestors(self):
        log = self.go(f'git.log({{of: {C("feature")}, n: 5}})')
        self.assertEqual(len(log), 2)
        self.assertEqual(self.fault(f'git.log({{of: {C("HEAD")}, n: 5}})').code, "denied")
        self.assertEqual(len(self.go(f'git.log({{of: {C("v1.0")}, n: 5}})')), 1)

    def test_tree_shows_denied_folders(self):
        tree = self.go(f'cu.tree({C("feature")})')
        self.assertIn("  [denied]", tree)
        self.assertNotIn(self.sha["second"] + ":secret", self.stderr())


class NotACommit(Base):
    """Review round (findings/git.md): a canonical Commit id is any 40/64-hex text, so every Commit operation checks it
    names a commit object. A policy allowing every Commit but only the pub part of the tree must not read a refused
    blob or tree through git.show/files/commit_stat/log/Entry ops, nor tell an absent object from one of another
    type."""

    def setUp(self):
        head = git(self.repo, "rev-parse", "HEAD").strip()
        self.policy = (f'r => if all(r.resources, x => x.type == "Commit" || starts_with(x.ref, "{head}:docs")) '
                       f'then auth.allow else auth.deny')
        super().setUp()
        self.blob = git(self.repo, "rev-parse", "HEAD:secret/keys.txt").strip()
        self.tree = git(self.repo, "rev-parse", "HEAD:secret").strip()
        self.tag = git(self.repo, "rev-parse", "v1.0").strip()

    def test_commit_operations_refuse_other_objects_alike(self):
        git(self.repo, "tag", "-a", "-m", "an annotated tag", "v1.1", self.sha["first"])
        atag = git(self.repo, "rev-parse", "refs/tags/v1.1").strip()          # the tag object, not its commit
        absent = "1" * 40
        for oid in (self.blob, self.tree, atag, absent):
            for op in ("show", "files", "commit_stat"):
                with self.subTest(op=op, oid=oid):
                    f = self.fault(f'git.{op}({{of: {C(oid)}}})')
                    self.assertEqual((f.code, f.message), ("not_found", f"{oid}: no such commit"))
            with self.subTest(op="log", oid=oid):
                f = self.fault(f'git.log({{of: {C(oid)}, n: 3}})')
                self.assertEqual((f.code, f.message), ("not_found", f"{oid}: no such commit"))
        for spec in (f"{self.tree}:", f"{self.tree}:keys.txt"):
            with self.subTest(entry=spec):
                f = self.fault(f'git.list({{of: {E(spec)}}})')
                self.assertEqual(f.code, "denied")      # the policy: only HEAD:docs entries
        self.assertNotIn("needle", self.stderr())
        self.assertEqual(self.go(f'git.show({{of: {C(self.sha["head"])}}})')["message"],
                         "third: secret rotation needle")
        self.assertEqual(len(self.go(f'git.log({{of: {C(self.tag)}, n: 5}})')), 1)

    def test_an_entry_under_a_tree_id_is_not_found(self):
        ctx = self.rt.create_context("all", "auth.allow_all")
        for spec in (f"{self.tree}:", f"{self.tree}:keys.txt"):
            with self.subTest(spec):
                self.assertEqual(self.fault(f'git.list({{of: {E(spec)}}})', ctx).code, "not_found")
        self.assertEqual(self.fault(f'git.get({{of: {E(self.tree + ":keys.txt")}}})', ctx).code, "not_found")


class SearchOnly(Base):
    """discover: a context that may not search sees no git Searchable at all, and git never runs a search."""
    policy = 'r => if r.action == "search" then auth.deny else auth.allow'

    def test_no_search(self):
        self.assertEqual(self.go('cu.search("needle")'), [])
        self.assertNotIn("read ", self.stderr())


if __name__ == "__main__":
    unittest.main()
