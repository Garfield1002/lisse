"""features/search.lis (a thin experience over coreutils/lib/indexing.lis) + providers/index.py (a wrapper of the
shared store, examples/shared/providers/index.py): the explorer's indexed search, end to end through Explorer.

Precision on a small realistic corpus, staleness after the explorer's own actions, the freshness policy (max age,
Reindex), the policy (a guest never sees what its policy hides, whoever built the index), persistence, latency.
The module itself, over other resource types, is tested in test_indexing_module.py.

    python3 -m unittest discover -s examples/files/tests -p test_search.py
    LISSE_BENCH=2000 python3 -m unittest examples/files/tests/test_search.py -k bench     (numbers, slow)
"""
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(FILES))
sys.path[:0] = [REPO, FILES]
import lisse            # noqa: E402
import server           # noqa: E402

CORPUS = {
    "src/userService.py": "class UserService:\n    def get_user_name(self, user_id):\n        return self.db[user_id]\n",
    "src/http_client.rs": "fn parse_http_header(line: &str) -> Header {\n    todo!()\n}\n",
    "src/parseConfig.js": "export function parseConfig(text) {\n  return JSON.parse(text);\n}\n",
    "src/Makefile": "all:\n\tcargo build\n",
    "notes/café.md": "# Réunion\n\nRéunion au café du coin, mardi.\n",
    "notes/cafe-list.txt": "cafe latte\nespresso\n",
    "notes/meeting-2026.md": "Quarterly planning meeting with Alice.\nPlanning the meeting room.\n",
    "notes/todo.txt": "buy milk\ncall the plumber\n",
    "docs/README.md": "# Project\n\nAn overview. Install with pip.\n",
    "docs/install-guide.md": "Steps to install on Debian:\n\n    apt install thing\n",
    "docs/naïve-notes.md": "A naive approach, and a naïve one.\n",
    "images/logo.png": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)),
    "archive.zip": b"PK\x03\x04\x00\x00" + b"needle" * 10,
    "private/salary.txt": "hunter2 salary budget 2026\n",
    ".hidden/secret.txt": "hiddenword\n",
}

# query -> the paths a careful person expects (precision and recall are measured against these)
EXPECT = {
    "cafe": {"notes/café.md", "notes/cafe-list.txt"},
    "café": {"notes/café.md", "notes/cafe-list.txt"},
    "CAFÉ latte": {"notes/cafe-list.txt"},
    "user": {"src/userService.py"},
    "service": {"src/userService.py"},
    "get_user_name": {"src/userService.py"},
    "pars*": {"src/parseConfig.js", "src/http_client.rs"},
    "config": {"src/parseConfig.js"},
    "header": {"src/http_client.rs"},
    '"planning meeting"': {"notes/meeting-2026.md"},
    '"meeting planning"': set(),
    "name:readme": {"docs/README.md"},
    "name:meeting": {"notes/meeting-2026.md"},
    "content:install": {"docs/README.md", "docs/install-guide.md"},
    "install": {"docs/README.md", "docs/install-guide.md"},
    "naive": {"docs/naïve-notes.md"},
    "ext:md": {"notes/café.md", "notes/meeting-2026.md", "docs/README.md", "docs/install-guide.md",
               "docs/naïve-notes.md"},
    "type:binary": {"images/logo.png", "archive.zip"},
    "type:code parse": {"src/parseConfig.js", "src/http_client.rs"},
    "type:dir": {"src", "notes", "docs", "images", "private"},
    "needle": set(),                                    # binary: not content-indexed
    "hiddenword": set(),                                # hidden folders are not indexed (as Baloo)
    "size:>1M": {"big.log"},
    "modified:<1d ext:txt": {"notes/cafe-list.txt", "notes/todo.txt", "private/salary.txt"},
    "hunter2": {"private/salary.txt"},
}

# a guest that may not look into private/ at all, and one that may see its names but not read its files
NO_PRIVATE = """r => if any(r.resources, x => x.ref == root + "/private" || starts_with(x.ref, root + "/private/"))
                then auth.deny else if r.action == "search" || r.action == "index.cache"
                || ends_with(r.action, ".read") then auth.allow
                else auth.deny"""
NAMES_ONLY = """r => if r.action == "content.read" && any(r.resources, x => starts_with(x.ref, root + "/private/"))
                then auth.deny else if r.action == "search" || r.action == "index.cache"
                || ends_with(r.action, ".read") then auth.allow
                else auth.deny"""


