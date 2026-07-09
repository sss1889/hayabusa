import argparse
import sys
import time
from pathlib import Path

from .cache import cache_key, load_cache, save_cache, update_cache
from .config import load_config
from .discover import discover_targets, filter_by_git_diff
from .mapping import build_import_graph, print_mapping, resolve_tests_for_module
from .mutate import generate_mutants
from .report import exit_code, print_file_summary, print_summary, print_survived
from .runner import MutantResult, run_all, run_baseline


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hayabusa", description="Fast mutation testing")
    parser.add_argument("--root", type=Path, default=None, help="Project root (default: cwd)")
    sub = parser.add_subparsers(dest="command")

    list_p = sub.add_parser("list", help="List mutants without running tests")
    list_p.add_argument("--since", help="Only files changed since git ref")

    sub.add_parser("map", help="Show source-to-test mapping")

    run_p = sub.add_parser("run", help="Run mutation testing")
    run_p.add_argument("--since", help="Only files changed since git ref")
    run_p.add_argument("--no-baseline", action="store_true", help="Skip baseline test run")
    run_p.add_argument("--file", type=str, help="Filter target files by path substring")
    run_p.add_argument("--workers", type=int, default=None, help="Override worker count")
    run_p.add_argument("--no-cache", action="store_true", help="Disable result caching")

    args = parser.parse_args(argv)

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


def _cmd_list(config, args) -> int:
    targets = discover_targets(config)
    if hasattr(args, "since") and args.since:
        targets = filter_by_git_diff(targets, args.since, config.project_root)

    total = 0
    for file, module in targets:
        source = file.read_text()
        mutants = generate_mutants(file, source, module)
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
    graph = build_import_graph(test_dir, config.package)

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
        source = file.read_text()
        mutants = generate_mutants(file, source, module)
        all_mutants.extend(mutants)

    if not all_mutants:
        print("No mutants generated.")
        return 0

    test_dir = config.project_root / config.tests
    print(f"Building import graph from {test_dir}...")
    graph = build_import_graph(test_dir, config.package)

    relevant_tests: set[str] = set()
    for file, module in targets:
        for t in resolve_tests_for_module(module, graph):
            relevant_tests.add(str(t))

    if not relevant_tests:
        print("No test files map to any target. All mutants skipped.")
        return 0

    baseline_durations = None
    excluded_tests: set[str] = set()
    if not args.no_baseline:
        print(f"Running baseline ({len(relevant_tests)} test files)...")
        _, baseline_durations, excluded_tests = run_baseline(relevant_tests, config)
        if excluded_tests:
            for mod in list(graph.keys()):
                graph[mod] = [t for t in graph[mod] if str(t) not in excluded_tests]

    use_cache = not args.no_cache
    cache = load_cache(config.project_root) if use_cache else {}

    to_run: list[int] = []
    results: list[MutantResult] = []
    cache_hits = 0

    for i, mutant in enumerate(all_mutants):
        if use_cache:
            tests = resolve_tests_for_module(mutant.module, graph)
            if tests:
                key = cache_key(mutant, tests)
                cached = cache.get(key)
                if cached:
                    results.append(MutantResult(mutant=mutant, status=cached.status, duration=cached.duration))
                    cache_hits += 1
                    continue
        to_run.append(i)

    if cache_hits:
        print(f"Cache: {cache_hits} hits, {len(to_run)} to run")

    if to_run:
        run_mutants = [all_mutants[i] for i in to_run]
        print(f"Running {len(run_mutants)} mutants...")
        start = time.monotonic()
        run_results = run_all(run_mutants, graph, config, baseline_durations)

        elapsed = time.monotonic() - start

        for r in run_results:
            results.append(r)
            if use_cache and r.status != "skipped_no_tests":
                tests = resolve_tests_for_module(r.mutant.module, graph)
                if tests:
                    key = cache_key(r.mutant, tests)
                    update_cache(cache, key, r.status, r.duration)
    else:
        elapsed = 0.0
        print("All results from cache.")

    if use_cache:
        save_cache(config.project_root, cache)

    print_summary(results, elapsed, config.project_root)
    print_file_summary(results, config.project_root)
    print_survived(results, config.project_root)

    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
