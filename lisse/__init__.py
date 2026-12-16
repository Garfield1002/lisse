"""Lisse: a functional language for seamless composition. See spec/.

    import lisse
    lisse.evaluate(["let", {"x": 20}, ["add", "x", 22]])            # 42: a canonical AST
    lisse.evaluate(lisse.parse("let x = 20; x + 22"))                 # the same, from surface syntax
"""

from .values import Fault, dumps, loads
from .core import prepare, load_program, free_vars, CoreError, VERSION
from .machine import Machine, Env
from . import stdlib as _stdlib
from . import plans as _plans      # noqa: F401  (registers effects)
from . import encoding as _encoding  # noqa: F401  (registers encode)
from .parser import ParseError
from .host import Host, HostCall, MockHost, RefValue, allow_all
from .runtime import Runtime
from .modules import DictLoader, DirectoryLoader
from .extension import Provider, LisseProvider, Cell, Reader, Writer, END, Bytes, RetainedLog
from . import intrinsics as _intrinsics  # noqa: F401  (registers the namespace `intrinsic`)
from . import textlib as _textlib  # noqa: F401  (registers text, regex, time, parse_num, parse_int, parse_json)
from .show import show

__all__ = ["machine", "prepare", "load_program", "evaluate", "run", "parse", "Fault", "CoreError", "Machine", "VERSION",
           "dumps", "loads", "free_vars", "standard_env", "Runtime", "Host", "HostCall", "MockHost", "ParseError",
           "allow_all", "DictLoader", "DirectoryLoader",
           "Provider", "LisseProvider", "Cell", "Reader", "Writer", "END", "Bytes",
           "RetainedLog", "RefValue", "show"]


def standard_env(host_values=None):
    """The global environment: the standard library, under the host's names (which shadow it)."""
    lib = dict(_stdlib.LIB)
    lib.update({"lisse:" + k: v for k, v in _stdlib.LIB.items()})
    env = Env(lib, None)
    if host_values:
        clash = sorted(k for k in host_values if k in lib)
        if clash:
            raise Fault("arg", f"a host can't redefine standard names: {', '.join(clash[:5])}")
        env = Env(dict(host_values), env, top=True)
    return env


def machine(host_values=None, poll=None):
    m = Machine(standard_env(host_values), poll=poll)
    m.check = _stdlib.LIB["check"]
    m.conforms = _stdlib.LIB["conforms"]
    return m


def evaluate(ast, values=None, host_values=None, poll=None):
    """Evaluate a canonical expression (validated first). values: free variables as Lisse values. Raises Fault
    (bad_core for an invalid AST)."""
    try:
        e = prepare(ast)
    except CoreError as ex:
        raise Fault("bad_core", str(ex))
    m = machine(host_values, poll)
    if values:
        if not all(type(k) is str and k for k in values):
            raise Fault("arg", "value names are non-empty strings")
        lib = _stdlib.LIB          # values may shadow host names, never the standard library
        clash = sorted(k for k in values if k in lib or k.startswith("lisse:"))
        if clash:
            raise Fault("arg", f"values can't redefine standard names: {', '.join(clash[:5])}")
    env = Env(dict(values), m.globals, top=True) if values else m.globals
    return m.run(e, env)


def _load_prelude():
    """Evaluate lisse/prelude.lis once: its public names join the library, its private ones serve the natives."""
    import os
    with open(os.path.join(os.path.dirname(__file__), "prelude.lis"), encoding="utf-8") as f:
        out = machine().run(prepare(parse(f.read())))
    _stdlib.PRELUDE.update(out["private"])
    clash = sorted(k for k in out["public"] if k in _stdlib.LIB and k not in _stdlib.PRELUDE_PUBLIC)
    if clash:
        raise RuntimeError(f"prelude redefines {clash}")
    _stdlib.LIB.update(out["public"])
    _stdlib.PRELUDE_PUBLIC.update(out["public"])     # a re-import replaces them


def parse(src):
    """Surface source -> canonical AST."""
    from .parser import parse as _parse
    return _parse(src)


def run(ast, values=None):
    """Never raises: {"ok": value} or {"fault": {code, message}}."""
    try:
        return {"ok": evaluate(ast, values)}
    except Fault as f:
        return {"fault": f.as_record()}


_load_prelude()
