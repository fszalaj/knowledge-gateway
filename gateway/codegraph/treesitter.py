"""Broad multi-language pass via tree-sitter-language-pack (in the [graph] extra).

One dependency covers ~30+ languages. For each parsed file we emit:
  - a `module:` node + a node per definition (function / method / class / struct /
    interface / trait / enum / type / namespace / object / HCL block),
  - `defines` containment edges (module -> def, class -> method, ...),
  - `imports` edges (module -> `extmodule:<name>`), capturing framework/library use,
  - within-file `calls` edges (INFERRED) when a call resolves to a def in the same file,
  - for JS/TS an `xref` table (top-level defs, import bindings, re-exports, unresolved call
    sites) that `build.link_cross_file_calls` joins into cross-file calls.

Definitions are matched by tree-sitter node kind (a data table - add a language by adding
its node kinds), so coverage grows without rewrites. Extraction uses the syntax tree.

If the package is not installed, AVAILABLE is False and the build skips these languages
(the Python `ast` and Ansible `yaml` passes need no tree-sitter).
"""
from __future__ import annotations

from pathlib import Path

from .resolve import TS_LANGS

try:  # the broad pass is opt-in; the core install stays light
    from tree_sitter_language_pack import get_parser
    AVAILABLE = True
except Exception:  # pragma: no cover - exercised only with the [graph-all] extra
    AVAILABLE = False

# ---------------------------------------------------------------------------
# extension -> tree-sitter language name. Add an extension/language here; it is
# data, not code. (.py is handled by the ast pass; .yml/.yaml by the Ansible pass.)
EXT_LANG = {
    ".html": "html", ".htm": "html", ".css": "css",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
    ".go": "go", ".rs": "rust", ".java": "java", ".cs": "csharp",
    ".scala": "scala", ".sc": "scala", ".kt": "kotlin", ".kts": "kotlin", ".swift": "swift",
    ".rb": "ruby", ".php": "php", ".phtml": "php",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash",
    ".ps1": "powershell", ".psm1": "powershell", ".psd1": "powershell",
    ".tf": "hcl", ".tfvars": "hcl", ".hcl": "hcl",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp",
    ".lua": "lua", ".r": "r", ".R": "r", ".pl": "perl", ".pm": "perl",
    ".ex": "elixir", ".exs": "elixir", ".clj": "clojure", ".cljs": "clojure",
    ".dart": "dart", ".sql": "sql", ".groovy": "groovy", ".gvy": "groovy",
    ".jl": "julia", ".sol": "solidity", ".hs": "haskell", ".ml": "ocaml", ".mli": "ocaml",
}
LANG_EXTS = set(EXT_LANG)
_HCL = {"hcl", "terraform"}
_MAX_NODES = 8000     # cap definitions emitted from one (e.g. minified/vendored) file
_MAX_VISIT = 400_000  # cap AST nodes visited per file (bounds traversal regardless of def count)

