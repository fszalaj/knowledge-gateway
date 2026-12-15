"""Where CPython would find a Python import, decided statically from the repository's files.

Scripts start with their directory on sys.path. Package module runs start with the
repository root. Straight-line path edits and prior imports adjust that order.
Directories without __init__.py contribute namespace portions unless a regular
package or module wins the search.

Pure stdlib, so the graph builder and CI validators can share the exact rules.
"""
from __future__ import annotations

import _imp
import ast
import posixpath as pp
import sys

STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
# Built into the interpreter or loaded before any script runs: no sys.path entry can shadow them.
FIXED = frozenset(sys.builtin_module_names) | frozenset(n for n in STDLIB if _imp.is_frozen(n)) | frozenset({
    "abc", "codecs", "encodings", "genericpath", "io", "ntpath", "os", "posixpath", "site", "stat",
    "_collections_abc", "_sitebuiltins", "_distutils_hack", "zipimport",
    "__hello__", "__phello__", "_frozen_importlib", "_frozen_importlib_external"})
_SHADOWABLE_STDLIB = STDLIB - FIXED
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


def _other_path_change(tree, names: set, parent: dict):
    """Nodes that can change the search path other than by `sys.path.insert/append`:
    assignment, slicing, `del`, `extend`/`remove`/`pop`, an alias of `sys` or `sys.path`, passing
    either to unknown code, `from sys import path` or `site.addsitedir`. Plain reads do not count."""
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module == "sys" and any(a.name in ("path", "*") for a in n.names):
            yield n
        if isinstance(n, ast.ImportFrom) and n.module == "site":
            yield n
        if isinstance(n, ast.Call) and (isinstance(n.func, ast.Attribute) and n.func.attr == "addsitedir"
                                        or isinstance(n.func, ast.Name) and n.func.id == "addsitedir"):
            yield n
        if isinstance(n, ast.Name) and n.id in names and isinstance(n.ctx, ast.Load):
            up = parent.get(id(n))
            if not (isinstance(up, ast.Attribute) and up.value is n):
                yield n  # `s = sys` or `sys` handed to other code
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
        yield n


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
        body = set()
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = {id(st) for st in n.body}
        elif isinstance(n, ast.Lambda):
            body = {id(n.body)}
        for c in ast.iter_child_nodes(n):
            inner = id(n) if id(c) in body else fn
            if inner is not None:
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


_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCS, ast.Lambda, ast.ClassDef)
_BARRIERS = (ast.Return, ast.Raise, ast.Break, ast.Continue, ast.With, ast.AsyncWith,
             ast.Try, getattr(ast, "TryStar", ast.Try))


def _pos(node) -> tuple:
    return node.lineno, node.col_offset


def _in_scope(node):
    """Walk a statement without entering another lexical scope's body."""
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, _SCOPES):
            stack.extend(ast.iter_child_nodes(n))


def _straight(body):
    for st in body:
        yield st
        if any(isinstance(n, _BARRIERS) for n in _in_scope(st)):
            break


def always_run(tree) -> set:
    """Straight-line statements, relative to their module or function entry."""
    return {id(st) for scope in ast.walk(tree) if isinstance(scope, (ast.Module, *_FUNCS))
            for st in _straight(scope.body)}


def _bindings(node) -> set:
    if isinstance(node, ast.Name):
        return {node.id} if isinstance(node.ctx, (ast.Store, ast.Del)) else set()
    if isinstance(node, (*_FUNCS, ast.ClassDef)):
        return {node.name}
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return {a.asname or a.name.split(".")[0] for a in node.names}
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return {node.name} if node.name else set()
    if isinstance(node, ast.MatchMapping):
        return {node.rest} if node.rest else set()
    return set()


def _direct_call(st):
    if isinstance(st, (ast.Expr, ast.Assign, ast.Return)):
        return st.value if isinstance(st.value, ast.Call) else None
    return None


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


