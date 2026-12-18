---
type: explanation
status: active
created: 2026-12-12
---

# Does mutation testing find real bugs? A study design

This page fixed the rules before any mutation test ran, so they couldn't be fitted to the results. Part 1 started on 2026-12-13, and one rule was added after its first results, as the Changes list records.
A later change to it gets a dated line under [Changes](#changes).

## The question

Mutation testing makes a small change to the code (a mutant) and runs the tests. If the tests still pass, the mutant survived, and that shows a gap in the tests. A gap is not a bug. This study asks three things:

1. **Does it help?** Do tests written to kill surviving mutants find real bugs that tests written with the same effort, but without mutants, do not?
2. **Where does it help?** Which kinds of code, bugs and mutants?
3. **What does it cost?** How many survivors must someone read, and how many minutes must run, for each bug found?

The result may be "not much". The design has to be able to show that.

## What is already known

| Study | What it found | What it leaves open |
|---|---|---|
| [Just et al., 2014](https://dl.acm.org/doi/pdf/10.1145/2635868.2635929) | 73% of 357 real Java bugs were linked to a mutant from commonly used operators | Link only, in five programs |
| [Chekam et al., 2017](https://dl.acm.org/doi/10.1109/ICSE.2017.61) | On four C systems, mutation testing revealed more real bugs than statement coverage, branch coverage and weak mutation | The gain came mostly at high scores |
| [Papadakis et al., 2018](https://doi.org/10.1145/3180155.3180183) | The link between score and bugs found is weak once suites are the same size. Top-scoring suites still found more | Compares test suites, not developers |
| [Chen et al., 2020](https://homes.cs.washington.edu/~rjust/publ/mutants_faults_revisited_ase_2020.pdf) | Until coverage is complete, picking tests by coverage did as well or better | Suggests mutants pay off after coverage, not before |
| [Petrović et al., 2021](https://arxiv.org/abs/2103.07189) | For 70% of 1,502 high-priority bugs at one large company, a surviving mutant would have pointed at the gap | Looks back, so it can't say anyone would have acted |
| [Gay and Salahirad, 2023](https://doi.org/10.1109/icst57152.2023.00021) | 51% of 144 bugs had a strongly linked mutant, but only 10% of mutants were strongly linked | Most mutants were noise by this measure |
| [Sánchez et al., 2024](https://doi.org/10.1109/tse.2024.3377378) | 65% of 104 open-source developers said it helped them detect more bugs | Opinions, from people who kept the tool |
| [Du et al., 2026](https://doi.org/10.1145/3832232) | Killing mutants blind, without knowing the bug, made 63 of 642 Java bugs detectable | Java only, automated, and only added assertions to existing tests |

Three points shape this design:

- **A link is not a catch.** Most figures say a mutant sat near a bug. Du et al. tested whether killing mutants exposes the bug, and the share was about 10%. Only 104 of the 642 bugs could be exposed by one added check at all, so it reached 63 of those 104.
- **The fair comparison is "more tests", not "no tests".** Any extra test may find a bug.
- **Games are nearly uncovered.** The search found one [Unity thesis](https://www.diva-portal.org/smash/get/diva2:2013852/FULLTEXT01.pdf), whose abstract reports mutation scores and no real bugs, and nothing on Godot. A [2026 survey](https://doi.org/10.1145/3786171.3788385) found automated tests in only 36 of 491 open-source games. This was a short search, not a full review.

## The bugs

Use real fixes from open-source Godot projects that this project does not maintain. gdmutant is mutation-tested before its own commits, so what that caught never reaches its history.

A fix qualifies when:

- it changes GDScript that is not a test, and adds or changes a test;
- that test fails on the code before the fix and passes after it;
- the older tests pass on the code before the fix, run with nobody at the screen, and give the same result three times in a row;
- the project's license allows this use.

Candidates: beehave first, then GUT, gdUnit4 and Godot Dialogue Manager. GUT and gdUnit4 are test frameworks, so a mutant in them can break their own test reports, and more of their fixes may drop out. All four are add-ons, so the result speaks for tested GDScript libraries, not whole games.

Commit the full list of candidates and the rule to the repo before running anything, the checks in this rule included. Every candidate appears in the results, with the reason for any that drop out.

The list is [`docs/data/study-fixes.csv`](../data/study-fixes.csv), and [`scripts/list_study_fixes.py`](../../scripts/list_study_fixes.py) holds the rule that made it. These readings of the rule were also fixed before any run:

- A fix is a commit whose title names one. The list misses a fix whose title doesn't say so.
- The fix's test must run and fail before the fix. A test file that doesn't load there doesn't count, because it shows a missing function, not a caught bug.
- The older tests are everything in the project's test folders as they stood before the fix, and every one must pass. The script lists those folders.
- For GUT, both the fix's tests and the older tests count only in the folders listed under `dirs` in its own `.gutconfig.json` before the fix, because it ran only some of its tests while it moved to Godot 4. A fix with no test in those folders drops out. The list still marks it `to check`, and the run records why it dropped out.
- Before the fix, after it, and the older tests each run three times, and all three runs must agree.
- Each project's tests run the way the project itself runs them, with nobody at the screen. GUT runs headless with its own settings file. gdUnit4's own script uses a window and Godot's debugger, so its tests, and beehave's, which use it, run like that on a virtual screen. Godot Dialogue Manager calls its own C# code, so it runs headless on the .NET edition of Godot, and a fix whose C# code does not build drops out.
- gdUnit4 can retry a failed test. One that passes on the retry passes here too, as it does in gdUnit4's own report.
- Two runs can disagree on a few fixes. The first full run from `main` after 2026-12-13 decides, and a later run can't add a fix or drop one.

### Which fixes count

The [deciding run](https://github.com/kphutt/gdmutant/actions/runs/49126524698), the first full run from `main` after #607 merged, checked all 176 fixes, and [`docs/data/study-verdicts.csv`](../data/study-verdicts.csv) gives each one's verdict and reason. 62 qualify, against a minimum of 10. This counts usable fixes. It says nothing yet about mutants.

| Project | Checked | Qualify |
|---|---|---|
| beehave | 9 | 5 |
| GUT | 24 | 0 |
| gdUnit4 | 111 | 32 |
| Godot Dialogue Manager | 32 | 25 |

| Why a fix dropped out | Fixes |
|---|---|
| no test of the fix fails before it | 47 |
| the fix's tests do not run before it | 23 |
| the fix's tests do not run after it | 22 |
| an older test fails | 16 |
| the older tests are not steady | 2 |
| no older test runs | 2 |
| the fix's tests are outside the folders GUT ran | 1 |
| the fix only deletes tests | 1 |

Five gdUnit4 fixes that qualified in the trial runs dropped out here. For four of them, one older test of signal timing failed. They stay out, because the first full run decides. With no GUT fix left, the bugs come from three projects.

### The ten pilot bugs

[`docs/data/study-pilot.csv`](../data/study-pilot.csv) lists them. This rule picks them, so nobody can choose easy ones:

1. Each project gets a share of the ten in proportion to its qualifying fixes: 5 for gdUnit4, 4 for Godot Dialogue Manager and 1 for beehave.
2. Within a project, take fixes in order of the sha256 of their full commit hash, written as 40 lowercase hex characters (`printf %s <hash> | sha256sum`), which shuffles them the same way every time.
3. Skip a fix when its tests check only a function the fix adds. That shows a missing feature, not a wrong behaviour. The file keeps the skipped row and its reason, and the next fix in order takes its place. One was skipped.

The file also records each bug's kind of code and kind of bug, for "Where it helps" below. Both were read from the fix before any mutant was seen or run. Only the number of mutants in each file was known. Two kinds of bug were corrected once those numbers were known, to match the meanings below: gdUnit4's `49698786` from wrong condition to missing case, and its `43df284f` from wrong value to wrong condition. The kinds of bug mean:

- wrong condition: the fix changes a check that was already there;
- wrong value: the fix changes what an expression gives;
- missing case: the fix handles a situation the code ignored;
- wrong order: the fix moves steps that were already there;
- wrong idea: the code did what it was written to do, and that was the wrong thing.

Whether the older tests already ran the fixed lines needs a run, so part 1's workflow records it before it tests any mutant.

## Part 1. Could a mutant have pointed at the bug?

No AI is needed, and it runs on GitHub's runners.

1. Take the code before the fix and the older tests.
2. Run gdmutant on the lines the fix changed. Record which mutants survive.
3. Find the same mutants in the fixed code, matched by kind of change and original code, not by line number. Run them there with the older tests, then with the fix's new test added.
4. A mutant that survives the older tests and is killed once the new test is added is *linked* to the bug. This follows Petrović et al. Some fixes rewrite the line or only add lines, so no mutant exists in both versions. Report those bugs separately and keep them in the total.
5. Run gdmutant on the whole file too. Nobody knows in advance which lines hold a bug, so the count of survivors in the file is the honest reading cost.

Result: the share of bugs with a linked mutant, and survivors to read per linked one.

[`study-part1.yml`](../../.github/workflows/study-part1.yml) runs this. It reads the steps this way, set before any mutant ran:

- The older tests are the ones that pass in three runs in a row without a mutant. A mutant is caught when any of them stops passing or no longer runs.
- Some fixes also change an older test, which then fails on the fixed code. That test is left out there, by the same three-run rule.
- "With the fix's new test added" runs only the test files the fix adds or changes. Godot Dialogue Manager always runs every test file, so there it runs them all.
- One diff, from the code before the fix to the code after it, says which lines the fix changed. All three runs use it.
- A mutant is the same in both versions when it makes the same change to the same code, and a word-by-word comparison of the changed lines shows the fix kept that code there. The result gives both lines, so a reader can check each pair.
- A mutant that hangs the tests, or breaks the run before they finish, counts as caught.
- A run that reports no test at all is run once more, with or without a mutant. Without this rule, added later, a run that Godot ends without a report would count a mutant as caught.
- A bug whose run fails is reported with the reason, and stays in the total.

### Part 1 results on the pilot

[`docs/data/study-part1.csv`](../data/study-part1.csv) holds every bug's numbers, and [`docs/data/study-part1-mutants.csv`](../data/study-part1-mutants.csv) every mutant on the changed lines, with its line before and after the fix, so a reader can check each pair. They come from three runs of the workflow: [the changed lines](https://github.com/kphutt/gdmutant/actions/runs/49157140494), [gdUnit4's changed lines again](https://github.com/kphutt/gdmutant/actions/runs/49167070237), and [the whole files](https://github.com/kphutt/gdmutant/actions/runs/49167099211).

- **A mutant was linked to the bug for 1 of the 10 bugs.** In gdUnit4's `43df284f`, an `or` changed to `and` survived the older tests and was killed by the fix's new test.
- **Only 5 of the 10 had a mutant to check.** For the other 5, no mutant on the changed lines exists both before and after the fix. Those 5 stay in the total. In 3 of the 5 that could be checked, the older tests already killed every such mutant. Only 2 had one they missed, and in one of those the fix's new test missed it too.
- **Survivors to read per linked mutant:** 3,005, the survivors in all ten bugs' files, plus up to 20 in mutants that never ran. Nobody knows in advance which file holds the bug. The linked bug's own file had 93.
- **Machine time:** 52 hours in the whole-file runs that finished. Counting every job of the three runs, lost and repeated ones too, GitHub's runners worked 81 hours.

Limits on these numbers:

- Ten bugs are too few to say how often this happens in general. Part 2 asks the main question.
- Don't set the 1 in 10 beside the 70% and 73% under "What is already known". Those studies used other languages, other operators and their own way of matching a mutant to a bug. Here a mutant has to exist both before and after the fix, and for 5 of the 10 none did.
- For gdUnit4 and beehave, the step that finds which lines the tests reach failed. So their `survived` column includes mutants no test reaches, which Godot Dialogue Manager lists apart as `no_coverage`. Don't compare survivor counts across projects.
- For gdUnit4's `956bbffa`, three of six whole-file jobs lost their runner partway. Jobs 4 and 5 stopped at the same point on both tries; the log of job 3's second try could not be read. Those three jobs' counts come from their progress lines, and their kills are what is left after survivors and timeouts. 20 of its 452 mutants never ran. They are not counted as caught, because no result was recorded for any of them and which one was running is not known. Its minutes count only the finished jobs.
- Every gdUnit4 result on the changed lines comes from the rerun under the run-once-more rule above. `3eea231b` got no result on its first run; the other four first runs gave the same result for every mutant.

In the first file, `older_tests` counts the older tests that pass on the fixed code, and `new_tests` counts the tests in the files the fix adds or changes, or every test for Godot Dialogue Manager. `in_both` is the number of mutants on the changed lines that exist both before and after the fix. An empty `no_coverage` means it is not known.

In the first file, `lines_reached` says whether the older tests ran the fixed lines, `link_minutes` is the run on the changed lines, and `file_minutes` the whole-file run, both in machine minutes. In the second file, `column` is where the change starts on its line. `before` is the older tests' result on the code before the fix. `older` and `own` are the results on the fixed code, with the older tests and then with the fix's new test added. `line_after`, `code_after`, `older` and `own` are empty when no matching mutant exists after the fix. `linked` is yes when `older` survived and `own` killed it.

## Part 2. Would killing mutants have found the bug?

This is the main part. For each bug, two fresh AI agents get the same code from before the fix, the same older tests, the same model, and the same caps on new tests and tokens. Neither is told that a bug exists.

Both get the same request: strengthen the tests for this file. **The only difference is that one also gets the list of survivors for the whole file.** It is the whole file because a list for the fixed lines alone would give away where the bug is. The agent is not told to kill the mutants: a test that kills a mutant has to pass on the current, buggy code, so that goal would push it towards protecting the bug.

Both are told to take expected results from the docs, names and comments, not from what the code does now, and to report any test they believe is right but that fails. Neither gets the git history or web access.

Then run each new test on the code before and after the fix:

| Before the fix | After the fix | Meaning |
|---|---|---|
| Fails | Passes | **Found the bug**, once confirmed |
| Passes | Fails | **Locked the bug in.** The test recorded the wrong behaviour as correct |
| Passes | Passes | Missed it |
| Fails | Fails | Bad test, or a different bug. A person checks |

A crash or an unrelated change in the same commit can also give the first two results. So a person who can't see which agent wrote the test confirms that it fails because of the behaviour the fix changed. One run can both find a bug and lock it in, so the two are counted separately.

"Locked the bug in" matters. Killing a mutant on buggy code can produce a test that protects the bug, and a score would count that as a success.

Result: bugs found with mutants, bugs found without, and bugs locked in by each, compared bug by bug.

## Part 3. What does it catch before a commit?

Parts 1 and 2 look at old bugs. This part watches real work. A script compares two of gdmutant's JSON reports for the same file, one from before the work and one from after:

- survivors gone, code unchanged: a test gap was closed;
- survivors gone, code changed: run the new tests on the old code. A failure is a possible bug, and someone writes one line: bug, intended change, or cleanup.

Also log runs that led to nothing, and the minutes spent. The log stays on the machine. Part 3 has no comparison group, so it gives examples and a cost, not proof.

[`record_survivors.py`](../../scripts/record_survivors.py) does this. It reads the steps this way:

- A survivor is gone when a test now catches it, or when its line was changed or removed. One the second run did not test is not gone.
- A mutant that no test reaches counts as a survivor.
- When the code changed and a survivor is gone, the new tests run first on the new code, where they must pass, and then on the old code.
- If they pass on the old code too, they run once more with the file broken, where they must fail, or the script logs nothing. Passing on the old code shows no bug. The run closed a test gap if one of them catches a survivor whose line was kept, and otherwise led to nothing.

## Where it helps

For each bug, record before seeing any result:

- kind of code: plain logic, scene or node, input, timing, drawing;
- kind of bug: wrong condition, wrong value, missing case, wrong order, wrong idea of what the code should do;
- whether the older tests already ran the fixed lines.

Expected from past work: mutants help most with wrong conditions and values, in plain logic that tests already run. They help least with missing features and wrong ideas, since no small change to the code stands in for those. The study can prove this wrong.

## Size and stopping

1. **Pilot:** about 10 bugs through parts 1 and 2. It shows only whether the method works and what it costs. If the two agents truly differ on 1 bug in 10, ten bugs would show no difference at all about a third of the time.
2. **Full size:** set before the full run, from the numbers below and how many fixes qualify. The test is an exact McNemar test (p < 0.05), which looks only at bugs that one side found and the other missed. It needs at least 6 of those, all on the same side. If the agents differ on 1 bug in 10, an 80% chance of seeing a real effect takes about 80 bugs when every difference favours one side, and about 230 when they split 4 to 1.
3. **If Godot has too few:** say so and report the counts without a claim. Then consider the same steps with a Python mutation tool and a public set of bugs such as [BugsInPy](https://github.com/soarsmu/BugsInPy), as a separate study. gdmutant only handles GDScript, and the two results are never added together.
4. **If the agent ignores the list:** when the pilot's agents with the list kill no more of the listed survivors than the others do, the comparison tests nothing. Change the request and run a new pilot.

Before the full run, write down the smallest gain worth having. Then report the difference with a 95% interval, as one of three results:

- **Useful:** agents with the list find more bugs, the test supports it, the measured gain itself, not the low end of its interval, is at least the smallest worth having, and their extra locked-in bugs are fewer than their extra found bugs.
- **Little help:** the interval rules out the smallest gain worth having.
- **Inconclusive:** anything else. Too few bugs is not the same as no effect.

All three are reported the same way.

## What could mislead

- **The AI may have seen the fix in training.** Both agents share this, so it inflates both. Prefer fixes newer than the model's training data and report those separately.
- **AI agents are not developers.** The result is about agents writing tests. That is how many teams now write them, but it is a different claim.
- **Agents vary between runs.** Run each agent three times per bug, report all three, and count a bug as found when at least two runs find it, and as locked in when at least two runs lock it in.
- **More tests find more bugs.** Both sides have the same caps on tests and tokens. Report what each side used.
- **Only fixed bugs with tests are in the sample.** Bugs nobody found or tested are missing.
- **We make the tool.** Fix the rules and the list first, publish every result and the scripts, and make no claim about other tools.

## Order of work

1. Build the list of fixes and the rule. Stop if fewer than 10 qualify across the four projects, and report that.
2. Part 1 on the pilot bugs.
3. Part 2 on the same bugs.
4. Set the full size from the pilot, or stop and report why.
5. Part 3 runs alongside, from the day its script is merged.

Other projects' code runs only on GitHub's runners. Publishing any result needs the maintainer's yes.

## Changes

- 2026-12-12, before any run: added the candidate list and the readings of the rule under "The bugs".
- 2026-12-13, after trial runs of the checks that pick the fixes, and before any mutation test: added the last three readings there. In those runs, older tests failed because of how we ran them: with no screen, no debugger or no C# code. The first version of the rule said "run headless" for every project. No threshold changed.
- 2026-12-13, after the deciding run and before any mutation test: added "Which fixes count". No rule changed.
- 2026-12-13, before any mutation test: added "The ten pilot bugs" and the rule that picks them. The rule to skip a fix that only adds a function was written after reading the drawn fixes, and two kinds of bug were corrected after the number of mutants in each file was known.
- 2026-12-13, before any mutation test: added how the workflow reads the steps of part 1. No step changed.
- 2026-12-13, after most of the runs on the changed lines, with their results known: added the rule that a run that reports no test is run once more. In one of three runs of gdUnit4's older tests, with no mutant in the code, Godot printed errors as it shut down and wrote no report, so that bug got no result. No threshold changed.
- 2026-12-13, before any part 3 run: added how the script reads the steps of part 3. The script compares two reports it is given, where the page said it would keep them itself.
- 2026-12-18, after part 1 finished: added its results, with the maintainer's yes to publish them. No rule changed. gdUnit4's `956bbffa` was not run a third time, because two of its three lost jobs stopped at the same point on both tries.
