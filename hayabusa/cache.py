import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

from .mutate import Mutant


@dataclass
class CachedResult:
    status: str
    duration: float
    timestamp: float


class KeyMaker:
    """Cache keys for mutants. File contents are hashed once, not once per mutant."""

    def __init__(self) -> None:
        self._files: dict[Path, bytes] = {}
        self._bases: dict[tuple, bytes] = {}

    def _digest(self, path: Path) -> bytes:
        digest = self._files.get(path)
        if digest is None:
            digest = self._files[path] = hashlib.sha256(path.read_bytes()).digest()
        return digest

    def key(self, mutant: Mutant, test_files: list[Path]) -> str:
        base_id = (mutant.file, id(test_files))  # the caller keeps one list per set of tests
        base = self._bases.get(base_id)
        if base is None:
            h = hashlib.sha256(self._digest(mutant.file))
            for tf in sorted(test_files):
                h.update(self._digest(tf))
            base = self._bases[base_id] = h.digest()
        h = hashlib.sha256(base)
        h.update(
            f"{mutant.lineno}:{mutant.col}:{mutant.index}:{mutant.op}:{mutant.original}:{mutant.replacement}".encode()
        )
        return h.hexdigest()[:16]


CACHE_VERSION = 2


def load_cache(project_root: Path) -> dict[str, CachedResult]:
    cache_file = project_root / ".hayabusa" / "cache.json"
    if not cache_file.exists():
        return {}
    try:
        data = json.loads(cache_file.read_text())
        if data.get("version") != CACHE_VERSION:
            return {}
        return {
            k: CachedResult(status=v["status"], duration=v["duration"], timestamp=v["timestamp"])
            for k, v in data.get("entries", {}).items()
        }
    except (json.JSONDecodeError, KeyError):
        return {}


def save_cache(project_root: Path, cache: dict[str, CachedResult]) -> None:
    cache_dir = project_root / ".hayabusa"
    cache_dir.mkdir(exist_ok=True)
    data = {
        "version": CACHE_VERSION,
        "entries": {
            k: {"status": v.status, "duration": v.duration, "timestamp": v.timestamp}
            for k, v in cache.items()
        },
    }
    (cache_dir / "cache.json").write_text(json.dumps(data))


def update_cache(cache: dict[str, CachedResult], key: str, status: str, duration: float) -> None:
    cache[key] = CachedResult(status=status, duration=duration, timestamp=time.time())
