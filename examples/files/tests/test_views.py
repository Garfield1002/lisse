"""features/views.lis and the Details view of experience.lis: the entries table (folders first, details rows, hidden
files marked), Places (well-known folders, the user's own, kept in ROOT/.lisse-places), the timeline (relative to the
latest change), Large files, the Information panel (preview, image as a data: URL), Properties and Filter.

Needs cu-fs (built by coreutils/tests/test_files_example.py's setUpClass, or `cargo build -p cu-fs`).
"""
import base64
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = os.path.dirname(HERE)
sys.path[:0] = [os.path.dirname(os.path.dirname(FILES)), FILES]
import lisse            # noqa: E402
import server           # noqa: E402

DAY = 86400


def kids(view):
    return {c["id"]: c for c in view["children"]["value"]}


def items(coll):
    it = coll["items"]["value"]
    assert it["$tag"] == "ok", it
    return [(i["key"], i["view"]) for i in it["value"]]


def value(info):
    assert info["value"]["$tag"] == "ok", info["value"]
    return info["value"]["value"]


class Views(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built")

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="views-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ("Documents", "src", "zeta"):
            os.makedirs(os.path.join(self.tmp, d))
        self.write("Documents/old.txt", "old\n", age=40 * DAY)
        self.write("Documents/week.md", "# week\n", age=3 * DAY)
        self.write("src/main.py", "".join(f"line {i}\n" for i in range(30)), age=DAY)
        self.write("Big.bin", "x" * 5000)
        self.write(".hidden", "secret")
        with open(os.path.join(self.tmp, "pic.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + bytes(range(40)))
        self.explorers = []

    def write(self, rel, text, age=0):
        p = os.path.join(self.tmp, rel)
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, 0o640)
        if age:
            t = os.path.getmtime(p) - age
            os.utime(p, (t, t))

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who, features=["views"], providers=[])
        self.addCleanup(e.close)
        return e

    def test_entries_are_a_details_table_folders_first_hidden_marked(self):
        e = self.explorer()
        entries = kids(e.view([], 2)["view"])["entries"]
        self.assertEqual(entries["hints"]["layout"], "table")
        self.assertIn("details.size", entries["hints"]["columns"])
        keys = [k for k, _ in items(entries)]
        self.assertEqual(keys, ["Documents", "src", "zeta", ".hidden", "Big.bin", "pic.png"])
        hidden = {k: v["hints"].get("hidden", False) for k, v in items(entries)}
        self.assertTrue(hidden[".hidden"])
        self.assertFalse(hidden["Big.bin"])
        # a table reads each row one level down: the details record holds every column
        rows = dict(items(kids(e.view([], 3)["view"])["entries"]))
        big = value(kids(rows["Big.bin"])["details"])
        self.assertEqual((big["type"], big["size"], big["permissions"], big["folder"]),
                         ("application/octet-stream", 5000, "rw-r-----", False))
        doc = value(kids(rows["Documents"])["details"])
        self.assertEqual((doc["type"], doc["size"], doc["folder"]), ("inode/directory", None, True))
        self.assertEqual(value(kids(rows["pic.png"])["details"])["type"], "image/png")
        # the row doesn't read the Information panel (a group): only its own informations
        self.assertEqual(kids(rows["Big.bin"])["information"]["children"], {"$tag": "none"})

    def test_places_well_known_and_the_users_own(self):
        e = self.explorer()
        places = kids(e.view(["places"], 2)["view"])
        self.assertEqual([k for k, _ in items(places["standard"])], ["Documents"])
        self.assertEqual(items(places["mine"]), [])
        self.assertEqual(places["trash"]["hints"]["target"], ["entries", ".Trash"])
        e.perform(["entries", "src", "add-to-places"], {})
        e.perform(["entries", "src", "add-to-places"], {})          # once only
        with open(os.path.join(self.tmp, ".lisse-places")) as f:
            self.assertEqual(f.read(), "src\n")
        mine = items(kids(e.view(["places"], 2)["view"])["mine"])
        self.assertEqual([(k, v["hints"]["target"]) for k, v in mine], [("src", ["entries", "src"])])
        # a place is the folder's own node: it can be browsed from the sidebar
        inside = kids(e.view(["places", "mine", "src"], 2)["view"])
        self.assertEqual([k for k, _ in items(inside["entries"])], ["main.py"])
        e.perform(["places", "mine", "src", "remove-from-places"], {})
        self.assertEqual(items(kids(e.view(["places"], 2)["view"])["mine"]), [])

    def test_guest_cant_add_places(self):
        e = self.explorer("guest")
        with self.assertRaises(lisse.Fault) as c:
            e.perform(["entries", "src", "add-to-places"], {}, ["anything"])
        self.assertEqual(c.exception.code, "denied")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".lisse-places")))

    def test_timeline_is_relative_to_the_latest_change(self):
        e = self.explorer()
        dates = kids(e.view(["timeline"], 4)["view"])["dates"]
        got = {k: [f for f, _ in items(kids(v)["files"])] for k, v in items(dates)}
        self.assertEqual(sorted(got["today"]), ["Big.bin", "pic.png"])     # .hidden isn't shown
        self.assertEqual(got["yesterday"], ["src/main.py"])
        self.assertEqual(got["week"], ["Documents/week.md"])
        self.assertEqual(got["earlier"], ["Documents/old.txt"])
        self.assertNotIn("month", got)
        row = dict(items(kids(e.view(["timeline", "dates", "week"], 2)["view"])["files"]))["Documents/week.md"]
        self.assertEqual(row["hints"]["target"], ["entries", "Documents", "entries", "week.md"])
        # the row's details are values already read: the file's own node is one level down
        rowv = kids(e.view(["timeline", "dates", "week", "files", "Documents/week.md"], 1)["view"])
        self.assertEqual(value(rowv["details"])["type"], "text/markdown")
        self.assertIn("edit", kids(e.view(["timeline", "dates", "week", "files", "Documents/week.md",
                                           "open", "week.md"], 1)["view"]))

    def test_large_files(self):
        e = self.explorer()
        files = items(kids(e.view(["large-files"], 2)["view"])["files"])
        self.assertEqual(files[0][0], "Big.bin")
        self.assertEqual(files[1][0], "src/main.py")

    def test_information_panel(self):
        e = self.explorer()
        info = kids(e.view(["entries", "src", "entries", "main.py", "information"], 1)["view"])
        self.assertEqual(value(info["type"]), "text/x-python")
        self.assertEqual(value(info["preview"]).splitlines(), [f"line {i}" for i in range(10)])
        self.assertEqual(value(info["stat"])["permissions"], "rw-r-----")
        self.assertEqual(info["location"]["hints"]["target"], ["entries", "src"])
        pic = kids(e.view(["entries", "pic.png", "information"], 1)["view"])
        url = value(pic["preview"])
        self.assertTrue(url.startswith("data:image/png;base64,"))
        with open(os.path.join(self.tmp, "pic.png"), "rb") as f:
            self.assertEqual(base64.b64decode(url.split(",", 1)[1]), f.read())

    def test_properties_and_filter(self):
        e = self.explorer()
        props = kids(e.view(["properties"], 1)["view"])
        self.assertEqual(value(props["here"]), {"files": 3, "folders": 3, "hidden": 1})
        total = value(props["total"])
        self.assertEqual((total["files"], total["folders"]), (6, 3))
        got = e.perform(["filter"], {"text": "I"})["result"]
        self.assertEqual([x["name"] for x in got], [".hidden", "Big.bin", "pic.png"])



