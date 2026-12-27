---
name: implement-spec-cloud
description: "Build a spec's tickets with subagents in a cloud thread, into one draft PR that is reviewed and QA'd. Use only when the user asks to implement a spec in the cloud."
---

# implement-spec-cloud

`/implement-spec-cloud <spec-issue>`, with the spec's GitHub issue number.

The cloud counterpart of `/implement-spec`: the whole spec on one **integration branch**, the branch this session is assigned to push to, in one draft PR into the repo's default branch.

You orchestrate. Subagents do the hands-on work, debugging included, each started fresh. Hand them **context pointers** (issue numbers, worktree paths, branch names) and let them read the rest.

## Cloud rules

- **Stay in the turn.** Work left in the background is likely stopped soon after a turn ends. Run subagents in the foreground; to run two at once, send both Agent calls in one message.
- **Worktrees come from `git worktree add`.** The Agent tool's `isolation` option can be refused in a cloud thread.
- **GitHub goes through `gh api`**, REST only. `gh issue` and `gh pr` are refused. Tell every subagent.
- **Push after every merge.** The container can be recycled; pushed commits and closed tickets are what a later session resumes from.
- **The full test suite runs in CI**, once, when the PR is marked ready. A cloud container is slow at it, and tests can fail there that pass in CI.

## Steps

1. **Read the graph.** Read the spec issue and its comments, then run `~/.claude/skills/drive-spec/drive-spec plan <spec>` from the checkout. It only reads the tracker, and prints the tickets in build order with their blockers: `closed` is done, `hitl` is a person's, `waiting` needs an open issue outside the spec or a person's ticket, `todo` is yours. If it refuses the spec, report why and stop. The **frontier** is every `todo` ticket whose blockers are all closed. Done when you can name the frontier.

2. **Prepare the integration branch.** Fetch the default branch. A new run starts the integration branch from its tip; a resumed run keeps the commits already on the branch. If the branch holds unmerged work that is not this spec's, stop and ask. Run the repo's bootstrap (`bootstrap` in `.claude/drive-spec.json`, when set) in the checkout. Done when the checkout is clean, on the integration branch, and bootstrapped.

3. **Build the frontier, two tickets at a time.** Prefer two that touch different parts of the app. For each ticket:
   - `git worktree add /tmp/spec-<spec>/<ticket> -b ticket-<ticket> <integration branch>`, then run bootstrap there. These branches stay local.
   - Start an implementer subagent with the brief below.

   Done when both subagents have reported.

4. **Land each finished ticket, one after the other.**
   - Check that its worktree is clean and its commits are there, then merge it into the integration branch with `git merge --no-ff`. Give a conflict to a fresh subagent, which also reruns the tests covering both sides.
   - Push the integration branch.
   - On the first landing, open the draft PR. Its body says `Refs #<spec>` and lists the tickets as `Refs #<ticket>`: closing keywords stay out, because a person closes the spec after QA.
   - Comment on the ticket with its commits, deviations and anything unverified, then close it.
   - Remove its worktree and its local branch.

   A ticket its subagent could not finish stays open, with a comment saying why. Keep its worktree, set aside the tickets that need it, and carry on with the rest.

5. **Repeat steps 3 and 4** on the new frontier until no `todo` ticket is ready. If tickets were set aside, report them with the question each one needs answered, and stop here: review and QA wait for the whole spec. Tickets left to a person, and those waiting on them, do not hold up the rest; list them in the PR.

6. **Review.** Merge the default branch into the integration branch and push. Call the Skill tool with `review-fix-pr` and the arguments `<pr> --review-only`, giving `#<spec>` and its tickets as the spec pointer, since the PR body has no closing keyword for it to find. `--review-only` leaves out its fix pass, which runs the full suite locally. Hand every bug, rule and improvement finding to one fresh fixer subagent, which fixes each one or says why it declines, and runs lint and the tests covering its changes. Push, and reply on each finding's thread. Judgement findings go to the user. Done when every finding has a fix, a reason or a place in your report.

7. **QA.** Start a fresh subagent to call the Skill tool with `qa-pr` and the PR number. Give failed scenarios to a fresh fixer subagent, push, and run QA again. After two rounds that still fail, stop and report. Done when the newest `qa-pr done` comment names the PR's head and says `0 failed`.

8. **Hand over.** Rewrite the PR body: `Refs`, the tickets, those left to a person, deviations, anything unverified, and open judgement findings. Mark the PR ready, which starts CI: `gh api -X POST repos/<owner>/<repo>/pulls/<pr>/ccr/ready_for_review`. Follow CI by subscribing to the PR's activity, and give a red run to a fresh fixer subagent. A fix pushed after QA needs QA again on what it touched. Remove `/tmp/spec-<spec>`. Report the PR, its CI result, and what needs the user. Merging waits for the user's approval; tell them the PR should keep a merge commit, so each ticket stays traceable.

## Implementer brief

```markdown
Build one ticket of a spec.

Worktree: <path>, on branch ticket-<ticket>. It is already bootstrapped. Run every command there, starting each one with `cd <path> &&`.
Ticket: #<ticket>. Spec: #<spec>. Read both with their comments, through `gh api repos/<owner>/<repo>/issues/<n>` and `.../issues/<n>/comments`; `gh issue` and `gh pr` are refused here. A comment that opens `Operator decision.` overrides both.

Read `AGENTS.md` or `CLAUDE.md` first, and the docs they point at for the area you change. Call the Skill tool with `tdd`, and build the smallest change that meets every acceptance criterion of this ticket. Changelog entries, where the repo keeps them, cite the spec's issue, never the ticket's own.

Before you report, merge <integration branch> into your branch, then run the repo's lint command and the tests covering your change until both pass. Leave the full suite to CI. Commit everything, so `git status --short` prints nothing. Leave pushing, the PR and the tracker to the orchestrator.

Report: done or not; the commit SHAs; the lint and test commands with their results; each criterion you built differently, and why; each behaviour no test covers. If you cannot finish, name the blocking question or failing test.
```
