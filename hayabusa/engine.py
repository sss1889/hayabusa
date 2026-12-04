"""Mutation engine. Runs inside the target project's interpreter.

Starting pytest once per mutant spends almost all of its time on interpreter
startup, imports and collection. The engine pays for those once and forks.

fast path   The tests are collected a single time. Each mutant then runs in a
            fork of that process: the mutated function's code object is swapped
            into the live function objects, and only the tests that executed the
            mutated line during the baseline are run.

slow path   A mutation outside a function body (or in a function that already ran
            at import time) only takes effect when the module is imported again,
            so it needs a pytest session of its own. Three modes, cheapest first;
            a mutant moves on to the next one when a mode cannot vouch for it:
              reimport   fork of a process with the whole project imported; only the
                         mutated module and the modules depending on it are dropped
                         and imported again
              preloaded  fork of a process with only third-party modules imported
              clean      fork of a process that has imported nothing but pytest
            Every mode first runs the tests unmutated and is skipped if they fail.

Nothing is written to the project's files.
"""

import ast
import gc
import importlib
import importlib.util
import json
import mmap
import os
import select
import shutil
import signal
import struct
import sys
import threading
import time
import traceback
import types
from collections import defaultdict, deque
from pathlib import Path

import pytest

from .mutate import apply_site, find_sites, import_time_functions

DEBUG = bool(os.environ.get("HAYABUSA_DEBUG"))

# Upper bound for one worker's share of the baseline run. Only there so that a
# deadlocked fork cannot hang the run forever.
BASELINE_TIMEOUT = 1800.0

SURVIVED, KILLED, HARNESS_ERROR, NEEDS_SLOW = 0, 1, 3, 4
_STATUS = {SURVIVED: "survived", KILLED: "killed", HARNESS_ERROR: "error"}


def main() -> None:
    job = json.loads(Path(sys.argv[1]).read_text())
    event_fd = int(sys.argv[2])
    Engine(job, event_fd).run()


class Engine:
    def __init__(self, job: dict, event_fd: int) -> None:
        self.job = job
        self.fan_seq = 0
        self.scratch = ""  # set in each job's fork
        self.t0 = time.monotonic()
        self.event_fd = event_fd
        self.tmp = Path(job["tmp"])
        self.root = os.path.realpath(job["root"])
        self.workers = job["workers"]
        self.factor = job["timeout_factor"]
        self.min_timeout = job["min_timeout"]
        self.by_coverage = job["test_selection"] == "coverage"
        self.reimport = job["reimport"]
        self.test_files: list[str] = job["test_files"]
        self.targets = [Target(t["file"], t["tests"], t["imported_by"]) for t in job["targets"]]
        self.pytest_args = ["-q", "--tb=no", "--no-header", "-s", "-p", "no:cacheprovider", *job["pytest_args"]]
        if importlib.util.find_spec("pytest_cov"):
            self.pytest_args.append("--no-cov")
        if importlib.util.find_spec("xdist"):
            self.pytest_args += ["-n", "0"]

    def mark(self, label: str) -> None:
        if DEBUG:
            self.emit(ev="log", msg=f"{time.monotonic() - self.t0:7.3f}s  {label}")

    def emit(self, **event) -> None:
        os.write(self.event_fd, (json.dumps(event) + "\n").encode())

    def result(self, index: int, status: str, duration: float = 0.0) -> None:
        self.emit(ev="r", i=index, s=status, d=round(duration, 4))

    def run(self) -> None:
        self.mark("engine started")
        handoff = self.tmp / "handoff.json"
        code = self._fork_phase(lambda: FastPhase(self).run(handoff))
        if not handoff.exists():
            self.emit(
                ev="fatal",
                msg=f"pytest could not collect the tests (exit {code}). "
                    "Re-run with HAYABUSA_DEBUG=1 to see its output.",
            )
            return
        plan = json.loads(handoff.read_text())
        self.groups = plan["groups"]
        left = [tuple(job) for job in plan["slow"]]
        self.mark(f"fast path done, {len(left)} mutants left for the slow path")

        slow_started = time.monotonic()
        if left:
            left = self._phase_with_leftovers("warm", left, lambda out: self._slow_warm(plan, left, out))
        if left:
            _quiet()
            run_clean(self, left)
        if plan["slow"]:
            self.emit(ev="phase", name="mutants needing a re-import", seconds=round(time.monotonic() - slow_started, 1))
        self.mark("done")
        self.emit(ev="done")

    def _phase_with_leftovers(self, name: str, jobs: list, fn) -> list:
        """Run fn in a fork. It reports the jobs it could not settle; if it dies, that is all of them."""
        out = self.tmp / f"left-{name}.json"
        self._fork_phase(lambda: fn(out))
        left = [tuple(job) for job in json.loads(out.read_text())] if out.exists() else jobs
        self.mark(f"slow path ({name}) done, {len(left)} mutants left")
        return left

    def _fork_phase(self, fn) -> int:
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                fn()
                code = 0
            except BaseException:
                traceback.print_exc()
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status)

    def _slow_warm(self, plan: dict, jobs: list, out: Path) -> None:
        _quiet()
        _import_all(plan["preload"])
        self.mark("  third-party modules preloaded")
        # If a third-party module dragged project code in, mutated source would be ignored.
        if any(_is_project_module(m, self.root) for m in list(sys.modules.values())):
            return
        _silence_rewrite_warning()
        jobs = self._phase_with_leftovers("reimport", jobs, lambda o: self._slow_reimport(plan, jobs, o))
        if jobs:
            jobs = self._phase_with_leftovers("preloaded", jobs, lambda o: SlowSession(self, jobs, o).run())
        out.write_text(json.dumps(jobs))

    def _slow_reimport(self, plan: dict, jobs: list, out: Path) -> None:
        _import_all(plan["project"])
        SlowSession(self, jobs, out, _Dependents(self.root)).run()


