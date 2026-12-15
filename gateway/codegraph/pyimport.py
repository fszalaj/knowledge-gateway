"""Conservative first-party Python import resolution."""
from __future__ import annotations

import ast
import io
import posixpath as pp
import sys
import tokenize
from unicodedata import normalize

STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
_TAINT = frozenset("""
    sys importlib __import__ __path__ __dict__ __spec__ __loader__ __getattr__ __package__
    __builtins__ builtins setattr delattr globals vars locals exec eval modules
    meta_path path_hooks site runpy lazy
""".split())
_IMPORTS = (ast.Import, ast.ImportFrom)
_SETTERS = {"setattr", "delattr", "__setattr__", "__delattr__"}
_GETTERS = {"getattr", "__getattribute__", "__getattr__"}


def _identifier(name):
    return normalize("NFKC", name)


def _private(name):
    return name.startswith("__")


def _read_python(path):
    try:
        with tokenize.open(path) as source:
            return source.read()
    except (SyntaxError, UnicodeError, LookupError):
        return None


def _legacy_lazy(source, tokens):
    edits = []
    previous = None
    for a, b in zip(tokens, tokens[1:]):
        if (a.type == b.type == tokenize.NAME and a.string == "lazy"
                and b.string in {"import", "from"}
                and (previous is None or previous.type in {tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT}
                     or previous.string in {";", ":"})):
            edits.append((a.start, b.start))
        if a.type not in {tokenize.COMMENT, tokenize.NL}:
            previous = a
    if not edits:
        return None
    lines = io.StringIO(source).readlines()
    for (start, col), (end, end_col) in reversed(edits):
        lines[start - 1:end] = [lines[start - 1][:col] + "\\\n" * (end - start)
                                + lines[end - 1][end_col:]]
    return ast.parse("".join(lines))


def parse_python(source):
    if source is None:
        tree = ast.Module(body=[], type_ignores=[])
        tree.import_tainted = tree.import_unavailable = True
        return tree
    tokens = []
    token_error = False
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NAME:
                token = token._replace(string=_identifier(token.string))
            tokens.append(token)
    except (SyntaxError, tokenize.TokenError):
        token_error = True
    names = {t.string for t in tokens if t.type == tokenize.NAME}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        if sys.version_info >= (3, 15) or "lazy" not in names:
            raise
        try:
            tree = _legacy_lazy(source, tokens)
        except SyntaxError:
            return parse_python(None)
        if tree is None:
            return parse_python(None)
    nodes = list(ast.walk(tree))
    # Older tokenizers do not expose identifiers inside f-strings.
    names.update(n.id for n in nodes if isinstance(n, ast.Name))
    names.update(n.attr for n in nodes if isinstance(n, ast.Attribute))
    tree.import_lazy = "lazy" in names
    tree.import_unavailable = False
    tree.import_tainted = (token_error or bool(names & _TAINT) or tree.import_lazy
                           or any(_reflects_imports(n) for n in nodes))
    return tree


