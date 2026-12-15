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
        tree = pyimport.parse_python(source)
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

    import_edges = {}

    def _imp(target, dynamic):
        edge = import_edges.setdefault(target, {"source": mod, "target": target, "relation": "imports",
                                                "confidence": "EXTRACTED"})
        if not dynamic:
            edge["dynamic_path"] = False
        else:
            edge.setdefault("dynamic_path", True)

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
    immediate: set[int] = set()  # scopes that run where they stand: comprehensions, `(lambda: ...)()`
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
        if isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp, ast.ClassDef)):
            immediate.add(id(n))  # a class body runs where the class statement stands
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
    for x in ast.walk(tree):
        if isinstance(x, ast.Call) and isinstance(x.func, ast.Lambda):
            immediate.add(id(x.func))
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

    python = resolver.python if resolver else pyimport.PythonImports((), None, lambda *_: None)
    imports = {}
    for node, alias, label, hits, uncertain, attribute in python.imports(tree, rel):
        targets = [f"module:{hit}" for hit in hits if hit]
        if not targets and label and not label.startswith("."):
            targets = [f"extmodule:{label.split('.')[0]}"]
        for target in targets:
            _imp(target, uncertain)
        hit = next((h for h in hits if h), None)
        if not hit or uncertain:
            bound = ("local", None)
        elif attribute:
            bound = ("bind", [hit, alias.name])
        elif isinstance(node, ast.ImportFrom) or alias.asname or "." not in alias.name:
            bound = ("ns", hit)
        else:
            bound = ("local", None)
        name = alias.asname or alias.name.split(".")[0]
        imports.setdefault(id(node), []).append((name, *bound))

    edges.extend({k: v for k, v in e.items() if k != "dynamic_path" or v}
                 for e in import_edges.values())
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

    module_plain, dead = pyimport.statement_paths(tree)
    plain_stmts.update(module_plain)
    globals_of = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            globals_of.setdefault(scope_of(node), set()).update(node.names)

    def ev(sc: int, name: str, kind: str, value, node) -> None:
        if name in globals_of.get(sc, ()):
            sc, kind, value = 0, "local", None
        if id(node) in dead:
            if sc == 0:
                return
            kind, value = "unbound", None
        at = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        if isinstance(node, (*_FUNC, ast.ClassDef)):
            at = (node.end_lineno, node.end_col_offset)  # bound after decorators, defaults and body
        up = assigned_by.get(id(node))
        if up is not None and up.value is not None:  # `f = f()`: the right side runs first
            at = (up.value.end_lineno, up.value.end_col_offset)
        own = handlers_of.get(id(node), frozenset())
        if isinstance(node, ast.ExceptHandler):
            own = own | {id(node)}
        plain = stmt_of.get(id(node), id(node)) in plain_stmts or isinstance(node, ast.arg)
        events.setdefault((sc, name), []).append((at, kind, value, own, plain))

    assigned_by: dict[int, ast.AST] = {}  # a name target -> the assignment that binds it
    for x in ast.walk(tree):
        if isinstance(x, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            for t in (x.targets if isinstance(x, ast.Assign) else [x.target]):
                for y in ast.walk(t):
                    if isinstance(y, ast.Name):
                        assigned_by[id(y)] = x
    top_level = set(tree.body)
    walrus = {id(n.target) for n in ast.walk(tree) if isinstance(n, ast.NamedExpr)}
    for n in ast.walk(tree):
        sc = scope_of(n)
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            for name, kind, value in imports.get(id(n), ()):
                ev(sc, name, kind, value, n)
        elif isinstance(n, (*_FUNC, ast.ClassDef)):
            kind = "def" if isinstance(n, _FUNC) else "class"
            if n not in top_level:
                kind = "local"
            ev(sc, n.name, kind, n.name, n)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            up = assigned_by.get(id(n))
            if id(n) in walrus:
                while sc and sc not in is_func and sc not in is_class:
                    sc = scope_parent[sc]
            if isinstance(up, ast.AnnAssign) and up.value is None:
                if sc in is_func:
                    ev(sc, n.id, "unbound", None, n)
            else:
                ev(sc, n.id, "local", None, n)
        else:
            for name in pyimport._bindings(n):
                ev(sc, name, "local", None, n)

    def binding(sc: int, name: str, at: tuple, inside: frozenset = frozenset()):
        """Resolve a single module binding or a prior binding in a local scope."""
        root, first = sc, True
        while sc is not None:
            evs = sorted(events.get((sc, name), ()), key=lambda e: e[0]) if (sc == root or sc not in is_class) else None
            if sc == 0 and (len(evs) > 1 or (0, "*") in events):
                return ("local", None)
            has_local = bool(evs) and sc in is_func
            evs = [x for x in evs or () if x[1] != "unbound"]
            if has_local and not evs:
                return ("local", None)
            if evs:
                until = at if first else pyimport.END
                e = next((x for x in reversed(evs) if x[0] < until), None)
                if e is not None:
                    if not e[4] or not e[3] <= inside:
                        return ("local", None)
                    return e[1], e[2]
                if sc not in is_class:
                    return ("local", None)
            # a comprehension or class body runs where it stands: its outer names as of the call,
            # but only along a chain of such scopes from the call itself
            first = first and sc in immediate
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
    annotations = [note for x in ast.walk(tree)
                   if (note := x.returns if isinstance(x, _FUNC)
                       else x.annotation if isinstance(x, (ast.arg, ast.AnnAssign)) else None) is not None]
    unevaluated = {id(n) for note in annotations for n in ast.walk(note)}
    for c in ast.walk(tree):
        if not isinstance(c, ast.Call) or id(c) in unevaluated or id(c) in dead:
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
            elif b and b[0] == "def" and b[1] in top_funcs:
                tgt = f"pyfunc:{rel}:{b[1]}"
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
    exported = {}
    imported = {}
    for sc, name in events:
        if sc == 0:
            b = binding(0, name, pyimport.END)
            if b and b[0] == "bind":
                imported[name] = b[1]
            elif b and b[0] in ("def", "class") and name in top:
                exported[name] = top[name]
    xref = {"rel": rel, "exports": exported, "alias": {}, "locals": exported,
            "imported": imported, "reexp": imported,
            "star": [], "pending": pending}
    return {"nodes": nodes, "edges": edges, "xref": xref}
