const { L, show, aoutcome, load, simple, sleep, Fault } = require("./common.js");
const D = load(process.argv[2]); const A = D.sources;
const log = [];
const rt = new L.Runtime();
class Rd extends L.Reader { read() { return L.END; } close() { log.push("reader.close"); return null; } }
const p = new L.Provider("org.example.slowopen", { namespace: "slowopen" });
p.effect("open", { input: D.types["{}"], output: D.types["Any"] }, async ctx => { await sleep(50); log.push("opened"); return new Rd(); });
p.effect("status", { input: D.types["{}"], output: D.types["Any"] }, ctx => log.join(","));
rt.register(p);
const ctx = rt.create_context("agent", rt.evaluate(A.allow_all));
(async () => {
  const r = await aoutcome(() => rt.execute_async(rt.evaluate(A.late_running), ctx));
  console.log("during:", JSON.stringify(r), "after:", JSON.stringify(log));
})();