def write(root, files):
    for rel, data in files.items():
        p = os.path.join(root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())


def kids(view):
    return {c["id"]: c for c in view["children"]["value"]}


def paths(rows):
    return {r["title"] for r in rows}


class SearchBase(unittest.TestCase):
    MAX_AGE = "0"

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built (cargo build --manifest-path coreutils/Cargo.toml -p cu-fs)")

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="lisse-search-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)
        old = {k: os.environ.get(k) for k in ("XDG_CACHE_HOME", "LISSE_INDEX_MAX_AGE")}
        os.environ["XDG_CACHE_HOME"] = os.path.join(self.tmp, "cache")
        os.environ["LISSE_INDEX_MAX_AGE"] = self.MAX_AGE    # "0": every search walks (the store reads it at start)

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.addCleanup(restore)
        self.explorers = []

    def tearDown(self):
        for e in self.explorers:
            e.close()

    def explorer(self, who="owner", policy=None):
        e = server.Explorer(self.root, who, features=["search"], providers=["index"])
        if policy is not None:
            e.policy = e.rt.run(policy, {"root": e.root})
        self.explorers.append(e)
        return e

    def search(self, e, query, at=("search", "search")):
        """The results, as the Last search collection holds them (the action itself returns a short table)."""
        e.perform(list(at), {"query": query})
        last = e.rt.run("features.search.last(root)", {"root": e.root})
        return e.rt.execute(last, e.rt.create_context("t", e.policy))


