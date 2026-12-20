"""Static style dependencies in HTML, CSS and JSX.

Files share module ids with the code extractors. Names are sheet-local, never global.
Keep proposed uses private to the build. Only definitions and links to definitions
survive, never attribute text, declaration values, selectors or arbitrary classes.
"""
from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict, deque

from .treesitter import (_MAX_NODES, _MAX_VISIT, _children, _field, _kind, _parse,
                         _row, _span, _text, _v)

MAX_BYTES = 2 * 1024 * 1024
_MAX_REFS = 8192
_MAX_SHEETS = 128
_NAME = re.compile(r"-?[a-zA-Z_][\w:-]{0,119}")
_PROPERTY = re.compile(r"--[\w-]{1,120}")
_VAR = re.compile(r"\bvar\(\s*(--[\w-]{1,120})(?=\s*[,)])")
_IMPORT = re.compile(r"""@import\s*(?:url\(\s*)?(?:"([^"]+)"|'([^']+)'|([^'"\s)]+))""", re.I)
_SOURCE = re.compile(rb"""@source\s+(['"])([\w./ -]+)\1\s*;""")
_HELPERS = {"cn", "clsx", "classNames", "twMerge", "cva"}
_RECIPE = re.compile(r"(?:[cC]lass(?:es|Name)?|[rR]ecipe|Base|Variants?|^base)$")
_CONTROLS = {"button", "input", "select", "textarea", "summary", "a", "label", "option"}
_USES = {"cssclass": "uses_class", "cssvar": "uses_variable", "csselement": "uses_element"}


def _named(node):
    return [child for child in _children(node) if _v(getattr(child, "is_named", True))]


def _walk(node):
    stack = [node]
    for _ in range(_MAX_VISIT):
        if not stack:
            break
        current = stack.pop()
        yield current
        stack.extend(reversed(_named(current)))


def _selectors(selectors, src):
    """Positive class selectors and unqualified controls, including :is() and :where().
    A tag in '.card button' or ':has(button)' does not target every button on the page."""
    stack = [(part, True) for part in _named(selectors)]
    while stack:
        node, bare = stack.pop()
        kind = _kind(node)
        if kind == "tag_name" and bare:
            name = _text(node, src).lower()
            if name in _CONTROLS:
                yield "csselement", name, _row(node)
        elif kind == "pseudo_class_selector":
            parts = _named(node)
            if parts and _kind(parts[0]) != "class_name":
                stack.append((parts.pop(0), bare))
            if len(parts) == 2 and _text(parts[0], src) in {"is", "where"}:
                stack.extend((part, bare) for part in _named(parts[1]))
        elif kind == "class_selector":
            for part in _named(node):
                if _kind(part) == "class_name":
                    name = _text(part, src).replace("\\:", ":")
                    if _NAME.fullmatch(name):
                        yield "cssclass", name, _row(part)
                else:
                    stack.append((part, False))
        else:
            stack.extend((part, False) for part in _named(node))


def _local(rel, spec):
    """Resolve lexically. A target must also be a parsed file in this build."""
    spec = spec.strip().split("?", 1)[0].split("#", 1)[0]
    if (not spec.lower().endswith(".css") or ":" in spec or "\\" in spec
            or spec.startswith("/") or len(spec) > 1024):
        return None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), spec))
    if not target.startswith("../"):
        return target


def import_path(spec):
    """Keep local CSS paths available to the JS resolver without URL arguments."""
    if spec.lower().startswith("data:text/css"):
        return None
    path = spec.split("?", 1)[0].split("#", 1)[0]
    if not path.lower().endswith(".css"):
        return spec
    return None if ":" in path or path.startswith("//") or len(path) > 1024 else path


