"""features/organize.lis: Trash (freedesktop layout), move / copy / duplicate with conflicts, batch renames, templates,
undo, through server.Explorer (what the web page calls), under the owner policy (rename and remove: `ask`) and the
guest policy. Needs cu-fs built (coreutils/target/debug/cu-fs)."""
import os
import shutil
import sys
import tempfile
import unittest

FILES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.dirname(os.path.dirname(FILES)), FILES]
import lisse            # noqa: E402
import server           # noqa: E402

DOCS = ["entries", "docs"]


def kids(view):
    return {c["id"]: c for c in view["children"]["value"]}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs is not built")

    def setUp(self):
        self.box = os.path.realpath(tempfile.mkdtemp(prefix="organize-"))     # root's parent: nothing may land here
        self.addCleanup(shutil.rmtree, self.box, True)
        self.tmp = os.path.join(self.box, "root")
        os.makedirs(self.tmp)
        for path, text in [("docs/a.txt", "alpha"), ("docs/b.txt", "beta"), ("docs/sub/c.txt", "gamma"),
                           ("Templates/letter.txt", "Dear ,")]:
            os.makedirs(os.path.dirname(self.p(path)), exist_ok=True)
            with open(self.p(path), "w") as f:
                f.write(text)
        self.explorers = []

    def tearDown(self):
        for e in self.explorers:
            e.close()

    def p(self, rel):
        return os.path.join(self.tmp, rel)

    def ls(self, rel=""):
        return sorted(os.listdir(self.p(rel)))

    def explorer(self, who="owner"):
        e = server.Explorer(self.tmp, who, features=["organize"], providers=[])
        self.explorers.append(e)
        return e

    def approve(self, e, path, values=None):
        """Perform, approving exactly what the server asks (as the page does): (approval lines or None, result)."""
        values = values or {}
        a = e.perform(path, values)
        if "approval" not in a:
            return None, a["result"]
        return a["approval"], e.perform(path, values, a["approval"])["result"]

    def ref(self, rel):
        return f'ref("File", "{self.p(rel)}")'

    def write(self, rel, text):
        os.makedirs(os.path.dirname(self.p(rel)), exist_ok=True)
        with open(self.p(rel), "w") as f:
            f.write(text)

    def read(self, rel):
        with open(self.p(rel)) as f:
            return f.read()

    def snapshot(self):
        """Every path under root with its content (None for a folder) and mode: what "nothing changed" compares."""
        out = {}
        for d, ds, fs in os.walk(self.tmp):
            for n in ds + fs:
                q = os.path.join(d, n)
                st = os.lstat(q)
                data = None
                if not (os.path.isdir(q) or os.path.islink(q)):
                    with open(q, "rb") as f:
                        data = f.read()
                out[os.path.relpath(q, self.tmp)] = (data, st.st_mode)
        return out

    def fault(self, path, values=None):
        """The fault performing (and approving) the action gives."""
        with self.assertRaises(lisse.Fault) as c:
            self.approve(self.e, path, values)
        return c.exception

    def outside(self):
        """Entries next to root (a temp folder of its own): anything that escaped."""
        return sorted(n for n in os.listdir(self.box) if n != "root")