def mtime_at(path, t):
    os.utime(path, (t, t), follow_symlinks=False)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built")

    def setUp(self):
        self.box = os.path.realpath(tempfile.mkdtemp(prefix="views-"))
        self.addCleanup(shutil.rmtree, self.box, True)
        self.tmp = os.path.join(self.box, "root")
        os.makedirs(self.tmp)

    def p(self, rel):
        return os.path.join(self.tmp, rel)

    def write(self, rel, data, t=None):
        os.makedirs(os.path.dirname(self.p(rel)), exist_ok=True)
        with open(self.p(rel), "wb" if isinstance(data, bytes) else "w") as f:
            f.write(data)
        if t is not None:
            mtime_at(self.p(rel), t)

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who, features=["views"], providers=[])
        self.addCleanup(e.close)
        return e

    def rows(self, e, path):
        """{key: {child id: child view}} of the entries table at path (every row read, as a table does)."""
        entries = kids(e.view(path, 3)["view"])["entries"]
        return {k: kids(v) for k, v in items(entries)}, entries


class Details(Base):
    def setUp(self):
        super().setUp()
        self.write("d/f.txt", "hello")
        self.write("d/secret.txt", "s")
        os.makedirs(self.p("d/sub"))
        os.makedirs(self.p("d/.git"))
        self.write("d/.env", "K=V")
        os.symlink("f.txt", self.p("d/link"))
        os.symlink("nowhere", self.p("d/broken"))
        os.symlink("sub", self.p("d/dirlink"))
        with open(os.path.join(self.box, "outside.txt"), "w") as f:
            f.write("OUTSIDE SECRET")
        os.symlink(os.path.join(self.box, "outside.txt"), self.p("d/outlink"))
        os.chmod(self.p("d/secret.txt"), 0)
        os.makedirs(self.p("d/locked"))
        os.chmod(self.p("d/locked"), 0)
        self.addCleanup(os.chmod, self.p("d/locked"), 0o755)
        self.e = self.explorer()

    def test_a_row_for_every_kind(self):
        rows, _ = self.rows(self.e, ["entries", "d"])
        det = {k: value(v["details"]) for k, v in rows.items()}
        self.assertEqual({k: (d["kind"], d["type"], d["folder"]) for k, d in det.items()}, {
            "f.txt": ("file", "text/plain", False), "secret.txt": ("file", "text/plain", False),
            "sub": ("dir", "inode/directory", True), "locked": ("dir", "inode/directory", True),
            ".git": ("dir", "inode/directory", True), ".env": ("file", "application/octet-stream", False),
            "link": ("link", "inode/symlink", False), "broken": ("link", "inode/symlink", False),
            "dirlink": ("link", "inode/symlink", False), "outlink": ("link", "inode/symlink", False)})
        self.assertEqual(det["f.txt"]["size"], 5)
        self.assertIsNone(det["sub"]["size"])
        self.assertEqual(det["secret.txt"]["permissions"], "---------")
        self.assertEqual(det["locked"]["permissions"], "---------")
        self.assertEqual(det["link"]["permissions"], "rwxrwxrwx")                # the link's own, not f.txt's
        self.assertRegex(det["f.txt"]["modified"], r"^\d{4}-\d\d-\d\d \d\d:\d\d UTC$")
        self.assertIsInstance(det["f.txt"]["mtime"], (int, float))

    def test_contents_of_odd_entries(self):
        rows, _ = self.rows(self.e, ["entries", "d"])
        content = {k: v["content"]["value"] for k, v in rows.items() if "content" in v}
        self.assertEqual(content["link"], {"$tag": "ok", "value": "hello"})
        self.assertEqual(content["broken"]["value"]["code"], "not_found")
        self.assertEqual(content["secret.txt"]["$tag"], "err")
        self.assertEqual(content["outlink"]["value"]["code"], "denied")
        self.assertNotIn("OUTSIDE SECRET", repr(rows))                            # no leak through a link
        # an unreadable folder: listed with its details; opening it gives its fault, not a crash
        locked = kids(self.e.view(["entries", "d", "entries", "locked"], 2)["view"])["entries"]
        self.assertEqual(locked["items"]["value"]["$tag"], "err")

    def test_hidden_entries_are_marked_and_ordered_folders_first(self):
        _, entries = self.rows(self.e, ["entries", "d"])
        keys = [k for k, _ in items(entries)]
        self.assertEqual(keys, [".git", "locked", "sub", ".env", "broken", "dirlink", "f.txt", "link", "outlink",
                                "secret.txt"])
        hidden = {k for k, v in items(entries) if v["hints"].get("hidden")}
        self.assertEqual(hidden, {".git", ".env"})
        self.assertEqual(entries["hints"]["hidden"], "details.hidden")
        self.assertEqual(entries["hints"]["sort"]["first"], "details.folder")

    def test_names_sort_case_insensitively(self):
        for n in ("beta", "Alpha", "alpha2", "Zed", "_x"):
            self.write("c/" + n, "")
        os.makedirs(self.p("c/Bdir"))
        os.makedirs(self.p("c/adir"))
        keys = [k for k, _ in items(kids(self.e.view(["entries", "c"], 2)["view"])["entries"])]
        self.assertEqual(keys, ["adir", "Bdir", "_x", "Alpha", "alpha2", "beta", "Zed"])

    def test_information_panel_of_a_link(self):
        info = kids(self.e.view(["entries", "d", "entries", "link", "information"], 1)["view"])
        self.assertEqual(value(info["stat"])["target"], "f.txt")
        self.assertEqual(value(info["type"]), "inode/symlink")
        self.assertNotIn("preview", info)
        f = kids(self.e.view(["entries", "d", "entries", "f.txt", "information"], 1)["view"])
        self.assertIsNone(value(f["stat"])["target"])


