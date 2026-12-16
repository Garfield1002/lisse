# Text: regular expressions, Unicode text, parsing, civil time

Status: 2026-12-16. Standard library (core: available in every evaluation, no host, no effect; except `time.now`, an
operation, §7). Implemented by `lisse/textlib.py` and `js/lisse/textlib.js` (the same functions), the regular
expression engine of `lisse/intrinsics.py` / `js/lisse/intrinsics.js` (spec/composition.md §7.2) and the parser
combinators in `lisse/prelude.lis`; `time.now` by `lisse/hosting.py` / `js/lisse/hosting.js`. Shared cases:
`conformance/text.json`; tests: `tests/test_textlib.py` (against Python's `re`, `float`, `int`, `json`, `datetime`,
and JavaScript against Python on random inputs), `tests/test_clock.py` (`time.now`, JavaScript against Python).

Names: the namespaces `regex`, `text`, `time` and `parse`, and the functions `parse_num`, `parse_int`, `parse_json`.
Like every standard name they can't be host names, and a module of that name can't be reached (spec/modules.md §3);
local bindings shadow them as usual. Strings are code-point sequences: every position, length and slice below counts
code points (spec/core.md, as `len`). Faults: a wrong kind of argument is `type`, a bad value `arg`; functions whose
input is *data* (text to parse) give `Option`/`Result` instead of faulting.

## 1. Strings: what is in the core already

`len` `upper` `lower` `trim` `split` `join` `contains` `starts_with` `ends_with` `replace` `str` (spec/composition.md;
site reference). This library adds what they lack; it doesn't repeat them.

## 2. `regex`: regular expressions

A pattern is a `Str` (compiled once and cached by the evaluator; there is no compiled-pattern value). Every function
works in time linear in the text times the pattern's size (a Pike VM, no backtracking: `(a*)*b` and `(x+x+)+y` are
as fast as `ab`), polls the embedder's deadline while it works, and is the same in every executor.

| function | gives |
|---|---|
| `regex.valid(p)` | `ok(null)` or `err(message)`: the pattern's syntax |
| `regex.test(p, s)` | `Bool`: a match anywhere |
| `regex.search(p, s, start = 0)` | `Option<Match>`: the leftmost-first match at or after `start` (`none` past the end; a negative start is `arg`) |
| `regex.match(p, s)` | `Option<Match>`: a match of the **whole** text (as `\A(?:p)\z`: `regex.match("a\|ab", "ab")` is `"ab"`) |
| `regex.match_at(p, s, pos)` | `Option<Match>`: a match starting exactly at `pos` (a lexer's or parser's step) |
| `regex.find_all(p, s)` | `List<Match>`: the non-overlapping matches, left to right |
| `regex.replace(p, s, with)` | `Str`: every match replaced; `with` is a `Str` template or a function `Match => Str` |
| `regex.split(p, s)` | `List<Str>`: the text between the matches (groups are not included) |
| `regex.escape(s)` | `Str`: a pattern matching `s` literally |

`Match` is `{start, end, text, groups: List<Option<Str>>, named: {name: Option<Str>}}` (a group that took no part
is `none`). Successive matches (`find_all`, `replace`, `split`) follow Python's `re` (3.7 and later): after a match
ending at `e` the next one is searched from `e`; after an *empty* match at `e`, a match may start at `e` only if it is
not empty (`find_all("x*", "axb")` is at 0..0, 1..2, 2..2, 3..3; `replace("x*", "axb", "-")` is `"-a--b-"`).
A template's `$$` is `$`, `$n` (one digit) and `${n}` / `${name}` a group's text (empty if it took no part); any
other `$`, an unknown group or a function giving no `Str` is a fault.

