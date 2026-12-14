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

from . import resolve

_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)


def extract(path: Path, rel: str, resolver=None) -> dict:
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8-sig", errors="replace"))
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

    def _imp(target):  # one import edge (module:<rel> first-party, else extmodule:<name>)
        edges.append({"source": mod, "target": target, "relation": "imports", "confidence": "EXTRACTED"})

    # Callers: each top-level function and method (nested defs and lambdas belong to them), the
    # module otherwise.
    callers: list[tuple[str, ast.AST]] = []
    for node in tree.body:
        if isinstance(node, _FUNC):
            callers.append((f"pyfunc:{rel}:{node.name}", node))
        elif isinstance(node, ast.ClassDef):
            callers += [(f"pymethod:{rel}:{node.name}.{m.name}", m)
                        for m in node.body if isinstance(m, _FUNC)]
    owner: dict[int, str] = {}
    for caller, fn in callers:
        for c in ast.walk(fn):
            owner[id(c)] = caller
    caller_of = lambda n: owner.get(id(n), mod)  # noqa: E731

    # Name scopes follow Python's: every function, lambda and comprehension has its own, nested
    # in the enclosing one; a class body's names are not visible from its methods. A name is
    # looked up from the innermost scope outwards, so an import or assignment in `inner()` never
    # changes what a call in `outer()` reaches.
    scope_parent: dict[int, int | None] = {}
    is_class: set[int] = set()
    node_scope: dict[int, int] = {}
    _SCOPES = (*_FUNC, ast.Lambda, ast.ClassDef, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    scope_parent[0] = None
    walk = [(c, 0) for c in ast.iter_child_nodes(tree)]
    while walk:
        n, sc = walk.pop()
        node_scope[id(n)] = sc  # a def's own name is bound in the enclosing scope
        inner = sc
        if isinstance(n, _SCOPES):
            scope_parent[id(n)] = sc
            if isinstance(n, ast.ClassDef):
                is_class.add(id(n))
            inner = id(n)
        walk.extend((c, inner) for c in ast.iter_child_nodes(n))
    scope_of = lambda n: node_scope.get(id(n), 0)  # noqa: E731

    if resolver is not None:
        resolver.set_search_dirs(rel, resolve.script_search_dirs(tree, rel))
    bind: dict[int, dict[str, list]] = {}   # scope -> local name -> [target rel, imported name]
    ns: dict[int, dict[str, str]] = {}      # scope -> local module alias -> target rel
    local: dict[int, set[str]] = {}         # scope -> every other name bound there
    for n in ast.walk(tree):
        sc = scope_of(n)
        if isinstance(n, ast.Import):
            for a in n.names:
                r = resolver.resolve_py_abs(a.name, rel) if resolver else None
                _imp(f"module:{r}" if r else f"extmodule:{a.name.split('.')[0]}")
                name = a.asname or a.name.split(".")[0]
                if r and (a.asname or "." not in a.name):
                    ns.setdefault(sc, {})[name] = r
                else:
                    local.setdefault(sc, set()).add(name)
        elif isinstance(n, ast.ImportFrom):
            names = [al.name for al in n.names]
            resolved = (resolver.resolve_py_from(rel, n.module, n.level or 0, names)
                        if resolver else [])
            if resolved:
                for r in resolved:
                    _imp(f"module:{r}")
            elif n.module:  # unresolved (or no resolver): external top-level, as before
                _imp(f"extmodule:{n.module.split('.')[0]}")
            pkg = resolver.resolve_py_from(rel, n.module, n.level or 0, []) if resolved else []
            pkg = pkg[0] if pkg else None
            for al in n.names:
                if al.name == "*":
                    continue
                name = al.asname or al.name
                one = resolver.resolve_py_from(rel, n.module, n.level or 0, [al.name]) if resolved else []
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
    for c in ast.walk(tree):
        if not isinstance(c, ast.Call):
            continue
        caller, sc = caller_of(c), scope_of(c)
        f = c.func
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
