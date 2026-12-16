"""The provider protocol (spec/extension.md §8, docs/PROTOCOL.md): a provider in another process, in any language,
speaks JSON lines on its stdin/stdout, with raw binary frames for bulk data.

    ProcessProvider(["./notes-provider"])     # the host side: a Provider whose operations are remote
    serve(provider)                           # the provider side, for a Python Provider run as a process

Messages (one JSON object per line, UTF-8):

    host -> provider   {"id": n, "method": "describe"}
                       {"id": n, "method": "invoke", "operation": local name, "args": {...}, "principal": str|null}
                       {"id": n, "method": "canonicalize", "type": T, "ref": id}
                       {"id": n, "method": "read" | "write" | "close" | "abort", "stream": s [, "item": v]}
                       {"id": n, "method": "write", "stream": s, "bytes": k} followed by k raw bytes
                                                                    (binary data, to a provider whose manifest says
                                                                     "write_frames": true)
                       {"reply": k, "result": v}                    (an answer to the provider's call k)
                       {"cancel": n}                                (give up request n, if it is the one being
                                                                     served; to a provider whose manifest says
                                                                     "cancel": true)
    provider -> host   {"id": n, "result": v}  |  {"id": n, "error": {"code": c, "message": m}}
                       {"id": n, "stream": s, "direction": "reader"|"writer"}   (the result is a live stream)
                       {"id": n, "item": v}  |  {"id": n, "end": true}   (a read)
                       {"id": n, "bytes": k} followed by k raw bytes  (a read giving binary data)
                       {"call": k, "method": "allows", "action": a, "ref": {"type": T, "ref": id}}
                       {"call": k, "method": "allows_each", "action": a, "type": T, "refs": [id, ...]}
                                                                    (answered with one Bool per id)

Values cross as JSON, with references as {"$ref": {"type": T, "ref": id}} and binary items as byte frames (or
{"$bytes": base64} inside JSON). A provider runs one request at a time; it may call back (`allows`) while serving
an invocation. Its stderr is passed through. Under execute_async the host's exchanges run on a worker thread per
provider (the event loop keeps going), and a cancelled task cancels its request (docs/PROTOCOL.md "Cancellation").
"""

import asyncio
import base64
import collections
import concurrent.futures
import contextvars
import inspect
import io
import json
import queue
import subprocess
import sys
import threading
import time

from .values import Fault, Tagged
from .extension import Provider, Reader, Writer, END, Bytes, Cell, ASYNC_EXECUTION, composite_decl


# ------------------------------------------------------------------------------------------- value conversion

def to_wire(v, enc=None):
    """A value in the protocol's JSON. enc(handle) -> its number, for host handles given to a provider (a live
    stream, a stream dictionary, a watch): {"$stream": n} / {"$watch": n} (spec/composition.md §3)."""
    from .host import RefValue
    from .extension import StreamHandle, Watch
    if enc is not None:
        if type(v) is dict and isinstance(v.get("handle"), StreamHandle):
            return {"$stream": enc(v["handle"])}
        if isinstance(v, StreamHandle):
            return {"$stream": enc(v)}
        if isinstance(v, Watch):
            return {"$watch": enc(v)}
    if isinstance(v, RefValue):
        return {"$ref": {"ref": to_wire(v.ref), "type": v.type}}
    if isinstance(v, (bytes, bytearray)):
        return {"$bytes": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, Bytes):
        return {"$bytes": base64.b64encode(v.data).decode()}
    if isinstance(v, Tagged):
        return {"$tag": v.tag, "value": to_wire(v.value, enc)} if v.has_value else {"$tag": v.tag}
    if isinstance(v, dict):
        out = {k: to_wire(x, enc) for k, x in v.items()}
        # a record whose keys look like markers is escaped, so it never reads as a reference, bytes or a tag
        return {"$record": out} if any(isinstance(k, str) and k.startswith("$") for k in v) else out
    if isinstance(v, (list, tuple)):
        return [to_wire(x, enc) for x in v]
    return v


def from_wire(v, dec=None):
    """to_wire's inverse; dec(kind, n) gives the host handle a provider names ({"$stream": n}, {"$watch": n})."""
    from .host import RefValue
    if isinstance(v, dict):
        if len(v) == 1 and "$record" in v and isinstance(v["$record"], dict):
            return {k: from_wire(x, dec) for k, x in v["$record"].items()}
        if dec is not None and len(v) == 1 and ("$stream" in v or "$watch" in v):
            kind = "stream" if "$stream" in v else "watch"
            return dec(kind, v["$" + kind])
        if len(v) == 1 and "$ref" in v and isinstance(v["$ref"], dict):
            r = v["$ref"]
            if isinstance(r.get("type"), str) and r["type"] and "ref" in r:
                return RefValue(r["type"], from_wire(r["ref"]))
        if len(v) == 1 and "$bytes" in v and isinstance(v["$bytes"], str):
            try:
                return Bytes(base64.b64decode(v["$bytes"], validate=True))
            except ValueError:
                raise Fault("contract", "a provider sent malformed base64") from None
        if "$tag" in v and isinstance(v["$tag"], str) and v["$tag"] and set(v) <= {"$tag", "value"}:
            return Tagged(v["$tag"], from_wire(v["value"], dec)) if "value" in v else Tagged(v["$tag"])
        return {k: from_wire(x, dec) for k, x in v.items()}
    if isinstance(v, list):
        return [from_wire(x, dec) for x in v]
    return v


class _WireHandles:
    """The host handles an execution gave one provider process, numbered for the wire (spec/composition.md §3):
    visible to that provider for that execution only."""

    def __init__(self):
        self.by_n, self.by_id, self.n = {}, {}, 0

    def enc(self, h):
        k = id(h)
        if k not in self.by_id:
            self.n += 1
            self.by_id[k], self.by_n[self.n] = self.n, h
        return self.by_id[k]

    def dec(self, kind, n):
        from .extension import StreamHandle, Watch
        h = self.by_n.get(n) if type(n) is int else None
        if h is None or not isinstance(h, StreamHandle if kind == "stream" else Watch):
            raise Fault("closed", f"no {kind} {n!r} was given to this provider")
        return h


def _handles(ectx, pid):
    """The wire numbering of host handles for ectx's execution and provider pid."""
    ex = getattr(ectx, "_exec", None)
    if ex is None:
        return None
    w = ex.wire.get(pid)
    if w is None:
        w = ex.wire[pid] = _WireHandles()
    return w


# ---------------------------------------------------------------------------------------------- host side

WIRE_DEPTH_MAX = 500        # nesting a message may have (the Rust SDK parses up to 512 levels)
FRAME_CHUNK = 1 << 20       # a byte frame is read in pieces of at most this: memory grows only as bytes arrive
FRAME_MAX = 1 << 30         # the longest byte frame a host reads (longer: the connection is out of step)
LINE_MAX = 1 << 26          # the longest message line a host reads, newline included (longer: out of step)


def _readline(f, who):
    """One message line, read without ever holding more than LINE_MAX bytes of it."""
    line = f.readline(LINE_MAX + 1)
    if len(line) > LINE_MAX:
        raise Fault("failed", f"provider {who} sent a message line longer than {LINE_MAX} bytes")
    return line

# A connection is used by one thread at a time (its holder). An exchange run for an asynchronous execution runs on
# the provider's worker thread, and the callbacks it gets (allows) are answered on the thread of the event loop that
# asked (the Lisse machine and the policies run there, never on two threads at once): they are posted to that
# thread's mailbox. A thread waiting for a busy connection answers its own mail meanwhile, so an event loop blocked
# on a provider's synchronous call (a pure function) can't deadlock with that provider's worker waiting for it.
_CV = threading.Condition()
_MAIL = {}                  # thread ident -> deque of _Mail to be answered on that thread


def _refusal(fatal, message):
    """A call to a provider refused because of when it was made (the provider busy with another request, a callback
    being answered), not because of what it asked. For a pure function it is the fatal `internal`, which neither
    `attempt` nor a policy can catch (a policy's fatal fault stops the execution): whether it happens depends on
    other executions (another client keeping the provider busy), so as a catchable value it would let one client
    steer another's program or policy (`attempt(() => p.check(x))` failing open). It is marked as Lisse's own, so
    no host-fault rewriting makes it catchable again."""
    if not fatal:
        return Fault("failed", message)
    f = Fault("internal", message)
    f.lisse_own = True
    return f


class _Mail:
    def __init__(self, fn):
        self.fn, self.done, self.taken = fn, threading.Event(), False
        self.result = self.error = None

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as e:
            self.error = e
        self.done.set()


def _take_mail(me):
    """(under _CV) the next unanswered callback posted for thread `me`, claimed, or None."""
    box = _MAIL.get(me)
    while box:
        m = box.popleft()
        if not m.taken:
            m.taken = True
            if not box:
                del _MAIL[me]
            return m
    _MAIL.pop(me, None)
    return None


def _serve_mail(me):
    """On thread `me` (its event loop): answer the callbacks posted for it."""
    if threading.get_ident() != me:
        return
    while True:
        with _CV:
            m = _take_mail(me)
        if m is None:
            return
        m.run()


def _settle(fut, outcome):
    if not fut.done():
        fut.set_result(outcome)


class _Unsent(Exception):
    """A request cancelled before it was sent."""


class _Job:
    """A request for the provider's worker thread: from an asynchronous execution (answered through `fut` on `loop`,
    its callbacks answered on `owner`, the loop's thread), or a release nobody waits for."""

    def __init__(self, msg, raw=None, ectx=None, end=None, owner=None, loop=None, fut=None):
        self.msg, self.raw, self.ectx, self.end = msg, raw, ectx, end
        self.owner, self.loop, self.fut = owner, loop, fut
        self.state, self.rid, self.cancelled, self.answered, self.outcome = "queued", None, False, False, None
        self.released = False       # what a cancelled answer held was released already


