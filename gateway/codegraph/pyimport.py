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
    "_collections_abc", "_sitebuiltins", "_distutils_hack", "zipimport", "importlib", "runpy",
    "__hello__", "__phello__", "_frozen_importlib", "_frozen_importlib_external"})
_STATIC_INDEX = (0, 1)  # insert indexes whose place is the same in every interpreter layout
_SAFE_READS = frozenset({"print", "len", "list", "tuple", "set", "sorted", "str", "repr", "any", "all",
                         "enumerate", "iter", "frozenset", "reversed"})
_SCRIPT = "<script>"
END = (1 << 30, 0)  # a position after every statement
_OUTSIDE = "<outside the repository>"
_OBJECT = "<path object>"  # an entry the import system skips, though it holds a place in the list


def _path_values(node, rel: str, env: dict, files: set = frozenset(), dirs: set = frozenset(),
                 complete: bool = False) -> set:
    """Repo-relative paths a simple path expression evaluates to (empty when unknown):
    ``__file__``, ``Path(...)``, ``.resolve()``/``.absolute()``, ``.parent``, ``.parents[N]``,
    ``/ 'literal'``, ``str()``/``os.fspath()``, ``os.path.dirname/join/abspath/realpath``,
    assigned names and ``a if c else b`` (one arm when `c` tests a known path, else both, unknown
    when either is). A value leaving the repository is `_OUTSIDE` (known, holds no tracked file)."""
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
        if v.startswith(_OUTSIDE):
            out.add(_OUTSIDE)
            continue
        v = pp.normpath(v) if v else ""
        v = "" if v == "." else v
        out.add(_OUTSIDE if v == ".." or v.startswith("../") or v.startswith("/") else v)
    return out


def _up(v: str) -> str:
    """The parent directory of a repo-relative path; above the root it leaves the repository."""
    if v.startswith(_OUTSIDE):
        return _OUTSIDE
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


_PATH_MAKERS = frozenset({"Path", "PurePath", "PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath"})
_STR_MAKERS = frozenset({"str", "fspath", "dirname", "join", "abspath", "realpath", "normpath", "fsdecode",
                         "expanduser", "getcwd"})


def _entry_kind(expr, assigns: list, depth: int = 0, memo: dict | None = None) -> str:
    """Whether a `sys.path` entry is a string ("str"), a path object the import system skips
    ("object") or unknown ("?"). A name is what every assignment of it gives (each name worked
    out once; a name that depends on itself is unknown)."""
    memo = {} if memo is None else memo
    if depth > 20:
        return "?"
    if isinstance(expr, ast.Constant):
        return "str" if isinstance(expr.value, str) else "object"
    if isinstance(expr, (ast.JoinedStr,)):
        return "str"
    if isinstance(expr, ast.BinOp):
        if isinstance(expr.op, ast.Div):
            return "object"
        if isinstance(expr.op, (ast.Add, ast.Mod)):
            return "str"
    if isinstance(expr, ast.Attribute) and expr.attr in ("parent", "parents"):
        return "object"
    if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Attribute) and expr.value.attr == "parents":
        return "object"
    if isinstance(expr, ast.Call):
        f = expr.func
        name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
        if name in _STR_MAKERS:
            return "str"
        if name in _PATH_MAKERS or name in ("resolve", "absolute", "joinpath", "with_name", "with_suffix"):
            return "object"
        if name == "as_posix":
            return "str"
        return "?"
    if isinstance(expr, ast.IfExp):
        a = _entry_kind(expr.body, assigns, depth + 1, memo)
        b = _entry_kind(expr.orelse, assigns, depth + 1, memo)
        return a if a == b else "?"
    if isinstance(expr, ast.Name):
        if expr.id not in memo:
            memo[expr.id] = "?"  # while it is being worked out
            kinds = {_entry_kind(v, assigns, depth + 1, memo) for _, name, v, _, _ in assigns
                     if name == expr.id and not (isinstance(v, ast.Name) and v.id == expr.id)}
            memo[expr.id] = kinds.pop() if len(kinds) == 1 else "?"
        return memo[expr.id]
    return "?"


