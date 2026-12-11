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
    provider -> host   {"id": n, "result": v}  |  {"id": n, "error": {"code": c, "message": m}}
                       {"id": n, "stream": s, "direction": "reader"|"writer"}   (the result is a live stream)
                       {"id": n, "item": v}  |  {"id": n, "end": true}   (a read)
                       {"id": n, "bytes": k} followed by k raw bytes  (a read giving binary data)
                       {"call": k, "method": "allows", "action": a, "ref": {"type": T, "ref": id}}
                       {"call": k, "method": "allows_each", "action": a, "type": T, "refs": [id, ...]}
                                                                    (answered with one Bool per id)

Values cross as JSON, with references as {"$ref": {"type": T, "ref": id}} and binary items as byte frames (or
{"$bytes": base64} inside JSON). A provider runs one request at a time; it may call back (`allows`) while serving
an invocation. Its stderr is passed through.
"""

import base64
import io
import json
import subprocess
import sys
import threading

from .values import Fault, Tagged
from .extension import Provider, Reader, Writer, END, Bytes, EffectContext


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

class ProcessProvider(Provider):
    """A provider running as a process: described by its `describe` answer, its operations forwarded over the
    protocol. Trusted like any installed provider (the administrator chose to run it)."""

    def __init__(self, argv, stderr=None, env=None):
        """argv: the provider's command line (an argument array, never a shell string). stderr: where its stderr
        goes (default: this process's). env: its environment (a dict; default: this process's, all of it: a
        provider that runs programs or reads variables sees every secret the host has unless env says otherwise)."""
        if isinstance(argv, str):
            raise TypeError("argv is a list of arguments")
        if env is not None and not (isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                                  for k, v in env.items())):
            raise TypeError("env is a dict of str to str")
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, bufsize=0,
                                     env=env)
        # its output, buffered: a raw pipe's readline reads one byte per system call (a 4 MB answer took 5 s)
        self._out = io.BufferedReader(self.proc.stdout, 1 << 16)
        self.lock = threading.Lock()
        self._serving = None
        self._in_step = True
        self.next_id = 0
        kind, man = self._call({"method": "describe"}, None)
        if kind != "result" or not isinstance(man, dict) or not isinstance(man.get("id"), str):
            raise ValueError("the provider's describe answer is not a manifest")
        super().__init__(man["id"], namespace=man.get("namespace"), version=man.get("version", "0"))
        self.write_frames = man.get("write_frames") is True      # it reads binary writes as raw byte frames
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
    def _encode(self, msg):
        """A message's line. A value with no JSON form (a stream, a function passed to an `Any` argument) is the
        caller's catchable fault, raised before anything is sent: the connection stays in step."""
        try:
            return json.dumps(msg, ensure_ascii=False).encode() + b"\n"
        except (TypeError, ValueError) as e:
            raise Fault("type", f"provider {getattr(self, 'id', '?')}: a value that can't be sent to a provider "
                        f"process ({e})") from None

    def _send(self, msg, raw=None):
        line = msg if isinstance(msg, bytes) else self._encode(msg)
        try:
            self.proc.stdin.write(line)
            if raw is not None:
                self.proc.stdin.write(raw)
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise Fault("failed", f"provider {getattr(self, 'id', '?')} is gone") from None

    def _line(self):
        line = self._out.readline()
        if not line:
            raise Fault("failed", f"provider {getattr(self, 'id', '?')} closed its output")
        try:
            msg = json.loads(line)
        except ValueError:
            raise Fault("failed", f"provider {getattr(self, 'id', '?')} sent malformed JSON") from None
        if not isinstance(msg, dict):
            raise Fault("failed", "a provider message is a JSON object")
        return msg

    def _call(self, msg, ectx, raw=None):
        """Send a request and wait for its answer, answering the provider's calls (allows) meanwhile. One request at
        a time: a request made while answering one of this provider's callbacks (a policy calling the provider's
        pure function, say) is refused (fault failed), never left to deadlock."""
        if self._serving == threading.get_ident() or getattr(_CALLBACK, "depth", 0):
            raise Fault("failed", f"provider {getattr(self, 'id', '?')} can't be called while a provider's callback "
                        "is being answered (one request at a time; no waits across providers)")
        with self.lock:
            self._serving = threading.get_ident()
            try:
                return self._call_locked(msg, ectx, raw)
            finally:
                self._serving = None

    def _call_locked(self, msg, ectx, raw=None):
        if not self._in_step:
            raise Fault("failed", f"provider {self.id} is out of step with the host (an earlier exchange broke off)")
        rid = self.next_id + 1
        line = self._encode(dict(msg, id=rid))      # before the exchange starts: unsendable is a plain fault
        self.next_id = rid
        self._in_step = False
        return self._exchange(line, rid, ectx, raw)

    def _exchange(self, line, rid, ectx, raw=None):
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
                        result = self._answer(m, ectx)
                    except BaseException as ex:
                        pending, result = ex, False
                self._send({"reply": m["call"], "result": result})
                continue
            if m.get("id") != rid:
                raise Fault("failed", f"provider answered request {m.get('id')!r}, expected {rid}")
            if "bytes" in m and (type(m["bytes"]) is not int or m["bytes"] < 0):
                raise Fault("failed", "a byte frame's length is a non-negative int")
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
            chunk = self._out.read(n - len(out))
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

    # operations ------------------------------------------------------------------------------------------------
    def _effect_handler(self, name):
        def handler(ctx, **args):
            kind, v = self._call({"method": "invoke", "operation": name, "args": to_wire(args),
                                  "principal": ctx.principal}, ctx)
            if kind == "stream":
                return _RemoteReader(self, v)
            if kind == "writer":
                return _RemoteWriter(self, v)
            if kind == "bytes":
                return Bytes(v)
            return from_wire(v)
        return handler

    def _pure_handler(self, name):
        def handler(**args):
            kind, v = self._call({"method": "invoke", "operation": name, "args": to_wire(args), "principal": None},
                                 None)
            return from_wire(v)
        return handler

    def _canonicalizer(self, rtype):
        def canon(ref):
            kind, v = self._call({"method": "canonicalize", "type": rtype, "ref": ref}, None)
            if not isinstance(v, str):
                raise ValueError("no canonical identity")
            return v
        return canon

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        try:
            self._out.close()
        except OSError:
            pass


