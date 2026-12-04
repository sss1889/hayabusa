import ast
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

SKIP_METHODS = frozenset({"__repr__", "__str__", "__hash__"})
LOGGER_NAMES = frozenset({"logger", "log", "logging"})


@dataclass(frozen=True)
class Mutant:
    id: str
    file: Path
    module: str
    index: int  # position in find_sites() order; the engine re-derives the site from it
    lineno: int
    col: int
    op: str
    original: str
    replacement: str
    # False for module- and class-level code, decorators and default arguments: those
    # only take effect when the module is imported again.
    in_function: bool = True


@dataclass(eq=False)
class Site:
    node: ast.AST
    lineno: int
    op: str
    original: str
    replacement: str
    arg: object = None


class _Finder(ast.NodeVisitor):
    def __init__(self, source_lines: list[str]) -> None:
        self.sites: list[Site] = []
        self._in_type_checking = False
        self._in_skip_method = False
        self._pragma_lines: set[int] = {
            i for i, line in enumerate(source_lines, 1)
            if "# pragma: no mutate" in line
        }

    def _skip(self, lineno: int) -> bool:
        return self._in_type_checking or self._in_skip_method or lineno in self._pragma_lines

    def _add(self, node: ast.AST, op: str, original: str, replacement: str, arg: object = None) -> None:
        self.sites.append(Site(node=node, lineno=node.lineno, op=op, original=original, replacement=replacement, arg=arg))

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
            for i, op in enumerate(node.ops):
                for cls, orig, repl in CMP_SWAPS.get(type(op), []):
                    name = f"cmp_{orig}_{repl}".replace("=", "eq").replace("<", "lt").replace(">", "gt").replace("!", "not")
                    self._add(node, name, orig, repl, (i, cls))
        self.generic_visit(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        if not self._skip(node.lineno):
            swap = BOOL_SWAPS.get(type(node.op))
            if swap:
                self._add(node, f"bool_{swap[1]}_{swap[2]}", swap[1], swap[2], swap[0])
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
                self._add(node, name, swap[1], swap[2], swap[0])
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if self._skip(node.lineno):
            return
        if isinstance(node.value, bool):
            self._add(node, f"const_{node.value}_{not node.value}", str(node.value), str(not node.value), not node.value)
        elif isinstance(node.value, int) and not isinstance(node.value, bool) and node.value != 0:
            self._add(node, "const_int_incr", str(node.value), str(node.value + 1), node.value + 1)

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


_SLOTTED = (ast.UnaryOp, ast.Break, ast.Continue)


def find_sites(tree: ast.AST, source: str) -> list[Site]:
    """Mutation sites of `tree`, in a deterministic order."""
    # Nodes that are mutated by being replaced need to know where they hang.
    for parent in ast.walk(tree):
        for field, value in ast.iter_fields(parent):
            if isinstance(value, list):
                for i, item in enumerate(value):
                    if isinstance(item, _SLOTTED):
                        item._hb_slot = (parent, field, i)
            elif isinstance(value, _SLOTTED):
                value._hb_slot = (parent, field, None)

    finder = _Finder(source.splitlines())
    finder.visit(tree)
    return finder.sites


def generate_mutants(file: Path, source: str, module: str) -> list[Mutant]:
    try:
        tree = ast.parse(source, filename=str(file))
    except SyntaxError:
        return []

    mutants: list[Mutant] = []
    op_counter: dict[str, int] = {}

    sites = find_sites(tree, source)
    inside: set[int] = set()
    for fn in import_time_functions(tree.body):
        for stmt in fn.body:
            inside.update(id(node) for node in ast.walk(stmt))

    for index, site in enumerate(sites):
        key = f"{site.lineno}:{site.op}"
        idx = op_counter.get(key, 0)
        op_counter[key] = idx + 1
        mutants.append(Mutant(
            id=f"{file}:{site.lineno}:{site.op}:{idx}",
            file=file, module=module, index=index,
            lineno=site.lineno, col=site.node.col_offset,
            op=site.op, original=site.original, replacement=site.replacement,
            in_function=id(site.node) in inside,
        ))

    return mutants


def import_time_functions(stmts):
    """Functions that are created when the module is imported: at module or class
    level, however deeply nested in if/try/with blocks, but not inside other functions."""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield stmt
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from import_time_functions(getattr(stmt, field, None) or ())
        for part in (*getattr(stmt, "handlers", ()), *getattr(stmt, "cases", ())):
            yield from import_time_functions(part.body)


def apply_site(site: Site):
    """Mutate the tree in place. Returns a function that undoes the mutation."""
    node = site.node

    if isinstance(node, ast.Compare):
        i, cls = site.arg
        old = node.ops[i]
        node.ops[i] = cls()
        return lambda: node.ops.__setitem__(i, old)

    if isinstance(node, (ast.BoolOp, ast.BinOp)):
        old = node.op
        node.op = site.arg()
        return lambda: setattr(node, "op", old)

    if isinstance(node, ast.Constant):
        old = node.value
        node.value = site.arg
        return lambda: setattr(node, "value", old)

    if isinstance(node, (ast.Return, ast.Assign)):
        old = node.value
        node.value = ast.copy_location(ast.Constant(value=None), old)
        return lambda: setattr(node, "value", old)

    if isinstance(node, ast.UnaryOp):
        return _replace(node, node.operand)

    if isinstance(node, ast.Break):
        return _replace(node, ast.copy_location(ast.Continue(), node))

    if isinstance(node, ast.Continue):
        return _replace(node, ast.copy_location(ast.Break(), node))

    raise TypeError(f"unsupported mutation site: {type(node).__name__}")


def _replace(node: ast.AST, new: ast.AST):
    parent, field, i = node._hb_slot
    if i is None:
        setattr(parent, field, new)
        return lambda: setattr(parent, field, node)
    body = getattr(parent, field)
    body[i] = new
    return lambda: body.__setitem__(i, node)
