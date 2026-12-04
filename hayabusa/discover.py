import subprocess
from fnmatch import fnmatch
from pathlib import Path

from .config import Config


def path_to_module(path: Path, project_root: Path) -> str:
    relative = path.relative_to(project_root)
    parts = relative.with_suffix("").parts
    return ".".join(parts)


def _is_excluded(path: Path, exclude_patterns: list[str], root: Path) -> bool:
    rel = str(path.relative_to(root))
    return any(fnmatch(rel, pat) for pat in exclude_patterns)


def discover_targets(config: Config) -> list[tuple[Path, str]]:
    root = config.project_root
    found: set[Path] = set()

    for pattern in config.paths:
        found.update(root.glob(pattern))

    targets = []
    for path in sorted(found):
        if not path.is_file() or path.name == "__init__.py":
            continue
        if _is_excluded(path, config.exclude, root):
            continue
        module = path_to_module(path, root)
        targets.append((path, module))

    return targets


def filter_by_git_diff(
    targets: list[tuple[Path, str]], since: str, project_root: Path
) -> list[tuple[Path, str]]:
    result = subprocess.run(
        # --relative: paths relative to project_root, also when it is a subdirectory of the repo
        ["git", "diff", "--name-only", "--relative", since, "--", "*.py"],
        capture_output=True,
        text=True,
        cwd=project_root,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git diff failed: {result.stderr.strip()}")

    changed = {project_root / line.strip() for line in result.stdout.splitlines() if line.strip()}
    return [(path, mod) for path, mod in targets if path in changed]