def _is_path_edit(c, names: set = frozenset({"sys"})) -> bool:
    return (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
            and c.func.attr in ("insert", "append") and _is_sys_path(c.func.value, names))


def _other_path_change(tree, names: set, parent: dict) -> bool:
    """Whether the file can change the search path other than by `sys.path.insert/append`:
    assignment, slicing, `del`, `extend`/`remove`/`pop`, an alias of `sys` or `sys.path`, passing
    either to unknown code, `from sys import path` or `site.addsitedir`. Plain reads do not count."""
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == "sys" and any(a.name in ("path", "*") for a in n.names):
            return True
        if isinstance(n, ast.ImportFrom) and n.module == "site":
            return True
        if isinstance(n, ast.Call) and (isinstance(n.func, ast.Attribute) and n.func.attr == "addsitedir"
                                        or isinstance(n.func, ast.Name) and n.func.id == "addsitedir"):
            return True
        if isinstance(n, ast.Name) and n.id in names and isinstance(n.ctx, ast.Load):
            up = parent.get(id(n))
            if not (isinstance(up, ast.Attribute) and up.value is n):
                return True  # `s = sys` or `sys` handed to other code
            continue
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
    if v == _OUTSIDE:
        return None  # outside the repository: not decidable from its files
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


_ENDS = (ast.Return, ast.Raise, ast.Continue, ast.Break)


def _reached(body: list) -> list:
    """The statements of `body` control can reach: up to the first `return`, `raise`,
    `continue` or `break`, which ends it."""
    out = []
    for st in body:
        out.append(st)
        if isinstance(st, _ENDS):
            break
    return out


def always_run(tree) -> set:
    """ids of the statements that run whenever their scope (module, function or class body) runs:
    not under `if`, a loop, `match`, `try` or an `except` (an earlier statement of a `try` body
    may raise), not after a `return` or `raise`, and in a `with` only its first statement (a
    context manager such as `contextlib.suppress` may swallow an exception and skip the rest)."""
    runs: set = set()
    stack = [tree]
    while stack:
        x = stack.pop()
        if isinstance(x, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)) or (
                isinstance(x, ast.ClassDef) and id(x) in runs):
            # a function body runs whenever the function does; a class body only when its class
            # statement surely runs
            runs.update(id(st) for st in _reached(x.body))
            stack.extend(x.body)
            continue
        if isinstance(x, (ast.With, ast.AsyncWith)) and id(x) in runs and x.body:
            runs.add(id(x.body[0]))
        stack.extend(c for c in ast.iter_child_nodes(x) if isinstance(c, ast.stmt))
    return runs


def _generators(tree) -> set:
    """ids of the functions whose body holds `yield`: calling one only builds a generator."""
    out = set()
    for d in ast.walk(tree):
        if not isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        todo = list(ast.iter_child_nodes(d))
        while todo:
            n = todo.pop()
            if isinstance(n, (ast.Yield, ast.YieldFrom)):
                out.add(id(d))
                break
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                todo.extend(ast.iter_child_nodes(n))
    return out


