from common import *
A = load(sys.argv[1])
log = []
rt = lisse.Runtime()
class Rd(Reader):
    def read(self): return END
    def close(self): log.append("reader.close")
p = Provider("org.example.slowopen", namespace="slowopen")
async def op(ctx):
    await asyncio.sleep(0.05); log.append("opened"); return Rd()
p.effect("open")(op)
p.effect("status")(lambda ctx: ",".join(log))
rt.register(p)
ctx = rt.create_context("agent", rt.evaluate(A["allow_all"]))
r = asyncio.run(aoutcome(lambda: rt.execute_async(rt.evaluate(A["late_running"]), context=ctx)))
print("during:", json.dumps(r), "after:", log)
