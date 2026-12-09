"""Values <-> JSON (SPEC §15). Every value encodes, including closures (free locals captured) and plans."""

from .values import (Fault, Tagged, Closure, Builtin, Command, Partial, Contracted, Plan, Context, Namespace, Ref,
                     Handle, NOPAY, is_num, norm, decode_json, well_formed)
from .core import free_vars, _val as _val_core, _pat, CoreError
from .types import valid_type
from .syntax import VERSION

MAX_DEPTH = 64


MAX_NODES = 1_000_000


class Flags:
    def __init__(self, max_nodes=MAX_NODES):
        self.authority = False
        self.left = max_nodes


def encode(v, flags=None, depth=0):
    if flags is None:
        flags = Flags()
    if depth > MAX_DEPTH:
        raise Fault("limit", "value nested too deeply to encode")
    flags.left -= 1
    if flags.left < 0:
        raise Fault("limit", "value too large to encode")
    d = depth + 1
    if v is None or isinstance(v, (bool, str)):
        return v
    if is_num(v):
        v = norm(v)
        return int(v) if isinstance(v, float) and v.is_integer() and abs(v) < 1e21 else v
    if isinstance(v, list):
        return [encode(x, flags, d) for x in v]
    if isinstance(v, dict):
        out = {k: encode(x, flags, d) for k, x in v.items()}
        return {"$record": out} if any(k.startswith("$") for k in v) else out
    if isinstance(v, Tagged):
        return {"$tag": v.tag} if not v.has_value else {"$tag": v.tag, "value": encode(v.value, flags, d)}
    if isinstance(v, Closure):
        fn = ["fn", v.params, v.ret, v.body]
        env = {}
        for name in sorted(free_vars(fn)):
            found, val = _env_get(v.env, name)
            if found:
                env[name] = encode(val, flags, d)
        _spend(flags, [v.params, v.ret, v.body])
        return {"$fn": {"params": v.params, "ret": v.ret, "body": v.body, "env": env}}
    if isinstance(v, Builtin):
        return {"$builtin": v.name}
    if isinstance(v, Command):
        return {"$cmd": v.name}
    if isinstance(v, Partial):
        return {"$partial": {"fn": encode(v.fn, flags, d), "bound": {k: encode(x, flags, d) for k, x in v.bound.items()}}}
    if isinstance(v, Contracted):
        _spend(flags, v.type)
        return {"$contract": {"type": v.type, "label": v.label, "fn": encode(v.fn, flags, d)}}
    if isinstance(v, Plan):
        return {"$plan": _enc_node(v.node, flags, d)}
    if isinstance(v, Context):
        return {"$context": v.name}
    if isinstance(v, Namespace):
        return {"$namespace": v.prefix}
    if isinstance(v, Ref):
        return {"$ref": {"type": v.type, "ref": encode(v.ref, flags, d)}}
    if isinstance(v, Handle):
        if flags is not None:
            flags.authority = True
        return {"$handle": {"kind": v.kind, "id": v.id}}
    raise Fault("internal", f"can't encode {type(v).__name__}")


def _spend(flags, j):
    from .eval import json_size
    flags.left -= json_size(j)
    if flags.left < 0:
        raise Fault("limit", "value too large to encode")


def _env_get(env, name):
    while env is not None:
        if env[0] == name:
            return True, env[1]
        env = env[2]
    return False, None


def _enc_node(node, flags, d):
    h = node[0]
    if h == "pure":
        return ["pure", encode(node[1], flags, d)]
    if h == "invoke":
        return ["invoke", node[1], encode(node[2], flags, d)]
    if h in ("map", "bind"):
        return [h, encode(node[1], flags, d)["$plan"], encode(node[2], flags, d)]
    if h == "all":
        return ["all", [encode(p, flags, d)["$plan"] for p in node[1]]]
    if h == "attempt":
        return ["attempt", encode(node[1], flags, d)["$plan"]]
    if h == "check":
        _spend(flags, node[1])
        return ["check", node[1], encode(node[2], flags, d)["$plan"]]
    raise Fault("internal", f"unknown plan node {h}")


def pack(v):
    """The envelope: {"twig": 2, "value": ..., "authority": bool} (authority: a handle is reachable)."""
    f = Flags()
    j = encode(v, f)
    return {"twig": VERSION, "value": j, "authority": f.authority}


# ------------------------------------------------------------------------------------------------------- decoding

def decode(j, host=None, depth=0):
    """JSON -> value. host gives command signatures for {"$cmd": name} (absent: Any -> Plan<Any>), and is the only
    way to get a handle back ({"$handle"} needs host.handle(kind, id) to vouch for it). Untrusted input is fine:
    anything malformed is a Fault, never another exception."""
    try:
        return _decode(j, host, depth)
    except Fault:
        raise
    except RecursionError:
        raise Fault("limit", "value nested too deeply to decode")
    except Exception as e:   # anything else is a malformed encoding, never the caller's crash
        raise Fault("arg", f"a malformed encoding ({type(e).__name__})")


