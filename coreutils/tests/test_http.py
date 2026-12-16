"""The http provider (cu-http) driven from Lisse programs under real policies, against a local server: the generic
consumers of lib/cu.lis on URLs with no glue, canonical URLs as the policy sees them, the address and redirect
checks, and that whatever a policy refuses is never contacted (the server's own log)."""

import http.server
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
CU = os.path.dirname(HERE)
ROOT = os.path.dirname(CU)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
import lisse  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402
from lisse.values import Fault  # noqa: E402
import mock_provider  # noqa: E402

BIN = os.path.join(CU, "target", "debug", "cu-http")
LAST_MODIFIED = "Sun, 06 Nov 1994 08:49:37 GMT"
HELLO = b"hello world\nsecond line\nthird: hello again\n"
BIG = b"".join(b"line %06d of the big file\n" % i for i in range(40000))      # ~1 MB


def lib(name):
    with open(os.path.join(CU, "lib", name)) as f:
        return f.read()


class Server:
    """A local HTTP/1.1 server (127.0.0.1, a free port) logging every request it receives: (method, host, path)."""

    def __init__(self, tls=None):
        self.log, self.store, self.sent, self.ranges = [], {}, {}, []
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _ranged(self, body, headers=()):
                r = self.headers.get("Range")
                if not r:
                    return self._send(200, body, headers)
                outer.ranges.append((self.path, r))
                n = int(r.removeprefix("bytes=").removesuffix("-"))
                if n >= len(body):
                    return self._send(416, b"", [("Content-Range", f"bytes */{len(body)}")])
                self._send(206, body[n:], list(headers) + [("Content-Range", f"bytes {n}-{len(body) - 1}/{len(body)}")])

            def _send(self, code, body=b"", headers=(), length=True):
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                if length:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _chunked(self, parts):
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                if self.command == "HEAD":
                    return
                n = 0
                try:
                    for p in parts:
                        self.wfile.write(b"%X\r\n%s\r\n" % (len(p), p))
                        self.wfile.flush()
                        n += len(p)
                        outer.sent[self.path] = n
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True

            def do_GET(self):
                outer.log.append((self.command, self.headers.get("Host"), self.path))
                p = self.path
                if p in ("/hello.txt", "/pub/hello.txt", "/private/secret.txt"):
                    self._ranged(HELLO, [("Last-Modified", LAST_MODIFIED), ("Content-Type", "text/plain")])
                elif p == "/big.txt":
                    self._ranged(BIG)
                elif p == "/norange/big.txt":
                    self._send(200, BIG)
                elif p == "/binary":
                    self._send(200, bytes(range(256)) * 4)
                elif p == "/latin1":
                    self._send(200, "café\n".encode("latin-1"))
                elif p == "/chunked.txt":
                    self._chunked([b"one\ntw", b"o\nthree", b"\n"])
                elif p == "/endless":
                    self._chunked(b"%08d endless line\n" % i * 100 for i in range(10 ** 9))
                elif p == "/cut":
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(b"only ten b")
                    self.close_connection = True
                elif p.startswith("/redirect?"):
                    self._send(302, b"", [("Location", p.split("?", 1)[1].replace("PORTX", str(outer.port)))])
                elif p == "/loop":
                    self._send(302, b"", [("Location", "/loop")])
                elif p in outer.store:
                    self._send(200, outer.store[p])
                elif p == "/slow":
                    time.sleep(3)
                    self._send(200, b"late")
                elif p == "/error":
                    self._send(500, b"boom")
                else:
                    self._send(404, b"no")

            do_HEAD = do_GET

            def do_PUT(self):
                outer.log.append((self.command, self.headers.get("Host"), self.path))
                body = bytearray()
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    while True:
                        size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                        if size == 0:
                            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                                pass
                            break
                        body += self.rfile.read(size)
                        self.rfile.readline()
                else:
                    body += self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.path.startswith("/readonly/"):
                    return self._send(403, b"read only")
                outer.store[self.path] = bytes(body)
                self._send(201, b"")

        class Quiet(http.server.ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                if not isinstance(sys.exc_info()[1], (ConnectionError, ValueError)):     # a client the test cut off
                    super().handle_error(request, client_address)

        self.httpd = Quiet(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        if tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(*tls)
            self.httpd.socket = ctx.wrap_socket(self.httpd.socket, server_side=True)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def paths(self):
        return [p for _, _, p in self.log]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def build():
    if shutil.which("cargo") is None:
        raise unittest.SkipTest("cargo not available")
    r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path", os.path.join(CU, "Cargo.toml"),
                        "-p", "cu-http"], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("cargo build failed:\n" + r.stderr[-3000:])


def lisse_str(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class HttpCase(unittest.TestCase):
    provider_args = []

    @classmethod
    def setUpClass(cls):
        build()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cu-http-")
        self.srv = Server()
        self.base = f"http://127.0.0.1:{self.srv.port}"
        self.errlog = open(os.path.join(self.tmp, "http.log"), "w+")
        self.rt = lisse.Runtime(modules=lisse.DictLoader({"iface": lib("interfaces.lis"), "cu": lib("cu.lis")}))
        self.http = ProcessProvider([BIN, "--timeout", "10"] + self.provider_args, stderr=self.errlog)
        self.rt.register(self.http)
        self.kv = mock_provider.make_kv({"local": b"from kv\nline two\n"})
        self.rt.register(self.kv)

    def tearDown(self):
        self.http.close()
        self.http.proc.stdout.close()           # (ProcessProvider.close leaves its stdout pipe open)
        self.srv.close()
        self.errlog.close()
        shutil.rmtree(self.tmp)

    def ctx(self, policy):
        return self.rt.create_context("agent", policy, approve=lambda r: True)

    def go(self, src, policy="auth.allow_all"):
        return self.rt.execute(self.rt.run(src), context=self.ctx(policy))

    def fault(self, src, policy="auth.allow_all"):
        with self.assertRaises(Fault) as cm:
            self.go(src, policy)
        return cm.exception

    def url(self, path):
        return f'ref("Url", {lisse_str(self.base + path)})'

    def connects(self):
        self.errlog.flush()
        self.errlog.seek(0)
        return [l.split()[1:] for l in self.errlog if l.startswith("connect ")]


# a policy that reads like an administrator's: reads only, URLs under one prefix, connections to loopback only
def prefix_policy(prefix, address="loopback/"):
    return f'''r => if !(ends_with(r.action, ".read")) then auth.deny
      else if all(r.resources, x => (x.type == "Url" && starts_with(x.ref, {lisse_str(prefix)}))
                                 || (x.type == "Address" && starts_with(x.ref, {lisse_str(address)}))) then auth.allow
      else auth.deny'''


class Consumers(HttpCase):
    """The generic consumers (lib/cu.lis, written against interfaces only) on a Url: no glue."""

    def test_cat_head_wc_grep(self):
        u = self.url("/hello.txt")
        self.assertEqual(self.go(f"cu.cat({u})").encode(), HELLO)
        self.assertEqual(self.go(f"cu.head({u}, 2)"), ["hello world", "second line"])
        self.assertEqual(self.go(f"cu.wc({u})"), {"lines": 3, "words": 7, "chars": len(HELLO), "bytes": len(HELLO)})
        self.assertEqual(self.go(f'cu.grep({u}, "hello")'),
                         [{"n": 1, "text": "hello world"}, {"n": 3, "text": "third: hello again"}])
        self.assertEqual(self.go(f"cu.tail({u}, 1)"), ["third: hello again"])     # no Seekable: read through
        # chunks split inside lines: the consumers don't care where a chunk ends
        self.assertEqual(self.go(f'cu.head({self.url("/chunked.txt")}, 5)'), ["one", "two", "three"])

    def test_large_body_streams(self):
        u = self.url("/big.txt")
        self.assertEqual(self.go(f"cu.wc({u})")["lines"], 40000)
        self.assertEqual(self.go(f'cu.grep({u}, "039999")'), [{"n": 40000, "text": "line 039999 of the big file"}])

    def test_hash_is_the_providers_sha256(self):
        import hashlib
        v = self.go(f'cu.hash({self.url("/big.txt")})')
        self.assertEqual(v, {"algorithm": "sha256", "digest": hashlib.sha256(BIG).hexdigest(), "where": "provider"})

    def test_stat(self):
        v = self.go(f'cu.stat({self.url("/pub/hello.txt")})')
        self.assertEqual(v["kind"], "file")
        self.assertEqual(v["name"], "hello.txt")
        self.assertEqual((v["size"].tag, v["size"].value), ("known", len(HELLO)))
        self.assertEqual((v["modified"].tag, v["modified"].value), ("known", 784111777))
        self.assertEqual(self.srv.log[-1][0], "HEAD")
        v = self.go(f'cu.stat({self.url("/chunked.txt")})')
        self.assertEqual(v["size"].tag, "unknown")
        self.assertEqual(v["modified"].tag, "unknown")
        self.assertEqual(self.go(f'cu.du({self.url("/big.txt")})'), {"bytes": len(BIG), "files": 1, "unknown": 0})

    def test_cp_url_to_another_provider_and_back(self):
        n = self.go(f'cu.cp({self.url("/big.txt")}, ref("KvKey", "copy"))')
        self.assertEqual(self.kv.store["copy"], BIG)
        self.assertGreater(n, 1)                                  # chunk by chunk
        self.go(f'cu.cp(ref("KvKey", "local"), {self.url("/up/local.txt")})')
        self.assertEqual(self.srv.store["/up/local.txt"], b"from kv\nline two\n")
        self.assertEqual(self.go(f'cu.cat({self.url("/up/local.txt")})'), "from kv\nline two\n")
        d = self.go(f'cu.diff({self.url("/up/local.txt")}, ref("KvKey", "local"))')
        self.assertTrue(d["same"])

    def test_cp_url_to_url(self):
        self.go(f'cu.cp({self.url("/binary")}, {self.url("/up/binary")})')
        self.assertEqual(self.srv.store["/up/binary"], bytes(range(256)) * 4)

    def test_caps_and_what_is_not_applicable(self):
        self.assertEqual(sorted(self.go(f'cu.caps({self.url("/hello.txt")})')),
                         ["Hashable", "Openable", "Readable", "Stat", "Writable"])   # (Seekable: a std interface, not in iface.all)
        self.assertEqual(self.fault(f'cu.ls({self.url("/")})').code, "no_implementation")   # a URL has no children

    def test_tail_seeks_with_range_requests(self):
        """Seekable (Range) + Stat (HEAD): the generic tail reads a window at the end, not the whole body."""
        u = self.url("/big.txt")
        self.assertEqual(self.go(f"cu.tail({u}, 2)"), ["line 039998 of the big file", "line 039999 of the big file"])
        self.assertEqual([m for m, _, _ in self.srv.log], ["HEAD", "GET"])
        self.assertEqual(self.srv.ranges, [("/big.txt", f"bytes={len(BIG) - 512}-")])
        # a server that ignores Range: still right (the skipped bytes are read and dropped by the provider)
        self.assertEqual(self.go(f'cu.tail({self.url("/norange/big.txt")}, 1)'), ["line 039999 of the big file"])
        # past the end: an empty stream
        v = self.go(f'do Extension {{ s <- interfaces.resolve(stream.Seekable, {u}); '
                    f'r <- s.open_at({{offset: {len(BIG) + 5}}}); <- stream.collect(r) }}')
        self.assertEqual(v, [])

    def test_open_is_incremental(self):
        """head of an endless body: three lines read, the connection closed; a buffering open would never return."""
        out = {}

        def run():
            try:
                out["v"] = self.go(f'cu.head({self.url("/endless")}, 3)')
            except Exception as e:      # pragma: no cover
                out["e"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(30)
        self.assertFalse(t.is_alive(), "head of an endless body didn't return")
        self.assertEqual(out.get("v"), ["00000000 endless line"] * 3)
        time.sleep(0.5)
        sent = self.srv.sent.get("/endless", 0)
        time.sleep(0.5)
        self.assertEqual(self.srv.sent.get("/endless", 0), sent)        # the server stopped: the reader was closed
        self.assertLess(sent, 64 << 20)


class Policies(HttpCase):
    def test_canonical_url_is_what_the_policy_sees(self):
        seen = []

        def policy(r):
            seen.append((r["action"], [(x.type, x.ref) for x in r["resources"]]))
            return "allow"
        messy = f"HTTP://127.0.0.1:{self.srv.port}/a/./b/../../hello%2etxt?#frag"
        v = self.rt.execute(self.rt.run(f'http.get({{of: ref("Url", {lisse_str(messy)})}})'),
                            context=self.rt.create_context("agent", policy))
        self.assertEqual(v.encode(), HELLO)
        self.assertEqual(seen[0], ("content.read", [("Url", self.base + "/hello.txt")]))
        self.assertEqual(seen[1], ("content.read", [("Address", f"loopback/127.0.0.1:{self.srv.port}")]))
        self.assertEqual(self.srv.paths(), ["/hello.txt"])

    def test_refused_urls_never_reach_the_network(self):
        for bad in [f"http://2130706433:{self.srv.port}/hello.txt",       # 127.0.0.1 to inet_aton, a name to others
                    f"http://127.1:{self.srv.port}/hello.txt", f"http://0x7f.0.0.1:{self.srv.port}/",
                    f"http://user:pw@127.0.0.1:{self.srv.port}/", "ftp://127.0.0.1/", f"{self.base}/a%2fb",
                    f"{self.base}/..;/hello.txt", f"http://127.0.0.1.:{self.srv.port}/", "http://bücher.example/",
                    f"{self.base}/%zz", f"http://127.0.0.1:{self.srv.port}\\@evil/"]:
            e = self.fault(f'cu.cat(ref("Url", {lisse_str(bad)}))')
            self.assertEqual(e.code, "denied", bad)                  # worded as a refusal, like the policy's
        self.assertEqual(self.srv.log, [])
        self.assertEqual(self.connects(), [])

    def test_denied_url_is_never_contacted(self):
        pol = prefix_policy(self.base + "/pub/")
        self.assertEqual(self.go(f'cu.cat({self.url("/pub/hello.txt")})', pol).encode(), HELLO)
        for path in ["/private/secret.txt", "/pub/../private/secret.txt", "/pub/%2e%2e/private/secret.txt",
                     "/pub//../private/secret.txt"]:
            self.assertEqual(self.fault(f'cu.cat({self.url(path)})', pol).code, "denied", path)
        self.assertEqual(self.srv.paths(), ["/pub/hello.txt"])
        # a write under a read-only policy: no PUT reaches the server
        self.assertEqual(self.fault(f'cu.cp(ref("KvKey", "local"), {self.url("/pub/x")})', pol).code, "denied")
        self.assertEqual(self.srv.paths(), ["/pub/hello.txt"])

    def test_address_is_authorized_after_the_lookup(self):
        """The URL names `localhost`; only the lookup says it is this machine. The policy allows the URL but not
        loopback addresses: the provider asks before connecting, and never connects."""
        loc = f"http://localhost:{self.srv.port}"
        pol = prefix_policy(loc + "/", address="public/")
        e = self.fault(f'cu.cat(ref("Url", {lisse_str(loc + "/hello.txt")}))', pol)
        self.assertEqual(e.code, "denied")
        self.assertNotIn("127.0.0.1", str(e))                     # the program isn't told what localhost is
        self.assertEqual(self.srv.log, [])
        self.assertEqual(self.connects(), [])
        # the same URL, loopback allowed
        self.assertEqual(self.go(f'cu.cat(ref("Url", {lisse_str(loc + "/hello.txt")}))',
                                 prefix_policy(loc + "/")).encode(), HELLO)

    def test_a_policy_that_knows_only_urls_denies_every_connection(self):
        """Fail-safe, but a surprise: a resource predicate written for Url refs refuses the Address callback."""
        pol = f'auth.when(auth.on_resources(x => starts_with(x.ref, {lisse_str(self.base + "/")})), auth.allow)'
        self.assertEqual(self.fault(f'cu.cat({self.url("/hello.txt")})', pol).code, "denied")
        self.assertEqual(self.srv.log, [])

    def test_redirect_is_authorized_as_a_new_resource(self):
        pol = prefix_policy(self.base + "/")
        # same origin, allowed: followed
        self.assertEqual(self.go(f'cu.cat({self.url("/redirect?/hello.txt")})', pol).encode(), HELLO)
        self.assertEqual(self.srv.paths(), ["/redirect?/hello.txt", "/hello.txt"])
        # to another host (the same server under another name): the policy never allowed it, it's never contacted
        self.srv.log.clear()
        e = self.fault(f'cu.cat({self.url("/redirect?http://localhost:PORTX/private/secret.txt")})', pol)
        self.assertEqual(e.code, "denied")
        self.assertIn("redirect", str(e))
        self.assertEqual(self.srv.paths(), ["/redirect?http://localhost:PORTX/private/secret.txt"])
        # a redirect to a non-http scheme is a fault, not a guess
        e = self.fault(f'cu.cat({self.url("/redirect?file:///etc/passwd")})')
        self.assertEqual(e.code, "failed")
        e = self.fault(f'cu.cat({self.url("/loop")})')
        self.assertIn("redirects", str(e))

    def test_a_redirect_is_a_secondary_access_through_the_urls_before_it(self):
        seen = []

        def policy(r):
            seen.append(([(x.type, x.ref) for x in r["resources"]], r["secondary"], [x.ref for x in r["via"]]))
            return "allow"
        first = self.base + "/redirect?/hello.txt"
        v = self.rt.execute(self.rt.run(f'cu.cat(ref("Url", {lisse_str(first)}))'),
                            context=self.rt.create_context("agent", policy))
        self.assertEqual(v.encode(), HELLO)
        hop = [x for x in seen if x[0] == [("Url", self.base + "/hello.txt")]]
        self.assertEqual(hop, [([("Url", self.base + "/hello.txt")], True, [first])])
        addrs = [x for x in seen if x[0][0][0] == "Address"]
        self.assertEqual([(a[1], a[2]) for a in addrs], [(False, []), (True, [first])])
        # so a policy can refuse what a server chose, and allow what the program named
        named_only = ('r => if r.secondary then auth.deny else auth.allow')
        self.assertEqual(self.fault(f'cu.cat(ref("Url", {lisse_str(first)}))', named_only).code, "denied")
        self.assertEqual(self.go(f'cu.cat({self.url("/hello.txt")})', named_only).encode(), HELLO)

    def test_policy_on_hosts_with_resource_uri(self):
        """A policy can parse the canonical URL purely (resource.uri) and decide on its authority, so a host list
        doesn't depend on prefix matching (`starts_with(ref, "http://h")` also matches http://h.evil/)."""
        hosts = f'["127.0.0.1:{self.srv.port}"]'
        pol = f'''r => if all(r.resources, x => x.type == "Address" || match resource.uri(x.ref) {{
            ok(u) => any({hosts}, h => h == u.authority), err(_) => false }}) then auth.allow else auth.deny'''
        self.assertEqual(self.go(f'cu.cat({self.url("/hello.txt")})', pol).encode(), HELLO)
        loc = f'ref("Url", "http://localhost:{self.srv.port}/hello.txt")'
        self.assertEqual(self.fault(f"cu.cat({loc})", pol).code, "denied")
        self.assertEqual(self.srv.paths(), ["/hello.txt"])

    def test_sudo_covers_ask_in_the_callbacks(self):
        """`ask` on the address, inside an approved sudo scope, is allowed: the callback is decided like a call."""
        pol = f'''r => if all(r.resources, x => x.type == "Address") then auth.ask else auth.allow'''
        self.assertEqual(self.fault(f'cu.cat({self.url("/hello.txt")})', pol).code, "denied")
        self.assertEqual(self.go(f'extension.sudo(cu.cat({self.url("/hello.txt")}))', pol).encode(), HELLO)

    def test_revoked_policy_stops_a_stream(self):
        ctx = self.ctx("auth.allow_all")
        p = lisse.Provider("org.test.revoke", namespace="revoke")

        @p.effect(output="Null")
        def now(c):
            ctx.set_policy(lambda r: "deny")
        self.rt.register(p)
        v = self.rt.execute(self.rt.run(
            f'do Extension {{ d <- interfaces.resolve(iface.Openable, {self.url("/big.txt")}); rd <- d.open(); '
            f'a <- rd.read(); _ <- revoke.now({{}}); b <- attempt(rd.read()); <- Extension.pure([a, b]) }}'),
            context=ctx)
        self.assertEqual(v[0].tag, "some")
        self.assertEqual(v[1].tag, "err")
        self.assertEqual(v[1].value["code"], "denied")


class Async(HttpCase):
    def test_timeout_bounds_a_slow_server(self):
        # findings/http.md F3: a process provider's call blocked the event loop (fixed: exchanges run off the loop,
        # and a timed-out call is cancelled)
        import asyncio
        m = self.rt.run(f'attempt(async.timeout(http.get({{of: {self.url("/slow")}}}), 0.5))')
        t = time.monotonic()
        v = asyncio.run(self.rt.execute_async(m, context=self.ctx("auth.allow_all")))
        took = time.monotonic() - t
        self.assertEqual((v.tag, v.value["code"]), ("err", "timeout"))
        self.assertLess(took, 2.0)


class Faults(HttpCase):
    provider_args = ["--text-max", "100000"]

    def test_status_codes(self):
        self.assertEqual(self.fault(f'cu.cat({self.url("/missing")})').code, "not_found")
        self.assertEqual(self.fault(f'cu.stat({self.url("/missing")})').code, "not_found")
        e = self.fault(f'cu.cat({self.url("/error")})')
        self.assertEqual(e.code, "failed")
        self.assertIn("500", str(e))
        v = self.go(f'attempt(cu.cat({self.url("/missing")}))')
        self.assertEqual(v.tag, "err")

    def test_a_cut_body_is_a_fault_not_a_short_file(self):
        for src in [f'cu.cat({self.url("/cut")})', f'cu.hash({self.url("/cut")})',
                    f'http.get({{of: {self.url("/cut")}}})', f'cu.cp({self.url("/cut")}, ref("KvKey", "cut"))']:
            self.assertEqual(self.fault(src).code, "failed", src)

    def test_a_failed_copy_commits_nothing(self):
        self.assertEqual(self.fault(f'cu.cp({self.url("/cut")}, ref("KvKey", "cut"))').code, "failed")
        self.assertNotIn("cut", self.kv.store)                    # the 10 bytes that came must not become the file

    def test_readable_is_capped_and_text_only(self):
        self.assertEqual(self.fault(f'http.get({{of: {self.url("/big.txt")}}})').code, "too_large")
        self.assertEqual(self.go(f'cu.wc({self.url("/big.txt")})')["lines"], 40000)    # the stream isn't capped
        self.assertEqual(self.fault(f'http.get({{of: {self.url("/latin1")}}})').code, "not_text")
        self.assertEqual(self.go(f'cu.cat({self.url("/latin1")})'), "caf�\n")         # bytes, shown lossily

    def test_put_answer_is_the_close(self):
        e = self.fault(f'cu.cp(ref("KvKey", "local"), {self.url("/readonly/x")})')
        self.assertEqual(e.code, "failed")
        self.assertIn("403", str(e))

    def test_abandoned_writer_is_never_a_complete_put(self):
        """A program that opens a PUT, writes, then fails: the server must not get a complete body."""
        src = (f'do Extension {{ d <- interfaces.resolve(iface.Writable, {self.url("/up/half")}); w <- d.create(); '
               f'_ <- w.write(bytes.from_text("half")); _ <- http.get({{of: {self.url("/missing")}}}); '
               f'<- w.close() }}')
        self.assertEqual(self.fault(src).code, "not_found")
        time.sleep(0.3)
        self.assertNotIn("/up/half", self.srv.store)


class ToFiles(HttpCase):
    """cp between a URL and the fs provider's File (another workstream's real binary): both directions, no glue."""

    def setUp(self):
        r = subprocess.run(["cargo", "build", "--offline", "--quiet", "--manifest-path",
                            os.path.join(CU, "Cargo.toml"), "-p", "cu-fs"], capture_output=True, text=True)
        fs_bin = os.path.join(CU, "target", "debug", "cu-fs")
        if r.returncode or not os.path.exists(fs_bin):
            self.skipTest("cu-fs doesn't build (another workstream's)")
        super().setUp()
        self.dir = os.path.realpath(self.tmp)
        self.fs = ProcessProvider([fs_bin, self.dir], stderr=subprocess.DEVNULL)
        self.rt.register(self.fs)

    def tearDown(self):
        self.fs.close()
        self.fs.proc.stdout.close()
        super().tearDown()

    def file(self, name):
        return f'ref("File", {lisse_str(os.path.join(self.dir, name))})'

    def test_cp_url_to_file_and_back(self):
        self.go(f'cu.cp({self.url("/big.txt")}, {self.file("big.txt")})')
        with open(os.path.join(self.dir, "big.txt"), "rb") as f:
            self.assertEqual(f.read(), BIG)
        self.go(f'cu.cp({self.file("big.txt")}, {self.url("/up/big.txt")})')
        self.assertEqual(self.srv.store["/up/big.txt"], BIG)
        self.assertTrue(self.go(f'cu.diff({self.url("/hello.txt")}, {self.url("/hello.txt")})')["same"])
        self.assertEqual(self.go(f'cu.hash({self.url("/big.txt")})')["digest"],
                         self.go(f'cu.hash({self.file("big.txt")})')["digest"])     # two providers' sha256 agree

    def test_a_cut_download_leaves_no_file(self):
        self.assertEqual(self.fault(f'cu.cp({self.url("/cut")}, {self.file("cut.txt")})').code, "failed")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "cut.txt")))


