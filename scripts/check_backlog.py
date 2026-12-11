"""Check a repo's three backlog files. Exit 0 clean, 1 on a finding, 2 on a usage or input error.

Usage: check_backlog.py <project> <PREFIX> [root] [--private-id REGEX] [--private-host HOST]
       [--allow-host HOST] [--private-file PATH]

Each option may repeat, and `--option=value` works too. Any other argument is an error (exit 2).
Every input is checked against the one form it may take, never against a list of bad forms, so
a malformed value exits 2 instead of loading and then matching nothing. `<project>` is ASCII
letters, digits, `.`, `_` and `-`, starting with a letter or digit; `<PREFIX>` is two or three
capital letters; `[root]` is an existing directory. A HOST is two or more dot-separated labels of
ASCII letters, digits and hyphens, with no hyphen at either end of a label; case is folded. A
REGEX must compile, have no space at either end, never match empty text, and hold no anchor
(`^`, `$`, `\\A`, `\\Z`), since it is searched inside each line. A private host that an
`--allow-host` covers is an error, since it could never match. `-h` or `--help` prints help
only as the lone argument, and a flag whose next argument starts with `-` is missing its value:
write such a value as `--option=-value`.

`--private-file PATH` reads private patterns from a file kept outside the repo, so a public repo
never has to write them down. One entry per line, `id:REGEX` or `host:HOST`; blank lines and
lines starting with `#` are skipped. The file is read as UTF-8, a BOM and Windows line endings
are ignored, and a space before or after an entry's kind or value is an error. The
`CHECK_BACKLOG_PRIVATE_FILE` environment variable names one more such file; set but empty, it
is an error. Every file named, by the variable or by the option, adds to `--private-id` and
`--private-host`, and a path named twice is read once. A file inside the checked repo is
refused. An unreadable file or a bad line exits 2. A finding from a file entry names the file
line and never prints the pattern or the text it matched.

Each of the three files must carry one `<!-- backlog-format: N -->` line in its first five
lines, with N in SUPPORTED_FORMATS. A leading `---` frontmatter block is skipped: the window
starts on the line after its closing `---`, a block that does not close within 40 lines is a
finding, and a marker inside the block does not count. A Description may hold at most two
sentences. For HOW-TO-START's resume test, the top In progress row names a PR in its Description
or Next step and a condition in its Next step, and the top Ready to build row names a PR, a path
or a link. An optional `## On hold` section, after Needs definition, holds one table with the
open columns plus Since. Every cell is filled, Who is `maintainer` (or `agent` when the Next step
names the `Deferred line of <date>` it is parked under, and the notes file has a
`<date>. Deferred: <what>. Reopens: <trigger>` line), Since is a date, and Next step starts
`Ready: ` or `Needs definition: ` (a `Ready:` row's Done when never starts `Open:`). Its IDs
are open rows for every other check, and a file without it passes. An optional `## Features`
section, after the Next ID line and before In progress, must hold one table
`Feature | Outcome | Done when | Rows`, every cell filled in and each name once. A Rows cell lists
only open rows, and every open row is listed under exactly one feature. A file without the
section passes. An optional `## Needs the maintainer` section, after the Next ID line and
before In progress, holds `- <ID>: <what to do>` lines or one `- none`: every listed ID is an
open row whose Who is `maintainer`, and every such row is listed. A file without the section
passes unless it has an index line anywhere, which is an index under the wrong heading.
`#` headings are read as Markdown renders them. `--help` prints the kit version.

Every structural assumption the checks rely on is itself checked, so a missing, renamed or
misshapen part is a finding, never a silent skip: section names and counts, table headers and
separator rows, each row's cell count, each row's ID and anchor, the Next ID line, the
Blocks and Blocked by links, and the archive table. No file may point at a private tracker: the
raw text, HTML comments included, is scanned for text matching `--private-id`, and for a URL on
`--private-host` or a built-in hosted-tracker host (minus `--allow-host`). Those are findings. A
phrase such as "see the private ticket" only prints a `check:` note and never changes the exit
code. Columns are looked up by their header name, never by counting from either end. Digits
are ASCII only, and lines are split on "\\n" only.

`main` takes the full argv, program name first, so `main(sys.argv)` is the whole entry point and
tests can call it directly. The script is lint-clean under ruff's default rules plus E, B, F,
SIM, UP and I, and `ruff format --check`, all at 100 columns, so a repo can paste it in unchanged.
"""

import contextlib
import os
import re
import sys
from datetime import date
from pathlib import Path

