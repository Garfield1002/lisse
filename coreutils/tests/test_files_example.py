"""examples/files: the file explorer's experience over the real cu-fs, through its server's Explorer (what the web page
calls): views and trails, reads only through readonly operations, actions under the owner and guest policies, and
elevation approved only for exactly the invocations shown.

Needs cargo (`cargo build --manifest-path coreutils/Cargo.toml -p cu-fs`, run by setUpClass).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

CU = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = os.path.join(os.path.dirname(CU), "examples", "files")
sys.path[:0] = [os.path.dirname(CU), FILES]
import lisse            # noqa: E402
import server           # noqa: E402


def kids(view):
    return {c["id"]: c for c in view["children"]["value"]}


class FilesExample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("cargo") is None:
            raise unittest.SkipTest("cargo not available")
        r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path",
                            os.path.join(CU, "Cargo.toml"), "-p", "cu-fs"], capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cu-files-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "docs"))
        with open(os.path.join(self.tmp, "docs", "a.txt"), "w") as f:
            f.write("alpha\n")
        self.explorers = []

    def tearDown(self):
        for e in self.explorers:
            e.close()

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who)
        self.explorers.append(e)
        return e

    def test_views_read_the_tree_and_give_the_trail(self):
        e = self.explorer()
        root = e.view([])["view"]
        items = kids(root)["entries"]["items"]["value"]["value"]
        self.assertEqual([i["key"] for i in items], ["docs"])
        answer = e.view(["entries", "docs", "entries", "a.txt"])
        self.assertEqual([t["title"] for t in answer["trail"]],
                         [os.path.basename(self.tmp), "Entries", "docs", "Entries", "a.txt"])
        file = kids(answer["view"])
        self.assertEqual(file["content"]["value"], {"$tag": "ok", "value": "alpha\n"})
        self.assertRegex(file["details"]["value"]["value"]["modified"], r"^\d{4}-\d\d-\d\d \d\d:\d\d UTC$")
        self.assertEqual(file["delete"]["availability"], {"$tag": "ask"})       # owner: removing needs sudo

    def test_owner_writes_and_elevation_covers_exactly_what_was_shown(self):
        e = self.explorer()
        e.perform(["entries", "docs", "new-file"], {"name": "b.txt", "text": "beta"})
        with open(os.path.join(self.tmp, "docs", "b.txt")) as f:
            self.assertEqual(f.read(), "beta")
        at = ["entries", "docs", "entries", "b.txt", "rename"]
        asked = e.perform(at, {"name": "c.txt"})
        self.assertEqual(asked, {"approval": [f'fs.rename {{of: ref("File", "{self.tmp}/docs/b.txt"), '
                                              f'to: ref("File", "{self.tmp}/docs/c.txt")}}']})
        # approving another invocation approves nothing: the page is asked again, for this one
        other = ["fs.remove {of: ref(\"File\", \"/elsewhere\")}"]
        self.assertEqual(e.perform(at, {"name": "c.txt"}, other), asked)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "docs", "b.txt")))
        self.assertEqual(e.perform(at, {"name": "c.txt"}, asked["approval"])["result"], None)
        self.assertEqual(sorted(os.listdir(os.path.join(self.tmp, "docs"))), ["a.txt", "c.txt"])

    def test_nothing_outside_the_root(self):
        e = self.explorer()
        with self.assertRaises(lisse.Fault):
            e.perform(["new-folder"], {"name": ".."})
        with self.assertRaises(lisse.Fault):
            e.perform(["entries", "docs", "entries", "a.txt", "rename"], {"name": "../../escaped"}, None)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.tmp), "escaped")))

    def test_guest_reads_and_is_refused_every_write(self):
        e = self.explorer("guest")
        file = kids(e.view(["entries", "docs", "entries", "a.txt"])["view"])
        self.assertEqual(file["content"]["value"]["value"], "alpha\n")
        self.assertEqual(file["delete"]["availability"], {"$tag": "denied"})
        for at, values in [(["entries", "docs", "entries", "a.txt", "edit"], {"text": "pwned"}),
                           (["entries", "docs", "new-file"], {"name": "x"}),
                           (["entries", "docs", "entries", "a.txt", "delete"], {})]:
            with self.assertRaises(lisse.Fault) as c:
                e.perform(at, values, ["anything"])
            self.assertEqual(c.exception.code, "denied")
        with open(os.path.join(self.tmp, "docs", "a.txt")) as f:
            self.assertEqual(f.read(), "alpha\n")
        self.assertEqual(os.listdir(os.path.join(self.tmp, "docs")), ["a.txt"])

    def test_reads_are_readonly(self):
        """Every cu-fs operation an experience reads is declared readonly, so showing a view needs no write."""
        rt = self.explorer().rt
        for op in ("list", "stat", "get"):
            self.assertTrue(rt.ops[f"fs.{op}"].readonly, op)
        for op in ("create", "remove", "rename", "mkdir_in"):
            self.assertFalse(rt.ops[f"fs.{op}"].readonly, op)



class TreeOverNotes(unittest.TestCase):
    """examples/files/features/tree.lis (the generic tree browser) over a provider that isn't a file system: the notes
    provider (notes_provider.py: Note resources, Listable/Stat/Openable/Readable, written after cu-utils). No path
    strings, no fs operation: only the interfaces."""

    @classmethod
    def setUpClass(cls):
        from lisse.sdk import ProcessProvider
        cls.rt = lisse.Runtime(modules=server.modules)
        cls.notes = ProcessProvider([sys.executable, os.path.join(CU, "tests", "notes_provider.py")],
                                    stderr=subprocess.DEVNULL)
        # an experience reads only readonly operations; the notes provider declares none: the embedder vouches
        for op in ("get", "open_", "stat", "list_", "child"):
            cls.notes.effects[op]["readonly"] = True
        cls.rt.register(cls.notes)

    @classmethod
    def tearDownClass(cls):
        cls.notes.close()

    def frontend(self, src='features.tree.browse(ref("Note", "/"), "notes", "Notes")', policy="auth.allow_all"):
        from lisse import ux
        exp = self.rt.run(src)
        fe = ux.Frontend(self.rt, self.rt.create_context("t", self.rt.run(policy)), exp)

        def view(path, depth=2):
            found = fe.resolve(path)
            return ux.plain(fe.view(found["node"], found["path"], depth))
        return view

    @staticmethod
    def entries(v):
        it = kids(v)["entries"]["items"]["value"]
        return it["value"] if it["$tag"] == "err" else [i["key"] for i in it["value"]]

    def test_lists_folders_and_notes(self):
        view = self.frontend()
        top = self.entries(view([]))
        self.assertEqual([k for k in top if k != "slow"], ["bin", "empty", "poem", "secret", "todo", "work"])
        self.assertEqual(self.entries(view(["entries", "work"])), ["deep", "plan"])
        self.assertEqual(self.entries(view(["entries", "empty"])), [])
        self.assertEqual(view([])["title"], "Notes")
        self.assertEqual(kids(view([]))["entries"]["hints"]["columns"], ["kind"])

    def test_leaves_read_through_interfaces(self):
        view = self.frontend()
        todo = kids(view(["entries", "todo"], 1))
        self.assertEqual(todo["details"]["value"]["value"], {"kind": "file", "size": 39, "modified": None})
        # 5-byte chunks cut "café" in the middle of its é: lines are decoded whole
        self.assertEqual(todo["content"]["value"]["value"], "buy milk\ncall alice\nfix the café sign")
        self.assertEqual(kids(view(["entries", "poem"], 1))["content"]["value"]["value"], "roses\nare red\nno newline")
        self.assertEqual(kids(view(["entries", "bin"], 1))["content"]["value"]["value"], "a\x00b")
        deep = kids(view(["entries", "work", "entries", "deep", "entries", "x"], 1))
        self.assertEqual(deep["content"]["value"]["value"], "deep alpha")
        self.assertEqual(view(["entries", "work", "entries", "deep"], 0)["icon"], "folder")

    def test_options(self):
        view = self.frontend('features.tree.browse(Extension.pure(ref("Note", "/work")), "w", "Work", '
                             '{lines: 1, columns: ["kind", "details.size"], '
                             'file: e => [ux.information({id: "name", title: "Name", value: e.name})], '
                             'folder: _ => [ux.information({id: "here", title: "Here", value: "a folder"})]})')
        root = kids(view([]))
        self.assertEqual(root["here"]["value"]["value"], "a folder")
        self.assertEqual(root["entries"]["hints"]["columns"], ["kind", "details.size"])
        plan = kids(view(["entries", "plan"], 1))
        self.assertEqual(plan["content"]["value"]["value"], "alpha")                 # one line
        self.assertEqual(plan["name"]["value"]["value"], "plan")
        self.assertIn("here", kids(view(["entries", "deep"], 1)))                    # options reach sub-folders
        none = self.frontend('features.tree.browse(ref("Note", "/work"), "w", "Work", {lines: 0})')
        self.assertNotIn("content", kids(none(["entries", "plan"], 1)))

    def test_a_policy_hides_what_it_refuses(self):
        view = self.frontend(policy='r => if any(r.resources, x => x.type == "Note" && starts_with(x.ref, "/secret")) '
                                    'then auth.deny else auth.allow')
        self.assertIn("secret", self.entries(view([])))                           # the root's listing is allowed
        self.assertEqual(self.entries(view(["entries", "secret"]))["code"], "denied")
        with self.assertRaises(lisse.Fault) as c:
            view(["entries", "secret", "entries", "key"], 1)
        self.assertEqual(c.exception.code, "denied")
        self.assertNotIn("hunter2", repr(view(["entries", "secret"], 3)))

    def test_missing_and_odd_paths(self):
        view = self.frontend()
        for path in (["entries", "nope"], ["entries", "todo", "entries"], ["entries", ".."], ["entries", ""]):
            with self.assertRaises(lisse.Fault, msg=path):
                view(path)


class WholeExplorer(unittest.TestCase):
    """Every feature at once (as `server.py ROOT` runs it): the root view builds and the organize/views hooks are
    there for files and folders."""

    def setUp(self):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built")
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="cu-files-all-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "docs"))
        with open(os.path.join(self.tmp, "docs", "a.txt"), "w") as f:
            f.write("alpha\n")

    def test_features_compose(self):
        e = server.Explorer(self.tmp, "owner", features=["organize", "views", "archives", "vcs"], providers=[])
        self.addCleanup(e.close)
        root = kids(e.view([], 1)["view"])
        for k in ("entries", "trash", "undo", "places", "timeline", "large-files", "git", "git-log"):
            self.assertIn(k, root)
        file = kids(e.view(["entries", "docs", "entries", "a.txt"], 1)["view"])
        for k in ("details", "content", "organize", "information", "git"):
            self.assertIn(k, file)
        folder = kids(e.view(["entries", "docs"], 1)["view"])
        for k in ("batch", "properties", "add-to-places", "new-from-template"):
            self.assertIn(k, folder)


if __name__ == "__main__":
    unittest.main()
