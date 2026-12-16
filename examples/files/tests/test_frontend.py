"""The web frontend's server side: POST /api/page (server.Explorer.page: ux.page, one window of a collection, with the
depth-0 views of the children a table's columns name) and the hints demo (findings/hints_demo.lis, served by
findings/serve_demo.py).

Needs cu-fs (built by coreutils/tests/test_files_example.py's setUpClass, or `cargo build -p cu-fs`).
"""
import os
import shutil
import sys
import tempfile
import threading
import unittest
import json
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = os.path.dirname(HERE)
sys.path[:0] = [os.path.dirname(os.path.dirname(FILES)), FILES, os.path.join(FILES, "findings")]
import lisse            # noqa: E402
import server           # noqa: E402
import serve_demo       # noqa: E402


class Page(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built")

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="frontend-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        os.makedirs(os.path.join(self.tmp, "docs"))
        with open(os.path.join(self.tmp, "notes.md"), "w") as f:
            f.write("# hi\n")
        for i in range(5):
            with open(os.path.join(self.tmp, f"f{i}.txt"), "w") as f:
                f.write("x" * (i + 1))
        self.ex = serve_demo.Demo(self.tmp, "owner", features=[], providers=[])
        self.addCleanup(self.ex.close)

    def test_page_reads_only_the_named_children(self):
        got = self.ex.page(["entries"], {"columns": ["details", "type", "delete"]})
        self.assertEqual(got["total"], 7)
        rows = {i["key"]: i for i in got["items"]}
        self.assertEqual(set(rows), {"docs", "notes.md"} | {f"f{i}.txt" for i in range(5)})
        cells = rows["notes.md"]["cells"]
        self.assertEqual(set(cells), {"details", "type", "delete"})    # not the content: it isn't read
        self.assertEqual(cells["details"]["value"]["value"]["size"], 5)
        self.assertEqual(cells["type"]["value"]["value"], "Markdown")
        self.assertEqual(cells["details"]["path"], ["entries", "notes.md", "details"])
        self.assertEqual(cells["delete"]["availability"]["$tag"], "ask")       # an action's cell: its availability
        self.assertEqual(rows["notes.md"]["view"]["children"]["$tag"], "none")  # depth 0
        outline = {o["id"]: o["kind"] for o in rows["docs"]["outline"]}
        self.assertEqual(outline["entries"], "collection")         # a folder: its main collection
        self.assertEqual(outline["new-folder"], "action")

    def test_windows_filter_and_sort(self):
        first = self.ex.page(["entries"], {"limit": 3, "sort": {}})
        self.assertEqual((first["total"], first["offset"]), (7, 0))
        self.assertEqual([i["key"] for i in first["items"]], ["docs", "f0.txt", "f1.txt"])
        nxt = self.ex.page(["entries"], {"offset": 3, "limit": 3, "sort": {}})
        self.assertEqual([i["key"] for i in nxt["items"]], ["f2.txt", "f3.txt", "f4.txt"])
        f = self.ex.page(["entries"], {"filter": "F", "sort": {"descending": True}})
        self.assertEqual((f["total"], [i["key"] for i in f["items"]]), (5, [f"f{i}.txt" for i in (4, 3, 2, 1, 0)]))
        by = self.ex.page(["entries"], {"filter": "f", "sort": {"by": "details.size", "descending": True},
                                        "columns": ["details"], "limit": 2})
        self.assertEqual([i["key"] for i in by["items"]], ["f4.txt", "f3.txt"])

    def test_page_of_a_non_collection(self):
        with self.assertRaises(lisse.Fault):
            self.ex.page(["new-folder"], {})
        with self.assertRaises(lisse.Fault):
            self.ex.page(["type"], {})                              # an information: not a collection
        with self.assertRaises(lisse.Fault) as e:
            self.ex.page(["entries"], {"bogus": 1})                 # ux.page's own check
        self.assertEqual(e.exception.code, "contract")

    def test_window_check(self):
        self.assertEqual(server.window({"limit": 10000})["limit"], server.MAX_LIMIT)
        self.assertEqual(server.window({})["limit"], 100)
        for bad in ([], {"offset": -1}, {"limit": "x"}, {"limit": True}, {"depth": 3}, {"filter": 1},
                    {"columns": "details"}, {"sort": {"by": 1}}, {"sort": []}):
            with self.assertRaises(ValueError, msg=bad):
                server.window(bad)

    def test_http(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
        port = httpd.server_address[1]
        httpd.RequestHandlerClass = server.handler(self.ex, port)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def post(endpoint, body, headers={"X-Lisse": "1"}):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{endpoint}", json.dumps(body).encode(),
                                         dict(headers, **{"Content-Type": "application/json"}))
            try:
                with urllib.request.urlopen(req) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)
        status, got = post("/api/page", {"path": ["entries"], "window": {"limit": 2, "columns": ["type"],
                                                                        "filter": "notes"}})
        self.assertEqual(status, 200)
        self.assertEqual((got["total"], got["items"][0]["key"]), (1, "notes.md"))
        self.assertEqual(got["items"][0]["cells"]["type"]["value"]["value"], "Markdown")
        self.assertEqual(post("/api/page", {"path": ["entries"], "window": {"limit": -1}})[0], 400)
        self.assertIn("fault", post("/api/page", {"path": ["new-folder"]})[1])             # an action
        self.assertEqual(post("/api/page", {"path": ["entries"]}, headers={})[0], 403)    # no X-Lisse
        self.assertEqual(post("/api/cells", {"path": ["entries"], "ids": []})[0], 404)    # gone

    def test_demo_hints(self):
        v = self.ex.view([], 1)["view"]
        kids = {c["id"]: c for c in v["children"]["value"]}
        self.assertEqual(kids["entries"]["hints"]["layout"], "table")
        self.assertEqual(kids["places"]["hints"]["role"], "sidebar")
        self.assertEqual(kids["storage"]["hints"]["role"], "panel")
        recent = self.ex.view(["recent", "files"], 1)["view"]
        self.assertEqual([i["key"] for i in recent["items"]["value"]["value"]][0], os.path.join(self.tmp, "notes.md"))



