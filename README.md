# hayabusa

Fast mutation testing for Python projects.

Hayabusa generates mutations in your source code and runs your test suite against each mutation. If a test fails, the mutant is **killed** (your tests caught the change). If all tests pass, the mutant **survived** (a gap in your test coverage).

## Features

- **Static import-based test mapping** — No runtime profiling needed. Analyzes `from app.* import ...` statements to determine which tests cover which source files. Runs only relevant tests per mutation.
- **Git diff scoping** — `--since develop` runs mutations only on files changed since a git ref. Ideal for PR workflows.
- **Result caching** — Caches results keyed by source + test content hashes. Unchanged code skips re-execution.
- **Layer filtering** — Target specific directories via glob patterns. Skip infrastructure, presentation, or any layer you don't want to mutate.
- **Baseline validation** — Automatically detects and excludes failing tests before mutation runs. No false kills from broken tests.
- **Parallel execution** — Runs mutations across files in parallel using `ProcessPoolExecutor`.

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
timeout_factor = 3.0            # Timeout = baseline_duration * factor
```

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

# Skip baseline check
hayabusa --root /path/to/project run --no-baseline

# Disable caching
hayabusa --root /path/to/project run --no-cache

# Override worker count
hayabusa --root /path/to/project run --workers 4
```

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
3. **Baseline** — Run each relevant test file once; exclude any that fail (e.g., DB-dependent tests run locally)
4. **Mutate** — Generate mutations using `ast` module (one at a time per source file)
5. **Run** — Write mutated source → run relevant tests with `pytest -x` → restore original
6. **Cache** — Store results keyed by `sha256(source + mutation + test contents)`

## Requirements

- Python 3.11+
- pytest (used as the test runner)
- No additional dependencies

## License

MIT