class Organize(Base):
    # ------------------------------------------------------------------------------------------------ trash

    def test_trash_and_restore_follow_the_freedesktop_layout(self):
        e = self.explorer()
        lines, _ = self.approve(e, DOCS + ["entries", "a.txt", "organize", "move-to-trash"])
        # the rename is known before running (approvable); writing .trashinfo is a stream: "and what they lead to"
        self.assertEqual(lines[3], f'fs.rename {{of: {self.ref("docs/a.txt")}, to: {self.ref(".Trash/files/a.txt")}}}')
        self.assertEqual(lines[-1], "and what they lead to")
        self.assertEqual(self.ls(".Trash/files"), ["a.txt"])
        with open(self.p(".Trash/info/a.txt.trashinfo")) as f:
            info = f.read().splitlines()
        self.assertEqual(info[:2], ["[Trash Info]", f"Path={self.p('docs/a.txt')}"])
        self.assertRegex(info[2], r"^DeletionDate=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
        # a second a.txt trashed gets another name
        with open(self.p("docs/a.txt"), "w") as f:
            f.write("again")
        self.approve(e, DOCS + ["entries", "a.txt", "organize", "move-to-trash"])
        self.assertEqual(self.ls(".Trash/files"), ["a (2).txt", "a.txt"])
        items = kids(e.view(["trash"])["view"])["items"]["items"]["value"]["value"]
        self.assertEqual([i["key"] for i in items], ["a (2).txt", "a.txt"])
        item = kids(e.view(["trash", "items", "a.txt"])["view"])
        self.assertEqual(item["original"]["value"]["value"], "/docs/a.txt")
        # Restore: exactly two invocations, both named in the approval
        self.assertEqual(self.approve(e, ["trash", "items", "a (2).txt", "restore"])[0],
                         [f'fs.rename {{of: {self.ref(".Trash/files/a (2).txt")}, to: {self.ref("docs/a.txt")}}}',
                          f'fs.remove {{of: {self.ref(".Trash/info/a (2).txt.trashinfo")}}}'])
        with open(self.p("docs/a.txt")) as f:
            self.assertEqual(f.read(), "again")
        # the other one can't go back where something is now: restore as another name
        with self.assertRaises(lisse.Fault) as c:
            self.approve(e, ["trash", "items", "a.txt", "restore"])
        self.assertEqual(c.exception.code, "exists")
        self.approve(e, ["trash", "items", "a.txt", "restore-as"], {"name": "a-old.txt"})
        self.assertEqual(self.ls("docs"), ["a-old.txt", "a.txt", "b.txt", "sub"])
        self.assertEqual(self.ls(".Trash/info"), [])

    def test_folders_go_to_trash_whole_and_delete_permanently_and_empty(self):
        e = self.explorer()
        self.approve(e, DOCS + ["entries", "sub", "organize", "move-to-trash"])
        self.approve(e, DOCS + ["entries", "b.txt", "organize", "move-to-trash"])
        self.assertEqual(self.ls(".Trash/files/sub"), ["c.txt"])
        lines, _ = self.approve(e, ["trash", "items", "b.txt", "delete-permanently"])
        self.assertEqual(lines, [f'fs.remove {{of: {self.ref(".Trash/files/b.txt")}}}',
                                 f'fs.remove {{of: {self.ref(".Trash/info/b.txt.trashinfo")}}}'])
        lines, _ = self.approve(e, ["trash", "empty"])
        self.assertIn(f'fs.rename {{of: {self.ref(".Trash")}, to: {self.ref(".Trash-emptying")}}}', lines)
        self.assertEqual(self.ls(), ["Templates", "docs"])

    # ------------------------------------------------------------------------------------------------ move, copy

    def test_move_conflicts_ask_skip_keep_both_overwrite(self):
        e = self.explorer()
        with open(self.p("docs/sub/a.txt"), "w") as f:
            f.write("there")
        at = DOCS + ["entries", "a.txt", "organize", "move-to"]
        # "ask": the rename is tried (approved), fails with exists, and the action says so
        with self.assertRaises(lisse.Fault) as c:
            self.approve(e, at, {"dest": "/docs/sub"})
        self.assertEqual(c.exception.code, "exists")
        self.assertEqual(self.approve(e, at, {"dest": "/docs/sub", "on_conflict": "skip"})[1][0]["result"],
                         "skipped (exists)")
        r = self.approve(e, at, {"dest": "/docs/sub", "on_conflict": "keep both"})[1]
        self.assertEqual(r, [{"from": "/docs/a.txt", "to": "/docs/sub/a (2).txt", "result": "moved"}])
        self.approve(e, DOCS + ["entries", "b.txt", "organize", "move-to"], {"dest": "/docs/sub",
                                                                            "on_conflict": "overwrite"})
        with open(self.p("docs/sub/b.txt")) as f:
            self.assertEqual(f.read(), "beta")
        self.assertEqual(self.ls("docs/sub"), ["a (2).txt", "a.txt", "b.txt", "c.txt"])

    def test_destination_options_are_the_folders(self):
        e = self.explorer()
        view = kids(kids(e.view(DOCS + ["entries", "a.txt"], 3)["view"])["organize"])["move-to"]
        dest = [i for i in view["inputs"] if i["name"] == "dest"][0]
        self.assertEqual(dest["options"]["value"], ["/", "/Templates", "/docs", "/docs/sub"])
        self.assertEqual(view["availability"], {"$tag": "ask"})     # a Lisse function: judged by what it requires

    def test_copy_and_duplicate_need_no_approval(self):
        e = self.explorer()
        lines, r = self.approve(e, DOCS + ["entries", "sub", "organize", "duplicate"])
        self.assertIsNone(lines)
        self.assertEqual(r[0]["to"], "/docs/sub copy")
        self.approve(e, DOCS + ["entries", "sub", "organize", "duplicate"])
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub", "sub copy", "sub copy 2"])
        self.assertEqual(self.ls("docs/sub copy 2"), ["c.txt"])
        # a folder into itself is refused, reported
        with self.assertRaises(lisse.Fault):
            self.approve(e, DOCS + ["entries", "sub", "organize", "copy-to"], {"dest": "/docs/sub"})
        self.assertEqual(self.ls("docs/sub"), ["c.txt"])

    def test_new_from_template(self):
        e = self.explorer()
        self.approve(e, DOCS + ["new-from-template"], {"template": "letter.txt", "name": "to-bob.txt"})
        with open(self.p("docs/to-bob.txt")) as f:
            self.assertEqual(f.read(), "Dear ,")

    # ------------------------------------------------------------------------------------------------ batch, undo

    def test_batch_rename_one_approval_listing_every_rename_then_undo(self):
        e = self.explorer()
        at = DOCS + ["batch", "all", "rename-counter"]
        lines, r = self.approve(e, at, {"pattern": "note ##", "only": "*.txt"})
        self.assertEqual(lines, [
            f'fs.rename {{of: {self.ref("docs/a.txt")}, to: {self.ref("docs/note 01.txt")}}}',
            f'fs.rename {{of: {self.ref("docs/b.txt")}, to: {self.ref("docs/note 02.txt")}}}',
            "and what they lead to"])                     # the undo journal (a stream write) after them
        self.assertEqual([x["result"] for x in r], ["renamed", "renamed"])
        self.assertEqual(self.ls("docs"), ["note 01.txt", "note 02.txt", "sub"])
        lines, _ = self.approve(e, ["undo", "last", "undo"])
        self.assertEqual(len(lines), 3)                   # two renames back, the journal removed: nothing dynamic
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub"])
        self.assertEqual(kids(e.view([])["view"])["undo"]["items"]["value"]["value"], [])

    def test_batch_rename_chains_go_through_temporary_names(self):
        e = self.explorer()
        # a -> b and b -> c: b is another entry's old name, so two phases
        _, r = self.approve(e, DOCS + ["batch", "all", "change-extension"], {"from": "txt", "to": "md"})
        self.assertEqual(self.ls("docs"), ["a.md", "b.md", "sub"])
        self.approve(e, DOCS + ["batch", "all", "rename-counter"], {"pattern": "#", "only": "*.md", "start": 1})
        self.approve(e, DOCS + ["batch", "all", "rename-counter"], {"pattern": "#", "only": "*.md", "start": 2})
        self.assertEqual(self.ls("docs"), ["2.md", "3.md", "sub"])
        with open(self.p("docs/2.md")) as f:
            self.assertEqual(f.read(), "alpha")

    def test_batch_collisions_are_refused_before_anything_runs(self):
        e = self.explorer()
        # the owner is asked first (the action requires a rename, which needs approval); the plan is refused when it
        # runs, before any rename
        with self.assertRaises(lisse.Fault) as c:
            self.approve(e, DOCS + ["batch", "all", "find-replace"], {"find": "a", "replace_with": "b"})
        self.assertEqual(c.exception.code, "conflict")
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub"])

    def test_batch_partial_failure_is_reported_and_the_rest_goes_on(self):
        e = self.explorer()
        os.makedirs(self.p("dest/a.txt"))                 # a folder is where a.txt would go
        _, r = self.approve(e, DOCS + ["batch", "all", "move-matching"],
                            {"only": "*.txt", "dest": "/dest", "on_conflict": "overwrite"})
        self.assertEqual([x["result"] for x in r], ["error: a folder is there (not overwritten)", "moved"])
        self.assertEqual(self.ls("dest"), ["a.txt", "b.txt"])
        self.assertEqual(self.ls("docs"), ["a.txt", "sub"])

    def test_batch_trash(self):
        e = self.explorer()
        lines, r = self.approve(e, DOCS + ["batch", "all", "trash-matching"], {"only": "*.txt"})
        self.assertEqual(sum(1 for l in lines if l.startswith("fs.rename")), 2)
        self.assertEqual(self.ls(".Trash/info"), ["a.txt.trashinfo", "b.txt.trashinfo"])

    # ------------------------------------------------------------------------------------------------ guest

    def test_guest_sees_denied_and_is_refused(self):
        e = self.explorer("guest")
        node = kids(e.view(DOCS + ["entries", "a.txt"], 3)["view"])
        org = kids(node["organize"])
        # U7: each Lisse-function action says what it requires, so a guest sees it refused before giving inputs
        self.assertEqual({k: v["availability"] for k, v in org.items()},
                         {k: {"$tag": "denied"} for k in ("move-to-trash", "move-to", "copy-to", "duplicate")})
        self.assertEqual({k: node[k]["availability"] for k in ("edit", "rename")},
                         {"edit": {"$tag": "denied"}, "rename": {"$tag": "denied"}})
        folder = kids(e.view(DOCS, 1)["view"])
        self.assertEqual(folder["new-file"]["availability"], {"$tag": "denied"})
        with self.assertRaises(lisse.Fault) as c:
            e.perform(DOCS + ["entries", "a.txt", "organize", "move-to-trash"], {}, ["anything"])
        self.assertEqual(c.exception.code, "failed")
        self.assertIn("denied", c.exception.message)
        # a batch reports each entry: it doesn't fail as a whole (partial failure is a table, not a fault)
        r = e.perform(DOCS + ["batch", "all", "rename-counter"], {"pattern": "x #"}, ["anything"])["result"]
        self.assertTrue(all(x["result"].startswith("error: denied") for x in r), r)
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub"])
        self.assertFalse(os.path.exists(self.p(".Trash")))

    def test_owner_sees_what_needs_approval(self):
        e = self.explorer()
        node = kids(e.view(DOCS + ["entries", "a.txt"], 3)["view"])
        org = kids(node["organize"])
        # the owner's policy asks for renames and removals, allows creating and writing
        self.assertEqual({k: v["availability"]["$tag"] for k, v in org.items()},
                         {"move-to-trash": "ask", "move-to": "ask", "copy-to": "allowed", "duplicate": "allowed"})
        self.assertEqual((node["edit"]["availability"]["$tag"], node["rename"]["availability"]["$tag"]),
                         ("allowed", "ask"))

    # ------------------------------------------------------------------------------------------------ the finding

    def test_a_plan_through_an_interface_is_never_approvable(self):
        """Why organize.lis calls fs.rename / fs.remove and not cu.rm / interfaces: the first invocation would be
        interfaces.resolve, a standard operation, and ux.availability answers #unknown: the frontend doesn't
        elevate, and the ask is refused."""
        e = self.explorer()
        src = ('ux.availability(ux.action({title: "x", effect: () => Extension.flat_map(interfaces.resolve('
               '"cu.entry:Removable", ref("File", p)), d => d.remove())}), {})')
        fe, _ = e.frontend()
        self.assertEqual(e.rt.execute(e.rt.run(src, {"p": self.p("docs/a.txt")}), fe.context).tag, "unknown")
        direct = src.replace('Extension.flat_map(interfaces.resolve("cu.entry:Removable", ref("File", p)), '
                             'd => d.remove())', 'fs.remove({of: ref("File", p)})')
        self.assertEqual(e.rt.execute(e.rt.run(direct, {"p": self.p("docs/a.txt")}), fe.context).tag, "ask")



ODD = ["a b.txt", "100%.txt", "café ☕.txt", "new\nline.txt", "%41.txt", "tab\there.txt"]
BATCH = DOCS + ["batch", "all"]


def at(name, action):
    return DOCS + ["entries", name, "organize", action]


class Trash(Base):
    def setUp(self):
        super().setUp()
        self.e = self.explorer()

    def trash(self, name):
        return self.approve(self.e, at(name, "move-to-trash"))

    def items(self):
        return [i["key"] for i in kids(self.e.view(["trash"])["view"])["items"]["items"]["value"]["value"]]

    def info(self, name):
        return {c["id"]: c["value"]["value"] for c in self.e.view(["trash", "items", name], 1)["view"]["children"]
                ["value"] if c["kind"] == "information"}

    def test_odd_names_round_trip(self):
        for n in ODD:
            self.write("docs/" + n, "content of " + n)
        for n in ODD:
            self.trash(n)
        self.assertEqual(sorted(self.items()), sorted(ODD))
        # Path= is %-escaped byte by byte (UTF-8), "/" kept: one line whatever the name
        self.assertEqual(self.read(".Trash/info/new\nline.txt.trashinfo").splitlines()[1],
                         f"Path={self.tmp}/docs/new%0Aline.txt")
        self.assertEqual(self.read(".Trash/info/café ☕.txt.trashinfo").splitlines()[1],
                         f"Path={self.tmp}/docs/caf%C3%A9%20%E2%98%95.txt")
        self.assertEqual(self.read(".Trash/info/100%.txt.trashinfo").splitlines()[1],
                         f"Path={self.tmp}/docs/100%25.txt")
        self.assertEqual(self.read(".Trash/info/%41.txt.trashinfo").splitlines()[1], f"Path={self.tmp}/docs/%2541.txt")
        for n in ODD:
            self.assertEqual(self.info(n)["original"], "/docs/" + n)
            self.approve(self.e, ["trash", "items", n, "restore"])
        for n in ODD:
            self.assertEqual(self.read("docs/" + n), "content of " + n)
        self.assertEqual(self.ls(".Trash/files"), [])
        self.assertEqual(self.ls(".Trash/info"), [])

    def test_same_name_trashed_three_times(self):
        for text in ("one", "two", "three"):
            self.write("docs/a.txt", text)
            self.trash("a.txt")
        self.assertEqual(self.ls(".Trash/files"), ["a (2).txt", "a (3).txt", "a.txt"])
        self.assertEqual(self.read(".Trash/files/a (3).txt"), "three")
        for n in ("a.txt", "a (2).txt", "a (3).txt"):
            self.assertEqual(self.info(n)["original"], "/docs/a.txt")      # all from the same place
        self.approve(self.e, ["trash", "items", "a (2).txt", "restore"])
        self.assertEqual(self.read("docs/a.txt"), "two")
        # restoring another onto the now taken name: refused, nothing replaced, still in the trash
        self.assertEqual(self.fault(["trash", "items", "a (3).txt", "restore"]).code, "exists")
        self.assertEqual(self.read("docs/a.txt"), "two")
        self.assertIn("a (3).txt", self.items())
        self.assertEqual(self.fault(["trash", "items", "a.txt", "restore-as"], {"name": "a.txt"}).code, "exists")
        self.approve(self.e, ["trash", "items", "a.txt", "restore-as"], {"name": "a one.txt"})
        self.assertEqual(self.read("docs/a one.txt"), "one")
        self.assertEqual(self.items(), ["a (3).txt"])

    def test_a_trashed_name_that_already_ends_in_a_number(self):
        self.write("docs/a (2).txt", "x")
        self.trash("a.txt")
        self.write("docs/a.txt", "again")
        self.trash("a.txt")
        self.trash("a (2).txt")
        self.assertEqual(self.ls(".Trash/files"), ["a (2) (2).txt", "a (2).txt", "a.txt"])
        self.assertEqual(self.info("a (2) (2).txt")["original"], "/docs/a (2).txt")

    def test_restore_when_the_folder_is_gone(self):
        self.trash("sub")
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs"})       # nothing (unchanged)
        self.approve(self.e, ["entries", "docs", "organize", "move-to-trash"])  # the whole folder, sub's parent
        self.assertNotIn("docs", self.ls())
        self.assertEqual(self.fault(["trash", "items", "sub", "restore"]).code, "not_found")
        self.assertEqual(sorted(self.items()), ["docs", "sub"])
        self.approve(self.e, ["trash", "items", "docs", "restore"])
        self.approve(self.e, ["trash", "items", "sub", "restore"])
        self.assertEqual(self.read("docs/sub/c.txt"), "gamma")

    def test_an_item_without_info(self):
        self.write(".Trash/files/stray.txt", "s")
        os.makedirs(self.p(".Trash/info"))
        info = self.info("stray.txt")
        self.assertEqual(info["original"], "(no .trashinfo)")
        self.assertEqual(self.fault(["trash", "items", "stray.txt", "restore"]).code, "not_found")
        lines, _ = self.approve(self.e, ["trash", "items", "stray.txt", "delete-permanently"])
        self.assertEqual(lines[0], f'fs.remove {{of: {self.ref(".Trash/files/stray.txt")}}}')
        self.assertEqual(self.items(), [])

    def test_corrupt_info_files_never_restore_outside_root(self):
        os.makedirs(self.p(".Trash/info"))
        cases = {"abs.txt": "[Trash Info]\nPath=" + self.box + "/escaped-abs\n",
                 "dots.txt": f"[Trash Info]\nPath={self.tmp}/docs/../../escaped-dots\n",
                 "pct.txt": f"[Trash Info]\nPath={self.tmp}/%2E%2E/escaped-pct\n",
                 "bad.txt": "[Trash Info]\nPath=%zz%\nDeletionDate=never\n",
                 "rel.txt": "[Trash Info]\nPath=../escaped-rel\n",
                 "empty.txt": ""}
        for n, text in cases.items():
            self.write(".Trash/files/" + n, n)
            self.write(".Trash/info/" + n + ".trashinfo", text)
        self.assertEqual(sorted(self.items()), sorted(cases))
        for n in cases:
            with self.assertRaises(lisse.Fault, msg=n):
                self.approve(self.e, ["trash", "items", n, "restore"])
            with self.assertRaises(lisse.Fault, msg=n):
                self.approve(self.e, ["trash", "items", n, "restore-as"], {"name": "../../escaped-as"})
        self.assertEqual(self.outside(), [])
        self.assertEqual(sorted(self.ls(".Trash/files")), sorted(cases))

    def test_trash_internals_get_no_actions_and_batches_skip_the_trash(self):
        self.trash("a.txt")
        trash_view = kids(self.e.view(["entries", ".Trash"], 1)["view"])
        self.assertNotIn("organize", trash_view)
        self.assertNotIn("batch", trash_view)
        inside = kids(self.e.view(["entries", ".Trash", "entries", "files", "entries", "a.txt"], 1)["view"])
        self.assertNotIn("organize", inside)
        top = ["batch", "all", "rename-counter"]
        _, r = self.approve(self.e, top, {"pattern": "x #", "only": "*"})
        self.assertNotIn("/.Trash", [x["from"] for x in r])
        self.assertIn(".Trash", self.ls())

    def test_folder_round_trip_and_delete_permanently_names_every_removal_it_can(self):
        self.write("docs/sub/deeper/d.txt", "d")
        self.trash("sub")
        self.assertEqual(self.ls(".Trash/files/sub"), ["c.txt", "deeper"])
        lines, _ = self.approve(self.e, ["trash", "items", "sub", "delete-permanently"])
        self.assertEqual(lines[-1], "and what they lead to")          # a folder: listed first, so not exact
        self.assertEqual(self.ls(".Trash/files"), [])
        self.assertEqual(self.ls(".Trash/info"), [])

    def test_empty_trash_twice_and_over_a_leftover(self):
        self.trash("a.txt")
        self.write(".Trash-emptying/old/x", "leftover of a failed emptying")
        self.approve(self.e, ["trash", "empty"])
        self.assertEqual(self.ls(), ["Templates", "docs"])
        self.assertEqual(self.items(), [])
        with self.assertRaises(lisse.Fault):                              # nothing to empty: .Trash isn't there
            self.approve(self.e, ["trash", "empty"])
        self.assertEqual(self.ls(), ["Templates", "docs"])

    def test_deletion_date_and_listing_columns(self):
        self.trash("a.txt")
        self.assertRegex(self.info("a.txt")["deleted"], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$")
        coll = kids(self.e.view(["trash"])["view"])["items"]
        self.assertEqual(coll["hints"]["columns"], ["original", "deleted"])


class MoveCopy(Base):
    def setUp(self):
        super().setUp()
        self.e = self.explorer()
        self.write("docs/sub/a.txt", "there")

    def test_copy_conflict_policies(self):
        to = at("a.txt", "copy-to")
        self.assertEqual(self.fault(to, {"dest": "/docs/sub"}).code, "exists")
        self.assertEqual(self.read("docs/sub/a.txt"), "there")
        self.assertEqual(self.approve(self.e, to, {"dest": "/docs/sub", "on_conflict": "skip"})[1][0]["result"],
                         "skipped (exists)")
        for n in (2, 3):
            r = self.approve(self.e, to, {"dest": "/docs/sub", "on_conflict": "keep both"})[1]
            self.assertEqual(r, [{"from": "/docs/a.txt", "to": f"/docs/sub/a ({n}).txt", "result": "copied"}])
        lines, r = self.approve(self.e, to, {"dest": "/docs/sub", "on_conflict": "overwrite"})
        self.assertIsNone(lines)                                         # a copy replaces in place: no approval
        self.assertEqual(self.read("docs/sub/a.txt"), "alpha")
        self.assertEqual(self.read("docs/a.txt"), "alpha")              # the source stays
        self.assertEqual(self.ls("docs/sub"), ["a (2).txt", "a (3).txt", "a.txt", "c.txt"])

    def test_folders_are_never_overwritten(self):
        self.write("dest/sub/old.txt", "old")
        r = self.fault(DOCS + ["entries", "sub", "organize", "copy-to"], {"dest": "/dest", "on_conflict": "overwrite"})
        self.assertIn("folders are not overwritten", r.message)
        r = self.fault(DOCS + ["entries", "sub", "organize", "move-to"], {"dest": "/dest", "on_conflict": "overwrite"})
        self.assertIn("a folder is there", r.message)
        self.assertEqual(self.ls("dest/sub"), ["old.txt"])
        self.assertEqual(self.ls("docs/sub"), ["a.txt", "c.txt"])
        # keep both works for folders, recursively
        self.approve(self.e, DOCS + ["entries", "sub", "organize", "copy-to"], {"dest": "/dest", "on_conflict": "keep both"})
        self.assertEqual(self.ls("dest/sub (2)"), ["a.txt", "c.txt"])

    def test_move_overwrite_approval_lines(self):
        lines, r = self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub", "on_conflict": "overwrite"})
        self.assertEqual(lines[0], f'fs.rename {{of: {self.ref("docs/a.txt")}, to: {self.ref("docs/sub/a.txt")}}}')
        self.assertEqual(self.read("docs/sub/a.txt"), "alpha")
        self.assertNotIn("a.txt", self.ls("docs"))

    def test_into_itself_or_a_subfolder_of_itself(self):
        self.write("docs/sub/inner/i.txt", "i")
        before = self.snapshot()
        for action in ("move-to", "copy-to"):
            for dest in ("/docs/sub", "/docs/sub/", "/docs/sub/inner"):
                with self.assertRaises(lisse.Fault, msg=(action, dest)):
                    self.approve(self.e, DOCS + ["entries", "sub", "organize", action], {"dest": dest})
        after = self.snapshot()
        after.pop(".Trash/organize-undo", None)
        for k in [k for k in after if k.startswith(".Trash")]:
            after.pop(k)
        self.assertEqual(after, before)

    def test_a_sibling_with_a_longer_name_is_not_inside(self):
        os.makedirs(self.p("docs/sub2"))
        self.approve(self.e, DOCS + ["entries", "sub", "organize", "copy-to"], {"dest": "/docs/sub2"})
        self.assertEqual(self.ls("docs/sub2/sub"), ["a.txt", "c.txt"])
        self.approve(self.e, DOCS + ["entries", "sub", "organize", "move-to"], {"dest": "/docs/sub2/sub"})
        self.assertEqual(self.ls("docs/sub2/sub/sub"), ["a.txt", "c.txt"])

    def test_destinations_outside_root_are_refused(self):
        for action in ("move-to", "copy-to"):
            for dest in ("../..", "/..", "/docs/../../", self.box):
                with self.assertRaises(lisse.Fault, msg=(action, dest)):
                    self.approve(self.e, at("a.txt", action), {"dest": dest})
        self.assertEqual(self.outside(), [])
        self.assertEqual(self.read("docs/a.txt"), "alpha")

    def test_moving_where_it_is_changes_nothing(self):
        _, r = self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs"})
        self.assertEqual(r[0]["result"], "unchanged")
        self.assertEqual(self.read("docs/a.txt"), "alpha")

    def test_duplicate_names(self):
        self.write("docs/.bashrc", "rc")
        self.write("docs/x.tar.gz", "gz")
        self.write("docs/Makefile", "m")
        for n in (".bashrc", "x.tar.gz", "Makefile", "Makefile"):
            self.approve(self.e, at(n, "duplicate"))
        self.assertEqual(self.ls("docs"), [".bashrc", ".bashrc copy", "Makefile", "Makefile copy", "Makefile copy 2",
                                           "a.txt", "b.txt", "sub", "x.tar copy.gz", "x.tar.gz"])
        self.assertEqual(self.read("docs/Makefile copy 2"), "m")

    def test_links_are_skipped_by_a_folder_copy_and_reported(self):
        os.symlink("c.txt", self.p("docs/sub/link"))
        e = self.fault(DOCS + ["entries", "sub", "organize", "copy-to"], {"dest": "/"})
        self.assertIn("skipped", e.message)
        self.assertEqual(self.ls("sub"), ["a.txt", "c.txt"])              # the rest was copied

    def test_templates(self):
        view = self.e.view(DOCS, 1)["view"]
        inputs = {i["name"]: i for i in kids(view)["new-from-template"]["inputs"]}
        self.assertEqual(inputs["template"]["options"]["value"], ["letter.txt"])
        self.approve(self.e, DOCS + ["new-from-template"], {"template": "letter.txt"})
        self.assertEqual(self.read("docs/letter.txt"), "Dear ,")
        self.assertEqual(self.fault(DOCS + ["new-from-template"], {"template": "letter.txt"}).code, "exists")
        self.assertEqual(self.fault(DOCS + ["new-from-template"], {"template": "nope.txt"}).code, "not_found")
        with self.assertRaises(lisse.Fault):
            self.approve(self.e, DOCS + ["new-from-template"], {"template": "../../docs/a.txt", "name": "z"})
        self.assertNotIn("z", self.ls("docs"))


class Batch(Base):
    def setUp(self):
        super().setUp()
        self.e = self.explorer()

    def rename(self, action, values):
        return self.approve(self.e, BATCH + [action], values)

    def test_counter_widths(self):
        self.rename("rename-counter", {"pattern": "n ###", "only": "*.txt"})
        self.assertEqual(self.ls("docs"), ["n 001.txt", "n 002.txt", "sub"])
        self.rename("rename-counter", {"pattern": "##", "only": "*.txt", "start": "99"})
        self.assertEqual(self.ls("docs"), ["100.txt", "99.txt", "sub"])     # wider than the run: not cut
        self.rename("rename-counter", {"pattern": "plain", "only": "*.txt"})
        self.assertEqual(self.ls("docs"), ["plain 1.txt", "plain 2.txt", "sub"])
        self.rename("rename-counter", {"pattern": "x", "only": "*.txt", "keep_extension": "false", "start": "0"})
        self.assertEqual(self.ls("docs"), ["sub", "x 0", "x 1"])

    def test_only_the_first_run_of_hashes_is_the_counter(self):
        self.rename("rename-counter", {"pattern": "#_##", "only": "*.txt"})
        self.assertEqual(self.ls("docs"), ["1_##.txt", "2_##.txt", "sub"])
        self.rename("rename-counter", {"pattern": "v##-#", "only": "*.txt", "start": "7"})
        self.assertEqual(self.ls("docs"), ["sub", "v07-#.txt", "v08-#.txt"])

    def test_collisions_are_refused_and_nothing_runs(self):
        before = self.snapshot()
        clashes = [("find-replace", {"find": "a", "replace_with": "b"}),                    # onto b.txt
                   ("find-replace", {"find": "a.txt", "replace_with": "sub"}),              # onto a folder
                   ("find-replace", {"find": "a.txt", "replace_with": "b.txt", "only": "a*"}),  # b.txt not selected
                   ("find-replace", {"find": "b", "replace_with": "a", "only": "*"}),
                   ("find-replace", {"find": "a.txt", "replace_with": "x/y"}),
                   ("find-replace", {"find": "a.txt", "replace_with": ".."}),
                   ("find-replace", {"find": "a.txt", "replace_with": "."}),
                   ("change-extension", {"from": "txt", "to": "txt/x"}),
                   ("change-extension", {"from": "txt", "to": "/"})]
        for action, values in clashes:
            with self.assertRaises(lisse.Fault, msg=(action, values)) as c:
                self.approve(self.e, BATCH + [action], values)
            self.assertEqual(c.exception.code, "conflict", (action, values))
            self.assertIn("nothing was renamed", c.exception.message)
        self.assertEqual(self.snapshot(), before)

    def test_an_input_after_an_omitted_one_is_not_dropped(self):
        """ux.perform passes values positionally up to the first missing one: every optional input of a batch
        has a default, so `only` given without `replace_with` still selects (it used to rename everything)."""
        _, r = self.rename("find-replace", {"find": "b", "only": "*.md"})
        self.assertEqual(r, [])
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub"])
        _, r = self.rename("rename-counter", {"pattern": "#", "only": "a.txt", "keep_extension": "false"})
        self.assertEqual(self.ls("docs"), ["1", "b.txt", "sub"])

    def test_glob_agrees_with_fnmatch(self):
        import fnmatch
        import random
        rnd = random.Random(7)
        cases = [("".join(rnd.choice("ab*?") for _ in range(rnd.randint(0, 7))),
                  "".join(rnd.choice("ab") for _ in range(rnd.randint(0, 8)))) for _ in range(400)]
        cases += [("*", ""), ("", ""), ("", "a"), ("?", ""), ("**", "ab"), ("a*", "a*b"), ("*.txt", ".txt")]
        got = self.e.rt.run("map(cs, c => features.organize.glob(c[0], c[1]))", {"cs": [list(c) for c in cases]})
        self.assertEqual([c for c, g in zip(cases, got) if g != fnmatch.fnmatchcase(c[1], c[0])], [])

    def test_no_match_changes_nothing_and_keeps_the_last_undo(self):
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub"})
        journal = self.read(".Trash/organize-undo")
        lines, r = self.rename("rename-counter", {"pattern": "#", "only": "*.nothing"})
        self.assertEqual(r, [])         # (asked first: the action requires a rename; what it does is known as it runs)
        lines, r = self.rename("change-extension", {"from": "png", "to": "jpg"})
        self.assertEqual(r, [])
        self.assertEqual(self.read(".Trash/organize-undo"), journal)
        self.approve(self.e, ["undo", "last", "undo"])
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub"])

    def test_glob_metacharacters(self):
        for n in ("star*.md", "[a].md", "q.md", "qq.md", "Q.md"):
            self.write("docs/" + n, n)
        names = lambda: self.ls("docs")
        self.rename("find-replace", {"find": ".md", "replace_with": ".mx", "only": "?.md"})
        self.assertEqual(sorted(n for n in names() if n.endswith(".mx")), ["Q.mx", "q.mx"])
        self.rename("find-replace", {"find": ".md", "replace_with": ".my", "only": "[a]*"})   # [ is literal
        self.assertIn("[a].my", names())
        self.rename("find-replace", {"find": ".md", "replace_with": ".mz", "only": "*\\*"})   # no escapes: no match
        self.rename("find-replace", {"find": ".md", "replace_with": ".mz", "only": "*r**"})
        self.assertIn("star*.mz", names())
        self.rename("find-replace", {"find": ".md", "replace_with": ".mw", "only": "**q*.md"})
        self.assertIn("qq.mw", names())
        self.assertEqual(self.read("docs/qq.mw"), "qq.md")

    def test_a_pathological_glob_is_fast(self):
        for i in range(20):
            self.write(f"docs/{'a' * 40}{i}.txt", "x")
        import time
        t = time.monotonic()
        _, r = self.rename("find-replace", {"find": ".txt", "replace_with": ".t", "only": "*a*a*a*a*a*a*b"})
        self.assertEqual(r, [])
        self.assertLess(time.monotonic() - t, 5)

    def test_change_extension(self):
        self.write("docs/p.jpeg", "p")
        self.write("docs/q.JPEG", "q")
        os.makedirs(self.p("docs/folder.jpeg"))
        self.rename("change-extension", {"from": "jpeg", "to": ".jpg"})
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "folder.jpeg", "p.jpg", "q.JPEG", "sub"])   # case-sensitive
        self.rename("change-extension", {"from": ".txt", "to": ""})
        self.assertEqual(self.ls("docs"), ["a", "b", "folder.jpeg", "p.jpg", "q.JPEG", "sub"])

    def test_approval_lists_exactly_the_renames(self):
        lines, _ = self.rename("find-replace", {"find": ".txt", "replace_with": ".md"})
        self.assertEqual(lines, [f'fs.rename {{of: {self.ref("docs/a.txt")}, to: {self.ref("docs/a.md")}}}',
                                 f'fs.rename {{of: {self.ref("docs/b.txt")}, to: {self.ref("docs/b.md")}}}',
                                 "and what they lead to"])

    def test_approval_is_for_these_lines_only(self):
        at_ = BATCH + ["find-replace"]
        asked = self.e.perform(at_, {"find": "a", "replace_with": "z"})["approval"]
        before = self.snapshot()
        # a subset, a reordering, and the lines of other inputs approve nothing
        for wrong in (asked[:1], list(reversed(asked)), asked + ["fs.remove {of: x}"], []):
            self.assertEqual(self.e.perform(at_, {"find": "a", "replace_with": "z"}, wrong), {"approval": asked})
        self.assertEqual(self.e.perform(at_, {"find": "b", "replace_with": "z"}, asked)["approval"][0],
                         f'fs.rename {{of: {self.ref("docs/b.txt")}, to: {self.ref("docs/z.txt")}}}')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.e.perform(at_, {"find": "a", "replace_with": "z"}, asked)["result"][0]["to"], "/docs/z.txt")

    def test_chain_approval_lists_both_phases(self):
        self.rename("find-replace", {"find": ".txt", "replace_with": ""})          # a, b
        lines, r = self.rename("rename-counter", {"pattern": "#", "only": "?", "keep_extension": "false"})
        self.assertEqual(self.ls("docs"), ["1", "2", "sub"])
        lines, r = self.rename("rename-counter", {"pattern": "#", "only": "?", "keep_extension": "false", "start": "2"})
        self.assertEqual(len(lines), 5)                     # 2 to temporary names, 2 to the final ones, the journal
        self.assertTrue(all(l.startswith("fs.rename") for l in lines[:4]))
        self.assertEqual(r, [{"from": "/docs/1", "to": "/docs/2", "result": "renamed"},
                             {"from": "/docs/2", "to": "/docs/3", "result": "renamed"}])
        self.assertEqual(self.read("docs/2"), "alpha")

    def test_a_chain_never_takes_an_existing_temporary_name(self):
        self.write("docs/.organize-0~", "precious")
        self.write("docs/.organize-1~", "precious too")
        self.rename("rename-counter", {"pattern": "#", "only": "*.txt", "keep_extension": "false"})
        self.rename("rename-counter", {"pattern": "#", "only": "?", "keep_extension": "false", "start": "2"})
        self.assertEqual(self.read("docs/.organize-0~"), "precious")
        self.assertEqual(self.read("docs/.organize-1~"), "precious too")
        self.assertEqual((self.read("docs/2"), self.read("docs/3")), ("alpha", "beta"))

    def test_undo_of_a_chain_restores_the_original_names(self):
        self.rename("rename-counter", {"pattern": "#", "only": "*.txt"})            # 1.txt 2.txt
        self.rename("rename-counter", {"pattern": "#", "only": "*.txt", "start": "2"})   # chain: 2.txt 3.txt
        self.approve(self.e, ["undo", "last", "undo"])
        self.assertEqual(self.ls("docs"), ["1.txt", "2.txt", "sub"])
        self.assertEqual((self.read("docs/1.txt"), self.read("docs/2.txt")), ("alpha", "beta"))
        self.assertFalse([n for n in self.ls("docs") if n.startswith(".organize")])

    def test_batch_move_and_copy_conflicts(self):
        self.write("dest/a.txt", "there")
        _, r = self.approve(self.e, BATCH + ["copy-matching"], {"only": "*.txt", "dest": "/dest", "on_conflict": "skip"})
        self.assertEqual([x["result"] for x in r], ["skipped (exists)", "copied"])
        _, r = self.approve(self.e, BATCH + ["move-matching"], {"only": "*.txt", "dest": "/dest"})
        self.assertEqual([x["result"] for x in r], ["conflict", "conflict"])   # b.txt was copied there
        self.assertEqual(r[0]["result"], "conflict")                      # a batch reports, it doesn't stop
        self.assertEqual(self.read("dest/a.txt"), "there")
        _, r = self.approve(self.e, BATCH + ["move-matching"], {"only": "a.txt", "dest": "/dest",
                                                                 "on_conflict": "keep both"})
        self.assertEqual(r[0]["to"], "/dest/a (2).txt")


