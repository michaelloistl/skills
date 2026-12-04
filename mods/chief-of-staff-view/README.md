# chief-of-staff-view

The issues one Claude session works, as a tree: each issue with its PRs and, for a spec, its drive-spec run and slices, each with its GitHub state. It's built for `/chief-of-staff`, where one session delegates many issues to background subagents. It's a Rex pane, `rex/chief_of_staff_view.py`, a terminal program using only the Python 3 standard library and `gh`. It's read-only.

It imports `../../drive-spec-view/rex/drive_spec_view.py` for drawing and opens that view's run view in place: keep the two folders side by side.

## Rex pane

- `alt+cmd+i`, or Toggle Chief of Staff Issues in the command palette, opens the view to the right of the focused pane, or closes it. The action is `chief_of_staff_view` in `rex/chief_of_staff_view.lua`.
- **Which session:** it follows the pane it opened beside. Every 5 seconds it reads that pane's foreground process through the Rex API and finds its Claude session in `~/.claude/sessions/<pid>.json`. When the pane's session changes, it follows the new one. `--transcript <file.jsonl>` shows one session's transcript in place of following a pane.
- **Items:** every subagent in the session's `subagents/` folder joins the item for the first issue or PR number its description names (`#n`, `PR n`, `spec n`, `issue n`), else its nearest parent's. A PR whose body closes an issue (`Closes #n`, `Fixes #n`, `Resolves #n`) joins that issue. Agents naming no number join one `OTHER` item.
- **Phase**, the glyph before each item:
  - `▲` your move: its drive-spec run asks a question, a PR is open or draft, or the issue is open and nothing works on it. A yellow line under it says which.
  - `●` working: an agent or its drive-spec run is running.
  - `✓` done: everything else.
- **Layout**, top to bottom:
  - **Header:** the folder, the session and how many items are in each phase.
  - **Running now:** each running agent with its item number, how long since it started, and its last tool call. A live drive-spec run shows here too when no agent of its item runs. `quiet` shows once an agent has been silent for 5 minutes.
  - **Issues**, newest activity first. Each item's row names its kind (`ISSUE`, `SPEC` for an issue with sub-issues or a drive-spec run, `PR` for a PR with no issue, `OTHER`), number, title, state chip and time since its last activity. Its branches follow: the drive-spec run (state, step, slices bar), each PR and each slice (the spec's GitHub sub-issues), each with a state chip. Chips: `open` green, `draft` grey, `merged` purple, `closed` blue for an issue and red for a PR.
  - The selected item (`▶`) lists every slice and an **agents** card: each agent's start time, nesting, and how long it ran. Other items show a spec's first and last slice and `… n more slices`.
- **A spec's run:** a status file in `$GIT_COMMON_DIR/drive-spec/status/` for the item's number. It's left out when another session wrote it more than an hour before this session's first agent for the item started.
- **Run view:** `⏎` on an item with a run opens drive-spec-view's run view in this pane, with its keys (`←→` switch run, `⏎` open PR, `l` log, `g` go to run, click a `#`). `esc` goes back.
- **Refresh:** subagents and status files every 2 seconds. Each issue and PR comes from `gh api repos/<repo>/issues/<n>`, sub-issues from `…/sub_issues`, every 60 seconds; merged or closed ones with every slice closed are read once. After a failed read the next waits 10 minutes.
- **Keys:** `↑↓`/`jk` select, `⏎` open the run, else the issue or PR on GitHub, `o` open on GitHub, `r` read every issue and PR again, `q` close. A click selects an item; a click on the selected one opens it like `⏎`. The wheel scrolls.
- It reads only the machine it runs on: in a session on a remote host, it shows that host's sessions.

Add the action on each machine whose Rex server should have it, and run the reload there:

```sh
echo 'dofile(os.getenv("HOME") .. "/Development/skills/mods/chief-of-staff-view/rex/chief_of_staff_view.lua")' >> ~/.config/rex/init.lua
rex config reload
```

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s mods/chief-of-staff-view/rex
```