def _depth_ok(v, limit=WIRE_DEPTH_MAX):
    work = [(v, 1)]
    while work:
        x, d = work.pop()
        if isinstance(x, dict):
            if d > limit:
                return False
            work.extend((y, d + 1) for y in x.values())
        elif isinstance(x, (list, tuple)):
            if d > limit:
                return False
            work.extend((y, d + 1) for y in x)
    return True


class ProcessProvider(Provider):
    """A provider running as a process: described by its `describe` answer, its operations forwarded over the
    protocol. Trusted like any installed provider (the administrator chose to run it).

    Under `execute_async`, invocations, stream requests and the canonicalization of an invocation's targets run on a
    worker thread (the event loop, its timers and other tasks keep going), one at a time and in order; a task
    cancelled while waiting sends the provider `cancel`. Pure functions (and a canonicalization asked synchronously,
    by `EffectContext.allows`) stay synchronous: they run on the event loop's thread if the provider is free, and
    are refused rather than wait for it (a pure function: the fatal `internal`; a canonicalization: refused)."""

    def __init__(self, argv, stderr=None, env=None, cancel_grace=5.0):
        """argv: the provider's command line (an argument array, never a shell string). stderr: where its stderr
        goes (default: this process's). env: its environment (a dict; default: this process's, all of it: a
        provider that runs programs or reads variables sees every secret the host has unless env says otherwise).
        cancel_grace: seconds a cancelled request may still take; past them the provider is stopped and the
        connection is out of step (None: wait for it however long it takes)."""
        if isinstance(argv, str):
            raise TypeError("argv is a list of arguments")
        if env is not None and not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                                  for k, v in env.items())):
            raise TypeError("env is a dict of str to str")
        if cancel_grace is not None and (isinstance(cancel_grace, bool) or not isinstance(cancel_grace, (int, float))
                                         or not cancel_grace >= 0):
            raise TypeError("cancel_grace is a number of seconds (or None)")
        self.cancel_grace = cancel_grace
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, bufsize=0,
                                     env=env)
        # its output, buffered: a raw pipe's readline reads one byte per system call (a 4 MB answer took 5 s)
        self._out = io.BufferedReader(self.proc.stdout, 1 << 16)
        self._holder = None                 # the thread using the connection (under _CV)
        self._wlock = threading.Lock()      # one writer at a time on its stdin (a cancel is sent mid-exchange)
        self._in_step = True
        self._broken = None                 # why the provider was stopped (it ignored a cancel)
        self._jobs = queue.SimpleQueue()
        self._worker = None
        self._pending = 0                   # jobs submitted to the worker and not finished (under _CV)
        # cancels: sent in order by one sender thread, overdue answers watched by one watchdog thread (both started
        # at the first cancel, ended by close)
        self._wd = threading.Condition()
        self._cancels = collections.deque()     # (job, rid) to send, in the order they were cancelled
        self._deadlines = collections.deque()   # (when, job, rid): a cancelled request must be answered by `when`
        self._watchers = None
        self._closed = False
        self.next_id = 0
        self.cancellable = False
        self._mux, self.concurrent, self.protocol = None, False, 0
        try:
            kind, man = self._call({"method": "describe"}, None)
            if kind != "result" or not isinstance(man, dict) or not isinstance(man.get("id"), str):
                raise ValueError("the provider's describe answer is not a manifest")
            super().__init__(man["id"], namespace=man.get("namespace"), version=man.get("version", "0"))
            self.write_frames = man.get("write_frames") is True      # it reads binary writes as raw byte frames
            self.cancellable = man.get("cancel") is True              # it reads {"cancel": id} while serving a request
            for op in man.get("operations", []):
                if op.get("kind", "effect") == "pure":
                    self.pures[op["name"]] = {"input": op.get("input", "{}"), "output": op.get("output", "Any"),
                                              "handler": self._pure_handler(op["name"]), "doc": op.get("doc", "")}
                else:
                    self.effects[op["name"]] = {"input": op.get("input", "{}"), "output": op.get("output", "Any"),
                                                "action": op.get("action", f"{self.id}/{op['name']}"),
                                                "targets": list(op.get("targets", [])), "domain": bool(op.get("domain")),
                                                "readonly": op.get("readonly") is True,
                                                "handler": self._effect_handler(op["name"]), "doc": op.get("doc", "")}
            for rt in man.get("resource_types", []):
                canon = self._canonicalizer(rt["name"]) if rt.get("canonicalize") else None
                ident = rt.get("identity", "location")
                self.resource_types[rt["name"]] = {
                    "canonicalize": canon, "interfaces": list(rt.get("interfaces", [])),
                    "parent": self._parent_fn(rt["name"]) if rt.get("parent") is True else None,
                    "runtime": rt.get("runtime") is True,
                    "release": self._release_fn(rt["name"]) if rt.get("runtime") is True else None,
                    "identity": ident if ident in ("location", "object", "content") else "location"}
            for im in man.get("implements", []):
                self.implementations.append((im["resource_type"], im["interface"], dict(im["operations"])))
            for c in man.get("conversions", []) or []:
                if isinstance(c, dict) and isinstance(c.get("to"), str) and isinstance(c.get("source"), str):
                    self.conversions.append({"to": c["to"], "source": c["source"]})
            # composites (docs/PROTOCOL.md, "Composites"): Lisse source the host runs itself, in its own environment
            for c in man.get("composites", []) or []:
                if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not c["name"] \
                        or not isinstance(c.get("source"), (str, list)):
                    raise ValueError("a manifest composite is {name, source, ...} (its source as Lisse text or its AST)")
                decl = {k: v for k, v in c.items() if k in ("source", "input", "output", "readonly", "action", "doc")}
                self._new(c["name"])
                self.composites[c["name"]] = composite_decl(self, c["name"], decl)
            for im in man.get("implements_any", []) or []:
                self.implementations_any.append((im["source"], im["interface"], dict(im["operations"])))
            # version 1 (docs/PROTOCOL.md): one connection demultiplexed by a reader thread; several requests at once
            # when the provider is concurrent
            self.protocol = man.get("protocol") if type(man.get("protocol")) is int else 0
            self.concurrent = self.protocol >= 1 and man.get("concurrent") is True
            self._mux = _Mux(self) if self.protocol >= 1 else None
        except BaseException as e:
            self.proc.kill()                    # never left running behind a failed start
            self.proc.wait()
            for f in (self.proc.stdin, self._out):
                try:
                    f.close()
                except (OSError, ValueError):
                    pass
            if isinstance(e, (KeyError, TypeError, AttributeError)):
                raise ValueError(f"the provider's manifest is malformed ({type(e).__name__}: {e})") from None
            raise

    # the connection ------------------------------------------------------------------------------------------
    def _name(self):
        return getattr(self, "id", "?")

    def _encode(self, msg):
        """A message's line. A value with no JSON form (a stream, a function passed to an `Any` argument), or nested
        deeper than a provider reads, is the caller's catchable fault, raised before anything is sent: the
        connection stays in step."""
        if not _depth_ok(msg):
            raise Fault("type", f"provider {self._name()}: a value nested more than {WIRE_DEPTH_MAX} levels deep "
                        "can't be sent to a provider process")
        try:
            return json.dumps(msg, ensure_ascii=False).encode() + b"\n"
        except (TypeError, ValueError, RecursionError) as e:
            raise Fault("type", f"provider {self._name()}: a value that can't be sent to a provider "
                        f"process ({e})") from None

    def _send(self, msg, raw=None):
        line = msg if isinstance(msg, bytes) else self._encode(msg)
        try:
            with self._wlock:
                self.proc.stdin.write(line)
                if raw is not None:
                    self.proc.stdin.write(raw)
                self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            raise Fault("failed", f"provider {self._name()} is gone") from None

    def _line(self):
        line = _readline(self._out, self._name())
        if not line:
            raise Fault("failed", f"provider {self._name()} closed its output")
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            raise Fault("failed", f"provider {self._name()} sent malformed JSON") from None
        if not isinstance(msg, dict):
            raise Fault("failed", "a provider message is a JSON object")
        return msg

    def _guard(self, fatal=False):
        """A request made while answering a provider's callback (a policy calling a provider's pure function, say)
        is refused (fault failed; fatal for a pure function: _refusal), never left to deadlock."""
        if self._mux is not None:
            if getattr(_CALLBACK, "depth", 0) or (not self.concurrent and self.id in _CHAIN.get()):
                raise _refusal(fatal, f"provider {self._name()} can't be called now: it is serving the request this "
                               "call is made for, one request at a time (a reentrant call needs a concurrent "
                               "provider), or a policy is deciding a provider's callback")
            return
        with _CV:
            mine = self._holder == threading.get_ident()
        if mine or getattr(_CALLBACK, "depth", 0):
            raise _refusal(fatal, f"provider {self._name()} can't be called while a provider's callback "
                           "is being answered (one request at a time; no waits across providers)")

    def _acquire(self):
        me = threading.get_ident()
        while True:
            with _CV:
                while True:
                    if self._holder is None:
                        self._holder = me
                        return
                    mail = _take_mail(me)
                    if mail is not None:
                        break
                    _CV.wait()
            mail.run()          # a callback for this thread (whose event loop is waiting here): answer it meanwhile

    def _call_now(self, msg, fatal=False):
        """A pure function's or a synchronous canonicalization's exchange, on the calling thread. Under execute_async
        this thread runs an event loop: it never waits for a busy connection (a request of an asynchronous execution
        running or queued, another thread's): the call is refused at once instead of holding the loop (its timers,
        its other tasks, the cancel of the request it would wait for) for as long as that request takes. fatal (a
        pure function): the refusal is the fatal `internal`, never a value (_refusal); else `failed` (a
        canonicalization, whose every failure is a refusal anyway)."""
        self._guard(fatal)
        if self._mux is not None:
            return self._mux.call_now(msg, fatal)
        if not ASYNC_EXECUTION.get():
            return self._call(msg, None)
        with _CV:
            if self._holder is not None or self._pending:
                raise _refusal(fatal, f"provider {self._name()} is busy with another request (under execute_async "
                               "a pure function or a synchronous canonicalization never waits for it)")
            self._holder = threading.get_ident()
        try:
            return self._call_locked(msg, lambda m: self._answer(m, None))
        finally:
            self._release_conn()

    def _try_acquire(self):
        with _CV:
            if self._holder is None:
                self._holder = threading.get_ident()
                return True
            return False

    def _release_conn(self):
        with _CV:
            self._holder = None
            _CV.notify_all()

    def _call(self, msg, ectx, raw=None):
        """Send a request and wait for its answer on this thread, answering the provider's calls (allows)
        meanwhile. One request at a time per connection."""
        if self._mux is not None:
            return self._mux.call(msg, ectx, raw)
        self._guard()
        self._acquire()
        try:
            return self._call_locked(msg, lambda m: self._answer(m, ectx), raw)
        finally:
            self._release_conn()

    def _call_locked(self, msg, answer, raw=None, job=None):
        if self._broken:
            raise Fault("failed", f"provider {self._name()} was stopped: {self._broken}")
        if not self._in_step:
            raise Fault("failed", f"provider {self._name()} is out of step with the host (an earlier exchange "
                        "broke off)")
        rid = self.next_id + 1
        line = self._encode(dict(msg, id=rid))      # before the exchange starts: unsendable is a plain fault
        self.next_id = rid
        if job is not None:
            with _CV:
                if job.cancelled:
                    raise _Unsent()
                job.rid = rid
        self._in_step = False
        try:
            return self._exchange(line, rid, answer, raw)
        finally:
            if job is not None:
                with _CV:
                    job.answered = True

    def _exchange(self, line, rid, answer, raw=None):
        pending = None
        self._send(line, raw)
        while True:
            m = self._line()
            if "call" in m:
                # always answer (a provider left without its reply would take the next request for it); after a
                # failure, every later callback of this request is refused and the failure raised at its end
                if pending is not None:
                    result = False
                else:
                    try:
                        result = answer(m)
                    except BaseException as ex:
                        pending, result = ex, False
                self._send({"reply": m["call"], "result": result})
                continue
            if m.get("id") != rid:
                raise Fault("failed", f"provider {self._name()} answered request {m.get('id')!r}, expected {rid}"
                            + (f" ({m['error'].get('message')})" if isinstance(m.get("error"), dict) else ""))
            if "bytes" in m and (type(m["bytes"]) is not int or m["bytes"] < 0):
                raise Fault("failed", "a byte frame's length is a non-negative int")
            if "bytes" in m and m["bytes"] > FRAME_MAX:
                raise Fault("failed", f"provider {self._name()} announced a byte frame of {m['bytes']} bytes (at "
                            f"most {FRAME_MAX})")
            data = self._read_exact(m["bytes"]) if "bytes" in m else None
            self._in_step = True                            # the exchange is complete: the next one may start
            if pending is not None:
                raise pending
            if "error" in m:
                e = m["error"] if isinstance(m["error"], dict) else {}
                code = e.get("code") if isinstance(e.get("code"), str) and e.get("code") else "failed"
                raise Fault(code, str(e.get("message", "")))
            if "bytes" in m:
                return ("bytes", data)
            if "stream" in m:
                return ("writer" if m.get("direction") == "writer" else "stream", m["stream"])
            if m.get("end") is True:
                return ("end", None)
            if "item" in m:
                return ("item", m["item"])
            return ("result", m.get("result"))

    def _read_exact(self, n):
        out = bytearray()
        while len(out) < n:
            # in pieces: a frame's announced length is the provider's word, memory grows only as bytes arrive
            chunk = self._out.read(min(n - len(out), FRAME_CHUNK))
            if not chunk:
                raise Fault("failed", "the provider's byte frame was cut short")
            out += chunk
        return bytes(out)

    def _answer(self, m, ectx):
        _CALLBACK.depth = getattr(_CALLBACK, "depth", 0) + 1
        try:
            return self._answer_now(m, ectx)
        finally:
            _CALLBACK.depth -= 1

    def _answer_now(self, m, ectx):
        from .host import RefValue
        auth = _authority_of(m)
        try:
            via = [from_wire(x) for x in (m.get("via") or [])]
        except Fault:
            via = None
        if via is not None and not all(isinstance(x, RefValue) for x in via):
            via = None
        if m.get("method") == "allows" and ectx is not None:
            r = m.get("ref") or {}
            if via is None or not (isinstance(r, dict) and isinstance(r.get("type"), str) and "ref" in r):
                return False
            try:
                rid = from_wire(r["ref"])
            except Fault:
                return False
            return bool(ectx.allows(str(m.get("action", "")), (r["type"], rid), via=via, authority=auth))
        if m.get("method") == "allows_each" and ectx is not None:
            t, refs = m.get("type"), m.get("refs")
            if via is None or not (isinstance(t, str) and isinstance(refs, list) and len(refs) <= ALLOWS_EACH_MAX):
                return False
            action = str(m.get("action", ""))
            out = []
            for x in refs:
                try:
                    rid = from_wire(x)
                except Fault:
                    out.append(False)
                    continue
                out.append(bool(ectx.allows(action, (t, rid), via=via, authority=auth)))   # a fatal fault stops it
            return out
        return None

    # asynchronous executions: the worker -----------------------------------------------------------------------
    def _req(self, msg, ectx, then, raw=None, end=None):
        """A request whose answer (kind, value) is given to then(): now, or, in an asynchronous execution, as an
        awaitable whose exchange runs on the worker thread (the event loop keeps going)."""
        if self._mux is not None:
            self._guard()
            if not ASYNC_EXECUTION.get():
                return then(self._mux.call(msg, ectx, raw, end))
            return self._mux.acall(msg, ectx, then, raw, end)
        if not ASYNC_EXECUTION.get():
            return then(self._call(msg, ectx, raw))
        self._guard()
        return self._acall(msg, ectx, then, raw, end)

    async def _acall(self, msg, ectx, then, raw, end):
        if self._mux is not None:
            return await self._mux.acall(msg, ectx, then, raw, end)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        job = _Job(msg, raw, ectx, end, threading.get_ident(), loop, fut)
        self._submit(job)
        try:
            ok, v = await fut
        except asyncio.CancelledError:
            self._cancel(job)
            raise
        if not ok:
            raise v
        return then(v)

    def _submit(self, job):
        with _CV:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, name=f"lisse-provider {self._name()}",
                                                daemon=True)
                self._worker.start()
            self._pending += 1
        self._jobs.put(job)

    def _work(self):
        while True:
            job = self._jobs.get()
            if job is None:
                return
            with _CV:
                if job.cancelled:
                    job.state = "done"
                    self._pending -= 1
                    continue
                job.state = "running"
            try:
                outcome = (True, self._run(job))
            except _Unsent:
                outcome = (False, Fault("cancelled", "the request was cancelled"))
            except BaseException as e:
                outcome = (False, e)
            with _CV:
                job.state, job.outcome = "done", outcome
                late = job.cancelled
                self._pending -= 1          # before the answer is delivered: the task it wakes sees the provider free
            if late:
                self._discard(job, outcome)
            elif job.fut is not None:
                try:
                    job.loop.call_soon_threadsafe(_settle, job.fut, outcome)
                except RuntimeError:            # its event loop is closed: nobody waits for it
                    self._discard(job, outcome)

    def _run(self, job):
        answer = (lambda m: self._ask_owner(job, m)) if job.owner is not None else (lambda m: self._answer(m, None))
        if job.end is not None and job.fut is not None:
            job.end._check()                    # abandoned while this request waited its turn
        self._acquire()
        r = None
        try:
            r = self._call_locked(job.msg, answer, job.raw, job)
            return r
        finally:
            try:
                with _CV:
                    cancelled = job.cancelled and job.rid is not None
                if cancelled:
                    self._after_cancel(job, r)
            finally:
                self._release_conn()

    def _ask_owner(self, job, m):
        """A callback of an asynchronous request: answered by the policies on the event loop's thread (false once
        the request is cancelled)."""
        if job.cancelled:
            return False
        mail = _Mail(lambda: self._answer(m, job.ectx))
        with _CV:
            _MAIL.setdefault(job.owner, collections.deque()).append(mail)
            _CV.notify_all()
        try:
            job.loop.call_soon_threadsafe(_serve_mail, job.owner)
        except RuntimeError:
            pass
        while not mail.done.wait(0.05):
            if job.cancelled or job.loop.is_closed():
                with _CV:
                    if not mail.taken:          # nobody is answering it: take it back
                        mail.taken = True
                        return False
        if mail.error is not None:
            raise mail.error
        return mail.result

    def _cancel(self, job):
        """The task waiting for `job` was cancelled (a timeout, a race, the execution's end)."""
        with _CV:
            if job.cancelled:
                return
            job.cancelled = True
            state, rid, answered, outcome = job.state, job.rid, job.answered, job.outcome
        if state == "done":
            self._discard(job, outcome)         # answered, but the task went before taking the answer
            return
        if state != "running" or rid is None or answered:
            return                              # not sent: never will be (the worker checks under _CV)
        if job.end is not None:                 # a stream with a cancelled request: abandoned from now on
            job.end.gone = "abandoned: a request on it was cancelled"
        self._queue_cancel(job, rid)

    def _queue_cancel(self, job, rid):
        """Send {"cancel": rid} (in order, by the sender thread) and stop the provider if it isn't answered within
        cancel_grace (the watchdog thread)."""
        if not self.cancellable and self.cancel_grace is None:
            return
        with self._wd:
            if self._closed:
                return
            if self._watchers is None:
                # one sender (cancels written in the order they were made, never racing each other) and one watchdog
                # per provider. Two threads: the sender can be stuck behind a full pipe (the worker writing a large
                # frame to a provider that doesn't read), and the watchdog must still stop that provider.
                self._watchers = [threading.Thread(target=f, name=f"lisse-provider {self._name()} {what}", daemon=True)
                                  for f, what in ((self._cancel_sender, "cancels"), (self._watchdog, "watchdog"))]
                for t in self._watchers:
                    t.start()
            if self.cancellable:
                self._cancels.append((job, rid))
            if self.cancel_grace is not None:
                self._deadlines.append((time.monotonic() + self.cancel_grace, job, rid))
            self._wd.notify_all()

    def _cancel_sender(self):
        while True:
            with self._wd:
                while not self._cancels and not self._closed:
                    self._wd.wait()
                if self._closed:
                    return
                job, rid = self._cancels.popleft()
            with _CV:
                stale = job.answered            # answered meanwhile: nothing to cancel
            if not stale:
                try:
                    self._send({"cancel": rid})
                except Fault:
                    pass

    def _watchdog(self):
        while True:
            with self._wd:
                while not self._deadlines and not self._closed:
                    self._wd.wait()
                if self._closed:
                    return
                when, job, rid = self._deadlines[0]
                with _CV:
                    answered = job.answered
                left = when - time.monotonic()
                if not answered and left > 0:
                    self._wd.wait(left)
                    continue
                self._deadlines.popleft()
            if not answered:
                self._stop(f"it didn't answer request {rid} within {self.cancel_grace} s of being cancelled")

    def _stop(self, reason):
        """Give the connection up: the process is killed (and reaped), every later request fails."""
        self._broken = reason
        try:
            self.proc.kill()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def _after_cancel(self, job, r):
        """(holding the connection) A cancelled request was answered or failed: a stream it made is released, a
        stream it used is abandoned (a reader closed, a writer aborted): the answer is never delivered."""
        job.released = True
        if job.end is not None:
            job.end.gone = "abandoned: a request on it was cancelled"
            self._release_now({"method": "abort" if isinstance(job.end, _RemoteWriter) else "close",
                               "stream": job.end.sid})
        if isinstance(r, tuple) and r[0] in ("stream", "writer"):
            self._release_now({"method": "abort" if r[0] == "writer" else "close", "stream": r[1]})

    def _discard(self, job, outcome):
        """An answer nobody will take: release what it holds."""
        if job.released:
            return
        job.released = True
        ok, r = outcome
        if job.end is not None:
            job.end.gone = "abandoned: a request on it was cancelled"
            self._release({"method": "abort" if isinstance(job.end, _RemoteWriter) else "close",
                           "stream": job.end.sid})
        if ok and isinstance(r, tuple) and r[0] in ("stream", "writer"):
            self._release({"method": "abort" if r[0] == "writer" else "close", "stream": r[1]})

    def _release_now(self, msg):
        try:
            self._call_locked(msg, lambda m: self._answer(m, None))
        except Fault:
            pass

    def _release(self, msg):
        """Close a reader or abort a writer (nothing to wait for): now if the connection is free and this thread runs
        no event loop, else queued for the worker (after what is running): a provider slow to close never holds an
        event loop (the end of execute_async releases its streams with ASYNC_EXECUTION unset)."""
        if self._mux is not None:
            return self._mux.release(msg)
        if not ASYNC_EXECUTION.get() and not _on_loop() and self._try_acquire():
            try:
                self._release_now(msg)
            finally:
                self._release_conn()
        elif ASYNC_EXECUTION.get() and _on_loop():
            # queued now (it runs whether or not anyone waits), and a future the program awaits: a later pure call
            # finds the provider free, not busy with the release
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            self._submit(_Job(msg, loop=loop, fut=fut))
            return fut
        else:
            self._submit(_Job(msg))
        return None

    # operations ------------------------------------------------------------------------------------------------
    def _effect_handler(self, name):
        def handler(ctx, **args):
            # host handles cross only to a version-1 provider (a version-0 one couldn't use them: refused, `type`)
            w = _handles(ctx, self.id) if self.protocol >= 1 else None

            def then(r):
                kind, v = r
                if kind == "stream":
                    return _RemoteReader(self, v, ctx)
                if kind == "writer":
                    return _RemoteWriter(self, v, ctx)
                if kind == "bytes":
                    return Bytes(v)
                if kind == "cell":
                    return v
                return from_wire(v, w.dec if w is not None else None)
            return self._req({"method": "invoke", "operation": name,
                              "args": to_wire(args, w.enc if w is not None else None),
                              "principal": ctx.principal}, ctx, then)
        return handler

    def _pure_handler(self, name):
        def handler(**args):
            kind, v = self._call_now({"method": "invoke", "operation": name, "args": to_wire(args),
                                      "principal": None}, fatal=True)
            return from_wire(v)
        return handler

    def _canonicalizer(self, rtype):
        def then(r):
            v = from_wire(r[1])
            if v is None:
                raise ValueError("no canonical identity")
            return v

        def canon(ref):
            msg = {"method": "canonicalize", "type": rtype, "ref": to_wire(ref)}
            return then(self._mux.pure(msg) if self._mux is not None else self._call_now(msg))

        async def acanon(ref):
            """canon, off the event loop (the runtime awaits it before deciding a request in execute_async)."""
            if self._mux is not None:
                return canon(ref)               # answered at once, whatever the provider is doing
            self._guard()
            return await self._acall({"method": "canonicalize", "type": rtype, "ref": to_wire(ref)}, None, then,
                                     None, None)
        canon.acanon = acanon
        return canon

    def _parent_fn(self, rtype):
        """The provider's parent function for a type (spec/composition.md §1.3): pure, like canonicalize."""
        from .host import RefValue

        def then(r):
            v = from_wire(r[1])
            if v is not None and not isinstance(v, RefValue):
                raise ValueError("a parent is a reference or null")
            return v

        def parent(ref):
            return then(self._mux.pure({"method": "parent", "type": rtype, "ref": to_wire(ref)}))
        return parent

    def _release_fn(self, rtype):
        """A runtime resource's lifetime ended: tell the provider (nothing to wait for)."""
        def release(ref):
            return self._release({"method": "release", "type": rtype, "ref": to_wire(ref)})
        return release

    # callbacks (version 1) ---------------------------------------------------------------------------------------
    def _dispatch(self, m, frame, ectx):
        """Answer a provider's call: (reply fields, raw frame or None), or an awaitable of it under execute_async.
        Every call is an invocation of the request's execution, decided by the host (spec/composition.md §3-4)."""
        from .host import RefValue
        method = m.get("method")
        if method in ("allows", "allows_each"):
            return {"result": self._answer(m, ectx)}, None
        if ectx is None:
            return _err(Fault("denied", f"{method}: no request to answer for")), None
        w = _handles(ectx, self.id)
        dec = w.dec

        def reply(v):
            if v is END:
                return {"end": True}, None
            if isinstance(v, Bytes):
                return {"bytes": len(v.data)}, v.data
            if isinstance(v, (bytes, bytearray)):
                return {"bytes": len(v)}, bytes(v)
            return {"result": to_wire(v, w.enc)}, None

        def ref_of(x):
            v = from_wire(x, dec)
            if not isinstance(v, RefValue):
                raise Fault("type", f"{method}: expected a reference")
            return v
        try:
            auth = _authority_of(m, dec)
            if method == "invoke":
                r = ectx.invoke(m.get("operation"), from_wire(m.get("args") or {}, dec), auth)
            elif method == "resolve":
                r = ectx.resolve(m.get("interface"), ref_of(m.get("ref")))
            elif method == "discover":
                r = ectx.discover(m.get("interface"), from_wire(m.get("args") or {}, dec))
            elif method == "convert":
                r = ectx.convert(ref_of(m.get("ref")), m.get("to"))
            elif method in ("read", "close", "abort"):
                r = getattr(ectx, method)(dec("stream", m.get("stream")))
            elif method == "write":
                item = Bytes(frame) if frame is not None else from_wire(m.get("item"), dec)
                r = ectx.write(dec("stream", m.get("stream")), item)
            elif method == "pipe":
                r = ectx.pipe(dec("stream", m.get("source")), dec("stream", m.get("sink")))
            elif method == "snapshot":
                r = ectx.snapshot(dec("watch", m.get("watch")))
            elif method == "next":
                r = ectx.next(dec("watch", m.get("watch")), m.get("after"))
            else:
                return _err(Fault("no_command", f"unknown call {method!r}")), None
        except Fault as f:
            return _err(f), None
        if inspect.isawaitable(r):
            async def fin():
                try:
                    return reply(await r)
                except Fault as f:
                    return _err(f), None
            return fin()
        return reply(r)

    def close(self):
        if self._mux is not None:
            self._mux.closing = True
        with self._wd:
            self._closed = True
            self._wd.notify_all()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self._jobs.put(None)
        try:
            self._out.close()
        except (OSError, ValueError):
            pass