ID_NUMBER = r"[1-9][0-9]*"  # ASCII only: `\d` also matches fullwidth and other digits
ANCHORED_ID = r"(?:<a id=\"([^\"]*)\"></a>)?({prefix}-" + ID_NUMBER + ")"
OPEN_COLUMNS = ["#", "Item", "Who", "Description", "Next step", "Done when"]
# The layout version each of the three files declares in a `<!-- backlog-format: N -->` line.
# Bump it only for a change that makes an old file fail this script. 1 was the layout with an
# Effort column and the rules block above the tables; 2 drops Effort and puts the rules last;
# 3 keeps outside PRs off the board (they reach a row only through a cited issue). With 4, a
# Features table lists every open row once, and no archived row.
SUPPORTED_FORMATS = {4}
# What to change in a file of an older format, so an old file gets steps, not just a refusal.
UPGRADE_STEPS = {
    3: (
        "set the marker to `<!-- backlog-format: 4 -->` in all three files. Put every open "
        "row (Needs definition, On hold and Research included) in exactly one feature's Rows "
        "cell. Rows cells hold open IDs only, so drop archived IDs. Copy the template's rules "
        "block verbatim, except the prefix, with a source line, and put repo-specific rules "
        "under their own heading. Copy the notes opening line, plus an optional Decisions "
        "section. Update the AGENTS.md backlog step. If your repo keeps its own tests for "
        "check_backlog.py, copy the kit's tests at the same commit."
    ),
}
KIT_VERSION = f"backlogs kit, backlog format {max(SUPPORTED_FORMATS)}"
FORMAT_MARKER = re.compile(rf"<!-- backlog-format: ({ID_NUMBER}) -->")
FORMAT_LIKE = re.compile(r"<!--.*backlog[\s_-]*format", re.I)
FORMAT_WINDOW = 5  # the marker must sit within this many lines, counted after any frontmatter
FRONTMATTER_MAX = 40  # a leading `---` block must close on or before this line
# A Description holds at most this many sentences; the rest belongs in the linked issue or ADR.
MAX_SENTENCES = 2
# A full stop ends a sentence only after a word of at least MIN_WORD letters that is not one of
# these. Fail safe: "U.S.", "p.m." and "No." are never counted, so a good row is never flagged,
# and a short word such as "it." before a new sentence is an accepted miss.
MIN_WORD = 3
SHORT_ABBREVIATIONS = {
    *("etc", "approx", "inc", "ltd", "fig", "corp", "est", "dept", "ave"),
    *("mrs", "prof", "gen", "sen", "rep", "gov", "capt", "sgt", "col", "rev", "hon"),
    *("jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec"),
    *("mon", "tue", "tues", "wed", "thu", "thur", "thurs", "fri", "sat", "sun"),
    *("sec", "vol", "ver", "ref", "esp", "incl", "avg", "min", "max"),
}
# Only a Description longer than this is flagged, whatever its punctuation: a short row is never
# a false positive, and a row that is really long still is.
MIN_FLAG_CHARS = 200
SENTENCE_END = re.compile(r"[.!?][)\]\"']*(?=\s+[A-Z0-9\"'(\[])")
# Format 2 let an outside PR hold a row in In progress by citing it in the Item cell; 3 does not.
_NUM = r"[0-9]+(?![0-9A-Za-z-])"  # no trailing word or hyphen: "PR 2FA", "3-way" are not numbers
OUTSIDE_PR = re.compile(rf"\b(?:PRs?|pull\s+requests?)\b[\s:#-]*#?{_NUM}|/pull/{_NUM}", re.I)
# The top rows of In progress and Ready to build are where a cold reader starts: each must name
# where its work is, a PR, a path or a link, and the top In progress row's Next step says when.
# A PR is `PR #12`, a `/pull/12` link or a bare `#12`, which GitHub links to the PR or issue.
PR_REF = re.compile(rf"{OUTSIDE_PR.pattern}|(?<![\w&#])#{_NUM}", re.I)
PLACE = re.compile(
    r"https?://|\]\(|`[^`\s]*[\w.-]/[^`\s]*`|(?<![\w/.])\.{1,2}/[\w.-]|\b[\w-]{2,}\.[a-z]{1,5}\b"
)
CONDITION = re.compile(r"Waiting on:|\b(?:once|when|if|until|after)\b", re.I)
ARCHIVE_COLUMNS = ["#", "Closed", "Item", "What wrapped up", "Shipped in", "Release"]
# The optional Features section sits between the Next ID line and In progress. Its one table
# groups open rows by the feature they serve: each open row under exactly one feature.
FEATURES = "Features"
FEATURE_COLUMNS = ["Feature", "Outcome", "Done when", "Rows"]
OLD_OUTCOME = "Outcome a user notices"
ACTIVE = ("In progress", "Blocked", "Ready to build")
REQUIRED = (*ACTIVE, "Needs definition")
OPTIONAL = ("Research",)
# The optional On hold section, after Needs definition: work parked until the maintainer says go.
# Its columns are the open columns plus Since, like Blocked. It is not a wait on anyone else, so
# it is not Blocked, and a row's Who is the maintainer, unless the row is parked under a recorded
# Deferred line: then Who is an agent, which re-checks the line's trigger, the row's Next step
# names the line by its date, and the notes file holds that dated line with a Reopens trigger.
ON_HOLD = "On hold"
ON_HOLD_WHO = "maintainer"
DEFERRED_WHO = "agent"
DEFERRED_MARK = "Deferred line"  # an On hold row whose Next step says this may have Who agent
DEFERRED_NAMED = re.compile(rf"{DEFERRED_MARK} of ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})")
# A Deferred line in the notes file, as a bullet or not:
# `<date>. Deferred: <what>. Reopens: <trigger>`
DEFERRED_LINE = re.compile(
    r"^(?:- )?([0-9]{4}-[0-9]{2}-[0-9]{2})\. Deferred: .*?\. Reopens: \S", re.M
)
ON_HOLD_STEPS = ("Ready", "Needs definition")  # a Next step starts with one of these
# The optional Needs the maintainer index, between the Next ID line and In progress.
NEEDS = "Needs the maintainer"
NEEDS_WHO = "maintainer"
# A heading, read the CommonMark way: up to three leading spaces, one to six `#`, a space or a
# tab, then the name, with any closing run of `#` (after a space or a tab) not part of it.
HEADING = re.compile(r" {0,3}(#{1,6})[ \t](.*)")
# The template's empty-table rows: the only rows allowed without an ID, and only in their section.
PLACEHOLDERS = {"In progress": "Nothing in progress", "Blocked": "Nothing blocked"}
# `<!-->` and `<!--->` close themselves; a comment with no `-->` runs to the end of the file.
COMMENT = re.compile(r"<!--(?:-?>|.*?-->|.*)", re.S)
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.*?[^`])\1(?!`)")
# A delimiter row of one or more cells, with at least one pipe: `---|---`, `--- |`, `:-: |`.
DELIMITER_ROW = re.compile(r"(?=[^|]*-)(?=.*\|)[\s:|-]+")
# Hosted trackers whose URLs are findings unless `--allow-host` exempts them. Not exhaustive:
# `--private-host` adds more, and `--private-id` catches an ID whatever the host.
TRACKER_HOSTS = (
    "linear.app",
    "atlassian.net",
    "app.asana.com",
    "shortcut.com",
    "clickup.com",
    "monday.com",
    "trello.com",
    "notion.so",
    "notion.site",
)
# A dotted name, with or without a scheme. The lookbehind stops `notlinear.app` from reading as
# `linear.app`; a name just after a single `/` (a path, not `//host`) is skipped in the code.
HOSTLIKE = re.compile(r"(?<![\w.-])(?:[a-z0-9-]+\.)+[a-z0-9-]+", re.I)
# Before the host scan, as a browser reads a host: the IDNA dots (fullwidth, ideographic and
# halfwidth) become `.`, and zero-width characters and the soft hyphen are dropped.
HOST_SPELLING = str.maketrans(
    {"\uff0e": ".", "\u3002": ".", "\uff61": "."}
    | dict.fromkeys(["\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad"])
)
# `https:/linear.app`: one slash after a scheme still reads as a URL, unlike a path segment.
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:/\Z")
# The one accepted form of a `--private-host`, `--allow-host` or `host:` value: a name HOSTLIKE
# can read, with real DNS label rules. ASCII only, and checked before the value is lowercased,
# since `str.lower()` turns the Kelvin sign into `k`. Case is then folded, as HOSTLIKE ignores it.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
HOST_VALUE = re.compile(rf"{_LABEL}(?:\.{_LABEL})+")
# A project name: the stem of the three file names, so never a path.
PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
EMPTY_MATCH = "matches empty text; it must match the ID itself"
# A phrase that reads like a pointer to a private item. Only a prompt to look, never a finding.
# It spans line breaks and hyphens. Each form needs a lead word or an article, so "skip private
# items" and "private vulnerability reporting" are not hits.
_ARTICLE = r"(?:the|a|an|our)[\s-]+"
_PRIVATE = r"(?:(?:related|linked)[\s-]+)?(?:private|internal)[\s-]+(?:[A-Za-z]+[\s-]+)?"
PRIVATE_POINTER = re.compile(
    r"\b(?:"
    rf"(?:see|per|via|in|at|related|linked|tracked)[\s-]+(?:{_ARTICLE})?{_PRIVATE}"
    r"(?:ticket|tracker|issue|finding|item)s?"
    rf"|{_ARTICLE}{_PRIVATE}(?:ticket|tracker|issue|finding|item|repository|repo)s?"
    rf"|{_ARTICLE}(?:linear|jira|asana|shortcut|clickup|trello|notion)[\s-]+(?:ticket|issue|item)s?"
    r")\b",
    re.I,
)


