# crap

**Find the code that is both complicated and untested, and keep new code like it out of your build.**

`crap` gives every function in a Swift or Python project a **CRAP score** (Change Risk Anti-Patterns).
The score combines cyclomatic complexity with test coverage. It writes an interactive HTML report and
fails the build only when risky code is new or has got worse, so an existing codebase can adopt it today
without fixing its past first.

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![Dependencies: none](https://img.shields.io/badge/dependencies-none-2e6b4c)
![Languages: Swift · Python](https://img.shields.io/badge/scores-Swift%20%C2%B7%20Python-b3261e)

```
======================================================================
                    CRAP SCORE RISK ANALYSIS
======================================================================
Evaluated Functions : 65
Fail (> 30)  : 1 (1.54%)
Passing Functions   : 64 (CRAP ≤ 30)
Average Coverage    : 94.5%
----------------------------------------------------------------------
FAILING FUNCTIONS (CRAP > 30):
  CRAP   COMP    COV%  LOCATION & FUNCTION
   30.0    30   96.6%  src/crap_score/analyzer.py:441 (extract_function_data)
----------------------------------------------------------------------
BASELINE: 0 new failing, 0 worse, 0 fixed
======================================================================
```
<sub>Real output: `crap check` run on this repository.</sub>

---

## Why CRAP?

Coverage alone cannot tell a trivial getter from a 40-branch state machine. Complexity alone cannot tell
well-tested code from code nobody has run. CRAP looks at both together:

```
CRAP(m) = complexity(m)² × (1 − coverage(m))³ + complexity(m)
```

A fully tested function scores exactly its complexity. As coverage drops, the score of a branchy
function grows quadratically, so the functions that are most likely to break are the ones that rise to the top.
Above the threshold, a function is too complex for the tests that cover it. The default is **6 for
Python**: a fully tested function may have complexity up to 6, an untested one up to 2. It is **8 for
Swift**, which counts more decision points for the same logic (`guard`, `??`, each clause of
`if let a, let b`) and whose llvm-cov regions (`fatalError`, `default:`) are rarely all covered. The
original article used 30, which lets an untested function of complexity 5 pass.
([This Code is CRAP](https://testing.googleblog.com/2011/02/this-code-is-crap.html))

## What you get

### A gate that only fails on new risk
`crap baseline` records today's scores, and `crap check` fails only when a function over the threshold
is **new** or **scores worse** than in the baseline. Legacy hotspots don't block you, and they don't
spread either. Functions are tracked by file and name, not line number, so moving code around doesn't
look like a regression.

### Precise, per-function scoring
- **Swift.** Complexity is counted from lexed tokens over each function's exact source range, taken from
  the `llvm-cov` record. Nested closures and local functions are cut out and scored on their own, and
  duplicate records from generic specialisations are merged. Region coverage comes from `llvm-cov export`.
- **Python.** Complexity is counted from each function's `ast`, and coverage is the share of the body's
  statements and branch arcs that coverage.py saw run. Nested functions are scored on their own; the
  `def` line runs on import, so it never inflates coverage.

### A report you can actually explore
A single self-contained HTML file that works offline, in light and dark mode. It shows the pass/fail
split, the files where risk concentrates, and a searchable, sortable list of every function with filters
for failing, passing and untested code. The same data is also written as JSON for your own tooling.

### Zero dependencies, one folder
`crap` uses only the Python standard library. Everything it writes goes into `.crap/`, together with a
`.gitignore` that keeps only `baseline.json` in git.

---

## How it works

```text
1. Your tests run with coverage   →  .crap/coverage.json   (llvm-cov export or coverage.py JSON)
2. crap scores every function     →  complexity × coverage, per function
3. crap compares to the baseline  →  .crap/baseline.json   (committed)
4. You read the result            →  terminal summary + .crap/report.html
5. CI gets an exit code           →  0 pass · 1 new or worse risk · 2 setup problem
```

`crap` detects the coverage format, so one tool covers both languages. With `coverage_command` set,
`crap` runs your tests itself whenever the coverage file is missing or older than a `.swift` or `.py` file
in the project (hidden directories and build output are skipped), or every time you pass `--recompute`.

---

## Quick start

**Install** (needs Python 3.11+ and [uv](https://docs.astral.sh/uv/)):

```sh
git clone <this repo> ~/dev/crap-score
cd ~/dev/crap-score
make install          # uv tool install --force --editable .
crap --version
```

`crap` lands in `~/.local/bin`, which must be on your `PATH`. The install is editable, so `git pull`
updates it. Without uv, use `pipx install --editable .`. Remove it with `make uninstall`.

**Use it** in your project:

```sh
cd MyProject
crap init            # detect the project and write a commented .crap.toml; check source_roots
crap baseline        # accept today's scores into .crap/baseline.json, and commit that file
crap check           # score, write .crap/report.html, exit 1 on new or worse failures
crap report          # the same, but never fails
```

`crap init` looks at the directory. With `Package.swift`, it sets `source_roots = ["Sources"]` and a
`swift test` coverage command. If `Tests/` has Swift files and none of them imports XCTest (a `@main`
test runner), `swift test` can't run them without Xcode, so it uses a command that compiles `Sources/`
(minus the app's `@main` file) with `Tests/` using swiftc coverage flags, runs the binary, and exports
the coverage with `llvm-cov`. With an `.xcodeproj` or `.xcworkspace`, it sets the folder named after the
project and leaves the coverage command to you, because it needs a scheme. With `pyproject.toml`,
`setup.py` or `setup.cfg`, it sets `src/` (or the top-level packages) and a `coverage run --branch`
command for pytest or unittest.

| Exit | Meaning |
|:----:|---------|
| `0` | passed (or `baseline` / `report` / `init` done) |
| `1` | `check`: a function over the threshold is new or worse than the baseline |
| `2` | setup problem: no coverage export, no baseline, bad `.crap.toml` |

---

## Configure with `.crap.toml`

`crap` finds the nearest `.crap.toml` by searching up from the current directory, so it works from any
subfolder. Paths are relative to the file, and every setting has a command-line override
(`crap check --help`).

```toml
name = "MyApp"                              # report title; default: the directory name
source_roots = ["Sources/MyApp"]            # score only these; default: every file in the project
export_json = ".crap/coverage.json"         # llvm-cov export or coverage.py JSON
coverage_command = "./scripts/coverage.sh"  # runs when export_json is missing or stale, or with --recompute
threshold = 8                               # fail above this; default: 8 for Swift, 6 for Python
baseline = ".crap/baseline.json"            # commit this
report_dir = ".crap"                        # report.json + report.html
include_implicit = false                    # Swift: score &&, ||, ?? and autoclosures separately
```

<details>
<summary><b>Swift: producing the coverage export</b></summary>

SwiftPM package:

```sh
swift test --enable-code-coverage
mkdir -p .crap
cp "$(swift test --show-codecov-path)" .crap/coverage.json
```

Plain `swiftc` build:

```sh
swiftc -profile-generate -profile-coverage-mapping … -o build/Tests
LLVM_PROFILE_FILE=build/tests-%p.profraw build/Tests
xcrun llvm-profdata merge -sparse build/*.profraw -o build/tests.profdata
xcrun llvm-cov export build/Tests -instr-profile build/tests.profdata -format=text \
    -ignore-filename-regex='Tests/' > .crap/coverage.json
```

`xcrun swift-demangle` turns symbols into readable names when it is available.
</details>

<details>
<summary><b>Python: producing the coverage export</b></summary>

Run the tests with branch coverage, from the directory that holds `.crap.toml`. Without `--branch`,
untaken branches don't count, coverage reads high and scores read low; `crap` warns when the report has
no branch data. `crap init` writes a command like this one for a Python project:

```toml
source_roots = ["src/mypkg"]
coverage_command = "coverage run --data-file=.crap/.coverage --branch --source=src -m pytest; coverage json --data-file=.crap/.coverage -o .crap/coverage.json"
```

Complexity counts `if`/`elif`, loops, `except` clauses, conditional expressions, extra `and`/`or`
operands, comprehension `for`s and `if`s, and `match` cases other than a final `case _`. Lambdas count
towards the function that contains them.
</details>

<details>
<summary><b>What lives in <code>.crap/</code></b></summary>

| File | In git? |
|------|:-------:|
| `baseline.json`: the accepted scores `crap check` compares against | ✅ |
| `baseline.html`: a view of the baseline | — |
| `report.json`, `report.html`: the latest `check` / `report` run | — |
| `coverage.json`: the coverage export | — |

`crap` writes `.crap/.gitignore` the first time it writes there. It never overwrites an existing one, and
it never writes one into a directory that is not named `.crap`.
</details>

---

## Set it up with an AI coding agent

`crap` is easy to hand to Claude Code, Cursor, Copilot or any other coding agent. Paste one of these
prompts into a session opened in **your** project, after `crap` is installed.

**Swift package (SwiftPM)**

```text
Set up the `crap` CLI (CRAP scores from llvm-cov) for this Swift package.
1. Run `crap init` to create .crap.toml.
2. Set source_roots to the Sources/ directories of our own targets (not tests, not dependencies).
3. Set coverage_command to a command that runs `swift test --enable-code-coverage` and copies the
   file printed by `swift test --show-codecov-path` to .crap/coverage.json. Make sure the copy still
   happens if a test fails.
4. Run `crap report --recompute` and fix the config until it scores our functions (not zero, and no
   files from .build/ or Tests/).
5. Run `crap baseline`, then `crap check`, and confirm it exits 0.
Show me the final .crap.toml and the top 5 failing functions.
```

**Xcode app or framework**

```text
Configure `crap` for this Xcode project. It needs an llvm-cov JSON export at .crap/coverage.json.
Work out how to produce it: run the tests with `xcodebuild test -enableCodeCoverage YES` and a fixed
-derivedDataPath, find the Coverage.profdata and the test binary, and run
`xcrun llvm-cov export -format=text -instr-profile <profdata> <binary> > .crap/coverage.json`.
Put this in scripts/coverage.sh, set it as coverage_command in .crap.toml (create it with `crap init`),
and set source_roots to our app sources only. Verify with `crap report --recompute`, then record the
baseline with `crap baseline`.
```

**Python project (pytest or unittest)**

```text
Add CRAP scoring to this Python project with the `crap` CLI, which reads coverage.py JSON.
- Create .crap.toml with `crap init`, then set source_roots to our package directory only.
- Set coverage_command so it runs our test suite under
  `coverage run --data-file=.crap/.coverage --branch --source=<package dir>` and then
  `coverage json --data-file=.crap/.coverage -o .crap/coverage.json`. Use the test runner this project
  already uses. If coverage.py isn't a dev dependency, use `uvx coverage` or add it the way this
  project manages dependencies.
- The JSON must still be written when some tests fail.
- Run `crap report --recompute` and check that the scored files are ours and coverage looks plausible.
- Run `crap baseline` and `crap check`, and add Makefile/justfile/npm-style targets if the project has one.
```

**Gate pull requests in CI**

```text
Add a CI step that runs `crap check --recompute` after the tests, using our existing .crap.toml.
Install crap the same way the README of crap-score does, or with `pipx install` from its repository.
Fail the job on exit code 1 or 2, and upload .crap/report.html as a build artifact so reviewers can open
it. Don't change the threshold or regenerate the baseline in CI.
```

**Bring a failing function under the threshold**

```text
`crap check` reports <function> in <file> with CRAP <score> (complexity <n>, coverage <p>%).
Bring it to the threshold in .crap.toml or below. Prefer adding tests for the uncovered branches first. Only split the function
if complexity alone keeps it above the threshold. Re-run `crap check --recompute` to confirm, and don't edit
.crap/baseline.json by hand.
```

> **Tip:** once the gate is in place, regenerate the baseline (`crap baseline`) only on purpose, for
> example after a refactor that removes debt. Commit it in the same change, so reviewers can see what
> was accepted.

---

## Develop

```sh
make test            # unit tests (unittest, no dependencies)
make crap            # this repo scores itself: coverage via uvx, then crap check
make crap-baseline   # accept the current scores of this repo
```
