r"""Tests for `scripts/check_backlog.py`, the structural check on the three backlog files.

Copied from the backlog standard's `scripts/test_check_backlog.py` at 4917934, the same commit as
the script, with five changes. The script path points at `scripts/`, and the module skips in an
unpacked sdist, which leaves `scripts/` out. `run_script` never changes the working directory,
since this suite fails any test that does: the two runs that need a directory of their own start
a process, and `--help` runs in process instead, to stay inside the suite's launch ratchet. The
process runner, and the cp1252 test's stderr check, decode with `errors="replace"`, as the suite
asks of every captured child. The
sample backlog IDs use this repo's `GM` prefix. Each sample tracker ID or e-mail address is
spelled with an escape (`\x2d`, `\x40`), and in a comment with a space, so the public-readiness
scan, which reads this file as text, does not take it for a real one.
"""

import importlib.util
import io
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_backlog.py"
pytestmark = pytest.mark.skipif(
    not SCRIPT.is_file(), reason="scripts/ is not in the sdist, so there is nothing to load"
)
HEAD = "| # | Item | Who | Description | Next step | Done when |\n|---|---|---|---|---|---|\n"
BLOCKED = (
    "| # | Item | Who | Description | Next step | Done when | Since |\n"
    "|---|---|---|---|---|---|---|\n"
)
MARKER = "<!-- backlog-format: 4 -->\n"
ARCHIVE_HEAD = (
    "| # | Closed | Item | What wrapped up | Shipped in | Release |\n|---|---|---|---|---|---|\n"
)
ARCHIVE = (
    MARKER + ARCHIVE_HEAD + '| <a id="gm-1"></a>GM-1 | 2026-01-01 | done | d | #1 | Unreleased |\n'
)
ROW_TWO = "| GM-2 | a | agent | d | n | `run.py` works |\n"
ROW_NINE = "| GM-9 | b | agent | d | n | ok |\n"
COMMENT_FINDING = "holds a table row"
FEATURE_HEAD = "| Feature | Outcome | Done when | Rows |\n|---|---|---|---|\n"
FEATURE_ONE = (
    "| Search | A visitor finds a page by typing a word | Typing a word lists pages "
    "| GM-2, GM-3 |\n"
)


def backlog(next_id="GM-3", ready="", blocked="", extra="", features="", on_hold=None, needs=""):
    text = (
        MARKER + f"Next ID: {next_id}\n\n{needs}{features}## In progress\n\n{HEAD}\n## Blocked\n\n"
        f"{BLOCKED}{blocked}\n"
        f"## Ready to build\n\n{HEAD}{ready}\n## Needs definition\n\n{HEAD}{extra}"
    )
    return text if on_hold is None else text + "\n## On hold\n\n" + on_hold


def write_files(tmp_path, text, archive=ARCHIVE, notes=MARKER + "# p notes\n"):
    (tmp_path / "p-backlog.md").write_text(text, encoding="utf-8")
    (tmp_path / "p-archive.md").write_text(archive, encoding="utf-8")
    (tmp_path / "p-notes.md").write_text(notes, encoding="utf-8")


_SCRIPT_MODULE = []


def _script_module():
    """The script, loaded once. It keeps no state between calls: no cache, no global."""
    if not _SCRIPT_MODULE:
        spec = importlib.util.spec_from_file_location("check_backlog_in_process", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SCRIPT_MODULE.append(mod)
    return _SCRIPT_MODULE[0]


def _private_free_env(env):
    # The caller's private-file variable never leaks in; a test that wants it passes it in `env`.
    base = {k: v for k, v in os.environ.items() if k != "CHECK_BACKLOG_PRIVATE_FILE"}
    return {**base, **(env or {})}


def run_script(*args, env=None):
    """Run the script's `main` in this process, as the command line would.

    Returns (exit code, stdout). Stdout and stderr are separate byte streams that the script
    may reconfigure; the environment, argv and the standard streams are put back
    afterwards, and an exception the script does not catch reaches the test, which then fails.
    A real process is `run_process`.
    """
    main = _script_module().main
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="\n", write_through=True)
    err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", newline="\n", write_through=True)
    saved = (sys.stdin, sys.stdout, sys.stderr, sys.argv, dict(os.environ))
    wanted_env = _private_free_env(env)  # read before the environment is cleared
    try:
        sys.stdin, sys.stdout, sys.stderr = io.StringIO(""), out, err
        sys.argv = [str(SCRIPT), *map(str, args)]
        os.environ.clear()
        os.environ.update(wanted_env)
        try:
            code = main(sys.argv)
        except SystemExit as exit_:
            code = exit_.code
            if code is None:
                code = 0
            elif not isinstance(code, int):
                print(code, file=sys.stderr)
                code = 1
    finally:
        sys.stdin, sys.stdout, sys.stderr, sys.argv, env_before = saved
        os.environ.clear()
        os.environ.update(env_before)
    return code, out.buffer.getvalue().decode("utf-8")


def run_process(*args, env=None, cwd=None):
    """Run the script as a real command-line process; returns (exit code, stdout)."""
    r = subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_private_free_env(env),
        cwd=cwd,
    )
    return r.returncode, r.stdout


def run(tmp_path, text, archive=ARCHIVE, notes=MARKER + "# p notes\n"):
    write_files(tmp_path, text, archive, notes)
    return run_script("p", "GM", tmp_path)


def findings(out):
    """The finding lines of a run: everything except the closing summary line."""
    return out.strip().split("\n")[:-1]


def assert_only(code, out, message):
    """The run failed with exactly one finding, and it contains `message`.

    Counting the findings is what keeps a test honest: if another check also fails, the test
    could pass without ever proving its own rule.
    """
    assert code == 1, out
    assert len(findings(out)) == 1, out
    assert message in findings(out)[0], out


def test_clean(tmp_path):
    assert run(tmp_path, backlog(ready=ROW_TWO))[0] == 0


def test_missing_file(tmp_path):
    assert run(tmp_path, backlog(ready=ROW_TWO))[0] == 0
    (tmp_path / "p-notes.md").unlink()
    code, out = run_script("p", "GM", tmp_path)
    assert code == 2 and "missing:" in out and "p-notes.md" in out


def test_gap_in_sequence(tmp_path):
    ready = "| GM-3 | a | agent | d | n | `run.py` ok |\n"
    code, out = run(tmp_path, backlog(next_id="GM-4", ready=ready))
    assert_only(code, out, "IDs missing from both backlog and archive: [2]")


def test_low_next_id(tmp_path):
    code, out = run(tmp_path, backlog(next_id="GM-2", ready=ROW_TWO))
    assert_only(code, out, "Next ID 2 is not above the highest ID 2")


def test_next_lines_disagree(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO) + "\nNext ID: GM-9\n")
    assert_only(code, out, "'Next ID' lines disagree")


def test_blocks_without_blocked_by(tmp_path):
    ready = (
        "| GM-2 | a | agent | Blocks GM-3 | n | `run.py` ok |\n| GM-3 | b | agent | d | n | ok |\n"
    )
    code, out = run(tmp_path, backlog(next_id="GM-4", ready=ready))
    assert_only(code, out, "GM-2 says it blocks GM-3, which has no matching 'Blocked by GM-2'")


def test_blocks_with_blocked_by(tmp_path):
    ready = (
        "| GM-2 | a | agent | Blocks GM-3 | n | `run.py` ok |\n"
        "| GM-3 | b | agent | Blocked by GM-2 | n | ok |\n"
    )
    assert run(tmp_path, backlog(next_id="GM-4", ready=ready))[0] == 0


def test_active_row_without_check(tmp_path):
    code, out = run(tmp_path, backlog(ready="| GM-2 | a | agent | `run.py` | n |  |\n"))
    assert_only(code, out, "GM-2 in Ready to build has no Done when")


def test_renamed_column(tmp_path):
    text = backlog(ready=ROW_TWO).replace("Who", "Owner", 1)
    code, out = run(tmp_path, text)
    assert_only(code, out, "has columns")
    assert "Owner" in out


def test_importable_without_running(tmp_path):
    spec = importlib.util.spec_from_file_location("check_backlog", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # must not run or exit
    assert mod.main(["x", "p", "GM", str(tmp_path)]) == 2  # no files: fails closed


def test_usage_message():
    code, out = run_script()
    assert code == 2 and "usage: check_backlog.py <project> <PREFIX> [root]" in out


def test_bad_prefix_is_rejected_for_the_prefix(tmp_path):
    # Valid files first, so the prefix is the only thing wrong. Otherwise exit 2 could come
    # from the missing files and the test would pass for the wrong reason.
    write_files(tmp_path, backlog(ready=ROW_TWO))
    assert run_script("p", "GM", tmp_path)[0] == 0
    for bad in ("x-1", "X", "ABCD", "xy"):
        code, out = run_script("p", bad, tmp_path)
        assert code == 2 and "prefix must be two or three capital letters" in out
        assert "missing:" not in out


def test_comment_touching_a_table_row(tmp_path):
    # Marked as a sample, so touching the table is the only fault.
    touching = backlog(ready=ROW_TWO + f"<!-- sample\n{ROW_NINE}-->\n")
    code, out = run(tmp_path, touching)
    assert_only(code, out, COMMENT_FINDING)


def test_comment_beside_a_table_is_fine(tmp_path):
    ok = backlog(ready=ROW_TWO + f"\n<!-- sample\n\n{ROW_NINE}\n-->\n")
    assert run(tmp_path, ok)[0] == 0


def test_unmarked_comment_with_a_row_is_a_finding(tmp_path):
    unmarked = backlog(ready=ROW_TWO + f"\n<!-- note\n\n{ROW_NINE}\n-->\n")
    code, out = run(tmp_path, unmarked)
    assert_only(code, out, COMMENT_FINDING)


def test_sample_word_on_the_next_line_is_not_a_marker(tmp_path):
    # A plain `<!--` followed by a line that starts "Sample" is not marked: the marker must be
    # on the opening line, so `\s*` crossing the newline would wrongly accept this.
    plain = backlog(ready=ROW_TWO + f"\n<!--\nSample note\n\n{ROW_NINE}\n-->\n")
    code, out = run(tmp_path, plain)
    assert_only(code, out, COMMENT_FINDING)


def test_marker_may_follow_spaces_or_tabs_on_the_same_line(tmp_path):
    ok = backlog(ready=ROW_TWO + f"\n<!--\tsample\n\n{ROW_NINE}\n-->\n")
    assert run(tmp_path, ok)[0] == 0


def test_comment_finding_does_not_hide_other_problems(tmp_path):
    stray = f"<!-- stray\n{ROW_NINE}-->\n"
    code, out = run(tmp_path, backlog(next_id="GM-2", ready=ROW_TWO + stray))
    assert code == 1 and len(findings(out)) == 2  # the comment, and the Next ID, both reported
    assert COMMENT_FINDING in out and "Next ID 2 is not above the highest ID 2" in out


SECTIONS = ["In progress", "Blocked", "Ready to build", "Needs definition"]


def drop_section(text, name):
    return re.sub(rf"^## {name}\n.*?(?=^## |\Z)", "", text, flags=re.M | re.S)


@pytest.mark.parametrize("name", SECTIONS)
def test_renamed_required_section_is_a_finding(tmp_path, name):
    text = backlog(next_id="GM-2").replace(f"## {name}\n", f"## {name} (renamed)\n")
    code, out = run(tmp_path, text)
    # Renaming a section also leaves its table outside every open section: two findings.
    assert code == 1
    first, second = findings(out)
    assert first == f"required section '{name}' is missing or renamed"
    assert second.startswith(f"a table in section '{name} (renamed)' is outside the open sections")


@pytest.mark.parametrize("name", SECTIONS)
def test_removed_required_section_is_a_finding(tmp_path, name):
    text = drop_section(backlog(next_id="GM-2"), name)
    assert f"## {name}\n" not in text
    code, out = run(tmp_path, text)
    assert_only(code, out, f"required section '{name}' is missing or renamed")


# Fail-closed structure checks: a missing, renamed or misshapen part must fail, never be skipped.

BLOCKED_ROW = "| GM-2 | b | agent | d | Waiting on: x | ok | 2026-01-02 |\n"


def ready_header(lines):
    """Replace the Ready to build table's header and separator with `lines`."""
    return backlog(ready=ROW_TWO).replace(
        "## Ready to build\n\n" + HEAD, "## Ready to build\n\n" + lines
    )


def test_blocked_row_with_since_is_clean(tmp_path):
    assert run(tmp_path, backlog(blocked=BLOCKED_ROW))[0] == 0


def test_escaped_pipe_in_a_cell_is_not_an_extra_column(tmp_path):
    ready = "| GM-2 | a | agent | uses a \\| pipe | n | `run.py` ok |\n"
    code, out = run(tmp_path, backlog(ready=ready))
    assert code == 0, out


def test_short_row_in_ready_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready="| GM-2 | a | agent | d | n |\n"))
    assert_only(code, out, "GM-2 in Ready to build has 5 cells, its header has 6")


def test_long_row_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready="| GM-2 | a | agent | d | n | ok | extra |\n"))
    assert_only(code, out, "GM-2 in Ready to build has 7 cells, its header has 6")


def test_short_row_in_blocked_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(blocked="| GM-2 | b | agent | d | n |  |\n"))
    assert_only(code, out, "GM-2 in Blocked has 6 cells, its header has 7")


@pytest.mark.parametrize("since", ["", "soon", "2026-13-01"])
def test_blocked_row_without_since_is_a_finding(tmp_path, since):
    code, out = run(tmp_path, backlog(blocked=BLOCKED_ROW.replace("2026-01-02", since)))
    assert_only(code, out, "GM-2 in Blocked has no Since date (YYYY-MM-DD)")


def test_done_when_is_found_by_header_name(tmp_path):
    # Swap the last two columns in every open table: the check must follow the header.
    text = backlog(ready="| GM-2 | a | agent | d |  | n |\n")
    text = text.replace("| Next step | Done when |", "| Done when | Next step |")
    code, out = run(tmp_path, text)
    # Each of the four swapped headers is a finding too; the row's own finding proves the lookup.
    assert code == 1 and "GM-2 in Ready to build has no Done when" in findings(out)
    assert len(findings(out)) == 5
    assert sum("has columns" in f for f in findings(out)) == 4


def test_header_renamed_in_every_table_is_a_finding(tmp_path):
    text = backlog(ready=ROW_TWO).replace("Done when", "Done")
    code, out = run(tmp_path, text)
    assert code == 1 and len(findings(out)) == 4  # one per table
    assert all("has columns" in f and "'Done'" in f for f in findings(out))


@pytest.mark.parametrize("bad", ["GM2", "ZZ\x2d2", "GM-02", "GM-0", "see GM-2"])
def test_row_without_a_valid_id_is_a_finding(tmp_path, bad):
    code, out = run(tmp_path, backlog(ready=ROW_TWO + ROW_NINE.replace("GM-9", bad)))
    assert_only(code, out, f"a row in Ready to build has no valid ID: {bad!r}")


def test_row_without_an_id_is_a_finding(tmp_path):
    row = "| | real work | agent | d | n | ok |\n"
    code, out = run(tmp_path, backlog(ready=ROW_TWO + row))
    assert_only(code, out, "a row in Ready to build has no valid ID: ''")


def test_placeholder_rows_are_allowed_only_where_the_template_puts_them(tmp_path):
    placeholder = "| | Nothing blocked | | | Waiting on: ... | | YYYY-MM-DD |\n"
    assert run(tmp_path, backlog(ready=ROW_TWO, blocked=placeholder))[0] == 0
    moved = backlog(ready=ROW_TWO + "| | Nothing blocked | | | | |\n")
    code, out = run(tmp_path, moved)
    assert_only(code, out, "a row in Ready to build has no valid ID: ''")


def test_short_separator_row_is_a_finding(tmp_path):
    code, out = run(tmp_path, ready_header(HEAD.splitlines()[0] + "\n|---|---|\n"))
    assert_only(code, out, "separator row has 2 cells, its header has 6")


def test_missing_separator_row_is_a_finding(tmp_path):
    code, out = run(tmp_path, ready_header(HEAD.splitlines()[0] + "\n"))
    assert_only(code, out, "has no separator row under its header")


def test_duplicate_section_is_a_finding(tmp_path):
    text = backlog(ready=ROW_TWO) + "\n## Ready to build\n"  # a heading with no table
    code, out = run(tmp_path, text)
    assert_only(code, out, "section 'Ready to build' appears 2 times")


def test_required_section_without_a_table_is_a_finding(tmp_path):
    text = backlog(ready=ROW_TWO).replace("## Needs definition\n\n" + HEAD, "## Needs definition\n")
    code, out = run(tmp_path, text)
    assert_only(code, out, "section 'Needs definition' has 0 tables, expected 1")


