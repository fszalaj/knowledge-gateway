"""Resolve first-party import specifiers to ``module:<rel>`` file nodes.

Without this, every import points at a phantom ``extmodule:<name>`` node, so import
edges never reach the real first-party file: ``god_nodes`` degree then tracks file
size instead of fan-in, and ``graph_shortest_path`` between first-party modules routes
through shared phantom nodes (noise). This maps a specifier to a first-party file
rel-path *within the graphed root*:

  - Python: absolute dotted (``pkg.mod[.submod]``) and relative (``from . / .. import``),
    honoring the graphed-root package anchor (``root.name``) and from-import submodules.
  - TS/JS: relative (``./`` ``../``), ``tsconfig.json`` ``paths`` / ``baseUrl`` aliases, and
    extensionless / ``.js``->``.ts(x)`` / ``index`` resolution.

Specifiers that do not resolve to a graphed file fall back to ``extmodule`` (external /
third-party), exactly as before. Pure stdlib (no networkx) so it imports without the
[graph] extra. See wiki: "code-graph import resolution".
"""
from __future__ import annotations

import ast
import json
import posixpath as pp
import sys

# TS/JS module-resolution extension order (extensionless + .js->.ts(x) + index files).
_TS_EXTS = (".ts", ".tsx", ".d.ts", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json")
_TS_INDEX_EXTS = (".ts", ".tsx", ".d.ts", ".js", ".jsx", ".mjs", ".cjs")
# an explicit .js-family specifier may point at its .ts source (TS / NodeNext)
_JS_TO_TS = ((".js", (".ts", ".tsx")), (".jsx", (".tsx",)), (".mjs", (".mts",)), (".cjs", (".cts",)))
TS_LANGS = {"javascript", "typescript", "tsx"}  # langs whose specifiers we resolve
_STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
_MAX_TSCONFIG_UP = 4  # search the root + up to N parents for a tsconfig/jsconfig


def _skip_ws_comments(text: str, j: int, n: int) -> int:
    """Index of the next significant char at/after j, skipping whitespace and // /*..*/ comments."""
    while j < n:
        ch = text[j]
        if ch in " \t\r\n":
            j += 1
        elif ch == "/" and j + 1 < n and text[j + 1] == "/":
            j += 2
            while j < n and text[j] != "\n":
                j += 1
        elif ch == "/" and j + 1 < n and text[j + 1] == "*":
            j += 2
            while j + 1 < n and not (text[j] == "*" and text[j + 1] == "/"):
                j += 1
            j += 2
        else:
            break
    return j


def _strip_jsonc(text: str) -> str:
    """Make a tsconfig parseable by json: drop // and /*..*/ comments and trailing commas.

    A string-aware char scanner (not a regex): // and /* inside string values such as
    "@/*", "./src/*" or "**/*.ts" are kept (they appear in every Next.js tsconfig); a comma
    is dropped only when the next significant token is } or ] - so a comma inside a string,
    or one followed by a comment then a brace, is handled correctly.
    """
    out: list[str] = []
    i, n, in_str = 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:  # keep the escaped char verbatim
                out.append(text[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
            i += 1; continue
        if c == '"':
            in_str = True; out.append(c); i += 1; continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":      # line comment
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":      # block comment
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if c == ",":
            j = _skip_ws_comments(text, i + 1, n)
            if j < n and text[j] in "}]":
                i += 1; continue                               # trailing comma -> drop
            out.append(c); i += 1; continue
        out.append(c); i += 1
    return "".join(out)


def _path_values(node, rel: str, env: dict[str, set[str]]) -> set[str]:
    """Repo-relative paths a simple path expression can evaluate to (empty when unknown).

    Understands ``__file__``, ``Path(...)``, ``.resolve()``/``.absolute()``, ``.parent``,
    ``.parents[N]``, ``/ 'literal'``, ``str()``/``os.fspath()``, ``os.path.dirname/join/
    abspath/realpath``, names assigned from such expressions and both arms of ``a if c else b``.
    A value that leaves the repository is dropped.
    """
    def ev(n) -> set[str]:
        if isinstance(n, ast.Name):
            if n.id == "__file__":
                return {rel}
            return set(env.get(n.id, ()))
        if isinstance(n, ast.IfExp):
            return ev(n.body) | ev(n.orelse)
        if isinstance(n, ast.Attribute):
            if n.attr == "parent":
                return {pp.dirname(v) for v in ev(n.value)}
            return set()
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Attribute) and n.value.attr == "parents":
            k = n.slice
            if isinstance(k, ast.Constant) and isinstance(k.value, int) and k.value >= 0:
                out = set()
                for v in ev(n.value.value):
                    for _ in range(k.value + 1):
                        if not v:
                            v = None
                            break
                        v = pp.dirname(v)
                    if v is not None:
                        out.add(v)
                return out
            return set()
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
            if isinstance(n.right, ast.Constant) and isinstance(n.right.value, str):
                return {pp.join(v, n.right.value) for v in ev(n.left)}
            return set()
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else (
                f.attr if isinstance(f, ast.Attribute) else "")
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
        if v == ".":
            v = ""
        if v == ".." or v.startswith("../") or v.startswith("/"):
            continue
        out.add(v)
    return out


def script_search_dirs(tree, rel: str) -> tuple[list[str], list[str]]:
    """In-repo directories a Python file adds to sys.path: (prepended, appended), in lookup order.

    Static and conservative: only ``sys.path.insert(i, <path expr>)`` and
    ``sys.path.append(<path expr>)`` whose expression `_path_values` can evaluate count.
    """
    env: dict[str, set[str]] = {}
    for _ in range(2):  # a second pass picks up names assigned from later-defined names
        for n in ast.walk(tree):
            targets = n.targets if isinstance(n, ast.Assign) else (
                [n.target] if isinstance(n, ast.AnnAssign) and n.value is not None else [])
            for t in targets:
                if isinstance(t, ast.Name):
                    vals = _path_values(n.value, rel, env)
                    if vals:
                        env[t.id] = env.get(t.id, set()) | vals
    inserted: list[str] = []
    appended: list[str] = []
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr in ("insert", "append") and isinstance(n.func.value, ast.Attribute)
             and n.func.value.attr == "path" and isinstance(n.func.value.value, ast.Name)
             and n.func.value.value.id == "sys"]
    for c in sorted(calls, key=lambda c: (c.lineno, c.col_offset)):
        arg = c.args[-1] if c.args else None
        if arg is None or (c.func.attr == "insert" and len(c.args) != 2):
            continue
        vals = sorted(_path_values(arg, rel, env))
        (inserted if c.func.attr == "insert" else appended).extend(vals)
    prepended = list(dict.fromkeys(reversed(inserted)))  # the last insert(0, ...) is searched first
    return prepended, [d for d in dict.fromkeys(appended) if d not in prepended]


def _dotted(parts) -> str:
    """['pkg', 'mod.py'] -> 'pkg.mod'; a package's __init__.py is the package itself."""
    return ".".join(parts[:-1] if parts[-1] == "__init__.py" else parts[:-1] + [parts[-1][:-3]])


class ImportResolver:
    """Maps import specifiers to first-party ``module:<rel>`` nodes; built once per graph.

    `root` is the (absolute) graphed source dir; `rels` are the posix rel-paths of every
    file that the build will actually parse (so a resolved target always has a real node).
    """

    def __init__(self, root, rels):
        self._root = pp.normpath(str(root).replace("\\", "/"))
        self.rels = set(rels)
        self._anchor = pp.basename(self._root)
        self._py = self._build_py_index()
        self._dirs: dict[str, tuple[list[str], list[str]]] = {}
        self._ts_paths, self._ts_path_base, self._ts_baseurl = self._load_tsconfig()

    # ---------------------------------------------------------------- Python
    def _build_py_index(self) -> dict:
        """dotted module path -> rel, under both the root and root.name (parent-on-path)."""
        exact: dict[str, str] = {}
        inferred: dict[str, str] = {}
        for rel in sorted(self.rels):  # sorted -> deterministic when foo.py and foo/__init__.py coexist
            if not rel.endswith(".py"):
                continue
            parts = rel.split("/")
            dotted = _dotted(parts)
            if not dotted:
                continue
            exact.setdefault(dotted, rel)
            inferred.setdefault(f"{self._anchor}.{dotted}", rel)
            # The one inferred layout worth guessing: with the setuptools src-layout only
            # `src/` is on sys.path, so `src/pkg/mod.py` is imported as `pkg.mod`. No other
            # prefix is inferred - stripping up to any directory that happens to hold an
            # __init__.py invents `sub.mod` for a plain `pkg/sub/mod.py`, and lets an
            # `examples/pkg` shadow the real `pkg`. No __init__.py is required here, so a
            # namespace package under src/ keeps its full dotted path.
            if parts[0] == "src" and len(parts) > 1:
                tail = _dotted(parts[1:])
                if tail:
                    inferred.setdefault(tail, rel)
        return {**inferred, **exact}  # an exact path always wins over an inferred one

    def set_search_dirs(self, importer_rel: str, dirs: tuple[list[str], list[str]]) -> None:
        """Record the in-repo directories a file puts on sys.path: (prepended, appended)."""
        if dirs[0] or dirs[1]:
            self._dirs[importer_rel] = dirs

    def resolve_py_abs(self, dotted: str | None, importer_rel: str | None = None) -> str | None:
        """`import a.b.c` -> rel of that module/package, or None if not first-party.

        With `importer_rel`, the name is looked up the way the interpreter would for that file:
        directories it inserts into sys.path first, then its own directory when it is a plain
        script directory (``python scripts/x.py`` puts ``scripts/`` first, ahead of the standard
        library), then the repository-root dotted path, then a package's own directory and the
        directories it appends to sys.path.
        """
        if not dotted:
            return None
        if not importer_rel:
            return self._py.get(dotted)
        path = dotted.replace(".", "/")
        here = pp.dirname(importer_rel)
        in_package = bool(here) and f"{here}/__init__.py" in self.rels
        prepended, appended = self._dirs.get(importer_rel, ([], []))
        first = [*prepended, *([] if in_package else [here])]
        last = [*([here] if in_package else []), *appended]
        for d in first:
            hit = self._py_file(pp.join(d, path) if d else path)
            if hit:
                return hit
        hit = self._py.get(dotted)
        if hit:
            return hit
        for d in last:
            hit = self._py_file(pp.join(d, path) if d else path)
            if hit and dotted.split(".")[0] not in _STDLIB:
                return hit
        return None

    def _py_file(self, base: str) -> str | None:
        base = base.strip("/")
        if not base:
            return None
        if base + ".py" in self.rels:
            return base + ".py"
        if base + "/__init__.py" in self.rels:
            return base + "/__init__.py"
        return None

    def resolve_py_from(self, importer_rel: str, module: str | None, level: int,
                        names: list[str]) -> list[str]:
        """`from [.|..]module import n1, n2` -> rels of first-party submodules/package.

        A submodule (``module.ni`` is itself a file) is preferred so the edge is precise;
        symbols that are not submodules attach one edge to the package/module instead.
        """
        real = [n for n in (names or []) if n and n != "*"]
        resolved: list[str] = []
        if level and level > 0:  # relative: walk up from the importer's package dir
            base = pp.dirname(importer_rel)
            for _ in range(level - 1):
                if not base:  # walked above the graphed root -> cannot resolve
                    return []
                base = pp.dirname(base)
            target = pp.normpath(pp.join(base, module.replace(".", "/"))) if module else base
            if target == ".":
                target = ""
            pkg = self._py_file(target)
            for nm in real:
                sm = self._py_file(pp.join(target, nm) if target else nm)
                if sm:
                    resolved.append(sm)
            if pkg and pkg not in resolved and (not real or len(resolved) < len(real)):
                resolved.append(pkg)
        elif module:  # absolute (or a sibling of a script importer)
            for nm in real:
                r = self.resolve_py_abs(f"{module}.{nm}", importer_rel)
                if r:
                    resolved.append(r)
            pkg = self.resolve_py_abs(module, importer_rel)
            if pkg and pkg not in resolved and (not real or len(resolved) < len(real)):
                resolved.append(pkg)
        return list(dict.fromkeys(resolved))

    # ----------------------------------------------------------------- TS/JS
    def _load_tsconfig(self):
        """Nearest tsconfig/jsconfig at root..parents -> (paths, paths-base-abs, baseUrl-abs).

        baseUrl-abs is None when baseUrl is absent (so bare specifiers are not resolved
        against it - only explicit `paths` aliases and relative imports are).
        """
        d = self._root
        for _ in range(_MAX_TSCONFIG_UP + 1):
            for name in ("tsconfig.json", "jsconfig.json"):
                try:
                    with open(pp.join(d, name), encoding="utf-8", errors="replace") as fh:
                        cfg = json.loads(_strip_jsonc(fh.read()))
                except (OSError, ValueError):
                    cfg = None
                if isinstance(cfg, dict):  # tolerate type-wrong configs (don't abort the build)
                    co = cfg.get("compilerOptions")
                    co = co if isinstance(co, dict) else {}
                    baseurl = co.get("baseUrl")
                    baseurl = baseurl if isinstance(baseurl, str) else None
                    paths = co.get("paths")
                    paths = paths if isinstance(paths, dict) else {}
                    base = pp.normpath(pp.join(d, baseurl)) if baseurl else d
                    return paths, base, (base if baseurl else None)
            nd = pp.dirname(d)
            if nd == d:
                break
            d = nd
        return {}, self._root, None

    def _probe(self, cand_abs: str) -> str | None:
        """An absolute candidate path (maybe extensionless) -> a rel in `rels`, or None."""
        rel = pp.relpath(cand_abs, self._root)
        if rel == ".." or rel.startswith("../"):  # escapes the graphed root -> external
            return None
        rel = "" if rel == "." else rel
        for jsext, tsexts in _JS_TO_TS:  # a .js specifier prefers its .ts source (TS resolves ./x.js -> ./x.ts)
            if rel.endswith(jsext):
                for te in tsexts:
                    if rel[: -len(jsext)] + te in self.rels:
                        return rel[: -len(jsext)] + te
                break  # only one jsext can match
        if rel in self.rels:
            return rel
        for e in _TS_EXTS:
            if rel + e in self.rels:
                return rel + e
        for e in _TS_INDEX_EXTS:
            if pp.join(rel, "index" + e) in self.rels:
                return pp.join(rel, "index" + e)
        return None

    def _alias_targets(self, spec: str):
        for pat, tgts in self._ts_paths.items():
            if isinstance(tgts, str):
                tgts = [tgts]
            elif not isinstance(tgts, (list, tuple)):
                continue
            tgts = [t for t in tgts if isinstance(t, str)]
            if pat.endswith("/*"):
                pre = pat[:-1]  # "@/*" -> "@/"
                if spec.startswith(pre):
                    tail = spec[len(pre):]
                    for t in tgts:
                        sub = (t[:-1] + tail) if t.endswith("*") else t
                        yield pp.normpath(pp.join(self._ts_path_base, sub))
            elif pat == spec:
                for t in tgts:
                    yield pp.normpath(pp.join(self._ts_path_base, t))

    def resolve_ts(self, importer_rel: str, spec: str) -> str | None:
        """A JS/TS import specifier -> first-party rel, or None (external/unresolved)."""
        spec = (spec or "").strip()
        if not spec or "://" in spec or spec.startswith(("data:", "node:", "#")):
            return None
        if spec.startswith("."):  # relative to the importer
            base = pp.dirname(pp.join(self._root, importer_rel))
            return self._probe(pp.normpath(pp.join(base, spec)))
        for cand in self._alias_targets(spec):  # tsconfig paths alias
            hit = self._probe(cand)
            if hit:
                return hit
        if self._ts_baseurl is not None:  # non-relative baseUrl resolution
            return self._probe(pp.normpath(pp.join(self._ts_baseurl, spec)))
        return None
