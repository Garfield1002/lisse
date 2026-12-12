//! cu.lis's line diff, ported step for step so the native result is the Lisse one (same edit script, same
//! `minimal`, same hunks): Myers' O(ND) algorithm in linear space (middle snake, split, recurse), common prefixes and
//! suffixes cut first, lines with no equal on the other side set aside first, and past `cost` rounds of a
//! middle-snake search the cut at the furthest point reached (`minimal: false`). Read cu.lis's comments for the why;
//! each function here is the one of the same name there.

use std::collections::HashSet;

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Edit {
    pub op: char, // ' ' kept, '-' removed, '+' added
    pub a: i64,
    pub b: i64,
}

struct Round {
    lo: i64,
    hi: i64,
    xs: Vec<i64>,
}

const FR_NONE: Round = Round { lo: 0, hi: -1, xs: Vec::new() };

fn fr_at(v: &Round, k: i64) -> i64 {
    if k < v.lo || k > v.hi {
        -1
    } else {
        v.xs[((k - v.lo) / 2) as usize]
    }
}

fn slide(eq: &dyn Fn(i64, i64) -> bool, n: i64, m: i64, mut x: i64, mut y: i64) -> i64 {
    while x < n && y < m && y >= 0 && eq(x, y) {
        x += 1;
        y += 1;
    }
    x
}

fn fr_round(eq: &dyn Fn(i64, i64) -> bool, n: i64, m: i64, prev: &Round, d: i64) -> Round {
    let lo0 = (-d).max(-m);
    let lo = if (lo0 + d) % 2 == 0 { lo0 } else { lo0 + 1 };
    let hi0 = d.min(n);
    let hi = if (d - hi0) % 2 == 0 { hi0 } else { hi0 - 1 };
    let mut xs = vec![];
    if lo <= hi {
        for i in 0..=((hi - lo) / 2) {
            let k = lo + 2 * i;
            let fd = fr_at(prev, k + 1);
            let fr = fr_at(prev, k - 1);
            let x = if d == 0 {
                0
            } else {
                (if fd >= 0 && fd - (k + 1) < m { fd } else { -1 }).max(if fr >= 0 && fr < n { fr + 1 } else { -1 })
            };
            xs.push(if x < 0 { -1 } else { slide(eq, n, m, x, x - k) });
        }
    }
    Round { lo, hi, xs }
}

struct Cut {
    x: i64,
    y: i64,
    exact: bool,
}

fn middle(xs: &[u32], a0: i64, a1: i64, ys: &[u32], b0: i64, b1: i64, cost: i64) -> Cut {
    let n = a1 - a0;
    let m = b1 - b0;
    let delta = n - m;
    let odd = delta % 2 != 0;
    let fw = |x: i64, y: i64| xs[(a0 + x) as usize] == ys[(b0 + y) as usize];
    let bw = |x: i64, y: i64| xs[(a1 - 1 - x) as usize] == ys[(b1 - 1 - y) as usize];
    // the point with x + y largest: (s, x, k)
    let best = |v: &Round| {
        let mut b: Option<(i64, i64, i64)> = None;
        for (i, &x) in v.xs.iter().enumerate() {
            let k = v.lo + 2 * i as i64;
            if x < 0 {
                continue;
            }
            let s = 2 * x - k;
            match b {
                Some(p) if p.0 >= s => {}
                _ => b = Some((s, x, k)),
            }
        }
        b
    };
    let cut = |vf: &Round, vb: &Round| match (best(vf), best(vb)) {
        (Some(f), Some(b)) => {
            if f.0 >= b.0 {
                Cut { x: f.1, y: f.1 - f.2, exact: false }
            } else {
                Cut { x: n - b.1, y: m - (b.1 - b.2), exact: false }
            }
        }
        (Some(f), None) => Cut { x: f.1, y: f.1 - f.2, exact: false },
        (None, Some(b)) => Cut { x: n - b.1, y: m - (b.1 - b.2), exact: false },
        (None, None) => Cut { x: 0, y: 0, exact: false },
    };
    let mut vf = FR_NONE;
    let mut vb = FR_NONE;
    let mut d = 0;
    loop {
        if cost >= 0 && d > cost {
            return cut(&vf, &vb);
        }
        let f = fr_round(&fw, n, m, &vf, d);
        if odd {
            for (i, &fx) in f.xs.iter().enumerate() {
                let k = f.lo + 2 * i as i64;
                let r = fr_at(&vb, delta - k);
                if fx >= 0 && r >= 0 && fx + r >= n {
                    return Cut { x: fx, y: fx - k, exact: true };
                }
            }
        }
        let b = fr_round(&bw, n, m, &vb, d);
        if !odd {
            for (i, &bx) in b.xs.iter().enumerate() {
                let k = delta - (b.lo + 2 * i as i64);
                let x = fr_at(&f, k);
                if bx >= 0 && x >= 0 && x + bx >= n {
                    return Cut { x, y: x - k, exact: true };
                }
            }
        }
        vf = f;
        vb = b;
        d += 1;
    }
}