# node kind -> our node type. Kinds are largely unique across grammars; "block" is
# intentionally excluded here (it is a code block in most languages) and handled only
# for HCL below.
_DEFS = {
    # functions / methods
    "function_declaration": "function", "function_definition": "function", "function_item": "function",
    "function_expression": "function", "arrow_function": "function", "function_statement": "function",
    "generator_function_declaration": "function", "func_literal": "function", "fn_item": "function",
    "method_definition": "method", "method_declaration": "method", "method_spec": "method",
    # sql ddl: a deployment's tables, views and procedures are definitions like any other, and
    # without these kinds a .sql file parsed to a bare module node.
    "create_table": "table", "create_view": "view", "create_procedure": "procedure",
    "create_function": "function", "create_index": "index", "create_schema": "namespace",
    "constructor_declaration": "method", "method": "method", "singleton_method": "method",
    "subroutine": "function", "lambda": "function", "macro_definition": "function",
    "anonymous_function": "function",
    # classes / types / interfaces / modules
    "class_declaration": "class", "class_definition": "class", "class_specifier": "class",
    "class": "class", "record_declaration": "class", "actor_declaration": "class",
    "struct_item": "struct", "struct_specifier": "struct", "struct_declaration": "struct",
    "interface_declaration": "interface", "interface_type": "interface",
    "annotation_type_declaration": "interface", "protocol_declaration": "interface",
    "trait_item": "trait", "trait_declaration": "trait",
    "impl_item": "impl", "extension_declaration": "impl",
    "enum_declaration": "enum", "enum_item": "enum", "enum_specifier": "enum",
    "type_declaration": "type", "type_alias_declaration": "type", "type_spec": "type",
    "type_definition": "type", "type_alias": "type", "union_specifier": "type",
    "namespace_definition": "namespace", "namespace_declaration": "namespace",
    "module": "module", "mod_item": "module", "object_declaration": "object",
}
_IMPORTS = {
    "import_statement", "import_declaration", "import_spec", "import_from_statement",
    "use_declaration", "using_directive", "preproc_include", "namespace_use_declaration",
    "extern_crate_declaration",
}
# anonymous function kinds: their first identifier child is a parameter, not a name
_ANON = {"arrow_function", "function_expression", "function", "generator_function",
         "anonymous_function", "lambda", "func_literal"}
_CALLS = {
    "call_expression", "invocation_expression", "method_invocation", "call",
    "function_call_expression", "member_call_expression", "macro_invocation",
    "method_call", "new_expression", "command",
}
_NAME_KINDS = {
    "identifier", "type_identifier", "field_identifier", "constant", "property_identifier",
    "name", "word", "scoped_identifier", "simple_identifier", "constant_identifier",
    "command_name",
    # powershell names its functions in a dedicated node, so the identifier fallback never
    # matched and every .ps1 produced a file node with nothing in it; sql puts the qualified
    # name of a created object in object_reference.
    "function_name", "object_reference",
}
_STRING_KINDS = {
    "string", "string_literal", "interpreted_string_literal", "string_lit", "string_fragment",
    "raw_string_literal", "system_lib_string", "quoted_template",
}

# ---------------------------------------------------------------------------
# Portable accessors: the bundled binding exposes node members as methods
# (node.kind(), node.child(i), tree.root_node()); upstream py-tree-sitter exposes
# them as properties (node.type, node.children, tree.root_node). Handle both.
def _v(x):
    return x() if callable(x) else x


def _root(tree):
    r = tree.root_node
    return r() if callable(r) else r


def _has_error(n) -> bool:
    """Whether the parser recovered from a syntax error anywhere below `n`."""
    v = getattr(n, "has_error", False)
    return bool(_v(v() if callable(v) else v))


def _kind(n) -> str:
    for a in ("type", "kind"):
        if hasattr(n, a):
            return _v(getattr(n, a)) or ""
    return ""


def _children(n):
    if hasattr(n, "children"):
        c = _v(n.children)
        if c is not None:
            return list(c)
    cnt = _v(getattr(n, "child_count", 0)) or 0
    return [n.child(i) for i in range(cnt)]


def _field(n, name):
    f = getattr(n, "child_by_field_name", None)
    try:
        return f(name) if f else None
    except Exception:
        return None


def _parent(n):
    return _v(getattr(n, "parent", None))


def _text(n, src: bytes) -> str:
    return src[_v(n.start_byte):_v(n.end_byte)].decode("utf-8", "replace")


def _row(n) -> int:
    for a in ("start_point", "start_position"):
        if hasattr(n, a):
            sp = _v(getattr(n, a))
            if hasattr(sp, "row"):
                return sp.row
            try:
                return sp[0]
            except Exception:
                pass
    return 0


def _clean(s: str) -> str:
    return s.strip().strip('"').strip("'").strip("`").strip("<>").strip()[:120]


def _name(n, src):
    return _clean(_text(n, src))


_PARSERS: dict = {}


