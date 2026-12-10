"""The functional API: one endpoint, POST /, runs a client's computation under the context the server gave it.

    python3 examples/notes/server.py [REPO]     (serves the notes, and the git repository REPO if given)

The request body is a program, {"lisse": 1, "expr": AST}: data that carries no authority. Who the client is comes
from its token; what it may do, step by step, from the policy the server attached to it (policies.lis).
"""
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(os.path.dirname(HERE)), HERE]
import lisse                    # noqa: E402
import git                      # noqa: E402
import notes                    # noqa: E402

LIMIT = {"deadline": float("inf")}      # one request at a time: its time limit, checked while Lisse runs


def poll():
    if time.monotonic() > LIMIT["deadline"]:
        raise lisse.Fault("cancelled", "the request took too long")


def app(rt, contexts, log=print):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10                    # seconds a client may take to send its request

        def do_POST(self):
            ctx = contexts.get(self.headers.get("Authorization", ""))
            size = self.headers.get("Content-Length", "")
            if ctx is None or not size.isdigit() or int(size) > 65536:
                return self.reply(401 if ctx is None else 413, {"error": "refused"})
            size = int(size)
            LIMIT["deadline"] = time.monotonic() + 5
            try:
                m = rt.evaluate_program(json.loads(self.rfile.read(size)))     # pure: performs nothing yet
                log(f"{ctx.principal} runs a computation that starts with {rt.inspect(m)['known']}")
                self.reply(200, {"result": rt.encode(rt.execute(m, context=ctx, max_effects=1000))})
            except lisse.Fault as f:      # a provider's own failure text stays on the server
                message = "the operation failed" if f.code in ("failed", "internal") else f.message
                self.reply(200, {"fault": {"code": f.code, "message": message}})
            except ValueError:
                self.reply(400, {"error": "not JSON"})
            finally:
                LIMIT["deadline"] = float("inf")

        def reply(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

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
    HTTPServer(("127.0.0.1", 8765), app(rt, contexts)).serve_forever()


if __name__ == "__main__":
    main()