class Target:
    def __init__(self, file: str, test_set: str, imported_by: list[int]) -> None:
        self.file = file
        self.test_set = test_set  # key into job["test_sets"]: the tests its mutants may run
        self.imported_by = set(imported_by)  # numbers of the test files that import it
        self._sites = None
        self.tree = None

    @property
    def sites(self):
        if self._sites is None:
            source = Path(self.file).read_text()
            self.tree = ast.parse(source, filename=self.file)
            self._sites = find_sites(self.tree, source)
        return self._sites


# --------------------------------------------------------------------------
# Running jobs in forks
# --------------------------------------------------------------------------

def fork_jobs(engine: Engine, timeouts: list, report=None):
    """fork() for a batch of jobs, `workers` at a time.

    Returns the job number in each job's own process, which must end in os._exit():
    0 survived, 1 killed, anything else is reported as it is. In the calling process
    it returns, once all jobs are over, a (code, seconds, timed_out) per job.

    `report`, if given, is called with (job, code, seconds, timed_out) as each job
    ends. It runs in a dispatcher process: it can emit events, not change state here.

    fork() of a large process is slow and would cap throughput if one parent issued
    all of them, so `workers` dispatchers (forks of this process) each fork their own
    children, pulling job numbers from a shared pipe.
    """
    # Take everything allocated so far out of the collector's reach: a collection in a
    # fork would otherwise walk (and so copy) the whole inherited heap, and pytest
    # runs several full collections at the end of every session.
    gc.freeze()
    engine.fan_seq += 1
    out_dir = engine.tmp / f"fan-{os.getpid()}-{engine.fan_seq}"
    out_dir.mkdir()
    read_fd, write_fd = os.pipe()
    pids = []
    for d in range(min(engine.workers, len(timeouts))):
        pid = os.fork()
        if pid == 0:
            try:
                os.close(write_fd)
                job = _dispatch(engine, timeouts, read_fd, out_dir / str(d), report)
            except BaseException:
                traceback.print_exc()
                os._exit(1)
            if job is None:
                os._exit(0)
            return job
        pids.append(pid)
    os.close(read_fd)
    try:
        for i in range(len(timeouts)):
            os.write(write_fd, struct.pack("<I", i))
    except BrokenPipeError:
        pass
    os.close(write_fd)
    for pid in pids:
        os.waitpid(pid, 0)

    results = [(HARNESS_ERROR, 0.0, False)] * len(timeouts)
    for path in out_dir.iterdir():
        for line in path.read_text().splitlines():
            i, code, seconds, timed_out = line.split()
            results[int(i)] = (int(code), float(seconds), timed_out == "1")
    return results


def fan_out(engine: Engine, jobs: list, report=None) -> list[tuple[int, float, bool]]:
    """fork_jobs() for jobs given as (fn, timeout): fn(scratch_dir) returns the exit code."""
    job = fork_jobs(engine, [timeout for _, timeout in jobs], report)
    if isinstance(job, int):
        code = HARNESS_ERROR
        try:
            code = jobs[job][0](engine.scratch)
        except BaseException:
            if DEBUG:
                traceback.print_exc()
        finally:
            os._exit(code)
    return job


def _dispatch(engine: Engine, timeouts: list, read_fd: int, out_path: Path, report):
    """Fork one child per job number read from the pipe. Returns the job number in
    the child, None in the dispatcher when the pipe is exhausted."""
    wake_r, wake_w = os.pipe()
    os.set_blocking(wake_r, False)
    os.set_blocking(wake_w, False)
    # SIGCHLD wakes the select() below, so a finished child is noticed at once.
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(wake_w, warn_on_full_buffer=False)
    seq = 0

    with open(out_path, "w") as out:
        while True:
            record = os.read(read_fd, 4)
            if len(record) < 4:
                return None
            (i,) = struct.unpack("<I", record)
            timeout = timeouts[i]
            seq += 1
            scratch = str(engine.tmp / f"t{os.getpid()}-{seq}")
            start = time.monotonic()
            pid = os.fork()
            if pid == 0:
                signal.set_wakeup_fd(-1)
                signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                for fd in (wake_r, wake_w, read_fd, engine.event_fd):
                    os.close(fd)
                os.setpgid(0, 0)
                engine.scratch = scratch
                return i

            deadline = start + timeout if timeout else None
            timed_out = False
            while True:
                wait = None if deadline is None or timed_out else max(0.0, deadline - time.monotonic())
                if select.select([wake_r], [], [], wait)[0]:
                    try:
                        os.read(wake_r, 4096)
                    except BlockingIOError:
                        pass
                done, status = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
                if not timed_out and deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    _kill(pid)
            seconds = time.monotonic() - start
            if timed_out:
                _kill(pid)  # anything the tests left behind in the process group
            if os.path.lexists(scratch):
                shutil.rmtree(scratch, ignore_errors=True)

            code = os.waitstatus_to_exitcode(status)
            out.write(f"{i} {code} {seconds:.4f} {int(timed_out)}\n")
            out.flush()
            if report is not None:
                report(i, code, seconds, timed_out)


def _kill(pid: int) -> None:
    for kill in (os.killpg, os.kill):
        try:
            kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _quiet() -> None:
    if not DEBUG:
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)


# --------------------------------------------------------------------------
# Fast path
# --------------------------------------------------------------------------