def check_format(raw: str, name: str, problems: list[str]) -> None:
    """Every kit file declares its layout version once, near the top, in the one allowed form."""
    want = f"`<!-- backlog-format: {max(SUPPORTED_FORMATS)} -->`"
    raw = mask_code_spans(raw.removeprefix("﻿"))  # a BOM is not part of the marker line
    lines = [ln.rstrip("\r") for ln in raw.split("\n")]
    # A leading `---` block is YAML frontmatter: the marker is looked for after it, and the
    # window counts from the line after its closing `---`. One that never closes in time is a
    # finding, never a skip.
    skip = 0
    if lines[0] == "---":
        close = next(
            (i for i, ln in enumerate(lines[1:FRONTMATTER_MAX], start=2) if ln == "---"), 0
        )
        if not close:
            problems.append(
                f"{name}: frontmatter opened on line 1 never closes with --- within "
                f"{FRONTMATTER_MAX} lines"
            )
            return
        skip = close
    found = [(i, ln) for i, ln in enumerate(lines, start=1) if i > skip and FORMAT_LIKE.search(ln)]
    if not found:
        problems.append(f"{name}: backlog-format marker missing: add {want} near the top")
        return
    if len(found) > 1:
        problems.append(f"{name}: {len(found)} backlog-format markers, expected exactly 1")
        return
    line_no, line = found[0]
    m = FORMAT_MARKER.fullmatch(line)
    if m is None:
        problems.append(f"{name}: malformed backlog-format marker {line.strip()!r}; write {want}")
    elif int(m.group(1)) < min(SUPPORTED_FORMATS):
        old = int(m.group(1))
        steps = UPGRADE_STEPS.get(old, "upgrade one format at a time, oldest first")
        problems.append(
            f"{name}: backlog format {old} is older than this script's format "
            f"{max(SUPPORTED_FORMATS)}. To upgrade, {steps}"
        )
    elif int(m.group(1)) not in SUPPORTED_FORMATS:
        problems.append(
            f"{name}: unknown backlog format {m.group(1)}; this script supports "
            f"{sorted(SUPPORTED_FORMATS)}. Re-sync the script or the files from the same kit"
        )
    elif line_no - skip > FORMAT_WINDOW:
        after = " after the frontmatter" if skip else ""
        problems.append(
            f"{name}: backlog-format marker is on line {line_no}; "
            f"move it into the first {FORMAT_WINDOW} lines{after}"
        )


def sentence_count(text: str) -> int:
    """Count sentences in a cell, ignoring links, code spans and doubtful full stops."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = CODE_SPAN.sub(" x ", text)
    if not text.strip():
        return 0
    ends = 1
    for m in SENTENCE_END.finditer(text):
        if text[m.start()] == ".":
            word = re.search("[A-Za-z]+$", text[: m.start()])
            if not word or len(word[0]) < MIN_WORD or word[0].lower() in SHORT_ABBREVIATIONS:
                continue
        ends += 1
    return ends


def mask_code_spans(text: str) -> str:
    """Blank out inline code spans, keeping every offset, so their text is never read as HTML."""
    return "\n".join(
        CODE_SPAN.sub(lambda m: " " * len(m.group(0)), line) for line in text.split("\n")
    )


def comment_spans(raw: str) -> list[tuple[int, int, bool]]:
    """Return (start, end, closed) for every HTML comment, skipping `<!--` inside a code span."""
    masked = mask_code_spans(raw)
    return [(m.start(), m.end(), m.group(0).endswith("-->")) for m in COMMENT.finditer(masked)]


def strip_comments(text: str) -> str:
    """Drop closed HTML comments: sample rows inside them don't count. Line numbers are kept."""
    out, pos = [], 0
    for start, end, closed in comment_spans(text):
        if closed:
            out += [text[pos:start], "\n" * text.count("\n", start, end)]
            pos = end
    return "".join([*out, text[pos:]])


def comments_hiding_rows(raw: str) -> list[int]:
    """Return the 1-based line of every HTML comment that could hide a table row.

    A comment that holds a table row must say it is a sample (it starts with `<!-- sample`), and
    even then it may not touch a table: a row on the line before or after it, or two rows side by
    side inside it. Otherwise a stray comment could hide a real row from readers.
    """
    lines = raw.split("\n")  # not splitlines(): it also splits on form feeds and U+2028

    def is_row(n: int) -> bool:
        return 0 <= n < len(lines) and lines[n].lstrip().startswith("|")

    found = []
    for start, end, closed in comment_spans(raw):
        if not closed:
            continue
        first = raw.count("\n", 0, start)
        last = raw.count("\n", 0, end)
        inside = [n for n in range(first, last + 1) if is_row(n)]
        touches = is_row(first - 1) or is_row(last + 1) or any(is_row(n + 1) for n in inside)
        marked = re.match(r"<!--[ \t]*sample\b", raw[start:end], re.I) is not None
        if inside and (touches or not marked):
            found.append(first + 1)
    return found


def unclosed_comment(raw: str) -> int | None:
    """Return the 1-based line of an HTML comment that never closes, or None."""
    for start, _, closed in comment_spans(raw):
        if not closed:
            return raw.count("\n", 0, start) + 1
    return None


def split_cells(line: str) -> list[str]:
    """Split a table line into cells: one outer pipe off each end, `\\|` is not a divider."""
    body = line.strip()
    body = body[1:] if body.startswith("|") else body
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", body)]


def parse_tables(text: str, name: str, problems: list[str]) -> list[dict]:
    """Return every table in `text` as {line, header, rows}, each row as (line, cells).

    A table is a run of lines that start with `|`. A line the checks would otherwise skip is a
    finding: one indented before its `|`, a non-blank line right after a table (Markdown reads it
    as another row), a table with no leading pipes, an HTML table, a code fence, and a table with
    a missing or misshapen separator row.
    """
    tables: list[dict] = []
    current: list[tuple[int, str]] = []
    lines = text.split("\n")
    roles = fence_roles(lines)
    for i, line in enumerate([*lines, ""]):
        if i < len(roles) and roles[i] == "open":
            problems.append(
                f"{name}: line {i + 1} starts a code fence, which can hide sections and rows"
            )
        if re.search(r"<table\b", mask_code_spans(line), re.I):
            problems.append(f"{name}: line {i + 1} has an HTML table; use a Markdown table")
        is_table = line.lstrip().startswith("|")
        if is_table and not line.startswith("|"):
            problems.append(f"{name}: line {i + 1} starts with spaces before its '|'")
        if is_table:
            current.append((i + 1, line))
            continue
        if DELIMITER_ROW.fullmatch(line):
            problems.append(
                f"{name}: line {i + 1} is a table row that does not start with '|'; "
                "start every table line with '|'"
            )
        if current and line.strip():
            problems.append(
                f"{name}: line {i + 1} continues the table above it without a blank line"
            )
        if current:
            tables.append(parse_table(current, name, problems))
            current = []
    return tables


def parse_table(lines: list[tuple[int, str]], name: str, problems: list[str]) -> dict:
    start, header_line = lines[0]
    header = split_cells(header_line)
    body = lines[1:]
    sep = split_cells(body[0][1]) if body else []
    if not body or not all(re.fullmatch(r":?-+:?", c) for c in sep):
        problems.append(f"{name}: the table at line {start} has no separator row under its header")
    else:
        if len(sep) != len(header):
            problems.append(
                f"{name}: the table at line {start}'s separator row has {len(sep)} cells, "
                f"its header has {len(header)}"
            )
        body = body[1:]
    return {"line": start, "header": header, "rows": [(n, split_cells(t)) for n, t in body]}


