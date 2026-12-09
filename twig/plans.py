"""Plans: inspecting (pure) and executing (host only) effect descriptions (SPEC §11)."""

from .values import Fault, Tagged, Plan, describe
from . import eval as E

MAX_PLAN_DEPTH = 500


def effects(cx, plan):
    """{known: [{cmd, args}...], dynamic: Bool}: the invocations visible without running anything."""
    known = []
    dynamic = _walk(cx, plan, known, 0)
    return cx.built({"known": known, "dynamic": dynamic})


def _walk(cx, p, known, depth):
    if depth > MAX_PLAN_DEPTH:
        raise Fault("depth", "plan nested too deeply")
    cx.charge(1)
    node = p.node
    h = node[0]
    if h == "pure":
        return False
    if h == "invoke":
        known.append({"cmd": node[1], "args": node[2]})
        return False
    if h in ("map", "attempt"):
        return _walk(cx, node[1], known, depth + 1)
    if h == "check":
        return _walk(cx, node[2], known, depth + 1)
    if h == "bind":
        _walk(cx, node[1], known, depth + 1)
        return True
    if h == "all":
        dyn = False
        for q in node[1]:
            dyn = _walk(cx, q, known, depth + 1) or dyn
        return dyn
    raise Fault("internal", f"unknown plan node {h}")


def execute(cx, plan, caller):
    """Run a plan: every invoke goes to cx.host.invoke(caller, cmd, args), which authorizes it; every continuation
    is evaluated by the pure evaluator on the same budget. Returns the result or raises a Fault."""
    if not isinstance(plan, Plan):
        raise Fault("type", f"execute: expected a Plan, got {describe(plan)}")
    return _run(cx, plan, caller, 0)


def _run(cx, p, caller, depth):
    while True:
        if depth > MAX_PLAN_DEPTH:
            raise Fault("depth", "plan nested too deeply")
        cx.charge(1)
        node = p.node
        h = node[0]
        if h == "pure":
            return node[1]
        if h == "invoke":
            cx.budget.effect()
            cmd, args = node[1], node[2]
            sig = cx.host.commands.get(cmd)
            if not isinstance(args, dict):
                raise Fault("type", f"{cmd}: the arguments are a record")
            if sig is not None:
                # checked when the call was built, and again here: a plan may come from an untrusted encoding
                cx.conform(sig.get("input", "Any"), args, f"{cmd} input")   # validates; the host gets args as built
            r = cx.host.invoke(caller, cmd, args)
            from .boundary import from_host
            # host JSON is read by the declared output type (legacy $unknown/$err/null become tagged), then checked
            r = from_host(r, sig.get("output", "Any") if sig else "Any", cx.host, f"{cmd} output")
            if sig is not None:
                r = cx.conform(sig.get("output", "Any"), r, f"{cmd} output (the host's fault)")
            return r
        if h == "map":
            x = _run(cx, node[1], caller, depth + 1)
            return E.call(cx, node[2], [x])
        if h == "bind":
            x = _run(cx, node[1], caller, depth + 1)
            q = E.call(cx, node[2], [x])
            if not isinstance(q, Plan):
                raise Fault("context", f"a Plan continuation gave {describe(q)}, not a Plan")
            p = q          # tail position: loop instead of recursing
            continue
        if h == "all":
            return cx.built([_run(cx, q, caller, depth + 1) for q in node[1]])
        if h == "attempt":
            try:
                return Tagged("ok", _run(cx, node[1], caller, depth + 1))
            except Fault as e:
                if e.fatal:
                    raise
                return Tagged("err", e.as_record())
        if h == "check":
            return cx.conform(node[1], _run(cx, node[2], caller, depth + 1), "the plan's result")
        raise Fault("internal", f"unknown plan node {h}")
