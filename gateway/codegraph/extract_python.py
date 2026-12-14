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
        if dynamic and target.startswith("module:"):
            e["dynamic_path"] = True  # the search path depends on run-time order; best effort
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
    loads: dict[str, list] = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)) and not getattr(n, "level", 0):
            for name in ([a.name for a in n.names] if isinstance(n, ast.Import) else [n.module or ""]):
                if name:
                    loads.setdefault(name.split(".")[0], []).append(
                        ((n.lineno, n.col_offset), function_of(scope_of(n))))

    # A top-level function first called from module code runs at that call: its imports see
    # only the module's sys.path edits above it. Otherwise it is assumed to run after loading.
    top_def = {id(d): d.name for d in tree.body if isinstance(d, _FUNC)}
    first_call: dict[str, tuple] = {}
    for st in tree.body:
        if isinstance(st, (*_FUNC, ast.ClassDef)):
            continue
        for c in ast.walk(st):
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name) and function_of(scope_of(c)) is None:
                at = (c.lineno, c.col_offset)
                first_call[c.func.id] = min(first_call.get(c.func.id, at), at)

    def when(n, sc, dotted: str) -> tuple:
        """(position, function, run_at) the search for `dotted` happens at, for
        `pyimport.search_order`."""
        pos, fn = (n.lineno, n.col_offset), function_of(sc)
        run_at = first_call.get(top_def.get(fn, ""), pyimport.END) if fn is not None else pos
        earlier = [(p, f) for p, f in loads.get(dotted.split(".")[0], ())
                   if (f is None and (p < run_at)) or (f is not None and f == fn and p < pos)]
        if earlier:
            p, f = min(earlier, key=lambda e: (e[1] is not None, e[0]))
            return (p, f, run_at if f is not None else p)
        return (pos, fn, run_at)

    for n in ast.walk(tree):
        sc = scope_of(n)
        if isinstance(n, ast.Import):
            for a in n.names:
                at = when(n, sc, a.name)
                dyn = bool(resolver) and resolver.import_is_dynamic(rel, at[1])
                r = resolver.resolve_py_abs(a.name, rel, *at) if resolver else None
                _imp(f"module:{r}" if r else f"extmodule:{a.name.split('.')[0]}", dyn)
                name = a.asname or a.name.split(".")[0]
                if r and (a.asname or "." not in a.name):
                    ns.setdefault(sc, {})[name] = r
                else:
                    local.setdefault(sc, set()).add(name)
        elif isinstance(n, ast.ImportFrom):
            at = when(n, sc, n.module or "") if not n.level else ((n.lineno, n.col_offset), None, None)
            dyn = bool(resolver) and not n.level and resolver.import_is_dynamic(rel, at[1])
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
                elif pkg:
                    bind.setdefault(sc, {})[name] = [pkg, al.name]
                else:  # an external import still hides an outer binding of the same name
                    local.setdefault(sc, set()).add(name)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            local.setdefault(sc, set()).add(n.id)
        elif isinstance(n, ast.arg):
            local.setdefault(scope_of(n), set()).add(n.arg)
        elif isinstance(n, ast.ExceptHandler) and n.name:  # `except E as f`
            local.setdefault(sc, set()).add(n.name)
        elif isinstance(n, (*_FUNC, ast.ClassDef)) and sc != 0:
            local.setdefault(sc, set()).add(n.name)

    def lookup(sc: int, name: str, table: dict) -> object:
        """The binding of `name` seen from scope `sc` in `table`, or None if something else
        (another kind of binding, or nothing first-party) is what that name means there."""
        first = True
        while sc is not None:
            if first or sc not in is_class:  # class bodies are skipped by nested scopes
                if name in table.get(sc, {}):
                    return table[sc][name]
                if any(name in t.get(sc, {}) for t in (bind, ns) if t is not table) or name in local.get(sc, ()):
                    return None
            first = False
            sc = scope_parent.get(sc)
        return None

    def shadowed(sc: int, name: str) -> bool:
        """Whether `name` is bound anywhere between `sc` and the module (exclusive)."""
        first = True
        while sc not in (None, 0):
            if (first or sc not in is_class) and (
                    name in local.get(sc, ()) or name in bind.get(sc, {}) or name in ns.get(sc, {})):
                return True
            first = False
            sc = scope_parent.get(sc)
        return False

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
            hs = scope_of(h)
            for st in h.body:
                for x in ast.walk(st):
                    if scope_of(x) == hs:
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
            b = lookup(sc, f.id, bind)
            if b:
                pending.append([caller, b[0], b[1], f.id])
            elif (f.id in top_funcs and not shadowed(sc, f.id)
                  and f.id not in bind.get(0, {}) and f.id not in ns.get(0, {})):
                tgt = f"pyfunc:{rel}:{f.id}"
                if tgt != caller and (caller, tgt) not in seen_calls:
                    seen_calls.add((caller, tgt))
                    edges.append({"source": caller, "target": tgt, "relation": "calls",
                                  "confidence": "INFERRED", "confidence_score": 0.85})
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            target = lookup(sc, f.value.id, ns)
            if target:
                pending.append([caller, target, f.attr, f.attr])
    top = {nd["label"]: nd["id"] for nd in nodes
           if nd["type"] in ("function", "class") and nd["id"].split(":", 1)[0] in ("pyfunc", "pyclass")}
    # Python has no export list: every top-level name and every module-level import is importable.
    xref = {"rel": rel, "exports": dict(top), "alias": {}, "locals": top,
            "imported": dict(bind.get(0, {})), "reexp": dict(bind.get(0, {})),
            "star": [], "pending": pending}
    return {"nodes": nodes, "edges": edges, "xref": xref}
