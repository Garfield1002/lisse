//! The linear-time regular expressions of spec/composition.md §7.2 (the `regex.*` intrinsics), ported from
//! lisse/intrinsics.py so a pattern means the same here as in a Lisse program: literals; `.` (any code point but
//! "\n"); classes `[...]` with ranges, negation `[^...]`, a leading `]` literal, `-` literal first or last; `\d \w \s
//! \D \W \S` (ASCII); escapes `\n \t \r \f \v` and `\` before any character that is not an ASCII letter or digit;
//! `^ $` (start and end of the text only); groups `(...)` and `(?:...)`; alternation; `* + ? {m} {m,} {m,n}` (counts
//! at most 1000) and their lazy forms. Positions are code points. A Pike VM: one pass over the text, no
//! backtracking. Empty iterations end a repetition, as in Python's `re`.

use std::collections::HashSet;

const MAX_REPEAT: u32 = 1000;
const MAX_PROGRAM: usize = 50000;
const MAX_STATE: usize = 1 << 23; // instructions x slots: what one step of the machine may hold
const MAX_NEST: usize = 100;
const MAX_CP: u32 = 0x10FFFF;

type Ranges = Vec<(u32, u32)>;

fn d_class() -> Ranges {
    vec![(48, 57)]
}
fn w_class() -> Ranges {
    vec![(48, 57), (65, 90), (95, 95), (97, 122)]
}
fn s_class() -> Ranges {
    vec![(9, 13), (32, 32)]
}

fn complement(rs: &[(u32, u32)]) -> Ranges {
    let mut out = vec![];
    let mut lo = 0u32;
    for &(a, b) in rs {
        if a > lo {
            out.push((lo, a - 1));
        }
        lo = b + 1;
    }
    if lo <= MAX_CP {
        out.push((lo, MAX_CP));
    }
    out
}

fn normal(mut rs: Ranges) -> Ranges {
    rs.sort();
    let mut out: Ranges = vec![];
    for (a, b) in rs {
        if let Some(last) = out.last_mut() {
            if a <= last.1 + 1 {
                if b > last.1 {
                    last.1 = b;
                }
                continue;
            }
        }
        out.push((a, b));
    }
    out
}

fn class_of(e: char) -> Option<Ranges> {
    Some(match e {
        'd' => d_class(),
        'w' => w_class(),
        's' => s_class(),
        'D' => complement(&d_class()),
        'W' => complement(&w_class()),
        'S' => complement(&s_class()),
        _ => return None,
    })
}

fn simple(e: char) -> Option<u32> {
    Some(match e {
        'n' => 10,
        't' => 9,
        'r' => 13,
        'f' => 12,
        'v' => 11,
        _ => return None,
    })
}

/// A syntax error: the message `regex.valid` gives (with the position, in code points, when there is one).
#[derive(Debug, Clone, PartialEq)]
pub struct RegexError(pub String);

fn error(msg: &str, at: Option<usize>) -> RegexError {
    RegexError(match at {
        Some(p) => format!("{msg} at {p}"),
        None => msg.to_string(),
    })
}

enum Node {
    Set(Ranges, bool),
    Bol,
    Eol,
    Cat(Vec<Node>),
    Alt(Vec<Node>),
    Group(Option<usize>, Box<Node>),
    Rep(Box<Node>, u32, Option<u32>, bool),
}

enum Esc {
    Set(Ranges),
    One(u32),
}

struct Parser {
    s: Vec<char>,
    i: usize,
    groups: usize,
}

impl Parser {
    fn peek(&self) -> Option<char> {
        self.s.get(self.i).copied()
    }

    fn alt(&mut self, depth: usize) -> Result<Node, RegexError> {
        let mut branches = vec![self.cat(depth)?];
        while self.peek() == Some('|') {
            self.i += 1;
            branches.push(self.cat(depth)?);
        }
        Ok(if branches.len() == 1 { branches.pop().unwrap() } else { Node::Alt(branches) })
    }

