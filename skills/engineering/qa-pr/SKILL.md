---
name: qa-pr
description: "QA a PR, open or merged: run the app at its head, walk every changed behaviour in a browser, and post the evidence on the PR."
---

# qa-pr

`/qa-pr <pr> [--plan-only]`

Read one PR, turn every behaviour it changed into a **scenario**, then run each one yourself against the app at the PR's code and post what you saw on the PR. The PR's author is not the verifier, and neither is the operator: you are. With `--plan-only`, stop after the plan and print it for the operator to walk instead.

The run commits nothing to the PR. It works in a worktree of its own, on a database of its own when the app has one, starts and stops its own server, and writes two things to GitHub: its screenshots, to the **evidence branch**, and one comment. It runs the same on macOS and Linux.

Keys below come from `.claude/drive-spec.json` in the **base checkout**, `<base>` = `$(dirname "$(git rev-parse --path-format=absolute --git-common-dir)")`; each is optional. The `qa*` keys name **QA tooling**, and the code under test may predate it: run every `qa*` command, and import `qaHelpers`, from `<tools>`, with `export QA_ROOT=<worktree>` in the same shell, which points them at the worktree's code and database. `<tools>` is `<base>`, unless the PR changes its own QA tooling (its diff touches `.claude/drive-spec.json`, a file a `qa*` key names, or a file one of those loads): then `<tools>` is the QA worktree, and the keys come from its `.claude/drive-spec.json`.

**Route switches.** When `qaRoute` is set, `qaRoute <sha under test>`, run from `<tools>`, prints which app serves that SHA and how to drive it; it needs no `QA_ROOT`. Each switch line it prints drops one assumption for the run; follow its other lines as setup guidance:
- `database: none`: the app has no database. Skip `qaReset`, `qaInventory` and `qaRun`; Setup's Database and Data say `none`, and setup is the state each surface opens in.
- `login: none`: nothing to log in to; Setup's Log in says `none`.
- `errors: <source>`: a scenario's errors come from `<source>`, not from the lines `server.log` gained.

`qaUp` prints the same lines for the app it serves. When the run serves two apps, a switch holds only for the scenarios on the app that printed it; the second app logs to `<qa>/server-<app>.log`, and Setup gives Server, Database, Data and Log in per app. Without `qaRoute`, or without a switch line, the run assumes a database, a login, and `server.log` as the error source.

**In a worktree-isolated session**, a guard refuses any shell command that names a path under `.git`, uses `git -C` or `git` inside `$(…)`, chains git with other steps, or writes files through a heredoc. There, take `<base>` and `<qa>` as literal paths worked out once, run each git command on its own, write scripts, CSVs and the comment body with the Write tool (name the body `comment-body.txt`; the Write tool refuses a `report.md`), and post it with `-F body=@<file>`. There, `<tools>` is often the base checkout, outside the session's worktree: put each helper you would add to `qaHelpers` in `<qa>/helpers.local.mjs` instead, importing `qaHelpers` by absolute path, and write it with the Write and Edit tools. When `<tools>` is the QA worktree, extend `qaHelpers` in place. Either way, list each new helper in the report's **Helpers to harvest** section, so a later change can move it into `qaHelpers`.

GitHub goes through the REST API with `gh api`, never `gh pr`: those use GraphQL, which the cloud-session GitHub proxy rejects. Resolve the repository once:

```sh
repo=$(git remote get-url origin | sed -E 's#(\.git)?/*$##' | awk -F'[/:]' '{print $(NF-1)"/"$NF}')
```

## Steps

