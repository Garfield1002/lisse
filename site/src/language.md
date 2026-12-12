title: The language — Lisse
# The language

<p class="lead">The part of Lisse that computes: values, functions, choices and types. No apps are involved, so
every example here runs anywhere, including the <a href="repl.html">playground</a>.</p>

Lisse is small on purpose. A program is one expression. It can't change a value once made, and on its own it has
no side effects. Anything that touches the outside world goes through operations, which the
[tour](tour.md) covers.

To run something from Python:

```python run
import lisse

print(lisse.show(lisse.Runtime().run("[1, 2, 3] |> map(_ * 10)")))     # -> [10, 20, 30]
```

## Values

Numbers, strings, `true` and `false`, `null`, lists and records. `let` gives a value a name for the rest of the
program.

```lisse
let ada = {name: "Ada", born: 1815, langs: ["en", "fr"]};
{name: upper(ada.name), age_in_1850: 1850 - ada.born, langs: len(ada.langs)}
// => {age_in_1850: 35, langs: 2, name: "ADA"}
```

Records show their fields in alphabetical order. Values never change: `merge` gives a new record and leaves the
old one alone.

```lisse
let p = {x: 1, y: 2};
[merge(p, {y: 5}), p]
// => [{x: 1, y: 5}, {x: 1, y: 2}]
```

`let` can also take a value apart:

```lisse
let {x, y} = {x: 3, y: 4};
let [first, second] = ["a", "b"];
[x * y, first + second]
// => [12, "ab"]
```

## Functions

`x => ...` is a function. Parameters can have types and default values.

```lisse
let greet = (name: Str, greeting = "Hello") => greeting + ", " + name + "!";
[greet("Ada"), greet("Alan", "Hi")]
// => ["Hello, Ada!", "Hi, Alan!"]
```

A function that calls itself is declared with `letrec`:

```lisse
letrec fact = n => if n <= 1 then 1 else n * fact(n - 1);
fact(10)
// => 3628800
```

## Pipelines

`|>` passes a value to the next function: `x |> f(a)` means `f(x, a)`. Inside an argument, `_` stands for "the
item": `filter(_ % 2 == 0)` keeps the even numbers.

```lisse
range(1, 11)
  |> filter(_ % 2 == 0)
  |> map(_ * _)
  |> sum
// => 220
```

Both `_` in `_ * _` are the same item, so that squares each number. The library has the usual list, record and
string functions: `map`, `filter`, `reduce`, `sort_by`, `group_by`, `find`, `keys`, `merge`, `split`, `join`,
`upper` and more (see [the reference](reference.md#the-standard-library)).

```lisse
let orders = [{who: "ada", total: 30}, {who: "alan", total: 12}, {who: "ada", total: 5}];
orders |> filter(_.total > 10) |> map(_.who)
// => ["ada", "alan"]
```

## Choices

`if ... then ... else` chooses between two values. For more shapes, use **tagged values**: a name with an
optional payload, like `#circle(2)` or `#empty`. `match` picks the arm that fits.

```lisse
let area = shape => match shape {
  #circle(r) => 3.14 * r * r,
  #rect({w, h}) => w * h,
  #empty => 0
};
[#circle(1), #rect({w: 2, h: 3}), #empty] |> map(area)
// => [3.14, 6, 0]
```

## Missing values and failures

Lisse keeps three situations apart, each with its own tagged values:

| situation | values | example |
|---|---|---|
| there may be no value | `some(x)` or `none` | `find(xs, _ > 5)` |
| something succeeded or failed | `ok(x)` or `err(reason)` | parsing, validating |
| the information isn't available | `known(x)` or `unknown(reason)` | a sensor that is offline |

`??` gives a default for a missing value. `?.` reads a field that may not be there.

```lisse
let xs = [3, 9, 4];
[find(xs, _ > 5), find(xs, _ > 50), max(xs) ?? 0, {a: 1}?.b ?? "none here"]
// => [some(9), none, 9, "none here"]
```

## Steps that may stop

A `do` block runs steps in order and stops at the first one that fails. With `ok` and `err`, the block stops at
the first `err`:

```lisse
let half = n => if n % 2 == 0 then ok(n / 2) else err(str(n) + " is odd");
[
  do { a <- half(20); b <- half(a); b },
  do { a <- half(20); b <- half(a); c <- half(b); c }
]
// => [ok(5), err("5 is odd")]
```

`a <- half(20)` means "do `half(20)`; if it worked, call the result `a` and go on". This is the same `do` that
chains operations in the [tour](tour.md). There, each step is an operation run by the host, and a step that
fails (a refused operation, for example) stops the program.

## Types

Types are ordinary values. `check(v, T)` returns `v` if it fits `T` and fails otherwise. Annotations on
parameters and results check the same way.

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

Record types can have optional fields (`{name: Str, email?: Str}`) or accept extra ones (`{name: Str, ...}`).
`A | B` is either type. Operations declare their inputs and outputs with these same types, and the host checks
them on every call.

## Errors

A mistake stops the program with a **fault**: a code and a message, like `div_zero` or `contract`. The host
receives it as an exception. Inside a program, failures you expect should be values (`err(...)`, `none`) rather
than faults.

```lisse
1 / 0
// => fault div_zero
```

`fail({code: "not_found", message: "no such user"})` raises a fault of your own. When a program calls
operations, `attempt(step)` runs a step and gives `err({code, message})` if it fails, instead of stopping (see
[deciding what runs](policies.md#when-a-step-is-refused)). The [reference](reference.md#faults) lists every code.

## Where to go from here

- Try anything above in the [playground](repl.md).
- The exact grammar: [spec/syntax.md](../spec/syntax.md). Types in depth: [spec/types.md](../spec/types.md).
- Next guide: [expose your operations](providers.md).
