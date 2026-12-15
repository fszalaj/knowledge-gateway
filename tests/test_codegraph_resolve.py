"""First-party import and call resolution."""

import ast

import pytest

pytest.importorskip("networkx")

from gateway.codegraph import build_graph, pyimport
from gateway.codegraph.resolve import ImportResolver


def _write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _imports(data):
    return {(l["source"], l["target"]) for l in data["links"] if l.get("relation") == "imports"}


def test_ts_import_resolution(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "tsconfig.json",
           '{\n  "compilerOptions": {\n    "baseUrl": ".",\n'
           '    "paths": { "@/*": ["./src/*"] }  // alias\n  }\n}\n')
    _write(tmp_path / "src/lib/db.ts", "export const db = 1;\n")
    _write(tmp_path / "src/lib/util.ts", "export const u = 2;\n")
    _write(tmp_path / "src/pages/home.ts",
           'import { db } from "@/lib/db";\n'        # tsconfig alias -> src/lib/db.ts
           'import { u } from "../lib/util";\n'      # relative + extensionless -> src/lib/util.ts
           'import React from "react";\n')           # external -> extmodule

    imp = _imports(build_graph(tmp_path))
    assert ("module:src/pages/home.ts", "module:src/lib/db.ts") in imp     # alias resolved
    assert ("module:src/pages/home.ts", "module:src/lib/util.ts") in imp   # relative resolved
    assert ("module:src/pages/home.ts", "extmodule:react") in imp          # external untouched
    assert not any(t == "extmodule:@/lib/db" or t == "extmodule:../lib/util" for _, t in imp)


def test_strip_jsonc_preserves_strings_with_slashes():
    # regression: // and /* inside strings (@/*, ./src/*, **/*.ts) must survive; only
    # real comments + trailing commas go. A naive regex spans @/* .. **/ and eats paths.
    import json

    from gateway.codegraph.resolve import _strip_jsonc
    raw = (
        '{\n'
        '  // line comment\n'
        '  "compilerOptions": {\n'
        '    "baseUrl": ".",\n'
        '    "paths": { "@/*": ["./src/*"] }  /* block comment */\n'
        '  },\n'
        '  "include": ["**/*.ts", "**/*.tsx",]\n'
        '}\n'
    )
    cfg = json.loads(_strip_jsonc(raw))
    assert cfg["compilerOptions"]["paths"] == {"@/*": ["./src/*"]}
    assert cfg["include"] == ["**/*.ts", "**/*.tsx"]


def test_ts_resolver_unit(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "tsconfig.json", '{"compilerOptions":{"baseUrl":".","paths":{"@/*":["./src/*"]}}}')
    # legacy.js is a compiled sibling next to the legacy.ts source
    rels = ["src/lib/db.ts", "src/lib/legacy.ts", "src/lib/legacy.js", "src/pages/home.tsx", "src/ui/index.ts"]
    r = ImportResolver(tmp_path, rels)
    assert r.resolve_ts("src/pages/home.tsx", "@/lib/db") == "src/lib/db.ts"
    assert r.resolve_ts("src/pages/home.tsx", "../ui") == "src/ui/index.ts"   # index resolution
    assert r.resolve_ts("src/pages/home.tsx", "../lib/db.js") == "src/lib/db.ts"  # .js -> .ts source
    # a .js specifier must prefer the .ts source even when a compiled .js sibling exists
    assert r.resolve_ts("src/pages/home.tsx", "../lib/legacy.js") == "src/lib/legacy.ts"
    assert r.resolve_ts("src/pages/home.tsx", "react") is None               # external
    assert r.resolve_ts("src/pages/home.tsx", "../nope") is None


def test_tsconfig_bad_types_do_not_crash(tmp_path):
    # a type-wrong tsconfig must yield no aliases, not abort the build
    _write(tmp_path / "tsconfig.json", '{"compilerOptions": ["nope"], "paths": 5}')
    r = ImportResolver(tmp_path, ["src/a.ts"])
    assert r.resolve_ts("src/a.ts", "@/x") is None