1. **Resolve the PR.** `gh api "repos/$repo/pulls/<pr>" --jq '{number, title, state, draft, merged, merge_commit_sha, body, base: .base.ref, head: .head.ref, head_sha: .head.sha}'`. The linked issue is the first `#<m>` after a closing keyword (`Closes`, `Fixes`, `Resolves`, any tense) in the body; read it with `gh api repos/$repo/issues/<m>`. The **SHA under test** is `head_sha` for an open PR, `merge_commit_sha` for a merged one. A draft PR stays a draft: never mark it ready, and wait for no CI, since a repo may skip CI on drafts and run it once when the PR is marked ready; the report's last line reads `draft: CI runs at merge`, and every other step runs as on any open PR. For an open PR that is not a draft, when `<base>` has `scripts/agents/wait-ci`, start `scripts/agents/wait-ci <pr> <head_sha>` from `<base>` through the Bash tool's `run_in_background` and carry on: it exits 3 with `dirty: …` when the PR conflicts with its base, so no CI run will start on that head, and otherwise with the Tests run's conclusion and its failed jobs. Put its outcome in the report's last line. Done when state, base, SHA under test, and intent (PR body plus issue) are in hand.

2. **Read the diff.** `git fetch origin`, then take the PR's own change, never base drift since:
   - merged: `git diff <merge_commit_sha>^1 <merge_commit_sha>` (for a squash or rebase merge, `gh api repos/$repo/pulls/<pr>/files` is the authoritative file list);
   - open: `git diff origin/<base>...<head_sha>`.

   Read the full hunks, then the code around them: routes, controllers, views, components, policies, flags. Read the PR body's `Unverified:` list too, when it has one: each line is a behaviour its author could not prove, and it gets a scenario. Done when you can say, per hunk, what a user would see differently.

3. **Map hunks to surfaces.** A **surface** is a place in the running app where a change is visible: a URL, a component state, an email, a background effect seen in the UI. For each behaviour change derive the scenarios a careful QA tester would run: the happy path, then every edge the diff itself encodes (each new branch, validation, permission check, empty or error state), then a regression check on any shared code the PR touched. Done when every hunk traces to a scenario or to the not-browser-testable list, with a reason and the test in the repo's gate that covers it, or `none`.

   **Done already.** When a `qa-pr done` comment already names the SHA under test, QA has run on it: print that comment's URL and first line, and stop, unless the user asked to QA it again.

   **Rerun.** When the PR already carries a `qa-pr done` comment for an earlier head, take the newest such comment and its sha, the **QA'd SHA**. The **interdiff** is the PR's own change since it, without the base drift a merge of the base brought in: `git diff <QA'd sha> <head_sha> -- <files>`, where `<files>` are those `git diff --name-only origin/<base>...<QA'd sha>` or `git diff --name-only origin/<base>...<head_sha>` lists; when the base also changed one of those files, keep only the hunks `git diff origin/<base>...<head_sha>` holds. Run again every scenario that comment marked failed or not verified, and every scenario whose surface the interdiff touches. Carry the rest over as `passed at <its sha12>`, with their Saw lines and screenshots, unrun. Each scenario keeps its number from that comment, so its screenshot names still match; a new scenario takes the next number after the highest, and a dropped one leaves its number unused. The verdict line names the new head and counts the carried-over scenarios as passed. With `--plan-only`, the plan applies the same split: its Rerun line names the interdiff, and carried-over scenarios appear as headings only.

