import os
from dataclasses import dataclass, field
from pathlib import Path
import tomllib


@dataclass
class Config:
    paths: list[str]
    tests: str
    package: str
    exclude: list[str] = field(default_factory=list)
    workers: int = 0
    timeout_factor: float = 3.0
    min_timeout: float = 5.0
    test_selection: str = "imports"  # "imports" or "coverage"
    module_level: bool = True  # also mutate code outside function bodies
    reimport: bool = True  # confirm mutants by importing the mutated module again where needed
    exclude_tests: list[str] = field(default_factory=list)
    pytest_args: list[str] = field(default_factory=list)
    project_root: Path = field(default_factory=Path.cwd)


def load_config(project_root: Path | None = None) -> Config:
    root = (project_root or Path.cwd()).resolve()
    pyproject = root / "pyproject.toml"
    if not pyproject.exists():
        raise FileNotFoundError(f"No pyproject.toml found at {pyproject}")

    with open(pyproject, "rb") as f:
        data = tomllib.load(f)

    section = data.get("tool", {}).get("hayabusa")
    if section is None:
        raise ValueError("No [tool.hayabusa] section in pyproject.toml")

    test_selection = section.get("test_selection", "imports")
    if test_selection not in ("imports", "coverage"):
        raise ValueError('[tool.hayabusa] test_selection must be "imports" or "coverage"')

    reimport = section.get("reimport", True)
    if not reimport and section.get("module_level", True):
        raise ValueError("[tool.hayabusa] reimport = false needs module_level = false")

    return Config(
        paths=section["paths"],
        tests=section["tests"],
        package=section["package"],
        exclude=section.get("exclude", []),
        workers=section.get("workers", 0),
        timeout_factor=section.get("timeout_factor", 3.0),
        min_timeout=section.get("min_timeout", 5.0),
        test_selection=test_selection,
        module_level=section.get("module_level", True),
        reimport=reimport,
        exclude_tests=section.get("exclude_tests", []),
        pytest_args=section.get("pytest_args", []),
        project_root=root,
    )


def resolve_workers(workers: int) -> int:
    if workers > 0:
        return workers
    # The CPUs this process may actually use, not the ones the machine has.
    if hasattr(os, "sched_getaffinity"):
        cpus = len(os.sched_getaffinity(0))
    else:
        cpus = os.cpu_count() or 1
    quota = _cgroup_cpu_quota()
    if quota:
        cpus = min(cpus, quota)
    return max(1, cpus)


def _cgroup_cpu_quota() -> int | None:
    """CPU limit of the container we run in (docker --cpus, Kubernetes limits), if any."""
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota == "max":
            return None
        return max(1, round(int(quota) / int(period)))
    except (OSError, ValueError):
        return None
