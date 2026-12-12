#!/usr/bin/env python3
"""Benchmarks for cu-utils (spec/composition.md §6, §8): measurement only.

    python3 coreutils/bench.py                       # print the tables
    python3 coreutils/bench.py --write               # and write coreutils/findings/bench.md
    python3 coreutils/bench.py --quick               # smaller sizes, fewer repetitions (a smoke run)

(a) the content consumers natively (cu-utils, through lib/cun.lis) and in Lisse (lib/cu.lis) on files of a few
    sizes: wc, grep, hash, diff (Lisse only up to --lisse-max bytes: past that it takes minutes);
(b) the cost of one call: a trivial operation of an in-process Python provider, of a Python provider process
    (protocol v1), of a Rust provider process (cu-env), and a nested call made by cu-utils (utils.stat of the same
    resource: the outer call plus one nested call);
(c) copy throughput: a host pipe between two cu-fs streams (utils.cp), stream.copy in Lisse (cu.cp), and reading a
    stream into Lisse.

Each figure is the median of --reps runs (wall clock, the whole execution as a program sees it). Run it on a quiet
machine; the providers are the binaries under --bin (default coreutils/target/debug: debug builds).
"""

import argparse
import io
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "tests"))

import lisse  # noqa: E402
import lsh  # noqa: E402
from lisse.sdk import ProcessProvider  # noqa: E402

OUT = os.path.join(HERE, "findings", "bench.md")
V1PROV = os.path.join(ROOT, "tests", "providers", "v1prov.py")


def q(s):
    return lisse.show(s)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1000 or unit == "GB":
            return f"{n:g} {unit}"
        n /= 1000
    return str(n)


def text(size, seed=1):
    """`size` bytes of text lines (words of a small vocabulary, 20-80 characters a line)."""
    rnd = random.Random(seed)
    words = ["alpha", "beta", "gamma", "delta", "lisse", "stream", "provider", "host", "café", "été", "42", "x"]
    out, n = [], 0
    while n < size:
        line = " ".join(rnd.choice(words) for _ in range(rnd.randrange(3, 12))) + "\n"
        b = line.encode()
        out.append(b)
        n += len(b)
    return b"".join(out)[:size]


def timed(fn, reps):
    ts = []
    for _ in range(reps):
        t = time.perf_counter()
        fn()
        ts.append(time.perf_counter() - t)
    return statistics.median(ts)


def fmt_s(t):
    if t is None:
        return "-"
    return f"{t * 1000:.1f} ms" if t < 1 else f"{t:.2f} s"


def in_process_provider():
    p = lisse.Provider("org.bench.local", namespace="local")

    @p.effect(input="{}", output="Int", authorization={"action": "bench.read"})
    def ping(ctx):
        return 1
    return p