    fn cat(&mut self, depth: usize) -> Result<Node, RegexError> {
        let mut items = vec![];
        while self.i < self.s.len() && self.s[self.i] != '|' && self.s[self.i] != ')' {
            let a = self.atom(depth)?;
            items.push(self.quant(a)?);
        }
        Ok(if items.len() == 1 { items.pop().unwrap() } else { Node::Cat(items) })
    }

    fn atom(&mut self, depth: usize) -> Result<Node, RegexError> {
        let (c, at) = (self.s[self.i], self.i);
        if c == '(' {
            if depth >= MAX_NEST {
                return Err(error("groups nested too deeply", Some(at)));
            }
            self.i += 1;
            let mut idx = None;
            if self.peek() == Some('?') {
                if self.s.get(self.i + 1) != Some(&':') {
                    return Err(error("unknown group syntax", Some(at)));
                }
                self.i += 2;
            } else {
                self.groups += 1;
                idx = Some(self.groups);
            }
            let inner = self.alt(depth + 1)?;
            if self.peek() != Some(')') {
                return Err(error("missing )", Some(at)));
            }
            self.i += 1;
            return Ok(Node::Group(idx, Box::new(inner)));
        }
        if "*+?{".contains(c) {
            return Err(error("nothing to repeat", Some(at)));
        }
        if c == '[' {
            return self.cls();
        }
        self.i += 1;
        Ok(match c {
            '.' => Node::Set(vec![(10, 10)], true),
            '^' => Node::Bol,
            '$' => Node::Eol,
            '\\' => {
                self.i -= 1;
                match self.escape()? {
                    Esc::Set(r) => Node::Set(r, false),
                    Esc::One(v) => Node::Set(vec![(v, v)], false),
                }
            }
            _ => Node::Set(vec![(c as u32, c as u32)], false),
        })
    }

    fn escape(&mut self) -> Result<Esc, RegexError> {
        let at = self.i;
        if at + 1 >= self.s.len() {
            return Err(error("trailing \\", Some(at)));
        }
        let e = self.s[at + 1];
        self.i += 2;
        if let Some(r) = class_of(e) {
            return Ok(Esc::Set(r));
        }
        if let Some(v) = simple(e) {
            return Ok(Esc::One(v));
        }
        if e.is_ascii_alphanumeric() {
            return Err(error(&format!("unknown escape \\{e}"), Some(at)));
        }
        Ok(Esc::One(e as u32))
    }

    fn number(&mut self) -> Option<u32> {
        let (mut v, j) = (0u32, self.i);
        while self.i < self.s.len() && self.s[self.i].is_ascii_digit() {
            v = (v * 10 + (self.s[self.i] as u32 - 48)).min(100000);
            self.i += 1;
        }
        if self.i > j {
            Some(v)
        } else {
            None
        }
    }

    fn quant(&mut self, atom: Node) -> Result<Node, RegexError> {
        let at = self.i;
        let c = match self.peek() {
            Some(c) if "*+?{".contains(c) => c,
            _ => return Ok(atom),
        };
        if matches!(atom, Node::Bol | Node::Eol) {
            return Err(error("nothing to repeat", Some(at)));
        }
        self.i += 1;
        let (lo, hi) = match c {
            '*' => (0, None),
            '+' => (1, None),
            '?' => (0, Some(1)),
            _ => {
                let lo = self.number().ok_or_else(|| error("bad repetition", Some(at)))?;
                let mut hi = Some(lo);
                if self.peek() == Some(',') {
                    self.i += 1;
                    hi = self.number();
                }
                if self.peek() != Some('}') {
                    return Err(error("bad repetition", Some(at)));
                }
                self.i += 1;
                if lo > MAX_REPEAT || hi.is_some_and(|h| h > MAX_REPEAT) {
                    return Err(error(&format!("repetition count above {MAX_REPEAT}"), Some(at)));
                }
                if hi.is_some_and(|h| h < lo) {
                    return Err(error("bad repetition", Some(at)));
                }
                (lo, hi)
            }
        };
        let mut greedy = true;
        if self.peek() == Some('?') {
            self.i += 1;
            greedy = false;
        }
        if self.peek().is_some_and(|c| "*+?{".contains(c)) {
            return Err(error("multiple repeat", Some(self.i)));
        }
        Ok(Node::Rep(Box::new(atom), lo, hi, greedy))
    }

