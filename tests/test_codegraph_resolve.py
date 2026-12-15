"""Import-resolution tests: first-party imports must reach module:<rel> nodes,
external ones must stay extmodule:<name>. Covers Python (relative/absolute/submodule
+ root-name anchor) and TS/JS (tsconfig paths alias, relative, extensionless)."""
from __future__ import annotations

import ast
import os
import subprocess
import sys

import pytest

pytest.importorskip("networkx")

from gateway.codegraph import build_graph
from gateway.codegraph.resolve import ImportResolver
from pathlib import Path


def _write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _imports(data):
    return {(l["source"], l["target"]) for l in data["links"] if l.get("relation") == "imports"}


def test_python_import_resolution(tmp_path):
    anchor = tmp_path.name
    _write(tmp_path / "pkg/__init__.py", "")
    _write(tmp_path / "pkg/b.py", "def thing():\n    return 1\n")
    _write(tmp_path / "pkg/c.py", "other = 2\n")
    _write(tmp_path / "pkg/a.py",
           "import os\n"                      # external -> extmodule
           "from .b import thing\n"           # relative submodule -> pkg/b.py
           "from pkg.c import other\n")       # absolute (subdir package) -> pkg/c.py
    _write(tmp_path / "sub/mod.py",
           f"from {anchor}.pkg.b import thing\n")  # root-name anchor -> pkg/b.py

    imp = _imports(build_graph(tmp_path))
    assert ("module:pkg/a.py", "module:pkg/b.py") in imp        # relative resolved
    assert ("module:pkg/a.py", "module:pkg/c.py") in imp        # absolute resolved
    assert ("module:pkg/a.py", "extmodule:os") in imp           # external untouched
    assert ("module:sub/mod.py", "module:pkg/b.py") in imp      # parent-on-path anchor
    # no first-party import should leak to a phantom extmodule node
    assert not any(t == "extmodule:pkg" or t == "extmodule:b" or t == "extmodule:c"
                   for _, t in imp)


def test_python_resolver_unit(tmp_path):
    _write(tmp_path / "pkg/__init__.py", "")
    r = ImportResolver(tmp_path, ["pkg/__init__.py", "pkg/b.py", "pkg/sub/d.py"])
    assert r.resolve_py_abs("pkg.b") == "pkg/b.py"
    assert r.resolve_py_abs("pkg") == "pkg/__init__.py"
    assert r.resolve_py_abs("nope.x") is None
    # from pkg.sub import d  (d is a submodule file)
    assert r.resolve_py_from("pkg/b.py", "pkg.sub", 0, ["d"]) == ["pkg/sub/d.py"]
    # relative: from . import b  (inside pkg)
    assert r.resolve_py_from("pkg/b.py", None, 1, ["b"]) == ["pkg/b.py"]
    # relative import that climbs above the graphed root must not resolve
    assert r.resolve_py_from("a.py", None, 3, ["x"]) == []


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


def test_src_layout_absolute_imports_resolve(tmp_path):
    # `src/` is not a package, so `pkg.mod` - how the import is actually written - has to
    # resolve from the top-most package dir down, not only as `src.pkg.mod`.
    _write(tmp_path / "src/pkg/__init__.py", "")
    _write(tmp_path / "src/pkg/mod.py", "VALUE = 1\n")
    _write(tmp_path / "src/pkg/app.py", "from pkg.mod import VALUE\nimport pkg.mod\n")
    imp = _imports(build_graph(tmp_path))
    assert ("module:src/pkg/app.py", "module:src/pkg/mod.py") in imp
    assert not any(t.startswith("extmodule:pkg") for _, t in imp)


def test_src_layout_alias_never_shadows_a_real_path(tmp_path):
    # `examples/pkg/mod.py` also spells out to `pkg.mod`, but only as an inferred alias:
    # the file actually importable as `pkg.mod` must win.
    for d in ("pkg", "examples/pkg"):
        _write(tmp_path / d / "__init__.py", "")
        _write(tmp_path / d / "mod.py", "VALUE = 1\n")
    r = ImportResolver(tmp_path, ["pkg/__init__.py", "pkg/mod.py",
                                  "examples/pkg/__init__.py", "examples/pkg/mod.py"])
    assert r.resolve_py_abs("pkg.mod") == "pkg/mod.py"
    assert r.resolve_py_abs("examples.pkg.mod") == "examples/pkg/mod.py"


def test_src_layout_alias_loses_to_an_exact_path_and_is_not_invented_elsewhere(tmp_path):
    # Only the setuptools src-layout is inferred. `pkg/sub/mod.py` must NOT become
    # `sub.mod`, an `examples/pkg` must not claim `pkg.mod`, and the root-name anchor
    # must not beat a real `pkg/mod.py`.
    rels = ["mod.py", "pkg/__init__.py", "pkg/mod.py", "pkg/sub/__init__.py", "pkg/sub/mod.py",
            "examples/pkg/__init__.py", "examples/pkg/mod.py",
            "src/lib/__init__.py", "src/lib/thing.py", "src/ns/deep.py"]
    r = ImportResolver(tmp_path / "pkg", rels)     # root itself named pkg -> anchor alias
    assert r.resolve_py_abs("pkg.mod") == "pkg/mod.py"      # exact beats the anchor alias
    assert r.resolve_py_abs("sub.mod") is None              # not a real import spelling
    assert r.resolve_py_abs("lib.thing") == "src/lib/thing.py"
    assert r.resolve_py_abs("ns.deep") == "src/ns/deep.py"  # namespace pkg keeps its path
    assert r.resolve_py_abs("examples.pkg.mod") == "examples/pkg/mod.py"


def _calls(data, scope=None):
    return {(l["source"], l["target"]) for l in data["links"]
            if l.get("relation") == "calls" and (scope is None or l.get("scope") == scope)}


def test_python_script_sibling_imports_and_cross_file_calls(tmp_path):
    _write(tmp_path / "scripts/helper_api.py", "def fetch():\n    return 1\n\nclass Client:\n    pass\n")
    _write(tmp_path / "scripts/json.py", "def loads():\n    return 0\n")  # shadows stdlib name
    _write(tmp_path / "pkg/__init__.py", "")
    _write(tmp_path / "pkg/json.py", "")
    _write(tmp_path / "pkg/use.py", "import json\n")  # a package directory is not on sys.path
    _write(tmp_path / "scripts/run.py",
           "import json\n"
           "import helper_api\n"
           "from helper_api import fetch as get\n"
           "def main():\n    get()\n    helper_api.Client()\n    json.loads('1')\n")
    data = build_graph(tmp_path)
    imp = _imports(data)
    assert ("module:scripts/run.py", "module:scripts/helper_api.py") in imp
    # The script's own directory precedes the standard library, so its json.py shadows it ...
    assert ("module:scripts/run.py", "module:scripts/json.py") in imp
    # ... while a package module's directory is not on sys.path.
    assert ("module:pkg/use.py", "extmodule:json") in imp
    calls = _calls(data, "cross_file")
    assert ("pyfunc:scripts/run.py:main", "pyfunc:scripts/helper_api.py:fetch") in calls
    assert ("pyfunc:scripts/run.py:main", "pyclass:scripts/helper_api.py:Client") in calls


def test_python_path_reference_uses_unique_candidates(tmp_path):
    _write(tmp_path / "containers/discovery/app.py", "def publish(): pass\n")
    _write(tmp_path / "containers/discovery/disc.py", "")
    _write(tmp_path / "containers/transfer/app.py", "def publish(): pass\n")
    _write(tmp_path / "containers/transfer/job.py",
           "import sys\nfrom pathlib import Path\n"
           "HERE = Path(__file__).resolve().parent\n"
           "sys.path.insert(0, str(HERE if (HERE / 'disc.py').is_file() else HERE.parent / 'discovery'))\n"
           "from app import publish\nimport disc\npublish()\n")
    data = build_graph(tmp_path)
    edges = {e["target"]: e.get("dynamic_path", False) for e in data["links"]
             if e["source"] == "module:containers/transfer/job.py" and e["target"].startswith("module:")}
    assert edges == {"module:containers/transfer/app.py": True, "module:containers/discovery/disc.py": False}
    assert not _calls(data, "cross_file")


def test_ts_cross_file_calls_follow_bindings_and_barrels(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "tsconfig.json", '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}')
    _write(tmp_path / "src/lib/pay.ts",
           "export function settle() { return 1 }\nexport const helper = () => 2\n")
    _write(tmp_path / "src/lib/index.ts", "export { settle as settleIt } from './pay'\nexport * from './pay'\n")
    _write(tmp_path / "src/ui/Card.tsx", "export default function Card() { return null }\n")
    _write(tmp_path / "src/app/page.tsx",
           "import { settleIt } from '@/lib'\n"
           "import * as lib from '@/lib'\n"
           "import Card from '../ui/Card'\n"
           "import { other } from 'external-pkg'\n"
           "export function Page() { settleIt(); lib.helper(); other(); return <Card /> }\n")
    data = build_graph(tmp_path)
    calls = _calls(data, "cross_file")
    page = "tsx:src/app/page.tsx:Page#L5"
    assert (page, "typescript:src/lib/pay.ts:settle#L1") in calls      # aliased barrel re-export
    assert (page, "typescript:src/lib/pay.ts:helper#L2") in calls      # namespace + export *
    assert (page, "tsx:src/ui/Card.tsx:Card#L1") in calls              # default import, JSX use
    assert all(not t.startswith("extmodule:") for _, t in calls)
    imp = _imports(data)
    assert ("module:src/lib/index.ts", "module:src/lib/pay.ts") in imp  # re-export is an import
    assert data["graph"]["calls_cross_file"] == len(calls)


def test_python_bindings_follow_scope_and_shadowing(tmp_path):
    _write(tmp_path / "s/a.py", "def f():\n    return 1\n")
    _write(tmp_path / "s/b.py", "def f():\n    return 2\n")
    _write(tmp_path / "s/fetch.py", "def fetch():\n    return 3\n")
    _write(tmp_path / "s/run.py",
           "from fetch import fetch\n"
           "def one():\n    from a import f\n    f()\n"
           "def two():\n    from b import f\n    f()\n"
           "def three(fetch):\n    fetch()\n"
           "def four():\n    fetch()\n"
           "one()\ntwo()\n")
    calls = _calls(build_graph(tmp_path), "cross_file")
    assert ("pyfunc:s/run.py:one", "pyfunc:s/a.py:f") not in calls
    assert ("pyfunc:s/run.py:two", "pyfunc:s/b.py:f") not in calls
    assert ("pyfunc:s/run.py:one", "pyfunc:s/b.py:f") not in calls
    assert ("pyfunc:s/run.py:two", "pyfunc:s/a.py:f") not in calls
    assert ("pyfunc:s/run.py:four", "pyfunc:s/fetch.py:fetch") in calls   # same-named module and function
    assert not any(src == "pyfunc:s/run.py:three" for src, _ in calls)      # a parameter hides the import