def first_calls(tree, fn_of: dict, unknown: set | None = None, *,
                possible: dict | None = None, hints: dict | None = None) -> dict:
    """First direct calls proven by statement order and an unrebound function name."""
    runs = always_run(tree)
    scope_binds: dict = {}
    functions: dict = {}
    names: dict = {}
    parents: dict = {}
    generators = _generators(tree)
    for n in ast.walk(tree):
        owner = fn_of.get(id(n))
        for name in _bindings(n):
            scope_binds.setdefault(owner, {}).setdefault(name, []).append(n)
        if isinstance(n, _FUNCS):
            functions[id(n)] = n
            args = n.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
                if arg is not None:
                    scope_binds.setdefault(id(n), {}).setdefault(arg.arg, []).append(arg)
            names.setdefault(n.name, []).append(id(n))
        for c in ast.iter_child_nodes(n):
            parents[id(c)] = n
    top = {n.name: id(n) for n in tree.body if isinstance(n, ast.FunctionDef)
           and not n.decorator_list and id(n) not in generators
           and scope_binds[None][n.name] == [n]}
    global_writes = {name for n in ast.walk(tree) if isinstance(n, ast.Global) for name in n.names}
    for name in global_writes:
        top.pop(name, None)
    all_calls, direct = {}, {}
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        owner = fn_of.get(id(n))
        all_calls.setdefault(owner, []).append(n)
        st = parents.get(id(n))
        if (id(st) in runs and _direct_call(st) is n and isinstance(n.func, ast.Name)
                and n.func.id in top and (owner is None or n.func.id not in scope_binds.get(owner, {}))):
            direct[id(n)] = top[n.func.id]

    first, maybe = {}, {}
    queue = [(None, END, False)]
    for owner, entry, uncertain in queue:
        for call in all_calls.get(owner, ()):
            at = _pos(call) if owner is None else entry
            if id(call) in direct:
                fid = direct[id(call)]
                if _pos(functions[fid]) < at:
                    times = maybe if uncertain else first
                    if at < times.get(fid, END):
                        times[fid] = at
                        queue.append((fid, at, uncertain))
            func = call.func
            if isinstance(func, ast.Lambda) and at < maybe.get(id(func), END):
                maybe[id(func)] = at
                queue.append((id(func), at, True))
            name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else None)
            for fid in names.get(name, ()):
                if _pos(functions[fid]) < at < maybe.get(fid, END):
                    maybe[fid] = at
                    if id(call) not in direct or direct[id(call)] != fid:
                        queue.append((fid, at, True))
        if owner in functions:
            for n in functions[owner].body:
                if isinstance(n, _FUNCS) and entry < maybe.get(id(n), END):
                    maybe[id(n)] = entry
                    queue.append((id(n), entry, True))

    # A reference can escape as a callback or appear in an unevaluated expression.
    for n in ast.walk(tree):
        if not isinstance(n, ast.Name) or not isinstance(n.ctx, ast.Load):
            continue
        owner = fn_of.get(id(n))
        at = _pos(n) if owner is None else min(first.get(owner, END), maybe.get(owner, END))
        for fid in names.get(n.id, ()):
            if _pos(functions[fid]) < at < maybe.get(fid, END):
                maybe[fid] = at

    # Escaping values can suggest a search order without proving that the body ran.
    hints = {} if hints is None else hints
    escaped = {}
    for st in tree.body:
        call = _direct_call(st)
        if call is not None:
            refs = [call.func, *call.args, *(k.value for k in call.keywords)]
            for ref in refs:
                if isinstance(ref, ast.Name) and ref.id in escaped:
                    fid = escaped[ref.id]
                    hints.setdefault(fid, _pos(call))
                    maybe[fid] = min(maybe.get(fid, END), _pos(call))
        if isinstance(st, ast.Assign):
            value = st.value
            fid = None
            if isinstance(value, ast.Name) and len(names.get(value.id, ())) == 1:
                fid = names[value.id][0]
            elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                candidates = names.get(value.func.id, ())
                if len(candidates) == 1 and candidates[0] in generators:
                    fid = candidates[0]
            for target in st.targets:
                if isinstance(target, ast.Name):
                    escaped.pop(target.id, None)
                    if fid is not None:
                        escaped[target.id] = fid
    for fid, when in list(first.items()):
        if maybe.get(fid, END) < when:
            del first[fid]
    if unknown is not None:
        unknown.update(functions.keys() - first.keys())
    if possible is not None:
        possible.update(maybe)
    return first


def sys_path_ops(tree, rel: str, files: set = frozenset(), dirs: set = frozenset(),
                 complete: bool = False) -> dict:
    """Record definite and possible search-path changes with their execution positions."""
    fn_of = _function_of(tree)
    in_class = _class_owned(tree)
    parent_of: dict = {}
    for n in ast.walk(tree):
        for c in ast.iter_child_nodes(n):
            parent_of[id(c)] = n
    names = _sys_names(tree)
    possible, hints = {}, {}
    calls = first_calls(tree, fn_of, possible=possible, hints=hints)
    body_stmt = always_run(tree)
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
    opaque = [(_pos(n), fn_of.get(id(n))) for n in _other_path_change(tree, names, parent)]
    resets = [(_pos(n), None) for n in ast.walk(tree)
              if _modules_write(n, names, parent)]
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
            if index != 0:
                dynamic = True  # its place depends on how many entries this interpreter starts with
        elif len(c.args) == 1:
            index = None
        else:
            uncertain.append((pos, fn))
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
        if (c.keywords or len(vals) != 1 or id(stmt) not in body_stmt or id(c) in in_class
                or fn is not None and fn not in calls):
            dynamic = True
        if dynamic:
            uncertain.append((pos, fn))
        if vals:
            ops.append((pos, c.func.attr, index, vals, fn))
    return {"ops": sorted(ops, key=lambda o: o[0]), "dynamic": bool(opaque or uncertain or resets),
            "uncertain": uncertain + opaque, "resets": resets, "calls": calls,
            "possible": possible, "hints": hints}