def _parser(lang):
    if lang not in _PARSERS:
        _PARSERS[lang] = get_parser(lang)
    return _PARSERS[lang]


def _parse(lang, src):
    parser = _parser(lang)
    try:
        return _root(parser.parse(src))
    except TypeError:
        return _root(parser.parse(src.decode("utf-8", "replace")))


def _def_name(n, src):
    fn = _field(n, "name")
    if fn:
        return _name(fn, src)
    # anonymous function assigned to a name: const Foo = () => {} / { key: fn }
    p = _parent(n)
    while p is not None and _kind(p) == "parenthesized_expression":
        p = _parent(p)
    if p:
        for fld in ("name", "key", "left", "pattern", "property"):
            pf = _field(p, fld)
            if pf:
                return _name(pf, src)
    if p is not None and _kind(p) == "export_statement" and any(_kind(c) == "default" for c in _children(p)):
        return "default"  # `export default () => 42`, `export default function () {}`
    if _kind(n) in _ANON:  # an anonymous function's first identifier is a parameter, not a name
        return None
    for c in _children(n):  # fallback: first identifier-ish child (named defs only)
        if _kind(c) in _NAME_KINDS:
            return _name(c, src)
    return None


def _hcl_name(n, src):
    parts = []
    for c in _children(n):
        k = _kind(c)
        if k in _NAME_KINDS or k in _STRING_KINDS:
            t = _clean(_text(c, src))
            if t:
                parts.append(t)
        if len(parts) >= 3:
            break
    return ".".join(parts) or None


def _import_target(n, src):
    """Best-effort module name(s) referenced by an import node (iterative, bounded)."""
    out = []
    stack = [n]
    while stack and len(out) < 8:
        x = stack.pop()
        k = _kind(x)
        if k in _STRING_KINDS or k in ("scoped_identifier", "dotted_name", "namespace_name",
                                       "qualified_name", "package_identifier", "crate"):
            s = _clean(_text(x, src))
            if s:
                out.append(s)
            continue  # a module path is a leaf for our purposes; do not descend further
        stack.extend(_children(x))
    return list(dict.fromkeys(out))[:3]


def _callee_name(n, src):
    target = (_field(n, "function") or _field(n, "method") or _field(n, "constructor")
              or _field(n, "name"))
    if target is None:
        kids = _children(n)
        target = kids[0] if kids else None
    if target is None:
        return None
    last = None  # rightmost identifier (handles member access a.b.helper -> helper)
    stack = [target]
    while stack:
        x = stack.pop()
        if _kind(x) in _NAME_KINDS:
            last = x
        stack.extend(reversed(_children(x)))
    return _name(last, src) if last else None


def _type_only(n):
    return any(_kind(c) == "type" for c in _children(n))


def _span(n):
    return _v(n.start_byte), _v(n.end_byte), _kind(n)


def _js_name(n, src):
    if _kind(n) == "string":
        value = _text(n, src)[1:-1]
        return value if "\\" not in value else None
    return _text(n, src)


def _specifiers(n, src):
    for child in _children(n):
        if _kind(child) not in {"import_specifier", "export_specifier"} or _type_only(child):
            continue
        name = _field(child, "name")
        alias = _field(child, "alias")
        if name is not None:
            yield _js_name(name, src), _js_name(alias if alias is not None else name, src)


_JS_FUNCS = {"function_declaration", "generator_function_declaration", "function_expression",
             "generator_function", "function", "arrow_function"}
_JS_CLASSES = {"class_declaration", "class", "abstract_class_declaration"}
_JS_IDS = {"identifier", "type_identifier", "property_identifier", "private_property_identifier",
           "shorthand_property_identifier", "shorthand_property_identifier_pattern",
           "statement_identifier", "namespace_identifier"}
_JS_TYPES = {"type_annotation", "type_arguments", "type_parameters", "type_alias_declaration",
             "interface_declaration", "type_query", "implements_clause"}
_JS_SPECS = {"import_clause", "export_clause", "namespace_export"}


