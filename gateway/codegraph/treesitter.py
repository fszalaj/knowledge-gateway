"""Broad multi-language pass via tree-sitter-language-pack (in the [graph] extra).

One dependency covers ~30+ languages. For each parsed file we emit:
  - a `module:` node + a node per definition (function / method / class / struct /
    interface / trait / enum / type / namespace / object / HCL block),
  - `defines` containment edges (module -> def, class -> method, ...),
  - `imports` edges (module -> `extmodule:<name>`), capturing framework/library use,
  - within-file `calls` edges (INFERRED) when a call resolves to a def in the same file,
  - for JS/TS an `xref` table (top-level defs, import bindings, re-exports, unresolved call
    sites incl. JSX elements) that `build.link_cross_file_calls` joins into cross-file calls.

Definitions are matched by tree-sitter node kind (a data table - add a language by adding
its node kinds), so coverage grows without rewrites. AST-only: no LLM, no network.

If the package is not installed, AVAILABLE is False and the build skips these languages
(the Python `ast` and Ansible `yaml` passes need no tree-sitter).
"""
from __future__ import annotations

import re
from collections import Counter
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
_JSX = {"jsx_opening_element", "jsx_self_closing_element"}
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


_IDENT_ESCAPE = re.compile(r"\\u(?:\{([0-9a-fA-F]{1,6})\}|([0-9a-fA-F]{4}))")


def _name(n, src):
    raw = _text(n, src)
    if "\\u" in raw:
        def decode(match):
            cp = int(match[1] or match[2], 16)
            return chr(cp) if cp <= 0x10ffff else match[0]
        raw = _IDENT_ESCAPE.sub(decode, raw)
    return _clean(raw)


_PARSERS: dict = {}


def _parser(lang):
    if lang not in _PARSERS:
        _PARSERS[lang] = get_parser(lang)
    return _PARSERS[lang]


def _def_name(n, src):
    fn = _field(n, "name")
    if fn:
        return _name(fn, src)
    # anonymous function assigned to a name: const Foo = () => {} / { key: fn }
    p = _parent(n)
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


def _string_child(n, src):
    for c in _children(n):
        if _kind(c) in _STRING_KINDS:
            return _clean(_text(c, src))
    return None


def _spec_pairs(n, src):
    """import_specifier / export_specifier -> (name, alias or name)."""
    name = _field(n, "name")
    alias = _field(n, "alias")
    if name is None:
        ids = [c for c in _children(n) if _kind(c) in _NAME_KINDS]
        if not ids:
            return None
        name, alias = ids[0], (ids[1] if len(ids) > 1 else None)
    nm = _name(name, src)
    return nm, (_name(alias, src) if alias is not None else nm)


def _type_only(n):
    return any(_kind(c) == "type" for c in _children(n))


def _unparen(x):
    """`(f)` -> `f`, through any number of parentheses."""
    while x is not None and _kind(x) == "parenthesized_expression":
        inner = [c for c in _children(x) if _kind(c) not in ("(", ")")]
        x = inner[0] if len(inner) == 1 else None
    return x


def _call_ref(n, src):
    """A call or JSX element -> (qualifier or None, name) when it is `f()`, `ns.f()` or <F/>."""
    k = _kind(n)
    target = _field(n, "name") if k in _JSX else _unparen(_field(n, "function") or _field(n, "constructor"))
    if target is None:
        return None
    tk = _kind(target)
    if tk == "identifier":
        return None, _name(target, src)
    if tk in ("member_expression", "nested_identifier"):
        obj = _field(target, "object")
        prop = _field(target, "property")
        if obj is None or prop is None:
            kids = [c for c in _children(target) if _kind(c) in _NAME_KINDS]
            if len(kids) != 2:
                return None
            obj, prop = kids
        if _kind(obj) == "identifier":
            return _name(obj, src), _name(prop, src)
    return None


_HIDDEN = object()
_MISSING = object()
_MEMBER = object()
_THIS = object()
_EXPR = object()


def _member_kind(n):
    """For a call that is not `f()` or `ns.f()`: _THIS for `this.f()`, _MEMBER for any other member
    call, _EXPR for a callee computed by an expression (`(a ?? b)()`, `f()()`)."""
    target = _unparen(_field(n, "function"))
    if target is None or _kind(target) != "member_expression":
        return _EXPR
    obj = _field(target, "object")
    return _THIS if obj is not None and _kind(obj) == "this" else _MEMBER
