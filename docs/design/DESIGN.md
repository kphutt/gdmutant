---
type: explanation
status: active
created: 2026-07-10
---

# gdmutant: Design & Architecture

The authoritative design for gdmutant's v0.1: a language-agnostic mutation-testing engine with a
GDScript adapter. It defines *what* v0.1 must do (functional requirements), *how well* (non-functional
requirements), and the *shape* of the code that delivers it. Product rationale is in
[`README.md`](../../README.md). The stack decision is [`docs/decisions/0001`](../decisions/0001-write-the-engine-in-python-not-gdscript.md).

Scope note: this document covers v0.1, the deterministic operator core + the GDScript adapter, run
against a bundled fixture. Some work the plan first deferred has since shipped (the HTML report,
the `--since` incremental/diff-scoped mode, and `--jobs` parallel evaluation). §5 marks what landed.
Coverage-gated mutant selection is designed in
[ADR-0017](../decisions/0017-markers-for-no-coverage-and-test-selection.md) and is being built in
steps. Work still deferred (the LLM-semantic mode, further language adapters) is named in §5, not
designed here.

---

## 1. Goals

Mutation testing answers the question coverage can't: *coverage says a line ran. Mutation says a bug
on that line would be caught.* gdmutant mutates a project's source, reruns its tests per mutant, and
reports survivors, the mutants no test killed. Three goals shape every decision below:

- G-1: Ship a real v0.1 fast. A working tool that mutates one real GDScript module and prints its
  survivors beats a perfect framework. Depth on one language over breadth.
- G-2: Standalone, no AI required. A normal CLI a developer installs and runs.
  Usable from the README alone. AI is never a dependency.
- G-3: Generic engine, per-language adapters. The loop (mutate → run → tally → report) is
  language-neutral. Only two things are language-specific: mutating the AST and running the tests. Build
  the loop once, and a new language is one small adapter.

---

## 2. Functional Requirements (what the system must do)

### FG-1: Mutant generation
- FG-1.1: Given a GDScript source file, the system shall parse it, apply each applicable operator to
  each applicable AST node, and produce one mutant per (node, operator, replacement). An operator
  may offer more than one replacement for a node (e.g. a numeric-literal bump yields `n+1` and `n-1`).
- FG-1.2: Each mutant is a single, isolated change (one operator at one site), never two at once, so a
  survivor points at exactly one line.
- FG-1.3: The system shall record each mutant's identity: file, line/column span, operator id, and the
  original → mutated text.

### FG-2: Operator catalog (language-neutral)
- FG-2.1: The catalog shall include, at minimum:
  - boolean (`and`↔`or`, `&&`↔`||`)
  - comparison (`>`↔`>=`, `<`↔`<=`, `==`↔`!=`)
  - arithmetic (`+`↔`-`, `*`↔`/`)
  - constant (e.g. `true`↔`false`, bump an int literal)
  - statement deletion (replace a whole statement with `pass`)

  The first four are token swaps and live in the language-neutral catalog. Statement deletion does
  not. It rewrites a whole statement instead of swapping one token, and deciding which statements are
  safe to delete needs the language's own rules, so it lives in the GDScript adapter
  ([ADR-0007](../decisions/0007-statement-deletion-with-a-return-path-guard.md)). It refuses to delete
  a typed function's return unless a later return still guarantees a value, because Godot rejects a
  typed function that can fall off its end. A typed property's getter gets the same guard.
  That is a real dent in G-3: a second language adapter has to reimplement statement deletion rather
  than inherit it.
- FG-2.2: An operator declares *what* it matches and *how* it rewrites, with no language specifics. The
  adapter maps operators onto a concrete language's AST nodes.

### FG-3: Test execution per mutant
- FG-3.1: For each mutant, the system shall run the target project's test suite against a tree in which
  only that mutant is applied, and capture the pass/fail outcome.