_ZIP, _STD, _DYNLOAD, _SITE = "<zip>", "<stdlib>", "<lib-dynload>", "<site-packages>"


def _modules_write(n, names, parent):
    if not (isinstance(n, ast.Attribute) and n.attr == "modules"
            and isinstance(n.value, ast.Name) and n.value.id in names):
        return False
    if isinstance(n.ctx, (ast.Store, ast.Del)):
        return True
    up = parent.get(id(n))
    if isinstance(up, ast.Subscript):
        return isinstance(up.ctx, (ast.Store, ast.Del))
    if isinstance(up, ast.Attribute):
        return up.attr not in ("get", "keys", "items", "values", "copy", "__contains__")
    return not isinstance(up, ast.Compare)


def _before(edits, p, owner, pos, fn, run_at, *, possible=False):
    if owner == fn:
        return p < pos
    if owner is None:
        return p < run_at
    entry = edits["calls"].get(owner, END)
    if possible:
        entry = min(entry, edits["possible"].get(owner, END))
    return entry < run_at


def search_order(edits: dict, pos, fn, here: str, in_package: bool, run_at=None,
                 *, possible_index: bool = False) -> list[tuple]:
    """Repository entries on sys.path, with their position relative to the stdlib."""
    if run_at is None:
        run_at = pos if fn is None else END
    path = [_SCRIPT, _ZIP, _STD, _DYNLOAD, _SITE]
    ran = [op for op in edits.get("ops", ()) if _before(edits, op[0], op[4], pos, fn, run_at)]
    ran.sort(key=lambda op: (op[0] if op[4] is None else edits["calls"].get(op[4], run_at), op[0]))
    possible = set()
    for _, kind, index, dirs, _ in ran:
        for d in dirs:
            if kind == "append":
                path.append(d)
            else:
                path.insert(index, d)
                if possible_index and index != 0:
                    possible.add(d)
    std = path.index(_STD)
    out = [(("" if in_package else here) if d == _SCRIPT else d, i < std or d in possible)
           for i, d in enumerate(path) if d not in (_ZIP, _STD, _DYNLOAD, _SITE)]
    return out + [("", False), ("src", False)]


def package_binds(tree) -> tuple:
    """Certain attributes and names whose binding may differ at run time."""
    if tree is None:
        return frozenset(), frozenset()
    names, maybe, own = set(), set(), set()
    runs = always_run(tree)
    for st in tree.body:
        plain = id(st) in runs
        if isinstance(st, ast.ImportFrom) and st.level == 1 and not st.module:
            submodules = {a.name for a in st.names if a.name != "*"}
            maybe.update(submodules & (names | own))
            (own if plain else maybe).update(submodules)
            nodes = [(st, _bindings(st) - submodules)]
        else:
            nodes = [(n, _bindings(n)) for n in _in_scope(st)]
        for n, bound in nodes:
            if isinstance(st, ast.AnnAssign) and st.value is None and n is st.target:
                continue
            if plain and (n is st or isinstance(st, ast.Assign) and n in st.targets) and (
                    isinstance(st, (ast.Assign, *_FUNCS, ast.ClassDef, ast.Import, ast.ImportFrom))):
                maybe.update(bound & own)
                names.update(bound)
            else:
                maybe.update(bound)
        # Named expressions also occur inside defaults, annotations and deferred scopes.
        maybe.update(n.target.id for n in ast.walk(st) if isinstance(n, ast.NamedExpr))
    if "__getattr__" in names | maybe or "*" in names | maybe:
        maybe.add("*")
    return frozenset(names - maybe), frozenset(maybe)