class Tracer:
    """Records what executes.

    While the project is being imported it notes every code object that starts
    running. For the baseline it watches the mutable functions only, down to the
    line. Each location is reported once and then switched off until take() is
    called, so the cost is one callback per function and line per test.

    Without sys.monitoring (Python 3.11) it only knows which functions ran.
    """

    def __init__(self) -> None:
        self.started: dict[int, types.CodeType] = {}
        self.lines: set[tuple[int, int]] = set()
        self.resumed: set[int] = set()
        self.tool = None
        self.mon = getattr(sys, "monitoring", None)

    @property
    def sees_lines(self) -> bool:
        return self.tool is not None

    def start(self) -> None:
        if self.mon is not None:
            for tool in (4, 3, 2):
                try:
                    self.mon.use_tool_id(tool, "hayabusa")
                except ValueError:
                    continue
                self.tool = tool
                break
        if self.tool is not None:
            events = self.mon.events
            self.mon.register_callback(self.tool, events.PY_START, self._on_start)
            self.mon.register_callback(self.tool, events.PY_RESUME, self._on_resume)
            self.mon.register_callback(self.tool, events.LINE, self._on_line)
            self.mon.set_events(self.tool, events.PY_START)
        else:
            sys.setprofile(self._profile)
            threading.setprofile(self._profile)

    def pause(self) -> None:
        if self.tool is not None:
            self.mon.set_events(self.tool, 0)
        else:
            sys.setprofile(None)
            threading.setprofile(None)

    def resume(self) -> None:
        if self.tool is not None:
            self.mon.set_events(self.tool, self.mon.events.PY_START)
        else:
            sys.setprofile(self._profile)
            threading.setprofile(self._profile)

    def watch(self, codes, everything: bool = False) -> None:
        """Watch `codes` line by line; with `everything`, also note every other code object that starts."""
        if self.tool is not None:
            events = self.mon.events
            wanted = events.PY_START | events.PY_RESUME | events.LINE
            for code in codes:
                self.mon.set_local_events(self.tool, code, wanted)
            if everything:
                self.mon.set_events(self.tool, events.PY_START)
        else:
            sys.setprofile(self._profile)
            threading.setprofile(self._profile)
        self.take()

    def take(self):
        """(code objects started, (code id, line) pairs run, ids of code resumed) since the last call."""
        taken = self.started, self.lines, self.resumed
        self.started, self.lines, self.resumed = {}, set(), set()
        if self.tool is not None:
            self.mon.restart_events()
        return taken

    def _on_start(self, code, offset):
        self.started[id(code)] = code
        return self.mon.DISABLE

    def _on_resume(self, code, offset):
        self.resumed.add(id(code))
        return self.mon.DISABLE

    def _on_line(self, code, line):
        self.lines.add((id(code), line))
        return self.mon.DISABLE

    def _profile(self, frame, event, arg):
        if event == "call":
            code = frame.f_code
            self.started[id(code)] = code


class OuterFn:
    """A function created at import time (module or class level)."""

    def __init__(self, node: ast.AST, file: str) -> None:
        self.gid: int | None = None  # assigned once a mutant needs the function
        self.node = node
        self.file = file
        self.path: tuple[int, ...] | None = None
        self.orig: types.CodeType | None = None
        self.live: list[types.FunctionType] = []
        self.ran_at_import = False
        self.lines: set[int] = set()  # lines that have bytecode
        self.late = False  # its module was first imported by a test, so only function-level coverage is known