class References:
    def __init__(self, bindings=None):
        self.uses = set()
        self.imports = set()
        self.members = set()
        self.strings = set()
        self.modules = {}
        for binding, (kind, target) in (bindings or {}).items():
            if kind == "import" and target[1] == "default":
                sheet = target[0]
            elif kind == "namespace":
                sheet = target
            else:
                continue
            if sheet and sheet.lower().endswith(".module.css"):
                self.modules[binding] = f"module:{sheet}"

    def member(self, node, src, owner, allowed):
        obj = _field(node, "object")
        if _kind(obj) != "identifier":
            return
        binding = _text(obj, src)
        if binding in self.modules:
            allowed.add(_span(obj))
            prop = _field(node, "property") or _field(node, "index")
            if _kind(prop) in {"property_identifier", "string"} and len(self.members) < _MAX_REFS:
                self.members.add((binding, owner, _text(prop, src).strip("'\""), self.modules[binding]))

    def classes(self, owner, text):
        for token in text.split():
            if len(self.uses) >= _MAX_REFS:
                break
            if _NAME.fullmatch(token):
                self.uses.add((owner, "cssclass", token, ""))
            elif "var(" in token:
                self.variables(owner, token)

    def element(self, owner, tag):
        if tag in _CONTROLS and len(self.uses) < _MAX_REFS:
            self.uses.add((owner, "csselement", tag, ""))

    def variables(self, owner, text):
        for match in _VAR.finditer(text):
            if len(self.uses) >= _MAX_REFS:
                break
            self.uses.add((owner, "cssvar", match[1], ""))

    def expression(self, node, src, owner, bindings, allowed):
        """Read literal alternatives, never conditions or arbitrary function arguments."""
        if _kind(node) == "jsx_attribute":
            parts = _named(node)
            if len(parts) != 2:
                return
            attribute = _text(parts[0], src)
            if attribute not in {"class", "className", "style"}:
                return
            stack = [parts[1]]
        elif _kind(node) == "variable_declarator":
            name, value = _field(node, "name"), _field(node, "value")
            if _kind(name) != "identifier" or _kind(value) not in {"string", "template_string"}:
                return
            if not _RECIPE.search(_text(name, src)):
                return
            attribute = "className"
            stack = [value]
        else:
            func = _field(node, "function")
            if _kind(func) != "identifier" or _text(func, src) not in _HELPERS:
                return
            attribute = "className"
            stack = [_field(node, "arguments")]
        while stack and len(self.uses) + len(self.members) + len(self.strings) < _MAX_REFS:
            value = stack.pop()
            kind = _kind(value)
            if kind in {"jsx_expression", "parenthesized_expression", "array", "arguments"}:
                stack.extend(_named(value))
            elif kind == "string":
                text = _text(value, src)[1:-1]
                if attribute == "style":
                    self.variables(owner, text)
                else:
                    self.classes(owner, text)
            elif kind == "template_string" and attribute != "style":
                # Only entire tokens. Neither side of a substitution is a complete class.
                segments = _named(value)
                for i, segment in enumerate(segments):
                    if _kind(segment) == "string_fragment":
                        text = _text(segment, src)
                        words = text.split()
                        if i and text and not text[0].isspace():
                            words = words[1:]
                        if i + 1 < len(segments) and text and not text[-1].isspace():
                            words = words[:-1]
                        self.classes(owner, " ".join(words))
            elif kind == "identifier" and attribute != "style":
                name = _text(value, src)
                typ, literal = bindings.get(name, ("", None))
                if typ == "definition" and _kind(literal) == "string":
                    allowed.add(_span(value))
                    self.strings.add((name, owner))
            elif kind == "object" and attribute == "style":
                stack.extend(_field(pair, "value") for pair in _named(value) if _kind(pair) == "pair")
            elif kind == "ternary_expression":
                stack.extend((_field(value, "consequence"), _field(value, "alternative")))
            elif kind == "binary_expression" and _kind(_field(value, "operator")) == "&&":
                stack.append(_field(value, "right"))

    def references(self, unsafe, bindings, src):
        for binding, owner in sorted(self.strings):
            if binding not in unsafe:
                self.classes(owner, _text(bindings[binding][1], src)[1:-1])
        for binding, owner, name, sheet in self.members:
            if binding not in unsafe:
                self.uses.add((owner, "cssclass", name, sheet))
        return self.uses