def _authority_of(m, dec=None):
    """A call's `authority`: "caller" (absent), "provider", or {"restrict": {actions?, resources?, under?}} whose
    references are wire values (`$ref`); anything else is left for the host to refuse."""
    a = m.get("authority", "caller")
    if isinstance(a, dict):
        try:
            return from_wire(a, dec)
        except Fault:
            return {"restrict": "malformed"}       # refused by _grant_policy (fault arg)
    return a


class _MReq:
    """One request on a version-1 connection: its messages (the answer and the provider's calls) arrive on `q`."""

    def __init__(self, ectx=None, end=None, loop=None):
        self.ectx, self.end, self.loop = ectx, end, loop
        self.q = queue.SimpleQueue()
        self.rid, self.cancelled, self.answered, self.released = None, False, False, False
        self.done, self.outcome = False, None
        self.cfuts = {}             # call number -> the future answering it (asynchronous executions)


def _key(v):
    """A request, cell or call id from the wire as a dictionary key: a number or a string, else None."""
    return v if type(v) in (int, str) else None


class _Mux:
    """A version-1 connection (docs/PROTOCOL.md "Version 1"): a reader thread routes every message by its request
    (`id`, or `in` for a provider's call) to the thread waiting for that request, so several requests may be
    outstanding (a concurrent provider) and a provider's calls may be answered by nested invocations, other
    providers' included. A provider that isn't concurrent gets one request at a time (a semaphore), as in
    version 0; a reentrant call to it is refused (ProcessProvider._guard)."""

    def __init__(self, p):
        self.p = p
        self.sem = None if p.concurrent else threading.Semaphore(1)
        self.lock = threading.Lock()
        self.pending = {}           # rid -> _MReq
        self.current = None         # the request being served (a provider that isn't concurrent)
        self.queued = 0             # requests waiting for the semaphore or running (busy, for pure calls)
        self.broken = None
        self.closing = False
        self.cells = {}
        self.releases = None        # the release worker's queue (started at the first release)
        threading.Thread(target=self._read, name=f"lisse-provider {p._name()} reader", daemon=True).start()

    # the reader ---------------------------------------------------------------------------------------------------
    def _read(self):
        p = self.p
        try:
            while True:
                line = _readline(p._out, p._name())
                if not line:
                    return self._fail(f"provider {p._name()} closed its output")
                try:
                    m = json.loads(line)
                except (ValueError, RecursionError):
                    return self._fail(f"provider {p._name()} sent malformed JSON")
                if not isinstance(m, dict):
                    return self._fail(f"provider {p._name()} sent a message that isn't a JSON object")
                frame = None
                if "bytes" in m:
                    k = m["bytes"]
                    if type(k) is not int or k < 0 or k > FRAME_MAX:
                        return self._fail(f"provider {p._name()} announced a byte frame of {k!r} bytes")
                    frame = p._read_exact(k)
                if "publish" in m and "id" not in m and "call" not in m:
                    cell = self.cells.get(m["publish"]) if isinstance(m["publish"], (int, str)) else None
                    if cell is not None:
                        try:
                            cell.publish(from_wire(m.get("value")))
                        except Fault:
                            pass
                    continue
                if "call" in m:
                    if m.get("method") == "cancel":           # the provider gives up one of its calls
                        req = self.pending.get(_key(m.get("in")) if self.p.concurrent else self.current)
                        cf = req.cfuts.get(_key(m.get("target"))) if req is not None else None
                        if cf is not None:
                            cf.cancel()
                        continue
                    rid = _key(m.get("in")) if self.p.concurrent else self.current
                    req = self.pending.get(rid)
                    if req is None:
                        p._send({"reply": m["call"], "error": {"code": "closed", "message": "no such request"}})
                        continue
                    req.q.put((m, frame))
                    continue
                rid = _key(m.get("id"))
                if rid is None:
                    return self._fail(f"provider {p._name()} couldn't read a message: out of step"
                                      + (f" ({m['error'].get('message')})" if isinstance(m.get("error"), dict) else ""))
                if "cell" in m and "error" not in m:
                    # registered here, before any of its publishes can be read
                    c = _key(m["cell"])
                    if c is None:
                        return self._fail(f"provider {p._name()} named a cell {m['cell']!r}: not a number or string")
                    cell = Cell(from_wire(m.get("value")))
                    cell.on_release = (lambda c=c: self._unwatch(c))
                    self.cells[c] = cell
                    m = dict(m, cell_obj=cell)
                req = self.pending.get(rid)
                if req is not None:
                    req.q.put((m, frame))
        except Fault as f:
            self._fail(f.message)
        except BaseException as e:      # never a silent death: every waiting request would hang
            self._fail(f"provider {p._name()}: {type(e).__name__}: {e}")

    def _fail(self, why):
        self.broken = self.p._broken or why
        with self.lock:
            reqs = list(self.pending.values())
        for r in reqs:
            r.q.put(None)

    # one exchange -------------------------------------------------------------------------------------------------
    def exchange(self, msg, raw, answer, req, serving=True):
        """serving: the request takes the provider's request slot (its calls are this request's); a pure call
        (canonicalize, parent), answered at any time, doesn't: it must never take the calls of the request being
        served."""
        p = self.p
        if p._broken:
            raise Fault("failed", f"provider {p._name()} was stopped: {p._broken}")
        if self.broken:
            raise Fault("failed", f"provider {p._name()} is out of step with the host ({self.broken})")
        with self.lock:
            rid = p.next_id + 1
            line = p._encode(dict(msg, id=rid))            # unsendable: a plain fault, nothing sent
            p.next_id = rid
            req.rid = rid
            self.pending[rid] = req
            if not p.concurrent and serving:
                self.current = rid
        try:
            if req.cancelled:
                raise _Unsent()
            if req.end is not None:
                req.end._check()            # abandoned while this request waited its turn
            p._send(line, raw)
            pending = None      # a failure answering a call (a policy's fatal fault): raised when the request ends
            while True:
                item = req.q.get()
                if item is None:
                    raise Fault("failed", f"provider {p._name()} is gone: {self.broken}")
                m, frame = item
                if "call" in m:
                    # always answered (refused after a failure), so the provider is never left waiting
                    meth = m.get("method")
                    refused = {"result": False if meth == "allows" else []} if meth in ("allows", "allows_each") \
                        else _err(Fault("failed", "an earlier call of this request failed"))
                    if pending is not None:
                        rep, rraw = refused, None
                    else:
                        try:
                            rep, rraw = answer(m, frame)
                        except BaseException as e:
                            pending, rep, rraw = e, refused, None
                    p._send(dict(rep, reply=m["call"]), rraw)
                    continue
                req.answered = True
                if pending is not None:
                    raise pending
                if "error" in m:
                    e = m["error"] if isinstance(m["error"], dict) else {}
                    code = e.get("code") if isinstance(e.get("code"), str) and e.get("code") else "failed"
                    raise Fault(code, str(e.get("message", "")))
                if "bytes" in m:
                    return ("bytes", frame)
                if "stream" in m:
                    return ("writer" if m.get("direction") == "writer" else "stream", m["stream"])
                if "cell_obj" in m:
                    return ("cell", m["cell_obj"])
                if m.get("end") is True:
                    return ("end", None)
                if "item" in m:
                    return ("item", m["item"])
                return ("result", m.get("result"))
        finally:
            with self.lock:
                self.pending.pop(rid, None)
                if self.current == rid:
                    self.current = None

    # synchronous callers ------------------------------------------------------------------------------------------
    def _answer_here(self, m, frame, ectx):
        """A call answered on this thread (a synchronous execution)."""
        if _NEST.get() >= NEST_MAX:
            return _nest_refusal(m), None
        tok = _CHAIN.set(_CHAIN.get() | {self.p.id}) if not self.p.concurrent else None
        ntok = _NEST.set(_NEST.get() + 1)
        try:
            r = self.p._dispatch(m, frame, ectx)
            if inspect.isawaitable(r):
                if hasattr(r, "close"):
                    r.close()
                return _err(Fault("unsupported", f"{m.get('method')} would wait: it needs execute_async")), None
            return r
        finally:
            _NEST.reset(ntok)
            if tok is not None:
                _CHAIN.reset(tok)

    def call(self, msg, ectx, raw=None, end=None):
        if end is not None:
            end._check()
        if self.sem is not None:
            with self.lock:
                self.queued += 1
            self.sem.acquire()
        try:
            return self.exchange(msg, raw, lambda m, f: self._answer_here(m, f, ectx), _MReq(ectx, end))
        finally:
            if self.sem is not None:
                with self.lock:
                    self.queued -= 1
                self.sem.release()

    def call_now(self, msg, fatal):
        """A pure function's or a synchronous canonicalization's exchange on this thread. On an event loop's thread
        a provider that isn't concurrent and is busy is refused at once (version 0's rule: never hold the loop)."""
        if not (ASYNC_EXECUTION.get() and _on_loop()):
            return self.call(msg, None)
        if self.sem is not None:
            with self.lock:
                busy = self.queued > 0
            if busy or not self.sem.acquire(blocking=False):
                raise _refusal(fatal, f"provider {self.p._name()} is busy with another request (under "
                               "execute_async a pure function or a synchronous canonicalization never waits for it)")
        try:
            return self.exchange(msg, None, lambda m, f: (_err(Fault("denied", "no request to answer for")), None),
                                 _MReq())
        finally:
            if self.sem is not None:
                self.sem.release()

    def pure(self, msg):
        """canonicalize / parent: a version-1 provider answers them at any time, even while it serves another
        request (docs/PROTOCOL.md), so they never wait for the request slot and are never reentrancy."""
        return self.exchange(msg, None, lambda m, f: (_err(Fault("denied", "no request to answer for")), None),
                             _MReq(), serving=False)

    # asynchronous executions --------------------------------------------------------------------------------------
    async def acall(self, msg, ectx, then, raw, end):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        req = _MReq(ectx, end, loop)
        chain = (_CHAIN.get(), _NEST.get())
        with self.lock:
            self.queued += 1
        threading.Thread(target=self._work, args=(req, msg, raw, fut, chain),
                         name=f"lisse-provider {self.p._name()} request", daemon=True).start()
        try:
            ok, v = await fut
        except asyncio.CancelledError:
            self._cancel(req)
            raise
        if not ok:
            raise v
        return then(v)

    def _work(self, req, msg, raw, fut, chain):
        outcome = None
        acquired = False
        try:
            if req.end is not None:
                req.end._check()
            if self.sem is not None:
                while not self.sem.acquire(timeout=0.05):
                    if req.cancelled:
                        raise _Unsent()
                acquired = True
            outcome = (True, self.exchange(msg, raw, lambda m, f: self._answer_on_loop(m, f, req, chain), req))
        except _Unsent:
            outcome = (False, Fault("cancelled", "the request was cancelled"))
        except BaseException as e:
            outcome = (False, e)
        finally:
            with self.lock:
                self.queued -= 1
            if acquired:
                self.sem.release()
        with self.lock:
            req.done, req.outcome = True, outcome
            late = req.cancelled
        if late:
            self._discard(req, outcome)
            return
        try:
            req.loop.call_soon_threadsafe(_settle, fut, outcome)
        except RuntimeError:
            self._discard(req, outcome)

    def _answer_on_loop(self, m, frame, req, chain):
        """A call of an asynchronous request: answered on the execution's event loop (policies and the Lisse machine
        run there), where a nested invocation may await other providers."""
        method = m.get("method")
        refused = ({"result": False if method == "allows" else []}, None) if method in ("allows", "allows_each") \
            else (_err(Fault("cancelled", "the request was cancelled")), None)
        if req.cancelled:
            return refused
        p = self.p
        chain, nest = chain
        if nest >= NEST_MAX:
            return _nest_refusal(m), None

        async def answer():
            ASYNC_EXECUTION.set(True)
            _CHAIN.set(chain | {p.id} if not p.concurrent else chain)
            _NEST.set(nest + 1)
            r = p._dispatch(m, frame, req.ectx)
            return (await r) if inspect.isawaitable(r) else r
        try:
            cf = asyncio.run_coroutine_threadsafe(answer(), req.loop)
        except RuntimeError:
            return refused
        req.cfuts[_key(m["call"])] = cf
        try:
            while True:
                try:
                    return cf.result(timeout=0.05)      # its exception (a policy's fatal fault) is the request's
                except concurrent.futures.TimeoutError:
                    if req.loop.is_closed():
                        cf.cancel()
                        return refused
        except (concurrent.futures.CancelledError, asyncio.CancelledError):
            return refused
        finally:
            req.cfuts.pop(_key(m["call"]), None)

    def _cancel(self, req):
        with self.lock:
            if req.cancelled:
                return
            req.cancelled = True
            done, outcome = req.done, req.outcome
        for cf in list(req.cfuts.values()):
            cf.cancel()
        if done:
            self._discard(req, outcome)         # answered, but the task went before taking the answer
            return
        if req.rid is None or req.answered:
            if req.end is not None and req.rid is not None:
                req.end.gone = "abandoned: a request on it was cancelled"
            return
        if req.end is not None:
            req.end.gone = "abandoned: a request on it was cancelled"
        self.p._queue_cancel(req, req.rid)

    def _discard(self, req, outcome):
        """An answer nobody takes: release what it holds."""
        if req.released:
            return
        req.released = True
        ok, r = outcome
        if req.end is not None and req.rid is not None:
            req.end.gone = "abandoned: a request on it was cancelled"
            self.release({"method": "abort" if isinstance(req.end, _RemoteWriter) else "close",
                          "stream": req.end.sid})
        if ok and isinstance(r, tuple) and r[0] in ("stream", "writer"):
            self.release({"method": "abort" if r[0] == "writer" else "close", "stream": r[1]})
        if ok and isinstance(r, tuple) and r[0] == "cell":
            f = getattr(r[1], "on_release", None)
            if f is not None:
                f()

    def _unwatch(self, c):
        """A watch on cell c ended: no more publishes for it, and the provider is told."""
        if self.cells.pop(c, None) is not None:
            return self.release({"method": "unwatch", "cell": c})

    # releases -----------------------------------------------------------------------------------------------------
    def release(self, msg):
        """Close a reader, abort a writer, unwatch a cell, release a runtime resource: queued for one release worker
        (never on an event loop's thread). From an asynchronous execution's loop: a future done when it was sent."""
        fut = None
        if ASYNC_EXECUTION.get() and _on_loop():
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
        elif not _on_loop() and (self.sem is None or self.sem.acquire(blocking=False)):
            # a synchronous execution's release: done now, on this thread (the provider is free)
            try:
                if not self.closing and not self.p._broken and not self.broken:
                    self.exchange(msg, None, lambda m, f: (_err(Fault("closed", "released")), None), _MReq())
            except Exception:
                pass
            finally:
                if self.sem is not None:
                    self.sem.release()
            return None
        with self.lock:
            if self.releases is None:
                self.releases = queue.SimpleQueue()
                threading.Thread(target=self._releaser, name=f"lisse-provider {self.p._name()} releases",
                                 daemon=True).start()
            self.queued += 1 if fut is not None else 0
        self.releases.put((msg, fut, fut.get_loop() if fut is not None else None))
        return fut

    def _releaser(self):
        while True:
            msg, fut, loop = self.releases.get()
            try:
                if not self.closing and not self.p._broken and not self.broken:
                    if self.sem is not None:
                        self.sem.acquire()
                    try:
                        self.exchange(msg, None, lambda m, f: (_err(Fault("closed", "released")), None), _MReq())
                    finally:
                        if self.sem is not None:
                            self.sem.release()
            except Exception:
                pass
            finally:
                if fut is not None:
                    with self.lock:
                        self.queued -= 1
                    try:
                        loop.call_soon_threadsafe(_settle, fut, None)
                    except RuntimeError:
                        pass


