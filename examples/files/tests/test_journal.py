"""std.change:Journal (coreutils/lib/interfaces.lis; findings/ROUND2.md "As built: change journal"): providers say what
they changed, and the search index (coreutils/lib/indexing.lis + examples/shared/providers/index.py) and the sidecar
tag store (coreutils/lib/tagging.lis + examples/shared/providers/metastore.py) catch up by themselves.

Pure parts (lisse.sdk.ChangeJournal, the index store's `journal` operation on a Store object), then integration over
cu-fs (Rust: in-place edits, renames, deletes through the provider, a restarted provider) and the notes provider
(coreutils/tests/notes_provider.py: store-backed tags, its own `rename`, a small journal, --no-journal), with
policies (a guest refused change.observe, a policy refusing meta.write) and concurrent syncs.

    cd examples/files/tests && python3 -m unittest test_journal
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import test_indexing_module as idx                     # noqa: E402  (its Env/Base: a runtime with the index store)
import test_tagging_module as tg                       # noqa: E402  (its Base: notes + the metastore)
import lisse                                           # noqa: E402
from lisse import RefValue                             # noqa: E402
from lisse.sdk import ProcessProvider, ChangeJournal   # noqa: E402
store = idx.store                                      # the index store's module (main() not run)

NOTES, CU_FS, METASTORE = idx.NOTES, idx.CU_FS, idx.METASTORE
FS_ID, NOTES_ID = "org.lisse.coreutils.fs", "org.example.notes"


def note(p):
    return RefValue("Note", p)


def write_src(text):
    return ('Extension.flat_map(fs.create({of: f}), w => do Extension { _ <- w.write(' + json.dumps(text) +
            '); <- w.close() })')


def note_write(text):
    return ('Extension.flat_map(notes.create({of: f}), w => do Extension { _ <- w.write(' + json.dumps(text) +
            '); <- w.close() })')


class Calls:
    """The invocations a runtime makes (its audit hook), by operation name."""

    def __init__(self, rt):
        self.rt, self.ops = rt, []
        # invocations: a store's allows_each decisions while serving one are audited under its name too, right
        # after it, so consecutive records of one operation count once
        rt.audit = lambda d: None if self.ops and self.ops[-1] == d.get("operation") or d.get("hypothetical") \
            else self.ops.append(d.get("operation"))

    def take(self):
        out, self.ops = self.ops, []
        return out


# --------------------------------------------------------------------------------------------- the provider helper

class Helper(unittest.TestCase):
    """lisse.sdk.ChangeJournal: cursors, epochs, retention."""

    def test_since_empty_starts_following(self):
        j = ChangeJournal("j")
        j.record("created", "a")
        c = j.changes("")
        self.assertEqual((c["journal"], c["complete"], c["events"]), ("j", True, []))
        self.assertEqual(c["cursor"], j.cursor())

    def test_events_after_the_cursor_in_order_with_their_fields(self):
        j = ChangeJournal("j")
        c0 = j.cursor()
        j.record("created", "a", parent="/")
        j.record("moved", "a", parent="/", to="b", to_parent="/d")
        c1 = j.cursor()
        j.record("deleted", "b")
        self.assertEqual(j.changes(c0)["events"], [{"kind": "created", "ref": "a", "parent": "/"},
                                                   {"kind": "moved", "ref": "a", "parent": "/", "to": "b",
                                                    "to_parent": "/d"},
                                                   {"kind": "deleted", "ref": "b"}])
        self.assertEqual(j.changes(c1)["events"], [{"kind": "deleted", "ref": "b"}])
        now = j.changes(c1)["cursor"]
        self.assertEqual(j.changes(now), {"journal": "j", "cursor": now, "complete": True, "events": []})

    def test_another_epoch_malformed_or_ahead_is_incomplete(self):
        j, other = ChangeJournal("j"), ChangeJournal("j")
        j.record("created", "a")
        self.assertNotEqual(j.epoch, other.epoch)
        for bad in (other.cursor(), "garbage", f"{j.epoch}:99", f"{j.epoch}:-1", f"{j.epoch}:x", ":0", "0",
                    f"{j.epoch}:" + "9" * 30):
            c = j.changes(bad)
            self.assertEqual((c["complete"], c["events"], c["cursor"]), (False, [], j.cursor()), bad)

    def test_retention_is_bounded(self):
        j = ChangeJournal("j", size=3)
        c0 = j.cursor()
        for i in range(3):
            j.record("changed", i)
        self.assertEqual(len(j.changes(c0)["events"]), 3)           # exactly what is kept: still complete
        j.record("changed", 3)
        self.assertFalse(j.changes(c0)["complete"])                  # one too old
        self.assertEqual([e["ref"] for e in j.changes(f"{j.epoch}:1")["events"]], [1, 2, 3])
        self.assertEqual(len(j.events), 3)

    def test_lose_makes_older_cursors_incomplete(self):
        j = ChangeJournal("j")
        c0 = j.cursor()
        j.record("moved", "a", to="b")
        j.lose()
        c1 = j.cursor()
        j.record("created", "c")
        self.assertFalse(j.changes(c0)["complete"])
        self.assertEqual([e["ref"] for e in j.changes(c1)["events"]], ["c"])

    def test_bad_kinds_and_names_are_refused(self):
        with self.assertRaises(ValueError):
            ChangeJournal("")
        with self.assertRaises(ValueError):
            ChangeJournal("j").record("renamed", "a")

    def test_threads_never_lose_an_event(self):
        j = ChangeJournal("j", size=100000)
        c0 = j.cursor()
        ts = [threading.Thread(target=lambda k=k: [j.record("changed", (k, i)) for i in range(500)]) for k in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(j.changes(c0)["events"]), 4000)
        self.assertTrue(j.cursor().endswith(":4000"))


# --------------------------------------------------------------------------------------------- the index store

class IndexStoreJournal(unittest.TestCase):
    """The index store's `journal` operation, on a Store object: what it drops, what it asks to read again, the
    compare-and-set on the cursor, pending work."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="lisse-store-")
        store.S = self.s = store.Store(self.dir)
        self.R, self.A, self.B = RefValue("T", "/r"), RefValue("T", "/r/a"), RefValue("T", "/r/b")
        self.X, self.Y = RefValue("T", "/r/a/x"), RefValue("T", "/r/a/y")
        self.OUT = RefValue("T", "/elsewhere")
        self.put(self.A, self.R, "a", kind="dir")
        self.put(self.B, self.R, "b", kind="dir")
        self.put(self.X, self.A, "x", "alpha")
        self.put(self.Y, self.A, "y", "beta")
        for c in (self.R, self.A, self.B):
            self.s.dirs[store.key(c)] = 5.0
        self.s.sources[store.key(self.R)] = time.time()
        self.follow("c0")

    def put(self, ref, parent, name, text=None, kind="file"):
        e = {"ref": ref, "parent": parent, "name": name, "kind": kind, "size": 1, "modified": 1.0,
             "state": "text" if text is not None else "none"}
        if text is not None:
            e["text"] = text
        store._put(e)

    def apply(self, since, cursor, events, complete=True, journal="J", of=None):
        return store.journal(None, of or self.R, journal, since, cursor, complete, events)

    def follow(self, cursor):
        self.assertTrue(self.apply("", cursor, [])["applied"])

    def due(self):
        return store.due(None, self.R, 3600)

    def test_started_following_is_recorded_and_nothing_else(self):
        self.assertEqual(self.due()["journal"], "J")
        self.assertEqual(self.due()["cursor"], "c0")
        self.assertFalse(self.due()["due"])

    def test_compare_and_set_the_second_sync_does_nothing(self):
        ev = [{"kind": "created", "ref": RefValue("T", "/r/a/z"), "parent": self.A}]
        a = self.apply("c0", "c1", ev)
        self.assertEqual((a["applied"], [store.key(r) for r in a["relist"]]), (True, [store.key(self.A)]))
        b = self.apply("c0", "c1", ev)                    # the same batch, pulled by a concurrent search
        self.assertEqual(b, {"applied": False, "walk": False, "relist": [], "reread": []})
        self.assertEqual(self.due()["cursor"], "c1")

    def test_deleted_drops_at_once_and_relists_the_parent(self):
        a = self.apply("c0", "c1", [{"kind": "deleted", "ref": self.X, "parent": self.A}])
        self.assertNotIn(store.key(self.X), self.s.entries)
        self.assertEqual([r.ref for r in a["relist"]], ["/r/a"])
        self.assertEqual(self.s.dirs[store.key(self.A)], -1)        # pending until listed again
        self.assertTrue(self.due()["due"])
        store.listed(None, self.A, 6.0)
        self.assertFalse(self.due()["due"])

    def test_a_deleted_container_takes_what_only_it_held(self):
        a = self.apply("c0", "c1", [{"kind": "deleted", "ref": self.Y, "parent": self.A},
                                    {"kind": "deleted", "ref": self.X, "parent": self.A},
                                    {"kind": "deleted", "ref": self.A, "parent": self.R}])
        self.assertEqual({store.key(self.B)}, set(self.s.entries))
        self.assertEqual([r.ref for r in a["relist"]], ["/r"])      # /r/a is gone: not listed again

    def test_moved_drops_the_old_and_lists_both_containers(self):
        new = RefValue("T", "/r/b/x2")
        a = self.apply("c0", "c1", [{"kind": "moved", "ref": self.X, "parent": self.A, "to": new,
                                     "to_parent": self.B}])
        self.assertNotIn(store.key(self.X), self.s.entries)
        self.assertEqual(sorted(r.ref for r in a["relist"]), ["/r/a", "/r/b"])
        self.assertFalse(a["walk"])

    def test_parents_from_the_store_when_the_event_has_none(self):
        a = self.apply("c0", "c1", [{"kind": "deleted", "ref": self.X}])
        self.assertEqual([r.ref for r in a["relist"]], ["/r/a"])

    def test_a_move_the_store_cant_place_asks_for_a_walk(self):
        a = self.apply("c0", "c1", [{"kind": "moved", "ref": self.X, "to": RefValue("T", "/r/somewhere/x")}])
        self.assertTrue(a["walk"])
        self.assertNotIn(store.key(self.X), self.s.entries)

    def test_changed_entries_are_read_again_not_their_folder(self):
        a = self.apply("c0", "c1", [{"kind": "changed", "ref": self.X, "parent": self.A}])
        self.assertEqual(a["relist"], [])
        self.assertEqual([(r["ref"].ref, r["parent"].ref, r["name"]) for r in a["reread"]], [("/r/a/x", "/r/a", "x")])
        self.assertEqual(self.s.entries[store.key(self.X)]["modified"], -1)
        self.assertTrue(self.due()["due"])                          # pending until read again
        plan = {c["ref"].ref: c["modified"] for c in store.containers(None, self.R)}
        self.assertEqual(plan["/r/a"], -1)                          # a walk lists /r/a again (and reads x)
        self.assertEqual(plan["/r/b"], 5.0)
        self.put(self.X, self.A, "x", "alpha two")
        self.assertFalse(self.due()["due"])

    def test_a_denied_read_stays_pending(self):
        self.apply("c0", "c1", [{"kind": "changed", "ref": self.X, "parent": self.A}])
        store._put({"ref": self.X, "parent": self.A, "name": "x", "kind": "file", "size": 1, "modified": -1,
                    "state": "denied"})
        self.assertTrue(self.due()["due"])

    def test_events_outside_the_source_are_ignored(self):
        a = self.apply("c0", "c1", [{"kind": "created", "ref": RefValue("T", "/elsewhere/n"), "parent": self.OUT},
                                    {"kind": "changed", "ref": RefValue("T", "/elsewhere/m")},
                                    {"kind": "created", "ref": RefValue("T", "/nowhere")}])
        self.assertEqual((a["relist"], a["reread"], a["walk"]), ([], [], False))
        self.assertFalse(self.due()["due"])

    def test_incomplete_or_another_journal_walks(self):
        a = self.apply("c0", "c1", [], complete=False)
        self.assertEqual((a["applied"], a["walk"]), (True, True))
        self.assertEqual(self.due()["cursor"], "c1")
        b = self.apply("c1", "k0", [], journal="K")
        self.assertEqual((b["applied"], b["walk"]), (True, True))
        self.assertEqual((self.due()["journal"], self.due()["cursor"]), ("K", "k0"))

    def test_cursors_are_per_source(self):
        other = self.A
        self.assertTrue(self.apply("", "c0", [], of=other)["applied"])
        self.apply("c0", "c1", [{"kind": "deleted", "ref": self.Y, "parent": self.A}])
        self.assertEqual(store.due(None, other, 3600)["cursor"], "c0")     # A follows on its own
        a = self.apply("c0", "c1", [{"kind": "deleted", "ref": self.Y, "parent": self.A}], of=other)
        self.assertTrue(a["applied"])

    def test_cursors_and_pending_persist(self):
        self.apply("c0", "c1", [{"kind": "changed", "ref": self.X, "parent": self.A}])
        self.s.save()
        again = store.S = store.Store(self.dir)
        self.assertEqual(again.cursors[store.key(self.R)], {"journal": "J", "cursor": "c1"})
        self.assertEqual(again.pending[store.key(self.R)], {store.key(self.X)})
        self.assertTrue(store.due(None, self.R, 3600)["due"])


