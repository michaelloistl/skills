# merge-pr

Skill: the merge gate on a PR into base, in shadow mode. Entry point is [`SKILL.md`](SKILL.md).

## The `merge-pr` script

Python 3, standard library only, with `gh` and `git` on the PATH. Run it from inside the repo. It loads the sibling `drive-spec` script for its `gh`/`git` calls (network retries) and config reading, so the two skill folders sit side by side. Config keys come from `.claude/drive-spec.json` in the base checkout, so a PR's head cannot loosen its own gate.

- `merge-pr check <pr>`: refuses (exit 2), recording nothing, a PR that is not open or does not target base (`baseBranch`, else the repo's default branch). Then checks that every gate names the PR's HEAD:
  - `verify`: a green gate verdict for HEAD under `$GIT_COMMON_DIR/drive-spec/merge-pr-<pr>/verified/<sha>.json`, a key neither `drive-spec cleanup` nor `/review-fix-pr` deletes. Nothing records verdicts there yet, so this gate fails, and the risk tier is `human`, until the merge gate runs verify itself.
  - `review-fix-pr`: the newest `review-fix-pr …` comment on the PR is `review-fix-pr done: …`, posted after the later of HEAD's committer date and the head branch's newest push (`GET repos/R/activity`). A `done (review only)` or `halted` comment fails it.
  - `qa-pr`: the last `qa-pr done at <HEAD sha12>: …` comment says `0 failed`. With `"qa": false` it passes as `QA off`, unless the PR body's `Unverified:` list is non-empty.
  - `ci`: every check run on HEAD (the latest run per name) concluded `success`, `neutral` or `skipped`, and every commit status is `success`. A HEAD with neither passes on verify alone.

  A failing gate makes the risk tier `human`: it prints `human`, one `- <gate>: <why>` line per failing gate, and the comment URL, after recording the tier as `decide` does. Otherwise it prints `classify` and the classifier brief, [`CLASSIFIER.md`](CLASSIFIER.md) filled with the diff (`origin/<base>...HEAD`, fetched), the PR body, the linked issue (first `#n` after `Closes`, `Fixes`, `Resolves` or `Refs`), and the `autoKinds`. Either way it pins HEAD and every gate's result in `$GIT_COMMON_DIR/merge-pr/<pr>/check.json` for `decide`.
- `merge-pr decide <pr> --classification <file>|-`: reads the classifier's reply, its last line `{tier, kind, reason}`. Refuses (exit 2) without a `check` to decide, after a `check` that said `human`, or when the PR's HEAD moved since `check`. The risk tier is `auto` only when the classifier says `auto` and names a kind in `autoKinds` (default `docs`, `copy`, `tests`, `internal-tooling`, `flagged-additive`); an unknown kind, no kind, or an unreadable reply is `human`. Prints the tier and the comment URL.

Recording a risk tier posts the PR's one `merge-gate` comment, or edits it in place on a rerun, and sets exactly one of the labels `merge-gate:auto` and `merge-gate:human` (created on first use), removing the other. The comment's first line is machine-readable: `<!-- merge-gate tier=<tier> kind=<kind|-> head=<full sha> held=shadow -->`; under it, the reason, a table of every gate with its result, and the hold. Nothing acts on the tier yet: with `autoMerge` false (the default) the comment says shadow mode held it; with `autoMerge` true, `held=unbuilt`.

## Config keys

In `.claude/drive-spec.json`, alongside drive-spec's own:

- `autoMerge`: `false` by default: shadow mode.
- `autoKinds`: the kinds of change the classifier may put in `auto`.
- `qa`: `false` for a repo with no app to QA.
- `baseBranch`: the base the gate governs.

## Tests

`test_merge_pr.py` drives the script through its CLI with real git against a bare origin and a fake `gh`.
