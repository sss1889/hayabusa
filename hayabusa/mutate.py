import ast
import copy
from dataclasses import dataclass
from pathlib import Path

CMP_SWAPS: dict[type, list[tuple[type, str, str]]] = {
    ast.Eq: [(ast.NotEq, "==", "!=")],
    ast.NotEq: [(ast.Eq, "!=", "==")],
    ast.Lt: [(ast.LtE, "<", "<="), (ast.Gt, "<", ">")],
    ast.LtE: [(ast.GtE, "<=", ">="), (ast.Lt, "<=", "<")],
    ast.Gt: [(ast.GtE, ">", ">="), (ast.Lt, ">", "<")],
    ast.GtE: [(ast.LtE, ">=", "<="), (ast.Gt, ">=", ">")],
    ast.Is: [(ast.IsNot, "is", "is not")],
    ast.IsNot: [(ast.Is, "is not", "is")],
    ast.In: [(ast.NotIn, "in", "not in")],
    ast.NotIn: [(ast.In, "not in", "in")],
}

ARITH_SWAPS: dict[type, tuple[type, str, str]] = {
    ast.Add: (ast.Sub, "+", "-"),
    ast.Sub: (ast.Add, "-", "+"),
    ast.Mult: (ast.Div, "*", "/"),
    ast.Div: (ast.Mult, "/", "*"),
}

BOOL_SWAPS: dict[type, tuple[type, str, str]] = {
    ast.And: (ast.Or, "and", "or"),
    ast.Or: (ast.And, "or", "and"),
}

OP_STR_MAP: dict[type, str] = {
    ast.Eq: "==", ast.NotEq: "!=",
    ast.Lt: "<", ast.LtE: "<=",
    ast.Gt: ">", ast.GtE: ">=",
    ast.Is: "is", ast.IsNot: "is not",
    ast.In: "in", ast.NotIn: "not in",
}

STR_OP_MAP: dict[str, type] = {v: k for k, v in OP_STR_MAP.items()}

SKIP_METHODS = frozenset({"__repr__", "__str__", "__hash__"})
LOGGER_NAMES = frozenset({"logger", "log", "logging"})


@dataclass(frozen=True)
class Mutant:
    id: str
    file: Path
    module: str
    lineno: int
    op: str
    original: str
    replacement: str
    mutated_code: str


@dataclass
class _Site:
    node: ast.AST
    lineno: int
    op: str
    original: str
    replacement: str


class _Finder(ast.NodeVisitor):
    def __init__(self, source_lines: list[str]) -> None:
        self.sites: list[_Site] = []
        self._in_type_checking = False
        self._in_skip_method = False
        self._pragma_lines: set[int] = {
            i for i, line in enumerate(source_lines, 1)
            if "# pragma: no mutate" in line
        }

    def _skip(self, lineno: int) -> bool:
        return self._in_type_checking or self._in_skip_method or lineno in self._pragma_lines

    def _add(self, node: ast.AST, op: str, original: str, replacement: str) -> None:
        self.sites.append(_Site(node=node, lineno=node.lineno, op=op, original=original, replacement=replacement))

    def visit_If(self, node: ast.If) -> None:
        if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            old, self._in_type_checking = self._in_type_checking, True
            self.generic_visit(node)
            self._in_type_checking = old
            return
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        old = self._in_skip_method
        if node.name in SKIP_METHODS:
            self._in_skip_method = True
        self.generic_visit(node)
        self._in_skip_method = old

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Compare(self, node: ast.Compare) -> None:
        if not self._skip(node.lineno):
            for op in node.ops:
                for _, orig, repl in CMP_SWAPS.get(type(op), []):
                    name = f"cmp_{orig}_{repl}".replace("=", "eq").replace("<", "lt").replace(">", "gt").replace("!", "not")
                    self._add(node, name, orig, repl)
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        if not self._skip(node.lineno):
            swap = BOOL_SWAPS.get(type(node.op))
            if swap:
                self._add(node, f"bool_{swap[1]}_{swap[2]}", swap[1], swap[2])
        self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        if not self._skip(node.lineno) and isinstance(node.op, ast.Not):
            self._add(node, "negate_remove_not", "not ...", "...")
        self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if not self._skip(node.lineno):
            swap = ARITH_SWAPS.get(type(node.op))
            if swap:
                name = f"arith_{swap[1]}_{swap[2]}".replace("+", "add").replace("-", "sub").replace("*", "mul").replace("/", "div")
                self._add(node, name, swap[1], swap[2])
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if self._skip(node.lineno):
            return
        if isinstance(node.value, bool):
            self._add(node, f"const_{node.value}_{not node.value}", str(node.value), str(not node.value))
        elif isinstance(node.value, int) and not isinstance(node.value, bool) and node.value != 0:
            self._add(node, "const_int_incr", str(node.value), str(node.value + 1))

    def visit_Return(self, node: ast.Return) -> None:
        if not self._skip(node.lineno) and node.value is not None:
            if not (isinstance(node.value, ast.Constant) and node.value.value is None):
                try:
                    orig = ast.unparse(node.value)
                except Exception:
                    orig = "..."
                self._add(node, "return_none", f"return {orig}", "return None")
        self.generic_visit(node)

    def visit_Break(self, node: ast.Break) -> None:
        if not self._skip(node.lineno):
            self._add(node, "break_continue", "break", "continue")

    def visit_Continue(self, node: ast.Continue) -> None:
        if not self._skip(node.lineno):
            self._add(node, "continue_break", "continue", "break")

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self._skip(node.lineno) and len(node.targets) == 1:
            if not (isinstance(node.value, ast.Constant) and node.value.value is None):
                self._add(node, "assign_none", "= ...", "= None")
        self.generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> None:
        pass

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        pass

    def visit_Expr(self, node: ast.Expr) -> None:
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return
        if isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in LOGGER_NAMES:
                return
        self.generic_visit(node)