def check_rows(table: dict, where: str, prefix: str, placeholder, need_anchor, problems) -> list:
    """Return (id, cells by column name) for each row with an ID; report every row that is off.

    A row whose cell count differs from its header comes back with None for its cells, since
    its columns cannot be trusted. An archive row needs the anchor `<a id="<lowercase id>"></a>`;
    a backlog row may carry one, and then it must match too.
    """
    header = table["header"]
    good = []
    placeholders = 0
    for line_no, cells in table["rows"]:
        id_col = header.index("#") if "#" in header else 0
        first = cells[id_col] if id_col < len(cells) else ""
        m = re.fullmatch(ANCHORED_ID.format(prefix=prefix), first)
        if m is None:
            item_col = header.index("Item") if "Item" in header else -1
            item = cells[item_col] if 0 <= item_col < len(cells) else None
            if first == "" and placeholder is not None and item == placeholder:
                placeholders += 1
                if len(cells) != len(header):
                    problems.append(
                        f"the placeholder row in {where} has {len(cells)} cells, "
                        f"its header has {len(header)}"
                    )
            else:
                problems.append(f"a row in {where} has no valid ID: {first!r} (line {line_no})")
            continue
        anchor, rid = m.group(1), m.group(2)
        if need_anchor and anchor != rid.lower():
            problems.append(f'{rid} in {where} needs the anchor <a id="{rid.lower()}"></a>')
        elif anchor is not None and anchor != rid.lower():
            problems.append(f"{rid} in {where} has the anchor {anchor!r}, expected {rid.lower()!r}")
        if len(cells) != len(header):
            problems.append(
                f"{rid} in {where} has {len(cells)} cells, its header has {len(header)}"
            )
            good.append((rid, None))
            continue
        good.append((rid, dict(zip(header, cells, strict=True))))
    if placeholders and len(table["rows"]) > 1:
        problems.append(f"{where} has a placeholder row beside real rows; delete the placeholder")
    return good


def check_features(table: dict, prefix: str, board: list, known: set, problems: list[str]) -> None:
    """Check the Features table: columns, filled cells, listed IDs, and names used once.

    `board` is every open row's ID, in the order the rows appear in the backlog. A Rows cell
    lists only open rows of this backlog, in any order, and every open row is listed under exactly
    one feature. A row with the wrong cell count is reported and its cells are not read. A table
    with no rows is one finding, never one more per open row.
    """
    if OLD_OUTCOME in table["header"]:
        problems.append(
            f"section '{FEATURES}' uses the old column '{OLD_OUTCOME}'; rename it to 'Outcome', "
            "so the header is Feature | Outcome | Done when | Rows"
        )
        return
    if table["header"] != FEATURE_COLUMNS:
        problems.append(
            f"section '{FEATURES}' has columns {table['header']}, expected {FEATURE_COLUMNS}"
        )
        return
    if not table["rows"]:
        problems.append(f"section '{FEATURES}' has no rows; delete the section")
        return
    open_rows = set(board)
    first_name: dict[str, str] = {}
    repeated: list[str] = []
    listed: dict[str, int] = {}
    unread = False  # a row whose Rows cell could not be read, so coverage is not judged
    for line_no, cells in table["rows"]:
        name = cells[0]
        who = f"feature {name!r}" if re.search(r"\w", name) else f"the feature at line {line_no}"
        if len(cells) != len(FEATURE_COLUMNS):
            problems.append(f"{who} has {len(cells)} cells, its header has {len(FEATURE_COLUMNS)}")
            unread = True
            continue
        for column, cell in zip(FEATURE_COLUMNS[:3], cells, strict=False):
            if not re.search(r"\w", cell):
                problems.append(f"{who} has an empty {column} cell")
        if re.search(r"\w", name):
            key = name.casefold()
            if key in first_name and first_name[key] not in repeated:
                repeated.append(first_name[key])
            first_name.setdefault(key, name)
        if not re.search(r"\w", cells[3]):
            problems.append(
                f"{who} has an empty Rows cell: archive the feature once the maintainer confirms "
                "its Done when held, or list its open rows"
            )
            continue
        tokens = [t.strip() for t in cells[3].split(",")]
        for token in tokens:
            if not re.fullmatch(rf"{prefix}-{ID_NUMBER}", token):
                problems.append(
                    f"{who} lists {token!r}, which is not an ID with the prefix {prefix}"
                )
                unread = True
                continue
            listed[token] = listed.get(token, 0) + 1
            if token in open_rows:
                continue
            if token in known:
                problems.append(
                    f"{who} lists {token}, which is archived: a Rows cell lists only open rows, "
                    "so drop it, and archive the feature if no open row is left"
                )
            else:
                problems.append(
                    f"{who} lists {token}, which is in neither the backlog nor the archive"
                )
    for name in repeated:
        problems.append(f"feature name {name!r} is used more than once")
    for rid, count in listed.items():
        if count > 1:
            problems.append(
                f"{rid} is listed {count} times, but each open row belongs to exactly one "
                "feature, once"
            )
    if unread:
        return
    for rid in board:
        if rid not in listed:
            problems.append(f"{rid} is an open row that no feature lists: add it to one feature")


def check_top_rows(top: dict, problems: list[str]) -> None:
    """Check the first row of In progress and of Ready to build, which a cold reader starts from.

    `top` maps each section to its first (id, cells) pair, taken only from a table whose header
    is the expected one; a row whose cells could not be read is already reported and is skipped.
    """
    rid, cells = top.get("In progress", (None, None))
    if cells is not None:
        if not any(PR_REF.search(cells[k]) for k in ("Description", "Next step")):
            problems.append(
                f"{rid}, the top In progress row, names no PR in its Description or Next step"
            )
        if not CONDITION.search(cells["Next step"]):
            problems.append(
                f"{rid}, the top In progress row, has a Next step with no condition "
                "(Waiting on:, once, when, if, until or after)"
            )
    rid, cells = top.get("Ready to build", (None, None))
    if cells is not None and not any(PR_REF.search(c) or PLACE.search(c) for c in cells.values()):
        problems.append(f"{rid}, the top Ready to build row, names no PR, path or link")


def read_heading(line: str) -> tuple[int, str] | None:
    """A heading line's level and name, or None when the line is not a heading.

    `## Name`, ` ## Name`, `##<tab>Name` and `## Name ##` all read as (2, "Name").
    """
    m = HEADING.fullmatch(line)
    if m is None:
        return None
    return len(m.group(1)), re.sub(r"(?:^|[ \t])#+$", "", m.group(2).strip()).strip()


FENCE_LINE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")


def fence_roles(lines: list[str]) -> list[str]:
    """Each line's role as CommonMark reads it: "open", "close", "in" or "out".

    An opener is 3 or more backticks or tildes, up to 3 spaces in; a backtick opener's info string
    holds no backtick. A closer is the same character, at least as long, up to 3 spaces in, with
    only spaces or tabs after it. A fence never closed runs to the end of the text.
    """
    roles, opener = [], ""
    for line in lines:
        m = FENCE_LINE.match(line)
        if not opener:
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                opener = m.group(1)
                roles.append("open")
            else:
                roles.append("out")
        elif (
            m
            and m.group(1)[0] == opener[0]
            and len(m.group(1)) >= len(opener)
            and not m.group(2).strip(" \t")
        ):
            opener = ""
            roles.append("close")
        else:
            roles.append("in")
    return roles


def outside_fences(text: str) -> str:
    """The text with each fence line and each line inside a code fence blanked."""
    lines = text.split("\n")
    roles = fence_roles(lines)
    return "\n".join(line if role == "out" else "" for line, role in zip(lines, roles, strict=True))


def index_entry(text: str, prefix: str) -> re.Match | None:
    """A whole `- <ID>: <what to do>` line of the Needs the maintainer index, or None."""
    return re.fullmatch(rf"- ({prefix}-{ID_NUMBER}): +(.*)", text)