struct Script {
    es: Vec<Edit>,
    minimal: bool,
}

fn diff_range(xs: &[u32], a0: i64, a1: i64, ys: &[u32], b0: i64, b1: i64, cost: i64) -> Script {
    let mut p = 0;
    while a0 + p < a1 && b0 + p < b1 && xs[(a0 + p) as usize] == ys[(b0 + p) as usize] {
        p += 1;
    }
    let mut s = 0;
    while a1 - s > a0 + p && b1 - s > b0 + p && xs[(a1 - 1 - s) as usize] == ys[(b1 - 1 - s) as usize] {
        s += 1;
    }
    let (c0, c1, e0, e1) = (a0 + p, a1 - s, b0 + p, b1 - s);
    let keep = |i: i64, j: i64, c: i64| (0..c).map(move |t| Edit { op: ' ', a: i + t, b: j + t });
    let replace_all = |minimal: bool| Script {
        es: (c0..c1).map(|i| Edit { op: '-', a: i, b: e0 }).chain((e0..e1).map(|j| Edit { op: '+', a: c1, b: j }))
            .collect(),
        minimal,
    };
    let mid = if c0 == c1 || e0 == e1 {
        replace_all(true)
    } else {
        let sp = middle(xs, c0, c1, ys, e0, e1, cost);
        if (sp.x == 0 && sp.y == 0) || (sp.x == c1 - c0 && sp.y == e1 - e0) {
            replace_all(false)
        } else {
            let l = diff_range(xs, c0, c0 + sp.x, ys, e0, e0 + sp.y, cost);
            let r = diff_range(xs, c0 + sp.x, c1, ys, e0 + sp.y, e1, cost);
            let minimal = sp.exact && l.minimal && r.minimal;
            let mut es = l.es;
            es.extend(r.es);
            Script { es, minimal }
        }
    };
    let mut es: Vec<Edit> = keep(a0, b0, p).collect();
    es.extend(mid.es);
    es.extend(keep(c1, e1, s));
    Script { es, minimal: mid.minimal }
}

fn script(pairs: &[(i64, i64)], i0: i64, j0: i64, n: i64, m: i64) -> Vec<Edit> {
    let mut ends = pairs.to_vec();
    ends.push((n, m));
    let mut out = vec![];
    for t in 0..ends.len() {
        let i1 = if t == 0 { i0 } else { ends[t - 1].0 + 1 };
        let j1 = if t == 0 { j0 } else { ends[t - 1].1 + 1 };
        let (i, j) = ends[t];
        out.extend((i1..i).map(|u| Edit { op: '-', a: u, b: j1 }));
        out.extend((j1..j).map(|v| Edit { op: '+', a: i, b: v }));
        if t < pairs.len() {
            out.push(Edit { op: ' ', a: i, b: j });
        }
    }
    out
}

/// cu.lis's edits_of over lines given as numbers (equal lines, equal numbers): {es, minimal}.
fn edits_of(xs: &[u32], ys: &[u32], cost: i64) -> Script {
    let (n, m) = (xs.len() as i64, ys.len() as i64);
    let mut p = 0;
    while p < n && p < m && xs[p as usize] == ys[p as usize] {
        p += 1;
    }
    let mut s = 0;
    while n - s > p && m - s > p && xs[(n - 1 - s) as usize] == ys[(m - 1 - s) as usize] {
        s += 1;
    }
    let inx: HashSet<u32> = (p..n - s).map(|i| xs[i as usize]).collect();
    let iny: HashSet<u32> = (p..m - s).map(|j| ys[j as usize]).collect();
    let kx: Vec<i64> = (p..n - s).filter(|&i| iny.contains(&xs[i as usize])).collect();
    let ky: Vec<i64> = (p..m - s).filter(|&j| inx.contains(&ys[j as usize])).collect();
    let lx: Vec<u32> = kx.iter().map(|&i| xs[i as usize]).collect();
    let ly: Vec<u32> = ky.iter().map(|&j| ys[j as usize]).collect();
    let r = diff_range(&lx, 0, lx.len() as i64, &ly, 0, ly.len() as i64, cost);
    let kept: Vec<(i64, i64)> =
        r.es.iter().filter(|e| e.op == ' ').map(|e| (kx[e.a as usize], ky[e.b as usize])).collect();
    let mut es: Vec<Edit> = (0..p).map(|i| Edit { op: ' ', a: i, b: i }).collect();
    es.extend(script(&kept, p, p, n - s, m - s));
    es.extend((0..s).map(|t| Edit { op: ' ', a: n - s + t, b: m - s + t }));
    Script { es, minimal: r.minimal }
}