# --------------------------------------------------------------------------------------------- the index over cu-fs

@unittest.skipUnless(os.path.exists(CU_FS), "cu-fs not built")
class FsIndex(idx.Base):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        files = {"a/one.txt": "alpha bravo\n", "a/sub/two.md": "alpha charlie\n", "a/sub/deep/three.md": "delta\n",
                 "b/four.txt": "alpha echo\n", "secret/key.txt": "hunter2\n"}
        for rel, data in files.items():
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(data)
        self.e = self.env()
        self.log = open(os.path.join(self.tmp, "fs.log"), "w+")
        self.addCleanup(self.log.close)
        self.fs = self.start_fs()
        self.TOP = RefValue("File", self.root)
        self.calls = Calls(self.e.rt)

    def start_fs(self):
        p = ProcessProvider([CU_FS, self.root], stderr=self.log)
        self.e.rt.register(p)
        self.e.procs.append(p)
        return p

    def restart_fs(self):
        self.e.rt.unregister(FS_ID)
        self.fs.close()
        self.e.procs.remove(self.fs)
        self.fs = self.start_fs()

    def F(self, rel):
        return RefValue("File", os.path.join(self.root, rel))

    def t(self, q, policy=None, **o):
        return sorted(self.e.titles(q, self.TOP, policy, **dict({"max_age": 3600}, **o)))

    def logged(self):
        self.log.flush()
        self.log.seek(0)
        out = self.log.read().splitlines()
        self.log.seek(0)
        self.log.truncate()
        return out

    def test_an_in_place_edit_is_found_by_the_very_next_search(self):
        self.assertEqual(self.t("bravo"), ["a/one.txt"])
        folder = os.path.join(self.root, "a")
        st = os.stat(folder)
        self.e.x(write_src("zulu kilo\n"), f=self.F("a/one.txt"))
        os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns))       # the folder's time says nothing changed
        self.logged()
        self.assertEqual(self.t("zulu"), ["a/one.txt"])               # max_age 3600: no walk, the journal
        self.assertEqual(self.t("bravo"), [])
        log = self.logged()
        self.assertIn("open " + self.F("a/one.txt").ref, log)        # the file read again...
        self.assertFalse([x for x in log if x.startswith("list ")], log)   # ...without listing anything

    def test_without_following_the_same_edit_is_missed(self):
        """The control: a caller refused change.observe searches as before the journal: the edit is missed."""
        no_observe = lambda r: "deny" if r["action"] == "change.observe" else "allow"    # noqa: E731
        self.assertEqual(self.t("bravo"), ["a/one.txt"])                # the owner started following
        self.assertEqual(self.t("bravo", no_observe), ["a/one.txt"])
        folder = os.path.join(self.root, "a")
        st = os.stat(folder)
        self.e.x(write_src("zulu kilo\n"), f=self.F("a/one.txt"))
        os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(self.t("zulu", no_observe, max_age=0), [])     # even a walk trusts the folder's time
        self.assertEqual(self.t("zulu"), ["a/one.txt"])                 # the owner follows: found

    def test_create_rename_and_delete_through_the_provider(self):
        self.assertEqual(self.t("alpha"), ["a/one.txt", "a/sub/two.md", "b/four.txt"])
        self.e.x(write_src("new foxtrot\n"), f=self.F("b/new.txt"))
        self.assertEqual(self.t("foxtrot"), ["b/new.txt"])
        self.e.x("fs.rename({of: a, to: b})", a=self.F("a/sub"), b=self.F("b/moved"))
        self.assertEqual(self.t("charlie"), ["b/moved/two.md"])         # the old path dropped at once
        self.assertEqual(self.t("delta"), ["b/moved/deep/three.md"])
        self.assertEqual(self.t("name:sub"), [])
        self.e.x("fs.remove({of: a})", a=self.F("b/moved/two.md"))
        self.assertEqual(self.t("charlie"), [])
        self.e.x("fs.mkdir({of: a})", a=self.F("b/golf"))
        self.assertEqual(self.t("golf"), ["b/golf"])

    def test_the_journal_itself(self):
        c = self.e.x('fs.changes({of: a, since: ""})', a=self.TOP)
        self.assertEqual((c["journal"], c["complete"], c["events"]), ("org.lisse.coreutils.fs", True, []))
        self.e.x("fs.rename({of: a, to: b})", a=self.F("a/sub"), b=self.F("b/sub"))
        self.e.x("fs.chmod({of: a, mode: 384})", a=self.F("b/four.txt"))
        self.e.x('fs.ln({of: a, target: "four.txt"})', a=self.F("b/l"))
        self.e.x("fs.mkdir_in({of: a, name: \"n\"})", a=self.F("b"))
        self.e.x(write_src("x"), f=self.F("b/n/f"))
        self.e.x(write_src("y"), f=self.F("b/n/f"))
        self.e.x("fs.remove({of: a})", a=self.F("b/n/f"))
        got = self.e.x("fs.changes({of: a, since: s})", a=self.F("b"), s=c["cursor"])   # any File: the whole domain
        ev = [(x["kind"], x["ref"].ref[len(self.root):], x.get("to") and x["to"].ref[len(self.root):],
               x.get("parent") and x["parent"].ref[len(self.root):]) for x in got["events"]]
        self.assertEqual(ev, [("moved", "/a/sub", "/b/sub", "/a"), ("moved", "/a/sub/deep", "/b/sub/deep", "/a/sub"),
                              ("moved", "/a/sub/deep/three.md", "/b/sub/deep/three.md", "/a/sub/deep"),
                              ("moved", "/a/sub/two.md", "/b/sub/two.md", "/a/sub"),
                              ("changed", "/b/four.txt", None, "/b"), ("created", "/b/l", None, "/b"),
                              ("created", "/b/n", None, "/b"), ("created", "/b/n/f", None, "/b/n"),
                              ("changed", "/b/n/f", None, "/b/n"), ("deleted", "/b/n/f", None, "/b/n")])
        self.assertEqual(got["events"][0]["to_parent"].ref, self.root + "/b")
        self.assertTrue(got["complete"])
        # a failed change isn't a change
        with self.assertRaises(lisse.Fault):
            self.e.x("fs.remove({of: a})", a=self.F("nothing"))
        self.assertEqual(self.e.x("fs.changes({of: a, since: s})", a=self.TOP, s=got["cursor"])["events"], [])
        for bad in ("nonsense", got["cursor"] + "0", "1-2:3"):
            self.assertFalse(self.e.x("fs.changes({of: a, since: s})", a=self.TOP, s=bad)["complete"], bad)

    def test_changes_is_readonly_and_not_a_read(self):
        op = self.e.rt.ops["fs.changes"]
        self.assertTrue(op.readonly)
        reads = lambda r: "allow" if r["action"].endswith(".read") or r["action"] == "search" else "deny"  # noqa
        with self.assertRaises(lisse.Fault) as c:
            self.e.x('fs.changes({of: a, since: ""})', reads, a=self.TOP)
        self.assertEqual(c.exception.code, "denied")

    def test_a_restarted_provider_makes_the_index_walk(self):
        self.assertEqual(self.t("alpha"), ["a/one.txt", "a/sub/two.md", "b/four.txt"])
        with open(os.path.join(self.root, "b", "outside.txt"), "w") as f:   # an editor: not in the journal
            f.write("hotel\n")
        self.assertEqual(self.t("hotel"), [])                           # not due, nothing in the journal
        self.restart_fs()
        self.calls.take()
        self.assertEqual(self.t("hotel"), ["b/outside.txt"])            # complete false: a walk
        self.assertIn("index.containers", self.calls.take())
        self.assertEqual(self.t("hotel"), ["b/outside.txt"])
        self.assertNotIn("index.containers", self.calls.take())         # following again: no more walks

    def test_nothing_changed_costs_one_call(self):
        self.t("alpha")
        self.calls.take()
        self.t("alpha")
        self.assertEqual(self.calls.take(), ["index.due", "fs.changes", "index.lookup"])
        self.e.x(write_src("x"), f=self.F("b/new.txt"))
        self.calls.take()
        self.t("alpha")
        ops = self.calls.take()
        self.assertIn("index.journal", ops)
        self.assertNotIn("index.containers", ops)

    def test_a_guest_refused_observe_searches_and_keeps_the_owners_cursor(self):
        guest = lambda r: "deny" if r["action"] == "change.observe" or any(                 # noqa: E731
            str(x.ref).startswith(self.root + "/secret") for x in r["resources"]) else "allow"
        self.assertEqual(self.t("hunter2"), ["secret/key.txt"])
        cur = self.e.x("index.due({of: t})", t=self.TOP)["cursor"]
        self.e.x(write_src("india secret\n"), f=self.F("secret/key.txt"))
        self.e.x(write_src("india public\n"), f=self.F("b/four.txt"))
        self.calls.take()
        self.assertEqual(self.t("india", guest, max_age=0), ["b/four.txt"])     # the walk, as without a journal
        self.assertNotIn("index.journal", self.calls.take())
        self.assertEqual(self.e.x("index.due({of: t})", t=self.TOP)["cursor"], cur)   # untouched
        self.assertEqual(self.t("india"), ["b/four.txt", "secret/key.txt"])     # the owner follows the journal
        self.assertEqual(self.t("india", guest), ["b/four.txt"])               # never the secret

    def test_a_guest_who_observes_but_cant_list_leaves_the_change_pending(self):
        no_secret = lambda r: "deny" if any(str(x.ref).startswith(self.root + "/secret")   # noqa: E731
                                            for x in r["resources"]) else "allow"
        self.assertEqual(self.t("hunter2"), ["secret/key.txt"])
        self.e.x(write_src("juliet\n"), f=self.F("secret/new.txt"))
        self.assertEqual(self.t("juliet", no_secret), [])               # applied the journal, couldn't list
        self.assertTrue(self.e.x("index.due({of: t, max_age: 3600})", t=self.TOP)["due"])
        self.assertEqual(self.t("juliet"), ["secret/new.txt"])          # the owner's search: pending, listed
        self.assertFalse(self.e.x("index.due({of: t, max_age: 3600})", t=self.TOP)["due"])

    def test_a_caller_refused_the_cache_writes_still_searches(self):
        no_cache = lambda r: "deny" if r["action"] == "index.cache" else "allow"           # noqa: E731
        self.assertEqual(self.t("bravo"), ["a/one.txt"])
        cur = self.e.x("index.due({of: t})", t=self.TOP)["cursor"]
        self.e.x(write_src("quebec\n"), f=self.F("a/one.txt"))
        self.assertEqual(self.t("bravo", no_cache), ["a/one.txt"])     # stale, but no fault
        self.assertEqual(self.e.x("index.due({of: t})", t=self.TOP)["cursor"], cur)
        self.assertEqual(self.t("quebec"), ["a/one.txt"])

    def test_concurrent_searches_apply_once_and_agree(self):
        self.t("alpha")
        self.e.x("fs.rename({of: a, to: b})", a=self.F("a/sub"), b=self.F("b/sub2"))
        out, errors = [], []

        def go():
            try:
                out.append(self.t("charlie"))
            except Exception as ex:                                     # noqa: BLE001
                errors.append(ex)
        ts = [threading.Thread(target=go) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.t("charlie"), ["b/sub2/two.md"])
        self.assertEqual(self.t("name:sub"), [])
        self.assertTrue(all(o in (["b/sub2/two.md"], [], ["a/sub/two.md"]) for o in out), out)