def _string(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _reflection(node):
    if isinstance(node, ast.Call):
        f = node.func
        if isinstance(f, ast.Name) and f.id in _SETTERS | _GETTERS and len(node.args) >= 2:
            return f.id, node.args[0], _string(node.args[1])
        if isinstance(f, ast.Attribute) and f.attr in _SETTERS | _GETTERS and node.args:
            if f.attr.startswith("__"):
                bound_args = 2 if f.attr == "__setattr__" else 1
                if len(node.args) == bound_args:
                    return f.attr, f.value, _string(node.args[0])
            if len(node.args) >= 2:
                return f.attr, node.args[0], _string(node.args[1])
    return "", None, None


def _reflects_imports(node):
    op, _, name = _reflection(node)
    if name is None:
        return False
    name = _identifier(name)
    return op in _SETTERS or _private(name) or name in _TAINT


def _attribute_write(node):
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.value, node.attr
    op, receiver, name = _reflection(node)
    return (receiver, name) if op in _SETTERS else (None, None)


def attribute_writes(tree):
    return any(_attribute_write(n)[0] is not None for n in ast.walk(tree))


def _dotted(node):
    names = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        names.append(node.id)
        return ".".join(reversed(names))
    return ""


class PythonImports:
    def __init__(self, files, read, anchor="", dirs=None, *, root=None):
        self.files = set(files)
        self.read = read
        self.anchor = anchor if anchor.isidentifier() else ""
        self.unsafe_root = "." in anchor or (root is not None and root.is_symlink())
        dirs = all_dirs(self.files) if dirs is None else set(dirs)
        self.links = {rel for rel in self.files | dirs if root is not None
                      and (root / rel).is_symlink()}
        self.trees = {}
        self.initializers = {}
        self.candidates = {}
        self.module_names = {}
        self.self_imports = set()
        self.modified = set()
        self.written_members = set()
        self.cache_unknown = False
        self.scanned = False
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
        for link in sorted(self.links - dirs):
            self._index(link, link + "/")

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
        self.module_names.setdefault(rel, set()).add(dotted)

    def linked(self, rel):
        while rel:
            if rel in self.links:
                return True
            rel = pp.dirname(rel)
        return False

    def tree(self, rel):
        if rel not in self.trees:
            try:
                self.trees[rel] = parse_python(self.read(rel))
            except (OSError, SyntaxError, ValueError) as exc:
                self.trees[rel] = (type(exc), exc.args)
        tree = self.trees[rel]
        if isinstance(tree, tuple):
            kind, args = tree
            raise kind(*args)
        return tree

    def _initializer(self, rel):
        if rel not in self.initializers:
            names = None
            try:
                tree = self.tree(rel)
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

    def _relative(self, rel, module, level):
        if not level:
            return module or ""
        base = pp.dirname(rel).split("/") if pp.dirname(rel) else []
        if self.anchor and "__init__.py" in self.files:
            base.insert(0, self.anchor)
        if level > len(base) or any("." in part for part in base):
            return None
        return ".".join(base[:len(base) + 1 - level] + ([module] if module else []))

    def _scan(self):
        if self.scanned:
            return
        self.scanned = True
        for rel in sorted(self.files):
            if not rel.endswith(".py") or self.linked(rel):
                continue
            try:
                tree = self.tree(rel)
            except (OSError, SyntaxError, ValueError):
                continue
            self._effects(rel, list(ast.walk(tree)))

    def _effects(self, rel, nodes):
        aliases = {"sys": {"sys"}}
        assignments = []
        for node in nodes:
            if isinstance(node, ast.Import):
                targets = [(a.asname or a.name.split(".")[0], a.name,
                            a.name if a.asname else a.name.split(".")[0]) for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = self._relative(rel, node.module, node.level)
                if base is None:
                    continue
                targets = [(a.asname or a.name, ".".join(filter(None, (base, a.name))),
                            ".".join(filter(None, (base, a.name)))) for a in node.names]
                if base in self.module_names.get(rel, ()):
                    self.self_imports.add(rel)
            else:
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(node.value, (ast.Tuple, ast.List)):
                            if len(target.elts) == len(node.value.elts):
                                assignments.extend(zip(target.elts, node.value.elts))
                        else:
                            assignments.append((target, node.value))
                continue
            for name, imported, bound in targets:
                if imported in self.module_names.get(rel, ()):
                    self.self_imports.add(rel)
                if bound == "sys" or bound == "sys.modules" or bound in self.candidates:
                    aliases.setdefault(name, set()).add(bound)

        def origins(node):
            base, dot, suffix = _dotted(node).partition(".")
            return {name + dot + suffix for name in aliases.get(base, ())}

        # Simple assignment aliases can carry module objects.
        changed = True
        while changed:
            changed = False
            for target, value in assignments:
                if isinstance(target, ast.Name):
                    options = {name for name in origins(value)
                               if name in self.candidates or name in {"sys", "sys.modules"}}
                    known = aliases.setdefault(target.id, set())
                    changed |= bool(options - known)
                    known.update(options)
        for node in nodes:
            receiver, name = _attribute_write(node)
            if name is not None:
                self.written_members.add(_identifier(name))
            if receiver is not None:
                for module in origins(receiver) & self.candidates.keys():
                    self.modified.add(module)
                    for path in self.candidates[module]:
                        self.modified.update(self.module_names[path])
            if (isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del))
                    and "sys.modules" in origins(node.value)):
                key = _string(node.slice)
                if key is None:
                    self.cache_unknown = True
                else:
                    self.modified.add(key)

    def uncertain_file(self, rel):
        self._scan()
        return self.unsafe_root or self.linked(rel) or rel in self.self_imports or any(
            "." in part for part in pp.dirname(rel).split("/"))

    def absolute(self, dotted):
        self._scan()
        dotted = _identifier(dotted)
        hit, uncertain = find_module(dotted, self.candidates)
        parts = dotted.split(".")
        uncertain |= (self.cache_unknown or (bool(hit) and parts[0] in STDLIB)
                      or any(_private(part) and part.endswith("__") for part in parts))
        uncertain |= any(".".join(parts[:end]) in self.modified for end in range(1, len(parts) + 1))
        if hit:
            uncertain |= self.uncertain_file(hit)
            if not uncertain:
                try:
                    tree = self.tree(hit)
                    uncertain |= tree.import_unavailable or tree.import_lazy
                except (OSError, SyntaxError, ValueError):
                    uncertain = True
        for end in range(1, len(parts)):
            prefix = ".".join(parts[:end])
            if not hit and prefix not in self.candidates:
                continue
            init, ambiguous = find_module(prefix, self.candidates)
            if (ambiguous or not init or self.uncertain_file(init)
                    or pp.basename(init) != "__init__.py" or self._initializer(init) is None):
                return hit, True
        if hit and not uncertain and pp.basename(hit) == "__init__.py":
            uncertain |= self._initializer(hit) is None
        return hit, uncertain

    def from_names(self, rel, module, level, names, *, writes=False):
        dotted = self._relative(rel, module, level)
        if dotted is None:
            yield from ((name, (None,), True, False) for name in names)
            return
        unsafe_relative = False
        if level:
            source = pp.dirname(rel)
            while source:
                init = f"{source}/__init__.py"
                unsafe_relative |= (init not in self.files or self.uncertain_file(init)
                                    or self._initializer(init) is None)
                source = pp.dirname(source)

        base, uncertain = self.absolute(dotted)
        package = bool(base and pp.basename(base) == "__init__.py")
        for name in names:
            if name == "*":
                yield name, (base,), True, False
            elif package or not base:
                hit, unsure = self.absolute(f"{dotted}.{name}" if dotted else name)
                known_attr = package and (uncertain or name in (self._initializer(base) or ()) or _private(name))
                unsafe = uncertain or unsure or unsafe_relative or (level > 0 and not hit)
                yield name, (hit or base,), unsafe or (package and (writes or not hit or known_attr)), False
            else:
                yield name, (base,), uncertain or unsafe_relative, True

    def imports(self, tree, rel):
        direct = set(tree.body)
        writes = attribute_writes(tree)
        tainted = tree.import_tainted or self.uncertain_file(rel)
        for node in ast.walk(tree):
            if not isinstance(node, _IMPORTS):
                continue
            uncertain = tainted or node not in direct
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
