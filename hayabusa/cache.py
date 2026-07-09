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


def cache_key(mutant: Mutant, test_files: list[Path]) -> str:
    h = hashlib.sha256()
    h.update(mutant.file.read_bytes())
    h.update(f"{mutant.lineno}:{mutant.op}:{mutant.original}:{mutant.replacement}".encode())
    for tf in sorted(test_files):
        h.update(tf.read_bytes())
    return h.hexdigest()[:16]


def load_cache(project_root: Path) -> dict[str, CachedResult]:
    cache_file = project_root / ".hayabusa" / "cache.json"
    if not cache_file.exists():
        return {}
    try:
        data = json.loads(cache_file.read_text())
        if data.get("version") != 1:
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
        "version": 1,
        "entries": {
            k: {"status": v.status, "duration": v.duration, "timestamp": v.timestamp}
            for k, v in cache.items()
        },
    }
    (cache_dir / "cache.json").write_text(json.dumps(data, indent=2))


def update_cache(cache: dict[str, CachedResult], key: str, status: str, duration: float) -> None:
    cache[key] = CachedResult(status=status, duration=duration, timestamp=time.time())