def document(rel, lang, root, src, nodes):
    module = f"module:{rel}"
    sheets, seen, utilities, sources = set(), set(), set(), set()
    refs = References()
    edges = []

    def define(kind, name, line):
        nid = f"{kind}:{rel}:{name}"
        if nid not in seen:
            seen.add(nid)
            nodes.append({"id": nid, "label": name, "type": kind, "file_type": lang,
                          "source_file": rel, "source_location": f"L{line}"})
            edges.append({"source": module, "target": nid, "relation": "defines",
                          "confidence": "EXTRACTED"})
        return nid

    def css(tree, raw, start):
        stack = [(tree, (module,), False)]
        visits = 0
        while stack and visits < _MAX_VISIT and len(nodes) < _MAX_NODES:
            visits += 1
            node, owners, theme = stack.pop()
            kind = _kind(node)
            line = start + _row(node)
            if kind == "import_statement":
                match = _IMPORT.match(_text(node, raw))
                if match and (target := _local(rel, next(value for value in match.groups() if value))):
                    sheets.add(f"module:{target}")
                continue
            children = _named(node)
            if kind == "rule_set":
                classes = []
                for selectors in children:
                    if _kind(selectors) != "selectors":
                        continue
                    for typ, name, row in _selectors(selectors, raw):
                        if len(classes) >= 64 or len(nodes) >= _MAX_NODES:
                            break
                        classes.append(define(typ, name, start + row))
                owners = tuple(classes) or owners
                children = [c for c in children if _kind(c) == "block"]
            elif kind == "at_keyword" and _text(node, raw) == "@source":
                # The grammar may end this Tailwind directive at the at-keyword.
                start_byte = _v(node.start_byte)
                match = _SOURCE.match(raw, start_byte, start_byte + 1024)
                if match and not match[2].startswith(b"/"):
                    path = posixpath.normpath(posixpath.join(posixpath.dirname(rel), match[2].decode()))
                    if path != ".." and not path.startswith("../"):
                        sources.add(path)
            elif kind == "at_rule" and children:
                keyword = _text(children[0], raw)
                if keyword == "@theme":
                    theme = True
                elif keyword == "@apply":
                    for owner in owners:
                        refs.classes(owner, _text(node, raw)[len("@apply"):].rstrip(";"))
                elif keyword == "@utility" and len(children) > 1:
                    name = _text(children[1], raw)
                    if _NAME.fullmatch(name):
                        owners = (define("cssclass", name, line),)
                        utilities.add(owners[0])
            elif kind == "declaration" and children:
                name = _text(children[0], raw)
                if _PROPERTY.fullmatch(name):
                    owners = (define("cssvar", name, line),)
                    if theme:
                        utilities.add(owners[0])
            elif kind == "call_expression" and len(children) >= 2 and _text(children[0], raw) == "var":
                args = _named(children[1])
                if args and _PROPERTY.fullmatch(name := _text(args[0], raw)):
                    for owner in owners:
                        if len(refs.uses) < _MAX_REFS:
                            refs.uses.add((owner, "cssvar", name, ""))
            stack.extend((child, owners, theme) for child in reversed(children))

    if lang == "css":
        css(root, src, 1)
    else:
        base_url = False
        for node in _walk(root):
            if _kind(node) == "style_element":
                for child in _named(node):
                    if _kind(child) == "raw_text":
                        raw = _text(child, src).encode()
                        css(_parse("css", raw), raw, 1 + _row(child))
            if _kind(node) not in {"start_tag", "self_closing_tag"}:
                continue
            tag, attrs = "", {}
            for child in _named(node):
                if _kind(child) == "tag_name":
                    tag = _text(child, src).lower()
                elif _kind(child) == "attribute":
                    parts = _named(child)
                    if len(parts) == 2:
                        attrs[_text(parts[0], src).lower()] = _text(parts[1], src).strip("'\"")
            if tag == "base" and "href" in attrs:
                base_url = True
            if tag == "link" and "stylesheet" in attrs.get("rel", "").lower().split():
                if target := _local(rel, attrs.get("href", "")):
                    sheets.add(f"module:{target}")
            refs.element(module, tag)
            refs.classes(module, attrs.get("class", ""))
            inline = attrs.get("style", "")
            if "--" in inline:
                raw = b":root{" + inline.encode() + b"}"
                css(_parse("css", raw), raw, 1 + _row(node))
        if base_url:
            sheets.clear()
    return {"nodes": nodes, "edges": edges, "sheets": sheets, "sources": sources,
            "utilities": utilities, "styles": refs.uses}


