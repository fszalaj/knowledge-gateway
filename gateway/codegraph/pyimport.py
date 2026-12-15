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
# Built into the interpreter or loaded before any script runs: no sys.path entry can shadow them.
FIXED = frozenset(sys.builtin_module_names) | frozenset({
    "abc", "codecs", "encodings", "genericpath", "io", "ntpath", "os", "posixpath", "site", "stat",
    "_collections_abc", "_sitebuiltins", "_distutils_hack"})
_STATIC_INDEX = (0, 1, -1)  # insert indexes whose place is the same in every interpreter layout
_SAFE_READS = frozenset({"print", "len", "list", "tuple", "set", "sorted", "str", "repr", "any", "all",
                         "enumerate", "iter", "frozenset", "reversed"})
_SCRIPT = "<script>"
END = (1 << 30, 0)  # a position after every statement
_OUTSIDE = "<outside the repository>"


def _path_values(node, rel: str, env: dict, files: set = frozenset(), dirs: set = frozenset(),
                 complete: bool = False) -> set:
    """Repo-relative paths a simple path expression evaluates to (empty when unknown):
    ``__file__``, ``Path(...)``, ``.resolve()``/``.absolute()``, ``.parent``, ``.parents[N]``,
    ``/ 'literal'``, ``str()``/``os.fspath()``, ``os.path.dirname/join/abspath/realpath``,
    assigned names and ``a if c else b`` (one arm when `c` tests a known path, else both, unknown
    when either is). Values leaving the repository are dropped."""
    def ev(n) -> set:
        if isinstance(n, ast.Name):
            return {rel} if n.id == "__file__" else set(env.get(n.id, ()))
        if isinstance(n, ast.IfExp):
            decided = _exists_test(n.test, rel, env, files, dirs, complete)
            if decided is None:  # both arms may run: unknown when either one is
                body, orelse = ev(n.body), ev(n.orelse)
                return body | orelse if body and orelse else set()
            return ev(n.body) if decided else ev(n.orelse)
        if isinstance(n, ast.Attribute):
            return {_up(v) for v in ev(n.value)} if n.attr == "parent" else set()
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Attribute) and n.value.attr == "parents":
            k = n.slice
            if not (isinstance(k, ast.Constant) and isinstance(k.value, int) and k.value >= 0):
                return set()
            out = set()
            for v in ev(n.value.value):
                for _ in range(k.value + 1):
                    v = _up(v)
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
                return {_up(v) for v in ev(n.args[0])}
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


def _up(v: str) -> str:
    """The parent directory of a repo-relative path; above the root it leaves the repository."""
    if v == "" or v == ".." or v.startswith("../") or v.startswith("/"):
        return "../" + v if v else ".."
    return pp.dirname(v)


def _sys_names(tree) -> set:
    """Names `sys` is bound to: `sys` and every `import sys as x`."""
    out = {"sys"}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out.update(a.asname for a in n.names if a.name == "sys" and a.asname)
    return out


def _is_sys_path(n, names: set) -> bool:
    return (isinstance(n, ast.Attribute) and n.attr == "path" and isinstance(n.value, ast.Name)
            and n.value.id in names)


def _is_path_edit(c, names: set = frozenset({"sys"})) -> bool:
    return (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
            and c.func.attr in ("insert", "append") and _is_sys_path(c.func.value, names))


def _other_path_change(tree, names: set, parent: dict) -> bool:
    """Whether the file can change the search path other than by `sys.path.insert/append`:
    assignment, slicing, `del`, `extend`/`remove`/`pop`, an alias of `sys.path`, passing it to
    unknown code, `from sys import path` or `site.addsitedir`. Plain reads do not count."""
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == "sys" and any(a.name in ("path", "*") for a in n.names):
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "addsitedir":
            return True
        if not _is_sys_path(n, names):
            continue
        up = parent.get(id(n))
        if isinstance(up, ast.Attribute) and up.attr in ("insert", "append"):
            if isinstance(parent.get(id(up)), ast.Call) and parent[id(up)].func is up:
                continue
        if isinstance(up, ast.Attribute) and up.attr in ("index", "count", "copy"):
            continue
        if isinstance(up, ast.Compare):
            continue
        if isinstance(up, ast.Subscript) and up.value is n and isinstance(up.ctx, ast.Load):
            continue
        if isinstance(up, (ast.For, ast.comprehension)) and up.iter is n:
            continue
        if isinstance(up, ast.Call) and n in up.args and isinstance(up.func, ast.Name) \
                and up.func.id in _SAFE_READS:
            continue
        return True
    return False


