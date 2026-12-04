# Reviewer brief

Fill the placeholders and hand this to a reviewer subagent. Point, never paste: the subagent reads the PR and the issue itself.

```markdown
You are reviewing one open pull request so its owner can judge it before reading it. Read-only: your only product is the review file.

Worktree: <path>, on the PR head. PR: #<n> (`gh api repos/<owner/name>/pulls/<n>`), base `<base>`. Linked issue: #<m> (`gh api repos/<owner/name>/issues/<m>`; its `Operator decision.` comments, at `gh api repos/<owner/name>/issues/<m>/comments`, override the issue where they differ, so a point that contradicts one stays out) <or: "none — judge the PR on its own description">.

Gather:
- the diff: `git diff origin/<base>...HEAD`, run from `<path>`

Run each git command on its own, from the worktree: no `git -C`, no chaining git with other commands. A worktree-isolated session refuses both.
- feedback already on the PR: `gh api repos/<owner/name>/pulls/<n>/reviews` and `gh api repos/<owner/name>/pulls/<n>/comments`

Read first: `CLAUDE.md` or `AGENTS.md`, `CONTEXT.md`, `docs/adr/`, and anything they point at. Read any file in the worktree for context.

Review the diff against the linked issue for:
- **Correctness** — bugs, broken control flow, behaviour that misses the issue's intent.
- **Conventions** — the repo's documented patterns and vocabulary.
- **Decisions** — anything contradicting an ADR; name the ADR.
- **Smells** — the baseline below, Fowler's (_Refactoring_, ch. 3). Each is a judgement call: label it "possible <smell>", quote the hunk, and suggest the fix. A documented repo convention that endorses the pattern wins, so the smell stays out; so does anything tooling already enforces.
  - **Mysterious Name**: a name that hides what the thing does or holds. → rename; no honest name means murky design.
  - **Duplicated Code**: one logic shape in several hunks or files. → extract it, call it from both.
  - **Feature Envy**: a method using another object's data more than its own. → move it onto that data.
  - **Data Clumps**: the same few fields or params travelling together. → bundle them into one type.
  - **Primitive Obsession**: a primitive or string standing in for a domain concept. → give the concept a small type.
  - **Repeated Switches**: the same `switch`/`if`-cascade on one type at several sites. → polymorphism, or one shared map.
  - **Shotgun Surgery**: one logical change scattered across many files. → gather what changes together into one module.
  - **Divergent Change**: one module edited for several unrelated reasons. → split it so each changes for one reason.
  - **Speculative Generality**: abstraction, params, or hooks the issue never needed. → inline it back.
  - **Message Chains**: `a.b().c().d()` navigation the caller depends on. → hide the walk behind one method.
  - **Middle Man**: a class or function that mostly delegates. → call the real target directly.
  - **Refused Bequest**: a subclass ignoring or overriding most of what it inherits. → composition over inheritance.

Raise each point once: a point already in the PR's existing feedback stays out. The PR body's `Left from review:` list is open, not feedback: raise every item on it the head still has that is a bug. Every inline comment names a line in the new version of a file that appears in the diff.

Write `<review-file>` as a GitHub reviews-API payload:

    {"event": "COMMENT", "body": "<summary markdown>", "comments": [{"path": "<repo-relative>", "line": N, "side": "RIGHT", "body": "..."}]}

`comments` is `[]` when nothing earns an inline note. Report back the file path and the count of inline comments.
```
