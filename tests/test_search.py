import ast
import os
import subprocess
import sys

import pytest

from gateway import links, tags
from gateway.search import _vault_path, ripgrep, search_notes


def test_literal_search_and_raw_excluded(git_vault):
    assert ripgrep(git_vault, "find-me-raw", regex=False, limit=10) == []  # .raw/ excluded
    hits = ripgrep(git_vault, "Beta", regex=False, limit=10)
    assert any(h["file"] == "Alpha.md" for h in hits)


def test_regex_search(git_vault):
    hits = ripgrep(git_vault, r"#[a-z-]+-tag", regex=True, limit=10)
    assert any("inline-tag" in h["text"] for h in hits)


def test_backlinks_case_insensitive_and_self_excluded(git_vault):
    files = {h["file"] for h in links.backlinks(git_vault, "Beta")}
    assert "Alpha.md" in files       # finds [[Beta]], [[beta#h]], ![[Beta]]
    assert "Beta.md" not in files    # a note is not its own backlink


def test_list_tags_counts_inline(git_vault):
    assert "inline-tag" in {t["tag"] for t in tags.list_tags(git_vault)}


def test_search_survives_a_non_utf8_note(git_vault):
    # rg reports a non-UTF-8 line as base64 "bytes" instead of "text".
    (git_vault / "Latin.md").write_bytes(b"caf\xe9 find-me-latin\n")
    hits = ripgrep(git_vault, "find-me-latin", regex=False, limit=10)
    assert [h["file"] for h in hits] == ["Latin.md"]
    assert "find-me-latin" in hits[0]["text"]


def test_list_tags_counts_past_the_search_ceiling(git_vault):
    # ripgrep's client-facing 1000-match ceiling must not silently undercount an aggregate.
    (git_vault / "Many.md").write_text("#bulk-tag line\n" * 1200)
    counts = {t["tag"]: t["count"] for t in tags.list_tags(git_vault)}
    assert counts["bulk-tag"] == 1200


def test_rg_text_never_names_a_file_it_cannot_name_exactly():
    from gateway.search import _rg_text
    import base64
    utf8 = {"text": "notes/a.md"}
    latin = {"bytes": base64.b64encode(b"notes/caf\xe9.md").decode()}
    assert _rg_text(utf8, exact=True) == "notes/a.md"
    assert _rg_text(latin, exact=True) is None          # a path must round-trip exactly
    assert "�" in _rg_text(latin)                  # display text may be lossy


def _rows(root, query, **kw):
    return [(h["file"], h["line"]) for h in search_notes(root, query, **kw)]


def test_words_match_in_any_order_and_case(git_vault):
    (git_vault / "Plan.md").write_text("# Plan\nsend a booking reminder by mail\n")
    assert _rows(git_vault, "booking reminder") == [("Plan.md", 2)]
    assert _rows(git_vault, "Reminder BOOKING") == [("Plan.md", 2)]
    assert _rows(git_vault, "reminder  mail   send") == [("Plan.md", 2)]


def test_words_with_polish_letters(git_vault):
    (git_vault / "Wizyta.md").write_text("Właściciel dostaje ŻÓŁTĄ książeczkę źrebięcia\n", encoding="utf-8")
    assert _rows(git_vault, "żółtą właściciel") == [("Wizyta.md", 1)]
    assert _rows(git_vault, "ŹREBIĘCIA książeczkę") == [("Wizyta.md", 1)]
    assert _rows(git_vault, "książeczkę") == [("Wizyta.md", 1)]


def test_phrase_then_line_then_note_and_the_log_last(git_vault):
    (git_vault / "A.md").write_text("blue\nsome green\n")               # different lines
    (git_vault / "B.md").write_text("green then blue\n")                 # same line
    (git_vault / "C.md").write_text("x\nblue green\n")                   # exact phrase
    (git_vault / "log.md").write_text("blue green\n")
    (git_vault / "hot.ann.md").write_text("blue green\n")
    (git_vault / "Login.md").write_text("blue green\n")                  # not a log
    want = [("C.md", 2), ("Login.md", 1), ("B.md", 1), ("A.md", 1), ("hot.ann.md", 1), ("log.md", 1)]
    assert _rows(git_vault, "blue green") == want
    assert _rows(git_vault, "blue green", limit=5) == want[:5]
    assert [f for f, _ in _rows(git_vault, "green")][-2:] == ["hot.ann.md", "log.md"]
    assert [f for f, _ in _rows(git_vault, "gre+n", regex=True)][-2:] == ["hot.ann.md", "log.md"]