def _exists_test(test, rel: str, env: dict, files: set, dirs: set, complete: bool = False):
    """True/False for a condition that is a file-system test of a known path
    (`p.is_file()`, `p.exists()`, `p.is_dir()`, `os.path.isfile/exists/isdir(p)`), else None.
    Without `complete` (files lists only some of the tree) a miss is unknown, not False."""
    if not isinstance(test, ast.Call):
        return None
    f = test.func
    if isinstance(f, ast.Attribute) and f.attr in ("is_file", "exists", "is_dir") and not test.args:
        kind, target = f.attr, f.value
    elif isinstance(f, ast.Attribute) and f.attr in ("isfile", "exists", "isdir") and len(test.args) == 1:
        kind, target = {"isfile": "is_file", "exists": "exists", "isdir": "is_dir"}[f.attr], test.args[0]
    else:
        return None
    vals = _path_values(target, rel, env, files, dirs, complete)
    if len(vals) != 1:
        return None
    v = vals.pop()
    is_file, is_dir = v in files, v == "" or v in dirs
    hit = {"is_file": is_file, "is_dir": is_dir, "exists": is_file or is_dir}[kind]
    return hit if hit or complete else None


def _function_of(tree) -> dict:
    """id(node) -> id of the innermost function or lambda that contains it (absent: module level)."""
    owner: dict = {}
    stack = [(tree, None)]
    while stack:
        n, fn = stack.pop()
        inner = id(n) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) else fn
        for c in ast.iter_child_nodes(n):
            if fn is not None or inner is not None:
                owner[id(c)] = inner
            stack.append((c, inner))
    return owner


def _class_owned(tree) -> set:
    """ids of the nodes a class body runs itself (not inside its methods)."""
    out: set = set()
    stack = [(tree, False)]
    while stack:
        n, in_class = stack.pop()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            in_class = False
        elif isinstance(n, ast.ClassDef):
            in_class = True
        for c in ast.iter_child_nodes(n):
            if in_class:
                out.add(id(c))
            stack.append((c, in_class))
    return out


def first_calls(tree, fn_of: dict) -> dict:
    """id of a top-level function -> position of its first call from module code (also from a
    decorator, a default value or a class body, which run at import time), directly or through
    other top-level functions that module code calls."""
    by_name = {d.name: id(d) for d in tree.body if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef))}
    out: dict = {}
    for st in tree.body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = st.args
            roots, outer = [*st.decorator_list, *a.defaults, *[d for d in a.kw_defaults if d is not None]], id(st)
        else:
            roots, outer = [st], None
        for r in roots:
            for c in ast.walk(r):  # not inside a function or lambda of its own
                if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and fn_of.get(id(c)) == outer \
                        and c.func.id in by_name:
                    at, fid = (c.lineno, c.col_offset), by_name[c.func.id]
                    out[fid] = min(out.get(fid, at), at)
    # a function called from another one first runs when that one first does
    inner: dict = {}
    for c in ast.walk(tree):
        if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and c.func.id in by_name \
                and fn_of.get(id(c)) in by_name.values():
            inner.setdefault(fn_of[id(c)], set()).add(by_name[c.func.id])
    changed = True
    while changed:
        changed = False
        for caller, callees in inner.items():
            if caller not in out:
                continue
            for fid in callees:
                if out[caller] < out.get(fid, END):
                    out[fid] = out[caller]
                    changed = True
    return out


