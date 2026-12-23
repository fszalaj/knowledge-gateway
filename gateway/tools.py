from __future__ import annotations

import base64
import functools
import json
import mimetypes
import os
from pathlib import Path
from typing import Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.utilities.types import Image
import mcp.types as mcp_types

from . import acl, edits, gitops, links
from . import tags as tagmod
from .locks import write_lock
from .search import note_lines, search_notes
from .vaults import IMAGE_FORMATS, MAX_ATTACHMENT_BYTES, Vault
from .writes import atomic_write
from . import convert as convertmod
from . import graph as graphmod

MAX_NOTE_BYTES = 10 * 1024 * 1024  # read_note guard against a pathological huge file
PART_LINES = 200  # read_note: lines returned when only `offset` is given
PART_CHARS = 40_000  # read_note: a part stops at the line that would pass this size

# One note the gateway cannot read must never fail a whole-vault iteration. RuntimeError
# is in the tuple because that is what Path.resolve() raises for a symlink loop up to
# Python 3.12 (3.13 raises OSError); UnicodeDecodeError is a ValueError.
_UNREADABLE = (OSError, UnicodeDecodeError, RuntimeError)

# Only the gateway's own deliberate, client-facing failures (by message prefix) are
# surfaced as ToolError when details are masked; unexpected OS/git errors stay hidden.
_EXPECTED_PREFIXES = (
    "not_found:", "exists:", "too_large:", "bad_range:", "heading_not_found:", "bad_position:",
    "bad_message:", "path_escape:", "path_excluded:", "path_hidden:", "not_a_note:",
    "not_an_attachment:", "not_a_canvas:", "canvas_invalid:", "not_convertible:",
    "ambiguous_old_name:", "new_name_taken:", "frontmatter_",
    "vault_forbidden:", "write_forbidden:",
    "graph_not_found:", "graph_invalid:", "graph_unavailable:",
    "node_not_found:", "no_path:", "convert_unavailable:", "convert_failed:",
)
_EXPECTED_EXC = (FileNotFoundError, FileExistsError, ValueError, PermissionError, acl.AccessDenied)


def _expected_to_tool_error(fn):
    # Every tool here is sync. An async one would return its coroutine before this wrapper
    # could see the exception, so test_no_tool_is_async guards that this stays true.
    @functools.wraps(fn)
    def wrap(*a, **k):
        try:
            return fn(*a, **k)
        except ToolError:
            raise
        except _EXPECTED_EXC as e:
            if str(e).startswith(_EXPECTED_PREFIXES):
                raise ToolError(str(e)) from e
            raise
    return wrap


def _note_part(path: Path, rel: str, offset: int, limit: int) -> str:
    if offset < 1 or limit < 1:
        raise ValueError("bad_range: offset and limit start at 1")
    lines = list(note_lines(path)) or [""]
    if offset > len(lines):
        raise ValueError(f"bad_range: {rel} has {len(lines)} lines")
    part: list[str] = []
    size = 0
    for line in lines[offset - 1:offset - 1 + limit]:
        size += len(line) + 1
        if part and size > PART_CHARS:
            break  # always at least one line, however long, so a reader can move on
        part.append(line)
    last = offset + len(part) - 1
    more = f"; continue with offset={last + 1}" if last < len(lines) else ""
    return "\n".join([f"[lines {offset}-{last} of {len(lines)}{more}]", *part])


def _scopes() -> list[str]:
    tok = get_access_token()
    return list(tok.scopes) if tok and tok.scopes else []


def _sub() -> str:
    tok = get_access_token()
    return getattr(tok, "client_id", None) or "unknown"


