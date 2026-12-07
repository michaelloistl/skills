# bg-bash

A pi extension that runs bash commands in the background: the equivalent of Claude Code's Bash `run_in_background`, which skills such as drive-spec rely on for commands that run for an hour.

- **`bash_background`** `{command, description?}` starts the command detached, in the session's folder, with its output in `$TMPDIR/pi-bg-bash/<session id>/<job id>.log`, and returns at once with the job id and that path. It has no timeout. The command gets pi's `PI_SESSION_ID`, `PI_SESSION_FILE`, `PI_PROVIDER` and `PI_MODEL`, as the `bash` tool's commands do, and inherits `REX_BLOCK`.
- **On exit**, a `bg-bash` message carries the exit code (or the signal), how long it ran, the output file and its last 20 lines. It is delivered as a follow-up that starts a turn: an idle session wakes, a busy one gets it once its turn ends.
- **Footer:** while the session has jobs running, the footer shows `N bg`; it clears when the last one exits.
- **`bash_background_jobs`** `{stop?}` lists the session's jobs with their state and output file, or sends SIGTERM to one job's process group.
- The tool's prompt guideline maps a skill's "run it with the Bash tool's `run_in_background`" onto `bash_background`, and tells the model to end its turn and never poll.
- **Lifetime:** jobs outlive `/reload`, and an exit during the reload is delivered once the session is back. Quitting pi sends SIGTERM to the session's running jobs. Switching to another session (`/new`, `/resume`, a fork) leaves them running; their exits are held for the session that started them and delivered if it is resumed in the same pi process.

Load it from `~/.pi/agent/settings.json`, then restart pi or run `/reload`:

```json
{ "extensions": ["~/Development/skills/pi/bg-bash/bg-bash.ts"] }
```

`jobs.ts` holds the process handling and the messages, with no pi imports, so its tests run it under plain node:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s pi/bg-bash
```