class _RemoteEnd:
    """A stream living in a provider process: each read is a request (demand-driven: the provider produces the next
    item only when asked). A stream whose request was cancelled is abandoned (`gone`). Its requests' calls are
    answered with the authority of the invocation that made it (ectx)."""

    def __init__(self, provider, sid, ectx=None):
        self.p, self.sid, self.gone, self.ectx = provider, sid, None, ectx

    def _check(self):
        if self.gone:
            raise Fault("closed", f"provider {self.p.id}: the stream was {self.gone}")


class _RemoteReader(_RemoteEnd, Reader):
    def read(self):
        self._check()

        def then(r):
            kind, v = r
            if kind == "end":
                return END
            if kind == "bytes":
                return v
            return from_wire(v)
        return self.p._req({"method": "read", "stream": self.sid}, self.ectx, then, end=self)

    def close(self):
        if not self.gone:                       # (releasing a reader can't lose anything: never waited for)
            self.gone = "closed"
            return self.p._release({"method": "close", "stream": self.sid})
        return None


class _RemoteWriter(_RemoteEnd, Writer):
    def write(self, item):
        self._check()
        if self.p.write_frames and isinstance(item, (bytes, bytearray, Bytes)):
            data = item.data if isinstance(item, Bytes) else bytes(item)
            return self.p._req({"method": "write", "stream": self.sid, "bytes": len(data)}, self.ectx, _none, data,
                               end=self)
        return self.p._req({"method": "write", "stream": self.sid, "item": to_wire(item)}, self.ectx, _none,
                           end=self)

    def close(self):
        """Finish the stream: the provider commits what was written, and its failure is the close's fault (a writer
        can fail at the end: a file renamed in place, a request sent)."""
        self._check()
        return self.p._req({"method": "close", "stream": self.sid}, self.ectx, _none, end=self)

    def abort(self):
        """Abandon the stream: the provider discards what was written (never commits it)."""
        if not self.gone:
            self.gone = "aborted"
            return self.p._release({"method": "abort", "stream": self.sid})
        return None


