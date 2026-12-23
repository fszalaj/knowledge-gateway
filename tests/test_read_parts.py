import re

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError


async def _read(server, vault, path, **kw):
    async with Client(server) as c:
        return (await c.call_tool("read_note", {"vault": vault.name, "path": path, **kw})).data


async def test_without_a_range_the_note_is_raw(server, git_vault):
    assert await _read(server, git_vault, "Alpha.md") == (git_vault / "Alpha.md").read_text()


async def test_walking_a_note_over_one_megabyte_returns_every_line(server, git_vault):
    lines = [f"wpis {i} zażółć " + "x" * (i % 400) for i in range(6000)]
    lines[100] = "y" * 90_000  # one line larger than a whole part
    (git_vault / "log.md").write_text("\n".join(lines), encoding="utf-8")
    assert (git_vault / "log.md").stat().st_size > 1_000_000
    got, offset = [], 1
    while offset:
        head, _, body = (await _read(server, git_vault, "log.md", offset=offset)).partition("\n")
        first, last, total = map(int, re.match(r"\[lines (\d+)-(\d+) of (\d+)", head).groups())
        assert first == offset and total == 6000 and last - first < 200
        part = body.split("\n")
        assert len(part) == last - first + 1
        assert len(body) <= 40_000 or len(part) == 1
        got += part
        more = re.search(r"continue with offset=(\d+)\]$", head)
        offset = int(more.group(1)) if more else None
    assert got == lines


async def test_ranges_and_their_edges(server, git_vault):
    (git_vault / "N.md").write_text("a\nb\nc\n")
    (git_vault / "Empty.md").write_text("")
    assert await _read(server, git_vault, "N.md", limit=1) == "[lines 1-1 of 3; continue with offset=2]\na"
    assert await _read(server, git_vault, "N.md", offset=2, limit=99) == "[lines 2-3 of 3]\nb\nc"
    assert await _read(server, git_vault, "Empty.md", offset=1) == "[lines 1-1 of 1]\n"
    for bad in ({"offset": 4}, {"offset": 0}, {"offset": -1}, {"limit": 0}):
        with pytest.raises(ToolError, match="bad_range"):
            await _read(server, git_vault, "N.md", **bad)


async def test_a_part_starts_at_the_line_search_reports(server, git_vault):
    (git_vault / "Sep.md").write_bytes("one\r\ntwo\u2028still\rtwo\r\nred fox\r\n".encode())
    async with Client(server) as c:
        hits = (await c.call_tool("search", {"vault": git_vault.name, "query": "fox red"})).structured_content["result"]
    text = await _read(server, git_vault, "Sep.md", offset=hits[0]["line"], limit=1)
    assert text == "[lines 3-3 of 3]\nred fox"


async def test_a_range_does_not_open_a_path_that_is_closed(server, git_vault):
    for path in (".raw/dump.md", "../x.md", ".git/config"):
        with pytest.raises(ToolError):
            await _read(server, git_vault, path, offset=1)
