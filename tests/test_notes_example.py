"""The docs' running example (examples/notes): the notes app, the third-party tagging interfaces, the git plugin,
the functional API over HTTP and the story run.py tells. Providers' actual invocations are instrumented."""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import ThreadingHTTPServer

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "notes")
sys.path.insert(0, HERE)

import lisse                        # noqa: E402
import client                       # noqa: E402
import git                          # noqa: E402
import run                          # noqa: E402
import server                       # noqa: E402

NOTES = [("Note", "offsite"), ("Note", "q3-budget")]


def ids(refs):          # RefValue has no Python equality: compare (type, id)
    return [(r.type, r.ref) for r in refs]


needs_git = unittest.skipIf(shutil.which("git") is None, "git is not installed")


class Notes(unittest.TestCase):
    def setUp(self):
        self.audit = []
        self.rt = server.runtime(audit=self.audit)
        self.alice = self.rt.create_context("alice", "policies.client")

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.alice)

    def test_the_clients_program_tags_the_budget_notes(self):
        self.assertEqual(ids(self.go(client.PROGRAM)), NOTES)
        self.assertEqual(self.go('notes.tags({of: ref("Note", "offsite")})'), ["finance"])

    def test_delete_is_refused_before_the_app_runs(self):
        with self.assertRaises(lisse.Fault) as cm:
            self.go('notes.delete({of: ref("Note", "pizza")})')
        self.assertEqual(cm.exception.code, "denied")
        self.assertEqual(self.audit, [])
        self.assertEqual(self.go('notes.read({of: ref("Note", "pizza")})')["title"], "Pizza dough")

    def test_search_and_find_see_only_readable_notes(self):
        ctx = self.rt.create_context("bob", 'r => if all(r.resources, x => x.ref != "q3-budget") then auth.allow '
                                            'else auth.deny')
        self.assertEqual([h["title"] for h in self.go('notes.search({query: "budget"})', ctx)], ["Team offsite"])
        self.assertEqual(self.go('tags.search_tags("planning")', ctx), [])
        self.assertEqual(ids(self.go('tags.search_tags("planning")')), [("Note", "q3-budget")])

    def test_generic_add_tag_reaches_the_notes_app(self):
        self.go('tags.add_tag(ref("Note", "pizza"), "dinner")')
        self.assertEqual(self.audit, ["notes.tag pizza dinner"])
        with self.assertRaises(lisse.Fault) as cm:
            self.go('tags.add_tag(ref("Commit", "HEAD"), "x")')        # no git plugin: no such type
        self.assertEqual(cm.exception.code, "no_implementation")


