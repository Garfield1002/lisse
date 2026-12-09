"""The core (SPEC §5): validation and free variables. The semantics are defined on this representation."""

from .types import valid_type
from .syntax import VERSION

MAX_CORE_DEPTH = 100
MAX_CORE_SIZE = 1_000_000

BINOPS = ("+", "-", "*", "/", "%", "==", "!=", "<", "<=", ">", ">=")
FIXED = {"lit": 2, "partial": 3, ".": 3, "?.": 4, "index": 3, "??": 3, "and": 3, "or": 3, "not": 2, "neg": 2,
         "if": 4, "let": 5, "is": 3, "do": 3, "strict": 2, "context": 2, "fn": 4}
FIXED.update({op: 3 for op in BINOPS})
CONTEXTS = ("Option", "Result", "Known", "List", "Plan")


class CoreError(ValueError):
    pass


def validate(core):
    """["twig", 2, expr] -> expr, or raise CoreError."""
    if not (isinstance(core, list) and len(core) == 3 and core[0] == "twig"):
        raise CoreError("a core is [\"twig\", version, expr]")
    if core[1] != VERSION:
        raise CoreError(f"unsupported version {core[1]!r} (this evaluator reads {VERSION})")
    size = [0]
    _val(core[2], 0, size)
    return core[2]


def _wf(s):
    """A name, key, field or tag: no lone surrogate (it couldn't be written as UTF-8, and JS would differ)."""
    _need(not any(0xD800 <= ord(c) <= 0xDFFF for c in s), "a lone surrogate in a name")
    return s


def _need(ok, msg):
    if not ok:
        raise CoreError(msg)


def _val(e, d, size):
    _need(d <= MAX_CORE_DEPTH, "too deep")
    size[0] += 1
    _need(size[0] <= MAX_CORE_SIZE, "too large")
    if e is None or isinstance(e, bool):
        return
    if isinstance(e, (int, float)):
        _need(e == e and abs(e) != float("inf"), "not a finite number")
        return
    if isinstance(e, str):
        size[0] += len(e)
        _need(e != "", "an empty variable name")
        _wf(e)
        return
    _need(isinstance(e, list) and e and isinstance(e[0], str), f"not an expression: {str(e)[:60]}")
    h = e[0]
    if h in FIXED:
        _need(len(e) == FIXED[h] or (h == "tag"), f"{h} takes {FIXED[h] - 1} parts")
    if h == "lit":
        size[0] += len(str(e[1]))
        return
    if h == "list":
        for x in e[1:]:
            _val(x, d + 1, size)
        return
    if h == "record":
        keys = set()
        for f in e[1:]:
            _need(isinstance(f, list) and len(f) == 2 and isinstance(f[0], str), "a record field is [key, expr]")
            _wf(f[0])
            _need(f[0] not in keys, f"field {f[0]} given twice")
            keys.add(f[0])
            _val(f[1], d + 1, size)
        return
    if h == "tag":
        _need(len(e) in (2, 3) and isinstance(e[1], str) and e[1] != "", "tag is [\"tag\", name] or [\"tag\", name, expr]")
        _wf(e[1])
        if len(e) == 3:
            _val(e[2], d + 1, size)
        return
    if h == "fn":
        params, ret, body = e[1], e[2], e[3]
        _need(isinstance(params, list), "fn parameters are a list")
        names = set()
        for p in params:
            _need(isinstance(p, list) and len(p) == 3, "a parameter is [pattern, type, default]")
            for n in _pat(p[0], d + 1):
                _need(n not in names, f"{n} is bound twice")
                names.add(n)
            _need(p[1] is None or valid_type(p[1]), "a bad parameter type")
            if p[2] is not None:
                _val(p[2], d + 1, size)
        _need(ret is None or valid_type(ret), "a bad return type")
        _val(body, d + 1, size)
        return
    if h == "call":
        _need(len(e) >= 2, "call needs a function")
        for x in e[1:]:
            _val(x, d + 1, size)
        return
    if h == "method":
        _need(len(e) >= 3 and isinstance(e[2], str), "method is [\"method\", recv, name, args...]")
        _wf(e[2])
        _val(e[1], d + 1, size)
        for x in e[3:]:
            _val(x, d + 1, size)
        return
    if h == ".":
        _need(isinstance(e[2], str) or (isinstance(e[2], int) and not isinstance(e[2], bool) and e[2] >= 0),
              "a field is a name or an index")
        if isinstance(e[2], str):
            _wf(e[2])
        _val(e[1], d + 1, size)
        return
    if h == "?.":
        _need(isinstance(e[2], str), "?. needs a temporary name")
        _val(e[1], d + 1, size)
        _val(e[3], d + 1, size)
        return
    if h == "let":
        _pat(e[1], d + 1)
        _need(e[2] is None or valid_type(e[2]), "a bad let type")
        _val(e[3], d + 1, size)
        _val(e[4], d + 1, size)
        return
    if h == "match":
        _val(e[1], d + 1, size)
        _need(len(e) >= 3, "a match needs an arm")
        for arm in e[2:]:
            _need(isinstance(arm, list) and len(arm) == 2, "an arm is [pattern, body]")
            _pat(arm[0], d + 1)
            _val(arm[1], d + 1, size)
        return
    if h == "is":
        _need(isinstance(e[2], str), "is takes a tag name")
        _val(e[1], d + 1, size)
        return
    if h == "do":
        if e[1] is not None:
            _val(e[1], d + 1, size)
        _stmts(e[2], d + 1, size)
        return
    if h == "context":
        _need(e[1] in CONTEXTS, f"unknown context {e[1]!r}")
        return
    if h in FIXED:
        for x in e[1:]:
            _val(x, d + 1, size)
        return
    raise CoreError(f"unknown form {h!r}")


