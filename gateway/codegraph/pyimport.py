"""Conservative first-party Python import resolution."""
from __future__ import annotations

import ast
import io
import posixpath as pp
import sys
import tokenize

STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
_TAINT = frozenset("""
    sys importlib __import__ __path__ __dict__ __spec__ __loader__ __getattr__
    __builtins__ builtins setattr delattr globals vars locals exec eval modules
    meta_path path_hooks site runpy lazy
""".split())
_IMPORTS = (ast.Import, ast.ImportFrom)


def parse_python(source):
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (SyntaxError, tokenize.TokenError):
        tokens = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        if sys.version_info >= (3, 15):
            raise
        # A modifier starts a statement, even across a physical line break.
        previous = tokenize.TokenInfo(tokenize.NEWLINE, "", (1, 0), (1, 0), "")
        edits = []
        for a, b in zip(tokens, tokens[1:]):
            if (a.type == b.type == tokenize.NAME and a.string == "lazy"
                    and b.string in {"import", "from"}
                    and (previous.type in {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT}
                         or previous.string in {";", ":"})):
                edits.append((a.start, b.start))
            previous = a
        if not edits:
            raise
        lines = io.StringIO(source).readlines()
        for (start, col), (end, end_col) in reversed(edits):
            lines[start - 1:end] = [lines[start - 1][:col] + "\\\n" * (end - start)
                                    + lines[end - 1][end_col:]]
        tree = ast.parse("".join(lines))
    tree.import_tainted = not tokens or any(t.type == tokenize.NAME and t.string in _TAINT for t in tokens)
    return tree


def attribute_writes(tree):
    return any(isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del))
               for n in ast.walk(tree))


class PythonImports:
    def __init__(self, files, read, anchor="", dirs=None):
        self.files = set(files)
        self.read = read
        self.anchor = anchor if anchor.isidentifier() else ""
        self.initializers = {}
        self.candidates = {}
        dirs = all_dirs(self.files) if dirs is None else dirs
        if self.anchor and "__init__.py" not in self.files:
            self._add(self.anchor, "/")
        for rel in sorted(self.files):
            if rel == "__init__.py":
                if self.anchor:
                    self._add(self.anchor, rel)
            elif rel.endswith(".py"):
                base = rel[:-len("/__init__.py")] if rel.endswith("/__init__.py") else rel[:-3]
                self._index(base, rel)
        for base in sorted(dirs):
            if f"{base}/__init__.py" not in self.files:
                self._index(base, base + "/")

    def _index(self, base, rel):
        parts = base.split("/")
        for start in range(len(parts)):
            tail = parts[start:]
            if all(part.isidentifier() for part in tail):
                self._add(".".join(tail), rel)
        if self.anchor and all(part.isidentifier() for part in parts):
            self._add(".".join([self.anchor, *parts]), rel)

    def _add(self, dotted, rel):
        self.candidates.setdefault(dotted, []).append(rel)

    def _initializer(self, rel):
        if rel not in self.initializers:
            names = None
            try:
                tree = parse_python(self.read(rel))
                body = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
                if not tree.import_tainted and all(
                    isinstance(n, ast.ImportFrom) and n.module == "__future__" and not n.level
                    for n in body
                ):
                    names = {a.asname or a.name for n in body for a in n.names}
            except (OSError, SyntaxError, UnicodeError, ValueError):
                pass
            self.initializers[rel] = names
        return self.initializers[rel]

    def absolute(self, dotted):
        hit, uncertain = find_module(dotted, self.candidates)
        parts = dotted.split(".")
        uncertain |= bool(hit) and parts[0] in STDLIB
        for end in range(1, len(parts)):
            prefix = ".".join(parts[:end])
            if not hit and prefix not in self.candidates:
                continue
            init, ambiguous = find_module(prefix, self.candidates)
            if ambiguous or not init or pp.basename(init) != "__init__.py" or self._initializer(init) is None:
                return hit, True
        if hit and pp.basename(hit) == "__init__.py":
            uncertain |= self._initializer(hit) is None
        return hit, uncertain

    def from_names(self, rel, module, level, names, *, writes=False):
        dotted = module or ""
        unsafe_relative = False
        if level:
            base = pp.dirname(rel)
            for _ in range(level - 1):
                if not base:
                    yield from ((name, (None,), True, False) for name in names)
                    return
                base = pp.dirname(base)
            prefix = base.replace("/", ".")
            if self.anchor and "__init__.py" in self.files:
                prefix = ".".join(filter(None, (self.anchor, prefix)))
            source = pp.dirname(rel)
            while source:
                init = f"{source}/__init__.py"
                unsafe_relative |= init not in self.files or self._initializer(init) is None
                source = pp.dirname(source)
            unsafe_relative |= not prefix
            dotted = ".".join(filter(None, (prefix, dotted)))

        base, uncertain = self.absolute(dotted)
        package = bool(base and pp.basename(base) == "__init__.py")
        for name in names:
            if name == "*":
                yield name, (base,), True, False
            elif package or not base:
                hit, unsure = self.absolute(f"{dotted}.{name}" if dotted else name)
                known_attr = package and (name in (self._initializer(base) or ()) or name.startswith("__"))
                unsafe = uncertain or unsure or unsafe_relative or (level > 0 and not hit)
                yield name, (hit or base,), unsafe or (package and (writes or not hit or known_attr)), False
            else:
                yield name, (base,), uncertain or unsafe_relative, True

    def imports(self, tree, rel):
        direct = set(tree.body)
        writes = attribute_writes(tree)
        for node in ast.walk(tree):
            if not isinstance(node, _IMPORTS):
                continue
            uncertain = tree.import_tainted or node not in direct
            if isinstance(node, ast.Import):
                for alias in node.names:
                    hit, unsure = self.absolute(alias.name)
                    yield node, alias, alias.name, (hit,), uncertain or unsure, False
            else:
                label = "." * node.level + (node.module or "")
                targets = self.from_names(rel, node.module, node.level, [a.name for a in node.names],
                                          writes=writes)
                for alias, (_, hits, unsure, attr) in zip(node.names, targets):
                    yield node, alias, label, hits, uncertain or unsure, attr


def find_module(dotted, candidates):
    """Choose a tracked candidate for display and report collisions or namespaces."""
    matches = candidates.get(dotted, ())
    candidate = next((rel for rel in matches if not rel.endswith("/")), None)
    return candidate, bool(matches) and (len(matches) != 1 or candidate is None)


def all_dirs(files) -> set:
    """Every directory that holds a tracked file, at any depth."""
    out = set()
    for f in files:
        d = pp.dirname(f)
        while d and d not in out:
            out.add(d)
            d = pp.dirname(d)
    return out