class Search(SearchBase):
    def setUp(self):
        super().setUp()
        write(self.root, CORPUS)
        with open(os.path.join(self.root, "big.log"), "wb") as f:     # over 10 MB: by name only
            f.write(b"needle in a big log\n" * 600_000)

    def test_precision_on_the_corpus(self):
        e = self.explorer()
        misses = {}
        for q, want in EXPECT.items():
            got = paths(self.search(e, q))
            if got != want:
                misses[q] = (sorted(got), sorted(want))
        self.assertEqual(misses, {})

    def test_results_are_ranked_and_say_where_they_matched(self):
        e = self.explorer()
        rows = self.search(e, "user")
        r = rows[0]
        self.assertEqual((r["title"], r["path"]), ("src/userService.py", ["src", "userService.py"]))
        self.assertTrue(r["name_match"] and r["content_match"])
        self.assertEqual((r["line"], r["snippet"]), (1, "class UserService:"))
        rows = self.search(e, "planning")
        self.assertEqual(rows[0]["line"], 1)
        self.assertEqual(self.search(e, "config")[0]["ref"].ref, self.root + "/src/parseConfig.js")
        # the action itself returns a short table: where, and the snippet
        self.assertEqual(e.perform(["search", "search"], {"query": "latte"})["result"],
                         [{"path": "notes/cafe-list.txt", "where": "line 1", "snippet": "cafe latte"}])

    def test_search_here_is_confined_to_the_folder(self):
        e = self.explorer()
        got = paths(self.search(e, "install", ("entries", "docs", "search-here")))
        self.assertEqual(got, {"docs/README.md", "docs/install-guide.md"})
        self.assertEqual(paths(self.search(e, "cafe", ("entries", "docs", "search-here"))), set())

    def test_last_search_is_a_collection_of_the_explorers_own_file_nodes(self):
        e = self.explorer()
        self.search(e, "cafe latte")
        last = kids(e.view(["search"])["view"])["last"]
        items = last["items"]["value"]["value"]
        self.assertEqual([i["key"] for i in items], ["notes/cafe-list.txt"])
        node = kids(e.view(["search", "last", "notes/cafe-list.txt"])["view"])
        self.assertEqual(node["match"]["value"]["value"], {"rank": 1, "where": "name, line 1", "snippet": "cafe latte"})
        self.assertEqual(node["content"]["value"]["value"], "cafe latte\nespresso\n")
        # an action of a result node is the explorer's own: edit through it, and the result follows
        e.perform(["search", "last", "notes/cafe-list.txt", "edit"], {"text": "flat white\n"})
        self.assertEqual(e.view(["search", "last"])["view"]["items"]["value"]["value"], [])

    def test_staleness_after_the_explorers_actions(self):
        e = self.explorer()
        self.assertEqual(paths(self.search(e, "plumber")), {"notes/todo.txt"})
        # edit: the new words are found, the old ones aren't
        e.perform(["entries", "notes", "entries", "todo.txt", "edit"], {"text": "call the electrician\n"})
        self.assertEqual(paths(self.search(e, "plumber")), set())
        self.assertEqual(paths(self.search(e, "electrician")), {"notes/todo.txt"})
        # rename (needs approval)
        at = ["entries", "notes", "entries", "todo.txt", "rename"]
        asked = e.perform(at, {"name": "chores.txt"})
        e.perform(at, {"name": "chores.txt"}, asked["approval"])
        self.assertEqual(paths(self.search(e, "electrician")), {"notes/chores.txt"})
        self.assertEqual(paths(self.search(e, "name:todo")), set())
        # delete
        at = ["entries", "notes", "entries", "chores.txt", "delete"]
        asked = e.perform(at, {})
        e.perform(at, {}, asked["approval"])
        self.assertEqual(paths(self.search(e, "electrician")), set())
        status = kids(e.view(["search"])["view"])["index"]["value"]["value"]
        self.assertEqual(status["updated_now"], 0)      # the searches had brought it up to date

    def test_status_counts_and_staleness(self):
        e = self.explorer()
        self.assertEqual(e.perform(["search", "reindex"], {})["result"], 20)     # 15 files, 5 folders
        s = kids(e.view(["search"])["view"])["index"]["value"]["value"]
        self.assertEqual((s["updated_now"], s["binary"], s["large"], s["text"]), (0, 2, 1, 12))
        with open(os.path.join(self.root, "notes", "new.md"), "w") as f:
            f.write("fresh\n")
        s = kids(e.view(["search"])["view"])["index"]["value"]["value"]
        self.assertEqual(s["updated_now"], 1)          # reading the status brought it up to date
        self.assertEqual(paths(self.search(e, "fresh")), {"notes/new.md"})

    def test_an_in_place_write_by_another_program_needs_a_reindex(self):
        """The quick check trusts folder times: cu-fs writes by renaming (the folder's time changes), an in-place
        write of the same size by another program doesn't change it. Searching misses it; Reindex finds it."""
        e = self.explorer()
        self.search(e, "latte")
        path = os.path.join(self.root, "notes", "cafe-list.txt")
        st = os.stat(os.path.join(self.root, "notes"))
        with open(path, "w") as f:
            f.write("mocha lait\nespresso\n")
        os.utime(os.path.join(self.root, "notes"), ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(paths(self.search(e, "mocha")), set())
        self.assertEqual(e.perform(["search", "reindex"], {})["result"], 1)
        self.assertEqual(paths(self.search(e, "mocha")), {"notes/cafe-list.txt"})

    def test_the_index_persists_outside_the_root(self):
        e = self.explorer()
        e.perform(["search", "reindex"], {})
        e.close()
        self.explorers.remove(e)
        self.assertTrue(os.path.isdir(os.path.join(self.tmp, "cache", "lisse-index")))
        self.assertFalse(any(n.endswith(".json") for _, _, ns in os.walk(self.root) for n in ns))
        e = self.explorer()
        self.assertEqual(e.perform(["search", "reindex"], {})["result"], 0)     # nothing read again

    def test_a_guest_never_sees_what_its_policy_hides(self):
        # the owner builds the index first: it holds private/salary.txt's words
        owner = self.explorer()
        self.assertEqual(paths(self.search(owner, "hunter2")), {"private/salary.txt"})
        guest = self.explorer("guest", NO_PRIVATE)
        for q in ("hunter2", "salary", "name:salary", "budget", "ext:txt", "type:dir", "size:<1k"):
            # the folder itself is listed in the root (the explorer shows it too); nothing in it is
            self.assertFalse(any(p.startswith("private/") for p in paths(self.search(guest, q))), q)
        # stricter than the explorer: the guest sees "private" when it lists the root, but may not stat it, and a
        # search shows only what its caller can stat
        self.assertNotIn("private", paths(self.search(guest, "type:dir")))
        # names visible, contents not: the name matches, the content doesn't, and no snippet is shown
        names = self.explorer("guest", NAMES_ONLY)
        self.assertEqual(paths(self.search(names, "hunter2")), set())
        rows = self.search(names, "salary")
        self.assertEqual([(r["title"], r["name_match"], r["content_match"], r["snippet"]) for r in rows],
                         [("private/salary.txt", True, False, "")])
        # the owner's index wasn't degraded by the guests' searches
        self.assertEqual(paths(self.search(owner, "hunter2")), {"private/salary.txt"})

    def test_a_guest_reindexes_only_what_it_may_read(self):
        guest = self.explorer("guest", NO_PRIVATE)
        self.assertEqual(paths(self.search(guest, "latte")), {"notes/cafe-list.txt"})
        guest.perform(["search", "reindex"], {})
        owner = self.explorer()
        # the guest's index never held private/: the owner's first search reads it, as the owner
        self.assertEqual(paths(self.search(owner, "hunter2")), {"private/salary.txt"})

    def test_reads_are_readonly_and_the_cache_writes_say_so(self):
        e = self.explorer()
        for op in ("known", "lookup", "recall", "status", "put", "put_many", "listed", "drop", "flush", "due",
                   "checked", "touch", "tags_sync", "containers", "children"):
            self.assertTrue(e.rt.ops["index." + op].readonly, op)
        self.assertFalse(e.rt.ops["index.remember"].readonly)

    def test_round_one_misses_now_found(self):
        e = self.explorer()
        self.assertEqual(paths(self.search(e, 'name:"install guide"')), {"docs/install-guide.md"})
        self.assertEqual(paths(self.search(e, 'name:"guide install"')), set())
        self.assertEqual(paths(self.search(e, "réunion")), {"notes/café.md"})
        self.assertEqual(paths(self.search(e, "REUNION mardi")), {"notes/café.md"})

    def test_search_here_keeps_paths_from_the_root_and_its_last_search(self):
        e = self.explorer()
        got = e.perform(["entries", "docs", "search-here"], {"query": "install"})["result"]
        self.assertEqual(sorted(r["path"] for r in got), ["docs/README.md", "docs/install-guide.md"])
        last = kids(e.view(["search"])["view"])["last"]["items"]["value"]["value"]
        self.assertEqual(sorted(i["key"] for i in last), ["docs/README.md", "docs/install-guide.md"])
        node = kids(e.view(["search", "last", "docs/install-guide.md"])["view"])
        self.assertEqual(node["content"]["value"]["value"], CORPUS["docs/install-guide.md"])

    def test_bad_empty_and_garbage_queries(self):
        e = self.explorer()
        with self.assertRaises(lisse.Fault) as c:
            e.perform(["search", "search"], {"query": "size:>lots"})
        self.assertEqual(c.exception.code, "arg")
        self.assertIn("size:>1M", c.exception.message)
        for q in ("   ", '""', ":::", "*"):
            self.assertEqual(e.perform(["search", "search"], {"query": q})["result"], [], q)
        self.assertEqual(paths(self.search(e, "zzzqqq")), set())

    def test_a_corrupt_store_is_rebuilt_by_the_next_search(self):
        e = self.explorer()
        self.search(e, "latte")
        store = kids(e.view(["search"])["view"])["index"]["value"]["value"]["store"]
        e.close()
        self.explorers.remove(e)
        with open(store, "w") as f:
            f.write("{ this is not json")
        e = self.explorer()
        self.assertEqual(paths(self.search(e, "latte")), {"notes/cafe-list.txt"})
        status = kids(e.view(["search"])["view"])["index"]["value"]["value"]
        self.assertIn("rebuilt", status["recovered"])
        self.assertEqual(status["text"], 12)

    def test_two_roots_have_two_stores(self):
        other = os.path.join(self.tmp, "other")
        write(other, {"x.txt": "zebra\n"})
        e = self.explorer()
        self.assertEqual(paths(self.search(e, "latte")), {"notes/cafe-list.txt"})
        f = server.Explorer(other, "owner", features=["search"], providers=["index"])
        self.explorers.append(f)
        self.assertEqual(paths(self.search(f, "zebra")), {"x.txt"})
        self.assertEqual(paths(self.search(f, "latte")), set())
        self.assertEqual(paths(self.search(e, "zebra")), set())


class Cached(SearchBase):
    """The default freshness policy: a search walks the tree at most every max_age seconds (10 by default; 3600
    here), so a change made behind the explorer's back is seen after Reindex (or touch, or max_age)."""
    MAX_AGE = "3600"

    def setUp(self):
        super().setUp()
        write(self.root, CORPUS)

    def test_a_cached_search_doesnt_walk_and_reindex_does(self):
        e = self.explorer()
        self.assertEqual(paths(self.search(e, "latte")), {"notes/cafe-list.txt"})
        write(self.root, {"notes/new.md": "freshly made\n"})
        self.assertEqual(paths(self.search(e, "freshly")), set())
        self.assertEqual(kids(e.view(["search"])["view"])["index"]["value"]["value"]["updated_now"], 0)
        self.assertEqual(e.perform(["search", "reindex"], {})["result"], 1)
        self.assertEqual(paths(self.search(e, "freshly")), {"notes/new.md"})

    def test_a_deleted_file_found_by_a_cached_search_is_still_safe(self):
        """Within max_age a deleted file may still be listed; its node reads it again (the content is a fault,
        never stale text), and the next walk drops it."""
        e = self.explorer()
        self.assertEqual(paths(self.search(e, "plumber")), {"notes/todo.txt"})
        os.remove(os.path.join(self.root, "notes", "todo.txt"))
        self.assertEqual(paths(self.search(e, "plumber")), {"notes/todo.txt"})
        node = kids(e.view(["search", "last", "notes/todo.txt"])["view"])
        self.assertEqual(node["content"]["value"]["$tag"], "err")
        e.perform(["search", "reindex"], {})
        self.assertEqual(paths(self.search(e, "plumber")), set())

    def test_the_query_latency_is_low_once_indexed(self):
        e = self.explorer()
        self.search(e, "latte")
        t = time.perf_counter()
        for _ in range(5):
            e.perform(["search", "search"], {"query": "cafe"})
        ms = (time.perf_counter() - t) * 200
        self.assertLess(ms, 100, f"{ms:.0f} ms per search")       # about 10 ms here; generous for slow machines


def corpus(root, n, seed=7):
    """n files of ~2 KB in ~n/20 folders: code, notes, a few binaries."""
    rnd = random.Random(seed)
    vocab = ["alpha", "beta", "gamma", "delta", "café", "naïve", "réunion", "buffer", "parser", "client", "server",
             "index", "query", "token", "planning", "meeting", "budget", "invoice", "kernel", "module"] + \
            [f"w{i}" for i in range(2000)]
    for i in range(n):
        d = os.path.join(root, f"d{i // 20 % 10}", f"sub{i // 20}")
        os.makedirs(d, exist_ok=True)
        kind = i % 10
        name = ["note{}.md", "userService{}.py", "http_client_{}.rs", "data{}.bin", "todo{}.txt"][kind % 5].format(i)
        if kind == 3:
            data = bytes(rnd.getrandbits(8) for _ in range(2048))
        else:
            data = "\n".join(" ".join(rnd.choice(vocab) for _ in range(12)) for _ in range(25)).encode()
        with open(os.path.join(d, name), "wb") as f:
            f.write(data)


@unittest.skipUnless(os.environ.get("LISSE_BENCH"), "set LISSE_BENCH=<files> for the numbers")
class Bench(SearchBase):
    MAX_AGE = "3600"                    # the queries below are cached (the walk's cost is printed separately)

    def test_bench(self):
        n = int(os.environ["LISSE_BENCH"])
        corpus(self.root, n)
        e = self.explorer()
        t = time.perf_counter()
        r = e.perform(["search", "reindex"], {})["result"]
        full = time.perf_counter() - t
        t = time.perf_counter()
        r2 = e.perform(["search", "reindex"], {})["result"]
        again = time.perf_counter() - t
        lat = {}
        for q in ("café planning", "pars*", '"budget invoice"', "w17 w42", "ext:md modified:<1d", "nothingatall"):
            ts = []
            for _ in range(5):
                t = time.perf_counter()
                rows = e.perform(["search", "search"], {"query": q})["result"]
                ts.append(1000 * (time.perf_counter() - t))
            lat[q] = (round(sorted(ts)[2], 1), len(rows))
        t = time.perf_counter()
        e.rt.execute(e.rt.run("indexing.refresh(r)", {"r": lisse.RefValue("File", e.root)}),
                     e.rt.create_context("b", e.policy))
        walk = time.perf_counter() - t
        print(f"\nfreshness walk (nothing changed): {1000 * walk:.0f} ms")
        print(f"\n{n} files: full index {full:.2f}s ({n / full:.0f} files/s, {r} entries), no-op full reindex "
              f"{again:.2f}s ({r2}); queries (ms, results): {lat}")
        t = time.perf_counter()
        rows = e.rt.execute(e.rt.run('fs.search({query: "planning"})'), e.rt.create_context("b", e.policy))
        print(f"fs.search (unindexed walk + grep): {1000 * (time.perf_counter() - t):.0f} ms, {len(rows)} results")


if __name__ == "__main__":
    unittest.main()
