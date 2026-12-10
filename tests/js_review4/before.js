const { L, aoutcome, load, simple, sleep } = require("./common.js");
const D = load(process.argv[2]); const A = D.sources;
const log = []; const rt = new L.Runtime();
rt.register(simple(D, "logp", "write", (ctx, a) => { log.push(a.get("text")); return null; }, { output: "Null", input: "{text: Str}" }));
const ctx = rt.create_context("agent", rt.evaluate(A.allow_all));
(async () => { const ac = new AbortController(); ac.abort();
  const r = await aoutcome(() => rt.execute_async(rt.evaluate(A.main_sudo_free), ctx, null, { signal: ac.signal }));
  console.log(JSON.stringify(r), JSON.stringify(log)); })();