def test_strip_jsonc_trailing_comma_and_string_safety():
    import json

    from gateway.codegraph.resolve import _strip_jsonc
    assert json.loads(_strip_jsonc('{"a":1, // c\n}')) == {"a": 1}        # comma, comment, brace
    assert json.loads(_strip_jsonc('{"a":1, /* c */ }')) == {"a": 1}      # comma, block comment, brace
    assert json.loads(_strip_jsonc('{"a":"x,}","b":2}')) == {"a": "x,}", "b": 2}  # comma in string kept


def _calls(data, scope=None):
    return {(l["source"], l["target"]) for l in data["links"]
            if "calls" in l.get("relations", [l["relation"]]) and (scope is None or l.get("scope") == scope)}


def test_barrel_round_trip_and_count(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "a.ts", "export function f() { return 1 }\nimport { f as g } from './index'\nexport function h() { g() }\n")
    _write(tmp_path / "index.ts", "export * from './a'\n")
    _write(tmp_path / "b.ts", "import { f } from './index'\nexport function k() { f() }\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    assert ("typescript:a.ts:h#L3", "typescript:a.ts:f#L1") not in cross   # back into its own file
    assert ("typescript:b.ts:k#L2", "typescript:a.ts:f#L1") in cross
    assert data["graph"]["calls_cross_file"] == len(cross)


def test_python_nested_scopes_and_external_shadowing(tmp_path):
    _write(tmp_path / "scripts/one.py", "def f():\n    return 1\n")
    _write(tmp_path / "scripts/two.py", "def f():\n    return 2\n")
    _write(tmp_path / "scripts/run.py",
           "from one import f\n"
           "def outer():\n"
           "    def inner():\n        from two import f\n        return f()\n"
           "    return f()\n"
           "def ext():\n    from requests import f\n    return f()\n"
           "def helper():\n    return 0\n"
           "helper()\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    assert ("pyfunc:scripts/run.py:outer", "pyfunc:scripts/one.py:f") in cross   # inner's import stays in inner
    assert ("pyfunc:scripts/run.py:outer", "pyfunc:scripts/two.py:f") not in cross  # deferred import
    assert not any(s == "pyfunc:scripts/run.py:ext" for s, _ in cross)           # external import hides one.f
    edges = {(l["source"], l["target"]): l for l in data["links"]}
    e = edges[("module:scripts/run.py", "pyfunc:scripts/run.py:helper")]
    assert "calls" in (e.get("relations") or [e["relation"]])                    # module-level call kept


def test_export_star_as_namespace_exports_no_names(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "lib.ts", "export function f() { return 1 }\n")
    _write(tmp_path / "index.ts", "export * as lib from './lib'\n")
    _write(tmp_path / "use.ts", "import { f } from './index'\nexport function run() { f() }\n")
    assert not _calls(build_graph(tmp_path), "cross_file")


def test_python_outer_scope_parts_and_except_names(tmp_path):
    _write(tmp_path / "scripts/lib.py", "def f():\n    return 1\ndef deco():\n    return lambda x: x\n")
    _write(tmp_path / "scripts/run.py",
           "from lib import f, deco\n"
           "def a(f=f()):\n    return 0\n"                      # default value: the imported f
           "@deco()\ndef b():\n    return 0\n"                   # decorator: module scope
           "def c(f):\n    return [f() for f in [f]]\n"          # first iterable: c's f (a parameter)
           "def d():\n    try:\n        pass\n    except ValueError as f:\n        f()\n")
    cross = _calls(build_graph(tmp_path), "cross_file")
    assert ("module:scripts/run.py", "pyfunc:scripts/lib.py:f") in cross
    assert ("module:scripts/run.py", "pyfunc:scripts/lib.py:deco") in cross
    assert not any(s in ("pyfunc:scripts/run.py:c", "pyfunc:scripts/run.py:d") for s, _ in cross)


def test_python_path_expression_depth_does_not_break_the_build(tmp_path):
    deep = "Path(__file__)" + ".parent" * 1100
    _write(tmp_path / "scripts/deep.py", f"import sys\nfrom pathlib import Path\nX = {deep}\nsys.path.insert(0, str(X))\n")
    _write(tmp_path / "scripts/ok.py", "def g():\n    return 1\n")
    assert build_graph(tmp_path)["nodes"]


def _graph(tmp_path, files):
    for rel, source in files.items():
        _write(tmp_path / rel, source)
    return build_graph(tmp_path)


def _import_edges(graph, importer):
    return {e["target"]: e.get("dynamic_path", False) for e in graph["links"]
            if e["source"] == f"module:{importer}" and e["relation"] == "imports"}


def test_python_clean_imports_and_calls(tmp_path):
    graph = _graph(tmp_path, {
        "__init__.py": "",
        "pkg/__init__.py": '"""Package."""\n# sys\nfrom __future__ import annotations\n',
        "pkg/h.py": "def f(): pass\n",
        "pkg/run.py": ("# importlib, lazy\n'sys modules'\n"
                       "from . import h\nfrom pkg.h import f\n"
                       f"from {tmp_path.name}.pkg.h import f as g\n"
                       "def run():\n    f(); g(); h.f()\n"),
        "src/lib/__init__.py": "",
        "src/lib/client.py": "def send(): pass\n",
        "scripts/use.py": "from lib.client import send\nsend()\n",
    })
    assert _import_edges(graph, "pkg/run.py") == {"module:pkg/h.py": False}
    assert _import_edges(graph, "scripts/use.py") == {"module:src/lib/client.py": False}
    assert _calls(graph, "cross_file") == {
        ("pyfunc:pkg/run.py:run", "pyfunc:pkg/h.py:f"),
        ("module:scripts/use.py", "pyfunc:src/lib/client.py:send"),
    }


def test_python_resolver_reports_only_certain_targets(tmp_path):
    _write(tmp_path / "pkg/__init__.py", "")
    _write(tmp_path / "examples/pkg/__init__.py", "")
    _write(tmp_path / "lib/__init__.py", "")
    _write(tmp_path / "lib/h.py", "")
    resolver = ImportResolver(tmp_path, ["pkg/__init__.py", "pkg/b.py", "examples/pkg/__init__.py",
                                         "examples/pkg/b.py", "src/ns/mod.py", "lib/__init__.py", "lib/h.py"])
    assert resolver.resolve_py_abs("pkg.b") is None
    assert resolver.resolve_py_abs("src.ns.mod") is None
    assert resolver.resolve_py_abs("lib.h") == "lib/h.py"
    assert resolver.resolve_py_from("lib/h.py", None, 1, ["h"]) == ["lib/h.py"]
    assert resolver.resolve_py_from("a.py", None, 3, ["x"]) == []


@pytest.mark.parametrize("name", """
    sys importlib __import__ __path__ __dict__ __spec__ __loader__ __getattr__
    __builtins__ builtins setattr delattr globals vars locals exec eval modules
    meta_path path_hooks site runpy lazy
""".split())
def test_python_taint_uses_names_not_comments_or_strings(name):
    for source, expected in ((f"{name} = 1", True), (f"# {name}\ntext = {name!r}", False)):
        assert pyimport.parse_python(source).import_tainted is expected


@pytest.mark.parametrize(("source", "extra"), [
    pytest.param("import sys, alt\ns, = (sys,)\ns.modules['h'] = alt\nfrom h import f\nf()\n",
                 {}, id="cache-tuple-alias"),
    pytest.param("from sys import __dict__ as d\nd['path'].insert(0, 'lib')\nfrom h import f\nf()\n",
                 {"lib/h.py": "def f(): pass\n"}, id="search-path-dictionary"),
    pytest.param("from sys import __dict__ as d\nimport alt\nd['modules']['h'] = alt\nfrom h import f\nf()\n",
                 {}, id="cache-dictionary-single-candidate"),
    pytest.param("import sys, alt\nd = vars(sys)\nd['modules']['h'] = alt\nfrom h import f\nf()\n",
                 {}, id="cache-vars-single-candidate"),
    pytest.param("from h import f\nf()\nimport sys\n", {}, id="taint-after-call"),
])
def test_python_tainted_file_has_no_certain_imports(tmp_path, source, extra):
    graph = _graph(tmp_path, {"run.py": source, "h.py": "def f(): pass\n", "alt.py": "", **extra})
    edges = _import_edges(graph, "run.py")
    assert edges and all(edges.values())
    assert "module:h.py" in edges
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize(("init", "source", "extra"), [
    pytest.param("from cfg import __path__\n", "import pk.sub as sub\nsub.f()\n",
                 {"cfg.py": "__path__ = ['other']\n", "other/sub.py": ""}, id="package-path-import"),
    pytest.param("from cfg import dirs as __path__\n", "from pk import sub\nsub.f()\n",
                 {"cfg.py": "dirs = ['other']\n", "other/sub.py": ""}, id="package-path-alias"),
    pytest.param("from . import other as sub\nimport pk.sub\n", "from pk import sub\nsub.f()\n",
                 {}, id="reexport-then-load"),
    pytest.param("from . import other as sub\n", "import boot\nfrom pk import sub\nsub.f()\n",
                 {"boot.py": "import pk.sub\n"}, id="reexport-load-in-another-file"),
    pytest.param("import sys, alt\nsys.modules['pk.other'] = alt\nfrom . import other as sub\n",
                 "from pk import sub\nsub.f()\n", {"alt.py": ""}, id="package-cache-write"),
    pytest.param("", "import pk\np: object = pk\np.sub = 7\nfrom pk import sub\nsub.f()\n",
                 {}, id="annotated-package-alias-write"),
    pytest.param("", "import pk\np, = (pk,)\np.sub = 1\nfrom pk import sub\nsub.f()\n",
                 {}, id="tuple-package-alias-write"),
    pytest.param("", "import pk\npk.__getattr__ = lambda name: 7\nfrom pk import sub\nsub.f()\n",
                 {}, id="package-getattr-write"),
    pytest.param("import pk\npk.other = 7\nfrom . import other as sub\n", "from pk import sub\nsub.f()\n",
                 {}, id="write-to-reexport-source"),
    pytest.param("from pk import other as sub\n", "from pk import sub\nsub.f()\n",
                 {}, id="absolute-from-reexport"),
    pytest.param("import pk.sub as sub\n", "from pk import sub\nsub.f()\n", {}, id="absolute-import-reexport"),
    pytest.param("sub = 1\nimport pk.sub\n", "from pk import sub\nsub.f()\n", {}, id="value-then-submodule"),
    pytest.param("globals()['sub'] = 1\n", "from pk import sub\nsub.f()\n", {}, id="initializer-globals"),
    pytest.param("from __future__ import annotations as sub\n", "from pk import sub\nsub.f()\n",
                 {}, id="future-binding"),
])
def test_python_package_imports_outside_simple_subset(tmp_path, init, source, extra):
    graph = _graph(tmp_path, {
        "pk/__init__.py": init, "pk/sub.py": "def f(): pass\n", "pk/other.py": "def f(): pass\n",
        "run.py": source, **extra,
    })
    assert _import_edges(graph, "run.py")["module:pk/sub.py"]
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize(("source", "targets"), [
    pytest.param("from h import f\nf()\n", ["h.py", "lib/h.py"], id="competing-root-paths"),
    pytest.param("from h import f\nf()\n", ["app/h.py", "lib/h.py"], id="script-and-pythonpath"),
    pytest.param("from . import sibling\nsibling.f()\n", ["app/sibling.py"], id="relative-namespace"),
    pytest.param("from ns import sub\nsub.f()\n", ["ns/sub.py"], id="absolute-namespace"),
    pytest.param("import pk.sub as sub\nsub.f()\n",
                 ["pk/sub.py", "lib/pk/__init__.py", "lib/pk/sub.py"], id="competing-package-prefix"),
])
def test_python_ambiguous_layouts_are_unchecked(tmp_path, source, targets):
    graph = _graph(tmp_path, {"app/run.py": source, **{rel: "def f(): pass\n" if not rel.endswith("/__init__.py") else ""
                                                     for rel in targets}})
    edges = _import_edges(graph, "app/run.py")
    assert edges and all(edges.values())
    assert not _calls(graph, "cross_file")


def test_python_namespace_relative_import_does_not_prefer_one_absolute_root(tmp_path):
    graph = _graph(tmp_path, {"app/run.py": "from . import sibling\nfrom h import f\nf()\n",
                              "app/sibling.py": "", "h.py": "def f(): pass\n", "lib/h.py": "def f(): pass\n"})
    assert _import_edges(graph, "app/run.py") == {"module:app/sibling.py": True, "module:h.py": True}
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize("binding", [
    "f = lambda: None", "del f", "global f", "f += 1", "f: object", "for f in (): pass",
    "with manager() as f: pass", "try:\n    pass\nexcept Exception as f: pass",
    "(f := 1)", "match 1:\n    case [*f]: pass", "match {}:\n    case {**f}: pass",
    "from alt import *", "def other():\n    from alt import *",
    "def outer():\n    f = None\n    def inner():\n        nonlocal f",
    "[f := 1 for _ in ()]", "if False:\n    f = None",
])
def test_python_import_binding_must_stay_unique(tmp_path, binding):
    graph = _graph(tmp_path, {"h.py": "def f(): pass\n", "alt.py": "",
                              "run.py": f"from h import f\nf()\n{binding}\nf()\n"})
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize("source", [
    "import h, alt\nh.f = alt.f\nh.f()\nfrom h import f\nf()\n",
    "import h as p\np.f += 1\np.f()\n",
    "import h\np: object = h\np.f = 7\nh.f()\n",
])
def test_python_module_attribute_write_blocks_calls(tmp_path, source):
    graph = _graph(tmp_path, {"run.py": source, "h.py": "def f(): pass\n", "alt.py": "def f(): pass\n"})
    assert _import_edges(graph, "run.py")["module:h.py"] is True
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize("prefix", [
    "    return\n", "    raise RuntimeError\n", "    try:\n        return\n    finally:\n        pass\n",
    "    with ctx():\n        return\n", "    match 1:\n        case _:\n            return\n",
])
def test_python_calls_include_syntactic_sites_after_control_flow(tmp_path, prefix):
    graph = _graph(tmp_path, {"h.py": "def f(): pass\n", "run.py": f"from h import f\ndef g():\n{prefix}    f()\n"})
    assert _calls(graph, "cross_file") == {("pyfunc:run.py:g", "pyfunc:h.py:f")}


@pytest.mark.parametrize("source", [
    "from lazy import h\nlazy import j\n", "lazy \\\n import j\n", "lazy import h; lazy from j import f\n",
])
def test_python_lazy_syntax_is_parsed_and_unchecked(tmp_path, source):
    tree = pyimport.parse_python(source)
    assert tree.import_tainted
    assert all(isinstance(node, (ast.ImportFrom, ast.Import)) for node in tree.body)
    graph = _graph(tmp_path, {"run.py": source, "lazy.py": "", "h.py": "", "j.py": "def f(): pass\n"})
    edges = _import_edges(graph, "run.py")
    assert edges and all(edges.values())
    assert "module:j.py" in edges
    assert not _calls(graph, "cross_file")


def _js_graph(tmp_path, files):
    pytest.importorskip("tree_sitter_language_pack")
    return _graph(tmp_path, files)


def test_js_clean_direct_and_star_calls(tmp_path):
    graph = _js_graph(tmp_path, {
        "defs.ts": "export function f() {}\nexport const g = () => 1;\nexport default function extra() {}\n",
        "named.ts": "export { g } from './defs';\n",
        "other.ts": "export const unrelated = 0;\n",
        "barrel.ts": "export * from './named';\nexport * from './other';\n",
        "run.ts": ("import extra, {f} from './defs';\nimport * as ns from './barrel';\n"
                   "type T = typeof f;\nfunction local() {}\n"
                   r"/* \u0066 is text here */" "\nf /* call */ (); ns.g(); extra(); local();\n"),
    })
    assert _calls(graph, "cross_file") == {
        ("module:run.ts", "typescript:defs.ts:f#L1"),
        ("module:run.ts", "typescript:defs.ts:g#L2"),
        ("module:run.ts", "typescript:defs.ts:extra#L3"),
    }
    assert ("module:run.ts", "typescript:run.ts:local#L4") in _calls(graph)
    assert graph["graph"]["calls_cross_file"] == 3


@pytest.mark.parametrize("write", [
    "export let f=()=>1; (f /*comment*/)=()=>2;",
    "export let f=()=>1; (f as any)=()=>2;",
    "export let f=()=>1; f! = ()=>2;",
    "export function f() {} (f /*comment*/)=()=>2;",
    "export function f() {} (f as any)=()=>2;",
    "export function f() {} f! = ()=>2;",
    "export function f() {} f++;",
    "export function f() {} f.bind(null);",
    "export function f() {} consume(f);",
    "export function f() {} function g(f=()=>2) { f(); }",
    "export var f = () => 1;",
    "export const {f} = obj;",
])
def test_js_only_simple_declarations_and_uses_get_edges(tmp_path, write):
    graph = _js_graph(tmp_path, {"defs.mts": write + "\nf();\n",
                                 "run.mts": "import {f} from './defs.mts'; f();\n"})
    assert not _calls(graph)


def test_js_import_alias_is_subject_to_the_same_usage_rule(tmp_path):
    graph = _js_graph(tmp_path, {"defs.ts": "export function f() {}\n",
                                 "run.ts": "import {f as g} from './defs'; function h(g) { g(); } g();"})
    assert not _calls(graph)


@pytest.mark.parametrize(("path", "source"), [
    ("other.mjs", r"export function \u{0000066}() {}"),
    ("other.mjs", r"const g=()=>2; export {g as \u0066}"),
    ("other.mjs", "export {f} from './common.cjs';"),
    ("other.mjs", "export {f} from './common.js';"),
    ("other.mjs", "export * from './leaf.mjs';"),
    ("other.mjs", "export const f = 2;"),
    ("other.mjs", "export {f} from './first.mjs';"),
    ("other.mjs", "export * from './barrel.mjs';"),
    ("common.cjs", "exports.f = () => 2;"),
    ("common.js", "exports.f = () => 2;"),
    ("missing.mjs", None),
])
def test_js_stars_require_one_known_esm_provider(tmp_path, path, source):
    files = {"first.mjs": "export function f() {}",
             "common.cjs": "exports.f = () => 2;", "common.js": "module.exports.f = () => 2;",
             "leaf.mjs": "export function unrelated() {}",
             "barrel.mjs": f"export * from './first.mjs'; export * from './{path}';",
             "run.mjs": "import * as ns from './barrel.mjs'; ns.f();"}
    if source is not None:
        files[path] = source
    assert not _calls(_js_graph(tmp_path, files), "cross_file")


def test_js_unicode_identifier_blocks_both_cross_file_directions(tmp_path):
    graph = _js_graph(tmp_path, {
        "leaf.mjs": "export function g() {}",
        "escaped.mjs": "import {g} from './leaf.mjs'; g(); " r"export function \u0066() {}",
        "run.mjs": "import {f} from './escaped.mjs'; f();",
    })
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize("body", [
    "class A { f(){} m(){this.f()} } const {m}=A.prototype; m.call({f:()=>2});",
    "class A { f(){} m(){this.f()} } const m=new A().m;",
    "class A { f(){} m(){this.f()} } class B extends (A) { f(){} }",
    'class A { f(){} m(){this.f()} } class B extends A { ["f"](){} }',
    "class A { f(){} } class B extends A { m(){super.f()} }",
    'class A { static f(){} static ["f"](){} } A.f();',
    "class A { static f(){} static f(){} } A.f();",
    "class A { static f(){} f(){} } A.f();",
    "class A { static f(){} } class B extends (A) {} A.f();",
    "class A { static f(){} } A.f=()=>2; A.f();",
])
def test_js_method_calls_require_a_simple_static_class(tmp_path, body):
    graph = _js_graph(tmp_path, {"use.mjs": body})
    methods = {n["id"] for n in graph["nodes"] if n["type"] == "method"}
    assert not any(target in methods for _, target in _calls(graph))


def test_js_static_method_of_unextended_class(tmp_path):
    graph = _js_graph(tmp_path, {"base.mjs": "export class A { static f() {} }\nA.f();"})
    assert _calls(graph) == {("module:base.mjs", "javascript:base.mjs:f#L1")}


def test_js_exported_class_extended_in_another_file(tmp_path):
    graph = _js_graph(tmp_path, {
        "base.mjs": "export class A { static f(){} } A.f();",
        "child.mjs": "import {A as Parent} from './base.mjs'; class B extends (Parent) {}",
    })
    assert not _calls(graph)


def test_js_deep_named_exports_do_not_recurse():
    from gateway.codegraph.build import _ExportIndex

    n = 5000
    xrefs = {str(i): {"esm": True, "exports": {}, "alias": {}, "locals": {}, "imported": {},
                      "reexp": {"f": (str(i + 1), "f")}, "declared": {"f"}, "star": [],
                      "export_deps": {str(i + 1)}} for i in range(n)}
    xrefs[str(n)] = {"esm": True, "exports": {"f": "id:f"}, "alias": {}, "locals": {}, "imported": {},
                    "reexp": {}, "declared": {"f"}, "star": [], "export_deps": set()}
    index = _ExportIndex(xrefs)
    assert index.lookup("0", "f") == "id:f"
    assert index.lookup("0", "missing") is None


def test_python_relative_import_checks_source_initializers(tmp_path):
    graph = _graph(tmp_path, {"pk/__init__.py": "", "pk/inner/__init__.py": "ready = True\n",
                              "pk/h.py": "def f(): pass\n", "pk/inner/run.py": "from ..h import f\nf()\n"})
    assert _import_edges(graph, "pk/inner/run.py") == {"module:pk/h.py": True}
    assert not _calls(graph, "cross_file")


def test_js_shared_definition_id_is_ambiguous(tmp_path):
    graph = _js_graph(tmp_path, {
        "defs.mjs": "export const f = function g() {}, h = function g() {};",
        "run.mjs": "import {f, h} from './defs.mjs'; f(); h();",
    })
    assert not _calls(graph)


def test_js_named_export_cycle_is_unresolved(tmp_path):
    graph = _js_graph(tmp_path, {
        "a.mjs": "export {f} from './b.mjs';",
        "b.mjs": "export {f} from './a.mjs';",
        "run.mjs": "import {f} from './a.mjs'; f();",
    })
    assert not _calls(graph)


def test_python_dots_in_directory_names_do_not_create_packages(tmp_path):
    graph = _graph(tmp_path, {"pk/__init__.py": "", "pk.sub/__init__.py": "", "pk.sub/h.py": "def f(): pass\n",
                              "run.py": "from pk.sub.h import f\nf()\n"})
    assert "module:pk.sub/h.py" not in _import_edges(graph, "run.py")
    assert not _calls(graph, "cross_file")


def test_js_parameter_default_does_not_bind_a_call_target(tmp_path):
    graph = _js_graph(tmp_path, {"use.mjs": "function g(f=()=>1){return f()} g(()=>2)"})
    assert _calls(graph) == {("module:use.mjs", "javascript:use.mjs:g#L1")}


@pytest.mark.parametrize(("name", "target"), [
    ("__main__", "__main__.py"),
    ("__init__", "__init__/__init__.py"),
    ("__custom__", "__custom__.py"),
])
def test_python_dunder_module_names_are_uncertain(tmp_path, name, target):
    graph = _graph(tmp_path, {"run.py": f"from {name} import f\nf()\n", target: "def f(): pass\n"})
    assert _import_edges(graph, "run.py") == {f"module:{target}": True}
    assert not _calls(graph)


def test_python_identifiers_are_normalized_before_taint_and_binding(tmp_path):
    graph = _graph(tmp_path, {
        "run.py": "import ｓｙｓ as s, alt\ns.ｍｏｄｕｌｅｓ['h'] = alt\nfrom h import f\nf()\n",
        "use.py": "from alt import f\nｆ = None\nf()\n",
        "h.py": "def f(): pass\n",
        "alt.py": "def f(): pass\n",
    })
    assert _import_edges(graph, "run.py")["module:h.py"]
    assert not _calls(graph)


@pytest.mark.parametrize("line", ["# header\nlazy import h", "\nlazy from h import f", "ｌａｚｙ = 1\nimport h"])
def test_python_lazy_tokens_taint_every_import(tmp_path, line):
    graph = _graph(tmp_path, {"run.py": line + "\n", "h.py": "def f(): pass\n"})
    assert _import_edges(graph, "run.py") == {"module:h.py": True}


@pytest.mark.parametrize("source", [
    "import h\nclass A:\n    def g(self): return h.__f()\n",
    "from h import f as __class__\nclass A:\n    def g(self): return __class__()\n",
    "from h import __f as f\nf()\n",
    "import h as __h\n__h.f()\n",
    "from __hidden import f as g\ng()\n",
])
def test_python_no_calls_to_or_through_private_names(tmp_path, source):
    graph = _graph(tmp_path, {
        "run.py": source, "h.py": "def f(): pass\ndef __f(): pass\ndef _A__f(): pass\n",
        "__hidden.py": "def f(): pass\n",
    })
    assert not _calls(graph)


def test_python_no_calls_through_a_private_relative_package(tmp_path):
    graph = _graph(tmp_path, {
        "__hidden/__init__.py": "",
        "__hidden/run.py": "from .h import f\nf()\n",
        "__hidden/h.py": "def f(): pass\n",
    })
    assert _import_edges(graph, "__hidden/run.py") == {"module:__hidden/h.py": False}
    assert not _calls(graph)


def test_python_self_import_makes_all_bindings_uncertain(tmp_path):
    graph = _graph(tmp_path, {
        "h.py": "def f(): pass\nimport h\nimport other\nf()\nother.g()\n",
        "other.py": "def g(): pass\n",
        "run.py": "from h import f\nf()\n",
    })
    assert _import_edges(graph, "h.py") == {"module:h.py": True, "module:other.py": True}
    assert _import_edges(graph, "run.py") == {"module:h.py": True}
    assert not _calls(graph)


def test_python_decorated_definitions_are_not_callable_targets(tmp_path):
    graph = _graph(tmp_path, {
        "h.py": "def deco(value): return value\n@deco\ndef f(): pass\n@deco\nclass C: pass\nf()\n",
        "run.py": "from h import f, C\nf(); C()\n",
    })
    assert not {target for _, target in _calls(graph)} & {"pyfunc:h.py:f", "pyclass:h.py:C"}


@pytest.mark.parametrize("write", ["obj.f = 2", "obj.f += 2", "setattr(obj, 'f', 2)", "obj.__setattr__('f', 2)"])
def test_python_written_members_are_blocked_across_files(tmp_path, write):
    graph = _graph(tmp_path, {
        "boot.py": write, "h.py": "def f(): pass\ndef g(): pass\nf(); g()\n",
        "run.py": "from h import f, g\nf(); g()\n",
    })
    assert _calls(graph) == {("module:h.py", "pyfunc:h.py:g"), ("module:run.py", "pyfunc:h.py:g")}


@pytest.mark.parametrize("sibling", ["h.mts", "h.d.ts"])
def test_js_stem_collisions_block_explicit_imports(tmp_path, sibling):
    graph = _js_graph(tmp_path, {
        "h.mjs": "export function f() {}\n", sibling: "export function f() {}\n",
        "run.mjs": "import {f} from './h.mjs'; f();",
    })
    assert not _calls(graph)


def test_js_colliding_commonjs_star_source_blocks_entire_barrel(tmp_path):
    graph = _js_graph(tmp_path, {
        "x.mjs": "export function f() {}\nexport function g() {}\n",
        "y.js": "exports.f = () => 2;",
        "y.ts": "export const other = 1;",
        "barrel.mjs": "export * from './x.mjs'; export * from './y.js'; export { g } from './x.mjs';",
        "run.mjs": "import * as ns from './barrel.mjs'; ns.f(); ns.g();",
    })
    assert not _calls(graph)


@pytest.mark.parametrize("source", [
    "const A = class B { static f() {} static x = B.f = () => 2 }; A.f();",
    "const A = class B { static f() {} static child = class extends B {} }; A.f();",
    "const A = class { static f() {} }; A.f();",
    "class A { static f() {} static g() { A.f(); } } A.f();",
])
def test_js_class_members_need_a_declaration_without_self_references(tmp_path, source):
    graph = _js_graph(tmp_path, {"use.mjs": source})
    assert not _calls(graph)


@pytest.mark.parametrize(("path", "write"), [
    ("use.mjs", "import {A} from './base.mjs'; A.f = () => 2;"),
    ("use.mjs", "obj.other += 1;"),
    ("use.py", "setattr(obj, 'other', 2)"),
])
def test_js_static_class_members_must_stay_unwritten_across_files(tmp_path, path, write):
    graph = _js_graph(tmp_path, {
        "base.mjs": "export class A { static f() {} static other() {} }\nfunction g() { A.f(); }",
        path: write,
    })
    assert not _calls(graph)


def test_js_with_statement_taints_the_file(tmp_path):
    graph = _js_graph(tmp_path, {
        "use.cjs": 'function f() {}\nwith ({["f"]() {}}) f();\nf();',
    })
    assert not _calls(graph)