def _stmts(s, d, size):
    _need(d <= MAX_CORE_DEPTH, "too deep")
    _need(isinstance(s, list) and s and isinstance(s[0], str), "a do statement is a list")
    h = s[0]
    if h in ("pure", "cont"):
        _need(len(s) == 2, f"{h} takes one expression")
        _val(s[1], d + 1, size)
    elif h == "seq":
        _need(len(s) == 3, "seq is [\"seq\", expr, rest]")
        _val(s[1], d + 1, size)
        _stmts(s[2], d + 1, size)
    elif h in ("bind", "let"):
        _need(len(s) == 5, f"{h} is [{h!r}, pattern, type, expr, rest]")
        _pat(s[1], d + 1)
        _need(s[2] is None or valid_type(s[2]), "a bad type")
        _val(s[3], d + 1, size)
        _stmts(s[4], d + 1, size)
    else:
        raise CoreError(f"unknown do statement {h!r}")


def _pat(p, d):
    """Validate a pattern; return the names it binds (no duplicates)."""
    _need(d <= MAX_CORE_DEPTH, "too deep")
    if isinstance(p, str):
        _need(p != "", "an empty name")
        _wf(p)
        return [] if p == "_" else [p]
    _need(isinstance(p, list) and p and isinstance(p[0], str), "a bad pattern")
    h = p[0]
    names = []
    if h == "tuple":
        for q in p[1:]:
            names += _pat(q, d + 1)
    elif h == "fields":
        for f in p[1:]:
            _need(isinstance(f, list) and len(f) == 2 and isinstance(f[0], str), "a pattern field is [key, pattern]")
            names += _pat(f[1], d + 1)
    elif h == "tag":
        _need(len(p) in (2, 3) and isinstance(p[1], str), "a bad tag pattern")
        if len(p) == 3:
            names += _pat(p[2], d + 1)
    elif h == "lit":
        _need(len(p) == 2, "a bad literal pattern")
    else:
        raise CoreError(f"unknown pattern {h!r}")
    _need(len(names) == len(set(names)), "a name bound twice in one pattern")
    return names


def pat_names(p):
    return _pat(p, 0)


# ------------------------------------------------------------------------------------------------- free variables

def free_vars(e, bound=frozenset()):
    """The variables e reads that aren't bound inside it (or in `bound`)."""
    out = set()
    _fv(e, set(bound), out)
    return out


def _fv(e, bound, out):
    if isinstance(e, str):
        if e not in bound:
            out.add(e)
        return
    if not isinstance(e, list) or not e:
        return
    h = e[0]
    if h in ("lit", "context"):
        return
    if h == "record":
        for _, x in e[1:]:
            _fv(x, bound, out)
        return
    if h == "tag":
        if len(e) == 3:
            _fv(e[2], bound, out)
        return
    if h == "fn":
        inner = set(bound)
        for p in e[1]:
            if p[2] is not None:
                _fv(p[2], inner, out)
            inner |= set(pat_names(p[0]))
        _fv(e[3], inner, out)
        return
    if h == "method":
        _fv(e[1], bound, out)
        for x in e[3:]:
            _fv(x, bound, out)
        return
    if h == ".":
        _fv(e[1], bound, out)
        return
    if h == "?.":
        _fv(e[1], bound, out)
        _fv(e[3], bound | {e[2]}, out)
        return
    if h == "let":
        _fv(e[3], bound, out)
        _fv(e[4], bound | set(pat_names(e[1])), out)
        return
    if h == "match":
        _fv(e[1], bound, out)
        for p, body in e[2:]:
            _fv(body, bound | set(pat_names(p)), out)
        return
    if h == "is":
        _fv(e[1], bound, out)
        return
    if h == "do":
        if e[1] is not None:
            _fv(e[1], bound, out)
        _fv_stmts(e[2], bound, out)
        return
    for x in e[1:]:
        _fv(x, bound, out)


def _fv_stmts(s, bound, out):
    h = s[0]
    if h in ("pure", "cont"):
        _fv(s[1], bound, out)
    elif h == "seq":
        _fv(s[1], bound, out)
        _fv_stmts(s[2], bound, out)
    else:
        _fv(s[3], bound, out)
        _fv_stmts(s[4], bound | set(pat_names(s[1])), out)
