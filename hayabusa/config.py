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

    return Config(
        paths=section["paths"],
        tests=section["tests"],
        package=section["package"],
        exclude=section.get("exclude", []),
        workers=section.get("workers", 0),
        timeout_factor=section.get("timeout_factor", 3.0),
        project_root=root,
    )


def resolve_workers(workers: int) -> int:
    if workers <= 0:
        return max(1, os.cpu_count() or 1)
    return workers
