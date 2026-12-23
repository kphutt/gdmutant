---
type: explanation
status: active
created: 2026-12-11
---

# Verdicts on the four docs a newcomer reads first

A newcomer meets four docs before any other: `README.md`, `CONTRIBUTING.md`, the guide
(`docs/gdmutant-guide.md`) and the survivor reference (`docs/survivors/README.md`). Each gets one
verdict here: keep it, merge it into another doc, or cut it. Where a verdict comes with a change,
the follow-up says what a backlog row would do. The other reader docs get no verdict until a
reader reports a problem in one.

Every claim below names a section, so it can be checked against the doc it describes.

## Summary

| Doc | Verdict | Follow-up |
|---|---|---|
| `README.md` | Keep | One line near the top that says the project's stage and links `CONTRIBUTING.md`, and a link from the `init` paragraph to the guide's "Project config". |
| `CONTRIBUTING.md` | Keep | Fix its stale out-of-scope list and mutation-check rule, link `AGENTS.md` instead of copying its commands, and point to first issues. |
| The guide | Keep | Make Contents list every section, and fix the lever count in "What makes a run fast", and say that `per-file` reports `no coverage` too. |
| The survivor reference | Keep | Say that `per-file` reports `no coverage` too, and match its title to the README's name for it. |

No doc is merged or cut. Each one answers a question the others do not: what gdmutant is and how
to try it (README), how to change gdmutant's code (CONTRIBUTING), how to run it fully and parse
its output (the guide), and what one survivor means (the survivor reference).

## README.md: keep

It is the first page a visitor sees and the package's PyPI description. It does what that job
needs: "What it is" shows one mutant before its prose uses the words mutant, killed and
survivor, and "Quickstart" runs on a copy of `corpus/` in about a minute. Its overlaps with the
guide are mostly short summaries, not copies: the `init` paragraph and the guide's "Project
config", the exit-code paragraph and the guide's "Exit codes (the contract)", "Killing Survivors"
and the guide's "The survivor → killing-test loop" (which says it is the same loop, driven from
JSON), and the complete workflow in "GitHub Actions" next to the guide's bare steps. Each of
these links the guide except the `init` paragraph. The one word-for-word copy is the
`pip install 'gdmutant==0.1.*'` line and its comment, which "Point it at your own project" shares
with the guide's "Install".

"How changes are made" stays, as one paragraph that says how a change is reviewed. It first listed
five reviewed PRs too. Those were fixes to gdmutant's own test tools, which a new user does not
need, so the list was cut, and each PR's own page still tells its story.

Follow-up: the README names its stage only through the PyPI badge and the `0.1.*` pin comments,
and links `CONTRIBUTING.md` only at the end of "Documentation". Add one line near the top that
says gdmutant is at 0.x, welcomes issues, and links `CONTRIBUTING.md`, so a newcomer who wants
to help finds the way in before the install steps. In the same change, link the `init`
paragraph to the guide's "Project config".

## CONTRIBUTING.md: keep

It is the one doc that tells an outside contributor what kind of help is wanted (its opening paragraph: issues first, small fixes
welcome). `AGENTS.md` is the full reference for working on the code, and CONTRIBUTING points to
it for setup and single commands.

Four problems, three of them in text that restates `AGENTS.md`:

- Its opening lists "coverage-gated mutant selection" as out of scope, citing `AGENTS.md`'s
  "Non-goals (v0.1)". That section now says it is being built, and the guide's "Coverage
  analysis" documents it as `--coverage-analysis`. The copy went stale when its source changed.
- "Before you open a PR" repeats `AGENTS.md`'s `scripts/dev.py` block word for word, and repeats
  the `verify_local.py` commands from `AGENTS.md`'s "Conventions". The live self-test commands
  appear in both docs too, in different forms (a plain Godot path here, `mise which godot` in
  `AGENTS.md`). Each copy is a twin a later fix can miss.
- "Before you open a PR" calls the mutation check "advisory and opt-in" and asks for it only when
  a change touches pure logic. `AGENTS.md`'s "Conventions" asks for it on any change to code
  lines, before the PR opens and again after each later change to code lines.
- Nothing in it points to a first issue, though the Docs and launch outcome is a newcomer who
  finds their way to one.

Follow-up: replace the out-of-scope list with a link to `AGENTS.md`'s "Non-goals (v0.1)", keep
one `verify_local.py` command and link `AGENTS.md`'s "Build · test" for the rest, state the
mutation-check rule as `AGENTS.md` does, and add a line pointing to the issues labelled for
first-time contributors once they are posted.

## The guide (docs/gdmutant-guide.md): keep

It is the one place for everything a user of the CLI and the Action needs: every flag, the exit
codes, the JSON report, troubleshooting, and every Action input. The README links into it for
each topic it summarizes. Its opening says it is written for a person and an AI agent alike, and
its "Output schema" and "Keeping stdout parseable" sections serve that second reader. Splitting it
would leave the README's many links pointing into several files.

Three problems a newcomer would hit while finding their way around it:

- "Contents" leaves out ten sections: "Splitting a run across machines", "Sharing one coverage
  map between slices", "Merging the slices' reports", "Resuming a stopped run", "Coverage
  analysis", "Why coverage analysis is off unless you ask for it", "Which test files cost the
  most", "How long a mutant gets", and the worked example's "A killable survivor" and "A genuine
  equivalent". A reader who scans Contents for `--shard`, `--resume` or the
  timeout does not find them.
- "What makes a run fast" says four things change a run's cost, then lists five (`--jobs`,
  `--coverage-analysis per-file`, `--since`, `--shard`, `--resume`).

- "Output schema" says `NoCoverage` appears "only with `--coverage-analysis all`", while
  "Coverage analysis" says `per-file` reports those lines as `no coverage` too.

Follow-up: rebuild Contents from the guide's headings, with a test in
`tests/test_gdmutant_guide.py` that fails when a heading is missing from it, fix the count, and
name both settings in "Output schema".

## The survivor reference (docs/survivors/README.md): keep

Every survivor's `more` link points to a section of it, and `tests/test_survivor_reference.py`
holds each operator section to the CLI's own explanation word for word, so it cannot move or be
folded into another doc without breaking those links. "The score" and "What is never generated,
and why that moves the score" appear nowhere else. Its overlap with the guide is small: both name
the `ignored`, `invalid` and `error` counts, the guide's "Output schema" giving the JSON names and
the reference giving what each means.

It has one stale claim: "The score" says no coverage "appears only with `--coverage-analysis
all`", but the guide's "Coverage analysis" says `per-file` reports it too. This is the twin of the guide's
"Output schema" line, so the two fixes belong in one PR.

Follow-up: name both settings in "The score". Also, the README calls it the survivor reference
three times, in its "Documentation" list too, and its own title is "Survivor explainers". Retitle
it so a reader who follows a link lands on the name they clicked.