def register_tools(mcp, vaults: dict[str, Vault], authors: dict | None = None, local: bool = False) -> None:
    authors = authors or {}

    def tool(fn):  # @tool = @mcp.tool, with the gateway's expected errors mapped to ToolError
        return mcp.tool(_expected_to_tool_error(fn))

    def locked(fn):
        # Serialize a mutating op + its commit per repo (flock, cross-thread/process),
        # so read-modify-write tools and concurrent commits cannot race. Taken once here;
        # the inner gitops.commit must NOT re-lock (flock is non-reentrant).
        @functools.wraps(fn)
        def wrap(vault, *a, **k):
            v = vaults.get(vault)
            if v is None:
                return fn(vault, *a, **k)  # let the tool raise the opaque forbidden error
            with write_lock(v.repo_root):
                return fn(vault, *a, **k)
        return wrap

    def wtool(fn):  # mutating tool: lock-wrapped, then error-mapped + registered
        return mcp.tool(_expected_to_tool_error(locked(fn)))

    def _author() -> tuple[str, str]:
        if local:
            # Local stdio mode has no token; attribute commits to the machine's
            # own git identity, read from the single vault's repo.
            v = next(iter(vaults.values()))
            try:
                name = gitops._git(v.repo_root, "config", "user.name").strip()
                email = gitops._git(v.repo_root, "config", "user.email").strip()
            except Exception:
                name, email = "", ""
            return name, email
        # Attribute the git commit to the requesting user (the token's sub), not
        # the service account the gateway runs as. Committer stays the service.
        sub = _sub()
        return sub, authors.get(sub) or f"{sub}@local"

    def _vault(name: str, *, write: bool) -> Vault:
        # Local stdio mode is single-tenant on the local fs - the trust boundary
        # is filesystem access, so there is no token/ACL to enforce.
        if not local:
            acl.authorize(_scopes(), name, write=write)
        v = vaults.get(name)
        if v is None:
            # Token granted a vault that no longer exists - stay opaque.
            raise acl.AccessDenied(f"vault_forbidden: {name}")
        return v

    @tool
    def list_vaults() -> list[dict]:
        """List the vaults available here, each with a short description."""
        allowed = set(vaults) if local else acl.allowed_vaults(_scopes())
        return [
            {"vault": n, "description": vaults[n].description}
            for n in sorted(vaults)
            if n in allowed
        ]

    @tool
    def list_notes(vault: str, subdir: str | None = None, limit: int = 1000) -> list[str]:
        """List markdown note paths (vault-relative) within a vault."""
        v = _vault(vault, write=False)
        return v.list_markdown(subdir=subdir, limit=max(1, min(limit, 5000)))

    @tool
    def read_note(vault: str, path: str, offset: int | None = None, limit: int | None = None) -> str:
        """Read one markdown note's raw content. For a large note read a part: `offset` is the
        first line (1-based, as in search results) and `limit` the number of lines (200 when
        only offset is given). A part starts with a line like
        "[lines 1-200 of 8123; continue with offset=201]" and may end early to stay small."""
        v = _vault(vault, write=False)
        target = v.safe_note_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        if target.stat().st_size > MAX_NOTE_BYTES:
            raise ValueError(f"too_large: {path} is over {MAX_NOTE_BYTES // (1024 * 1024)} MiB")
        if offset is None and limit is None:
            return target.read_text(encoding="utf-8")
        return _note_part(target, path, 1 if offset is None else offset,
                          PART_LINES if limit is None else limit)

    @tool
    def list_attachments(vault: str, subdir: str | None = None, limit: int = 500) -> list[str]:
        """List attachment files (images, PDF, audio, video) in a vault, vault-relative."""
        v = _vault(vault, write=False)
        return v.list_attachments(subdir=subdir, limit=max(1, min(limit, 5000)))

    @tool
    def read_attachment(vault: str, path: str):
        """Read a binary attachment: an image returns as an inline Image; other types
        (PDF, audio, video) return as an embedded resource carrying the file's real media
        type. Refuses non-attachment paths and files over the 25 MiB cap."""
        v = _vault(vault, write=False)
        target = v.safe_attachment_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        if target.stat().st_size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"too_large: {path} is over {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB")
        data = target.read_bytes()
        fmt = IMAGE_FORMATS.get(target.suffix.lower())
        if fmt:
            return Image(data=data, format=fmt)
        # Built here rather than via fastmcp's File, which derives the media type from the
        # extension as `application/<ext>` - so a .mp3 arrived as `application/mp3` and its
        # URI doubled the extension. The URI stays the bare filename: the server's absolute
        # path is not the client's business, least of all in shared mode.
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return mcp_types.EmbeddedResource(
            type="resource",
            resource=mcp_types.BlobResourceContents(
                uri=f"file:///{target.name}", mimeType=mime,
                blob=base64.b64encode(data).decode()),
        )

    @tool
    def list_canvases(vault: str, subdir: str | None = None, limit: int = 200) -> list[str]:
        """List Obsidian .canvas files in a vault, vault-relative."""
        v = _vault(vault, write=False)
        return v.list_canvases(subdir=subdir, limit=max(1, min(limit, 2000)))

    @tool
    def read_canvas(vault: str, path: str) -> dict:
        """Read an Obsidian .canvas file as parsed JSON: nodes (type 'group' = a group),
        edges, and 'color' fields."""
        v = _vault(vault, write=False)
        target = v.safe_canvas_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        if target.stat().st_size > MAX_NOTE_BYTES:
            raise ValueError(f"too_large: {path} is over {MAX_NOTE_BYTES // (1024 * 1024)} MiB")
        try:
            data = json.loads(target.read_text(encoding="utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise ValueError(f"canvas_invalid: {path}: {e}")
        if not isinstance(data, dict):  # declared -> dict; a list/scalar must not escape
            raise ValueError(f"canvas_invalid: {path}: not a JSON object")
        return data

    @wtool
    def write_canvas(
        vault: str,
        path: str,
        canvas: dict,
        commit: bool = False,
        message: str | None = None,
    ) -> dict:
        """Write an Obsidian .canvas file. `canvas` is the full JSON object: `nodes` (each with
        id/type/x/y/width/height; type 'group' is a group, 'color' sets the color) and `edges`.
        Optionally git-commit."""
        v = _vault(vault, write=True)
        target = v.safe_canvas_path(path)
        if (not isinstance(canvas, dict) or not isinstance(canvas.get("nodes", []), list)
                or not isinstance(canvas.get("edges", []), list)):
            raise ValueError("canvas_invalid: canvas must be an object with list 'nodes' and 'edges'")
        atomic_write(target, json.dumps(canvas, indent=2, ensure_ascii=False) + "\n")
        result = {"vault": vault, "written": path,
                  "nodes": len(canvas.get("nodes", [])), "edges": len(canvas.get("edges", []))}
        if commit:
            result["commit"] = gitops.commit(v, message or f"update canvas {path}", author=_author(), paths=[target.relative_to(v.repo_root).as_posix()])
        return result

    @tool
    def search(vault: str, query: str, regex: bool = False, limit: int = 50) -> list[dict]:
        """Search note text. Several words match in any order and letter case: lines with the
        exact phrase first, then lines with all words, then notes with all words on different
        lines. Durable notes come before log and hot pages. regex=true takes one ripgrep
        pattern matched per line. Long lines are cut around the match; read more with
        read_note(offset=<line>)."""
        v = _vault(vault, write=False)
        return search_notes(v.path, query, regex=regex, limit=limit)

    @tool
    def backlinks(vault: str, note: str, limit: int = 200) -> list[dict]:
        """Find notes that [[wikilink]] to the given note."""
        v = _vault(vault, write=False)
        return links.backlinks(v.path, note, limit=limit)

    @tool
    def list_tags(vault: str) -> list[dict]:
        """List inline #tags in a vault with occurrence counts (hex colours are left out)."""
        v = _vault(vault, write=False)
        return tagmod.list_tags(v.path)

    # ---- code graph (read-only over <vault>/.graph/<name>.json) ----
    @tool
    def list_graphs(vault: str) -> list[dict]:
        """List the built code graphs available for a vault (under .graph/), each with its
        counts and the revision its snapshot was built from."""
        v = _vault(vault, write=False)
        return graphmod.list_graphs(v.path)

    @tool
    def graph_query(vault: str, query: str, name: str = "default", limit: int = 50) -> list[dict]:
        """Search a built code graph by node id/label; returns matching nodes, highest-degree first."""
        v = _vault(vault, write=False)
        return graphmod.query(v.path, name, query, limit=limit)

    @tool
    def graph_neighbors(vault: str, node_id: str, name: str = "default", depth: int = 1,
                        direction: Literal["in", "out", "both"] = "both") -> dict:
        """Neighbours of a node up to `depth` hops (direction: in|out|both) - related nodes + edges."""
        v = _vault(vault, write=False)
        return graphmod.neighbors(v.path, name, node_id, depth=depth, direction=direction)

    @tool
    def god_nodes(vault: str, name: str = "default", top_n: int = 10) -> list[dict]:
        """The most-connected nodes in a code graph (architectural hot-spots)."""
        v = _vault(vault, write=False)
        return graphmod.god_nodes(v.path, name, top_n=top_n)

    @tool
    def graph_shortest_path(vault: str, source: str, target: str, name: str = "default") -> dict:
        """Shortest path between two nodes in a code graph."""
        v = _vault(vault, write=False)
        return graphmod.shortest_path(v.path, name, source, target)

    @tool
    def graph_stats(vault: str, name: str = "default") -> dict:
        """Metadata for a built code graph: counts, communities, and the `provenance` of the
        snapshot - the revision it was built from, when, and whether the file still matches
        the manifest. A graph is a snapshot; treat a mismatch or a missing manifest as
        unknown freshness, not as fresh."""
        v = _vault(vault, write=False)
        return graphmod.stats(v.path, name)

    @tool
    def convert_to_markdown(vault: str, path: str) -> str:
        """Convert a document in the vault to Markdown text: PDF, Office, image, HTML, CSV,
        EPUB, Outlook message, audio or video. Refuses any other type (`not_convertible`),
        hidden and out-of-vault paths, and files over 50 MiB."""
        v = _vault(vault, write=False)
        target = v.safe_convert_path(path)  # contained; doc types beyond the attachment allowlist
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        return convertmod.to_markdown(target)  # enforces its own 50 MiB cap

    # build scans a source tree (outside the vault) - a deliberate local action, so it is
    # only exposed in local stdio mode where the trust boundary is local filesystem access.
    if local:
        @wtool
        def graph_build(vault: str, source: str, name: str = "default", languages: list[str] | None = None,
                        exclude: list[str] | None = None, include: list[str] | None = None) -> dict:
            """Build a multi-language code graph from a source tree and store it at .graph/<name>.json.
            Hidden dirs and common build/vendor dirs are always skipped; `exclude` adds
            directory names to skip, `include` force-keeps names the rule would skip."""
            v = _vault(vault, write=True)
            out = graphmod.graph_file(v.path, name, must_exist=False)  # sanitised + vault-contained
            from .codegraph import build_graph
            src = Path(source).expanduser().resolve()
            data = build_graph(src, languages=languages, exclude=exclude, include=include)
            out.parent.mkdir(exist_ok=True)
            atomic_write(out, json.dumps(data, ensure_ascii=False))
            g = data.get("graph", {})
            # The snapshot records what it was built from, so a later query can say how old
            # its answer is instead of leaving that to a note somebody has to remember.
            from . import __version__, manifest
            manifest.write(out, g, src, __version__)
            return {"vault": vault, "graph": out.stem, "source": str(src),
                    "nodes": g.get("node_count"), "edges": g.get("edge_count"),
                    "communities": g.get("communities"), "treesitter": g.get("treesitter_available"),
                    # dedicated pass -> nodes it emitted (0 ran and found nothing, -1 it raised)
                    "passes": g.get("passes"),
                    # post-merge link -> node pairs it joined (-1 it raised)
                    "links": g.get("links"),
                    "provenance": manifest.path_for(out).name}

    @tool
    def git_status(vault: str) -> dict:
        """Show uncommitted changes scoped to the vault's subdir."""
        v = _vault(vault, write=False)
        return gitops.status(v)

    @wtool
    def write_note(
        vault: str,
        path: str,
        content: str,
        commit: bool = False,
        message: str | None = None,
    ) -> dict:
        """Atomically write a note; optionally git-commit the change."""
        v = _vault(vault, write=True)
        target = v.safe_note_path(path)
        atomic_write(target, content)
        result = {"vault": vault, "written": path, "sub": _sub()}
        if commit:
            result["commit"] = gitops.commit(v, message or f"update {path}", author=_author(), paths=[target.relative_to(v.repo_root).as_posix()])
        return result

    @wtool
    def git_commit(vault: str, message: str) -> dict:
        """Commit the vault's pending changes (scoped to its subdir)."""
        v = _vault(vault, write=True)
        return gitops.commit(v, message, author=_author())

    @wtool
    def patch_note(
        vault: str,
        path: str,
        content: str,
        under_heading: str | None = None,
        position: str = "bottom",
        commit: bool = False,
        message: str | None = None,
    ) -> dict:
        """Insert content into a note without rewriting it: after a heading (under_heading),
        or at the top/bottom (position). Frontmatter is preserved. Optionally git-commit."""
        v = _vault(vault, write=True)
        target = v.safe_note_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        new = edits.insert_markdown(
            target.read_text(encoding="utf-8"), content, under_heading=under_heading, position=position
        )
        atomic_write(target, new)
        result = {"vault": vault, "patched": path}
        if commit:
            result["commit"] = gitops.commit(v, message or f"update {path}", author=_author(), paths=[target.relative_to(v.repo_root).as_posix()])
        return result

    @wtool
    def patch_frontmatter(
        vault: str,
        path: str,
        updates: dict,
        commit: bool = False,
        message: str | None = None,
    ) -> dict:
        """Update YAML frontmatter keys on a note (e.g. bump updated/status), leaving the
        body intact. Creates a frontmatter block if absent. Optionally git-commit."""
        v = _vault(vault, write=True)
        target = v.safe_note_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        new = edits.update_frontmatter(target.read_text(encoding="utf-8"), dict(updates))
        atomic_write(target, new)
        result = {"vault": vault, "frontmatter_updated": sorted(updates)}
        if commit:
            result["commit"] = gitops.commit(v, message or f"update frontmatter {path}", author=_author(), paths=[target.relative_to(v.repo_root).as_posix()])
        return result

    @wtool
    def delete_note(
        vault: str,
        path: str,
        commit: bool = False,
        message: str | None = None,
    ) -> dict:
        """Delete a note; optionally git-commit the deletion."""
        v = _vault(vault, write=True)
        target = v.safe_note_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"not_found: {path}")
        target.unlink()
        result = {"vault": vault, "deleted": path}
        if commit:
            result["commit"] = gitops.commit(v, message or f"delete {path}", author=_author(), paths=[target.relative_to(v.repo_root).as_posix()])
        return result

    @wtool
    def rename_note(
        vault: str,
        old_path: str,
        new_path: str,
        commit: bool = False,
        message: str | None = None,
    ) -> dict:
        """Rename/move a note AND update every [[wikilink]] to it across the vault
        (alias/heading/block/embed preserved). Requires flat-unique note names: refuses
        if the old name is ambiguous or the new name already exists. Path-qualified
        links ([[dir/Name]]) are not rewritten. Optionally commit."""
        v = _vault(vault, write=True)
        src = v.safe_note_path(old_path)
        dst = v.safe_note_path(new_path)
        if not src.is_file():
            raise FileNotFoundError(f"not_found: {old_path}")
        if dst.exists():
            raise FileExistsError(f"exists: {new_path}")
        # Stems come from the resolved, validated paths: a raw "Note.md/" basename is
        # empty, and an empty stem rewrites every [[#heading]] link in the vault.
        old_stem, new_stem = src.stem, dst.stem

        planned: list[tuple] = []
        if old_stem != new_stem:
            all_notes = v.list_markdown(limit=None)
            stems: dict[str, int] = {}
            for rel in all_notes:
                stems[os.path.basename(rel)[:-3]] = stems.get(os.path.basename(rel)[:-3], 0) + 1
            if stems.get(old_stem, 0) > 1:
                raise ValueError(f"ambiguous_old_name: {stems[old_stem]} notes named '{old_stem}'")
            if stems.get(new_stem, 0) > 0:
                raise ValueError(f"new_name_taken: a note named '{new_stem}' already exists")
            # PASS 1: compute every rewrite in memory. A read error here raises BEFORE
            # the file is moved, so a failure leaves the vault untouched.
            for rel in all_notes:
                if rel.startswith("_templates/") or "/_templates/" in rel:
                    continue
                if (v.path / rel).is_symlink():
                    continue  # writing through it would replace the link with a file
                try:
                    # Same guard as query_notes: one escaping symlink or non-UTF-8 note
                    # must not abort a rename across the whole vault.
                    p = v.safe_note_path(rel)
                    text = p.read_text(encoding="utf-8")
                    # Which entry IS the note being moved, decided before the move: the
                    # same file (a case-mismatched old_path spells the same note on a
                    # case-insensitive filesystem) under the same name. A hardlink shares
                    # the inode but has its own name, and must be rewritten in place.
                    is_src = (p.samefile(src) and p.parent == src.parent
                              and p.name.lower() == src.name.lower())
                except _UNREADABLE:
                    continue
                new_text, n = edits.rewrite_wikilinks(text, old_stem, new_stem)
                if n:
                    planned.append((p, new_text, n, is_src))

        # PASS 2: move, then apply the planned rewrites (the source's own links land in
        # the moved file at its new path).
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src, dst)
        touched: list[str] = []
        total = 0
        for p, new_text, n, is_src in planned:
            if not is_src and not p.exists():
                continue  # deleted from under us between the scan and the write
            target = dst if is_src else p
            atomic_write(target, new_text)
            touched.append(target.relative_to(v.path).as_posix())
            total += n

        result = {"vault": vault, "renamed": f"{old_path} -> {new_path}", "links_updated": total, "files": touched}
        if commit:
            commit_paths = {src.relative_to(v.repo_root).as_posix(), dst.relative_to(v.repo_root).as_posix()}
            commit_paths.update((v.path / t).relative_to(v.repo_root).as_posix() for t in touched)
            result["commit"] = gitops.commit(v, message or f"rename {old_path} -> {new_path}", author=_author(), paths=sorted(commit_paths))
        return result

    @tool
    def query_notes(
        vault: str,
        type: str | None = None,
        tag: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """Find notes by frontmatter type and/or tag (headless Dataview-lite)."""
        v = _vault(vault, write=False)
        out: list[dict] = []
        for rel in v.list_markdown(limit=5000):
            try:
                # safe_note_path, like read_note: a symlinked note that escapes the vault
                # is skipped, not read. Unreadable or non-UTF-8 notes are skipped too, so
                # one bad file cannot fail a whole query.
                data = edits.read_frontmatter(v.safe_note_path(rel).read_text(encoding="utf-8"))
            except _UNREADABLE:
                continue
            if type is not None and data.get("type") != type:
                continue
            tags = data.get("tags") or []
            if isinstance(tags, str):  # frontmatter `tags: backend` (a scalar) -> [backend]
                tags = [tags]
            if tag is not None and tag not in tags:
                continue
            out.append({"path": rel, "type": data.get("type"), "tags": tags})
            if len(out) >= limit:
                break
        return out