    fn cls(&mut self) -> Result<Node, RegexError> {
        let at = self.i;
        self.i += 1;
        let mut neg = false;
        if self.peek() == Some('^') {
            neg = true;
            self.i += 1;
        }
        let (mut ranges, mut first) = (vec![], true);
        loop {
            if self.i >= self.s.len() {
                return Err(error("missing ]", Some(at)));
            }
            if self.s[self.i] == ']' && !first {
                self.i += 1;
                break;
            }
            first = false;
            let item_at = self.i;
            let lo = self.item()?;
            let dash = self.peek() == Some('-') && self.i + 1 < self.s.len() && self.s[self.i + 1] != ']';
            match lo {
                Esc::One(l) if dash => {
                    self.i += 1;
                    match self.item()? {
                        Esc::One(h) if h >= l => ranges.push((l, h)),
                        _ => return Err(error("bad range", Some(item_at))),
                    }
                }
                Esc::One(l) => ranges.push((l, l)),
                Esc::Set(rs) => {
                    if dash {
                        return Err(error("bad range", Some(item_at)));
                    }
                    ranges.extend(rs);
                }
            }
        }
        Ok(Node::Set(normal(ranges), neg))
    }

    fn item(&mut self) -> Result<Esc, RegexError> {
        if self.s[self.i] == '\\' {
            return self.escape();
        }
        self.i += 1;
        Ok(Esc::One(self.s[self.i - 1] as u32))
    }
}

#[derive(Clone)]
enum Ins {
    Set(Ranges, bool),
    Bol,
    Eol,
    Split(usize, usize),
    Jmp(usize),
    Save(usize),
    Mark(usize),
    Check(usize, usize),
    Match,
}

struct Compiler {
    prog: Vec<Ins>,
    encl: Vec<Vec<usize>>,
    loops: Vec<usize>,
    slots: usize,
}

impl Compiler {
    fn emit(&mut self, ins: Ins) -> Result<usize, RegexError> {
        self.prog.push(ins);
        self.encl.push(self.loops.clone());
        if self.prog.len() > MAX_PROGRAM {
            return Err(error("pattern too large", None));
        }
        Ok(self.prog.len() - 1)
    }

    fn node(&mut self, x: &Node) -> Result<(), RegexError> {
        match x {
            Node::Set(r, neg) => {
                self.emit(Ins::Set(r.clone(), *neg))?;
            }
            Node::Bol => {
                self.emit(Ins::Bol)?;
            }
            Node::Eol => {
                self.emit(Ins::Eol)?;
            }
            Node::Cat(xs) => {
                for y in xs {
                    self.node(y)?;
                }
            }
            Node::Alt(bs) => {
                let (mut jumps, last) = (vec![], bs.len() - 1);
                for (i, b) in bs.iter().enumerate() {
                    if i < last {
                        let split = self.emit(Ins::Split(self.prog.len() + 1, 0))?;
                        self.node(b)?;
                        jumps.push(self.emit(Ins::Jmp(0))?);
                        let here = self.prog.len();
                        if let Ins::Split(_, b2) = &mut self.prog[split] {
                            *b2 = here;
                        }
                    } else {
                        self.node(b)?;
                    }
                }
                let end = self.prog.len();
                for j in jumps {
                    self.prog[j] = Ins::Jmp(end);
                }
            }
            Node::Group(idx, inner) => match idx {
                None => self.node(inner)?,
                Some(g) => {
                    self.emit(Ins::Save(2 * g))?;
                    self.node(inner)?;
                    self.emit(Ins::Save(2 * g + 1))?;
                }
            },
            Node::Rep(body, lo, hi, greedy) => {
                for _ in 0..*lo {
                    self.node(body)?;
                }
                if *hi == Some(*lo) {
                    return Ok(());
                }
                let r = self.slots;
                self.slots += 1;
                self.loops.push(r);
                let mut fix = vec![];
                let times = match hi {
                    None => 1,
                    Some(h) => h - lo,
                };
                for _ in 0..times {
                    let split = self.emit(Ins::Split(0, 0))?;
                    let start = self.emit(Ins::Mark(r))?;
                    self.node(body)?;
                    let check = self.emit(Ins::Check(r, 0))?;
                    fix.push((split, start, check));
                    if hi.is_none() {
                        self.emit(Ins::Jmp(split))?;
                    }
                }
                self.loops.pop();
                let end = self.prog.len();
                for (split, start, check) in fix {
                    self.prog[split] = if *greedy { Ins::Split(start, end) } else { Ins::Split(end, start) };
                    self.prog[check] = Ins::Check(r, end);
                }
            }
        }
        Ok(())
    }
}