# --------------------------------------------------------------------------------------------- the index over notes

class NotesIndex(idx.Base):
    """Notes keep no times: a walk lists every folder again, so max_age 3600 isolates the journal."""

    def start(self, *flags):
        self.e = self.env()
        self.notes = self.e.process([sys.executable, NOTES, *flags])
        self.TOP = note("/")
        self.calls = Calls(self.e.rt)

    def t(self, q, policy=None, **o):
        return sorted(self.e.titles(q, self.TOP, policy, **dict({"max_age": 3600}, **o)))

    def test_rename_and_delete_without_a_walk(self):
        self.start()
        self.assertEqual(self.t("alpha"), ["secret/key", "work/deep/x", "work/plan"])
        self.calls.take()
        self.e.x("notes.rename({of: a, to: b})", a=note("/work"), b=note("/job"))
        self.assertEqual(self.t("alpha"), ["job/deep/x", "job/plan", "secret/key"])
        self.e.x("notes.remove({of: a})", a=note("/job/plan"))
        self.assertEqual(self.t("alpha"), ["job/deep/x", "secret/key"])
        self.assertNotIn("index.containers", self.calls.take())

    def test_a_cursor_too_old_walks(self):
        self.start("--journal-size", "3")
        self.t("alpha")
        for i in range(2):
            self.e.x(note_write(f"lima {i}"), f=note(f"/n{i}"))
        self.calls.take()
        self.assertEqual(self.t("lima"), ["n0", "n1"])
        self.assertNotIn("index.containers", self.calls.take())         # 2 <= 3 kept: applied, no walk
        for i in range(2, 6):
            self.e.x(note_write(f"lima {i}"), f=note(f"/n{i}"))
        self.assertEqual(self.t("lima"), ["n0", "n1", "n2", "n3", "n4", "n5"])
        self.assertIn("index.containers", self.calls.take())            # 4 > 3: complete false, a walk

    def test_a_restarted_provider_walks(self):
        self.start()
        self.e.x(note_write("mike"), f=note("/m"))
        self.assertEqual(self.t("mike"), ["m"])
        self.e.rt.unregister(NOTES_ID)
        self.notes.close()
        self.e.procs.remove(self.notes)
        self.notes = self.e.process([sys.executable, NOTES])             # its memory is gone: /m too
        self.assertEqual(self.t("mike"), [])

    def test_without_a_journal_exactly_as_before(self):
        self.start("--no-journal")
        self.assertEqual(self.t("alpha"), ["secret/key", "work/deep/x", "work/plan"])
        self.e.x(note_write("november"), f=note("/work/z"))
        self.calls.take()
        self.assertEqual(self.t("november"), [])                        # not due: missed, as before
        self.assertEqual(self.calls.take(), ["index.due", "index.lookup"])      # no journal call at all
        self.e.x("indexing.touch(r)", r=note("/work/z"))
        self.assertEqual(self.t("november"), ["work/z"])

    def test_a_guest_never_sees_a_denied_subtree_through_events(self):
        self.start()
        guest = lambda r: "deny" if any(x.ref == "/secret" or str(x.ref).startswith("/secret/")      # noqa: E731
                                        for x in r["resources"]) else "allow"
        self.t("alpha")
        self.e.x(note_write("oscar"), f=note("/secret/o"))
        self.e.x(note_write("oscar"), f=note("/o"))
        self.assertEqual(self.t("oscar", guest), ["o"])
        self.assertEqual(self.t("oscar"), ["o", "secret/o"])
        self.assertEqual(self.t("oscar", guest), ["o"])