- FG-3.2: For the GDScript adapter, execution runs the project's tests headless via the pluggable
  Runner seam, a runner-agnostic adapter contract ([ADR-0011](../decisions/0011-runner-agnostic-adapter-seam.md)).
  The engine knows only the contract, never a framework. Two peer JUnit adapters ship first-class,
  GdUnit4 and GUT (both run via `godot --headless` and parse JUnit-XML for per-test detail, and
  neither is privileged), plus the framework-neutral exit-code command runner
  ([ADR-0005](../decisions/0005-exit-code-test-runner-convention.md)) as the fallback for any harness
  without JUnit output. Every runner upholds one crash-safety clause: a load/compile crash surfaces
  as a kill or error, never a silent zero-test pass. Each framework fails differently. GdUnit4
  aborts the whole run and writes no report, while GUT skips only the broken suite and can exit 0
  with the rest green, so each adapter enforces the clause in the shape its own framework needs,
  measured live at n>1 rather than assumed. ADR-0011 has the per-adapter mechanism, the live
  measurements, and the correction history.

  The seam is five protocols: `Runner` (required: run the suite once, report the aggregate
  result), `Preparable` (optional: a slow one-time setup the engine times outside the baseline, so
  it never inflates the per-mutant timeout, since both Godot runners need it for their
  cold-checkout import scan), `RunWarning` (optional: one run-level warning that never changes
  the score or exit code), `MemoryLimited` (optional: a memory limit for each mutant's run,
  [ADR-0033](../decisions/0033-stop-a-mutant-that-uses-too-much-memory.md)), and `MarkerRunnable` (optional: the coverage marker run of
  ADR-0017, which all three shipped runners implement, and without which the engine refuses
  `--coverage-analysis` rather than run without markers). The engine tests for `Preparable`,
  `MemoryLimited` and `MarkerRunnable` by type, but `RunWarning` is tested for by the CLI instead, since printing a
  warning is a CLI job, not an engine one. None of the tests names what the setup, the warning, the
  limit or the markers actually are, so all stay language-neutral (NF-3). Per-adapter mechanism and live
  measurements: ADR-0011 (`RunWarning` itself is not documented there).
- FG-3.3: The original (unmutated) suite must pass first, and must actually have run tests. If it
  fails, or if it reports zero tests, the run aborts with a clear error: a suite nobody ran reads as a
  pass, and every mutant then comes back survived with no error anywhere in the run. This check lives
  in the engine, not an adapter, because "the baseline ran nothing" is a property of a result, not of
  a language or a framework, and it has to hold for every runner (NF-3). A mutant run that reports
  zero tests without failing is tallied as an error for the same reason, never as a survivor. The run
  also aborts when the original suite skipped every test, unless a skipped test made an assertion
  first. Only the original suite is judged this way: a mutant run that skips every test is a survivor,
  because no test caught the mutant. The one runner outside these checks is the exit-code command
  runner, which has no test count to read, so a harness used with it must exit non-zero when it
  discovers no tests
  ([ADR-0011](../decisions/0011-runner-agnostic-adapter-seam.md)).
  One opt-in exception: with `--allow-failing-tests`, a GdUnit4 or GUT run goes on past a baseline
  whose failing tests it can name, and counts a kill only when a test that passed at baseline fails
  ([ADR-0032](../decisions/0032-running-against-a-baseline-with-known-failing-tests.md)).