def check_on_hold(table: dict, found: list, deferred: set, problems: list[str]) -> None:
    """Check the On hold rows: at least one, every cell filled, Who, a Since date, a Next step.

    Who is the maintainer, or an agent when the Next step names the Deferred line the row is
    parked under by its date and `deferred`, the dates of the notes file's Deferred lines, holds
    that date. A row with the wrong cell count is already reported by check_rows and comes back
    unread.
    """
    if not table["rows"]:
        problems.append(f"section '{ON_HOLD}' has no rows; delete the section")
    for rid, cells in found:
        if cells is None:
            continue
        for column, cell in cells.items():
            if column not in ("Who", "Since") and not re.search(r"\w", cell):
                problems.append(f"{rid} in {ON_HOLD} has an empty {column} cell")
        who = cells.get("Who")
        named = DEFERRED_NAMED.search(cells.get("Next step", ""))
        if who == DEFERRED_WHO and named and named.group(1) not in deferred:
            problems.append(
                f"{rid} in {ON_HOLD} names the {DEFERRED_MARK} of {named.group(1)}, but the notes "
                f"file has no line '{named.group(1)}. Deferred: <what>. Reopens: <trigger>'"
            )
        elif who != ON_HOLD_WHO and not (who == DEFERRED_WHO and named):
            problems.append(
                f"{rid} in {ON_HOLD} has Who {who!r}; it must be {ON_HOLD_WHO!r}, or "
                f"{DEFERRED_WHO!r} with a Next step that names the {DEFERRED_MARK} of <date> "
                "it waits on"
            )
        if not is_date(cells.get("Since", "")):
            problems.append(f"{rid} in {ON_HOLD} has no Since date (YYYY-MM-DD)")
        step = cells.get("Next step", "")
        kind = next((k for k in ON_HOLD_STEPS if re.match(rf"{k}: +\w", step)), None)
        if kind is None and re.search(r"\w", step):
            problems.append(
                f"{rid} in {ON_HOLD} has a Next step that starts with neither "
                "'Ready: ' nor 'Needs definition: ' followed by text"
            )
        elif kind == "Ready" and re.match(r"\W*open\s*:", cells.get("Done when", ""), re.I):
            problems.append(
                f"{rid} in {ON_HOLD} says Ready: but its Done when is Open:, "
                "which is not a runnable check; say Needs definition: instead"
            )


def check_needs(
    lines: list[tuple[int, str]], open_cells: dict, known: set, prefix: str, problems: list[str]
) -> None:
    """Check the Needs the maintainer index against the rows' Who cells, in both directions.

    `lines` is the section's (line number, text) pairs. The index holds `- <ID>: <what to do>`
    lines or one `- none`. Every listed ID must be an open row whose Who is the maintainer, and
    every open row whose Who is the maintainer must be listed. A row whose cells could not be
    read (wrong cell count) is already reported and is skipped.
    """
    listed: dict[str, int] = {}
    none_lines = 0
    for line_no, text in lines:
        if not text.strip():
            continue
        m = index_entry(text, prefix)
        if text.strip() == "- none":
            none_lines += 1
        elif m is None or not re.search(r"\w", m.group(2)):
            problems.append(
                f"section '{NEEDS}' line {line_no} is not '- <ID>: <what the maintainer must "
                f"do>' or '- none': {text!r}"
            )
        else:
            listed[m.group(1)] = listed.get(m.group(1), 0) + 1
    if not any(t.strip() for _, t in lines):
        problems.append(f"section '{NEEDS}' has no lines; write '- none' or list the rows")
    if none_lines and listed:
        problems.append(f"section '{NEEDS}' has '- none' beside listed rows; drop one of them")
    if none_lines > 1:
        problems.append(f"section '{NEEDS}' has '- none' {none_lines} times")
    for rid, count in listed.items():
        if count > 1:
            problems.append(f"{rid} is listed {count} times in '{NEEDS}', expected once")
        if rid not in open_cells:
            why = "archived" if rid in known else "in neither the backlog nor the archive"
            problems.append(f"{rid} is listed in '{NEEDS}' but is not an open row: it is {why}")
        elif open_cells[rid] is not None and open_cells[rid].get("Who") != NEEDS_WHO:
            problems.append(
                f"{rid} is listed in '{NEEDS}' but its Who is {open_cells[rid].get('Who')!r}, "
                f"not {NEEDS_WHO!r}"
            )
    for rid, cells in open_cells.items():
        who = "" if cells is None else cells.get("Who", "")
        if who != NEEDS_WHO and re.sub(r"[`*_\s]", "", who).lower() == NEEDS_WHO:
            # A misspelled Who would drop the row from both directions of this check.
            problems.append(f"{rid} has Who {who!r}; write {NEEDS_WHO!r}")
        if cells is not None and cells.get("Who") == NEEDS_WHO and rid not in listed:
            problems.append(
                f"{rid} has Who {NEEDS_WHO!r} but '{NEEDS}' does not list it: add "
                f"'- {rid}: <what the maintainer must do>'"
            )


def is_date(text: str) -> bool:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def check_links(
    rows: dict, open_ids: set, prefix: str, problems: list[str], sections: dict | None = None
) -> None:
    """Check every `Blocks <ID>, <ID>` and `Blocked by <ID>, <ID>` both ways.

    A clause ends its cell, its sentence or its brackets (a period or `)` follows it). A link-like
    word followed by an ID in any other spelling, such as lowercase, a colon, "and", `Blocked-by`,
    `Blocked on` or `Depends on`, is a finding, so a link is never silently skipped. The word
    alone, as in "code blocks", is plain prose. With `sections` (row ID to section name), a row in
    In progress or Ready to build that is Blocked by an On hold row is a finding, since agents
    must never wait on a row they cannot pick.
    """
    sections = sections or {}
    ref = rf"{prefix}-{ID_NUMBER}"
    clause = re.compile(rf"\b(Blocks|Blocked by) ({ref}(?:, {ref})*)(?=[.)]|$)")
    near_miss = re.compile(
        rf"\b(?:block(?:s|ed|ing)?|depends?)(?:[\s_-]+(?:by|on))?[\s:_(-]*{prefix}-", re.I
    )
    links: dict[str, dict[str, list[str]]] = {}
    for rid, cells in rows.items():
        found: dict[str, list[str]] = {"Blocks": [], "Blocked by": []}
        malformed = False
        for cell in cells.values():
            for m in clause.finditer(cell):
                found[m.group(1)] += m.group(2).split(", ")
            rest = clause.sub("", cell)
            malformed |= near_miss.search(rest) is not None
        if malformed:
            problems.append(
                f"{rid} has a Blocks or Blocked by that is not 'Blocks <ID>, <ID>' or "
                "'Blocked by <ID>, <ID>' at the end of a cell, sentence or brackets"
            )
        links[rid] = found
    for rid, found in links.items():
        for target in found["Blocks"]:
            if target not in open_ids:
                problems.append(f"{rid} says it blocks {target}, which is not an open row")
            elif target in links and rid not in links[target]["Blocked by"]:
                problems.append(
                    f"{rid} says it blocks {target}, which has no matching 'Blocked by {rid}'"
                )
        for source in found["Blocked by"]:
            if sections.get(source) == ON_HOLD and sections.get(rid) in (
                "In progress",
                "Ready to build",
            ):
                problems.append(
                    f"{rid} is Blocked by {source}, which is on hold: move {rid} to On hold too, "
                    "or drop the link"
                )
            if source not in open_ids:
                problems.append(f"{rid} says it is blocked by {source}, which is not an open row")
            elif source in links and rid not in links[source]["Blocks"]:
                problems.append(
                    f"{rid} says it is blocked by {source}, which has no matching 'Blocks {rid}'"
                )


def host_problem(host: str) -> str | None:
    """Why `host` is not a host name HOSTLIKE could read from a file, or None. Never quotes it.

    The only accepted form is two or more labels joined by dots, each label ASCII letters, digits
    and hyphens, with no hyphen at either end of a label. Anything else could never match, so it
    is refused. The reason names a common slip, as a hint; the form itself is the rule.
    """
    if HOST_VALUE.fullmatch(host):
        return None
    if "://" in host:
        return "not a scheme"
    if "*" in host:
        return "not a wildcard (a name already matches its subdomains)"
    if ":" in host:
        return "not a port"
    return (
        "two or more dot-separated labels of ASCII letters, digits and hyphens, "
        "with no dot or hyphen at either end of a label"
    )


