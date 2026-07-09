import sys
from collections import Counter
from pathlib import Path

from .runner import MutantResult


def _short(path: Path, root: Path | None = None) -> str:
    if root:
        try:
            return str(path.relative_to(root))
        except ValueError:
            pass
    return str(path)


def print_summary(results: list[MutantResult], elapsed: float, root: Path | None = None) -> None:
    counts = Counter(r.status for r in results)
    total = len(results)
    killed = counts.get("killed", 0)
    survived = counts.get("survived", 0)
    timeout = counts.get("timeout", 0)
    skipped = counts.get("skipped_no_tests", 0)
    errors = counts.get("error", 0)

    testable = total - skipped
    score = (killed / testable * 100) if testable > 0 else 0.0

    print(f"\n{'=' * 60}")
    print(f"  hayabusa mutation testing results")
    print(f"{'=' * 60}")
    print(f"  Total mutants:    {total}")
    print(f"  Killed:           {killed}")
    print(f"  Survived:         {survived}")
    print(f"  Timeout:          {timeout}")
    print(f"  Errors:           {errors}")
    print(f"  Skipped (no test):{skipped}")
    print(f"  Mutation score:   {score:.1f}%")
    print(f"  Time:             {elapsed:.1f}s")
    print(f"{'=' * 60}")


def print_survived(results: list[MutantResult], root: Path | None = None) -> None:
    survived = [r for r in results if r.status == "survived"]
    if not survived:
        return

    print(f"\n  SURVIVED MUTANTS ({len(survived)}):\n")
    for r in sorted(survived, key=lambda r: (r.mutant.file, r.mutant.lineno)):
        print(f"  {_short(r.mutant.file, root)}:{r.mutant.lineno}")
        print(f"    {r.mutant.original} -> {r.mutant.replacement}  [{r.mutant.op}]")
        print()


def print_file_summary(results: list[MutantResult], root: Path | None = None) -> None:
    by_file: dict[Path, list[MutantResult]] = {}
    for r in results:
        by_file.setdefault(r.mutant.file, []).append(r)

    print(f"\n  Per-file breakdown:\n")
    for file in sorted(by_file):
        file_results = by_file[file]
        counts = Counter(r.status for r in file_results)
        total = len(file_results)
        killed = counts.get("killed", 0)
        survived = counts.get("survived", 0)
        skipped = counts.get("skipped_no_tests", 0)
        testable = total - skipped
        score = (killed / testable * 100) if testable > 0 else 0.0

        status_parts = []
        if killed:
            status_parts.append(f"K:{killed}")
        if survived:
            status_parts.append(f"S:{survived}")
        if skipped:
            status_parts.append(f"skip:{skipped}")

        status_str = " ".join(status_parts)
        print(f"  {score:5.1f}%  {_short(file, root)}  ({status_str})")


def exit_code(results: list[MutantResult]) -> int:
    survived = sum(1 for r in results if r.status == "survived")
    return 1 if survived > 0 else 0
