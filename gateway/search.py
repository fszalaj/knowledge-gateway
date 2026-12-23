from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .vaults import EXCLUDE_DIRS

MAX_RESULTS = 1000
MAX_TEXT = 300  # characters of a matching line returned by the search and backlinks tools
_MAX_PROBES = 6  # words looked up with rg before the matching notes are scanned
_FILES_PER_RUN = 60  # keeps the rg command line below the Windows limit of 32,767 characters
# Running records (log.md, log-2026.md, hot.md, hot.<name>.md) repeat what the durable
# pages say, so search lists them after those pages.
_RUNNING_RECORD = re.compile(r"(log|hot)([-._ ]?\d{4}.*|\..+)?\.md", re.IGNORECASE)


def _exclude_globs() -> list[str]:
    """Derived from the single exclusion source on every call, so search never surfaces a
    directory that list_notes hides, including names added to EXCLUDE_DIRS at runtime.
    The globs are relative to rg's working directory: always run rg with cwd=<vault>."""
    out = ["--glob", "!.*"]  # hidden files too: an explicit *.md glob would let them in
    for d in sorted(EXCLUDE_DIRS):
        out += ["--glob", f"!**/{d}/**"]
    return out


def _rg_text(field: dict, *, exact: bool = False) -> str | None:
    """rg reports UTF-8 as {"text": ...} and anything else as base64 {"bytes": ...}; one
    latin-1 note must not make search, backlinks and list_tags fail with a KeyError.

    A filename has to name the file back exactly, so `exact` callers get None rather than
    a lossy replacement path that could point at a different note. Line text is display
    only, so there the replacement character is the better answer."""
    if "text" in field:
        return field["text"]
    raw = base64.b64decode(field.get("bytes", ""))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None if exact else raw.decode("utf-8", "replace")


def ripgrep(
    root: Path,
    pattern: str,
    *,
    regex: bool = False,
    limit: int = 50,
    max_limit: int = 1000,
    timeout: float = 20,
    ignore_case: bool = False,
    files: list[str] | None = None,
    short: bool = False,
) -> list[dict]:
    """Matching lines as {file, line, text}. With `files` (vault-relative) only those are
    read, one after another, so the results keep that order. `short` clips long lines."""
    limit = max(1, min(limit, max_limit))
    # -i forces case-insensitive (used for wikilink/tag matching, which Obsidian
    # treats case-insensitively); -S (smart case) stays the default for free-text search.
    cmd = ["rg", "--json", "-i" if ignore_case else "-S"]
    if not regex:
        cmd.append("--fixed-strings")
    # Notes only - never surface non-markdown files; -m bounds per-file output. The
    # exclusions come last because the last matching glob wins.
    cmd += ["--glob", "*.md", *_exclude_globs(), "-m", str(limit)]
    if files is not None:
        cmd += ["--threads", "1"]
    cmd += ["--", pattern, *(["."] if files is None else [f"./{f}" for f in files])]

    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=root,
            # rg writes UTF-8 whatever the locale is, and Windows would decode it as cp125x.
            text=True, encoding="utf-8", errors="replace",
        )
    except FileNotFoundError as exc:
        raise RuntimeError("ripgrep (rg) is not installed") from exc

    # Stream rg's output and stop as soon as we have `limit` matches, terminating
    # rg so a broad query can't keep scanning (and buffering) the whole vault.
    results: list[dict] = []
    deadline = time.monotonic() + timeout
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            if time.monotonic() > deadline:
                break
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if evt.get("type") != "match":
                continue
            data = evt["data"]
            path_text = _rg_text(data["path"], exact=True)
            if path_text is None:  # a filename we cannot name back exactly
                continue
            abs_path = (root / path_text).resolve()
            try:
                rel = abs_path.relative_to(root).as_posix()
            except ValueError:
                rel = path_text
            raw = _rg_text(data["lines"])  # display: never None
            text = raw.rstrip("\r\n")
            if short:
                # rg reports byte offsets, which are exact only in a line that is UTF-8.
                line = raw.encode("utf-8", "surrogatepass")
                text = clip(text, [(len(line[:m["start"]].decode("utf-8", "ignore")),
                                    len(_rg_text(m["match"]))) for m in data["submatches"][:3]])
            results.append({"file": rel, "line": data["line_number"], "text": text})
            if len(results) >= limit:
                break
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        stderr = proc.stderr.read() if proc.stderr else ""
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()

    # Surface an error only when rg failed outright AND produced nothing. An
    # early terminate (we already had enough) exits via signal (negative rc),
    # which is expected, not a failure. rc 1 = "no matches", also fine.
    rc = proc.returncode
    if not results and rc is not None and rc > 1:
        msg = (stderr.strip() or f"rg failed ({rc})").replace(str(root), "<vault>")
        raise RuntimeError(msg)
    return results


def _vault_path(name: str, sep: str = os.sep) -> str:
    """A path rg printed for the search root ".", as a vault-relative path with "/"."""
    return name.replace(sep, "/").removeprefix("./")


