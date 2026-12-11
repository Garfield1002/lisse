import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import lisse
from lisse.extension import Provider, Writer, Reader, END
from lisse.sdk import serve
from lisse.values import Tagged
got = []
class W(Writer):
    def write(self, x): got.append(x)
class Bad(Writer):
    """A writer whose end fails (a commit refused), and that says when it is abandoned."""
    def write(self, x): got.append(x)
    def close(self): raise lisse.Fault("conflict", "the target changed meanwhile")
    def abort(self): got.append("aborted")
class R(Reader):
    def __init__(s): s.i = 0
    def read(s):
        s.i += 1
        return b"chunk%d" % s.i if s.i <= 2 else END
p = Provider("org.example.rw", namespace="rw")
@p.effect(output="Any", authorization={"action": "w"})
def sink(ctx): return W()
@p.effect(output="Any", authorization={"action": "r"})
def source(ctx): return R()
@p.effect(output="Any", authorization={"action": "w"})
def bad_sink(ctx): return Bad()
@p.effect(output="Any", authorization={"action": "r"})
def count(ctx): return len(got)
@p.effect(output="Any", authorization={"action": "r"})
def items(ctx): return [x.data.decode() if isinstance(x, lisse.Bytes) else x for x in got]
@p.effect(input="{x: Any}", output="Any", authorization={"action": "r"})
def echo(ctx, x): return x
@p.effect(input="{name: Str}", output="Option<Str>", authorization={"action": "r"})
def env_var(ctx, name):
    v = os.environ.get(name)
    return Tagged("none") if v is None else Tagged("some", v)
serve(p)

