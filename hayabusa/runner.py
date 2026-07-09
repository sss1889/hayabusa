import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from .config import Config, resolve_workers
from .mapping import resolve_tests_for_module
from .mutate import Mutant


@dataclass
class MutantResult:
    mutant: Mutant
    status: str  # killed, survived, timeout, error, skipped_no_tests
    duration: float = 0.0


def run_all(
    mutants: list[Mutant],
    test_graph: dict[str, list[Path]],
    config: Config,
    baseline_durations: dict[str, float] | None = None,
) -> list[MutantResult]:
    by_file: dict[Path, list[Mutant]] = defaultdict(list)
    for m in mutants:
        by_file[m.file].append(m)

    results: list[MutantResult] = []
    work_items: list[tuple[Path, list[Mutant], list[str]]] = []

    for file, file_mutants in by_file.items():
        module = file_mutants[0].module
        tests = resolve_tests_for_module(module, test_graph)
        if not tests:
            results.extend(
                MutantResult(m, "skipped_no_tests") for m in file_mutants
            )
            continue
        test_strs = [str(t) for t in tests]
        work_items.append((file, file_mutants, test_strs))

    total = sum(len(ms) for _, ms, _ in work_items)
    done = 0
    workers = resolve_workers(config.workers)

    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _process_file,
                file,
                file_mutants,
                test_strs,
                config.project_root,
                config.timeout_factor,
                baseline_durations,
            ): file
            for file, file_mutants, test_strs in work_items
        }

        for future in as_completed(futures):
            file_results = future.result()
            results.extend(file_results)
            done += len(file_results)
            _print_progress(done, total)

    print(file=sys.stderr)
    return results


def run_baseline(
    test_files: set[str], config: Config
) -> tuple[bool, dict[str, float], set[str]]:
    durations: dict[str, float] = {}
    failed: set[str] = set()

    for test_file in sorted(test_files):
        start = time.monotonic()
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-x", "-q", "--tb=no", "--no-header", test_file],
            capture_output=True,
            text=True,
            cwd=config.project_root,
        )
        elapsed = time.monotonic() - start

        if result.returncode != 0:
            failed.add(test_file)
        else:
            durations[test_file] = elapsed

    passed_count = len(test_files) - len(failed)
    if failed:
        print(f"  Baseline: {passed_count} passed, {len(failed)} failed (excluded from run)", file=sys.stderr)
    else:
        print(f"  Baseline: {passed_count} passed", file=sys.stderr)

    all_passed = len(failed) == 0
    return all_passed, durations, failed


def _process_file(
    file: Path,
    mutants: list[Mutant],
    test_files: list[str],
    project_root: Path,
    timeout_factor: float,
    baseline_durations: dict[str, float] | None,
) -> list[MutantResult]:
    original = file.read_text()
    results: list[MutantResult] = []

    max_baseline = 0.0
    if baseline_durations:
        for tf in test_files:
            max_baseline = max(max_baseline, baseline_durations.get(tf, 10.0))
    timeout = max(max_baseline * timeout_factor, 30.0)

    try:
        for mutant in mutants:
            file.write_text(mutant.mutated_code)
            status, duration = _run_pytest(test_files, project_root, timeout)
            results.append(MutantResult(mutant=mutant, status=status, duration=duration))
    finally:
        file.write_text(original)

    return results


def _run_pytest(
    test_files: list[str], project_root: Path, timeout: float
) -> tuple[str, float]:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [
                sys.executable, "-m", "pytest",
                "-x", "-q", "--tb=no", "--no-header",
                "-p", "no:cacheprovider",
                *test_files,
            ],
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=timeout,
        )
        elapsed = time.monotonic() - start
        status = "killed" if proc.returncode != 0 else "survived"
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - start
        status = "timeout"
    except Exception:
        elapsed = time.monotonic() - start
        status = "error"

    return status, elapsed


def _print_progress(done: int, total: int) -> None:
    pct = done * 100 // total if total else 100
    print(f"\r  [{done}/{total}] {pct}% ", end="", flush=True, file=sys.stderr)
