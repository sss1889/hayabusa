import ast
import sys
from fnmatch import fnmatch
from pathlib import Path


def find_test_files(test_dir: Path, root: Path, exclude: list[str] | tuple[str, ...] = ()) -> list[Path]:
    """Test files under test_dir, minus those matching an exclude pattern (relative to root)."""
    files = []
    for test_file in sorted(test_dir.rglob("test_*.py")):
        rel = test_file.relative_to(root).as_posix()
        if not any(fnmatch(rel, pattern) or rel.startswith(pattern.rstrip("/") + "/") for pattern in exclude):
            files.append(test_file)
    return files


def build_import_graph(test_dir: Path, package: str, test_files: list[Path] | None = None) -> dict[str, list[Path]]:
    graph: dict[str, set[Path]] = {}

    for test_file in test_dir.rglob("test_*.py") if test_files is None else test_files:
        try:
            tree = ast.parse(test_file.read_text(), type_comments=False)
        except (SyntaxError, UnicodeDecodeError):
            print(f"warning: skipping unparseable file {test_file}", file=sys.stderr)
            continue

        modules = _extract_imports(tree, package)
        for mod in modules:
            graph.setdefault(mod, set()).add(test_file)

    return {mod: sorted(paths) for mod, paths in sorted(graph.items())}


def _extract_imports(tree: ast.Module, package: str) -> set[str]:
    modules: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith(package + "."):
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith(package + "."):
                    modules.add(alias.name)

    return modules


def resolve_tests_for_module(module: str, graph: dict[str, list[Path]]) -> list[Path]:
    matched: set[Path] = set()

    for imported_module, test_files in graph.items():
        if _modules_overlap(module, imported_module):
            matched.update(test_files)

    return sorted(matched)


def _modules_overlap(target: str, imported: str) -> bool:
    # Match if one is a prefix of the other (at dot boundaries)
    return target.startswith(imported + ".") or imported.startswith(target + ".") or target == imported


def print_mapping(graph: dict[str, list[Path]], targets: list[Path], package: str) -> None:
    no_tests: list[Path] = []

    for source_file in sorted(targets):
        module = _path_to_module(source_file, package)
        if not module:
            continue

        tests = resolve_tests_for_module(module, graph)
        if tests:
            print(f"\n{source_file}  ({module})")
            for t in tests:
                print(f"  -> {t}")
        else:
            no_tests.append(source_file)

    if no_tests:
        print(f"\nSKIPPED_NO_TESTS ({len(no_tests)} files):")
        for f in no_tests:
            print(f"  {f}")


def build_app_reverse_deps(source_dir: Path, package: str) -> dict[str, set[str]]:
    reverse: dict[str, set[str]] = {}
    for py_file in source_dir.rglob("*.py"):
        if py_file.name == "__init__.py":
            continue
        module = _path_to_module(py_file, package)
        if not module:
            continue
        try:
            tree = ast.parse(py_file.read_text(), type_comments=False)
        except (SyntaxError, UnicodeDecodeError):
            continue
        imports = _extract_imports(tree, package)
        for imp in imports:
            reverse.setdefault(imp, set()).add(module)
    return reverse


def reverse_dep_closure(target: str, reverse_deps: dict[str, set[str]]) -> set[str]:
    to_purge = {target}
    queue = [target]
    while queue:
        mod = queue.pop()
        for dep in reverse_deps.get(mod, set()):
            if dep not in to_purge:
                to_purge.add(dep)
                queue.append(dep)
        for key in reverse_deps:
            if _modules_overlap(mod, key) and key not in to_purge:
                for dep in reverse_deps[key]:
                    if dep not in to_purge:
                        to_purge.add(dep)
                        queue.append(dep)
    return to_purge


def _path_to_module(path: Path, package: str) -> str | None:
    parts = path.parts
    try:
        pkg_idx = parts.index(package)
    except ValueError:
        return None
    module_parts = parts[pkg_idx:]
    if module_parts[-1].endswith(".py"):
        module_parts = (*module_parts[:-1], module_parts[-1].removesuffix(".py"))
    return ".".join(module_parts)
