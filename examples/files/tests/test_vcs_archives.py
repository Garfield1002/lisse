"""examples/files: features/vcs.lis and features/archives.lis (other coreutils providers reused in the explorer: cu-git,
cu-archive), over features/tree.lis (a generic tree browser over the coreutils interfaces).

The explorer's shared policies (policies.lis) confine every resource by its id as a path under root, so they deny git
Commits/Entries ("<sha>:<path>") and archives ({of: File}). These tests use the rule proposed in
findings/vcs_archives.md (PROPOSED below), and check that the shared policies deny them as they stand.

Needs git and the built cu-fs, cu-git, cu-archive (cargo build in coreutils/).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
import tarfile
import io

FILES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(os.path.dirname(FILES))
sys.path[:0] = [ROOT, FILES]
import lisse            # noqa: E402
import server           # noqa: E402

DEBUG = os.path.join(ROOT, "coreutils", "target", "debug")

# the rule policies.lis would need (findings/vcs_archives.md): git's resources are the repository at root (cu-git is
# registered only when root is its top); an archive and its members are located under their source file
PROPOSED = """(
let inside = (root, p) => p == root || starts_with(p, root + "/");
let ours = (root, x) => x.type == "Commit" || x.type == "Entry" || (conforms(x.ref, Str) && inside(root, x.ref));
let confined = (root, r) => all(r.resources, x => ours(root, x)) || auth.under(ref("File", root))(r);
{owner: r => if !confined(root, r) then auth.deny
           else if r.action == "entry.remove" || r.action == "entry.rename" then auth.ask
           else if r.action == "entry.write" then auth.deny else auth.allow,
 guest: r => if confined(root, r) && (r.action == "search" || ends_with(r.action, ".read")) then auth.allow
           else auth.deny})"""


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                   capture_output=True)


def kids(view):
    return {c["id"]: c for c in view["children"]["value"]}


def items(view):
    return {i["key"]: i["view"] for i in view["items"]["value"]["value"]}


def ok(v):
    assert v["value"]["$tag"] == "ok", v["value"]
    return v["value"]["value"]


class VcsArchives(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [b for b in ("cu-fs", "cu-git", "cu-archive") if not os.path.exists(os.path.join(DEBUG, b))]
        if missing or shutil.which("git") is None:
            raise unittest.SkipTest(f"needs git and {', '.join(missing) or 'the coreutils providers'}")

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cu-vcs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        t = self.tmp
        git(t, "init", "-q", "-b", "main")
        os.makedirs(os.path.join(t, "docs"))
        self.write("docs/a.txt", "alpha\n")
        self.write("b.txt", "one\ntwo\nthree\n")
        self.write("gone.txt", "bye\n")
        git(t, "add", ".")
        git(t, "commit", "-qm", "first")
        self.write("b.txt", "one\nTWO\nthree\n")
        git(t, "commit", "-qam", "second")
        self.write("b.txt", "one\nTWO\nthree\nfour\n")      # modified
        os.remove(os.path.join(t, "gone.txt"))              # deleted
        self.write("new.txt", "new\n")                      # untracked
        tgz = io.BytesIO()
        with tarfile.open(fileobj=tgz, mode="w:gz") as tf:
            data = b"inner\n"
            info = tarfile.TarInfo("x.md")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        with zipfile.ZipFile(os.path.join(t, "pkg.zip"), "w") as z:
            z.writestr("top.txt", "top\n")
            z.writestr("in/deep.txt", "deep\n")
            z.writestr("in/pkg.tar.gz", tgz.getvalue())
        self.explorers = []

    def tearDown(self):
        for e in self.explorers:
            e.close()

    def write(self, name, text):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(text)

    def explorer(self, who="owner", proposed=True, root=None):
        e = server.Explorer(root or self.tmp, who, features=["vcs", "archives"], providers=[])
        self.explorers.append(e)
        if proposed:
            e.policy = e.rt.run(PROPOSED, {"root": e.root})[who]
        return e

    # ------------------------------------------------------------------------------------------- archives

    def test_an_archive_opens_as_a_folder_at_any_depth(self):
        e = self.explorer()
        arch = e.view(["entries", "pkg.zip", "archive"])["view"]
        self.assertEqual(sorted(items(kids(arch)["entries"])), ["in", "top.txt"])
        top = kids(e.view(["entries", "pkg.zip", "archive", "entries", "top.txt"])["view"])
        self.assertEqual(ok(top["content"]), "top")
        self.assertEqual(ok(top["details"])["size"], 4)
        # a member that is an archive: converted the same way (Member -> Archive)
        deep = ["entries", "pkg.zip", "archive", "entries", "in", "entries", "pkg.tar.gz", "archive", "entries", "x.md"]
        self.assertEqual(ok(kids(e.view(deep)["view"])["content"]), "inner")

    def test_extract_here_copies_through_cu_cp_r(self):
        e = self.explorer()
        r = e.perform(["entries", "pkg.zip", "extract-here"], {})["result"]
        self.assertEqual((r["files"], r["dirs"], r["errors"]), (3, 2, []))
        with open(os.path.join(self.tmp, "pkg", "in", "deep.txt")) as f:
            self.assertEqual(f.read(), "deep\n")
        # again: the folder exists, so nothing is replaced (cu.cp_r reports it, it doesn't fail)
        again = e.perform(["entries", "pkg.zip", "extract-here"], {})["result"]
        self.assertEqual((again["files"], [x["code"] for x in again["errors"]]), (0, ["exists"]))

    def test_a_guest_browses_archives_and_cant_extract(self):
        e = self.explorer("guest")
        self.assertEqual(ok(kids(e.view(["entries", "pkg.zip", "archive", "entries", "top.txt"])["view"])["content"]),
                         "top")
        with self.assertRaises(lisse.Fault) as c:
            e.perform(["entries", "pkg.zip", "extract-here"], {}, ["anything"])
        self.assertEqual(c.exception.code, "denied")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pkg")))

    # ------------------------------------------------------------------------------------------- git

    def test_folder_status_against_head(self):
        e = self.explorer()
        repo = e.view(["git", "repo"])["view"]
        self.assertEqual(repo["title"], "On main")
        status = {k: ok(v) for k, v in items(kids(repo)["status"]).items()}
        self.assertEqual(status["b.txt"], "modified")
        self.assertEqual(status["gone.txt"], "deleted")
        self.assertEqual(status["new.txt"], "untracked")
        self.assertEqual(status["docs"], "tracked")
        sub = {k: ok(v) for k, v in items(e.view(["entries", "docs", "git", "repo", "status"])["view"]).items()}
        self.assertEqual(sub, {"a.txt": "unchanged"})

    def test_file_diff_and_history(self):
        e = self.explorer()
        f = kids(e.view(["entries", "b.txt", "git", "repo"])["view"])
        self.assertEqual(ok(f["status"]), "modified")
        self.assertIn("+ four", ok(kids(f["changes"])["diff"]))
        hist = items(e.view(["entries", "b.txt", "git", "repo", "history"])["view"])
        self.assertEqual([kids(v)["change"]["value"]["value"] for v in hist.values()], ["modified", "added"])
        first = list(hist.values())[0]
        self.assertEqual(first["title"], "second")
        self.assertIn("- two\n+ TWO", ok(kids(first)["diff"]))

    def test_recent_commits_browse_as_trees(self):
        e = self.explorer()
        commits = items(e.view(["git-log", "repo", "commits"])["view"])
        self.assertEqual([v["title"] for v in commits.values()], ["second", "first"])
        sha = list(commits)[1]
        info = ok(kids(commits[sha])["commit"])
        self.assertEqual(info["message"], "first")
        old = kids(e.view(["git-log", "repo", "commits", sha, "files", "entries", "b.txt"])["view"])
        self.assertEqual(ok(old["content"]), "one\ntwo\nthree")

    def test_head_is_read_fresh_but_a_head_reference_is_not(self):
        e = self.explorer()
        ctx = e.rt.create_context("t", "auth.allow_all")
        by_ref = lambda: e.rt.execute(e.rt.run('git.log({of: ref("Commit", "HEAD"), n: 1})'), ctx)[0]["title"]
        self.assertEqual(by_ref(), "second")
        git(self.tmp, "commit", "-qam", "third")
        commits = items(e.view(["git-log", "repo", "commits"])["view"])
        self.assertEqual(list(commits.values())[0]["title"], "third")        # .git/HEAD, read through fs
        # cu-git canonicalizes "HEAD" to a hash, and the host caches canonical references as pure: still "second"
        self.assertEqual(by_ref(), "second")

    def test_outside_a_repository_git_nodes_have_no_item(self):
        plain = os.path.join(self.tmp, "docs")
        e = self.explorer(root=plain)
        self.assertNotIn("git", [p.proc.args[0].rsplit("/", 1)[-1] for p in e.providers if hasattr(p, "proc")])
        self.assertEqual(kids(e.view([])["view"])["git"]["items"]["value"]["value"], [])

    def test_shared_policies_deny_git_and_archives_as_they_stand(self):
        e = self.explorer(proposed=False)
        # the conditional node appears (resolution isn't authorization; .git/HEAD is a File under root), then every
        # git read is denied
        status = kids(e.view(["git", "repo"])["view"])["status"]
        self.assertEqual(status["items"]["value"]["value"]["code"], "denied")
        arch = kids(e.view(["entries", "pkg.zip", "archive"])["view"])
        self.assertEqual(arch["entries"]["items"]["value"]["value"]["code"], "denied")

    def test_the_host_vouches_for_reads(self):
        rt = self.explorer().rt
        for op in ("git.log", "git.show", "git.get", "archive.list", "archive.get"):
            self.assertTrue(rt.ops[op].readonly, op)



def tar_bytes(members, mode="w"):
    """A tar (mode "w") or tgz ("w:gz") of members [(name, bytes | None for a folder | ("sym"|"hard"|"chr", target))]."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif isinstance(data, tuple):
                info.type = {"sym": tarfile.SYMTYPE, "hard": tarfile.LNKTYPE, "chr": tarfile.CHRTYPE}[data[0]]
                info.linkname = data[1]
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def zip_bytes(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members:
            z.writestr(name, data)
    return buf.getvalue()


class Archives(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [b for b in ("cu-fs", "cu-archive") if not os.path.exists(os.path.join(DEBUG, b))]
        if missing:
            raise unittest.SkipTest(f"needs {', '.join(missing)}")

    def setUp(self):
        self.box = os.path.realpath(tempfile.mkdtemp(prefix="cu-arch-"))
        self.addCleanup(shutil.rmtree, self.box, True)
        self.tmp = os.path.join(self.box, "root")
        os.makedirs(self.tmp)
        inner = zip_bytes([("z.txt", "zipped in a tar\n")])
        self.put("plain.tar", tar_bytes([("dir", None), ("dir/a.txt", b"A\n"), ("b.txt", b"B\n"),
                                         ("inner.zip", inner)]))
        self.put("gz.tgz", tar_bytes([("t.txt", b"tgz\n")], "w:gz"))
        self.put("Big.TAR.GZ", tar_bytes([("u.txt", b"upper\n")], "w:gz"))
        self.put("my.archive.tar.gz", tar_bytes([("m.txt", b"m\n")], "w:gz"))
        self.put("names.zip", zip_bytes([("with space.txt", "s"), ("café/ü.txt", "ü")]))
        self.e = self.explorer()

    def put(self, name, data):
        with open(os.path.join(self.tmp, name), "wb") as f:
            f.write(data)

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who, features=["archives"], providers=[])
        self.addCleanup(e.close)
        e.policy = e.rt.run(PROPOSED, {"root": e.root})[who]
        return e

    def members(self, name, *inside):
        path = ["entries", name, "archive"] + [s for x in inside for s in ("entries", x)]
        v = kids(self.e.view(path)["view"])["entries"]["items"]["value"]
        return v["value"] if v["$tag"] == "err" else sorted(i["key"] for i in v["value"])

    def extract(self, name, values=None, e=None):
        return (e or self.e).perform(["entries", name, "extract-here"], values or {})["result"]

    def outside(self):
        return sorted(n for n in os.listdir(self.box) if n != "root")

    def read(self, rel):
        with open(os.path.join(self.tmp, rel)) as f:
            return f.read()

    def test_every_format_opens_and_extracts(self):
        self.assertEqual(self.members("plain.tar"), ["b.txt", "dir", "inner.zip"])
        self.assertEqual(self.members("plain.tar", "dir"), ["a.txt"])
        self.assertEqual(self.members("gz.tgz"), ["t.txt"])
        self.assertEqual(self.members("Big.TAR.GZ"), ["u.txt"])
        self.assertEqual(self.members("names.zip"), ["café", "with space.txt"])
        self.assertEqual(self.members("names.zip", "café"), ["ü.txt"])
        for name, folder, check in [("plain.tar", "plain", ("dir/a.txt", "A\n")), ("gz.tgz", "gz", ("t.txt", "tgz\n")),
                                    ("Big.TAR.GZ", "Big", ("u.txt", "upper\n")),
                                    ("my.archive.tar.gz", "my.archive", ("m.txt", "m\n")),
                                    ("names.zip", "names", ("café/ü.txt", "ü"))]:
            r = self.extract(name)
            self.assertEqual(r["errors"], [], name)
            self.assertEqual(self.read(folder + "/" + check[0]), check[1], name)
        with open(os.path.join(self.tmp, "plain", "inner.zip"), "rb") as f:
            self.assertEqual(f.read(2), b"PK")               # an archive member: copied as is

    def test_default_folder_names(self):
        self.put(".zip", zip_bytes([("x", "x")]))
        self.put("noext.tgz", tar_bytes([("x", b"x")], "w:gz"))
        for name, stem in ((".zip", ".zip.d"), ("noext.tgz", "noext"), ("my.archive.tar.gz", "my.archive"),
                           ("Big.TAR.GZ", "Big")):
            act = kids(self.e.view(["entries", name], 1)["view"])["extract-here"]
            self.assertEqual({i["name"]: i for i in act["inputs"]}["name"]["default"], stem, name)

    def test_only_archive_names_get_archive_nodes(self):
        self.put("fake.txt", zip_bytes([("x", "x")]))
        os.makedirs(os.path.join(self.tmp, "folder.zip"))
        self.assertNotIn("archive", kids(self.e.view(["entries", "fake.txt"], 1)["view"]))
        self.assertNotIn("archive", kids(self.e.view(["entries", "folder.zip"], 1)["view"]))

    def test_nested_archive_in_a_tar(self):
        self.assertEqual(self.members("plain.tar"), ["b.txt", "dir", "inner.zip"])
        v = kids(self.e.view(["entries", "plain.tar", "archive", "entries", "inner.zip", "archive", "entries",
                              "z.txt"])["view"])
        self.assertEqual(ok(v["content"]), "zipped in a tar")

    def test_member_names_never_escape(self):
        self.put("evil.zip", zip_bytes([("../escaped-zip", "x"), ("/abs-zip", "x"), ("a/../../escaped-zip2", "x"),
                                        ("ok.txt", "ok")]))
        self.put("evil.tar", tar_bytes([("../escaped-tar", b"x"), ("/abs-tar", b"x"), ("ok.txt", b"ok"),
                                        ("sym", ("sym", "/etc/passwd")), ("up", ("sym", "../../..")),
                                        ("hard", ("hard", "/etc/passwd")), ("dev", ("chr", ""))]))
        self.assertNotIn("escaped-zip", repr(self.members("evil.zip")))
        for name in ("evil.zip", "evil.tar"):
            self.extract(name, {"name": name + ".out"})
        self.assertEqual(self.outside(), [])
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "evil.zip.out"))), ["ok.txt"])
        out = os.path.join(self.tmp, "evil.tar.out")
        self.assertEqual(sorted(os.listdir(out)), ["ok.txt"])                # links and devices: skipped
        self.assertFalse(any(os.path.islink(os.path.join(d, f)) for d, ds, fs in os.walk(self.tmp) for f in ds + fs))
        r = self.extract("evil.tar", {"name": "again"})
        self.assertGreaterEqual(len(r["skipped"]), 3)
        # a link member read through the browser can't reach outside either
        sym = kids(self.e.view(["entries", "evil.tar", "archive", "entries", "sym"])["view"])
        self.assertNotIn("root:", repr(sym))

    def test_folder_names_that_would_escape_are_refused(self):
        for name in ("../escaped", "a/b", "..", ".", "/abs"):
            with self.assertRaises(lisse.Fault, msg=name) as c:
                self.extract("gz.tgz", {"name": name})
            self.assertEqual(c.exception.code, "arg", name)
        self.assertEqual(self.outside(), [])

    def test_empty_and_corrupt_archives(self):
        self.put("empty.zip", zip_bytes([]))
        self.put("empty.tar", tar_bytes([]))
        self.put("zero.tar", b"")
        self.put("bad.zip", b"PK\x03\x04" + b"garbage" * 20)
        self.put("bad.tgz", b"\x1f\x8b not really")
        self.put("truncated.tgz", tar_bytes([("t.txt", b"x" * 5000)], "w:gz")[:40])
        self.assertEqual(self.members("empty.zip"), [])
        self.assertEqual(self.members("empty.tar"), [])
        self.assertEqual(self.extract("empty.zip")["files"], 0)
        self.assertEqual(os.listdir(os.path.join(self.tmp, "empty")), [])
        for name in ("zero.tar", "bad.zip", "bad.tgz", "truncated.tgz"):
            self.assertEqual(self.members(name)["code"], "failed", name)
            with self.assertRaises(lisse.Fault, msg=name):
                self.extract(name, {"name": name + ".out"})
            self.assertFalse(os.path.exists(os.path.join(self.tmp, name + ".out")), name)

    def test_extract_onto_a_file_or_twice_replaces_nothing(self):
        with open(os.path.join(self.tmp, "gz"), "w") as f:
            f.write("a file named like the folder")
        r = self.extract("gz.tgz")
        self.assertEqual([x["code"] for x in r["errors"]], ["exists"])
        self.assertEqual(self.read("gz"), "a file named like the folder")

    def test_guest_browses_nested_and_extracts_nothing(self):
        g = self.explorer("guest")
        v = kids(g.view(["entries", "plain.tar", "archive", "entries", "inner.zip", "archive", "entries",
                         "z.txt"])["view"])
        self.assertEqual(ok(v["content"]), "zipped in a tar")
        before = sorted(os.listdir(self.tmp))
        for name in ("plain.tar", "names.zip"):
            with self.assertRaises(lisse.Fault):
                self.extract(name, {"name": "g"}, e=g)
        self.assertEqual(sorted(os.listdir(self.tmp)), before)