def _none(_):
    return None


def _err(f):
    return {"error": {"code": f.code, "message": f.message}}


def _on_loop():
    """Does this thread run an event loop now?"""
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _nest_refusal(m):
    """The answer to a call nested NEST_MAX deep: a provider calling back into one that calls back... is refused, never
    left to grow threads or the stack without end."""
    if m.get("method") == "allows":
        return {"result": False}
    if m.get("method") == "allows_each":
        return {"result": []}
    return _err(Fault("limit", f"provider calls nested more than {NEST_MAX} deep"))


ALLOWS_EACH_MAX = 100000   # resources one allows_each callback may ask about (more: refused, all false)

_CALLBACK = threading.local()      # depth of provider callbacks being answered on this thread
# the non-concurrent providers whose request the code running now answers a call for (version 1): a call back into
# one of them would wait for itself
_CHAIN = contextvars.ContextVar("lisse_provider_chain", default=frozenset())
# provider calls being answered inside one another (a call answered by an invocation whose provider calls back...)
_NEST = contextvars.ContextVar("lisse_provider_nesting", default=0)
NEST_MAX = 32


# ------------------------------------------------------------------------------------------- provider side

class HostHandle:
    """A host stream or watch given to this provider ({"$stream": n} / {"$watch": n}): use it through the handler
    context (ctx.read(h), ctx.pipe(h, w), ctx.next(h, after), ...), from any later request of the same execution."""
    __slots__ = ("kind", "n")

    def __init__(self, kind, n):
        self.kind, self.n = kind, n

    def __repr__(self):
        return f"<host {self.kind} {self.n}>"