class FastPhase:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.tracer = Tracer()
        self.failed = False

    def run(self, handoff: Path) -> None:
        self.handoff = handoff
        self.started = time.monotonic()
        _quiet()
        self.tracer.start()
        code = pytest.main([*self.engine.pytest_args, *self.engine.test_files], plugins=[self])
        os._exit(int(code) or 1)  # only reached if pytest stopped before running tests

    # pytest hooks -----------------------------------------------------------

    def pytest_runtest_logreport(self, report) -> None:
        if report.failed:
            self.failed = True

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session):
        self.serve(session)
        os._exit(0)

    # ------------------------------------------------------------------------

    def run_items(self, items, each=None) -> bool:
        """Run items in order; stops at the first failure unless `each` is given."""
        self.failed_at = -1
        for n, item in enumerate(items):
            self.failed = False
            start = time.perf_counter()
            nextitem = items[n + 1] if n + 1 < len(items) else None
            item.config.hook.pytest_runtest_protocol(item=item, nextitem=nextitem)
            if each is not None:
                each(n, not self.failed, time.perf_counter() - start)
            elif self.failed:
                self.failed_at = n
                return True
        return False

    def serve(self, session) -> None:
        engine = self.engine
        self.session = session
        self.items = session.items
        import_hits = self.tracer.take()[0]
        self.tracer.pause()
        startup = time.monotonic() - self.started
        engine.mark(f"collected {len(self.items)} tests")

        number_of = {os.path.realpath(f): n for n, f in enumerate(engine.test_files)}
        item_file: list[int] = []  # item -> number of its test file (-1: not one of ours)
        by_file: dict[int, list[int]] = defaultdict(list)
        for i, item in enumerate(self.items):
            n = number_of.get(os.path.realpath(str(getattr(item, "path", None) or item.fspath)), -1)
            item_file.append(n)
            by_file[n].append(i)
        by_file.pop(-1, None)

        self.fns: list[OuterFn] = []
        self.code_owner: dict[int, int] = {}
        self.codes: list[types.CodeType] = []
        self.imported_files: set[str] = set()  # target files some module has been loaded from
        site_fns = [self._site_functions(t) for t in engine.targets]
        self._find_live_functions()
        for code_id in import_hits:
            gid = self.code_owner.get(code_id)
            if gid is not None:
                self.fns[gid].ran_at_import = True

        gc.collect()
        engine.mark("indexed functions")
        ok, duration, covering, line_covering = self._baseline(by_file)
        engine.mark("baseline done")

        n_failed = len(self.items) - sum(ok)
        engine.emit(ev="baseline", passed=sum(ok), failed=n_failed)
        engine.emit(ev="phase", name="collect", seconds=round(startup, 1))
        engine.emit(ev="phase", name="baseline", seconds=round(time.monotonic() - self.started - startup, 1))
        fast_started = time.monotonic()
        # A file's slowest test stands in for what its fixtures cost to set up: in the
        # baseline that cost landed on whichever test came first.
        file_slowest: dict[int, float] = defaultdict(float)
        for i, seconds in enumerate(duration):
            file_slowest[item_file[i]] = max(file_slowest[item_file[i]], seconds)

        slow: list[tuple[int, int, int, str]] = []
        jobs: list[tuple] = []
        job_mutant: list[tuple[int, int, int]] = []
        uncovered = 0

        per_target: dict[int, list[tuple[int, int]]] = defaultdict(list)
        for index, (target_idx, site_idx) in enumerate(engine.job["mutants"]):
            per_target[target_idx].append((index, site_idx))

        allowed_of: dict[str, set[int]] = {}
        for target_idx, mutants in per_target.items():
            target = engine.targets[target_idx]
            allowed = allowed_of.get(target.test_set)
            if allowed is None:
                allowed = allowed_of[target.test_set] = {
                    i for n in engine.job["test_sets"][target.test_set] for i in by_file.get(n, ()) if ok[i]
                }
            if not allowed:
                for index, _ in mutants:
                    engine.result(index, "skipped_no_tests")
                continue
            fn_of_site = site_fns[target_idx]
            selected: dict[tuple, tuple[list[int], float]] = {}
            for index, site_idx in mutants:
                fn = fn_of_site.get(site_idx)
                if fn is None or not fn.live:
                    if os.path.realpath(target.file) not in self.imported_files:
                        engine.result(index, "skipped_no_tests")  # no test ever imports this file
                    elif engine.reimport:
                        slow.append((index, target_idx, site_idx, f"t{target_idx}"))
                    else:
                        engine.result(index, "error")  # cannot be patched in place, and may not be re-imported
                    continue
                node = target.sites[site_idx].node
                span = (fn.gid, node.lineno, getattr(node, "end_lineno", None) or node.lineno)
                tests, timeout = selected.get(span, (None, 0.0))
                if tests is None:
                    # Lines of the mutated node that have bytecode. If there are none (the
                    # compiler folded them away), fall back to whoever entered the function.
                    # (A function that ran at import time may matter through what it left
                    # behind, whichever of its lines a test reaches.)
                    lines = [line for line in range(span[1], span[2] + 1) if line in fn.lines]
                    if lines and self.tracer.sees_lines and not fn.ran_at_import and not fn.late:
                        reached = set().union(*(line_covering.get((fn.gid, line), ()) for line in lines))
                    else:
                        reached = covering.get(fn.gid, ())
                    # Fastest first: most mutants die on the first test that reaches them.
                    tests = sorted(allowed.intersection(reached), key=lambda i: (duration[i], i))
                    budget = sum(duration[i] for i in tests)
                    setup = max((file_slowest[n] for n in {item_file[i] for i in tests}), default=0.0)
                    timeout = max(engine.min_timeout, engine.factor * (budget + setup))
                    selected[span] = (tests, timeout)
                if not tests:
                    if fn.ran_at_import and engine.reimport and not engine.by_coverage:
                        slow.append((index, target_idx, site_idx, f"t{target_idx}"))
                    else:
                        uncovered += 1
                        engine.result(index, "survived")
                    continue
                jobs.append((self._mutant_job(target, site_idx, fn, tests), timeout))
                job_mutant.append((index, target_idx, site_idx, fn))

        engine.mark(f"{len(jobs)} mutants to run in place, {uncovered} not covered by any test")

        # Shared with every fork: which test last killed a mutant of each function, and
        # how many mutants each test has killed. Forks consult it to run the likeliest
        # killer first. Unsynchronised on purpose: a lost update only costs a little speed.
        self._history = mmap.mmap(-1, 4 * (len(self.fns) + len(self.items) + 1))
        self.last_killer = memoryview(self._history).cast("i")[: len(self.fns)]
        self.kills = memoryview(self._history).cast("i")[len(self.fns):]
        for gid in range(len(self.fns)):
            self.last_killer[gid] = -1

        # A function that already ran while the project was being imported may have left
        # its results behind (a table built at import, parametrize arguments). Swapping
        # its code still shows what its later calls do, so a kill stands. A survivor has
        # to be confirmed with the module imported again.
        def unsettled(j: int, code: int, timed_out: bool) -> bool:
            if timed_out or not engine.reimport:
                return False
            return code == NEEDS_SLOW or (code == SURVIVED and job_mutant[j][3].ran_at_import)

        def report(j: int, code: int, seconds: float, timed_out: bool) -> None:
            if timed_out:
                engine.result(job_mutant[j][0], "timeout", seconds)
            elif not unsettled(j, code, timed_out):
                status = "error" if code == NEEDS_SLOW else _STATUS.get(code, "killed")
                engine.result(job_mutant[j][0], status, seconds)

        fn_groups: dict[int, OuterFn] = {}
        for j, (code, _, timed_out) in enumerate(fan_out(engine, jobs, report)):
            if unsettled(j, code, timed_out):
                index, target_idx, site_idx, fn = job_mutant[j]
                if engine.by_coverage:
                    # Every test is a candidate: narrow it down to the ones that entered the function.
                    fn_groups[fn.gid] = fn
                    slow.append((index, target_idx, site_idx, f"f{fn.gid}"))
                else:
                    slow.append((index, target_idx, site_idx, f"t{target_idx}"))

        # Tests for the mutants that need a re-import.
        groups: dict[str, dict] = {}

        def test_arg(i: int) -> str:
            return engine.test_files[item_file[i]] + "::" + self.items[i].nodeid.split("::", 1)[1]

        # Inside a function: the tests that entered it.
        for gid, fn in fn_groups.items():
            target_idx = next(job[1] for job in slow if job[3] == f"f{gid}")
            allowed = allowed_of[engine.targets[target_idx].test_set]
            tests = sorted(allowed.intersection(covering.get(gid, ())), key=lambda i: (duration[i], i))
            groups[f"f{gid}"] = {
                "tests": [test_arg(i) for i in tests],
                "deselect": [],
                "seconds": startup + sum(duration[i] for i in tests),
            }

        # Outside any function, what the tests executed says nothing. Those run the test
        # files that import the mutated file, plus those with a test that ran any of its functions.
        slow_by_target: dict[int, list] = defaultdict(list)
        for job in slow:
            if job[3].startswith("t"):
                slow_by_target[job[1]].append(job)
        slow = [job for job in slow if job[3] in groups and groups[job[3]]["tests"]]
        for target_idx, target_jobs in slow_by_target.items():
            target = engine.targets[target_idx]
            allowed = allowed_of[target.test_set]
            files = set(target.imported_by)
            for fn in set(site_fns[target_idx].values()):
                files.update(item_file[i] for i in covering.get(fn.gid, ()))
            files = sorted(n for n in files if any(i in allowed for i in by_file.get(n, ())))
            if not files:
                for index, *_ in target_jobs:
                    engine.result(index, "skipped_no_tests")
                continue
            passing = [i for n in files for i in by_file[n] if i in allowed]
            groups[f"t{target_idx}"] = {
                "tests": [engine.test_files[n] for n in files],
                "deselect": [self.items[i].nodeid for n in files for i in by_file[n] if i not in allowed],
                "seconds": startup + sum(duration[i] for i in passing),
            }
            slow.extend(target_jobs)

        engine.emit(ev="phase", name="mutants run in place", seconds=round(time.monotonic() - fast_started, 1))
        third_party, project = self._loaded_modules()
        self.handoff.write_text(json.dumps({
            "slow": slow,
            "groups": groups,
            "preload": third_party,
            "project": project,
        }))

    def _site_functions(self, target: Target) -> dict[int, OuterFn]:
        """Map each mutation site to the import-time function whose body contains it."""
        try:
            sites = target.sites
            module_code = compile(target.tree, target.file, "exec", dont_inherit=True)
        except (OSError, SyntaxError, ValueError):
            return {}

        fn_of_site: dict[int, OuterFn] = {}
        for node in import_time_functions(target.tree.body):
            fn = OuterFn(node, os.path.realpath(target.file))
            for stmt in node.body:
                for child in ast.walk(stmt):
                    child._hb_fn = fn
        for i, site in enumerate(sites):
            fn = getattr(site.node, "_hb_fn", None)
            if fn is None:
                continue
            if fn.gid is None:
                fn.gid = len(self.fns)
                self.fns.append(fn)
                lines = {fn.node.lineno, *(d.lineno for d in fn.node.decorator_list)}
                fn.path = _find_code(module_code, fn.node.name, lines)
                if fn.path is not None:
                    fn.orig = _follow(module_code, fn.path)
                    fn.lines = {line for code in _walk_code(fn.orig) for _, _, line in code.co_lines() if line}
            fn_of_site[i] = fn
        return fn_of_site

    def _find_live_functions(self) -> None:
        """Find the function objects whose code a mutant would have to replace."""
        wanted = {fn.file for fn in self.fns}
        real_of = {}
        for module in list(sys.modules.values()):
            name = getattr(module, "__file__", None)
            if isinstance(name, str) and name not in real_of:
                real = os.path.realpath(name)
                if real in wanted:
                    real_of[name] = real

        self.imported_files.update(real_of.values())
        live: dict[tuple, list] = defaultdict(list)
        if real_of:
            for obj in gc.get_objects():
                if type(obj) is types.FunctionType:
                    code = obj.__code__
                    real = real_of.get(code.co_filename)
                    if real is not None:
                        live[(real, code.co_name, code.co_firstlineno)].append(obj)

        for fn in self.fns:
            if fn.orig is None or fn.live:
                continue
            found = live.get((fn.file, fn.orig.co_name, fn.orig.co_firstlineno), [])
            # Anything that does not run exactly what the source says (instrumented,
            # stale, redefined) cannot be patched in place: leave it to the slow path.
            if found and all(f.__code__ == fn.orig for f in found):
                fn.live = found
                for f in found:
                    for code in _walk_code(f.__code__):
                        self.code_owner[id(code)] = fn.gid
                        self.codes.append(code)

    def _baseline(self, by_file: dict[str, list[int]]):
        """Run every test once, in parallel forks, recording pass/fail, duration
        and which import-time functions it executed."""
        n = len(self.items)
        ok = [False] * n
        duration = [0.0] * n
        covering: dict[int, set[int]] = defaultdict(set)  # function -> tests that entered it
        line_covering: dict[tuple[int, int], set[int]] = defaultdict(set)  # (function, line) -> tests

        buckets: list[list[int]] = [[] for _ in range(max(1, min(self.engine.workers, len(by_file))))]
        for indexes in sorted(by_file.values(), key=len, reverse=True):
            min(buckets, key=len).extend(indexes)
        buckets = [b for b in buckets if b]

        lazy_imports: dict[str, None] = {}  # insertion-ordered set
        lazy_project: dict[str, None] = {}
        # Functions of modules that nothing has imported yet. If a test imports one, its
        # code objects are unknown here, so the test reports them by file, name and line.
        late_fn: dict[tuple, OuterFn] = {}
        for fn in self.fns:
            if fn.orig is not None and not fn.live:
                for code in _walk_code(fn.orig):
                    late_fn[(fn.file, code.co_name, code.co_firstlineno)] = fn
        self.late_files = {key[0] for key in late_fn}
        late_cov: dict[OuterFn, set[int]] = {}
        attempt = 0
        while buckets:
            attempt += 1
            outs = [self.engine.tmp / f"baseline-{attempt}-{b}.jsonl" for b in range(len(buckets))]
            fan_out(
                self.engine,
                [(self._baseline_job(indexes, out), BASELINE_TIMEOUT) for indexes, out in zip(buckets, outs)],
            )
            retry = []
            for indexes, out in zip(buckets, outs):
                seen = 0
                if out.exists():
                    for line in out.read_text().splitlines():
                        try:
                            record = json.loads(line)
                        except ValueError:
                            break
                        if isinstance(record, dict):
                            for name in record["imported"]:
                                lazy_imports.setdefault(name)
                            for name in record["imported_project"]:
                                lazy_project.setdefault(name)
                            self.imported_files.update(record["files"])
                            continue
                        i, passed, seconds, cov, late = record
                        for key in late:
                            fn = late_fn.get(tuple(key))
                            if fn is not None:
                                late_cov.setdefault(fn, set()).add(i)
                        ok[i], duration[i] = passed, seconds
                        for gid, lines in cov:
                            covering[gid].add(i)
                            # None: resumed mid-line (generator, coroutine), so any line may have run
                            for line in self.fns[gid].lines if lines is None else lines:
                                line_covering[(gid, line)].add(i)
                        seen += 1
                # If the fork died, it died on indexes[seen]: carry on with the tests after it.
                # (Unless it got nowhere at all: then forking does not work for these tests.)
                if seen and indexes[seen + 1:]:
                    retry.append(indexes[seen + 1:])
            buckets = retry

        # Whatever the tests imported on first use (plugins and libraries that load
        # lazily) would be imported again in every mutant's fork. Load it here, once.
        _import_all(list(lazy_imports))

        # Same for the project's own modules that only tests import, but watched: their
        # functions can be patched in place from now on, unless importing already ran them.
        if late_cov:
            self.tracer.resume()
            _import_all(list(lazy_project))
            ran = self.tracer.take()[0]
            self.tracer.pause()
            self._find_live_functions()
            for code_id in ran:
                gid = self.code_owner.get(code_id)
                if gid is not None:
                    self.fns[gid].ran_at_import = True
            for fn, tests in late_cov.items():
                if fn.live:
                    fn.late = True
                    covering[fn.gid].update(tests)
        return ok, duration, covering, line_covering

    def _baseline_job(self, indexes: list[int], out: Path):
        def job(scratch: str) -> int:
            self._private_tmp(scratch)
            self.tracer.watch(self.codes, everything=bool(self.late_files))
            owner = self.code_owner
            loaded = set(sys.modules)
            root = self.engine.root
            late_files = self.late_files
            real_of: dict[str, str | None] = {}

            def late_key(code):
                name = code.co_filename
                real = real_of.get(name, "")
                if real == "":
                    real = os.path.realpath(name)
                    real = real_of[name] = real if real in late_files else None
                return [real, code.co_name, code.co_firstlineno] if real else None
            with open(out, "w") as f:
                def each(k: int, passed: bool, seconds: float) -> None:
                    started, lines, resumed = self.tracer.take()
                    cov: dict[int, set | None] = {owner[c]: set() for c in started if c in owner}
                    for c in resumed:
                        if c in owner:
                            cov[owner[c]] = None
                    for c, line in lines:
                        hit = cov.setdefault(owner[c], set()) if c in owner else None
                        if hit is not None:
                            hit.add(line)
                    record = [[gid, None if hit is None else sorted(hit)] for gid, hit in cov.items()]
                    late = []
                    if late_files:
                        late = [key for key in (late_key(code) for c, code in started.items() if c not in owner) if key]
                    f.write(json.dumps([indexes[k], passed, seconds, record, late]) + "\n")
                    f.flush()
                self.run_items([self.items[i] for i in indexes], each)
                imported, imported_project, files = [], [], []
                for name, module in list(sys.modules.items()):
                    if name not in loaded and module is not None:
                        if _is_project_module(module, root):
                            imported_project.append(name)
                            if isinstance(getattr(module, "__file__", None), str):
                                files.append(os.path.realpath(module.__file__))
                        else:
                            imported.append(name)
                f.write(json.dumps({"imported": imported, "imported_project": imported_project, "files": files}) + "\n")
            return 0

        return job

    def _mutant_job(self, target: Target, site_idx: int, fn: OuterFn, tests: list[int]):
        def job(scratch: str) -> int:
            self._private_tmp(scratch)
            apply_site(target.sites[site_idx])
            try:
                code = _follow(compile(target.tree, target.file, "exec", dont_inherit=True), fn.path)
            except SyntaxError:
                return KILLED
            if code.co_name != fn.orig.co_name or code.co_freevars != fn.orig.co_freevars:
                return NEEDS_SLOW
            try:
                for f in fn.live:
                    f.__code__ = code
            except ValueError:
                return NEEDS_SLOW
            # Tests arrive fastest first. Move up the one that last killed a mutant of
            # this function, then the ones that have killed the most mutants anywhere.
            last, kills = self.last_killer[fn.gid], self.kills
            order = sorted(range(len(tests)), key=lambda n: (tests[n] != last, -kills[tests[n]], n))
            try:
                if not self.run_items([self.items[tests[n]] for n in order]):
                    return SURVIVED
                killer = tests[order[self.failed_at]]
                self.last_killer[fn.gid] = killer
                kills[killer] += 1
                return KILLED
            except BaseException:
                return KILLED  # pytest.exit(), KeyboardInterrupt: the session would have failed

        return job

    def _private_tmp(self, scratch: str) -> None:
        # Forks never run pytest's cleanup, so give tmp_path a directory we remove ourselves.
        factory = getattr(self.session.config, "_tmp_path_factory", None)
        if factory is not None and getattr(factory, "_basetemp", 0) is None and hasattr(factory, "_given_basetemp"):
            factory._given_basetemp = Path(scratch)

    def _loaded_modules(self) -> tuple[list[str], list[str]]:
        """What the test session imported, in import order: third-party modules, and
        the project's own modules (without tests and conftests, which pytest imports itself)."""
        root = self.engine.root
        plugins = [
            p for p in self.session.config.pluginmanager.get_plugins() if isinstance(p, types.ModuleType)
        ]
        plugin_tops = {p.__name__.partition(".")[0] for p in plugins} - {"pytest", "_pytest"}
        test_modules = {p.__name__ for p in plugins}
        test_modules.update(getattr(item, "module", None).__name__ for item in self.items if getattr(item, "module", None))
        third_party, project = [], []
        for name, module in list(sys.modules.items()):
            if name == "__main__" or name.partition(".")[0] in plugin_tops:
                continue
            if not _is_project_module(module, root):
                third_party.append(name)
            elif name not in test_modules and not name.rpartition(".")[2].startswith(("test_", "conftest")):
                project.append(name)
        return third_party, project