_TS_FUNCS = {"function_declaration", "function_expression", "arrow_function", "method_definition",
             "generator_function_declaration", "generator_function", "function"}
_TS_CLASSES = {"class_declaration", "class", "abstract_class_declaration"}
_TS_DECLS = {"function_declaration", "generator_function_declaration", "class_declaration",
             "abstract_class_declaration"}
_TS_TYPES = {"interface_declaration", "type_alias_declaration"}  # no run-time binding
_TS_BLOCKS = {"statement_block", "for_statement", "for_in_statement", "catch_clause", "switch_body"}


_DEFAULTED = {"variable_declarator": ("name", "value"), "assignment_pattern": ("left", "right"),
              "assignment_expression": ("left", "right"),
              "object_assignment_pattern": ("left", "right"), "required_parameter": ("pattern", "value"),
              "optional_parameter": ("pattern", "value")}


_RESERVED = frozenset("break case catch class const continue debugger default delete do else export "
                      "extends finally for function if import in instanceof new return super switch "
                      "this throw try typeof var void while with yield let static await".split())


def _holder(n, src):
    """The declaration, assignment or default that directly holds this value."""
    parent = _parent(n)
    while parent is not None and _kind(parent) == "parenthesized_expression":
        n, parent = parent, _parent(parent)
    return (parent, _bound_name(parent, n, src)) if parent is not None else (None, None)


def _bound_name(p, n, src):
    """The plain name that `p` binds to the value `n` (`const f = n`, a parameter default
    `f = n`, an assignment `f = n`), or None."""
    fields = _DEFAULTED.get(_kind(p))
    if not fields:
        return None
    left, right = _field(p, fields[0]), _field(p, fields[1])
    if left is None or right is None or _span(right) != _span(n):
        return None
    left = _unparen(left)
    if left is None or _kind(left) not in ("identifier", "shorthand_property_identifier_pattern"):
        return None
    return _name(left, src)


def _span(n) -> tuple:
    """A stable key for a tree-sitter node: the bindings hand out fresh wrapper objects."""
    return (n.start_byte, n.end_byte, n.type)


def _pattern_targets(n):
    """The identifier and member targets of a declaration or write."""
    stack = [n] if n is not None else []
    while stack:
        c = _unparen(stack.pop())
        if c is None:
            continue
        k = _kind(c)
        if k in ("identifier", "shorthand_property_identifier_pattern", "member_expression", "subscript_expression"):
            yield c
        elif k in ("pair_pattern", "assignment_pattern", "object_assignment_pattern"):
            child = _field(c, "value" if k == "pair_pattern" else "left")
            if child is not None:
                stack.append(child)
        elif k in ("object_pattern", "array_pattern", "rest_pattern"):
            stack.extend(_children(c))


def _pattern_names(n, src):
    return {_name(c, src) for c in _pattern_targets(n)
            if _kind(c) in ("identifier", "shorthand_property_identifier_pattern")}


def _member_ref(n, src):
    """A receiver, property (None if computed) and whether it is on a prototype."""
    obj = _unparen(_field(n, "object"))
    prop = _field(n, "property") or _field(n, "index")
    static = True
    if obj is not None and _kind(obj) in ("member_expression", "subscript_expression"):
        key = _field(obj, "property") or _field(obj, "index")
        if key is not None and (_kind(obj) == "member_expression" or _kind(key) == "string") \
                and _name(key, src) == "prototype":
            obj = _unparen(_field(obj, "object"))
            static = False
    if obj is None or _kind(obj) not in ("identifier", "this"):
        return None
    name = _name(prop, src) if prop is not None and (
        _kind(n) == "member_expression" or _kind(prop) == "string") else None
    return _name(obj, src), name, static


def _direct_callee(n):
    parent = _parent(n)
    while parent is not None and _kind(parent) == "parenthesized_expression":
        n, parent = parent, _parent(parent)
    callee = _field(parent, "function") if parent is not None and _kind(parent) == "call_expression" else None
    return callee is not None and _span(callee) == _span(n)


