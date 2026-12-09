# Acceptance examples (brief §16)

| # | example | status | where |
|---|---|---|---|
| 1 | Generic functions over differently typed values | done | `monads.json` (`map`, `flat_map`, `product` over Option/Result/Known/List/Plan); `test_laws.py` |
| 2 | Optional static contracts with mandatory runtime enforcement | done | `functions.json` (contracts), `test_check.py::test_strict_makes_residuals_errors` (the runtime contract runs whatever the checker said), `test_laws.py::test_gradual_guarantee` |
| 3 | Serializable lexical closures | done | `test_serialization.py::test_closures`, `test_only_free_locals_are_captured` |
| 4 | Partial application with inspectable residual signatures | done | `functions.json` (`sig`), `plans.json` (`sig(session.send @ {session: "t1"})`), `test_laws.py::test_partial_application` |
| 5 | The same `do` syntax for Option, Result, List and Plan | done | `monads.json`, `plans.json`, `test_laws.py::test_do_desugars` |
| 6 | Explicit preservation of nested monads | done | `monads.json`: `do { x <- some(5); some(x) }` is `some(some(5))`; `<- some(x)` is `some(5)` |
| 7 | Generic traversal resolved at runtime | done | `monads.json`, `plans.json` (`traverse` over Option and Plan; empty lists need a context) |
| 8 | Dynamic construction of effect sequences | done | `plans.json`: `do { names <- content.list(); <- traverse(names, ...) }` |
| 9 | Execution through a mock authorized command registry | done | `plans.json` (grants, denials, traces), `test_security.py` |
| 10 | Identical pure semantics in Python and JavaScript | **not started** | phase 5: the fixtures are JSON and the mock host is data-driven so a JS evaluator can run them unchanged |
