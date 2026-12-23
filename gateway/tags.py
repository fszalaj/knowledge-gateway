from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from .search import ripgrep

# Rust regex has no look-behind, so capture the preceding boundary instead.
_TAG = re.compile(r"(?:^|[^\w/])#([A-Za-z][\w/-]*)")
_HEX = re.compile(r"(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
# What stands right before a colour in CSS, code or an attribute.
_COLOUR_CONTEXT = set("`'\":=(")


def _is_colour(tag: str, line: str, at: int) -> bool:
    """Whether the #tag starting at `at` is a hex colour. A short tag such as #e2e or #add
    has the same shape, so it counts as a colour only where a colour would be written, or
    when it repeats one letter (#fff). Six or eight hex characters with a digit are always
    a colour; without one (#facade) they need the context too."""
    if not _HEX.fullmatch(tag):
        return False
    if len(set(tag.lower())) == 1 or (len(tag) >= 6 and any(c.isdigit() for c in tag)):
        return True
    before = line[:at].rstrip(" ")
    return bool(before) and before[-1] in _COLOUR_CONTEXT


def list_tags(root: Path, *, limit: int = 50_000) -> list[dict]:
    """Inline #tags with occurrence counts. Frontmatter `tags:` is a follow-up.

    `limit` is the ceiling on tagged LINES scanned, not on tags returned. It is far above
    any real vault rather than exact: counting every line without a bound would let one
    pathological file hold the whole scan in memory."""
    # max_limit too: counting is an aggregate, so ripgrep's client-facing 1000-match
    # ceiling would silently undercount tags (and drop rare ones) in a large vault.
    hits = ripgrep(root, r"(^|[^\w/])#[A-Za-z][\w/-]*", regex=True, limit=limit,
                   max_limit=limit)
    counter: Counter[str] = Counter()
    for h in hits:
        for m in _TAG.finditer(h["text"]):
            if not _is_colour(m.group(1), h["text"], m.start(1) - 1):
                counter[m.group(1)] += 1
    return [{"tag": tag, "count": count} for tag, count in counter.most_common()]