def _unparen(n):
    while n is not None and _kind(n) == "parenthesized_expression":
        inner = [c for c in _children(n) if _kind(c) not in {"(", ")", "comment"}]
        n = inner[0] if len(inner) == 1 else None
    return n


def _pattern_names(n, src):
    stack = [n] if n is not None else []
    while stack:
        node = stack.pop()
        kind = _kind(node)
        if kind in {"identifier", "shorthand_property_identifier_pattern"}:
            yield _text(node, src)
        elif kind in {"object_pattern", "array_pattern", "rest_pattern"}:
            stack.extend(_children(node))
        elif kind in {"pair_pattern", "assignment_pattern", "object_assignment_pattern"}:
            target = _field(node, "value" if kind == "pair_pattern" else "left")
            if target is not None:
                stack.append(target)


def _has_child(n, *kinds):
    return any(_kind(c) in kinds for c in _children(n))


def _static_methods(cls, src, definitions):
    body = _field(cls, "body")
    if _kind(cls) == "class" or body is None or _has_child(cls, "decorator"):
        return {}, set()
    class_name = _text(_field(cls, "name"), src)
    names, methods = set(), {}
    for member in _children(body):
        if _kind(member) in {"{", "}", ";", "comment"}:
            continue
        key = _field(member, "name") or _field(member, "property")
        if key is None or _kind(key) not in {"property_identifier", "private_property_identifier"}:
            return {}, set()
        name = _text(key, src)
        if name in names:
            return {}, set()
        names.add(name)
        if _kind(member) == "method_definition" and _has_child(member, "static") \
                and not _has_child(member, "get", "set", "decorator"):
            methods[name] = definitions.get(_span(member))
    stack = [body]
    while methods and stack:
        node = stack.pop()
        if (_kind(node) in {"this", "super", "decorator"}
                or (_kind(node) in _JS_IDS and _text(node, src) == class_name)):
            return {}, set()
        stack.extend(_children(node))
    return methods, names


def _js_write_members(target, src):
    stack = [target]
    while stack:
        node = stack.pop()
        if node is None:
            continue
        kind = _kind(node)
        if kind == "member_expression":
            prop = _field(node, "property")
            if prop is not None:
                yield _text(prop, src)
        elif kind == "subscript_expression":
            index = _field(node, "index")
            if index is not None and _kind(index) == "string":
                if (name := _js_name(index, src)) is not None:
                    yield name
        elif kind in {"object_pattern", "array_pattern", "rest_pattern"}:
            stack.extend(_children(node))
        elif kind in {"pair_pattern", "assignment_pattern", "object_assignment_pattern"}:
            stack.append(_field(node, "value" if kind == "pair_pattern" else "left"))
        elif kind in {"parenthesized_expression", "as_expression", "non_null_expression",
                      "satisfies_expression", "type_assertion"}:
            stack.extend(_children(node))


