"""The shared tagging pieces (findings/ROUND2.md): the module `tagging` (coreutils/lib/tagging.lis), the catalogue's
std.meta:Tagged / std.meta:TagIndex (coreutils/lib/interfaces.lis), the generic sidecar store
(examples/shared/providers/metastore.py) and the TagIndex composite (examples/shared/tagindex.py).

Over the notes provider (coreutils/tests/notes_provider.py: type Note, which knows nothing about tags, so it is tagged
through the store) and, where cargo builds cu-fs and the file system keeps user xattrs, over files (providers/meta.py:
Tagged and TagIndex for File).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unicodedata
import unittest

FILES = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(os.path.dirname(FILES))
sys.path[:0] = [REPO, os.path.join(REPO, "coreutils"), os.path.join(REPO, "examples", "shared")]
import lisse                                    # noqa: E402
from lisse import ux                            # noqa: E402
from lisse.sdk import ProcessProvider           # noqa: E402
from lsh import lib_loader                      # noqa: E402
from tagindex import publisher                  # noqa: E402

NOTES = os.path.join(REPO, "coreutils", "tests", "notes_provider.py")
STORE = os.path.join(REPO, "examples", "shared", "providers", "metastore.py")
META = os.path.join(FILES, "providers", "meta.py")
CU_FS = os.path.join(REPO, "coreutils", "target", "debug", "cu-fs")

READS = 'r => if ends_with(r.action, ".read") then auth.allow else auth.deny'
# everything, but nothing under /secret (notes) is visible, not even its tags
NO_SECRET = ('r => if any(r.resources, x => x.ref == "/secret" || starts_with(x.ref, "/secret/")) then auth.deny '
             'else auth.allow')


def note(path):
    return lisse.RefValue("Note", path)


class Base(unittest.TestCase):
    """A runtime with the coreutils library modules (iface, tagging), the notes provider and a store in a fresh
    folder; more providers on demand."""
    files = False

    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="tagging-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.store_dir = os.path.join(self.dir, "store")
        self.procs = []
        self.addCleanup(self.close_all)
        self.rt = lisse.Runtime(modules=lib_loader)
        self.add(ProcessProvider([sys.executable, NOTES], stderr=subprocess.DEVNULL))
        self.store = self.add(self.store_process())
        self.ctx = self.rt.create_context("owner", "auth.allow_all")

    def close_all(self):
        for p in self.procs:
            if hasattr(p, "close"):
                p.close()

    def store_process(self):
        return ProcessProvider([sys.executable, STORE, "--dir", self.store_dir], stderr=subprocess.DEVNULL)

    def add(self, p):
        self.procs.append(p)
        self.rt.register(p)
        return p

    def run_(self, src, ctx=None, **values):
        return self.rt.execute(self.rt.run(src, values), context=ctx or self.ctx)

    def fault(self, src, ctx=None, **values):
        with self.assertRaises(lisse.Fault) as c:
            self.run_(src, ctx, **values)
        return c.exception

    def tag(self, path, *tags):
        for t in tags:
            self.run_("tagging.add(r, t)", r=note(path), t=t)

    def stored(self):
        with open(os.path.join(self.store_dir, "store.json"), encoding="utf-8") as f:
            return json.load(f)


# ------------------------------------------------------------------------------------------------ pure parts

class Expressions(unittest.TestCase):
    """tagging.parse: a predicate over {tags, rating}, or the fault arg with a message (total)."""

    @classmethod
    def setUpClass(cls):
        cls.rt = lisse.Runtime(modules=lib_loader)

    def matches(self, expr, entries):
        return self.rt.run("map(es, tagging.parse(e))", {"e": expr, "es": entries})

    def which(self, expr):
        es = [{"tags": ["red", "work"], "rating": 0}, {"tags": ["red", "draft"], "rating": 4},
              {"tags": ["big project"], "rating": 10}, {"tags": [], "rating": 8}, {"tags": ["AND", "Red"], "rating": 2}]
        return [i for i, ok in enumerate(self.matches(expr, es)) if ok]

    def bad(self, expr):
        with self.assertRaises(lisse.Fault) as c:
            self.rt.run("tagging.parse(e)", {"e": expr})
        self.assertEqual(c.exception.code, "arg", expr)
        self.assertIn("tag expression", c.exception.message)
        return c.exception.message

    def test_terms(self):
        self.assertEqual(self.which("red"), [0, 1])
        self.assertEqual(self.which("Red"), [4])                  # exact: case counts, as tags are stored
        self.assertEqual(self.which('"big project"'), [2])
        self.assertEqual(self.which("*"), [0, 1, 2, 4])
        self.assertEqual(self.which("NOT *"), [3])

    def test_precedence_not_and_or(self):
        self.assertEqual(self.which("red AND NOT draft"), [0])
        self.assertEqual(self.which("red draft OR work"), [0, 1])       # implicit AND binds tighter than OR
        self.assertEqual(self.which("red AND (draft OR work)"), [0, 1])
        self.assertEqual(self.which("NOT red AND NOT draft"), [2, 3, 4])
        self.assertEqual(self.which("NOT (red OR work)"), [2, 3, 4])
        self.assertEqual(self.which("NOT NOT red"), [0, 1])
        self.assertEqual(self.which("((red))"), [0, 1])
        self.assertEqual(self.which("red OR work AND draft"), [0, 1])  # red OR (work AND draft)

    def test_keywords_any_case_and_quoted_keywords_are_tags(self):
        self.assertEqual(self.which("red and not draft"), [0])
        self.assertEqual(self.which("red Or 'x'"), [0, 1])
        self.assertEqual(self.which('"AND"'), [4])
        self.assertEqual(self.which('"  AND "'), [4])            # quoted tags are trimmed like stored ones

    def test_ratings(self):
        self.assertEqual(self.which("rating>=8"), [2, 3])
        self.assertEqual(self.which("rating>8"), [2])
        self.assertEqual(self.which("rating<=2"), [0, 4])
        self.assertEqual(self.which("rating<2"), [0])
        self.assertEqual(self.which("rating=4"), [1])
        self.assertEqual(self.which("rating=0"), [0])
        self.assertEqual(self.which("rating>=0"), [0, 1, 2, 3, 4])
        self.assertEqual(self.which("rating>=10"), [2])
        self.assertEqual(self.which("red rating>=4"), [1])
        self.assertEqual(self.which('"rating>=8"'), [])          # quoted: a tag of that name
        self.assertEqual(self.which("rating"), [])               # a bare word: the tag "rating"

    def test_spacing(self):
        self.assertEqual(self.which("  red\tAND\n\nNOT   draft  "), [0])
        self.assertEqual(self.which("(red)AND(work)"), [0])
        self.assertEqual(self.which('red"big project"'), [])     # red AND "big project": no entry has both

    def test_unicode(self):
        es = [{"tags": ["café", "日本", "🎵"], "rating": 0}, {"tags": [unicodedata.normalize("NFD", "café")], "rating": 0}]
        self.assertEqual(self.matches("café", es), [True, False])  # no normalization: NFC and NFD differ
        self.assertEqual(self.matches("日本 AND 🎵", es), [True, False])

    def test_errors_are_faults_with_messages(self):
        self.assertIn("empty", self.bad(""))
        self.assertIn("empty", self.bad("   \t "))
        self.assertIn("quote", self.bad('red "open'))
        self.assertIn("empty quoted", self.bad('red ""'))
        self.assertIn("ends too early", self.bad("red AND ("))
        self.assertIn("ends too early", self.bad("NOT"))
        self.assertIn("ends too early", self.bad("red OR"))
        self.assertIn("ends too early", self.bad("red AND"))
        self.assertIn("unexpected ) (token 1)", self.bad(")"))
        self.assertIn("unexpected ) (token 2)", self.bad("red ) blue"))
        self.assertIn("unexpected OR", self.bad("OR red"))
        self.assertIn("unexpected AND", self.bad("red AND AND blue"))
        self.assertIn("unexpected )", self.bad("()"))
        self.assertIn("0..10", self.bad("rating>=11"))
        self.assertIn("0..10", self.bad("rating>=x"))
        self.assertIn("0..10", self.bad("rating>=-1"))
        self.assertIn("0..10", self.bad("rating>=4.5"))
        self.assertIn("0..10", self.bad("rating="))

    def test_counts_and_check(self):
        cs = self.rt.run("tagging.counts(es)", {"es": [{"tags": ["work", "Work", "b"]}, {"tags": ["work"]}]})
        self.assertEqual(cs, [{"tag": "b", "count": 1}, {"tag": "Work", "count": 1}, {"tag": "work", "count": 2}])
        self.assertEqual(self.rt.run("tagging.counts([])"), [])
        self.assertEqual(self.rt.run('tagging.check("  big  project ")'), "big  project")
        for bad in ["", "   ", "a,b", ",", "a\nb", "tab\there"]:
            with self.assertRaises(lisse.Fault) as c:
                self.rt.run("tagging.check(t)", {"t": bad})
            self.assertEqual(c.exception.code, "arg", repr(bad))

    def test_catalogue_has_the_interfaces(self):
        self.assertEqual(self.rt.run("iface.all.Tagged.id"), "std.meta:Tagged")
        self.assertEqual(self.rt.run("iface.all.TagIndex.id"), "std.meta:TagIndex")


# ------------------------------------------------------------------------------------------------ the store

class Store(Base):
    def test_a_note_is_tagged_through_the_store(self):
        r = note("/todo")
        self.assertEqual(self.run_("tagging.where(r)", r=r), "store")
        self.assertEqual(self.run_("tagging.info(r)", r=r), {"tags": [], "rating": 0, "comment": ""})
        self.assertEqual(self.run_('tagging.add(r, " work ")', r=r), ["work"])
        self.assertEqual(self.run_('tagging.add(r, "work")', r=r), ["work"])           # idempotent
        self.assertEqual(self.run_('tagging.add(r, "Work")', r=r), ["work", "Work"])   # case counts
        self.assertEqual(self.run_('tagging.set(r, ["b", " a", "b", "a "])', r=r), ["b", "a"])
        self.assertEqual(self.run_('tagging.remove(r, "nope")', r=r), ["b", "a"])
        self.assertEqual(self.run_('tagging.remove(r, " b ")', r=r), ["a"])
        self.assertEqual(self.run_("tagging.rate(r, 7)", r=r), 7)
        self.assertEqual(self.run_('tagging.comment(r, "buy oat milk")', r=r), "buy oat milk")
        self.assertEqual(self.run_("tagging.info(r)", r=r), {"tags": ["a"], "rating": 7, "comment": "buy oat milk"})
        (entry,) = self.stored()["entries"].values()
        self.assertEqual(entry["ref"], {"$ref": {"type": "Note", "ref": "/todo"}})

    def test_invalid_input(self):
        r = note("/todo")
        for src in ['tagging.add(r, "a,b")', 'tagging.add(r, "")', 'tagging.set(r, ["ok", ","])', "tagging.rate(r, 11)",
                    "tagging.rate(r, -1)", "tagging.rate(r, 2.5)"]:
            self.assertEqual(self.fault(src, r=r).code, "arg", src)
        # what Lisse can't see (control characters but line breaks) the store refuses
        for src in ['metastore.set_tags({of: r, tags: [t]})', 'metastore.add_tags({of: r, tags: [t]})']:
            self.assertEqual(self.fault(src, r=r, t="a\x01b").code, "arg")
            self.assertEqual(self.fault(src, r=r, t="x" * 256).code, "arg")
        self.assertEqual(self.fault("metastore.comment({of: r, text: t})", r=r, t="x" * 60001).code, "arg")
        self.assertFalse(os.path.exists(os.path.join(self.store_dir, "store.json")))   # nothing was written

    def test_unicode_and_spaces_round_trip(self):
        r = note("/poem")
        tags = ["café", unicodedata.normalize("NFD", "café"), "日本語", "🎵 music", "a  b", "work/2026", "x;y|z"]
        self.assertEqual(self.run_("tagging.set(r, ts)", r=r, ts=tags), tags)
        self.store.close()                              # a new process reads what the old one wrote
        self.procs.remove(self.store)
        self.rt.unregister("org.lisse.metastore")
        self.add(self.store_process())
        self.assertEqual(self.run_("tagging.info(r)", r=r)["tags"], tags)

    def test_persistence_and_empty_entries(self):
        r = note("/todo")
        self.tag("/todo", "a")
        self.run_("tagging.rate(r, 3)", r=r)
        self.rt.unregister("org.lisse.metastore")
        self.add(self.store_process())
        self.assertEqual(self.run_("tagging.info(r)", r=r), {"tags": ["a"], "rating": 3, "comment": ""})
        self.run_('tagging.remove(r, "a")', r=r)
        self.assertEqual(len(self.stored()["entries"]), 1)
        self.run_("tagging.rate(r, 0)", r=r)
        st = self.stored()
        self.assertEqual((st["version"], st["entries"]), (1, {}))           # nothing left: no entry
        # (and where Note's change journal was left: test_journal.py)
        self.assertEqual(set(st) - {"version", "entries"}, {"journals", "types"})
        self.assertEqual(sorted(os.listdir(self.store_dir)), ["store.json", "store.lock"])     # no temporary left

    def test_a_damaged_store_is_a_fault_not_an_empty_store(self):
        self.tag("/todo", "a")
        with open(os.path.join(self.store_dir, "store.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.fault("tagging.info(r)", r=note("/todo")).code, "failed")
        self.assertEqual(self.fault("tagging.tags_under(r)", r=note("/")).code, "failed")

    def test_two_store_processes_never_lose_a_tag(self):
        """Two processes over one store, add_tags from many threads at once: the store's own read-modify-write (flock
        + reload + atomic replace) keeps every tag."""
        other = lisse.Runtime(modules=lib_loader)
        p2 = self.store_process()
        self.procs.append(p2)
        other.register(ProcessProvider([sys.executable, NOTES], stderr=subprocess.DEVNULL))
        other.register(p2)
        ctx2 = other.create_context("other", "auth.allow_all")
        r = note("/todo")
        errors = []

        def writer(rt, ctx, prefix):
            try:
                for i in range(15):
                    rt.execute(rt.run("tagging.add(r, t)", {"r": r, "t": f"{prefix}{i}"}), context=ctx)
            except Exception as e:      # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=writer, args=(self.rt, self.ctx, "a")),
              threading.Thread(target=writer, args=(other, ctx2, "b"))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        got = self.run_("tagging.info(r)", r=r)["tags"]
        self.assertEqual(sorted(got), sorted([f"a{i}" for i in range(15)] + [f"b{i}" for i in range(15)]))

    def test_get_then_set_loses_a_tag_which_is_why_add_is_store_side(self):
        """The read-modify-write race, pinned: two writers that read, then both write, lose one tag. tagging.add
        doesn't do this (it uses add_tags); a Tagged implementation without add_tags would."""
        r = note("/todo")
        a = self.run_("metastore.get({of: r})", r=r)
        b = self.run_("metastore.get({of: r})", r=r)
        self.run_("metastore.set_tags({of: r, tags: ts})", r=r, ts=a["tags"] + ["x"])
        self.run_("metastore.set_tags({of: r, tags: ts})", r=r, ts=b["tags"] + ["y"])
        self.assertEqual(self.run_("tagging.info(r)", r=r)["tags"], ["y"])        # x is lost

    def test_tags_belong_to_a_name_a_rename_leaves_them_behind(self):
        """The store keys canonical references: a note 'renamed' (copied, then removed: notes has no rename) leaves
        its tags under the old name, and a new note created there inherits them. tagging.move carries them.
        Without a change journal, that is: this notes provider runs with --no-journal (with one, the remove is a
        `deleted` event and the store forgets them: test_journal.py)."""
        self.rt.unregister("org.lisse.metastore")          # (it needs a resource type registered: Note's)
        self.rt.unregister("org.example.notes")
        self.add(ProcessProvider([sys.executable, NOTES, "--no-journal"], stderr=subprocess.DEVNULL))
        self.add(self.store_process())
        old, new = note("/todo"), note("/todo2")
        self.tag("/todo", "keep")
        self.run_("tagging.rate(r, 6)", r=old)
        copy = ('do Extension { t <- notes.get({of: a}); w <- notes.create({of: b}); _ <- w.write(t); _ <- w.close(); '
                '<- notes.remove({of: a}) }')
        self.run_(copy, a=old, b=new)
        self.assertEqual(self.run_("tagging.info(r)", r=new)["tags"], [])
        self.assertEqual(self.run_("tagging.info(r)", r=old)["tags"], ["keep"])    # orphaned
        self.assertEqual(self.run_("tagging.move(a, b)", a=old, b=new), {"tags": ["keep"], "rating": 6, "comment": ""})
        self.assertEqual(self.run_("tagging.info(r)", r=new), {"tags": ["keep"], "rating": 6, "comment": ""})
        self.assertEqual(self.run_("tagging.info(r)", r=old), {"tags": [], "rating": 0, "comment": ""})
        self.tag("/todo", "stale")                      # left behind before the note was made again
        w = 'do Extension { w <- notes.create({of: a}); _ <- w.write("again"); <- w.close() }'
        self.run_(w, a=old)
        self.assertEqual(self.run_("tagging.info(r)", r=old)["tags"], ["stale"])   # inherited by the new note
        self.run_("metastore.forget({of: r})", r=old)
        self.assertEqual(self.run_("tagging.info(r)", r=old)["tags"], [])

    def test_move_merges_into_what_the_target_has(self):
        a, b = note("/todo"), note("/poem")
        self.tag("/todo", "x", "y")
        self.tag("/poem", "y", "z")
        self.run_("tagging.rate(r, 2)", r=b)
        self.run_('tagging.comment(r, "from a")', r=a)
        self.assertEqual(self.run_("tagging.move(a, b)", a=a, b=b),
                         {"tags": ["y", "z", "x"], "rating": 2, "comment": "from a"})
        self.assertEqual(self.run_("tagging.move(a, a)", a=b), {"tags": ["y", "z", "x"], "rating": 2,
                                                                "comment": "from a"})


