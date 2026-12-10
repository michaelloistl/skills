# merge-pr

Skill: the merge gate on a PR into base, in shadow mode. Entry point is [`SKILL.md`](SKILL.md).

## The `merge-pr` script

Python 3, standard library only, with `gh` and `git` on the PATH. Run it from inside the repo. It loads the sibling `drive-spec` script for its `gh`/`git` calls (network retries) and config reading, so the two skill folders sit side by side. Config keys come from `.claude/drive-spec.json` in the base checkout, so a PR's head cannot loosen its own gate.

- `merge-pr check <pr>`: refuses (exit 2), recording nothing, a PR that is not open or does not target base (`baseBranch`, else the repo's default branch). Then applies the fixed rules, each of which can only force `human`, never lower it:
  - `authors`: the PR author and every commit author (`GET pulls/N/commits`) is a trusted author: in `trustedAuthors`, else the `gh api user` login. A commit whose author email maps to no GitHub account fails it, as do 250 commits or more (GitHub lists no more).
  - `paths`: no changed file, by its name or, for a rename, its old name, matches a human path: the built-ins below, plus config `humanPaths`, which only adds. 3000 files or more (GitHub lists no more) fails it too.
  - `size`: no more than `autoMaxLines` (default 400) changed lines, additions plus deletions; test files (drive-spec's `TEST_PATH`: `test_*`, `*_test.*`, `*.test.*`, `*.spec.*`, anything under `test/`, `tests/`, `spec/`, `__tests__/`) and lockfiles are not counted.
  - `protection`: base requires no approving review, by a ruleset's `pull_request` rule (`GET rules/branches/<base>`) or classic protection (`GET branches/<base>/protection`). Protection it cannot read fails it.

  Built-in human paths: `.github/workflows/`, `drive-spec.json`, `CLAUDE.md`, `AGENTS.md`, `.claude/`; dependency manifests and lockfiles (`package.json`, `Gemfile`, `*.gemspec`, `pyproject.toml`, `requirements*.txt`, `Pipfile`, `setup.py`, `setup.cfg`, `go.mod`, `Cargo.toml`, `Package.swift`, `composer.json`, `Podfile`, `mix.exs`, `pubspec.yaml`, `build.gradle(.kts)`, `pom.xml`, `flake.nix`, and every lockfile in the script's `LOCKFILES`); migrations and schema (`db/migrate/`, `migrations/`, `schema.rb`, `structure.sql`, `schema.prisma`, `schema.sql`). A pattern matches at the path's start or after any `/`: one ending in `/` matches everything under that directory, any other is a glob (`*`, `?`, `[…]`, with `*` crossing `/`). So `CLAUDE.md` matches `pkg/CLAUDE.md`, `app/billing/` matches `engine/app/billing/x.rb`, and `*.tf` matches every Terraform file.

  Then checks that every gate names the PR's HEAD:
  - `verify`: a green gate verdict for HEAD under `$GIT_COMMON_DIR/drive-spec/merge-pr-<pr>/verified/<sha>.json`, a key neither `drive-spec cleanup` nor `/review-fix-pr` deletes. Nothing records verdicts there yet, so this gate fails, and the risk tier is `human`, until the merge gate runs verify itself.
  - `review-fix-pr`: the newest `review-fix-pr …` comment on the PR is `review-fix-pr done: …`, posted after the later of HEAD's committer date and the head branch's newest push (`GET repos/R/activity`). A `done (review only)` or `halted` comment fails it.
  - `qa-pr`: the last `qa-pr done at <HEAD sha12>: …` comment says `0 failed`. With `"qa": false` it passes as `QA off`, unless the PR body's `Unverified:` list is non-empty.
  - `ci`: every check run on HEAD (the latest run per name) concluded `success`, `neutral` or `skipped`, and every commit status is `success`. A HEAD with neither passes on verify alone.

  A failing rule or gate makes the risk tier `human`, and the classifier never runs: it prints `human`, one `- <rule or gate>: <why>` line for each that fails, and the comment URL, after recording the tier as `decide` does. Otherwise it prints `classify` and the classifier brief, [`CLASSIFIER.md`](CLASSIFIER.md) filled with the diff (`origin/<base>...HEAD`, fetched), the PR body, the linked issue (first `#n` after `Closes`, `Fixes`, `Resolves` or `Refs`), and the `autoKinds`. Either way it pins HEAD and every gate's result in `$GIT_COMMON_DIR/merge-pr/<pr>/check.json` for `decide`.
- `merge-pr decide <pr> --classification <file>|-`: reads the classifier's reply, its last line `{tier, kind, reason}`. Refuses (exit 2) without a `check` to decide, after a `check` that said `human`, or when the PR's HEAD moved since `check`. The risk tier is `auto` only when the classifier says `auto` and names a kind in `autoKinds` (default `docs`, `copy`, `tests`, `internal-tooling`, `flagged-additive`); an unknown kind, no kind, or an unreadable reply is `human`. Prints the tier and the comment URL.

Recording a risk tier posts the PR's one `merge-gate` comment, or edits it in place on a rerun, and sets exactly one of the labels `merge-gate:auto` and `merge-gate:human` (created on first use), removing the other. The comment's first line is machine-readable: `<!-- merge-gate tier=<tier> kind=<kind|-> head=<full sha> held=shadow -->`; under it, the reason, a table of every rule and gate with its result, and the hold. Nothing acts on the tier yet: with `autoMerge` false (the default) the comment says shadow mode held it; with `autoMerge` true, `held=unbuilt`.

## Config keys

In `.claude/drive-spec.json`, alongside drive-spec's own:

- `autoMerge`: `false` by default: shadow mode.
- `autoKinds`: the kinds of change the classifier may put in `auto`.
- `trustedAuthors`: the logins whose PRs and commits may be `auto`; default the `gh api user` login. Setting it replaces that default.
- `humanPaths`: human path patterns added to the built-ins, such as `["app/billing/", "*.tf"]`.
- `autoMaxLines`: the changed-line cap, `400` by default.
- `qa`: `false` for a repo with no app to QA.
- `baseBranch`: the base the gate governs.

## Tests

`test_merge_pr.py` drives the script through its CLI with real git against a bare origin and a fake `gh`.