def _find_code(code: types.CodeType, name: str, lines: set[int], path: tuple = ()):
    for i, const in enumerate(code.co_consts):
        if isinstance(const, types.CodeType):
            if const.co_name == name and const.co_firstlineno in lines:
                return (*path, i)
            found = _find_code(const, name, lines, (*path, i))
            if found is not None:
                return found
    return None


def _follow(code: types.CodeType, path: tuple[int, ...]) -> types.CodeType:
    for i in path:
        code = code.co_consts[i]
    return code


def _walk_code(code: types.CodeType):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _walk_code(const)


def _is_project_module(module, root: str) -> bool:
    paths = [getattr(module, "__file__", None)]
    try:
        paths.extend(getattr(module, "__path__", None) or ())
    except Exception:
        pass  # e.g. a namespace package whose parent is no longer in sys.modules
    for path in paths:
        if not isinstance(path, str):
            continue
        path = os.path.realpath(path)
        if path.startswith(root + os.sep) and "site-packages" not in path and f"{os.sep}lib{os.sep}python" not in path:
            return True
    return False


# --------------------------------------------------------------------------
# Slow path
# --------------------------------------------------------------------------

def _slow_groups(engine: Engine, jobs: list, per_file: bool) -> list[list]:
    """Jobs (mutant, target file, site, test group) that can share one unmutated check."""
    groups: dict[object, list] = defaultdict(list)
    for job in jobs:
        _, target_idx, _, key = job
        groups[(target_idx, key) if per_file else tuple(engine.groups[key]["tests"])].append(job)
    return list(groups.values())


