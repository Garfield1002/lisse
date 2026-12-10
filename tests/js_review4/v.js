// A task cancelled while its failed wait resumes still runs its next (elevated) effect
const { L, aoutcome, load, simple, sleep } = require("./common.js");
const D = load(process.argv[2]); const A = D.sources;
const log = [];
const rt = new L.Runtime();
rt.register(simple(D, "logp", "write", (ctx, a) => { log.push(a.get("text")); return null; }, { output: "Null", input: "{text: Str}" }));
const b = new L.Provider("org.example.bad", { namespace: "bad" });
b.effect("boom", { input: D.types["{}"], output: D.types["Any"] }, ctx => { throw new Error("boom"); });
rt.register(b);
const ctx = rt.create_context("agent", rt.evaluate(A.ask_writes), req => true);
(async () => {
  const r = await aoutcome(() => rt.execute_async(rt.evaluate(A.window_fail), ctx));
  console.log("poll(a) =", JSON.stringify(r), "writes =", JSON.stringify(log));
})();