def test_second_table_in_a_section_is_a_finding(tmp_path):
    second = f"\n{HEAD}| GM-3 | b | agent | d | n | ok |\n"
    code, out = run(tmp_path, backlog(next_id="GM-4", ready=ROW_TWO + second))
    assert_only(code, out, "section 'Ready to build' has 2 tables, expected 1")


def test_table_after_the_open_sections_is_a_finding(tmp_path):
    late = f"\n## Done\n\n{HEAD}| GM-3 | x | a | S | d | n | ok |\n"  # rows here don't count
    code, out = run(tmp_path, backlog(next_id="GM-3", ready=ROW_TWO) + late)
    assert_only(code, out, "a table in section 'Done' is outside the open sections")


def test_table_before_the_first_section_is_a_finding(tmp_path):
    early = "| GM-3 | x |\n|---|---|\n\n" + backlog(next_id="GM-3", ready=ROW_TWO)
    code, out = run(tmp_path, early)
    assert_only(code, out, "a table before the first section is outside the open sections")


def test_indented_table_line_is_a_finding(tmp_path):
    indented = "  | GM-3 | b | a | d | n | ok |\n"
    code, out = run(tmp_path, backlog(next_id="GM-4", ready=ROW_TWO + indented))
    assert_only(code, out, "starts with spaces before its '|'")


def test_line_continuing_a_table_is_a_finding(tmp_path):
    bare = "GM-3 | b | a | d | n |\n"  # not a row, so Next ID stays one above GM-2
    code, out = run(tmp_path, backlog(next_id="GM-3", ready=ROW_TWO + bare))
    assert_only(code, out, "continues the table above it without a blank line")


@pytest.mark.parametrize(
    "bad",
    [
        "Next ID: ZZ\x2d9",
        "Next ID GM-9",
        "next id: GM-9",
        "Next ID: GM-09",
        "Next ID: GM-0",
        "**Next ID:** GM-9",
        "Next-ID: GM-9",
    ],
)
def test_malformed_next_id_line_is_a_finding(tmp_path, bad):
    code, out = run(tmp_path, backlog(ready=ROW_TWO) + f"\n{bad}\n")
    assert_only(code, out, f"malformed Next ID line: {bad!r}")


def test_unclosed_comment_is_a_finding(tmp_path):
    text = backlog(ready=ROW_TWO).replace("## Needs definition", "<!-- note\n\n## Needs definition")
    code, out = run(tmp_path, text)
    assert_only(code, out, "p-backlog.md: the HTML comment at line")
    assert "never closes" in out


@pytest.mark.parametrize("kind", ["backlog", "archive", "notes"])
def test_empty_file_is_a_finding(tmp_path, kind):
    files = {"text": backlog(ready=ROW_TWO), "archive": ARCHIVE, "notes": MARKER + "# p notes\n"}
    files["text" if kind == "backlog" else kind] = " \n"
    code, out = run(tmp_path, **files)
    # An empty file also lacks everything the other checks look for, so more findings follow.
    extra = {"backlog": 6, "archive": 3, "notes": 1}[kind]
    assert code == 1 and findings(out)[0] == f"p-{kind}.md is empty"
    assert len(findings(out)) == 1 + extra, out


def test_archive_without_a_table_is_a_finding(tmp_path):
    ready = "| GM-1 | a | agent | d | n | `run.py` ok |\n"
    code, out = run(
        tmp_path, backlog(next_id="GM-2", ready=ready), archive=MARKER + "# p archive\n"
    )
    assert_only(code, out, "p-archive.md has 0 tables, expected 1")


def test_archive_with_two_tables_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=ARCHIVE + "\n" + ARCHIVE_HEAD)
    assert_only(code, out, "p-archive.md has 2 tables, expected 1")


def test_archive_renamed_header_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=ARCHIVE.replace("Closed", "Date"))
    assert_only(code, out, "p-archive.md has columns")
    assert "'Date'" in out


def test_archive_without_release_column_is_fine(tmp_path):
    archive = (
        MARKER + "| # | Closed | Item | What wrapped up | Shipped in |\n|---|---|---|---|---|\n"
        '| <a id="gm-1"></a>GM-1 | 2026-01-01 | done | d | #1 |\n'
    )
    assert run(tmp_path, backlog(ready=ROW_TWO), archive=archive)[0] == 0


def test_archive_short_row_is_a_finding(tmp_path):
    archive = MARKER + ARCHIVE_HEAD + '| <a id="gm-1"></a>GM-1 | 2026-01-01 | done | d | #1 |\n'
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=archive)
    assert_only(code, out, "GM-1 in p-archive.md has 5 cells, its header has 6")


def test_archive_row_without_a_valid_id_is_a_finding(tmp_path):
    archive = ARCHIVE + "| GM-x | 2026-01-01 | done | d | #1 | Unreleased |\n"
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=archive)
    assert_only(code, out, "a row in p-archive.md has no valid ID: 'GM-x'")


@pytest.mark.parametrize("closed", ["", "2026-02-30", "last week"])
def test_archive_row_without_a_closed_date_is_a_finding(tmp_path, closed):
    archive = ARCHIVE.replace("2026-01-01", closed)
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=archive)
    assert_only(code, out, "GM-1 in p-archive.md has no Closed date (YYYY-MM-DD)")


def test_unreadable_file_exits_2(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    (tmp_path / "p-notes.md").write_bytes(bytes([0xFF, 0xFE]) + b" not utf-8")
    code, out = run_script("p", "GM", tmp_path)
    assert code == 2 and "p-notes.md is not valid UTF-8" in out


# Second pass: inputs that render one way and read another, and references that point nowhere.

FULLWIDTH_TWO = chr(0xFF12)


def test_unicode_digit_in_an_id_is_a_finding(tmp_path):
    bad = "GM-1" + FULLWIDTH_TWO
    code, out = run(tmp_path, backlog(ready=ROW_TWO + ROW_NINE.replace("GM-9", bad)))
    assert_only(code, out, f"a row in Ready to build has no valid ID: '{bad}'")


def test_unicode_digit_in_next_id_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(next_id="GM-" + FULLWIDTH_TWO, ready=ROW_TWO))
    # The malformed line is reported, and then there is no valid Next ID line at all.
    assert code == 1
    assert findings(out) == [
        f"malformed Next ID line: 'Next ID: GM-{FULLWIDTH_TWO}'",
        "no 'Next ID' line",
    ]


def test_pipeless_table_is_a_finding(tmp_path):
    pipeless = "\nMore:\n\n# | Item\n---|---\nGM-1 | dup\n"
    code, out = run(tmp_path, backlog(ready=ROW_TWO, extra=pipeless))
    assert_only(code, out, "is a table row that does not start with '|'")


def test_html_table_is_a_finding(tmp_path):
    html = "\n<table><tr><td>GM-1</td></tr></table>\n"
    code, out = run(tmp_path, backlog(ready=ROW_TWO, extra=html))
    assert_only(code, out, "has an HTML table")


def ready_rows(*descriptions):
    return "".join(
        f"| GM-{i} | a | agent | {d} | n | `run.py` ok |\n"
        for i, d in enumerate(descriptions, start=2)
    )


def test_blocked_by_a_missing_id_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready=ready_rows("Blocked by GM-9")))
    assert_only(code, out, "GM-2 says it is blocked by GM-9, which is not an open row")


def test_blocks_a_missing_id_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready=ready_rows("Blocks GM-9")))
    assert_only(code, out, "GM-2 says it blocks GM-9, which is not an open row")


def test_blocked_by_without_blocks_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(next_id="GM-4", ready=ready_rows("d", "Blocked by GM-2")))
    assert (
        code == 1 and "GM-3 says it is blocked by GM-2, which has no matching 'Blocks GM-3'" in out
    )


def test_every_listed_id_is_checked(tmp_path):
    rows = ready_rows("Blocks GM-3, GM-4", "Blocked by GM-2", "d")
    code, out = run(tmp_path, backlog(next_id="GM-5", ready=rows))
    assert_only(code, out, "GM-2 says it blocks GM-4, which has no matching 'Blocked by GM-2'")
    ok = ready_rows("Blocks GM-3, GM-4. Done", "Blocked by GM-2", "Blocked by GM-2")
    assert run(tmp_path, backlog(next_id="GM-5", ready=ok))[0] == 0


@pytest.mark.parametrize(
    "bad",
    [
        "blocks GM-3",
        "Blocks: GM-3",
        "Blocks GM-3 and GM-4",
        "BLOCKS GM-3",
        "Blocked-by GM-9",
        "Blocked on GM-9",
        "Depends on GM-9",
        "depends on GM-9",
    ],
)
def test_variant_blocks_syntax_is_a_finding(tmp_path, bad):
    rows = ready_rows(bad, "d")  # the other row names no link, so the spelling is the fault
    code, out = run(tmp_path, backlog(next_id="GM-4", ready=rows))
    assert_only(code, out, "GM-2 has a Blocks or Blocked by that is not")


def hidden_at_end(text):
    return text + "\n\n\n\n<!--\n| GM-5 | hidden | agent | d | n | x |\n-->\n"


@pytest.mark.parametrize("odd", ["\x0c\x0c\x0c", "   "])
def test_odd_line_breaks_do_not_hide_a_commented_row(tmp_path, odd):
    text = hidden_at_end(backlog(ready=ROW_TWO.replace("| d |", f"| d{odd} |")))
    code, out = run(tmp_path, text)
    assert_only(code, out, COMMENT_FINDING)


def test_comment_opener_in_a_code_span_is_not_a_comment(tmp_path):
    text = backlog(ready=ROW_TWO).replace(
        "Next ID: GM-3", "Next ID: GM-3\n\nUse `<!--` here.\n\nNext ID: GM-4\n\nEnd with `-->`."
    )
    code, out = run(tmp_path, text)
    assert_only(code, out, "'Next ID' lines disagree")


@pytest.mark.parametrize("opener", ["<!-->", "<!--->"])
def test_empty_comment_closes_itself(tmp_path, opener):
    text = backlog(ready=ROW_TWO).replace(
        "Next ID: GM-3", f"Next ID: GM-3\n\n{opener}\n\nNext ID: GM-4\n\n<!-- x -->"
    )
    code, out = run(tmp_path, text)
    assert_only(code, out, "'Next ID' lines disagree")


def test_next_id_far_above_the_highest_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(next_id="GM-50", ready=ROW_TWO))
    assert_only(code, out, "Next ID 50 should be 3, one above the highest ID 2")


def test_empty_archive_anchor_is_a_finding(tmp_path):
    archive = ARCHIVE.replace('id="gm-1"', 'id=""')
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=archive)
    # The empty anchor is also caught by the archive-wide anchor check: two findings.
    assert code == 1
    assert findings(out) == [
        'GM-1 in p-archive.md needs the anchor <a id="gm-1"></a>',
        "archive anchor '' does not match GM-1",
    ]


def test_archive_row_without_an_anchor_is_a_finding(tmp_path):
    archive = ARCHIVE.replace('<a id="gm-1"></a>', "")
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=archive)
    assert_only(code, out, 'GM-1 in p-archive.md needs the anchor <a id="gm-1"></a>')


def test_wrong_backlog_anchor_is_a_finding(tmp_path):
    ready = ROW_TWO.replace("| GM-2 |", '| <a id="gm-9"></a>GM-2 |')
    code, out = run(tmp_path, backlog(ready=ready))
    assert_only(code, out, "GM-2 in Ready to build has the anchor 'gm-9', expected 'gm-2'")
    ok = ROW_TWO.replace("| GM-2 |", '| <a id="gm-2"></a>GM-2 |')
    assert run(tmp_path, backlog(ready=ok))[0] == 0


def test_short_placeholder_row_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO, blocked="| | Nothing blocked |\n"))
    assert_only(code, out, "the placeholder row in Blocked has 2 cells, its header has 7")


def test_placeholder_beside_a_real_row_is_a_finding(tmp_path):
    placeholder = "| | Nothing blocked | | | Waiting on: ... | | YYYY-MM-DD |\n"
    code, out = run(tmp_path, backlog(blocked=placeholder + BLOCKED_ROW))
    assert_only(code, out, "Blocked has a placeholder row beside real rows")


def test_non_cp1252_finding_prints_on_a_cp1252_console(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO + ROW_NINE.replace("GM-9", "GM-" + chr(0x4E00))))
    r = subprocess.run(
        [sys.executable, str(SCRIPT), "p", "GM", str(tmp_path)],
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "cp1252"},
    )
    out = r.stdout.decode("utf-8", errors="replace")
    assert (
        r.returncode == 1
        and "has no valid ID" in out
        and "Traceback" not in r.stderr.decode("utf-8", errors="replace")
    )


@pytest.mark.parametrize("fence", ["```", "~~~", "   ```"])
def test_code_fence_is_a_finding(tmp_path, fence):
    text = backlog(ready=ROW_TWO).replace("## Blocked\n", f"{fence}\n## Blocked\n", 1)
    code, out = run(tmp_path, text)
    assert_only(code, out, "starts a code fence, which can hide sections and rows")


@pytest.mark.parametrize("dash", ["-", "...", chr(0x2014)])
def test_punctuation_done_when_is_a_finding(tmp_path, dash):
    code, out = run(
        tmp_path,
        backlog(ready=ROW_TWO.replace("| d | n | `run.py` works", f"| `run.py` | n | {dash}")),
    )
    assert_only(code, out, "GM-2 in Ready to build has no Done when")


# Third pass: plain prose is not a finding, and near-miss shapes are.


def test_the_word_blocks_without_an_id_is_fine(tmp_path):
    ready = ROW_TWO.replace("| d |", "| Cache parsed code blocks. Blocked work waits. |")
    code, out = run(tmp_path, backlog(ready=ready))
    assert code == 0, out


def test_link_clause_in_brackets_is_fine(tmp_path):
    rows = ready_rows("Speeds up (Blocks GM-3, GM-4).", "Blocked by GM-2", "Blocked by GM-2")
    code, out = run(tmp_path, backlog(next_id="GM-5", ready=rows))
    assert code == 0, out


def test_html_table_in_a_code_span_is_fine(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO.replace("| d |", "| Drop `<table>` tags. |")))
    assert code == 0, out


def test_one_column_pipeless_table_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO, extra="\nID |\n--- |\nGM-1 |\n"))
    assert_only(code, out, "is a table row that does not start with '|'")


# Private pointers. Hard findings: text matching --private-id, and a URL on a tracker host.
# Pointer-like phrases only print a "check:" note and never change the exit code.


def row_saying(text):
    return ROW_TWO.replace("| d |", f"| {text} |")


def run_with(tmp_path, text, *flags, archive=ARCHIVE, notes=MARKER + "# p notes\n", env=None):
    write_files(tmp_path, text, archive, notes)
    return run_script("p", "GM", tmp_path, *flags, env=env)


POINTER = "points at a private tracker item"


@pytest.mark.parametrize(
    ("link", "host"),
    [
        ("https://linear.app/team/issue/ZZ\x2d7", "linear.app"),
        ("https://example.atlassian.net/browse/ZZ\x2d7", "example.atlassian.net"),
        ("https://app.asana.com/0/1/2", "app.asana.com"),
        ("https://trello.com/c/abc", "trello.com"),
        ("https://www.notion.so/page", "www.notion.so"),
        ("https://team.notion.site/page", "team.notion.site"),
        ("https://app.shortcut.com/x/story/1", "app.shortcut.com"),
        ("https://acme.clickup.com/t/1", "acme.clickup.com"),
        ("https://monday.com/boards/1", "monday.com"),
        ("https://me\x40LINEAR.app:443/x", "linear.app"),
    ],
)
def test_tracker_url_in_a_row_is_a_finding(tmp_path, link, host):
    code, out = run_with(tmp_path, backlog(ready=row_saying(f"Tracked at {link}")))
    assert_only(code, out, f"{POINTER} ({host!r})")


@pytest.mark.parametrize(
    "link",
    [
        "https://github.com/o/r/issues/12",
        "https://notlinear.app/x",
        "https://linear.app.example.org/x",
    ],
)
def test_other_hosts_are_fine(tmp_path, link):
    code, out = run_with(tmp_path, backlog(ready=row_saying(f"See {link}")))
    assert code == 0, out


def test_allow_host_exempts_only_that_host(tmp_path):
    text = backlog(ready=row_saying("Docs at https://team.notion.site/page"))
    assert run_with(tmp_path, text)[0] == 1
    assert run_with(tmp_path, text, "--allow-host", "team.notion.site")[0] == 0
    assert run_with(tmp_path, text, "--allow-host=notion.site")[0] == 0  # a parent domain too
    other = backlog(ready=row_saying("At https://linear.app/x and https://team.notion.site/p"))
    code, out = run_with(tmp_path, other, "--allow-host", "notion.site")
    assert_only(code, out, f"{POINTER} ('linear.app')")