4. **Work out setup.** Run `qaRoute <sha under test>` first, when set (see Route switches). Everything a scenario needs before its first step: migrations, env vars, feature flags, the user or role to log in as, and the records that must exist. Give each missing record as a paste-ready snippet (`bin/rails runner` / console, or the repo's equivalent), built from the actual models and factories. When `qaInventory` is set, run it after `qaReset` and take IDs, names and dates from its output instead of probing the seed. Write them against a fresh database: `qaReset` builds one from the schema and the repo's seed, and the snippets add to that seed, never to a developer's database. Done when that database, or with `database: none` the app as served, could run every scenario. With `--plan-only`, print the plan in the format below, with the checkout as step 5's `git worktree add --detach <root>/qa-<pr> <sha>`, and stop; when `<tools>` is the QA worktree, create it as step 5 does before `qaRoute`, and remove it before stopping.

5. **Start the app.** `git worktree add --detach <root>/qa-<pr> <sha under test>`, where `<root>` is `worktreeRoot` from `.claude/drive-spec.json`, else `.claude/worktrees`; reuse it when it already sits at that SHA. Run `bootstrap` there, when set, then `qaReset` from `<tools>`, when set and the app has a database. Start the server on a free port. When `qaUp` is set, run `qaUp <port> <qa>/server.log`: it starts the server in a process group of its own and returns once the app answers, or exits non-zero with the log's last lines. `qaDown <port>` stops it; to restart with other env vars, run `qaDown <port>`, then `<VAR>=… qaUp <port> <qa>/server.log`. Without `qaUp`, start `qaServer <port>` when set, else the repo's start command from `CLAUDE.md` or `AGENTS.md` (`/dev-up` for a Rails app). Run it as a process group of its own, with its output in `<qa>/server.log`, where `<qa>` is `$(git rev-parse --git-common-dir)/qa-pr/<pr>`, or `/tmp/qa-pr-<pr>` in a worktree-isolated session: `perl -e 'setpgrp(0,0); exec @ARGV' <command> > <qa>/server.log 2>&1 < /dev/null &` works on both macOS and Linux, and later `kill -- -<pid>`. Run the setup snippets prefixed with `qaRun`, when set, so they reach the server's database. Done when the app answers on its URL. An app that will not start leaves every scenario not verified: go to step 7 and say why.

6. **Run every scenario.** Drive a real browser: the session's browser tool when it has one, else headless Chrome through Playwright, with a script per scenario under `<qa>`. Take `chromium` from `qaHelpers` when it exports one: it launches the system Chrome sandboxed, blocks non-local hosts, and resolves Playwright itself, so the scripts need no `node_modules`; when it cannot find Playwright, install the package its error names. Else run `ln -sf <tools>/node_modules <qa>/node_modules` first, so the scripts resolve `playwright`. When `<tools>` has no `node_modules`, as in a cloud session, which bootstraps only worktrees, link the QA worktree's into both `<qa>` and `<tools>`: `qaHelpers` imported from `<tools>` resolves its packages there; step 7 removes the `<tools>` link with the worktree. Then launch with `{ channel: "chrome", chromiumSandbox: true }`, and open only the QA server's URL, since nothing blocks other hosts. When that launch finds no Chrome, install Google Chrome stable from Google's package or the OS package manager. Never run `playwright install`, whose bundled Chromium lags Chrome's security fixes. Never turn the sandbox off, even when it will not start as root or without user namespaces. A browser that will not launch leaves every scenario not verified, with the launch error as the reason: go to step 7. When `qaHelpers` names a module, import it from `<tools>` by absolute path for login, the repo's widgets and its page readers, and run the scripts with `QA_ROOT` set so its login reaches the QA database. Extend it in `<tools>` when a widget or reader it lacks costs you a debugging round. Each script prints every scenario's `Saw:` line: the copy, counts, URLs and filenames it read off the page. Per scenario, do its steps, then read the page and compare it against **Expect**, and read its errors: the `errors:` source its app printed, else the lines its app's log gained during it (`scripts/qa/log_errors <log> <from-line>` from `<tools>`, when the repo has it, prints only the error lines). When no page shows a data write's result directly (an import Apply, a background job), confirm it with a database read: `rails(code)` from `qaHelpers`, or `scripts/qa/ruby '<ruby>'` from `<tools>`, when either exists, since both reuse one Rails process; else a `qaRun bin/rails runner` read. When the PR changes an MCP tool and `<tools>` has `scripts/qa/mcp`, call it with `scripts/qa/mcp <email> <tool> '<json>'` as each user the scenario names; screenshot a page only when the PR changes that page. Its outcome is one of:
   - **passed**: you saw the Expect on screen, and its errors show none the scenario raised;
   - **failed**: what you saw differs, or its errors show one: record both, verbatim;
   - **not verified**: you could not run it (an external service, data you could not create, a step no browser can take): record why, and how the operator can check it.

   Save a screenshot of each scenario's last state as `<qa>/evidence/<sha12>/<k>.png` (give a helper's `outDir` that directory), viewport-sized, scrolled to what **Saw** names; add `<qa>/evidence/<sha12>/<k>-<n>.png` for an earlier state the outcome rests on, such as the page before a click. Passed means observed: a scenario you did not watch pass is not verified. Done when every scenario has an outcome and its evidence.