# ------------------------------------------------------------------------------------------------ under a container

class Browsing(Base):
    def setUp(self):
        super().setUp()
        self.tag("/todo", "home", "urgent")
        self.tag("/work/plan", "work", "urgent")
        self.tag("/work/deep/x", "work")
        self.tag("/secret/key", "work", "secret-tag")
        self.run_("tagging.rate(r, 9)", r=note("/poem"))       # rated only: still an entry

    def refs(self, src, ctx=None, **v):
        return sorted(e["ref"].ref for e in self.run_(src, ctx, **v))

    def test_tagged_is_under_the_container_only(self):
        self.assertEqual(self.refs("tagging.tagged(c)", c=note("/work")), ["/work/deep/x", "/work/plan"])
        self.assertEqual(self.refs("tagging.tagged(c)", c=note("/work/deep/x")), [])     # itself excluded
        self.assertEqual(self.refs("tagging.tagged(c)", c=note("/empty")), [])
        self.assertEqual(self.refs("tagging.tagged(c)", c=note("/")),
                         ["/poem", "/secret/key", "/todo", "/work/deep/x", "/work/plan"])

    def test_counts_matching_in_use(self):
        self.assertEqual(self.run_("tagging.tags_under(c)", c=note("/")),
                         [{"tag": "home", "count": 1}, {"tag": "secret-tag", "count": 1},
                          {"tag": "urgent", "count": 2}, {"tag": "work", "count": 3}])
        self.assertEqual(self.run_("tagging.in_use(c)", c=note("/work")), ["urgent", "work"])
        self.assertEqual(self.refs('tagging.matching(c, "work AND NOT urgent")', c=note("/")),
                         ["/secret/key", "/work/deep/x"])
        self.assertEqual(self.refs('tagging.matching(c, "rating>=9 OR home")', c=note("/")), ["/poem", "/todo"])
        self.assertEqual(self.fault('tagging.matching(c, "work AND")', c=note("/")).code, "arg")

    def test_tag_and_untag_everything_matching(self):
        done = self.run_('tagging.add_matching(c, "urgent", "today")', c=note("/"))
        self.assertEqual(sorted(d["ref"].ref for d in done), ["/todo", "/work/plan"])
        self.assertEqual(self.refs('tagging.matching(c, "today")', c=note("/")), ["/todo", "/work/plan"])
        self.run_('tagging.remove_matching(c, "today AND work", "today")', c=note("/"))
        self.assertEqual(self.refs('tagging.matching(c, "today")', c=note("/")), ["/todo"])
        self.assertEqual(self.run_('tagging.add_all([], "x")'), [])
        self.assertEqual(self.fault('tagging.add_all([r], "a,b")', r=note("/todo")).code, "arg")

    def test_guest_reads_and_writes_nothing(self):
        guest = self.rt.create_context("guest", READS)
        self.assertEqual(self.run_("tagging.info(r)", guest, r=note("/todo"))["tags"], ["home", "urgent"])
        self.assertEqual(len(self.run_("tagging.tagged(c)", guest, c=note("/"))), 5)
        before = self.stored()
        for src in ['tagging.add(r, "x")', 'tagging.remove(r, "home")', "tagging.rate(r, 1)",
                    'tagging.comment(r, "x")', 'tagging.set(r, [])', "tagging.move(r, ref(\"Note\", \"/poem\"))",
                    'tagging.add_matching(ref("Note", "/"), "*", "x")', "metastore.forget({of: r})"]:
            self.assertEqual(self.fault(src, guest, r=note("/todo")).code, "denied", src)
        self.assertEqual(self.stored(), before)

    def test_a_denied_subtree_leaks_no_tags(self):
        ctx = self.rt.create_context("nosecret", NO_SECRET)
        self.assertEqual(self.refs("tagging.tagged(c)", ctx, c=note("/")),
                         ["/poem", "/todo", "/work/deep/x", "/work/plan"])
        counts = self.run_("tagging.tags_under(c)", ctx, c=note("/"))
        self.assertNotIn("secret-tag", [c["tag"] for c in counts])
        self.assertIn({"tag": "work", "count": 2}, counts)                     # not 3: the count doesn't leak
        self.assertEqual(self.refs('tagging.matching(c, "secret-tag")', ctx, c=note("/")), [])
        self.assertEqual(self.fault("tagging.info(r)", ctx, r=note("/secret/key")).code, "denied")
        self.assertEqual(self.refs("tagging.tagged(c)", ctx, c=note("/secret")), [])

    def test_a_policy_refusing_reads_is_a_fault_not_an_empty_answer(self):
        ctx = self.rt.create_context("none", "r => auth.deny")
        self.assertEqual(self.fault("tagging.tags_under(c)", ctx, c=note("/")).code, "denied")

    def test_published_tag_index_composite(self):
        """std.meta:TagIndex for Note, a Lisse composite (examples/shared/tagindex.py) over the store: resolvable
        like any implementation, the same answers, the store read once, policies applied inside."""
        self.add(publisher(["Note"]))
        got = self.run_("Extension.flat_map(interfaces.resolve(iface.TagIndex, c), d => d.tagged())", c=note("/work"))
        self.assertEqual(sorted(e["ref"].ref for e in got), ["/work/deep/x", "/work/plan"])
        self.assertEqual(self.refs("tagging.tagged(c)", c=note("/")),
                         ["/poem", "/secret/key", "/todo", "/work/deep/x", "/work/plan"])
        ctx = self.rt.create_context("nosecret", NO_SECRET)
        self.assertEqual(self.refs('tagging.matching(c, "work")', ctx, c=note("/")), ["/work/deep/x", "/work/plan"])
        calls = []
        # the invocations themselves (the domain operation's allows_each decisions name a resource each)
        self.rt.audit = lambda d: calls.append(d["operation"]) if not d.get("resources") else None
        self.run_("tagging.tagged(c)", c=note("/"))
        self.assertEqual(calls.count("metastore.all"), 1, calls)

    def test_no_store_registered(self):
        """A host without the store: tagged() is [] (nothing can be in it), a write to a store type is a fault."""
        rt = lisse.Runtime(modules=lib_loader)
        p = ProcessProvider([sys.executable, NOTES], stderr=subprocess.DEVNULL)
        self.procs.append(p)
        rt.register(p)
        ctx = rt.create_context("o", "auth.allow_all")
        self.assertEqual(rt.execute(rt.run("tagging.tagged(c)", {"c": note("/")}), context=ctx), [])
        with self.assertRaises(lisse.Fault) as c:
            rt.execute(rt.run('tagging.add(r, "x")', {"r": note("/todo")}), context=ctx)
        self.assertEqual(c.exception.code, "unbound")


