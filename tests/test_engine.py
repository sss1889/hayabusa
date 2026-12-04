import ast
import textwrap

import pytest

from hayabusa.config import load_config
from hayabusa.discover import discover_targets
from hayabusa.mapping import build_import_graph, find_test_files, resolve_tests_for_module
from hayabusa.mutate import apply_site, find_sites, generate_mutants
from hayabusa.runner import run_all

CALC = '''
LIMIT = 10


def clamp(x):
    if x > LIMIT:
        return LIMIT
    return x


def unused(a):
    return a + 1


def countdown(n):
    while n > 0:
        n = n - 1
    return n


def make_adder(k):
    def add(x):
        return x + k
    return add


add_two = make_adder(2)
'''

TESTS = '''
from pkg.calc import add_two, clamp, countdown


def test_clamp():
    assert clamp(5) == 5
    assert clamp(50) == 10


def test_countdown():
    assert countdown(3) == 0


def test_add_two():
    assert add_two(1) == 3


def test_broken():
    assert False
'''


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "calc.py").write_text(CALC)
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_calc.py").write_text(TESTS)
    (tmp_path / "pyproject.toml").write_text(textwrap.dedent('''
        [tool.hayabusa]
        paths = ["pkg/**/*.py"]
        tests = "tests"
        package = "pkg"
        workers = 4
        min_timeout = 1.0
    '''))
    return tmp_path


def run(root):
    config = load_config(root)
    targets = discover_targets(config)
    test_files = find_test_files(root / config.tests, root, config.exclude_tests)
    graph = build_import_graph(root / config.tests, config.package, test_files)
    imported_by = {f: resolve_tests_for_module(m, graph) for f, m in targets}
    tests_by_file = {f: test_files for f, _ in targets} if config.test_selection == "coverage" else imported_by
    mutants = [mu for f, m in targets for mu in generate_mutants(f, f.read_text(), m)]
    if not config.module_level:
        mutants = [mu for mu in mutants if mu.in_function]
    results = run_all(mutants, tests_by_file, imported_by, config)
    assert [r.mutant for r in results] == mutants
    return {(r.mutant.lineno, r.mutant.op): r.status for r in results}


def test_verdicts(project):
    before = (project / "pkg" / "calc.py").read_text()
    status = run(project)

    assert status == {
        # module level: needs the module to be imported again
        (2, "const_int_incr"): "killed",
        (2, "assign_none"): "killed",
        # function bodies: patched into the running process
        (6, "cmp_gt_gteq"): "survived",
        (6, "cmp_gt_lt"): "killed",
        (7, "return_none"): "killed",
        (8, "return_none"): "killed",
        # never executed by a test
        (12, "return_none"): "survived",
        (12, "arith_add_sub"): "survived",
        (12, "const_int_incr"): "survived",
        (16, "cmp_gt_gteq"): "killed",
        (16, "cmp_gt_lt"): "killed",
        (17, "assign_none"): "killed",
        (17, "arith_sub_add"): "timeout",  # loops forever
        (17, "const_int_incr"): "killed",
        (18, "return_none"): "killed",
        # make_adder() already ran when the module was imported
        (23, "return_none"): "killed",
        (23, "arith_add_sub"): "killed",
        (24, "return_none"): "killed",
        (27, "assign_none"): "killed",
        (27, "const_int_incr"): "killed",
    }
    assert (project / "pkg" / "calc.py").read_text() == before


def test_all_tests_failing_means_skipped(project):
    (project / "tests" / "test_calc.py").write_text("from pkg.calc import clamp\n\n\ndef test_x():\n    assert clamp(1) == 2\n")
    assert set(run(project).values()) == {"skipped_no_tests"}


def test_apply_site_is_undone():
    tree = ast.parse(CALC)
    original = ast.unparse(tree)
    sites = find_sites(tree, CALC)
    assert sites
    for site in sites:
        undo = apply_site(site)
        mutated = ast.unparse(tree)
        assert mutated != original
        compile(tree, "calc.py", "exec")
        undo()
        assert ast.unparse(tree) == original


def test_github_report(project, tmp_path, monkeypatch, capsys):
    from hayabusa.mutate import Mutant
    from hayabusa.report import report_to_github
    from hayabusa.runner import MutantResult

    file = project / "pkg" / "calc.py"
    mutant = Mutant("id", file, "pkg.calc", 0, 6, 7, "cmp_gt_gteq", ">", ">=")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(project.parent))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    report_to_github([MutantResult(mutant, "survived"), MutantResult(mutant, "killed")], 1.0, project)

    out = capsys.readouterr().out
    assert out == f"::warning file={project.name}/pkg/calc.py,line=6,title=Surviving mutant::> -> >= [cmp_gt_gteq]\n"
    text = summary.read_text()
    assert "| 50.0% | 2 | 1 | 1 |" in text
    assert "`pkg/calc.py:6`" in text


def test_coverage_selection_finds_tests_that_do_not_import_the_target(project):
    # Only reaches pkg.calc through pkg.api, so the import mapping does not see it.
    (project / "pkg" / "api.py").write_text("from pkg import calc\n\n\ndef limit(x):\n    return calc.clamp(x)\n")
    (project / "tests" / "test_calc.py").unlink()
    (project / "tests" / "test_api.py").write_text(
        "from pkg.api import limit\n\n\ndef test_limit():\n    assert limit(50) == 10\n    assert limit(5) == 5\n"
    )
    (project / "tests" / "test_ignored.py").write_text("def test_never_runs():\n    assert False\n")
    config = (project / "pyproject.toml").read_text()

    by_imports = run(project)
    assert by_imports[(6, "cmp_gt_lt")] == "skipped_no_tests"

    (project / "pyproject.toml").write_text(
        config + 'test_selection = "coverage"\nexclude_tests = ["tests/test_ignored.py"]\npytest_args = ["-o", "addopts="]\n'
    )
    by_coverage = run(project)
    assert by_coverage[(6, "cmp_gt_lt")] == "killed"      # in clamp(), run in place
    assert by_coverage[(6, "cmp_gt_gteq")] == "survived"
    assert by_coverage[(2, "const_int_incr")] == "killed"  # module level: test_api.py ran clamp()
    assert by_coverage[(12, "return_none")] == "survived"  # unused()


def test_module_first_imported_inside_a_test(project):
    (project / "tests" / "test_calc.py").write_text(
        "def test_clamp():\n    from pkg.calc import clamp\n\n    assert clamp(5) == 5\n    assert clamp(50) == 10\n"
    )
    config = (project / "pyproject.toml").read_text()
    (project / "pyproject.toml").write_text(config + 'test_selection = "coverage"\nmodule_level = false\nreimport = false\n')

    status = run(project)

    assert status[(6, "cmp_gt_lt")] == "killed"
    assert status[(6, "cmp_gt_gteq")] == "survived"
    assert status[(7, "return_none")] == "killed"
    assert status[(12, "return_none")] == "survived"  # unused(): no test runs it
    assert "error" not in status.values()