def _from_targets(names, pkg, sub_of, binds, loaded):
    """(name, file, uncertain), using None for the package attribute target."""
    sure, maybe = binds
    out = {}
    if not names:
        return [(None, pkg, "*" in maybe)]
    for name in names:
        sub = sub_of(name) if pkg is None or pkg.endswith("/__init__.py") else None
        uncertain = "*" in maybe or name in maybe
        if sub and loaded(name) and "*" not in maybe:
            out[name, sub] = False
            continue
        if uncertain:
            if sub:
                out[name, sub] = True
            out[None, pkg] = True
        elif sub and name not in sure:
            out[name, sub] = False
        else:
            out.setdefault((None, pkg), False)
    return [(name, target, uncertain) for (name, target), uncertain in out.items()]


def import_loads(tree) -> dict:
    """Possible prior loads of each dotted prefix."""
    fn_of, runs = _function_of(tree), always_run(tree)
    loads: dict = {}
    for n in ast.walk(tree):
        if not isinstance(n, (ast.Import, ast.ImportFrom)) or getattr(n, "level", 0):
            continue
        names = [a.name for a in n.names] if isinstance(n, ast.Import) else [n.module]
        for name in names:
            parts = name.split(".")
            for end in range(1, len(parts) + 1):
                prefix = ".".join(parts[:end])
                loads.setdefault(prefix, []).append((_pos(n), fn_of.get(id(n)), id(n) not in runs,
                                                      isinstance(n, ast.Import)))
    return loads


def load_point(edits: dict, loads: dict, pos, fn, dotted: str, regular=None) -> tuple:
    """Search time, certainty, and the prefix already present in sys.modules."""
    first = edits.get("calls", {})
    known = fn is None or fn in first
    run_at = pos if fn is None else first.get(fn, edits.get("hints", {}).get(fn, END))
    original = (pos, fn, run_at, known, False, None)
    if not dotted or any(_before(edits, p, f, pos, fn, run_at, possible=True)
                         for p, f in edits.get("resets", ())):
        return original
    parts = dotted.split(".")
    maybe, best, guess = None, None, None
    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        earliest = None
        for p, f, cond, _ in loads.get(prefix, ()):
            if not _before(edits, p, f, pos, fn, run_at, possible=True):
                continue
            t = p if f is None else first.get(f, edits["possible"].get(f, END))
            cond = cond or (f is not None and f not in first)
            if cond:
                maybe = min(t, maybe) if maybe is not None else t
                hint = edits["hints"].get(f, END)
                if hint < run_at and (guess is None or hint < guess[2]):
                    guess = p, f, hint
            elif earliest is None or (t, p) < earliest[:2]:
                earliest = t, p, f
        if earliest is None:
            continue
        t, p, f = earliest
        if best is None or regular and regular(prefix, p, f, t):
            best = prefix, t, p, f
        if regular is None:
            break
    if best is None:
        if guess is not None:
            return (*guess, False, True, None)
        return (*original[:4], maybe is not None, None)
    prefix, t, p, f = best
    return (p, f, first[f] if f is not None else p, True, maybe is not None and maybe < t,
            (t, p, prefix))


def _loaded_submodule(edits, loads, pos, fn, dotted):
    """Whether an explicit earlier import populated this package attribute."""
    run_at = load_point(edits, {}, pos, fn, "")[2]
    return any(explicit and not cond and (f is None or f in edits["calls"])
               and _before(edits, p, f, pos, fn, run_at)
               for p, f, cond, explicit in loads.get(dotted, ()))


def import_is_dynamic(edits: dict, fn, run_known: bool = False, maybe_loaded: bool = False,
                      reused: tuple | None = None, run_at=END, *, pos=None, dotted="") -> bool:
    """Whether execution order, the cache or the search path may change this import."""
    pos = run_at if pos is None else pos
    if not run_known and fn is not None:
        return True
    def same_entry(owner):
        return owner is not None and owner != fn and run_at != END and (
            edits["calls"].get(owner, edits["possible"].get(owner, END)) == run_at)

    if any(same_entry(f) or _before(edits, p, f, pos, fn, run_at, possible=True)
           for p, f in (*edits.get("uncertain", ()), *edits.get("resets", ()))):
        return True
    ops = edits.get("ops", ())
    if any(same_entry(f) for _, _, _, _, f in ops):
        return True
    earlier = [(p if f is None else edits["calls"].get(f, edits["possible"].get(f, END)), p)
               for p, _, _, _, f in ops if _before(edits, p, f, pos, fn, run_at, possible=True)]
    return bool(earlier) and (maybe_loaded or dotted.split(".")[0] in _SHADOWABLE_STDLIB
                              or reused is not None and max(earlier) > reused[:2])


def find_module(dotted: str, order, files: set, dirs: set, later=None, cached="") -> str | None:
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

    if later is not None and not cached and len(parts) > 1 and namespace(entries):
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