def id_problem(value: str) -> str | None:
    """Why `value` is not a usable private ID pattern, or None. Never quotes it.

    It must be a regular expression that compiles, has no space at either end, and cannot match
    empty text (a pattern that does would point at every line, or at none).
    """
    if not value:
        return "needs a valid regular expression"
    if value != value.strip():
        return "has a space at its start or end; write \\s or [ ] inside the pattern instead"
    try:
        rule = re.compile(value)
    except re.error:
        return "needs a valid regular expression"
    if rule.search("") is not None:
        return EMPTY_MATCH
    if has_anchor(value):
        return (
            "has an anchor (^, $, \\A or \\Z); patterns are searched inside each line, "
            "so an anchor would miss an ID with text around it"
        )
    return None


def has_anchor(pattern: str) -> bool:
    """True if `pattern` holds `^`, `$`, `\\A`, `\\Z` or `\\z` outside a character class.

    An escaped `\\^` or `\\$` and a `^` or `$` inside `[...]` are literal text, so they pass.
    `\\A` and `\\Z` do not compile inside a class, so any one found is an anchor.
    """
    i, in_class = 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\":
            if pattern[i + 1 : i + 2] in ("A", "Z", "z"):
                return True
            i += 2
            continue
        if in_class:
            in_class = c != "]"
        elif c == "[":
            i += 1
            i += pattern.startswith("^", i)  # a negated class
            i += pattern.startswith("]", i)  # a `]` first in a class is literal
            in_class = True
            continue
        elif c in "^$":
            return True
        i += 1
    return False


def empty_match_line(rule: re.Pattern, raw: dict) -> str | None:
    """Where `rule` matches empty text in the files, as 'file line N', or None.

    A pattern such as `\\b` passes the load-time check, since it needs text around it, so the
    scan looks for an empty match in the files themselves.
    """
    for name, text in raw.items():
        for line_no, line in enumerate(text.split("\n"), start=1):
            if any(m.start() == m.end() for m in rule.finditer(line)):
                return f"{name} line {line_no}"
    return None