class Windows(unittest.TestCase):
    """ux.page through Explorer.page (what /api/page calls) on the real explorer: windows, filter, sort, totals."""

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built")
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="frontend-win-"))
        for i in range(30):
            with open(os.path.join(cls.tmp, f"n{i:02}.txt"), "w") as f:
                f.write("x" * (30 - i))
        os.makedirs(os.path.join(cls.tmp, "Zdir", "inner"))
        with open(os.path.join(cls.tmp, ".hidden"), "w") as f:
            f.write("h")
        cls.ex = server.Explorer(cls.tmp, "owner", features=[], providers=[])
        cls.guest = server.Explorer(cls.tmp, "guest", features=[], providers=[])

    @classmethod
    def tearDownClass(cls):
        cls.ex.close()
        cls.guest.close()
        shutil.rmtree(cls.tmp, True)

    def keys(self, window, path=("entries",)):
        got = self.ex.page(list(path), server.window(window))
        return got["total"], [i["key"] for i in got["items"]]

    def test_total_is_every_item_whatever_the_window(self):
        self.assertEqual(self.keys({"limit": 0}), (32, []))
        self.assertEqual(self.keys({"offset": 31, "limit": 5}), (32, ["n29.txt"]))
        self.assertEqual(self.keys({"offset": 32}), (32, []))
        self.assertEqual(self.keys({"offset": 10 ** 12}), (32, []))
        self.assertEqual(self.ex.page(["entries"], server.window({"offset": 3}))["offset"], 3)

    def test_windows_tile_the_collection(self):
        seen = []
        for off in range(0, 32, 7):
            seen += self.keys({"offset": off, "limit": 7})[1]
        self.assertEqual(seen, self.keys({"limit": 100})[1])
        self.assertEqual(seen[:2], ["Zdir", ".hidden"])                    # the experience's order: folders first

    def test_filter_and_sort(self):
        total, keys = self.keys({"filter": "N2"})
        self.assertEqual((total, keys), (10, [f"n2{i}.txt" for i in range(10)]))
        self.assertEqual(self.keys({"filter": "nothing here"}), (0, []))
        self.assertEqual(self.keys({"filter": "", "limit": 1})[0], 32)
        self.assertEqual(self.keys({"filter": "n0", "sort": {"descending": True}, "limit": 3})[1],
                         ["n09.txt", "n08.txt", "n07.txt"])
        # by a column: read for every item, then windowed
        by_size = self.keys({"filter": ".txt", "sort": {"by": "details.size"}, "columns": ["details"], "limit": 3})
        self.assertEqual(by_size, (30, ["n29.txt", "n28.txt", "n27.txt"]))
        desc = self.keys({"filter": ".txt", "sort": {"by": "details.size", "descending": True}, "columns": ["details"],
                          "offset": 28})
        self.assertEqual(desc[1], ["n28.txt", "n29.txt"])

    def test_depth_and_columns(self):
        got = self.ex.page(["entries"], server.window({"filter": "Zdir", "depth": 2, "columns": ["details", "nope"]}))
        item = got["items"][0]
        self.assertEqual(set(item["cells"]), {"details"})                    # an unknown column: no cell
        entries = {c["id"]: c for c in item["view"]["children"]["value"]}["entries"]
        self.assertEqual([i["key"] for i in entries["items"]["value"]["value"]], ["inner"])
        flat = self.ex.page(["entries"], server.window({"filter": "Zdir"}))["items"][0]
        self.assertEqual(flat["view"]["children"], {"$tag": "none"})

    def test_a_nested_collection_and_bad_paths(self):
        self.assertEqual(self.keys({}, ("entries", "Zdir", "entries")), (1, ["inner"]))
        for path in (["entries", "nope"], ["entries", "n00.txt"], ["nope"], ["entries", "Zdir", "new-folder"]):
            with self.assertRaises(lisse.Fault, msg=path):
                self.ex.page(path, server.window({}))

    def test_guest_cells_show_refusals(self):
        got = self.guest.page(["entries"], server.window({"filter": "n00", "columns": ["delete", "details"]}))
        cells = got["items"][0]["cells"]
        self.assertEqual(cells["delete"]["availability"]["$tag"], "denied")
        self.assertEqual(cells["details"]["value"]["value"]["size"], 30)

    def test_window_check_is_strict(self):
        for bad in ({"offset": 1.0}, {"limit": None}, {"depth": True}, {"depth": -1}, {"filter": None},
                    {"columns": [1]}, {"columns": None}, {"sort": {"descending": "yes"}}, {"sort": None}, "x", None):
            with self.assertRaises(ValueError, msg=bad):
                server.window(bad)
        self.assertEqual(server.window({"limit": 0})["limit"], 0)
        self.assertEqual(server.window({"limit": server.MAX_LIMIT + 1})["limit"], server.MAX_LIMIT)
        with self.assertRaises(lisse.Fault) as c:
            self.ex.page(["entries"], server.window({"unknown": 1}))
        self.assertEqual(c.exception.code, "contract")