def first_calls(tree, fn_of: dict, unknown: set | None = None) -> dict:
    """id of a top-level function -> position where module code first runs it for certain: a
    direct call (or decorator use) in a statement that always runs at module level or in a class
    body, or such a call inside another function module code runs for certain. A function named
    any other way (a call under a condition, in a nested function, a lambda or an `and`/`or`/`if`
    expression, an alias, a callback) may run at another time: it is left out and, when `unknown`
    is given, added to it."""
    by_name = {d.name: id(d) for d in tree.body if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef))}
    runs = always_run(tree)
    parent: dict = {}
    for n in ast.walk(tree):
        for c in ast.iter_child_nodes(n):
            parent[id(c)] = n
    top = {id(d) for d in tree.body if isinstance(d, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def certain(ref) -> tuple | None:
        """(owner, position) when `ref` is a sure call: owner None for module code."""
        n, call = ref, None
        up = parent.get(id(n))
        if isinstance(up, ast.Call) and up.func is n:
            call = up
        elif not (isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                  and n in up.decorator_list):
            return None
        x = call or n
        while True:  # up to the statement, through no branch or deferred scope
            up = parent.get(id(x))
            if up is None or isinstance(up, (ast.BoolOp, ast.IfExp, ast.Lambda, ast.comprehension,
                                             ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                return None
            if isinstance(up, ast.stmt):
                stmt = up if not (isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                                  and x not in up.body) else up
                break
            x = up
        if id(stmt) not in runs:
            return None
        owner = fn_of.get(id(stmt))
        holder = stmt
        while id(holder) in parent and not isinstance(parent[id(holder)], ast.Module) and owner is None:
            holder = parent[id(holder)]
            if isinstance(holder, ast.ClassDef) and id(holder) not in runs:
                return None  # a class body under a condition
        if owner is not None and owner not in top:
            return None  # inside a nested function or lambda: runs whenever that does
        return owner, (n.lineno, n.col_offset)

    out: dict = {}
    inner: dict = {}
    unsure = top & _generators(tree)
    unsure.update(id(d) for d in tree.body if isinstance(d, ast.AsyncFunctionDef))
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in by_name):
            continue
        fid, hit = by_name[n.id], certain(n)
        if hit is None:
            unsure.add(fid)
        elif hit[0] is None:
            out[fid] = min(out.get(fid, hit[1]), hit[1])
        else:
            inner.setdefault(hit[0], set()).add(fid)
    # a function called for certain from another one first runs when that one first does; a
    # function called from one whose run is unsure is unsure as well
    changed = True
    while changed:
        changed = False
        for caller, callees in inner.items():
            for fid in callees:
                if caller in unsure and fid not in unsure:
                    unsure.add(fid)
                    changed = True
                elif caller in out and out[caller] < out.get(fid, END):
                    out[fid] = out[caller]
                    changed = True
    for fid in unsure:
        out.pop(fid, None)
    if unknown is not None:
        unknown.update(unsure)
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
    unknown: set = set()
    calls = first_calls(tree, fn_of, unknown)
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
    for n in ast.walk(tree):  # `case ... as d`, `case [d]`, `case {**d}`
        if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name:
            rebound.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            rebound.add(n.rest)
    imported = {a.asname or a.name.split(".")[0] for n in ast.walk(tree)
                if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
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
    rebound |= imported & {a[1] for a in assigns}  # `D = LIB` and `from cfg import D`

    def env_at(pos, fn) -> tuple:
        """(names -> values, names whose value depends on a branch) as an edit at `pos` sees them."""
        module_until = pos if fn is None else calls.get(fn, END)
        env: dict = {}
        unsure: set = set()
        visible = [a for a in assigns if a[3] is None and a[0] < module_until]
        if fn is not None:
            visible.extend(a for a in assigns if a[3] == fn and a[0] < pos)
        for _, name, value, _, conditional in visible:
            try:
                got = _path_values(value, rel, env, files, dirs, complete)
            except RecursionError:
                got = set()
            unsure |= rebound
            tainted = any(isinstance(x, ast.Name) and x.id in unsure for x in ast.walk(value))
            if conditional:  # may or may not have run
                env[name] = set(env.get(name, ())) | got
                unsure.add(name)
            else:
                env[name] = got
                if tainted:  # `E = D` with D unsure is just as unsure
                    unsure.add(name)
                else:
                    unsure.discard(name)
        return env, unsure | rebound

    parent = parent_of
    ops, uncertain = [], []
    opaque = _other_path_change(tree, names, parent)
    for c in ast.walk(tree):
        if not _is_path_edit(c, names):
            continue
        pos, fn = (c.lineno, c.col_offset), fn_of.get(id(c))
        dynamic = False
        if c.func.attr == "insert":
            if len(c.args) != 2:
                uncertain.append((pos, fn))
                continue
            i = c.args[0]
            if isinstance(i, ast.UnaryOp) and isinstance(i.op, ast.USub) \
                    and isinstance(i.operand, ast.Constant) and isinstance(i.operand.value, int):
                index = -i.operand.value
            elif isinstance(i, ast.Constant) and isinstance(i.value, int):
                index = i.value
            else:
                uncertain.append((pos, fn))
                continue
            if index not in _STATIC_INDEX:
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
        if not (isinstance(stmt, ast.Expr) and stmt.value is c):
            dynamic = True  # inside `x and ...`, `... if c else ...` or another expression
        kind = _entry_kind(c.args[-1], assigns)
        if kind == "object":
            vals = [_OBJECT]  # a Path object: never searched, but later indexes count it
        elif kind != "str":
            dynamic = True
        if not vals and isinstance(c.args[-1], ast.Constant) and isinstance(c.args[-1].value, str) \
                and c.args[-1].value.startswith("/"):
            vals = [_OUTSIDE]  # a literal path outside the repository: known, holds no tracked file
        if len(vals) != 1 or fn is not None or id(stmt) not in body_stmt or id(c) in in_class:
            dynamic = True
        if dynamic:
            uncertain.append((pos, fn))
        if vals:
            ops.append((pos, c.func.attr, index, vals, fn))
    return {"ops": sorted(ops, key=lambda o: o[0]), "dynamic": opaque or bool(uncertain), "opaque": opaque,
            "uncertain": uncertain, "defs": defs, "calls": calls, "unknown": unknown}


_ZIP, _STD, _DYNLOAD, _SITE = "<zip>", "<stdlib>", "<lib-dynload>", "<site-packages>"


def search_order(edits: dict, pos, fn, here: str, in_package: bool, run_at=None,
                 *, possible_index: bool = False) -> list[tuple]:
    """The entries an import at `pos` searches, as (directory, ahead_of_stdlib) pairs.

    The path starts as a script's does: its own directory, the standard library (zip, lib,
    lib-dynload) and site-packages; `insert(i, d)` uses list semantics on that layout, so
    `insert(1)` lands ahead of the standard library while `insert(-1)`, `insert(999)` and
    `append` land behind it. A module-level import sees the module-level edits above it (an
    earlier statement on the same line included). An import inside function `fn` runs after the
    module has loaded (or, given `run_at`, when module code first calls it): it sees the
    module-level edits before then and the edits above it in the same function; edits in other
    functions are not assumed to have run. With `possible_index`, also allow a directory
    inserted at a variable index to shadow the standard library."""
    if run_at is None:
        run_at = pos if fn is None else END
    path: list = [_SCRIPT, _ZIP, _STD, _DYNLOAD, _SITE]
    ops = edits.get("ops", [])
    ran = [o for o in ops if o[4] is None and o[0] < run_at]  # module code runs first
    if fn is not None:
        ran += [o for o in ops if o[4] == fn and o[0] < pos]
    possible = set()
    for opos, kind, index, dirs, ofn in ran:
        for d in dirs:
            if kind == "append":
                path.append(d)
            else:
                path.insert(index, d)  # list.insert clamps and counts negatives from the end
                if possible_index and index not in _STATIC_INDEX:
                    possible.add(d)
    std = path.index(_STD)
    out = []
    for i, d in enumerate(path):
        if d == _SCRIPT:
            if not in_package:
                out.append((here, i < std))
        elif d not in (_ZIP, _STD, _DYNLOAD, _SITE):
            out.append((d, i < std or d in possible))
    return out + [("", False), ("src", False)]


def package_binds(tree) -> tuple:
    """(names, maybe) a package's `__init__.py` binds at top level by assignment, def, class or an
    import that is not of its own submodule, so that `from pkg import name` gets that object from
    the package, as CPython does, not the submodule `pkg/name.py`. Branches are followed: an
    `if` on a constant takes its side, any other branch binds its names only possibly (`maybe`)."""
    names: set = set()
    maybe: set = set()

    def targets(nodes) -> list:
        out, todo = [], list(nodes)
        while todo:  # names only: `obj.f = 1` and `d[f] = 1` bind no attribute f
            t = todo.pop()
            if isinstance(t, ast.Name):
                out.append(t.id)
            elif isinstance(t, (ast.Tuple, ast.List)):
                todo.extend(t.elts)
            elif isinstance(t, ast.Starred):
                todo.append(t.value)
        return out

    def visit(body, sure: bool) -> None:
        def bind(found):
            (names if sure else maybe).update(found)
            if sure:
                maybe.difference_update(found)
        for st in body:
            # `if (sub := 1):`, `x = (sub := 1)`: a walrus in the statement's own expressions
            walrus, todo = [], [c for c in ast.iter_child_nodes(st) if isinstance(c, ast.expr)]
            while todo:
                e = todo.pop()
                if isinstance(e, ast.NamedExpr) and isinstance(e.target, ast.Name):
                    walrus.append(e.target.id)
                if not isinstance(e, ast.Lambda):
                    todo.extend(c for c in ast.iter_child_nodes(e) if isinstance(c, ast.expr))
            if walrus:
                bind(walrus)
            if isinstance(st, (ast.With, ast.AsyncWith)):
                bind(targets([i.optional_vars for i in st.items if i.optional_vars is not None]))
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bind([st.name])
            elif isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if isinstance(st, ast.AnnAssign) and st.value is None:
                    continue  # `f: object` alone binds nothing
                bind(targets(st.targets if isinstance(st, ast.Assign) else [st.target]))
            elif isinstance(st, ast.Delete):  # `del f` unbinds it again
                for t in targets(st.targets):
                    if sure:
                        names.discard(t)
                        maybe.discard(t)
                    elif t in names:
                        maybe.add(t)  # possibly unbound again
            elif isinstance(st, ast.Import):
                bind([a.asname or a.name.split(".")[0] for a in st.names])
            elif isinstance(st, ast.ImportFrom):
                own = st.level == 1 and not st.module  # `from . import sub` binds the submodule
                bind([a.asname or a.name for a in st.names
                      if a.name != "*" and not (own and (a.asname or a.name) == a.name)])
            elif isinstance(st, ast.If) and isinstance(st.test, ast.Constant):
                visit(st.body if st.test.value else st.orelse, sure)
                continue
            elif isinstance(st, (ast.With, ast.AsyncWith)):
                visit(st.body, sure)
            elif isinstance(st, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                if isinstance(st, (ast.For, ast.AsyncFor)):
                    bind_maybe = targets([st.target])  # bound only when the loop runs at all
                    maybe.update(n for n in bind_maybe if n not in names)
                visit(st.body, False)
                visit(st.orelse, False)
            elif isinstance(st, (ast.Try, getattr(ast, "TryStar", ast.Try))):
                for part in (st.body, *[h.body for h in st.handlers], st.orelse):
                    visit(part, False)
                for h in st.handlers:  # `except E as sub`: bound, then deleted at the end
                    if h.name and h.name in names:
                        maybe.add(h.name)
                visit(st.finalbody, sure)
            elif isinstance(st, getattr(ast, "Match", ())):
                for case in st.cases:
                    caught = [n.name for n in ast.walk(case.pattern)
                              if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name]
                    caught += [n.rest for n in ast.walk(case.pattern) if isinstance(n, ast.MatchMapping) and n.rest]
                    maybe.update(c for c in caught if c not in names)  # `case sub:` when it matches
                    visit(case.body, False)

    visit(tree.body if tree is not None else [], True)
    names.difference_update(maybe)
    return frozenset(names), frozenset(maybe)


def import_loads(tree) -> dict:
    """Top-level name -> [(position, function, maybe)] of every absolute import of it: where it may
    first enter `sys.modules`. `maybe` when the import may not run (see `always_run`)."""
    fn_of, runs = _function_of(tree), always_run(tree)
    loads: dict = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)) and not getattr(n, "level", 0):
            for name in ([a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]):
                if name:
                    loads.setdefault(name.split(".")[0], []).append(
                        ((n.lineno, n.col_offset), fn_of.get(id(n)), id(n) not in runs))
    return loads


def load_point(edits: dict, loads: dict, pos, fn, dotted: str) -> tuple:
    """(position, function, run_at, run known, maybe loaded, reused) the search for `dotted`
    imported at `pos` in `fn` happens at, for `search_order` and `import_is_dynamic`.

    sys.modules: the first load of the top-level name that surely ran earlier wins (module code
    before this point, a function module code surely called before it, or an earlier import in
    the same function), and its submodules come from there; `reused` is then (that load's time,
    this import's time). `maybe loaded`: an import that may not have run (a branch, or a
    function whose calls are unsure) could have loaded it earlier."""
    first, unknown = edits.get("calls", {}), edits.get("unknown", set())
    known = fn is None or fn in first
    run_at = first.get(fn, END) if fn is not None else pos
    best, maybe = None, None
    for p, f, cond in loads.get(dotted.split(".")[0], ()):
        if p == pos and f == fn:
            continue  # this import itself
        if f is None:
            t = p if p < run_at else None
        elif f == fn:
            t = (run_at if fn is not None else p) if p < pos else None
        elif f in unknown:
            born = edits["defs"][f]
            t, cond = (born if born < run_at else None), True
        else:
            t = first.get(f)
            t = t if t is not None and t < run_at else None
        if t is None:
            continue
        if cond:
            maybe = (t, p) if maybe is None else min(maybe, (t, p))
        elif best is None or (t, p) < best[0]:
            best = ((t, p), p, f)
    unsure = maybe is not None and (best is None or maybe < best[0])
    if best is None:
        return (pos, fn, run_at, known, unsure, None)
    (t, _), p, f = best
    unsure = unsure or (fn in unknown and edits["defs"][fn] < t)
    return (p, f, first.get(f, END) if f is not None else p, f is None or f in first, unsure,
            (t, run_at if fn is not None else pos))


def import_is_dynamic(edits: dict, fn, run_known: bool = False, maybe_loaded: bool = False,
                      reused: tuple | None = None, run_at=END) -> bool:
    """Whether static analysis cannot be sure of the search path for an import in `fn`: the file
    edits sys.path in a way that cannot be placed, `fn` (whose first call is not known) is
    defined before a module-level edit, so it may run before or after it, or (`maybe_loaded`) an
    import that may not run would load the name earlier while the file edits sys.path, or
    (`reused`, the (load, use) times of a module loaded earlier) the path changed in between, which
    a namespace package's search path follows."""
    if edits.get("opaque") or (maybe_loaded and edits.get("ops")):
        return True
    until = reused[1] if reused is not None else run_at
    for pos, owner in edits.get("uncertain", ()):
        if fn is not None:
            return True
        if owner is not None:
            pos = edits["calls"].get(owner, edits["defs"][owner])
        if pos < until:
            return True
    if reused is not None and any(o[4] is None and reused[0] < o[0] < reused[1] for o in edits.get("ops", [])):
        return True
    if fn is None or run_known:
        return False
    born = edits.get("defs", {}).get(fn, (0, 0))
    return any(o[4] is None and o[0] > born for o in edits.get("ops", []))


def find_module(dotted: str, order, files: set, dirs: set, later=None) -> str | None:
    """The file `import dotted` loads under `order`, or None if no tracked file is it. `later` is
    the search path at the import itself when the top-level name was loaded earlier under
    `order`: a namespace package recomputes its portions from the current path, a regular
    package keeps its directory."""
    parts = [p for p in dotted.split(".") if p]
    if not parts:
        return None
    if parts[0] in FIXED:
        return None
    std = parts[0] in STDLIB
    entries = [d for d, ahead in order if ahead or not std]

    def j(*a):
        return pp.join(*[x for x in a if x]) if any(a) else ""

    def namespace(where: list) -> bool:
        for d in where:
            base = j(d, parts[0])
            if f"{base}/__init__.py" in files or f"{base}.py" in files:
                return False
        return any(j(d, parts[0]) in dirs for d in where)

    if later is not None and len(parts) > 1 and namespace(entries):
        now = [d for d, ahead in later if ahead or not std]
        if namespace(now):
            entries = now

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