class _RemoteEnd:
    """A stream living in a provider process: each read is a request (demand-driven: the provider produces the next
    item only when asked)."""

    def __init__(self, provider, sid):
        self.p, self.sid = provider, sid


class _RemoteReader(_RemoteEnd, Reader):
    def read(self):
        kind, v = self.p._call({"method": "read", "stream": self.sid}, None)
        if kind == "end":
            return END
        if kind == "bytes":
            return v
        return from_wire(v)

    def close(self):
        try:
            self.p._call({"method": "close", "stream": self.sid}, None)
        except Fault:
            pass                    # (releasing a reader can't lose anything)


class _RemoteWriter(_RemoteEnd, Writer):
    def write(self, item):
        if self.p.write_frames and isinstance(item, (bytes, bytearray, Bytes)):
            data = item.data if isinstance(item, Bytes) else bytes(item)
            self.p._call({"method": "write", "stream": self.sid, "bytes": len(data)}, None, data)
        else:
            self.p._call({"method": "write", "stream": self.sid, "item": to_wire(item)}, None)

    def close(self):
        """Finish the stream: the provider commits what was written, and its failure is the close's fault (a writer
        can fail at the end: a file renamed in place, a request sent)."""
        self.p._call({"method": "close", "stream": self.sid}, None)

    def abort(self):
        """Abandon the stream: the provider discards what was written (never commits it)."""
        try:
            self.p._call({"method": "abort", "stream": self.sid}, None)
        except Fault:
            pass


ALLOWS_EACH_MAX = 100000   # resources one allows_each callback may ask about (more: refused, all false)

_CALLBACK = threading.local()      # depth of provider callbacks being answered on this thread


# ------------------------------------------------------------------------------------------- provider side

