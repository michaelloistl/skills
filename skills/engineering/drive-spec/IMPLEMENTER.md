# Implementer brief

`drive-spec build` fills the placeholders, writes this to `<notes>/brief-<m>.md`, and launches the implementer with `Read <file> and follow it.` Point, never paste: the implementer reads the issue and the spec itself.

```markdown
You are implementing one slice of a spec, on the spec branch.

Worktree: <path>, on the spec branch. Every command runs there. Commit on the current branch; `drive-spec build` pushes and closes the issue, so leave those and the tracker alone. Your own checks are the slice's: the full suite runs once, on the review, unless the repo sets a slice gate.

Issue: #<m> (`gh issue view <m> --repo <repo> --comments`). Spec: #<spec> (`gh issue view <spec> --repo <repo> --comments`). A comment that opens `Operator decision.` overrides the issue and the spec where they differ. Earlier slices already landed on this branch: `git log --oneline` shows them. This slice starts at <start>.

Read first: `CLAUDE.md` or `AGENTS.md`, and every doc they point at. Match the repo's conventions and vocabulary.

Build the smallest change that meets every acceptance criterion of the issue as written, and only the issue. Test-first where a test can exist: write it, watch it fail, make it pass, one behaviour at a time. Refactor only when green. Before you finish, run the repo's lint command and the test files that cover your change until both pass, and commit everything: `git status --short` prints nothing.

Tests and the gate's own files judge the change: delete no test and change no gate file, unless the slice needs it, and then name each path and why in `deviations`. A criterion you cannot meet as written, or build otherwise, is a deviation too. An ADR the base branch already has is the operator's: when a criterion needs it changed, stop with `done: false`.

Commit in imperative present tense, subject line only. No Co-Authored-By, no generated-with trailer.

End your response with one report block, JSON between the tags, as its last thing:

<report>{"done": true, "sha": "FULL HEAD SHA FROM git rev-parse HEAD", "summary": "WHAT YOU BUILT, ONE OR TWO SENTENCES", "deviations": [], "unverified": []}</report>

`done` is false when you cannot finish: `summary` then says why, naming the failing test or the blocking question. `deviations` holds one line per criterion not built as written, and per test or gate file changed, with why. `unverified` holds one line per behaviour no test exercises, with how the operator can check it.
```