def test_ts_shadowing_namespaces_and_host_elements(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "lib.ts", "export function f() { return 1 }\nexport function g() { return 2 }\n")
    _write(tmp_path / "page.tsx",
           "import { f } from './lib'\n"
           "import * as lib from './lib'\n"
           "function g() { return 0 }\n"
           "export function byParam(f: () => void) { f() }\n"
           "export function byLocal() { const f = () => 0; f() }\n"
           "export function viaNs() { lib.g(); return <div /> }\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    every = _calls(data)
    assert not any(s.startswith("tsx:page.tsx:byParam") for s, _ in cross)
    assert not any(s.startswith("tsx:page.tsx:byLocal") and "lib.ts" in t for s, t in cross)
    assert ("tsx:page.tsx:viaNs#L6", "typescript:lib.ts:g#L2") in cross
    assert ("tsx:page.tsx:viaNs#L6", "tsx:page.tsx:g#L3") not in every   # ns.g() is not the local g
    assert not any("div" in t for _, t in every)


def test_ts_exports_are_real_exports(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "a.ts", "function helper() { return 1 }\nexport function pub() { return helper() }\n")
    _write(tmp_path / "b.ts", "export function helper() { return 2 }\n")
    _write(tmp_path / "c.ts", "export function dup() { return 3 }\n")
    _write(tmp_path / "d.ts", "export function dup() { return 4 }\n")
    _write(tmp_path / "barrel.ts", "export * from './a'\nexport * from './b'\nexport * from './c'\nexport * from './d'\n")
    _write(tmp_path / "def.ts", "function impl() { return 5 }\nexport { impl as default }\n")
    _write(tmp_path / "use.ts",
           "import { helper, dup } from './barrel'\nimport Impl from './def'\n"
           "export function run() { helper(); dup(); Impl() }\n")
    cross = _calls(build_graph(tmp_path), "cross_file")
    run = "typescript:use.ts:run#L3"
    assert (run, "typescript:b.ts:helper#L1") in cross        # the exported helper, not a.ts's private one
    assert (run, "typescript:a.ts:helper#L1") not in cross
    assert not any(t.startswith(("typescript:c.ts:dup", "typescript:d.ts:dup")) for s, t in cross if s == run)
    assert (run, "typescript:def.ts:impl#L1") in cross         # export { impl as default }


def test_reexport_cycles_stay_linear(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    import time
    n = 8
    for i in range(n):
        _write(tmp_path / f"m{i}.ts", "".join(f"export * from './m{j}'\n" for j in range(n) if j != i))
    _write(tmp_path / "use.ts", "import { missing } from './m0'\nexport function run() { missing() }\n")
    start = time.monotonic()
    data = build_graph(tmp_path)
    assert time.monotonic() - start < 10
    assert not _calls(data, "cross_file")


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


def test_ts_parameters_patterns_blocks_and_nested_defs(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "lib.ts", "export function f() { return 1 }\nexport function g() { return 2 }\n"
                                "export function h() { return 3 }\nexport function k() { return 4 }\n")
    _write(tmp_path / "use.ts",
           "import { f, g, h, k } from './lib'\n"
           "export function arrow(xs) { return xs.map(f => f()) }\n"
           "export function destructure({ g }, [h]) { g(); h() }\n"
           "export function outer(k) {\n  function inner() { return k() }\n  return inner()\n}\n"
           "export function block() { if (true) { const f = () => 0; f() } }\n"
           "export function icuArgs(tree) {\n  function walk(n) { return n }\n  return walk(tree)\n}\n"
           "export function real() { f(); g() }\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    srcs = {s for s, _ in cross}
    for fn in ("arrow", "destructure", "inner", "block"):
        assert not any(s.startswith(f"typescript:use.ts:{fn}#") for s in srcs), fn
    assert ("typescript:use.ts:real#L13", "typescript:lib.ts:f#L1") in cross
    edges = {(l["source"], l["target"]): l for l in data["links"]}
    e = edges[("typescript:use.ts:icuArgs#L9", "typescript:use.ts:walk#L10")]
    assert "calls" in (e.get("relations") or [e["relation"]])                     # call beside defines
    e = edges[("typescript:use.ts:outer#L4", "typescript:use.ts:inner#L5")]
    assert "calls" in (e.get("relations") or [e["relation"]])


def test_default_is_never_guessed_and_nested_star_ambiguity_propagates(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "Foo.ts", "export function Foo() { return 1 }\n")     # no default export
    _write(tmp_path / "c.ts", "export function dup() { return 3 }\n")
    _write(tmp_path / "d.ts", "export function dup() { return 4 }\n")
    _write(tmp_path / "e.ts", "export function dup() { return 5 }\n")
    _write(tmp_path / "inner.ts", "export * from './c'\nexport * from './d'\n")     # dup ambiguous here
    _write(tmp_path / "outer.ts", "export * from './inner'\nexport * from './e'\n")
    _write(tmp_path / "use.ts", "import Foo from './Foo'\nimport { dup } from './outer'\n"
                                "export function run() { Foo(); dup() }\n")
    cross = _calls(build_graph(tmp_path), "cross_file")
    assert not any(s == "typescript:use.ts:run#L3" for s, _ in cross)


def test_deep_reexport_chain_has_no_recursion_limit(tmp_path):
    from gateway.codegraph.build import _ExportIndex
    n = 5000
    xrefs = {f"m{i}": {"exports": {}, "alias": {}, "locals": {}, "imported": {}, "reexp": {},
                       "star": [f"m{(i + 1) % n}"], "pending": []} for i in range(n)}
    xrefs["m4999"]["star"].append("leaf")
    xrefs["leaf"] = {"exports": {"x": "id:x"}, "alias": {}, "locals": {}, "imported": {}, "reexp": {},
                     "star": [], "pending": []}
    idx = _ExportIndex(xrefs)
    assert idx.lookup("m0", "x") == "id:x"
    assert idx.lookup("m0", "missing") is None


def test_python_imports_match_cpython_lookup(tmp_path):
    """Four cases where a naive search picks another file than CPython does."""
    _write(tmp_path / "gen/one.py", "")
    _write(tmp_path / "gen/two.py", "")
    _write(tmp_path / "scripts/one.py", "")
    _write(tmp_path / "scripts/two.py", "")
    _write(tmp_path / "scripts/kit.py", "")
    _write(tmp_path / "scripts/kit/__init__.py", "")
    _write(tmp_path / "scripts/pkg/__init__.py", "sub = 1\n")   # an attribute, not the root pkg/sub.py
    _write(tmp_path / "pkg/__init__.py", "")
    _write(tmp_path / "pkg/sub.py", "")
    _write(tmp_path / "scripts/run.py",
           "import sys\nfrom pathlib import Path\nGEN = Path(__file__).resolve().parents[1] / 'gen'\n"
           "sys.path.insert(1, str(GEN))\n"            # behind the script directory
           "import one\n"
           "import two\n"
           "sys.path.insert(0, str(GEN))\n"            # after `import two` ran
           "import kit\n"
           "from pkg import sub\n"
           "def later():\n    import two\n    import late\n    return two, late\n"
           "if __name__ == '__main__':\n"
           "    import json as j\n    t, l = later()\n"
           "    print(j.dumps([m.__file__ for m in (one, two, kit, sys.modules['pkg'], t, l)]))\n")
    _write(tmp_path / "gen/late.py", "")
    imp = _imports(build_graph(tmp_path))
    # CPython itself is the reference.
    import subprocess as _sp, json as _json, sys as _sys
    out = _sp.run([_sys.executable, "scripts/run.py"], cwd=tmp_path, capture_output=True, text=True, check=True)
    real = {str(Path(f).resolve().relative_to(tmp_path.resolve())) for f in _json.loads(out.stdout)}
    assert real == {"scripts/one.py", "scripts/two.py", "scripts/kit/__init__.py",
                    "scripts/pkg/__init__.py", "gen/late.py"}
    for f in real:
        assert ("module:scripts/run.py", f"module:{f}") in imp, f
    run = "module:scripts/run.py"
    assert (run, "module:scripts/one.py") in imp and (run, "module:gen/one.py") not in imp
    assert (run, "module:scripts/two.py") in imp            # module-level import before the insert
    assert (run, "module:gen/two.py") not in imp            # a deferred re-import is the cached module
    assert (run, "module:gen/late.py") in imp               # a new deferred import sees the insert
    assert (run, "module:scripts/kit/__init__.py") in imp and (run, "module:scripts/kit.py") not in imp
    assert (run, "module:scripts/pkg/__init__.py") in imp and (run, "module:pkg/sub.py") not in imp


def test_ts_lexical_scopes_end_with_their_block(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "lib.ts", "export function f() { return 1 }\nexport function g() { return 2 }\n")
    _write(tmp_path / "use.ts",
           "import { f, g } from './lib'\n"
           "export function arrow(xs) { xs.map(f => f()); return f() }\n"
           "export function blocks() { { const g = () => 0; g() } return g() }\n"
           "export const table = { f: () => f() }\n"
           "export function cb(it) { it('x', () => { const edge = (a) => a; edge(1) }) }\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    assert ("typescript:use.ts:arrow#L2", "typescript:lib.ts:f#L1") in cross   # the call after the callback
    assert ("typescript:use.ts:blocks#L3", "typescript:lib.ts:g#L2") in cross  # after the block ends
    assert ("typescript:use.ts:f#L4", "typescript:lib.ts:f#L1") in cross       # a property name binds nothing
    e = {(l["source"], l["target"]): l for l in data["links"]}[("typescript:use.ts:cb#L5", "typescript:use.ts:edge#L5")]
    assert "calls" in (e.get("relations") or [e["relation"]])                    # local call in a callback


def test_cyclic_star_barrels_do_not_depend_on_query_order(tmp_path):
    from gateway.codegraph.build import _ExportIndex
    def x(exports=None, star=()):
        return {"exports": exports or {}, "alias": {}, "locals": {}, "imported": {}, "reexp": {},
                "star": list(star), "pending": []}
    xrefs = {"A": x(star=["B", "X"]), "B": x(star=["A", "Y"]),
             "X": x({"f": "id:X.f"}), "Y": x({"f": "id:Y.f"})}
    for order in (("A", "B"), ("B", "A")):
        idx = _ExportIndex(xrefs)
        assert [idx.lookup(m, "f") for m in order] == [None, None]
    one = {"A": x(star=["B"]), "B": x(star=["A", "Y"]), "Y": x({"f": "id:Y.f"})}
    for order in (("A", "B"), ("B", "A")):
        idx = _ExportIndex(one)
        assert [idx.lookup(m, "f") for m in order] == ["id:Y.f", "id:Y.f"]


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


_LIB = "import sys\nfrom pathlib import Path\nLIB = str(Path(__file__).resolve().parents[1] / 'lib')\n"
_SHOW = "\nprint(sys.modules[{0!r}].__file__)\n"
# (files, entry arguments, importer)
_CPYTHON_CASES = {
    "negative insert lands behind the script": (
        {"scripts/run.py": _LIB + "sys.path.insert(-1, LIB)\nimport h" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a large insert index lands behind the standard library": (
        {"scripts/run.py": _LIB + "sys.path.insert(999, LIB)\nimport json" + _SHOW.format("json"),
         "lib/json.py": ""},
        ["scripts/run.py"], "scripts/run.py"),
    "a module-level re-import is the cached module": (
        {"scripts/run.py": _LIB + "import h\nsys.path.insert(0, LIB)\nfrom h import f" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a deferred multi-name import is the cached module": (
        {"scripts/run.py": _LIB + "import h\nsys.path.insert(0, LIB)\n"
                                  "def g():\n    import h, os\n    return h\ng()" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "an insert in an uncalled function does not affect another function": (
        {"scripts/run.py": _LIB + "def never():\n    sys.path.insert(0, LIB)\n"
                                  "def g():\n    import h\ng()" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a function called before the module insert does not see it": (
        {"scripts/run.py": _LIB + "def g():\n    import h\ng()\nsys.path.insert(0, LIB)" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a loaded package keeps its own submodules": (
        {"scripts/run.py": _LIB + "import pk\nsys.path.insert(0, LIB)\nimport pk.sub" + _SHOW.format("pk.sub"),
         "scripts/pk/__init__.py": "", "scripts/pk/sub.py": "f = 1\n",
         "lib/pk/__init__.py": "", "lib/pk/sub.py": "f = 1\n"},
        ["scripts/run.py"], "scripts/run.py"),
    "the last assignment before the insert wins": (
        {"scripts/run.py": _LIB + "D = '/nowhere'\nD = LIB\nsys.path.insert(0, D)\nimport h" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "an insert earlier on the same line counts": (
        {"scripts/run.py": _LIB + "sys.path.insert(0, LIB); import h" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a first load in a function module code called wins over a later module import": (
        {"scripts/run.py": _LIB + "def g():\n    import h\ng()\nsys.path.insert(0, LIB)\nfrom h import f" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a first load in a called function wins in another function": (
        {"scripts/run.py": _LIB + "def g():\n    import h\ndef q():\n    import h\n    return h\n"
                                  "g()\nsys.path.insert(0, LIB)\nq()" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a function's own insert runs after the module's": (
        {"scripts/run.py": _LIB + "HERE = str(Path(__file__).resolve().parent)\n"
                                  "def g():\n    sys.path.insert(0, LIB)\n    import h\n"
                                  "sys.path.insert(0, HERE)\ng()" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a global changed before the function is called": (
        {"scripts/run.py": _LIB + "D = '/nowhere'\ndef g():\n    sys.path.insert(0, D)\n    import h\n"
                                  "D = LIB\ng()" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a local path copies the global at call time": (
        {"scripts/run.py": _LIB + "D = str(Path(__file__).parent)\ndef g():\n    x = D\n"
                                  "    sys.path.insert(0, x)\n    import h\nD = LIB\ng()"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "an earlier import stays checked before an uncalled setup": (
        {"scripts/run.py": _LIB + "import h\ndef setup(p):\n    sys.path.insert(0, p)\n" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "an earlier import stays checked before a two-step setup": (
        {"scripts/run.py": _LIB + "def setup(p):\n    sys.path.insert(0, p)\n"
                                  "def twostep():\n    setup(LIB)\nimport h\ntwostep()" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a class body keeps its names": (
        {"scripts/run.py": _LIB + "D = LIB\nclass C:\n    D = '/nowhere'\nsys.path.insert(0, D)\nimport h"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "an unexecuted branch does not rebind": (
        {"scripts/run.py": _LIB + "D = LIB\nif False:\n    D = '/nowhere'\nsys.path.insert(0, D)\nimport h"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a call in a default value runs before a later insert": (
        {"scripts/run.py": _LIB + "def g():\n    import h\n    return 1\ndef k(x=g()):\n    pass\n"
                                  "sys.path.insert(0, LIB)" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a relative import prefers the package": (
        {"app/__init__.py": "", "app/h.py": "f = 1\n", "app/h/__init__.py": "f = 1\n",
         "app/run.py": "import sys\nfrom .h import f" + _SHOW.format("app.h")},
        ["-c", "import app.run"], "app/run.py"),
    "a name the package binds is not its submodule": (
        {"app/__init__.py": "sub = 1\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub\nprint(sys.modules['app'].__file__)\n"},
        ["-c", "import app.run"], "app/run.py"),
    "a deleted package name is the submodule again": (
        {"app/__init__.py": "sub = 1\ndel sub\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub" + _SHOW.format("app.sub")},
        ["-c", "import app.run"], "app/run.py"),
    "a regular subpackage in a later portion wins over an earlier namespace one": (
        {"scripts/run.py": _LIB + "sys.path.insert(0, LIB)\nimport ns.sub.m" + _SHOW.format("ns.sub.m"),
         "lib/ns/sub/m.py": "", "scripts/ns/sub/__init__.py": "", "scripts/ns/sub/m.py": ""},
        ["scripts/run.py"], "scripts/run.py"),
    "a conditional expression with one unknown arm is not the known arm": (
        {"scripts/run.py": _LIB + "import os\nD = LIB if len(sys.argv) > 5 else os.getcwd()\n"
                                  "sys.path.insert(0, D)\nimport h" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a built-in or preloaded module is never a local file": (
        {"scripts/run.py": "import sys\nimport time, io\nprint(getattr(sys.modules['time'], '__file__', '/builtin'))\n",
         "scripts/time.py": "", "scripts/io.py": ""},
        ["scripts/run.py"], "scripts/run.py"),
    "a function called through another one runs at that call": (
        {"scripts/run.py": _LIB + "def a():\n    import h\ndef b():\n    a()\nb()\nsys.path.insert(0, LIB)\na()"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a parent above the repository root leaves it": (
        {"scripts/run.py": "import sys\nfrom pathlib import Path\nD = Path(__file__).resolve().parent.parent.parent\n"
                           "sys.path.insert(0, str(D))\nimport h" + _SHOW.format("h"), "h.py": "f = 1\n"},
        ["scripts/run.py"], "scripts/run.py"),
    "a function called only under a condition did not load the module": (
        {"scripts/run.py": _LIB + "def a():\n    import h\nif False:\n    a()\nsys.path.insert(0, LIB)\nfrom h import f"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a local zipimport.py is never the frozen module": (
        {"scripts/run.py": "import sys\nimport zipimport\nprint(getattr(sys.modules['zipimport'], '__file__', '/frozen'))\n",
         "scripts/zipimport.py": ""},
        ["scripts/run.py"], "scripts/run.py"),
    "a Path object on sys.path is skipped": (
        {"scripts/run.py": _LIB + "sys.path.insert(0, Path(LIB))\nimport h" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a name the package binds in an executed branch is not its submodule": (
        {"app/__init__.py": "if True:\n    sub = 1\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub\nprint(sys.modules['app'].__file__)\n"},
        ["-c", "import app.run"], "app/run.py"),
    "an import that does not run does not load the module": (
        {"scripts/run.py": _LIB + "if False:\n    import pk\nsys.path.insert(0, LIB)\nimport pk.sub" + _SHOW.format("pk.sub"),
         "scripts/pk/__init__.py": "", "scripts/pk/sub.py": "f = 1\n",
         "lib/pk/__init__.py": "", "lib/pk/sub.py": "f = 1\n"},
        ["scripts/run.py"], "scripts/run.py"),
    "a class in a dead branch loads nothing": (
        {"scripts/run.py": _LIB + "if False:\n    class A:\n        import h\nsys.path.insert(0, LIB)\nfrom h import f"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a Path object keeps its place in sys.path": (
        {"scripts/run.py": _LIB + "sys.path.insert(0, Path(__file__).parent)\nsys.path.insert(1, LIB)\nimport h"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a namespace package follows the current path": (
        {"scripts/run.py": _LIB + "import ns.a\nsys.path.insert(0, LIB)\nfrom ns.b import f" + _SHOW.format("ns.b"),
         "scripts/ns/a.py": "", "scripts/ns/b.py": "f = 1\n", "lib/ns/b.py": "f = 1\n"},
        ["scripts/run.py"], "scripts/run.py"),
    "a name the package binds in some branches only": (
        {"app/__init__.py": "import sys\nif len(sys.argv) > 1:\n    sub = 1\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub" + _SHOW.format("app.sub")},
        ["-c", "import app.run"], "app/run.py"),
    "a loop target in the package is its attribute": (
        {"app/__init__.py": "for sub in [1]:\n    pass\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub\nprint(sys.modules['app'].__file__)\n"},
        ["-c", "import app.run"], "app/run.py"),
    "an import after return never runs": (
        {"scripts/run.py": _LIB + "def g():\n    return\n    import h\ng()\nsys.path.insert(0, LIB)\nimport h"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a suppressed error skips the rest of the with": (
        {"scripts/run.py": _LIB + "import contextlib\nwith contextlib.suppress(ValueError):\n    int('x')\n"
                                  "    import h\nsys.path.insert(0, LIB)\nimport h" + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a generator body runs at next()": (
        {"scripts/run.py": _LIB + "def load():\n    import h\n    yield h\ng = load()\nsys.path.insert(0, LIB)\nnext(g)"
                           + _SHOW.format("h")},
        ["scripts/run.py"], "scripts/run.py"),
    "a walrus in the package binds its attribute": (
        {"app/__init__.py": "if (sub := 1):\n    pass\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub\nprint(sys.modules['app'].__file__)\n"},
        ["-c", "import app.run"], "app/run.py"),
    "a match capture in the package may bind its attribute": (
        {"app/__init__.py": "match 1:\n    case sub:\n        pass\n", "app/sub.py": "",
         "app/run.py": "import sys\nfrom . import sub\nprint(sys.modules['app'].__file__)\n"},
        ["-c", "import app.run"], "app/run.py"),
}

def _script(body, extra=None):
    return {"scripts/run.py": _LIB + body, **(extra or {})}, ["scripts/run.py"], "scripts/run.py"


def _package(init, body="from pkg import sub\n"):
    return _script(body, {"pkg/__init__.py": init, "pkg/sub.py": ""})


_H_SWAP = "sys.path.insert(0, LIB)\nimport h\n"
_NS_FILES = {"scripts/ns/h.py": "", "lib/ns/h.py": "",
             "scripts/ns/pkg/__init__.py": "", "lib/ns/pkg/__init__.py": "",
             "scripts/ns/pkg/sub.py": "", "lib/ns/pkg/sub.py": ""}
_PK_FILES = {f"{d}/pk/{p}.py": "" for d in ("scripts", "lib") for p in ("__init__", "sub")}
_R9_CASES = {
    "nested return": _script("def load():\n    if True:\n        return\n    import h\nload()\n" + _H_SWAP),
    "return inside with": _script("from contextlib import nullcontext\ndef load():\n"
                                  "    with nullcontext():\n        return\n    import h\nload()\n" + _H_SWAP),
    "method call": _script("class C:\n    def load(self):\n        import h\nC().load()\n" + _H_SWAP),
    "nested function call": _script("def outer():\n    def load():\n        import h\n    load()\n"
                                    "outer()\n" + _H_SWAP),
    "parameter shadows function": _script("def load():\n    import h\ndef outer(load):\n    load()\n"
                                          "outer(lambda: None)\n" + _H_SWAP),
    "lambda shadows function": _script("def load():\n    import h\nload = lambda: None\nload()\n" + _H_SWAP),
    "function redefinition": _script("def load():\n    import h\ndef load(): pass\nload()\n" + _H_SWAP),
    "comparison chain": _script("def load():\n    import h\n2 < 1 < load()\n" + _H_SWAP),
    "call as an argument": _script("def load():\n    import h\nlist((load(),))\n" + _H_SWAP),
    "eager annotation": _script("def load():\n    import h\nx: load()\n" + _H_SWAP),
    "future annotation": ({"scripts/run.py": "from __future__ import annotations\n" + _LIB
                           + "def load():\n    import h\nx: load()\n" + _H_SWAP},
                          ["scripts/run.py"], "scripts/run.py"),
    "future argument annotation": ({"scripts/run.py": "from __future__ import annotations\n" + _LIB
                                    + "def load():\n    import h\ndef fn(x: load()): pass\n" + _H_SWAP},
                                   ["scripts/run.py"], "scripts/run.py"),
    "lambda body": _script("def load():\n    import h\n(lambda: load())()\n" + _H_SWAP),
    "local annotation": _script("def load():\n    import h\ndef fn():\n    x: load()\nfn()\n" + _H_SWAP),
    "alias before insert": _script("def load():\n    import h\nb = load\nb()\n" + _H_SWAP),
    "coroutine creation": _script("async def load():\n    import h\nc = load()\nc.close()\n" + _H_SWAP),
    "call argument edits the path": _script("def setup():\n    sys.path.insert(0, LIB)\n"
                                           "list((setup(),))\nimport h\n"),
    "generator resumed before insert": _script("def load():\n    import h\n    yield h\n"
                                               "g = load()\nnext(g)\n" + _H_SWAP),
    "short-circuit package walrus": _package("False and (sub := 1)\n"),
    "generator package walrus": _package("g = ((sub := i) for i in [1])\n"),
    "keyword package walrus": _package("dict(x=(sub := 1))\n"),
    "suppressed package assignment": _package("from contextlib import suppress\n"
                                              "with suppress(ValueError):\n    raise ValueError\n    sub = 1\n"),
    "assignment after suppress": _package("from contextlib import suppress\n"
                                          "with suppress(ValueError):\n    raise ValueError\nsub = 1\n"),
    "package getattr": _package("def __getattr__(name):\n    if name == 'sub': return 1\n"
                                "    raise AttributeError(name)\n"),
    "explicit submodule updates package attribute": _package("sub = 1\n", "import pkg.sub\nfrom pkg import sub\n"),
    "conditional package attribute": _package("sub = 1\n", "if True:\n    from pkg import sub\n"),
    "package rebinds own submodule": ({"pkg/__init__.py": "from . import sub\nsub = 1\n", "pkg/sub.py": ""},
                                     ["-c", "import pkg"], "pkg/__init__.py"),
    "module run root first": ({"app/__init__.py": "", "app/run.py": _LIB + "sys.path.insert(1, LIB)\nimport h\n",
                               "h.py": ""}, ["-m", "app.run"], "app/run.py"),
    "module run before path edits": ({"app/__init__.py": "", "app/run.py": "import h\n", "h.py": ""},
                                   ["-m", "app.run"], "app/run.py"),
    "indirect stdlib load": _script("import json\nsys.path.insert(0, LIB)\nimport re\n", {"lib/re.py": ""}),
    "shadow non-frozen stdlib": ({"scripts/run.py": "import importlib\n", "scripts/importlib.py": ""},
                                 ["scripts/run.py"], "scripts/run.py"),
    "namespace from import keeps cached submodule": _script(
        "import ns.h\nsys.path.insert(0, LIB)\nfrom ns import h\n", _NS_FILES),
    "namespace module re-import": _script("import ns.h\nsys.path.insert(0, LIB)\nimport ns.h\n", _NS_FILES),
    "namespace regular subpackage re-import": _script("import ns.pkg\nsys.path.insert(0, LIB)\nimport ns.pkg\n"
                                                      "import ns.pkg.sub\nimport ns.pkg.sub\n", _NS_FILES),
    "sys.modules pop": _script("import pk\nsys.modules.pop('pk')\nsys.path.insert(0, LIB)\nimport pk.sub\n", _PK_FILES),
    "sys.modules del": _script("import pk\ndel sys.modules['pk']\nsys.path.insert(0, LIB)\nimport pk.sub\n", _PK_FILES),
    "sys.modules assignment": _script("import pk\nsys.modules['pk'] = None\n"
                                      "try:\n    import pk.sub\nexcept ImportError:\n    pass\n", _PK_FILES),
    "nested class scope": _script("from h import f\nclass A:\n    from l import f\n"
                                  "    class B:\n        assert f() == 'H'\n",
                                  {"scripts/h.py": "def f(): return 'H'\n",
                                   "scripts/l.py": "def f(): return 'L'\n"}),
    "local annotation hides outer function": _script("from h import f\ndef g():\n    f: object\n    f()\n"
                                                     "try:\n    g()\nexcept UnboundLocalError:\n    pass\n"),
    "dead import does not overwrite name": _script("from h import f\nif False:\n    from l import f\nassert f == 1\n",
                                                  {"scripts/l.py": "f = 2\n"}),
    "dead package import does not overwrite name": _script(
        "import pkg\nassert pkg.f() == 'H'\n",
        {"pkg/__init__.py": "from .h import f\nif False:\n    from .l import f\n",
         "pkg/h.py": "def f(): return 'H'\n", "pkg/l.py": "def f(): return 'L'\n"}),
    "earlier import before extend definition": _script("import h\ndef setup(p):\n    sys.path.extend([p])\n"),
    "earlier function import before setup definition": _script("def load():\n    import h\nload()\n"
                                                               "def setup(p):\n    sys.path.insert(0, p)\n"),
    "earlier import before slice assignment": _script("import h\nsys.path[:0] = [LIB]\nimport h\n"),
}

# Trace imports from the fixture without preloading the modules being tested.
_RECORD = """import builtins as _vb, sys as _vs
_vf, _vo, _vseen = __file__, _vb.__import__, set()
def _vimp(_vn, _vg=None, _vl=None, _vfrom=(), _vlev=0):
    _vm = _vo(_vn, _vg, _vl, _vfrom, _vlev)
    if _vg is not None and _vg.get('__file__') == _vf:
        _vfull = _vn
        if _vlev:
            _vbase = _vg['__package__'].split('.')
            _vfull = '.'.join(_vbase[:len(_vbase) - _vlev + 1] + ([_vn] if _vn else []))
        if _vfrom:
            for _vx in _vfrom:
                _va = getattr(_vm, _vx, None)
                _vtarget = _va if isinstance(_va, type(_vs)) else _vm
                _vseen.add((_vfull, getattr(_vtarget, '__file__', None)))
        else:
            _vseen.add((_vfull, getattr(_vs.modules.get(_vfull), '__file__', None)))
    return _vm
_vb.__import__ = _vimp
"""
_REPORT = "\nprint(repr(list(_vseen)))\n"


def _trace_imports(root, importer, argv):
    path = root / importer
    source = path.read_text()
    lines = source.splitlines(keepends=True)
    future = [st.end_lineno for st in ast.parse(source).body
              if isinstance(st, ast.ImportFrom) and st.module == "__future__"]
    start = max(future, default=0)
    try:
        # The hook begins after future statements, which cannot import a tracked file here.
        path.write_text("".join(lines[:start]) + _RECORD + "".join(lines[start:]) + _REPORT)
        out = subprocess.run([sys.executable, "-S", *argv], cwd=root,
                             env={**os.environ, "PYTHONPATH": str(root)},
                             capture_output=True, text=True, check=True)
    finally:
        path.write_text(source)
    return ast.literal_eval(out.stdout.strip().splitlines()[-1])



_CPYTHON_CASES.update(_R9_CASES)


@pytest.mark.parametrize("case", sorted(_CPYTHON_CASES))
def test_certain_python_imports_match_cpython(tmp_path, case):
    files, argv, importer = _CPYTHON_CASES[case]
    base = {"scripts/h.py": "f = 1\n", "lib/h.py": "f = 1\n"}
    for rel, text in {**base, **files}.items():
        _write(tmp_path / rel, text)
    real = set()
    for name, file in _trace_imports(tmp_path, importer, argv):
        path = Path(file).resolve() if file else None
        if path and path.is_relative_to(tmp_path.resolve()):
            real.add(f"module:{path.relative_to(tmp_path.resolve()).as_posix()}")
        else:
            real.add(f"extmodule:{name.split('.')[0]}")
    if files[importer].startswith("from __future__ import"):
        real.add("extmodule:__future__")
    links = [l for l in build_graph(tmp_path)["links"]
             if l.get("relation") == "imports" and l["source"] == f"module:{importer}"]
    certain = {l["target"] for l in links if not l.get("dynamic_path")}
    assert certain <= real
    assert links


def test_python_insert_index_depends_on_startup_path(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    _write(tmp_path / "lib/json.py", "")
    importer = "scripts/run.py"
    _write(tmp_path / importer, _LIB + "sys.path.insert(64, LIB)\nimport json\n" + _SHOW.format("json"))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    short = subprocess.check_output([sys.executable, "-S", importer], cwd=tmp_path, text=True)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(str(tmp_path / f"entry{i}") for i in range(70)))
    long = subprocess.check_output([sys.executable, "-S", importer], cwd=tmp_path, text=True)
    local = (tmp_path / "lib/json.py").resolve()
    assert Path(short.strip()).resolve() != local
    assert Path(long.strip()).resolve() == local
    links = [l for l in build_graph(tmp_path)["links"] if l.get("relation") == "imports"
             and l["source"] == f"module:{importer}" and l["target"] in {"extmodule:json", "module:lib/json.py"}]
    assert links and all(l.get("dynamic_path") for l in links), links


def test_python_imports_with_run_time_paths_are_flagged(tmp_path):
    _write(tmp_path / "scripts/h.py", "")
    _write(tmp_path / "scripts/k.py", "")
    _write(tmp_path / "scripts/run.py",
           "import sys\nimport k\n"
           "def setup(p):\n    sys.path.insert(0, p)\n"
           "def g():\n    import h\n")
    _write(tmp_path / "scripts/plain.py", "import k\nimport absent_pkg\n")
    _write(tmp_path / "scripts/ext.py", "import sys, os\nsys.path.insert(0, os.environ['X'])\nimport absent_pkg\nfrom kit2 import f\n")
    links = [l for l in build_graph(tmp_path)["links"] if l.get("relation") == "imports"]
    flag = {(l["source"], l["target"]): l.get("dynamic_path", False) for l in links}
    assert flag[("module:scripts/ext.py", "extmodule:absent_pkg")] is True  # may be a run-time file
    assert flag[("module:scripts/ext.py", "extmodule:os")] is False
    assert flag[("module:scripts/ext.py", "extmodule:kit2")] is True  # `from kit2 import f` as well
    assert flag[("module:scripts/plain.py", "extmodule:absent_pkg")] is False
    assert flag[("module:scripts/run.py", "module:scripts/h.py")] is True
    assert flag[("module:scripts/run.py", "module:scripts/k.py")] is False
    assert flag[("module:scripts/plain.py", "module:scripts/k.py")] is False


def test_python_possible_loads_and_unknown_arms_are_flagged(tmp_path):
    _write(tmp_path / "scripts/h.py", "")
    _write(tmp_path / "lib/h.py", "")
    _write(tmp_path / "scripts/maybe.py", _LIB + "if len(sys.argv) > 1:\n    import h\nsys.path.insert(0, LIB)\nimport h\n")
    _write(tmp_path / "scripts/arm.py", _LIB + "import os\nsys.path.insert(0, LIB if sys.argv else os.getcwd())\nimport h\n")
    links = [l for l in build_graph(tmp_path)["links"] if l.get("relation") == "imports"]
    flag = {(l["source"], l["target"]): l.get("dynamic_path", False) for l in links}
    assert flag[("module:scripts/maybe.py", "module:scripts/h.py")] is True
    assert flag[("module:scripts/arm.py", "module:scripts/h.py")] is True


@pytest.mark.parametrize("edit", [
    "sys.path[0:0] = [LIB]", "sys.path += [LIB]", "sys.path.extend([LIB])", "sys.path = [LIB] + sys.path",
    "del sys.path[0]", "p = sys.path\np.insert(0, LIB)", "from sys import path\npath.insert(0, LIB)",
    "import site\nsite.addsitedir(LIB)", "sys.path.insert(-3, LIB)", "D = '/x'\nfor D in [LIB]:\n    pass\nsys.path.insert(0, D)",
])
def test_python_other_search_path_changes_are_flagged(tmp_path, edit):
    _write(tmp_path / "scripts/h.py", "")
    _write(tmp_path / "lib/h.py", "")
    _write(tmp_path / "scripts/run.py", _LIB + edit + "\nimport h\n")
    _write(tmp_path / "scripts/reads.py", _LIB + "print(sys.path, len(sys.path), LIB in sys.path, sys.path[0])\n"
                                         "for p in sys.path:\n    pass\nsys.path.insert(0, LIB)\nimport h\n")
    links = [l for l in build_graph(tmp_path)["links"] if l.get("relation") == "imports"]
    flag = {(l["source"], l["target"]): l.get("dynamic_path", False) for l in links}
    assert any(v for (src, _), v in flag.items() if src == "module:scripts/run.py"), edit
    assert flag[("module:scripts/reads.py", "module:scripts/h.py")] is True


@pytest.mark.parametrize("code", [
    "def a():\n    import h\nb = a\nb()\nsys.path.insert(0, LIB)\nfrom h import f\n",
    "def a():\n    import h\ndef b():\n    if False:\n        a()\nb()\nsys.path.insert(0, LIB)\nfrom h import f\n",
    "try:\n    raise ValueError\n    import h\nexcept ValueError:\n    pass\nsys.path.insert(0, LIB)\nimport h\n",
    "if False:\n    class C:\n        import h\nsys.path.insert(0, LIB)\nimport h\n",
    "s = sys\ns.path[:0] = [LIB]\nimport h\n",
    "False and sys.path.insert(0, LIB)\nimport h\n",
    "k = LIB\nk += ''\nx = k\nsys.path.insert(0, x)\nimport h\n",
    "match LIB:\n    case D:\n        pass\nsys.path.insert(0, D)\nimport h\n",
    "D = LIB\nfrom os import sep as D\nsys.path.insert(0, D)\nimport h\n",
    "from site import addsitedir\naddsitedir(LIB)\nimport h\n",
    "sys.path.insert(64, LIB)\nimport h\n",
    "sys.path.insert(-1, LIB)\nimport h\n",
    "sys.path.insert(0, LIB if len(sys.argv) > 3 else str(Path(__file__).resolve().parents[2]))\nimport h\n",
])
def test_python_unsure_search_paths_are_flagged(tmp_path, code):
    for rel in ("scripts/h.py", "lib/h.py", "scripts/ns/a.py", "lib/ns/b.py"):
        _write(tmp_path / rel, "f = 1\n")
    _write(tmp_path / "scripts/run.py", _LIB + code)
    links = [l for l in build_graph(tmp_path)["links"] if l.get("relation") == "imports"
             and l["source"] == "module:scripts/run.py" and l["target"].endswith(("h.py", "ns", "b.py", "a.py"))]
    assert links and any(l.get("dynamic_path") for l in links), code


def test_python_bindings_follow_evaluation_order(tmp_path):
    _write(tmp_path / "scripts/lib.py", "def f():\n    return 1\ndef g():\n    return 2\n")
    _write(tmp_path / "scripts/rhs.py", "from lib import f\nf = f()\n")
    _write(tmp_path / "scripts/ann.py", "from lib import f\nf: object\nf()\n")
    _write(tmp_path / "scripts/alias.py", "def k():\n    return 42\nh = k\nh()\n")
    _write(tmp_path / "scripts/now.py", "from lib import f\n(lambda: f())()\n[f() for _ in range(1)]\nfrom lib import g as f\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    local = {(l["source"], l["target"]) for l in data["links"]
             if "calls" in (l.get("relations") or [l.get("relation")])}
    assert ("module:scripts/rhs.py", "pyfunc:scripts/lib.py:f") not in cross
    assert ("module:scripts/ann.py", "pyfunc:scripts/lib.py:f") in cross
    assert ("module:scripts/alias.py", "pyfunc:scripts/alias.py:k") not in local
    assert ("module:scripts/now.py", "pyfunc:scripts/lib.py:f") not in cross


def test_python_handler_names_and_unevaluated_annotations(tmp_path):
    _write(tmp_path / "scripts/lib.py", "def f():\n    return 1\ndef T():\n    return int\n")
    _write(tmp_path / "scripts/run.py",
           "from lib import f\n"
           "try:\n    pass\nexcept ValueError as f:\n    f()\n")   # same scope as the import
    _write(tmp_path / "scripts/lazy.py",
           "from __future__ import annotations\nfrom lib import T\n"
           "def g(x: T()) -> T():\n    y: T() = 1\n    return y\n")
    cross = _calls(build_graph(tmp_path), "cross_file")
    assert not any(s == "module:scripts/run.py" for s, _ in cross)
    assert not any(s.startswith(("pyfunc:scripts/lazy.py", "module:scripts/lazy.py")) for s, _ in cross)


def test_ts_default_parameters_var_loops_and_named_expressions(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.ts", "export function f() { return 1 }\n")
    _write(tmp_path / "use.ts",
           "import { f } from './x'\n"
           "export function g(f = () => 42) { return f() }\n"
           "export function h({ f = () => 42 } = {}) { return f() }\n"
           "export function k(a: number, f: () => number = () => 1) { return f() }\n"
           "export function loop() { for (var f of [() => 42]) {} return f() }\n"
           "export const named = function f2() { return 1 }\n"
           "export function outer() { return f() }\n")
    _write(tmp_path / "expr.js",
           "import { f } from './x'\nconst g = function f() { return 0 };\nexport function use() { f(); g() }\n")
    data = build_graph(tmp_path)
    rels = {}
    for l in data["links"]:
        rels.setdefault((l["source"], l["target"]), set()).update(l.get("relations") or [l["relation"]])
    for fn in ("g", "h", "k"):
        line = {"g": 2, "h": 3, "k": 4}[fn]
        assert "calls" in rels.get((f"typescript:use.ts:{fn}#L{line}", f"typescript:use.ts:f#L{line}"), set()), fn
    cross = _calls(data, "cross_file")
    assert not any(s.startswith(("typescript:use.ts:g#", "typescript:use.ts:h#", "typescript:use.ts:k#",
                                 "typescript:use.ts:loop#")) for s, _ in cross)
    assert ("typescript:use.ts:outer#L7", "typescript:x.ts:f#L1") in cross
    # a named function expression's name is visible only inside it: `f()` in use() is the import
    assert any(s.startswith("javascript:expr.js:use#") and t == "typescript:x.ts:f#L1" for s, t in cross)


def test_ts_calls_survive_parser_error_recovery(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.ts", "export function f() { return 1 }\n")
    # reduced from a valid test file that the tree-sitter grammar only recovers from
    _write(tmp_path / "t.test.ts",
           "  const actual = await importOriginal<typeof import('./x')>()\n"
           "  return { ...actual, f: vi.fn(async () => false) }\n"
           "async function makeAdmin(label: string): Promise<string> {\n  return label\n}\n"
           "it('x', async () => { const actorId = await makeAdmin('actor3') })\n")
    data = build_graph(tmp_path)
    called = {(l["source"], l["target"]) for l in data["links"] if "calls" in (l.get("relations") or [l["relation"]])}
    assert any(t.endswith(":makeAdmin#L3") for _, t in called)


def test_mixed_named_and_star_cycles_do_not_depend_on_query_order(tmp_path):
    from gateway.codegraph.build import _ExportIndex
    def x(exports=None, star=(), reexp=None):
        return {"exports": exports or {}, "alias": {}, "locals": {}, "imported": {}, "reexp": reexp or {},
                "star": list(star), "pending": []}
    # A: export * from B, X;  B: export { f } from A;  X: export function f  (Node: X for both)
    xrefs = {"A": x(star=["B", "X"]), "B": x(reexp={"f": ["A", "f"]}), "X": x({"f": "id:X.f"})}
    for order in (("A", "B"), ("B", "A")):
        idx = _ExportIndex(xrefs)
        assert [idx.lookup(m, "f") for m in order] == ["id:X.f", "id:X.f"], order


def test_ts_export_var_value_exports_and_property_names(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.ts", "export function f() { return 1 }\nexport function g() { return 2 }\n"
                              "export function h() { return 3 }\n")
    _write(tmp_path / "v.js", "export var f = () => 0\n")
    _write(tmp_path / "barrel.ts", "export * from './x'\nexport const g = 5\n"
                                   "const table = { h: () => 0 }\nexport { h }\n")
    _write(tmp_path / "use.ts",
           "import { f } from './v.js'\nimport { g, h } from './barrel'\n"
           "export function run() { f(); g(); h() }\n")
    cross = _calls(build_graph(tmp_path), "cross_file")
    assert ("typescript:use.ts:run#L3", "javascript:v.js:f#L1") in cross      # `export var`
    assert not any(t == "typescript:x.ts:g#L2" for _, t in cross)            # a value export shadows the star
    assert not any(t.endswith(":h#L3") for _, t in cross)                    # a property is no local


def test_shared_barrel_levels_ending_in_a_cycle_stay_linear():
    from gateway.codegraph.build import _ExportIndex
    def x(exports=None, star=(), reexp=None):
        return {"exports": exports or {}, "alias": {}, "locals": {}, "imported": {}, "reexp": reexp or {},
                "star": list(star), "pending": []}
    levels = 40  # each level doubles the paths: an exponential search would never finish
    xrefs = {}
    for i in range(levels):
        xrefs[f"A{i}"] = x(star=[f"B{i}", f"C{i}"])
        nxt = f"A{i + 1}" if i + 1 < levels else "E"
        xrefs[f"B{i}"] = x(reexp={"f": [nxt, "f"]})
        xrefs[f"C{i}"] = x(reexp={"f": [nxt, "f"]})
    # the mixed cycle of the previous review at the end: E -> * (F, X), F -> { f } from E
    xrefs["E"] = x(star=["F", "X"])
    xrefs["F"] = x(reexp={"f": ["E", "f"]})
    xrefs["X"] = x({"f": "id:X.f"})
    assert _ExportIndex(xrefs).lookup("A0", "f") == "id:X.f"


def test_value_exports_conflict_and_namespace_exports():
    from gateway.codegraph.build import _ExportIndex
    def x(exports=None, star=(), declared=()):
        return {"exports": exports or {}, "alias": {}, "locals": {}, "imported": {}, "reexp": {},
                "star": list(star), "declared": list(declared), "pending": []}
    xrefs = {"F": x({"f": "id:F.f"}), "V": x(declared=["f"]),
             "both": x(star=["F", "V"]), "ns": x(star=["F"], declared=["f"])}
    idx = _ExportIndex(xrefs)
    assert idx.lookup("both", "f") is None   # a function and a value: ambiguous
    assert idx.lookup("ns", "f") is None     # `export * as f` is a namespace object


def test_ts_wrapped_components_static_members_assignments_and_exports(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "ui.tsx",
           "import { forwardRef } from 'react'\n"
           "const Item = forwardRef((props, ref) => <li ref={ref} />)\n"
           "export function List() { return <ul><Item /></ul> }\n"
           "class Groups { static key(a) { return a } add(a) { return Groups.key(a) } }\n"
           "let later\nlater = () => 1\nexport function useLater() { return later() }\n"
           "const stop = subscribe(() => 1)\nexport function off() { return stop() }\n")
    _write(tmp_path / "a.mjs", "export const g = function f() { return 42 }\n")
    _write(tmp_path / "use.mjs", "import { g } from './a.mjs'\nexport function run() { return g() }\n")
    _write(tmp_path / "d.ts", "export default function f() { return 1 }\nexport * from './x'\n")
    _write(tmp_path / "x.ts", "export function f() { return 2 }\n")
    _write(tmp_path / "use2.ts", "import { f } from './d'\nexport function go() { return f() }\n")
    data = build_graph(tmp_path)
    called = {(l["source"], l["target"]) for l in data["links"] if "calls" in (l.get("relations") or [l["relation"]])}
    assert not any(s == "tsx:ui.tsx:List#L3" for s, _ in called)
    assert any(s.startswith("tsx:ui.tsx:") and t.startswith("tsx:ui.tsx:key#") for s, t in called)
    assert ("tsx:ui.tsx:useLater#L7", "tsx:ui.tsx:later#L6") in called       # assigned later
    assert not any(s == "tsx:ui.tsx:off#L9" for s, _ in called)                # not the callback
    cross = _calls(data, "cross_file")
    assert ("javascript:use.mjs:run#L2", "javascript:a.mjs:f#L1") in cross     # exported as g
    assert ("typescript:use2.ts:go#L2", "typescript:x.ts:f#L1") in cross       # named f is the star's


def test_python_rebinding_order_handlers_annotations_and_package_attributes(tmp_path):
    _write(tmp_path / "scripts/h.py", "def f():\n    return 'H'\n")
    _write(tmp_path / "scripts/l.py", "def f():\n    return 'L'\ndef ann():\n    return int\n")
    _write(tmp_path / "scripts/run.py",
           "from h import f\nf()\nfrom l import f\nf()\n")                       # H, then L
    _write(tmp_path / "scripts/lam.py", "from h import f\nf = lambda: 0\nf()\n")   # the lambda
    _write(tmp_path / "scripts/opt.py",
           "try:\n    from h import f\nexcept ImportError:\n    f = None\nf()\n")  # still the import
    _write(tmp_path / "scripts/exc.py",
           "from h import f\ntry:\n    pass\nexcept ValueError as f:\n    (lambda: f())()\n    [f() for i in [1]]\n")
    _write(tmp_path / "scripts/loc.py", "from l import ann\ndef g():\n    x: ann() = 2\n    return x\n")
    _write(tmp_path / "pkg/__init__.py", "f: object\n")
    _write(tmp_path / "pkg/f.py", "")
    _write(tmp_path / "scripts/usepkg.py", "from pkg import f\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    assert ("module:scripts/run.py", "pyfunc:scripts/h.py:f") not in cross
    assert ("module:scripts/run.py", "pyfunc:scripts/l.py:f") not in cross
    assert not any(s == "module:scripts/lam.py" for s, _ in cross)
    assert ("module:scripts/opt.py", "pyfunc:scripts/h.py:f") not in cross
    assert not any(s == "module:scripts/exc.py" for s, _ in cross)
    assert not any(s.startswith("pyfunc:scripts/loc.py") for s, _ in cross)
    assert ("module:scripts/usepkg.py", "module:pkg/f.py") in _imports(data)


def test_ts_value_export_lists_methods_and_reassigned_names(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "v.ts", "const f = 1\nexport { f }\n")
    _write(tmp_path / "w.ts", "const a = 2\nexport { a as f }\n")
    _write(tmp_path / "dv.ts", "export default 3\n")
    _write(tmp_path / "x.ts", "export function f() { return 4 }\n")
    _write(tmp_path / "y.ts", "export { default as f } from './dv'\n")
    for i, other in enumerate(("v", "w", "y")):
        _write(tmp_path / f"b{i}.ts", f"export * from './{other}'\nexport * from './x'\n")
        _write(tmp_path / f"u{i}.ts", f"import {{ f }} from './b{i}'\nexport function run() {{ return f() }}\n")
    _write(tmp_path / "cls.ts",
           "function key() { return 0 }\n"
           "class A { static key() { return 1 } go() { return this.key() } }\n"
           "class B { static key() { return 2 } run() { return B.key() } }\n"
           "let h = () => 1\nh = () => 2\nexport function useH() { return h() }\n"
           "function g() { return 3 }\ng = null\nexport function useG() { return g() }\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    for i in range(3):  # a value and a function under one star name: ambiguous, no edge
        assert not any(s.startswith(f"typescript:u{i}.ts:") for s, _ in cross), i
    called = _calls(data)
    # an instance has no static `key`, and `this.key()` is never the top-level `key`
    assert not any(s == "typescript:cls.ts:go#L2" for s, _ in called)
    assert ("typescript:cls.ts:run#L3", "typescript:cls.ts:key#L3") in called
    assert ("typescript:cls.ts:run#L3", "typescript:cls.ts:key#L2") not in called
    assert not any(s in ("typescript:cls.ts:useH#L6", "typescript:cls.ts:useG#L9") for s, _ in called)


def test_exhausted_cycle_budget_gives_no_edge():
    from gateway.codegraph import build as b
    def x(exports=None, star=(), reexp=None):
        return {"exports": exports or {}, "alias": {}, "locals": {}, "imported": {},
                "reexp": reexp or {}, "star": list(star), "declared": [], "pending": []}
    # A: export { f } from B;  B: export * from A, X;  X, G: export function f;  top: export * from A, G
    xrefs = {"A": x(reexp={"f": ["B", "f"]}), "B": x(star=["A", "X"]), "X": x({"f": "id:X.f"}),
             "G": x({"f": "id:G.f"}), "top": x(star=["A", "G"])}
    assert b._ExportIndex(xrefs).lookup("top", "f") is None  # X's f and G's f: ambiguous
    old = b._MAX_SCC_STEPS
    b._MAX_SCC_STEPS = 0
    try:
        assert b._ExportIndex(xrefs).lookup("top", "f") is None    # A unknown, so not G's f either
    finally:
        b._MAX_SCC_STEPS = old


def test_ts_bindings_follow_es_semantics(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "live.mjs", "export let f = () => 1\nf = () => 2\n")
    _write(tmp_path / "u1.mjs", "import { f } from './live.mjs'\nexport function run() { return f() }\n")
    _write(tmp_path / "x.mjs", "export function f() { return 1 }\nexport default f\n")
    _write(tmp_path / "y.mjs", "export { default as f } from './x.mjs'\n")
    _write(tmp_path / "xy.mjs", "export * from './x.mjs'\nexport * from './y.mjs'\n")
    _write(tmp_path / "u2.mjs", "import { f } from './xy.mjs'\nexport function run() { return f() }\n")
    _write(tmp_path / "ext.mjs", "export * from './x.mjs'\nexport { sep as f } from 'node:path'\n")
    _write(tmp_path / "u3.mjs", "import { f } from './ext.mjs'\nexport function run() { return f() }\n")
    _write(tmp_path / "star.mjs", "export * from './x.mjs'\nexport * from 'some-package'\n")
    _write(tmp_path / "u4.mjs", "import { f } from './star.mjs'\nexport function run() { return f() }\n")
    _write(tmp_path / "t.ts", "export interface f { a: number }\n")
    _write(tmp_path / "tx.ts", "export * from './t'\nexport * from './x.mjs'\n")
    _write(tmp_path / "u5.ts", "import { f } from './tx'\nexport function run() { return f() }\n")
    _write(tmp_path / "anon.mjs", "export default () => 42\n")
    _write(tmp_path / "u6.mjs", "import g from './anon.mjs'\nexport function run() { return g() }\n")
    _write(tmp_path / "cls.mjs",
           "class A { f() { return 1 }\n  static f() { return 2 }\n"
           "  go() { return this.f() }\n"
           "  static sgo() { return this.f() }\n"
           "  nested() { return function () { return this.f() } }\n"
           "  arrow() { return () => this.f() } }\n"
           "function parse() { return 0 }\n"
           "export function p() { return JSON.parse('2') }\n"
           "function h() { return 1 }\nexport function paren() { return (h)() }\n"
           "let k = () => 1\n;[k] = [() => 2]\nexport function useK() { return k() }\n")
    data = build_graph(tmp_path)
    cross = _calls(data, "cross_file")
    by = lambda f: {t for s, t in cross if s.startswith(f"javascript:{f}:") or s.startswith(f"typescript:{f}:")}
    assert by("u1.mjs") == set()                                  # a live binding written again
    assert by("u2.mjs") == set()                                  # two bindings under `*`: ambiguous
    assert by("u3.mjs") == set()                                  # a package's export shadows `*`
    assert by("u4.mjs") == set()                                  # a package's `*` may provide f
    assert by("u5.ts") == {"javascript:x.mjs:f#L1"}               # a type has no run-time binding
    assert by("u6.mjs") == {"javascript:anon.mjs:default#L1"}     # anonymous default export
    called = _calls(data)
    assert {t for s, t in called if s == "javascript:cls.mjs:go#L3"} == {"javascript:cls.mjs:f#L1"}
    assert {t for s, t in called if s == "javascript:cls.mjs:sgo#L4"} == {"javascript:cls.mjs:f#L2"}
    assert {t for s, t in called if s == "javascript:cls.mjs:arrow#L6"} == {"javascript:cls.mjs:f#L1"} \
        or {t for s, t in called if s.startswith("javascript:cls.mjs:") and "#L6" in s} == {"javascript:cls.mjs:f#L1"}
    assert not any(s.startswith("javascript:cls.mjs:nested") or s.startswith("javascript:cls.mjs:p#")
                   for s, _ in called)
    assert ("javascript:cls.mjs:paren#L10", "javascript:cls.mjs:h#L9") in called
    assert not any(s == "javascript:cls.mjs:useK#L12" for s, _ in called)


def test_cycle_answers_do_not_depend_on_query_order():
    from gateway.codegraph import build as b
    def x(exports=None, star=(), reexp=None):
        return {"exports": exports or {}, "alias": {}, "locals": {}, "imported": {},
                "reexp": reexp or {}, "star": list(star), "declared": [], "pending": []}
    # two independent cycles A <-> B (to X.f) and P <-> Q (to Y.f), a budget only one could use up
    xrefs = {"A": x(reexp={"f": ["B", "f"]}), "B": x(star=["A", "X"]), "X": x({"f": "id:X.f"}),
             "P": x(reexp={"f": ["Q", "f"]}), "Q": x(star=["P", "Y"]), "Y": x({"f": "id:Y.f"})}
    old = b._MAX_CYCLE_STEPS
    b._MAX_CYCLE_STEPS = 12
    try:
        answers = set()
        for order in (("A", "P"), ("P", "A")):
            idx = b._ExportIndex(xrefs)
            answers.add(tuple(sorted((r, str(idx.lookup(r, "f"))) for r in order)))
        assert len(answers) == 1, answers
    finally:
        b._MAX_CYCLE_STEPS = old


def test_python_class_bodies_and_annotations_bind_in_order(tmp_path):
    _write(tmp_path / "scripts/h.py", "def f():\n    return 'H'\n")
    _write(tmp_path / "scripts/l.py", "def f():\n    return 'L'\n")
    _write(tmp_path / "scripts/cls.py", "from h import f\nclass A:\n    x = f()\nfrom l import f\n")
    _write(tmp_path / "scripts/ann.py", "def g():\n    from h import f\n    f: object\n    return f()\ng()\n")
    _write(tmp_path / "scripts/later.py", "class A:\n    def m(self):\n        return k()\ndef k():\n    return 1\n")
    data = build_graph(tmp_path)
    assert ("pymethod:scripts/later.py:A.m", "pyfunc:scripts/later.py:k") in _calls(data)  # a method runs later
    cross = _calls(data, "cross_file")
    assert not any(s == "module:scripts/cls.py" for s, _ in cross)
    assert ("pyfunc:scripts/ann.py:g", "pyfunc:scripts/h.py:f") not in cross


def test_js_named_default_and_local_export_share_the_binding(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    files = {
        "x.mjs": "export default function f(){return 1}\nexport {f}\n",
        "y.mjs": "export {default as f} from './x.mjs'\n",
        "barrel.mjs": "export * from './x.mjs'\nexport * from './y.mjs'\n",
        "use.mjs": "import {f} from './barrel.mjs'\nf()\n",
    }
    for rel, source in files.items():
        _write(tmp_path / rel, source)
    assert _calls(build_graph(tmp_path), "cross_file") == {
        ("module:use.mjs", "javascript:x.mjs:f#L1")
    }


@pytest.mark.parametrize(("source", "expected"), [
    ("function f(){return 1}\nfunction factory(x){return ()=>2}\n"
     "function g(){return factory(f)()}\n", {("javascript:x.mjs:g#L3", "javascript:x.mjs:factory#L2")}),
    ("class A {\n f(){return 1}\n go=()=>this.f()\n}\n",
     {("javascript:x.mjs:go#L3", "javascript:x.mjs:f#L2")}),
    ("class A {\n f(){return 1}\n make(){return function* (){yield this.f()}}\n}\n"
     "const a = new A(); a.make().call({f:()=>2}).next()\n", set()),
])
def test_js_callee_and_this_are_unambiguous(tmp_path, source, expected):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.mjs", source)
    assert {(s, t) for s, t in _calls(build_graph(tmp_path)) if not t.endswith(":A#L1")} == expected


@pytest.mark.parametrize(("init", "source", "targets", "calls"), [
    ("", "import ns.b\nsys.path.insert(0, LIB)\nfrom ns.b import f\nf()\n",
     {"module:scripts/ns/b.py"}, set()),
    ("if False and (sub := 1): pass\n", "from pkg import sub\n",
     {"module:pkg/__init__.py", "module:pkg/sub.py"}, set()),
    ("from contextlib import suppress\nwith suppress(ValueError):\n"
     "    raise ValueError\n    sub = 1\n", "from pkg import sub\n",
     {"module:pkg/sub.py"}, set()),
    ("", "from h import f\nclass A:\n    from l import f\n    class B:\n        x = f()\n",
     {"module:scripts/h.py", "module:scripts/l.py"}, {"pyfunc:scripts/h.py:f"}),
    ("", "from h import f\ndef g():\n    f: object\n    f()\n",
     {"module:scripts/h.py"}, set()),
    ("", "from h import f\nif False:\n    from l import f\nf()\n",
     {"module:scripts/h.py", "module:scripts/l.py"}, {"pyfunc:scripts/h.py:f"}),
])
def test_python_regression_import_targets_and_calls(tmp_path, init, source, targets, calls):
    for rel in ("scripts/h.py", "scripts/l.py", "scripts/ns/b.py", "lib/ns/b.py"):
        _write(tmp_path / rel, "def f(): pass\n")
    _write(tmp_path / "pkg/__init__.py", init)
    _write(tmp_path / "pkg/sub.py", "")
    _write(tmp_path / "scripts/run.py", _LIB + source)
    graph = build_graph(tmp_path)
    assert {t for s, t in _imports(graph) if s == "module:scripts/run.py" and t.startswith("module:")} == targets
    assert {t for s, t in _calls(graph, "cross_file") if s.startswith(("module:scripts/run.py", "pyfunc:scripts/run.py:"))} == calls
    if "sub :=" in init:
        assert all(e.get("dynamic_path") for e in graph["links"]
                   if e["source"] == "module:scripts/run.py" and e["target"] in targets)


@pytest.mark.parametrize(("body", "expected"), [
    ("export default function f(){return 1}\nf = () => 2\n", set()),
    ("export let f=()=>1; for(f of [()=>2]){}\n", set()),
    ("const memo=(fn,cmp)=>fn\nexport const f=memo(\n  ()=>1,\n  ()=>2\n)\n", set()),
])
def test_ts_export_values_after_writes_and_wrapping(tmp_path, body, expected):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.ts", body)
    spec = "f" if "export default" in body else "{f}"
    _write(tmp_path / "use.ts", f"import {spec} from './x'\nf()\n")
    assert {t for _, t in _calls(build_graph(tmp_path), "cross_file")} == expected


@pytest.mark.parametrize("type_export", ["export type {f} from './y'", "export {type f} from './y'",
                                        "import {f} from './y'\nexport type {f}",
                                        "import {f} from './y'\nexport {type f}"])
def test_ts_type_exports_do_not_shadow_values(tmp_path, type_export):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.ts", "export function f(){return 1}\n")
    _write(tmp_path / "y.ts", "export class f {}\n")
    _write(tmp_path / "barrel.ts", "export * from './x'\n" + type_export)
    _write(tmp_path / "use.ts", "import {f} from './barrel'\nf()\n")
    assert {t for _, t in _calls(build_graph(tmp_path), "cross_file")} == {"typescript:x.ts:f#L1"}


def test_js_default_expression_of_an_import_is_a_distinct_binding(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    files = {
        "x.mjs": "export function f(){return 1}\n",
        "y.mjs": "import {f} from './x.mjs'\nexport default f\n",
        "z.mjs": "export {default as f} from './y.mjs'\n",
        "barrel.mjs": "export * from './x.mjs'\nexport * from './z.mjs'\n",
        "use.mjs": "import * as ns from './barrel.mjs'\nns.f()\n",
    }
    for rel, source in files.items():
        _write(tmp_path / rel, source)
    assert not _calls(build_graph(tmp_path), "cross_file")


def test_export_combine_uses_hashes():
    from gateway.codegraph.build import _AMBIGUOUS, _ExportIndex

    class Binding:
        comparisons = 0

        def __init__(self, value):
            self.value = value

        def __hash__(self):
            return self.value

        def __eq__(self, other):
            Binding.comparisons += 1
            return self.value == other.value

    hits = [Binding(i) for i in range(1000)]
    assert _ExportIndex._combine(("star", None), hits) is _AMBIGUOUS
    assert Binding.comparisons < len(hits)


def test_python_dead_import_does_not_replace_a_package_reexport(tmp_path):
    _write(tmp_path / "h.py", "def f(): return 'H'\n")
    _write(tmp_path / "l.py", "def f(): return 'L'\n")
    _write(tmp_path / "pkg/__init__.py", "from h import f\nif False:\n    from l import f\n")
    _write(tmp_path / "use.py", "import pkg\nassert pkg.f() == 'H'\n")
    assert _calls(build_graph(tmp_path), "cross_file") == {("module:use.py", "pyfunc:h.py:f")}


def test_python_possible_rebind_hides_a_call_target(tmp_path):
    _write(tmp_path / "h.py", "def f(): return 'H'\n")
    _write(tmp_path / "l.py", "def f(): return 'L'\n")
    _write(tmp_path / "use.py", "from h import f\nif flag:\n    from l import f\ndef g():\n    return f()\n")
    assert not _calls(build_graph(tmp_path), "cross_file")


@pytest.mark.parametrize("source", [
    "class A { f(){return 1} m(){return this.f()} }\nA.prototype.m.call({f:()=>2})\n",
    "class A { f(){return 1} m(){return this.f()} }\nA.prototype.m.apply({f:()=>2}, [])\n",
    "class A { f(){return 1} f=()=>2; go=()=>this.f() }\n",
    "class A { f(){return 1} obj={ m(){return this.f()} } }\n",
])
def test_js_this_member_is_not_assumed_after_borrowing_or_shadowing(tmp_path, source):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.mjs", source)
    assert not _calls(build_graph(tmp_path))


@pytest.mark.parametrize("setup", [
    "def setup(LIB):\n    sys.path.insert(0, LIB)\nsetup(None)\n",
    "def setup():\n    sys.path.insert(0, LIB)\nsetup()\nsys.path.insert(0, '.')\nsetup()\n",
    "def setup():\n    sys.path.insert(0, LIB)\ndef start():\n    sys.path.insert(0, '.')\n    setup()\nstart()\n",
    "def load():\n    import h\ndef start():\n    sys.path.insert(0, LIB)\n    load()\nstart()\n",
    "change = lambda: sys.path.insert(0, LIB)\nchange()\n",
    "class C:\n    def __init__(self):\n        sys.path.insert(0, LIB)\nC()\n",
    "def load():\n    import h\nfrom alt import *\nload()\nsys.path.insert(0, LIB)\n",
    "import other\nsys.path.insert(0, LIB)\n",
    "class C:\n    def __init__(self):\n        import h\nC()\nsys.path.insert(0, LIB)\n",
    "def load():\n    def nested(x=(yield)):\n        pass\n    import h\nload()\nsys.path.insert(0, LIB)\n",
    "sys.path.insert(0, {lib!r})\n",
    "sys.__dict__['path'].insert(0, LIB)\n",
    "def setup(arg=sys.path):\n    pass\n",
    "def str(x):\n    return '/none'\n",
    "sys = object()\n",
    "import alt as sys\n",
    "import sys as s\ns.path.insert(0, LIB)\n",
    "import pathlib as os\n",
    "from site import addsitedir\n",
    "print('PYTHONPATH')\n",
])
def test_python_path_references_ignore_edit_and_call_order(tmp_path, setup):
    import_source = _LIB + setup.replace("{lib!r}", repr(str(tmp_path / "lib")))
    _write(tmp_path / "scripts/run.py", import_source + "from h import f\nfrom lone import g\ndef run():\n    f()\n    g()\n")
    for rel in ("scripts/h.py", "lib/h.py"):
        _write(tmp_path / rel, "def f(): pass\n")
    _write(tmp_path / "scripts/alt.py", "def load(): pass\n")
    _write(tmp_path / "scripts/other.py", "import h\n")
    _write(tmp_path / "elsewhere/lone.py", "def g(): pass\n")
    data = build_graph(tmp_path)
    run = "module:scripts/run.py"
    h = [e for e in data["links"] if e["source"] == run and e["target"] in {"module:scripts/h.py", "module:lib/h.py"}]
    assert h and all(e.get("dynamic_path") for e in h)
    assert any(e["source"] == run and e["target"] == "module:elsewhere/lone.py" and not e.get("dynamic_path")
               for e in data["links"])
    calls = _calls(data, "cross_file")
    if "from alt import *" not in setup:
        assert ("pyfunc:scripts/run.py:run", "pyfunc:elsewhere/lone.py:g") in calls
    assert not any(t.endswith("h.py:f") for _, t in calls)


@pytest.mark.parametrize("reference", [
    "print(sys.modules)", "from sys import modules", "import importlib as lib",
    "from importlib.util import find_spec", "loader = __import__",
    "print(sys.__dict__['modules'])", "d = sys.__dict__\nprint(d.get('modules'))",
    "def load(s=sys):\n    return s.modules\n",
    "import sys as s\ns = replacement", "import importlib, h as later",
])
def test_python_module_cache_references_have_no_unique_exception(tmp_path, reference):
    _write(tmp_path / "h.py", "def f(): pass\n")
    _write(tmp_path / "early.py", "def g(): pass\n")
    _write(tmp_path / "run.py", "import sys\nfrom early import g\ng()\n" + reference + "\nfrom h import f\nf()\n")
    data = build_graph(tmp_path)
    assert _calls(data, "cross_file") == {("module:run.py", "pyfunc:early.py:g")}
    link = next(e for e in data["links"] if e["source"] == "module:run.py" and e["target"] == "module:h.py")
    assert link.get("dynamic_path")


@pytest.mark.parametrize("binding", [
    "if True:\n    def f(): pass\n",
    "if enabled:\n    class f: pass\n",
    "match object():\n    case f: pass\n",
    "from other import *\n",
    "from other import f\n",
])
def test_python_second_module_binding_blocks_early_and_late_calls(tmp_path, binding):
    for rel in ("h.py", "other.py"):
        _write(tmp_path / rel, "def f(): pass\n")
    _write(tmp_path / "run.py", "from h import f\ndef g():\n    f()\na = g\na()\nf()\n" + binding + "f()\n")
    data = build_graph(tmp_path)
    assert not any(s.startswith(("module:run.py", "pyfunc:run.py:")) for s, _ in _calls(data))


def test_python_calls_skip_unreachable_statements(tmp_path):
    _write(tmp_path / "h.py", "def f(): pass\n")
    _write(tmp_path / "run.py", "from h import f\n"
           "def dead():\n    return\n    f()\n"
           "if False:\n    f()\n"
           "def nested():\n    if True:\n        return\n    f()\n"
           "def live():\n    return f()\n")
    assert _calls(build_graph(tmp_path), "cross_file") == {("pyfunc:run.py:live", "pyfunc:h.py:f")}


@pytest.mark.parametrize(("init", "writer", "source", "expected"), [
    ("def setup():\n    global sub\n    sub = 1\nsetup()\n", "", "from pk import sub\n", set()),
    ("def __getattr__(name): return 1\n", "", "from pk import sub\n", set()),
    ("from alt import *\n", "", "from pk import sub\n", set()),
    ("", "import pk\npk.sub = 1\n", "from pk import sub\n", set()),
    ("", "import pk as p\nsetattr(p, 'sub', 1)\n", "from pk import sub\n", set()),
    ("__path__.insert(0, 'alt')\n", "", "import pk.sub\n", set()),
    ("from pkgutil import extend_path\n", "", "import pk.sub\n", set()),
    ("from . import other as sub\n", "", "from pk import sub\n", {"module:pk/other.py"}),
    ("if condition:\n    from . import other as sub\n", "", "from pk import sub\n", set()),
    ("sub = 1\n", "", "import pk.sub\nfrom pk import sub\n", {"module:pk/sub.py"}),
    ("sub = 1\n", "", "if True:\n    import pk.sub\nfrom pk import sub\n", {"module:pk/sub.py"}),
    ("sub = 1\n", "", "from pk.sub import a\nfrom pk import sub\n", {"module:pk/sub.py"}),
    ("sub = 1\n", "", "if condition:\n    import pk.sub\nfrom pk import sub\n", set()),
    ("", "", "lazy import pk.sub\n", set()),
    ("", "", "lazy from pk.sub import a\na()\n", set()),
])
def test_python_package_import_certainty(tmp_path, init, writer, source, expected):
    for rel, text in {"pk/__init__.py": init, "pk/sub.py": "def a(): pass\n", "pk/other.py": "def a(): pass\n",
                      "alt.py": "", "writer.py": writer, "run.py": source}.items():
        _write(tmp_path / rel, text)
    graph = build_graph(tmp_path)
    imports = [e for e in graph["links"] if e["source"] == "module:run.py" and e["target"].startswith("module:pk/")]
    assert imports
    assert {e["target"] for e in imports if not e.get("dynamic_path")} == expected
    assert not _calls(graph, "cross_file")


def test_python_namespace_module_run_conflicts_with_script_lookup(tmp_path):
    for rel, text in {"app/run.py": "from . import sibling\nfrom h import f\nf()\n",
                      "app/sibling.py": "", "h.py": "def f(): pass\n", "app/h.py": "def f(): pass\n"}.items():
        _write(tmp_path / rel, text)
    graph = build_graph(tmp_path)
    assert any(e.get("dynamic_path") for e in graph["links"] if e["source"] == "module:app/run.py"
               and e["target"] == "module:h.py")
    assert not _calls(graph, "cross_file")


@pytest.mark.parametrize("code", [
    "export var f=()=>1\nvar f=()=>2",
    "export var f=()=>1\nvar f",
    "export let f=()=>1;\n(f)=()=>2",
    "export let f=()=>1\nfor ((f) of [()=>2]) {}",
    "export let f=()=>1\nfor ((f) in {}) {}",
    "export let f=()=>1\n;[f]=[()=>2]",
    "export let f=()=>1\n;({f} = {f:()=>2})",
    "const memo=fn=>()=>2\nexport const f=memo(()=>1)",
])
def test_js_second_writes_and_call_results_are_not_stable_exports(tmp_path, code):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "defs.mjs", code + "\nf();\n")
    _write(tmp_path / "run.mjs", "import {f} from './defs.mjs'\nf()\n")
    assert not any(t.startswith("javascript:defs.mjs:f#") for _, t in _calls(build_graph(tmp_path)))


@pytest.mark.parametrize("source", [
    "const C=class F { static make(){return new F()} }; C.make()",
    "const g=function F(){return F()}; g()",
])
def test_js_named_expressions_shadow_imports(tmp_path, source):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "lib.mjs", "export function F(){}")
    _write(tmp_path / "run.mjs", "import {F} from './lib.mjs';\n" + source)
    assert not _calls(build_graph(tmp_path), "cross_file")


@pytest.mark.parametrize("tail", [
    "const g=A.prototype.m; g.call({f:()=>2})",
    "A.prototype.m.call({f:()=>2})",
    "A.prototype.m.bind({f:()=>2})()",
    "const g=A['prototype']['m']; g()",
    "class B extends A { f(){return 2} }",
    "class B extends A { m(){return 2} }",
    "class B extends A {} class C extends B { f(){return 2} }",
    "A.prototype.f=()=>2",
])
def test_js_instance_calls_need_an_unescaped_receiver(tmp_path, tail):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.mjs", "class A { f(){return 1} m(){return this.f()} }\n" + tail)
    assert not any(s.startswith("javascript:x.mjs:m#") and t.startswith("javascript:x.mjs:f#")
                   for s, t in _calls(build_graph(tmp_path)))


@pytest.mark.parametrize("write", ["A.f=()=>2", "[A.f]=[()=>2]", "A['f']=()=>2", "for (A.f of [()=>2]) {}"])
def test_js_static_method_write_blocks_call(tmp_path, write):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "x.mjs", "class A { static f(){return 1} }\n" + write + "\nA.f()")
    assert not _calls(build_graph(tmp_path))


@pytest.mark.parametrize(("name", "source"), [
    ("other.cjs", "exports.f=()=>2"),
    ("other.mjs", r"export function \u0066(){return 2}"),
    ("other.mjs", r"export function \u{66}(){return 2}"),
    ("other.mjs", r"const g=()=>2; export {g as \u0066}"),
])
def test_js_stars_require_one_known_export_binding(tmp_path, name, source):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / name, source)
    _write(tmp_path / "first.mjs", "export function f(){return 1}\n")
    _write(tmp_path / "barrel.mjs", f"export * from './first.mjs'; export * from './{name}';\n")
    _write(tmp_path / "run.mjs", "import * as ns from './barrel.mjs'; ns.f?.();\n")
    assert not _calls(build_graph(tmp_path), "cross_file")


def test_python_relative_namespace_import_has_competing_portions(tmp_path):
    for rel, text in {"app/run.py": "from . import sibling\nsibling.f()\n",
                      "app/sibling.py": "def f(): pass\n", "lib/app/sibling.py": "def f(): pass\n"}.items():
        _write(tmp_path / rel, text)
    graph = build_graph(tmp_path)
    assert any(e.get("dynamic_path") for e in graph["links"] if e["source"] == "module:app/run.py"
               and e["target"] == "module:app/sibling.py")
    assert not _calls(graph, "cross_file")


def test_js_commonjs_star_uncertainty_propagates_through_named_export(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    files = {"first.mjs": "export function f() {}",
             "other.cjs": "exports.f=()=>2",
             "opaque.mjs": "export * from './other.cjs'",
             "named.mjs": "export {f} from './opaque.mjs'",
             "barrel.mjs": "export * from './first.mjs'; export * from './named.mjs'",
             "run.mjs": "import {f} from './barrel.mjs'; f()"}
    for rel, source in files.items():
        _write(tmp_path / rel, source)
    assert not _calls(build_graph(tmp_path), "cross_file")


def test_js_unicode_escape_resolves_one_export(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "lib.mjs", r"export function \u0066(){}")
    _write(tmp_path / "run.mjs", "import {f} from './lib.mjs'; f()")
    assert _calls(build_graph(tmp_path), "cross_file") == {("module:run.mjs", "javascript:lib.mjs:f#L1")}


def test_js_exported_class_can_gain_an_override_in_another_module(tmp_path):
    pytest.importorskip("tree_sitter_language_pack")
    _write(tmp_path / "base.mjs", "export class A { f(){return 1} m(){return this.f()} }\n")
    _write(tmp_path / "child.mjs", "import {A} from './base.mjs'; class B extends A { f(){return 2} }\n")
    assert not any(s.startswith("javascript:base.mjs:m#") for s, _ in _calls(build_graph(tmp_path)))
