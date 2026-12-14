# Agent PR pipeline

Skills that take a spec or PR from build through review and QA to merge, with as little human time as risk allows.

## Language

**Merge gate**:
The final check on a PR into base that either merges it or hands it to a human.
_Avoid_: auto-merge step, approval bot

**Verify gate**:
The repo's test command that a commit must pass before drive-spec pushes or merges it.
_Avoid_: CI, check

**Gate verdict**:
The verify gate's outcome for one commit: `green` or `red`.
_Avoid_: bare "verdict", pass/fail

**Risk tier**:
The merge gate's verdict on a PR: `auto` (may merge without a human) or `human` (needs a person's approval).
_Avoid_: risk level, low/medium/high

**Human path**:
A path whose change always puts a PR in the `human` tier, whatever else the PR touches.
_Avoid_: sensitive path, protected path

**Trusted author**:
A person or agent account whose PRs may be put in the `auto` tier.
_Avoid_: allowed author, whitelisted user

**Shadow mode**:
The merge gate deciding a risk tier and posting it without acting on it.
_Avoid_: dry run, audit mode

**Freshen**:
Merge the latest base into a PR's head before the merge gate decides its risk tier.
_Avoid_: rebase, update branch

**Stale gate**:
A gate whose record names a commit other than the PR's HEAD.
_Avoid_: outdated check

**Spec**:
An issue describing a feature, broken into tracer-bullet issues that drive-spec builds into one draft PR.
_Avoid_: epic, parent issue

**Slice**:
One tracer-bullet issue of a spec, built by one agent in the spec worktree and committed on the spec branch, one slice at a time.
_Avoid_: ticket, subtask, child issue

**Spec worktree**:
The one worktree a run builds every slice in, on the spec branch `agent/local-spec-<n>-<slug>`; the checkout the run starts from is never touched.
_Avoid_: slice worktree

**Run**:
One spec driven by drive-spec from plan to finish, across however many Claude sessions it takes; the tracker, the spec branch and its status file hold its state, so any session resumes it.
_Avoid_: drive-spec session, job

**Agent**:
A detached Claude process a run launches in the spec worktree to implement one slice; a red gate or a bad report resumes the same agent.
_Avoid_: worker, subagent (a subagent lives inside the run's own session)
