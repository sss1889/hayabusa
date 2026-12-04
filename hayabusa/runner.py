import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Config, resolve_workers
from .mutate import Mutant

# The engine has to run in a fresh interpreter started in the project root, the way
# `python -m pytest` would. Appending (not prepending) keeps the project's own
# packages ahead of anything that sits next to hayabusa.
_BOOT = (
    "import sys; sys.path.append({parent!r}); "
    "from hayabusa.engine import main; main()"
)


# Seconds per phase of the last run, in order. Filled in by run_all().
phases: dict[str, float] = {}


@dataclass
class MutantResult:
    mutant: Mutant
    status: str  # killed, survived, timeout, error, skipped_no_tests
    duration: float = 0.0


def run_all(
    mutants: list[Mutant],
    tests_by_file: dict[Path, list[Path]],
    imported_by: dict[Path, list[Path]],
    config: Config,
) -> list[MutantResult]:
    """tests_by_file: the tests a file's mutants may run. imported_by: the test files
    that import the file (used for mutants whose tests cannot be told from coverage)."""
    if not hasattr(os, "fork"):
        raise SystemExit("hayabusa needs os.fork(), which this platform does not have (use Linux, macOS or WSL).")

    phases.clear()
    results: dict[int, MutantResult] = {}
    targets: list[dict] = []
    target_index: dict[Path, int] = {}
    test_files: list[str] = []
    test_index: dict[Path, int] = {}
    shared: dict[int, list[int]] = {}  # the same list object is sent once, not per target

    def numbered(paths: list[Path]) -> list[int]:
        numbers = shared.get(id(paths))
        if numbers is None:
            numbers = shared[id(paths)] = []
            for path in paths:
                if path not in test_index:
                    test_index[path] = len(test_files)
                    test_files.append(str(path))
                numbers.append(test_index[path])
        return numbers
    job_mutants: list[tuple[int, int]] = []
    sent: list[int] = []

    for i, m in enumerate(mutants):
        tests = tests_by_file.get(m.file)
        if not tests:
            results[i] = MutantResult(m, "skipped_no_tests")
            continue
        t = target_index.get(m.file)
        if t is None:
            t = target_index[m.file] = len(targets)
            targets.append({
                "file": str(m.file),
                "tests": id(tests),
                "imported_by": numbered(imported_by.get(m.file) or []),
            })
            numbered(tests)
        job_mutants.append((t, m.index))
        sent.append(i)

    if sent:
        tmp = Path(tempfile.mkdtemp(prefix="hayabusa-"))
        try:
            test_sets = {str(key): numbers for key, numbers in shared.items()}
            for target in targets:
                target["tests"] = str(target["tests"])
            _run_engine(mutants, sent, results, targets, test_files, test_sets, job_mutants, config, tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    for i in sent:
        results.setdefault(i, MutantResult(mutants[i], "error"))
    return [results[i] for i in range(len(mutants))]


def _run_engine(mutants, sent, results, targets, test_files, test_sets, job_mutants, config: Config, tmp: Path) -> None:
    job_file = tmp / "job.json"
    job_file.write_text(json.dumps({
        "root": str(config.project_root),
        "tmp": str(tmp),
        "workers": resolve_workers(config.workers),
        "timeout_factor": config.timeout_factor,
        "min_timeout": config.min_timeout,
        "pytest_args": config.pytest_args,
        "test_selection": config.test_selection,
        "reimport": config.reimport,
        "test_files": test_files,
        "test_sets": test_sets,
        "targets": targets,
        "mutants": job_mutants,
    }))

    debug = bool(os.environ.get("HAYABUSA_DEBUG"))
    read_fd, write_fd = os.pipe()
    env = dict(os.environ)
    # macOS aborts forked children that touch Objective-C runtime state otherwise.
    env.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
    proc = subprocess.Popen(
        [
            sys.executable, "-c",
            _BOOT.format(parent=str(Path(__file__).resolve().parent.parent)),
            str(job_file), str(write_fd),
        ],
        cwd=config.project_root,
        env=env,
        pass_fds=(write_fd,),
        stdin=subprocess.DEVNULL,
        stdout=None if debug else subprocess.DEVNULL,
    )
    os.close(write_fd)

    total = len(sent)
    done: set[int] = set()
    last_print = 0.0
    live = sys.stderr.isatty()
    next_step = 10  # without a terminal (CI logs): one line per 10%
    finished = False
    with os.fdopen(read_fd) as events:
        for line in events:
            event = json.loads(line)
            kind = event["ev"]
            if kind == "r":
                i = sent[event["i"]]
                results[i] = MutantResult(mutants[i], event["s"], event["d"])
                done.add(i)
                now = time.monotonic()
                if live:
                    if now - last_print > 0.05 or len(done) == total:
                        last_print = now
                        print(f"\r  [{len(done)}/{total}] {len(done) * 100 // total}% ", end="", flush=True, file=sys.stderr)
                elif len(done) * 100 // total >= next_step:
                    pct = len(done) * 100 // total
                    next_step = pct - pct % 10 + 10
                    print(f"  [{len(done)}/{total}] {pct}%", flush=True, file=sys.stderr)
            elif kind == "baseline":
                suffix = f", {event['failed']} failed (excluded from run)" if event["failed"] else ""
                print(f"  Baseline: {event['passed']} tests passed{suffix}", file=sys.stderr)
            elif kind == "phase":
                phases[event["name"]] = event["seconds"]
            elif kind == "log":
                print(f"\n  {event['msg']}", file=sys.stderr)
            elif kind == "fatal":
                print(f"  error: {event['msg']}", file=sys.stderr)
            elif kind == "done":
                finished = True
                break

    code = proc.wait()
    if live:
        print(file=sys.stderr)
    if not finished and code != 0:
        print(f"  error: mutation engine exited with code {code}", file=sys.stderr)


