import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import lisse
from lisse.extension import Provider, Writer, Reader, END
from lisse.sdk import serve
got = []
class W(Writer):
    def write(self, x): got.append(x)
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
@p.effect(output="Any", authorization={"action": "r"})
def count(ctx): return len(got)
serve(p)
