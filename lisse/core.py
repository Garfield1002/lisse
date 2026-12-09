"""The canonical AST (spec/core.md): validation, preparation and free variables.

A canonical expression is JSON:
    number, true/false, null      itself
    "name"                        an identifier
    {"k": e, ...}                 a record; values evaluated in code-point order of the keys
    ["quote", data]               data, unevaluated
    ["fn", [param...], body]      a closure; ["fn", params, body, {"returns": T}] with a return contract
    ["let", {"x": e...}, body]    non-recursive binding
    ["letrec", {"f": e...}, body] recursive binding
    ["if", c, a, b]               conditional (c must be a Bool)
    ["match", e, [pat, body]...]  pattern matching
    [f, a...]                     application (f any expression), arguments left to right

Everything here is iterative, so a deeply nested AST (a long chain of `let`s, a generated expression) can't exhaust
the host stack.
"""

from .values import Fault, norm, SAFE

VERSION = 1
SPECIAL = frozenset(("quote", "fn", "let", "letrec", "if", "match"))
PATTERN_HEADS = frozenset(("quote", "list", "tag", "check", "as"))


class CoreError(ValueError):
    pass


class Global(str):
    """An identifier no enclosing binder binds (interpreter-private): looked up in the top environment directly,
    so its cost doesn't grow with the depth of the local scope. It is still a str: as JSON it is the name."""
    __slots__ = ()


STD_PREFIX = "lisse:"     # lisse:NAME is always the standard library's NAME: it can't be bound


def _ident(s, what="a name", binding=True):
    if not isinstance(s, str) or s == "":
        raise CoreError(f"{what} must be a non-empty string")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in s):
        raise CoreError(f"a lone surrogate in {what}")
    if s in SPECIAL:
        raise CoreError(f"{s!r} is a special form, not a name")
    if binding and s.startswith(STD_PREFIX):
        raise CoreError(f"{s!r} can't be bound: lisse:NAME always means the standard library's NAME")
    return s


def _key(s):
    if not isinstance(s, str):
        raise CoreError("a record key is a string")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in s):
        raise CoreError("a lone surrogate in a key")
    return s


def _num(x):
    if isinstance(x, float) and x != x or x in (float("inf"), float("-inf")):
        raise CoreError("not a finite number")
    try:
        return norm(x)
    except Fault:
        raise CoreError("a number out of range")


def prepare(expr, bound=()):
    """Validate a canonical expression and return the interpreter's copy of it: numbers normalised, record keys
    (and let/letrec groups) in code-point order, identifiers no binder binds marked Global. `bound`: names the
    caller will bind around it (they stay ordinary identifiers). Raises CoreError."""
    out = [None]
    # tasks: (role, node, container, slot); role in expr | pat | data | params | fnopts
    tasks = [("expr", expr, out, 0)]
    while tasks:
        role, e, box, slot = tasks.pop()
        if role == "data":
            box[slot] = _data(e, tasks)
        elif role == "expr":
            box[slot] = _expr(e, tasks)
        elif role == "pat":
            box[slot] = _pat(e, tasks)
        else:
            raise CoreError(f"internal: role {role}")
    return _mark_globals(out[0], frozenset(bound))


def _data(e, tasks):
    if e is None or isinstance(e, bool):
        return e
    if isinstance(e, (int, float)):
        return _num(e)
    if isinstance(e, str):
        if any(0xD800 <= ord(c) <= 0xDFFF for c in e):
            raise CoreError("a lone surrogate in a string")
        return e
    if isinstance(e, list):
        new = [None] * len(e)
        for i, x in enumerate(e):
            tasks.append(("data", x, new, i))
        return new
    if isinstance(e, dict):
        new = {}
        for k in _sorted_keys(e):
            new[k] = None
            tasks.append(("data", e[k], new, k))
        return new
    raise CoreError(f"not JSON: {type(e).__name__}")


def _sorted_keys(e):
    for k in e:
        _key(k)
    return sorted(e)


def _record(e, tasks, role="expr"):
    new = {}
    for k in _sorted_keys(e):
        new[k] = None
        tasks.append((role, e[k], new, k))
    return new


def _expr(e, tasks):
    if e is None or isinstance(e, bool):
        return e
    if isinstance(e, (int, float)):
        return _num(e)
    if isinstance(e, str):
        return _ident(e, "an identifier", binding=False)
    if isinstance(e, dict):
        return _record(e, tasks)
    if not isinstance(e, list):
        raise CoreError(f"not JSON: {type(e).__name__}")
    if not e:
        raise CoreError("an empty array is not an expression (an empty list is [\"list\"] or [\"quote\", []])")
    h = e[0]
    if isinstance(h, str) and h in SPECIAL:
        return _special(h, e, tasks)
    new = [None] * len(e)
    for i, x in enumerate(e):
        tasks.append(("expr", x, new, i))
    return new


def _need(ok, msg):
    if not ok:
        raise CoreError(msg)


