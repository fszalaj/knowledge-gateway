import re

import pytest
from fastmcp import Client
from fastmcp.utilities.tests import run_server_async

from gateway.server import _TOOL_GROUPS, build_local_server

WRITES = {"write_note", "patch_note", "patch_frontmatter", "delete_note", "rename_note",
          "write_canvas", "git_commit", "graph_build"}


async def _handshake(server):
    async with Client(server) as c:
        return c.initialize_result.instructions, {t.name for t in await c.list_tools()}


def _named(text):
    every = {n for _, names, _ in _TOOL_GROUPS for n in names}
    return {n for n in every if re.search(rf"\b{n}\b", text)}


async def test_every_tool_is_described(server):
    text, tools = await _handshake(server)
    assert _named(text) == tools
    assert "patch_*" in text and "_templates/" in text and "read-only" not in text


@pytest.mark.parametrize("keep", [None, {"list_vaults", "list_graphs", "graph_query"}])
async def test_a_wrapper_that_removes_tools_changes_the_handshake(git_vault, keep):
    server = build_local_server(str(git_vault))
    for t in await server.list_tools():
        if t.name in WRITES or (keep and t.name not in keep):
            server.local_provider.remove_tool(t.name)
    text, tools = await _handshake(server)
    assert _named(text) == tools and not tools & WRITES
    for word in ("Edit", "patch_", "commit", "_templates"):
        assert word not in text
    assert ("read-only" in text) == (keep is None)


async def test_the_http_handshake_carries_the_instructions(git_vault):
    server = build_local_server(str(git_vault))
    server.local_provider.remove_tool("write_note")
    async with run_server_async(server) as url:
        async with Client(url) as c:
            text = c.initialize_result.instructions
    assert "write_note" not in text and "patch_note" in text


async def test_instructions_set_by_a_wrapper_are_kept(git_vault):
    server = build_local_server(str(git_vault))
    server.instructions = "Ask the librarian."
    assert (await _handshake(server))[0] == "Ask the librarian."