/// A compiled pattern.
pub struct Regex {
    prog: Vec<Ins>,
    encl: Vec<Vec<usize>>,
    slots: usize,
    anchored: bool,
    /// the pattern is a plain string (no special character): searched as a substring
    literal: Option<String>,
}

impl Regex {
    pub fn new(src: &str) -> Result<Regex, RegexError> {
        let mut p = Parser { s: src.chars().collect(), i: 0, groups: 0 };
        let tree = p.alt(0)?;
        if p.i < p.s.len() {
            return Err(error("unbalanced )", Some(p.i)));
        }
        let mut c = Compiler { prog: vec![], encl: vec![], loops: vec![], slots: 2 * (p.groups + 1) };
        c.emit(Ins::Save(0))?;
        c.node(&tree)?;
        c.emit(Ins::Save(1))?;
        c.emit(Ins::Match)?;
        if c.prog.len() * c.slots > MAX_STATE {
            return Err(error("pattern too large", None));
        }
        let anchored = match &tree {
            Node::Cat(xs) => matches!(xs.first(), Some(Node::Bol)),
            Node::Bol => true,
            _ => false,
        };
        let literal = if src.chars().all(|ch| !"\\.[]()|*+?{}^$".contains(ch)) { Some(src.to_string()) } else { None };
        Ok(Regex { prog: c.prog, encl: c.encl, slots: c.slots, anchored, literal })
    }

    /// A match anywhere in `text` (regex.test).
    pub fn test(&self, text: &str) -> bool {
        if let Some(l) = &self.literal {
            return text.contains(l.as_str());
        }
        self.search(text).is_some()
    }

    /// The leftmost-first match from the start: its slots (captures and loop marks), or None. The same machine as
    /// lisse/intrinsics.py's `Regex.search` (see there for why it is linear).
    pub fn search(&self, text: &str) -> Option<Vec<i64>> {
        let chars: Vec<char> = text.chars().collect();
        let n = chars.len();
        let init = vec![-1i64; self.slots];
        let mut matched: Option<Vec<i64>> = None;
        let mut pos = 0usize;
        let mut clist: Vec<(usize, Vec<i64>)> = vec![];
        let mut seen: HashSet<(usize, usize)> = HashSet::new();
        self.add(&mut clist, &mut seen, 0, init.clone(), pos, n);
        loop {
            let mut nlist = vec![];
            seen.clear();
            let c: i64 = if pos < n { chars[pos] as i64 } else { -1 };
            for (pc, caps) in clist {
                match &self.prog[pc] {
                    Ins::Match => {
                        matched = Some(caps);
                        break;
                    }
                    Ins::Set(rs, neg) if c >= 0 => {
                        let c = c as u32;
                        let inside = rs.iter().any(|&(a, b)| a <= c && c <= b);
                        if inside != *neg {
                            self.add(&mut nlist, &mut seen, pc + 1, caps, pos + 1, n);
                        }
                    }
                    _ => {}
                }
            }
            if pos >= n {
                break;
            }
            pos += 1;
            if matched.is_none() && !self.anchored {
                self.add(&mut nlist, &mut seen, 0, init.clone(), pos, n);
            }
            if nlist.is_empty() && (matched.is_some() || self.anchored) {
                break;
            }
            clist = nlist;
        }
        matched
    }

