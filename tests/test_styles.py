"""Static HTML/CSS and component links. All fixture values are synthetic."""
import json

import pytest

pytest.importorskip("networkx")
pytest.importorskip("tree_sitter_language_pack")

from gateway.codegraph import build_graph


def _write(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _edges(data, relation):
    return {(e["source"], e["target"]): e["confidence"] for e in data["links"]
            if relation in e.get("relations", (e.get("relation"),))}


def test_markup_stylesheet_chain_and_inline_styles(tmp_path):
    _write(tmp_path, {
        "pages/demo.html": """
        <link rel="alternate stylesheet" href="../styles/controls.css?v=PRIVATE#frag">
        <style>.local { box-shadow: var(--rest); }</style>
        <a class="local press PRIVATE" style="color: var(--ink)">PRIVATE</a>
        <script>const text = '<link rel="stylesheet" href="ignored.css">'</script>""",
        "styles/controls.css": """@import url('./tokens.css') layer(base);
        @media (pointer:fine) { .press:focus-visible { box-shadow: var(--rest); } }
        .press:hover { color: var(--ink) }""",
        "styles/tokens.css": """:root { --ink: PRIVATE;
          --rest: 0 2px var(--unknown, var(--ink)); }""",
        "unused.css": ".press { color: red } :root { --ink: red }",
    })
    g = build_graph(tmp_path)
    assert "PRIVATE" not in json.dumps(g)
    assert _edges(g, "imports") == {
        ("module:pages/demo.html", "module:styles/controls.css"): "EXTRACTED",
        ("module:styles/controls.css", "module:styles/tokens.css"): "EXTRACTED",
    }
    assert set(_edges(g, "uses_class")) == {
        ("module:pages/demo.html", "cssclass:pages/demo.html:local"),
        ("module:pages/demo.html", "cssclass:styles/controls.css:press"),
    }
    ink = "cssvar:styles/tokens.css:--ink"
    rest = "cssvar:styles/tokens.css:--rest"
    assert set(_edges(g, "uses_variable")) == {
        ("cssclass:pages/demo.html:local", rest),
        ("cssclass:styles/controls.css:press", rest),
        ("cssclass:styles/controls.css:press", ink),
        ("module:pages/demo.html", ink),
        (rest, ink),
    }
    nodes = {n["id"]: n for n in g["nodes"]}
    assert nodes["cssclass:pages/demo.html:local"]["source_location"] == "L3"
    assert nodes[rest]["source_location"] == "L2"
    assert nodes[rest]["source_file"] == "styles/tokens.css"
    assert _edges(g, "defines")[("module:styles/tokens.css", ink)] == "EXTRACTED"
    assert g == build_graph(tmp_path)


def test_scoped_css_modules_and_inherited_classes(tmp_path):
    _write(tmp_path, {
        "main.ts": "import './shared.css'; import { Button } from './Button';",
        "shared.css": "@import 'tokens.css'; .press { transform: scale(var(--press)); }",
        "tokens.css": ":root { --press: 1; --shadow: none; }",
        "tsconfig.json": '{"compilerOptions":{"paths":{"@/*":["./*"]}}}',
        "Button.tsx": """
        import styles from '@/button.module.css'
        export function Button({active, value}) {
          return <button className={cn("press", active && styles.root,
                       active ? styles["is-active"] : styles[value])}
                         style={{boxShadow: 'var(--shadow)'}} />
        }""",
        "button.module.css": ".root { padding: 1rem } .is-active { color: red; } .value {}",
        "other.module.css": ".root {} .press {}",
        "other.jsx": "import './other.module.css'; export const Other=()=><a className='press'/>",
    })
    g = build_graph(tmp_path)
    component = "tsx:Button.tsx:Button#L3"
    assert _edges(g, "imports")[("module:Button.tsx", "module:button.module.css")] == "EXTRACTED"
    assert "extmodule:@/button.module.css" not in {n["id"] for n in g["nodes"]}
    assert _edges(g, "uses_class") == {
        (component, "cssclass:button.module.css:root"): "EXTRACTED",
        (component, "cssclass:button.module.css:is-active"): "EXTRACTED",
        (component, "cssclass:shared.css:press"): "INFERRED",
    }
    assert set(_edges(g, "uses_variable")) == {
        (component, "cssvar:tokens.css:--shadow"),
        ("cssclass:shared.css:press", "cssvar:tokens.css:--press"),
    }


def test_static_utility_references_do_not_copy_class_strings(tmp_path):
    _write(tmp_path, {
        "base.css": r"""@theme inline { --shadow-raised: var(--depth); }
        :root { --depth: 4px; --brand: red; }
        @utility action { color: var(--brand) }
        .hover\:press:hover { color:var(--brand); }""",
        "action.jsx": """
        import './base.css'
        export function Action() {
          return <button className="focus:action hover:press shadow-raised bg-[var(--brand)] bg-[url(PRIVATE)]" />
        }""",
    })
    g = build_graph(tmp_path)
    source = "javascript:action.jsx:Action#L3"
    assert set(_edges(g, "uses_class")) == {
        (source, "cssclass:base.css:action"),
        (source, "cssclass:base.css:hover:press"),
    }
    assert set(_edges(g, "uses_variable")) == {
        ("cssclass:base.css:action", "cssvar:base.css:--brand"),
        ("cssclass:base.css:hover:press", "cssvar:base.css:--brand"),
        ("cssvar:base.css:--shadow-raised", "cssvar:base.css:--depth"),
        (source, "cssvar:base.css:--brand"),
        (source, "cssvar:base.css:--shadow-raised"),
    }
    assert "PRIVATE" not in json.dumps(g)


def test_local_only_pruning_and_static_attributes(tmp_path):
    source = tmp_path / "source"
    _write(source, {
        "view.htm": """
        <link rel=stylesheet href="https://PRIVATE/path.css">
        <link rel=stylesheet href="//PRIVATE/other.css">
        <link rel=stylesheet href="../outside.css">
        <link rel=stylesheet href="vendor/lib.css">
        <link rel=stylesheet href="link.css">
        <link rel=stylesheet href="visible.css">
        <link rel=icon href="unused.css">
        <input value="PRIVATE"><!-- <a class="hidden"> -->
        <style>/* .PRIVATE {} */ .x::before { content: "var(--fake) .PRIVATE"; }</style>""",
        "visible.css": "@import url(./nested.css); @import 'https://PRIVATE'; .hidden {}",
        "nested.css": "@import './visible.css'; :root { --fake: PRIVATE }",
        "unused.css": ".x {}",
        "vendor/lib.css": ".PRIVATE {}",
    })
    outside = tmp_path / "outside.css"
    outside.write_text(".PRIVATE {}", encoding="utf-8")
    (source / "link.css").symlink_to(outside)
    g = build_graph(source)
    assert "PRIVATE" not in json.dumps(g)
    assert set(_edges(g, "imports")) == {
        ("module:view.htm", "module:visible.css"),
        ("module:visible.css", "module:nested.css"),
        ("module:nested.css", "module:visible.css"),
    }
    assert not _edges(g, "uses_class")
    assert not _edges(g, "uses_variable")
    assert not build_graph(source, languages=["tsx"])["nodes"]
    assert build_graph(source, languages=["css", "html"])["nodes"] == g["nodes"]


def test_source_scope_and_custom_properties_supplied_by_importer(tmp_path):
    _write(tmp_path, {
        "app/globals.css": """
        @import "./controls.css";
        @source "../widgets";
        :root { --ink: grey; }""",
        "app/controls.css": """@import "./tokens.css";
        .field:focus-within { box-shadow: var(--rest); }""",
        "app/tokens.css": ":root { --rest: 0 2px var(--ink); }",
        "widgets/Field.tsx": 'export const Field = () => <input className="field"/>',
        "unrelated/Field.tsx": 'export const Field = () => <input className="field"/>',
    })
    g = build_graph(tmp_path)
    assert _edges(g, "uses_class") == {
        ("tsx:widgets/Field.tsx:Field#L1", "cssclass:app/controls.css:field"): "INFERRED",
    }
    assert _edges(g, "uses_variable") == {
        ("cssclass:app/controls.css:field", "cssvar:app/tokens.css:--rest"): "INFERRED",
        ("cssvar:app/tokens.css:--rest", "cssvar:app/globals.css:--ink"): "INFERRED",
    }


def test_sibling_styles_share_only_unambiguous_root_properties(tmp_path):
    _write(tmp_path, {
        "page.html": '<link rel=stylesheet href="site.css">',
        "site.css": '@import "tokens.css"; @import "controls.css";',
        "tokens.css": """:root[data-mode] { --ink: blue; }
        html { --frame: red; } :root .private { --private: green; }""",
        "controls.css": """.action { color:var(--ink); outline-color:var(--frame);
        background:var(--private); }""",
        "second.css": '@import "controls.css"; @import "separate.css";',
        "separate.css": ".separate { color: var(--ink); }",
        "other/tokens.css": ":root { --ink: black; --private: red; }",
        "other/controls.css": ".action { color:var(--ink); }",
    })
    g = build_graph(tmp_path)
    assert _edges(g, "uses_variable") == {
        ("cssclass:controls.css:action", "cssvar:tokens.css:--ink"): "INFERRED",
        ("cssclass:controls.css:action", "cssvar:tokens.css:--frame"): "INFERRED",
    }


def test_modules_consume_but_do_not_export_global_tokens(tmp_path):
    _write(tmp_path, {
        "main.ts": "import './site.css'; import { Button } from './Button';",
        "site.css": '@import "tokens.css"; :root { --frame: red; }',
        "tokens.css": ":root { --ink: blue; } .private { --local: red; }",
        "Button.tsx": """import styles from './a.module.css'
        import './b.module.css'
        export const Button = () => <button className={styles.item} />""",
        "a.module.css": """.item { color:var(--ink); outline-color:var(--frame);
        border-color:var(--local); background:var(--private); }""",
        "a.module.css.d.ts": "declare const styles: { item: string }; export default styles;",
        "b.module.css": ":root { --private: true; } .item {}",
        "other.ts": "import './missing.module.css';",
        "missing.module.css.d.ts": "export default {};",
    })
    g = build_graph(tmp_path)
    assert ("module:Button.tsx", "module:a.module.css") in _edges(g, "imports")
    assert ("module:other.ts", "module:missing.module.css.d.ts") not in _edges(g, "imports")
    assert _edges(g, "uses_class") == {
        ("tsx:Button.tsx:Button#L3", "cssclass:a.module.css:item"): "EXTRACTED",
    }
    assert _edges(g, "uses_variable") == {
        ("cssclass:a.module.css:item", "cssvar:tokens.css:--ink"): "INFERRED",
        ("cssclass:a.module.css:item", "cssvar:site.css:--frame"): "INFERRED",
    }


def test_literal_source_scope_global_tokens_and_local_overrides(tmp_path):
    _write(tmp_path, {
        "app/globals.css": """/* @source "../other"; */ @source "../ui"; @import "./tokens.css";
        @theme { --shadow-1: none; } @layer base { :root { --ink: blue; } }""",
        "app/tokens.css": ":root { --frame: blue; }",
        "ui/card.module.css": """.item { --ink:red; color:var(--ink);
            box-shadow:var(--shadow-1); border-color:var(--frame) }""",
        "other/card.module.css": ".item { color:var(--ink); }",
        "ui/shared.module.css": ".item { color:var(--shared); }",
        "a.ts": "import './dark.css'; import './ui/shared.module.css'",
        "b.ts": "import './light.css'; import './ui/shared.module.css'",
        "dark.css": ":root { --shared:black; }",
        "light.css": ":root { --shared:white; }",
    })
    g = build_graph(tmp_path)
    item = "cssclass:ui/card.module.css:item"
    assert _edges(g, "uses_variable") == {
        (item, "cssvar:ui/card.module.css:--ink"): "EXTRACTED",
        (item, "cssvar:app/globals.css:--ink"): "INFERRED",
        (item, "cssvar:app/globals.css:--shadow-1"): "INFERRED",
        (item, "cssvar:app/tokens.css:--frame"): "INFERRED",
    }
    assert g == build_graph(tmp_path)


def test_excess_global_sheets_skip_inference_but_keep_local_tokens(tmp_path, monkeypatch):
    from gateway.codegraph import extract_styles
    monkeypatch.setattr(extract_styles, "_MAX_SHEETS", 2)
    _write(tmp_path, {
        "app.ts": "import './a.css'; import './b.css'; import './c.css'; import './x.module.css';",
        "a.css": ":root { --ink: blue; }",
        "b.css": ":root { --shade: grey; }",
        "c.css": ":root { --ink: black; }",
        "x.module.css": ".x { --local: white; color: var(--ink); background: var(--local); }",
    })
    g = build_graph(tmp_path)
    assert _edges(g, "uses_variable") == {
        ("cssclass:x.module.css:x", "cssvar:x.module.css:--local"): "EXTRACTED",
    }
    assert g == build_graph(tmp_path)


def test_excess_scan_roots_do_not_select_an_arbitrary_subset(tmp_path, monkeypatch):
    from gateway.codegraph import extract_styles
    monkeypatch.setattr(extract_styles, "_MAX_SHEETS", 2)
    _write(tmp_path, {
        "a.css": '@source "."; .action {}',
        "b.css": '@source "./ui"; .action {}',
        "c.css": '@source "./ui"; .action {}',
        "ui/button.jsx": 'const Button = () => <button className="action" />',
    })
    assert not _edges(build_graph(tmp_path), "uses_class")


def test_class_helpers_select_only_static_variants_and_class_keys(tmp_path):
    _write(tmp_path, {
        "base.css": """@source "./ui"; @utility control-edge { outline: none; }
        @theme { --shadow-1:none; } .base {} .secondary {} .special {} .compound {}
        .press {} .link {} .bad {} .ordinary {}""",
        "ui/card.ts": """const card = cva('base', {
          variants: { type: { one: 'secondary shadow-1 has-[>a:focus-visible]:control-edge' } },
          defaultVariants: { type:'bad' },
          compoundVariants: [{ type: 'bad', class: ['compound'] }, { className:'special' }]
        })""",
        "ui/field.ts": """clsx({ press: yes, 'link': 'bad', [unknown]: 'bad' })""",
        "ui/label.ts": """cn('has-[:focus-visible]:control-edge has-[PRIVATE]:ordinary')""",
        "ui/form.ts": """classNames('has-[input:focus-visible]:control-edge')""",
    })
    g = build_graph(tmp_path)
    assert "PRIVATE" not in json.dumps(g)
    assert set(_edges(g, "uses_class")) == {
        (f"module:ui/{file}.ts", f"cssclass:base.css:{name}")
        for file, names in {
            "card": ("base", "secondary", "special", "compound", "control-edge"),
            "field": ("press", "link"),
            "form": ("control-edge",),
            "label": ("control-edge",),
        }.items() for name in names
    }
    assert _edges(g, "uses_variable") == {
        ("module:ui/card.ts", "cssvar:base.css:--shadow-1"): "INFERRED",
    }


def test_class_recipes_and_literal_template_segments(tmp_path):
    _write(tmp_path, {
        "controls.css": ".field {} .press {} .link {} .bad {} .partial {} .dynamic {}",
        "button.ts": """import './controls.css'
        const base = "field"
        export const button = cva(base, { variants: {} })
        const user = "bad"
        const value = translate("bad")""",
        "view.jsx": """import './controls.css'
        export const View = () => <button className={`press partial${suffix} ${state} link`} />
        const labels = ["bad", "dynamic"]""",
    })
    uses = _edges(build_graph(tmp_path), "uses_class")
    assert set(uses) == {
        ("module:button.ts", "cssclass:controls.css:field"),
        ("javascript:view.jsx:View#L2", "cssclass:controls.css:press"),
        ("javascript:view.jsx:View#L2", "cssclass:controls.css:link"),
    }


def test_shadowed_bindings_ambiguous_values_and_unloaded_styles(tmp_path):
    _write(tmp_path, {
        "x.module.css": ".press {}",
        "other.css": ".press {}",
        "a.jsx": """import styles from './x.module.css'
        function View(styles) { return <a className={styles.press} /> }
        function Other(value) { return <a className={value + 'press'} /> }""",
        "b.html": '<base href="https://unused.invalid/"><link rel="stylesheet" href="other.css"><a class="press">',
    })
    g = build_graph(tmp_path)
    assert not _edges(g, "uses_class")
    assert set(_edges(g, "imports")) == {("module:a.jsx", "module:x.module.css")}


def test_class_recipes_with_variants_and_module_members_outside_classname(tmp_path):
    _write(tmp_path, {
        "base.css": """@source "./ui";
        @utility control-edge { outline-color: var(--color); }
        :root { --color: green }""",
        "ui/button.ts": "export const recipe = 'inline-flex focus-visible:control-edge'",
        "ui/input.tsx": """
        import * as styles from './form.module.css'
        const height = `${styles.frame} h-60`
        const inputClasses = `inline-flex hover:control-edge`
        export function Input() { return <input className={`${styles.control} ${inputClasses}`} /> }""",
        "ui/form.module.css": ".frame {} .control {}",
        "ui/data.ts": "const unrelated = 'focus-visible:control-edge'",
    })
    g = build_graph(tmp_path)
    target = "cssclass:base.css:control-edge"
    uses = _edges(g, "uses_class")
    assert uses[("module:ui/button.ts", target)] == "INFERRED"
    assert uses[("module:ui/input.tsx", target)] == "INFERRED"
    assert ("module:ui/data.ts", target) not in uses
    assert uses[("module:ui/input.tsx", "cssclass:ui/form.module.css:frame")] == "EXTRACTED"
    assert uses[("tsx:ui/input.tsx:Input#L5", "cssclass:ui/form.module.css:control")] == "EXTRACTED"


def test_inline_custom_properties_and_query_strings(tmp_path):
    _write(tmp_path, {
        "index.html": '<input style="--local: PRIVATE; color: var(--local)">',
        "reset.css": ".x {}",
        "demo.ts": "import './reset.css?version=PRIVATE'; import 'https://PRIVATE/stylesheet.css';",
    })
    g = build_graph(tmp_path)
    assert "PRIVATE" not in json.dumps(g)
    assert ("module:index.html", "cssvar:index.html:--local") in _edges(g, "uses_variable")
    assert set(_edges(g, "imports")) == {("module:demo.ts", "module:reset.css")}


def test_native_controls_are_inferred_in_scope_only(tmp_path):
    _write(tmp_path, {
        "index.html": '<link rel="stylesheet" href="forms.css"><button>Go</button>',
        "forms.css": """
        :root { --edge: blue }
        :where(button, input:not([disabled])):focus-visible { outline-color: var(--edge) }
        .local select { color: red }""",
        "view.jsx": """import './forms.css'
        export const View = () => <><Button/><input/><select/></>""",
        "other.jsx": "export const Other = () => <input/>",
    })
    g = build_graph(tmp_path)
    assert _edges(g, "uses_element") == {
        ("module:index.html", "csselement:forms.css:button"): "INFERRED",
        ("javascript:view.jsx:View#L2", "csselement:forms.css:input"): "INFERRED",
    }
    assert set(_edges(g, "uses_variable")) == {
        ("csselement:forms.css:button", "cssvar:forms.css:--edge"),
        ("csselement:forms.css:input", "cssvar:forms.css:--edge"),
    }
    assert g["graph"]["styles"] == {
        "files_html": 1, "files_css": 1, "classes": 1, "custom_properties": 1,
        "elements": 2, "uses_class": 0, "uses_variable": 2, "uses_element": 2,
    }


def test_utility_applied_to_field_and_unqualified_controls(tmp_path):
    _write(tmp_path, {
        "controls.css": """
        @utility edge { box-shadow: var(--depth); }
        :root { --depth: none }
        .field:has(> input:focus-visible), :where(button, .pressable):not(.skip) {
            @apply edge;
        }""",
        "view.jsx": """import './controls.css'
        export const View = () => <div className="field"><input/><button/></div>""",
    })
    g = build_graph(tmp_path)
    owner = "javascript:view.jsx:View#L2"
    button = "csselement:controls.css:button"
    target = "cssclass:controls.css:edge"
    assert set(_edges(g, "uses_element")) == {(owner, button)}
    assert set(_edges(g, "uses_class")) == {
        (owner, "cssclass:controls.css:field"),
        ("cssclass:controls.css:field", target),
        ("cssclass:controls.css:pressable", target),
        (button, target),
    }
    assert set(_edges(g, "uses_variable")) == {(target, "cssvar:controls.css:--depth")}
    assert "cssclass:controls.css:skip" not in {n["id"] for n in g["nodes"]}


def test_oversized_sheet_and_unavailable_parser_have_no_phantom_nodes(tmp_path, monkeypatch):
    from gateway.codegraph import treesitter
    from gateway.codegraph.extract_styles import MAX_BYTES
    _write(tmp_path, {
        "index.html": '<link rel="stylesheet" href="big.css"><button/>',
        "index.ts": "import './big.css'",
        "big.css": " " * (MAX_BYTES + 1),
    })
    g = build_graph(tmp_path)
    assert {node["id"] for node in g["nodes"]} == {"module:index.ts", "module:index.html"}
    assert g["graph"]["styles"]["files_css"] == 0
    monkeypatch.setattr(treesitter, "AVAILABLE", False)
    disabled = build_graph(tmp_path)
    assert not disabled["nodes"]
    assert not any(disabled["graph"]["styles"].values())
