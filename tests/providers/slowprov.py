"""A provider whose operations take time, for asynchronous executions and cancellation (docs/PROTOCOL.md
"Cancellation"). argv: LOG (one line per event: "done wait", "cancelled wait", ...), and a namespace (default slow).

wait({seconds}) waits, watching ctx.cancelled; stubborn({seconds}) waits and ignores a cancel; ticks({seconds}) is a
reader whose every read waits (watching the cancel); search({query}) is a domain operation asking allows after a
short wait; read_doc({of}) reads a Doc (a canonicalized type; it implements x:Readable's read); shout(s) is a pure function; sink() a writer that logs
what it commits or aborts (a write of "bad" fails); slow_sink() a sink whose abort takes 1.5 s."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import lisse
from lisse.extension import Provider, Reader, Writer
from lisse.host import RefValue
from lisse.sdk import serve

log = open(sys.argv[1], "a", buffering=1)
ns = sys.argv[2] if len(sys.argv) > 2 else "slow"
p = Provider("org.example." + ns, namespace=ns)
DOC = "Doc" if ns == "slow" else ns.capitalize() + "Doc"
p.resource_type(DOC, canonicalize=lambda ref: ref.strip("/"))


def nap(ctx, seconds, what):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if getattr(ctx, "cancelled", False):          # (an older SDK has no cancel)
            log.write(f"cancelled {what}\n")
            raise lisse.Fault("cancelled", "cancelled")
        time.sleep(0.01)


@p.effect(input="{seconds: Num}", output="Str", authorization={"action": "r"})
def wait(ctx, seconds):
    nap(ctx, seconds, "wait")
    log.write("done wait\n")
    return "waited"


@p.effect(input="{seconds: Num}", output="Str", authorization={"action": "r"})
def stubborn(ctx, seconds):
    time.sleep(seconds)
    log.write("done stubborn\n")
    return "waited"


class Ticks(Reader):
    def __init__(self, ctx, seconds):
        self.ctx, self.seconds, self.n = ctx, seconds, 0

    def read(self):
        nap(self.ctx, self.seconds, "read")
        self.n += 1
        return self.n

    def close(self):
        log.write("closed ticks\n")


@p.effect(input="{seconds: Num}", output="Any", authorization={"action": "r"})
def ticks(ctx, seconds):
    return Ticks(ctx, seconds)


@p.effect(input="{query: Str}", output="List<Str>", authorization={"action": "search"}, domain=True)
def search(ctx, query):
    time.sleep(0.2)
    names = ["a", "b", "secret"]
    ok = ctx.allows_each("content.read", DOC, names)
    return [n for n, y in zip(names, ok) if y and ctx.allows("content.read", RefValue(DOC, n))]


@p.effect(input="{of: Ref<%s>}" % DOC, output="Str", authorization={"action": "content.read", "target": "of"})
def read_doc(ctx, of):
    return "text of " + of.ref


p.implements(DOC, "x:Readable", {"read": "read_doc"})


@p.pure(input="{s: Str}", output="Str")
def shout(s):
    return s.upper()


class Sink(Writer):
    def __init__(self):
        self.got = []

    def write(self, x):
        if x == "bad":
            raise lisse.Fault("failed", "disk full")
        self.got.append(x)

    def close(self):
        log.write(f"commit {self.got}\n")

    def abort(self):
        log.write("abort\n")


@p.effect(output="Any", authorization={"action": "w"})
def sink(ctx):
    return Sink()


class SlowSink(Sink):
    def abort(self):
        time.sleep(1.5)
        log.write("slow abort\n")


@p.effect(output="Any", authorization={"action": "w"})
def slow_sink(ctx):
    return SlowSink()


serve(p)