@needs_git
class Git(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="lisse-notes-")
        self.addCleanup(shutil.rmtree, self.repo)
        run.make_repo(self.repo)
        self.audit, self.calls = [], []
        self.rt = server.runtime(audit=self.audit)
        self.rt.register(git.provider(self.repo, self.calls))
        self.admin = self.rt.create_context("admin", "r => auth.allow")

    def go(self, src, ctx=None):
        return self.rt.execute(self.rt.run(src), context=ctx or self.admin)

    def test_commits_are_canonical_shas(self):
        log = self.go('git.log({n: 5})')
        self.assertEqual([c["title"] for c in log], ["Fix typo", "Q3 budget figures"])
        head = log[0]["ref"]
        self.assertEqual(len(head.ref), 40)
        seen = []
        ctx = self.rt.create_context("admin", lambda r: seen.append(r["resources"]) or "allow")
        self.assertEqual(self.go('git.show({of: ref("Commit", "HEAD")})', ctx)["message"], "Fix typo")
        self.assertEqual([ids(rs) for rs in seen], [ids([head])])   # the policy saw the sha
        with self.assertRaises(lisse.Fault) as cm:
            self.go('git.show({of: ref("Commit", "--output=/tmp/x")})')
        self.assertEqual(cm.exception.code, "denied")

    def test_taggable_with_git_tags(self):
        first = self.go('git.log({n: 5})')[1]["ref"]
        self.assertEqual(ids(self.go('tags.search_tags("finance")')[:1]), ids([first]))
        self.assertEqual(self.go('tags.search_tags("fin*")'), [])          # a name, never a pattern
        self.go('tags.add_tag(ref("Commit", "HEAD"), "reviewed")')
        self.assertEqual(self.go('do Extension { t <- interfaces.resolve("tags:Taggable", ref("Commit", "HEAD"));'
                                 ' <- t.tags() }'), ["reviewed"])
        for bad in ("-f", "a b", "x..y"):
            with self.assertRaises(lisse.Fault) as cm:
                self.go(f'git.add({{of: ref("Commit", "HEAD"), tag: "{bad}"}})')
            self.assertEqual(cm.exception.code, "invalid")

    def test_a_policy_refusing_git_means_git_never_runs(self):
        notes_only = self.rt.create_context("alice", "policies.notes_only")
        self.go(client.PROGRAM, notes_only)
        self.assertEqual(ids(self.go('tags.search_tags("finance")', notes_only)), NOTES)
        self.assertEqual(self.calls, [])

    def test_a_refused_client_learns_nothing_from_references(self):
        """git's revision syntax (HEAD^{/regex} searches commit messages) never reaches git, and a reference git
        would find fails like one it wouldn't: no oracle for a client the policy refuses."""
        notes_only = self.rt.create_context("alice", "policies.notes_only")
        faults = []
        for rev in ("HEAD^{/Q3 budget}", "HEAD^{/nothing like it}", "@{-1}", "finance", "no-such-tag"):
            with self.assertRaises(lisse.Fault) as cm:
                self.go(f'git.show({{of: ref("Commit", "{rev}")}})', notes_only)
            faults.append((cm.exception.code, cm.exception.message))
        self.assertEqual(set(faults), {("denied", "git.show is denied by the policy, or needs approved elevation (sudo)")})
        self.assertFalse([c for c in self.calls if any("^{/" in a or "@{" in a for a in c)], self.calls)
        self.assertEqual(self.go('git.show({of: ref("Commit", "finance")})')["message"], "Q3 budget figures")

    def test_the_client_policy_refuses_tagging_a_commit(self):
        alice = self.rt.create_context("alice", "policies.client")
        with self.assertRaises(lisse.Fault) as cm:
            self.go('tags.add_tag(ref("Commit", "HEAD"), "x")', alice)
        self.assertEqual(cm.exception.code, "denied")
        self.assertNotIn("tag", [c[0] for c in self.calls])

    def test_the_story(self):
        lines = []
        run.story(lines.append)
        out = "\n".join(lines)
        self.assertIn("fault denied: notes.delete is denied by the policy", out)
        self.assertIn('ref("Commit", ', out)
        self.assertTrue(lines[-1].strip().endswith("git ran: []"), out)          # notes only


class Http(unittest.TestCase):
    def setUp(self):
        self.audit, self.said = [], []
        rt = server.runtime(audit=self.audit)
        contexts = {"Bearer alice-secret": rt.create_context("alice", "policies.client")}
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.app(rt, contexts, log=self.said.append))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}/"

    def test_one_request_runs_the_whole_computation(self):
        self.assertEqual(ids(client.call(self.url, "alice-secret", client.PROGRAM)), NOTES)
        self.assertEqual(len(self.audit), 4)                # search, two tags, find: all in one request
        self.assertIn("notes.search", self.said[0])

    def test_the_server_decides(self):
        with self.assertRaises(lisse.Fault) as cm:
            client.call(self.url, "alice-secret", 'notes.delete({of: ref("Note", "pizza")})')
        self.assertEqual(cm.exception.code, "denied")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            client.call(self.url, "mallory", 'notes.read({of: ref("Note", "pizza")})')
        self.assertEqual(cm.exception.code, 401)
        self.assertEqual(self.audit, [])

    def test_a_bad_length_is_refused_at_once(self):
        import http.client
        port = int(self.url.rsplit(":", 1)[1].strip("/"))
        for length in ("-1", "x", "99999999", "\xb2"):          # -1 used to read until the client closed: a stuck server
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            c.putrequest("POST", "/")
            c.putheader("Authorization", "Bearer alice-secret")
            c.putheader("Content-Length", length)
            c.endheaders()
            self.assertEqual(c.getresponse().status, 413, length)
            c.close()

    def test_a_slow_client_blocks_only_itself(self):
        import socket
        port = int(self.url.rsplit(":", 1)[1].strip("/"))
        slow = socket.create_connection(("127.0.0.1", port))
        slow.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer alice-secret\r\nContent-Length: 100\r\n\r\n{")
        self.addCleanup(slow.close)
        t = time.time()
        self.assertEqual(ids(client.call(self.url, "alice-secret", 'notes.search({query: "pizza"}) |> '
                                         'extension.map(hs => map(hs, _.ref))')), [("Note", "pizza")])
        self.assertLess(time.time() - t, 3)


if __name__ == "__main__":
    unittest.main()
