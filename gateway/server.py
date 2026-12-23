from __future__ import annotations

import argparse
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastmcp import FastMCP

try:  # the StaticTokenVerifier import path has shifted across FastMCP releases
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
except ImportError:  # pragma: no cover
    from fastmcp.server.auth import StaticTokenVerifier  # type: ignore

from . import acl, config, gitops
from .tools import register_tools
from .vaults import Vault

# (lead, {tool: how to name it}, ending). A group lists only the tools the server exposes and
# disappears when it exposes none of them, so clients are never told about a missing tool.
_TOOL_GROUPS: tuple[tuple[str, dict[str, str], str], ...] = (
    ("Discover with ", {"list_vaults": "", "list_notes": ""}, ". "),
    ("Read with ", {"read_note": "pass offset and limit to read a large note in parts"}, ". "),
    ("Find with ", {"search": "several words match in any order; regex=true for a pattern",
                    "backlinks": "", "list_tags": "", "query_notes": "by frontmatter type/tag"}, ". "),
    ("Binary attachments (images, PDF, audio, video): ",
     {"list_attachments": "", "read_attachment": ""}, ". "),
    ("Obsidian Canvas files (nodes, groups, colors): ",
     {"list_canvases": "", "read_canvas": "", "write_canvas": ""}, ". "),
    ("Edit notes with ", {"write_note": "", "patch_note": "insert after a heading or at top/bottom",
                          "patch_frontmatter": "YAML keys only", "delete_note": "",
                          "rename_note": ""}, ". "),
    ("Pending changes: ", {"git_status": "review", "git_commit": "commit"}, ". "),
    ("Code graph (when one has been built): ",
     {"list_graphs": "", "graph_query": "", "graph_neighbors": "", "god_nodes": "",
      "graph_shortest_path": "", "graph_stats": "", "graph_build": "build one from a source tree"}, ". "),
    ("Vault file (PDF/Office/image/HTML) to Markdown: ", {"convert_to_markdown": ""}, ". "),
)
_NOTE_TOOLS = {"list_notes", "read_note", "search", "backlinks", "query_notes"}
_EDIT_TOOLS = {"write_note", "patch_note", "patch_frontmatter", "delete_note", "rename_note", "write_canvas"}


def instructions_for(tools: set[str]) -> str:
    """Server instructions that describe exactly the given tools."""
    edits = tools & _EDIT_TOOLS
    if edits:
        text = "Read, search, and edit Markdown notes in a git-backed Obsidian vault - no Obsidian app required. "
    elif tools & _NOTE_TOOLS:
        text = ("Read and search Markdown notes in a git-backed Obsidian vault - no Obsidian app required. "
                "Notes are read-only here: no tool changes them. ")
    else:
        text = "Query a git-backed Obsidian vault. "
    for lead, names, end in _TOOL_GROUPS:
        shown = [f"{n} ({why})" if why else n for n, why in names.items() if n in tools]
        if shown:
            text += lead + ", ".join(shown) + end
    if edits or tools & _NOTE_TOOLS:
        text += ("Conventions: note paths are relative to the vault and end in .md; wikilinks are "
                 "[[Note Name]] by flat filename. ")
    if {"write_note", "patch_note"} <= tools:
        text += "Prefer patch_* over rewriting a whole note. "
    if "write_note" in tools:
        text += ("If the vault has a _templates/ folder, read the matching _templates/<type>.md "
                 "before creating a page. ")
    if edits:
        text += ("Edits are atomic, and each edit can optionally commit (commits are pathspec-scoped "
                 "to the vault and attributed to the caller); git is the source of truth. ")
    return text.strip()


@asynccontextmanager
async def _describe_exposed_tools(mcp: FastMCP):
    # Runs when the server starts, after a wrapper has removed the tools it does not want
    # and before the first client handshake reads the instructions.
    # Instructions that a wrapper set itself stay as they are.
    if mcp.instructions is None:
        names = {t.name for t in await mcp.list_tools(run_middleware=False)}
        mcp.instructions = instructions_for(names)
    yield {}


