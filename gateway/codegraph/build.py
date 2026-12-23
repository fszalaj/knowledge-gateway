"""Build a NetworkX multi-language code graph from a source tree and return node-link JSON.

Passes: dedicated repo-level passes (Ansible, Microsoft Fabric, Appsmith, Bicep, Docker,
GitHub Actions, Kubernetes/Helm, package manifests, Jenkins pipelines, AWS Elastic Beanstalk,
HTTP request files, ASP.NET Core endpoints - stdlib + PyYAML, no tree-sitter) + Python (ast,
per file) + optional broad languages (tree-sitter, per file), then post-merge links (INFERRED
edges that need every fragment, e.g. an HTTP client calling an ASP.NET endpoint). Communities
(greedy modularity) are baked onto nodes. AST-only, read-only on the source tree. networkx
is imported lazily so this module is importable without the [graph] extra.
"""
from __future__ import annotations

import os
from collections import deque
from pathlib import Path

from . import (extract_ansible, extract_appsmith, extract_aspnet, extract_beanstalk,
               extract_bicep, extract_docker, extract_fabric, extract_ghactions, extract_http,
               extract_jenkins, extract_k8s, extract_manifests, extract_python, extract_styles, resolve,
               treesitter)

SCHEMA_VERSION = 1

# Dedicated repo-level passes, in the order their fragments are merged. The order is part of the
# output: when two passes emit the same node id, later attributes win, so it is fixed here rather
# than derived from anything on disk. The name is what `graph.passes` reports.
REPO_PASSES = (
    ("ansible", extract_ansible.extract),
    ("fabric", extract_fabric.extract),
    ("appsmith", extract_appsmith.extract),
    ("bicep", extract_bicep.extract),
    ("docker", extract_docker.extract),
    ("ghactions", extract_ghactions.extract),
    ("k8s", extract_k8s.extract),
    ("manifests", extract_manifests.extract),
    # CI and runtime passes. They write module:/file:/dockerfile:/project:/extimage:/helmrelease:
    # ids in the owning pass's exact shape; beanstalk follows jenkins so the pass that reads the
    # Beanstalk files themselves has the last word on a shared beanstalkenv: node.
    ("jenkins", extract_jenkins.extract),
    ("beanstalk", extract_beanstalk.extract),
    ("http", extract_http.extract),
    ("aspnet", extract_aspnet.extract),
)

# Post-merge links: joins that need every fragment at once (no single pass sees both ends).
# Each takes every merged node as {"id", **attrs}, reads node attributes only and returns
# INFERRED edges between nodes that already exist - never new nodes - in sorted order. They run
# after the merge and before communities; the name is what `graph.links` reports. One failing
# link costs its own edges (reported as -1), never the build, and no pass depends on another.
POST_MERGE_LINKS = (
    ("calls_api", extract_aspnet.link_calls),   # appsmithquery:/httprequest: -> endpoint:
)


class _ExportIndex:
    """Follow explicit names and single-level star exports."""
    def __init__(self, xrefs: dict):
        self.xrefs = xrefs
        self.memo = {}
        # A star provider must have a known ESM export list, including its named dependencies.
        waiting, users = {}, {}
        ready = deque()
        for rel, x in xrefs.items():
            if x.get("esm") and not x["star"]:
                deps = x["export_deps"]
                waiting[rel] = len(deps)
                if not deps:
                    ready.append(rel)
                for dep in deps:
                    users.setdefault(dep, []).append(rel)
        self.star_sources = set()
        while ready:
            rel = ready.popleft()
            self.star_sources.add(rel)
            for user in users.get(rel, ()):
                waiting[user] -= 1
                if waiting[user] == 0:
                    ready.append(user)

    def lookup(self, rel: str, name: str):
        path = set()
        key = (rel, name)
        hit = None
        while key not in path:
            if key in self.memo:
                hit = self.memo[key]
                break
            path.add(key)
            rel, name = key
            x = self.xrefs.get(rel)
            if x is None or x.get("esm") is False or any(src not in self.star_sources for src in x["star"]):
                break
            if name in x["exports"]:
                hit = x["exports"][name]
                break
            if name in x["alias"]:
                local = x["alias"][name]
                if local in x["locals"]:
                    hit = x["locals"][local]
                    break
                if local not in x["imported"]:
                    break
                key = tuple(x["imported"][local])
            elif name in x["reexp"]:
                key = tuple(x["reexp"][name])
            elif name != "default" and name not in x.get("declared", ()):
                providers = {src for src in x["star"] if name in self.xrefs[src]["declared"]}
                if len(providers) != 1:
                    break
                key = (providers.pop(), name)
            else:
                break
        for item in path:
            self.memo[item] = hit
        return hit