class Timeline(Base):
    D = 20000                     # a day number: D * 86400 is midnight UTC

    def setUp(self):
        super().setUp()
        midnight = self.D * DAY
        self.files = {"today-late.txt": midnight + 100, "today-0.txt": midnight,
                      "yesterday-last.txt": midnight - 1, "yesterday-0.txt": midnight - DAY,
                      "d6.txt": midnight - 6 * DAY + 5, "d7.txt": midnight - 7 * DAY + 5,
                      "d30.txt": midnight - 30 * DAY + 5, "d31.txt": midnight - 31 * DAY + 5, "epoch.txt": 0,
                      "sub/deep/nested.txt": midnight - DAY + 5, ".hidden.txt": midnight - DAY,
                      ".cache/inside.txt": midnight + 50}
        for rel, t in self.files.items():
            self.write(rel, rel, t)
        os.symlink("today-0.txt", self.p("alink"))
        mtime_at(self.p("alink"), midnight + 99)

    def test_buckets_at_day_boundaries(self):
        e = self.explorer()
        dates = kids(e.view(["timeline"], 4)["view"])["dates"]
        got = {k: sorted(f for f, _ in items(kids(v)["files"])) for k, v in items(dates)}
        self.assertEqual(got, {
            "today": ["today-0.txt", "today-late.txt"],
            "yesterday": ["sub/deep/nested.txt", "yesterday-0.txt", "yesterday-last.txt"],
            "week": ["d6.txt"], "month": ["d30.txt", "d7.txt"], "earlier": ["d31.txt", "epoch.txt"]})
        self.assertEqual([k for k, _ in items(dates)], ["today", "yesterday", "week", "month", "earlier"])
        titles = {k: v["title"] for k, v in items(dates)}
        self.assertEqual(titles["yesterday"], "Modified yesterday (3)")

    def test_rows_newest_first_with_details(self):
        e = self.explorer()
        files = kids(e.view(["timeline", "dates", "yesterday"], 3)["view"])["files"]
        self.assertEqual([k for k, _ in items(files)], ["yesterday-last.txt", "sub/deep/nested.txt", "yesterday-0.txt"])
        row = dict(items(files))["sub/deep/nested.txt"]
        self.assertEqual(row["hints"]["target"], ["entries", "sub", "entries", "deep", "entries", "nested.txt"])
        d = value(kids(row)["details"])
        self.assertEqual((d["name"], d["size"], d["mtime"]), ("nested.txt", 19, self.D * DAY - DAY + 5))

    def test_an_empty_root_has_no_buckets(self):
        shutil.rmtree(self.tmp)
        os.makedirs(self.tmp)
        e = self.explorer()
        self.assertEqual(items(kids(e.view(["timeline"], 2)["view"])["dates"]), [])
        self.assertEqual(items(kids(e.view(["large-files"], 2)["view"])["files"]), [])


