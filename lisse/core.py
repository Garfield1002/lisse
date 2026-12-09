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
    root = out[0]
    _check_scopes(root)
    return _mark_globals(root, frozenset(bound))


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
        for k in sorted(e):
            new[_key(k)] = None
            tasks.append(("data", e[k], new, k))
        return new
    raise CoreError(f"not JSON: {type(e).__name__}")


def _record(e, tasks, role="expr"):
    new = {}
    for k in sorted(e):
        new[_key(k)] = None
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
    _need(isinstance(p, list) and p and p[0] in PATTERN_HEADS,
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


# ------------------------------------------------------------------------------------------------- free variables

def free_vars(e, bound=frozenset()):
    """The identifiers a prepared expression reads that are not bound inside it (or in `bound`)."""
    out = set()
    work = [(e, frozenset(bound))]
    while work:
        e, b = work.pop()
        if isinstance(e, str):
            if e not in b:
                out.add(e)
        elif isinstance(e, dict):
            work.extend((x, b) for x in e.values())
        elif isinstance(e, list):
            h = e[0]
            if h == "quote":
                continue
            if h == "if":
                work.extend((x, b) for x in e[1:])
            elif h == "let":
                work.extend((x, b) for x in e[1].values())
                work.append((e[2], b | set(e[1])))
            elif h == "letrec":
                inner = b | set(e[1])
                work.extend((x, inner) for x in e[1].values())
                work.append((e[2], inner))
            elif h == "fn":
                inner = set(b)
                for p in e[1]:
                    if isinstance(p, dict):
                        for k in ("type", "default"):
                            if k in p:
                                work.append((p[k], frozenset(inner)))
                    inner.add(param_name(p))
                inner = frozenset(inner)
                work.append((e[2], inner))
                if len(e) == 4 and "returns" in e[3]:
                    work.append((e[3]["returns"], inner))
            elif h == "match":
                work.append((e[1], b))
                for pat, body in e[2:]:
                    work.extend((x, b) for x in _pattern_exprs(pat))
                    work.append((body, b | set(pattern_names(pat))))
            else:
                work.extend((x, b) for x in e)
    out.discard("_")
    return out


def _pattern_exprs(p):
    """The type expressions inside a pattern's check sub-patterns (evaluated in the scope outside the arm)."""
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
                out.append(q[1])
                work.append(q[2])
            elif h == "as":
                work.append(q[2])
    return out


def _check_scopes(root):
    """Per-function rules: a parameter's type or default may read only earlier parameters (not itself or later ones,
    so evaluation order is always parameter order); patterns bind each name once."""
    work = [root]
    while work:
        e = work.pop()
        if isinstance(e, dict):
            work.extend(e.values())
        elif isinstance(e, list):
            h = e[0]
            if h == "quote":
                continue
            if h == "fn":
                names = [param_name(p) for p in e[1]]
                for i, p in enumerate(e[1]):
                    if isinstance(p, dict):
                        later = {n for n in names[i:] if n != "_"}
                        for k in ("type", "default"):
                            if k in p:
                                bad = free_vars(p[k]) & later
                                _need(not bad, f"the {k} of parameter {p['name']} reads {', '.join(sorted(bad))}, "
                                      "which is not an earlier parameter")
                                work.append(p[k])
                work.append(e[2])
                if len(e) == 4:
                    work.extend(e[3].values())
            elif h == "match":
                work.append(e[1])
                for pat, body in e[2:]:
                    pattern_names(pat)
                    work.extend(_pattern_exprs(pat))
                    work.append(body)
            elif h in ("let", "letrec"):
                work.extend(e[1].values())
                work.append(e[2])
            else:
                work.extend(e[1:] if h == "if" else e)


def _mark_globals(root, bound):
    """Replace, in place, every identifier that no enclosing binder binds by a Global."""
    box = [root]
    work = [(box, 0, bound)]
    while work:
        holder, slot, b = work.pop()
        e = holder[slot]
        if type(e) is str:
            if e not in b:
                holder[slot] = Global(e)
        elif isinstance(e, dict):
            work.extend((e, k, b) for k in e)
        elif isinstance(e, list):
            h = e[0]
            if h == "quote":
                continue
            if h == "if":
                work.extend((e, i, b) for i in (1, 2, 3))
            elif h == "let":
                work.extend((e[1], k, b) for k in e[1])
                work.append((e, 2, b | set(e[1])))
            elif h == "letrec":
                inner = b | set(e[1])
                work.extend((e[1], k, inner) for k in e[1])
                work.append((e, 2, inner))
            elif h == "fn":
                inner = set(b)
                for p in e[1]:
                    if isinstance(p, dict):
                        for k in ("type", "default"):
                            if k in p:
                                work.append((p, k, frozenset(inner)))
                    inner.add(param_name(p))
                inner = frozenset(inner)
                work.append((e, 2, inner))
                if len(e) == 4 and "returns" in e[3]:
                    work.append((e[3], "returns", inner))
            elif h == "match":
                work.append((e, 1, b))
                for arm in e[2:]:
                    for holder2, slot2 in _pattern_slots(arm[0]):
                        work.append((holder2, slot2, b))
                    work.append((arm, 1, b | set(pattern_names(arm[0]))))
            else:
                work.extend((e, i, b) for i in range(len(e)))
    return box[0]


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
    return out


def load_program(j):
    """A program envelope {"lisse": 1, "expr": E} -> the prepared expression. Raises CoreError."""
    _need(isinstance(j, dict) and "lisse" in j, "a program is {\"lisse\": version, \"expr\": expression}")
    _need(j["lisse"] == VERSION, f"unsupported canonical version {j['lisse']!r} (this evaluator reads {VERSION})")
    _need(set(j) == {"lisse", "expr"}, "a program is {\"lisse\": version, \"expr\": expression}")
    return prepare(j["expr"])
