# drive-spec-view

One drive-spec run at a glance: its step, state and question, and each slice with the agent building it. It's read-only. It comes two ways: a Claude Code mod, for any session including cloud sessions, and a Rex pane, `rex/drive_spec_view.py`, a terminal program using only the Python 3 standard library.

## Mod

- `/drive-spec-view` opens the pane, or closes it. `/drive-spec-view <spec>` shows that spec; `/drive-spec-view follow` goes back to following.
- **Opens on its own** once per session, when a run whose status file names this session appears: the web app holds a typed command until the turn ends. Closed, it stays closed. Not in a Rex pane (`REX_BLOCK` set): there, alt+cmd+r shows the run in the Rex pane.
- **Which run**, first match wins: the spec picked with `/drive-spec-view <spec>` or in the list; the run whose status file names this session in `session_id`; the spec the session is named for (`spec-<n>` or `drive-spec-<n>`, from its record in `<config>/sessions/`), which also outranks a finished run of another spec and reads `not started`, with the plan's slices or why drive-spec refuses the spec, until its run writes a status file; the repo's only `running` or `waiting` run. With none, the pane lists the repo's runs, waiting first, each a button that shows it.
- **No status line:** the chief-of-staff view shows every run at once.
- **Limits:** under the header, in the run and the list alike, the plan's limits for this session's account, as in the Rex pane below, from `$CLAUDE_CONFIG_DIR/rate-limits.json`, else `~/.claude/rate-limits.json`, merged with the latest `rate_limit_event` in the repo's 4 most recently written agent logs, as the Rex pane does. With neither there is no line: a cloud session's file exists only if its status line runs `save-rate-limits.sh`.
- **Pane:** the spec and why it is shown, then cards for the question, the run (state, step, `updated … ago`, red once a `running` run is quiet for 10 minutes, summary, next), the 11 steps, progress (landed bar, spec PR, base, branch) and one card per slice. Slice states, glyphs and agent rows are the Rex pane's below. Issue and PR numbers are links.
- **Refresh:** the status files every 2 seconds, from `$GIT_COMMON_DIR/drive-spec/status/` of the session's folder. With the pane closed the plan comes only from the run's `plan.json`, and no session calls GitHub. With it open, from `drive-spec plan <spec> --json --max-age 60` every 60 seconds, with the script from `~/.claude-on/skills` or `~/.claude/skills`: sessions share one plan a minute, and none while a `build` of the spec runs, which keeps `plan.json` itself. `↻ refresh` reads the tracker afresh. Once every slice is closed it is read only on `↻ refresh`, and after a failed read the next waits 10 minutes. The pane's model is written only when it changes, with ages at the precision they show (seconds under a minute, whole minutes after): each write is an event in the session's stream, and a cloud session keeps every one.
- **Cloud sessions:** `scripts/cloud-setup.sh` copies the mod to `~/.claude/mods/` and names it in `CLAUDE_CODE_PLUGIN_DIRS`. Locally, add this folder to `CLAUDE_CODE_PLUGIN_DIRS` in the `env` of `settings.json`.

```sh
claude plugin validate mods/drive-spec-view
claude plugin test mods/drive-spec-view
```

## Rex pane


- `alt+cmd+r`, or Toggle drive-spec Run in the command palette, opens the view to the right of the focused pane, or closes it. The action is `drive_spec_view` in `rex/drive_spec_view.lua`.
- **Which run:** it follows the pane it opened beside, reading that pane's folder every 5 seconds through the Rex API. The run shown is, first match wins:
  1. the one you picked: in the run strip until `esc` or until it leaves the strip, in the picker until `esc`. Either lets go once the followed pane starts an active run it wasn't driving when you picked
  2. of the runs that pane drove, a `running` or `waiting` one, else the latest `updated_at`. The pane's runs are those whose status file names it in `pane`, and those `dispatch status --json` matches to it by their `spec-<n>` or `drive-spec-<n>` label or title. Runs dispatch has acked count only when every one is acked.
  3. the spec its Claude session is named for (`spec-<n>` or `drive-spec-<n>`). It also outranks the pane's finished runs when the pane has not driven that spec. Before the run writes its status file the view reads `not started`, with the plan's slices, or why drive-spec refuses the spec
  4. the repo's only `running` or `waiting` run
  
  With no match, it shows the picker.
