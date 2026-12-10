# Tracker

GitHub Issues via the REST API with `gh api`. Never `gh issue` or `gh pr`: they use GraphQL, which the cloud-session GitHub proxy rejects. The issue body format is a load-bearing contract, written by `/to-spec` and `/to-tickets`: headings at `##` level, `## Parent` holding the spec's `#<n>`, `## Blocked by` listing `- #<m>` items (or `- owner/name#<m>`, as a Linear-to-GitHub mirror writes them).

Resolve the repository once, at run start, as `owner/name` from the origin URL; `{owner}/{repo}` placeholders are not used because a cloud session's origin points at a proxy `gh` does not recognise.

```sh
repo=$(git remote get-url origin | sed -E 's#(\.git)?/*$##' | awk -F'[/:]' '{print $(NF-1)"/"$NF}')
```

REST reports state in lowercase: `open`, `closed`. The issues endpoints also return pull requests; drop any item with a `pull_request` key.

## Discovery, blockers and slice state

`drive-spec plan <spec>` computes all three; this section is the contract it implements, and `test_drive_spec.py` holds it to it.

- **Spec**: identified structurally: it has tracer-bullets and no `## Parent` of its own. Title and labels do not matter.
- **Discovery** never lists every issue: a large repo's full list outlasts the network timeout. It takes the search endpoint's issues naming `#<spec>` in their body, plus every issue updated in the last hour, listed exactly (`issues?since=`), since search indexes lag and a ticket written seconds ago must be found; it filters both locally. With an issue cache, the list starts at the cache's `fetched_at` (stamped 5 minutes before its fetch) when that is later than an hour ago: the cache holds what the earlier lists found.
- **Conditional reads**: the spec issue, its `sub_issues`, each open slice's `blocked_by`, an outside blocker and the spec branch's open PRs are sent with the ETag of their last one-page answer, kept in the issue cache; a `304 Not Modified` costs no rate limit, and the kept answer stands in.
- **Membership**: a slice is a native sub-issue of the spec (`issues/<spec>/sub_issues`, paginated, read afresh on every plan; an issue's `parent_issue_url` keeps it in the issue cache), or an issue whose first `#N` under `## Parent` is the spec. Either one suffices: the union is the spec's slices.
- **Blockers**: the union of the refs that open a blocker line in the body and each open slice's GitHub blocked-by dependencies (`issues/<m>/dependencies/blocked_by`, read afresh on every plan). A spec mirrored from Linear has no native dependencies, so its body is the only source; one with both counts each. Blockers that are slices of this spec order the build. Any other is **outside** the spec: it orders nothing, and while it is open the slice is `waiting`.
- **Blocker line**: under `## Blocked by`, a list item (`-`, `*`, `+` or `1.`, an optional `[ ]`) whose text starts with a ref, or a line of refs and nothing else; anywhere in the body, a line starting `Blocked by:` (bold or not) followed by a ref. Its blockers are the run of refs at that start, joined by `,`, `&`, `and` or spaces: `- #3, #4: the schema, unlike #6` names #3 and #4. A ref is `#<n>` or `owner/name#<n>`; the qualified form counts only when it names the run's repo (case-insensitive), so `* acme/app#4244 (native blocked-by link set).` names #4244 in `acme/app`, and a ref into another repo blocks nothing. Every other `#<n>` is prose, under `## Blocked by` or not: `#570 lands in either order` blocks nothing.
- **Outside blockers closed**: `start` of a slice with any blocker outside the spec first merges `origin/<base>` into the spec branch and pushes it, as `drive-spec sync-base` does, so the slice builds on what closed its blocker. A conflict refuses, naming the merger and `sync-base` to run before `build` again.
- **Order**: repeatedly take the slice, open or closed, whose blockers are all taken, lowest number first. Anything left over is a cycle: refuse, naming only the slices on it.
- **State**, first match wins: `closed` (issue closed; a closed slice's branch may linger on origin, see WORKTREES.md, Remove); `held` (a cloud session and the `localOnly` label); `waiting` (a blocker outside the spec is open); `open-pr` (an open PR into the spec branch from `agent/issue-<m>-*`); `in-flight` (that branch on origin, no PR); `todo`.
- A failed tracker or git call fails the plan loudly, never an empty plan: an empty one would refuse the spec for the wrong reason.

## Labels

Created on first use, never assumed. `agent:in-progress` (green) goes on in `drive-spec start` and comes off in `drive-spec land` or `drive-spec halt`. `agent:blocked` (red) goes on in `drive-spec halt`; `drive-spec unblock <spec> <m>` removes it once the operator says the slice is fixed, and until then `frontier` and `start` refuse to go on. `agent:deferred` (light blue) goes on in `drive-spec defer`: the plan leaves the slice out, as if it were no slice, and the operator removes it by hand to put the slice back.

## Progress comment

One comment on the spec issue, found by its marker and edited in place, created when absent. `drive-spec progress <spec>` writes it, and `drive-spec land` refreshes it after every landing.

```markdown
<!-- implement-spec -->
**Building `agent/local-spec-<n>-<slug>` → `<base>`**

- [x] #12 Create the serializer
- [ ] #13 Wire the export route ← building
- [ ] #14 Add the download button
- [ ] #15 Check the export in the desktop app ← held for a local run

Spec PR: #<pr>

_Updated <ISO timestamp> from <hostname>._
```

Every slice in build order; closed slices ticked; `← building` on open slices labelled `agent:in-progress`; held slices marked; waiting slices marked `← waits on #<b>`; the spec PR line once it exists.

## Status comment

A fresh comment on the spec issue as the run's last action, never an edit: edits notify no one, and this comment is how the operator learns the run is over. `drive-spec finish <spec> <outcome>` posts it, refreshes the progress comment, and writes the final status, with `branch` and `pr_url` so the dispatcher can relay the PR and watch it for overlaps; `drive-spec halt` finishes as `halted`. The first line is the outcome; every outcome but done adds the resume command (default `/drive-spec <spec>`, else `--resume`) on a second line.

| Outcome | First line | Refused when |
|---|---|---|
| done | `drive-spec done: all <k> slices landed, review clean. Spec PR #<pr>.` With a `Left from review:` list in the spec PR body (or `--left`), `review left findings open`, then the list | a slice is open, no spec PR is, or (unless `qa` is `false`) no `qa-pr done` comment names its head with 0 failed |
| halted | `drive-spec halted on #<m>: <why>.`, or without a slice `drive-spec halted: <why>.` | no `--why` |
| conflicts | `drive-spec halted before building: the spec and its slices disagree.`, then the list from `conflicts.md` | `conflicts.md` is empty |
| ceiling | `drive-spec paused at maxSlices: <landed> of <k> slices landed.` | |
| held | `drive-spec paused: only held slices remain (#<m>, …). Resume in a local session.` | no slice is held |
| waiting | `drive-spec paused: what is left waits on issues outside the spec: #<b> (for #<m>, …), …. Resume once they close.` The status file's `next` is the `build` command, with the run's flags | no slice is waiting |
| refused | `drive-spec refused #<spec>: <the plan's refuse line>.` | the plan does not refuse |

## Integration and landing

`drive-spec integrate <spec> <m>` and `drive-spec land <spec> <m>`; this is the contract they implement, held by `test_drive_spec.py`.

- **Verdicts**: `drive-spec verify <spec> <worktree>` runs the run's gate (pinned with `drive-spec gate`, else `verify` from `.claude/drive-spec.json`) on a clean worktree's HEAD (untracked files don't count, and are named in a warning: the gate sees them, the commit lacks them), under its repo's verify lock, so gates in one repo queue for the full suite instead of exhausting CPU and memory, and never share a test database: some repos, such as ldf and lauza_loistl, give every worktree the same one. Gates in different repos run side by side, so a repo's suite must share no database, port or Redis with another repo's. It records the verdict, and the gate that gave it, against that commit in the notes directory. Only a green record from the run's gate lets a commit merge; an implementer's claim never does, nor a verdict from any other gate, so re-pinning the gate re-runs it. A commit already green under that gate is not run again. `--gate` is refused for a spec: it is `/review-fix-pr`'s, with `pr-<n>`.
- **One at a time**: integrate holds a lock per spec, so the orchestrator stays the sole writer advancing the spec branch. Implementers may keep building in parallel.
- **Refusals**, exit 2: a dirty worktree, a merge in progress, a commit with a body or trailer (subject line only), or a new PR without `--report`, a report missing its `Deviations:` or `Unverified:` list, or a `localOnly` slice's report without `Proof:`.
- **Slice PR**: `slice branch → spec branch`, titled after the issue, body `Slice of #<spec>. Ref #<m>.`, then `Verification:` (the gate, then `Verdict: pending` until the verified integration HEAD replaces it with `green <sha> at <time>`, then any `Local proof` or `Run proof` line), then the implementer's `Unverified:` and `Deviations:` lists. `Ref`, never `Closes`: merging into a non-default branch would not auto-close, and land closes the issue only after the merge is confirmed.
- **Loop**: fetch, record the spec branch SHA, merge it into the slice, verify, push. When the spec branch moved meanwhile, go again. A conflict aborts the merge and exits 3, naming the SHA and files for a merger: `build` launches it as an agent from MERGER.md. Red exits 4 with the worktree intact.
- **Merge**: only after GitHub computes `mergeable` (it reads `null` until then) on exactly the verified HEAD, and with that SHA pinned in the merge call, so a branch that moved underneath cannot merge. `merged_at` must then be set: a queued or blocked merge is not landed.
- **Land**: refuses a slice with no merged PR. Then pulls the spec worktree, comments `Landed in #<pr> on \`<spec branch>\`.` and closes the issue, removes `agent:in-progress`, removes the slice worktree and local branch, and deletes the remote branch unless a cloud session's proxy forbids it or the repo already deleted it. Running it again finishes whatever a failed run left.

## Spec PR

Draft, `spec branch → base`, opened by `drive-spec land` when the first slice lands; an open one already there is left as is. Base comes from the status file, then `baseBranch` in `.claude/drive-spec.json`, then the repo's default branch. The body lists every slice in build order, including those not yet built. It says `Ref #<spec>` while any slice is open, so merging the draft early cannot close the spec.

`drive-spec confirm` (step 8) refuses while a slice is open or the spec branch HEAD on origin is not green, then rewrites the body: `Refs #<spec>` (never `Closes`: the spec issue closes by hand after QA), the slices, then `Verification:` (the gate, the spec HEAD's verdict, and each slice's verdict and local or run proof from its PR), then `Unverified:` and `Deviations:` with each slice's list from its merged PR (a slice whose list is `none` is left out; `Unverified: none` or `Deviations: none` when no slice has one), then `Left from review:` with what `drive-spec reviewed --left` kept (or `--left`). It never marks the PR ready.

## Halting

`drive-spec halt <spec> <m> <why>`: labels the slice `agent:blocked`, removes `agent:in-progress`, comments `drive-spec halted here: <why>. Worktree kept at <path>. Resume with \`/drive-spec <spec>\` after fixing.` on it, then finishes the run as `halted`.
