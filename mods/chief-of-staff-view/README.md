# chief-of-staff-view

The issues one Claude or pi session works, as a tree: each issue with its PRs and, for a spec, its drive-spec run and slices, each with its GitHub state. It's built for `/chief-of-staff`, where one session delegates many issues to background subagents. It's a Rex pane, `rex/chief_of_staff_view.py`, a terminal program using only the Python 3 standard library and `gh`. It's read-only.

It imports `../../drive-spec-view/rex/drive_spec_view.py` for drawing and opens that view's run view in place: keep the two folders side by side.

## Rex pane

- `alt+cmd+i`, or Toggle Chief of Staff Issues in the command palette, opens the view to the right of the focused pane, or closes it. The action is `chief_of_staff_view` in `rex/chief_of_staff_view.lua`.
- **Which session:** it follows the pane it opened beside. Every 5 seconds it reads that pane's foreground process through the Rex API and finds its Claude session in `<config>/sessions/<pid>.json`, looking in every config folder: `~/.claude`, `$CLAUDE_CONFIG_DIR`, and each `~/.claude-*`, one per account. The session's transcript and the limits line come from the folder it was found in. With none there, it looks for a pi session in `~/.pi/agent/pids/<pid>.json` (`$PI_CODING_AGENT_DIR` moves it), which the pi extension below writes; its transcript is the pi session file, and its limits come from `~/.pi/agent`. When the pane's session changes, it follows the new one. `--transcript <file.jsonl>` shows one session's transcript, Claude's or pi's, in place of following a pane.
- **Items:** every subagent in the session's `subagents/` folder joins the item for the first issue or PR number its description names (`#n`, `PR n`, `spec n`, `issue n`), else its nearest parent's. A PR whose body closes an issue (`Closes #n`, `Fixes #n`, `Resolves #n`) or refs it (`Refs #n`) joins that issue, and so does one whose title or body names the issue's Linear key (`FOL-2272.`): repos that close issues by hand ref them or name the key. An issue brings in such PRs from its timeline's cross-references, though no agent names them; a PR there that only mentions it doesn't count. A Linear key (`FOL-1428`) counts as the GitHub issue it's synced with: the issue whose `linear[bot]` link-back comment names it, found with a GitHub search and kept; the card shows the key beside the number, and the key, there and in any description, links to the Linear issue, from the link-back comment. A key with no synced issue is looked up again every 10 minutes. Agents naming no number join one `OTHER` item. In a pi session the subagents are its `subagent` launches: each run is an agent, named by its task's first line (a workflow by its mission title or lane keys) and joining the first number that line names, else the first in the whole task; a run of several steps puts each step under it. A run is live while pi-subagents' `status.json` in its `asyncDir` says so, finished once that folder is gone or a foreground run returns, and its last action is the step's current or latest tool. The session's own turns join too, for work it does without a subagent: each prompt you typed names the numbers in it and in its `gh issue`/`gh pr` commands, and shows as a `you: …` agent.
- **Phase**, the glyph and colour of each item's card:
  - `●` working: an agent or its drive-spec run is running. An agent whose log ends on an interrupt, or silent for an hour, has stopped, though its meta never says it finished.
  - `▲` your move: its drive-spec run asks a question, the session's latest turn ended on a question about it, a PR is open or draft, or the issue is open and nothing works on it.
  - `◆` to close: the issue is still open after its own PR, one that closes or refs it or names its Linear key, merged. Check the work, then close it: in Linear for a synced issue, its key linked in the `→` line; else on GitHub, where the PR should have closed it. A merged PR the item only mentions doesn't count.
  - `✓` done: everything else.
