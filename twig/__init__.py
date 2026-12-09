"""Twig v2: a small, interpreted, gradually typed, functional language. See docs/SPEC.md.

    import twig
    twig.evaluate("let double = x => x * 2; double(21)")          # 42
    twig.run("1 / 0")                                               # {"fault": {"code": "div_zero", ...}}
    host = twig.demo_host()
    plan = twig.evaluate('content.get({of: "a"})', host=host)
    twig.execute(plan, host, caller="user")                         # {"content": "hello"}
"""

from .values import Fault, dumps
from .syntax import parse, parse_type, ParseError, VERSION
from .core import validate, CoreError
from .eval import Budget, Ctx, Host
from .encoding import encode, decode, pack
from .host import MockHost, demo_host
from .boundary import from_host
from . import plans as _plans

__all__ = ["parse", "parse_type", "compile", "evaluate", "run", "execute", "encode", "decode", "pack", "dumps",
           "Fault", "ParseError", "CoreError", "Budget", "Host", "MockHost", "demo_host", "VERSION"]


def compile(src_or_core):  # noqa: A001
    """Source text or a core -> a validated core."""
    core = parse(src_or_core) if isinstance(src_or_core, str) else src_or_core
    try:
        validate(core)
    except CoreError as e:
        raise Fault("bad_core", str(e))
    return core


def evaluate(src_or_core, env=None, host=None, budget=None, ctx=None, values=None):
    """Evaluate to a value (raises Fault, or ParseError for bad source).
    env: free variables as encoded JSON (decoded here); values: free variables as Twig values, used as they are."""
    from .eval import ev
    from .values import decode_json
    core = compile(src_or_core)
    cx = ctx or Ctx(host, budget)
    env_chain = None
    if not isinstance(env or {}, dict) or not isinstance(values or {}, dict):
        raise Fault("arg", "env and values are records")
    for k, v in (env or {}).items():
        env_chain = (k, decode(v, cx.host), env_chain)
    for k, v in (values or {}).items():
        env_chain = (k, v, env_chain)
    try:
        return ev(cx, core[2], env_chain)
    except Fault:
        raise
    except RecursionError:
        raise Fault("depth", "evaluation nested too deeply")
    except Exception as e:   # SPEC §6.2: only faults leave the evaluator
        raise Fault("internal", f"internal error ({type(e).__name__})")


def run(src_or_core, env=None, host=None, budget=None):
    """Never raises (but for a parse error): {"ok": encoded value} or {"fault": {code, message}}."""
    try:
        v = evaluate(src_or_core, env, host, budget)
        return {"ok": encode(v)}
    except Fault as e:
        return {"fault": e.as_record()}


def execute(plan, host, caller, budget=None, ctx=None):
    """Execute a Plan against a host as `caller` (SPEC §11.3). Raises Fault on failure."""
    cx = ctx or Ctx(host, budget)
    if cx.host is not host:
        cx.host = host
    try:
        return _plans.execute(cx, plan, caller)
    except Fault:
        raise
    except RecursionError:
        raise Fault("depth", "plan nested too deeply")
    except Exception as e:
        raise Fault("internal", f"internal error ({type(e).__name__})")


def decide(src_or_core, env=None, host=None, budget=None, values=None):
    """A condition's outcome for an authorization engine: "true", "false" or "indeterminate".

    true/false (or known(true)/known(false)) are determinate. Everything else is "indeterminate": unknown(...),
    none, err(...), a non-Bool, any fault including running out of fuel. What an indeterminate allow or deny rule
    means is the host's policy (Grovy: fail closed), not the language's: equality stays ordinary equality.
    """
    from .values import Tagged
    try:
        v = evaluate(src_or_core, env, host, budget, values=values)
    except (Fault, ParseError):
        return "indeterminate"
    if isinstance(v, Tagged) and v.tag == "known" and v.has_value:
        v = v.value
    if v is True:
        return "true"
    if v is False:
        return "false"
    return "indeterminate"