def _check_timeout(engine: Engine, group: list) -> float:
    return max(60.0, 10 * engine.groups[group[0][3]]["seconds"])


def _mutant_timeout(engine: Engine, check_seconds: float) -> float:
    return max(2 * engine.min_timeout, engine.factor * check_seconds)


class SlowSession:
    """Runs slow-path mutants as forks of one pytest session.

    pytest starts up once. Right before it would import the first conftest (the
    first project code), the session forks once per mutant; each fork arranges for
    the mutated source to be imported, narrows the arguments down to its own tests
    and lets pytest carry on from there.

    With `dependents` the process has the whole project imported and each fork drops
    the modules that depend on the mutated file ("reimport"). A mutant surviving
    that may only have survived because something held on to the old module, so
    only kills are final there. Without it, no project code may be loaded
    ("preloaded") and every verdict is final.

    Mutants this cannot vouch for are written to `out`.
    """

    def __init__(self, engine: Engine, jobs: list, out: Path, dependents: "_Dependents | None" = None) -> None:
        self.engine = engine
        self.jobs = jobs
        self.out = out
        self.dependents = dependents
        # Started on every test file involved; each fork narrows that down to its own tests.
        self.all_tests = sorted({t.split("::")[0] for job in jobs for t in engine.groups[job[3]]["tests"]})
        self.expected: set[str] | None = None

    def run(self) -> None:
        try:
            code = pytest.main([*self.engine.pytest_args, "-x", *self.all_tests], plugins=[self])
        except BaseException:
            code = 1
        if self.expected is None:
            os._exit(1)  # pytest gave up before the fork point: everything is left over
        os._exit(SURVIVED if code == 0 else KILLED)

    @pytest.hookimpl(tryfirst=True)
    def pytest_load_initial_conftests(self, early_config, parser, args) -> None:
        engine = self.engine
        reimport = self.dependents is not None
        if not reimport and any(_is_project_module(m, engine.root) for m in list(sys.modules.values())):
            os._exit(1)

        groups = _slow_groups(engine, self.jobs, per_file=reimport)
        engine.mark(f"  session ready, {len(groups)} unmutated checks")
        checks = self._fork(
            early_config, args, [(g[0][1], None, g[0][3]) for g in groups], [_check_timeout(engine, g) for g in groups]
        )
        if checks is None:
            return

        left, todo, timeouts = [], [], []
        for group, (code, seconds, timed_out) in zip(groups, checks):
            if code != SURVIVED or timed_out:
                left.extend(group)
                continue
            for job in group:
                engine.targets[job[1]].sites  # parse here, once, rather than in every fork
                todo.append(job)
                timeouts.append(_mutant_timeout(engine, seconds))

        def report(j: int, code: int, seconds: float, timed_out: bool) -> None:
            if timed_out:
                engine.result(todo[j][0], "timeout", seconds)
            elif code == KILLED or (code == SURVIVED and not reimport):
                engine.result(todo[j][0], _STATUS[code], seconds)

        engine.mark(f"  checks done, {len(todo)} mutants")
        outcomes = self._fork(early_config, args, [job[1:] for job in todo], timeouts, report)
        if outcomes is None:
            return
        for job, (code, _, timed_out) in zip(todo, outcomes):
            if not timed_out and code != KILLED and (reimport or code != SURVIVED):
                left.append(job)
        self.out.write_text(json.dumps(left))
        os._exit(0)

    def _fork(self, early_config, args: list[str], work: list, timeouts: list, report=None):
        """Returns the results in the session process, None in a fork that is ready to run."""
        job = fork_jobs(self.engine, timeouts, report)
        if not isinstance(job, int):
            return job
        try:
            target_idx, site_idx, key = work[job]
            target = self.engine.targets[target_idx]
            group = self.engine.groups[key]
            if self.dependents is not None:
                self.dependents.drop(target.file)
            if site_idx is not None:
                apply_site(target.sites[site_idx])
                _serve_source(target.file, ast.unparse(target.tree).encode())
            everyones = set(self.all_tests)
            args[:] = [a for a in args if a not in everyones]
            args.append(f"--basetemp={self.engine.scratch}")
            for nodeid in group["deselect"]:
                args += ["--deselect", nodeid]
            args += group["tests"]
            early_config.known_args_namespace.file_or_dir = list(group["tests"])
            self.expected = set(group["tests"])
        except BaseException:
            if DEBUG:
                traceback.print_exc()
            os._exit(HARNESS_ERROR)
        return None

    def pytest_sessionstart(self, session) -> None:
        # Make sure pytest really took the narrowed-down arguments.
        args = {str(a) for a in session.config.args}
        if not self.expected <= args or (set(self.all_tests) - self.expected) & args:
            os._exit(NEEDS_SLOW)