def test_private_host_adds_a_host(tmp_path):
    text = backlog(ready=row_saying("See https://tickets.corp.example/ZZ\x2d7"))
    assert run_with(tmp_path, text)[0] == 0
    code, out = run_with(tmp_path, text, "--private-host", "corp.example")
    assert_only(code, out, f"{POINTER} ('tickets.corp.example')")


def test_url_in_a_comment_is_still_a_finding(tmp_path):
    # The file is public as written, so a comment hides nothing from a reader of the raw file.
    text = backlog(ready=ROW_TWO + "\n<!-- see https://linear.app/team/issue/ZZ\x2d7 -->\n")
    code, out = run_with(tmp_path, text)
    assert_only(code, out, f"{POINTER} ('linear.app')")


def test_private_id_in_a_sample_comment_is_still_a_finding(tmp_path):
    sample = f"\n<!-- sample\n\n{row_saying('Follows PRIV\x2d12')}\n-->\n"
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO + sample), "--private-id", "PRIV-[0-9]+")
    assert_only(code, out, f"{POINTER} ('PRIV\x2d12')")


def test_pointer_finding_names_the_file_and_line(tmp_path):
    text = backlog(ready=row_saying("see https://linear.app/x"))
    code, out = run_with(tmp_path, text)
    lines = text.split(chr(10))
    line = next(n for n, t in enumerate(lines, start=1) if "linear.app" in t)
    assert_only(code, out, f"p-backlog.md: line {line} {POINTER}")


@pytest.mark.parametrize("kind", ["archive", "notes"])
def test_tracker_url_in_the_other_files_is_a_finding(tmp_path, kind):
    files = {"archive": ARCHIVE, "notes": MARKER + "# p notes\n"}
    files[kind] = files[kind] + "\nSee https://linear.app/x\n"
    write_files(tmp_path, backlog(ready=ROW_TWO), **files)
    code, out = run_script("p", "GM", tmp_path)
    assert_only(code, out, f"p-{kind}.md: line ")


def test_private_id_pattern_is_a_finding_only_when_given(tmp_path):
    text = backlog(ready=row_saying("Follows PRIV\x2d12"))
    assert run_with(tmp_path, text)[0] == 0
    code, out = run_with(tmp_path, text, "--private-id", "PRIV-[0-9]+")
    assert_only(code, out, f"{POINTER} ('PRIV\x2d12')")


def test_private_id_may_repeat_and_take_the_equals_form(tmp_path):
    text = backlog(ready=row_saying("Follows PRIV\x2d12 and LIN\x2d3"))
    code, out = run_with(tmp_path, text, "--private-id=PRIV-[0-9]+", "--private-id=LIN-[0-9]+")
    assert code == 1 and len(findings(out)) == 2
    assert "('PRIV\x2d12')" in out and "('LIN\x2d3')" in out


def test_private_id_flag_may_come_first(tmp_path):
    write_files(tmp_path, backlog(ready=row_saying("Follows PRIV\x2d12")))
    code, out = run_script("p", "GM", "--private-id", "PRIV-[0-9]+", tmp_path)
    assert_only(code, out, "('PRIV\x2d12')")


@pytest.mark.parametrize(
    "arg", ["--private_id", "--private-ids=X", "-x", "--helpme", "--unknown=1"]
)
def test_unknown_argument_exits_2(tmp_path, arg):
    # Valid files first: otherwise exit 2 could come from the files and not from the argument.
    write_files(tmp_path, backlog(ready=ROW_TWO))
    assert run_script("p", "GM", tmp_path)[0] == 0
    code, out = run_script("p", "GM", tmp_path, arg)
    assert code == 2 and f"unknown argument: {arg}" in out
    assert "missing:" not in out and "clean" not in out


def test_extra_positional_argument_exits_2(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    code, out = run_script("p", "GM", tmp_path, "extra")
    assert code == 2 and "usage: check_backlog.py" in out


@pytest.mark.parametrize(
    ("flag", "message"),
    [
        (["--private-id"], "--private-id needs a valid regular expression"),
        (["--private-id", "("], "--private-id #1 needs a valid regular expression"),
        (["--private-id="], "--private-id #1 needs a valid regular expression"),
        (["--private-host"], "--private-host needs a host name"),
        (["--private-host=https://x.example/"], "--private-host #1 needs a host name"),
        (["--allow-host"], "--allow-host needs a host name"),
    ],
)
def test_bad_option_value_exits_2(tmp_path, flag, message):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    code, out = run_script("p", "GM", tmp_path, *flag)
    assert code == 2 and message in out


# Phrases only prompt a human to look. They match across line breaks and hyphens.


def check_notes(out):
    return [line for line in out.split("\n") if line.startswith("check:")]


@pytest.mark.parametrize(
    "words",
    [
        "See the private ticket for more.",
        "see the Private Linear issue",
        "See the related private-ticket.",
        "tracked in a private finding",
        "see the private\nticket",
        "see the\nprivate-tracker item",
    ],
)
def test_pointer_phrase_is_a_note_not_a_finding(tmp_path, words):
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), notes=MARKER + f"# p notes\n\n{words}\n")
    assert code == 0 and out.strip().endswith("clean"), out
    assert len(check_notes(out)) == 1 and "p-notes.md: line 4" in out


@pytest.mark.parametrize(
    "words",
    [
        "Skip private items when counting.",
        "Describe a private task queue.",
        "Use private vulnerability reporting.",
        "Keep private keys out.",
        "Items stay private until fixed.",
    ],
)
def test_ordinary_use_of_private_is_not_noted(tmp_path, words):
    code, out = run_with(tmp_path, backlog(ready=row_saying(words)))
    assert code == 0 and not check_notes(out), out


def test_note_in_a_row_names_its_line(tmp_path):
    text = backlog(ready=row_saying("see the private ticket"))
    code, out = run_with(tmp_path, text)
    line = next(n for n, t in enumerate(text.split(chr(10)), start=1) if "private ticket" in t)
    assert code == 0 and f"check: p-backlog.md: line {line} " in out


# A host written without a scheme is still a host, as a whole word and with its subdomains.


@pytest.mark.parametrize(
    "bare",
    [
        "linear.app/team/issue/ZZ\x2d7",
        "acme.atlassian.net/browse/ZZ\x2d7",
        "app.asana.com/0/1/2",
        "shortcut.com/x/story/1",
        "acme.clickup.com/t/1",
        "monday.com/boards/1",
        "trello.com/c/abc",
        "notion.so/page",
        "team.notion.site/page",
        "LINEAR.APP/x",
    ],
)
def test_bare_tracker_host_is_a_finding(tmp_path, bare):
    code, out = run_with(tmp_path, backlog(ready=row_saying(f"see {bare}")))
    assert_only(code, out, POINTER)


def test_bare_host_before_a_full_stop_is_a_finding(tmp_path):
    code, out = run_with(tmp_path, backlog(ready=row_saying("Tracked on linear.app.")))
    assert_only(code, out, f"{POINTER} ('linear.app')")


def test_bare_private_host_is_a_finding_only_when_given(tmp_path):
    text = backlog(ready=row_saying("see jira.example.com/browse/ABC\x2d1"))
    assert run_with(tmp_path, text)[0] == 0
    code, out = run_with(tmp_path, text, "--private-host", "jira.example.com")
    assert_only(code, out, f"{POINTER} ('jira.example.com')")
    code, out = run_with(tmp_path, text, "--private-host=example.com")
    assert_only(code, out, f"{POINTER} ('jira.example.com')")


@pytest.mark.parametrize(
    "bare",
    ["notlinear.app/x", "linear.app.example.org/x", "my-linear.app", "github.com/o/linear.app"],
)
def test_lookalike_bare_hosts_are_fine(tmp_path, bare):
    code, out = run_with(tmp_path, backlog(ready=row_saying(f"see {bare}")))
    assert code == 0, out


def test_allow_host_exempts_a_bare_host(tmp_path):
    text = backlog(ready=row_saying("see team.notion.site/page"))
    assert run_with(tmp_path, text)[0] == 1
    assert run_with(tmp_path, text, "--allow-host", "notion.site")[0] == 0


# More pointer phrases, each with a hit and a non-hit.


@pytest.mark.parametrize(
    ("hit", "miss"),
    [
        ("Details are in the internal ticket.", "Keep internal notes short."),
        ("Details are in the Linear ticket.", "Fix a linear scan issue."),
        ("Moved from a private repo.", "Keep private repos out of the list."),
        ("See the internal tracker item", "Internal items sort by effort."),
    ],
)
def test_more_pointer_phrases(tmp_path, hit, miss):
    code, out = run_with(tmp_path, backlog(ready=row_saying(hit)))
    assert code == 0 and len(check_notes(out)) == 1, out
    code, out = run_with(tmp_path, backlog(ready=row_saying(miss)))
    assert code == 0 and not check_notes(out), out


# The private file: patterns kept outside the repo, so a public repo never writes them down.
SECRET_ID = "ZQV-[0-9]+"
SECRET_HOST = "tickets.zqv.example"


def nth(flag):
    """A bad `--private-host` value names the flag's position; `--allow-host` has no label."""
    return " #1" if flag == "--private-host" else ""


def private_file(tmp_path, text, name="private.txt", encoding="utf-8"):
    path = tmp_path.parent / f"{tmp_path.name}-{name}"  # outside the backlog root
    path.write_bytes(text.encode(encoding))
    return path


def test_private_file_adds_an_id_rule_a_host_rule_and_skips_comments(tmp_path):
    entries = f"# a comment, not an entry\nid:{SECRET_ID}\n\nhost:{SECRET_HOST}\n"
    pf = private_file(tmp_path, entries)
    id_text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    code, out = run_with(tmp_path, id_text, "--private-file", pf)
    assert_only(code, out, POINTER)
    host_text = backlog(ready=row_saying(f"See https://{SECRET_HOST}/x"))
    code, out = run_with(tmp_path, host_text, f"--private-file={pf}")
    assert_only(code, out, POINTER)
    # The comment line is not a rule: its words match nothing.
    code, out = run_with(tmp_path, backlog(ready=row_saying("a comment")), "--private-file", pf)
    assert code == 0, out


def test_private_file_adds_to_the_flags(tmp_path):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n")
    text = backlog(ready=row_saying("ZQV\x2d1 and PRIV\x2d2"))
    code, out = run_with(tmp_path, text, "--private-file", pf, "--private-id", "PRIV-[0-9]+")
    assert code == 1, out
    assert len(findings(out)) == 2, out


def test_private_file_env_var_is_the_default(tmp_path):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n")
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(pf)}
    assert_only(*run_with(tmp_path, text, env=env), POINTER)
    assert run_with(tmp_path, text)[0] == 0  # unset: nothing private to find
    other = private_file(tmp_path, "id:NOPE-[0-9]+\n", name="other.txt")
    # The flag adds to the variable: the variable's rule still finds ZQV 12.
    assert_only(*run_with(tmp_path, text, "--private-file", other, env=env), POINTER)


def test_private_file_unreadable_exits_two(tmp_path):
    ok = backlog(ready=ROW_TWO)
    missing = tmp_path.parent / f"{tmp_path.name}-missing.txt"
    code, out = run_with(tmp_path, ok, "--private-file", missing)
    assert code == 2 and "could not be read" in out, out
    latin = private_file(tmp_path, "id:caf\xe9", name="latin.txt", encoding="latin-1")
    assert run_with(tmp_path, ok, "--private-file", latin)[0] == 2
    assert run_with(tmp_path, ok, env={"CHECK_BACKLOG_PRIVATE_FILE": str(missing)})[0] == 2
    assert run_with(tmp_path, ok, "--private-file")[0] == 2


@pytest.mark.parametrize(
    "bad",
    ["zzz no colon", "zzz:value", "id:", "host:", "id:(zzz", "host:zzz/b", "host:zzz b"],
)
def test_private_file_bad_line_exits_two_without_quoting_it(tmp_path, bad):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n{bad}\n")
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), "--private-file", pf)
    assert code == 2 and "line 2" in out, out
    assert "zzz" not in out and SECRET_ID not in out, out


def test_private_file_with_a_bom_still_applies_its_first_entry(tmp_path):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\nhost:{SECRET_HOST}\n", encoding="utf-8-sig")
    assert pf.read_bytes().startswith(bytes([0xEF, 0xBB, 0xBF]))
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    assert_only(*run_with(tmp_path, text, "--private-file", pf), POINTER)


def test_private_file_findings_never_echo_the_pattern(tmp_path):
    pf = private_file(tmp_path, f"# note\nid:{SECRET_ID}\nhost:{SECRET_HOST}\n")
    text = backlog(ready=row_saying(f"ZQV\x2d12 at https://{SECRET_HOST}/ZQV\x2d12"))
    code, out = run_with(tmp_path, text, "--private-file", pf)
    assert code == 1, out
    for leak in ("ZQV", "zqv", SECRET_ID, SECRET_HOST):
        assert leak not in out, out
    assert "--private-file #1 line 2" in out and "--private-file #1 line 3" in out, out


def test_private_file_inside_the_repo_is_refused_and_outside_is_accepted(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    write_files(repo, backlog(ready=row_saying("Follows ZQV\x2d12")))
    inside = repo / "private.txt"
    inside.write_text(f"id:{SECRET_ID}\n", encoding="utf-8")
    outside = private_file(tmp_path, f"id:{SECRET_ID}\n")
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(inside)}
    for args, kw in ((("--private-file", inside), {}), ((), {"env": env})):
        code, out = run_script("p", "GM", repo, *args, **kw)
        assert code == 2 and "outside the repository" in out, out
        assert SECRET_ID not in out, out
    code, out = run_script("p", "GM", repo, "--private-file", outside)
    assert_only(code, out, POINTER)


def test_private_file_symlinked_into_the_repo_is_refused(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    write_files(repo, backlog(ready=ROW_TWO))
    real = repo / "real.txt"
    real.write_text(f"id:{SECRET_ID}\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks not available")
    code, out = run_script("p", "GM", repo, "--private-file", link)
    assert code == 2 and "outside the repository" in out, out


# A private file that adds no rules would let the gate pass without checking anything.


@pytest.mark.parametrize("text", ["", "\n\n", "# only a comment\n\n  # another\n", "\ufeff# bom\n"])
def test_private_file_with_no_rules_exits_two(tmp_path, text):
    pf = private_file(tmp_path, text)
    write_files(tmp_path, backlog(ready=ROW_TWO))
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(pf)}
    for args, kw in ((("--private-file", pf), {}), ((), {"env": env})):
        code, out = run_script("p", "GM", tmp_path, *args, **kw)
        assert code == 2 and "no rules" in out, out
        assert "clean" not in out, out


# A host with a port, a wildcard or a scheme can never match a bare host name.

BAD_HOSTS = [
    ("x.example.com:8443", "port"),
    ("*.example.com", "wildcard"),
    ("https://x.example.com", "scheme"),
    ("http://x.example.com/", "scheme"),
]


@pytest.mark.parametrize(("host", "problem"), BAD_HOSTS)
@pytest.mark.parametrize("flag", ["--private-host", "--allow-host"])
def test_host_flag_with_port_wildcard_or_scheme_exits_two(tmp_path, flag, host, problem):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    for args in ((flag, host), (f"{flag}={host}",)):
        code, out = run_script("p", "GM", tmp_path, *args)
        assert code == 2 and f"{flag}{nth(flag)} needs a host name" in out, out
        assert problem in out and "x.example.com" not in out, out


@pytest.mark.parametrize(("host", "problem"), BAD_HOSTS)
def test_private_file_host_with_port_wildcard_or_scheme_exits_two(tmp_path, host, problem):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\nhost:{host}\n")
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), "--private-file", pf)
    assert code == 2 and "line 2" in out and problem in out, out
    assert "x.example.com" not in out and SECRET_ID not in out, out


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_lists_every_option_and_exits_zero(flag):
    code, out = run_script(flag)
    assert code == 0, out
    for word in (
        "--private-id",
        "--private-host",
        "--allow-host",
        "--private-file",
        "CHECK_BACKLOG_PRIVATE_FILE",
    ):
        assert word in out, out


# Every input is checked against the form it may take, never against a list of known bad forms.
# A malformed input exits 2: it never loads quietly and then matches nothing.

MALFORMED_HOSTS = [
    "tracker.example.com.",
    "user\x40tracker.example.com",
    "tracker.example.com?x",
    "tracker_example.com",
    ".tracker.example.com",
    "-tracker.example.com",
    "tracker-.example.com",
    "tracker..example.com",
    "localhost",
    " tracker.example.com",
    "tracker.example.com ",
    "tracker.exämple.com",
    "Ktracker.example.com",
]


