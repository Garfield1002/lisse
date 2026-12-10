//! cu-http: a coreutils provider (see coreutils/PLAN.md). Placeholder until its workstream lands.
use lisse_provider::Provider;

fn main() {
    let p = Provider::new("org.lisse.coreutils.http", "http", "0.1");
    p.serve();
}