class _WireContext:
    """What a handler run by `serve` receives: the principal, and allows() answered by the host."""

    def __init__(self, conn, principal):
        self._conn, self.principal = conn, principal

    def allows(self, action, ref, args=None):
        from .host import RefValue
        if isinstance(ref, RefValue):
            ref = (ref.type, ref.ref)
        return self._conn.ask({"method": "allows", "action": action, "ref": {"type": ref[0], "ref": ref[1]}}) is True


class _Conn:
    def __init__(self, inp, out):
        self.inp, self.out, self.calls = inp, out, 0

    def send(self, msg, raw=None):
        self.out.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
        if raw is not None:
            self.out.write(raw)
        self.out.flush()

    def ask(self, msg):
        self.calls += 1
        k = self.calls
        self.send(dict(msg, call=k))
        line = self.inp.readline()
        m = json.loads(line) if line else {}
        return m.get("result") if m.get("reply") == k else None


def serve(provider, inp=None, out=None):
    """Run a Provider as a protocol process (until stdin closes)."""
    from .host import RefValue
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer
    conn = _Conn(inp, out)
    streams, next_stream = {}, [0]
    man = dict(provider.manifest(), write_frames=True)
    for rt in man["resource_types"]:
        rt["canonicalize"] = provider.resource_types[rt["name"]]["canonicalize"] is not None
    while True:
        line = inp.readline()
        if not line:
            for s in streams.values():
                if isinstance(s, Writer) and hasattr(s, "abort"):
                    s.abort()                       # abandoned, never committed
            return
        try:
            m = json.loads(line)
            rid, method = m.get("id"), m.get("method")
        except (ValueError, AttributeError):
            continue
        frame = None
        if method == "write" and "bytes" in m:
            k = m["bytes"]
            if type(k) is not int or k < 0:
                return                              # out of step: nothing after it can be trusted
            frame = inp.read(k)
            if len(frame) != k:
                return
        try:
            if method == "describe":
                conn.send({"id": rid, "result": man})
            elif method == "invoke":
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
                    conn.send({"id": rid, "stream": next_stream[0],
                               "direction": "reader" if isinstance(r, Reader) else "writer"})
                elif isinstance(r, (bytes, bytearray, Bytes)):
                    data = r.data if isinstance(r, Bytes) else bytes(r)
                    conn.send({"id": rid, "bytes": len(data)}, data)
                else:
                    conn.send({"id": rid, "result": to_wire(r)})
            elif method == "canonicalize":
                canon = provider.resource_types[m["type"]]["canonicalize"]
                conn.send({"id": rid, "result": canon(m["ref"])})
            elif method in ("read", "write", "close", "abort"):
                s = streams.get(m.get("stream"))
                if s is None:
                    raise Fault("closed", "no such stream")
                if method == "read":
                    x = s.read()
                    if x is END:
                        conn.send({"id": rid, "end": True})
                    elif isinstance(x, (bytes, bytearray, Bytes)):
                        data = x.data if isinstance(x, Bytes) else bytes(x)
                        conn.send({"id": rid, "bytes": len(data)}, data)
                    else:
                        conn.send({"id": rid, "item": to_wire(x)})
                elif method == "write":
                    s.write(Bytes(frame) if frame is not None else from_wire(m.get("item")))
                    conn.send({"id": rid, "result": None})
                elif method == "abort":
                    streams.pop(m.get("stream"), None)
                    (getattr(s, "abort", None) or s.close)()
                    conn.send({"id": rid, "result": None})
                else:
                    streams.pop(m.get("stream"), None)
                    s.close()
                    conn.send({"id": rid, "result": None})
            else:
                raise Fault("no_command", f"unknown method {method!r}")
        except Fault as f:
            conn.send({"id": rid, "error": {"code": f.code, "message": f.message}})
        except Exception as ex:
            conn.send({"id": rid, "error": {"code": "failed", "message": f"{type(ex).__name__}: {ex}"}})


__all__ = ["ProcessProvider", "serve", "to_wire", "from_wire"]
