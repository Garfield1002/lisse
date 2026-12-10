title: Quickstart — Lisse
# Quickstart

## Install

Lisse is a Python package and a JavaScript library, both with no dependencies. Install it from GitHub:

```sh
pip install git+https://github.com/Garfield1002/lisse
```

Or skip the install: the [REPL](repl.md) runs Lisse in your browser, and every example below can be pasted there.

Run a program from Python:

```python
import lisse

print(lisse.show(lisse.Runtime().run("[1, 2, 3] |> map(_ * 10)")))     # [10, 20, 30]
```

In JavaScript, see [the JavaScript page](javascript.md). The rest of this page is a tour of the language.

## Values

Numbers, strings, booleans, `null`, lists and records. A program is one expression; `let` names a value for the
rest of it.

```lisse
let langs = ["en", "fr"];
let ada = {name: "Ada", born: 1815, langs: langs};
{age_in_1850: 1850 - ada.born, langs: len(ada.langs), name: ada.name}
// => {age_in_1850: 35, langs: 2, name: "Ada"}
```

Values never change: functions like `merge` return new ones. Records show their fields in alphabetical order.

```lisse
let p = {x: 1, y: 2};
[merge(p, {y: 5}), p]
// => [{x: 1, y: 5}, {x: 1, y: 2}]
```

`let` can take values apart, and `match` chooses by shape:

```lisse
let {x, y} = {x: 3, y: 4};
let [first, second] = ["a", "b"];
[x * y, first + second]
// => [12, "ab"]
```

## Functions

`x => ...` is a function. Parameters can have types and defaults, and a function can be recursive with `letrec`.

```lisse
let greet = (name: Str, greeting = "Hello") => greeting + ", " + name + "!";
letrec fact = n => if n <= 1 then 1 else n * fact(n - 1);
[greet("Ada"), greet("Alan", "Hi"), fact(10)]
// => ["Hello, Ada!", "Hi, Alan!", 3628800]
```

`|>` passes a value along: `x |> f(a)` is `f(x, a)`. In an argument, `_` stands for the value a little function
receives: `map(xs, _ * 2)` is `map(xs, x => x * 2)`.

```lisse
range(1, 11)
  |> filter(_ % 2 == 0)
  |> map(_ * _)
  |> sum
// => 220
```

Both `_` in `_ * _` are the same value, so that squares each number. The standard library has the usual list,
record and string functions: `map`, `filter`, `reduce`, `sort_by`, `group_by`, `find`, `keys`, `merge`, `split`,
`join`, `upper`, ... ([reference](reference.md)).

## Tags and match

A tagged value is a name with an optional payload: `#circle(2)`, `#empty`. `match` takes it apart.

```lisse
let area = shape => match shape {
  #circle(r) => 3.14 * r * r,
  #rect({w, h}) => w * h,
  #empty => 0
};
[#circle(1), #rect({w: 2, h: 3}), #empty] |> map(area)
// => [3.14, 6, 0]
```

## Absent, failed, unknown

Three standard tagged types say three different things, and Lisse never mixes them up:

| type | values | means |
|---|---|---|
| `Option<T>` | `some(x)`, `none` | there may be no value |
| `Result<T, E>` | `ok(x)`, `err(e)` | an operation succeeded or failed |
| `Known<T>` | `known(x)`, `unknown(reason)` | the information may be unavailable |

`find`, `first`, `max` and field access with `?.` give options. `??` supplies a default.

```lisse
let xs = [3, 9, 4];
[find(xs, _ > 5), find(xs, _ > 50), max(xs) ?? 0, {a: 1}?.b ?? "none here"]
// => [some(9), none, 9, "none here"]
```

## do blocks

A `do` block chains steps that may stop early. With options it stops at the first `none`; with results at the
first `err`; with lists it tries every combination.

```lisse
let half = n => if n % 2 == 0 then ok(n / 2) else err(str(n) + " is odd");
[
  do { a <- half(20); b <- half(a); b },
  do { a <- half(20); b <- half(a); c <- half(b); c }
]
// => [ok(5), err("5 is odd")]
```

```lisse
do List { x <- [1, 2]; y <- [10, 20]; x + y }
// => [11, 21, 12, 22]
```

The same notation drives effects: in an extension environment, `do Extension { ... }` chains operations
([extensions](extensions.md)).

## Types

Types are ordinary values. `check(v, T)` returns `v` if it fits `T` and fails otherwise; annotations on
parameters, results and `let`s check too.

```lisse
let Point = {x: Num, y: Num};
let norm2 = (p: Point): Num => p.x * p.x + p.y * p.y;
let Age = refine(Int, n => n >= 0);
[norm2({x: 3, y: 4}), check(30, Age), check([1, 2], List<Int>)]
// => [25, 30, [1, 2]]
```

```lisse
check([1, "two"], List<Int>)
// => fault contract
```

Record types can have optional fields (`{name: Str, email?: Str}`) or allow more (`{name: Str, ...}`); unions are
written `A | B` in annotations.

## Faults

An error stops the program with a *fault*: a code and a message (`div_zero`, `contract`, `denied`, ...). The
host gets it as an exception. Inside a program, failures you expect are values (`err(...)`, `none`), not faults.

```lisse
1 / 0
// => fault div_zero
```

## What next

- Try things in the [REPL](repl.md).
- See how programs call your application's operations: [the extension environment](extensions.md).
- Embed it: [Python](python.md), [JavaScript](javascript.md), providers in [Rust](rust.md).
- The precise rules: [the syntax](../spec/syntax.md) and the [reference](reference.md).