def run_clean(engine: Engine, jobs: list) -> None:
    """Last resort: one complete pytest run per mutant, in a fork of a process that
    has imported nothing but pytest. Slowest, and as close to a fresh interpreter
    as a fork gets."""

    def make(target_idx: int, site_idx: int | None, key: str):
        target = engine.targets[target_idx]
        group = engine.groups[key]

        def job(scratch: str) -> int:
            if site_idx is not None:
                apply_site(target.sites[site_idx])
                _serve_source(target.file, ast.unparse(target.tree).encode())
            args = [*engine.pytest_args, "-x", f"--basetemp={scratch}"]
            for nodeid in group["deselect"]:
                args += ["--deselect", nodeid]
            try:
                return SURVIVED if pytest.main(args + group["tests"]) == 0 else KILLED
            except BaseException:
                return KILLED

        return job

    groups = _slow_groups(engine, jobs, per_file=False)
    checks = fan_out(engine, [(make(g[0][1], None, g[0][3]), _check_timeout(engine, g)) for g in groups])

    todo, timeouts = [], []
    for group, (code, seconds, timed_out) in zip(groups, checks):
        for job in group:
            if code != SURVIVED or timed_out:
                # The tests do not even pass unmutated here, so a kill would mean nothing.
                engine.result(job[0], "error")
            else:
                engine.targets[job[1]].sites
                todo.append(job)
                timeouts.append(_mutant_timeout(engine, seconds))

    def report(j: int, code: int, seconds: float, timed_out: bool) -> None:
        engine.result(todo[j][0], "timeout" if timed_out else _STATUS.get(code, "killed"), seconds)

    fan_out(engine, [(make(*job[1:]), timeout) for job, timeout in zip(todo, timeouts)], report)