class LargeFiles(Base):
    def test_the_fifty_largest_in_order(self):
        for i in range(55):
            self.write(f"{'a' if i % 2 else 'b'}/f{i:02}.bin", "x" * (100 + i))
        self.write(".hidden/huge.bin", "x" * 10000)
        self.write("dir with space/é.bin", "x" * 5000)
        os.symlink("a/f01.bin", self.p("biglink"))
        e = self.explorer()
        files = items(kids(e.view(["large-files"], 2)["view"])["files"])
        keys = [k for k, _ in files]
        self.assertEqual(len(keys), 50)
        self.assertEqual(keys[0], "dir with space/é.bin")
        self.assertEqual(keys[1:4], ["b/f54.bin", "a/f53.bin", "b/f52.bin"])
        self.assertEqual(keys[-1], "b/f06.bin")
        self.assertNotIn(".hidden/huge.bin", keys)
        self.assertEqual(dict(files)["dir with space/é.bin"]["hints"]["target"],
                         ["entries", "dir with space", "entries", "é.bin"])


class Places(Base):
    def setUp(self):
        super().setUp()
        for d in ("Music", "Documents/inner", "work/deep"):
            os.makedirs(self.p(d))
        self.write("Pictures", "a file named like a place")

    def places(self, e):
        return kids(e.view(["places"], 2)["view"])

    def mine(self, e):
        return [(k, v["hints"]["target"]) for k, v in items(self.places(e)["mine"])]

    def test_well_known_folders_only(self):
        e = self.explorer()
        self.assertEqual([k for k, _ in items(self.places(e)["standard"])], ["Documents", "Music"])
        std = dict(items(self.places(e)["standard"]))
        self.assertEqual(std["Music"]["icon"], "music")
        self.assertEqual(std["Music"]["hints"]["target"], ["entries", "Music"])

    def test_add_remove_and_persistence(self):
        e = self.explorer()
        e.perform(["entries", "work", "entries", "deep", "add-to-places"], {})
        e.perform(["entries", "Music", "add-to-places"], {})
        self.assertEqual(e.perform(["entries", "Music", "add-to-places"], {})["result"], "already in Places")
        self.assertEqual(self.mine(e), [("work/deep", ["entries", "work", "entries", "deep"]),
                                        ("Music", ["entries", "Music"])])
        again = self.explorer()                                  # a new server: kept in ROOT/.lisse-places
        self.assertEqual([k for k, _ in self.mine(again)], ["work/deep", "Music"])
        again.perform(["places", "mine", "work/deep", "remove-from-places"], {})
        self.assertEqual([k for k, _ in self.mine(e)], ["Music"])
        with open(self.p(".lisse-places")) as f:
            self.assertEqual(f.read(), "Music\n")

    def test_a_folder_whose_path_holds_the_roots_path(self):
        nested = self.tmp + "/x" + self.tmp + "/y"                # ROOT/x/<ROOT>/y: "ROOT/" appears twice
        os.makedirs(nested)
        e = self.explorer()
        path = ["entries", "x"] + [s for part in self.tmp.strip("/").split("/") for s in ("entries", part)] + \
            ["entries", "y"]
        e.perform(path + ["add-to-places"], {})
        [(k, target)] = self.mine(e)
        self.assertEqual(k, "x" + self.tmp + "/y")
        self.assertEqual(target, path)
        self.assertEqual(kids(e.view(["places", "mine", k], 2)["view"])["entries"]["items"]["value"]["$tag"], "ok")

    def test_a_hand_edited_places_file(self):
        with open(self.p(".lisse-places"), "w") as f:
            f.write("\n  Music  \n\nMusic\ngone\n../..\n" + self.box + "\n")
        with open(os.path.join(self.box, "outside.txt"), "w") as f:
            f.write("x")
        e = self.explorer()
        mine = self.places(e)["mine"]
        self.assertEqual(mine["items"]["value"]["$tag"], "err")         # a duplicate key: the collection says so
        with open(self.p(".lisse-places"), "w") as f:
            f.write("Music\ngone\n../..\n")
        mine = dict(items(self.places(e)["mine"]))
        self.assertEqual(list(mine), ["Music", "gone", "../.."])
        for k in ("gone", "../.."):                                      # nothing listed, nothing outside root
            entries = kids(e.view(["places", "mine", k], 2)["view"])["entries"]
            self.assertEqual(entries["items"]["value"]["$tag"], "err", k)
        self.assertNotIn("outside.txt", repr(e.view(["places", "mine", "../.."], 3)))

    def test_guest_cant_add_or_remove(self):
        self.explorer().perform(["entries", "Music", "add-to-places"], {})
        g = self.explorer("guest")
        for path in (["entries", "work", "add-to-places"], ["places", "mine", "Music", "remove-from-places"]):
            with self.assertRaises(lisse.Fault) as c:
                g.perform(path, {}, ["anything"])
            self.assertEqual(c.exception.code, "denied")
        with open(self.p(".lisse-places")) as f:
            self.assertEqual(f.read(), "Music\n")
        self.assertEqual([k for k, _ in self.mine(g)], ["Music"])          # but reads them

    def test_trash_place_counts_items(self):
        e = self.explorer()
        trash = kids(self.places(e)["trash"])
        self.assertEqual(value(list(trash.values())[0]), 0)
        self.write(".Trash/files/a", "")
        self.write(".Trash/files/b", "")
        self.write(".Trash/info/a.trashinfo", "")
        self.write(".Trash/organize-undo", "")
        trash = kids(self.places(e)["trash"])
        self.assertEqual(value(list(trash.values())[0]), 2)