def make_cert(d):
    if shutil.which("openssl") is None:
        return None
    key, cert = os.path.join(d, "key.pem"), os.path.join(d, "cert.pem")
    r = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                        "-days", "1", "-subj", "/CN=localhost", "-addext",
                        "subjectAltName=DNS:localhost,IP:127.0.0.1"], capture_output=True)
    return (cert, key) if r.returncode == 0 else None


class Https(HttpCase):
    """https:// through curl, the address pinned, the certificate checked against the CA the host gave."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="cu-https-")
        self.addCleanup(shutil.rmtree, d)
        tls = make_cert(d)
        if tls is None or shutil.which("curl") is None:
            self.skipTest("openssl or curl not available")
        self.provider_args = ["--cacert", tls[0]]
        super().setUp()
        self.srv.close()
        self.srv = Server(tls=tls)
        self.base = f"https://127.0.0.1:{self.srv.port}"

    def test_consumers_over_https(self):
        u = self.url("/hello.txt")
        self.assertEqual(self.go(f"cu.cat({u})").encode(), HELLO)
        self.assertEqual(self.go(f"cu.head({u}, 1)"), ["hello world"])
        self.assertEqual(self.go(f"cu.stat({u})")["size"].value, len(HELLO))
        self.assertEqual(self.go(f'cu.wc({self.url("/big.txt")})')["lines"], 40000)
        self.go(f'cu.cp(ref("KvKey", "local"), {self.url("/up/tls")})')
        self.assertEqual(self.srv.store["/up/tls"], b"from kv\nline two\n")
        loc = f'ref("Url", "https://localhost:{self.srv.port}/hello.txt")'
        self.assertEqual(self.go(f"cu.cat({loc})").encode(), HELLO)

    def test_https_cut_and_denied(self):
        self.assertEqual(self.fault(f'cu.cat({self.url("/cut")})').code, "failed")
        pol = prefix_policy(self.base + "/pub/")
        self.assertEqual(self.fault(f'cu.cat({self.url("/private/secret.txt")})', pol).code, "denied")
        self.assertNotIn("/private/secret.txt", self.srv.paths())

    def test_head_of_endless_https_body(self):
        self.assertEqual(self.go(f'cu.head({self.url("/endless")}, 2)'), ["00000000 endless line"] * 2)


def raw_server(handler, host="127.0.0.1", tls=None):
    """A TCP server answering each connection with handler(conn) (raw bytes: answers no real server would send).
    Returns (socket, port, hits): hits gets an item per connection accepted."""
    s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, 0))
    s.listen(16)
    hits = []
    sctx = None
    if tls:
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.load_cert_chain(*tls)
        sctx.set_alpn_protocols(["http/1.1"])

    def one(c):
        try:
            if sctx:
                c = sctx.wrap_socket(c, server_side=True)
            c.recv(65536)
            handler(c)
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                c.close()
            except OSError:
                pass

    def loop():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            hits.append(1)
            threading.Thread(target=one, args=(c,), daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return s, s.getsockname()[1], hits


def endless_body(c):
    c.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n")      # (Range ignored) and no end
    while True:
        c.sendall(b"x" * 65536)


def dripping_body(c):
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
    while True:
        c.sendall(b"x")
        time.sleep(0.2)               # 5 B/s: curl's --speed-limit 1 alone keeps it alive


class Hostile(HttpCase):
    """Servers that answer in ways meant to crash the provider or hold it (it answers one request at a time: a held
    provider is held for every client). Each must end in a fault, soon, and leave the provider serving."""
    provider_args = ["--timeout", "2"]

    def serve(self, handler, **kw):
        s, port, hits = raw_server(handler, **kw)
        self.addCleanup(s.close)
        return port, hits

    def bounded(self, src, secs=10, policy="auth.allow_all"):
        """src's outcome (a value or the Fault), failing if it takes longer than secs."""
        res = {}

        def run():
            try:
                res["v"] = self.go(src, policy)
            except Exception as e:  # noqa: BLE001
                res["v"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(secs)
        if t.is_alive():
            self.fail(f"still blocked after {secs}s: {src[:80]}")
        return res["v"]

    def raw_url(self, port, scheme="http"):
        return f'ref("Url", {lisse_str(f"{scheme}://127.0.0.1:{port}/")})'

    def still_serving(self):
        self.assertEqual(self.go(f"cu.cat({self.url('/hello.txt')})").encode(), HELLO)

    def test_a_status_line_cut_inside_a_character_is_a_fault_not_a_crash(self):
        port, _ = self.serve(lambda c: c.sendall(("x" * 59 + "é rest\r\n\r\n").encode()))
        for _ in range(2):
            v = self.bounded(f"cu.cat({self.raw_url(port)})")
            self.assertIsInstance(v, Fault)
            self.assertEqual(v.code, "failed")
            self.assertIn("not an HTTP answer", str(v))
        self.assertIsNone(self.http.proc.poll())
        self.still_serving()

    def test_endless_interim_answers_share_one_head_budget(self):
        def flood(c):
            while True:
                c.sendall(b"HTTP/1.1 100 Continue\r\n\r\n" * 1000)
        port, _ = self.serve(flood)
        v = self.bounded(f"cu.cat({self.raw_url(port)})")
        self.assertIsInstance(v, Fault)
        self.assertIn("64 KiB", str(v))
        self.still_serving()

    def test_a_servers_text_is_printable_in_messages_and_names(self):
        port, _ = self.serve(lambda c: c.sendall(b"HTTP/1.1 500 Bad\x1b[31m\rred\r\nContent-Length: 0\r\n\r\n"))
        v = self.bounded(f"cu.cat({self.raw_url(port)})")
        self.assertIsInstance(v, Fault)
        self.assertIn("500 Bad?[31m?red", v.message)
        port, _ = self.serve(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))
        u = f"http://127.0.0.1:{port}/a%1B%5Bb%0Ac"
        self.assertEqual(self.bounded(f'cu.stat(ref("Url", {lisse_str(u)}))')["name"], "a%1B%5Bb%0Ac")
        port, _ = self.serve(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"))
        u = f"http://127.0.0.1:{port}/caf%C3%A9%20au%20lait"
        self.assertEqual(self.bounded(f'cu.stat(ref("Url", {lisse_str(u)}))')["name"], "café au lait")

    def test_endless_trailers_are_refused(self):
        def trailers(c):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n")
            while True:
                c.sendall(b"X-Trailer: v\r\n" * 1000)
        port, _ = self.serve(trailers)
        v = self.bounded(f"cu.cat({self.raw_url(port)})")
        self.assertIsInstance(v, Fault)
        self.assertIn("trailers", str(v))
        self.still_serving()

    def test_open_at_never_skips_past_skip_max(self):
        port, _ = self.serve(endless_body)
        v = self.bounded(f'http.open_at({{of: {self.raw_url(port)}, offset: 1000000000000}})')
        self.assertIsInstance(v, Fault)
        self.assertIn("--skip-max", str(v))
        self.still_serving()


class HostileCapped(HttpCase):
    """--max-time bounds a whole exchange (a server sending a byte at a time passes every per-read --timeout);
    --digest-max bounds digest."""
    provider_args = ["--timeout", "2", "--max-time", "3", "--digest-max", "1000000"]
    serve, bounded, raw_url, still_serving = Hostile.serve, Hostile.bounded, Hostile.raw_url, Hostile.still_serving

    def test_a_dripping_head_is_bounded_by_max_time(self):
        def drip(c):
            c.sendall(b"HTTP/1.1 200 OK\r\n")
            while True:
                c.sendall(b"X")
                time.sleep(0.5)
        port, _ = self.serve(drip)
        t = time.monotonic()
        v = self.bounded(f"cu.stat({self.raw_url(port)})")
        self.assertIsInstance(v, Fault)
        self.assertLess(time.monotonic() - t, 6)
        self.still_serving()

    def test_a_dripping_body_is_bounded_by_max_time(self):
        port, _ = self.serve(dripping_body)
        v = self.bounded(f"http.get({{of: {self.raw_url(port)}}})")
        self.assertIsInstance(v, Fault)
        self.assertIn("max-time", str(v))
        self.still_serving()

    def test_digest_is_capped_and_others_are_served_after(self):
        port, _ = self.serve(endless_body)
        v = self.bounded(f'http.digest({{of: {self.raw_url(port)}, algorithm: "sha256"}})')
        self.assertIsInstance(v, Fault)
        self.assertEqual(v.code, "too_large")
        self.still_serving()


class HostileHttps(HttpCase):
    """The same over https://, through curl."""
    serve, bounded, raw_url = Hostile.serve, Hostile.bounded, Hostile.raw_url

    def setUp(self):
        d = tempfile.mkdtemp(prefix="cu-https-")
        self.addCleanup(shutil.rmtree, d)
        self.tls = make_cert(d)
        if self.tls is None or shutil.which("curl") is None:
            self.skipTest("openssl or curl not available")
        self.provider_args = ["--timeout", "2", "--cacert", self.tls[0]]
        super().setUp()

    def test_a_refused_head_then_a_big_body_does_not_hang(self):
        """curl still sending a body after its head was refused: stopped, not waited for with its pipe full."""
        def many(c):
            c.sendall(b"HTTP/1.1 200 OK\r\n" + b"".join(b"X-H%d: v\r\n" % i for i in range(250))
                      + b"Content-Length: 4000000\r\n\r\n")
            c.sendall(b"y" * 4000000)
        port, _ = self.serve(many, tls=self.tls)
        v = self.bounded(f"cu.cat({self.raw_url(port, 'https')})")
        self.assertIsInstance(v, Fault)
        self.assertIn("200 headers", str(v))
        left = subprocess.run(["ps", "--ppid", str(self.http.proc.pid), "-o", "pid="],
                              capture_output=True, text=True).stdout.split()
        self.assertEqual(left, [], "curl was left behind")


    def test_chunked_trailers_are_not_body(self):
        """Over https:// too, a chunked answer's trailers are headers, never part of the body."""
        def trailed(c):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nTrailer: X-Sum\r\n\r\n"
                      b"5\r\nhello\r\n6\r\n world\r\n0\r\nX-Sum: 42\r\n\r\n")
        port, _ = self.serve(trailed, tls=self.tls)
        self.assertEqual(self.bounded(f"cu.cat({self.raw_url(port, 'https')})"), "hello world")

    def test_ambiguous_framing_is_refused_over_https_too(self):
        def both(c):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Length: 3\r\n\r\n"
                      b"5\r\nhello\r\n0\r\n\r\n")
        port, _ = self.serve(both, tls=self.tls)
        v = self.bounded(f"cu.cat({self.raw_url(port, 'https')})")
        self.assertIsInstance(v, Fault)
        self.assertIn("both", str(v))


