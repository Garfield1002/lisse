"""A protocol-version-1 provider for tests/test_protocol_v1.py: nested calls back into the host, host streams as
arguments and results, a lazily pulled host stream, cells, parents, runtime resources, provider authority.

    python3 v1prov.py NAMESPACE [concurrent]
"""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from lisse import Provider, RefValue, Reader, Writer, END, Cell                      # noqa: E402
from lisse.sdk import serve                                                           # noqa: E402
from lisse.values import Fault                                                        # noqa: E402

ns = sys.argv[1] if len(sys.argv) > 1 else "v1"
p = Provider("org.test." + ns, namespace=ns)
p.concurrent = len(sys.argv) > 2 and sys.argv[2] == "concurrent"


def T(name):
    """Type names: the plain ones for namespace v1, prefixed for other instances (types are global)."""
    return name if ns == "v1" else f"{ns}_{name}"


# a tree of Nodes: "a/b/c" has parent "a/b", "a" has none
def canon_node(i):
    if not isinstance(i, str) or ".." in i.split("/"):
        raise ValueError("bad node")
    return "/".join(x for x in i.split("/") if x)


p.resource_type(T("Node"), canonicalize=canon_node,
                parent=lambda i: RefValue(T("Node"), i.rsplit("/", 1)[0]) if "/" in i else None)

# a converted view of anything Readable: Upper {of: r}
p.resource_type(T("Upper"), canonicalize=lambda i: i)
p.conversion(T("Upper"), "std.content:Readable")


@p.effect(input="{of: Ref<" + T("Upper") + ">}", output="Str", authorization={"action": "content.read", "target": "of"})
def upper_get(ctx, of):
    return ctx.call("std.content:Readable", of.ref["of"], "get").upper()


p.implements(T("Upper"), "std.content:Readable", {"get": "upper_get"})


@p.effect(input="{of: Ref<" + T("Node") + ">}", output="Str", authorization={"action": "content.read", "target": "of"})
def node_get(ctx, of):
    return "node " + of.ref


p.implements(T("Node"), "std.content:Readable", {"get": "node_get"})

# jobs: runtime resources
JOBS = {}
RELEASED = []
p.resource_type(T("Job"), runtime=True, release=lambda i: RELEASED.append(i))


@p.effect(input="{}", output="Ref<" + T("Job") + ">", authorization={"action": "job.start"})
def start(ctx):
    n = len(JOBS) + 1
    JOBS[n] = "running"
    return RefValue(T("Job"), n)


@p.effect(input="{of: Ref<" + T("Job") + ">}", output="Str", authorization={"action": "job.read", "target": "of"})
def job(ctx, of):
    return JOBS.get(of.ref, "?")


@p.effect(input="{}", output="List<Any>", authorization={"action": "job.read"})
def released(ctx):
    return list(RELEASED)


# host streams --------------------------------------------------------------------------------------------------

@p.effect(input="{src: Any}", output="Int", authorization={"action": "stream.use"})
def count(ctx, src):
    n = 0
    while True:
        x = ctx.read(src)
        if x is END:
            return n
        n += len(x)


@p.effect(input="{src: Any}", output="Any", authorization={"action": "stream.use"})
def hand_back(ctx, src):
    return src


@p.effect(input="{src: Any, dst: Any}", output="Int", authorization={"action": "stream.use"})
def pipe(ctx, src, dst):
    return ctx.pipe(src, dst)


class Upper(Reader):
    """Pulls the host stream lazily: each read of this stream is a request of its own, during which it reads the
    host stream (its calls carry the request being served)."""

    def __init__(self, ctx, src):
        self.ctx, self.src = ctx, src

    def read(self):
        x = self.ctx.read(self.src)
        return END if x is END else bytes(x).upper()


@p.effect(input="{src: Any}", output="Any", authorization={"action": "stream.use"})
def upper_stream(ctx, src):
    return Upper(ctx, src)


# nested calls -----------------------------------------------------------------------------------------------------

@p.effect(input="{operation: Str, args: Any, authority?: Any}", output="Any", authorization={"action": "nested"})
def call(ctx, operation, args, authority="caller"):
    return ctx.invoke(operation, args, authority)


@p.effect(input="{n: Int}", output="Int", authorization={"action": "nested"})
def depth(ctx, n):
    """Calls itself n times: reentrant (needs a concurrent provider)."""
    return 0 if n == 0 else 1 + ctx.invoke(ns + ".depth", {"n": n - 1})


@p.effect(input="{seconds: Num}", output="Str", authorization={"action": "nested"})
def sleep(ctx, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ctx.cancelled:
            raise Fault("cancelled", "stopped")
        time.sleep(0.01)
    return "slept"


@p.effect(input="{of: Ref<" + T("Node") + ">}", output="List<Bool>", authorization={"action": "walk", "target": "of"})
def walk(ctx, of):
    """A secondary access: the target's children, each asked of the host with via."""
    return [ctx.allows("content.read", RefValue(T("Node"), of.ref + "/" + k), via=[of]) for k in ("pub", "secret")]


# cells --------------------------------------------------------------------------------------------------------------

@p.effect(input="{n: Int}", output="Any", authorization={"action": "watch"})
def counter(ctx, n):
    cell = Cell(0)

    def tick():
        for i in range(1, n + 1):
            time.sleep(0.02)
            cell.publish(i)
    threading.Thread(target=tick, daemon=True).start()
    return cell


serve(p)
