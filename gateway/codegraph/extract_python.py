"""Python extractor (stdlib `ast`, no dependency): module/function/class/method nodes,
import edges, and within-file call edges (INFERRED).

It also returns an `xref` table (top-level names, import bindings, unresolved call sites) that
`build.link_cross_file_calls` joins across files into cross-file `calls` edges.

Top-level functions get stable `pyfunc:<rel>:<name>` ids (these are what Ansible filter
plugins and call edges reference); methods are scoped as `pymethod:<rel>:<Class>.<name>`
so same-named functions/methods do not collide.
"""
from __future__ import annotations

import ast
from pathlib import Path

from . import pyimport

_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)


def extract(path: Path, rel: str, resolver=None) -> dict:
    try:
        source = Path(path).read_text(encoding="utf-8-sig", errors="replace")
        tree = ast.parse(source)
    except (SyntaxError, ValueError, OSError):
        # A broken symlink, an unreadable file or a NUL byte in the source is one file's
        # problem: skip it like a syntax error rather than failing the whole build.
        return {"nodes": [], "edges": []}

    nodes: list[dict] = []
    edges: list[dict] = []
    mod = f"module:{rel}"
    nodes.append({"id": mod, "label": rel, "type": "module", "file_type": "python", "source_file": rel})

    top_funcs: set[str] = set()
    for node in tree.body:  # module-level only -> stable, collision-free ids
        if isinstance(node, _FUNC):
            top_funcs.add(node.name)
            nid = f"pyfunc:{rel}:{node.name}"
            nodes.append({"id": nid, "label": node.name, "type": "function",
                          "file_type": "python", "source_file": rel, "source_location": f"L{node.lineno}"})
            edges.append({"source": mod, "target": nid, "relation": "defines", "confidence": "EXTRACTED"})
        elif isinstance(node, ast.ClassDef):
            cid = f"pyclass:{rel}:{node.name}"
            nodes.append({"id": cid, "label": node.name, "type": "class",
                          "file_type": "python", "source_file": rel, "source_location": f"L{node.lineno}"})
            edges.append({"source": mod, "target": cid, "relation": "defines", "confidence": "EXTRACTED"})
            for m in node.body:
                if isinstance(m, _FUNC):
                    mid = f"pymethod:{rel}:{node.name}.{m.name}"
                    nodes.append({"id": mid, "label": f"{node.name}.{m.name}", "type": "method",
                                  "file_type": "python", "source_file": rel, "source_location": f"L{m.lineno}"})
                    edges.append({"source": cid, "target": mid, "relation": "defines", "confidence": "EXTRACTED"})

    def _imp(target, dynamic=False):  # one import edge (module:<rel> first-party, else extmodule:<name>)
        e = {"source": mod, "target": target, "relation": "imports", "confidence": "EXTRACTED"}
        if dynamic and target.partition(":")[2].split(".")[0] not in pyimport.STDLIB:
            e["dynamic_path"] = True  # the search path depends on run-time order; best effort
            # (an external target may be a file the run-time path reaches; the stdlib is not flagged)
        edges.append(e)

    # Callers: each top-level function and method (nested defs and lambdas belong to them), the
    # module otherwise.
    callers: list[tuple[str, ast.AST]] = []
    for node in tree.body:
        if isinstance(node, _FUNC):
            callers.append((f"pyfunc:{rel}:{node.name}", node))
        elif isinstance(node, ast.ClassDef):
            callers += [(f"pymethod:{rel}:{node.name}.{m.name}", m)
                        for m in node.body if isinstance(m, _FUNC)]
    caller_by_scope = {id(fn): caller for caller, fn in callers}

    # Name scopes follow Python's: every function, lambda and comprehension has its own, nested
    # in the enclosing one; a class body's names are not visible from its methods. A name is
    # looked up from the innermost scope outwards, so an import or assignment in `inner()` never
    # changes what a call in `outer()` reaches.
    scope_parent: dict[int, int | None] = {}
    is_class: set[int] = set()
    is_func: set[int] = set()
    node_scope: dict[int, int] = {}
    _SCOPES = (*_FUNC, ast.Lambda, ast.ClassDef, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    scope_parent[0] = None
    walk = [(c, 0) for c in ast.iter_child_nodes(tree)]
    while walk:
        n, sc = walk.pop()
        node_scope[id(n)] = sc  # a def's own name is bound in the enclosing scope
        if not isinstance(n, _SCOPES):
            walk.extend((c, sc) for c in ast.iter_child_nodes(n))
            continue
        scope_parent[id(n)] = sc
        if isinstance(n, ast.ClassDef):
            is_class.add(id(n))
        elif isinstance(n, (*_FUNC, ast.Lambda)):
            is_func.add(id(n))
        # Evaluated where the def or comprehension stands: decorators, default values, annotations,
        # class bases and keywords, and a comprehension's first iterable. The rest is inside.
        outer: list = list(getattr(n, "decorator_list", []))
        if isinstance(n, (*_FUNC, ast.Lambda)):
            a = n.args
            outer += [d for d in (*a.defaults, *a.kw_defaults) if d is not None]
            if isinstance(n, _FUNC) and n.returns is not None:
                outer.append(n.returns)
            outer += [x.annotation for x in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)
                      if x is not None and x.annotation is not None]
        elif isinstance(n, ast.ClassDef):
            outer += [*n.bases, *n.keywords]
        elif n.generators:
            outer.append(n.generators[0].iter)
        skip = {id(o) for o in outer}
        walk.extend((o, sc) for o in outer)
        for c in ast.iter_child_nodes(n):
            if id(c) in skip:
                continue
            if isinstance(c, ast.arguments):  # parameters bind inside; their defaults were handled
                for x in (*c.posonlyargs, *c.args, *c.kwonlyargs, c.vararg, c.kwarg):
                    if x is not None:
                        node_scope[id(x)] = id(n)
                continue
            if isinstance(c, ast.comprehension) and c is n.generators[0]:
                walk.extend((d, id(n)) for d in (c.target, *c.ifs))
                continue
            walk.append((c, id(n)))
    scope_of = lambda n: node_scope.get(id(n), 0)  # noqa: E731

    def caller_of(n) -> str:
        """The top-level function or method whose body runs `n`; the module for decorators,
        defaults and everything else evaluated at import time."""
        sc = scope_of(n)
        while sc not in (None, 0):
            if sc in caller_by_scope:
                return caller_by_scope[sc]
            sc = scope_parent.get(sc)
        return mod

    if resolver is not None:
        if "sys" in source and "path" in source:  # file-system tests are decided on the real tree
            files, dirs = resolver.disk_tree()
            resolver.set_search_dirs(rel, pyimport.sys_path_ops(tree, rel, files, dirs, complete=True))
    bind: dict[int, dict[str, list]] = {}   # scope -> local name -> [target rel, imported name]
    ns: dict[int, dict[str, str]] = {}      # scope -> local module alias -> target rel
    local: dict[int, set[str]] = {}         # scope -> every other name bound there
    def function_of(sc: int):  # the innermost function or lambda running scope `sc`
        while sc not in (None, 0):
            if sc in is_func:
                return sc
            sc = scope_parent.get(sc)
        return None

    # sys.modules: once a top-level package or module is loaded, a later import of it or of
    # anything below it gets that same one back (submodules are searched in its directory),
    # whatever sys.path says by then. So an import resolves where its top-level name first loaded.
    # An import under `if`, a loop, `match` or an `except` body may not run: it is a possible load.
    runs: set[int] = set()  # statements that run whenever their scope runs
    stack = [tree]
    while stack:
        x = stack.pop()
        if isinstance(x, (ast.Module, *_FUNC, ast.ClassDef)):
            runs.update(id(st) for st in x.body)
            stack.extend(x.body)
            continue
        if isinstance(x, (ast.Try, getattr(ast, "TryStar", ast.Try), ast.With, ast.AsyncWith)) and id(x) in runs:
            runs.update(id(st) for st in x.body + getattr(x, "finalbody", []))
        stack.extend(c for c in ast.iter_child_nodes(x) if isinstance(c, ast.stmt))
    loads: dict[str, list] = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)) and not getattr(n, "level", 0):
            for name in ([a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]):
                if name:
                    loads.setdefault(name.split(".")[0], []).append(
                        ((n.lineno, n.col_offset), function_of(scope_of(n)), id(n) not in runs))

    # A top-level function first called from module code runs at that call: its imports see
    # only the module's sys.path edits above it. Otherwise it is assumed to run after loading.
    first_call = pyimport.first_calls(tree, pyimport._function_of(tree))

    def when(n, sc, dotted: str) -> tuple:
        """(position, function, run_at, run known, unsure) the search for `dotted` happens at,
        for `pyimport.search_order`. sys.modules: the first load of the top-level name that ran
        earlier wins (module code before this point, a function module code called before it,
        or an earlier import in the same function), and its submodules come from there. `unsure`:
        an import that may not have run (under `if`, a loop or `except`) would load it earlier."""
        pos, fn = (n.lineno, n.col_offset), function_of(sc)
        known = fn is None or fn in first_call
        run_at = (first_call.get(fn, pyimport.END) if fn is not None else pos)
        best, maybe = None, None
        for p, f, cond in loads.get(dotted.split(".")[0], ()):
            if p == pos and f == fn:
                continue  # this import itself
            if f is None:
                t = p if p < run_at else None
            elif f == fn:
                t = (run_at if fn is not None else p) if p < pos else None
            else:
                t = first_call.get(f)
                t = t if t is not None and t < run_at else None
            if t is None:
                continue
            if cond:
                maybe = (t, p) if maybe is None else min(maybe, (t, p))
            elif best is None or (t, p) < best[0]:
                best = ((t, p), p, f)
        unsure = maybe is not None and (best is None or maybe < best[0])
        if best is None:
            return (pos, fn, run_at, known, unsure)
        _, p, f = best
        return (p, f, first_call.get(f, pyimport.END) if f is not None else p, f is None or f in first_call,
                unsure)

    # Bindings in source order: within one scope a later binding replaces an earlier one, so a
    # call sees the last binding above it there (and nested scopes, running later, the last one).
    # A binding inside an `except` body is the fallback branch: it counts only inside that body.
    handlers_of: dict[int, frozenset] = {}
    for h in ast.walk(tree):
        if isinstance(h, ast.ExceptHandler):
            for st in h.body:
                for x in ast.walk(st):
                    handlers_of[id(x)] = handlers_of.get(id(x), frozenset()) | {id(h)}
    events: dict[tuple, list] = {}
    # statements that run unconditionally where they stand: a scope's own body
    plain_stmts: set[int] = {id(st) for st in tree.body}
    stmt_of: dict[int, int] = {}  # node -> innermost statement holding it
    todo = [(tree, 0)]
    while todo:
        x, holder = todo.pop()
        if isinstance(x, (*_FUNC, ast.ClassDef)):
            plain_stmts.update(id(st) for st in x.body)
        holder = id(x) if isinstance(x, ast.stmt) else holder
        stmt_of[id(x)] = holder
        todo.extend((y, holder) for y in ast.iter_child_nodes(x))

    def ev(sc: int, name: str, kind: str, value, node) -> None:
        at = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        own = handlers_of.get(id(node), frozenset())
        if isinstance(node, ast.ExceptHandler):
            own = own | {id(node)}
        plain = stmt_of.get(id(node), id(node)) in plain_stmts or isinstance(node, ast.arg)
        events.setdefault((sc, name), []).append((at, kind, value, own, plain))

    for st in tree.body:
        if isinstance(st, (*_FUNC, ast.ClassDef)):
            ev(0, st.name, "def" if isinstance(st, _FUNC) else "local", None, st)
    # `g = f`: g is whatever f is at that point (followed when a call resolves g)
    alias_of: dict[int, str] = {}
    for x in ast.walk(tree):
        if isinstance(x, ast.Assign) and len(x.targets) == 1 and isinstance(x.targets[0], ast.Name) \
                and isinstance(x.value, ast.Name):
            alias_of[id(x.targets[0])] = x.value.id

    for n in ast.walk(tree):
        sc = scope_of(n)
        if isinstance(n, ast.Import):
            for a in n.names:
                at = when(n, sc, a.name)
                dyn = bool(resolver) and resolver.import_is_dynamic(rel, at[1], at[3], at[4])
                r = resolver.resolve_py_abs(a.name, rel, *at[:3]) if resolver else None
                _imp(f"module:{r}" if r else f"extmodule:{a.name.split('.')[0]}", dyn)
                name = a.asname or a.name.split(".")[0]
                if r and (a.asname or "." not in a.name):
                    ns.setdefault(sc, {})[name] = r
                    ev(sc, name, "ns", r, n)
                else:
                    local.setdefault(sc, set()).add(name)
                    ev(sc, name, "local", None, n)
        elif isinstance(n, ast.ImportFrom):
            at = when(n, sc, n.module or "") if not n.level else ((n.lineno, n.col_offset), None, None, True, False)
            dyn = bool(resolver) and not n.level and resolver.import_is_dynamic(rel, at[1], at[3], at[4])
            at = at[:3]
            names = [al.name for al in n.names]
            resolved = (resolver.resolve_py_from(rel, n.module, n.level or 0, names, *at)
                        if resolver else [])
            if resolved:
                for r in resolved:
                    _imp(f"module:{r}", dyn)
            elif n.module:  # unresolved (or no resolver): external top-level, as before
                _imp(f"extmodule:{n.module.split('.')[0]}")
            pkg = resolver.resolve_py_from(rel, n.module, n.level or 0, [], *at) if resolved else []
            pkg = pkg[0] if pkg else None
            for al in n.names:
                if al.name == "*":
                    continue
                name = al.asname or al.name
                one = resolver.resolve_py_from(rel, n.module, n.level or 0, [al.name], *at) if resolved else []
                sub = next((r for r in one if r != pkg), None)  # `from pkg import submodule`
                if sub:
                    ns.setdefault(sc, {})[name] = sub
                    ev(sc, name, "ns", sub, n)
                elif pkg:
                    bind.setdefault(sc, {})[name] = [pkg, al.name]
                    ev(sc, name, "bind", [pkg, al.name], n)
                else:  # an external import still hides an outer binding of the same name
                    local.setdefault(sc, set()).add(name)
                    ev(sc, name, "local", None, n)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            local.setdefault(sc, set()).add(n.id)
            src_name = alias_of.get(id(n))
            ev(sc, n.id, "alias" if src_name else "local", src_name, n)
        elif isinstance(n, ast.arg):
            local.setdefault(scope_of(n), set()).add(n.arg)
            ev(scope_of(n), n.arg, "local", None, n)
        elif isinstance(n, ast.ExceptHandler) and n.name:  # `except E as f`
            local.setdefault(sc, set()).add(n.name)
            ev(sc, n.name, "local", None, n)
        elif isinstance(n, (*_FUNC, ast.ClassDef)) and sc != 0:
            local.setdefault(sc, set()).add(n.name)
            ev(sc, n.name, "local", None, n)

    top_fn_scope = {id(d) for d in tree.body if isinstance(d, _FUNC)}

    def module_cutoff(sc: int):
        """When module code first calls the top-level function whose body holds scope `sc`."""
        while sc not in (None, 0):
            if sc in top_fn_scope:
                return first_call.get(sc)
            sc = scope_parent.get(sc)
        return None

    def binding(sc: int, name: str, at: tuple, inside: frozenset = frozenset(), hops: int = 0):
        """(kind, value) of the binding `name` has at position `at` in scope `sc`: in the call's
        own scope the last one above it; in an enclosing scope (class bodies skipped) the last one
        before module code first calls the function, else its last unconditional one; an alias
        `g = f` is followed. None when nothing in the file binds it there."""
        cutoff = module_cutoff(sc)
        first = True
        while sc is not None:
            evs = sorted(events.get((sc, name), ()), key=lambda e: e[0]) if (first or sc not in is_class) else None
            if evs:
                if first:
                    seen = [e for e in evs if e[0] < at and e[3] <= inside]
                    if not seen:
                        return ("local", None)  # bound later in this scope: not yet, or local
                    e = seen[-1]
                else:
                    early = [e for e in evs if not e[3] and e[4] and e[0] < cutoff] if (sc == 0 and cutoff) else []
                    # a nested scope runs later: the scope's last unconditional binding (a rebinding
                    # inside an if, try or test block is a temporary patch), else the last one
                    plain = [e for e in evs if not e[3] and e[4]]
                    e = (early or plain or [e for e in evs if not e[3]] or evs)[-1]
                if e[1] == "alias" and hops < 8:
                    return binding(sc, e[2], e[0], e[3], hops + 1)
                return (e[1], e[2]) if e[1] != "alias" else ("local", None)
            first = False
            sc = scope_parent.get(sc)
        return None

    # Calls, attributed to the enclosing top-level function or method (the module otherwise): a
    # call to a top-level function of this file is a within-file edge now; a call through an
    # import binding is left pending (with its target file) for the cross-file join.
    pending: list[list] = []
    seen_calls: set[tuple] = set()
    # `except E as f` binds f for the handler body only: there it is the exception, whatever
    # else f means in the same scope.
    handler_names: dict[int, set] = {}
    for h in ast.walk(tree):
        if isinstance(h, ast.ExceptHandler) and h.name:
            for st in h.body:  # also lambdas and comprehensions run inside the handler
                for x in ast.walk(st):
                    handler_names.setdefault(id(x), set()).add(h.name)
    # With `from __future__ import annotations` an annotation is a string, never evaluated.
    unevaluated: set[int] = set()
    if any(isinstance(st, ast.ImportFrom) and st.module == "__future__"
           and any(a.name == "annotations" for a in st.names) for st in tree.body):
        for x in ast.walk(tree):
            notes = []
            if isinstance(x, _FUNC) and x.returns is not None:
                notes.append(x.returns)
            if isinstance(x, ast.arg) and x.annotation is not None:
                notes.append(x.annotation)
            if isinstance(x, ast.AnnAssign):
                notes.append(x.annotation)
            for a in notes:
                unevaluated.update(id(y) for y in ast.walk(a))
    # A local variable's annotation (`x: f() = 1` in a function) is never evaluated.
    for x in ast.walk(tree):
        if isinstance(x, ast.AnnAssign) and function_of(scope_of(x)) is not None:
            unevaluated.update(id(y) for y in ast.walk(x.annotation))
    for c in ast.walk(tree):
        if not isinstance(c, ast.Call) or id(c) in unevaluated:
            continue
        caller, sc = caller_of(c), scope_of(c)
        f = c.func
        head = f.id if isinstance(f, ast.Name) else (
            f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None)
        if head in handler_names.get(id(c), ()):
            continue
        if isinstance(f, ast.Name):
            b = binding(sc, f.id, (c.lineno, c.col_offset), handlers_of.get(id(c), frozenset()))
            if b and b[0] == "bind":
                pending.append([caller, b[1][0], b[1][1], f.id])
            elif b and b[0] == "def" and f.id in top_funcs:
                tgt = f"pyfunc:{rel}:{f.id}"
                if tgt != caller and (caller, tgt) not in seen_calls:
                    seen_calls.add((caller, tgt))
                    edges.append({"source": caller, "target": tgt, "relation": "calls",
                                  "confidence": "INFERRED", "confidence_score": 0.85})
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            b = binding(sc, f.value.id, (c.lineno, c.col_offset), handlers_of.get(id(c), frozenset()))
            if b and b[0] == "ns":
                pending.append([caller, b[1], f.attr, f.attr])
    top = {nd["label"]: nd["id"] for nd in nodes
           if nd["type"] in ("function", "class") and nd["id"].split(":", 1)[0] in ("pyfunc", "pyclass")}
    # Python has no export list: every top-level name and every module-level import is importable.
    xref = {"rel": rel, "exports": dict(top), "alias": {}, "locals": top,
            "imported": dict(bind.get(0, {})), "reexp": dict(bind.get(0, {})),
            "star": [], "pending": pending}
    return {"nodes": nodes, "edges": edges, "xref": xref}
