"""examples/files feature `tags` (features/tags.lis over providers/meta.py): tags, ratings and comments stored as
Dolphin stores them (user.xdg.tags, user.baloo.rating, user.xdg.comment), the tags:/ browser at the root, tag
expressions, tagging by glob, and the owner/guest policies.

Needs cargo (cu-fs) and a file system keeping user extended attributes (ext4, tmpfs).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

FILES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(FILES))
sys.path[:0] = [REPO, FILES]
import lisse            # noqa: E402
import server           # noqa: E402

TAGS, RATING, COMMENT = "user.xdg.tags", "user.baloo.rating", "user.xdg.comment"


def kids(view):
    return {c["id"]: c for c in view["children"]["value"]}


def value(node):
    v = node["value"]
    assert v["$tag"] == "ok", v
    return v["value"]


def items(node):
    return {i["key"]: i["view"] for i in node["items"]["value"]["value"]}


def xget(path, name):
    try:
        return os.getxattr(path, name).decode()
    except OSError:
        return None


class Tags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("cargo") is None:
            raise unittest.SkipTest("cargo not available")
        r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path",
                            os.path.join(REPO, "coreutils", "Cargo.toml"), "-p", "cu-fs"], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])
        probe = tempfile.NamedTemporaryFile()
        try:
            os.setxattr(probe.name, "user.probe", b"1")
        except OSError:
            raise unittest.SkipTest("no user extended attributes here")
        finally:
            probe.close()

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cu-tags-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "docs", "sub"))
        for rel, text in [("docs/a.txt", "alpha\n"), ("docs/b.md", "beta\n"), ("docs/sub/c.txt", "gamma\n"),
                          ("top.txt", "top\n")]:
            with open(self.p(rel), "w") as f:
                f.write(text)
        self.explorers = []

    def tearDown(self):
        for e in self.explorers:
            e.close()

    def p(self, rel):
        return os.path.join(self.tmp, rel)

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who, features=["tags"], providers=["meta"])
        self.explorers.append(e)
        return e

    A = ["entries", "docs", "entries", "a.txt"]

    def test_file_metadata_is_dolphins(self):
        e = self.explorer()
        self.assertEqual(e.perform(self.A + ["new-tag"], {"tag": "red"})["result"], ["red"])
        self.assertEqual(e.perform(self.A + ["new-tag"], {"tag": "big project"})["result"], ["red", "big project"])
        self.assertEqual(e.perform(self.A + ["add-tag"], {"tag": "red"})["result"], ["red", "big project"])
        e.perform(self.A + ["rate"], {"rating": "8"})
        e.perform(self.A + ["set-comment"], {"text": "first draft"})
        self.assertEqual(xget(self.p("docs/a.txt"), TAGS), "red,big project")
        self.assertEqual(xget(self.p("docs/a.txt"), RATING), "8")
        self.assertEqual(xget(self.p("docs/a.txt"), COMMENT), "first draft")
        file = kids(e.view(self.A)["view"])
        self.assertEqual(value(file["tags"]), ["red", "big project"])
        self.assertEqual(file["tags"]["hints"], {"format": "chips"})
        self.assertEqual(value(file["rating"]), 8)
        self.assertEqual(value(file["comment"]), "first draft")
        opts = {i["name"]: i.get("options") for i in file["add-tag"]["inputs"]}
        self.assertEqual(opts["tag"]["value"], ["big project", "red"])     # the tags in use, for a picker
        e.perform(self.A + ["remove-tag"], {"tag": "red"})
        e.perform(self.A + ["rate"], {"rating": "0"})
        self.assertEqual(xget(self.p("docs/a.txt"), TAGS), "big project")
        self.assertIsNone(xget(self.p("docs/a.txt"), RATING))           # 0: no rating, as Dolphin writes it
        with self.assertRaises(lisse.Fault):
            e.perform(self.A + ["new-tag"], {"tag": "a,b"})               # the separator

    def test_tags_written_by_dolphin_are_read(self):
        os.setxattr(self.p("docs/b.md"), TAGS, b"work, red,,work")
        os.setxattr(self.p("docs/b.md"), RATING, b"10")
        os.setxattr(self.p("docs/sub/c.txt"), TAGS, b"red")
        e = self.explorer()
        tags = kids(e.view([], 3)["view"])["tags"]
        all_ = items(kids(tags)["all"])
        self.assertEqual({k: v["title"] for k, v in all_.items()}, {"red": "red (2)", "work": "work (1)"})
        self.assertEqual(value(kids(e.view(["entries", "docs", "entries", "b.md"])["view"])["tags"]), ["work", "red"])

    def test_tag_browser_lists_files_that_can_be_untagged_and_opened(self):
        os.setxattr(self.p("docs/a.txt"), TAGS, b"red")
        os.setxattr(self.p("docs/sub/c.txt"), TAGS, b"red,blue")
        os.setxattr(self.p("docs/sub/c.txt"), RATING, b"9")
        e = self.explorer()
        red = kids(e.view(["tags", "all", "red"])["view"])
        self.assertEqual(sorted(items(red["items"])), ["docs/a.txt", "docs/sub/c.txt"])
        at = ["tags", "all", "red", "items", "docs/sub/c.txt"]
        node = kids(e.view(at)["view"])
        self.assertEqual(value(node["tags"]), ["red", "blue"])
        self.assertEqual(set(kids(node["open"])), {"details", "content", "edit", "rename", "delete"})
        self.assertEqual(value(kids(e.view(at + ["open"])["view"])["content"]), "gamma\n")
        self.assertEqual(sorted(items(kids(e.view(["tags", "rated"])["view"])["items"])), ["docs/sub/c.txt"])
        e.perform(at + ["untag"], {})
        self.assertEqual(xget(self.p("docs/sub/c.txt"), TAGS), "blue")
        self.assertEqual(sorted(items(kids(e.view(["tags", "all", "red"])["view"])["items"])), ["docs/a.txt"])

    def test_tag_expressions(self):
        for rel, tags in [("docs/a.txt", b"red,work"), ("docs/b.md", b"red,draft"), ("docs/sub/c.txt", b"big project"),
                          ("top.txt", b"blue")]:
            os.setxattr(self.p(rel), TAGS, tags)
        os.setxattr(self.p("top.txt"), RATING, b"8")
        e = self.explorer()

        def q(expr):
            return sorted(f["path"] for f in e.perform(["tags", "find-by-tags"], {"expr": expr})["result"])
        self.assertEqual(q("red AND NOT draft"), ["docs/a.txt"])
        self.assertEqual(q('red draft OR "big project"'), ["docs/b.md", "docs/sub/c.txt"])
        self.assertEqual(q("(work OR blue) AND rating>=8"), ["top.txt"])
        self.assertEqual(q("NOT red"), ["docs/sub/c.txt", "top.txt"])
        self.assertEqual(q("NOT *"), [])        # only what carries metadata is scanned: untagged files aren't found
        with self.assertRaises(lisse.Fault):
            q("red AND (")

    def test_tagging_many_files_by_glob(self):
        e = self.explorer()
        at = ["entries", "docs", "tag-files-matching"]
        view = kids(e.view(["entries", "docs"])["view"])["tag-files-matching"]
        self.assertEqual((view["availability"], view["confirm"]), ({"$tag": "unknown"}, True))   # U7: a Lisse function
        result = e.perform(at, {"pattern": "*.txt", "tag": "text"})["result"]
        self.assertEqual(sorted(f["ref"]["$ref"][1] for f in result), [self.p("docs/a.txt"), self.p("docs/sub/c.txt")])
        self.assertIsNone(xget(self.p("docs/b.md"), TAGS))
        self.assertIsNone(xget(self.p("top.txt"), TAGS))
        e.perform(["entries", "docs", "untag-files-matching"], {"pattern": "a*", "tag": "text"})
        self.assertIsNone(xget(self.p("docs/a.txt"), TAGS))
        self.assertEqual(xget(self.p("docs/sub/c.txt"), TAGS), "text")
        e.perform(["tags", "all", "text", "untag-all"], {})
        self.assertIsNone(xget(self.p("docs/sub/c.txt"), TAGS))

    def test_guest_reads_tags_and_writes_none(self):
        os.setxattr(self.p("docs/a.txt"), TAGS, b"red")
        e = self.explorer("guest")
        file = kids(e.view(self.A)["view"])
        self.assertEqual(value(file["tags"]), ["red"])
        self.assertEqual(file["add-tag"]["inputs"][0]["options"]["value"], ["red"])
        self.assertEqual(file["add-tag"]["availability"], {"$tag": "unknown"})     # U7: a Lisse function
        self.assertEqual(kids(e.view(["tags", "all", "red", "items", "docs/a.txt"])["view"])["untag"]["availability"],
                         {"$tag": "unknown"})       # U7: the effect is a Lisse function (remove_tag)
        for at, values in [(self.A + ["new-tag"], {"tag": "x"}), (self.A + ["rate"], {"rating": "10"}),
                           (self.A + ["set-comment"], {"text": "x"}), (self.A + ["remove-tag"], {"tag": "red"}),
                           (["entries", "docs", "tag-files-matching"], {"pattern": "*", "tag": "x"}),
                           (["tags", "all", "red", "items", "docs/a.txt", "untag"], {})]:
            with self.assertRaises(lisse.Fault) as c:
                e.perform(at, values, ["anything"])
            self.assertEqual(c.exception.code, "denied", at)
        self.assertEqual(xget(self.p("docs/a.txt"), TAGS), "red")
        self.assertEqual(os.listxattr(self.p("docs/a.txt")), [TAGS])

    def test_rename_and_edit_keep_tags(self):
        os.setxattr(self.p("docs/a.txt"), TAGS, b"keep")
        e = self.explorer()
        asked = e.perform(self.A + ["rename"], {"name": "z.txt"})
        e.perform(self.A + ["rename"], {"name": "z.txt"}, asked["approval"])
        self.assertEqual(xget(self.p("docs/z.txt"), TAGS), "keep")         # xattrs belong to the inode
        e.perform(["entries", "docs", "entries", "z.txt", "edit"], {"text": "new\n"})
        # cu-fs's create writes a temporary file and renames it over the old one: it copies the old file's user.*
        # xattrs onto it (findings/tags.md 1 was: editing a file untagged it)
        self.assertEqual(xget(self.p("docs/z.txt"), TAGS), "keep")

    def test_confined_to_the_root(self):
        outside = tempfile.NamedTemporaryFile(delete=False)
        self.addCleanup(os.unlink, outside.name)
        os.symlink(outside.name, self.p("docs/out"))
        e = self.explorer()
        for src in ['meta.set_tags({of: ref("File", p), tags: ["x"]})', 'meta.get({of: ref("File", p)})']:
            with self.assertRaises(lisse.Fault) as c:
                fe, _ = e.frontend()
                e.rt.execute(e.rt.run(src, {"p": self.p("docs/out")}), context=fe.context)
            self.assertEqual(c.exception.code, "denied")
        self.assertEqual(os.listxattr(outside.name), [])

    def test_reads_are_readonly(self):
        rt = self.explorer().rt
        for op in ("get", "scan", "tagged"):
            self.assertTrue(rt.ops[f"meta.{op}"].readonly, op)
        for op in ("set_tags", "add_tags", "remove_tags", "rate", "comment"):
            self.assertFalse(rt.ops[f"meta.{op}"].readonly, op)

    # ---------------------------------------------------------------------------------------- round 2 (tagging)

    def test_tag_matching_an_expression_from_the_browser(self):
        for rel, tags in [("docs/a.txt", b"red,work"), ("docs/b.md", b"red,draft"), ("top.txt", b"blue")]:
            os.setxattr(self.p(rel), TAGS, tags)
        e = self.explorer()
        done = e.perform(["tags", "tag-matching"], {"expr": "red AND NOT draft OR blue", "tag": "ok"})["result"]
        self.assertEqual(sorted(d["ref"]["$ref"][1] for d in done), [self.p("docs/a.txt"), self.p("top.txt")])
        self.assertEqual(xget(self.p("docs/a.txt"), TAGS), "red,work,ok")
        self.assertEqual(xget(self.p("docs/b.md"), TAGS), "red,draft")
        with self.assertRaises(lisse.Fault) as c:
            e.perform(["tags", "tag-matching"], {"expr": "red AND", "tag": "ok"})
        self.assertEqual(c.exception.code, "arg")
        with self.assertRaises(lisse.Fault) as c:
            self.explorer("guest").perform(["tags", "tag-matching"], {"expr": "*", "tag": "x"})
        self.assertEqual(c.exception.code, "denied")
        self.assertEqual(xget(self.p("top.txt"), TAGS), "blue,ok")

    def test_unicode_and_spaces_in_tags(self):
        e = self.explorer()
        for t in ["café", "日本語", "  big   project ", "🎵"]:
            e.perform(self.A + ["new-tag"], {"tag": t})
        self.assertEqual(xget(self.p("docs/a.txt"), TAGS), "café,日本語,big   project,🎵")
        tags = items(kids(kids(e.view([], 3)["view"])["tags"])["all"])
        self.assertEqual(sorted(tags), sorted(["café", "日本語", "big   project", "🎵"]))
        self.assertEqual(sorted(items(kids(e.view(["tags", "all", "日本語"])["view"])["items"])), ["docs/a.txt"])

    def store_explorer(self, providers, who="owner"):
        cache = tempfile.mkdtemp(prefix="cu-tags-cache-")
        self.addCleanup(shutil.rmtree, cache, True)
        old = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = cache
        try:
            e = server.Explorer(self.tmp, who, features=["tags"], providers=providers)
        finally:
            if old is None:
                del os.environ["XDG_CACHE_HOME"]
            else:
                os.environ["XDG_CACHE_HOME"] = old
        self.explorers.append(e)
        return e, os.path.join(cache, "lisse", "meta", "store.json")

    def test_files_keep_xattrs_even_with_the_store_registered(self):
        e, store = self.store_explorer(["meta", "metastore"])
        e.perform(self.A + ["new-tag"], {"tag": "red"})
        self.assertEqual(xget(self.p("docs/a.txt"), TAGS), "red")           # Tagged wins over the store
        self.assertFalse(os.path.exists(store))
        self.assertEqual(sorted(items(kids(e.view(["tags", "all", "red"])["view"])["items"])), ["docs/a.txt"])

    def test_without_meta_the_explorer_tags_files_in_the_store(self):
        """The same feature, no xattr provider: tagging falls back to the sidecar store for File, and the browser
        finds the entries under the root through resource.within (no TagIndex for File then)."""
        e, store = self.store_explorer(["metastore"])
        e.perform(self.A + ["new-tag"], {"tag": "red"})
        e.perform(["entries", "top.txt", "new-tag"], {"tag": "red"})
        self.assertIsNone(xget(self.p("docs/a.txt"), TAGS))
        self.assertTrue(os.path.exists(store))
        self.assertEqual(value(kids(e.view(self.A)["view"])["tags"]), ["red"])
        red = items(kids(e.view(["tags", "all", "red"])["view"])["items"])
        self.assertEqual(sorted(red), [self.p("docs/a.txt"), self.p("top.txt")])   # no path: the store's label
        g, _ = self.store_explorer(["metastore"], "guest")
        with self.assertRaises(lisse.Fault) as c:
            g.perform(self.A + ["new-tag"], {"tag": "x"})
        self.assertEqual(c.exception.code, "denied")


if __name__ == "__main__":
    unittest.main()