def _p_dec(kind, n):
    return HostHandle(kind, n)


def _p_wire(v):
    """to_wire on the provider side: HostHandles back to their numbers."""
    if isinstance(v, HostHandle):
        return {"$" + v.kind: v.n}
    if isinstance(v, dict) and any(isinstance(x, (HostHandle, dict, list)) for x in v.values()):
        out = {k: _p_wire(x) for k, x in v.items()}
        return {"$record": out} if any(k.startswith("$") for k in v) else out
    if isinstance(v, list) and any(isinstance(x, (HostHandle, dict, list)) for x in v):
        return [_p_wire(x) for x in v]
    return to_wire(v)


_SERVING = threading.local()       # the request the thread serves now (its calls carry it as "in")


class _WireContext:
    """What a handler run by `serve` receives: the principal, `cancelled`, `allows`/`allows_each` (with `via` for a
    secondary access), and the composition API of spec/composition.md §3, answered by the host: `invoke`,
    `resolve`, `call`, `discover`, `convert`, host streams (`read`, `write`, `close`, `abort`, `pipe`) and watches
    (`snapshot`, `next`). `authority` is "caller" (default), "provider" or {"restrict": {...}}. A failed call raises
    its Fault."""

    def __init__(self, conn, principal):
        self._conn, self.principal = conn, principal

    def _ask(self, msg, authority="caller", raw=None):
        if authority != "caller":
            msg = dict(msg, authority=_p_wire(authority))
        return self._conn.ask(msg, raw)

    def _value(self, r):
        m, frame = r
        if m is None:
            raise Fault("failed", "the host didn't answer")
        if "error" in m:
            e = m["error"] if isinstance(m["error"], dict) else {}
            raise Fault(str(e.get("code") or "failed"), str(e.get("message", "")))
        if "bytes" in m:
            return frame
        if m.get("end") is True:
            return END
        return from_wire(m.get("item") if "item" in m else m.get("result"), _p_dec)

    def allows(self, action, ref, args=None, via=None, authority="caller"):
        from .host import RefValue
        if not isinstance(ref, RefValue):
            ref = RefValue(ref[0], ref[1])
        msg = {"method": "allows", "action": action, "ref": to_wire(ref)["$ref"]}
        if via:
            msg["via"] = [to_wire(v) for v in via]
        m, _ = self._ask(msg, authority)
        return m is not None and m.get("result") is True

    def allows_each(self, action, rtype, refs, via=None, authority="caller"):
        """allows for many resources of one type in one exchange: one Bool per id."""
        refs = list(refs)
        if not refs:
            return []
        msg = {"method": "allows_each", "action": action, "type": rtype, "refs": [to_wire(x) for x in refs]}
        if via:
            msg["via"] = [to_wire(v) for v in via]
        m, _ = self._ask(msg, authority)
        r = m.get("result") if m is not None else None
        if isinstance(r, list) and len(r) == len(refs):
            return [x is True for x in r]
        return [False] * len(refs)

    def invoke(self, operation, args=None, authority="caller"):
        return self._value(self._ask({"method": "invoke", "operation": operation, "args": _p_wire(args or {})},
                                     authority))

    def resolve(self, interface, ref):
        return self._value(self._ask({"method": "resolve", "interface": interface, "ref": to_wire(ref)}))

    def call(self, interface, ref, name, args=None, authority="caller"):
        d = self.resolve(interface, ref)
        if name not in d:
            raise Fault("no_implementation", f"{interface} has no {name}")
        return self.invoke(d[name]["operation"], dict(d[name]["bind"], **(args or {})), authority)

    def discover(self, interface, args=None):
        return self._value(self._ask({"method": "discover", "interface": interface, "args": _p_wire(args or {})}))

    def convert(self, ref, to):
        return self._value(self._ask({"method": "convert", "ref": to_wire(ref), "to": to}))

    def read(self, h):
        return self._value(self._ask({"method": "read", "stream": h.n}))

    def write(self, h, item):
        if isinstance(item, (bytes, bytearray, Bytes)):
            data = item.data if isinstance(item, Bytes) else bytes(item)
            return self._value(self._ask({"method": "write", "stream": h.n, "bytes": len(data)}, raw=data))
        return self._value(self._ask({"method": "write", "stream": h.n, "item": _p_wire(item)}))

    def close(self, h):
        return self._value(self._ask({"method": "close", "stream": h.n}))

    def abort(self, h):
        return self._value(self._ask({"method": "abort", "stream": h.n}))

    def pipe(self, source, sink):
        return self._value(self._ask({"method": "pipe", "source": source.n, "sink": sink.n}))

    def snapshot(self, w):
        return self._value(self._ask({"method": "snapshot", "watch": w.n}))

    def next(self, w, after):
        return self._value(self._ask({"method": "next", "watch": w.n, "after": after}))

    @property
    def cancelled(self):
        """Has the host cancelled the request being served now (this invocation, or a later read of a stream it
        returned)?"""
        return self._conn.is_cancelled()