def build_server() -> FastMCP:
    vaults = config.load_vaults()
    registry = acl.build_registry(config.load_tokens())
    token_map = {
        token: {"client_id": info.sub, "scopes": acl.scopes_for(info)}
        for token, info in registry.items()
    }
    authors = {info.sub: info.email for info in registry.values()}
    mcp = FastMCP("knowledge-gateway", lifespan=_describe_exposed_tools, auth=StaticTokenVerifier(tokens=token_map), mask_error_details=True)
    register_tools(mcp, vaults, authors)
    return mcp


def repo_layout(vault: Path) -> tuple[Path, str]:
    """(repo_root, subdir) for a vault dir: the git root when the vault sits inside one,
    else the vault itself. Split out from build_local_server so the detection can be
    tested directly - through a built server it is invisible, because `git -C <vault>`
    reaches the same repository either way."""
    p = Path(vault).expanduser().resolve()
    root = p
    try:
        cand = Path(gitops._git(p, "rev-parse", "--show-toplevel").strip()).resolve()
        # Only adopt the git root if p is genuinely inside it. A case-insensitive
        # FS or symlink can make git's toplevel differ from p.resolve(); if it is
        # not a clean parent, fall back to treating the vault as its own root
        # (git still scopes commits to the vault dir) instead of crashing.
        if p == cand or p.is_relative_to(cand):
            root = cand
    except Exception:
        pass
    return root, ("." if root == p else p.relative_to(root).as_posix())


def build_local_server(vault_path: str) -> FastMCP:
    """A single-vault, no-auth server for local stdio launch from a repo's .mcp.json.
    The trust boundary is local filesystem access, so there are no tokens. Git
    commits use the machine's own git identity. repo_root is auto-detected so
    commits stay scoped to the vault subdir within a larger repo."""
    p = Path(vault_path).expanduser().resolve()
    root, subdir = repo_layout(p)
    name = p.name
    vault = Vault(name=name, path=p, repo_root=root, subdir=subdir, description=f"local vault: {name}")
    mcp = FastMCP("knowledge-gateway", lifespan=_describe_exposed_tools, mask_error_details=False)
    register_tools(mcp, {name: vault}, authors=None, local=True)
    return mcp


def main() -> None:
    ap = argparse.ArgumentParser(prog="knowledge-gateway")
    ap.add_argument("--vault", help="serve THIS single vault locally over stdio (no auth)")
    ap.add_argument("--local", action="store_true", help="auto-detect the cwd's vault and serve it locally over stdio")
    ap.add_argument("--preload-converter", action="store_true",
                    help="load optional document conversion dependencies before starting the server")
    args, _ = ap.parse_known_args()

    if args.preload_converter:
        try:
            import markitdown  # noqa: F401 - load native dependencies on the main thread
        except ImportError:
            print("knowledge-gateway: install the [convert] extra to preload document conversion", file=sys.stderr)
            raise SystemExit(2) from None

    vault = args.vault or os.environ.get("KNOWLEDGE_GATEWAY_VAULT")
    _local_env = os.environ.get("KNOWLEDGE_GATEWAY_LOCAL", "").strip().lower()
    if not vault and (args.local or _local_env in {"1", "true", "yes", "on"}):
        from .detect import VaultDetectionError, detect_vault
        try:
            vault = str(detect_vault(Path.cwd()))
        except VaultDetectionError as e:
            print(f"knowledge-gateway: {e}", file=sys.stderr)
            raise SystemExit(2)
    if vault:
        build_local_server(vault).run(transport="stdio")
        return

    host = os.environ.get("KNOWLEDGE_GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("KNOWLEDGE_GATEWAY_PORT", "8765"))
    path = os.environ.get("KNOWLEDGE_GATEWAY_PATH", "/mcp/")
    build_server().run(transport="http", host=host, port=port, path=path)


if __name__ == "__main__":
    main()
