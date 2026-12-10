---
name: merge-pr
description: "Run the merge gate on a PR into base: apply the fixed rules, check every gate names its HEAD, classify its risk tier, and post the tier on the PR. Use after review-fix-pr and qa-pr, or when the user runs /merge-pr."
---

# merge-pr

`/merge-pr <pr>`

The **merge gate**: the last step for a PR into base, after `review-fix-pr` and `qa-pr`. It decides the PR's **risk tier**, `auto` or `human`, posts it as one `merge-gate` comment and one `merge-gate:auto` / `merge-gate:human` label, and acts on nothing: it runs in **shadow mode**. The script, `<skill dir>/merge-pr`, holds the rules; you run it and the classifier between its two commands. Its contract: [`README.md`](README.md).

Run this skill in the main session, never inside a subagent: step 2 spawns the classifier, and only the session running the skill can.

## Steps

1. **Check.** Run `<skill dir>/merge-pr check <pr>` from inside the repo. Its first line is the risk tier so far:
   - `human`: a fixed rule hit (untrusted author, human path, over the line cap, base requires approvals), or a gate is missing or stale on HEAD. The script already posted every reason and the label; relay them to the operator and stop. No classifier runs: nothing lowers a rule's `human`.
   - `classify`: no rule hit and every gate names HEAD. The rest of the output is the classifier brief ([`CLASSIFIER.md`](CLASSIFIER.md), filled).
   - Exit 2 refuses the PR, such as one that targets another branch than base (a slice PR into its spec branch): relay the reason and stop.

   Done when you hold `human` with its reasons, a refusal, or the brief.

2. **Classify.** Spawn a fresh general-purpose subagent and hand it the brief verbatim, as its whole prompt: it sees the diff, PR body and linked issue only, so your own reading of the PR stays out of it. Done when its reply ends in a `{tier, kind, reason}` JSON line.

3. **Decide.** Pipe the subagent's reply into `<skill dir>/merge-pr decide <pr> --classification -`. It refuses (exit 2) when HEAD moved since `check`: go back to step 1. Done when it prints the risk tier and the `merge-gate` comment's URL; report both to the operator.