@pytest.mark.parametrize("host", MALFORMED_HOSTS)
@pytest.mark.parametrize("flag", ["--private-host", "--allow-host"])
def test_host_flag_outside_the_allowed_form_exits_two(tmp_path, flag, host):
    text = backlog(ready=row_saying(f"See https://{host.strip()}/x"))
    for args in ((flag, host), (f"{flag}={host}",)):
        code, out = run_with(tmp_path, text, *args)
        assert code == 2 and re.search(rf"{flag}( #1)? needs a host name", out), out
        assert "tracker" not in out, out


@pytest.mark.parametrize("host", MALFORMED_HOSTS)
def test_private_file_host_outside_the_allowed_form_exits_two(tmp_path, host):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\nhost:{host}\n")
    text = backlog(ready=row_saying(f"See https://{host.strip()}/x"))
    code, out = run_with(tmp_path, text, "--private-file", pf)
    assert code == 2 and "line 2" in out, out
    assert "tracker" not in out and SECRET_ID not in out, out


def test_host_case_is_folded_so_an_upper_case_host_still_matches(tmp_path):
    text = backlog(ready=row_saying("See https://jira.corp.example/x"))
    code, out = run_with(tmp_path, text, "--private-host", "JIRA.Corp.EXAMPLE")
    assert_only(code, out, f"{POINTER} ('jira.corp.example')")
    pf = private_file(tmp_path, "host:Corp.Example\n")
    assert_only(*run_with(tmp_path, text, "--private-file", pf), POINTER)


@pytest.mark.parametrize(
    "args",
    [
        ["--private-id", "-h"],
        ["--private-host", "--help"],
        ["--allow-host", "-h"],
        ["--private-file", "-h"],
        ["--bogus", "-h"],
        ["-h"],
        ["--help"],
    ],
)
def test_help_beside_other_arguments_exits_two(tmp_path, args):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    code, out = run_script("p", "GM", tmp_path, *args)
    assert code == 2, out
    assert "usage: check_backlog.py <project>" not in out, out


@pytest.mark.parametrize(
    "args",
    [
        ["--private-id", "--allow-host=x.example.com"],
        ["--private-host", "--private-id=X"],
        ["--private-file", "--allow-host=x.example.com"],
    ],
)
def test_flag_followed_by_another_flag_is_missing_its_value(tmp_path, args):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    code, out = run_script("p", "GM", tmp_path, *args)
    assert code == 2 and f"{args[0]} needs a" in out and f"{args[0]}=VALUE" in out, out


def test_a_value_starting_with_a_dash_works_in_the_equals_form(tmp_path):
    text = backlog(ready=row_saying("Follows -PRIV\x2d12"))
    code, out = run_with(tmp_path, text, "--private-id=-PRIV-[0-9]+")
    assert_only(code, out, "('-PRIV\x2d12')")


EMPTY_MATCHES = ["a*", "x?", "|", "^", "(?:)", r"\b", r"ZQV\x2d1|\b", r"(?=ZQV)"]


@pytest.mark.parametrize("regex", EMPTY_MATCHES)
def test_private_id_that_matches_empty_text_exits_two(tmp_path, regex):
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    for args in (("--private-id", regex), (f"--private-id={regex}",)):
        code, out = run_with(tmp_path, text, *args)
        assert code == 2 and "--private-id #1 matches empty text" in out, out


@pytest.mark.parametrize("regex", EMPTY_MATCHES)
def test_private_file_id_that_matches_empty_text_exits_two(tmp_path, regex):
    pf = private_file(tmp_path, f"host:{SECRET_HOST}\nid:{regex}\n")
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    code, out = run_with(tmp_path, text, "--private-file", pf)
    assert code == 2 and "line 2 matches empty text" in out, out
    assert "ZQV" not in out, out


@pytest.mark.parametrize(
    "line",
    [
        f"id:{SECRET_ID} ",
        f"id: {SECRET_ID}",
        f" id:{SECRET_ID}",
        f"id :{SECRET_ID}",
        f"id:{SECRET_ID}\t",
        f"host:{SECRET_HOST} ",
        f"host: {SECRET_HOST}",
    ],
)
def test_private_file_line_with_spaces_around_its_parts_exits_two(tmp_path, line):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n{line}\n")
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    code, out = run_with(tmp_path, text, "--private-file", pf)
    assert code == 2 and "line 2" in out, out
    assert "ZQV" not in out and "zqv" not in out, out


@pytest.mark.parametrize("regex", [f" {SECRET_ID}", f"{SECRET_ID} "])
def test_private_id_flag_with_spaces_around_it_exits_two(tmp_path, regex):
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    code, out = run_with(tmp_path, text, "--private-id", regex)
    assert code == 2 and "--private-id #1 " in out, out


def test_private_file_with_windows_line_endings_still_applies(tmp_path):
    pf = private_file(tmp_path, f"# rules\r\nid:{SECRET_ID}\r\nhost:{SECRET_HOST}\r\n")
    text = backlog(ready=row_saying(f"ZQV\x2d12 at https://{SECRET_HOST}/x"))
    code, out = run_with(tmp_path, text, "--private-file", pf)
    assert code == 1 and len(findings(out)) == 2, out


def test_private_file_env_var_set_but_empty_exits_two(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    code, out = run_script("p", "GM", tmp_path, env={"CHECK_BACKLOG_PRIVATE_FILE": ""})
    assert code == 2 and "CHECK_BACKLOG_PRIVATE_FILE is set but empty" in out, out
    assert "clean" not in out, out


def test_private_file_that_is_a_directory_exits_two(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    folder = tmp_path.parent / f"{tmp_path.name}-folder"
    folder.mkdir()
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(folder)}
    for args, kw in ((("--private-file", folder), {}), ((), {"env": env})):
        code, out = run_script("p", "GM", tmp_path, *args, **kw)
        assert code == 2 and "could not be read" in out, out


@pytest.mark.parametrize("value", ["--private-host=", "--allow-host=", "--private-file="])
def test_equals_form_with_an_empty_value_exits_two(tmp_path, value):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    code, out = run_script("p", "GM", tmp_path, value)
    assert code == 2 and value.rstrip("=") in out, out


def run_in(cwd, *args):
    return run_process(*args, cwd=cwd)


def test_empty_root_exits_two_and_never_falls_back_to_the_current_folder(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    assert run_in(tmp_path, "p", "GM")[0] == 0
    code, out = run_in(tmp_path, "p", "GM", "")
    assert code == 2 and "root must be an existing directory" in out, out


def test_root_that_is_missing_or_a_file_exits_two(tmp_path):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    for root in (tmp_path / "nowhere", tmp_path / "p-notes.md"):
        code, out = run_script("p", "GM", root)
        assert code == 2 and "root must be an existing directory" in out, out


@pytest.mark.parametrize("project", ["../p", "sub/p", "", ".p", "-p", "p q", "pé"])
def test_project_name_outside_the_allowed_form_exits_two(tmp_path, project):
    write_files(tmp_path, backlog(ready=ROW_TWO))
    sub = tmp_path / "sub"
    sub.mkdir()
    write_files(sub, backlog(ready=ROW_TWO))
    code, out = run_script(project, "GM", sub)
    assert code == 2, out
    assert "clean" not in out and "missing:" not in out, out


@pytest.mark.parametrize("project", ["gdmutant", "example-kit", "my_project.v2", "P2"])
def test_project_name_in_the_allowed_form_is_read(tmp_path, project):
    (tmp_path / f"{project}-backlog.md").write_text(backlog(ready=ROW_TWO), encoding="utf-8")
    (tmp_path / f"{project}-archive.md").write_text(ARCHIVE, encoding="utf-8")
    (tmp_path / f"{project}-notes.md").write_text(MARKER + "# notes\n", encoding="utf-8")
    assert run_script(project, "GM", tmp_path)[0] == 0


@pytest.mark.parametrize(
    "args",
    [
        ["--private-host", "corp.example", "--allow-host", "corp.example"],
        ["--private-host", "jira.corp.example", "--allow-host", "corp.example"],
    ],
)
def test_private_host_an_allow_host_covers_exits_two(tmp_path, args):
    text = backlog(ready=row_saying("See https://jira.corp.example/x"))
    code, out = run_with(tmp_path, text, *args)
    assert code == 2 and "an --allow-host covers" in out, out


def test_private_file_host_an_allow_host_covers_exits_two(tmp_path):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\nhost:{SECRET_HOST}\n")
    text = backlog(ready=row_saying(f"See https://{SECRET_HOST}/x"))
    code, out = run_with(tmp_path, text, "--private-file", pf, "--allow-host", "zqv.example")
    assert code == 2 and "line 2" in out and "an --allow-host covers" in out, out
    assert SECRET_HOST not in out, out


def test_allow_host_below_a_private_host_still_exempts_only_itself(tmp_path):
    text = backlog(
        ready=row_saying("See https://docs.corp.example/x and https://jira.corp.example/y")
    )
    args = ("--private-host", "corp.example", "--allow-host", "docs.corp.example")
    assert_only(*run_with(tmp_path, text, *args), f"{POINTER} ('jira.corp.example')")


def test_private_id_that_matches_empty_text_is_refused_before_the_files_are_read(tmp_path):
    code, out = run_script("p", "GM", tmp_path, "--private-id", "a*")
    assert code == 2 and "--private-id #1 matches empty text" in out, out
    assert "missing:" not in out, out


@pytest.mark.parametrize("line", ["hots:zzz.example.com", "ID:zzz-[0-9]+", "Host:zzz.example.com"])
def test_private_file_line_with_an_unknown_kind_exits_two_even_with_a_good_value(tmp_path, line):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n{line}\n")
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), "--private-file", pf)
    assert code == 2 and "line 2 must be id:REGEX or host:HOST" in out, out
    assert "zzz" not in out, out


# The variable and every --private-file all apply: setting one never switches the other off.


def test_private_file_env_var_and_flag_both_apply(tmp_path):
    env_pf = private_file(tmp_path, f"id:{SECRET_ID}\n", name="env.txt")
    flag_pf = private_file(tmp_path, "id:NOPE-[0-9]+\n", name="flag.txt")
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(env_pf)}
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    assert_only(*run_with(tmp_path, text, "--private-file", flag_pf, env=env), POINTER)
    both = backlog(ready=row_saying("Follows ZQV\x2d12 and NOPE\x2d3"))
    code, out = run_with(tmp_path, both, "--private-file", flag_pf, env=env)
    assert code == 1 and len(findings(out)) == 2, out


def test_private_file_named_twice_is_read_once(tmp_path):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n")
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(pf)}
    text = backlog(ready=row_saying("Follows ZQV\x2d12"))
    assert_only(
        *run_with(tmp_path, text, "--private-file", pf, "--private-file", pf, env=env), POINTER
    )


def test_private_file_env_var_empty_beside_the_flag_exits_two(tmp_path):
    pf = private_file(tmp_path, f"id:{SECRET_ID}\n")
    env = {"CHECK_BACKLOG_PRIVATE_FILE": ""}
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), "--private-file", pf, env=env)
    assert code == 2 and "CHECK_BACKLOG_PRIVATE_FILE is set but empty" in out, out


def test_findings_name_which_private_file_they_came_from(tmp_path):
    env_pf = private_file(tmp_path, "id:ENVR-[0-9]+\n", name="env-secret-name.txt")
    one = private_file(tmp_path, "# c\nid:ONEF-[0-9]+\n", name="one-secret-name.txt")
    two = private_file(tmp_path, f"host:{SECRET_HOST}\n", name="two-secret-name.txt")
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(env_pf)}
    text = backlog(ready=row_saying(f"ENVR\x2d1, ONEF\x2d2 and https://{SECRET_HOST}/x"))
    code, out = run_with(tmp_path, text, "--private-file", one, "--private-file", two, env=env)
    assert code == 1 and len(findings(out)) == 3, out
    for label in (
        "CHECK_BACKLOG_PRIVATE_FILE line 1",
        "--private-file #1 line 2",
        "--private-file #2 line 1",
    ):
        assert label in out, out
    for leak in ("secret-name", "ENVR", "ONEF", SECRET_HOST):
        assert leak not in out, out


def test_load_error_from_the_env_var_names_the_variable_not_the_flag(tmp_path):
    empty = private_file(tmp_path, "# nothing here\n", name="empty-secret-name.txt")
    env = {"CHECK_BACKLOG_PRIVATE_FILE": str(empty)}
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), env=env)
    assert code == 2 and "CHECK_BACKLOG_PRIVATE_FILE has no rules" in out, out
    assert "--private-file" not in out and "secret-name" not in out, out


def test_load_error_from_the_second_flag_names_its_position(tmp_path):
    good = private_file(tmp_path, f"id:{SECRET_ID}\n", name="good-secret-name.txt")
    missing = tmp_path.parent / f"{tmp_path.name}-missing-secret-name.txt"
    args = ("--private-file", good, "--private-file", missing)
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), *args)
    assert code == 2 and "--private-file #2 could not be read" in out, out
    assert "#1" not in out and "secret-name" not in out, out


def test_a_file_named_twice_keeps_the_label_of_its_first_mention(tmp_path):
    pf = private_file(tmp_path, "# nothing here\n")
    args = ("--private-file", pf, "--private-file", pf)
    code, out = run_with(tmp_path, backlog(ready=ROW_TWO), *args)
    assert code == 2 and "--private-file #1 has no rules" in out, out


# A pattern is searched inside each line, so an anchor would let `See ZQV 12.` through.

ANCHORED = [
    "^ZQV-[0-9]+$",
    "ZQV-[0-9]+$",
    "^ZQV-[0-9]+",
    "\\AZQV-[0-9]+",
    "ZQV-[0-9]+\\Z",
    "(?m)^ZQV-[0-9]+",
    "(?:ZQV\x2d1|^ZQV\x2d2)",
]


@pytest.mark.parametrize("regex", ANCHORED)
def test_private_id_with_an_anchor_exits_two(tmp_path, regex):
    text = backlog(ready=row_saying("See ZQV\x2d12."))
    for args in (("--private-id", regex), (f"--private-id={regex}",)):
        code, out = run_with(tmp_path, text, *args)
        assert code == 2 and "--private-id #1 has an anchor" in out, out


@pytest.mark.parametrize("regex", ANCHORED)
def test_private_file_id_with_an_anchor_exits_two(tmp_path, regex):
    pf = private_file(tmp_path, f"host:{SECRET_HOST}\nid:{regex}\n")
    code, out = run_with(
        tmp_path, backlog(ready=row_saying("See ZQV\x2d12.")), "--private-file", pf
    )
    assert code == 2 and "line 2 has an anchor" in out, out
    assert "ZQV" not in out, out


@pytest.mark.parametrize(
    "regex",
    [
        "ZQV-[^ .]+",
        "\\$?ZQV-[0-9]+",
        "[]^$]?ZQV-[0-9]+",
        "[$^]?ZQV-[0-9]+",
        "[^]$]?ZQV-[0-9]+",
        "\\^?ZQV\x2d12\\b",
    ],
)
def test_caret_or_dollar_that_is_not_an_anchor_is_accepted(tmp_path, regex):
    code, out = run_with(
        tmp_path, backlog(ready=row_saying("See ZQV\x2d12.")), "--private-id", regex
    )
    assert_only(code, out, POINTER)


# The host scan reads a host the way a browser would: fullwidth dots are dots, zero-width
# characters vanish, and `https:/host` is a URL.


@pytest.mark.parametrize(
    "link",
    [
        "https://linear．app/team/issue/ZZ\x2d7",
        "https://linear。app/x",
        "https://linear｡app/x",
        "linear​.app/team/issue/ZZ\x2d7",
        "lin‍ear.app/x",
        "linear.⁠app/x",
        "linear﻿.app/x",
        "line­ar.app/x",
    ],
)
def test_host_hidden_by_lookalike_dots_or_zero_width_characters_is_a_finding(tmp_path, link):
    code, out = run_with(tmp_path, backlog(ready=row_saying(f"See {link}")))
    assert_only(code, out, f"{POINTER} ('linear.app')")


@pytest.mark.parametrize("link", ["https:/linear.app/team/issue/ZZ\x2d7", "HTTP:/linear.app/x"])
def test_single_slash_url_is_a_finding(tmp_path, link):
    code, out = run_with(tmp_path, backlog(ready=row_saying(f"See {link}")))
    assert_only(code, out, f"{POINTER} ('linear.app')")


def test_a_host_in_a_path_is_still_skipped(tmp_path):
    for link in ("github.com/o/linear.app", "docs/:/linear.app", "https:/docs/linear.app"):
        code, out = run_with(tmp_path, backlog(ready=row_saying(f"See {link}")))
        assert code == 0, out


