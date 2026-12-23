---
type: decision
status: active
created: 2026-12-11
---

# No arid-code filter: suppress only proven equivalents, and keep every mutant per line

## Status
Accepted. Nothing is built by this record. It sets the rule that later suppression work follows.

## Context

Some code rarely hides a real test gap: a `print` call, the signal wiring in `_ready`, a getter
that returns a field. Mutants there can still survive, and a reader may see them as noise. One
published system drops them before they are made. Petrović, Ivanković, Fraser and Just,
[Practical Mutation Testing at Scale](https://arxiv.org/abs/2102.11378) (arXiv 2102.11378, v2),
calls such code *arid* and reports:

- Its suppression rules raised the share of reported mutants that developers rated useful from 15%
  to 89% (Section 1, Introduction, contribution 2).
- The biggest gains came from three early rules: logging calls, time settings and configuration
  flags. "While it is hard to measure exactly", the authors credit them with most of the rise,
  from about 15% to 80% (Section 3.2.5, Experience with Heuristics). The 80% belongs to those three
  rules, not to arid suppression as a whole.
- The rules are built by hand from years of developer feedback and number more than a hundred
  (Section 3.1). Some match on names and can suppress a useful mutant (Section 3.2.5).
- The usefulness figure counts only survivors shown in code review, at most one per line (Section
  4.1), and only those a developer rated useful or not; unrated ones are left out (Section 5.1). gdmutant reports every mutant and
  scores them all. The two numbers do not measure the same thing.

gdmutant's own stance runs the other way. The [survivor reference](../survivors/README.md) says
"reporting noise is a smaller failure than hiding a real gap, so anything ambiguous stays in". It
declines to skip `assert` lines for the user for the same reason. [ADR-0006](0006-operator-scoped-ignore-and-ignored-status.md)
already gives the user a way out: `# gdmutant: ignore[operator] reason`, which keeps the mutant in
the report as `Ignored`.

### What the shapes cost here

Measured on 2026-12-11 with gdmutant's own mutant generator (`generate_mutants`, the code behind
`--dry-run`). No test ran. Each row counts every mutant the generator makes, statement deletions
included, whose start (line and column) lies inside that shape's node in gdtoolkit's parse tree: the
expression statement for A1, A2 and A4, the whole function for A5, and the function or `get`/`set`
block for A6. A mutant inside two shapes, such as a `print` call in `_ready`, counts in both rows.
The last row counts each mutant once if any listed row holds it. A3 has no row, since the source
cannot tell a project logger apart.

| Shape (defined below) | GUT v9.7.1, `addons/gut` (86 files, 8,799 mutants) | Godot demo projects, tag 4.2-31d1c0c (329 files, 16,606 mutants) |
|---|---|---|
| A1 print call | 74 (0.8%) | 102 (0.6%) |
| A2 `push_error` / `push_warning` | 24 (0.3%) | 6 (0.0%) |
| A4 signal wiring | 94 (1.1%) | 150 (0.9%) |
| A5 `_ready` body | 284 (3.2%) | 1,375 (8.3%) |
| A6 trivial accessor | 111 (1.3%) | 31 (0.2%) |
| Any of the above, each mutant once | 557 (6.3%) | 1,533 (9.2%) |

