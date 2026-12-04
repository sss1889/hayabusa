# hayabusa

Fast mutation testing for Python projects.

Hayabusa generates mutations in your source code and runs your test suite against each mutation. If a test fails, the mutant is **killed** (your tests caught the change). If all tests pass, the mutant **survived** (a gap in your test coverage).

## Features

- **One pytest startup, not one per mutant** — Tests are imported and collected once. Every mutant runs in a `fork()` of that process, so interpreter startup, imports and collection are paid a single time.
- **In-memory mutation** — A mutated function is compiled and swapped into the running process. Source files on disk are never modified, and no stale bytecode can be picked up.
- **Per-test coverage selection** — A baseline pass records which lines of the mutable functions each test executes (which functions, on Python 3.11). A mutant only runs the tests that reach the mutated line; a mutant no test reaches is reported as survived without running anything.
- **Static import-based test mapping** — Analyzes `from app.* import ...` statements to determine which test files belong to which source files.
- **Git diff scoping** — `--since develop` runs mutations only on files changed since a git ref. Ideal for PR workflows.
- **Result caching** — Caches results keyed by source + test content hashes. Unchanged code skips re-execution.
- **Layer filtering** — Target specific directories via glob patterns. Skip infrastructure, presentation, or any layer you don't want to mutate.
- **Baseline validation** — Tests that fail without any mutation are excluded individually. No false kills from broken tests.
- **Parallel execution** — Mutants run in parallel across all cores, including many mutants of a single file.
- **Likeliest killer first** — A mutant's tests run fastest first, led by the test that last killed a mutant of the same function.

## Mutation Patterns (9 types)

| Category | Mutations |
|---|---|
| Comparison | `==↔!=`, `<↔<=`, `>↔>=`, `<↔>`, `<=↔>=` |
| Identity/Membership | `is↔is not`, `in↔not in` |
| Boolean | `and↔or`, remove `not` |
| Arithmetic | `+↔-`, `*↔/` |
| Constants | `n → n+1`, `True↔False` |
| Return | `return x → return None` |
| Control flow | `break↔continue` |
| Assignment | `a = x → a = None` |

Skipped automatically: `TYPE_CHECKING` blocks, `__repr__`/`__str__`/`__hash__`, logger calls, assert statements, type annotations, `# pragma: no mutate` lines.

## Setup

Add to your project's `pyproject.toml`:

```toml
[tool.hayabusa]
paths = ["src/**/*.py"]        # Source files to mutate (glob patterns)
tests = "tests"                 # Test directory
package = "src"                 # Package name for import analysis
exclude = ["**/interfaces/**"]  # Patterns to exclude
workers = 0                     # 0 = use all CPU cores
timeout_factor = 3.0            # Timeout = baseline duration of the tests a mutant runs * factor
min_timeout = 5.0               # ...but never less than this many seconds

# Optional
test_selection = "imports"      # "imports": a file's mutants run the test files that import it
                                # "coverage": any test under `tests` that executes the mutated line
exclude_tests = ["tests/slow"]  # Test files or directories to leave out (relative to the project root)
pytest_args = ["-o", "addopts="]  # Extra arguments for every pytest session
module_level = true             # false: only mutate function bodies (skip constants, class
                                # attributes, decorators, default arguments)
reimport = true                 # false: never import a module again to confirm a mutant. Needs
                                # module_level = false. Faster, but a function that already ran
                                # while the project was imported is only judged by its later calls
```

With `test_selection = "coverage"` the whole test directory is collected and run once as the baseline, whatever is being mutated. That finds tests that reach a file indirectly, at the price of a longer start.

## Usage

```bash
# List all mutants without running tests
hayabusa --root /path/to/project list

# Show source → test file mapping
hayabusa --root /path/to/project map

# Run mutation testing
hayabusa --root /path/to/project run

# Run only on files changed since a git ref
hayabusa --root /path/to/project run --since develop

# Filter to specific files
hayabusa --root /path/to/project run --file product_analysis

# Disable caching
hayabusa --root /path/to/project run --no-cache

# Override worker count
hayabusa --root /path/to/project run --workers 4

# Fail only below a score instead of on any surviving mutant, and write a JSON report
hayabusa --root /path/to/project run --fail-under 80 --json-report mutation.json
```

## GitHub Actions

hayabusa has to be installed into the same environment as your project and its tests.

```yaml
jobs:
  mutation:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0          # --since needs the history of the base branch
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -e . pytest git+https://github.com/sss1889/hayabusa.git
      - name: Mutation testing (files changed in this PR)
        run: hayabusa run --since origin/${{ github.base_ref || 'main' }}
```

- Use `--root path/to/project` (or `working-directory:`) when the project is not at the repository root.
- The step fails (exit code 1) when a mutant survives. Use `--fail-under SCORE` to fail only below a mutation score.
- On Actions, surviving mutants are annotated on their lines in the PR diff (the first 50) and a results table is added to the job summary.
- To reuse results between runs, cache `.hayabusa/` with `actions/cache`.
- Workers default to the CPUs available to the job, including container CPU limits.

## Output

```
============================================================
  hayabusa mutation testing results
============================================================
  Total mutants:    188
  Killed:           169
  Survived:         19
  Timeout:          0
  Errors:           0
  Skipped (no test):0
  Mutation score:   89.9%
  Time:             298.0s
============================================================
```

Survived mutants are listed with file, line number, and the mutation applied — showing exactly where your tests have gaps.

## How It Works

1. **Discover** — Glob source files from `paths`, exclude patterns
2. **Map** — Parse test files' imports to build a reverse index: source module → test files
3. **Collect** — Start pytest once inside the project's interpreter and collect all mapped tests
4. **Baseline** — Run every test once (in parallel forks), recording pass/fail, duration and the lines it executes. Failing tests are excluded.
5. **Mutate and run** — For each mutant, fork the collected process, swap the mutated code object into the live function and run only the tests that execute the mutated line, stopping at the first failure
6. **Cache** — Store results keyed by `sha256(source + mutation + test contents)`

### Mutations outside function bodies

A mutation of a module-level statement, class attribute, decorator or default argument (or of a function that already ran while the project was being imported) only takes effect when the module is imported again. Those mutants get a pytest session of their own, forked from an already started pytest:

1. **reimport** — fork of a process with the whole project imported; only the mutated module and the modules that import it are imported again. Kills are final; survivors are re-checked in the next mode, because something may have kept a reference to the old module.
2. **preloaded** — fork of a process with only third-party modules imported.
3. **clean** — fork of a process that has imported nothing but pytest.

Each mode first runs the tests unmutated and hands its mutants to the next mode if they do not pass, so a mode is only trusted where it behaves like a normal test run.

### Things to know

- Needs `os.fork()`: Linux, macOS or WSL.
- Tests run in forked processes with `-s` (no output capturing) and without the pytest cache; `pytest-xdist` and `pytest-cov` are switched off for the run.
- Test selection assumes a test's outcome only depends on the code it executes. Code that reads a function's source or bytecode instead of calling it (JIT compilers, for example) is not tracked.
- Set `HAYABUSA_DEBUG=1` to see pytest's output and per-phase timings.

## Requirements

- Python 3.11+
- pytest (used as the test runner)
- No additional dependencies

## License

MIT
