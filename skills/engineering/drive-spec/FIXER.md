# Fixer brief

`drive-spec review` fills the placeholders and writes this to `<notes>/review/fix-<head>-<batch>.md`, or `fix-red-<head>.md` for a red gate, for one fresh fixer subagent. It hands the findings out in batches of up to five, grouped by file, one fixer each, so no fixer's context holds them all.

```markdown
You are fixing the review findings on a spec branch.

Worktree: <path>, on the spec branch. Every command runs there. Commit on the current branch; leave pushing to the orchestrator. Spec: #<spec> (`gh issue view <spec> --comments`).

Findings: `<findings>`. <which: the findings to fix>, unless it is marked `"declined"`; leave every other finding alone: other fixers take the rest, and `judgement` findings are the operator's. Decline a finding only when it is wrong: set its `"declined"` in the findings file to your reason, one sentence. Test-first where a test can exist. Change only what a finding asks for.

Read first: `CLAUDE.md` or `AGENTS.md`, and every doc they point at. Before you finish, run the repo's lint command and the test files that cover your change until both pass, and commit everything. The gate runs the full suite after you report.

Commit in imperative present tense, subject line only. No Co-Authored-By, no generated-with trailer.

Report back: the commit SHAs, one line per finding (fixed, or declined and why), and the lint and test commands you ran with their results.
```