def link_cross_file_calls(xrefs: dict) -> list[dict]:
    """Cross-file `calls` edges (INFERRED): a call through an import binding (`f()` after
    `import { f } from './x'`, `ns.f()` after `import * as ns`, `<F/>`, Python `from x import f`
    or `import x as m; m.f()`) lands on the def that the target file exports or re-exports.
    Each pending call already names its target file, resolved in the caller's own scope. Calls
    that reach nothing first-party, or that come back to the caller's own file, give no edge."""
    index = _ExportIndex(xrefs)
    out: dict[tuple, dict] = {}
    for rel in sorted(xrefs):
        for caller, target_rel, name, local in xrefs[rel]["pending"]:
            tgt = index.lookup(target_rel, name)
            if tgt and tgt != caller:
                out.setdefault((caller, tgt), {"source": caller, "target": tgt, "relation": "calls",
                                                "confidence": "INFERRED", "confidence_score": 0.75,
                                                "scope": "cross_file", "_from": rel})
    return list(out.values())


def _merge_edge(G, e: dict) -> None:
    """Add edge `e` to G, merging relation names when the pair already carries another one."""
    u, v = e["source"], e["target"]
    attrs = {k: val for k, val in e.items() if k not in ("source", "target")}
    if G.has_edge(u, v) and G.edges[u, v].get("relation") != attrs.get("relation"):
        # A DiGraph holds one edge per pair, and a stage that copies a script and then
        # runs it, or a button that runs a query and reads its data, is two relations.
        # Keep both names in `relations`; the primary stays the first one written
        # unless only the newcomer was parsed rather than inferred.
        cur = G.edges[u, v]
        names = sorted(set(cur.get("relations") or [cur.get("relation")])
                       | {attrs.get("relation")} - {None})
        if cur.get("confidence") != "EXTRACTED" and attrs.get("confidence") == "EXTRACTED":
            cur.update(attrs)
        else:
            for key, value in attrs.items():
                cur.setdefault(key, value)
        cur["relations"] = names
        return
    G.add_edge(u, v, **attrs)


def _merge_node(G, n: dict) -> None:
    """Add node `n` to G; on an id another fragment already emitted, later attributes win -
    except that `source_file` and `source_location` move as one unit, so a line number never
    points into a file other than the one beside it."""
    nid = n["id"]
    if nid not in G:
        G.add_node(nid, **{k: v for k, v in n.items() if k != "id"})
        return
    cur = G.nodes[nid]
    new = {k: v for k, v in n.items() if v is not None and k != "id"}
    if ("source_file" in new and new["source_file"] != cur.get("source_file")
            and "source_location" not in new):
        cur.pop("source_location", None)
    cur.update(new)


def _iter_files(root: Path, exclude: frozenset[str], include: frozenset[str]):
    for dirpath, dirnames, filenames in os.walk(root):
        # one prune rule shared with the Ansible pass: hidden dirs (.next, .venv, .git...),
        # build/vendor output, plus caller-supplied names. Do not descend.
        dirnames[:] = sorted(d for d in dirnames if not extract_ansible.skip_dir(d, exclude, include))  # sorted: deterministic output
        for dirname in dirnames:
            path = Path(dirpath) / dirname
            if path.is_symlink():
                yield path
        for fn in sorted(filenames):
            yield Path(dirpath) / fn


