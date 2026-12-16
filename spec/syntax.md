# Lisse surface syntax

What you type. The parser (`lisse/parser.py`, `js/lisse/parser.js`) reads it in one pass into the canonical AST
(spec/core.md); the two produce identical ASTs. Everything here is sugar for the core: the right-hand column of §4
says what each form becomes.

## 1. Tokens

```ebnf
space      = { " " | "\t" | "\r" | "\n" | "//" { any but newline } } ;
name       = letter { letter | digit } ;            letter = "A".."Z" | "a".."z" | "_" ;   digit = "0".."9"
tag        = "#" name ;
number     = digit { digit } [ "." digit { digit } ] [ ( "e" | "E" ) [ "+" | "-" ] digit { digit } ] ;
string     = '"' { char | escape } '"' | "'" { char | escape } "'" ;      (* no newline inside *)
escape     = "\" ( "n" | "t" | "r" | "b" | "f" | "/" | "\" | '"' | "'" | "0" )
           | "\u" hex hex hex hex | "\u{" hex { hex } "}" ;            (* 😀 pairs combine *)
operator   = "..." | "=>" | "==" | "!=" | "<=" | ">=" | "&&" | "||" | "??" | "?." | "|>" | "<-" | "->"
           | one of ( ) [ ] { } , : ; . ? + - * / % < > ! = @ | ;
```

`_` alone is the placeholder; `_x` is a name. Keywords: `let letrec and if then else match is true false null do
strict`. The core's special forms `quote fn let letrec if match` are reserved: they can't be bound or referred to.
After `.` or `?.` a number is an integer field: `t.0.1` is `t.0` then `.1`. Whitespace matters in one place: `f(x)`
is a call, `f (x)` is not (`#t(x)` is a tag with a value, `#t (x)` a tag then a parenthesis).

Numbers are doubles: integers are exact below 2^53, and a larger literal becomes the nearest double (so
`9007199254740993` is `9007199254740992`); a literal must be finite and have at most 400 characters.

## 2. Grammar

```ebnf
program    = expr ;
module     = { ( "let" pattern [ ":" type ] "=" expr | letrec ) ";" } ;

expr       = "let" pattern [ ":" type ] "=" expr ";" expr
           | letrec ";" expr
           | "do" [ name | "(" expr ")" ] "{" statements "}"
           | lambda
           | pipe ;
letrec     = "letrec" name [ ":" type ] "=" expr { "and" name [ ":" type ] "=" expr } ;
lambda     = ( name | "_" ) "=>" expr
           | "(" [ param { "," param } [ "," ] ] ")" [ ":" type ] "=>" expr ;
param      = pattern [ ":" type ] [ "=" pipe ] ;

pipe       = ternary { "|>" ( lambda | postfix ) } ;
ternary    = binary [ "?" ( lambda | ternary ) ":" ( lambda | ternary ) ] ;
binary     = unary { binop unary | "is" tagname } ;              (* precedence: §3 *)
unary      = "!" unary | "-" unary | postfix ;
postfix    = primary { "." ( name | integer ) | "?." ( name | integer ) | "[" expr "]"
                     | "(" [ arg { "," arg } [ "," ] ] ")"            (* no space before "(" *)
                     | "@" primary } ;
primary    = number | string | "true" | "false" | "null" | "_" | name
           | tag [ "(" expr ")" ]
           | "(" expr ")" | "[" [ expr { "," expr } [ "," ] ] "]" | record
           | "if" pipe "then" expr "else" expr
           | "match" expr "{" pattern "=>" expr { "," pattern "=>" expr } [ "," ] "}"
           | typename "<" type { "," type } ">"                    (* List<Int> as a value; see §5 *)
           | "let" ... | "letrec" ... | "do" ... ;                 (* as in expr: 1 + let x = 2; x *)
record     = "{" [ item { "," item } [ "," ] ] "}" ;               item = field | "..." ;   (* "..." last *)
field      = ( name | string ) [ "?" ] ":" expr | name ;           (* {x} is {x: x} *)

statements = { statement ";" } last ;
statement  = "let" pattern [ ":" type ] "=" expr | pattern [ ":" type ] "<-" expr | expr ;
last       = expr | "<-" expr ;

pattern    = "_" | name | number | "-" number | string | "true" | "false" | "null" | "none"
           | tag [ "(" pattern ")" ] | ( "some" | "ok" | "err" | "known" | "unknown" ) "(" pattern ")"
           | "[" [ pattern { "," pattern } ] "]"
           | "{" [ ( name | string ) [ ":" pattern ] { "," ... } ] "}" ;

type       = tatom { "|" tatom } ;                                 (* a union *)
tatom      = basic [ "<" targ { "," targ } ">" ]                   (* Int, List<Str>, Result<T, E>, Ref<File> *)
           | name "<" targ { "," targ } ">"                        (* a user's constructor: Tree<T> *)
           | tag [ "(" type ")" ]                                  (* #leaf, #node(T) *)
           | "[" type { "," type } "]"                             (* a tuple *)
           | "{" [ ( name | string ) [ "?" ] ":" type { "," ... } ] [ "..." ] "}"
           | "(" [ type { "," type } ] ")" "->" type | "(" type ")"
           | "null" | postfix ;                                    (* any expression: Port, Vector(3, Int) *)
targ       = type | string | name ":" name ;                       (* Ref<"doc:file">, Ref<doc:file> *)
basic      = "Type" | "Any" | "Null" | "Bool" | "Num" | "Int" | "Str" | "Stream" | "List" | "Map" | "Option"
           | "Known" | "Extension" | "Watch" | "Promise" | "Ref" | "Result" | "Fn" ;
```