class Http(unittest.TestCase):
    """server.handler: who may call, what a request may be, and the endpoints over a real explorer."""

    @classmethod
    def setUpClass(cls):
        if not os.path.exists(server.CU_FS):
            raise unittest.SkipTest("cu-fs not built")
        cls.tmp = os.path.realpath(tempfile.mkdtemp(prefix="frontend-http-"))
        os.makedirs(os.path.join(cls.tmp, "docs"))
        for i in range(3):
            with open(os.path.join(cls.tmp, "docs", f"{i}.txt"), "w") as f:
                f.write(str(i))
        cls.ex = server.Explorer(cls.tmp, "owner", features=[], providers=[])
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
        cls.port = cls.httpd.server_address[1]
        cls.httpd.RequestHandlerClass = server.handler(cls.ex, cls.port)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.ex.close()
        shutil.rmtree(cls.tmp, True)

    def raw(self, data, timeout=10):
        import socket
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as s:
            s.sendall(data)
            out = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                out += chunk
        head, _, body = out.partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        return status, head.decode("latin-1"), body

    def request(self, method, path, body=b"", headers=None, host=None, length=True):
        h = {"Host": host or f"127.0.0.1:{self.port}", "X-Lisse": "1"}
        h.update(headers or {})
        if length is True:
            h["Content-Length"] = str(len(body))
        elif length is not None:
            h["Content-Length"] = length
        lines = [f"{method} {path} HTTP/1.0"] + [f"{k}: {v}" for k, v in h.items() if v is not None]
        status, head, out = self.raw("\r\n".join(lines).encode("utf-8") + b"\r\n\r\n" + body)
        try:
            return status, json.loads(out), head
        except ValueError:
            return status, out, head

    def post(self, path, obj, **kw):
        return self.request("POST", path, json.dumps(obj).encode(), **kw)[:2]

    def test_only_this_page_may_call(self):
        ok = {"path": []}
        self.assertEqual(self.post("/api/view", ok)[0], 200)
        self.assertEqual(self.post("/api/view", ok, host=f"localhost:{self.port}")[0], 200)
        for host in ("evil.example", f"evil.example:{self.port}", "127.0.0.1", f"127.0.0.1:{self.port + 1}",
                     f"127.0.0.1:{self.port}.evil"):
            self.assertEqual(self.post("/api/view", ok, host=host)[0], 403, host)
            self.assertEqual(self.request("GET", "/", host=host)[0], 421, host)
        for x in (None, "0", "true", "11", ""):
            self.assertEqual(self.post("/api/view", ok, headers={"X-Lisse": x})[0], 403, x)

    def test_body_size(self):
        body = json.dumps({"path": []}).encode()
        for length in (None, "-1", "+11", "1e3", "0x10", "٣", str((1 << 20) + 1), "9" * 40):
            self.assertEqual(self.request("POST", "/api/view", body, length=length)[0], 413, length)

    def test_malformed_bodies(self):
        for body in (b"", b"{", b"\xff\xfe", b"[]", b"null", b"42", b'"s"', b"[" * 100000 + b"]" * 100000,
                     b'{"path": ' + b"[" * 50000 + b"]" * 50000 + b"}"):
            status, got, _ = self.request("POST", "/api/view", body)
            self.assertEqual(status, 400, body[:20])
            self.assertIn("error", got)
        self.assertEqual(self.post("/api/view", {"path": []})[0], 200)        # still serving

    def test_argument_types(self):
        for body in ({"path": None}, {"path": "entries"}, {"path": [1]}, {"path": [["entries"]]}, {"path": [None]},
                     {"path": [], "depth": -1}, {"path": [], "depth": 5}, {"path": [], "depth": "2"},
                     {"path": [], "depth": True}, {"path": [], "depth": 1.5}, {"path": [], "depth": None}):
            self.assertEqual(self.post("/api/view", body)[0], 400, body)
        for d in (0, 4):
            self.assertEqual(self.post("/api/view", {"path": [], "depth": d})[0], 200)
        for body in ({"path": ["new-folder"], "values": []}, {"path": ["new-folder"], "values": {"name": 1}},
                     {"path": ["new-folder"], "values": {"name": None}}, {"path": ["new-folder"], "values": None},
                     {"path": ["new-folder"], "values": {"name": "x"}, "approved": "all"},
                     {"path": ["new-folder"], "values": {"name": "x"}, "approved": [1]},
                     {"path": ["new-folder"], "values": {"name": "x"}, "approved": {}}):
            self.assertEqual(self.post("/api/perform", body)[0], 400, body)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x")))
        for w in ({"limit": -1}, {"depth": 3}, {"sort": "x"}, [], {"offset": "1"}):
            self.assertEqual(self.post("/api/page", {"path": ["entries"], "window": w})[0], 400, w)

    def test_routes_and_headers(self):
        self.assertEqual(self.post("/api/nope", {"path": []})[0], 404)
        self.assertEqual(self.post("/api/view/", {"path": []})[0], 404)
        for path in ("/index.htm", "/../server.py", "/api/view", "/policies.lis"):
            self.assertEqual(self.request("GET", path)[0], 404, path)
        status, page, head = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", page.lower())
        self.assertIn("X-Content-Type-Options: nosniff", head)
        self.assertIn("Content-Security-Policy: default-src 'self'", head)

    def test_faults_are_answers(self):
        status, got = self.post("/api/view", {"path": ["entries", "nope"]})
        self.assertEqual((status, got["fault"]["code"]), (200, "not_found"))
        status, got = self.post("/api/perform", {"path": ["details"], "values": {}})
        self.assertEqual(got["fault"]["code"], "ux")
        status, got = self.post("/api/perform", {"path": ["new-folder"], "values": {"nope": "x"}})
        self.assertEqual(got["fault"]["code"], "ux")
        status, got = self.post("/api/view", {"path": ["new-folder", "deeper"]})        # past an action
        self.assertEqual(got["fault"]["code"], "not_found")
        status, got = self.post("/api/perform", {"path": ["new-folder"], "values": {"name": "../escape"}})
        self.assertIn("fault", got)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.tmp), "escape")))

    def test_approval_round_trip(self):
        at = ["entries", "docs", "entries", "0.txt", "rename"]
        status, got = self.post("/api/perform", {"path": at, "values": {"name": "zero.txt"}})
        lines = got["approval"]
        self.assertEqual(lines, [f'fs.rename {{of: ref("File", "{self.tmp}/docs/0.txt"), '
                                 f'to: ref("File", "{self.tmp}/docs/zero.txt")}}'])
        for wrong in ([], ["and what they lead to"], lines + lines, [lines[0] + " "]):
            got = self.post("/api/perform", {"path": at, "values": {"name": "zero.txt"}, "approved": wrong})[1]
            self.assertEqual(got, {"approval": lines})
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "docs", "0.txt")))
        got = self.post("/api/perform", {"path": at, "values": {"name": "zero.txt"}, "approved": lines})[1]
        self.assertEqual(got["result"], None)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "docs", "zero.txt")))
        os.rename(os.path.join(self.tmp, "docs", "zero.txt"), os.path.join(self.tmp, "docs", "0.txt"))

    def test_page_endpoint(self):
        status, got = self.post("/api/page", {"path": ["entries", "docs", "entries"],
                                              "window": {"limit": 2, "offset": 1, "columns": ["details"]}})
        self.assertEqual(status, 200)
        self.assertEqual((got["total"], got["offset"], [i["key"] for i in got["items"]]), (3, 1, ["1.txt", "2.txt"]))
        self.assertEqual(got["items"][0]["cells"]["details"]["value"]["value"]["size"], 1)
        self.assertEqual(self.post("/api/page", {"path": ["entries"], "window": {"bogus": 1}})[1]["fault"]["code"],
                         "contract")
        self.assertEqual(self.post("/api/page", {"path": ["entries"]})[1]["total"], 1)     # no window: defaults

    def test_a_stalled_request_doesnt_block_others(self):
        import socket
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.addCleanup(s.close)
        s.sendall(f"POST /api/view HTTP/1.0\r\nHost: 127.0.0.1:{self.port}\r\nX-Lisse: 1\r\n"
                  f"Content-Length: 24\r\n\r\n{{\"path\"".encode())          # the rest comes later
        self.assertEqual(self.post("/api/view", {"path": []})[0], 200)
        s.sendall(b": [], \"depth\": 0}")                                   # 24 bytes in all: now answered
        self.assertIn(b" 200 ", s.recv(100))


if __name__ == "__main__":
    unittest.main()