class _Conn:
    """The provider's end. A reader thread takes the host's messages: replies to the provider's calls go to the
    thread that made the call, cancels are recorded at once, requests are queued for `next`."""

    def __init__(self, inp, out, concurrent=False, inline=None):
        self.inp, self.out, self.calls = inp, out, 0
        self.inline = inline            # answers canonicalize/parent at once, on the reader thread
        self.concurrent = concurrent
        self.serving = None             # the id of the request being served (a provider that isn't concurrent)
        self.cancelled = None           # the highest request id the host cancelled (not concurrent)
        self.cancelled_set = set()      # the cancelled ids (concurrent)
        self.queue = queue.SimpleQueue()
        self.lock = threading.Lock()    # the output, and the call numbers
        self.replies = {}               # call number -> queue of its reply
        self.early = {}                 # replies read before their caller waited for them
        threading.Thread(target=self._read, name="lisse-serve-reader", daemon=True).start()

    def is_cancelled(self):
        s = getattr(_SERVING, "rid", None) if self.concurrent else self.serving
        if s is None:
            return False
        return s in self.cancelled_set if self.concurrent else s == self.cancelled

    def _read(self):
        try:
            while True:
                line = self.inp.readline()
                if not line:
                    return
                try:
                    m = json.loads(line)
                except (ValueError, RecursionError):
                    m = None
                if not isinstance(m, dict):
                    self.queue.put(("unreadable", None))     # answered (id null): the host sees it is out of step
                    continue
                if "cancel" in m and "method" not in m and "reply" not in m:
                    k = m["cancel"]
                    if type(k) is int:
                        # (not concurrent) the highest id cancelled: a stale cancel (of an earlier request, crossing
                        # its answer or sent late) never un-cancels the current one
                        self.cancelled = k if self.cancelled is None else max(self.cancelled, k)
                        self.cancelled_set.add(k)
                    continue
                frame = None
                if "bytes" in m:
                    k = m["bytes"]
                    if type(k) is not int or k < 0:
                        return                              # out of step: nothing after it can be trusted
                    frame = _read_frame(self.inp, k)
                    if frame is None:
                        return
                if self.inline is not None and m.get("method") in ("canonicalize", "parent"):
                    try:
                        self.send(self.inline(m))
                    except (TypeError, ValueError, RecursionError) as ex:
                        self.send({"id": m.get("id"), "error": {"code": "failed", "message": str(ex)}})
                    continue
                if "reply" in m and "method" not in m:
                    with self.lock:
                        q = self.replies.get(m["reply"])
                        if q is None and type(m["reply"]) is int and m["reply"] > self.calls:
                            self.early[m["reply"]] = (m, frame)
                    if q is not None:
                        q.put((m, frame))
                    continue
                self.queue.put((m, frame))
        except (OSError, ValueError):
            return
        finally:
            with self.lock:
                for q in self.replies.values():
                    q.put((None, None))
            self.queue.put(None)

    def next(self):
        """The next message and its frame, ("unreadable", None), or None once the input has ended."""
        item = self.queue.get()
        if item is None:
            self.queue.put(None)        # ended for every later caller too
        return item

    def send(self, msg, raw=None):
        self.send_line(_reply_line(msg), raw)

    def send_line(self, line, raw=None):
        with self.lock:
            self.out.write(line)
            if raw is not None:
                self.out.write(raw)
            self.out.flush()

    def ask(self, msg, raw=None):
        """Call the host while serving a request; wait for the reply: (message, frame) or (None, None)."""
        q = queue.SimpleQueue()
        with self.lock:
            self.calls += 1
            k = self.calls
            self.replies[k] = q
            if k in self.early:
                q.put(self.early.pop(k))
        rid = getattr(_SERVING, "rid", None) if self.concurrent else self.serving
        try:
            self.send(dict(msg, call=k, **({"in": rid} if rid is not None else {})), raw)
            return q.get()
        finally:
            with self.lock:
                self.replies.pop(k, None)


def _reply_line(msg):
    return json.dumps(msg, ensure_ascii=False).encode() + b"\n"


def _read_frame(inp, k):
    out = bytearray()
    while len(out) < k:
        chunk = inp.read(min(k - len(out), FRAME_CHUNK))
        if not chunk:
            return None
        out += chunk
    return bytes(out)


class _FailedWriter:
    """A writer whose write failed: aborted; later writes and its close fail again (half a result is never
    committed)."""

    def __init__(self, fault):
        self.fault = fault


def _release_end(s):
    """Abandon a stream end: a writer aborted (never committed), a reader closed."""
    try:
        if isinstance(s, Writer):
            (getattr(s, "abort", None) or s.close)()
        elif isinstance(s, Reader):
            s.close()
    except Exception:
        pass


def serve(provider, inp=None, out=None, concurrent=None):
    """Run a Provider as a protocol process (until stdin closes). Protocol version 1: concurrent (several requests
    at once, a thread each) when `concurrent` (default: the provider's `concurrent` attribute, else False): its
    handlers and streams must then be thread-safe."""
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer
    if concurrent is None:
        concurrent = getattr(provider, "concurrent", False) is True
    st = _ServeState()

    def inline(m):
        try:
            reply, _, _ = _serve_one(provider, None, st, None, m, m.get("method"), m.get("id"), None)
            return reply
        except Fault as f:
            return {"id": m.get("id"), "error": {"code": f.code, "message": f.message}}
        except Exception as ex:
            return {"id": m.get("id"), "error": {"code": "failed", "message": f"{type(ex).__name__}: {ex}"}}
    conn = _Conn(inp, out, concurrent, inline)
    man = dict(provider.manifest(), write_frames=True, cancel=True, protocol=1, concurrent=bool(concurrent))
    for rt in man["resource_types"]:
        rt["canonicalize"] = provider.resource_types[rt["name"]]["canonicalize"] is not None
    threads = []
    while True:
        item = conn.next()
        if item is None:
            for t in threads:
                t.join(5)
            for s in st.streams.values():
                _release_end(s)                     # abandoned, never committed
            return
        m, frame = item
        if m == "unreadable":
            conn.send({"id": None, "error": {"code": "failed", "message": "an unreadable message"}})
            continue
        if concurrent and m.get("method") not in ("describe",):
            t = threading.Thread(target=_serve_request, args=(provider, conn, st, man, m, frame), daemon=True)
            threads = [x for x in threads if x.is_alive()] + [t]
            t.start()
        else:
            _serve_request(provider, conn, st, man, m, frame)


