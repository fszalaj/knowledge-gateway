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

_FUNC = (ast.FunctionDef, ast.AsyncFunctionDef)


def extract(path: Path, rel: str, resolver=None) -> dict:
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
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

    bind: dict[str, list] = {}   # local name -> [target rel, imported name]
    ns: dict[str, str] = {}      # local module alias -> target rel
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                r = resolver.resolve_py_abs(a.name, rel) if resolver else None
                _imp(f"module:{r}" if r else f"extmodule:{a.name.split('.')[0]}")
                if r and (a.asname or "." not in a.name):
                    ns[a.asname or a.name] = r
        elif isinstance(n, ast.ImportFrom):
            names = [al.name for al in n.names]
            resolved = (resolver.resolve_py_from(rel, n.module, n.level or 0, names)
                        if resolver else [])
            if resolved:
                for r in resolved:
                    _imp(f"module:{r}")
                for al in n.names:
                    if al.name == "*":
                        continue
                    local = al.asname or al.name
                    sub = next((r for r in resolved
                                if r.rsplit("/", 1)[-1] in (f"{al.name}.py",)
                                or r.endswith(f"/{al.name}/__init__.py")), None)
                    if sub:
                        ns[local] = sub
                    else:
                        bind[local] = [resolved[-1], al.name]
            elif n.module:  # unresolved (or no resolver): external top-level, as before
                _imp(f"extmodule:{n.module.split('.')[0]}")

    # Calls, attributed to the enclosing top-level function or method (module level otherwise):
    # a call to a top-level function of this file is a within-file edge now; a call through an
    # import binding is left pending for the cross-file join.
    pending: list[list] = []
    scopes: list[tuple[str, ast.AST]] = []
    for node in tree.body:
        if isinstance(node, _FUNC):
            scopes.append((f"pyfunc:{rel}:{node.name}", node))
        elif isinstance(node, ast.ClassDef):
            scopes += [(f"pymethod:{rel}:{node.name}.{m.name}", m)
                       for m in node.body if isinstance(m, _FUNC)]
    owned: set[int] = set()
    for caller, fn in scopes:
        for c in ast.walk(fn):
            owned.add(id(c))
    module_level = [c for c in ast.walk(tree) if id(c) not in owned]
    seen_calls: set[tuple] = set()
    for caller, body in scopes + [(mod, None)]:
        walk = ast.walk(body) if body is not None else iter(module_level)
        for c in walk:
            if not isinstance(c, ast.Call):
                continue
            f = c.func
            if isinstance(f, ast.Name):
                if f.id in top_funcs and caller != mod:
                    tgt = f"pyfunc:{rel}:{f.id}"
                    if tgt != caller and (caller, tgt) not in seen_calls:
                        seen_calls.add((caller, tgt))
                        edges.append({"source": caller, "target": tgt, "relation": "calls",
                                      "confidence": "INFERRED", "confidence_score": 0.85})
                elif f.id in bind and f.id not in top_funcs:
                    pending.append([caller, None, f.id])
            elif (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                  and f.value.id in ns):
                pending.append([caller, f.value.id, f.attr])
    top = {nd["label"]: nd["id"] for nd in nodes
           if nd["type"] in ("function", "class") and nd["id"].split(":", 1)[0] in ("pyfunc", "pyclass")}
    xref = {"rel": rel, "top": top, "bind": bind, "ns": ns, "reexp": bind, "star": [],
            "default": None, "pending": pending}
    return {"nodes": nodes, "edges": edges, "xref": xref}
