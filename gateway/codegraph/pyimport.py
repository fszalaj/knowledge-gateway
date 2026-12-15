"""Conservative first-party Python import resolution shared by the graph validators."""
from __future__ import annotations

import _imp
import ast
import builtins
import io
import posixpath as pp
import sys
import tokenize

STDLIB = frozenset(getattr(sys, "stdlib_module_names", ()))
FIXED = frozenset(sys.builtin_module_names) | frozenset(n for n in STDLIB if _imp.is_frozen(n)) | frozenset({
    "abc", "codecs", "encodings", "genericpath", "io", "ntpath", "os", "posixpath", "site", "stat",
    "_collections_abc", "_sitebuiltins", "_distutils_hack", "zipimport",
    "__hello__", "__phello__", "_frozen_importlib", "_frozen_importlib_external"})
END = (1 << 30, 0)
_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)
_IMPORTS = (ast.Import, ast.ImportFrom)


def parse_python(source):
    try:
        return ast.parse(source)
    except SyntaxError as error:
        if sys.version_info >= (3, 15) or "lazy" not in source:
            raise
        # Older parsers need the modifier removed.
        try:
            tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
        except tokenize.TokenError:
            raise error from None
        edits = [(a.start, b.start) for a, b in zip(tokens, tokens[1:])
                 if a.string == "lazy" and b.string in {"import", "from"} and a.end[0] == b.start[0]]
        if not edits:
            raise
        lines = source.splitlines(keepends=True)
        positions, removed = set(), {}
        for (row, start), (_, end) in edits:
            col = start - removed.get(row, 0)
            line = lines[row - 1]
            positions.add((row, len(line[:col].encode())))
            lines[row - 1] = line[:col] + line[col + end - start:]
            removed[row] = removed.get(row, 0) + end - start
        tree = ast.parse("".join(lines))
        for node in ast.walk(tree):
            if isinstance(node, _IMPORTS) and _pos(node) in positions:
                node.is_lazy = True
        return tree


def _pos(node):
    return node.lineno, node.col_offset


def _change(pos, soft, hard):
    return 2 if pos > hard else int(pos > soft)


def _bindings(node):
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node.id]
    if isinstance(node, (*_FUNCS, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)):
        return [node.name] if node.name else []
    if isinstance(node, _IMPORTS):
        return [a.asname or a.name.split(".")[0] for a in node.names]
    if isinstance(node, ast.MatchMapping) and node.rest:
        return [node.rest]
    if isinstance(node, ast.arg):
        return [node.arg]
    return []


def _block(field):
    return isinstance(field, list) and field and isinstance(field[0], ast.stmt)


def _literal_branch(node):
    if isinstance(node, ast.If) and isinstance(node.test, ast.Constant):
        return "body" if node.test.value else "orelse"
    return None


def _stops(stmt):
    if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
        return True
    if isinstance(stmt, ast.If):
        branch = _literal_branch(stmt)
        if branch:
            return any(_stops(child) for child in getattr(stmt, branch))
        return all(any(_stops(child) for child in body) for body in (stmt.body, stmt.orelse))
    return False


def statement_paths(tree):
    """IDs on the module's straight path, and IDs in unreachable statements."""
    plain, dead = set(), set()
    stack = [(tree, True, True)]
    while stack:
        node, straight, live = stack.pop()
        if not live:
            dead.add(id(node))
        elif straight:
            plain.add(id(node))
        branch = _literal_branch(node)
        for key, value in ast.iter_fields(node):
            if _block(value):
                direct = isinstance(node, ast.Module) or key == branch
                active = live and (branch is None or key == branch)
                for stmt in value:
                    stack.append((stmt, straight and direct, active))
                    if _stops(stmt):
                        active = False
                    if isinstance(stmt, (ast.With, ast.AsyncWith, ast.Try, getattr(ast, "TryStar", ast.Try))):
                        straight = False
            elif isinstance(value, list):
                stack.extend((child, False, live) for child in value if isinstance(child, ast.AST))
            elif isinstance(value, ast.AST):
                stack.append((value, False, live))
    return plain, dead


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([node.id, *reversed(parts)])
    return ""


