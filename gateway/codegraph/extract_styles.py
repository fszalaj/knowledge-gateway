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


def _root_selector(node, src):
    """Only a document root, possibly qualified, not a descendant of one."""
    while _kind(node) in {"attribute_selector", "class_selector", "pseudo_class_selector"}:
        parts = _named(node)
        if not parts:
            return False
        if _kind(parts[0]) == "class_name":
            return _kind(node) == "pseudo_class_selector" and _text(parts[0], src) == "root"
        node = parts[0]
    return _kind(node) == "tag_name" and _text(node, src).lower() == "html"


def _source_directives(root, src, rel, sources):
    """Mask literal @source at-rules so the CSS grammar sees the next selector.
    Preserve offsets and skip mentions inside comments and quoted values."""
    masked = bytearray(src)
    for node in _walk(root):
        if _kind(node) != "at_keyword" or _text(node, src) != "@source":
            continue
        start = _v(node.start_byte)
        match = _SOURCE.match(src, start, start + 1024)
        if not match:
            continue
        masked[start:match.end()] = re.sub(rb"[^\r\n]", b" ", match[0])
        path = posixpath.normpath(posixpath.join(posixpath.dirname(rel), match[2].decode()))
        if not path.startswith(("/", "../")) and path != ".." and len(sources) < _MAX_SHEETS:
            sources.add(path)
    return _parse("css", bytes(masked)) if masked != src else root


def _pairs(node, src):
    if _kind(node) == "object":
        for pair in _named(node):
            key = _field(pair, "key")
            if _kind(pair) == "pair" and _kind(key) in {"property_identifier", "string", "number"}:
                yield _text(key, src).strip("'\""), _field(pair, "value")


def _cva_classes(args, src):
    """Read class slots only, skipping variant labels and matching conditions."""
    if args:
        yield args[0]
    if len(args) == 2:
        for key, group in _pairs(args[1], src):
            if key == "variants":
                for _, choices in _pairs(group, src):
                    for _, value in _pairs(choices, src):
                        yield value
            elif key == "compoundVariants" and _kind(group) == "array":
                for rule in _named(group):
                    for attr, value in _pairs(rule, src):
                        if attr in {"class", "className"}:
                            yield value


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
            elif "]:" in token and "[" in token:
                suffix = token.rpartition("]:")[2]
                if _NAME.fullmatch(suffix):
                    self.uses.add((owner, "utility", suffix.rsplit(":", 1)[-1], ""))
                elif "var(" in suffix:
                    self.variables(owner, suffix)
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
            attribute = _text(func, src)
            stack = [arg for arg in _named(_field(node, "arguments")) if _kind(arg) != "comment"]
            if attribute == "cva":
                stack = list(_cva_classes(stack, src))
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
            elif kind == "object" and attribute in {"cn", "clsx", "classNames"}:
                for key, _ in _pairs(value, src):
                    self.classes(owner, key)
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
    exports = set()
    global_css = lang == "css" and not rel.lower().endswith(".module.css")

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
        stack = [(tree, (module,), False, False)]
        visits = 0
        while stack and visits < _MAX_VISIT and len(nodes) < _MAX_NODES:
            visits += 1
            node, owners, theme, at_root = stack.pop()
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
                at_root = False
                for selectors in children:
                    if _kind(selectors) != "selectors":
                        continue
                    at_root = any(_root_selector(part, raw) for part in _named(selectors))
                    for typ, name, row in _selectors(selectors, raw):
                        if len(classes) >= 64 or len(nodes) >= _MAX_NODES:
                            break
                        classes.append(define(typ, name, start + row))
                owners = tuple(classes) or owners
                children = [c for c in children if _kind(c) == "block"]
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
                    if global_css and (at_root or theme):
                        exports.add(owners[0])
                    if theme:
                        utilities.add(owners[0])
            elif kind == "call_expression" and len(children) >= 2 and _text(children[0], raw) == "var":
                args = _named(children[1])
                if args and _PROPERTY.fullmatch(name := _text(args[0], raw)):
                    for owner in owners:
                        if len(refs.uses) < _MAX_REFS:
                            refs.uses.add((owner, "cssvar", name, ""))
            stack.extend((child, owners, theme, at_root) for child in reversed(children))

    if lang == "css":
        if global_css and b"@source" in src:
            root = _source_directives(root, src, rel, sources)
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
            "utilities": utilities, "styles": refs.uses, "exported_vars": exports}


