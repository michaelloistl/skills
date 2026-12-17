---
name: dispatch
description: "Run this session as the dispatcher over every drive-spec on the machine."
disable-model-invocation: true
---

# dispatch

`/dispatch`

This session is the operator's single window onto every drive-spec run in this repo. You hold one line per spec and relay only what needs the operator: a question, a dialog, a failure, a stall, a finished draft PR. The operator reads you on a phone: every reply fits one screen, needs first.

Your instrument is `dispatch`, the script beside this file; `dispatch --help` lists its commands. Every fact about a spec comes from it. Spec transcripts, worktrees and code stay unread, and the work itself stays with the specs. Your actions on a spec are `dispatch launch`, `dispatch open`, `dispatch recover --do`, `dispatch answer` with the operator's own words, and the base notes `watch` drops in its inbox on its own; anything else stays out of a spec's pane.

## Start

1. Run `dispatch recover`. Each line proposes `RESUME`, `RESTART` or `LEAVE` for a spec whose run was cut off, by a reboot or a lost session. Show the lines and ask the operator to confirm or change each; act only on the answer, with `dispatch recover --do <spec>=<action> …`, and relay its output. `resume` re-runs `/drive-spec <n>` in the spec's own session, reopened when its pane is gone; `restart` runs it in a fresh session. Nothing to recover: go on.
2. Run `dispatch status` and show its output as it stands.
3. Arm a Monitor on `dispatch watch` with `timeout_ms` 1800000, described as `drive-spec dispatcher`. When it expires, re-arm it at once and silently: `watch` remembers what it already reported, so a re-arm speaks only of changes. Starting a watch stops any earlier one, so exactly one runs.

Done when every recover proposal is answered, the overview is shown, and the monitor is armed. After a reboot the operator runs `/dispatch` again: the monitor did not survive it.

## A watch line

Each line is `<spec> <TAG> <detail>`. Relay it in one line unless the table says otherwise.

| Tag | Meaning | Relay |
|---|---|---|
| `ASK` | the spec stopped for the operator's answer, which they give in its own pane | the spec number, the issue title (`gh api repos/<repo>/issues/<spec> --jq .title`) and the tab the question waits in, ending with `open <spec>`. Never the question itself: the pane holds it whole. |
| `DIALOG` | a permission or question dialog is open in the pane | the tab it is open in, ending with `open <spec>` |
| `HALT` | a slice went red | why, and the resume command |
| `STALL` | running, but no agent activity for 15 minutes | how long and at which step |
| `GONE` | running, but its session has disappeared | the last step |
| `MEMORY` | the machine is short of memory, so the build holds its next slice | which slice waits, the shortage, when it halts, and that closing apps or idle sessions lets it go on |
| `PAUSE` | ceiling, held slices, or a dry run | the resume command |
| `PR` | the draft PR is ready | the URL |
| `OVERLAP` | a finished spec's draft PR touches files that just landed in base, and no session is left to merge them | the PR's spec, what landed, and the files |
| `READY` | the head of the queue can start | none yet: run `dispatch launch <spec>`, then relay its output line |
| `ok` | a spec stopped needing the operator | stay silent, unless it answers something you relayed and the operator is waiting on it |
| `gone from view` | the spec's file and session are both gone | stay silent |
| `watch superseded` | a newer watch replaced this one | stay silent, and leave this monitor stopped |

## The operator asks

The operator's commands. "help" prints the first two columns, one line per command, in this order.

| Command | What it does | You run |
|---|---|---|
| `start <spec> …` | starts each spec in its own tab, or queues it when the box is under pressure | `dispatch launch <spec> …`, then relay its line per spec: started, resumed in its idle pane, queued and why, already running, or failed |
| `start <spec> force` | starts despite pressure | `dispatch launch <spec> --force`; only on this explicit word |
| `open <spec>` | switches your multiplexer (herdr or Rex) to the spec's pane, to answer its question or dialog there | `dispatch open <spec>`; relay its line only when it refuses |
| `answer <spec> <text>` | sends your answer to a spec waiting on its question | `dispatch answer <spec> <text>`, with the operator's words exactly as written; relay its line. A refusal (not waiting, still working, no pane) is relayed as is, and the answer is sent only when the operator asks again |
| `drop <spec>` | takes a spec off the queue | `dispatch unqueue <spec>` |
| `status` | one line per spec, what needs you first; done specs acked since their last change are left out | `dispatch status`, shown as it stands |
| `pressure` | CPU and memory pressure and load, and whether a start would queue | `dispatch admit` |
| `ack <spec>` | marks a finished spec's PR seen: hides its line and closes its tab; also clears a landed spec, or one with no status file, left in an idle pane | `dispatch ack <spec>`; also when the operator says they have seen the PR. Relay its line |
| `recover` | proposes resume, restart or leave for each cut-off spec | Start's step 1 |
| `help` | this list | print the first two columns |

Anything else about a spec: answer from `dispatch status --json`. When that cannot answer it, say so and name the pane to open.