def sys_path_ops(tree, rel: str, files: set = frozenset(), dirs: set = frozenset(),
                 complete: bool = False) -> dict:
    """How a file edits ``sys.path``: {"ops": [...], "dynamic": bool, "defs": {...}, "calls": {...}}.

    Each op is (position, kind, index, dirs, function) in source order, `position` being
    (line, column), `function` the id of the function it runs in (None at module level). A path
    expression is evaluated with the assignments that ran before it: module-level ones before
    the edit, or for an edit in a function before that function's first call from module code;
    the function's own ones before the edit; class bodies keep their names to themselves. A
    condition that tests a known path is decided on the repository's files. The file is `dynamic`
    when an edit cannot be placed statically: one that is conditional or in a loop, one whose
    path is unknown, ambiguous or built from a conditionally assigned name, or one in a function.
    `defs` maps each function to where it is defined, `calls` to its first call from module code.
    """
    fn_of = _function_of(tree)
    in_class = _class_owned(tree)
    parent_of: dict = {}
    for n in ast.walk(tree):
        for c in ast.iter_child_nodes(n):
            parent_of[id(c)] = n
    names = _sys_names(tree)
    calls = first_calls(tree, fn_of)
    body_stmt = {id(st) for st in tree.body}
    defs: dict = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            defs[id(n)] = (n.lineno, n.col_offset)
            if not isinstance(n, ast.Lambda):
                body_stmt.update(id(st) for st in n.body)
    rebound: set = set()  # names bound other than by `name = value` (+=, unpacking, for, with, global)
    for n in ast.walk(tree):
        if id(n) in in_class:
            continue
        if isinstance(n, ast.Global):
            rebound.update(n.names)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            up = n
            if not any(isinstance(a, (ast.Assign, ast.AnnAssign)) and n in getattr(a, "targets", [getattr(a, "target", None)])
                       for a in [parent_of.get(id(up))]):
                rebound.add(n.id)
    assigns = []
    for n in ast.walk(tree):
        if id(n) in in_class:
            continue
        targets = n.targets if isinstance(n, ast.Assign) else (
            [n.target] if isinstance(n, ast.AnnAssign) and n.value is not None else [])
        for t in targets:
            if isinstance(t, ast.Name):
                assigns.append(((n.lineno, n.col_offset), t.id, n.value, fn_of.get(id(n)), id(n) not in body_stmt))
    assigns.sort(key=lambda a: a[0])

    def env_at(pos, fn) -> tuple:
        """(names -> values, names whose value depends on a branch) as an edit at `pos` sees them."""
        module_until = pos if fn is None else calls.get(fn, END)
        env: dict = {}
        unsure: set = set()
        for apos, name, value, afn, conditional in assigns:
            if not ((afn is None and apos < module_until) or (afn is not None and afn == fn and apos < pos)):
                continue
            try:
                got = _path_values(value, rel, env, files, dirs, complete)
            except RecursionError:
                got = set()
            if conditional:  # may or may not have run
                env[name] = set(env.get(name, ())) | got
                unsure.add(name)
            else:
                env[name] = got
                unsure.discard(name)
        return env, unsure | rebound

    parent = parent_of
    ops, dynamic = [], _other_path_change(tree, names, parent)
    for c in ast.walk(tree):
        if not _is_path_edit(c, names):
            continue
        pos, fn = (c.lineno, c.col_offset), fn_of.get(id(c))
        if c.func.attr == "insert":
            if len(c.args) != 2:
                dynamic = True
                continue
            i = c.args[0]
            if isinstance(i, ast.UnaryOp) and isinstance(i.op, ast.USub) \
                    and isinstance(i.operand, ast.Constant) and isinstance(i.operand.value, int):
                index = -i.operand.value
            elif isinstance(i, ast.Constant) and isinstance(i.value, int):
                index = i.value
            else:
                dynamic = True
                continue
            if index not in _STATIC_INDEX and index < 64:
                dynamic = True  # its place depends on how many entries this interpreter starts with
        elif len(c.args) == 1:
            index = None
        else:
            continue
        env, unsure = env_at(pos, fn)
        try:
            vals = sorted(_path_values(c.args[-1], rel, env, files, dirs, complete))
        except RecursionError:  # a pathological expression is simply not understood
            vals = []
        if any(isinstance(x, ast.Name) and x.id in unsure for x in ast.walk(c.args[-1])):
            dynamic = True
        stmt = c
        while id(stmt) in parent and not isinstance(stmt, ast.stmt):
            stmt = parent[id(stmt)]
        if not vals and isinstance(c.args[-1], ast.Constant) and isinstance(c.args[-1].value, str) \
                and c.args[-1].value.startswith("/"):
            vals = [_OUTSIDE]  # a literal path outside the repository: known, holds no tracked file
        if len(vals) != 1 or fn is not None or id(stmt) not in body_stmt or id(c) in in_class:
            dynamic = True
        if vals:
            ops.append((pos, c.func.attr, index, vals, fn))
    return {"ops": sorted(ops, key=lambda o: o[0]), "dynamic": dynamic, "defs": defs, "calls": calls}