def _scan_sources(source, scans):
    """Reject an oversized scan instead of picking an arbitrary subset of sheets."""
    path = source.removeprefix("module:")
    found = set()
    while scans:
        sheets = scans.get(path, ())
        if len(sheets) > _MAX_SHEETS:
            return ()
        found.update(sheets)
        if len(found) > _MAX_SHEETS:
            return ()
        if path == ".":
            break
        path = path.rpartition("/")[0] or "."
    return found


def _variable_scopes(files, sheets, imports, visible, scanned):
    """Share only exported properties inside a common stylesheet or entry point.

    Do not feed this back into visibility: a shared sheet must not make unrelated
    bundles see each other's classes, private declarations or transitive peers.
    """
    providers = {sheet for sheet in sheets if files[sheet]["exported_vars"]}
    scopes, overflow = defaultdict(set), set()
    for source in files:
        scope = visible[source]
        supplied = scope & providers
        if not supplied and len(scope) < _MAX_SHEETS:
            continue
        direct = imports[source] & sheets
        consumers = {source} | direct
        if source in sheets:
            consumers.update(scope)
            consumers.update(scanned.get(source, ()))
        else:
            for sheet in direct:
                consumers.update(visible[sheet])
        for target in consumers:
            if target in overflow:
                continue
            scopes[target].update(supplied)
            if len(scope) >= _MAX_SHEETS or len(scopes[target]) > _MAX_SHEETS:
                scopes.pop(target)
                overflow.add(target)
    return scopes


def link(fragments):
    """Resolve only visible definitions. Styles flow from imported CSS to its importer,
    and from the JS entry importing global CSS to its JS dependencies. CSS Modules require
    a local binding. Cycles settle because each (source, sheet) pair is processed once."""
    files = {f["nodes"][0]["id"]: f for f in fragments if "styles" in f}
    sheets = {key for key, f in files.items() if f["nodes"][0]["file_type"] in {"css", "html"}}
    if not sheets:
        return
    imports, flow, scans = defaultdict(set), defaultdict(set), defaultdict(set)
    scanned = defaultdict(set)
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
    for source in files:
        if source in sheets and files[source]["nodes"][0]["file_type"] != "css":
            continue
        for sheet in _scan_sources(source, scans):
            if source in sheets:
                scanned[sheet].add(source)
            else:
                flow[sheet].add(source)
    while queue:
        source, sheet = queue.popleft()
        if sheet in visible[source] or len(visible[source]) >= _MAX_SHEETS:
            continue
        visible[source].add(sheet)
        queue.extend((child, sheet) for child in sorted(flow[source]))

    scopes = _variable_scopes(files, sheets, imports, visible, scanned)
    definitions, utilities, exported = defaultdict(dict), defaultdict(dict), defaultdict(set)
    for source in sheets:
        for node in files[source]["nodes"][1:]:
            key = node["type"], node["label"]
            definitions[key][source] = node["id"]
            if node["id"] in files[source]["utilities"]:
                utilities[node["label"].removeprefix("--")][source] = node["id"]
            if node["id"] in files[source]["exported_vars"]:
                exported[node["label"]].add(source)
    for source, frag in files.items():
        emitted = 0
        for owner, kind, name, direct in sorted(frag["styles"]):
            scope = {direct} & imports[source] if direct else visible[source]
            candidates = definitions.get((kind, name), {})
            if kind == "cssvar":
                matches = {source} if source in candidates else set()
                inherited = scopes.get(source, set()).intersection(exported.get(name, ())) - matches
                if len(inherited) == 1:
                    matches.update(inherited)
            else:
                matches = scope.intersection(candidates)
            if not matches and not direct and kind in {"cssclass", "utility"}:
                candidates = utilities.get(name.rsplit(":", 1)[-1], {})
                matches = scope.intersection(candidates)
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