class _Dependents:
    """Which loaded project modules have to be imported again when one file changes."""

    def __init__(self, root: str) -> None:
        self.modules = {
            name: module for name, module in list(sys.modules.items()) if _is_project_module(module, root)
        }
        self.importers: dict[str, set[str]] = defaultdict(set)
        for name, module in self.modules.items():
            for dep in self._imports(name, module):
                if dep != name:
                    self.importers[dep].add(name)

    def _imports(self, name: str, module) -> set[str]:
        deps: set[str] = set()

        def add(dotted: str) -> None:
            parts = dotted.split(".")
            for n in range(1, len(parts) + 1):
                prefix = ".".join(parts[:n])
                if prefix in self.modules:
                    deps.add(prefix)

        add(name.rpartition(".")[0])  # importing a submodule imports its package
        package = name if hasattr(module, "__path__") else name.rpartition(".")[0]
        try:
            tree = ast.parse(Path(module.__file__).read_bytes())
        except (OSError, SyntaxError, ValueError, TypeError, AttributeError):
            tree = None
        for node in ast.walk(tree) if tree is not None else ():
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parent = package.split(".")[: len(package.split(".")) - node.level + 1]
                    base = ".".join([*parent, base] if base else parent)
                add(base)
                for alias in node.names:
                    add(f"{base}.{alias.name}")
        # Whatever the source does not show: names bound to project modules or their objects.
        for value in list(vars(module).values()):
            try:
                owner = value.__name__ if isinstance(value, types.ModuleType) else getattr(value, "__module__", None)
            except Exception:
                continue
            if isinstance(owner, str) and owner in self.modules:
                deps.add(owner)
        return deps

    def drop(self, file: str) -> None:
        real = os.path.realpath(file)
        stack = [
            name for name, module in self.modules.items()
            if isinstance(getattr(module, "__file__", None), str) and os.path.realpath(module.__file__) == real
        ]
        doomed = set(stack)
        while stack:
            for importer in self.importers.get(stack.pop(), ()):
                if importer not in doomed:
                    doomed.add(importer)
                    stack.append(importer)
        for name in doomed:
            module = sys.modules.pop(name, None)
            # `from package import name` would otherwise still find the old module.
            parent_name, _, child = name.rpartition(".")
            parent = sys.modules.get(parent_name)
            if parent is not None and getattr(parent, child, None) is module:
                try:
                    delattr(parent, child)
                except AttributeError:
                    pass


def _import_all(names: list[str]) -> None:
    for name in names:
        if name not in sys.modules:
            try:
                importlib.import_module(name)
            except BaseException:
                pass


def _serve_source(file: str, source: bytes) -> None:
    """Make the import system read `source` for `file` instead of the disk."""
    from importlib.machinery import SourceFileLoader

    real = os.path.realpath(file)
    base = os.path.basename(real)
    get_data, path_stats = SourceFileLoader.get_data, SourceFileLoader.path_stats

    def is_target(path) -> bool:
        return isinstance(path, str) and path.endswith(base) and os.path.realpath(path) == real

    def patched_get_data(self, path):
        return source if is_target(path) else get_data(self, path)

    def patched_path_stats(self, path):
        if is_target(path):
            raise OSError("mutated in memory")  # makes the loader skip the cached bytecode
        return path_stats(self, path)

    SourceFileLoader.get_data = patched_get_data
    SourceFileLoader.path_stats = patched_path_stats


def _silence_rewrite_warning() -> None:
    # Preloaded modules cannot be assertion-rewritten. pytest only warns about it,
    # but projects that turn warnings into errors would fail on that warning.
    try:
        from _pytest.assertion.rewrite import AssertionRewritingHook
    except ImportError:
        return
    if hasattr(AssertionRewritingHook, "_warn_already_imported"):
        AssertionRewritingHook._warn_already_imported = lambda self, name: None


if __name__ == "__main__":
    main()