_ZIP, _STD, _DYNLOAD, _SITE = "<zip>", "<stdlib>", "<lib-dynload>", "<site-packages>"


def search_order(edits: dict, pos, fn, here: str, in_package: bool, run_at=None) -> list[tuple]:
    """The entries an import at `pos` searches, as (directory, ahead_of_stdlib) pairs.

    The path starts as a script's does: its own directory, the standard library (zip, lib,
    lib-dynload) and site-packages; `insert(i, d)` uses list semantics on that layout, so
    `insert(1)` lands ahead of the standard library while `insert(-1)`, `insert(999)` and
    `append` land behind it. A module-level import sees the module-level edits above it (an
    earlier statement on the same line included). An import inside function `fn` runs after the
    module has loaded (or, given `run_at`, when module code first calls it): it sees the
    module-level edits before then and the edits above it in the same function; edits in other
    functions are not assumed to have run."""
    if run_at is None:
        run_at = pos if fn is None else END
    path: list = [_SCRIPT, _ZIP, _STD, _DYNLOAD, _SITE]
    ops = edits.get("ops", [])
    ran = [o for o in ops if o[4] is None and o[0] < run_at]  # module code runs first
    if fn is not None:
        ran += [o for o in ops if o[4] == fn and o[0] < pos]
    for opos, kind, index, dirs, ofn in ran:
        for d in dirs:
            if kind == "append":
                path.append(d)
            else:
                path.insert(index, d)  # list.insert clamps and counts negatives from the end
    std = path.index(_STD)
    out = []
    for i, d in enumerate(path):
        if d == _SCRIPT:
            if not in_package:
                out.append((here, i < std))
        elif d not in (_ZIP, _STD, _DYNLOAD, _SITE):
            out.append((d, i < std))
    return out + [("", False), ("src", False)]


def import_is_dynamic(edits: dict, fn, run_known: bool = False, maybe_loaded: bool = False) -> bool:
    """Whether static analysis cannot be sure of the search path for an import in `fn`: the file
    edits sys.path in a way that cannot be placed, `fn` (whose first call is not known) is
    defined before a module-level edit, so it may run before or after it, or (`maybe_loaded`) an
    import that may not run would load the name earlier while the file edits sys.path."""
    if edits.get("dynamic") or (maybe_loaded and edits.get("ops")):
        return True
    if fn is None or run_known:
        return False
    born = edits.get("defs", {}).get(fn, (0, 0))
    return any(o[4] is None and o[0] > born for o in edits.get("ops", []))


def find_module(dotted: str, order, files: set, dirs: set) -> str | None:
    """The file `import dotted` loads under `order`, or None if no tracked file is it."""
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return None
    if parts[0] in FIXED:
        return None
    std = parts[0] in STDLIB
    entries = [d for d, ahead in order if ahead or not std]

    def j(*a):
        return pp.join(*[x for x in a if x]) if any(a) else ""

    def find(portions: list, rest: list) -> str | None:
        """CPython's PathFinder over `portions` (a package's __path__): the first portion holding
        a regular package or module wins; directories without __init__.py only count, together
        as one namespace package, when no portion does."""
        name, spaces = rest[0], []
        for d in portions:
            base = j(d, name)
            if f"{base}/__init__.py" in files:
                return f"{base}/__init__.py" if len(rest) == 1 else find([base], rest[1:])
            if f"{base}.py" in files:
                return f"{base}.py" if len(rest) == 1 else None
            if base in dirs:
                spaces.append(base)
        return find(spaces, rest[1:]) if spaces and len(rest) > 1 else None

    return find(entries, parts)


def all_dirs(files) -> set:
    """Every directory that holds a tracked file, at any depth."""
    out = set()
    for f in files:
        d = pp.dirname(f)
        while d and d not in out:
            out.add(d)
            d = pp.dirname(d)
    return out