# --- Effort column dropped (format 2) -------------------------------------------------------


def test_a_table_that_still_has_an_effort_column_is_a_finding_in_every_table(tmp_path):
    old_head = HEAD.replace("| Who |", "| Who | Effort |").replace("|---|", "|---|---|", 1)
    old_blocked = BLOCKED.replace("| Who |", "| Who | Effort |").replace("|---|", "|---|---|", 1)
    text = backlog(ready="| GM-2 | a | agent | S | d | n | ok |\n")
    text = text.replace(HEAD, old_head).replace(BLOCKED, old_blocked)
    code, out = run(tmp_path, text)
    assert code == 1 and len(findings(out)) == 4, out  # one wrong header per table, nothing else
    assert all("has columns" in f and "'Effort'" in f for f in findings(out))


def test_an_effort_cell_in_a_row_of_the_new_layout_is_a_finding(tmp_path):
    code, out = run(tmp_path, backlog(ready="| GM-2 | a | agent | S | d | n | ok |\n"))
    assert_only(code, out, "GM-2 in Ready to build has 7 cells, its header has 6")


# --- Where the rules block sits -------------------------------------------------------------

RULES = "## How this file works\n\n- IDs come from the Next ID line.\n- Order is position.\n\n"


def test_rules_block_at_the_bottom_is_clean(tmp_path):
    text = backlog(ready=ROW_TWO).rstrip("\n") + "\n\n" + RULES
    assert run(tmp_path, text)[0] == 0


def test_rules_block_at_the_top_is_clean(tmp_path):
    text = backlog(ready=ROW_TWO).replace(MARKER, MARKER + "\n" + RULES, 1)
    assert text.index("How this file works") < text.index("## In progress")
    assert run(tmp_path, text)[0] == 0


# --- The format marker ----------------------------------------------------------------------


def marker_case(tmp_path, kind, new_first_line):
    """Replace the marker line of one file; `None` removes it. Everything else stays valid."""
    files = {"text": backlog(ready=ROW_TWO), "archive": ARCHIVE, "notes": MARKER + "# p notes\n"}
    key = "text" if kind == "backlog" else kind
    rest = files[key].replace(MARKER, "", 1)
    files[key] = rest if new_first_line is None else new_first_line + chr(10) + rest
    return run(tmp_path, **files)


@pytest.mark.parametrize("kind", ["backlog", "archive", "notes"])
def test_missing_format_marker_is_a_finding(tmp_path, kind):
    code, out = marker_case(tmp_path, kind, None)
    assert_only(
        code,
        out,
        f"p-{kind}.md: backlog-format marker missing: add `<!-- backlog-format: 4 -->`",
    )


@pytest.mark.parametrize("kind", ["backlog", "archive", "notes"])
@pytest.mark.parametrize("version", ["5", "20"])
def test_unknown_format_version_is_a_finding(tmp_path, kind, version):
    code, out = marker_case(tmp_path, kind, f"<!-- backlog-format: {version} -->")
    assert_only(code, out, f"p-{kind}.md: unknown backlog format {version}")


@pytest.mark.parametrize("kind", ["backlog", "archive", "notes"])
@pytest.mark.parametrize("version", ["1", "2"])
def test_much_older_format_says_to_upgrade_one_step_at_a_time(tmp_path, kind, version):
    code, out = marker_case(tmp_path, kind, f"<!-- backlog-format: {version} -->")
    assert_only(
        code,
        out,
        f"p-{kind}.md: backlog format {version} is older than this script's format 4. "
        "To upgrade, upgrade one format at a time, oldest first",
    )


@pytest.mark.parametrize("kind", ["backlog", "archive", "notes"])
def test_format_3_file_names_every_upgrade_step(tmp_path, kind):
    code, out = marker_case(tmp_path, kind, "<!-- backlog-format: 3 -->")
    assert_only(
        code,
        out,
        f"p-{kind}.md: backlog format 3 is older than this script's format 4. To upgrade, "
        "set the marker to `<!-- backlog-format: 4 -->` in all three files. Put every open "
        "row (Needs definition, On hold and Research included) in exactly one feature's Rows "
        "cell. Rows cells hold open IDs only, so drop archived IDs. Copy the template's rules "
        "block verbatim, except the prefix, with a source line, and put repo-specific rules "
        "under their own heading. Copy the notes opening line, plus an optional Decisions "
        "section. Update the AGENTS.md backlog step. If your repo keeps its own tests for "
        "check_backlog.py, copy the kit's tests at the same commit.",
    )


def test_a_whole_format_3_backlog_gets_findings_not_a_crash(tmp_path):
    old = "<!-- backlog-format: 3 -->\n"
    rows = FEATURE_ONE.replace("GM-2, GM-3", "GM-1, GM-2")
    text = backlog(next_id="GM-4", ready=ROW_TWO + ROW_THREE, features=features(rows))
    text = text.replace(MARKER, old)
    code, out = run(tmp_path, text, ARCHIVE.replace(MARKER, old), old + "# p notes\n")
    assert code == 1, out
    assert sum("backlog format 3 is older" in f for f in findings(out)) == 3, out
    assert "feature 'Search' lists GM-1, which is archived" in out
    assert "GM-3 is an open row that no feature lists" in out
    assert "Traceback" not in out


@pytest.mark.parametrize(
    "bad",
    [
        "<!-- backlog-format: two -->",
        "<!-- backlog-format: -->",
        "<!-- backlog-format: 2.0 -->",
        "<!-- backlog-format: 02 -->",
        "<!-- backlog-format: 0 -->",
        "<!--backlog-format: 3-->",
        "<!-- backlog-format 3 -->",
        "<!-- Backlog-Format: 3 -->",
        "<!--  backlog-format: 3 -->",
        "<!-- backlog-format: 3 --> trailing",
        "<!-- backlog-format: ２ -->",
    ],
)
def test_malformed_format_marker_is_a_finding(tmp_path, bad):
    code, out = marker_case(tmp_path, "backlog", bad)
    assert_only(code, out, "p-backlog.md: malformed backlog-format marker")


def test_two_format_markers_are_a_finding(tmp_path):
    code, out = marker_case(tmp_path, "backlog", MARKER.strip() + chr(10) + MARKER.strip())
    assert_only(code, out, "p-backlog.md: 2 backlog-format markers, expected exactly 1")


def test_format_marker_far_down_the_file_is_a_finding(tmp_path):
    text = backlog(ready=ROW_TWO).replace(MARKER, "", 1) + chr(10) + MARKER
    code, out = run(tmp_path, text)
    assert_only(code, out, "p-backlog.md: backlog-format marker is on line")


def test_format_marker_after_a_title_line_is_clean(tmp_path):
    text = backlog(ready=ROW_TWO).replace(MARKER, "# p backlog" + chr(10) + MARKER, 1)
    assert run(tmp_path, text)[0] == 0


def test_help_prints_the_kit_version(tmp_path):
    code, out = run_script("--help")
    assert code == 0 and out.startswith("backlogs kit, backlog format 4"), out


# --- The row bar: a Description is at most two sentences ----------------------------------


LEAD = "A long lead-in that keeps this row over the length gate " + "word " * 40


def padded(text):
    return LEAD + text


def described(text, section="ready"):
    row = f"| GM-2 | a | agent | {text} | n | `run.py` ok |" + chr(10)
    return backlog(**{section: row})


@pytest.mark.parametrize(
    "text",
    [
        "One sentence",
        "What it is. Why it matters.",
        "What it is, and why it matters!",
        "Why? Because.",
        "Use e.g. Foo or bar. Then stop",
        "Bump to v1.2.3 now. It is old",
        "Read [the ADR](https://example.com/a.b/C) first. Then go",
        "Run `a. B. C. D` first. Then go",
        "Add the U.S. Treasury feed. Needs review.",
        "Ship at 3 p.m. Monday. Then stop.",
        "Handles No. 5 case. Okay.",
        "Fix the build. Needs Prof. Lee to review.",
        "Fix the build. Mrs. Lee asked for it.",
        "Fix the build. Due Jan. 5 per Mr. Lee.",
        "Fix the build. See Sec. 4 and Vol. 2.",
        "Fix the build. Do it before Sept. 5 because of X.",
        "One. Two. Three.",
        "Fix it. Test it. Ship it.",
        "Cover a, b, etc. Then run the check. Then stop",
        "",
    ],
)
def test_description_of_at_most_two_sentences_is_clean(tmp_path, text):
    assert run(tmp_path, described(text))[0] == 0


@pytest.mark.parametrize(
    "text",
    [
        "One. Two. Three.",
        "One. Two! Three? Four",
        "One. Two.  Three",
        "Fix the bug. Test the fix. Ship the fix",
    ],
)
def test_description_of_three_sentences_is_a_finding(tmp_path, text):
    code, out = run(tmp_path, described(padded(text)))
    assert_only(code, out, "GM-2 in Ready to build has a Description of more than 2 sentences")


@pytest.mark.parametrize("section", ["extra", "blocked"])
def test_sentence_cap_covers_every_open_section(tmp_path, section):
    text = padded("One. Two. Three.")
    if section == "blocked":
        row = f"| GM-2 | a | agent | {text} | Waiting on: x | ok | 2026-01-02 |" + chr(10)
        code, out = run(tmp_path, backlog(blocked=row))
        assert_only(code, out, "GM-2 in Blocked has a Description of more than 2 sentences")
    else:
        code, out = run(tmp_path, described(text, "extra"))
        assert_only(code, out, "GM-2 in Needs definition has a Description of more than 2")


def test_bom_before_the_format_marker_is_clean(tmp_path):
    text = chr(0xFEFF) + backlog(ready=ROW_TWO)
    assert run(tmp_path, text)[0] == 0


def test_marker_shown_in_a_code_span_is_not_a_second_marker(tmp_path):
    shown = "Write `<!-- backlog-format: 3 -->` first."
    notes = MARKER + "# p notes" + chr(10) + chr(10) + shown + chr(10)
    assert run(tmp_path, backlog(ready=ROW_TWO), notes=notes)[0] == 0


def test_marker_only_inside_a_code_span_is_missing(tmp_path):
    text = backlog(ready=ROW_TWO).replace(MARKER, "`" + MARKER.strip() + "`" + chr(10), 1)
    code, out = run(tmp_path, text)
    assert_only(code, out, "backlog-format marker missing")


def test_a_closing_bracket_after_a_full_stop_still_ends_the_sentence(tmp_path):
    code, out = run(tmp_path, described(padded("It is done (see the doc.) Then more. Then stop")))
    assert_only(code, out, "has a Description of more than 2 sentences")


def test_a_short_row_is_never_flagged_whatever_its_punctuation(tmp_path):
    assert len("One. Two. Three. Four. Five.") <= 200
    assert run(tmp_path, described("One. Two. Three. Four. Five."))[0] == 0


def test_the_length_gate_is_a_strict_greater_than(tmp_path):
    base = "One. Two. Three."
    at_gate = base + "x" * (200 - len(base))
    assert len(at_gate) == 200 and run(tmp_path, described(at_gate))[0] == 0
    code, out = run(tmp_path, described(at_gate + "x"))
    assert_only(code, out, "has a Description of more than 2 sentences")


def in_progress_row(item):
    return backlog().replace(
        "## In progress" + chr(10) + chr(10) + HEAD,
        "## In progress"
        + chr(10)
        + chr(10)
        + HEAD
        + f"| GM-2 | {item} | agent | d | #7 if green | ok |"
        + chr(10),
        1,
    )


@pytest.mark.parametrize(
    "item",
    [
        "Fix it (PR #41)",
        "PR #7 for the fix",
        "Fix, see PR #12",
        "Fix it (pr #4)",
        "Fix it (PR#4)",
        "Fix it (PR 4)",
        "Fix it (PR: #4)",
        "Fix it (PRs #4, #5)",
        "Fix it (Pull Request 4)",
        "Fix it (pull requests #4 and #5)",
        "Fix it https://github.com/o/r/pull/4",
        "Fix it o/r/pull/4/files",
    ],
)
def test_in_progress_row_citing_an_outside_pr_is_a_finding(tmp_path, item):
    code, out = run(tmp_path, in_progress_row(item))
    assert_only(code, out, "GM-2 in In progress cites a PR in its Item cell")


@pytest.mark.parametrize(
    "item",
    [
        "Fix it",
        "Fix it for issue #41",
        "Fix the PRNG",
        "#41",
        "Pull 4 levers",
        "Bump PR title lint",
        "Rework PR 2FA flow",
        "Add pull request 3-way merge",
    ],
)
def test_in_progress_row_without_a_pr_citation_is_clean(tmp_path, item):
    assert run(tmp_path, in_progress_row(item))[0] == 0


def test_a_pr_citation_outside_in_progress_is_left_alone(tmp_path):
    ready = "| GM-2 | Fix it (PR #41) | agent | d | n | ok |" + chr(10)
    assert run(tmp_path, backlog(ready=ready))[0] == 0


# --- YAML frontmatter before the marker -----------------------------------------------------


def with_frontmatter(lines, body=None):
    """A backlog whose first lines are a `---` block of `lines`, then the marker and the rest."""
    nl = chr(10)
    front = "---" + nl + "".join(f"{ln}{nl}" for ln in lines) + "---" + nl
    return front + (body if body is not None else backlog(ready=ROW_TWO))


def test_marker_after_five_lines_of_frontmatter_is_clean(tmp_path):
    text = with_frontmatter(["title: x", "a: 1", "b: 2"])  # 5 lines, so the marker is line 6
    assert text.split(chr(10))[5] == MARKER.strip()
    assert run(tmp_path, text)[0] == 0


def test_notes_and_archive_may_carry_frontmatter_too(tmp_path):
    front = "---" + chr(10) + "title: x" + chr(10) + "---" + chr(10)
    code, out = run(tmp_path, backlog(ready=ROW_TWO), archive=front + ARCHIVE, notes=front + MARKER)
    assert code == 0, out


def test_marker_still_must_be_near_the_top_after_frontmatter(tmp_path):
    body = backlog(ready=ROW_TWO).replace(MARKER, chr(10) * 5 + MARKER, 1)
    code, out = run(tmp_path, with_frontmatter(["title: x"], body))
    assert_only(code, out, "p-backlog.md: backlog-format marker is on line")


def test_frontmatter_that_never_closes_is_a_finding(tmp_path):
    text = "---" + chr(10) + "title: x" + chr(10) + backlog(ready=ROW_TWO)
    code, out = run(tmp_path, text)
    assert_only(code, out, "p-backlog.md: frontmatter opened on line 1 never closes")


def test_frontmatter_longer_than_the_cap_is_a_finding(tmp_path):
    text = with_frontmatter(["k: v"] * 39)  # closing line is line 41
    code, out = run(tmp_path, text)
    assert_only(code, out, "p-backlog.md: frontmatter opened on line 1 never closes")


def test_frontmatter_closing_on_the_last_allowed_line_is_clean(tmp_path):
    text = with_frontmatter(["k: v"] * 38)  # closing line is line 40
    assert run(tmp_path, text)[0] == 0


def test_marker_inside_frontmatter_does_not_count(tmp_path):
    inside = backlog(ready=ROW_TWO).replace(MARKER, "", 1)
    text = with_frontmatter([MARKER.strip()], inside)
    code, out = run(tmp_path, text)
    assert_only(code, out, "p-backlog.md: backlog-format marker missing")


def test_a_dashed_line_that_is_not_the_first_line_is_not_frontmatter(tmp_path):
    text = backlog(ready=ROW_TWO).replace(MARKER, MARKER + "---" + chr(10), 1)
    assert run(tmp_path, text)[0] == 0


def features(rows=FEATURE_ONE, head=FEATURE_HEAD):
    return f"## Features\n\n{head}{rows}\n"


ROW_THREE = "| GM-3 | c | agent | d | n | ok |\n"


def with_features(tmp_path, section):
    return run(tmp_path, backlog(next_id="GM-4", ready=ROW_TWO + ROW_THREE, features=section))


def test_absent_features_section_is_clean(tmp_path):
    assert "Features" not in backlog(ready=ROW_TWO)
    assert run(tmp_path, backlog(ready=ROW_TWO))[0] == 0


def test_valid_features_section_is_clean(tmp_path):
    rows = FEATURE_ONE.replace("GM-2, GM-3", "GM-2") + (
        "| Export | A user saves a file | The file opens | GM-3 |\n"
    )
    assert with_features(tmp_path, features(rows))[0] == 0


ARCHIVED_ROW = (
    "feature 'Search' lists GM-1, which is archived: a Rows cell lists only open rows, "
    "so drop it, and archive the feature if no open row is left"
)