def _files_with(root: Path, pattern: str, *, regex: bool, ignore_case: bool,
                timeout: float) -> set[str]:
    """Vault-relative notes with at least one match. rg stops reading a file at its first
    match, so this stays cheap for a word that is on every line."""
    cmd = ["rg", "--files-with-matches", "--null", "-i" if ignore_case else "-S"]
    if not regex:
        cmd.append("--fixed-strings")
    cmd += ["--glob", "*.md", *_exclude_globs(), "--", pattern, "."]
    try:
        proc = subprocess.run(cmd, capture_output=True, cwd=root, timeout=max(timeout, 0.1))
    except FileNotFoundError as exc:
        raise RuntimeError("ripgrep (rg) is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("search timed out") from exc
    if not proc.stdout and proc.returncode > 1:
        msg = proc.stderr.decode("utf-8", "replace").strip() or f"rg failed ({proc.returncode})"
        raise RuntimeError(msg.replace(str(root), "<vault>"))
    out: set[str] = set()
    for raw in proc.stdout.split(b"\0"):
        try:
            name = raw.decode("utf-8")
        except UnicodeDecodeError:  # a filename we cannot name back exactly
            continue
        if name:
            out.add(_vault_path(name))
    return out


def _durable_first(rel: str) -> tuple[bool, str]:
    return _RUNNING_RECORD.fullmatch(rel.rsplit("/", 1)[-1]) is not None, rel


def _places(folded: str, terms: list[str]) -> list[tuple[int, int]]:
    """(position, length) of the first occurrence of each term in a lower-cased line."""
    return [(at, len(t)) for t in terms if (at := folded.find(t)) >= 0]


def clip(text: str, places: list[tuple[int, int]], *, width: int = MAX_TEXT) -> str:
    """A long line cut to windows around the given (position, length) places, with "..."
    marking every cut. A line within `width` is returned as it is."""
    if len(text) <= width:
        return text
    found = sorted(set(places)) or [(0, 0)]
    room = width // len(found)
    spans: list[list[int]] = []
    for at, size in found:
        start = max(0, at - max(0, room - size) // 2)
        end = min(len(text), start + room)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    body = " ... ".join(text[a:b].strip() for a, b in spans)
    return ("... " if spans[0][0] else "") + body + (" ..." if spans[-1][1] < len(text) else "")


def note_lines(path: Path) -> Iterator[str]:
    """Lines of a note split on \\n only, so the numbers match those ripgrep reports."""
    with path.open(encoding="utf-8", errors="replace", newline="\n") as fh:
        for line in fh:
            yield line.rstrip("\r\n")


def _search_words(root: Path, words: list[str], phrase: str, limit: int, deadline: float) -> list[dict]:
    # The longest words narrow the vault down best; the scan below checks every word anyway.
    probes = sorted(words, key=len, reverse=True)[:_MAX_PROBES]
    with ThreadPoolExecutor(len(probes)) as pool:
        found = pool.map(lambda w: _files_with(root, w, regex=False, ignore_case=True,
                                               timeout=deadline - time.monotonic()), probes)
        files = set.intersection(*found)
    low = [w.lower() for w in words]
    phrase = phrase.lower()
    durable: tuple[list[dict], ...] = ([], [], [])  # phrase lines, all-word lines, notes
    running: tuple[list[dict], ...] = ([], [], [])
    for rel in sorted(files, key=_durable_first):
        is_running = _durable_first(rel)[0]
        # Files come durable first, then by path, so past these points nothing can enter
        # the answer any more.
        if (len(durable[0]) >= limit or time.monotonic() > deadline
                or (is_running and sum(map(len, durable)) >= limit)):
            break
        exact, same_line, same_note = running if is_running else durable
        try:
            lines = list(note_lines(root / rel))
        except OSError:  # deleted or unreadable since rg listed it
            continue
        folded = [line.lower() for line in lines]
        holds = [{i for i, line in enumerate(folded) if w in line} for w in low]
        if not all(holds):
            continue
        every = sorted(set.intersection(*holds))
        for i in every:
            is_phrase = phrase in folded[i]
            rows = exact if is_phrase else same_line
            if len(rows) < limit:
                rows.append({"file": rel, "line": i + 1,
                             "text": clip(lines[i], _places(folded[i], [phrase] if is_phrase else low))})
        if not every and len(same_note) < limit:
            count = Counter(i for hit in holds for i in hit)
            best = min(count, key=lambda i: (-count[i], i))  # most words, then first
            same_note.append({"file": rel, "line": best + 1, "text": clip(lines[best], _places(folded[best], low))})
    return [row for rows in (*durable, *running) for row in rows][:limit]


def search_notes(root: Path, query: str, *, regex: bool = False, limit: int = 50,
                 timeout: int = 20) -> list[dict]:
    """Search for the `search` tool. A regex or a single word is one ripgrep pattern. Several
    words match in any order and in any letter case: lines with the exact phrase first, then
    lines with every word, then notes that hold every word on different lines. Durable
    notes always come before running records; equal rows sort by path."""
    limit = max(1, min(limit, MAX_RESULTS))
    deadline = time.monotonic() + timeout
    words = list(dict.fromkeys(query.split()))
    if not regex and words:
        phrase = " ".join(query.split())
        if len(words) > 1 or phrase != words[0]:
            return _search_words(root, words, phrase, limit, deadline)
        query = phrase
    files = sorted(_files_with(root, query, regex=regex, ignore_case=False, timeout=timeout),
                   key=_durable_first)
    results: list[dict] = []
    for i in range(0, len(files), _FILES_PER_RUN):
        left = deadline - time.monotonic()
        if len(results) >= limit or left <= 0:
            break
        results += ripgrep(root, query, regex=regex, limit=limit - len(results),
                           timeout=left, files=files[i:i + _FILES_PER_RUN], short=True)
    return results