class Undo(Base):
    def setUp(self):
        super().setUp()
        self.e = self.explorer()

    def undo(self):
        return self.approve(self.e, ["undo", "last", "undo"])

    def undo_items(self):
        return kids(self.e.view([])["view"])["undo"]["items"]["value"]["value"]

    def test_nothing_to_undo_at_first(self):
        self.assertEqual(self.undo_items(), [])
        with self.assertRaises(lisse.Fault):
            self.undo()

    def test_undo_a_move_names_exactly_the_rename_back(self):
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub"})
        changes = kids(self.e.view(["undo", "last"], 1)["view"])["changes"]["value"]["value"]
        self.assertEqual(changes, [{"op": "renamed", "from": "/docs/a.txt", "to": "/docs/sub/a.txt"}])
        lines, r = self.undo()
        self.assertEqual(lines, [f'fs.rename {{of: {self.ref("docs/sub/a.txt")}, to: {self.ref("docs/a.txt")}}}',
                                 f'fs.remove {{of: {self.ref(".Trash/organize-undo")}}}'])
        self.assertEqual(r[0]["result"], "renamed back")
        self.assertEqual(self.read("docs/a.txt"), "alpha")
        self.assertEqual(self.undo_items(), [])

    def test_undo_a_copy_removes_it(self):
        self.approve(self.e, at("a.txt", "copy-to"), {"dest": "/docs/sub"})
        lines, _ = self.undo()
        self.assertEqual(lines[0], f'fs.remove {{of: {self.ref("docs/sub/a.txt")}}}')
        self.assertEqual(self.ls("docs/sub"), ["c.txt"])
        self.assertEqual(self.read("docs/a.txt"), "alpha")

    def test_undo_a_folder_duplicate(self):
        self.approve(self.e, DOCS + ["entries", "sub", "organize", "duplicate"])
        lines, r = self.undo()
        self.assertEqual(lines[-1], "and what they lead to")               # a folder is listed first
        self.assertEqual(self.ls("docs"), ["a.txt", "b.txt", "sub"])

    def test_undo_keep_both(self):
        self.write("docs/sub/a.txt", "there")
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub", "on_conflict": "keep both"})
        self.undo()
        self.assertEqual(self.read("docs/a.txt"), "alpha")
        self.assertEqual(self.ls("docs/sub"), ["a.txt", "c.txt"])

    def test_a_failed_operation_keeps_the_previous_undo(self):
        self.approve(self.e, at("b.txt", "move-to"), {"dest": "/docs/sub"})
        journal = self.read(".Trash/organize-undo")
        self.write("docs/sub/a.txt", "there")
        for path, values in [(at("a.txt", "move-to"), {"dest": "/docs/sub"}),                   # ask: conflict
                             (DOCS + ["entries", "sub", "organize", "copy-to"], {"dest": "/docs/sub"}),  # into itself
                             (DOCS + ["entries", "sub", "organize", "move-to"], {"dest": "/docs/sub"})]:
            with self.assertRaises(lisse.Fault):
                self.approve(self.e, path, values)
            self.assertEqual(self.read(".Trash/organize-undo"), journal, path)
        self.undo()
        self.assertEqual(self.read("docs/b.txt"), "beta")

    def test_undo_after_the_file_moved_on_reports_it(self):
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub"})
        os.rename(self.p("docs/sub/a.txt"), self.p("docs/elsewhere.txt"))
        _, r = self.undo()
        self.assertTrue(r[0]["result"].startswith("error: not_found"), r)
        self.assertEqual(self.undo_items(), [])                            # the journal is gone anyway

    def test_undo_doesnt_replace_what_took_the_old_name(self):
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub"})
        self.write("docs/a.txt", "new one")
        _, r = self.undo()
        self.assertTrue(r[0]["result"].startswith("error: exists"), r)
        self.assertEqual(self.read("docs/a.txt"), "new one")
        self.assertEqual(self.read("docs/sub/a.txt"), "alpha")

    def test_a_trash_is_not_undone_but_restored(self):
        self.approve(self.e, at("a.txt", "move-to"), {"dest": "/docs/sub"})
        self.approve(self.e, at("b.txt", "move-to-trash"))
        changes = kids(self.e.view(["undo", "last"], 1)["view"])["changes"]["value"]["value"]
        self.assertEqual(changes[0]["to"], "/docs/sub/a.txt")              # still the move: Trash has Restore