class HostileHttpsCapped(HostileHttps):
    def setUp(self):
        super().setUp()
        self.http.close()
        self.http.proc.stdout.close()
        self.http = ProcessProvider([BIN, "--timeout", "2", "--max-time", "3", "--cacert", self.tls[0]],
                                    stderr=self.errlog)
        self.rt = lisse.Runtime(modules=lisse.DictLoader({"iface": lib("interfaces.lis"), "cu": lib("cu.lis")}))
        self.rt.register(self.http)

    def test_a_dripping_https_body_is_bounded_by_max_time(self):
        port, _ = self.serve(dripping_body, tls=self.tls)
        v = self.bounded(f"http.get({{of: {self.raw_url(port, 'https')}}})", secs=12)
        self.assertIsInstance(v, Fault)
        self.assertIn("max-time", str(v))


def own_addresses():
    """This machine's own non-loopback IPv4 addresses (from `ip`), or []."""
    if shutil.which("ip") is None:
        return []
    out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True).stdout
    addrs = [l.split()[3].split("/")[0] for l in out.splitlines() if len(l.split()) > 3]
    return [a for a in addrs if not a.startswith("127.")]


class OwnAddresses(HttpCase):
    def test_every_own_address_is_loopback_whatever_its_class(self):
        """A private (10/8, 192.168/16, 100.64/10...) address of this machine reaches its services as 127.0.0.1
        does: a policy refusing loopback must refuse it (and its IPv4-mapped form), and nothing is sent there."""
        addrs = own_addresses()
        if not addrs:
            self.skipTest("no non-loopback address on this machine")
        pol = ('r => if all(r.resources, x => x.type == "Url" || (x.type == "Address" '
               '&& !(starts_with(x.ref, "loopback/")))) then auth.allow else auth.deny')
        for a in addrs:
            s, port, hits = raw_server(lambda c: c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"),
                                       host=a)
            self.addCleanup(s.close)
            for host in (a, f"[::ffff:{a}]"):
                e = self.fault(f'cu.cat(ref("Url", {lisse_str(f"http://{host}:{port}/")}))', pol)
                self.assertEqual(e.code, "denied", host)
            self.assertEqual(hits, [], a)
            # allowed, it is reached: what refused it was its class, not the address being unreachable
            self.assertEqual(self.go(f'cu.cat(ref("Url", {lisse_str(f"http://{a}:{port}/")}))'), "hi")


