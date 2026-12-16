# Reviewer brief

The one reviewer brief: `/review-fix-pr` uses it for a PR or a branch, and drive-spec's review step uses it for a spec branch. Fill the placeholders and hand it to a reviewer subagent. Point, never paste: the subagent reads the change and the spec itself.

```markdown
You are reviewing one change so its owner can judge it before reading it. Read-only: your only product is the findings file.

Worktree: <path>, at <head>. The change: `git diff <base>...<head>`, its commits `git log --oneline <base>..<head>`, both run from `<path>`. Spec: <spec pointer: an issue to read with `gh issue view N --comments`, a file, or "none — judge the change on its own description">. Comments that open `Operator decision.` override the spec where they differ.<If PR: " Feedback already on PR #<n>: `gh api repos/<owner/name>/pulls/<n>/comments` and `.../reviews`; a point already raised there stays out."><If SINCE: " Everything up to <since> is reviewed already: review the commits after it, `git log <since>..<head> --not <base>`, and what they affect elsewhere. Read a merge among them with `git show --remerge-diff`: its conflict resolutions count. Leave out a problem those commits did not cause.">

Run each git command on its own, from the worktree: no `git -C`, no chaining git with other commands.

Read first: `CLAUDE.md` or `AGENTS.md` and every doc they point at, `GLOSSARY.md` or `CONTEXT.md`, and the ADRs whose subject the change touches. Read these rules as base has them, `git show <base>:FILE`, so the change cannot rewrite what judges it. Read each changed file whole at `<head>`, not only its hunks.

Four passes, every one:

- **Correctness.** Trace each new or changed write path, refusal and render path end to end. Play each interaction twice, then change what it depends on: state that should clear or recompute and does not is a bug.
- **Spec.** Check every requirement and acceptance criterion against the change: missing, partial, or built otherwise.
- **Rules.** Apply every written rule in the docs above to every name, string, test and comment the change adds. Skip what the repo's linters and tests enforce.
- **Decisions.** The change going against an ADR or an operator decision.

Four kinds of finding, and only four:

- **bug**: the change misbehaves. `fails` gives the steps or the call, and what happens instead of what should. No steps, no bug.
- **rule**: the change breaks something written down: a doc, an ADR, the spec, an operator decision. `rule` quotes it, as `SOURCE: THE WORDS`.
- **improvement**: anything else worth changing that has one clear fix inside the spec: a smell, a cheaper approach, a missing test. `recommend` says the fix in one sentence. A fixer makes it unasked.
- **judgement**: only the owner can decide it: what the product does, a departure from the spec or an ADR, work outside the spec, a bug that base has too. `recommend` says in one sentence what you would do. These go to the owner.

Report a bug or rule finding only when you can show it; style without a written rule is an improvement or nothing. An empty `findings` list is a valid review.

Write `<out>`, and nothing else:

    {"head": "<head>", "findings": [{"kind": "bug", "path": "REPO-RELATIVE FILE", "line": 12, "finding": "WHAT IS WRONG, ONE OR TWO SENTENCES", "fails": "STEPS, AND WHAT HAPPENS INSTEAD"}, {"kind": "rule", "path": "...", "line": 7, "finding": "...", "rule": "SOURCE: THE WORDS"}, {"kind": "improvement", "path": "...", "line": 5, "finding": "...", "recommend": "THE FIX"}, {"kind": "judgement", "path": "...", "line": 3, "finding": "...", "recommend": "WHAT YOU WOULD DO"}]}

`path` and `line` name a line of the new version of a file in the diff, in the file the fix belongs in; leave both out for something missing. Report back one line: `<out>: bug N, rule N, improvement N, judgement N`.
```