class Git(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [b for b in ("cu-fs", "cu-git") if not os.path.exists(os.path.join(DEBUG, b))]
        if missing or shutil.which("git") is None:
            raise unittest.SkipTest("needs git, cu-fs and cu-git")

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cu-git-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, rel, text):
        os.makedirs(os.path.dirname(os.path.join(self.tmp, rel)), exist_ok=True)
        with open(os.path.join(self.tmp, rel), "w") as f:
            f.write(text)

    def repo(self, files, branch="main"):
        git(self.tmp, "init", "-q", "-b", branch)
        for rel, text in files.items():
            self.write(rel, text)
        if files:
            git(self.tmp, "add", ".")
            git(self.tmp, "commit", "-qm", "first")

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who, features=["vcs"], providers=[])
        self.addCleanup(e.close)
        e.policy = e.rt.run(PROPOSED, {"root": e.root})[who]
        return e

    def status(self, e, *folders):
        path = [s for f in folders for s in ("entries", f)] + ["git", "repo", "status"]
        return {k: ok(v) for k, v in items(e.view(path)["view"]).items()}

    def file(self, e, *parts):
        path = [s for f in parts for s in ("entries", f)] + ["git", "repo"]
        return kids(e.view(path, 3)["view"])

    def test_every_status(self):
        self.repo({"same.txt": "s\n", "mod.txt": "m\n", "old name.txt": "o\n", "gone.txt": "g\n", "tc": "f\n",
                   "café ü.txt": "c\n", "d/x.txt": "x\n"})
        git(self.tmp, "mv", "old name.txt", "new name.txt")                # renamed (staged): deleted + untracked
        self.write("mod.txt", "M\n")
        os.remove(os.path.join(self.tmp, "gone.txt"))
        os.remove(os.path.join(self.tmp, "tc"))
        os.makedirs(os.path.join(self.tmp, "tc"))
        self.write("fresh/n.txt", "n")
        e = self.explorer()
        self.assertEqual(self.status(e), {
            "same.txt": "unchanged", "mod.txt": "modified", "new name.txt": "untracked", "old name.txt": "deleted",
            "gone.txt": "deleted", "tc": "type changed", "café ü.txt": "unchanged", "d": "tracked",
            "fresh": "untracked"})                                         # .git isn't an entry
        self.assertEqual(self.status(e, "d"), {"x.txt": "unchanged"})
        self.assertEqual(self.status(e, "fresh"), {"n.txt": "untracked"})

    def test_a_file_with_spaces_and_unicode(self):
        self.repo({"my file.txt": "one\n", "café ü.txt": "c\n"})
        self.write("my file.txt", "one\ntwo\n")
        e = self.explorer()
        f = self.file(e, "my file.txt")
        self.assertEqual(ok(f["status"]), "modified")
        self.assertEqual(ok(kids(f["changes"])["diff"]), "@@ -1,1 +1,2 @@\n  one\n+ two")
        self.assertEqual(ok(self.file(e, "café ü.txt")["status"]), "unchanged")
        self.assertEqual(ok(kids(self.file(e, "café ü.txt")["changes"])["diff"]), "no changes")

    def test_history_add_delete_readd(self):
        self.repo({"a.txt": "a\n"})
        self.write("b.txt", "1\n")
        git(self.tmp, "add", ".")
        git(self.tmp, "commit", "-qm", "add b")
        os.remove(os.path.join(self.tmp, "b.txt"))
        git(self.tmp, "commit", "-qam", "del b")
        self.write("b.txt", "2\n")
        git(self.tmp, "add", ".")
        git(self.tmp, "commit", "-qm", "readd b")
        e = self.explorer()
        hist = items(e.view(["entries", "b.txt", "git", "repo", "history"], 3)["view"])
        self.assertEqual([(v["title"], ok(kids(v)["change"])) for v in hist.values()],
                         [("readd b", "added"), ("del b", "deleted"), ("add b", "added")])
        self.assertEqual([v["title"] for v in items(e.view(["entries", "a.txt", "git", "repo", "history"],
                                                            2)["view"]).values()], ["first"])

    def test_head_is_fresh_after_commits_branches_and_gc(self):
        self.repo({"a.txt": "a\n"})
        self.write("a.txt", "b\n")
        e = self.explorer()
        self.assertEqual(ok(self.file(e, "a.txt")["status"]), "modified")
        git(self.tmp, "commit", "-qam", "second")
        self.assertEqual(ok(self.file(e, "a.txt")["status"]), "unchanged")       # the same server, HEAD read again
        git(self.tmp, "checkout", "-qb", "topic/one")
        self.assertEqual(e.view(["git", "repo"], 1)["view"]["title"], "On topic/one")
        git(self.tmp, "pack-refs", "--all")                                    # no loose ref: packed-refs
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".git", "refs", "heads", "topic", "one")))
        self.assertEqual(ok(self.file(e, "a.txt")["status"]), "unchanged")
        branch = ok(kids(e.view(["git", "repo"], 2)["view"])["branch"])
        self.assertEqual(branch["branch"], "topic/one")
        git(self.tmp, "checkout", "-q", "--detach")
        self.assertEqual(e.view(["git", "repo"], 1)["view"]["title"], "Detached HEAD")
        self.assertEqual(ok(kids(e.view(["git", "repo"], 2)["view"])["branch"])["branch"], "(detached)")

    def test_a_repository_without_commits(self):
        self.repo({})
        self.write("a.txt", "a\n")
        e = self.explorer()
        repo = e.view(["git", "repo"], 2)["view"]
        self.assertEqual(repo["title"], "On main (no commits yet)")
        self.assertEqual([c["id"] for c in repo["children"]["value"]], ["branch"])     # no status without HEAD
        self.assertEqual(self.file(e, "a.txt"), {})
        git(self.tmp, "add", ".")
        git(self.tmp, "commit", "-qm", "now")
        self.assertEqual(ok(self.file(e, "a.txt")["status"]), "unchanged")

    def test_commits_browse_old_trees(self):
        self.repo({"a.txt": "v1\n", "d/b.txt": "b\n"})
        self.write("a.txt", "v2\n")
        git(self.tmp, "commit", "-qam", "second")
        e = self.explorer()
        commits = items(e.view(["git-log", "repo", "commits"])["view"])
        first = [k for k, v in commits.items() if v["title"] == "first"][0]
        tree = ["git-log", "repo", "commits", first, "files", "entries"]
        self.assertEqual(ok(kids(e.view(tree + ["a.txt"])["view"])["content"]), "v1")
        self.assertEqual(ok(kids(e.view(tree + ["d", "entries", "b.txt"])["view"])["content"]), "b")
        self.assertEqual(ok(kids(commits[first])["commit"])["parents"], [])

    def test_guest_reads_git(self):
        self.repo({"a.txt": "a\n"})
        self.write("a.txt", "A\n")
        g = self.explorer("guest")
        self.assertEqual(self.status(g), {"a.txt": "modified"})


if __name__ == "__main__":
    unittest.main()