def extract(path: Path, rel: str, resolver=None) -> dict:
    if not AVAILABLE:
        return {"nodes": [], "edges": []}
    lang = EXT_LANG.get(path.suffix.lower())
    if not lang:
        return {"nodes": [], "edges": []}
    try:
        parser = _parser(lang)
        raw = path.read_bytes()
        text = raw.decode("utf-8", "replace")
        try:
            tree = parser.parse(text)          # bundled binding wants str
        except TypeError:
            tree = parser.parse(raw)           # upstream py-tree-sitter wants bytes
    except Exception:
        return {"nodes": [], "edges": []}

    src = raw
    nodes: list[dict] = []
    edges: list[dict] = []
    seen: set[str] = set()
    defs_by_name: dict[str, str] = {}
    calls: list[tuple] = []         # (caller, name, qualifier) for the within-file pass
    is_ts = lang in TS_LANGS
    exports: dict[str, str] = {}    # exported name -> def id (`export function f`, `export default`)
    export_locals: dict[str, str] = {}
    alias: dict[str, str] = {}      # exported name -> local name (`export { a as b }`, `export default a`)
    bind: dict[str, list] = {}      # imported local name -> [target rel, imported name]
    ns: dict[str, str] = {}         # namespace import alias -> target rel
    reexp: dict[str, list] = {}     # re-exported name -> [target rel, name there]
    star: list[str] = []            # `export * from` targets
    declared: set = set()           # every name an export declaration exports, functions or not
    assigned: list = []             # (scope, name, def id): `f = () => ...` to a declared variable
    writes: list = []
    declarations: Counter = Counter()
    imports: set = set()
    member_writes: list = []
    member_values: list = []
    subclasses: list = []
    inited: set = set()             # (scope, name): a declarator that gives the name a value
    members: dict = {}              # (class id, name, static) -> method id
    fields: set = set()
    borrowed: set = set()
    default_expr = False            # `export default name`: a *default* binding of its own
    star_ext = False                # `export * from` a module outside the repository
    class_ids: set = set()
    # TS/JS lexical scopes: 0 is the module; every function, block, loop and catch opens one.
    # names maps a bound name to the def id it names, or _HIDDEN for any other binding.
    scopes: dict[int, dict] = {0: {"parent": None, "fn": True, "names": {}}}
    decl_scope: dict[tuple, int] = {}  # variable_declarator span -> scope its names live in
    refs: list[list] = []           # [caller, qualifier, name] call sites for the cross-file join
    mod = f"module:{rel}"
    nodes.append({"id": mod, "label": rel, "type": "module", "file_type": lang, "source_file": rel})

    def export_of(n):
        """The export_statement that exports def `n` directly, through `export const f = ...`."""
        p = _parent(n)
        for _ in range(3):
            if p is None or _kind(p) not in ("variable_declarator", "lexical_declaration",
                                             "variable_declaration"):
                break
            p = _parent(p)
        return p if p is not None and _kind(p) == "export_statement" else None

    def add_def(n, kind, container, scope=0):
        nm = _hcl_name(n, src) if kind == "block" else _def_name(n, src)
        if not nm:
            return container
        line = _row(n) + 1
        nid = f"{lang}:{rel}:{nm}#L{line}"
        if nid not in seen:
            seen.add(nid)
            nodes.append({"id": nid, "label": nm, "type": "resource" if kind == "block" else kind,
                          "file_type": lang, "source_file": rel, "source_location": f"L{line}"})
            edges.append({"source": container, "target": nid, "relation": "defines",
                          "confidence": "EXTRACTED"})
            defs_by_name.setdefault(nm, nid)
            if is_ts:
                # only declarations bind a name: `function f`, `class C`, `const f = () => ...`;
                # a method or an object property's function (`{ f: () => ... }`) binds nothing
                holder, bound = _holder(n, src)
                if _kind(n) in _TS_DECLS:
                    declarations[scope, nm] += 1
                    scopes[scope]["names"][nm] = nid
                elif bound and _kind(holder) == "variable_declarator" and _span(holder) in decl_scope:
                    # `const f = () => ...`
                    scopes[decl_scope[_span(holder)]]["names"][bound] = nid
                elif bound and _kind(holder) == "assignment_expression":
                    assigned.append((scope, bound, nid))  # `f = () => ...` to an existing variable
                elif bound and _kind(holder) != "variable_declarator":
                    # a default value: `function g(f = () => 1)`, `({ f = () => 1 } = {})`
                    scopes[scope]["names"][bound] = nid
                if _kind(n) in _TS_CLASSES:
                    class_ids.add(nid)
            exp = None
            if is_ts and container == mod:
                holder, bound = _holder(n, src)
                exp = export_of(n)
                if exp is None and holder is not None and _kind(holder) == "variable_declarator":
                    exp = export_of(holder)
            if exp is not None and _kind(n) in _TS_TYPES:
                exp = None  # a type: nothing to export at run time, nothing to call
            if exp is not None:
                if any(_kind(c) == "default" for c in _children(exp)):
                    exports.setdefault("default", nid)
                    if _kind(n) in _TS_DECLS and _field(n, "name") is not None:
                        export_locals["default"] = nm
                else:  # the binding's name: `export const g = function f() {}` exports g
                    exports.setdefault(bound or nm, nid)
                    export_locals[bound or nm] = bound or nm
        return nid

    def open_scope(parent: int, fn: bool) -> int:
        sid = len(scopes)
        scopes[sid] = {"parent": parent, "fn": fn, "names": {}}
        return sid

    def fn_scope(sid: int) -> int:
        while not scopes[sid]["fn"]:
            sid = scopes[sid]["parent"]
        return sid

    def hide(sid: int, names) -> None:
        for nm in names:
            declarations[sid, nm] += 1
            scopes[sid]["names"].setdefault(nm, _HIDDEN)

    def write_targets(sid, target):
        for leaf in _pattern_targets(target):
            if _kind(leaf) in ("identifier", "shorthand_property_identifier_pattern"):
                writes.append((sid, _name(leaf, src)))
            elif (member := _member_ref(leaf, src)) is not None:
                member_writes.append((sid, *member))

    stack = [(_root(tree), mod, 0)]
    visited = 0
    while stack and len(nodes) < _MAX_NODES and visited < _MAX_VISIT:
        visited += 1
        n, container, scope = stack.pop()
        k = _kind(n)
        nxt = container
        inner = scope
        field_value = None
        if k in _DEFS or (is_ts and (k in _TS_FUNCS or k in _TS_CLASSES)):
            nxt = add_def(n, _DEFS.get(k, "function"), container, scope)
            if is_ts and k in _TS_FUNCS:
                inner = open_scope(scope, True)
                scopes[inner]["kind"] = k
                own = _field(n, "name")
                if own is not None and k in ("function_expression", "function", "generator_function") \
                        and isinstance(nxt, str) and nxt != container:
                    name = _name(own, src)
                    declarations[inner, name] += 1
                    scopes[inner]["names"][name] = nxt
                if _field(n, "parameter") is not None:  # `x => ...`
                    hide(inner, _pattern_names(_field(n, "parameter"), src))
            elif is_ts and k in _TS_CLASSES:
                inner = open_scope(scope, False)
                scopes[inner]["kind"] = "class"
                own = _field(n, "name")
                if k == "class" and own is not None:
                    name = _name(own, src)
                    declarations[inner, name] += 1
                    scopes[inner]["names"][name] = nxt
                heritage = next((c for c in _children(n) if _kind(c) == "class_heritage"), None)
                if heritage is not None:
                    base = next((c for c in _children(heritage) if _kind(c) not in {"extends", "implements_clause"}), None)
                    if base is not None and _kind(base) == "extends_clause":
                        base = _field(base, "value")
                    if base is not None and _kind(base) == "identifier":
                        subclasses.append((nxt, inner, _name(base, src)))
            if (is_ts and k == "method_definition" and container in class_ids
                    and _kind(_parent(n)) == "class_body"):
                static = any(_kind(c) == "static" for c in _children(n))
                name = _def_name(n, src)
                if name:
                    key = (container, name, static)
                    members[key] = None if key in members else nxt
                    scopes[inner]["method"] = name
                    scopes[inner]["this"] = (container, static)
        elif is_ts and k in ("field_definition", "public_field_definition") and container in class_ids:
            inner = open_scope(scope, False)
            static = any(_kind(c) == "static" for c in _children(n))
            name = _field(n, "property") or _field(n, "name")
            if name is not None and _kind(name) != "computed_property_name":
                fields.add((container, _name(name, src), static))
            scopes[inner]["this"] = (container, static)
            value = _field(n, "value")
            field_value = _span(value) if value is not None else None
        elif k == "block" and lang in _HCL:
            nxt = add_def(n, "block", container)
        elif k in _IMPORTS:
            for m in _import_target(n, src):
                r = resolver.resolve_ts(rel, m) if (resolver and is_ts) else None
                edges.append({"source": mod, "target": f"module:{r}" if r else f"extmodule:{m}",
                              "relation": "imports", "confidence": "EXTRACTED"})
            if is_ts and k == "import_statement" and not _type_only(n):
                spec = _string_child(n, src)
                r = resolver.resolve_ts(rel, spec) if (resolver and spec) else None
                for clause in (c for c in _children(n) if _kind(c) == "import_clause"):
                    for c in _children(clause):
                        ck = _kind(c)
                        names = []
                        if ck == "identifier":
                            names.append(("default", _name(c, src)))
                        elif ck == "namespace_import":
                            ids = [x for x in _children(c) if _kind(x) == "identifier"]
                            if ids:
                                names.append((None, _name(ids[-1], src)))
                        elif ck == "named_imports":
                            names.extend(pair for sp in _children(c)
                                         if _kind(sp) == "import_specifier" and not _type_only(sp)
                                         and (pair := _spec_pairs(sp, src)))
                        for remote, local in names:
                            imports.add(local)
                            declarations[0, local] += 1
                            if r:
                                if remote is None:
                                    ns[local] = r
                                else:
                                    bind[local] = [r, remote]
            continue  # an import has no definitions or calls below it
        elif is_ts and k == "export_statement" and _field(n, "source") is not None:
            # `export { a as b } from './x'` / `export * from './x'`: a barrel re-export is an
            # import of that module too, and names reached through it resolve to the source.
            spec = _string_child(n, src)
            r = resolver.resolve_ts(rel, spec) if (resolver and spec) else None
            edges.append({"source": mod, "target": f"module:{r}" if r else f"extmodule:{spec}",
                          "relation": "imports", "confidence": "EXTRACTED"})
            if _type_only(n):
                continue
            ns_exp = next((c for c in _children(n) if _kind(c) == "namespace_export"), None)
            if ns_exp is not None:  # `export * as ns from`: one namespace object named ns
                ids = [c for c in _children(ns_exp) if _kind(c) in ("identifier", "string")]
                if ids:
                    declared.add(_name(ids[-1], src))
            clause = next((c for c in _children(n) if _kind(c) == "export_clause"), None)
            if ns_exp is not None:
                pass
            elif clause is None:
                if r and not r.endswith(".cjs"):
                    star.append(r)
                else:
                    star_ext = True  # a package's names: unknown, they may clash through `*`
            else:
                for sp in (x for x in _children(clause) if _kind(x) == "export_specifier"):
                    pair = None if _type_only(sp) else _spec_pairs(sp, src)
                    if pair and r:
                        reexp[pair[1]] = [r, pair[0]]
                    elif pair:
                        declared.add(pair[1])  # from a package: not a function of this repository
            continue
        elif is_ts and k == "export_statement":
            if _type_only(n):
                continue
            # local export list (`export { a, b as c }`) and `export default name`
            clause = next((c for c in _children(n) if _kind(c) == "export_clause"), None)
            decl = _field(n, "declaration")
            if any(_kind(c) == "default" for c in _children(n)):
                decl = None  # `export default function f`: exports `default`, not `f`
            if decl is not None:  # `export const a = 1, b`, `export var f`, `export function f`
                if _kind(decl) in ("lexical_declaration", "variable_declaration"):
                    for d in (c for c in _children(decl) if _kind(c) == "variable_declarator"):
                        declared.update(_pattern_names(_field(d, "name"), src))
                elif _field(decl, "name") is not None and _kind(decl) not in _TS_TYPES:
                    declared.add(_name(_field(decl, "name"), src))
            if clause is not None:
                for sp in (x for x in _children(clause) if _kind(x) == "export_specifier"):
                    pair = None if _type_only(sp) else _spec_pairs(sp, src)
                    if pair:
                        alias[pair[1]] = pair[0]
            elif any(_kind(c) == "default" for c in _children(n)):
                ids = [x for x in _children(n) if _kind(x) == "identifier"]
                if ids:
                    alias["default"] = _name(ids[0], src)
                    default_expr = True
                else:  # `export default 1`; a function or class here is in `exports` instead
                    declared.add("default")
        elif is_ts and k in _TS_BLOCKS:
            inner = open_scope(scope, False)
            if k == "for_in_statement":
                kind = _field(n, "kind")
                var = kind is not None and _text(kind, src) == "var"
                names = _pattern_names(_field(n, "left"), src)
                if kind is not None:
                    target = fn_scope(scope) if var else inner
                    hide(target, names)
                    inited.update((target, nm) for nm in names)
                    writes.extend((target, nm) for nm in names)
                else:
                    write_targets(scope, _field(n, "left"))
            elif k == "catch_clause":
                hide(inner, _pattern_names(_field(n, "parameter"), src))
        elif is_ts and k == "variable_declarator":
            # `var` binds in the function, `let`/`const` in the enclosing block
            p = _parent(n)
            target = fn_scope(scope) if p is not None and _kind(p) == "variable_declaration" else scope
            decl_scope[_span(n)] = target
            hide(target, _pattern_names(_field(n, "name"), src))
            if _field(n, "value") is not None:
                inited.update((target, nm) for nm in _pattern_names(_field(n, "name"), src))
        elif is_ts and k in ("assignment_expression", "augmented_assignment_expression",
                             "update_expression"):
            write_targets(scope, _field(n, "argument" if k == "update_expression" else "left"))
        elif is_ts and k in ("member_expression", "subscript_expression"):
            member = _member_ref(n, src)
            if member is not None and not _direct_callee(n):
                member_values.append((scope, *member))
            prop = _field(n, "property")
            if prop is not None and _name(prop, src) in {"call", "apply", "bind"}:
                receiver = _unparen(_field(n, "object"))
                key = _field(receiver, "property") if receiver is not None else None
                if key is not None:
                    borrowed.add(_name(key, src))
        elif is_ts and k in ("required_parameter", "optional_parameter"):
            hide(scope, _pattern_names(_field(n, "pattern"), src))
        elif is_ts and k == "formal_parameters":
            for c in _children(n):  # plain JS parameters: identifiers, patterns, defaults
                if _kind(c) not in ("required_parameter", "optional_parameter"):
                    hide(scope, _pattern_names(c, src))
        elif k in _CALLS or (is_ts and k in _JSX):
            nm = _callee_name(n, src) if k in _CALLS else None
            ref = _call_ref(n, src) if is_ts else None
            if nm and k in _CALLS:
                # a member call on something other than a plain name (`this.f()`, `a.b.f()`) has
                # no qualifier to look up; it keeps the by-name match within the file
                q = ref[0] if ref else (_member_kind(n) if is_ts else _MEMBER)
                calls.append((container, scope, nm, q))
            if ref:
                q, rn = ref
                # <div> and other lowercase JSX names are host elements, not components
                if k in _JSX and q is None and rn[:1].islower():
                    ref = None
                elif k in _JSX and q is None:
                    calls.append((container, scope, rn, None))
            if ref:
                # kept unfiltered: the traversal is LIFO, so imports at the top of the file
                # are often read after the calls below them; filtered once the file is done
                refs.append([container, scope, ref[0], ref[1]])
        for c in _children(n):
            if k in ("field_definition", "public_field_definition") and _span(c) != field_value:
                stack.append((c, nxt, scope))
            else:
                stack.append((c, nxt, inner))

    def look(sid: int, name: str):
        """What `name` means in scope `sid`: a def id, _HIDDEN, or _MISSING (unbound in the file)."""
        while sid is not None:
            names = scopes[sid]["names"]
            if name in names:
                return names[name]
            sid = scopes[sid]["parent"]
        return _MISSING

    def home(sid: int, name: str):
        """The scope that declares `name` as seen from `sid`, or None."""
        while sid is not None and name not in scopes[sid]["names"]:
            sid = scopes[sid]["parent"]
        return sid

    count: Counter = Counter()
    for sid, nm in writes:
        d = home(sid, nm)
        if d is None and nm in imports:
            d = 0
        if d is not None:
            count[d, nm] += 1
    by_assign: set = set()
    for sid, nm, nid in assigned:  # the variable an assignment writes, wherever it is declared
        d = home(sid, nm)
        # only a variable declared without a value and written once names one function
        if d is not None and scopes[d]["names"][nm] is _HIDDEN and (d, nm) not in inited \
                and count[d, nm] == declarations[d, nm] == 1:
            scopes[d]["names"][nm] = nid
            by_assign.add((d, nm))
    unstable = {key for key, n in declarations.items() if n > 1}
    unstable.update(count.keys() - by_assign)
    for d, nm in unstable:
        scopes[d]["names"][nm] = _HIDDEN
        if d == 0:
            bind.pop(nm, None)
            ns.pop(nm, None)
    for exported, local in export_locals.items():
        if scopes[0]["names"].get(local) != exports[exported]:
            del exports[exported]
            declared.add(exported)

    def this_context(sid):
        while sid is not None:
            scope = scopes[sid]
            if "this" in scope:
                cls, static = scope["this"]
                return cls, static, scope.get("method")
            kind = scope.get("kind")
            if kind is not None and kind != "arrow_function":
                break
            sid = scopes[sid]["parent"]
        return None, False, None

    def member_keys(refs):
        for sid, receiver, name, static in refs:
            if receiver == "this":
                cls, static, _ = this_context(sid)
            else:
                cls = look(sid, receiver)
            if cls in class_ids:
                yield cls, name, static

    fields.update(member_keys(member_writes))
    escaped = set(member_keys(member_values))
    base_of = {cls: look(sid, name) for cls, sid, name in subclasses}
    overridden = set()
    for cls, name, static in members.keys() | fields:
        seen_bases = {cls}
        base = base_of.get(cls)
        while base in class_ids and base not in seen_bases:
            overridden.add((base, name, static))
            seen_bases.add(base)
            base = base_of.get(base)
    mutable_ns = {(receiver, name) for sid, receiver, name, _ in member_writes
                  if receiver in ns and look(sid, receiver) is _MISSING}

    public_classes = class_ids & (set(exports.values()) | {look(0, local) for local in alias.values()})
    unstable_members = fields | escaped

    def member_target(cls, name, static):
        key = (cls, name, static)
        if key in unstable_members or (cls, None, static) in unstable_members:
            return None
        return members.get(key)

    broken = is_ts and _has_error(_root(tree))
    for caller, sid, nm, q in calls:  # resolve within-file calls only
        if not is_ts:
            tgt = defs_by_name.get(nm)
        elif q is _THIS:
            cls, static, method = this_context(sid)
            unsafe = (cls in public_classes or method in borrowed or (cls, method, static) in unstable_members
                      or (cls, None, static) in unstable_members or (cls, method, static) in overridden
                      or (cls, nm, static) in overridden or (cls, None, static) in overridden)
            tgt = None if unsafe else member_target(cls, nm, static)
        elif q is _EXPR:
            tgt = None
        elif q is _MEMBER:
            tgt = None  # The receiver of `x.y.f()` or `g().f()` is unknown.
        elif q is None:
            v = look(sid, nm)
            if v is _MISSING and broken and nm not in imports and nm not in _RESERVED:
                # error recovery can nest a declaration under a scope that never closed: in a
                # damaged tree a name unbound on the scope chain keeps the by-name match
                v = defs_by_name.get(nm, _MISSING)
            tgt = v if isinstance(v, str) else None  # hidden, imported or unbound: not here
        elif q in ns:
            continue  # `ns.f()` is the imported module's f
        elif look(sid, q) in class_ids:
            tgt = member_target(look(sid, q), nm, True)
        elif look(sid, q) is not _MISSING:
            continue  # `obj.f()`: a method of a local object, not a function of this file
        else:
            tgt = None  # `JSON.parse()` does not reference a local definition.
        if tgt and tgt != caller:
            edges.append({"source": caller, "target": tgt, "relation": "calls",
                          "confidence": "INFERRED", "confidence_score": 0.8})

    # de-dup extmodule import edges
    uniq, ek = [], set()
    for e in edges:
        key = (e["source"], e["target"], e["relation"])
        if key in ek:
            continue
        ek.add(key)
        uniq.append(e)
    frag = {"nodes": nodes, "edges": uniq}
    if is_ts:
        pending = []
        for caller, sid, q, name in refs:
            if q is None and name in bind and look(sid, name) is _MISSING:
                pending.append([caller, bind[name][0], bind[name][1], name])
            elif (q is not None and q in ns and look(sid, q) is _MISSING
                  and (q, name) not in mutable_ns and (q, None) not in mutable_ns):
                pending.append([caller, ns[q], name, name])
        # module-scope bindings only: a function under an object property (`{ f: () => 1 }`)
        # is not a local that `export { f }` could name
        local_defs = {nm: v for nm, v in scopes[0]["names"].items() if isinstance(v, str)}
        frag["xref"] = {"rel": rel, "exports": exports, "alias": alias, "locals": local_defs,
                        "export_locals": export_locals,
                        "declared": sorted(declared), "default_expr": default_expr,
                        "star_ext": star_ext,
                        "imported": bind, "reexp": reexp, "star": star, "pending": pending}
    return frag