def generate_mutants(file: Path, source: str, module: str) -> list[Mutant]:
    try:
        tree = ast.parse(source, filename=str(file))
    except SyntaxError:
        return []

    finder = _Finder(source.splitlines())
    finder.visit(tree)

    mutants: list[Mutant] = []
    op_counter: dict[str, int] = {}

    for site in finder.sites:
        key = f"{site.lineno}:{site.op}"
        idx = op_counter.get(key, 0)
        op_counter[key] = idx + 1

        mutant_tree = _apply(tree, site)
        if mutant_tree is None:
            continue

        try:
            mutated_code = ast.unparse(mutant_tree)
        except Exception:
            continue

        mutants.append(Mutant(
            id=f"{file}:{site.lineno}:{site.op}:{idx}",
            file=file, module=module, lineno=site.lineno,
            op=site.op, original=site.original, replacement=site.replacement,
            mutated_code=mutated_code,
        ))

    return mutants


def _find_node(tree: ast.AST, target_type: type, lineno: int, col: int):
    for n in ast.walk(tree):
        if isinstance(n, target_type) and n.lineno == lineno and n.col_offset == col:
            return n
    return None


def _find_in_body(tree: ast.AST, target_type: type, lineno: int, col: int):
    for parent in ast.walk(tree):
        for _, value in ast.iter_fields(parent):
            if isinstance(value, list):
                for j, item in enumerate(value):
                    if isinstance(item, target_type) and item.lineno == lineno and item.col_offset == col:
                        return parent, value, j
    return None, None, None


def _done(tree: ast.AST) -> ast.AST:
    ast.fix_missing_locations(tree)
    return tree


def _apply(original_tree: ast.AST, site: _Site) -> ast.AST | None:
    tree = copy.deepcopy(original_tree)
    node = site.node
    lineno, col = node.lineno, node.col_offset

    if isinstance(node, ast.Compare):
        n = _find_node(tree, ast.Compare, lineno, col)
        if not n:
            return None
        for i, op in enumerate(n.ops):
            if OP_STR_MAP.get(type(op)) == site.original:
                new_cls = STR_OP_MAP.get(site.replacement)
                if new_cls:
                    n.ops[i] = new_cls()
                    return _done(tree)
        return None

    if isinstance(node, ast.BoolOp):
        n = _find_node(tree, ast.BoolOp, lineno, col)
        if n:
            n.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            return _done(tree)
        return None

    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        for parent in ast.walk(tree):
            for field, value in ast.iter_fields(parent):
                if isinstance(value, ast.UnaryOp) and value.lineno == lineno and value.col_offset == col and isinstance(value.op, ast.Not):
                    setattr(parent, field, value.operand)
                    return _done(tree)
                if isinstance(value, list):
                    for j, item in enumerate(value):
                        if isinstance(item, ast.UnaryOp) and item.lineno == lineno and item.col_offset == col and isinstance(item.op, ast.Not):
                            value[j] = item.operand
                            return _done(tree)
        return None

    if isinstance(node, ast.BinOp):
        n = _find_node(tree, ast.BinOp, lineno, col)
        swap = ARITH_SWAPS.get(type(node.op))
        if n and swap:
            n.op = swap[0]()
            return _done(tree)
        return None

    if isinstance(node, ast.Constant):
        n = _find_node(tree, ast.Constant, lineno, col)
        if n:
            if isinstance(node.value, bool):
                n.value = not node.value
            elif isinstance(node.value, int):
                n.value = node.value + 1
            return _done(tree)
        return None

    if isinstance(node, ast.Return):
        n = _find_node(tree, ast.Return, lineno, col)
        if n:
            n.value = ast.Constant(value=None)
            return _done(tree)
        return None

    if isinstance(node, (ast.Break, ast.Continue)):
        replacement_cls = ast.Continue if isinstance(node, ast.Break) else ast.Break
        _, body, j = _find_in_body(tree, type(node), lineno, col)
        if body is not None:
            body[j] = replacement_cls()
            return _done(tree)
        return None

    if isinstance(node, ast.Assign):
        n = _find_node(tree, ast.Assign, lineno, col)
        if n:
            n.value = ast.Constant(value=None)
            return _done(tree)
        return None

    return None