The repo's own corpus and the bundled example (26 mutants) have none. Sources:
[GUT v9.7.1](https://github.com/bitwes/Gut/tree/v9.7.1) and
[the demo projects](https://github.com/godotengine/godot-demo-projects/tree/4.2-31d1c0c). This
repo holds no survivor report from a real project, so how often each shape survives, and how often a user would call it noise, is not known.
These counts measure how many mutants each shape adds, nothing more.

The shapes below are written to be matched on the parse tree, as the counts were. They are loose
on purpose where the source cannot say more, and each says where.

### Each shape, against the evidence

- **A1, print call.** An expression statement whose whole expression is a plain (not a method) call to
  `print`, `print_rich`, `print_verbose`, `printerr`, `printraw`, `prints` or `printt`
  ([global scope](https://docs.godotengine.org/en/stable/classes/class_%40globalscope.html)), or to
  `print_debug` or `print_stack` ([GDScript](https://docs.godotengine.org/en/stable/classes/class_%40gdscript.html)).
  This is the shape the paper's evidence fits best. One Java mutation tester skips lines that call
  common logging packages by default
  ([`avoidCallsTo`](https://pitest.org/quickstart/maven/)).
- **A2, engine error or warning.** The same shape, calling `push_error` or `push_warning`. Not arid:
  GUT asserts on them (`assert_push_error` and `assert_push_warning` in
  [`test.gd`](https://github.com/bitwes/Gut/blob/v9.7.1/addons/gut/test.gd#L2389)), so a deleted
  error report is a gap a test can catch.
- **A3, project logger.** A method call on the project's own logger. It cannot be told from the
  source alone. GUT's logger is `_lgr` (123 statement lines in `addons/gut` start with `_lgr.`), and the demos use `Log.print_log`. The
  paper's rule, a name starting with `log`, would also match GDScript's `log()`, which is the
  natural logarithm.
- **A4, signal wiring.** An expression statement calling `connect` or `disconnect`, bare or as a
  method. Loose: a method of another class with the same name also matches, since the source does
  not always show that the receiver is a signal. Not arid: a missing `connect` means the handler never runs, a real bug that a test which
  emits the signal catches.
- **A5, `_ready` body.** Anything inside a function named `_ready`. Not arid: in the demos it holds
  336 numeric and 137 constant mutants, real setup values.
- **A6, trivial accessor.** A function or property `get`/`set` block with one statement: `return
  <name>` with no parameters, or `<name> = <parameter>` with one. Loose: it does not check that
  `<name>` is a field. Not arid: in GUT, 110 of its 111 mutants are statement deletions, 62 of them
  of the `return`, so a caller reads `null` or a written value is lost.

## Decision

### 1. No arid-code filter, by default or as an opt-in flag

gdmutant does not drop or hide mutants because the code they sit in is rarely tested. Of the six
shapes, only A1 fits the paper's evidence, and it is under 1% of mutants in both projects above. The
others change behaviour a test can observe. A user who finds an A1 survivor is noise marks its
line `# gdmutant: ignore[statement-deletion] log line`. The mark covers that operator's mutants on
that physical line (ADR-0006), and they stay visible as `Ignored`.

### 2. Automatic suppression only for proven equivalents, kept in the report

A rule may take a mutant out of the score without the user's mark only when the mutant is
equivalent: no test of any kind could tell it from the original. The rule must decide that from
the parse tree and from behaviour the GDScript or Godot documentation guarantees, and cite that
page. It never decides from a name or a habit. Each such mutant:

- is still generated, and is classified `Ignored` (as ADR-0006 does for a user's mark);
- carries a `statusReason` that names the rule, so the report shows what was suppressed and why;
- has a test that fails when the rule is removed, and a line in the survivor reference.

The paper keeps such rules apart from the arid ones too: it names kinds of equivalent mutant that
can be detected accurately (Section 3.2.2), and calls the rules that use full type information sound
(Section 3.2.5).
GM-16, which suppresses lifecycle boilerplate it can prove equivalent, works under this rule. The
five shapes under "What is never generated" in the survivor reference stay as they are: most are
code GDScript rejects or code that is not arithmetic, not equivalent mutants. This rule applies to
suppressions added from now on.

### 3. No one-mutant-per-line mode for `--since`

In the paper, picking one mutant per line cut the median mutants per change from 820 to 77
(Section 5.2, Table 5). Here it would run 5,951 of GUT's 8,799 mutants (32% fewer) and 8,514 of
the demos' 16,606 (49% fewer). The cost is what the user stops seeing. When the one mutant picked is
killed, no other mutant on that line runs (Section 5.3), so a survivor beside it goes unreported.
ADR-0006 found on a real project that every equivalent survivor shared its line with a killed or
timed-out mutant, so one line often holds mixed verdicts. A random pick would also break the
repeatable mutant list that `--shard`, `--resume` and a saved baseline rely on. `--since` already
limits a run to changed lines, and `--jobs`, `--shard` and `--coverage-analysis` speed it up. The
counts above are mutants, not minutes: how much time the mode would save on a `--since` run is not
measured.

## Alternatives considered

- **Filter A1 by default**, as the Java tester does. Rejected: it hides a mutant the user never
  sees, which the survivor reference rules out, for under 1% of mutants.
- **An opt-in flag for A1 to A6, or for A1 alone.** Rejected for now: no user has asked for
  either, and the survival rate that would justify one is not measured. Adding one later is safe.
- **Group a line's results together in the report.** Not ruled here. It would cut clutter without
  hiding a mutant, so it needs no record of this kind.
- **Name-based logger rules (A3).** Rejected: the names are each project's own, and a prefix rule
  matches `log()`.
- **One mutant per line with a fixed, not random, pick.** Repeatable, but it skips the same
  operators on every line every time, a fixed blind spot.

## The case against

The paper says noisy reports drive users away, and that without its rules "users would become
frustrated with non-actionable feedback and opt out of the system altogether" (Section 3.1). A user
who quits over noise sees no gaps at all, which is worse than one hidden gap. This record accepts
that risk because these shapes add few mutants, the user already has a visible
per-line mark, and the paper's gains came from a setting (one reviewer, one mutant per line, years
of feedback) that gdmutant does not have.

## If one is added later

If a reopen below leads to an arid or one-per-line option, it is off by default and leaves a trail.
The mutants it leaves out are still generated and listed as `Ignored`, with a reason that names the
shape or the mode and does not call them equivalent. The console summary counts them. The report
records that the option was on, since its score is not comparable with a run without it. A1 to A6
above are the starting definitions, to be tightened where each says it is loose.

## When to revisit

- A user asks for an arid filter or a one-per-line mode, in an issue.
- A real project's survivor report shows A1 print calls as one survivor in five or more. A1 is
  under 1% of generated mutants, so that share would mean these survivors crowd out the rest.
- A `--since` run is reported too slow with `--jobs` and `--shard` in use. Before building, measure
  from a full report how often a line's first mutant is killed while another on it survives.

## Correction: the trivial-accessor counts (2026-12-22)

The A6 row above may be too high. The review of this record counted A6 again from the written
definition and got less. The combined row came out lower by the same number of mutants.

| Row | In the table (GUT, demos) | [The review's count](https://github.com/kphutt/gdmutant/pull/579#pullrequestreview-6310024374) (GUT, demos) |
|---|---|---|
| A6 trivial accessor | 111, 31 | 99, 14 |
| Any of the above, each mutant once | 557, 1,533 | 545, 1,516 |

Nobody has checked which A6 pair is right. The review says its own reading of `<name>` may be
narrower than the one behind the table. The table may include forms such as `return x.y`.

The script that made the table is not in this repo, so no row of the table can be rerun with it.
That also covers the "110 of its 111 mutants" split in the A6 shape above. The same review recounted
the A1, A2, A4 and A5 rows with its own reading of the shapes, and all four matched the table.

Decision 1 stands. It does not rest on how many mutants A6 has. Its first reason is about A1: "only
A1 fits the paper's evidence, and it is under 1% of mutants in both projects above". Its second is
"The others change behaviour a test can observe". Neither uses an A6 count. The case against says "these shapes add few
mutants", and the review's lower counts agree with that.