pub const NO_EOL: &str = "\\ No newline at end of file";

pub struct Hunk {
    pub a: i64,
    pub a_len: i64,
    pub b: i64,
    pub b_len: i64,
    pub lines: Vec<String>,
}

pub struct Diff {
    pub same: bool,
    pub minimal: bool,
    pub lines: Vec<String>,
    pub hunks: Vec<Hunk>,
}

/// A text's lines (a final "\n" ends the last line, it doesn't start an empty one).
fn lines_of(s: &str) -> Vec<&str> {
    let mut ls: Vec<&str> = s.split('\n').collect();
    if ls.last() == Some(&"") {
        ls.pop();
    }
    ls
}

/// cu.lis's diff_text: x and y compared by lines. `cost` < 0: no bound (opts.minimal).
pub fn diff_text(x: &str, y: &str, cost: i64) -> Diff {
    let xs = lines_of(x);
    let ys = lines_of(y);
    let xe = x.is_empty() || x.ends_with('\n');
    let ye = y.is_empty() || y.ends_with('\n');
    // number the lines (equal text, equal number); a side's last line without "\n", when the other's has one, is
    // compared as that line + "\n": it equals no line of either (no line holds "\n")
    let mut ids: std::collections::HashMap<String, u32> = std::collections::HashMap::new();
    let mut key = |ls: &[&str], eol: bool, other: bool| -> Vec<u32> {
        let len = ls.len();
        ls.iter().enumerate().map(|(i, l)| {
            let k = if !eol && other && i + 1 == len { format!("{l}\n") } else { l.to_string() };
            let next = ids.len() as u32;
            *ids.entry(k).or_insert(next)
        }).collect()
    };
    let kx = key(&xs, xe, ye);
    let ky = key(&ys, ye, xe);
    let r = edits_of(&kx, &ky, cost);
    let (nx, ny) = (xs.len() as i64, ys.len() as i64);
    let mark = |e: &Edit| (e.op != '+' && !xe && e.a == nx - 1) || (e.op != '-' && !ye && e.b == ny - 1);
    let edit_line = |e: &Edit| {
        format!("{} {}", e.op, if e.op == '+' { ys[e.b as usize] } else { xs[e.a as usize] })
    };
    let mut lines = vec![];
    for e in &r.es {
        lines.push(edit_line(e));
        if mark(e) {
            lines.push(NO_EOL.to_string());
        }
    }
    // hunks, context 3
    let context = 3i64;
    let es = &r.es;
    let changed: Vec<i64> = (0..es.len()).filter(|&i| es[i].op != ' ').map(|i| i as i64).collect();
    let starts: Vec<usize> =
        (0..changed.len()).filter(|&j| j == 0 || changed[j] - changed[j - 1] > 2 * context).collect();
    let mut hunks = vec![];
    for g in 0..starts.len() {
        let first = changed[starts[g]];
        let last = changed[if g + 1 < starts.len() { starts[g + 1] - 1 } else { changed.len() - 1 }];
        let from = (first - context).max(0);
        let to = (es.len() as i64).min(last + context + 1);
        let part = &es[from as usize..to.max(from) as usize];
        let mut hl = vec![];
        for e in part {
            hl.push(edit_line(e));
            if mark(e) {
                hl.push(NO_EOL.to_string());
            }
        }
        hunks.push(Hunk {
            a: part[0].a + 1,
            a_len: part.iter().filter(|e| e.op != '+').count() as i64,
            b: part[0].b + 1,
            b_len: part.iter().filter(|e| e.op != '-').count() as i64,
            lines: hl,
        });
    }
    Diff { same: x == y, minimal: r.minimal, lines, hunks }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn insertion() {
        let d = diff_text("hello\nworld\n", "hello\nthere\nworld\n", 64);
        assert_eq!(d.lines, vec!["  hello", "+ there", "  world"]);
        assert_eq!(d.hunks.len(), 1);
        assert_eq!((d.hunks[0].a, d.hunks[0].a_len, d.hunks[0].b, d.hunks[0].b_len), (1, 2, 1, 3));
        assert!(d.minimal && !d.same);
    }

    #[test]
    fn no_eol() {
        let d = diff_text("/home/x\n", "/home/x", 64);
        assert_eq!(d.lines, vec!["- /home/x", "+ /home/x", NO_EOL]);
    }

    #[test]
    fn same_and_empty() {
        assert!(diff_text("", "", 64).same);
        assert_eq!(diff_text("", "a\n", 64).lines, vec!["+ a"]);
        assert!(diff_text("a\nb\n", "a\nb\n", 64).hunks.is_empty());
    }
}