def _special(h, e, tasks):
    if h == "quote":
        _need(len(e) == 2, "quote takes one datum")
        new = ["quote", None]
        tasks.append(("data", e[1], new, 1))
        return new
    if h == "if":
        _need(len(e) == 4, "if is [\"if\", condition, then, else]")
        new = ["if", None, None, None]
        for i in (1, 2, 3):
            tasks.append(("expr", e[i], new, i))
        return new
    if h in ("let", "letrec"):
        _need(len(e) == 3 and isinstance(e[1], dict), f"{h} is [\"{h}\", {{name: expr, ...}}, body]")
        for k in e[1]:
            _ident(k, "a bound name")
            _need(k != "_", f"{h} can't bind _")
        new = [h, _record(e[1], tasks), None]
        tasks.append(("expr", e[2], new, 2))
        return new
    if h == "fn":
        _need(len(e) in (3, 4), "fn is [\"fn\", [params...], body] or [\"fn\", [params...], body, {returns: T}]")
        _need(isinstance(e[1], list), "fn parameters are a list")
        params, seen = [], set()
        for p in e[1]:
            if isinstance(p, str):
                name = _ident(p, "a parameter name")
                params.append(name)
            else:
                _need(isinstance(p, dict) and "name" in p and set(p) <= {"name", "type", "default"},
                      "a parameter is a name or {name, type?, default?}")
                name = _ident(p["name"], "a parameter name")
                q = {"name": name}
                for k in ("default", "type"):
                    if k in p:
                        q[k] = None
                        tasks.append(("expr", p[k], q, k))
                params.append(q)
            _need(name == "_" or name not in seen, f"parameter {name} is given twice")
            seen.add(name)
        new = ["fn", params, None]
        tasks.append(("expr", e[2], new, 2))
        if len(e) == 4:
            _need(isinstance(e[3], dict) and set(e[3]) <= {"returns"}, "fn options are {returns: T}")
            opts = {}
            if "returns" in e[3]:
                opts["returns"] = None
                tasks.append(("expr", e[3]["returns"], opts, "returns"))
            new.append(opts)
        return new
    if h == "match":
        _need(len(e) >= 3, "match is [\"match\", expr, [pattern, body]...] with at least one arm")
        new = ["match", None]
        tasks.append(("expr", e[1], new, 1))
        for arm in e[2:]:
            _need(isinstance(arm, list) and len(arm) == 2, "a match arm is [pattern, body]")
            a = [None, None]
            tasks.append(("pat", arm[0], a, 0))
            tasks.append(("expr", arm[1], a, 1))
            new.append(a)
        return new
    raise CoreError(f"internal: special {h}")


def _pat(p, tasks):
    if p is None or isinstance(p, bool):
        return p
    if isinstance(p, (int, float)):
        return _num(p)
    if isinstance(p, str):
        return _ident(p, "a pattern name")
    if isinstance(p, dict):
        return _record(p, tasks, "pat")
    _need(isinstance(p, list) and p and isinstance(p[0], str) and p[0] in PATTERN_HEADS,
          "a pattern is a name, _, a literal, [\"quote\", d], [\"list\", p...], {k: p}, [\"tag\", name, p?], "
          "[\"check\", T, p] or [\"as\", name, p]")
    h = p[0]
    if h == "quote":
        _need(len(p) == 2, "a quote pattern takes one datum")
        new = ["quote", None]
        tasks.append(("data", p[1], new, 1))
        return new
    if h == "list":
        new = ["list"] + [None] * (len(p) - 1)
        for i in range(1, len(p)):
            tasks.append(("pat", p[i], new, i))
        return new
    if h == "tag":
        _need(len(p) in (2, 3), "a tag pattern is [\"tag\", name] or [\"tag\", name, pattern]")
        _need(isinstance(p[1], str) and p[1] != "", "a tag name is a non-empty string")
        _key(p[1])
        new = ["tag", p[1]] + ([None] if len(p) == 3 else [])
        if len(p) == 3:
            tasks.append(("pat", p[2], new, 2))
        return new
    if h == "check":
        _need(len(p) == 3, "a check pattern is [\"check\", type, pattern]")
        new = ["check", None, None]
        tasks.append(("expr", p[1], new, 1))
        tasks.append(("pat", p[2], new, 2))
        return new
    _need(len(p) == 3, "an as pattern is [\"as\", name, pattern]")
    _ident(p[1], "a pattern name")
    _need(p[1] != "_", "as needs a name")
    new = ["as", p[1], None]
    tasks.append(("pat", p[2], new, 2))
    return new


def pattern_names(p):
    """The names a (prepared) pattern binds, in order; also checks none is bound twice."""
    names, work = [], [p]
    while work:
        q = work.pop()
        if isinstance(q, str):
            if q != "_":
                names.append(q)
        elif isinstance(q, dict):
            work.extend(reversed([q[k] for k in q]))
        elif isinstance(q, list):
            h = q[0]
            if h == "list":
                work.extend(reversed(q[1:]))
            elif h == "tag" and len(q) == 3:
                work.append(q[2])
            elif h == "check":
                work.append(q[2])
            elif h == "as":
                names.append(q[1])
                work.append(q[2])
    if len(names) != len(set(names)):
        raise CoreError("a name is bound twice in one pattern")
    return names


