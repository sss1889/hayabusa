import json
import os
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


def print_timing(results: list[MutantResult], phases: dict[str, float]) -> None:
    """Where the time went: per phase, and per verdict for the mutants that ran."""
    if phases:
        print("\n  Time by phase:\n")
        for name, seconds in phases.items():
            print(f"  {seconds:8.1f}s  {name}")

    by_status: dict[str, list[float]] = {}
    for r in results:
        if r.duration > 0:
            by_status.setdefault(r.status, []).append(r.duration)
    if by_status:
        print("\n  Time per mutant (summed over workers):\n")
        for status, seconds in sorted(by_status.items()):
            seconds.sort()
            print(
                f"  {status:9} {len(seconds):6} run  total {sum(seconds):8.1f}s  "
                f"median {seconds[len(seconds) // 2]:.3f}s  p95 {seconds[int(len(seconds) * 0.95)]:.3f}s  "
                f"max {seconds[-1]:.2f}s"
            )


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


MAX_ANNOTATIONS = 50


def report_to_github(results: list[MutantResult], elapsed: float, root: Path) -> None:
    """On GitHub Actions: annotate surviving mutants on their lines and add a job summary."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return

    # Annotations want paths relative to the repository, which may be above the project root.
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or root).resolve()
    survived = sorted(
        (r for r in results if r.status == "survived"),
        key=lambda r: (r.mutant.file, r.mutant.lineno),
    )
    for r in survived[:MAX_ANNOTATIONS]:
        message = f"{r.mutant.original} -> {r.mutant.replacement} [{r.mutant.op}]"
        print(
            f"::warning file={_escape(_short(r.mutant.file, workspace), prop=True)},"
            f"line={r.mutant.lineno},title=Surviving mutant::{_escape(message)}"
        )

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    counts = Counter(r.status for r in results)
    testable = len(results) - counts.get("skipped_no_tests", 0)
    score = counts.get("killed", 0) / testable * 100 if testable else 0.0
    lines = [
        "## Mutation testing",
        "",
        "| Score | Mutants | Killed | Survived | Timeout | Errors | Skipped (no test) | Time |",
        "|---|---|---|---|---|---|---|---|",
        f"| {score:.1f}% | {len(results)} | {counts.get('killed', 0)} | {counts.get('survived', 0)} "
        f"| {counts.get('timeout', 0)} | {counts.get('error', 0)} | {counts.get('skipped_no_tests', 0)} | {elapsed:.1f}s |",
    ]
    if survived:
        lines += ["", f"### Surviving mutants ({len(survived)})", "", "| Location | Mutation |", "|---|---|"]
        for r in survived:
            mutation = f"{r.mutant.original} -> {r.mutant.replacement}".replace("|", "\\|").replace("\n", " ")
            lines.append(f"| `{_short(r.mutant.file, root)}:{r.mutant.lineno}` | `{mutation}` |")
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _escape(text: str, prop: bool = False) -> str:
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        text = text.replace(":", "%3A").replace(",", "%2C")
    return text


def mutation_score(results: list[MutantResult]) -> float:
    testable = sum(1 for r in results if r.status != "skipped_no_tests")
    killed = sum(1 for r in results if r.status == "killed")
    return killed / testable * 100 if testable else 0.0


def exit_code(results: list[MutantResult], fail_under: float | None = None) -> int:
    """Without a threshold any surviving mutant fails the run; with one, only a score below it."""
    if fail_under is not None:
        return 1 if mutation_score(results) < fail_under else 0
    survived = sum(1 for r in results if r.status == "survived")
    return 1 if survived > 0 else 0


def write_json_report(
    results: list[MutantResult], elapsed: float, root: Path, path: Path, phases: dict[str, float] | None = None
) -> None:
    counts = Counter(r.status for r in results)
    path.write_text(json.dumps({
        "score": round(mutation_score(results), 2),
        "total": len(results),
        "killed": counts.get("killed", 0),
        "survived": counts.get("survived", 0),
        "timeout": counts.get("timeout", 0),
        "error": counts.get("error", 0),
        "skipped_no_tests": counts.get("skipped_no_tests", 0),
        "seconds": round(elapsed, 1),
        "phases": phases or {},
        "mutants": [
            {
                "file": _short(r.mutant.file, root),
                "line": r.mutant.lineno,
                "op": r.mutant.op,
                "original": r.mutant.original,
                "replacement": r.mutant.replacement,
                "status": r.status,
                "seconds": r.duration,
            }
            for r in results if r.status != "killed"
        ],
    }, indent=1, ensure_ascii=False))
