# implement-spec-view

One `/implement-spec` run at a glance: its step, its question, and each ticket with the subagents on it. It's a Rex pane, `rex/implement_spec_view.py`, a terminal program using only the Python 3 standard library, `git` and `gh`. It's read-only. For `/drive-spec` runs, use `../drive-spec-view`.

`implement-spec` is a third-party skill that keeps no state of its own, so the view reads the session's transcript and its subagents' transcripts. Nothing in the skill needs changing.

It imports `../drive-spec-view/rex/drive_spec_view.py` (drawing, limits, PR state, log timeline) and `../chief-of-staff-view/rex/chief_of_staff_view.py` (reading transcripts): keep the three folders side by side.

## Rex pane

- `alt+cmd+t`, or Toggle implement-spec Run in the command palette, opens the view to the right of the focused pane, or closes it. The action is `implement_spec_view` in `rex/implement_spec_view.lua`.
- **Which run:** the latest `/implement-spec <spec>` of the Claude session in the pane it opened beside, found every 5 seconds from the pane's process in `<config>/sessions/<pid>.json`, in every config folder. The same spec again in one session continues its run; another spec starts a new one. A session that ended stays on show until another starts in the pane. Other sessions' runs never show. `--transcript <file.jsonl>` shows one session in place of following a pane.
- **Spec and tickets:**
  - A Linear spec (`FOL-2505`): the issues the session's own Linear reads returned whose parent is the spec, with their blockers, synced GitHub issue and state as of the last read or `save_issue`. Canceled ones are left out. The view makes no Linear call.
  - A GitHub spec (`#12`, `12` or an issue URL): `drive-spec plan <n> --json --max-age 60`, every minute.
- **Agents:** each subagent joins the ticket its description names (key, `#n`, or the label its title starts with, like `T2`), else the first its prompt names. Reviewers, explorers, and fixers whose description names no ticket go under `OTHER AGENTS`. Its role comes from its description's words, else its prompt's. It is:
  - `done` once it hands back its report
  - waiting while it has only background work of its own running
  - stopped after an interrupt, or an hour of silence
- **Layout**, top to bottom:
  - **Header:** the spec and its title, the PR's state, the plan's limits as in drive-spec-view, and the session followed.
  - **Run:** `WORKING` while the session, its background commands or an agent runs; `YOUR MOVE` once all have stopped, with the question its last message ends on; `DONE` when that happens after the hand over; `SESSION ENDED`. Then the session's last message.
  - **Steps:** `read`, `explore`, `branch`, `build`, `review`, `hand over`, `clean up`, each inferred from what the session did: an explorer launched, a branch created, an implementer launched, a review skill or reviewer started, `gh pr ready`, a worktree removed after the review. A step passed over shows `–`. A run that hands over without `gh pr ready` stays at `review`.
  - **Progress:** tickets merged, the PR, the integration branch. With a single ticket it counts as finished once built, as there is nothing to merge.
  - **Tickets**, blockers first: `todo` (or `after <blockers>`), `building`, `built` (its implementer reported), `merging`, `merged` (its merger reported, or the session ran `git merge` on its branch), `done` (closed in the tracker), `stopped`. `merged` means a merger reported, not that the view checked the branch: the report's first line is on the card.
- **Refresh:** the transcripts every 2 seconds, the PR every minute.
- **Keys:** `↑↓`/`jk` or the wheel scroll, `⏎`/`o` open the PR (the spec before there is one), `l` follow the running agent's transcript as a timeline in a split below (with several, it asks which), `r` refresh, `q` close. A click on a ticket, issue or PR opens it, and on `▸ log` tails that agent.
- A run taken up in a new session shows only what that session did: tickets an earlier session merged show `done` only once the tracker closed them.

Add the action on each machine whose Rex server should have it, and run the reload there:

```sh
echo 'dofile(os.getenv("HOME") .. "/Development/skills/mods/implement-spec-view/rex/implement_spec_view.lua")' >> ~/.config/rex/init.lua
rex config reload
```

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s mods/implement-spec-view/rex
```