### FG-4: Verdict tally
- FG-4.1: Each mutant is classified as one of:
  - killed (a test failed)
  - survived (all tests passed)
  - timeout (the mutation hung the suite or used too much memory, a detection counted as killed, the
    schema's `Timeout` status)
  - ignored (a `# gdmutant: ignore` annotation suppresses it, so it is generated for the report but
    never run, the schema's `Ignored` status, see
    [ADR-0004](../decisions/0004-equivalent-mutant-ignore-annotation.md) and
    [ADR-0006](../decisions/0006-operator-scoped-ignore-and-ignored-status.md))
  - invalid (the mutant didn't parse, per NF-5, or, under GdUnit4 and GUT, Godot's output said
    its file did not compile)
  - error (the runner failed to execute it, e.g. a crash)
  - no coverage (only with `--coverage-analysis all` or `per-file`: a marker run showed no test reaches the
    mutant's statement, so it is decided without running the suite, the schema's `NoCoverage` status,
    see [ADR-0017](../decisions/0017-markers-for-no-coverage-and-test-selection.md))

  Ignored, invalid and error mutants are excluded from the score. With coverage analysis off (the
  default), gdmutant gathers no coverage data, so a mutant on a line no test exercises is
  classified *survived*. The marker run behind *no coverage* must be clean or the run stops.
  When failing tests are the only problem, the run goes on and reports no mutant as *no coverage*. A
  few *no coverage* mutants are run against the whole suite on every run as a self-check. Under
  `per-file` a mutant some test does reach runs only the test files that reach it, and the
  self-check covers those too: a sample of them runs against the whole suite as well, and the two
  verdicts must match.
- FG-4.2: The system shall compute the mutation score = (killed + timeout) /
  (killed + timeout + survived + no coverage), and totals. Timeouts count as detected, and no
  coverage counts as undetected (both conventions the schema's tools follow), so turning coverage analysis on never
  moves the score.

### FG-5: Reporting
- FG-5.1: The system shall emit a report in the
  [`mutation-testing-elements`](https://github.com/stryker-mutator/mutation-testing-elements) JSON schema,
  so it renders in the existing HTML viewer for that schema.
- FG-5.2: The system shall print a concise console summary: score, counts per verdict, and each
  survivor's `file:line` + operator.

### FG-6: CLI
- FG-6.1: A standalone `gdmutant` command runs a full mutation pass over a configured set of source
  files against the project's tests, with no AI involved.
- FG-6.2: It exits non-zero on operational failure (e.g. FG-3.3 abort), not on surviving mutants.
  Survivors are report output, not a pass/fail gate: mutation results are advisory (report-mode),
  complementary to coverage. A project decides what to do with them.
- FG-6.3: `--shard k/n` runs the k-th of n slices of a run's mutants, so n machines can split one
  run with nothing passed between them. Every mutant gets an id (its file relative to the project,
  its span, its operator and what it changes), the ids are sorted, and the mutant in position i goes
  to shard i mod n + 1. The slicing is the last filter: it sees what `--since`, the ignore pragmas
  and the operator catalog left, so each mutant is in exactly one slice and slice sizes differ by at
  most one. Nothing a machine decides (a coverage verdict, a time) is in the id, and files are named
  relative to the project, which is what lets the machines agree. A source outside the project would
  be named by its full path on one machine, so `--shard` refuses it, as `--jobs` above 1 does. A
  slice is a run of its own: it runs its own baseline (and its own coverage analysis), exits as any
  run does, and writes a report and a score that cover only its mutants, and the summary says so. A
  `--resume` journal belongs to one slice. The slices' counts add up to the whole run's; their
  scores do not average, and `gdmutant merge-reports` (FG-6.5) merges their reports instead.
  Balancing slices by time waits on per-mutant times.
- FG-6.4: `--save-baseline FILE` runs the baseline, and with coverage analysis on the marker runs,
  once over every mutant of a run, saves what they found, and runs no mutant. `--load-baseline FILE`
  hands the coverage map to a `--shard` slice, which then runs no marker run, so n machines pay for
  them once. The slice still runs its own baseline, which must pass (FG-3.3) and run as many tests
  as the saved one. A slice that loads the file gives the verdicts of one that ran the marker runs.
  The file is refused when its gdmutant version, sources, any other project script (tests
  included), a verdict setting or the Godot version differs from the run loading it, the same checks as a `--resume`
  journal, and when its map lacks one of the slice's mutants
  ([ADR-0029](../decisions/0029-one-saved-baseline-for-every-slice.md)).
- FG-6.5: `gdmutant merge-reports` merges the n `--shard` slices' JSON reports into exactly the
  report an unsharded run of the same mutants writes, key for key, and prints the whole run's
  score. A slice's report carries what the merge needs in the schema's free-form top-level `config`
  object (its gdmutant version, `k/n`, the whole run's mutant count and its verdict settings, less
  the Godot version, which `--load-baseline` already holds each slice to), and
  gives each mutant the id the whole run gives it. The merge refuses (exit 2, every problem named,
  nothing written) a set that is not every k of one n exactly once, mixes versions, sources or
  settings, puts a mutant in two slices or leaves one out
  ([ADR-0030](../decisions/0030-merging-the-slices-reports.md)).

---

## 3. Non-Functional Requirements (how the system must be)

- NF-1: Deterministic & reproducible. The operator core is fully deterministic: same inputs → same
  mutants → same verdicts. This is what lets a report be trusted and diffed over time. (Any future
  LLM-semantic mode is nondeterministic and stays out of this core.)
- NF-2: Standalone / no AI. No runtime dependency on any AI service. The core prerequisites are
  *Godot (already installed by a Godot dev) + the gdmutant CLI*, installed from PyPI with `pip`,
  `pipx` or `uv` (see the guide's Install section). Two things sit just outside that core. The
  JUnit runners need the project's test-framework addon present, which any project already using
  GdUnit4 or GUT has, and `--since` and `--require-clean` call git, so they need git on the path
  and the file in a repo.
- NF-3: Engine ⊥ adapter decoupling. `engine/` contains no GDScript-specific assumptions. Everything
  language-specific lives in `adapters/<lang>/`. A new language must not require touching the engine.

  The requirement scopes structure, not wording. Nothing under `engine/` imports the adapter,
  gdtoolkit or lark, and the GDScript adapter reaches the engine only as an injected `Adapter` value.
  A few user-facing strings the engine prints do name GDScript and Godot: the HTML report's tagline,
  the markdown report's code fence, and the survivor explanations. Those are copy. No engine logic
  branches on them, and a second language adapter would restate them rather than fight them.
- NF-4: Language-neutral operators. The operator catalog is expressed against an abstract notion of
  nodes/tokens. Adapters bind operators to a real AST.
- NF-5: Mutant validity. The adapter must never hand the runner un-parseable source. A mutation that
  would produce invalid GDScript is detected (re-parse check) and classified `invalid` (→ `CompileError`
  in the report), never counted as `killed`. A wrong mutant means a silently wrong survivor report,
  the worst failure. Under GdUnit4 and GUT, a mutant that parses but that Godot refuses to compile
  (a type error, or a warning the project treats as an error) is also `invalid`, when Godot's output
  names its file. A baseline whose output says a file to mutate did not compile is refused. Any
  other file that did not compile is named in a warning when the run still wrote its report; when
  it did not (GdUnit4 writes none once a test file fails to compile), the baseline is refused.

  Oracle boundary: the validity check is gdtoolkit's parser, not Godot itself. A mutant gdtoolkit
  accepts but Godot rejects at load is `invalid` under GdUnit4 and GUT when Godot names its file.
  Otherwise, and under `--runner command`, it fails toward score-*inflation* (the suite errors →
  `error` or `killed`, or writes no report → `error` via the runner's freshness guard), never toward
  a false survivor. The live self-test (`tests/test_selftest_live.py`) bounds this for the corpus:
  it boots all 18 gdtoolkit-accepted mutants (16 token swaps plus 2 statement deletions) into real
  Godot and asserts zero `RuntimeError` and `CompileError` outcomes, so for that mutant set,
  gdtoolkit and Godot's parsers are confirmed to agree (a Godot-rejected mutant would surface as
  `invalid` or `error`, failing the assertion). A dedicated `godot --check-only` parse-agreement probe over arbitrary mutants is a fast-follow.

  Generation-time exclusions: the re-parse check is only the second half of the validity story, and
  it cannot see the first. gdtoolkit's grammar carries no type information, and it carries no
  reading of what an overloaded token *means* where it sits, so it accepts source Godot later
  rejects and source that was never the operation the catalog took it for. The GDScript adapter
  therefore refuses to generate five shapes at all: a `%`
  that formats a string, a `+` that joins strings, a `+=` that appends to one, a property
  initializer whose stored value can never be read back, and a `/` or `%` punctuating a node path.
  GDScript's `String` defines no `-`, so each
  of the first three would yield a mutant Godot rejects rather than one a test could disagree with.
  The fourth is inert by language rule: GDScript does not run a property's setter on the initializer
  in its own declaration, so when a custom getter means nothing ever reads the backing field again,
  no change to that initializer can alter behavior. The fifth is a mutant of the wrong thing
  entirely: `$Sprite2D/Label` is a path to a node, so its `/` is a separator and swapping it for `*`
  addresses a different node instead of computing a different number. NF-5 cannot see that one at
  all, because `$Sprite2D*Label` parses perfectly well. FG-2.1's return-path guard on statement
  deletion
  is the same policy applied to a whole statement. An excluded mutant is never generated, so it never
  reaches the denominator, and the score reads higher than a run that emitted it. That is the honest
  direction, because the excluded shapes are broken or inert mutants rather than gaps a test could
  have closed, but it does mean a score is not comparable across a version that added an exclusion.
- NF-6: Performance headroom. v0.1 ran the full suite per mutant (simple, correct). Booting Godot
  per mutant is slow, so the design leaves clean seams for three speedups, and all three have now
  shipped (two more levers are still open, named at the end of this item): `--jobs N` evaluates mutants in parallel, each on its own copy of the project, `--since
  <ref>` mutates only the lines a diff changed, and coverage-gated selection
  ([ADR-0017](../decisions/0017-markers-for-no-coverage-and-test-selection.md)) runs only the tests
  that reach the mutated line. That last one landed in steps: marker placement in the GDScript
  adapter, then the marker run and the *no coverage* verdict (`--coverage-analysis all`), then
  per-test-file selection (`--coverage-analysis per-file`) for the two JUnit runners. All of it is
  off by default, and stays off:
  [ADR-0018](../decisions/0018-coverage-analysis-stays-off-by-default.md) measured all three
  settings on three real projects and found that turning either of them on by default would stop a
  working run on two of them. What it saves is test time, not Godot startup time: each mutant still
  gets its own
  Godot process (ADR-0011), so a suite whose cost is mostly starting Godot gains little, and one
  whose cost is spread unevenly across many test files gains a lot. Keeping one Godot alive across
  mutants stays out of scope, and
  [ADR-0019](../decisions/0019-one-godot-per-mutant-stays.md) now measures why rather than citing one
  issue: a reused process leaks a static variable, an autoload's field and a node left in the tree,
  each of which turns a survivor into a mutant reported killed, and no reload available from GDScript
  resets any of them. That ADR also measures the prize, 1.4x to 1.9x on a real project, and records
  the three things that would reopen the question. The command runner cannot select, because an exit
  code cannot say which tests ran. Beyond one machine, `--shard k/n` (FG-6.3) gives each of n
  machines its own slice of the mutants, and `--load-baseline` (FG-6.4) lets them share one
  coverage map. Two levers are still open. One is a kill that costs one
  test file instead of the whole suite. The other is reusing results between runs, so a mutant whose
  code and tests have not changed is not run again (planned, not built).
- NF-7: Safe source writes. Every write to a source file either lands whole or does not happen at
  all. gdmutant rewrites the user's own file twice per mutant (§4), and a plain in-place write empties
  the file before putting anything back, so a crash inside that window would destroy the file instead
  of leaving a readable mutant on it. Instead the new text goes to a temporary file in the target's
  own directory, is flushed all the way to the disk, and is then moved onto the target with a rename,
  which is a single filesystem operation. Staying inside one directory is what keeps it single: across
  a filesystem boundary the move would degrade into a copy, the very non-atomic write being avoided. A
  symbolic link is resolved first, so the real file is the one rewritten rather than the link
  replaced, and a file the user marked read-only is refused rather than quietly replaced. There is no
  degraded path. Anything that stops the staged write, a full disk or a lock that never clears, raises
  an error and changes nothing, so the file still holds exactly what it held before that particular
  write. That is an atomicity guarantee, not a promise that the original survives. gdmutant writes
  each file twice per mutant (§4), so when the write that fails is the restore, the mutant is what
  stays on disk. The error message says so plainly, and the fix is to restore the file from git. A
  fallback that wrote in place would be worse still, having already emptied the file by the time its
  own write failed, which is the outcome this requirement exists to prevent.

---

## 4. Architecture: "The Saboteur & the Jury"

A mutant is a saboteur who makes one small, deliberate change to the code. The project's tests are the
jury that should catch it. gdmutant runs the trial for every saboteur and records who got away.
Separation of concerns is the spine: the engine knows the *procedure*, the adapter knows the *language*.

```mermaid
graph TD
    subgraph Presentation
        CLI["CLI — the front desk<br/>(gdmutant/cli.py)"]
    end
    subgraph Application
        ENGINE["Engine — the case manager<br/>(engine/): select → mutate → run → tally → report"]
    end
    subgraph Service
        OPS["Operators — the saboteurs<br/>(engine/operators/): neutral catalog"]
        ADAPT["GDScript adapter — the field agent<br/>(adapters/gdscript/): gdtoolkit AST + runner"]
        RUN["Runner — the executioner<br/>godot --headless (GdUnit4 / GUT JUnit-XML peers, or exit-code command)"]
    end
    subgraph Data
        SCHEMA["Report — the court record<br/>mutation-testing-elements JSON + console"]
        CORPUS["Fixture corpus<br/>(corpus/): GDScript module + GdUnit4 & GUT suites"]
    end

    CLI --> ENGINE
    ENGINE --> OPS
    ENGINE --> ADAPT
    OPS --> ADAPT
    ADAPT --> RUN
    RUN --> ADAPT
    ENGINE --> SCHEMA
    ADAPT -.mutates + tests.-> CORPUS
```

| Component | Role ("the …") | Responsibility |
|---|---|---|
| `cli.py` | Front desk | Parse args, load config, invoke the engine, print the summary, set the exit code. |
| `engine/` | Case manager | Orchestrate the loop: enumerate targets, drive operators + adapter, collect verdicts, hand off to the reporter. Language-neutral. |
| `engine/operators/` | The saboteurs | The neutral operator catalog: *what* to change, expressed abstractly. |
| `adapters/gdscript/` | The field agent | Parse GDScript (gdtoolkit), apply an operator at a node, re-emit valid source (NF-5), invoke the runner, translate its output to a verdict. |
| runner (in adapter) | The executioner | `godot --headless` + GdUnit4 or GUT (peer JUnit-XML adapters over one contract), or the exit-code command runner. Return pass/fail. |
| tally (in engine) | The jury foreman | Classify each mutant (FG-4) and compute the score. |
| reporter (in engine) | The court record | Emit the `mutation-testing-elements` JSON + the console summary (FG-5). |

### Where a mutant is applied

gdmutant mutates the project's real source files in place. For each mutant the engine writes the
mutated text over the file itself, runs the suite against it, and writes the original back in a
`finally` ([ADR-0003](../decisions/0003-mutation-application-strategy.md)). The suite loads code from
disk through `res://`, so there is nowhere else to put a mutant the tests would actually see. The
engine restores the file whenever it is still running to do so, but a process killed outright cannot
restore anything, so a hard kill can leave a mutant on disk. If that kill lands between the staged
write and the rename (NF-7), it also leaves the stray temp file behind instead of the rename ever
completing: `tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")` names it
`.<name>.<random>.tmp`, beside the source it was headed for. Safe to delete on sight. A failed
restore does the same thing with no crash at all: when a full disk or a lock that outlasts the
retries stops that second write, it raises and the mutant stays where it is. This is why gdmutant
warns when git holds no copy of a file it is about to mutate, and why `--require-clean` refuses to
start without one. NF-7 governs what each individual write guarantees, and what it does not.

Under `--jobs N` this changes. Each worker gets its own copy of the whole project, except every `.git` and any link that can't be followed, and mutates the file
inside that copy, so workers can never collide on one file and the real source is never written to on
that path.

### Mutation mechanism: the one open design question

Whether the adapter re-emits by *unparsing the
gdtoolkit tree* or by *precise AST-guided source-span edits* is settled by a short spike at the start of
implementation (fidelity: does a round-trip preserve formatting/comments?). NF-5's re-parse guard makes
either choice safe. This is the only piece deliberately left for the spike. Everything else above is fixed.

Settled by [ADR-0002](../decisions/0002-mutation-mechanism-source-span-editing.md), which chose
AST-guided source-span editing. The spike found that gdtoolkit offers no way to unparse an arbitrary
mutated tree, and that its formatter reflows whole files, which would bury a survivor's diff in
unrelated reformatting. The tree only locates the token span, and the engine replaces exactly that
span in the original text, so everything around the mutation stays as the author wrote it. The
question is kept as written above because this document records the design as it stood.

---

## 5. Build plan

### Tier A: the minimal runnable milestone (v0.1)

All five shipped.

1. Adapter spike: decide the mutation mechanism (unparse vs. source-span), prove a single `>`→`>=` mutant
   round-trips to valid GDScript.
2. Operator catalog (FG-2) + engine loop (select → mutate → run → tally → report), full-suite-per-mutant.
3. GDScript adapter (FG-1/FG-3) + the NF-5 validity guard.
4. Bundled `corpus/` (a small GDScript module + GdUnit4 and GUT suites) that doubles as gdmutant's own
   regression tests. Prove the tool mutates it and prints real survivors, identically under both
   JUnit adapters.
5. `mutation-testing-elements` JSON + console reporter (FG-5).

### Tier B: designed for but not built in v0.1

Since shipped: the HTML report (`--html`), the
incremental/diff-scoped mode (`--since`), parallel evaluation (`--jobs`), splitting a run across
machines (`--shard`), and coverage-gated mutant
selection (the NF-6 seam), built in the steps of
[ADR-0017](../decisions/0017-markers-for-no-coverage-and-test-selection.md), of which step 1 (marker
placement), step 2 (the marker run and the *no coverage* verdict) and step 3 (per-test-file
selection for the two JUnit runners) have landed, and step 5 (the decision on the default) is
settled in [ADR-0018](../decisions/0018-coverage-analysis-stays-off-by-default.md): `off`, with the
measurements and the trigger that would reopen it. Still in progress there: the command runner's own
selection contract. Still deferred: the optional LLM-semantic mutant mode, and additional language
adapters.
