---
name: drive-spec
description: "Build a spec's slices one at a time on one spec branch, then review, QA and open one draft PR."
disable-model-invocation: true
---

# drive-spec

`/drive-spec <spec-issue> [--base <branch>]`

Build a spec issue's slices, one at a time, on one spec branch `agent/local-spec-<n>-<slug>` in its own worktree, into one draft PR `spec branch → base`. The checkout you stand in is never touched. State lives in the tracker, the spec branch and the status file, so any later session resumes the run.

`drive-spec`, the script beside this file, runs every deterministic part; `drive-spec --help` lists its commands. Run each command bare, nothing piped after it: its exit code is the verdict.

| Exit | Meaning |
|---|---|
| 0 | done; do what it prints next |
| 2 | refused: it names the broken rule; fix that, never route around it |
| 3 | halted for the operator: relay its line and stop |
| 4 | the gate is red |

`build`, `review` and `verify` can run for an hour: run them through the Bash tool's `run_in_background`, with no `timeout`, then end the turn; the harness wakes you with the exit code. One of them runs on a spec at a time: a second refuses (exit 2) while the first runs.

Hand work to subagents through context pointers: the brief file the script wrote, issue numbers, the worktree path. A `next:` line names the subagent's model: pass it as the Agent tool's `model`. Start each subagent fresh.

## Steps

1. **Resume or plan.** Run `drive-spec next <spec>` and run what it prints. A spec with no run yet gets `drive-spec plan <spec>`: exit 2 refuses the spec, so report its reason and stop; exit 0 goes on to step 2.

2. **Build.** `drive-spec build <spec> [--base <branch>]`, in the background. It opens the spec worktree, then takes each ready slice in order, leaving those labelled `ready-for-hitl` or `ready-for-human` to a person: it launches an implementer agent on [`IMPLEMENTER.md`](IMPLEMENTER.md) in the spec worktree, which checks its slice with lint and the tests covering its change, and checks the agent's report and its commits. With a `sliceVerify` gate set, it runs that gate on the slice and sends a red back to the same agent until `maxReds` reds in a row; a red answered with no new commit halts at once. On green it pushes, opens the draft spec PR on the first slice, and closes the slice with a comment naming its commits. A change that deletes a test or edits a gate file must name it as a deviation. Before each slice it waits up to 30 minutes while the machine is short of memory, then halts. A slice its agent stops on before committing anything is set aside while the slices that do not need it are built; the run then halts naming it, as it does for a slice that waits on a person's, and when every slice is a person's. A halted slice resumes once its blockers are closed, with a fresh agent that keeps the slice's start, so every commit it made since is judged and listed; resuming a halted run starts its count of reds afresh. Done when it exits 0 with `next: drive-spec review`.

3. **Review.** Run `drive-spec review <spec>` and do what it prints until it prints `review done`. It merges base into the spec branch and runs the verify gate on the merged head, then prints, in turn:
   - a fixer brief for a red gate, until it is green or `maxReds` halts the run: hand it to a fixer subagent, then `review` again;
   - a reviewer brief, from [`../review-fix-pr/REVIEWER.md`](../review-fix-pr/REVIEWER.md): hand it to a reviewer subagent, which writes the findings file;
   - a fixer brief, [`FIXER.md`](FIXER.md), per batch of up to five bug, rule or improvement findings, grouped by file: hand each to a fresh fixer subagent, then `review` again for the next. A fixer marks each finding it declines in the findings file; those go to the operator with the judgement findings. With the first batch, give the operator those judgement findings, each with its recommendation, and carry on without waiting (see Judgement calls);
   - after the last batch, the gate on the fixes: a red prints a brief for a fresh fixer, then `review` again.

   One pass only. A review is done for the head it ended on: a commit after it, such as a slice added later, makes `review` print a reviewer brief for the new commits alone, keeping the findings still open.

4. **QA.** `drive-spec qa <spec>` prints the QA subagent's prompt for `/qa-pr` on the spec PR; with `"qa": false` it points straight at step 5. A failed scenario halts the run: `drive-spec finish <spec> halted --why '<the failed scenarios>'`.

5. **Finish.** `drive-spec finish <spec> done`. It refuses until every slice but those left to a person is closed, the review is done, the pushed head has a green gate verdict, and QA passed on it. It writes the spec PR body (`Refs #<spec>`, slices, those left to a person, verification, deviations, unverified, left from review) and posts the status comment. The spec worktree stays until the PR merges. Your last message opens with what it printed.

## Judgement calls

When the operator accepts some, post the decision on the spec as a comment that opens `Operator decision.` Wait for `review done`, then, before committing anything, set each accepted finding's `kind` to `improvement` in the findings file, drop its `declined`, and run `drive-spec review <spec>`. It prints a fixer brief for them, gates the fix, then prints a reviewer brief for the fix alone; follow it to `review done`, then QA and finish as usual. This works on a finished run too.

## Questions

A decision only the operator can make: `drive-spec ask <spec> '<question>'`. It posts the question on the spec issue, sets the status `waiting` on it, and stops the run. The operator answers with a comment that opens `Operator decision.`; every brief points at the spec's comments, so the answer reaches the next agent. Resume with `/drive-spec <spec>`. An answer that arrives as a prompt instead (`dispatch answer`): post it on the spec as a comment that opens `Operator decision.`, then resume.

## Config

`.claude/drive-spec.json` in the repo root:

| Key | Default | |
|---|---|---|
| `verify` | required | the verify gate, a shell command: the full suite |
| `sliceVerify` | none | a gate run on each slice before it lands; none leaves each slice to its agent's lint and tests, and the full suite to the review |
| `bootstrap` | none | run once in the spec worktree |
| `baseBranch` | repo default | |
| `maxReds` | 3 | reds in a row before the run halts |
| `verifyTimeoutMinutes` | 60 | a gate still running then is stopped and recorded red; time it waits for a slot counts |
| `worktreeRoot` | `.claude/worktrees` | |
| `models` | implementer, reviewer: opus; fixer, qa: sonnet | |
| `agent`, `agentResume` | `claude -p … --permission-mode auto` | the implementer's argv; `{session}` in `agentResume` |
| `qa` | true | false for a repo with no app to run |

`/qa-pr` reads its own `qa*` keys from the same file.