def build_graph(root, languages: list[str] | None = None,
                exclude: list[str] | None = None,
                include: list[str] | None = None) -> dict:
    """Build the graph for `root`. Returns NetworkX node-link data (with a `graph`
    metadata block). `languages` optionally restricts the broad tree-sitter pass;
    `exclude` adds directory names to skip on top of the built-in prune rule and
    `include` force-keeps names the rule would skip (e.g. .github, vendor)."""
    try:
        import networkx as nx
        from networkx.algorithms.community import greedy_modularity_communities
    except ImportError:
        raise ValueError("graph_unavailable: install the [graph] extra (networkx) to build graphs")

    source_root = Path(root).absolute()
    root = source_root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"not_found: {root}")
    # Validate here, not in the CLI: graph_build reaches this function directly, and a
    # name that matches nothing would silently write a graph missing that whole language.
    # The Python and Ansible passes always run, but naming them is a legitimate way to
    # say "no tree-sitter languages", so they are valid values rather than an error.
    known = sorted(set(treesitter.EXT_LANG.values()) | {"python", "ansible"})
    unknown = sorted(set(languages or ()) - set(known))
    if unknown:
        raise ValueError(f"graph_invalid: unknown language(s) {', '.join(unknown)}; "
                         f"choose from: {', '.join(known)}")
    excl = frozenset(exclude or ())
    keep = frozenset(include or ())

    # Phase 1: enumerate the files we will parse, so the resolver can point first-party
    # imports at their real module:<rel> nodes (not phantom extmodule:<name> nodes).
    py_files: list[tuple] = []
    ts_files: list[tuple] = []
    tree_rels, ts_rels = [], []
    for p in _iter_files(root, excl, keep):
        rel = p.relative_to(root).as_posix()
        tree_rels.append(rel)
        suffix = p.suffix.lower()
        if suffix in treesitter.LANG_EXTS:
            ts_rels.append(rel)
        if p.is_symlink():
            try:
                if p.is_dir() or not p.resolve().is_relative_to(root):
                    continue
            except (OSError, RuntimeError):
                continue
        if p.suffix == ".py":
            py_files.append((p, rel))
        elif suffix in treesitter.LANG_EXTS:
            if languages and treesitter.EXT_LANG.get(suffix) not in languages:
                continue
            ts_files.append((p, rel))
    resolver = resolve.ImportResolver(source_root, [r for _, r in py_files] + [r for _, r in ts_files],
                                      python_files=tree_rels, ts_files=ts_rels)

    # Phase 2: extract (repo-level passes + Python ast + tree-sitter), resolving imports.
    # The repo-level passes come first: the relationships they emit live between files, not
    # inside them, so none can be driven by the per-file loops below.
    fragments: list[dict] = []
    pass_nodes: dict[str, int] = {}
    for name, extract in REPO_PASSES:
        # Every pass skips a malformed file itself; this is the backstop for a shape none of
        # them foresaw. One failing pass costs its own fragment (reported as -1 in `passes`),
        # never the whole build.
        try:
            frag = extract(root, excl, keep)
        except Exception:
            pass_nodes[name] = -1
            continue
        fragments.append(frag)
        # distinct ids the pass emitted itself; edge-only join targets are not counted
        pass_nodes[name] = len({n["id"] for n in frag["nodes"]})
    n_py = n_ts = 0
    for p, rel in py_files:
        fragments.append(extract_python.extract(p, rel, resolver))
        n_py += 1
    for p, rel in ts_files:
        frag = treesitter.extract(p, rel, resolver)
        if frag["nodes"]:
            n_ts += 1
        fragments.append(frag)

    written = resolver.python.written_members.union(*(f.get("member_writes", ()) for f in fragments))
    blocked = {n["id"] for frag in fragments for n in frag["nodes"]
               if n.get("file_type") == "python" and n["type"] in {"class", "function", "method"}
               and n["label"].rsplit(".", 1)[-1] in written}
    G = nx.DiGraph()
    for frag in fragments:
        for n in frag["nodes"]:
            _merge_node(G, n)
        for e in frag["edges"]:
            if e["relation"] == "calls" and e["target"] in blocked:
                continue
            for end in (e["source"], e["target"]):
                if end not in G:
                    G.add_node(end)
            _merge_edge(G, e)

    # Style names only carry meaning in the context of imported stylesheets.
    for edge in extract_styles.link(fragments):
        _merge_edge(G, edge)

    # Cross-file calls: joins every file's import bindings to the defs other files expose.
    xrefs = {f["xref"]["rel"]: f["xref"] for f in fragments if f.get("xref")}
    extends = any(x.get("extends") for x in xrefs.values())
    for x in xrefs.values():
        for caller, target, members, public in x.get("static_calls", ()):
            if caller != target and written.isdisjoint(members) and not (public and extends):
                _merge_edge(G, {"source": caller, "target": target, "relation": "calls",
                                "confidence": "INFERRED", "confidence_score": 0.8})
    n_cross = 0
    for e in link_cross_file_calls(xrefs):
        rel = e.pop("_from")
        if e["target"] in blocked:
            continue
        if e["source"] not in G or e["target"] not in G or G.nodes[e["target"]].get("source_file") == rel:
            continue  # unknown end, or a barrel round trip back into the caller's own file
        if G.has_edge(e["source"], e["target"]):
            cur = G.edges[e["source"], e["target"]]
            if "calls" in (cur.get("relations") or [cur.get("relation")]):
                continue
        _merge_edge(G, e)
        n_cross += 1

    # Phase 3: post-merge links over the whole graph. INFERRED only, both ends must already be
    # nodes; a link whose hook raises is reported as -1 and contributes nothing.
    link_edges: dict[str, int] = {}
    merged = [{"id": nid, **attrs} for nid, attrs in sorted(G.nodes(data=True), key=lambda x: x[0])]
    for name, link in POST_MERGE_LINKS:
        try:
            found = [{**e, "relation": name, "confidence": "INFERRED"} for e in link(merged)
                     if e.get("source") in G and e.get("target") in G
                     and e.get("source") != e.get("target")]
        except Exception:
            link_edges[name] = -1
            continue
        for e in found:
            _merge_edge(G, e)
        # distinct pairs that now carry this relation (as primary or in `relations`)
        link_edges[name] = len({(e["source"], e["target"]) for e in found})

    communities: list = []
    if G.number_of_nodes():
        try:
            # Communities come from the per-file structure (defines, imports, same-file calls):
            # cross-file calls would add thousands of edges that triple the time of the greedy
            # modularity pass on a large repository while mostly restating its import edges.
            U = G.to_undirected()
            U.remove_edges_from([(u, v) for u, v, d in G.edges(data=True) if d.get("scope") == "cross_file"])
            communities = list(greedy_modularity_communities(U))
        except Exception:
            communities = []
        for cid, members in enumerate(communities):
            for nid in members:
                G.nodes[nid]["community"] = cid

    G.graph.update({
        "schema_version": SCHEMA_VERSION,
        "root": root.name,
        "files_python": n_py,
        "files_treesitter": n_ts,
        "treesitter_available": treesitter.AVAILABLE,
        # every dedicated pass that ran -> how many distinct nodes it emitted (0 = ran, found
        # nothing; -1 = it raised, and its output was left out)
        "passes": dict(pass_nodes),
        # every post-merge link -> how many node pairs it joined (-1 = it raised, no edges)
        "links": dict(link_edges),
        # cross-file calls joined through import bindings (0 = none found)
        "calls_cross_file": n_cross,
        "styles": extract_styles.stats(G),
        "communities": len(communities),
        "node_count": G.number_of_nodes(),
        "edge_count": G.number_of_edges(),
    })
    return nx.node_link_data(G, edges="links")
