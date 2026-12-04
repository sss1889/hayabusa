import argparse
import sys
import time
from pathlib import Path

from .cache import KeyMaker, load_cache, save_cache, update_cache
from .config import load_config
from .discover import discover_targets, filter_by_git_diff
from .mapping import build_import_graph, find_test_files, print_mapping, resolve_tests_for_module
from .mutate import generate_mutants
from .report import (
    exit_code,
    print_file_summary,
    print_summary,
    print_survived,
    print_timing,
    report_to_github,
    write_json_report,
)
from .runner import MutantResult, phases, run_all


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hayabusa", description="Fast mutation testing")
    parser.add_argument("--root", type=Path, default=None, help="Project root (default: cwd)")
    sub = parser.add_subparsers(dest="command")

    list_p = sub.add_parser("list", help="List mutants without running tests")
    list_p.add_argument("--since", help="Only files changed since git ref")

    sub.add_parser("map", help="Show source-to-test mapping")

    run_p = sub.add_parser("run", help="Run mutation testing")
    run_p.add_argument("--since", help="Only files changed since git ref")
    run_p.add_argument("--no-baseline", action="store_true", help="No effect: the baseline is one parallel pass and is always run")
    run_p.add_argument("--file", type=str, help="Filter target files by path substring")
    run_p.add_argument("--workers", type=int, default=None, help="Override worker count")
    run_p.add_argument("--no-cache", action="store_true", help="Disable result caching")
    run_p.add_argument(
        "--fail-under", type=float, default=None, metavar="SCORE",
        help="Exit 1 only if the mutation score is below SCORE (default: exit 1 if any mutant survives)",
    )
    run_p.add_argument("--json-report", type=Path, default=None, help="Write results (score, non-killed mutants) as JSON")
    run_p.add_argument(
        "--test-selection", choices=["imports", "coverage"], default=None,
        help="Override test_selection from the config",
    )

    args = parser.parse_args(argv)

    # Progress goes to stderr; keep stdout in step with it when both end up in one log.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)

    if not args.command:
        parser.print_help()
        return 0

    config = load_config(args.root)

    if args.command == "list":
        return _cmd_list(config, args)
    elif args.command == "map":
        return _cmd_map(config)
    elif args.command == "run":
        return _cmd_run(config, args)

    return 0


def _mutants_of(config, file: Path, module: str) -> list:
    mutants = generate_mutants(file, file.read_text(), module)
    if not config.module_level:
        mutants = [m for m in mutants if m.in_function]
    return mutants


def _cmd_list(config, args) -> int:
    targets = discover_targets(config)
    if hasattr(args, "since") and args.since:
        targets = filter_by_git_diff(targets, args.since, config.project_root)

    total = 0
    for file, module in targets:
        mutants = _mutants_of(config, file, module)
        if mutants:
            print(f"{file}  ({len(mutants)} mutants)")
            for m in mutants:
                print(f"  L{m.lineno}: {m.original} -> {m.replacement}  [{m.op}]")
        total += len(mutants)

    print(f"\nTotal: {len(targets)} files, {total} mutants")
    return 0


def _cmd_map(config) -> int:
    targets = discover_targets(config)
    test_dir = config.project_root / config.tests
    graph = build_import_graph(
        test_dir, config.package, find_test_files(test_dir, config.project_root, config.exclude_tests)
    )

    target_files = [f for f, _ in targets]
    print_mapping(graph, target_files, config.package)

    mapped = 0
    for file, module in targets:
        tests = resolve_tests_for_module(module, graph)
        if tests:
            mapped += 1

    print(f"\n{mapped}/{len(targets)} source files have mapped tests")
    return 0


def _cmd_run(config, args) -> int:
    if args.workers is not None:
        config.workers = args.workers
    if args.test_selection is not None:
        config.test_selection = args.test_selection

    targets = discover_targets(config)
    if args.since:
        targets = filter_by_git_diff(targets, args.since, config.project_root)
    if args.file:
        targets = [(f, m) for f, m in targets if args.file in str(f)]

    if not targets:
        print("No target files found.")
        return 0

    print(f"Discovering mutants in {len(targets)} files...")
    all_mutants = []
    for file, module in targets:
        all_mutants.extend(_mutants_of(config, file, module))

    if not all_mutants:
        print("No mutants generated.")
        return 0

    test_dir = config.project_root / config.tests
    print(f"Building import graph from {test_dir}...")
    test_files = find_test_files(test_dir, config.project_root, config.exclude_tests)
    graph = build_import_graph(test_dir, config.package, test_files)

    # Test files that import a target. With test_selection = "coverage" every test is a
    # candidate for every target, and the baseline's coverage decides which ones run.
    imported_by = {file: resolve_tests_for_module(module, graph) for file, module in targets}
    if config.test_selection == "coverage":
        tests_by_file = {file: test_files for file, _ in targets}
    else:
        tests_by_file = imported_by
    if not any(tests_by_file.values()):
        print("No test files map to any target. All mutants skipped.")
        return 0

    use_cache = not args.no_cache
    cache = load_cache(config.project_root) if use_cache else {}
    keys = KeyMaker()

    results: list[MutantResult | None] = [None] * len(all_mutants)
    to_run: list[int] = []
    for i, mutant in enumerate(all_mutants):
        tests = tests_by_file[mutant.file]
        cached = cache.get(keys.key(mutant, tests)) if use_cache and tests else None
        if cached:
            results[i] = MutantResult(mutant=mutant, status=cached.status, duration=cached.duration)
        else:
            to_run.append(i)

    cache_hits = len(all_mutants) - len(to_run)
    if cache_hits:
        print(f"Cache: {cache_hits} hits, {len(to_run)} to run")

    elapsed = 0.0
    if to_run:
        print(f"Running {len(to_run)} mutants...")
        start = time.monotonic()
        run_results = run_all([all_mutants[i] for i in to_run], tests_by_file, imported_by, config)
        elapsed = time.monotonic() - start

        for i, r in zip(to_run, run_results):
            results[i] = r
            if use_cache and r.status not in ("skipped_no_tests", "error"):
                update_cache(cache, keys.key(r.mutant, tests_by_file[r.mutant.file]), r.status, r.duration)
        if use_cache:
            save_cache(config.project_root, cache)
    else:
        print("All results from cache.")

    print_summary(results, elapsed, config.project_root)
    print_timing(results, phases)
    print_file_summary(results, config.project_root)
    print_survived(results, config.project_root)
    report_to_github(results, elapsed, config.project_root)
    if args.json_report:
        write_json_report(results, elapsed, config.project_root, args.json_report, phases)

    return exit_code(results, args.fail_under)


if __name__ == "__main__":
    sys.exit(main())