**The dialect.** The intrinsics' (spec/composition.md §7.2: literals, `.`, classes with ranges and negation,
`\d \w \s \D \W \S` (ASCII), escapes `\n \t \r \f \v` and `\` before any non-alphanumeric ASCII character, `^ $`,
groups, alternation, `* + ? {m} {m,} {m,n}` and their lazy forms, counts ≤ 1000, size limits) plus:

* named groups `(?<name>...)` and `(?P<name>...)` (an ASCII identifier, unique; numbered with the others);
* `\b` `\B` (ASCII word boundaries, `\w` on either side), `\A` `\z` (start, end of the text);
* flags: `i` (case-insensitive), `m` (`^` and `$` also at line starts and ends, lines ending at `"\n"`), `s` (`.`
  matches `"\n"` too). Set for the whole pattern by `(?ims)` at its very start, or for a group by `(?flags:...)` or
  `(?flags-flags:...)` (`(?i:a)b`, `(?i)a(?-i:b)`). Without `m`, `^` and `$` are the start and end of the text only
  (`$` does not match before a final `"\n"`, unlike Python).
* `i` is Unicode simple case folding: two code points are equal when their `lower(upper(c))` are (each mapping used
  only when it gives one code point). So `(?i)k` matches `K` and the Kelvin sign, `(?i)σ` matches `ς` and `Σ`,
  `(?i)ß` matches `ẞ` but not `"SS"` (a one-to-many fold), and `(?i)[^é]` excludes `É`. `\d \w \s \b` stay ASCII
  under `i`.
* Not supported (a syntax error): backreferences, lookaround, atomic groups, possessive quantifiers, inline flags
  other than at the start, Unicode properties `\p{..}`, `\x`/`\u` escapes (write the character itself).

The intrinsics keep the dialect without these additions (`intrinsic.require("regex.valid")("\\b")` is an error):
cu-utils implements that one natively.

**Why an engine of our own** rather than Python's `re` and JavaScript's `RegExp` behind a validator: both backtrack
(exponential on `(x+x+)+y`; neither can be bounded except by killing the thread), they disagree on details a
validator would have to forbid one by one (`$` before a final newline, `\b` and `\w` under Unicode, case folding,
empty matches after `split`, lone surrogates), and the evaluator already had a linear engine shared by both
languages for the intrinsics, with captures as a backtracking engine gives them (tested against `re` on random
patterns). The additions are assertions and parse-time rewrites on that machine.

## 3. Parsing numbers and JSON

| function | gives |
|---|---|
| `parse_num(s)` | `Option<Num>`: `[+-]? (digits [. digits?] \| . digits) ([eE] [+-]? digits)?`, ASCII digits, nothing around it (no space, `_`, hex, `NaN`, `Infinity`); the nearest double; `none` past the finite range (`"1e-400"` is 0) |
| `parse_int(s, radix = 10)` | `Option<Int>`: an optional sign and digits of the radix (2..36; letters either case); `none` past ±(2^53−1). A radix outside 2..36 is `arg` |
| `parse_json(s)` | `Result<Any, Str>`: strict JSON (RFC 8259). Objects become records, arrays lists, numbers Lisse numbers (an integral one is an `Int`; one past the finite range is an error), strings must not hold lone surrogates (escaped or not), a duplicate key is an error (spec/core.md §1), nesting at most 256 |

`str(n)` is the inverse of `parse_num` for every number.

## 4. `text`: Unicode text

| function | gives |
|---|---|
| `text.normalize(s, form)` | `form` is `"NFC"`, `"NFD"`, `"NFKC"` or `"NFKD"` (another: `arg`) |
| `text.fold(s)` | for comparing and searching: NFKD, each code point's full case mapping `lower(upper(c))` (no context: `Σ` is always `σ`), non-spacing marks (`Mn`) removed, then NFC. `"Crème Brûlée"` and `"CREME BRULEE"` fold alike; `ß` folds to `ss`, `ﬁ` to `fi`, `İ` to `i`. Letters that don't decompose (`ø`, `ł`, `æ`) are kept, and scripts whose vowel signs are `Mn` lose them: fold for matching, never for display |
| `text.words(s)` | `List<Str>`: runs of letters, marks and numbers, split where letters meet numbers, before an upper-case letter after a lower-case one, and before the last capital of a run followed by a lower-case letter: `"parseHTTPResponse2xx_fooBar-baz"` is `parse HTTP Response 2 xx foo Bar baz`; `"IPv6"` is `I Pv 6`. Everything else (spaces, `_`, `-`, punctuation) separates. A mark stays with its letter; other letters (CJK, Lo/Lm) join the word they touch |
| `text.slice(s, start, end?)` | code points `start..end` (end excluded); a negative index counts from the end; clamped (Python's `s[start:end]`) |
| `text.index_of(s, part, from = 0)` | `Option<Int>`: the first occurrence at or after `from` (`none` when `from` is past the end) |
| `text.last_index_of(s, part)` | `Option<Int>`: the last occurrence (`""` is at the end) |
| `text.codes(s)` / `text.from_codes(xs)` | code points; `from_codes` refuses (`arg`) a surrogate or anything past U+10FFFF |
| `text.pad_start(s, width, fill = " ")`, `text.pad_end(...)` | `fill` (one code point) repeated up to `width` code points |
| `text.repeat(s, n)` | `s` `n` times |

Results of `pad_*` and `repeat` are at most 2^24 code points (`arg` beyond). Unicode data (normalization, case
mappings, categories) is the executor's: Python's `unicodedata` and JavaScript's built-ins agree up to their Unicode
versions; code points assigned in a version one of them lacks may normalize, fold or split differently
(docs/PORTABILITY.md).

## 5. `parse`: parser combinators

Written in Lisse (lisse/prelude.lis). A parser is a function `(text, pos) => ok({value, pos, far}) | err({pos,
expected})`: `pos` after what it read, `expected` the descriptions of what would have done at the farthest position
reached. Choice is ordered and backtracks (a PEG).

| combinator | parses |
|---|---|
| `re(p)` | a match of the pattern `p` at the position (`regex.match_at`); value: its text |
| `lit(s)` | the text `s` |
| `number` | a decimal number (`parse_num`'s syntax); value: the number |
| `ws`, `token(p)` | white space (`\s*`); `p` then white space |
| `succeed(v)`, `fail(what)` | nothing, giving `v`; a failure expecting `what` |
| `seq([p...])`, `alt([p...])` | each in turn (a list of values); the first that succeeds |
| `many(p)`, `many1(p)`, `optional(p)` | zero or more (a match reading nothing ends it), one or more, `Option` |
| `sep_by(p, sep)`, `sep_by1(p, sep)` | `p` separated by `sep` (the values of `p`) |
| `left(p, q)`, `right(p, q)`, `between(o, p, c)` | both, keeping one value |
| `map(p, f)`, `bind(p, f)` | the value transformed; a parser chosen by the value |
| `label(p, what)`, `not(p, what?)` | `p` described as `what` in errors; nothing, where `p` fails |
| `lazy(() => p)` | `p`, built when first used (recursive grammars: `letrec` initializes in order) |
| `end` | the end of the text |

`parse.run(p, s)` parses the whole text: `ok(value)` or `err({pos, expected, message})`. A search query:

```lisse
let P = parse;
let word = P.token(P.re("[^\\s:\"()-][^\\s:\"()]*"));
let phrase = P.token(P.map(P.re("\"[^\"]*\""), t => text.slice(t, 1, -1)));
let op = P.alt([P.lit(">="), P.lit("<="), P.lit(">"), P.lit("<"), P.succeed("=")]);
let value = P.alt([P.map(P.token(P.number), n => {num: n}), P.map(phrase, s => {text: s}), P.map(word, s => {text: s})]);
let field = P.bind(P.re("[a-z]+"), k => P.right(P.lit(":"), P.bind(op, o => P.map(value, v => {field: k, op: o, value: v}))));
letrec term = P.alt([P.map(P.right(P.lit("-"), P.lazy(() => term1)), t => {not: t}), P.lazy(() => term1)])
and term1 = P.alt([field, P.map(phrase, s => {phrase: s}), P.map(word, w => {word: w})]);
P.run(P.right(P.ws, P.many(term)), "tag:work rating:>=4 \"a phrase\" -draft")
// ok([{field: "tag", op: "=", value: {text: "work"}}, {field: "rating", op: ">=", value: {num: 4}},
//     {phrase: "a phrase"}, {not: {word: "draft"}}])
```

and `"rating:>="` gives `err({pos: 9, expected: [...], message: "expected ... or a number at 9"})`.

## 6. `time`: civil time

Times are seconds since 1970-01-01T00:00Z (`Num`; Unix time, no leap seconds), at most ±8.64e12 (JavaScript's
`Date` range; `arg` beyond); fractions are floored for `civil` and `format`. The calendar is the proleptic Gregorian
one. An `offset` is minutes east of UTC (−1439..1439; default 0). There is no time zone database. These functions
are pure; the current time is `time.now()`, an operation (§7).

| function | gives |
|---|---|
| `time.civil(t, offset?)` | `{year, month, day, hour, minute, second, weekday, yday}` (`weekday` 1 = Monday .. 7, ISO; `yday` 1 = January 1st) |
| `time.from_civil(date, offset?)` | `Int`: `date` is `{year, month, day, hour?, minute?, second?}` (Ints, in range: an invalid date such as February 29th 2001 is `arg`) |
| `time.format(t, pattern?, offset?)` | `Str`: `%Y` (at least 4 digits, `-` before) `%y` `%m` `%d` `%e` (space-padded day) `%H` `%I` `%p` (AM/PM) `%M` `%S` `%j` `%u` `%a` `%A` `%b` `%B` (English) `%s` `%z` (`+hh:mm`) `%Z` (`Z` at offset 0, else `+hh:mm`) `%%`; another directive is `arg`. Default: `"%Y-%m-%dT%H:%M:%S%Z"` (ISO 8601 / RFC 3339) |
| `time.parse(s)` | `Option<Num>`: `YYYY-MM-DD`, optionally followed by `T`, `t` or a space and `hh:mm`, `:ss`, `.fraction` (1–9 digits, `.` or `,`), and a zone (`Z`, `z`, `+hh:mm`, `+hhmm`, `-...`; none is UTC). An invalid date or time (`24:00`, `:60`) is `none` |

## 7. The clock: `time.now`

Reading the current time is an effect, so `time.now` is not a library function: `time.now()` is an Extension (an
invocation of the standard operation `time.now`, input `{}`) giving the current time as a `Num` in the unit of §6,
seconds since 1970-01-01T00:00Z, fractions allowed (`time.format(t)` takes it as it is). Evaluating it reads nothing;
each run of it reads the clock once.

```lisse
Extension.map(time.now(), t => time.format(t, "%H:%M", 60))
```

It is judged like a provider's operation (spec/extension.md §3), by the deciding context's policy and every
restriction around it: the request's `operation` is `"time.now"`, its `action` `"time.read"`, `readonly` true,
`provider` `""`, no `resources`. So a read-only policy allows it, a read-only restriction (a UX read, spec/ux.md §1)
lets it through, and a policy denying `time.read` makes a run reproducible. Refused: the fault `denied`. A runtime
with providers and no context refuses it, as it refuses every operation; on a plain Host's runtime (spec/embedding.md)
the restrictions decide, then the host's `authorize` with a call named `time.now` and arguments `{}` (a MockHost
grant `time.*` allows it). Each decision is audited like any other.

The clock is the embedder's: `Runtime(clock=f)` / `new Runtime(host, {clock: f})`, `f()` giving seconds since 1970
(default the system clock: `time.time`, `Date.now() / 1000`); `clock` is also an attribute, changeable at any time.
A fixed or stepping clock makes tests and replays reproducible. A clock that raises, or gives anything but a finite
`Num` within ±8.64e12, is the fault `failed`. The clock is not monotonic: two reads may go backwards (the system
clock can be set); measuring durations is the host's business.
