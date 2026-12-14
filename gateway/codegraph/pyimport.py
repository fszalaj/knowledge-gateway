"""Where CPython would find a Python import, decided statically from the repository's files.

A script run as ``python dir/x.py`` searches ``sys.path``: its own directory first (ahead of the
standard library), then what the file itself put there with ``sys.path.insert(i, ...)`` or
``append(...)`` before the import ran. The first entry holding the top-level name wins; a regular
package (``kit/__init__.py``) beats a module of the same name (``kit.py``) in that entry, and the
rest of a dotted name is searched only inside that package. A module inside a package does not
have its own directory on the path. The repository root and a top-level ``src/`` are tried after
the file's own entries, for code run as a module or through a test runner; a package's own
directory is never searched by an absolute import. Directories without
``__init__.py`` count as namespace packages only when no entry holds a regular one.

Pure stdlib, so the graph builder and CI validators can share the exact rules.
"""
from __future__ import annotations

import ast
import posixpath as pp
import sys

STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
_SCRIPT = "<script>"


def _path_values(node, rel: str, env: dict) -> set:
    """Repo-relative paths a simple path expression evaluates to (empty when unknown):
    ``__file__``, ``Path(...)``, ``.resolve()``/``.absolute()``, ``.parent``, ``.parents[N]``,
    ``/ 'literal'``, ``str()``/``os.fspath()``, ``os.path.dirname/join/abspath/realpath``,
    assigned names and both arms of ``a if c else b``. Values leaving the repository are dropped."""
    def ev(n) -> set:
        if isinstance(n, ast.Name):
            return {rel} if n.id == "__file__" else set(env.get(n.id, ()))
        if isinstance(n, ast.IfExp):
            return ev(n.body) | ev(n.orelse)
        if isinstance(n, ast.Attribute):
            return {pp.dirname(v) for v in ev(n.value)} if n.attr == "parent" else set()
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Attribute) and n.value.attr == "parents":
            k = n.slice
            if not (isinstance(k, ast.Constant) and isinstance(k.value, int) and k.value >= 0):
                return set()
            out = set()
            for v in ev(n.value.value):
                for _ in range(k.value + 1):
                    v = pp.dirname(v) if v else None
                    if v is None:
                        break
                if v is not None:
                    out.add(v)
            return out
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
            if isinstance(n.right, ast.Constant) and isinstance(n.right.value, str):
                return {pp.join(v, n.right.value) for v in ev(n.left)}
            return set()
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if isinstance(f, ast.Attribute) and name in ("resolve", "absolute") and not n.args:
                return ev(f.value)
            if name in ("Path", "PurePath", "str", "fspath", "abspath", "realpath", "normpath") and len(n.args) == 1:
                return ev(n.args[0])
            if name == "dirname" and len(n.args) == 1:
                return {pp.dirname(v) for v in ev(n.args[0])}
            if name == "join" and n.args and all(
                    isinstance(a, ast.Constant) and isinstance(a.value, str) for a in n.args[1:]):
                return {pp.join(v, *[a.value for a in n.args[1:]]) for v in ev(n.args[0])}
        return set()

    out = set()
    for v in ev(node):
        v = pp.normpath(v) if v else ""
        v = "" if v == "." else v
        if not (v == ".." or v.startswith("../") or v.startswith("/")):
            out.add(v)
    return out