## 3. Operators

From loosest to tightest; all left-associative but `??`.

| precedence | operators | becomes |
|---|---|---|
| 1 | `\|>` | `x \|> f(a)` is `f(x, a)`; `x \|> f` is `f(x)`; `x \|> (y => e)` applies the lambda |
| 2 | `c ? a : b` | `["if", c, a, b]` |
| 3 | `\|\|` | `["if", a, true, ["if", b, true, false]]` (short-circuit) |
| 4 | `&&` | `["if", a, ["if", b, true, false], false]` |
| 5 | `==` `!=`, `x is #t` | `eq`, `neq`; `is_tag(x, "t")` |
| 6 | `<` `<=` `>` `>=` | `lt`, `lte`, `gt`, `gte` |
| 7 | `\|` | `Union(a, b)`, a chain `a \| b \| c` one `Union(a, b, c)` (a union of types, as in a type) |
| 8 | `??` | `or_else(a, () => b)`: `b` only when `a` is none (right-associative) |
| 9 | `+` `-` | `add`, `sub` |
| 10 | `*` `/` `%` | `mul`, `div`, `mod` |
| prefix | `!` `-` | `not`, `neg` (`-5` is the number) |
| postfix | `.f` `?.f` `[i]` `(args)` `@ r` | `get(x, "f")`, `get_opt(x, "f")`, `get(x, i)`, a call, `bind(f, r)` |

Operators call the standard library by name. If a local binding shadows that name (`let add = ...; 1 + 2`), the
parser writes `lisse:add` instead, a name only the library has, so operators always mean the library's.

## 4. Sugar