- **Picker:** `s` lists the runs as cards from `dispatch status --json` for the followed repo plus any `--repos`, waiting first, leaving out acked ones. `⏎` shows a run and holds it until `esc`. The picker covers the whole repo, the run strip only the followed pane.
- **Layout:** a header, then cards, top to bottom:
  - **Header:** the spec number and title, the spec PR's state once read (`merged` or `closed` with how long ago, `draft`, `approved`, `changes requested`, `open`) in its colour, and which pane it follows. Under the header line, the plan's limits, as in chief-of-staff-view: the current 5-hour session and this week, each with a bar, the share used and when it resets (green under 50%, yellow under 80%, then red), and how old the numbers are once older than 15 minutes. They come from `<config>/rate-limits.json`, which chief-of-staff-view's `statusline/save-rate-limits.sh` writes, for the account of the followed pane's Claude process, else of the shown run's session, merged with the latest `rate_limit_event` in the followed repo's 4 most recently written agent logs (of the last 5 hours): headless implementers draw no status line, so only their logs see their use. Per window the merge takes the later reset, then the higher share, as use only grows within a window. With no reading at all there is no limits line. The picker shows them too.
  - **Run strip:** when the followed pane drove two or more runs that dispatch has not acked (all of them when dispatch can't be read), one chip per run, newest spec first: its state glyph (`●` running, `▲` waiting, `✗` halted, `⏸` paused, `✓` done), number and step, in its state's colour, the shown one inverted. A run whose spec PR is merged or closed reads `PR merged` or `PR closed` in place of its step. It wraps when the chips don't fit. A run that starts waiting gets `▲` but does not take the view.
  - **Question:** a yellow card with the run's question while it waits on one, wrapped whole. A non-blocking note gets a grey card.
  - **Memory:** a yellow card while the build waits for memory: the slice it holds, the shortage, and when it halts. The mod shows it too.
  - **Run:** the run's `state`, "step n of 11", `summary` and `next`. The time since `updated_at` sits in the card's border and turns red when a `running` run has been quiet for 10 minutes.
  - **Steps:** the 11 steps as a checklist: `✓` done, `▶` current in its state's colour, `○` to come. Two columns when the pane is wide enough.
  - **Progress:** a landed/total bar across the card, then the spec PR with its state, base and spec branch.
  - **Slices:** one card per slice, in build order from `drive-spec plan <spec> --json --max-age 60`, run every 60 seconds, and without `--max-age` on `r`. Once every slice is closed the plan cannot change, so it is read once and then only on `r`. After a failed read, such as GitHub's rate limit, the next waits 10 minutes. A read may take up to 5 minutes before it counts as failed: one with no issue cache lists every issue in the repo. Each card is coloured by the slice's state, with its glyph and number in the top border and its state at the right: `✓` landed (with when, from `landed.jsonl`), `●` building, `⇄` merging, `◷` queued to integrate, `✗` halted (`agent:blocked`), `⏸` held, `◆` open PR, `◇` in flight, `○` todo with `after #…` for open blockers. The title wraps over up to 3 lines. A slice with an agent in the status file's `agents` map also shows the agent's role, the time since it started, and its last tool call from its log. The card is flagged `⚠ quiet` once the log has been silent for 5 minutes.
- **Refresh:** the status file and logs are read every 2 seconds, dispatch every 10. The spec PR's state, for the shown run and each run in the strip, comes from `gh pr view` every 60 seconds, and never again once merged or closed; after a failed read the next waits 10 minutes. After cleanup the logs are gone, so agent rows go, but the slices still come from the plan.
- **Keys:** `↑↓`/`jk` or the wheel scroll, `⏎`/`o` open the spec PR (the spec issue before there is one), `←→` or `tab`/`shift-tab` switch between the run strip's runs (a click on a chip does too), `l` follow the running agent's log as a timeline in a split below (with several running, it asks which by number), `g` show the run's own Rex tab, `s` picker, `r` refresh, `q` close. Nothing in the run view is selected: a click on a `#` opens that issue or PR, and a click on an agent's `▸ log` tails its log.
- **Log timeline:** `drive_spec_view.py --timeline <log>`, which `l` and `▸ log` open, prints an agent's stream-json log one event a line, oldest first: `HH:MM:SS`, then `start` or `resume` (each session), `tool` (the call, as on the slice card, a Bash `cd <worktree>;` prefix dropped), `says` (its words, up to 6 lines), `skill`, `error` (a failed tool call), `bg` (a background task and its end) and `done` or `failed` (duration, cost, output tokens and the report's summary). It reads a subagent's transcript too, as implement-spec-view has it do: there every line has a `timestamp`, and the hand-back report is `done`. In a stream-json log only some lines carry `written_at`: a backlog line takes the last stamp before it, a line that arrives while it follows takes its arrival. A footer says when the last event was and how long ago, `finished` once the agent's result is in.
- It reads only the machine it runs on: in a session on a remote host, it opens there and shows that host's runs.
- It follows a pi pane as it does a Claude one: `status.sh` names the pane from `REX_BLOCK`, which pi's shell commands inherit. It finds the `drive-spec` and `dispatch` scripts in `~/.claude-on/skills`, `~/.claude/skills`, `~/.agents/skills` or `~/.pi/agent/skills`.

The Rex server reads `init.lua` on its own machine, so add the action on each machine whose Rex server should have it, and run the reload there: `rex -S <host> config reload` is refused.

```sh
echo 'dofile(os.getenv("HOME") .. "/Development/skills/mods/drive-spec-view/rex/drive_spec_view.lua")' >> ~/.config/rex/init.lua
rex config reload
```

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s mods/drive-spec-view/rex
```
