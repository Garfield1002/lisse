//! cu-archive: a coreutils provider (see coreutils/PLAN.md). Placeholder until its workstream lands.
use lisse_provider::Provider;

fn main() {
    let p = Provider::new("org.lisse.coreutils.archive", "archive", "0.1");
    p.serve();
}