def _path_references(nodes):
    soft, hard = END, END
    sys_names = {"sys"}
    sys_imports = set()
    bindings = {}
    copies = {}
    for node in nodes:
        if isinstance(node, _IMPORTS):
            for alias, name in zip(node.names, _bindings(node)):
                bindings.setdefault(name, []).append(alias)
                if isinstance(node, ast.Import) and alias.name == "sys":
                    sys_names.add(name)
                    sys_imports.add(id(alias))
        else:
            for name in _bindings(node):
                bindings.setdefault(name, []).append(node)
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            value = _dotted(node.value)
            if value:
                copies.setdefault(value, []).extend(t for t in targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.arguments):
            positional = [*node.posonlyargs, *node.args]
            pairs = zip(positional[len(positional) - len(node.defaults):], node.defaults)
            for arg, default in (*pairs, *zip(node.kwonlyargs, node.kw_defaults)):
                if isinstance(default, ast.Name):
                    copies.setdefault(default.id, []).append(arg)

    imported_aliases = sys_names - {"sys"}
    if imported_aliases:
        hard = min((_pos(b) for b in bindings.get("*", ())), default=END)
    sys_dicts = set()
    safe = {}
    pending = list(sys_names)
    while pending:
        name = pending.pop()
        sys_dicts.update(t.id for t in copies.get(f"{name}.__dict__", ()))
        for target in copies.get(name, ()):
            local = target.id if isinstance(target, ast.Name) else target.arg
            safe.setdefault(local, set()).add(id(target))
            if local not in sys_names:
                sys_names.add(local)
                pending.append(local)
    for name in sys_names:
        writes = [b for b in bindings.get(name, ()) if id(b) not in sys_imports
                  and id(b) not in safe.get(name, ())]
        if writes:
            if name == "sys" or name not in imported_aliases:
                soft = min(soft, *(_pos(b) for b in writes))
            else:
                hard = min(hard, *(_pos(b) for b in bindings[name]))

    escaped = {id(child) for node in nodes for child in ast.iter_child_nodes(node)
               if isinstance(child, ast.Name)
               and not (isinstance(node, ast.Attribute) and node.value is child)}
    for node in nodes:
        protected = set()
        if isinstance(node, ast.ImportFrom) and not node.level:
            if node.module == "sys":
                if any(a.name in {"modules", "*"} for a in node.names):
                    hard = min(hard, _pos(node))
                if any(a.name == "path" for a in node.names):
                    soft = min(soft, _pos(node))
            names = [node.module, *(a.name for a in node.names if node.module == "builtins")]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
            protected = {a.name for a in node.names if a.asname in (None, "os") and a.name == "os"}
        else:
            names = []
        if isinstance(node, ast.ImportFrom) and any(name.split(".")[0] in {"importlib", "__import__"} for name in names):
            hard = min(hard, _pos(node))
        if any(name.split(".")[0] == "site" for name in names):
            soft = min(soft, _pos(next((a for a in node.names if a.name == "site"), node)))
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in {"importlib", "__import__"}:
                    hard = min(hard, _pos(alias))
        if isinstance(node, (ast.Name, ast.Attribute)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name in {"importlib", "__import__"}:
                hard = min(hard, _pos(node))
            if name in {"site", "PYTHONPATH"}:
                soft = min(soft, _pos(node))
            if isinstance(node, ast.Attribute):
                receiver = _dotted(node.value)
                if receiver in sys_names and name in {"path", "__dict__"}:
                    soft = min(soft, _pos(node))
                if receiver in sys_names and name == "modules":
                    hard = min(hard, _pos(node))
                if receiver in {"os", "os.path"} and isinstance(node.ctx, (ast.Store, ast.Del)):
                    soft = min(soft, _pos(node))
        if isinstance(node, ast.Constant):
            if node.value == "PYTHONPATH":
                soft = min(soft, _pos(node))
            if node.value in ("__import__", "importlib"):
                hard = min(hard, _pos(node))
        receiver, attr = "", None
        if isinstance(node, ast.Call) and node.args:
            func = _dotted(node.func).split(".")[-1]
            if func in {"getattr", "setattr", "delattr"} and len(node.args) >= 2:
                receiver, attr = _dotted(node.args[0]), node.args[1]
            elif isinstance(node.func, ast.Attribute):
                receiver, attr = _dotted(node.func.value), node.args[0]
        elif isinstance(node, ast.Subscript):
            receiver, attr = _dotted(node.value), node.slice
            if (isinstance(node.value, ast.Call) and _dotted(node.value.func) == "vars"
                    and node.value.args):
                receiver = f"{_dotted(node.value.args[0])}.__dict__"
        if isinstance(attr, ast.Constant):
            sys_dict = receiver in sys_dicts or receiver.removesuffix(".__dict__") in sys_names
            if sys_dict and attr.value == "modules":
                hard = min(hard, _pos(node))
            if sys_dict and attr.value in ("path", "__dict__"):
                soft = min(soft, _pos(node))
        if any(name not in protected and (name in {"os", "__file__"} or name in vars(builtins))
               for name in _bindings(node)):
            soft = min(soft, _pos(node))
        if isinstance(node, ast.Name) and node.id in sys_names and id(node) in escaped:
            soft = min(soft, _pos(node))
    return soft, hard


def _package_info(tree):
    if tree is None:
        return {}, {"*"}, True
    plain, dead = statement_paths(tree)
    sure, maybe = {}, set()
    stack = list(tree.body)
    while stack:
        node = stack.pop()
        if id(node) in dead:
            continue
        direct = id(node) in plain
        if isinstance(node, ast.ImportFrom) and node.level == 1 and not node.module:
            for alias in node.names:
                name = alias.asname or alias.name
                if direct and name not in sure and not getattr(node, "is_lazy", False):
                    sure[name] = alias.name
                else:
                    maybe.add(name)
        else:
            for name in _bindings(node):
                if direct and name not in sure:
                    sure[name] = None
                else:
                    maybe.add(name)
        if isinstance(node, ast.AnnAssign) and node.value is None:
            continue
        if direct and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if all(isinstance(t, ast.Name) for t in targets):
                for target in targets:
                    if target.id in sure:
                        maybe.add(target.id)
                    sure[target.id] = None
                continue
        if not isinstance(node, (*_FUNCS, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))
    nodes = list(ast.walk(tree))
    for node in nodes:
        if isinstance(node, ast.Global):
            maybe.update(node.names)
        if isinstance(node, ast.NamedExpr):
            maybe.add(node.target.id)
    if {"__getattr__", "*"} & (sure.keys() | maybe):
        maybe.add("*")
    path = any(
        isinstance(node, ast.Constant) and node.value == "__path__"
        or isinstance(node, ast.Name) and node.id in {"__path__", "extend_path"}
        or isinstance(node, ast.Attribute) and node.attr in {"__path__", "extend_path"}
        or isinstance(node, ast.ImportFrom) and node.module == "pkgutil"
        and any(a.name == "extend_path" for a in node.names)
        for node in nodes
    )
    return sure, maybe, path


def _package_writes(tree, rel):
    nodes = list(ast.walk(tree))
    aliases = {}
    copies = {}
    for node in nodes:
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    aliases.setdefault(a.asname, set()).add(a.name)
        elif isinstance(node, ast.ImportFrom):
            parts = rel.split("/")[:-node.level] if node.level else []
            base = ".".join([*parts, node.module or ""]).strip(".")
            for a in node.names:
                if base and a.name != "*":
                    aliases.setdefault(a.asname or a.name, set()).add(f"{base}.{a.name}")
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    copies.setdefault(target.id, set()).add(node.value.id)

    def packages(name):
        head, dot, tail = name.partition(".")
        seen, pending = set(), [head]
        while pending:
            local = pending.pop()
            if local in seen:
                continue
            seen.add(local)
            for original in {local, *aliases.get(local, ())}:
                yield (original + dot + tail).replace(".", "/")
            pending.extend(copies.get(local, ()))

    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            pkg, name = _dotted(node.value), node.attr
        elif (isinstance(node, ast.Call) and _dotted(node.func).split(".")[-1] in {"setattr", "delattr"}
              and len(node.args) >= 2):
            pkg, attr = _dotted(node.args[0]), node.args[1]
            name = attr.value if isinstance(attr, ast.Constant) and isinstance(attr.value, str) else "*"
        elif (isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del))
              and _dotted(node.value).endswith(".__dict__")):
            pkg, attr = _dotted(node.value).rsplit(".", 1)[0], node.slice
            name = attr.value if isinstance(attr, ast.Constant) and isinstance(attr.value, str) else "*"
        else:
            continue
        if pkg:
            for target in packages(pkg):
                yield target, name