def sys_path_ops(tree, rel: str) -> list[tuple]:
    """``sys.path`` edits of a file in source order: (line, "insert"|"append", index, dirs,
    at_module_level). Only edits whose path expression `_path_values` can evaluate count."""
    env: dict = {}
    for _ in range(2):  # a second pass picks up names assigned from later-defined names
        for n in ast.walk(tree):
            targets = n.targets if isinstance(n, ast.Assign) else (
                [n.target] if isinstance(n, ast.AnnAssign) and n.value is not None else [])
            for t in targets:
                if isinstance(t, ast.Name):
                    try:
                        vals = _path_values(n.value, rel, env)
                    except RecursionError:
                        vals = set()
                    if vals:
                        env[t.id] = env.get(t.id, set()) | vals
    nested: set[int] = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            nested.update(id(c) for c in ast.walk(n))
    ops = []
    for c in ast.walk(tree):
        if not (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                and c.func.attr in ("insert", "append") and isinstance(c.func.value, ast.Attribute)
                and c.func.value.attr == "path" and isinstance(c.func.value.value, ast.Name)
                and c.func.value.value.id == "sys"):
            continue
        if c.func.attr == "insert":
            if len(c.args) != 2:
                continue
            i = c.args[0]
            if isinstance(i, ast.UnaryOp) and isinstance(i.op, ast.USub) and isinstance(i.operand, ast.Constant):
                index = -i.operand.value if isinstance(i.operand.value, int) else 0
            else:
                index = i.value if isinstance(i, ast.Constant) and isinstance(i.value, int) else 0
        elif len(c.args) == 1:
            index = None
        else:
            continue
        try:
            dirs = sorted(_path_values(c.args[-1], rel, env))
        except RecursionError:  # a pathological expression is simply not understood
            dirs = []
        if dirs:
            ops.append((c.lineno, c.func.attr, index, dirs, id(c) not in nested))
    return sorted(ops, key=lambda o: o[0])


def search_order(ops, line: int, deferred: bool, here: str, in_package: bool) -> list[tuple]:
    """The entries an import on `line` searches, as (directory, ahead_of_stdlib) pairs. Edits made
    before that line count; an import inside a function (`deferred`) also sees every module-level
    edit, since the module has finished loading by the time the function runs."""
    path: list[tuple] = [(_SCRIPT, True)]
    for ln, kind, index, dirs, top in ops:
        # a module-level import sees module-level edits made above it; an import inside a function
        # runs later, after every module-level edit and the edits above it in its function
        if not ((top and (ln < line or deferred)) or (not top and deferred and ln < line)):
            continue
        for d in dirs:
            if kind == "append":
                path.append((d, False))
            else:
                # a small index stays ahead of the standard library entries that follow the script
                i = index if index >= 0 else max(0, len(path) + index)
                path.insert(min(i, len(path)), (d, True))
    out = []
    for d, ahead in path:
        if d == _SCRIPT:
            if not in_package:
                out.append((here, True))
        else:
            out.append((d, ahead))
    return out + [("", False), ("src", False)]


def find_module(dotted: str, order, files: set, dirs: set) -> str | None:
    """The file `import dotted` loads under `order`, or None if no tracked file is it."""
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return None
    std = parts[0] in STDLIB
    entries = [d for d, ahead in order if ahead or not std]

    def j(*a):
        return pp.join(*[x for x in a if x]) if any(a) else ""

    def descend(base: str, rest: list) -> str | None:
        for i, p in enumerate(rest):
            nxt = j(base, p)
            if f"{nxt}/__init__.py" in files:
                base = nxt
            elif i == len(rest) - 1 and f"{nxt}.py" in files:
                return f"{nxt}.py"
            elif nxt in dirs:
                base = nxt  # namespace sub-package
            else:
                return None
        return f"{base}/__init__.py" if f"{base}/__init__.py" in files else None

    for d in entries:
        base = j(d, parts[0])
        if f"{base}/__init__.py" in files:
            return descend(base, parts[1:])
        if f"{base}.py" in files:
            return f"{base}.py" if len(parts) == 1 else None
    for d in entries:  # namespace packages: only when no entry holds a regular one
        base = j(d, parts[0])
        if base in dirs and len(parts) > 1:
            hit = descend(base, parts[1:])
            if hit:
                return hit
    return None


def all_dirs(files) -> set:
    """Every directory that holds a tracked file, at any depth."""
    out = set()
    for f in files:
        d = pp.dirname(f)
        while d and d not in out:
            out.add(d)
            d = pp.dirname(d)
    return out
