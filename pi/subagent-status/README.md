# subagent-status

A pi extension that shows how many async subagent runs this session has going, as `N agents` in the footer, cleared at none.

- It counts from pi-subagents' `subagent:async-started` and `subagent:async-complete` events, keeps only this session's runs, and leaves out a workflow's coordinator, whose children each announce their own start, as pi-subagents' Herdr status does.
- While anything is counted, it reads each run's `status.json` every 15 s and drops one that is no longer `queued` or `running`, so a missed completion event cannot leave the count stuck.
- Foreground runs are not counted: they hold the turn, and pi-subagents draws their live card.

Load it from `~/.pi/agent/settings.json`, then restart pi or run `/reload`:

```json
{ "extensions": ["~/Development/skills/pi/subagent-status/subagent-status.ts"] }
```

Background bash jobs have their own `N bg` footer status, from bg-bash.
