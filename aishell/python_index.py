"""Follow direct calls to functions defined in Python files from the same repository."""
import ast
from collections import deque
from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Function:
    module: str
    name: str
    path: str
    line: int

    @property
    def qualified_name(self):
        return f'{self.module}.{self.name}' if self.module else self.name


@dataclass(frozen=True)
class Call:
    caller: Function
    line: int
    target: Function


class _FunctionBody(ast.NodeVisitor):
    """Collect direct call expressions and locally bound names, skipping nested scopes."""

    def __init__(self, node):
        self.calls = []
        self.bound = {item.arg for item in ast.walk(node.args) if isinstance(item, ast.arg)}
        for statement in node.body:
            self.visit(statement)

    def visit_Call(self, node):
        self.calls.append(node)
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bound.add(node.id)

    def visit_Import(self, node):
        for item in node.names:
            self.bound.add(item.asname or (item.name.split('.')[0] if isinstance(node, ast.Import) else item.name))

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        self.bound.add(node.name)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node):
        pass


def _dotted_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return '.'.join([node.id, *reversed(parts)])
    return ''


def _module_name(path, *, strip_src=True):
    parts = list(PurePosixPath(path).with_suffix('').parts)
    if strip_src and len(parts) > 1 and parts[0] == 'src':
        parts.pop(0)
    if parts[-1] == '__init__':
        parts.pop()
    return '.'.join(parts)


def _imports(tree, module, is_package):
    package = module.split('.') if module else []
    if not is_package:
        package = package[:-1]
    imports = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for item in node.names:
                first = item.name.split('.')[0]
                imports[item.asname or first] = item.name if item.asname else first
        elif isinstance(node, ast.ImportFrom):
            if node.level > len(package):
                continue
            base = package[:len(package) + 1 - node.level] if node.level else []
            if node.module:
                base.append(node.module)
            for item in node.names:
                if item.name != '*':
                    imports[item.asname or item.name] = '.'.join([*base, item.name])
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            imports.pop(node.name, None)
        elif isinstance(node, ast.ClassDef):
            imports[node.name] = None
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            for target in targets:
                for item in ast.walk(target):
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                        imports[item.id] = None
    return imports


class PythonIndex:
    def __init__(self, sources):
        definitions = {}
        bodies = {}
        for path, text in sources.items():
            if PurePosixPath(path).suffix.lower() != '.py':
                continue
            try:
                tree = ast.parse(text, filename=path)
            except (SyntaxError, ValueError, RecursionError):
                continue
            module = _module_name(path)
            imported = _imports(tree, _module_name(path, strip_src=False),
                                PurePosixPath(path).name == '__init__.py')
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    try:
                        body = _FunctionBody(node)
                    except RecursionError:
                        continue
                    function = Function(module, node.name, path, node.lineno)
                    definitions.setdefault(function.qualified_name, []).append(function)
                    bodies[function] = body, imported
        self.functions = tuple(bodies)
        self._calls = {}
        for function, (body, imported) in bodies.items():
            calls = []
            for node in sorted(body.calls, key=lambda call: (call.lineno, call.col_offset)):
                name = _dotted_name(node.func)
                head, separator, tail = name.partition('.')
                if not head or head in body.bound:
                    continue
                if head in imported:
                    if imported[head] is None:
                        continue
                    target_name = imported[head] + separator + tail
                elif not separator:
                    target_name = '.'.join(filter(None, (function.module, head)))
                else:
                    continue
                targets = definitions.get(target_name) or definitions.get(target_name.removeprefix('src.'), ())
                if len(targets) == 1:
                    call = Call(function, node.lineno, targets[0])
                    if call not in calls:
                        calls.append(call)
            self._calls[function] = tuple(calls)

    def lookup(self, name):
        direct = tuple(function for function in self.functions if function.qualified_name == name)
        return direct or tuple(function for function in self.functions if function.name == name)

    def file_links(self):
        """Return adjacent repository files in both directions of a resolved call."""
        neighbors = {}
        for calls in self._calls.values():
            for call in calls:
                left, right = call.caller.path, call.target.path
                if left != right:
                    neighbors.setdefault(left, set()).add(right)
                    neighbors.setdefault(right, set()).add(left)
        return neighbors

    def trace(self, entry, *, max_depth=3, max_calls=20):
        queue = deque([(entry, 0)])
        seen = {entry}
        calls = []
        while queue and len(calls) < max_calls:
            function, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for call in self._calls[function]:
                calls.append(call)
                if len(calls) >= max_calls:
                    break
                if call.target not in seen:
                    seen.add(call.target)
                    queue.append((call.target, depth + 1))
        return tuple(calls)
