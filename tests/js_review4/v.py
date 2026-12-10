from common import *
A = load(sys.argv[1])
log = []
rt = lisse.Runtime()
rt.register(simple("logp", "write", lambda ctx, text: log.append(text), output="Null", input_="{text: Str}"))
b = Provider("org.example.bad", namespace="bad")
def boom(ctx): raise OSError("boom")
b.effect("boom")(boom)
rt.register(b)
ctx = rt.create_context("agent", rt.evaluate(A["ask_writes"]), approve=lambda req: True)
r = asyncio.run(aoutcome(lambda: rt.execute_async(rt.evaluate(A["window_fail"]), context=ctx)))
print("poll(a) =", json.dumps(r), "writes =", log)