class Experience(Base):
    """tagging.browser over notes with the generic node (Stat, Readable, the metadata panel)."""

    def frontend(self, ctx=None):
        exp = self.rt.run('ux.group({id: "app", title: "Notes", children: [tagging.browser(ref("Note", "/"), {})]})')
        return ux.Frontend(self.rt, ctx or self.ctx, exp)

    def view(self, fe, path, depth=2):
        found = fe.resolve(path)
        return ux.plain(fe.view(found["node"], found["path"], depth))

    def kids(self, v):
        return {c["id"]: c for c in v["children"]["value"]}

    def test_browse_untag_and_find(self):
        self.tag("/todo", "home")
        self.tag("/work/plan", "home", "work")
        self.run_("tagging.rate(r, 8)", r=note("/poem"))
        fe = self.frontend()
        tags = self.kids(self.view(fe, ["tags"]))
        self.assertEqual({i["key"]: i["view"]["title"] for i in tags["all"]["items"]["value"]["value"]},
                         {"home": "home (2)", "work": "work (1)"})
        home = self.kids(self.view(fe, ["tags", "all", "home"]))
        self.assertEqual(sorted(i["key"] for i in home["items"]["items"]["value"]["value"]), ["/todo", "/work/plan"])
        item = self.kids(self.view(fe, ["tags", "all", "home", "items", "/todo"], 1))
        self.assertEqual(set(item), {"tags", "rating", "details", "content", "metadata", "untag"})
        # notes' get and stat don't declare readonly, and an experience reads only readonly operations (spec/ux.md
        # §1): the generic node's Content and Details are faults for notes (findings/tags.md, Round 2)
        self.assertEqual(item["content"]["value"]["value"]["code"], "denied")
        self.assertEqual(item["details"]["value"]["value"]["code"], "denied")
        self.assertEqual(item["tags"]["value"]["value"], ["home"])
        found = fe.resolve(["tags", "all", "home", "items", "/todo", "untag"])
        fe.perform(found["node"], {})
        self.assertEqual(self.run_("tagging.info(r)", r=note("/todo"))["tags"], [])
        rated = self.kids(self.view(fe, ["tags", "rated"]))
        self.assertEqual([i["key"] for i in rated["items"]["items"]["value"]["value"]], ["/poem"])
        act = fe.resolve(["tags", "find-by-tags"])
        self.assertEqual([e["ref"].ref for e in fe.perform(act["node"], {"expr": "home OR rating>=8"})],
                         ["/poem", "/work/plan"])
        panel = fe.resolve(["tags", "all", "home", "items", "/work/plan", "metadata", "rate"])
        fe.perform(panel["node"], {"rating": 4})
        self.assertEqual(self.run_("tagging.info(r)", r=note("/work/plan"))["rating"], 4)


