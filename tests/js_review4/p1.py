# Python: when the source's async close fails, the sink's async close never runs
from common import *
log = []
rt = lisse.Runtime()
class BSrc(Reader):
    def read(self): return END
    async def close(self):
        log.append("src.close"); raise OSError("src close")
class BSink(Writer):
    def write(self, item): pass
    async def close(self):
        log.append("sink.close")
b = Provider("org.example.bad", namespace="bad")
b.effect("source")(lambda ctx: BSrc())
b.effect("sink")(lambda ctx: BSink())
rt.register(b)
ctx = rt.create_context("agent", rt.run("auth.allow_all"))
m = rt.run("do Extension { a <- bad.source({}); b <- bad.sink({}); <- attempt(stream.copy(a, b)) }")
r = asyncio.run(aoutcome(lambda: rt.execute_async(m, context=ctx)))
import gc; gc.collect()
print(r, log)
