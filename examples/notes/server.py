"""The functional API: one endpoint, POST /, runs a client's computation under the context the server gave it.

    python3 examples/notes/server.py [REPO]     (serves the notes, and the git repository REPO if given)

The request body is a program, {"lisse": 1, "expr": AST}: data that carries no authority. Who the client is comes
from its token; what it may do, step by step, from the policy the server attached to it (policies.lis).
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
import lisse                    # noqa: E402
import git                      # noqa: E402
import notes                    # noqa: E402

LIMIT = threading.local()               # requests run in parallel (a runtime is thread-safe), each with a time
                                        # limit of its own, checked while Lisse runs on the request's thread


def poll():
    if time.monotonic() > getattr(LIMIT, "deadline", float("inf")):
        raise lisse.Fault("cancelled", "the request took too long")


def app(rt, contexts, log=print):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10                    # seconds a client may take to send its request

        def do_POST(self):
            ctx = contexts.get(self.headers.get("Authorization", ""))
            size = self.headers.get("Content-Length", "")
            if ctx is None or not (size.isascii() and size.isdigit()) or int(size) > 65536:
                return self.reply(401 if ctx is None else 413, {"error": "refused"})
            body = self.read_body(int(size))
            if body is None:
                return self.reply(408, {"error": "too slow"})
            LIMIT.deadline = time.monotonic() + 5
            try:
                m = rt.evaluate_program(json.loads(body))     # pure: performs nothing yet
                log(f"{ctx.principal} runs a computation that starts with {rt.inspect(m)['known']}")
                self.reply(200, {"result": rt.encode(rt.execute(m, context=ctx, max_effects=1000))})
            except lisse.Fault as f:      # a provider's own failure text stays on the server
                message = "the operation failed" if f.code in ("failed", "internal") else f.message
                self.reply(200, {"fault": {"code": f.code, "message": message}})
            except ValueError:
                self.reply(400, {"error": "not JSON"})
            finally:
                LIMIT.deadline = float("inf")

        def read_body(self, size):
            """The body, or None if the client takes more than 10 s in all to send it."""
            body, end = b"", time.monotonic() + 10
            while len(body) < size and time.monotonic() < end:
                chunk = self.rfile.read1(size - len(body))
                if not chunk:
                    break
                body += chunk
            return body if len(body) == size else None

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except ConnectionError:         # the client left before the answer: nothing to tell it
                pass

        def log_message(self, *args):
            pass
    return Handler


def runtime(repo=None, audit=None):
    """The notes app, the git plugin over repo (if any), the tags module and the policies, in one runtime."""
    audit = [] if audit is None else audit
    rt = lisse.Runtime(poll=poll, modules=lisse.DirectoryLoader(HERE))
    rt.register(notes.provider(notes.sample(), audit))
    if repo:
        rt.register(git.provider(repo, audit))
    return rt


def main():
    rt = runtime(sys.argv[1] if len(sys.argv) > 1 else None)
    contexts = {"Bearer alice-secret": rt.create_context("alice", "policies.client")}
    ThreadingHTTPServer(("127.0.0.1", 8765), app(rt, contexts)).serve_forever()


if __name__ == "__main__":
    main()
