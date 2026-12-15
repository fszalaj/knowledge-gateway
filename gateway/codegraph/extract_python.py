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
    python = resolver.python if resolver else pyimport.PythonImports((), None)
    try:
        tree = python.tree(rel) if resolver else pyimport.parse_python(pyimport._read_python(path))
    except (SyntaxError, ValueError, OSError):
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

    all_nodes = list(ast.walk(tree))
    unsafe_file = tree.import_unavailable or python.uncertain_file(rel) or tree.import_lazy
    wildcard = any(isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)
                   for n in all_nodes)
    unstable = {name for n in all_nodes if isinstance(n, (ast.Global, ast.Nonlocal))
                for name in n.names}
    written = pyimport.attribute_writes(tree)

    bindings: dict[tuple[int, str], list] = {}
    top_level = set(tree.body)

    def bind(scope, name, kind=None, value=None, point=None):
        bindings.setdefault((scope, name), []).append((kind, value, point))

    for node, alias, label, hits, uncertain, attribute in python.imports(tree, rel):
        targets = [f"module:{hit}" for hit in hits if hit]
        if not targets and label and not label.startswith("."):
            targets = [f"extmodule:{label.split('.')[0]}"]
        for target in targets:
            _imp(target, uncertain)
        name = alias.asname or alias.name.split(".")[0]
        scope = scope_of(node)
        hit = next((h for h in hits if h), None)
        point = (node.end_lineno, node.end_col_offset)
        module = python._relative(rel, node.module, node.level) if isinstance(node, ast.ImportFrom) else None
        private = any(part.startswith("__") for dotted in (module or "", alias.name) for part in dotted.split("."))
        if not hit or uncertain or wildcard or written or private:
            bind(scope, name)
        elif attribute:
            bind(scope, name, "bind", (hit, alias.name), point)
        elif isinstance(node, ast.ImportFrom) or alias.asname or "." not in alias.name:
            bind(scope, name, "ns", hit, point)
        else:
            bind(scope, name)

    edges.extend({k: v for k, v in e.items() if k != "dynamic_path" or v}
                 for e in import_edges.values())
    walrus = {id(n.target) for n in all_nodes if isinstance(n, ast.NamedExpr)}
    for n in all_nodes:
        sc = scope_of(n)
        if isinstance(n, (*_FUNC, ast.ClassDef)):
            kind = None
            if n in top_level and not n.decorator_list:
                kind = "def" if isinstance(n, _FUNC) else "class"
            bind(sc, n.name, kind, n.name, (n.end_lineno, n.end_col_offset))
        elif isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            if id(n) in walrus:
                while sc and sc not in is_func and sc not in is_class:
                    sc = scope_parent[sc]
            bind(sc, n.id)
        elif isinstance(n, ast.arg):
            bind(sc, n.arg)
        elif isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and n.name:
            bind(sc, n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            bind(sc, n.rest)
        elif type(n).__name__ in {"TypeVar", "TypeVarTuple", "ParamSpec"}:
            unstable.add(n.name)

    def binding(sc, name, at=None):
        if unsafe_file or name is None or name.startswith("__") or name in unstable:
            return None
        root = sc
        while sc is not None:
            if sc == root or sc not in is_class:
                entries = bindings.get((sc, name), ())
                if entries:
                    if len(entries) == 1:
                        kind, value, point = entries[0]
                        if kind and (at is None or point <= at):
                            return kind, value
                    return None
            if sc in is_func:
                at = None
            sc = scope_parent[sc]
        return None

    pending: list[list] = []
    seen_calls: set[tuple] = set()
    annotations = [note for x in all_nodes
                   if (note := x.returns if isinstance(x, _FUNC)
                       else x.annotation if isinstance(x, (ast.arg, ast.AnnAssign)) else None) is not None]
    unevaluated = {id(n) for note in annotations for n in ast.walk(note)}
    for c in all_nodes:
        if not isinstance(c, ast.Call) or id(c) in unevaluated:
            continue
        caller, sc = caller_of(c), scope_of(c)
        f = c.func
        name = f.id if isinstance(f, ast.Name) else (
            f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None)
        b = binding(sc, name, (c.lineno, c.col_offset))
        if not b:
            continue
        kind, value = b
        if isinstance(f, ast.Name) and kind == "bind":
            pending.append([caller, *value, name])
        elif isinstance(f, ast.Name) and kind == "def" and value in top_funcs:
            tgt = f"pyfunc:{rel}:{value}"
            if tgt != caller and (caller, tgt) not in seen_calls:
                seen_calls.add((caller, tgt))
                edges.append({"source": caller, "target": tgt, "relation": "calls",
                              "confidence": "INFERRED", "confidence_score": 0.85})
        elif isinstance(f, ast.Attribute) and kind == "ns" and not f.attr.startswith("__"):
            pending.append([caller, value, f.attr, f.attr])
    top = {nd["label"]: nd["id"] for nd in nodes
           if nd["type"] in ("function", "class") and nd["id"].split(":", 1)[0] in ("pyfunc", "pyclass")}
    # Python has no export list: every top-level name and every module-level import is importable.
    exported = {}
    imported = {}
    for sc, name in bindings:
        if sc == 0 and not wildcard and not tree.import_tainted:
            b = binding(0, name)
            if b and b[0] == "bind":
                imported[name] = b[1]
            elif b and b[0] in ("def", "class") and name in top:
                exported[name] = top[name]
    xref = {"rel": rel, "exports": exported, "alias": {}, "locals": exported,
            "imported": imported, "reexp": imported,
            "star": [], "pending": pending}
    return {"nodes": nodes, "edges": edges, "xref": xref}