def host_in(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def check_private_pointers(raw: str, name: str, opts: dict, problems: list[str], notes: list[str]):
    """Scan the raw text, comments included, since the file is public as written.

    A match for `--private-id`, or a URL on a private or built-in tracker host that is not
    allowed, is a finding. A pointer-like phrase is only a note.
    """
    hosts = [*TRACKER_HOSTS, *opts["private_host"]]
    for line_no, line in enumerate(raw.split("\n"), start=1):
        found = [m.group(0) for r in opts["private_id"] for m in r.finditer(line)]
        # A rule from a private file is named by its source and line, never by what it matched.
        found += [f"{label} line {n}" for r, n, label in opts["file_id"] if r.search(line)]
        seen = line.translate(HOST_SPELLING)  # what a browser would read as the host
        for m in HOSTLIKE.finditer(seen):
            before = seen[: m.start()]
            if before.endswith("/") and not before.endswith("//") and not SCHEME.search(before):
                continue  # `x/linear.app`: a path segment, not a host
            host = m.group(0).lower()
            if host_in(host, opts["allow_host"]):
                continue
            if host_in(host, hosts):
                found.append(host)
            found += [f"{lb} line {n}" for h, n, lb in opts["file_host"] if host_in(host, [h])]
        for what in found:
            problems.append(
                f"{name}: line {line_no} points at a private tracker item ({what!r}); "
                "a public row must stand on its own"
            )
    for m in PRIVATE_POINTER.finditer(raw):
        line_no = raw.count("\n", 0, m.start()) + 1
        notes.append(
            f"check: {name}: line {line_no} reads like a pointer to a private item "
            f"({' '.join(m.group(0).split())!r}); confirm the row stands on its own"
        )


def repo_top(root: Path) -> Path | None:
    """The git work tree holding `root` (a `.git` entry in it or a parent), or None."""
    here = root.resolve()
    return next((d for d in (here, *here.parents) if (d / ".git").exists()), None)


def load_private_file(path: str, label: str, opts: dict, root: Path) -> str | None:
    """Add the entries of a private file to `opts`, or return the error to print (exit 2).

    A file inside the checked repo is refused, since a committed pattern file is the leak this
    option exists to prevent. Errors name the source (`label`) and the line, never the path and
    never the line's text: the path may be private and the line is the private pattern.
    """
    top = repo_top(root)
    try:
        if top is not None and Path(path).resolve().is_relative_to(top):
            return f"{label} must be outside the repository, so the list is never committed"
    except (OSError, ValueError):
        return f"{label} could not be read"
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):  # ValueError covers UnicodeDecodeError
        return f"{label} could not be read"
    before = len(opts["file_id"]) + len(opts["file_host"])
    for line_no, line in enumerate(text.split("\n"), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        kind, _, value = line.partition(":")
        where = f"{label} line {line_no}"
        if kind not in ("id", "host"):
            return f"{where} must be id:REGEX or host:HOST, with nothing before or after it"
        if kind == "id":
            if problem := id_problem(value):
                return f"{where} {problem}"
            opts["file_id"].append((re.compile(value), line_no, label))
        elif problem := host_problem(value):
            return f"{where} needs a host name such as example.com, {problem}"
        else:
            opts["file_host"].append((value.lower(), line_no, label))
    if len(opts["file_id"]) + len(opts["file_host"]) == before:
        return f"{label} has no rules, so it would check nothing; add id: or host: lines"
    return None


HELP = f"""{KIT_VERSION}

usage: check_backlog.py <project> <PREFIX> [root] [options]

Checks <project>-backlog.md, <project>-archive.md and <project>-notes.md in [root] (default .).
Exit 0 when clean, 1 on findings, 2 on a usage or input error.

arguments:
  <project>            ASCII letters, digits, '.', '_' and '-', starting with a letter or digit
  <PREFIX>             two or three capital letters A-Z
  [root]               an existing directory

options (each may repeat; --option=value works too):
  -h, --help           print this help and exit 0; only on its own, with no other argument
  --private-id REGEX   fail on text matching REGEX anywhere in a line: a valid pattern with
                       no anchor (^, $, \\A, \\Z), no space at either end, and no match on
                       empty text
  --private-host HOST  fail on a URL on HOST or a subdomain of it; no --allow-host may cover it
  --allow-host HOST    exempt a public page on HOST or a subdomain of it
  --private-file PATH  read id:REGEX and host:HOST lines from a file outside the repository;
                       a file with no rules is an error; adds to CHECK_BACKLOG_PRIVATE_FILE

A HOST is two or more labels joined by dots, such as example.com. Each label is ASCII letters,
digits and hyphens, with no hyphen at either end. Case does not matter. Anything else, such as
a scheme, a port, a path, a wildcard, a trailing dot or a space, is an error. A one-word
intranet host such as jira is not a HOST: match it with --private-id instead.

A flag's value is the next argument unless that starts with '-'; then the value is missing,
which is an error. Write a value that starts with '-' as --option=value.

environment:
  CHECK_BACKLOG_PRIVATE_FILE  one more --private-file, read as well as every flag;
                              set but empty is an error

A finding or an error about a private rule names where the rule came from, never the file's
path or name and never the pattern: CHECK_BACKLOG_PRIVATE_FILE, or `--private-file #N` for the
Nth --private-file in argument order, with `line L` for a line in it. A rule from the command
line is `--private-id #N` or `--private-host #N`."""
USAGE = (
    "usage: check_backlog.py <project> <PREFIX> [root] [--private-id REGEX] "
    "[--private-host HOST] [--allow-host HOST] [--private-file PATH]"
)
OPTIONS = {
    "--private-id": "private_id",
    "--private-host": "private_host",
    "--allow-host": "allow_host",
    "--private-file": "private_file",
}
VALUE_OF = {
    "--private-id": "a valid regular expression",
    "--private-host": "a host name such as example.com",
    "--allow-host": "a host name such as example.com",
    "--private-file": "a path",
}


def parse_args(argv: list[str]) -> tuple[list[str], dict] | str:
    """Split argv into positionals and options, or return the text to print.

    Each argument is read once, in order: a flag's value is never also read as a flag, so a
    value of `-h` can never turn into a request for help. HELP comes back only for a lone
    `-h` or `--help`; anything else returned as a string is an error (exit 2).
    """
    opts: dict = {key: [] for key in (*OPTIONS.values(), "file_id", "file_host")}
    positional = [argv[0]] if argv else []
    rest = iter(argv[1:])
    for arg in rest:
        if arg in ("-h", "--help"):
            if len(argv) != 2:
                return f"{arg} prints help only on its own; drop the other arguments, or drop {arg}"
            return HELP
        if not arg.startswith("-"):
            positional.append(arg)
            continue
        flag, has_value, value = arg.partition("=")
        if flag not in OPTIONS:
            return f"unknown argument: {arg}"
        if not has_value:
            value = next(rest, None)
            if value is None or value.startswith("-"):
                return (
                    f"{flag} needs {VALUE_OF[flag]}; write one that starts with '-' as {flag}=VALUE"
                )
        key = OPTIONS[flag]
        if key == "private_id":
            if problem := id_problem(value):
                return f"--private-id #{len(opts[key]) + 1} {problem}"
            opts[key].append(re.compile(value))
        elif key == "private_file":
            if not value:
                return "--private-file needs a path"
            opts[key].append(value)
        elif problem := host_problem(value):
            nth = f" #{len(opts[key]) + 1}" if key == "private_host" else ""
            return f"{flag}{nth} needs a host name such as example.com, {problem}"
        else:
            opts[key].append(value.lower())
    return positional, opts


def main(argv: list[str]) -> int:
    # Findings quote file text, which may hold characters a Windows console code page lacks.
    with contextlib.suppress(AttributeError, OSError, ValueError):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parsed = parse_args(argv)
    if parsed is HELP:
        print(HELP)
        return 0
    if isinstance(parsed, str):
        print(parsed)
        return 2
    args, opts = parsed
    if not 3 <= len(args) <= 4:
        print(USAGE)
        return 2
    project, prefix = args[1], args[2]
    if not PROJECT.fullmatch(project):
        print(
            "project must be ASCII letters, digits, '.', '_' and '-', starting with a letter "
            f"or digit, got {project!r}"
        )
        return 2
    if not re.fullmatch(r"[A-Z]{2,3}", prefix):
        print(f"prefix must be two or three capital letters, got {prefix!r}")
        return 2
    prefix = re.escape(prefix)
    root_arg = args[3] if len(args) > 3 else "."
    root = Path(root_arg)
    if not root_arg or not root.is_dir():
        print(f"root must be an existing directory, got {root_arg!r}")
        return 2
    env_file = os.environ.get("CHECK_BACKLOG_PRIVATE_FILE")
    if env_file == "":
        print("CHECK_BACKLOG_PRIVATE_FILE is set but empty; unset it or name a file")
        return 2
    # The variable and every --private-file all apply; a path named twice is read once.
    # Each is labelled by its source, never its path: `--private-file #n` counts the flags in
    # argument order, so a path named twice keeps the label of its first mention.
    sources = [("CHECK_BACKLOG_PRIVATE_FILE", env_file)] if env_file else []
    sources += [(f"--private-file #{i}", x) for i, x in enumerate(opts["private_file"], start=1)]
    labelled: dict[str, str] = {}
    for label, x in sources:
        labelled.setdefault(str(Path(x).resolve()), label)
    for path, label in labelled.items():
        error = load_private_file(path, label, opts, root)
        if error:
            print(error)
            return 2
    # A private host inside an allowed one is exempted before it is checked, so it never matches.
    pairs = [(f"--private-host #{i}", h) for i, h in enumerate(opts["private_host"], start=1)]
    pairs += [(f"{lb} line {n}", h) for h, n, lb in opts["file_host"]]
    for where, host in pairs:
        if host_in(host, opts["allow_host"]):
            print(f"{where} names a host an --allow-host covers, so it could never match")
            return 2
    files = {k: root / f"{project}-{k}.md" for k in ("backlog", "archive", "notes")}
    missing = [str(p) for p in files.values() if not p.is_file()]
    if missing:
        print("missing:", ", ".join(missing))
        return 2

    raw = {}
    for k, p in files.items():
        try:
            raw[k] = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            print(f"{p.name} is not valid UTF-8")
            return 2
    rules = [(f"--private-id #{i}", r) for i, r in enumerate(opts["private_id"], start=1)]
    rules += [(f"{lb} line {n}", r) for r, n, lb in opts["file_id"]]
    for where, rule in rules:
        if spot := empty_match_line(rule, {files[k].name: raw[k] for k in raw}):
            print(f"{where} {EMPTY_MATCH} (it does at {spot})")
            return 2

    problems: list[str] = []
    notes: list[str] = []
    for k, p in files.items():
        if not raw[k].strip():
            problems.append(f"{p.name} is empty")
        line_no = unclosed_comment(raw[k])
        if line_no is not None:
            problems.append(
                f"{p.name}: the HTML comment at line {line_no} never closes, which hides "
                "everything after it"
            )
    for k, p in files.items():
        check_format(raw[k], p.name, problems)
    for k in ("backlog", "archive"):
        for line_no in comments_hiding_rows(raw[k]):
            problems.append(
                f"{files[k].name}: the HTML comment at line {line_no} holds a table row without "
                "a leading '<!-- sample' marker, or touches a table, which can hide rows"
            )

    backlog = strip_comments(raw["backlog"])
    archive = strip_comments(raw["archive"])
    # A Deferred line counts only as written text: not in a comment, not in a code fence.
    deferred = set(DEFERRED_LINE.findall(outside_fences(strip_comments(raw["notes"]))))
    for k, p in files.items():
        check_private_pointers(raw[k], p.name, opts, problems, notes)
    rows: list[tuple[str, dict | None]] = []  # (id, cells by column name) from every table
    section_of: dict[str, str] = {}
    top: dict[str, tuple] = {}  # each section's first row with an ID

    # The backlog: each section by name, each table in the section it sits in.
    backlog_lines = backlog.split("\n")
    headings = [
        (i, h[1])
        for i, line in enumerate(backlog_lines, start=1)
        if (h := read_heading(line)) is not None and h[0] == 2
    ]
    names = [n for _, n in headings]
    for name in sorted(set(names)):
        if names.count(name) > 1:
            problems.append(f"section '{name}' appears {names.count(name)} times")
    for required in REQUIRED:
        if required not in names:
            problems.append(f"required section '{required}' is missing or renamed")
    by_section: dict[str, list[dict]] = {}
    for table in parse_tables(backlog, files["backlog"].name, problems):
        above = [n for i, n in headings if i < table["line"]]
        section = above[-1] if above else None
        if section not in (*REQUIRED, *OPTIONAL, ON_HOLD, FEATURES):
            place = f"in section '{section}'" if section else "before the first section"
            problems.append(f"a table {place} is outside the open sections (line {table['line']})")
            continue
        by_section.setdefault(section, []).append(table)
    feature_tables = by_section.pop(FEATURES, [])
    if FEATURES in names and len(feature_tables) != 1:
        problems.append(f"section '{FEATURES}' has {len(feature_tables)} tables, expected 1")
    for section, tables in by_section.items():
        if len(tables) > 1:
            problems.append(f"section '{section}' has {len(tables)} tables, expected 1")
        expected = [*OPEN_COLUMNS, "Since"] if section in ("Blocked", ON_HOLD) else OPEN_COLUMNS
        for table in tables:
            if table["header"] != expected:
                problems.append(
                    f"section '{section}' has columns {table['header']}, expected {expected}"
                )
            placeholder = PLACEHOLDERS.get(section)
            found = check_rows(table, section, prefix, placeholder, False, problems)
            rows += found
            section_of.update({rid: section for rid, _ in found})
            if found and table["header"] == expected:
                top.setdefault(section, found[0])
            for rid, cells in found:
                if (
                    cells is not None
                    and len(cells.get("Description", "")) > MIN_FLAG_CHARS
                    and sentence_count(cells.get("Description", "")) > MAX_SENTENCES
                ):
                    problems.append(
                        f"{rid} in {section} has a Description of more than "
                        f"{MAX_SENTENCES} sentences; move the detail to the issue or ADR"
                    )
            for rid, cells in found:
                if section == "In progress" and cells and OUTSIDE_PR.search(cells.get("Item", "")):
                    problems.append(
                        f"{rid} in In progress cites a PR in its Item cell; only our own open "
                        "PRs put a row there, through their Closes: line"
                    )
            if section == ON_HOLD and len(tables) == 1 and table["header"] == expected:
                check_on_hold(table, found, deferred, problems)
            if section not in ACTIVE:
                continue
            # Every active row needs a Done when with words in it, and a Blocked row its Since.
            for rid, cells in found:
                if cells is None:
                    continue
                if not re.search(r"\w", cells.get("Done when", "x")):
                    problems.append(f"{rid} in {section} has no Done when")
                if section == "Blocked" and not is_date(cells.get("Since", "2000-01-01")):
                    problems.append(f"{rid} in Blocked has no Since date (YYYY-MM-DD)")
    for required in (*REQUIRED, ON_HOLD):
        if required in names and required not in by_section:
            problems.append(f"section '{required}' has 0 tables, expected 1")
    check_top_rows(top, problems)
    board = [rid for rid, _ in rows]  # every open row, in the order it appears in the backlog
    open_ids = set(board)
    open_cells = dict(rows)  # every open row's cells by column name, None when unreadable
    check_links({r: c for r, c in rows if c is not None}, open_ids, prefix, problems, section_of)

    # The archive: one table with the template's header (Release is optional), every row dated.
    archive_tables = parse_tables(archive, files["archive"].name, problems)
    if len(archive_tables) != 1:
        problems.append(f"{files['archive'].name} has {len(archive_tables)} tables, expected 1")
    for table in archive_tables:
        if table["header"] not in (ARCHIVE_COLUMNS, ARCHIVE_COLUMNS[:-1]):
            problems.append(
                f"{files['archive'].name} has columns {table['header']}, "
                f"expected {ARCHIVE_COLUMNS} (Release is optional)"
            )
        found = check_rows(table, files["archive"].name, prefix, None, True, problems)
        rows += found
        for rid, cells in found:
            if cells is not None and not is_date(cells.get("Closed", "2000-01-01")):
                problems.append(f"{rid} in {files['archive'].name} has no Closed date (YYYY-MM-DD)")

    ids = [rid for rid, _ in rows]
    if len(feature_tables) == 1:
        check_features(feature_tables[0], prefix, board, set(ids), problems)
    # Without the index section, an index line anywhere is a renamed or broken index heading,
    # which would turn the check off unseen. A heading typed `#Needs ...` is not one, so its lines
    # fall under Links or Overview: no section is exempt. `- none` alone does not count, since a
    # `## Known issues` section over `- none` is ordinary content. One finding per section.
    if NEEDS not in names:
        heading, seen = (0, "no heading"), set()
        for n, text in enumerate(backlog_lines, start=1):
            if read_heading(text) is not None:
                heading = (n, repr(text.strip()))
            elif heading not in seen and index_entry(text, prefix):
                seen.add(heading)
                problems.append(
                    f"line {n} is a '{NEEDS}' index line under {heading[1]}, but no section "
                    f"is named exactly '## {NEEDS}': give the index that heading"
                )
    else:
        start = next(i for i, n in headings if n == NEEDS)
        end = min([i for i, _ in headings if i > start], default=None)
        body = [
            (n, t)
            for n, t in enumerate(backlog_lines, start=1)
            if n > start and (end is None or n < end)
        ]
        check_needs(body, open_cells, set(ids), prefix, problems)
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        problems.append(f"an ID is used twice: {dupes}")

    nums = sorted(int(i.split("-")[1]) for i in ids)
    if nums and set(nums) != set(range(1, nums[-1] + 1)):
        gaps = sorted(set(range(1, nums[-1] + 1)) - set(nums))
        problems.append(f"IDs missing from both backlog and archive: {gaps}")

    next_ids = []
    next_lines = []
    for line_no, line in enumerate(backlog.split("\n"), start=1):
        if not re.match(r"[\W_]*next[\W_]*id\b", line, re.I):
            continue
        next_lines.append(line_no)
        m = re.fullmatch(rf"Next ID: {prefix}-({ID_NUMBER})\s*", line)
        if m is None:
            problems.append(f"malformed Next ID line: {line.strip()!r}")
        else:
            next_ids.append(m.group(1))
    if not next_ids:
        problems.append("no 'Next ID' line")
    else:
        if len(set(next_ids)) > 1:
            problems.append(f"'Next ID' lines disagree: {next_ids}")
        highest = nums[-1] if nums else 0
        if int(next_ids[0]) <= highest:
            problems.append(f"Next ID {next_ids[0]} is not above the highest ID {highest}")
        elif int(next_ids[0]) != highest + 1:
            problems.append(
                f"Next ID {next_ids[0]} should be {highest + 1}, one above the highest ID {highest}"
            )

    first_heading = {n: i for i, n in reversed(headings)}
    if (
        FEATURES in first_heading
        and next_lines
        and "In progress" in first_heading
        and not next_lines[0] < first_heading[FEATURES] < first_heading["In progress"]
    ):
        problems.append(
            f"section '{FEATURES}' must sit after the Next ID line and before In progress"
        )

    if (
        NEEDS in first_heading
        and next_lines
        and "In progress" in first_heading
        and not next_lines[0] < first_heading[NEEDS] < first_heading["In progress"]
    ):
        problems.append(f"section '{NEEDS}' must sit after the Next ID line and before In progress")

    if (
        ON_HOLD in first_heading
        and "Needs definition" in first_heading
        and first_heading[ON_HOLD] < first_heading["Needs definition"]
    ):
        problems.append(f"section '{ON_HOLD}' must sit after Needs definition")

    for m in re.finditer(r'<a id="([^"]*)"></a>([A-Z]+-[0-9]+)', archive):
        if m.group(1) != m.group(2).lower():
            problems.append(f"archive anchor {m.group(1)!r} does not match {m.group(2)}")

    for p in [*problems, *notes]:
        print(p)
    print("clean" if not problems else f"{len(problems)} finding(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
