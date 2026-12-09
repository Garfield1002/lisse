"""Values <-> JSON (SPEC §15). Every value encodes, including closures (free locals captured) and plans."""

from .values import (Fault, Tagged, Closure, Builtin, Command, Partial, Contracted, Plan, Context, Namespace, Ref,
                     Handle, NOPAY, is_num, norm, decode_json, well_formed)
from .core import free_vars, _val as _val_core, _pat, CoreError
from .types import valid_type
from .syntax import VERSION

MAX_DEPTH = 64


class Flags:
    def __init__(self):
        self.authority = False


def encode(v, flags=None, depth=0):
    if depth > MAX_DEPTH:
        raise Fault("limit", "value nested too deeply to encode")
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
        return {"$fn": {"params": v.params, "ret": v.ret, "body": v.body, "env": env}}
    if isinstance(v, Builtin):
        return {"$builtin": v.name}
    if isinstance(v, Command):
        return {"$cmd": v.name}
    if isinstance(v, Partial):
        return {"$partial": {"fn": encode(v.fn, flags, d), "bound": {k: encode(x, flags, d) for k, x in v.bound.items()}}}
    if isinstance(v, Contracted):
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
        return ["check", node[1], encode(node[2], flags, d)["$plan"]]
    raise Fault("internal", f"unknown plan node {h}")


def pack(v):
    """The envelope: {"twig": 2, "value": ..., "authority": bool} (authority: a handle is reachable)."""
    f = Flags()
    j = encode(v, f)
    return {"twig": VERSION, "value": j, "authority": f.authority}


# ------------------------------------------------------------------------------------------------------- decoding

def decode(j, host=None, depth=0):
    """JSON -> value. host gives command signatures for {"$cmd": name} (absent: Any -> Plan<Any>)."""
    if depth > MAX_DEPTH:
        raise Fault("limit", "value nested too deeply to decode")
    d = depth + 1
    if j is None or isinstance(j, (bool, int, float, str)):
        return decode_json(j)
    if isinstance(j, list):
        return [decode(x, host, d) for x in j]
    if not isinstance(j, dict):
        raise Fault("arg", f"not JSON: {type(j).__name__}")
    special = [k for k in j if k.startswith("$")]
    if not special:
        return {well_formed(k): decode(x, host, d) for k, x in j.items()}
    k = special[0]
    v = j[k]
    if k == "$record":
        _need(len(j) == 1 and isinstance(v, dict), "$record holds a record")
        return {well_formed(a): decode(x, host, d) for a, x in v.items()}
    if k == "$tag":
        _need(isinstance(v, str) and set(j) <= {"$tag", "value"}, "a bad $tag")
        return Tagged(v, decode(j["value"], host, d)) if "value" in j else Tagged(v)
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
            env = (name, decode(v["env"][name], host, d), env)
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
        return Partial(decode(v["fn"], host, d), {a: decode(x, host, d) for a, x in v["bound"].items()})
    if k == "$contract":
        _need(isinstance(v, dict) and valid_type(v.get("type")), "a bad $contract")
        return Contracted(decode(v["fn"], host, d), v["type"], v.get("label", "contract"))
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
        return Ref(v["type"], decode(v["ref"], host, d))
    if k == "$handle":
        _need(isinstance(v, dict) and isinstance(v.get("kind"), str), "a bad $handle")
        return Handle(v["kind"], v.get("id"))
    raise Fault("arg", f"unknown special form {k}")


def _dec_node(n, host, d):
    _need(isinstance(n, list) and n and isinstance(n[0], str), "a bad plan node")
    h = n[0]
    if h == "pure" and len(n) == 2:
        return ("pure", decode(n[1], host, d))
    if h == "invoke" and len(n) == 3 and isinstance(n[1], str):
        return ("invoke", n[1], decode(n[2], host, d))
    if h in ("map", "bind") and len(n) == 3:
        return (h, Plan(_dec_node(n[1], host, d + 1)), decode(n[2], host, d))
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
