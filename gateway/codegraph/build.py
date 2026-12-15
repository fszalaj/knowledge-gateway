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
               extract_jenkins, extract_k8s, extract_manifests, extract_python, resolve,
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


_NOT_FOUND = None
_AMBIGUOUS = object()
_VALUE = object()  # exported, but not a function definition (a constant, a namespace object)
_MAX_SCC_STEPS = 200_000  # path-dependent evaluation inside one strongly connected component
_MAX_CYCLE_STEPS = 2_000_000  # all such evaluations of one component together


class _ExportIndex:
    """Which definition a name exported by a file means, across export lists and barrels.

    Follows a file's own exports, its local export list (`export { a as b }`, `export default a`),
    named re-exports and `export *`. A name that two `export *` sources provide differently
    (two functions, or a function and a value) is ambiguous, as in ES modules, also through
    nested and cyclic barrels. `default` is never reached through `export *`.

    Each (file, name) key depends on a fixed list of other keys (`_succ`), so the dependency
    graph is known before any answer. As in the ES ResolveExport algorithm a key met again on
    the current path resolves to nothing for that path only. Outside cycles that never happens,
    so answers are computed once per key over the strongly connected components in reverse
    topological order; inside a cycle the answer for a key entered from outside the component is
    path-independent and is computed by a bounded search of that component alone. Everything is
    iterative and independent of query order.
    """

    def __init__(self, xrefs: dict):
        self.x = xrefs
        self.memo: dict[tuple, object] = {}

    def lookup(self, rel: str, name: str):
        hit = self._resolve((rel, name))
        return hit[0] if isinstance(hit, tuple) else None

    def _explicit(self, x: dict, name: str) -> bool:
        return (name in x["exports"] or name in x["alias"] or name in x["reexp"]
                or name in x.get("declared", ()))

    def _plan(self, key):
        """(kind, payload): ("done", answer) when the key needs no other key, ("one", dep) when it
        is another key's answer, ("snapshot", (dep, binding)) for a default expression,
        or ("star", deps) when it combines `export *` providers."""
        rel, name = key
        x = self.x.get(rel)
        if x is None:
            return ("done", _NOT_FOUND)
        # an answer is (def id, binding): two exports name the same binding (ES ResolveExport) only
        # when they lead to the same module's same local, so `export default f` (its own
        # *default* binding) and `export { f }` stay two bindings of one function
        if name in x["exports"]:
            local = x.get("export_locals", {}).get(name, "*default*" if name == "default" else name)
            return ("done", (x["exports"][name], (rel, local)))
        if name in x["alias"]:
            local = x["alias"][name]
            if local in x["locals"]:
                own = "*default*" if name == "default" and x.get("default_expr") else local
                return ("done", (x["locals"][local], (rel, own)))
            if local in x["imported"]:
                dep = tuple(x["imported"][local])
                if name == "default" and x.get("default_expr"):
                    return ("snapshot", (dep, (rel, "*default*")))
                return ("one", dep)
            return ("done", _VALUE)  # `const f = 1; export { f }`: a value, not a function
        if name in x["reexp"]:
            return ("one", tuple(x["reexp"][name]))
        if name in x.get("declared", ()):  # exported here, but not a function
            return ("done", _VALUE)
        if name == "default" or not x["star"]:
            return ("done", _NOT_FOUND)
        # through `export *`: breadth-first over the star graph (each file once) to the files
        # that provide the name explicitly
        if x.get("star_ext"):
            return ("done", _AMBIGUOUS)  # `export * from` a package: it may provide the name too
        providers, seen, queue = [], {rel}, deque(x["star"])
        while queue:
            t = queue.popleft()
            if t in seen:
                continue
            seen.add(t)
            xt = self.x.get(t)
            if xt is None:
                continue
            if self._explicit(xt, name):
                providers.append((t, name))
            elif xt.get("star_ext"):
                return ("done", _AMBIGUOUS)
            else:
                queue.extend(xt["star"])
        return ("star", providers)

    @staticmethod
    def _combine(plan, found: list):
        kind, payload = plan
        if kind == "done":
            return payload
        if kind == "one":
            return found[0]
        if kind == "snapshot":
            hit = found[0]
            return (hit[0], payload[1]) if isinstance(hit, tuple) else hit
        if any(h is _AMBIGUOUS for h in found):
            return _AMBIGUOUS
        hits = {h for h in found if h is not _NOT_FOUND}
        return _AMBIGUOUS if len(hits) > 1 else next(iter(hits), _NOT_FOUND)

    @staticmethod
    def _deps(plan) -> list:
        if plan[0] == "snapshot":
            return [plan[1][0]]
        return [plan[1]] if plan[0] == "one" else (list(plan[1]) if plan[0] == "star" else [])

    def _resolve(self, key):
        if key in self.memo:
            return self.memo[key]
        # Tarjan's algorithm, iterative, over the keys reachable from `key` that have no answer yet
        plans: dict = {}
        index: dict = {}
        low: dict = {}
        on_stack: set = set()
        stack: list = []
        sccs: list = []
        counter = 0
        work = [(key, 0)]
        open_deps: dict = {}
        while work:
            k, i = work.pop()
            if i == 0:
                plans[k] = self._plan(k)
                index[k] = low[k] = counter
                counter += 1
                stack.append(k)
                on_stack.add(k)
                open_deps[k] = [d for d in self._deps(plans[k]) if d not in self.memo]
            deps = open_deps[k]
            if i < len(deps):
                work.append((k, i + 1))
                d = deps[i]
                if d not in index:
                    work.append((d, 0))
                elif d in on_stack:
                    low[k] = min(low[k], index[d])
                continue
            for d in deps:
                if d in on_stack and d in low:
                    low[k] = min(low[k], low[d])
            if low[k] == index[k]:
                comp = []
                while True:
                    m = stack.pop()
                    on_stack.discard(m)
                    comp.append(m)
                    if m == k:
                        break
                sccs.append(comp)  # emitted dependencies first
        for comp in sccs:
            members = set(comp)
            cyclic = len(comp) > 1 or any(d == comp[0] for d in self._deps(plans[comp[0]]))
            if not cyclic:
                k = comp[0]
                self.memo[k] = self._combine(plans[k], [self.memo[d] for d in self._deps(plans[k])])
                continue
            # one budget per component, spent in a fixed key order: the answers never depend on
            # which files or queries came first
            shared = [_MAX_CYCLE_STEPS]
            for k in sorted(comp, key=repr):
                self.memo[k] = self._within(k, members, plans, shared)
        return self.memo[key]

    def _within(self, start, members: set, plans: dict, shared: list):
        """The answer for `start` entered from outside its cycle: a depth-first search of the
        component in which a key met again on the path is nothing for that path only. Keys
        outside the component already have answers. Bounded per key and per component: a
        pathological component gives an unknown answer (no edge) rather than an exponential search."""
        budget = _MAX_SCC_STEPS
        path = {start}
        frames = [[start, self._deps(plans[start]), []]]
        while frames:
            budget -= 1
            shared[0] -= 1
            if budget < 0 or shared[0] < 0:
                return _AMBIGUOUS
            k, deps, found = frames[-1]
            if len(found) < len(deps):
                d = deps[len(found)]
                if d not in members:
                    found.append(self.memo[d])
                elif d in path:
                    found.append(_NOT_FOUND)
                else:
                    path.add(d)
                    frames.append([d, self._deps(plans[d]), []])
                continue
            value = self._combine(plans[k], found)
            frames.pop()
            path.discard(k)
            if frames:
                frames[-1][2].append(value)
            else:
                return value
        return _NOT_FOUND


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
            cur.clear()
            cur.update(attrs)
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

    root = Path(root).resolve()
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
    for p in _iter_files(root, excl, keep):
        rel = p.relative_to(root).as_posix()
        if p.suffix == ".py":
            py_files.append((p, rel))
        elif p.suffix.lower() in treesitter.LANG_EXTS:
            if languages and treesitter.EXT_LANG.get(p.suffix.lower()) not in languages:
                continue
            ts_files.append((p, rel))
    resolver = resolve.ImportResolver(root, [r for _, r in py_files] + [r for _, r in ts_files])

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

    G = nx.DiGraph()
    for frag in fragments:
        for n in frag["nodes"]:
            _merge_node(G, n)
        for e in frag["edges"]:
            for end in (e["source"], e["target"]):
                if end not in G:
                    G.add_node(end)
            _merge_edge(G, e)

    # Cross-file calls: joins every file's import bindings to the defs other files expose.
    xrefs = {f["xref"]["rel"]: f["xref"] for f in fragments if f.get("xref")}
    n_cross = 0
    for e in link_cross_file_calls(xrefs):
        rel = e.pop("_from")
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
        "communities": len(communities),
        "node_count": G.number_of_nodes(),
        "edge_count": G.number_of_edges(),
    })
    return nx.node_link_data(G, edges="links")
