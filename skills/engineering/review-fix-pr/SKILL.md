---
name: review-fix-pr
description: "Review a PR or branch for bugs, spec gaps and broken rules; on a PR, post the review, fix what it found, and reply. Use for any code review, in place of /code-review."
---

# review-fix-pr

`/review-fix-pr [<pr>] [--review-only]`
`/review-fix-pr --branch [<base>]`

Two passes over one PR: one reviews the PR and posts the review, a second fixes its **bug**, **rule** and **improvement** findings, pushes, and replies thread by thread. **Judgement** findings go to the owner in the review's summary and are never fixed. `<pr>` defaults to the PR whose head is the current branch.

`--branch` reviews the current branch against `<base>` (default: the repository's default branch) with no PR: run [`REVIEWER.md`](REVIEWER.md) on the current checkout, with `<path>` the checkout's root, `<base>` `origin/<base>`, `<head>` `HEAD`, `<out>` `/tmp/branch-<name>.findings.json` (`<name>` the branch name, `/` as `-`), the spec pointer "none" unless the branch name names an issue (`#<n>` then), and the `<If PR: …>` and `<If SINCE: …>` sentences dropped; print its findings grouped by kind, and stop. Nothing is posted, fixed or pushed.

The PR head is worked in its own worktree; the checkout you are standing in is never touched — unless it already *is* the PR head (step 2). Reviewer and fixer are separate subagents so the fixer never grades its own review. Communicate with them through context pointers — PR number, review id, worktree path, verify command — and let them read the rest themselves.

Briefs, filled in and handed to the subagents:

- [`REVIEWER.md`](REVIEWER.md) — the read-only review pass, shared with drive-spec.
- [`FIXER.md`](FIXER.md) — the fix pass.

GitHub goes through the REST API with `gh api`, never `gh pr` or `gh issue`: those use GraphQL, which the cloud-session GitHub proxy rejects. Resolve the repository once, at run start, from the origin URL (a cloud session's origin points at a proxy `gh` does not recognise, so `{owner}/{repo}` placeholders fail), and fill it into each brief as `<owner/name>`:

```sh
repo=$(git remote get-url origin | sed -E 's#(\.git)?/*$##' | awk -F'[/:]' '{print $(NF-1)"/"$NF}')
```

## Steps

1. **Resolve the run.** Without `<pr>`, take the open PR whose head is the current branch: `gh api "repos/$repo/pulls?state=open&head=${repo%/*}:<branch>" --jq '.[0].number'`. Then `gh api "repos/$repo/pulls/<pr>" --jq '{number, title, state, draft, body, base: .base.ref, head: .head.ref, fork: (.head.repo.full_name != .base.repo.full_name)}'`. The linked issue is the first `#<m>` after a closing keyword (`Closes`, `Fixes`, `Resolves`, any tense) in the body. Refuse a closed PR or a fork head (no push access). Read `bootstrap`, `verify`, and `worktreeRoot` from `.claude/drive-spec.json` in the repo root when present; else no bootstrap, verify gate from the repo's `CLAUDE.md` or `AGENTS.md`, root `<repo root>/.claude/worktrees`. The **verify command** wraps the gate: `<skill dir>/../drive-spec/drive-spec verify pr-<n> <worktree> --gate '<verify>'`. It records each verdict against a commit, stops a gate that overruns, and queues behind the repo's verify lock. Only you run it, never a subagent: through the Bash tool's `run_in_background`, with no `timeout`, then end the turn; the harness wakes you with its exit code. Run it bare: its exit code is the verdict. Done when PR, base, head, linked issue, verify command, and worktree path are printed.

2. **Open the PR worktree.** `git fetch --prune origin`, then `git worktree add <root>/pr-<n> -B <head> origin/<head>`. Reuse the path when it is already on `<head>`. When `<head>` is checked out in the worktree you are standing in — the usual case after opening the PR from it — and that tree is clean (untracked files allowed) and level with `origin/<head>`, work there instead and skip the worktree removal in step 6; dirty or diverged, stop and say so. A finished drive-spec run leaves its spec worktree on `<head>` (`agent/local-spec-<n>-…`, with `state` `done` in `$(git rev-parse --git-common-dir)/drive-spec/status/spec-<n>.json`): work there on the same terms. A head checked out at any other path belongs to another session — stop and name the path. Run bootstrap there. Done when the worktree sits at origin's head.

3. **Review.** Dispatch a reviewer subagent with REVIEWER.md filled in, `<base>` as `origin/<base>`, `<head>` as the worktree HEAD, the linked issue as the spec, and `<out>` as `/tmp/pr-<n>.findings.json` — outside every repo and worktree, because a worktree-isolated session cannot write beside its worktree. Turn the findings into a reviews-API payload:

   ```sh
   jq '{event: "COMMENT",
     body: ("review-fix-pr: \([.findings[] | select(.kind == "bug")] | length) bug, \([.findings[] | select(.kind == "rule")] | length) rule, \([.findings[] | select(.kind == "improvement")] | length) improvement, \([.findings[] | select(.kind == "judgement")] | length) judgement."
       + ([.findings[] | select(.kind != "judgement" and (.line | not)) | "\n- **\(.kind)**: \(.finding) \(.fails // .rule // .recommend)"] | join(""))
       + (if any(.findings[]; .kind == "judgement") then "\n\n### For you\n" + ([.findings[] | select(.kind == "judgement") | "- \(.path // "")\(if .line then ":\(.line)" else "" end) \(.finding) Recommend: \(.recommend)"] | join("\n")) else "" end)),
     comments: [.findings[] | select(.kind != "judgement" and .line) | {path, line, side: "RIGHT",
       body: (if .kind == "bug" then "**Bug.** \(.finding)\n\nFails: \(.fails)" elif .kind == "rule" then "**Rule.** \(.finding)\n\n> \(.rule)" else "**Improvement.** \(.finding) \(.recommend)" end)}]}' \
     /tmp/pr-<n>.findings.json > /tmp/pr-<n>.review.json
   ```

   Post it: `gh api --method POST repos/$repo/pulls/<n>/reviews --input /tmp/pr-<n>.review.json`; if the API rejects an inline line, move that comment into the body and post again. Record the returned review id. Done when the review is on the PR. With `--review-only`, or with nothing but judgement findings, skip to step 6.

4. **Fix.** Dispatch a fixer subagent with FIXER.md filled in. When it reports, run the verify command. Red goes back to the same fixer (SendMessage) with the failing tail, and its next report to the verify command again. Done when the verify command prints green on the fixer's HEAD, with its commits and one reply per addressed comment id. The fixer reporting red, or `verify` refusing after reds in a row, halts the run: print its reason and the worktree path, leave the worktree, push nothing, and post the status comment.

5. **Push and reply.** Confirm `git log origin/<head>..HEAD`, run from the worktree as its own command (a worktree-isolated session refuses `git -C` and chained git), is non-empty and the worktree is clean, then confirm step 4's green verdict is for this HEAD: the verify command prints `green … (already verified)` at once when it is. Anything but green halts the run as red, the same as in step 4. Then push. Post each reply as a thread reply: `gh api --method POST repos/$repo/pulls/<n>/comments/<id>/replies -f body=…`; a since-deleted comment is skipped, never fatal. Post the fixer's summary: `gh api repos/$repo/issues/<n>/comments -f body=…`. If the PR is a draft, leave it a draft: never mark it ready, and wait for no CI, since a repo may skip CI on drafts and run it once when the PR is marked ready. Otherwise, when the repo has `scripts/agents/wait-ci`, run `scripts/agents/wait-ci <n> <pushed sha>` from the worktree through the Bash tool's `run_in_background`, and end the turn; its exit wakes you. Exit 3 (`dirty: …`) means the PR conflicts with its base and no CI run will start: say so in the status comment. Any other non-zero exit names the failed jobs: put them in the status comment. Done when every reply and the summary are on the PR, and, on a PR that is not a draft, CI has an outcome.

6. **Clean up.** Delete `/tmp/pr-<n>.findings.json`, `/tmp/pr-<n>.review.json` and the verdicts at `$(git rev-parse --git-common-dir)/drive-spec/pr-<n>`. If step 2 created the worktree, `git worktree remove --force <root>/pr-<n>` and `git worktree prune`; a reused worktree stays. Print the PR URL and a count of findings raised, fixed, and declined. Post the status comment last. Done when it is on the PR.

## Status comment

A fresh comment on the PR as the run's last action, never an edit: edits notify no one, and this comment is how the operator learns the run is over.

```sh
gh api repos/$repo/issues/<n>/comments -f body=… --silent
```

| Outcome | Body |
|---|---|
| done | `review-fix-pr done: <raised> findings, <fixed> fixed, <declined> declined.` |
| review only | `review-fix-pr done (review only): <raised> findings posted.` |
| halted | `review-fix-pr halted in the fix pass: <one line why>. Worktree kept at <path>.` |