def test_feature_listing_an_archived_row_beside_open_ones_is_a_finding(tmp_path):
    rows = FEATURE_ONE.replace("GM-2, GM-3", "GM-1, GM-2, GM-3")
    code, out = with_features(tmp_path, features(rows))
    assert_only(code, out, ARCHIVED_ROW)


def test_feature_listing_only_archived_rows_is_a_finding(tmp_path):
    rows = FEATURE_ONE.replace("GM-2, GM-3", "GM-1") + (
        "| Export | A user saves a file | The file opens | GM-2, GM-3 |\n"
    )
    code, out = with_features(tmp_path, features(rows))
    assert_only(code, out, ARCHIVED_ROW)


def test_feature_with_every_row_open_is_clean(tmp_path):
    assert with_features(tmp_path, features())[0] == 0


def test_feature_with_an_empty_rows_cell_says_to_archive_it(tmp_path):
    rows = "| Done | An outcome | A check | |\n| Rest | An outcome | A check | GM-2, GM-3 |\n"
    code, out = with_features(tmp_path, features(rows))
    assert_only(
        code,
        out,
        "feature 'Done' has an empty Rows cell: archive the feature once the maintainer "
        "confirms its Done when held, or list its open rows",
    )


def test_open_row_that_no_feature_lists_is_a_finding(tmp_path):
    code, out = with_features(tmp_path, features(FEATURE_ONE.replace("GM-2, GM-3", "GM-2")))
    assert_only(code, out, "GM-3 is an open row that no feature lists: add it to one feature")


def unlisted_row_in(section):
    """A valid backlog whose features list GM-2 and GM-3, plus an GM-4 in `section`."""
    text = backlog(next_id="GM-5", ready=ROW_TWO + ROW_THREE, features=features())
    if section == "On hold":
        row = "| GM-4 | d | maintainer | d | Ready: go | ok | 2026-11-01 |\n"
        return text + "\n## On hold\n\n" + ON_HOLD_HEAD + row
    head = BLOCKED if section == "Blocked" else HEAD
    row = "| GM-4 | d | maintainer | d | Missing: the choice | ok | 2026-11-01 |\n"
    if section != "Blocked":
        row = "| GM-4 | d | maintainer | #7 | Missing: the choice, once made | ok |\n"
    title = f"## {section}\n\n{head}"
    return text.replace(title, title + row, 1)


@pytest.mark.parametrize("section", ["In progress", "Blocked", "Needs definition", "On hold"])
def test_every_open_section_needs_its_rows_in_a_feature(tmp_path, section):
    code, out = run(tmp_path, unlisted_row_in(section))
    assert_only(code, out, "GM-4 is an open row that no feature lists")


def test_rows_cell_order_is_free(tmp_path):
    reversed_rows = FEATURE_ONE.replace("GM-2, GM-3", "GM-3, GM-2")
    assert with_features(tmp_path, features(reversed_rows))[0] == 0
    rows = "| Search | An outcome | A check | GM-3 |\n| Export | Another | Another check | GM-2 |\n"
    assert with_features(tmp_path, features(rows))[0] == 0


def test_research_row_that_no_feature_lists_is_a_finding(tmp_path):
    research = "\n## Research\n\n" + HEAD + "| GM-4 | d | agent | d | n | a written result |\n"
    text = backlog(next_id="GM-5", ready=ROW_TWO + ROW_THREE, features=features()) + research
    code, out = run(tmp_path, text)
    assert_only(code, out, "GM-4 is an open row that no feature lists")
    listed = text.replace("| GM-2, GM-3 |", "| GM-2, GM-3, GM-4 |", 1)
    assert run(tmp_path, listed)[0] == 0


def test_features_blank_name_is_named_by_its_line(tmp_path):
    row = "| | An outcome | A check | GM-2, GM-3 |\n"
    code, out = with_features(tmp_path, features(row))
    assert_only(code, out, "the feature at line")


def test_commented_sample_features_row_is_clean(tmp_path):
    sample = "<!-- sample optional section: Features\nOne row.\n" + FEATURE_ONE + "-->\n\n"
    assert with_features(tmp_path, sample)[0] == 0


def test_features_with_two_tables(tmp_path):
    code, out = with_features(tmp_path, features() + FEATURE_HEAD + FEATURE_ONE + "\n")
    assert_only(code, out, "section 'Features' has 2 tables, expected 1")


def test_features_section_without_a_table(tmp_path):
    code, out = with_features(tmp_path, "## Features\n\nNone yet.\n\n")
    assert_only(code, out, "section 'Features' has 0 tables, expected 1")


def test_features_table_without_rows(tmp_path):
    code, out = with_features(tmp_path, features(rows=""))
    assert_only(code, out, "section 'Features' has no rows; delete the section")


@pytest.mark.parametrize(
    "head",
    [
        "| Feature | Result | Done when | Rows |\n|---|---|---|---|\n",
        "| Feature | Outcome | Done when | Rows | Part of |\n|---|---|---|---|---|\n",
        "| Outcome | Feature | Done when | Rows |\n|---|---|---|---|\n",
        "| Feature | Outcome | Done when |\n|---|---|---|\n",
    ],
)
def test_features_columns_must_match(tmp_path, head):
    code, out = with_features(tmp_path, features(head=head))
    assert_only(code, out, "section 'Features' has columns")


def test_features_row_with_wrong_cell_count(tmp_path):
    code, out = with_features(tmp_path, features("| Search | An outcome | Done now |\n"))
    assert_only(code, out, "feature 'Search' has 3 cells, its header has 4")


@pytest.mark.parametrize("column", range(4))
@pytest.mark.parametrize("blank", ["", " ", "-"])
def test_features_cell_must_be_filled_in(tmp_path, column, blank):
    cells = ["Search", "A visitor finds a page", "Typing a word lists pages", "GM-2, GM-3"]
    cells[column] = blank
    rows = "| " + " | ".join(cells) + " |\n"
    if column == 3:  # another feature holds the rows, so the empty cell is the only fault
        rows += "| Export | A user saves a file | The file opens | GM-2, GM-3 |\n"
    code, out = with_features(tmp_path, features(rows))
    assert_only(code, out, "has an empty ")


@pytest.mark.parametrize(
    "rows",
    [
        "ZZ\x2d2",
        "gm-2",
        "GM-2 and GM-1",
        "GM-2,",
        "GM-02",
        "2",
        "GM-2; GM-1",
        "`GM-2`",
        "[GM-2](#gm-2)",
    ],
)
def test_features_rows_must_be_ids_with_the_prefix(tmp_path, rows):
    row = FEATURE_ONE.replace("GM-2, GM-3", rows)
    code, out = with_features(tmp_path, features(row))
    assert_only(code, out, "is not an ID with the prefix GM")


def test_features_rows_name_an_existing_row(tmp_path):
    row = FEATURE_ONE.replace("GM-2, GM-3", "GM-2, GM-3, GM-7")
    code, out = with_features(tmp_path, features(row))
    assert_only(code, out, "feature 'Search' lists GM-7, which is in neither the backlog nor")


def test_features_id_under_two_features(tmp_path):
    rows = FEATURE_ONE + "| Export | A user saves a file | The file opens | GM-2 |\n"
    code, out = with_features(tmp_path, features(rows))
    assert_only(
        code, out, "GM-2 is listed 2 times, but each open row belongs to exactly one feature, once"
    )


def test_features_id_twice_in_one_feature(tmp_path):
    row = FEATURE_ONE.replace("GM-2, GM-3", "GM-2, GM-2, GM-3")
    code, out = with_features(tmp_path, features(row))
    assert_only(code, out, "GM-2 is listed 2 times")


@pytest.mark.parametrize("second", ["Search", "search", " SEARCH "])
def test_features_name_repeated(tmp_path, second):
    rows = FEATURE_ONE.replace("GM-2, GM-3", "GM-2") + (
        f"| {second} | Another outcome | Another check | GM-3 |\n"
    )
    code, out = with_features(tmp_path, features(rows))
    assert_only(code, out, "feature name 'Search' is used more than once")


def test_features_section_twice(tmp_path):
    code, out = with_features(tmp_path, features() + features())
    assert code == 1 and "section 'Features' appears 2 times" in out


PLACEMENT = "section 'Features' must sit after the Next ID line and before In progress"


ONLY_TWO = "| Search | An outcome | A check | GM-2 |\n"


def test_features_section_after_in_progress(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO) + "\n" + features(ONLY_TWO))
    assert_only(code, out, PLACEMENT)


def test_features_section_before_next_id(tmp_path):
    text = backlog(ready=ROW_TWO).replace(
        "Next ID: GM-3\n\n", features(ONLY_TWO) + "Next ID: GM-3\n\n"
    )
    code, out = run(tmp_path, text)
    assert_only(code, out, PLACEMENT)


def test_a_table_under_another_name_is_still_outside(tmp_path):
    code, out = run(tmp_path, backlog(ready=ROW_TWO, extra="\n## Stray\n\n" + FEATURE_HEAD))
    assert code == 1 and "is outside the open sections" in out


def test_features_findings_do_not_hide_other_problems(tmp_path):
    row = FEATURE_ONE.replace("GM-2, GM-3", "GM-2, GM-7")
    code, out = run(tmp_path, backlog(next_id="GM-2", ready=ROW_TWO, features=features(row)))
    assert code == 1 and len(findings(out)) == 2


def test_features_old_outcome_header_names_the_new_one(tmp_path):
    old = "| Feature | Outcome a user notices | Done when | Rows |\n|---|---|---|---|\n"
    code, out = with_features(tmp_path, features(head=old))
    assert_only(code, out, "uses the old column 'Outcome a user notices'; rename it to 'Outcome'")
    assert "Feature | Outcome | Done when | Rows" in out


ON_HOLD_HEAD = (
    "| # | Item | Who | Description | Next step | Done when | Since |\n"
    "|---|---|---|---|---|---|---|\n"
)
HELD = "| GM-3 | c | maintainer | d | Ready: open the file | ok | 2026-11-01 |\n"
HELD_GROOM = (
    "| GM-3 | c | maintainer | d | Needs definition: pick a format | Open: which | 2026-11-01 |\n"
)


def with_on_hold(tmp_path, table, features="", next_id="GM-4", notes=MARKER + "# p notes\n"):
    text = backlog(next_id=next_id, ready=ROW_TWO, on_hold=table, features=features)
    return run(tmp_path, text, notes=notes)


def held_row(**cells):
    base = {
        "id": "GM-3",
        "item": "c",
        "who": "maintainer",
        "desc": "d",
        "next": "Ready: open the file",
        "done": "ok",
        "since": "2026-11-01",
    }
    base.update(cells)
    return "| " + " | ".join(base.values()) + " |\n"


def test_on_hold_absent_is_clean(tmp_path):
    assert run(tmp_path, backlog(ready=ROW_TWO))[0] == 0


def test_on_hold_valid_is_clean(tmp_path):
    assert with_on_hold(tmp_path, ON_HOLD_HEAD + HELD)[0] == 0


def test_on_hold_needs_definition_row_may_have_an_open_done_when(tmp_path):
    assert with_on_hold(tmp_path, ON_HOLD_HEAD + HELD_GROOM)[0] == 0


def test_on_hold_commented_sample_is_clean(tmp_path):
    sample = "<!-- sample optional section: On hold\n" + HELD + "-->\n"
    code, out = run(tmp_path, backlog(ready=ROW_TWO, extra="\n" + sample))
    assert code == 0, out


def test_on_hold_section_twice(tmp_path):
    table = ON_HOLD_HEAD + HELD + "\n## On hold\n\n" + ON_HOLD_HEAD
    code, out = with_on_hold(tmp_path, table)
    assert code == 1 and findings(out)[0] == "section 'On hold' appears 2 times"


def test_on_hold_section_without_a_table(tmp_path):
    code, out = with_on_hold(tmp_path, "Nothing parked.\n", next_id="GM-3")
    assert_only(code, out, "section 'On hold' has 0 tables, expected 1")


def test_on_hold_two_tables(tmp_path):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + HELD + "\n" + ON_HOLD_HEAD)
    assert_only(code, out, "section 'On hold' has 2 tables, expected 1")


def test_on_hold_table_without_rows(tmp_path):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD, next_id="GM-3")
    assert_only(code, out, "section 'On hold' has no rows; delete the section")


def test_on_hold_needs_the_since_column(tmp_path):
    row = "| GM-3 | c | maintainer | d | Ready: go | ok |\n"
    code, out = with_on_hold(tmp_path, HEAD + row)
    assert_only(code, out, "section 'On hold' has columns")


def test_on_hold_columns_in_order(tmp_path):
    head = ON_HOLD_HEAD.replace("Who", "Owner", 1)
    code, out = with_on_hold(tmp_path, head + HELD)
    assert_only(code, out, "section 'On hold' has columns")


def test_on_hold_row_with_wrong_cell_count(tmp_path):
    row = "| GM-3 | c | maintainer | d | Ready: go | ok |\n"
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row)
    assert_only(code, out, "GM-3 in On hold has 6 cells, its header has 7")


@pytest.mark.parametrize("who", ["agent", "Maintainer", "@kphutt", ""])
def test_on_hold_who_must_be_maintainer(tmp_path, who):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(who=who))
    assert_only(code, out, "GM-3 in On hold has Who")


@pytest.mark.parametrize(
    ("column", "key"),
    [("Item", "item"), ("Description", "desc"), ("Next step", "next"), ("Done when", "done")],
)
def test_on_hold_cell_must_be_filled_in(tmp_path, column, key):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(**{key: " "}))
    assert_only(code, out, f"GM-3 in On hold has an empty {column} cell")


@pytest.mark.parametrize("since", ["", "soon", "2026-13-01", "2026-1-1", "2026-02-30"])
def test_on_hold_since_must_be_a_date(tmp_path, since):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(since=since))
    assert_only(code, out, "GM-3 in On hold has no Since date (YYYY-MM-DD)")


@pytest.mark.parametrize(
    "nxt",
    [
        "Waiting on: the maintainer says go",
        "ready: go",
        "Ready go",
        "Ready:go",
        "Ready: !!!",
        "Ready:",
        "Needs definition:",
        "Needs definition go",
        "Ready to build: go",
        "x Ready: go",
    ],
)
def test_on_hold_next_step_needs_a_readiness_prefix(tmp_path, nxt):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(next=nxt))
    assert_only(code, out, "GM-3 in On hold has a Next step that starts with neither")


def test_on_hold_ready_row_needs_a_runnable_done_when(tmp_path):
    row = held_row(done="Open: which format")
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row)
    assert_only(code, out, "GM-3 in On hold says Ready: but its Done when is Open:")


def test_on_hold_row_needs_an_id(tmp_path):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(id=""), next_id="GM-3")
    assert_only(code, out, "a row in On hold has no valid ID")


def test_on_hold_has_no_placeholder_row(tmp_path):
    row = "| | Nothing on hold | | | | | YYYY-MM-DD |\n"
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row, next_id="GM-3")
    assert_only(code, out, "a row in On hold has no valid ID")


def test_on_hold_before_needs_definition(tmp_path):
    text = backlog(next_id="GM-4", ready=ROW_TWO, on_hold=ON_HOLD_HEAD + HELD)
    tail = text.index("## Needs definition")
    held = text.index("\n## On hold")
    moved = text[:tail] + text[held:] + "\n" + text[tail:held]
    code, out = run(tmp_path, moved)
    assert_only(code, out, "section 'On hold' must sit after Needs definition")


def test_on_hold_description_cap_applies(tmp_path):
    long = "One long sentence about parked work. " * 6
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(desc=long.strip()))
    assert_only(code, out, "GM-3 in On hold has a Description of more than 2 sentences")


def test_held_feature_is_not_flagged(tmp_path):
    rows = ONLY_TWO + "| Parked | Nothing for now | A check | GM-3 |\n"
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + HELD, features(rows))
    assert code == 0, out


def test_on_hold_row_is_an_open_row_for_the_features_check(tmp_path):
    # GM-3 is on hold, after GM-2 in Ready to build: it is open, and it comes second.
    rows = "| Mixed | An outcome | A check | GM-2, GM-3 |\n"
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + HELD, features(rows))
    assert code == 0, out


def test_feature_of_only_archived_rows_is_still_flagged_with_on_hold(tmp_path):
    rows = "| Done | An outcome | A check | GM-1 |\n| Rest | An outcome | A check | GM-2, GM-3 |\n"
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + HELD, features(rows))
    assert_only(code, out, "feature 'Done' lists GM-1, which is archived")


def test_on_hold_row_that_no_feature_lists_is_a_finding(tmp_path):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + HELD, features(ONLY_TWO))
    assert_only(code, out, "GM-3 is an open row that no feature lists")


def test_on_hold_id_is_a_known_id_for_features(tmp_path):
    rows = "| Parked | An outcome | A check | GM-2, GM-3, GM-8 |\n"
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + HELD, features(rows))
    assert_only(code, out, "lists GM-8, which is in neither the backlog nor")