def _decode(j, host=None, depth=0):
    if depth > MAX_DEPTH:
        raise Fault("limit", "value nested too deeply to decode")
    d = depth + 1
    if j is None or isinstance(j, (bool, int, float, str)):
        return decode_json(j)
    if isinstance(j, list):
        return [_decode(x, host, d) for x in j]
    if not isinstance(j, dict):
        raise Fault("arg", f"not JSON: {type(j).__name__}")
    special = [k for k in j if k.startswith("$")]
    if not special:
        return {well_formed(k): _decode(x, host, d) for k, x in j.items()}
    k = special[0]
    v = j[k]
    if k == "$record":
        _need(len(j) == 1 and isinstance(v, dict), "$record holds a record")
        return {well_formed(a): _decode(x, host, d) for a, x in v.items()}
    if k == "$tag":
        _need(isinstance(v, str) and v != "" and set(j) <= {"$tag", "value"}, "a bad $tag")
        v = well_formed(v)
        return Tagged(v, _decode(j["value"], host, d)) if "value" in j else Tagged(v)
    _need(len(j) == 1, f"{k} stands alone")
    if k == "$fn":
        _need(isinstance(v, dict) and set(v) == {"params", "ret", "body", "env"}, "a bad $fn")
        fn = ["fn", v["params"], v["ret"], v["body"]]
        try:
            _val_core(fn, 0, [0])
        except CoreError as e:
            raise Fault("bad_core", str(e))
        _need(isinstance(v["env"], dict), "a $fn's env is a record")
        env = None
        for name in sorted(v["env"]):
            env = (name, _decode(v["env"][name], host, d), env)
        return Closure(v["params"], v["ret"], v["body"], env)
    if k == "$builtin":
        from .builtins import SIGS
        _need(v in SIGS, f"unknown built-in {v!r}")
        return Builtin(v)
    if k == "$cmd":
        _need(isinstance(v, str), "a bad $cmd")
        sig = (host.commands.get(v) if host is not None else None) or {"input": "Any", "output": "Any"}
        return Command(v, sig)
    if k == "$partial":
        _need(isinstance(v, dict) and set(v) == {"fn", "bound"} and isinstance(v["bound"], dict), "a bad $partial")
        fn = _decode(v["fn"], host, d)
        _need(isinstance(fn, (Closure, Builtin, Command, Contracted, Partial)), "a $partial's fn is a function")
        bound = {well_formed(a): _decode(x, host, d) for a, x in v["bound"].items()}
        if isinstance(fn, Partial):     # normalise, as `@` does: never two layers, never a silent rebinding
            _need(not (set(fn.bound) & set(bound)), "a $partial rebinds a name its fn already binds")
            fn, bound = fn.fn, {**fn.bound, **bound}
        return Partial(fn, bound) if bound else fn
    if k == "$contract":
        t = v.get("type") if isinstance(v, dict) else None
        _need(valid_type(t) and isinstance(t, list) and t[0] == "Fn", "a $contract's type is an Fn type")
        fn = _decode(v["fn"], host, d)
        _need(isinstance(fn, (Closure, Builtin, Command, Contracted, Partial)), "a $contract's fn is a function")
        label = v.get("label", "contract")
        return Contracted(fn, t, well_formed(label) if isinstance(label, str) else "contract")
    if k == "$plan":
        return Plan(_dec_node(v, host, d))
    if k == "$context":
        from .core import CONTEXTS
        _need(v in CONTEXTS, "a bad $context")
        return Context(v)
    if k == "$namespace":
        _need(isinstance(v, str), "a bad $namespace")
        return Namespace(v)
    if k == "$ref":
        _need(isinstance(v, dict) and isinstance(v.get("type"), str) and "ref" in v, "a bad $ref")
        return Ref(well_formed(v["type"]), _decode(v["ref"], host, d))
    if k == "$handle":
        # a handle may be authority: an encoding naming one proves nothing, so only the host can give it back
        _need(isinstance(v, dict) and isinstance(v.get("kind"), str), "a bad $handle")
        vouch = getattr(host, "handle", None)
        if vouch is None:
            raise Fault("denied", "a handle can't be decoded without a host that vouches for it")
        h = vouch(v["kind"], v.get("id"))
        _need(isinstance(h, Handle), "the host refused the handle")
        return h
    raise Fault("arg", f"unknown special form {k}")


def _dec_node(n, host, d):
    _need(d <= MAX_DEPTH, "plan nested too deeply")
    _need(isinstance(n, list) and n and isinstance(n[0], str), "a bad plan node")
    h = n[0]
    if h == "pure" and len(n) == 2:
        return ("pure", _decode(n[1], host, d))
    if h == "invoke" and len(n) == 3 and isinstance(n[1], str) and isinstance(n[2], dict):
        # the arguments are a record; their contract is checked again when the plan runs (plans.py)
        return ("invoke", n[1], _decode(n[2], host, d))
    if h in ("map", "bind") and len(n) == 3:
        return (h, Plan(_dec_node(n[1], host, d + 1)), _decode(n[2], host, d))
    if h == "all" and len(n) == 2 and isinstance(n[1], list):
        return ("all", [Plan(_dec_node(x, host, d + 1)) for x in n[1]])
    if h == "attempt" and len(n) == 2:
        return ("attempt", Plan(_dec_node(n[1], host, d + 1)))
    if h == "check" and len(n) == 3 and valid_type(n[1]):
        return ("check", n[1], Plan(_dec_node(n[2], host, d + 1)))
    raise Fault("arg", f"a bad plan node {h!r}")


def _need(ok, msg):
    if not ok:
        raise Fault("arg", msg)
