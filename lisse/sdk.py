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
import io
import json
import queue
import subprocess
import sys
import threading
import time

from .values import Fault, Tagged
from .extension import Provider, Reader, Writer, END, Bytes, ASYNC_EXECUTION


# ------------------------------------------------------------------------------------------- value conversion

def to_wire(v):
    from .host import RefValue
    if isinstance(v, RefValue):
        return {"$ref": {"ref": v.ref, "type": v.type}}
    if isinstance(v, (bytes, bytearray)):
        return {"$bytes": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, Bytes):
        return {"$bytes": base64.b64encode(v.data).decode()}
    if isinstance(v, Tagged):
        return {"$tag": v.tag, "value": to_wire(v.value)} if v.has_value else {"$tag": v.tag}
    if isinstance(v, dict):
        out = {k: to_wire(x) for k, x in v.items()}
        # a record whose keys look like markers is escaped, so it never reads as a reference, bytes or a tag
        return {"$record": out} if any(isinstance(k, str) and k.startswith("$") for k in v) else out
    if isinstance(v, (list, tuple)):
        return [to_wire(x) for x in v]
    return v


def from_wire(v):
    from .host import RefValue
    if isinstance(v, dict):
        if len(v) == 1 and "$record" in v and isinstance(v["$record"], dict):
            return {k: from_wire(x) for k, x in v["$record"].items()}
        if len(v) == 1 and "$ref" in v and isinstance(v["$ref"], dict):
            r = v["$ref"]
            if isinstance(r.get("type"), str) and r["type"] and isinstance(r.get("ref"), str):
                return RefValue(r["type"], r["ref"])
        if len(v) == 1 and "$bytes" in v and isinstance(v["$bytes"], str):
            try:
                return Bytes(base64.b64decode(v["$bytes"], validate=True))
            except ValueError:
                raise Fault("contract", "a provider sent malformed base64") from None
        if "$tag" in v and isinstance(v["$tag"], str) and v["$tag"] and set(v) <= {"$tag", "value"}:
            return Tagged(v["$tag"], from_wire(v["value"])) if "value" in v else Tagged(v["$tag"])
        return {k: from_wire(x) for k, x in v.items()}
    if isinstance(v, list):
        return [from_wire(x) for x in v]
    return v


# ---------------------------------------------------------------------------------------------- host side