def _js_bindings(root, src, resolve, esm):
    """Collect module declarations and explicit export names."""
    bindings, declared, alias, reexp, star, dependencies = {}, set(), {}, {}, [], set()
    allowed = set()
    opaque = False

    def add(name, kind, value):
        key = _text(name, src)
        bindings[key] = (kind, value) if key not in bindings else ("duplicate", None)
        allowed.add(_span(name))

    def export(name):
        nonlocal opaque
        if name is None or name in declared:
            opaque = True
        declared.add(name)

    for stmt in _children(root):
        kind = _kind(stmt)
        if kind == "import_statement":
            if _type_only(stmt):
                continue
            source = _field(stmt, "source")
            if source is None:
                continue
            esm = True
            target = resolve(_js_name(source, src))
            for clause in (c for c in _children(stmt) if _kind(c) == "import_clause"):
                for child in _children(clause):
                    ck = _kind(child)
                    if ck == "identifier":
                        add(child, "import", (target, "default"))
                    elif ck == "namespace_import":
                        name = next((c for c in _children(child) if _kind(c) == "identifier"), None)
                        if name is not None:
                            add(name, "namespace", target)
                    elif ck == "named_imports":
                        for spec in _children(child):
                            local = _field(spec, "alias") or _field(spec, "name")
                            remote = _field(spec, "name")
                            if _kind(spec) == "import_specifier" and not _type_only(spec) \
                                    and local is not None and remote is not None:
                                add(local, "import", (target, _js_name(remote, src)))
            continue
        exported = kind == "export_statement"
        decl, default = stmt, False
        if exported:
            if _type_only(stmt):
                continue
            esm = True
            default = _has_child(stmt, "default")
            decl = _field(stmt, "declaration")
            source = _field(stmt, "source")
            target = resolve(_js_name(source, src)) if source is not None else None
            clause = next((c for c in _children(stmt) if _kind(c) == "export_clause"), None)
            namespace = next((c for c in _children(stmt) if _kind(c) == "namespace_export"), None)
            if clause is not None:
                for local, public in _specifiers(clause, src):
                    export(public)
                    if source is None:
                        alias[public] = local
                    else:
                        reexp[public] = target, local
                        dependencies.add(target)
            elif namespace is not None:
                name = next((c for c in _children(namespace) if _kind(c) in _JS_IDS | {"string"}), None)
                export(_js_name(name, src) if name is not None else None)
                dependencies.add(target)
            elif source is not None:
                star.append(target)
            elif default:
                export("default")
            elif decl is None:
                opaque = True
        if decl is None:
            continue
        dk = _kind(decl)
        name = _field(decl, "name")
        if dk in _JS_FUNCS | _JS_CLASSES and name is not None:
            add(name, "class" if dk in _JS_CLASSES else "definition", decl)
            if exported:
                local = _text(name, src)
                if not default:
                    export(local)
                alias["default" if default else local] = local
        elif dk in {"lexical_declaration", "variable_declaration"}:
            constant = _has_child(decl, "const")
            for child in _children(decl):
                if _kind(child) != "variable_declarator":
                    continue
                pattern = _field(child, "name")
                value = _unparen(_field(child, "value"))
                local = _text(pattern, src) if pattern is not None and _kind(pattern) == "identifier" else None
                if constant and local:
                    vk = _kind(value) if value is not None else ""
                    add(pattern, "class" if vk in _JS_CLASSES else "definition", value)
                if exported:
                    for exported_name in _pattern_names(pattern, src):
                        export(exported_name)
                        alias[exported_name] = exported_name
        elif exported and name is not None and dk not in _JS_TYPES:
            export(_text(name, src))
        elif exported and not default and dk not in _JS_TYPES:
            opaque = True

    for local in alias.values():
        entry = bindings.get(local)
        if entry and entry[0] == "import":
            dependencies.add(entry[1][0])
        elif entry and entry[0] == "namespace":
            dependencies.add(entry[1])
    return bindings, allowed, declared, alias, reexp, star, dependencies, esm and not opaque


def _js_call(n, src):
    kind = _kind(n)
    target = _field(n, "function" if kind == "call_expression" else "constructor")
    args = _field(n, "arguments")
    if target is None or args is None or _kind(args) != "arguments" or _has_child(n, "?.", "optional_chain"):
        return None
    tk = _kind(target)
    if tk == "identifier":
        return target, None
    if tk == "member_expression" and not _has_child(target, "?.", "optional_chain"):
        obj, prop = _field(target, "object"), _field(target, "property")
        if obj is not None and prop is not None and _kind(obj) == "identifier" and _kind(prop) == "property_identifier":
            return obj, _text(prop, src)
    return None