    fn add(&self, lst: &mut Vec<(usize, Vec<i64>)>, seen: &mut HashSet<(usize, usize)>, pc: usize, caps: Vec<i64>,
           pos: usize, n: usize) {
        let mut stack = vec![(pc, caps)];
        let p = pos as i64;
        while let Some((pc, mut caps)) = stack.pop() {
            let ins = &self.prog[pc];
            let key = match ins {
                Ins::Set(..) | Ins::Match => (pc, usize::MAX),
                _ => (pc, self.encl[pc].iter().filter(|&&r| caps[r] == p).count()),
            };
            if !seen.insert(key) {
                continue;
            }
            match ins {
                Ins::Jmp(t) => stack.push((*t, caps)),
                Ins::Split(a, b) => {
                    stack.push((*b, caps.clone()));
                    stack.push((*a, caps));
                }
                Ins::Save(s) | Ins::Mark(s) => {
                    caps[*s] = p;
                    stack.push((pc + 1, caps));
                }
                Ins::Check(r, end) => {
                    let to = if caps[*r] == p { *end } else { pc + 1 };
                    stack.push((to, caps));
                }
                Ins::Bol => {
                    if pos == 0 {
                        stack.push((pc + 1, caps));
                    }
                }
                Ins::Eol => {
                    if pos == n {
                        stack.push((pc + 1, caps));
                    }
                }
                Ins::Set(..) | Ins::Match => lst.push((pc, caps)),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Regex;

    fn t(p: &str, s: &str) -> bool {
        Regex::new(p).unwrap().test(s)
    }

    #[test]
    fn a_pattern_whose_machine_state_is_too_big_is_refused() {
        // 48004 instructions x 12002 slots: gigabytes in one step (it used to take 2.2 GB)
        assert_eq!(Regex::new("(?:(?:a?){1000}){12}b").err().map(|e| e.0), Some("pattern too large".to_string()));
        assert!(Regex::new("(?:a*){1000}").is_ok()); // 5003 x 1002: allowed
    }

    #[test]
    fn matches() {
        assert!(t("a.c", "xxabcx"));
        assert!(!t("a.c", "a\nc"));
        assert!(t("^ab", "abc"));
        assert!(!t("^b", "ab"));
        assert!(t("b$", "ab"));
        assert!(t("[a-c]+d", "zzbcad"));
        assert!(t("[^a-c]", "abcd"));
        assert!(!t("[^a-c]", "abc"));
        assert!(t("\\d{3}", "ab123"));
        assert!(!t("\\d{3}", "ab12"));
        assert!(t("(ab|cd)+e", "xcdabe"));
        assert!(t("x(?:y|z)*?w", "xyzyw"));
        assert!(t("(a*)*b", "aaab"));
        assert!(t("\\.", "a.b"));
        assert!(!t("\\.", "ab"));
        assert!(t("é+", "café"));
        assert!(t("", "anything"));
        assert!(t("[]a]", "]"));
        assert!(t("a{2,}", "caab"));
        assert!(!t("a{2,3}$", "b"));
    }

    #[test]
    fn errors() {
        for p in ["(", ")", "a**", "\\b", "\\1", "a{", "a{3,2}", "[a", "*a", "a{1001}", "[z-a]", "(?=a)", "^*"] {
            assert!(Regex::new(p).is_err(), "{p}");
        }
    }

    #[test]
    fn linear_on_a_pathological_pattern() {
        let s = "a".repeat(5000);
        assert!(!t("(a*)*b", &s));
        assert!(!t("(a|a)*b", &s));
    }
}