def test_a_rare_word_after_many_lines_with_the_common_one(git_vault):
    (git_vault / "Long.md").write_text("plan\n" * 500 + "kwota\n")
    assert _rows(git_vault, "plan kwota", limit=3) == [("Long.md", 1)]


def test_no_match_empty_query_and_metacharacters(git_vault):
    (git_vault / "Code.md").write_text("call foo (bar and a.b c\n-x --files here\n")
    assert _rows(git_vault, "nothing-like-this here") == []
    assert _rows(git_vault, "nothing-like-this") == []
    assert _rows(git_vault, "nothing.like+this", regex=True) == []
    assert len(_rows(git_vault, "", limit=2)) == 2
    assert _rows(git_vault, "(bar foo") == [("Code.md", 1)]
    assert _rows(git_vault, "a.b c") == [("Code.md", 1)]
    assert _rows(git_vault, "--files -x") == [("Code.md", 2)]
    assert _rows(git_vault, "-x") == [("Code.md", 2)]


def test_a_single_word_keeps_smart_case_and_the_limit(git_vault):
    (git_vault / "Case.md").write_text("stripe\nStripe\n" * 5)
    assert len(_rows(git_vault, "stripe")) == 10
    assert len(_rows(git_vault, "Stripe")) == 5
    assert _rows(git_vault, "stripe", limit=3) == [("Case.md", 1), ("Case.md", 2), ("Case.md", 3)]


def test_long_lines_are_cut_around_every_word(git_vault):
    line = "a" * 900 + " needle " + "b" * 900 + " thread " + "c" * 900
    (git_vault / "Wide.md").write_text(line + "\n")
    for query, regex in (("thread needle", False), ("needle", False), ("n..dle", True)):
        text = search_notes(git_vault, query, regex=regex)[0]["text"]
        assert "needle" in text and len(text) < 330 and text.startswith("...") and text.endswith("...")
    assert "thread" in search_notes(git_vault, "thread needle")[0]["text"]
    (git_vault / "Wide.md").write_text(f"[[Beta]] {line}\n")
    assert all(len(h["text"]) < 330 for h in links.backlinks(git_vault, "Beta"))


def test_results_do_not_depend_on_the_number_of_files_per_run(git_vault, monkeypatch):
    for i in range(7):
        (git_vault / f"n{i}.md").write_text("common word\n")
    whole = _rows(git_vault, "common")
    monkeypatch.setattr("gateway.search._FILES_PER_RUN", 2)
    assert _rows(git_vault, "common") == whole and len(whole) == 7


def test_excluded_directories_stay_hidden_from_any_cwd(git_vault, monkeypatch):
    # rg anchors globs to its working directory, and a wrapper may add names at runtime.
    from gateway import vaults
    monkeypatch.setattr(vaults, "EXCLUDE_DIRS", vaults.EXCLUDE_DIRS)
    monkeypatch.chdir("/")
    for d in ("vendored", "deep/vendored"):
        (git_vault / d).mkdir(parents=True)
        (git_vault / d / "x.md").write_text("only-here twice [[Beta]] #only-tag\n")
    vaults.EXCLUDE_DIRS.add("vendored")
    try:
        assert _rows(git_vault, "only-here") == []
        assert _rows(git_vault, "twice only-here") == []
        assert "Alpha.md" in {h["file"] for h in links.backlinks(git_vault, "Beta")}
        assert not [h for h in links.backlinks(git_vault, "Beta") if "vendored" in h["file"]]
        assert "only-tag" not in {t["tag"] for t in tags.list_tags(git_vault)}
    finally:
        vaults.EXCLUDE_DIRS.discard("vendored")


def test_line_numbers_match_ripgrep_with_odd_separators(git_vault):
    (git_vault / "Sep.md").write_bytes("one\r\ntwo\u2028still\x0ctwo\rtwo\r\nred fox\r\n".encode())
    assert _rows(git_vault, "fox red") == _rows(git_vault, "fox") == [("Sep.md", 3)]