NONLOCAL = "ip link set lo up 2>/dev/null; echo 1 > /proc/sys/net/ipv4/ip_nonlocal_bind && exec \"$@\""


def can_nonlocal():
    if shutil.which("unshare") is None:
        return False
    r = subprocess.run(["unshare", "-rn", "sh", "-c", NONLOCAL, "sh", "true"], capture_output=True)
    return r.returncode == 0


class NonlocalBind(HttpCase):
    """With net.ipv4.ip_nonlocal_bind=1 every address can be bound, so every address looks like this machine's own.
    Run in a user and network namespace (no root needed) where it is set."""

    def setUp(self):
        if not can_nonlocal():
            self.skipTest("no unprivileged user and network namespaces")
        super().setUp()
        self.http.close()
        self.http.proc.stdout.close()
        self.http = ProcessProvider(["unshare", "-rn", "sh", "-c", NONLOCAL, "sh", BIN, "--timeout", "2"],
                                    stderr=self.errlog)
        self.rt = lisse.Runtime(modules=lisse.DictLoader({"iface": lib("interfaces.lis"), "cu": lib("cu.lis")}))
        self.rt.register(self.http)

    def test_relabelling_own_addresses_only_adds_checks(self):
        loopback_only = prefix_policy("http://")
        for host in ("169.254.169.254", "10.1.2.3", "8.8.8.8", "[fd00::1]"):
            with self.subTest(host):
                e = self.fault(f'cu.cat(ref("Url", {lisse_str(f"http://{host}/")}))', loopback_only)
                self.assertEqual(e.code, "denied", e.message)
        self.assertEqual(self.connects(), [])
        # the address's own class and loopback were both asked: allowing both lets it through (then unreachable)
        both = prefix_policy("http://", address="")
        e = self.fault(f'cu.cat(ref("Url", "http://169.254.169.254/"))', both)
        self.assertNotEqual(e.code, "denied", e.message)