def test_on_hold_ready_done_when_may_start_with_a_word_that_merely_begins_open(tmp_path):
    row = held_row(done="Opening the file shows the page")
    assert with_on_hold(tmp_path, ON_HOLD_HEAD + row)[0] == 0


@pytest.mark.parametrize("done", ["open: which", "OPEN : which", "**Open:** which", " Open: which"])
def test_on_hold_ready_row_open_done_when_in_any_spelling(tmp_path, done):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(done=done))
    assert_only(code, out, "GM-3 in On hold says Ready: but its Done when is Open:")


READY_BLOCKED = "| GM-2 | a | agent | Blocked by GM-3 | #7 once set | `run.py` works |\n"
HELD_BLOCKS = "| GM-3 | c | maintainer | Blocks GM-2 | Ready: go | ok | 2026-11-01 |\n"
LINK_FINDING = (
    "GM-2 is Blocked by GM-3, which is on hold: move GM-2 to On hold too, or drop the link"
)


def test_ready_row_blocked_by_an_on_hold_row_is_a_finding(tmp_path):
    text = backlog(next_id="GM-4", ready=READY_BLOCKED, on_hold=ON_HOLD_HEAD + HELD_BLOCKS)
    code, out = run(tmp_path, text)
    assert_only(code, out, LINK_FINDING)


def test_in_progress_row_blocked_by_an_on_hold_row_is_a_finding(tmp_path):
    text = backlog(next_id="GM-4", on_hold=ON_HOLD_HEAD + HELD_BLOCKS)
    text = text.replace(f"## In progress\n\n{HEAD}", f"## In progress\n\n{HEAD}{READY_BLOCKED}", 1)
    code, out = run(tmp_path, text)
    assert_only(code, out, LINK_FINDING)


def test_needs_definition_row_blocked_by_an_on_hold_row_is_clean(tmp_path):
    text = backlog(next_id="GM-4", extra=READY_BLOCKED, on_hold=ON_HOLD_HEAD + HELD_BLOCKS)
    assert run(tmp_path, text)[0] == 0


def test_on_hold_row_blocked_by_a_ready_row_is_clean(tmp_path):
    ready = "| GM-2 | a | agent | Blocks GM-3 | n | `run.py` works |\n"
    held = "| GM-3 | c | maintainer | Blocked by GM-2 | Ready: go | ok | 2026-11-01 |\n"
    text = backlog(next_id="GM-4", ready=ready, on_hold=ON_HOLD_HEAD + held)
    assert run(tmp_path, text)[0] == 0


def test_script_source_names_no_repo():
    source = SCRIPT.read_text(encoding="utf-8")
    assert "kphutt/" not in source


NEED_HEAD = "## Needs the maintainer\n\n"
MROW = "| GM-2 | a | maintainer | d | n | `run.py` works |\n"


def with_needs(tmp_path, section, ready=MROW, next_id="GM-3", **kw):
    return run(tmp_path, backlog(next_id=next_id, ready=ready, needs=section, **kw))


def test_needs_absent_is_not_checked(tmp_path):
    assert run(tmp_path, backlog(ready=MROW))[0] == 0


def test_needs_none_with_no_maintainer_rows_is_clean(tmp_path):
    assert with_needs(tmp_path, NEED_HEAD + "- none\n\n", ready=ROW_TWO)[0] == 0


def test_needs_listed_row_is_clean(tmp_path):
    section = NEED_HEAD + "- GM-2: pick the licence\n\n"
    assert with_needs(tmp_path, section)[0] == 0


def test_needs_covers_blocked_on_hold_and_needs_definition_rows(tmp_path):
    blocked = "| GM-3 | b | maintainer | d | Waiting on: a login | ok | 2026-11-01 |\n"
    held = ON_HOLD_HEAD + held_row(id="GM-4")
    extra = "| GM-5 | e | maintainer | d | Missing: a call | ok |\n"
    lines = "- GM-2: a\n- GM-3: b\n- GM-4: c\n- GM-5: d\n"
    code, out = with_needs(
        tmp_path,
        NEED_HEAD + lines + "\n",
        blocked=blocked,
        on_hold=held,
        extra=extra,
        next_id="GM-6",
    )
    assert code == 0, out


@pytest.mark.parametrize("drop", ["GM-3", "GM-4", "GM-5"])
def test_needs_each_section_must_be_listed(tmp_path, drop):
    blocked = "| GM-3 | b | maintainer | d | Waiting on: a login | ok | 2026-11-01 |\n"
    held = ON_HOLD_HEAD + held_row(id="GM-4")
    extra = "| GM-5 | e | maintainer | d | Missing: a call | ok |\n"
    lines = "".join(f"- {i}: x\n" for i in ("GM-2", "GM-3", "GM-4", "GM-5") if i != drop)
    code, out = with_needs(
        tmp_path,
        NEED_HEAD + lines + "\n",
        blocked=blocked,
        on_hold=held,
        extra=extra,
        next_id="GM-6",
    )
    assert_only(code, out, f"{drop} has Who 'maintainer' but 'Needs the maintainer' does not")


def test_needs_sample_in_comment_is_ignored(tmp_path):
    section = NEED_HEAD + "- none\n<!-- sample\n- GM-2: x\n-->\n\n"
    assert with_needs(tmp_path, section, ready=ROW_TWO)[0] == 0


def test_needs_unlisted_maintainer_row_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD + "- none\n\n")
    assert_only(code, out, "GM-2 has Who 'maintainer' but 'Needs the maintainer' does not list it")


def test_needs_listed_row_with_agent_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD + "- GM-2: x\n\n", ready=ROW_TWO)
    assert_only(code, out, "GM-2 is listed in 'Needs the maintainer' but its Who is 'agent'")


def test_needs_unknown_id_fails(tmp_path):
    section = NEED_HEAD + "- GM-2: a\n- GM-7: b\n\n"
    code, out = with_needs(tmp_path, section)
    assert_only(code, out, "GM-7 is listed in 'Needs the maintainer' but is not an open row")
    assert "in neither the backlog nor the archive" in out


def test_needs_archived_id_fails(tmp_path):
    section = NEED_HEAD + "- GM-2: a\n- GM-1: b\n\n"
    code, out = with_needs(tmp_path, section)
    assert_only(code, out, "GM-1 is listed in 'Needs the maintainer' but is not an open row")
    assert "it is archived" in out


def test_needs_id_listed_twice_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD + "- GM-2: a\n- GM-2: b\n\n")
    assert_only(code, out, "GM-2 is listed 2 times in 'Needs the maintainer', expected once")


def load_module():
    spec = importlib.util.spec_from_file_location("check_backlog", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("## Name", (2, "Name")),
        (" ## Name", (2, "Name")),
        ("   ## Name", (2, "Name")),
        ("    ## Name", None),
        ("\t## Name", None),
        ("##\tName", (2, "Name")),
        ("##  Name  ", (2, "Name")),
        ("## Name ##", (2, "Name")),
        ("## Name\t#\t", (2, "Name")),
        ("## Name #####  ", (2, "Name")),
        ("## Name#", (2, "Name#")),
        ("## C# ##", (2, "C#")),
        ("## Name ## more", (2, "Name ## more")),
        ("## #", (2, "")),
        ("##Name", None),
        ("##", None),
        ("# Name", (1, "Name")),
        ("###### Name", (6, "Name")),
        ("####### Name", None),
        ("x ## Name", None),
    ],
)
def test_read_heading(line, expected):
    assert load_module().read_heading(line) == expected


RENAMED = "index line under"
NO_SECTION = (
    "but no section is named exactly '## Needs the maintainer': give the index that heading"
)


@pytest.mark.parametrize(
    "heading",
    [
        "## Needs the maintaner",
        "## Needs me",
        "## Needs the Maintainer",
        "## Needs maintainer",
        "## Needs the maintainer (index)",
        "## Needs the maintainer#",
        "## Need the maintainer",
        "### Needs the maintainer",
        "# Needs the maintainer",
        "###### Needs the maintainer",
        "## Waiting on the maintainer",
        "## Notes for the maintainer",
        "### Blocked",
        "## Links",
        "## Overview",
        "## How this file works",
    ],
)
def test_renamed_index_with_an_entry_fails(tmp_path, heading):
    code, out = with_needs(tmp_path, heading + "\n\n- GM-2: pick\n\n")
    assert_only(
        code, out, f"line 6 is a 'Needs the maintainer' {RENAMED} {heading!r}, {NO_SECTION}"
    )


@pytest.mark.parametrize(
    "broken",
    ["#Needs the maintainer", "####### Needs the maintainer", "    ## Needs the maintainer"],
)
def test_index_under_a_broken_heading_fails(tmp_path, broken):
    # Not a heading at all, so the lines sit above every heading here, and under Links or
    # Overview in a real file.
    code, out = with_needs(tmp_path, broken + "\n- GM-2: pick\n\n")
    assert_only(code, out, f"line 5 is a 'Needs the maintainer' {RENAMED} no heading, {NO_SECTION}")
    section = "## Overview\n\nThe goal.\n\n" + broken + "\n- GM-2: pick\n\n"
    code, out = with_needs(tmp_path, section)
    assert_only(code, out, f"line 9 is a 'Needs the maintainer' {RENAMED} '## Overview', ")


def test_renamed_index_is_reported_once_per_section(tmp_path):
    section = "## Needs me\n\n- GM-2: a\n- GM-3: b\n\n## Also me\n\n- GM-4: c\n\n"
    code, out = with_needs(tmp_path, section)
    assert code == 1 and len(findings(out)) == 2, out
    assert f"line 6 is a 'Needs the maintainer' {RENAMED} '## Needs me'" in findings(out)[0]
    assert f"line 11 is a 'Needs the maintainer' {RENAMED} '## Also me'" in findings(out)[1]


def test_two_headings_with_the_same_name_are_reported_apart(tmp_path):
    section = "## Needs me\n\n- GM-2: a\n\n## Needs me\n\n- GM-3: b\n\n"
    code, out = with_needs(tmp_path, section)
    assert code == 1, out
    assert [f for f in findings(out) if RENAMED in f] == [
        f"line 6 is a 'Needs the maintainer' {RENAMED} '## Needs me', {NO_SECTION}",
        f"line 10 is a 'Needs the maintainer' {RENAMED} '## Needs me', {NO_SECTION}",
    ], out


@pytest.mark.parametrize(
    "heading",
    [
        "## Known issues",
        "## Questions for the maintainer",
        "## Needs the maintaner",
        "### Needs the maintainer",
    ],
)
def test_none_alone_under_another_heading_is_clean(tmp_path, heading):
    # `- none` is ordinary content under most headings, so it never marks a renamed index. A
    # renamed index that lists nothing is caught as soon as it lists a row.
    text = backlog(ready=MROW) + "\n" + heading + "\n\n- none\n"
    assert run(tmp_path, text)[0] == 0


@pytest.mark.parametrize(
    "under",
    [
        "Read the rules first.\n",
        "- ask the maintainer\n- GM-2 is mine\n",
        "- GM-2:x\n- nothing\n",
        "  - GM-2: nested\n",
        "- ZZ\x2d2: another prefix\n",
        "* GM-2: another bullet\n",
        "- GM-02: a leading zero\n",
    ],
)
def test_notes_heading_about_the_maintainer_is_clean(tmp_path, under):
    text = backlog(ready=MROW) + "\n## Notes for the maintainer\n\n" + under
    assert run(tmp_path, text)[0] == 0


@pytest.mark.parametrize("entry", ["* GM-2: x", "  - GM-2: x", "- GM-2:x"])
def test_renamed_index_in_another_bullet_shape_is_a_known_limit(tmp_path, entry):
    # HOW-TO-START's known limits: only `- <ID>: <text>` lines are caught under a renamed heading.
    assert with_needs(tmp_path, "## Need the maintainer\n\n" + entry + "\n\n")[0] == 0


def test_renamed_index_stops_at_the_next_heading(tmp_path):
    section = "## Need the maintainer\n\nprose\n\n## Notes\n\n- none\n\n"
    assert with_needs(tmp_path, section)[0] == 0


def test_renamed_index_entry_directly_under_the_heading_is_caught(tmp_path):
    code, out = with_needs(tmp_path, "## Need the maintainer\n- GM-2: x\n\n")
    assert_only(code, out, f"line 5 is a 'Needs the maintainer' {RENAMED} '## Need the maintainer'")


@pytest.mark.parametrize("next_heading", ["### Sub", "   ## Notes", "# Top"])
def test_renamed_index_names_the_nearest_heading_of_any_level(tmp_path, next_heading):
    section = "## Need the maintainer\n\nprose\n\n" + next_heading + "\n\n- GM-2: x\n\n"
    code, out = with_needs(tmp_path, section)
    assert_only(
        code, out, f"line 10 is a 'Needs the maintainer' {RENAMED} {next_heading.strip()!r}"
    )


def test_hash_without_a_space_is_not_a_heading_end(tmp_path):
    section = "## Need the maintainer\n\n#tag\n- GM-2: x\n\n"
    code, out = with_needs(tmp_path, section)
    assert_only(code, out, f"line 7 is a 'Needs the maintainer' {RENAMED} '## Need the maintainer'")


@pytest.mark.parametrize(
    "heading",
    [
        "## Needs the maintainer ",
        "## Needs the maintainer ##",
        " ## Needs the maintainer",
        "   ## Needs the maintainer",
        "##\tNeeds the maintainer",
        "##  Needs the maintainer",
        "## Needs the maintainer\t#\t",
    ],
)
def test_needs_heading_variants_read_as_the_index(tmp_path, heading):
    assert with_needs(tmp_path, heading + "\n\n- GM-2: pick\n\n")[0] == 0
    code, out = with_needs(tmp_path, heading + "\n\n- none\n\n")
    assert_only(code, out, "GM-2 has Who 'maintainer' but 'Needs the maintainer' does not list it")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("## Ready to build", " ## Ready to build ##"),
        ("## Blocked", "##\tBlocked"),
        ("## In progress", "   ## In progress #"),
        ("## Needs definition", "## Needs definition  "),
    ],
)
def test_every_section_heading_is_read_the_same_way(tmp_path, old, new):
    text = backlog(ready=ROW_TWO).replace(old, new, 1)
    code, out = run(tmp_path, text)
    assert code == 0, out


def test_indented_code_heading_does_not_open_a_section(tmp_path):
    text = backlog(ready=ROW_TWO).replace("## Ready to build", "    ## Ready to build", 1)
    code, out = run(tmp_path, text)
    assert code == 1 and "required section 'Ready to build' is missing or renamed" in out, out


PARKED = "Needs definition: parked under the Deferred line of 2026-11-01; re-check its trigger"
DEFERRED_NOTES = (
    MARKER + "# p notes\n\n## Decisions\n\n"
    "2026-11-01. Deferred: metrics export. Reopens: a second user asks.\n"
)


@pytest.mark.parametrize(
    "nxt",
    [
        PARKED,
        "Ready: re-check the Deferred line of 2026-11-01",
        "Needs definition: Deferred line of 2026-11-01",
    ],
)
@pytest.mark.parametrize(
    "line",
    [
        "2026-11-01. Deferred: metrics export. Reopens: a second user asks.",
        "- 2026-11-01. Deferred: metrics export. Reopens: a second user asks.",
    ],
)
def test_on_hold_row_parked_under_a_deferred_line_may_have_who_agent(tmp_path, nxt, line):
    notes = MARKER + "# p notes\n\n## Decisions\n\n" + line + "\n"
    row = held_row(who="agent", next=nxt)
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row, notes=notes)
    assert code == 0, out


def test_deferred_line_after_a_closed_fence_counts(tmp_path):
    fenced = "```\nexample\n```\n2026-11-01. Deferred"
    notes = DEFERRED_NOTES.replace("2026-11-01. Deferred", fenced)
    row = held_row(who="agent", next=PARKED)
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row, notes=notes)
    assert code == 0, out