def param_name(p):
    return p if isinstance(p, str) else p["name"]


# ------------------------------------------------------------------------------------------- scope walking

FORBIDDEN = object()    # a binder marking a parameter that a type/default may not read (itself or a later one)


def _walk(root, bound, on_ident):
    """Visit every identifier of a prepared expression with its innermost binder: on_ident(holder, slot, name,
    binder) where binder is None (free), True (bound) or FORBIDDEN. Linear in the size of the AST: scopes are a
    counter of live binders per name, entered and left through markers on the work stack."""
    live = {}
    for n in bound:
        live.setdefault(n, []).append(True)
    box = [root]
    work = [("node", box, 0)]

    def enter(names, tag=True):
        for n in names:
            live.setdefault(n, []).append(tag)

    def leave(names):
        for n in names:
            live[n].pop()
    while work:
        task = work.pop()
        kind = task[0]
        if kind == "enter":
            enter(task[1], task[2])
            continue
        if kind == "leave":
            leave(task[1])
            continue
        if kind == "bind":
            live[task[1]][-1] = True
            continue
        _, holder, slot = task
        e = holder[slot]
        if isinstance(e, str):
            stack = live.get(e)
            on_ident(holder, slot, e, stack[-1] if stack else None)
        elif isinstance(e, dict):
            work.extend(("node", e, k) for k in reversed(list(e)))
        elif isinstance(e, list):
            h = e[0]
            if h == "quote":
                continue
            if h == "if":
                work.extend(("node", e, i) for i in (3, 2, 1))
            elif h == "let":
                names = list(e[1])
                work += [("leave", names), ("node", e, 2), ("enter", names, True)]
                work.extend(("node", e[1], k) for k in reversed(names))
            elif h == "letrec":
                names = list(e[1])
                work += [("leave", names), ("node", e, 2)]
                work.extend(("node", e[1], k) for k in reversed(names))
                work.append(("enter", names, True))
            elif h == "fn":
                # every parameter starts FORBIDDEN (a type/default may not read itself or a later one); binding
                # parameter i turns its entry into an ordinary binder. Linear in the number of parameters.
                names = [param_name(p) for p in e[1]]
                real = [n for n in names if n != "_"]
                seq = [("enter", real, FORBIDDEN)]
                for i, p in enumerate(e[1]):
                    if isinstance(p, dict):
                        for k in ("default", "type"):
                            if k in p:
                                seq.append(("node", p, k))
                    if names[i] != "_":
                        seq.append(("bind", names[i]))
                seq.append(("node", e, 2))
                if len(e) == 4 and "returns" in e[3]:
                    seq.append(("node", e[3], "returns"))
                seq.append(("leave", real))
                work.extend(reversed(seq))
            elif h == "match":
                seq = [("node", e, 1)]
                for arm in e[2:]:
                    names = pattern_names(arm[0])
                    seq.extend(("node", hd, sl) for hd, sl in _pattern_slots(arm[0]))
                    seq += [("enter", names, True), ("node", arm, 1), ("leave", names)]
                work.extend(reversed(seq))
            else:
                work.extend(("node", e, i) for i in reversed(range(len(e))))
    return box[0]


def free_vars(e, bound=frozenset()):
    """The identifiers a prepared expression reads that are not bound inside it (or in `bound`)."""
    out = set()

    def on(holder, slot, name, binder):
        if binder is None and name != "_":
            out.add(name)
    _walk(e, bound, on)
    return out


def _mark_globals(root, bound):
    """Replace, in place, every identifier no enclosing binder binds by a Global; refuse a parameter type or
    default that reads its own parameter or a later one."""
    def on(holder, slot, name, binder):
        if binder is None:
            holder[slot] = Global(name)
        elif binder is FORBIDDEN:
            raise CoreError(f"a parameter's type or default reads {name}, which is not an earlier parameter")
    return _walk(root, bound, on)


def _pattern_slots(p):
    """(holder, slot) of each type expression inside a pattern's check sub-patterns."""
    out, work = [], [p]
    while work:
        q = work.pop()
        if isinstance(q, dict):
            work.extend(q.values())
        elif isinstance(q, list):
            h = q[0]
            if h == "list":
                work.extend(q[1:])
            elif h == "tag" and len(q) == 3:
                work.append(q[2])
            elif h == "check":
                out.append((q, 1))
                work.append(q[2])
            elif h == "as":
                work.append(q[2])
    out.reverse()
    return out


def is_version(v):
    """The canonical version, as a JSON number (1 and 1.0 are one number: JSON and JavaScript can't tell them apart;
    true is not a number)."""
    return type(v) in (int, float) and v == VERSION


def load_program(j):
    """A program envelope {"lisse": 1, "expr": E} -> the prepared expression. Raises CoreError."""
    _need(isinstance(j, dict) and "lisse" in j, "a program is {\"lisse\": version, \"expr\": expression}")
    _need(is_version(j["lisse"]), f"unsupported canonical version {j['lisse']!r} (this evaluator reads {VERSION})")
    _need(set(j) == {"lisse", "expr"}, "a program is {\"lisse\": version, \"expr\": expression}")
    return prepare(j["expr"])