- **Layout:** a header with the folder, the session and how many items are in each phase, and below it the plan's limits: the current 5-hour session and this week, each with a bar, the share used and when it resets (green under 50%, yellow under 80%, then red); then one section per phase, `WORKING`, `YOUR MOVE`, `TO CLOSE` (only when there's one) and `DONE`. Within a section, cards stand newest first by when the session took the item up, so activity leaves them in place. Each item is a card in its phase's colour (grey once done):
  - **Border:** the same shape on every card: the glyph, the issue (kind `ISSUE`, or `SPEC` for one with sub-issues or a drive-spec run, its number and state chip), then `· PR #n` with the PR's state chip: the PR it waits on, else its latest, preferring the PRs that close or ref the issue or name its key over ones an agent only mentioned. A PR with no issue reads `no issue · PR #n`, and work naming no number reads `OTHER`. The time since its last activity is on the right. An item not read from GitHub yet shows `reading…`, or `not read` after a failed read, in place of its kind and state.
  - **Body:** the title; a yellow `→` line saying what waits on you; each running agent with how long it has run, its last tool call, and `quiet` once silent for 5 minutes.
  - **Branches**, on one grid: a label column, then a number or step, a title, and a state chip at the right edge. `run` with the drive-spec run's step and state, each `PR` with its state, and a spec's `slices` as a closed/total bar.
  - **Selected** (white, double border): every slice with its state, and the agents: each one's start time, nesting, and how long it ran.
  - Every `#n`, in a border, a branch, a title or an agent's description, is a link to GitHub: Rex underlines it on hover and opens it on ⌘-click. A plain click selects the card it sits in.
  - Chips: `open` green, `draft` grey, `merged` purple, `closed` blue for an issue and red for a PR. An open PR that conflicts with its base adds a red `conflict` chip, and its card's `→` line says to resolve the conflicts.
- **A spec's run:** a status file in `$GIT_COMMON_DIR/drive-spec/status/` for the item's number. It's left out when another session wrote it more than an hour before this session's first agent for the item started.
- **Run view:** `⏎` on an item with a run opens drive-spec-view's run view in this pane, with its keys (`←→` switch run, `⏎` open PR, `l` log, `g` go to run, ⌘-click a `#`). `esc` goes back.
- **Refresh:** subagents and status files every 2 seconds. Each issue and PR comes from `gh api repos/<repo>/issues/<n>`, sub-issues from `…/sub_issues`, an open PR's merge conflicts from `…/pulls/<n>`, six reads at a time, every 60 seconds (every 10 minutes for an open issue whose PR merged, `TO CLOSE`), and the PRs that close or ref the issues read in that round from their timelines, in one GraphQL read per 50 issues; merged or closed ones with every slice closed are read once. After a failed read the next waits 2 minutes.
- **Keys:** `↑↓`/`jk` select, `⏎` open the run, else the issue or PR on GitHub, `o` open on GitHub, `r` read every issue and PR again, `q` close. A click selects an item, opening its card; a click on the open card collapses it, and so does its item moving to DONE. A click opens nothing on GitHub. The wheel scrolls. The selection follows its item; the view scrolls to it only after a key moves it. Scrolled down, a redraw keeps the card at the top of the view in place, so a card growing or moving above it leaves the view still; at the top, the view stays at the top.
- It reads only the machine it runs on: in a session on a remote host, it shows that host's sessions.

The limits come from `<config>/rate-limits.json`, which `statusline/save-rate-limits.sh` writes from the `rate_limits` Claude Code gives the status line; with no file there is no limits line. Pipe the status line's input to it, in the status line command after it reads its input into `$input`:

```sh
printf '%s' "$input" | bash "$HOME/Development/skills/mods/chief-of-staff-view/statusline/save-rate-limits.sh"
```

It writes into the session's own config folder, found from its transcript path, so a status line shared between `CLAUDE_CONFIG_DIR`s keeps each account's limits apart; the view shows the limits of the followed session's account. The numbers are as fresh as the last status line drawn in any of that folder's sessions; older than 15 minutes, the line says how old. A session redraws with the limits it last saw, however old, so within one window (the same reset) the file keeps the higher share. Headless `claude -p` runs draw no status line, so the view also takes the latest `rate_limit_event` in the followed repo's 4 most recently written drive-spec agent logs (of the last 5 hours), the higher share per window winning, as drive-spec-view does.

In pi, the extension `pi/chief-of-staff-view.ts` does both jobs: when a session starts it writes `~/.pi/agent/pids/<pid>.json` (`sessionId`, `sessionFile`, `cwd`), removed when it ends, and after each provider response carrying Anthropic's `anthropic-ratelimit-unified-5h`/`-7d` headers (the `claude-bridge` and `anthropic` providers) it writes `~/.pi/agent/rate-limits.json` in the status line's shape. Other providers leave the file as it was, so the line says how old it is. Load it from `~/.pi/agent/settings.json`, then restart pi or run `/reload`:

```json
{ "extensions": ["~/Development/skills/mods/chief-of-staff-view/pi/chief-of-staff-view.ts"] }
```

Add the action on each machine whose Rex server should have it, and run the reload there:

```sh
echo 'dofile(os.getenv("HOME") .. "/Development/skills/mods/chief-of-staff-view/rex/chief_of_staff_view.lua")' >> ~/.config/rex/init.lua
rex config reload
```

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s mods/chief-of-staff-view/rex
```