def test_fence_roles_name_each_line():
    spec = importlib.util.spec_from_file_location("check_backlog", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    lines = ["a", "~~~", "```", "~~~", "b", "``` x", "c", "```", "d"]
    roles = ["out", "open", "in", "close", "out", "open", "in", "close", "out"]
    assert mod.fence_roles(lines) == roles
    assert mod.outside_fences("\n".join(lines)) == "a\n\n\n\nb\n\n\n\nd"


def load_checker():
    spec = importlib.util.spec_from_file_location("check_backlog", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_tilde_opener_may_hold_a_backtick_in_its_info_string():
    lines = ["~~~ a`b", "x", "~~~", "y"]
    assert load_checker().fence_roles(lines) == ["open", "in", "close", "out"]


@pytest.mark.parametrize("closer", ["```", "``` ", "``` "])
def test_closer_with_other_trailing_whitespace_does_not_close(closer):
    lines = ["```", "x", closer, "y"]
    assert load_checker().fence_roles(lines) == ["open", "in", "in", "in"]


def test_a_closed_code_fence_is_one_finding_at_its_opener(tmp_path):
    text = backlog(ready=ROW_TWO).replace("## Blocked\n", "```\n```\n## Blocked\n", 1)
    code, out = run(tmp_path, text)
    assert_only(code, out, "starts a code fence, which can hide sections and rows")


@pytest.mark.parametrize(
    "opening",
    [
        "~~~\n```\n~~~\n",  # a ``` line inside a ~~~ block, then the real closer
        "````\n```\n````\n",  # a ``` line inside a ```` block
        "```\nx\n`````\n",  # a longer closer closes
        "```\nx\n```  \t\n",  # spaces and tabs after the closer
        "```\nx\n   ```\n",  # a closer indented 3 spaces
        "``` a`b\n",  # a backtick opener with a backtick in its info string is no fence
        "``\n",  # two backticks are no fence
    ],
)
def test_deferred_line_after_a_fence_that_closes_counts(tmp_path, opening):
    notes = DEFERRED_NOTES.replace("2026-11-01. Deferred", opening + "2026-11-01. Deferred")
    row = held_row(who="agent", next=PARKED)
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row, notes=notes)
    assert code == 0, out


def test_on_hold_maintainer_row_may_name_a_deferred_line(tmp_path):
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + held_row(next=PARKED))
    assert code == 0, out


@pytest.mark.parametrize(
    "notes",
    [
        MARKER + "# p notes\n",
        DEFERRED_NOTES.replace("2026-11-01.", "2026-11-02."),
        DEFERRED_NOTES.replace("Deferred:", "Decision:"),
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "  2026-11-01. Deferred"),
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "x 2026-11-01. Deferred"),
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "<!-- 2026-11-01. Deferred") + "-->\n",
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "```\n2026-11-01. Deferred") + "```\n",
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "   ~~~md\n2026-11-01. Deferred") + "~~~\n",
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "```\n2026-11-01. Deferred"),
        # A ``` line inside a ~~~ block, or inside a longer ```` block, does not close it.
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "~~~\n```\n2026-11-01. Deferred") + "~~~\n",
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "````\n```\n2026-11-01. Deferred")
        + "````\n",
        # Text after the closer, or a closer indented 4 spaces, does not close.
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "```\n``` x\n2026-11-01. Deferred"),
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "```\n    ```\n2026-11-01. Deferred"),
        # A Deferred line with no Reopens trigger, or an empty one, does not park a row.
        DEFERRED_NOTES.replace(" Reopens: a second user asks.", ""),
        DEFERRED_NOTES.replace(" Reopens: a second user asks.", " Reopens: "),
        DEFERRED_NOTES.replace(". Reopens:", "; Reopens:"),
        # An unclosed fence runs to the end.
        DEFERRED_NOTES.replace("2026-11-01. Deferred", "~~~\n2026-11-01. Deferred"),
    ],
)
def test_on_hold_agent_row_needs_its_deferred_line_in_the_notes(tmp_path, notes):
    row = held_row(who="agent", next=PARKED)
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row, notes=notes)
    assert_only(
        code,
        out,
        "GM-3 in On hold names the Deferred line of 2026-11-01, but the notes file has no line "
        "'2026-11-01. Deferred: <what>. Reopens: <trigger>'",
    )


@pytest.mark.parametrize(
    ("who", "cells"),
    [
        ("agent", {}),
        ("agent", {"desc": "Parked under the Deferred line of 2026-11-01."}),
        ("agent", {"next": PARKED.replace("Deferred line", "deferred line")}),
        ("agent", {"next": PARKED.replace("Deferred line", "Deferred")}),
        ("agent", {"next": PARKED.replace(" of 2026-11-01", "")}),
        ("agent", {"next": PARKED.replace("2026-11-01", "2026-11")}),
        ("Agent", {"next": PARKED}),
        ("@kphutt", {"next": PARKED}),
        ("", {"next": PARKED}),
    ],
)
def test_on_hold_agent_row_needs_a_next_step_naming_the_deferred_line(tmp_path, who, cells):
    row = held_row(who=who, **cells)
    code, out = with_on_hold(tmp_path, ON_HOLD_HEAD + row, notes=DEFERRED_NOTES)
    assert_only(
        code,
        out,
        f"GM-3 in On hold has Who {who!r}; it must be 'maintainer', or 'agent' with a Next step "
        "that names the Deferred line of <date> it waits on",
    )


def test_parked_agent_row_stays_out_of_needs_the_maintainer(tmp_path):
    held = ON_HOLD_HEAD + held_row(who="agent", next=PARKED)
    text = backlog(next_id="GM-4", ready=MROW, on_hold=held, needs=NEED_HEAD + "- GM-2: a\n\n")
    assert run(tmp_path, text, notes=DEFERRED_NOTES)[0] == 0
    text = text.replace("- GM-2: a\n", "- GM-2: a\n- GM-3: b\n")
    code, out = run(tmp_path, text, notes=DEFERRED_NOTES)
    assert_only(code, out, "GM-3 is listed in 'Needs the maintainer' but its Who is 'agent'")


def test_needs_heading_with_trailing_space_is_the_index(tmp_path):
    code, out = with_needs(tmp_path, "## Needs the maintainer \n\n- GM-2: pick\n\n")
    assert code == 0, out


def test_needs_other_needs_heading_is_not_a_near_miss(tmp_path):
    section = NEED_HEAD + "- GM-2: a\n\n## Needs a name\n\nnotes\n\n"
    assert with_needs(tmp_path, section)[0] == 0


@pytest.mark.parametrize(
    "line",
    [
        "The maintainer decides this.",
        "- GM-2: ask the maintainer",
        "####### Needs the maintainer",
        "#Needs the maintainer",
        "    ## Needs the maintainer",
    ],
)
def test_needs_non_heading_line_mentioning_maintainer_is_clean(tmp_path, line):
    section = NEED_HEAD + "- GM-2: a\n\n## Notes\n\n" + line + "\n\n"
    assert with_needs(tmp_path, section)[0] == 0


@pytest.mark.parametrize("line", ["  - GM-3: a", "\t- GM-3: a", "- GM-3:\ta", "- GM-3:  "])
def test_needs_malformed_line_quotes_the_raw_line(tmp_path, line):
    code, out = with_needs(tmp_path, NEED_HEAD + "- GM-2: a\n" + line + "\n\n")
    assert_only(code, out, f"or '- none': {line!r}")


def test_needs_wrong_prefix_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD + "- GM-2: a\n- ZZ\x2d2: b\n\n")
    assert_only(code, out, "line 7 is not '- <ID>: <what the maintainer must do>'")


@pytest.mark.parametrize(
    "line", ["GM-2: a", "- GM-2 a", "- GM-2:", "- GM-2:a", "- GM-2: ...", "- None", "-none"]
)
def test_needs_malformed_line_fails(tmp_path, line):
    code, out = with_needs(tmp_path, NEED_HEAD + "- GM-2: a\n" + line + "\n\n")
    assert_only(code, out, "is not '- <ID>: <what the maintainer must do>' or '- none'")


def test_needs_empty_section_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD, ready=ROW_TWO)
    assert_only(code, out, "section 'Needs the maintainer' has no lines")


def test_needs_none_beside_rows_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD + "- none\n- GM-2: a\n\n")
    assert_only(code, out, "has '- none' beside listed rows")


def test_needs_none_twice_fails(tmp_path):
    code, out = with_needs(tmp_path, NEED_HEAD + "- none\n- none\n\n", ready=ROW_TWO)
    assert_only(code, out, "has '- none' 2 times")


def test_needs_after_in_progress_fails(tmp_path):
    text = backlog(ready=MROW) + "\n" + NEED_HEAD + "- GM-2: a\n"
    code, out = run(tmp_path, text)
    assert_only(code, out, "section 'Needs the maintainer' must sit after the Next ID line")


def test_needs_before_next_id_fails(tmp_path):
    text = backlog(ready=MROW).replace(MARKER, MARKER + NEED_HEAD + "- GM-2: a\n\n", 1)
    code, out = run(tmp_path, text)
    assert code == 1 and len(findings(out)) == 2, out
    assert "line 6 is not '- <ID>: <what the maintainer must do>'" in findings(out)[0]
    assert "must sit after the Next ID line and before In progress" in findings(out)[1]


def test_needs_twice_fails(tmp_path):
    section = NEED_HEAD + "- GM-2: a\n\n"
    code, out = with_needs(tmp_path, section + section)
    assert_only(code, out, "section 'Needs the maintainer' appears 2 times")


@pytest.mark.parametrize("line", ["- none", "- GM-2: pick"])
def test_needs_skips_a_row_with_the_wrong_cell_count(tmp_path, line):
    ready = "| GM-2 | a | maintainer | d | n |\n"
    code, out = with_needs(tmp_path, NEED_HEAD + line + "\n\n", ready=ready)
    assert_only(code, out, "GM-2 in Ready to build has 5 cells")


@pytest.mark.parametrize("who", ["Maintainer", "**maintainer**", "`maintainer`", "main tainer"])
@pytest.mark.parametrize("line", ["- none", "- GM-2: pick"])
def test_needs_misspelled_maintainer_who_fails(tmp_path, who, line):
    ready = f"| GM-2 | a | {who} | d | n | `run.py` works |\n"
    code, out = with_needs(tmp_path, NEED_HEAD + line + "\n\n", ready=ready)
    expected = [f"GM-2 has Who {who!r}; write 'maintainer'"]
    if line != "- none":  # listed, so the listed direction also names the Who
        listed = (
            f"GM-2 is listed in 'Needs the maintainer' but its Who is {who!r}, not 'maintainer'"
        )
        expected.insert(0, listed)
    assert code == 1 and findings(out) == expected, out


@pytest.mark.parametrize("who", ["Maintainer", "agent", ""])
def test_misspelled_who_is_not_checked_without_the_index(tmp_path, who):
    ready = f"| GM-2 | a | {who} | d | n | `run.py` works |\n"
    assert run(tmp_path, backlog(ready=ready))[0] == 0


def test_needs_table_inside_the_section_is_outside_the_open_sections(tmp_path):
    section = NEED_HEAD + "- none\n\n" + HEAD + "\n"
    code, out = with_needs(tmp_path, section, ready=ROW_TWO)
    assert code == 1 and len(findings(out)) == 3, out
    assert "is outside the open sections (line 8)" in findings(out)[0]


def test_needs_with_features_passes(tmp_path):
    section = NEED_HEAD + "- GM-2: a\n\n"
    features = "## Features\n\n" + FEATURE_HEAD + "| S | o | d | GM-2 |\n\n"
    assert with_needs(tmp_path, section, features=features)[0] == 0


def test_needs_without_a_next_id_line_reports_only_that(tmp_path):
    text = backlog(ready=ROW_TWO, needs=NEED_HEAD + "- none\n\n")
    code, out = run(tmp_path, text.replace("Next ID: GM-3\n", ""))
    assert_only(code, out, "no 'Next ID' line")


def test_needs_without_in_progress_reports_only_that(tmp_path):
    text = backlog(ready=ROW_TWO, needs=NEED_HEAD + "- none\n\n")
    code, out = run(tmp_path, text.replace("## In progress", "## Doing"))
    assert code == 1 and "required section 'In progress' is missing or renamed" in out
    assert not any("must sit after" in f for f in findings(out)), out


# The top rows a cold reader starts from must say where the work is, and when to act.
def with_in_progress(row, ready=ROW_TWO):
    text = backlog(next_id="GM-4", ready=ready)
    return text.replace(f"## In progress\n\n{HEAD}", f"## In progress\n\n{HEAD}{row}", 1)


@pytest.mark.parametrize(
    "bad, good, message",
    [
        (
            "| GM-3 | a | agent | d | Merge if it passes | ok |\n",
            "| GM-3 | a | agent | PR #7 | Merge if it passes | ok |\n",
            "GM-3, the top In progress row, names no PR in its Description or Next step",
        ),
        (
            "| GM-3 | a | agent | d | Merge PR #7, then lift the hold | ok |\n",
            "| GM-3 | a | agent | d | Merge PR #7 once it passes | ok |\n",
            "GM-3, the top In progress row, has a Next step with no condition",
        ),
        (
            "| GM-2 | a | agent | d | n | ok |\n",
            "| GM-2 | a | agent | d | n | [ok](https://example.com/x) |\n",
            "GM-2, the top Ready to build row, names no PR, path or link",
        ),
    ],
)
def test_top_row_that_a_cold_reader_cannot_start_is_a_finding(tmp_path, bad, good, message):
    def place(row):
        return with_in_progress(row) if row.startswith("| GM-3") else backlog(ready=row)

    assert_only(*run(tmp_path, place(bad)), message)
    assert run(tmp_path, place(good))[0] == 0


@pytest.mark.parametrize("cell", ["Waiting on: CI", "When CI passes", "if", "UNTIL", "After"])
def test_each_condition_word_counts(tmp_path, cell):
    row = f"| GM-3 | a | agent | d | PR #7 {cell} | ok |\n"
    assert run(tmp_path, with_in_progress(row))[0] == 0


@pytest.mark.parametrize(
    "cell", ["`a/b`", "`docs/`", "`../up`", "spec.md", "[s](s)", "http://x", "PR #7", "/pull/7"]
)
def test_each_kind_of_place_counts(tmp_path, cell):
    assert run(tmp_path, backlog(ready=f"| GM-2 | a | agent | {cell} | n | ok |\n"))[0] == 0


@pytest.mark.parametrize(
    "cell",
    [
        "e.g. this",
        "i.e. that",
        "PR",
        "a.b9",
        "ab.c9",
        "a/ b",
        "-x.md",
        "/c",
        "Fix the flaky test on Linux/Windows",
        "Decide and/or build it",
    ],
)
def test_text_that_only_looks_like_a_place_is_a_finding(tmp_path, cell):
    code, out = run(tmp_path, backlog(ready=f"| GM-2 | a | agent | {cell} | n | ok |\n"))
    assert_only(code, out, "names no PR, path or link")


def test_only_the_top_rows_are_held_to_it(tmp_path):
    ready = ROW_TWO + "| GM-3 | b | agent | d | n | ok |\n"
    rows = "| GM-4 | a | agent | PR #7 | n when green | ok |\n| GM-5 | b | agent | d | n | ok |\n"
    text = backlog(next_id="GM-6", ready=ready)
    text = text.replace(f"## In progress\n\n{HEAD}", f"## In progress\n\n{HEAD}{rows}", 1)
    assert run(tmp_path, text)[0] == 0


def test_a_top_row_with_the_wrong_cell_count_reports_only_that(tmp_path):
    code, out = run(tmp_path, backlog(ready="| GM-2 | a | agent | d | n |\n"))
    assert_only(code, out, "GM-2 in Ready to build has 5 cells")
    code, out = run(tmp_path, with_in_progress("| GM-3 | a | agent | d | n |\n"))
    assert_only(code, out, "GM-3 in In progress has 5 cells")


@pytest.mark.parametrize("cell", ["pr 7", "PR: 7", "#7", "(#7)", "/pull/7"])
def test_each_pr_spelling_counts_in_the_top_in_progress_row(tmp_path, cell):
    row = f"| GM-3 | a | agent | {cell} | n when green | ok |\n"
    assert run(tmp_path, with_in_progress(row))[0] == 0


@pytest.mark.parametrize("cell", ["&#7;", "a#7", "##7", "#7a", "PR"])
def test_text_that_only_looks_like_a_pr_is_a_finding(tmp_path, cell):
    row = f"| GM-3 | a | agent | {cell} | n when green | ok |\n"
    code, out = run(tmp_path, with_in_progress(row))
    assert_only(code, out, "GM-3, the top In progress row, names no PR")


@pytest.mark.parametrize(
    "cell", ["gift", "notify", "motif", "thereafter", "ifs", "afterwards", "Waiting on CI"]
)
def test_a_condition_word_inside_another_word_is_a_finding(tmp_path, cell):
    code, out = run(tmp_path, with_in_progress(f"| GM-3 | a | agent | #7 | {cell} | ok |\n"))
    assert_only(code, out, "GM-3, the top In progress row, has a Next step with no condition")


def test_only_the_first_table_of_a_section_gives_its_top_row(tmp_path):
    second = f"\n{HEAD}| GM-3 | b | agent | d | n | ok |\n"
    text = backlog(next_id="GM-4", ready=ROW_TWO + second)
    assert_only(*run(tmp_path, text), "section 'Ready to build' has 2 tables, expected 1")