# ------------------------------------------------------------------------------------------------ files: Tagged wins

class Files(Base):
    @classmethod
    def setUpClass(cls):
        if shutil.which("cargo") is None and not os.path.exists(CU_FS):
            raise unittest.SkipTest("cu-fs isn't built")
        if not os.path.exists(CU_FS):
            r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path",
                                os.path.join(REPO, "coreutils", "Cargo.toml"), "-p", "cu-fs"], capture_output=True)
            if r.returncode:
                raise RuntimeError(r.stderr.decode()[-2000:])
        probe = tempfile.NamedTemporaryFile()
        try:
            os.setxattr(probe.name, "user.probe", b"1")
        except OSError:
            raise unittest.SkipTest("no user extended attributes here")
        finally:
            probe.close()

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.dir, "root")
        os.makedirs(os.path.join(self.root, "d"))
        for n in ("a.txt", "d/b.txt"):
            with open(os.path.join(self.root, n), "w") as f:
                f.write(n)
        self.add(ProcessProvider([CU_FS, self.root], stderr=subprocess.DEVNULL))

    def f(self, rel=""):
        return lisse.RefValue("File", os.path.join(self.root, rel) if rel else self.root)

    def with_meta(self):
        return self.add(ProcessProvider([sys.executable, META, self.root], stderr=subprocess.DEVNULL))

    def test_without_meta_files_go_to_the_store_and_a_rename_loses_them(self):
        self.assertEqual(self.run_("tagging.where(r)", r=self.f("a.txt")), "store")
        self.run_('tagging.add(r, "s")', r=self.f("a.txt"))
        self.assertEqual(self.refs_under(), [os.path.join(self.root, "a.txt")])
        os.rename(os.path.join(self.root, "a.txt"), os.path.join(self.root, "z.txt"))
        self.assertEqual(self.run_("tagging.info(r)", r=self.f("z.txt"))["tags"], [])     # keyed by name

    def refs_under(self):
        return sorted(e["ref"].ref for e in self.run_("tagging.tagged(c)", c=self.f()))

    def test_tagged_wins_over_the_store(self):
        a = self.f("a.txt")
        self.run_('metastore.set_tags({of: r, tags: ["from-store"]})', r=a)     # written before meta was there
        self.with_meta()
        self.assertEqual(self.run_("tagging.where(r)", r=a), "own")
        self.assertEqual(self.run_("tagging.info(r)", r=a)["tags"], [])
        self.run_('tagging.add(r, "x")', r=a)
        self.assertEqual(os.getxattr(a.ref, "user.xdg.tags"), b"x")
        got = self.run_("tagging.tagged(c)", c=self.f())
        self.assertEqual([(e["ref"].ref, e["tags"], e["path"]) for e in got], [(a.ref, ["x"], "a.txt")])
        self.assertEqual(self.run_("tagging.tags_under(c)", c=self.f()), [{"tag": "x", "count": 1}])

    def test_xattr_tags_follow_a_rename(self):
        self.with_meta()
        self.run_('tagging.add(r, "keep")', r=self.f("d/b.txt"))
        os.rename(os.path.join(self.root, "d/b.txt"), os.path.join(self.root, "d/c.txt"))
        self.assertEqual(self.run_("tagging.info(r)", r=self.f("d/c.txt"))["tags"], ["keep"])
        self.assertEqual(self.run_('tagging.matching(c, "keep")', c=self.f("d"))[0]["path"], "d/c.txt")

    def test_store_entries_of_other_types_under_a_folder_are_found(self):
        """A folder's TagIndex (xattrs) plus the store's entries under it of types without Tagged (a note isn't
        under a file folder, so none here: within is false across unrelated types)."""
        self.with_meta()
        self.tag("/todo", "n")
        self.run_('tagging.add(r, "f")', r=self.f("a.txt"))
        self.assertEqual(self.refs_under(), [os.path.join(self.root, "a.txt")])
        self.assertEqual(sorted(e["ref"].ref for e in self.run_("tagging.tagged(c)", c=note("/"))), ["/todo"])

    def test_two_meta_processes_never_lose_a_tag(self):
        """meta.py's add_tags: an flock on the file around read-modify-write of user.xdg.tags."""
        self.with_meta()
        other = lisse.Runtime(modules=lib_loader)
        for argv in ([CU_FS, self.root], [sys.executable, META, self.root]):
            p = ProcessProvider(argv, stderr=subprocess.DEVNULL)
            self.procs.append(p)
            other.register(p)
        ctx2 = other.create_context("o2", "auth.allow_all")
        a = self.f("a.txt")
        errors = []

        def writer(rt, ctx, prefix):
            try:
                for i in range(15):
                    rt.execute(rt.run("tagging.add(r, t)", {"r": a, "t": f"{prefix}{i}"}), context=ctx)
            except Exception as e:      # noqa: BLE001
                errors.append(e)
        ts = [threading.Thread(target=writer, args=(self.rt, self.ctx, "a")),
              threading.Thread(target=writer, args=(other, ctx2, "b"))]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(os.getxattr(a.ref, "user.xdg.tags").decode().split(",")), 30)

    def test_dolphin_commas_and_spaces(self):
        self.with_meta()
        a = self.f("a.txt")
        os.setxattr(a.ref, "user.xdg.tags", " work ,,red, work,big  project".encode())
        self.assertEqual(self.run_("tagging.info(r)", r=a)["tags"], ["work", "red", "big  project"])
        self.run_('tagging.remove(r, "red")', r=a)
        self.assertEqual(os.getxattr(a.ref, "user.xdg.tags"), b"work,big  project")       # normalized on write
        self.assertEqual(self.fault('tagging.add(r, "x,y")', r=a).code, "arg")
        self.assertEqual(self.fault('meta.add_tags({of: r, tags: ["x,y"]})', r=a).code, "arg")


if __name__ == "__main__":
    unittest.main()