def test_list_tags_leaves_out_hex_colours(git_vault):
    (git_vault / "Css.md").write_text(
        "color: #fff; `#f06` and `#abcdef`, #d93025 #fafafa1 #e9e5e1 border #ccc\n"
        "work on #e2e and #add, #facade, #b52 #zdrowie #fff-list\n")
    got = {t["tag"] for t in tags.list_tags(git_vault)}
    assert got == {"inline-tag", "fafafa1", "e2e", "add", "facade", "b52", "zdrowie", "fff-list"}


def test_a_query_with_more_words_than_rg_probes_still_needs_all_of_them(git_vault):
    words = [f"word{i}" for i in range(12)]
    (git_vault / "All.md").write_text(" ".join(words) + "\n")
    (git_vault / "Most.md").write_text(" ".join(words[:-1]) + "\n")
    assert _rows(git_vault, " ".join(reversed(words))) == [("All.md", 1)]
    (git_vault / "Most.md").write_text("word0 word1\n" + "\n".join(words[:-1]) + "\n")
    assert _rows(git_vault, " ".join(reversed(words[:-1])))[-1] == ("Most.md", 1)


def test_a_missing_rg_is_reported(git_vault, monkeypatch):
    monkeypatch.setenv("PATH", "")
    for query in ("one", "one two"):
        with pytest.raises(RuntimeError, match="not installed"):
            search_notes(git_vault, query)


def test_a_cut_line_shows_the_place_a_regex_matched(git_vault):
    (git_vault / "Cat.md").write_text("concatenate żółć " + "x" * 800 + " cat here " + "y" * 800 + "\n", encoding="utf-8")
    text = search_notes(git_vault, r"\bcat\b", regex=True)[0]["text"]
    assert " cat here " in text and "concatenate" not in text


def test_repeated_words_and_outer_spaces(git_vault):
    (git_vault / "Bye.md").write_text("bye and bye\nBye bye\n")
    assert _rows(git_vault, "bye bye") == [("Bye.md", 2), ("Bye.md", 1)]
    assert _rows(git_vault, " and ") == [("Alpha.md", 6), ("Bye.md", 1)]


def test_hidden_notes_are_not_surfaced(git_vault):
    (git_vault / ".draft.md").write_text("only-hidden two #hidden-tag\n")
    (git_vault / "sub").mkdir()
    (git_vault / "sub" / ".in.md").write_text("only-hidden two\n")
    assert _rows(git_vault, "only-hidden") == _rows(git_vault, "two only-hidden") == []
    assert "hidden-tag" not in {t["tag"] for t in tags.list_tags(git_vault)}


def test_paths_from_a_windows_rg_become_vault_paths():
    assert _vault_path(".\\system\\Skrzynka.md", "\\") == "system/Skrzynka.md"
    assert _vault_path("./system/Skrzynka.md", "/") == "system/Skrzynka.md"


def test_paths_are_the_same_for_every_kind_of_query(git_vault):
    (git_vault / "system").mkdir()
    (git_vault / "system" / "Ops.md").write_text("restart the queue\n")
    for query, regex in (("restart queue", False), ("restart", False), ("rest.rt", True)):
        assert _rows(git_vault, query, regex=regex) == [("system/Ops.md", 1)]


def test_text_does_not_depend_on_the_system_encoding(git_vault):
    # Windows with a cp1250 locale; here an ASCII locale with Python's UTF-8 mode off.
    (git_vault / "Wizyta.md").write_text("termin: właściciel potwierdził\n", encoding="utf-8")
    code = ("import sys, pathlib; from gateway.search import search_notes; "
            "print(ascii([h['text'] for q, r in (('termin', False), ('term.n', True)) "
            "for h in search_notes(pathlib.Path(sys.argv[1]), q, regex=r)]))")
    env = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    out = subprocess.run([sys.executable, "-c", code, str(git_vault)], env=env,
                         capture_output=True, text=True, check=True).stdout
    assert ast.literal_eval(out) == ["termin: właściciel potwierdził"] * 2
