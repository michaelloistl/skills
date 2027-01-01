# drive-spec

Builds a spec issue's slices one at a time on one spec branch, then reviews, QAs and opens one draft PR. [`SKILL.md`](SKILL.md) is the run; this page is the script.

## The `drive-spec` script

| Command | Does |
|---|---|
| `plan <spec> [--json] [--max-age S]` | slices in build order, each `closed`, `hitl` (labelled `ready-for-hitl` or `ready-for-human`: never built; a slice that needs it waits), `waiting` on an open issue the run will not close, which halts the build once nothing else is ready, or `todo`; exit 2 refuses the spec; `--max-age` reuses the last plan read when younger than S seconds |
| `build <spec> [--base B]` | opens the spec worktree, then per slice: implementer agent, report check, slice gate when `sliceVerify` names one, push, close; exit 3 halts |
| `verify <spec>` | the gate on the spec worktree's HEAD |
| `verify <name> <worktree> --gate G` | any gate on any worktree, as `/review-fix-pr` runs it, stopped after the `verifyTimeoutMinutes` of the worktree's own `.claude/drive-spec.json` |
| `review <spec>` | one review pass: base merged and gated, reviewer brief, a fixer brief per batch of up to five findings grouped by file, then one gate on the fixes; after a done review, the same for the commits since it |
| `qa <spec>` | the QA subagent's prompt for `/qa-pr` |
| `ask <spec> <question>` | posts the question on the spec, sets the status `waiting` on it, and stops the run |
| `finish <spec> done\|halted [--why]` | spec PR body and status comment; or a halt |
| `next <spec>` | the command that carries the run on |

Where it keeps things, under `$(git rev-parse --git-common-dir)/drive-spec/`:

- `status/spec-<n>.json`: the run's step, state, summary and next command. Dispatch and the Rex views read this file. Also `question` with `question_blocking: true` while `ask` waits; `slice`, the slice in progress (its start, agent, resumes); `halted`, each halted slice's start, kept until it is resumed; and `agents`, its agent keyed by slice number (`role`, `pid`, `log`, `started_at`), gone once it lands or halts.
- `spec-<n>/`: briefs, agent logs, `landed.json` (each slice's commits, deviations, unverified), `review.json` (done for `done_head`; `batch`, the fixer batch in progress and the head it started at), `plan.json` (the last plan read), and `lock`, held by the one `build`, `review` or `verify` running on the spec.
- `<name>/verdicts/`: one gate verdict per commit, never rerun, and the count of reds in a row, reset when a halted run is resumed.

## Memory

Before it starts a slice, or resumes one whose agent has ended, `build` reads the machine's memory with `machine_memory.py`, by the limits in [dispatch's Admission](../dispatch/README.md#admission). While memory is short it waits, checking every 30 seconds, then halts with no slice labelled blocked. While it waits, the status file holds `memory_wait`: the slice, the shortage and when it halts. Dispatch reports it as `MEMORY` and drive-spec-view shows it in a yellow card. Env overrides: `DRIVE_SPEC_MEMORY_WAIT_MINUTES` (30), `DRIVE_SPEC_MAX_MEMORY` (Linux, percent), `DRIVE_SPEC_MAX_SWAP_GB` (macOS).

## Tests

`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest test_drive_spec` from this directory: real git against a bare origin, a fake `gh` holding the tracker, a fake `claude` agent.