class PythonImports:
    def __init__(self, files, read, find, anchor=""):
        self.files = files
        self.read = read
        self.find = find
        self.anchor = anchor
        self.packages = {}
        self.writes = None
        self.candidates = {}
        for rel in sorted(files):
            if not rel.endswith(".py"):
                continue
            parts = (rel.removesuffix("/__init__.py") if rel.endswith("/__init__.py") else rel[:-3]).split("/")
            for i in range(len(parts)):
                self.candidates.setdefault(".".join(parts[i:]), []).append(rel)

    def package(self, rel):
        if rel not in self.packages:
            try:
                tree = parse_python(self.read(rel))
            except (OSError, SyntaxError, UnicodeError, ValueError):
                tree = None
            self.packages[rel] = _package_info(tree)
        return self.packages[rel]

    def modified(self, base, name):
        if self.writes is None:
            self.writes = {}
            for rel in self.files:
                if not rel.endswith(".py"):
                    continue
                try:
                    source = self.read(rel)
                    if "." not in source and "setattr" not in source and "delattr" not in source:
                        continue
                    tree = parse_python(source)
                except (OSError, SyntaxError, UnicodeError, ValueError):
                    continue
                for pkg, attr in _package_writes(tree, rel):
                    self.writes.setdefault(pkg, set()).add(attr)
        parts = base.split("/")
        return any({name, "*"} & self.writes.get("/".join(parts[i:]), set()) for i in range(len(parts)))

    def mutable_path(self, rel):
        if not rel:
            return False
        for parent in _parents(rel):
            init = f"{parent}/__init__.py"
            if init != rel and init in self.files and self.package(init)[2]:
                return True
        return False

    def absolute(self, dotted, here, module_run, changes=0, namespace=False):
        head = dotted.split(".")[0]
        candidates = self.candidates.get(dotted, ())
        order = [("" if module_run else here, True), ("", False), ("src", False)]
        hit = self.find(dotted, order)
        if not hit and self.anchor and head == self.anchor and "." in dotted:
            hit = self.find(dotted.split(".", 1)[1], [("", True)])
        uncertain = changes == 2
        if changes == 1:
            if head not in STDLIB and len(candidates) == 1:
                hit = candidates[0]
            else:
                uncertain = True
        if namespace and len(candidates) > 1:
            alternate = [(here if module_run else "", True), ("", False), ("src", False)]
            other = self.find(dotted, alternate)
            if other and other != hit:
                uncertain = True
        if uncertain and not hit and head not in FIXED and candidates:
            hit = candidates[0]
        if not hit and "." in dotted:
            parts = dotted.split(".")
            for end in range(1, len(parts)):
                pkg = self.find(".".join(parts[:end]), order)
                if pkg and pkg.endswith("/__init__.py") and self.package(pkg)[2]:
                    uncertain = True
                    break
        return hit, uncertain or self.mutable_path(hit)

    def local(self, base):
        for rel in (f"{base}/__init__.py", f"{base}.py"):
            if base and rel in self.files:
                return rel
        return None

    def from_names(self, rel, module, level, names, *, changes=0, module_run=False,
                   namespace=False, loaded=None):
        here = pp.dirname(rel)
        if level:
            base = here
            for _ in range(level - 1):
                if not base:
                    for name in names:
                        yield name, (None,), True, False
                    return
                base = pp.dirname(base)
            base = pp.join(base, module.replace(".", "/")) if module else base
            dotted = base.replace("/", ".")
            pkg = self.local(base)
            pkg_unsure = changes == 2 or self.mutable_path(pkg)
            if (changes == 1 or namespace) and len(self.candidates.get(dotted, ())) > 1:
                pkg_unsure = True
            if changes == 1 and dotted.split(".")[0] in STDLIB:
                pkg_unsure = True
        else:
            dotted = module
            pkg, pkg_unsure = self.absolute(dotted, here, module_run, changes, namespace)
            base = pp.dirname(pkg) if pkg else dotted.replace(".", "/")

        package = bool(pkg and pkg.endswith("/__init__.py"))
        sure, maybe, path = self.package(pkg) if package else ({}, set(), False)
        for name in names:
            if name == "*":
                yield name, (pkg,), pkg_unsure, True
                continue
            key = f"{dotted}.{name}" if dotted else name
            if package:
                sub = self.local(pp.join(base, name))
                sub_unsure = path or self.mutable_path(sub)
            elif pkg:
                sub, sub_unsure = None, False
            elif level:
                sub = self.local(pp.join(base, name))
                sub_unsure = self.mutable_path(sub) or (
                    (changes == 1 or namespace) and len(self.candidates.get(key, ())) > 1)
            else:
                sub, sub_unsure = self.absolute(key, here, module_run, changes, namespace)
                if (changes == 1 and sub and not sub_unsure and dotted.split(".")[0] not in STDLIB
                        and not self.candidates.get(dotted)):
                    pkg_unsure = self.absolute(dotted, here, module_run, namespace=namespace)[1]
            alias = sure.get(name)
            target = self.local(pp.join(base, alias)) if alias else None
            previous = loaded.get(sub, 0) if loaded and sub else 0
            uncertain = pkg_unsure or sub_unsure or (alias != name and (alias in sure or alias in maybe))
            modified = (sub or target) and self.modified(base, name)
            if sub and previous == 2 and not uncertain and not modified and not ({"*", name} & maybe):
                yield name, (sub,), False, False
            elif uncertain or modified or "*" in maybe or name in maybe or previous == 1:
                yield name, tuple(dict.fromkeys((target or sub, pkg))), True, False
            elif target:
                yield name, (target,), self.mutable_path(target), False
            elif sub and name not in sure:
                yield name, (sub,), False, False
            else:
                yield name, (pkg,), False, True

    def imports(self, tree, rel):
        """Yield the target and certainty per import name, with no call-order analysis."""
        nodes = list(ast.walk(tree))
        soft, hard = _path_references(nodes)
        plain, dead = statement_paths(tree)
        here = pp.dirname(rel)
        in_package = f"{here}/__init__.py" in self.files
        relative = any(isinstance(n, ast.ImportFrom) and n.level for n in nodes)
        namespace = bool(here) and not in_package
        module_run = in_package or relative
        loaded = {}
        for node in sorted((n for n in nodes if isinstance(n, _IMPORTS)), key=_pos):
            conditional = id(node) not in plain or getattr(node, "is_lazy", False)
            if isinstance(node, ast.Import):
                results = ((a, a.name, (hit,), unsure, False) for a in node.names
                           for hit, unsure in [self.absolute(
                               a.name, here, module_run, _change(_pos(a), soft, hard), namespace)])
            else:
                changes = _change(_pos(node), soft, hard)
                label = "." * node.level + (node.module or "")
                results = ((a, label, hits, unsure, attr)
                           for a, (_, hits, unsure, attr) in zip(node.names, self.from_names(
                               rel, node.module, node.level, [a.name for a in node.names],
                               changes=changes, module_run=module_run, namespace=namespace, loaded=loaded)))
            for alias, label, hits, unsure, attr in results:
                uncertain = conditional or unsure
                yield node, alias, label, hits, uncertain, attr
                if id(node) in dead:
                    continue
                for hit in hits:
                    if hit:
                        loaded[hit] = max(loaded.get(hit, 0), 1 if uncertain else 2)
                        for parent in _parents(hit):
                            init = f"{parent}/__init__.py"
                            if init in self.files:
                                loaded[init] = max(loaded.get(init, 0), 1 if uncertain else 2)


def _parents(rel):
    parent = pp.dirname(rel)
    while parent:
        yield parent
        parent = pp.dirname(parent)


def find_module(dotted, order, files, dirs):
    """Look up a module using regular packages and namespace portions."""
    if not dotted:
        return None
    parts = dotted.split(".")
    if parts[0] in FIXED:
        return None
    entries = [d for d, ahead in order if ahead or parts[0] not in STDLIB]
    for i, name in enumerate(parts):
        spaces = []
        last = i == len(parts) - 1
        for directory in entries:
            base = pp.join(directory, name)
            if f"{base}/__init__.py" in files:
                if last:
                    return f"{base}/__init__.py"
                spaces = [base]
                break
            if f"{base}.py" in files:
                return f"{base}.py" if last else None
            if base in dirs:
                spaces.append(base)
        entries = spaces
    return None


def all_dirs(files) -> set:
    """Every directory that holds a tracked file, at any depth."""
    out = set()
    for f in files:
        d = pp.dirname(f)
        while d and d not in out:
            out.add(d)
            d = pp.dirname(d)
    return out