class _ServeState:
    def __init__(self):
        self.streams, self.next_stream, self.lock = {}, [0], threading.Lock()
        self.cells, self.next_cell = {}, [0]


def _serve_request(provider, conn, st, man, m, frame):
    rid, method = m.get("id"), m.get("method")
    if not conn.concurrent:
        conn.serving = rid if type(rid) is int else None
    _SERVING.rid = rid if type(rid) is int else None
    made = None
    sid = m.get("stream")
    streams = st.streams
    # a failed read (the reader's read raised, or its item has no JSON form) drops the reader: closed, later
    # requests on it fail `closed` (as in the Rust SDK); a read may have consumed an item, so it can't be trusted
    reading = method == "read" and type(sid) is int and isinstance(streams.get(sid), Reader)
    try:
        reply, raw, made = _serve_one(provider, conn, st, man, m, method, rid, frame)
    except Fault as f:
        reply, raw = {"id": rid, "error": {"code": f.code, "message": f.message}}, None
    except Exception as ex:
        reply, raw = {"id": rid, "error": {"code": "failed", "message": f"{type(ex).__name__}: {ex}"}}, None
    if conn.is_cancelled():
        # the host gave up on this request: a stream it made is released, a stream it used abandoned
        for s_id in (made, m.get("stream") if method in ("read", "write", "close") else None):
            with st.lock:
                s = streams.pop(s_id, None) if s_id is not None else None
            if s is not None:
                _release_end(s)
        reply, raw = {"id": rid, "error": {"code": "cancelled", "message": "cancelled by the host"}}, None
    if not conn.concurrent:
        conn.serving = None
    _SERVING.rid = None
    try:
        line = _reply_line(reply)
    except (TypeError, ValueError, RecursionError) as ex:
        # a handler's value with no JSON form (a set, a datetime): that request's error, never the provider's end
        line, raw = _reply_line({"id": rid, "error": {"code": "failed", "message": "the answer can't be sent: "
                                 f"{type(ex).__name__}: {ex}"}}), None
        reply = {"error": True}
    if reading and "error" in reply:
        with st.lock:
            s = streams.pop(sid, None)
        if s is not None:
            _release_end(s)
    conn.send_line(line, raw)


def _serve_one(provider, conn, st, man, m, method, rid, frame):
    """One request: (reply, raw frame or None, the number of a stream it made or None)."""
    streams = st.streams
    if method == "describe":
        return {"id": rid, "result": man}, None, None
    if method == "invoke":
        name = m.get("operation")
        args = from_wire(m.get("args") or {}, _p_dec)
        if name in provider.effects:
            r = provider.effects[name]["handler"](_WireContext(conn, m.get("principal")), **args)
        elif name in provider.pures:
            r = provider.pures[name]["handler"](**args)
        else:
            raise Fault("no_command", f"no operation {name}")
        if isinstance(r, (Reader, Writer)):
            with st.lock:
                st.next_stream[0] += 1
                n = st.next_stream[0]
                streams[n] = r
            return ({"id": rid, "stream": n, "direction": "reader" if isinstance(r, Reader) else "writer"}, None, n)
        if isinstance(r, Cell):
            with st.lock:
                st.next_cell[0] += 1
                c = st.next_cell[0]
                st.cells[c] = r
            r.on_publish = lambda v, c=c: conn.send({"publish": c, "value": _p_wire(v)})
            return {"id": rid, "cell": c, "value": _p_wire(r.value)}, None, None
        if isinstance(r, (bytes, bytearray, Bytes)):
            data = r.data if isinstance(r, Bytes) else bytes(r)
            return {"id": rid, "bytes": len(data)}, data, None
        return {"id": rid, "result": _p_wire(r)}, None, None
    if method in ("canonicalize", "parent", "release"):
        info = provider.resource_types.get(m.get("type"))
        f = info.get({"canonicalize": "canonicalize", "parent": "parent", "release": "release"}[method]) \
            if info is not None else None
        if f is None:
            raise Fault("arg", f"no {method} for {m.get('type')!r}")
        v = f(from_wire(m.get("ref")))
        return {"id": rid, "result": None if method == "release" else to_wire(v)}, None, None
    if method == "unwatch":
        with st.lock:
            cell = st.cells.pop(m.get("cell"), None)
        if cell is not None:
            cell.on_publish = None
        return {"id": rid, "result": None}, None, None
    if method in ("read", "write", "close", "abort"):
        sid = m.get("stream")
        with st.lock:
            s = streams.get(sid) if isinstance(sid, int) else None
            if method in ("close", "abort"):
                streams.pop(sid, None)
        if method in ("close", "abort"):
            if isinstance(s, _FailedWriter):
                if method == "close":
                    raise Fault(s.fault.code, f"not written: an earlier write failed: {s.fault.message}")
            elif s is not None:
                if method == "abort":
                    _release_end(s)
                else:
                    s.close()
            return {"id": rid, "result": None}, None, None      # (an unknown stream: nothing to do)
        if s is None:
            raise Fault("closed", "no such stream")
        if isinstance(s, _FailedWriter):
            raise Fault(s.fault.code, f"an earlier write failed: {s.fault.message}")
        if method == "read":
            if not isinstance(s, Reader):
                raise Fault("failed", "this stream is a writer: it can't be read")
            x = s.read()
            if x is END:
                return {"id": rid, "end": True}, None, None
            if isinstance(x, (bytes, bytearray, Bytes)):
                data = x.data if isinstance(x, Bytes) else bytes(x)
                return {"id": rid, "bytes": len(data)}, data, None
            return {"id": rid, "item": _p_wire(x)}, None, None
        if not isinstance(s, Writer):
            raise Fault("failed", "this stream is a reader: it can't be written")
        try:
            s.write(Bytes(frame) if frame is not None else from_wire(m.get("item"), _p_dec))
        except Exception as ex:
            f = ex if isinstance(ex, Fault) else Fault("failed", f"{type(ex).__name__}: {ex}")
            _release_end(s)                         # a failed write aborts the writer: never committed
            with st.lock:
                streams[sid] = _FailedWriter(f)
            raise f from None
        return {"id": rid, "result": None}, None, None
    raise Fault("no_command", f"unknown method {method!r}")


# ------------------------------------------------------------------------------------------- change journals

JOURNAL_TYPE = ("{journal: Str, cursor: Str, complete: Bool, events: List<{kind: Str, ref: Any, parent?: Any, "
                "to?: Any, to_parent?: Any}>}")
JOURNAL_KINDS = ("created", "changed", "deleted", "moved")


class ChangeJournal:
    """The provider side of std.change:Journal (coreutils/lib/interfaces.lis): a bounded, in-memory record of the
    changes a provider made itself, read by consumers with a cursor (a pull journal: nothing is pushed, so it works
    across processes and restarts without core support).

        J = ChangeJournal("org.example.notes")
        J.record("created", RefValue("Note", "/a"), parent=RefValue("Note", "/"))
        J.record("moved", old, parent=..., to=new, to_parent=...)     # and one per descendant whose ref changed

        @p.effect(input="{of: Ref<Note>, since: Str}", output=JOURNAL_TYPE, readonly=True,
                  authorization={"action": "change.observe", "target": "of"})
        def changes(ctx, of, since):
            return J.changes(since)

    A cursor is "<epoch>:<n>": n events recorded since this journal was made, epoch a random name for this run of
    the provider. changes(since) gives the events after `since` and the current cursor; since "" starts following (no
    events, complete). complete is false (and no events are given) when `since` can't be answered exactly: it comes
    from another run (another epoch: the events of the old run are gone with its memory), it is malformed or ahead,
    or events after it were dropped (more than `size` since, or `lose()` was called). The consumer then resyncs
    (a walk) from the cursor it is given. Thread-safe."""

    def __init__(self, name, size=10000, epoch=None):
        import secrets
        if not isinstance(name, str) or not name:
            raise ValueError("a journal has a name")
        self.name, self.size = name, max(1, int(size))
        self.epoch = epoch or secrets.token_hex(8)
        self.events = collections.deque(maxlen=self.size)
        self.n = 0                  # events ever recorded (the cursor's number)
        self.lost = 0               # cursors before this number can't be answered (lose())
        self.lock = threading.Lock()

    def cursor(self):
        with self.lock:
            return f"{self.epoch}:{self.n}"

    def record(self, kind, ref, parent=None, to=None, to_parent=None):
        """One change: kind created | changed (content or metadata) | deleted | moved (ref -> to); parent and
        to_parent: the containers, when known."""
        if kind not in JOURNAL_KINDS:
            raise ValueError(f"{kind!r}: an event is one of {', '.join(JOURNAL_KINDS)}")
        e = {"kind": kind, "ref": ref}
        for k, v in (("parent", parent), ("to", to), ("to_parent", to_parent)):
            if v is not None:
                e[k] = v
        with self.lock:
            self.events.append(e)
            self.n += 1

    def lose(self):
        """Events were made that couldn't be recorded (a move with too many descendants to list): every cursor
        before now gets complete false."""
        with self.lock:
            self.lost = self.n

    def changes(self, since):
        with self.lock:
            now = f"{self.epoch}:{self.n}"
            if since == "":
                return {"journal": self.name, "cursor": now, "complete": True, "events": []}
            epoch, _, num = since.rpartition(":") if isinstance(since, str) else ("", "", "")
            k = int(num) if num.isdigit() and len(num) < 19 else -1
            oldest = self.n - len(self.events)
            if epoch != self.epoch or k < 0 or k > self.n or k < oldest or k < self.lost:
                return {"journal": self.name, "cursor": now, "complete": False, "events": []}
            return {"journal": self.name, "cursor": now, "complete": True,
                    "events": [dict(e) for e in list(self.events)[k - oldest:]]}


__all__ = ["ProcessProvider", "serve", "to_wire", "from_wire", "HostHandle", "ChangeJournal", "JOURNAL_TYPE"]