class Cancel(HttpCase):
    """A cancelled request (async.timeout) ends in the provider at once, whatever it waits for (the head, the body,
    a chunk, curl): the host never has to stop it after cancel_grace, and the next call is served. (It used to ignore
    the cancel: a server slower than cancel_grace got cu-http stopped, and every later http call failed.)"""
    serve, raw_url = Hostile.serve, Hostile.raw_url
    extra_args = []
    tls = None

    def setUp(self):
        super().setUp()
        self.http.close()
        self.http.proc.stdout.close()
        # a short grace: the old provider, waiting 4 s on the server, is stopped past it
        self.http = ProcessProvider([BIN, "--timeout", "10"] + self.extra_args, stderr=self.errlog, cancel_grace=1.0)
        self.rt = lisse.Runtime(modules=lisse.DictLoader({"iface": lib("interfaces.lis"), "cu": lib("cu.lis")}))
        self.rt.register(self.http)

    def cancelled_then_served(self, call, base=None):
        import asyncio
        m = self.rt.run(f"attempt(async.timeout({call}, 0.3))")
        t = time.monotonic()
        v = asyncio.run(self.rt.execute_async(m, context=self.ctx("auth.allow_all")))
        self.assertEqual((v.tag, v.value["code"]), ("err", "timeout"))
        self.assertLess(time.monotonic() - t, 1.5)
        t = time.monotonic()
        u = f'ref("Url", {lisse_str((base or self.base) + "/hello.txt")})'
        self.assertEqual(self.go(f"cu.cat({u})").encode(), HELLO)    # (behind the cancelled request, if still busy)
        self.assertLess(time.monotonic() - t, 0.9, "the cancelled request held the provider")
        self.assertIsNone(self.http.proc.poll(), "the provider was stopped")

    def stalled(self, head):
        """A raw server that sends `head` (and maybe some body), then nothing for 4 s."""
        def h(c):
            c.sendall(head)
            time.sleep(4)
        port, _ = self.serve(h, **({"tls": self.tls} if self.tls else {}))
        return port

    def test_a_cancelled_wait_for_the_head(self):
        port = self.stalled(b"")
        self.cancelled_then_served(f"http.get({{of: {self.raw_url(port)}}})")

    def test_a_cancelled_wait_for_the_body(self):
        port = self.stalled(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\nonly a few")
        self.cancelled_then_served(f"cu.cat({self.raw_url(port)})")

    def test_a_cancelled_wait_for_a_chunk(self):
        port = self.stalled(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n")
        self.cancelled_then_served(f'http.digest({{of: {self.raw_url(port)}, algorithm: "sha256"}})')


class CancelHttps(Cancel):
    """The same through curl: its output is read in slices, and curl is stopped on a cancel."""

    def setUp(self):
        d = tempfile.mkdtemp(prefix="cu-https-")
        self.addCleanup(shutil.rmtree, d)
        self.tls = make_cert(d)
        if self.tls is None or shutil.which("curl") is None:
            self.skipTest("openssl or curl not available")
        self.extra_args = ["--cacert", self.tls[0]]
        super().setUp()

    def cancelled_then_served(self, call, base=None):
        srv = Server(tls=self.tls)
        self.addCleanup(srv.close)
        super().cancelled_then_served(call.replace('"http://', '"https://'), base=f"https://127.0.0.1:{srv.port}")
        left = subprocess.run(["ps", "--ppid", str(self.http.proc.pid), "-o", "pid="],
                              capture_output=True, text=True).stdout.split()
        self.assertEqual(left, [], "curl was left behind")


if __name__ == "__main__":
    unittest.main()