def extract(path: Path, rel: str, resolver=None) -> dict:
    if not AVAILABLE:
        return {"nodes": [], "edges": []}
    lang = EXT_LANG.get(path.suffix.lower())
    if not lang:
        return {"nodes": [], "edges": []}
    from . import extract_styles

    mod = f"module:{rel}"
    nodes = [{"id": mod, "label": rel, "type": "module", "file_type": lang, "source_file": rel}]
    try:
        if lang in {"html", "css"} and path.stat().st_size > extract_styles.MAX_BYTES:
            return {"nodes": [], "edges": []}
        src = path.read_bytes()
        root = _parse(lang, src)
        if lang in {"html", "css"}:
            return extract_styles.document(rel, lang, root, src, nodes)
    except Exception:
        return {"nodes": [], "edges": []}

    edges, seen, defs, definitions, calls = [], set(), {}, {}, []
    duplicate_defs = set()
    is_js = lang in TS_LANGS

    def resolve_js(spec):
        if spec:
            spec = extract_styles.import_path(spec)
        hit = resolver.resolve_ts(rel, spec, certain=True) if resolver and spec else None
        return hit if hit and (hit.lower().endswith(".css") or EXT_LANG.get(Path(hit).suffix.lower()) in TS_LANGS) else None

    allowed, unsafe, qualified, identifiers = set(), set(), set(), set()
    escaped, extends, with_statement = False, False, False
    member_writes = set()
    if is_js:
        bindings, allowed, declared, alias, reexp, star, dependencies, esm = _js_bindings(
            root, src, resolve_js, path.suffix.lower() in {".mjs", ".mts"})
        styles = extract_styles.References(bindings)

    stack = [(root, mod, False)]
    visited = 0
    while stack and len(nodes) < _MAX_NODES and visited < _MAX_VISIT:
        visited += 1
        n, container, nonvalue = stack.pop()
        k = _kind(n)
        if k == "comment" or (is_js and not _v(getattr(n, "is_named", True))):
            continue
        nxt = container
        nonvalue = nonvalue or (is_js and k in _JS_TYPES | _JS_SPECS)
        if is_js:
            with_statement |= k == "with_statement"
            if k in {"assignment_expression", "augmented_assignment_expression", "for_in_statement"}:
                member_writes.update(_js_write_members(_field(n, "left"), src))
            elif k == "update_expression" or (k == "unary_expression" and _has_child(n, "delete")):
                member_writes.update(_js_write_members(_field(n, "argument"), src))
        if is_js and k in _JS_IDS:
            name = _text(n, src)
            escaped |= "\\u" in name
            identifiers.add(name)
            if not nonvalue and _span(n) not in allowed:
                unsafe.add(name)
        if k in _DEFS or (is_js and k in _JS_FUNCS | _JS_CLASSES) or (k == "block" and lang in _HCL):
            name = _hcl_name(n, src) if k == "block" else _def_name(n, src)
            if name:
                line = _row(n) + 1
                nxt = f"{lang}:{rel}:{name}#L{line}"
                definitions[_span(n)] = nxt
                if nxt not in seen:
                    seen.add(nxt)
                    typ = _DEFS.get(k, "class" if k in _JS_CLASSES else "function")
                    if k == "block":
                        typ = "resource"
                    nodes.append({"id": nxt, "label": name, "type": typ, "file_type": lang,
                                  "source_file": rel, "source_location": f"L{line}"})
                    edges.append({"source": container, "target": nxt, "relation": "defines",
                                  "confidence": "EXTRACTED"})
                    defs.setdefault(name, nxt)
                elif is_js:
                    duplicate_defs.add(nxt)
        elif k in _IMPORTS or (is_js and k == "export_statement" and _field(n, "source") is not None):
            source = _field(n, "source") if is_js else None
            specs = [_text(source, src).strip("'\"")] if source is not None else _import_target(n, src)
            for spec in specs:
                if is_js:
                    spec = extract_styles.import_path(spec)
                    if not spec:
                        continue
                    if not spec.lower().endswith(".css"):
                        spec = _clean(spec)
                target = resolver.resolve_ts(rel, spec, certain=True) if resolver and is_js else None
                if target and target.lower().endswith((".css", ".htm", ".html")):
                    # The target may be oversized or unparseable. Link only actual modules.
                    styles.imports.add(f"module:{target}")
                    continue
                edges.append({"source": mod, "target": f"module:{target}" if target else f"extmodule:{spec[:120]}",
                              "relation": "imports", "confidence": "EXTRACTED"})
            if not is_js:
                continue
        elif is_js and k in {"jsx_attribute", "variable_declarator"}:
            styles.expression(n, src, container, bindings, allowed)
        elif is_js and k in {"jsx_opening_element", "jsx_self_closing_element"}:
            tag = _field(n, "name")
            if _kind(tag) == "identifier":
                styles.element(container, _text(tag, src))
        elif is_js and styles.modules and k in {"member_expression", "subscript_expression"}:
            styles.member(n, src, container, allowed)
        elif is_js and k == "class_heritage":
            extends |= _has_child(n, "extends", "extends_clause")
        elif k in _CALLS:
            if is_js:
                if k == "call_expression":
                    styles.expression(n, src, container, bindings, allowed)
                ref = _js_call(n, src) if not nonvalue and k in {"call_expression", "new_expression"} else None
                if ref:
                    receiver, member = ref
                    name = _text(receiver, src)
                    allowed.add(_span(receiver))
                    if member is not None:
                        qualified.add(name)
                    calls.append((container, name, member))
            elif name := _callee_name(n, src):
                calls.append((container, name, None))
        stack.extend((c, nxt, nonvalue) for c in _children(n))

    def call(caller, target):
        if target and target != caller:
            edges.append({"source": caller, "target": target, "relation": "calls",
                          "confidence": "INFERRED", "confidence_score": 0.8})

    frag = {"nodes": nodes, "edges": edges}
    if is_js:
        frag["styles"] = styles.references(unsafe, bindings, src)
        frag["sheets"] = styles.imports
    if not is_js:
        for caller, name, _ in calls:
            call(caller, defs.get(name))
    elif not stack and not escaped and not with_statement and not _has_error(root):
        esm = (esm and path.suffix.lower() not in {".cjs", ".cts"}
               and not (identifiers & {"module", "exports", "require"}))
        definitions = {key: nid for key, nid in definitions.items() if nid not in duplicate_defs}
        local_defs, imported, namespaces, classes = {}, {}, {}, {}
        for name, (kind, value) in bindings.items():
            if name in unsafe or (name in qualified and kind not in {"class", "namespace"}):
                continue
            if kind in {"definition", "class"} and value is not None:
                if target := definitions.get(_span(value)):
                    local_defs[name] = target
                    if kind == "class":
                        classes[name] = value
            elif kind == "import" and value[0] and value[1] is not None:
                imported[name] = value
            elif kind == "namespace" and value:
                namespaces[name] = value

        pending, static_calls, static = [], [], {}
        exported = set(alias.values())
        for caller, name, member in calls:
            if caller in duplicate_defs:
                continue
            if member is None:
                call(caller, local_defs.get(name))
                if name in imported:
                    pending.append([caller, *imported[name], name])
            elif name in namespaces:
                pending.append([caller, namespaces[name], member, member])
            elif name in classes:
                if name not in static:
                    static[name] = _static_methods(classes[name], src, definitions)
                methods, members = static[name]
                if target := methods.get(member):
                    static_calls.append((caller, target, members, name in exported or not esm))

        frag["xref"] = {"rel": rel, "exports": {}, "alias": alias, "locals": local_defs,
                        "declared": declared, "imported": imported, "reexp": reexp, "star": star,
                        "pending": pending, "esm": esm, "export_deps": dependencies,
                        "extends": extends, "static_calls": static_calls}
    else:
        frag["xref"] = {"rel": rel, "pending": [], "extends": extends or escaped or bool(stack)
                        or _has_error(root), "esm": False}
    if member_writes:
        frag["member_writes"] = member_writes

    frag["edges"] = list({(e["source"], e["target"], e["relation"]): e for e in edges}.values())
    return frag