def link(fragments):
    """Resolve only visible definitions. Styles flow from imported CSS to its importer,
    and from the JS entry importing global CSS to its JS dependencies. CSS Modules require
    a local binding. Cycles settle because each (source, sheet) pair is processed once."""
    files = {f["nodes"][0]["id"]: f for f in fragments if "styles" in f}
    sheets = {key for key, f in files.items() if f["nodes"][0]["file_type"] in {"css", "html"}}
    if not sheets:
        return
    imports, flow, scans = defaultdict(set), defaultdict(set), defaultdict(set)
    visible = defaultdict(set)
    queue = deque()
    for source, frag in files.items():
        if source in sheets:
            queue.append((source, source))
            for path in frag["sources"]:
                scans[path].add(source)
        for target in sorted(frag["sheets"] & sheets):
            yield {"source": source, "target": target, "relation": "imports", "confidence": "EXTRACTED"}
            imports[source].add(target)
        imports[source].update(e["target"] for e in frag["edges"]
                               if e["relation"] == "imports" and e["target"] in files)
        for target in imports[source]:
            if target in sheets:
                if target.lower().endswith(".css") and not target.lower().endswith(".module.css"):
                    flow[target].add(source)
            elif source not in sheets:
                flow[source].add(target)
    # Literal @source paths identify the files scanned by that stylesheet even
    # when a framework wires pages into a layout without a JS import edge.
    for source in files.keys() - sheets:
        path = source.removeprefix("module:")
        while path:
            for sheet in scans.get(path, ()):
                flow[sheet].add(source)
            path = posixpath.dirname(path)
        for sheet in scans.get(".", ()):
            flow[sheet].add(source)
    while queue:
        source, sheet = queue.popleft()
        if sheet in visible[source] or len(visible[source]) >= _MAX_SHEETS:
            continue
        visible[source].add(sheet)
        queue.extend((child, sheet) for child in sorted(flow[source]))

    definitions, utilities = defaultdict(dict), defaultdict(dict)
    for source in sheets:
        for node in files[source]["nodes"][1:]:
            key = node["type"], node["label"]
            definitions[key][source] = node["id"]
            if node["id"] in files[source]["utilities"]:
                utilities[node["label"].removeprefix("--")][source] = node["id"]
    for source, frag in files.items():
        emitted = 0
        for owner, kind, name, direct in sorted(frag["styles"]):
            scope = {direct} & imports[source] if direct else visible[source]
            candidates = definitions.get((kind, name), {})
            matches = scope.intersection(candidates)
            if not matches and not direct and kind == "cssclass":
                candidates = utilities.get(name.rsplit(":", 1)[-1], {})
                matches = scope.intersection(candidates)
            if not matches and source in sheets and kind == "cssvar":
                # The importing sheet can define a custom property used by its dependency.
                parents = [sheet for sheet in candidates if source in visible[sheet]]
                if len(parents) == 1:
                    matches.update(parents)
            for sheet in sorted(matches):
                if emitted >= _MAX_REFS:
                    break
                target = candidates[sheet]
                if target == owner:
                    continue
                exact = bool(direct) or (sheet == source and kind == "cssvar")
                edge = {"source": owner, "target": target, "relation": _USES[target.split(":", 1)[0]],
                        "confidence": "EXTRACTED" if exact else "INFERRED"}
                if source != sheet:
                    edge["scope"] = "cross_file"
                emitted += 1
                yield edge


def stats(graph):
    """Count distinct links after merging in-file defines and uses on the same pair."""
    nodes = Counter(node.get("file_type") if node.get("type") == "module" else node.get("type")
                    for _, node in graph.nodes(data=True))
    edges = Counter(rel for _, _, edge in graph.edges(data=True)
                    for rel in edge.get("relations", (edge.get("relation"),)))
    return {"files_html": nodes["html"], "files_css": nodes["css"],
            "classes": nodes["cssclass"], "custom_properties": nodes["cssvar"],
            "elements": nodes["csselement"], **{rel: edges[rel] for rel in _USES.values()}}
