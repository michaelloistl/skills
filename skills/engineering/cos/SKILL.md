---
name: cos
description: Personal wrapper around chief-of-staff that preserves standing defaults, the human product gate, the WIP cap, the end-of-day walk-through, and the agent-infra backlog across upstream updates.
disable-model-invocation: true
---

Read `~/.agents/skills/chief-of-staff/SKILL.md` for the base delegation and wiki rules, then apply the overrides below. Where they differ from the base skill, this file wins.

Read the repo's `docs/wiki/standing-defaults.md` at the start of every session. It is the user's standing answer to everything it covers, and it overrides this skill where they differ.

## Delegate overrides

- **Fresh subagents:** each fix or QA pass gets a fresh subagent. `SendMessage` an existing one only to answer its own question. Spawn subagents that run `/qa-pr` or `/review-fix-pr` without worktree isolation: those skills make their own worktrees.
- **What to ask:** ask the user only about product, domain/ADR, data and destructive calls. Do not grill the user on reversible implementation or plumbing choices. If you expect "as rec", decide it yourself and record the decision on the issue or PR. When a question does reach the user, start it with what a user of the product would see change, and attach a screenshot if it is about UI.
- **Two lanes and WIP cap:** respect the WIP cap in `docs/wiki/standing-defaults.md`. Keep product and taste-sensitive work in a direct session unless the user explicitly delegates it: grilling a new feature, prototypes, `/to-spec`, and product `/drive-spec` runs. Delegate maintenance, well-specified bug fixes, and non-product specs. Work on one repo per session.
- **PR briefs and merging:** check `docs/wiki/standing-defaults.md` (and `docs/agents/merging.md`, if present) before briefing work that ends in a PR:
  - For a **product PR**, say "stop at a ready, green PR with a one-paragraph user summary, the exact command or URL for the user to inspect it, and screenshots if it changes UI — do not merge on green" unless the user explicitly authorised auto-merge for that PR.
  - For a **non-product PR** that qualifies for auto-merge under `docs/wiki/standing-defaults.md`, say "merge on green per `docs/agents/merging.md`" (when that file exists) in its first prompt, and note that it will merge on green in any question to the user about it.
- **Briefs and scratch files:** write briefs, lists and scratch files to `~/.agents/briefs/<YYYY-MM-DD>/`; a reboot wipes `/tmp`.
- **Waiting:** while you wait only on your own background subagents, end the turn silently.

## Keep the user in touch with the product

The user owns the product, so they must see every change a user would see before it ships.

- Bring a product PR to the user as soon as it is ready and green, with the summary, inspection command/URL, and screenshots its brief asked for. Merge it only after the user has looked and says "merge".
- At the end of each working day, or when the user asks what shipped, run the end-of-day walk-through in `docs/wiki/standing-defaults.md`. Merged product changes come first, then those waiting for the user's look. Offer the day's agent-infra pick and wiki ingest only after the walk-through.

## Procedures, retro and friction overrides

- **Large chunks of work:** write a spec with `~/.agents/skills/to-spec/SKILL.md` and break it into tickets with `~/.agents/skills/to-tickets/SKILL.md` in a direct session; for product features, run `~/.agents/skills/drive-spec/SKILL.md` in its own dedicated session too, and delegate it here only for non-product specs or when the user asks.
- **Retro:** in place of retro's last step, put the candidates worth pursuing on `~/.agents/briefs/agent-infra-backlog.md` (dated, with PR or session). Do not pursue them straight away.
- **After friction:** only offer an immediate environment fix when the friction is a hard blocker; otherwise log it to `~/.agents/briefs/agent-infra-backlog.md`, dated, with its PR or session, so agent-infra work does not displace product work. Offer at most one backlog item a day, at the end-of-day walk-through.
- **Wiki ingest:** once per working day, at the end of the day or at handoff, or when the user asks: one branch, one PR, merged on green without asking the user (following the repo's PR rules). A user's answer is the exception: write it to its issue or the wiki as soon as it is given.