def bench(a):
    tmp = tempfile.mkdtemp(prefix="cu-bench-")
    procs = []

    def v1():
        pp = ProcessProvider([sys.executable, V1PROV, "v1", "concurrent"])
        procs.append(pp)
        return pp
    s = lsh.Session("allow-all", bin_dir=a.bin, out=io.StringIO(), err=io.StringIO(),
                    provider_stderr=subprocess.DEVNULL, extra=[in_process_provider, v1])
    rows_a, rows_b, rows_c, rows_d = [], [], [], []
    try:
        names = {p.namespace for p in s.rt.providers.values()}
        if not {"utils", "fs", "env"} <= names:
            raise SystemExit(f"needs cu-utils, cu-fs and cu-env under {a.bin} (cargo build); skipped: {s.skipped}")
        F = lambda p: f'ref("File", {q(p)})'                                      # noqa: E731
        # (a) content consumers ------------------------------------------------------------------------------------
        for size in a.sizes:
            data = text(size)
            p1, p2 = os.path.join(tmp, f"a{size}"), os.path.join(tmp, f"b{size}")
            with open(p1, "wb") as f:
                f.write(data)
            lines = data.split(b"\n")                                     # b: a few lines changed
            rnd = random.Random(2)
            for _ in range(5):
                i = rnd.randrange(len(lines))
                lines[i] = b"changed " + lines[i]
            with open(p2, "wb") as f:
                f.write(b"\n".join(lines))
            r, r2 = F(p1), F(p2)
            cases = [("wc", f"cun.wc({r})", f"cu.wc({r})"),
                     ("grep (substring)", f'cun.grep({r}, "gamma delta")', f'cu.grep({r}, "gamma delta")'),
                     ("grep (regex)", f'utils.grep({{of: {r}, pattern: "^(alpha|beta) .*[0-9]+$"}})', None),
                     ("hash", f'utils.hash({{of: {r}, algorithm: "crc32"}})', f"cu.adler32({r})"),
                     ("hash sha256 (fs's own Hashable)", f"cun.hash({r})", f"cu.hash({r})"),
                     ("diff", f"cun.diff({r}, {r2})", f"cu.diff({r}, {r2})")]
            for name, native, interp in cases:
                reps = a.reps if size <= 1_000_000 else max(1, a.reps // 2)
                tn = timed(lambda: s.run(native), reps)
                cap = a.lisse_max // 10 if name == "diff" else a.lisse_max    # Lisse's diff is the slowest
                if interp and size <= cap:
                    if native.startswith("cun.") and interp.startswith("cu."):
                        assert lisse.show(s.run(native)) == lisse.show(s.run(interp)), name
                    ti = timed(lambda: s.run(interp), max(1, reps // 2))
                else:
                    ti = None
                rows_a.append((name, human(size), fmt_s(tn), fmt_s(ti),
                               f"{ti / tn:.0f}x" if ti else ("n/a" if not interp else "skipped"),
                               f"{size / tn / 1e6:.1f} MB/s"))
                print(*rows_a[-1], sep=" | ", flush=True)
        # (b) one call ------------------------------------------------------------------------------------------------
        n = a.calls
        loop = lambda call: f"traverse(range(0, {n}), _ => {call}, Extension)"          # noqa: E731
        home = 'ref("Var", "HOME")'
        calls = [("in-process Python provider (local.ping)", "local.ping({})"),
                 ("Python provider process, v1 (v1.node_get)", 'v1.node_get({of: ref("Node", "a")})'),
                 ("Rust provider process (env.stat)", f"env.stat({{of: {home}}})"),
                 ("cu-utils + 1 nested call (utils.stat of the same)", f"utils.stat({{of: {home}}})"),
                 ("cu-utils + 2 nested calls (utils.cat: open, read to the end)", f"utils.cat({{of: {home}}})"),
                 ("Lisse consumer, the same (cu.stat: resolve + env.stat)", f"cu.stat({home})")]
        base = {}
        for name, call in calls:
            s.run(call)
            t = timed(lambda: s.run(loop(call)), a.reps) / n
            base[name] = t
            rows_b.append((name, f"{t * 1e6:.0f} µs"))
            print(*rows_b[-1], sep=" | ", flush=True)
        # (c) copies -------------------------------------------------------------------------------------------------
        size = a.copy_size
        src = os.path.join(tmp, "copy-src")
        with open(src, "wb") as f:
            f.write(os.urandom(size))
        dst = os.path.join(tmp, "copy-dst")
        copies = [("host pipe, cu-fs -> cu-fs (utils.cp)", f"utils.cp({{src: {F(src)}, dst: {F(dst)}}})"),
                  ("stream.copy in Lisse (cu.cp)", f"cu.cp({F(src)}, {F(dst)})"),
                  ("read into Lisse (cu.content)", f"cu.content({F(src)})"),
                  ("read natively (utils.hash crc32)", f'utils.hash({{of: {F(src)}, algorithm: "crc32"}})')]
        for name, call in copies:
            t = timed(lambda: s.run(call), a.reps)
            if "cp" in call:
                with open(dst, "rb") as f1, open(src, "rb") as f2:
                    assert f1.read() == f2.read(), name
            rows_c.append((name, human(size), fmt_s(t), f"{size / t / 1e6:.0f} MB/s"))
            print(*rows_c[-1], sep=" | ", flush=True)
        # (d) archives by conversion (cu-archive reads its source through Openable, every request, no cache) -----
        if {"archive", "http"} <= names:
            rows_d.extend(bench_archives(a, s, tmp, F))
    finally:
        s.close()
        for pp in procs:
            pp.close()
        shutil.rmtree(tmp, ignore_errors=True)
    return rows_a, rows_b, rows_c, rows_d


def bench_archives(a, s, tmp, F):
    import http.server
    import functools
    import tarfile
    import threading
    adir = os.path.join(tmp, "arch")
    os.makedirs(adir)
    many = os.path.join(adir, "many.tar")                 # 200 members of 1 KB in 10 folders
    with tarfile.open(many, "w") as t:
        for i in range(200):
            data = text(1000, seed=i)
            info = tarfile.TarInfo(f"d{i % 10}/f{i}.txt")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    big = os.path.join(adir, "big.tar")                   # one member of copy-size bytes
    with tarfile.open(big, "w") as t:
        data = os.urandom(a.copy_size)
        info = tarfile.TarInfo("big.bin")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    with open(os.path.join(adir, "big.bin"), "wb") as f:
        f.write(data)
    nest = os.path.join(adir, "nest.tar")
    with tarfile.open(nest, "w") as t:
        t.add(many, arcname="many.tar")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=adir))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    conv = lambda src: f'resource.convert({src}, "Archive")'                       # noqa: E731
    in_ = lambda src, body: f"do Extension {{ a <- {conv(src)}; <- {body} }}"      # noqa: E731
    one = lambda src: in_(src, 'Extension.flat_map(cu.find(a, "f7.txt"), m => cu.cat(m[0].ref))')  # noqa: E731
    U = lambda name: f'ref("Url", {q(url + "/" + name)})'                          # noqa: E731
    member_big = in_(F(big), 'Extension.flat_map(cu.find(a, "big.bin"), m => '
                             'utils.hash({of: m[0].ref, algorithm: "crc32"}))')
    cases = [
        ("baseline: the tar file's bytes into Lisse (cu.content, fs)", f"cu.content({F(many)})", "200 KB tar"),
        ("ls of the archive (one source read)", in_(F(many), "cu.ls(a)"), "fs"),
        ("ls of the same archive served over http", in_(U("many.tar"), "cu.ls(a)"), "http"),
        ("find + cat one member (a source read per folder listed, then one)", one(F(many)), "fs"),
        ("du of the archive (a source read per entry stat'ed: no cache)", in_(F(many), "cu.du(a)"), "fs"),
        ("ls of an archive inside an archive (reentrant: cu-archive reads through itself)",
         f'do Extension {{ a <- {conv(F(nest))}; i <- cu.find(a, "many.tar"); '
         f'b <- resource.convert(i[0].ref, "Archive"); <- cu.ls(b) }}', "fs"),
        ("crc32 of a plain file (utils.hash)", f'utils.hash({{of: {F(os.path.join(adir, "big.bin"))}, '
                                                f'algorithm: "crc32"}})', human(a.copy_size)),
        ("crc32 of the same bytes as an archive member (find + utils.hash)", member_big, human(a.copy_size)),
    ]
    rows = []
    try:
        for name, call, what in cases:
            s.run(call)
            t = timed(lambda: s.run(call), a.reps)
            rows.append((name, what, fmt_s(t)))
            print(*rows[-1], sep=" | ", flush=True)
    finally:
        httpd.shutdown()
    return rows


def machine():
    def sh(*argv):
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            return "?"
    cpu = next((ln.split(":", 1)[1].strip() for ln in sh("lscpu").splitlines() if ln.startswith("Model name")), "?")
    mem = next((ln.split()[1] for ln in open("/proc/meminfo") if ln.startswith("MemTotal")), "?") \
        if os.path.exists("/proc/meminfo") else "?"
    return [f"host: {platform.node()} ({platform.system()} {platform.release()})",
            f"cpu: {cpu}, {os.cpu_count()} logical CPUs visible; load average at start "
            f"{' '.join(f'{x:.1f}' for x in os.getloadavg())}",
            f"memory: {int(mem) // 1024 // 1024 if mem.isdigit() else mem} GiB",
            f"python: {platform.python_version()}; rustc: {sh('rustc', '--version')}",
            f"slurm job: {os.environ.get('SLURM_JOB_ID', 'none')} ({os.environ.get('SLURM_CPUS_ON_NODE', '?')} CPUs)"]


def table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return "\n".join(out)


def report(a, rows_a, rows_b, rows_c, rows_d=()):
    return "\n".join([
        "# cu-utils benchmarks", "",
        "Generated by `python3 coreutils/bench.py --write` (spec/composition.md §6). Measurement only: no "
        "performance work was done for these numbers.", "",
        "## Machine", "", *[f"- {m}" for m in machine()],
        f"- providers: {a.bin} ({'debug' if 'debug' in a.bin else 'release'} builds); host: the Python Lisse "
        "runtime (lsh.Session, execute_async)", "",
        "## (a) Native (cu-utils) vs Lisse (cu.lis)", "",
        f"Median of {a.reps} runs (half as many past 1 MB and for Lisse). Native: through lib/cun.lis, the bytes "
        "read by cu-utils through the host (64 KB chunks from cu-fs). Lisse: lib/cu.lis, interpreted, folding the "
        f"same chunks. Lisse is skipped past {human(a.lisse_max)} ({human(a.lisse_max // 10)} for diff). hash: native crc32 (fs's Hashable only knows "
        "sha256, so cu-utils computes it) vs Lisse adler32 (Lisse can't compute sha256 or crc32); the sha256 row "
        "is fs's own Hashable either way (where the bytes are), so it measures dispatch only. Results are checked "
        "equal (native vs Lisse) before timing.", "",
        table(("consumer", "size", "native", "Lisse", "Lisse / native", "native throughput"), rows_a), "",
        "## (b) The cost of one call", "",
        f"One program making {a.calls} calls in sequence (traverse), divided by {a.calls}: the per-call cost "
        "including the host's decision (policy allow-all), the audit, the contract checks and, for processes, the "
        "JSON lines over pipes. The nested rows are the outer call plus the calls cu-utils makes back into the "
        "host (each decided and audited) and the host's call to the provider that serves them.", "",
        table(("call", "per call"), rows_b), "",
        "## (c) Copies", "",
        table(("copy", "size", "time", "throughput"), rows_c), "",
        *(["## (d) Archives by explicit conversion", "",
            "cu-archive reaches every archive through `resource.convert(r, \"Archive\")` and the source's Openable: "
            "each request re-reads the whole source through the host with the caller's authority (no cache: a "
            "location's content may change, and a cache would skip the source's decision). Median of --reps runs; "
            "allow-all policy.", "",
            table(("what", "source", "time"), rows_d), ""] if rows_d else []),
        "## Caveats", "",
        "- The machine is shared and was loaded by other work while this ran (see the load average): absolute "
        "numbers are noisy; the ratios are the point.",
        ("- Release builds of the providers." if "release" in a.bin else
         "- Debug builds of the providers (what lsh and the tests use); a release build would be faster on the "
         "native side."),
        "- Every chunk crosses the host: cu-fs -> host -> cu-utils is two process hops and two JSON/frame "
        "encodings per 64 KB, and each read is a decided invocation. The host is single-threaded Python.",
        "- The Lisse figures are the reference interpreter's (lisse/), not a compiled Lisse.",
        "- One run of the script; medians of a few repetitions, no confidence intervals.",
        ""])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bin", default=os.path.join(HERE, "target", "debug"))
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--reps", type=int, default=5)
    ap.add_argument("--calls", type=int, default=300)
    ap.add_argument("--lisse-max", type=int, default=1_000_000)
    ap.add_argument("--copy-size", type=int, default=20_000_000)
    a = ap.parse_args(argv)
    a.sizes = [100_000, 1_000_000, 10_000_000]
    if a.quick:
        a.sizes, a.reps, a.calls, a.lisse_max, a.copy_size = [20_000, 200_000], 2, 50, 200_000, 2_000_000
    rows = bench(a)
    text_ = report(a, *rows)
    print(text_)
    if a.write:
        with open(OUT, "w", encoding="utf-8") as f:
            f.write(text_)
    return 0


if __name__ == "__main__":
    sys.exit(main())