| you write | the core |
|---|---|
| `"text"` | `["quote", "text"]` |
| `[a, b]`, `#t(v)` | `["list", a, b]`, `["tag", ["quote", "t"], v]` |
| `{a: 1, b}` | `{"a": 1, "b": "b"}` |
| `x => e`, `(a, b = 1): T => e` | `["fn", ["x"], e]`, `["fn", ["a", {"name": "b", "default": 1}], e, {"returns": T}]` |
| `({x, y}) => e` | `["fn", ["%p1"], ["match", "%p1", [{"x": "x", "y": "y"}, e]]]` |
| `let x: T = v; e` | `["let", {"x": ["check", v, T]}, e]` |
| `let {a, b} = v; e` | `["match", v, [{"a": "a", "b": "b"}, e]]` |
| `letrec f = v and g = w; e` | `["letrec", {"f": v, "g": w}, e]` |
| `if c then a else b` | `["if", c, a, b]` |
| `match x { p => e, ... }` | `["match", x, [p, e], ...]` |
| `{a: Int, b?: Str}`, `{a: Int, ...}` | `Record({a: Int, b: Str}, {optional: ["b"], open: false})` (a type) |
| `List<Int>`, `A \| B`; in an annotation also `(Int, Str) -> Bool` | `List(Int)`, `Union(A, B)`, `Fn([Int, Str], Bool)` |

**`do` blocks.** `do M { x <- m; let y = e; f(x, y) }` sequences computations in the dictionary `M` (spec/
dictionaries.md): `x <- m` binds a result, `let` binds a value, `m;` runs `m` and ignores its result, the last line
is a value (wrapped with `M.pure`) or `<- m` (a computation, used as is). Without `M` the dictionary is that of the
first computation bound (`context_for`), so a block without `M` must bind (`x <- m` or `m;`) or end with `<- m`. The block's dictionary is held in a
fresh variable and every step is `C.flat_map(m, x => rest)`.

**The placeholder `_`.** In a call argument (never in a type: `(x: f(_)) => x` is refused), `_` makes that argument a function: `map(xs, _ * 2)` is
`map(xs, x => x * 2)`, `filter(xs, _.done)` likewise. A bare `_` argument stands for the enclosing argument's
parameter instead: `map(xs, f(_, 1))` is `map(xs, x => f(x, 1))`. For the built-ins (`map`, `filter`, `reduce`,
`any`, `all`, `find`, `count`, `group_by`, `sort_by`, `flat_map`, `traverse`, `compose`) only their function
arguments are such places; their other arguments are transparent. `_` is refused inside `x => ...`, in a `let`'s
value, in a parameter's default and inside a `do` block (name the parameter there). `_ => e` is a lambda whose
parameter `_` names.

## 5. Ambiguities, and how they are read

* `<`: with no space before it, after a capitalized name, `<` opens type arguments when the name is a built-in
  type (not shadowed: `List<Int>`) or when a `>` closes it with only type tokens between (`Tree<T>`); otherwise it
  compares (`n<m`, `tree<t>`, `List <Int>`). In a type annotation, a name followed by a glued `<` takes type
  arguments.
  A `>=` right after a type is split: `let x: List<Int>= [1]`.
* `(`: a lambda when its `)` is followed by `=>`, or by `:`, a return type and `=>`: `(a, b) => e`,
  `(x): Int => e`; otherwise a parenthesized expression (`c ? (a) : b`). The parser decides by looking ahead over
  matched brackets, never by trying one reading and then the other, so parsing takes linear time.
* `x <- m` in a `do` block is a binding; anywhere else `<-` is an error (write `a < -1` to compare).
* `{`: in an expression, a record, or a record type if it has `b?:` or `...`.
* Function types `(A) -> B` are written only where a type is expected (after `:`); as a value, write `Fn([A], B)`.
  A union `A | B` is written anywhere: in a type it is the type grammar's, in an expression the operator `|` (§3),
  so `{a: Str | Null}` and `let T = Str | Null` are types too, and so are type strings a provider declares
  (`input: "{a: Str | Null}"`, read as expressions). In an expression `|` binds tighter than comparisons:
  `Str | Null == Union(Str, Null)` is `true`. `||` is still the Boolean or.

## 6. Limits

Source of at most 65536 characters; nesting (parentheses, brackets, patterns, types, operators, `if`) of at most
100, the same in both implementations; at most 250 `do` statements, counting nested blocks. A name is bound at
most once in one pattern, and a field appears at most once in a record or record pattern. Errors are `ParseError(message, line, col)`, columns counting characters
(code points).