class Guest(Base):
    def test_every_action_is_refused_and_nothing_changes(self):
        # something in the trash and in the undo journal, so that their actions exist
        owner = self.explorer()
        self.approve(owner, at("b.txt", "move-to-trash"))
        self.approve(owner, at("a.txt", "move-to"), {"dest": "/docs/sub"})
        self.write("docs/a.txt", "alpha")
        before = self.snapshot()
        e = self.explorer("guest")
        actions = [(at("a.txt", "move-to-trash"), {}), (at("a.txt", "move-to"), {"dest": "/"}),
                   (at("a.txt", "copy-to"), {"dest": "/"}), (at("a.txt", "duplicate"), {}),
                   (DOCS + ["entries", "sub", "organize", "move-to-trash"], {}),
                   (DOCS + ["organize", "move-to"], {"dest": "/Templates"}),
                   (DOCS + ["new-from-template"], {"template": "letter.txt"}),
                   (BATCH + ["rename-counter"], {"pattern": "x #"}),
                   (BATCH + ["find-replace"], {"find": "a", "replace_with": "q"}),
                   (BATCH + ["change-extension"], {"from": "txt", "to": "md"}),
                   (BATCH + ["move-matching"], {"only": "*", "dest": "/"}),
                   (BATCH + ["copy-matching"], {"only": "*", "dest": "/"}),
                   (BATCH + ["trash-matching"], {"only": "*"}),
                   (["trash", "items", "b.txt", "restore"], {}),
                   (["trash", "items", "b.txt", "restore-as"], {"name": "q.txt"}),
                   (["trash", "items", "b.txt", "delete-permanently"], {}),
                   (["trash", "empty"], {}),
                   (["undo", "last", "undo"], {})]
        for path, values in actions:
            for approved in (None, ["anything"]):
                try:
                    r = e.perform(path, values, approved)
                except lisse.Fault as f:
                    self.assertIn(f.code, ("denied", "failed", "exists"), (path, f))
                    continue
                if "approval" in r:
                    continue
                rows = r["result"] if isinstance(r["result"], list) else []
                self.assertTrue(all(x["result"].startswith("error") for x in rows if isinstance(x, dict)
                                    and "result" in x), (path, r))
        self.assertEqual(self.snapshot(), before)

    def test_guest_reads_the_trash_and_undo(self):
        owner = self.explorer()
        self.approve(owner, at("b.txt", "move-to-trash"))
        e = self.explorer("guest")
        items = kids(e.view(["trash"])["view"])["items"]["items"]["value"]["value"]
        self.assertEqual([i["key"] for i in items], ["b.txt"])
        avail = kids(e.view(["trash", "items", "b.txt"], 1)["view"])["restore"]["availability"]
        self.assertIn(avail["$tag"], ("denied", "unknown"))


if __name__ == "__main__":
    unittest.main()