WIRE_DEPTH_MAX = 500        # nesting a message may have (the Rust SDK parses up to 512 levels)
FRAME_CHUNK = 1 << 20       # a byte frame is read in pieces of at most this: memory grows only as bytes arrive
FRAME_MAX = 1 << 30         # the longest byte frame a host reads (longer: the connection is out of step)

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
        try:
            kind, man = self._call({"method": "describe"}, None)
            if kind != "result" or not isinstance(man, dict) or not isinstance(man.get("id"), str):
                raise ValueError("the provider's describe answer is not a manifest")
        except BaseException:
            self.proc.kill()                    # never left running behind a failed start
            self.proc.wait()
            for f in (self.proc.stdin, self._out):
                try:
                    f.close()
                except (OSError, ValueError):
                    pass
            raise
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
                                            "handler": self._effect_handler(op["name"]), "doc": op.get("doc", "")}
        for rt in man.get("resource_types", []):
            canon = self._canonicalizer(rt["name"]) if rt.get("canonicalize") else None
            self.resource_types[rt["name"]] = {"canonicalize": canon, "interfaces": list(rt.get("interfaces", []))}
        for im in man.get("implements", []):
            self.implementations.append((im["resource_type"], im["interface"], dict(im["operations"])))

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
        line = self._out.readline()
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
        if m.get("method") == "allows" and ectx is not None:
            r = m.get("ref") or {}
            if not (isinstance(r.get("type"), str) and isinstance(r.get("ref"), str)):
                return False
            return bool(ectx.allows(str(m.get("action", "")), (r["type"], r["ref"])))
        if m.get("method") == "allows_each" and ectx is not None:
            t, refs = m.get("type"), m.get("refs")
            if not (isinstance(t, str) and isinstance(refs, list) and len(refs) <= ALLOWS_EACH_MAX
                    and all(isinstance(x, str) for x in refs)):
                return False
            action = str(m.get("action", ""))
            return [bool(ectx.allows(action, (t, x))) for x in refs]
        return None

    # asynchronous executions: the worker -----------------------------------------------------------------------
    def _req(self, msg, ectx, then, raw=None, end=None):
        """A request whose answer (kind, value) is given to then(): now, or, in an asynchronous execution, as an
        awaitable whose exchange runs on the worker thread (the event loop keeps going)."""
        if not ASYNC_EXECUTION.get():
            return then(self._call(msg, ectx, raw))
        self._guard()
        return self._acall(msg, ectx, then, raw, end)

    async def _acall(self, msg, ectx, then, raw, end):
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
            def then(r):
                kind, v = r
                if kind == "stream":
                    return _RemoteReader(self, v)
                if kind == "writer":
                    return _RemoteWriter(self, v)
                if kind == "bytes":
                    return Bytes(v)
                return from_wire(v)
            return self._req({"method": "invoke", "operation": name, "args": to_wire(args),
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
            if not isinstance(r[1], str):
                raise ValueError("no canonical identity")
            return r[1]

        def canon(ref):
            return then(self._call_now({"method": "canonicalize", "type": rtype, "ref": ref}))

        async def acanon(ref):
            """canon, off the event loop (the runtime awaits it before deciding a request in execute_async)."""
            self._guard()
            return await self._acall({"method": "canonicalize", "type": rtype, "ref": ref}, None, then, None, None)
        canon.acanon = acanon
        return canon

    def close(self):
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


class _RemoteEnd:
    """A stream living in a provider process: each read is a request (demand-driven: the provider produces the next
    item only when asked). A stream whose request was cancelled is abandoned (`gone`)."""

    def __init__(self, provider, sid):
        self.p, self.sid, self.gone = provider, sid, None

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
        return self.p._req({"method": "read", "stream": self.sid}, None, then, end=self)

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
            return self.p._req({"method": "write", "stream": self.sid, "bytes": len(data)}, None, _none, data,
                               end=self)
        return self.p._req({"method": "write", "stream": self.sid, "item": to_wire(item)}, None, _none, end=self)

    def close(self):
        """Finish the stream: the provider commits what was written, and its failure is the close's fault (a writer
        can fail at the end: a file renamed in place, a request sent)."""
        self._check()
        return self.p._req({"method": "close", "stream": self.sid}, None, _none, end=self)

    def abort(self):
        """Abandon the stream: the provider discards what was written (never commits it)."""
        if not self.gone:
            self.gone = "aborted"
            return self.p._release({"method": "abort", "stream": self.sid})
        return None


def _none(_):
    return None


def _on_loop():
    """Does this thread run an event loop now?"""
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


ALLOWS_EACH_MAX = 100000   # resources one allows_each callback may ask about (more: refused, all false)

_CALLBACK = threading.local()      # depth of provider callbacks being answered on this thread


# ------------------------------------------------------------------------------------------- provider side

class _WireContext:
    """What a handler run by `serve` receives: the principal, allows()/allows_each() answered by the host, and
    `cancelled` (the host cancelled the request being served: stop and return anything, the answer is discarded)."""

    def __init__(self, conn, principal):
        self._conn, self.principal = conn, principal

    def allows(self, action, ref, args=None):
        from .host import RefValue
        if isinstance(ref, RefValue):
            ref = (ref.type, ref.ref)
        return self._conn.ask({"method": "allows", "action": action, "ref": {"type": ref[0], "ref": ref[1]}}) is True

    def allows_each(self, action, rtype, refs):
        """allows for many resources of one type in one exchange: one Bool per id."""
        refs = list(refs)
        if not refs:
            return []
        r = self._conn.ask({"method": "allows_each", "action": action, "type": rtype, "refs": refs})
        if isinstance(r, list) and len(r) == len(refs):
            return [x is True for x in r]
        return [False] * len(refs)

    @property
    def cancelled(self):
        """Has the host cancelled the request being served now (this invocation, or a later read of a stream it
        returned)?"""
        return self._conn.is_cancelled()


class _Conn:
    """The provider's end. A reader thread takes the host's messages (so a cancel is seen while a handler runs);
    the serving thread takes them in order from `next`."""

    def __init__(self, inp, out):
        self.inp, self.out, self.calls = inp, out, 0
        self.serving = None             # the id of the request being served
        self.cancelled = None           # the highest request id the host cancelled
        self.queue = queue.SimpleQueue()
        threading.Thread(target=self._read, name="lisse-serve-reader", daemon=True).start()

    def is_cancelled(self):
        s = self.serving
        return s is not None and s == self.cancelled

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
                        # the highest id cancelled: a stale cancel (of an earlier request, crossing its answer or
                        # sent late) never un-cancels the current one
                        self.cancelled = k if self.cancelled is None else max(self.cancelled, k)
                    continue
                frame = None
                if m.get("method") == "write" and "bytes" in m:
                    k = m["bytes"]
                    if type(k) is not int or k < 0:
                        return                              # out of step: nothing after it can be trusted
                    frame = _read_frame(self.inp, k)
                    if frame is None:
                        return
                self.queue.put((m, frame))
        except (OSError, ValueError):
            return
        finally:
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
        self.out.write(line)
        if raw is not None:
            self.out.write(raw)
        self.out.flush()

    def ask(self, msg):
        self.calls += 1
        k = self.calls
        self.send(dict(msg, call=k))
        item = self.next()
        if item is None or item[0] == "unreadable":
            return None
        m = item[0]
        return m.get("result") if m.get("reply") == k else None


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


def serve(provider, inp=None, out=None):
    """Run a Provider as a protocol process (until stdin closes)."""
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer
    conn = _Conn(inp, out)
    streams, next_stream = {}, [0]
    man = dict(provider.manifest(), write_frames=True, cancel=True)
    for rt in man["resource_types"]:
        rt["canonicalize"] = provider.resource_types[rt["name"]]["canonicalize"] is not None
    while True:
        item = conn.next()
        if item is None:
            for s in streams.values():
                _release_end(s)                     # abandoned, never committed
            return
        m, frame = item
        if m == "unreadable":
            conn.send({"id": None, "error": {"code": "failed", "message": "an unreadable message"}})
            continue
        rid, method = m.get("id"), m.get("method")
        conn.serving = rid if type(rid) is int else None
        made = None
        sid = m.get("stream")
        # a failed read (the reader's read raised, or its item has no JSON form) drops the reader: closed, later
        # requests on it fail `closed` (as in the Rust SDK); a read may have consumed an item, so it can't be trusted
        reading = method == "read" and type(sid) is int and isinstance(streams.get(sid), Reader)
        try:
            reply, raw, made = _serve_one(provider, conn, streams, next_stream, man, m, method, rid, frame)
        except Fault as f:
            reply, raw = {"id": rid, "error": {"code": f.code, "message": f.message}}, None
        except Exception as ex:
            reply, raw = {"id": rid, "error": {"code": "failed", "message": f"{type(ex).__name__}: {ex}"}}, None
        if conn.is_cancelled():
            # the host gave up on this request: a stream it made is released, a stream it used abandoned
            for sid in (made, m.get("stream") if method in ("read", "write", "close") else None):
                if sid is not None and sid in streams:
                    _release_end(streams.pop(sid))
            reply, raw = {"id": rid, "error": {"code": "cancelled", "message": "cancelled by the host"}}, None
        conn.serving = None
        try:
            line = _reply_line(reply)
        except (TypeError, ValueError, RecursionError) as ex:
            # a handler's value with no JSON form (a set, a datetime): that request's error, never the provider's end
            line, raw = _reply_line({"id": rid, "error": {"code": "failed", "message": "the answer can't be sent: "
                                     f"{type(ex).__name__}: {ex}"}}), None
            reply = {"error": True}
        if reading and "error" in reply and sid in streams:
            _release_end(streams.pop(sid))
        conn.send_line(line, raw)


def _serve_one(provider, conn, streams, next_stream, man, m, method, rid, frame):
    """One request: (reply, raw frame or None, the number of a stream it made or None)."""
    if method == "describe":
        return {"id": rid, "result": man}, None, None
    if method == "invoke":
        name = m.get("operation")
        args = from_wire(m.get("args") or {})
        if name in provider.effects:
            r = provider.effects[name]["handler"](_WireContext(conn, m.get("principal")), **args)
        elif name in provider.pures:
            r = provider.pures[name]["handler"](**args)
        else:
            raise Fault("no_command", f"no operation {name}")
        if isinstance(r, (Reader, Writer)):
            next_stream[0] += 1
            streams[next_stream[0]] = r
            return ({"id": rid, "stream": next_stream[0], "direction": "reader" if isinstance(r, Reader) else "writer"},
                    None, next_stream[0])
        if isinstance(r, (bytes, bytearray, Bytes)):
            data = r.data if isinstance(r, Bytes) else bytes(r)
            return {"id": rid, "bytes": len(data)}, data, None
        return {"id": rid, "result": to_wire(r)}, None, None
    if method == "canonicalize":
        canon = provider.resource_types[m["type"]]["canonicalize"]
        return {"id": rid, "result": canon(m["ref"])}, None, None
    if method in ("read", "write", "close", "abort"):
        sid = m.get("stream")
        s = streams.get(sid) if isinstance(sid, int) else None
        if method in ("close", "abort"):
            streams.pop(sid, None)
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
            return {"id": rid, "item": to_wire(x)}, None, None
        if not isinstance(s, Writer):
            raise Fault("failed", "this stream is a reader: it can't be written")
        try:
            s.write(Bytes(frame) if frame is not None else from_wire(m.get("item")))
        except Exception as ex:
            f = ex if isinstance(ex, Fault) else Fault("failed", f"{type(ex).__name__}: {ex}")
            _release_end(s)                         # a failed write aborts the writer: never committed
            streams[sid] = _FailedWriter(f)
            raise f from None
        return {"id": rid, "result": None}, None, None
    raise Fault("no_command", f"unknown method {method!r}")


__all__ = ["ProcessProvider", "serve", "to_wire", "from_wire"]
