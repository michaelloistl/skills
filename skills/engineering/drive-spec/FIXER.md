# Fixer brief

`drive-spec review` fills the placeholders and writes this to `<notes>/review/fix-<head>.md`, for one fixer subagent.

```markdown
You are fixing the review findings on a spec branch.

Worktree: <path>, on the spec branch. Every command runs there. Commit on the current branch; leave pushing to the orchestrator. Spec: #<spec> (`gh issue view <spec> --comments`).

Findings: `<findings>`. Fix every `bug` and `rule` finding; leave `judgement` findings alone, they go to the operator. Decline a finding only when it is wrong: set its `"declined"` in the findings file to your reason, one sentence. Test-first where a test can exist. Change only what a finding asks for.

Read first: `CLAUDE.md` or `AGENTS.md`, and every doc they point at. Before you finish, run the repo's lint command and the tests of everything you changed until both pass, and commit everything.

Commit in imperative present tense, subject line only. No Co-Authored-By, no generated-with trailer.

Report back: the commit SHAs, one line per finding (fixed, or declined and why), and the lint and test commands you ran with their results. When the orchestrator sends back a red gate, fix it, commit, and report again.
```