# --------------------------------------------------------------------------------------------- the tag store

class TagStore(tg.Base):
    """tagging + metastore over Note (store-backed: no Tagged), whose provider implements Journal."""

    def info(self, p, ctx=None):
        return self.run_("tagging.info(r)", ctx, r=note(p))

    def journals(self):
        return self.stored().get("journals", {})

    def test_a_rename_keeps_tags_with_descendants(self):
        self.tag("/work/plan", "keep")
        self.tag("/work/deep/x", "deep")
        self.run_("tagging.rate(r, 7)", r=note("/work"))
        self.run_("notes.rename({of: a, to: b})", a=note("/work"), b=note("/job"))
        self.assertEqual(self.info("/job/plan")["tags"], ["keep"])
        self.assertEqual(self.info("/job/deep/x")["tags"], ["deep"])
        self.assertEqual(self.info("/job")["rating"], 7)
        self.assertEqual(self.info("/work/plan")["tags"], [])
        self.assertEqual(sorted(k for k in self.stored()["entries"]),
                         sorted(json.dumps({"$ref": {"ref": p, "type": "Note"}}, separators=(",", ":"))
                                for p in ("/job", "/job/deep/x", "/job/plan")))

    def test_browsing_syncs_first(self):
        self.tag("/work/plan", "keep")
        self.run_("notes.rename({of: a, to: b})", a=note("/work/plan"), b=note("/plan2"))
        got = self.run_("tagging.tagged(c)", c=note("/"))             # nothing asked info first
        self.assertEqual([e["ref"].ref for e in got], ["/plan2"])
        self.run_("notes.remove({of: a})", a=note("/plan2"))
        self.assertEqual(self.run_("tagging.tags_under(c)", c=note("/")), [])

    def test_the_published_tag_index_syncs_too(self):
        self.add(tg.publisher(["Note"]))
        self.tag("/todo", "t")
        self.run_("notes.rename({of: a, to: b})", a=note("/todo"), b=note("/work/todo"))
        got = self.run_("Extension.flat_map(interfaces.resolve(iface.TagIndex, c), d => d.tagged())", c=note("/work"))
        self.assertEqual([e["ref"].ref for e in got], ["/work/todo"])

    def test_a_delete_forgets(self):
        self.tag("/todo", "gone")
        self.run_('tagging.comment(r, "bye")', r=note("/todo"))
        self.run_("notes.remove({of: r})", r=note("/todo"))
        self.assertEqual(self.info("/todo"), {"tags": [], "rating": 0, "comment": ""})
        self.assertEqual(self.stored()["entries"], {})
        # a new note made there later starts clean
        self.run_(note_write("again"), f=note("/todo"))
        self.assertEqual(self.info("/todo")["tags"], [])

    def test_writes_sync_first(self):
        self.tag("/todo", "a")
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        self.assertEqual(self.run_('tagging.add(r, "b")', r=note("/todo2")), ["a", "b"])

    def test_explicit_move_and_the_journal_compose(self):
        """Glue written before journals (tagging.move after a rename) and the journal's own event: either order
        carries the tags once."""
        self.tag("/todo", "a")
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        self.run_("tagging.move(x, y)", x=note("/todo"), y=note("/todo2"))       # syncs first, then finds /todo empty
        self.assertEqual(self.info("/todo2")["tags"], ["a"])
        self.assertEqual(self.info("/todo")["tags"], [])

    def test_nothing_changed_costs_one_extra_call(self):
        self.tag("/todo", "a")
        calls = Calls(self.rt)
        self.info("/todo")
        self.assertEqual(calls.take(), ["metastore.state", "notes.changes"])
        self.run_(note_write("x"), f=note("/poem"))                     # an event that touches no metadata
        calls.take()
        self.info("/todo")
        self.assertEqual(calls.take(), ["metastore.state", "notes.changes", "metastore.apply", "metastore.get"])

    def test_compare_and_set_never_applies_a_batch_twice(self):
        """[moved A -> B] applied, then a new resource named A gets tags: the same batch applied again (a concurrent
        sync that pulled it from the same cursor) must not carry the new A's tags to B."""
        self.tag("/todo", "old")
        self.info("/todo")                                              # following from here
        st = self.run_("metastore.state({of: r})", r=note("/todo"))
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        ch = self.run_("notes.changes({of: r, since: s})", r=note("/"), s=st["cursor"])
        apply = ("metastore.apply({of: r, journal: c.journal, since: s, cursor: c.cursor, complete: c.complete, "
                 "events: c.events})")
        first = self.run_(apply, r=note("/"), c=ch, s=st["cursor"])
        self.assertEqual((first["applied"], first["changed"]), (True, 1))
        self.run_(note_write("new"), f=note("/todo"))
        self.tag("/todo", "new")
        second = self.run_(apply, r=note("/"), c=ch, s=st["cursor"])
        self.assertEqual((second["applied"], second["reason"]), (False, "moved"))
        self.assertNotEqual(second["cursor"], st["cursor"])
        self.assertEqual(self.info("/todo2")["tags"], ["old"])
        self.assertEqual(self.info("/todo")["tags"], ["new"])

    def test_concurrent_syncs(self):
        for i in range(5):
            self.tag(f"/work/deep/x", f"t{i}")
        self.info("/work/deep/x")
        self.run_("notes.rename({of: x, to: y})", x=note("/work"), y=note("/job"))
        errors = []

        def go():
            try:
                self.run_("tagging.info(r)", r=note("/job/deep/x"))
            except Exception as ex:                                     # noqa: BLE001
                errors.append(ex)
        ts = [threading.Thread(target=go) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        self.run_(note_write("y"), f=note("/work"))
        self.tag("/work", "fresh")
        self.assertEqual(self.info("/job/deep/x")["tags"], [f"t{i}" for i in range(5)])
        self.assertEqual(self.info("/work")["tags"], ["fresh"])
        self.assertEqual(self.info("/job")["tags"], [])

    def test_a_guest_refused_observe_reads_and_leaves_the_cursor(self):
        self.tag("/todo", "a")
        self.info("/todo")
        before = self.journals()
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        guest = self.rt.create_context("guest", tg.READS)               # *.read: not change.observe, not meta.sync
        self.assertEqual(self.info("/todo", guest)["tags"], ["a"])        # the store as it is (stale, as before)
        self.assertEqual(self.info("/todo2", guest)["tags"], [])
        self.assertEqual(self.journals(), before)
        self.assertEqual(self.info("/todo2")["tags"], ["a"])            # the owner applies it
        self.assertEqual(self.info("/todo2", guest)["tags"], ["a"])

    def test_a_policy_refusing_meta_write_applies_nothing(self):
        self.tag("/secret/key", "s")
        self.tag("/todo", "t")
        self.info("/todo")
        before = self.journals()
        self.run_("notes.rename({of: x, to: y})", x=note("/secret/key"), y=note("/secret/key2"))
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        no_write = self.rt.create_context("nw", 'r => if r.action == "meta.write" && any(r.resources, x => '
                                                'starts_with(x.ref, "/secret")) then auth.deny else auth.allow')
        self.assertEqual(self.info("/todo2", no_write)["tags"], [])      # the batch moves a secret: refused whole
        self.assertEqual(self.journals(), before)
        self.assertEqual(self.info("/todo2")["tags"], ["t"])
        self.assertEqual(self.info("/secret/key2")["tags"], ["s"])

    def test_a_restarted_provider_loses_moves_but_follows_again(self):
        self.tag("/todo", "a")
        self.tag("/poem", "p")
        self.info("/todo")
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        self.rt.unregister("org.lisse.metastore")
        self.rt.unregister(NOTES_ID)
        self.add(tg.ProcessProvider([sys.executable, NOTES], stderr=subprocess.DEVNULL))
        self.add(self.store_process())
        self.assertEqual(self.info("/todo")["tags"], ["a"])              # complete false: nothing moved
        self.run_("notes.rename({of: x, to: y})", x=note("/poem"), y=note("/poem2"))
        self.assertEqual(self.info("/poem2")["tags"], ["p"])             # following the new run

    def test_a_store_from_before_journals_loads(self):
        self.tag("/todo", "a")
        with open(os.path.join(self.store_dir, "store.json"), encoding="utf-8") as f:
            d = json.load(f)
        with open(os.path.join(self.store_dir, "store.json"), "w", encoding="utf-8") as f:
            json.dump({"version": 1, "entries": d["entries"]}, f)
        self.assertEqual(self.info("/todo")["tags"], ["a"])
        self.assertIn("org.example.notes", self.journals())

    def test_apply_is_readonly_with_its_own_action(self):
        self.assertTrue(self.rt.ops["metastore.apply"].readonly)
        self.assertTrue(self.rt.ops["metastore.state"].readonly)
        self.assertFalse(self.rt.ops["metastore.move"].readonly)

    def test_without_a_journal_exactly_as_before(self):
        self.rt.unregister("org.lisse.metastore")
        self.rt.unregister(NOTES_ID)
        self.add(tg.ProcessProvider([sys.executable, NOTES, "--no-journal"], stderr=subprocess.DEVNULL))
        self.add(self.store_process())
        self.tag("/todo", "a")
        calls = Calls(self.rt)
        self.assertEqual(self.info("/todo")["tags"], ["a"])
        self.assertEqual(calls.take(), ["metastore.get"])
        self.run_("notes.rename({of: x, to: y})", x=note("/todo"), y=note("/todo2"))
        self.assertEqual(self.info("/todo2")["tags"], [])                # left behind: tagging.move is the glue
        self.assertEqual(self.journals(), {})


@unittest.skipUnless(os.path.exists(CU_FS), "cu-fs not built")
class FsTagStore(tg.Base):
    """Files without meta.py are store-backed: cu-fs's journal carries their tags across its own renames."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.dir, "root")
        os.makedirs(os.path.join(self.root, "d"))
        with open(os.path.join(self.root, "d", "a.txt"), "w") as f:
            f.write("a")
        self.add(ProcessProvider([CU_FS, self.root], stderr=subprocess.DEVNULL))

    def f(self, rel):
        return RefValue("File", os.path.join(self.root, rel))

    def test_a_rename_through_cu_fs_keeps_store_tags(self):
        self.run_('tagging.add(r, "s")', r=self.f("d/a.txt"))
        self.run_("fs.rename({of: a, to: b})", a=self.f("d"), b=self.f("e"))
        self.assertEqual(self.run_("tagging.info(r)", r=self.f("e/a.txt"))["tags"], ["s"])
        self.assertEqual(self.run_("tagging.info(r)", r=self.f("d/a.txt"))["tags"], [])
        self.run_("fs.remove({of: a})", a=self.f("e/a.txt"))
        self.assertEqual(self.run_("tagging.tagged(c)", c=self.f("")), [])

    def test_a_rename_outside_the_provider_still_loses_them(self):
        self.run_('tagging.add(r, "s")', r=self.f("d/a.txt"))
        os.rename(os.path.join(self.root, "d"), os.path.join(self.root, "e"))
        self.assertEqual(self.run_("tagging.info(r)", r=self.f("e/a.txt"))["tags"], [])


# --------------------------------------------------------------------------------------------- both consumers

class BothConsumers(idx.Base):
    """The index and the tag store follow the same notes journal with cursors of their own."""

    def test_a_rename_updates_search_and_tags(self):
        e = self.env(real_tagging=True)
        e.process([sys.executable, NOTES])
        e.process([sys.executable, METASTORE, "--dir", os.path.join(self.tmp, "meta")])
        top = note("/")
        e.x('tagging.add(r, "keep")', r=note("/work/plan"))
        self.assertEqual(e.titles("tag:keep", top, max_age=3600), ["work/plan"])
        e.x("notes.rename({of: a, to: b})", a=note("/work"), b=note("/job"))
        # the search follows the journal (lists / again: the moved entries are read with tagging.info, which
        # follows the store's own cursor first)
        self.assertEqual(sorted(e.titles("alpha", top, max_age=3600)), ["job/deep/x", "job/plan", "secret/key"])
        self.assertEqual(e.titles("tag:keep", top, max_age=3600), ["job/plan"])
        self.assertEqual(e.x("tagging.info(r)", r=note("/work/plan"))["tags"], [])


if __name__ == "__main__":
    unittest.main()