7. **Post and clean up.** Upload the screenshots: `<skill dir>/scripts/upload-evidence.sh $repo <branch> <pr>/<sha12> <qa>/evidence/<sha12>/*.png` (exploration shots stay outside `evidence/`; carried-over scenarios keep their earlier URLs), where `<branch>` is `qaEvidenceBranch`, else `qa-evidence`. Run it from `<base>`. It commits the files to that branch with git, creating it as an orphan the first time, pushes it, and prints `<file><TAB><url>` per file; the URLs render in a comment for anyone who can read the repo. An upload that fails leaves the report without images: say so in its last line. Write each scenario's `Saw:` from the line its script printed, every figure unedited. Post the report below as one comment: `gh api repos/$repo/issues/<pr>/comments -f body=… --silent`. Then stop each server it started, with `qaDown <port>` per port when `qaUp` started it, else by its process group, and remove the worktree with `git worktree remove --force` and `git worktree prune` when step 5 created it. `<qa>` stays, with the screenshots and the log, and so does the database `qaReset` built. Print the PR URL and the counts. Done when the comment is on the PR and every server it started is down.

## Plan format

`--plan-only` prints this; a full run uses it as its working list.

```markdown
# QA: #<pr> <title> (<open|merged>)

<one or two lines: what the PR is meant to do>
Rerun: <QA'd sha12>..<sha12>; interdiff: <files>; carried over: <numbers>

## Setup
- Checkout: <command>
- Server: `qaUp`, else `/dev-up` (or the repo's start command); the app `qaRoute` names, when set
- Database: `qaReset` (fresh, seeded), the repo's dev database when unset, or `none`
- Data: <snippets, run with `qaRun`>, or `none`
- Log in as: <user / role> (`qaLogin` in `.claude/drive-spec.json`, when set, is a command that prints one as `email<TAB>password`), or `none`

## Scenarios
### 1. <behaviour, in user terms>
URL: <path>
Setup: <the per-scenario terms the route's guidance names, e.g. the Workbench's surface, width and unit>
Given: <precondition>
1. <click / type / navigate>
2. …
Expect: <exact visible result>

### <k>. <behaviour> — passed at <QA'd sha12>, carried over

## Not browser-testable
- `<file>`: <why> → <how to verify instead: spec, console, log>
```

Leave out the Rerun line and carried-over headings on a first run, and a scenario's Setup line when the route's guidance names no such terms, as for a Rails app. Order scenarios from the PR's core behaviour outward to edges and regressions; on a rerun, by number. Write every **Expect** as something visible on screen: exact copy, element, redirect, or count.

## Report

The comment's first line is its verdict, and callers read it: `/drive-spec` skips QA on a PR that already carries a `qa-pr done` comment naming the head it would test, and halts on any failed scenario.

```markdown
qa-pr done at <sha12>: <p> passed, <f> failed, <u> not verified.

### 1. <behaviour> — <passed|failed|not verified>
URL: <path>
Did: <the steps as you ran them>
Saw: <exact copy, element, redirect or count on screen>
Server log: <no errors | the errors it gained, verbatim>

![<k>](<url>)

## Not verified
- <scenario>: <why> → <how the operator can check it>

## Not browser-testable
- `<file>`: <why> → <the test that covers it, or `none`>

## Helpers to harvest
- `<path>`: `<helper name>` — <what it does>
```

Leave out a section with nothing in it. Each scenario embeds every screenshot it saved, in order. A not-verified scenario embeds its last state when it has one.