class Panel(Base):
    def info(self, e, rel):
        path = [s for part in rel.split("/") for s in ("entries", part)]
        return kids(e.view(path + ["information"], 1)["view"])

    def test_previews(self):
        self.write("short.md", "one\ntwo")
        self.write("bad.txt", b"ok\n\xff\xfe broken\n")
        self.write("data.bin", b"\x00\x01")
        self.write("big.png", b"\x89PNG" + b"\0" * 70000)
        self.write("empty.png", b"")
        self.write("x.svg", "<svg/>")
        e = self.explorer()
        self.assertEqual(value(self.info(e, "short.md")["preview"]), "one\ntwo")
        self.assertEqual(value(self.info(e, "bad.txt")["preview"]), "ok\n\ufffd\ufffd broken\n")
        self.assertNotIn("preview", self.info(e, "data.bin"))
        self.assertIsNone(value(self.info(e, "big.png")["preview"]))                  # over 64 KiB: none
        self.assertEqual(value(self.info(e, "empty.png")["preview"]), "data:image/png;base64,")
        self.assertEqual(value(self.info(e, "x.svg")["preview"]), "<svg/>")             # textual

    def test_base64_matches_python(self):
        e = self.explorer()
        samples = [b"", b"f", b"fo", b"foo", b"foob", b"fooba", b"foobar", bytes(range(256))]
        got = e.rt.run("map(xs, x => features.views.base64(bytes.from_list(x)))", {"xs": [list(b) for b in samples]})
        self.assertEqual(got, [base64.b64encode(b).decode() for b in samples])

    def test_location_and_properties(self):
        self.write("a/b/c.txt", "c")
        self.write("a/.h", "h")
        os.makedirs(self.p("empty"))
        e = self.explorer()
        loc = self.info(e, "a/b/c.txt")["location"]
        self.assertEqual((value(loc), loc["hints"]["target"]), ("/a/b", ["entries", "a", "entries", "b"]))
        self.assertEqual(value(self.info(e, "a/.h")["location"]), "/a")
        props = kids(e.view(["entries", "empty", "properties"], 1)["view"])
        self.assertEqual(value(props["here"]), {"files": 0, "folders": 0, "hidden": 0})
        self.assertEqual(value(props["total"])["files"], 0)
        props = kids(e.view(["entries", "a", "properties"], 1)["view"])
        self.assertEqual(value(props["here"]), {"files": 1, "folders": 1, "hidden": 1})
        self.assertEqual(value(props["total"])["files"], 2)

    def test_filter(self):
        for n in ("Café.txt", "CAFE.md", "other", ".café"):
            self.write("f/" + n, "")
        e = self.explorer()
        names = lambda t: [x["name"] for x in e.perform(["entries", "f", "filter"], {"text": t})["result"]]
        self.assertEqual(sorted(names("café")), [".café", "Café.txt"])
        self.assertEqual(sorted(names("")), [".café", "CAFE.md", "Café.txt", "other"])
        self.assertEqual(names("zzz"), [])
        g = self.explorer("guest")                                          # a read: guests may filter
        self.assertEqual(len(g.perform(["entries", "f", "filter"], {"text": "o"})["result"]), 1)


if __name__ == "__main__":
    unittest.main()
