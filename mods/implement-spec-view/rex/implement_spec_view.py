#!/usr/bin/env python3
"""implement-spec-view for Rex: the implement-spec run of one Claude session as a terminal program in a Rex split.

Follows one Rex block (--block, the pane it was split from) and shows the spec its session implements: the step it is
at, each ticket with the subagents on it, and the pull request. implement-spec keeps no state of its own, so all of it
is read from the session's transcript and its subagents' transcripts. Read-only. `drive-spec plan --json` gives the
tickets of a GitHub spec, and `gh pr view` the PR's state.
"""

import argparse
import glob
import json
import os
import re
import sys
import time

MODS = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path[:0] = [os.path.join(MODS, 'drive-spec-view', 'rex'), os.path.join(MODS, 'chief-of-staff-view', 'rex')]
import drive_spec_view as dsv  # noqa: E402
from chief_of_staff_view import Tail, first_time, interrupted, question_of  # noqa: E402
from drive_spec_view import Seg, ago, bar, blank, card, chip, cw, fit, wrap  # noqa: E402

STALE_S = 60 * 60  # an agent silent this long has stopped, whatever its meta says
STEPS = ['read', 'explore', 'branch', 'build', 'review', 'hand over', 'clean up']
LINEAR_KEY = re.compile(r'\b([A-Z][A-Z0-9]{1,9}-\d+)\b')
COMMAND = re.compile(r'<command-name>/?(?:[\w-]+:)?implement-spec</command-name>')
NEW_BRANCH = re.compile(r'\bgit\b[^\n;&|]*?\b(?:worktree\s+add\b[^\n;&|]*?\s-[bB]|checkout\s+-[bB]|switch\s+(?:-c|-C|--create))\s+'
                        r'["\']?([^\s"\';&|]+)')
NOTICE = re.compile(r'<task-notification>\s*<task-id>([^<]+)</task-id>.*?<status>([^<]*)</status>\s*'
                    r'(?:<summary>(.*?)</summary>)?', re.S)
SAVED = re.compile(r'saved to:?\s*(/\S+?\.(?:txt|json))\b')
CLOSED = ('completed', 'canceled')


# ── the session's transcript ────────────────────────────────────────────────

def spec_ref(args):
    """What the command names: a Linear key, `#n` for a GitHub issue number or URL, else ''."""
    m = re.search(r'/issues/(\d+)', args) or LINEAR_KEY.search(args) or re.search(r'#(\d+)\b|^\s*(\d+)\b', args)
    if not m:
        return ''
    ref = next(g for g in m.groups() if g)
    return f'#{ref}' if ref.isdigit() else ref


def block_text(content):
    if isinstance(content, str):
        return content
    return '\n'.join(b.get('text') or '' for b in content or [] if isinstance(b, dict))


def new_branch(command):
    """The branch a shell command creates, its name looked up when it is one of the command's own variables."""
    m = NEW_BRANCH.search(command)
    if not m:
        return ''
    name = m.group(1)
    var = re.fullmatch(r'\$\{?(\w+)\}?', name)
    if var:
        value = re.search(rf'(?:^|[\s;&]){var.group(1)}=["\']?([^\s"\';&|]+)', command)
        return value.group(1) if value else ''
    return '' if '$' in name else name


def issue_records(text):
    """The issues a tracker read returned: one issue, or a list under `issues`. A result too long for the transcript
    names the file it was saved to."""
    try:
        j = json.loads(text)
    except ValueError:
        m = SAVED.search(text)
        j = dsv.read_json(m.group(1)) if m else None
    found = j.get('issues') if isinstance(j, dict) and isinstance(j.get('issues'), list) else [j]
    return [x for x in found if isinstance(x, dict) and x.get('id') and x.get('title')]


class Run(Tail):
    """The session's latest implement-spec run, from its transcript: the spec, what the tracker said of its tickets,
    the agents launched, and how far the skill's steps have got."""

    def reset(self):
        self.start('', None)

    def start(self, args, at):
        self.args, self.ref, self.at = args, spec_ref(args), at
        self.issues, self.launches, self.notices = {}, {}, {}
        self.seen = set()  # the steps of STEPS there is evidence for
        self.branch, self.pr_url, self.repo_url, self.says, self.last = '', '', '', '', None
        self.reads, self.merges = {}, []

    @property
    def found(self):
        return self.at is not None

    def issue(self, j, parent=None):
        x = self.issues.setdefault(str(j['id']), {'id': str(j['id']), 'title': '', 'status': '', 'type': '',
                                                  'parent': None, 'blockers': [], 'url': '', 'gh': None, 'gh_url': ''})
        x['title'] = j.get('title') or x['title']
        x['status'], x['type'] = j.get('status') or x['status'], j.get('statusType') or x['type']
        x['url'], x['parent'] = j.get('url') or x['url'], j.get('parentId') or parent or x['parent']
        relations = j.get('relations')
        if isinstance(relations, dict):
            x['blockers'] = [str(b['id']) for b in relations.get('blockedBy') or [] if isinstance(b, dict) and b.get('id')]
        for a in j.get('attachments') or []:
            m = re.search(r'github\.com/[^/]+/[^/]+/issues/(\d+)', str((a or {}).get('url') or ''))
            if m:  # the GitHub issue a Linear one is synced with
                x['gh'], x['gh_url'] = int(m.group(1)), a['url']
                break

    def tickets(self):
        """The spec's own issues, blockers before what they block, canceled ones left out."""
        mine = {k: x for k, x in self.issues.items() if self.ref and x['parent'] == self.ref and x['type'] != 'canceled'}
        return in_order([{**x, 'closed': x['type'] in CLOSED, 'blockers': [b for b in x['blockers'] if b in mine]}
                         for x in mine.values()])

    def notice(self, text, at):
        for aid, status, summary in NOTICE.findall(text):
            self.notices[aid] = {'status': status.strip(), 'at': at,
                                 'waiting': 'waiting on its own background work' in summary}

    def tool(self, b, at):
        name, inp = b.get('name') or '', b.get('input') if isinstance(b.get('input'), dict) else {}
        if name in ('Agent', 'Task'):
            a = {'desc': str(inp.get('description') or ''), 'prompt': str(inp.get('prompt') or ''),
                 'type': str(inp.get('subagent_type') or ''), 'at': at}
            a['role'] = role_of(a)
            self.launches[b.get('id')] = a
            step = {'explorer': 'explore', 'implementer': 'build', 'merger': 'build', 'reviewer': 'review'}.get(a['role'])
            if step:
                self.seen.add(step)
        elif name == 'Skill' and re.search(r'(?:^|:)(?:code-review|review-fix-pr)$', str(inp.get('skill') or '')):
            self.seen.add('review')
        elif name == 'Bash':
            command = str(inp.get('command') or '')
            branch = new_branch(command)
            if branch and not self.branch and 'build' not in self.seen:
                self.branch = branch
                self.seen.add('branch')
            self.merges += re.findall(r'\bgit\b[^\n;&|]*\bmerge\s+([^\n;&|]+)', command)
            if re.search(r'\bgh\s+pr\s+ready\b(?![^\n;&|]*--undo)', command):
                self.seen.add('hand over')
            if 'review' in self.seen and re.search(r'\bgit\b[^\n;&|]*\bworktree\s+remove\b', command):
                self.seen.add('clean up')
        elif re.search(r'(?:get_issue|list_issues)$', name):
            self.reads[b.get('id')] = inp.get('parentId')
        elif name.endswith('save_issue') and str(inp.get('id')) in self.issues and inp.get('state'):
            self.issues[str(inp['id'])].update(status=str(inp['state']), type={
                'done': 'completed', 'completed': 'completed', 'canceled': 'canceled', 'cancelled': 'canceled',
            }.get(str(inp['state']).lower(), 'started'))

    def take(self, j):
        kind, at = j.get('type'), dsv.parse_time(j.get('timestamp') or '')
        content = (j.get('message') or {}).get('content') if isinstance(j.get('message'), dict) else None
        if kind == 'user' and not j.get('isSidechain'):
            text = block_text(content)
            if COMMAND.search(text):
                m = re.search(r'<command-args>(.*?)</command-args>', text, re.S)
                args = ' '.join((m.group(1) if m else '').split())
                # The same spec again in one session takes its run up again.
                if not self.found or spec_ref(args) != self.ref or args and not self.ref:
                    self.start(args, at or 0)
        if not self.found:
            return
        self.last = at or self.last
        if kind == 'pr-link' and j.get('prUrl'):
            self.pr_url = j['prUrl']
        elif kind == 'queue-operation':
            self.notice(str(j.get('content') or ''), at)
        elif kind == 'user':
            self.notice(block_text(content), at)
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get('tool_use_id') in self.reads:
                    for x in issue_records(block_text(b.get('content'))):
                        self.issue(x, self.reads[b['tool_use_id']])
        elif kind == 'assistant':
            for b in content if isinstance(content, list) else []:
                if b.get('type') == 'tool_use':
                    self.tool(b, at)
                elif b.get('type') == 'text' and b.get('text', '').strip():
                    self.says = b['text'].strip()


def in_order(tickets):
    """Blockers before what they block, then by number."""
    by = {t['id']: t for t in tickets}

    def depth(i, path=()):
        return 0 if i in path else max([1 + depth(b, (*path, i)) for b in by[i]['blockers'] if b in by], default=0)

    return sorted(tickets, key=lambda t: (depth(t['id']), int(re.sub(r'\D', '', t['id']) or 0)))


def plan_tickets(plan):
    """The tickets of a GitHub spec, from `drive-spec plan`."""
    return [{'id': f'#{s["number"]}', 'title': s.get('title') or '', 'blockers': [f'#{b}' for b in s.get('blockers') or []],
             'closed': s.get('state') == 'closed', 'url': '', 'gh': s['number'], 'gh_url': ''}
            for s in (plan or {}).get('slices') or []]


# ── its subagents ───────────────────────────────────────────────────────────

def role_of(a):
    """What an agent is for, from its description's first words, else its prompt's opening."""
    if a.get('type') == 'Explore':
        return 'explorer'
    for text in (a.get('desc') or '', (a.get('prompt') or '')[:200]):
        hits = [(m.start(), role) for role, pattern in (
            ('merger', r'\bmerg(?:e|er|ing)\b'), ('reviewer', r'\breview(?:er|ing)?\b'), ('fixer', r'\bfix(?:er|es|ing)?\b'),
            ('explorer', r'\b(?:explor(?:e|er|ation|ing)|research)\b'),
            ('implementer', r'\b(?:implement(?:er|ing)?|build|tdd)\b')) for m in [re.search(pattern, text, re.I)] if m]
        if hits:
            return min(hits)[1]
    return 'agent'


def handback(lines):
    """The report an agent's transcript ends on, or None while it still works."""
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get('type') not in ('assistant', 'user'):
            continue
        content = (e.get('message') or {}).get('content')
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if e['type'] == 'user':
            if blocks and all(b.get('type') == 'tool_result' for b in blocks):
                continue
            return None  # a message since: it was sent back to work
        for b in reversed(blocks):
            if b.get('type') == 'tool_use':
                return str((b.get('input') or {}).get('message') or '') if b.get('name') == 'SubagentHandback' else None
            if b.get('type') == 'text' and b.get('text', '').strip():
                break  # closing words after the report
    return None


def first_line(text):
    """A report's first line of words, its markdown marks dropped."""
    for line in (text or '').splitlines():
        line = re.sub(r'^[#>*\-\s]+(?=\D)|[*`]', '', line).strip()
        if line:
            return line
    return ''


def agent_state(finished, tail, report, notice, last, now):
    """`running`; `waiting` on background work of its own; `done`; or `stopped` without a report."""
    if report is not None:
        return 'done'
    if interrupted(tail):
        return 'stopped'
    if notice and last <= (notice['at'] or 0) + 5:  # nothing written since it was sent
        if notice['waiting']:
            return 'waiting' if now - last <= STALE_S else 'stopped'
        return 'done' if notice['status'] == 'completed' else 'stopped'
    if finished:
        return 'done'
    return 'stopped' if now - last > STALE_S else 'running'


def read_agents(transcript, run, now):
    """The run's subagents, oldest first."""
    out = []
    for meta in glob.glob(os.path.join(transcript[:-len('.jsonl')], 'subagents', 'agent-*.meta.json')):
        log = meta[:-len('.meta.json')] + '.jsonl'
        m = dsv.read_json(meta)
        try:
            tail, last, started = dsv.tail_lines(log), os.path.getmtime(log), first_time(log)
        except OSError:
            continue
        if not isinstance(m, dict) or started < (run.at or 0) - 1:
            continue  # launched before this run began
        aid = os.path.basename(log)[len('agent-'):-len('.jsonl')]
        a = {'desc': m.get('description') or '?', 'prompt': '', 'type': m.get('agentType') or '',
             **(run.launches.get(m.get('toolUseId')) or {})}
        report = handback(tail)
        out.append({'id': aid, 'desc': a['desc'], 'prompt': a['prompt'], 'role': role_of(a), 'log': log,
                    'parent': m.get('parentAgentId'), 'started': started, 'last': last, 'action': dsv.last_action(tail),
                    'report': first_line(report),
                    'state': agent_state(bool(m.get('finished')), tail, report, run.notices.get(aid), last, now)})
    return sorted(out, key=lambda a: a['started'])


def tickets_named(text, tickets, short=False):
    """The tickets `text` names, in the order it names them: by key, `#n`, `issue-n`, or with `short` a title's own
    label (`T2`)."""
    hits = []
    for t in tickets:
        names = [re.escape(t['id']) + r'\b'] if not t['id'].startswith('#') else []
        if t.get('gh'):
            names += [rf'#{t["gh"]}\b', rf'\bissue[-\s]{t["gh"]}\b']
        label = re.match(r'([A-Z]{1,3}\d+)\s*[:.–—-]', t['title'])
        if short and label:
            names.append(rf'\b{label.group(1)}\b')
        m = re.search('|'.join(names), text, re.I) if names else None
        if m:
            hits.append((m.start(), t['id']))
    return [i for _, i in sorted(hits)]


def assign(agents, tickets):
    """{agent id: the tickets it works}: those its description names, else the first its prompt names, else its
    parent's. Only building and merging is a ticket's own work: a review or an exploration is the run's."""
    by, out = {a['id']: a for a in agents}, {}

    def of(a, path=()):
        if a['id'] in path:
            return []
        if a['parent'] in by:
            return of(by[a['parent']], (*path, a['id']))
        if a['role'] in ('reviewer', 'explorer'):
            return []
        return tickets_named(a['desc'], tickets, short=True) or (
            tickets_named(a['prompt'], tickets)[:1] if a['role'] != 'fixer' else [])

    for a in agents:
        out[a['id']] = of(a)
    return out


LIVE = ('running', 'waiting')


def board(tickets, agents, merges=()):
    """The tickets with their state and agents, and the agents no ticket claims. A ticket is `building` or `merging`
    while an agent works it, `built` once its implementer reports, `merged` once a merger does, `done` once the tracker
    closed it, `stopped` when its last agent ended with no report, else `todo`."""
    claimed = assign(agents, tickets)
    out = []
    for t in tickets:
        mine = [a for a in agents if t['id'] in claimed[a['id']]]
        own = [a for a in mine if not a['parent']]
        live = [a for a in own if a['state'] in LIVE]
        merged = any(a['role'] == 'merger' and a['state'] == 'done' for a in own) or \
            any(tickets_named(m, [t]) for m in merges)
        if live:
            state = 'merging' if live[-1]['role'] == 'merger' else 'building'
        elif t['closed']:
            state = 'done'
        elif merged:
            state = 'merged'
        elif own:
            state = 'built' if own[-1]['state'] == 'done' else 'stopped'
        else:
            state = 'todo'
        out.append({**t, 'state': state, 'agents': mine})
    ready = {t['id'] for t in out if t['state'] in ('merged', 'done')}
    for t in out:
        t['waiting_on'] = [b for b in t['blockers'] if b not in ready] if t['state'] == 'todo' else []
    return out, [a for a in agents if not claimed[a['id']]]


def is_landed(t, tickets):
    # With one ticket there is nothing to merge: its implementer builds on the integration branch itself.
    return t['state'] in ('merged', 'done') or len(tickets) == 1 and t['state'] == 'built'


def run_state(session, agents, seen, says):
    """`working` while the session, its background work or an agent runs; `waiting` for the person; `done`; or `ended`
    when no process runs the session any more."""
    if not session:
        return 'ended'
    if any(a['state'] in LIVE for a in agents) or session.get('status') in ('busy', 'shell'):
        return 'working'
    if seen & {'hand over', 'clean up'} and session.get('status') == 'idle' and not question_of(says):
        return 'done'
    return 'waiting'


# ── drawing ─────────────────────────────────────────────────────────────────

RUN_LOOK = {'working': ('WORKING', 'success'), 'waiting': ('YOUR MOVE', 'warning'), 'done': ('DONE', 'done'),
            'ended': ('SESSION ENDED', 'inactive')}
LOOK = {'todo': ('○', 'subtle'), 'building': ('●', 'suggestion'), 'merging': ('⇄', 'merged'), 'built': ('◷', 'warning'),
        'merged': ('✓', 'success'), 'done': ('✓', 'success'), 'stopped': ('✗', 'error')}
AGENT_LOOK = {'running': ('●', 'suggestion'), 'waiting': ('◷', 'warning'), 'done': ('✓', 'success'), 'stopped': ('✗', 'error')}
HINTS = '⏎ open PR · l log · r refresh · q quit · click a ticket or PR to open it'


def step_row(seen, state, width):
    """The skill's steps on as many lines as they need: those with evidence ✓, the furthest ▶ until the run is done, a
    step passed over –."""
    at = max([STEPS.index(s) for s in seen], default=0)
    rows, row, used = [], [], 0
    for i, name in enumerate(STEPS):
        if i == at and state != 'done':
            segs = [Seg('▶ ', fg=RUN_LOOK[state][1], bold=True), Seg(name, fg=RUN_LOOK[state][1], bold=True)]
        elif i == 0 or name in seen:
            segs = [Seg('✓ ', fg='success'), Seg(name, dim=True)]
        elif i < at:
            segs = [Seg('– ', fg='subtle'), Seg(name, fg='subtle')]
        else:
            segs = [Seg('○ ', fg='subtle'), Seg(name, fg='subtle')]
        size = sum(cw(s.text) for s in segs)
        if row and used + 3 + size > width:
            rows.append(row)
            row, used = [], 0
        if row:
            row.append(Seg('   '))
            used += 3
        row += segs
        used += size
    return rows + [row]


def agent_rows(a, now, width, name=None):
    """An agent: its role, how long it runs or ran, and its last action or its report's first line."""
    glyph, color = AGENT_LOOK[a['state']]
    live = a['state'] in LIVE
    info = [Seg('  ⤷ ' if a['parent'] else '⤷ ', fg='subtle'), Seg(name or a['role'], fg=color, bold=live, flex=True),
            Seg(f'  {ago((now if live else a["last"]) - a["started"])}', dim=True)]
    if not live:
        info.append(Seg(f'  {glyph} {a["state"]} {ago(now - a["last"])} ago', fg=color))
    elif a['state'] == 'running' and now - a['last'] > dsv.STALE_AGENT_S:
        info.append(Seg(f'  ⚠ quiet {ago(now - a["last"])}', fg='warning', bold=True))
    rows = [info + [Seg('', fill=True), Seg('▸ log', fg='suggestion', hit=('log', a['id']))]]
    if a['state'] == 'waiting':
        text = 'waiting on its own background work'
    elif live:
        kind, text = a['action'] or ('tool', '')
        text = f'“{text}”' if kind == 'text' else text
    else:
        text = a['report']
    return rows + [[Seg('  ' + t, dim=True)] for t in wrap(text, width - 2, 2)]


def ticket_card(t, now, width, repo_url):
    glyph, color = LOOK[t['state']]
    gh = t['gh_url'] or (f'{repo_url}/issues/{t["gh"]}' if t['gh'] and repo_url else '')
    url = t['url'] or gh
    title = [Seg(glyph, fg=color, bold=True), Seg(' '),
             Seg(t['id'], bold=True, hit=('open', url) if url else None, link=url or None)]
    if t['gh'] and t['id'] != f'#{t["gh"]}':
        title += [Seg(' '), Seg(f'#{t["gh"]}', dim=True, hit=('open', gh) if gh else None, link=gh or None)]
    right = [Seg('after ' + ', '.join(t['waiting_on']), fg='subtle')] if t['waiting_on'] else \
        [Seg(t['state'], fg=color, bold=t['state'] != 'todo')]
    closed = t['state'] in ('merged', 'done')
    inner = [[Seg(x, dim=closed)] for x in wrap(t['title'], width - 6, 3)]
    # Nested agents only while they run; of a finished ticket's agents, just the last.
    shown = [a for a in t['agents'] if not a['parent'] or a['state'] in LIVE]
    for a in shown[-1:] if closed else shown:
        inner += [[]] + agent_rows(a, now, width - 6, a['desc'] if a['parent'] else None)
    return card(inner, width, color, title, right, pad=False)


def render(m, width):
    width = max(30, width)
    run, now = m['run'], m['now']
    lines = []
    look = None
    if run:
        pr = re.search(r'/pull/(\d+)', run['pr_url'])
        look = dsv.pr_look((m.get('prs') or {}).get(run['pr_url']), now) if pr else None
        head = [Seg(' ⚙ ', fg='claude', bold=True),
                Seg(f'spec {run["ref"]}' if run['ref'] else 'implement-spec', fg='claude', bold=True,
                    hit=('open', run['url']) if run['url'] else None, link=run['url'] or None)]
        if look:
            head += [Seg('  '), Seg(f' PR #{pr.group(1)} {look[0]} ', fg='ink', bg=look[1], bold=True,
                                    hit=('open', run['pr_url']), link=run['pr_url'])]
    else:
        head = [Seg(' ⚙ ', fg='claude', bold=True), Seg('implement-spec', fg='claude', bold=True)]
    lines.append(fit([*head, Seg('', fill=True), Seg('↻ loading… ' if m['loading'] else '↻ ', dim=True, hit=('refresh',))], width))
    lines += [x for x in [dsv.usage_line(m.get('usage'), width, now)] if x]
    if run:
        lines += [fit([Seg('   ' + t, bold=True)], width) for t in wrap(run['title'], width - 4, 2)]
    lines += [fit([Seg('   ◎ ' + m['following'], dim=True, flex=True)], width), blank(width)]
    top = len(lines)
    if not run:
        text = m['error'] or 'This session has no implement-spec run yet: /implement-spec <spec> starts one.'
        lines += [fit([Seg('   ' + t, fg='error' if m['error'] else None, dim=not m['error'])], width)
                  for t in wrap(text, width - 4)]
        return lines, {}, top

    inner_w = width - 6
    word, color = RUN_LOOK[run['state']]
    at = max([STEPS.index(s) for s in run['seen']], default=0)
    running = sum(a['state'] in LIVE for a in run['agents'])
    inner = [[chip(word, color), Seg(f'  {STEPS[at]}', bold=True),
              Seg(f' · {running} agent{"s" * (running != 1)} running' if running else '', dim=True, flex=True)], []]
    question = question_of(run['says']) if run['state'] == 'waiting' else ''
    if question:
        inner += [[Seg(t, fg='warning', bold=True)] for t in wrap('▲ ' + question, inner_w, 4)] + [[]]
    inner += [[Seg(t)] for t in wrap(re.sub(r'[*`]', '', run['says']), inner_w, 5)]
    if m['error']:
        inner += [[], [Seg(m['error'], fg='error', flex=True)]]
    lines += card(inner, width, color, [Seg('run', fg=color, bold=True)],
                  [Seg(f'updated {ago(now - run["last"])} ago', fg='subtle')] if run['last'] else None)
    lines += [blank(width), *card(step_row(run['seen'], run['state'], inner_w), width, 'subtle', [Seg('steps', bold=True)]),
              blank(width)]

    tickets = run['tickets']
    inner = []
    if tickets:
        landed = sum(is_landed(t, tickets) for t in tickets)
        text = f'  {landed}/{len(tickets)} {"merged" if len(tickets) > 1 else "built"}'
        inner += [[Seg(bar(landed, len(tickets), max(4, inner_w - cw(text))), fg=color), Seg(text, bold=True)], []]
    if look:
        inner.append([Seg('PR      ', fg='subtle'),
                      Seg(f'#{pr.group(1)}', fg='suggestion', bold=True, hit=('open', run['pr_url']), link=run['pr_url']),
                      Seg('  '), chip(look[0].upper(), look[1]),
                      *([Seg(f'  {look[2]} ago', fg='subtle')] if look[2] else [])])
    if run['branch']:
        inner.append([Seg('branch  ', fg='subtle'), Seg(run['branch'], dim=True, flex=True)])
    if inner:
        lines += [*card(inner, width, 'subtle', [Seg('progress', bold=True)]), blank(width)]

    if tickets:
        lines.append(fit([Seg(' TICKETS', fg='subtle', bold=True), Seg(f'  {len(tickets)}', dim=True)], width))
        for t in tickets:
            lines += ticket_card(t, now, width, run['repo_url'])
    elif not m['loading']:
        lines.append(fit([Seg('   No tickets read yet.', dim=True)], width))
    others = [a for a in run['others'] if not a['parent'] or a['state'] in LIVE]
    if others:
        lines += [blank(width), fit([Seg(' OTHER AGENTS', fg='subtle', bold=True), Seg(f'  {len(others)}', dim=True)], width)]
        for a in others:
            glyph, color = AGENT_LOOK[a['state']]
            lines += card(agent_rows(a, now, inner_w), width, color if a['state'] != 'done' else 'subtle',
                          [Seg(glyph, fg=color, bold=True), Seg(' '), Seg(cut_desc(a['desc'], width), bold=True)], pad=False)
    return lines, {}, top


def cut_desc(text, width):
    return dsv.cut(text, max(8, width - 10))


# ── the app ─────────────────────────────────────────────────────────────────

def session_record(pid, configs=None):
    """(`<config>/sessions/<pid>.json`, its config folder) for the Claude session a process runs, else (None, None)."""
    config = dsv.account_config(pid, configs=configs) if pid else None
    j = dsv.read_json(os.path.join(config, 'sessions', f'{pid}.json')) if config else None
    return (j, config) if isinstance(j, dict) and j.get('sessionId') else (None, None)


def transcript_of(session_id, config):
    """A session's transcript, whichever project folder holds it: a session can move between worktrees."""
    found = glob.glob(os.path.join(config, 'projects', '*', f'{glob.escape(session_id)}.jsonl'))
    return max(found, key=os.path.getmtime) if found else None


class App(dsv.App):
    TITLE = 'implement-spec'

    def __init__(self, block, session, transcript=None):
        super().__init__(block, session, [])
        self.fixed = transcript
        self.transcript, self.config, self.record = transcript, None, None
        self.run = Run()
        self.remote, self.remote_of = '', None  # the repo's origin, and the repo it was read for
        if transcript:
            self.config = transcript.split('/projects/')[0]
        self.model.update(run=None, following='starting…')

    def follow(self):
        if self.fixed:
            sid = os.path.basename(self.fixed)[:-len('.jsonl')]
            records = (dsv.read_json(p) for p in glob.glob(os.path.join(self.config, 'sessions', '*.json')))
            record, config, cwd = next((r for r in records if isinstance(r, dict) and r.get('sessionId') == sid), None), self.config, None
        else:
            super().follow()
            record, config = session_record(self.pane_pid)
            cwd = self.cwd
        transcript = self.fixed or (transcript_of(record['sessionId'], config) if record else None)
        cwd = (record or {}).get('cwd') or cwd or self.cwd
        common = dsv.common_dir_of(cwd)
        if common and common != self.remote_of:
            self.remote_of = common
            try:
                self.remote = dsv.run(['git', 'remote', 'get-url', 'origin'], cwd=cwd, timeout=10).strip()
            except RuntimeError:
                self.remote = ''
        with self.lock:
            self.record, self.common = record, common or self.common
            if record or self.fixed:  # a session that ended stays on show until another starts in the pane
                self.transcript, self.config = transcript, config

    def tick(self):
        now = time.time()
        # The process's record says busy or idle, and changes more often than the pane is followed.
        record = self.record
        if record and self.config:
            fresh = dsv.read_json(os.path.join(self.config, 'sessions', f'{record.get("pid")}.json'))
            record = fresh if isinstance(fresh, dict) and fresh.get('sessionId') == record['sessionId'] else None
        run, shown = self.run, None
        if self.transcript:
            run.feed(self.transcript)
            if run.found:
                shown = self.shown(record, now)
        usage = dsv.merge_usage(dsv.read_usage(self.config), *(self.log_usages(now) if self.common else []))
        where = os.path.basename(dsv.repo_root(self.common)) if self.common else os.path.basename(self.cwd)
        name = (record or {}).get('name')
        with self.lock:
            m = self.model
            m.update(now=now, run=shown, usage=usage, picking=False, error=self.model['error'] if shown else None,
                     following=self.lost or ' · '.join(x for x in [
                         where, f'session {name}' if name else 'the followed session' if self.transcript
                         else 'no Claude session in the followed pane'] if x))
        if shown and shown['pr_url'] and dsv.pr_due(self.prs.get(shown['pr_url']), now):
            self.fetch_pr(shown['pr_url'])
        self.wake()

    def shown(self, record, now):
        run = self.run
        agents = read_agents(self.transcript, run, now)
        spec = run.issues.get(run.ref) or {}
        tickets = run.tickets()
        number = int(run.ref[1:]) if run.ref.startswith('#') else None
        if not tickets and number:  # a GitHub spec: its tickets come from the plan
            with self.lock:
                if self.model['spec'] != number:
                    self.model.update(spec=number, plan=None, error=None)
                    self.plan_for = None
                due = dsv.plan_due(self.plan_for == number, self.model['plan'], self.plan_failed, self.last_plan, now)
            if due and self.common:
                forced, self.plan_forced, self.plan_for = self.plan_forced, False, number
                self.fetch_plan(number, self.common, forced)
            tickets = plan_tickets(self.model['plan'])
        repo_url = dsv.github_url(self.remote) or ''
        rows, others = board(tickets, agents, run.merges)
        return {'ref': run.ref, 'title': spec.get('title') or (self.model['plan'] or {}).get('title') or ('' if run.ref else run.args),
                'url': spec.get('url') or (f'{repo_url}/issues/{number}' if number and repo_url else ''),
                'state': run_state(record, agents, run.seen, run.says), 'seen': set(run.seen), 'says': run.says,
                'last': max([run.last or 0, *(a['last'] for a in agents)]) or None, 'pr_url': run.pr_url,
                'branch': run.branch, 'repo_url': repo_url, 'tickets': rows, 'others': others, 'agents': agents}

    def render(self, model, width):
        return render(model, width)

    def hints(self, picking):
        return HINTS

    def open_spec(self):
        run = self.model['run'] or {}
        self.open_url(run.get('pr_url') or run.get('url'))

    def ask_log(self):
        """`l`: tail the one running agent's log, or ask which when several run."""
        live = [a for a in (self.model['run'] or {}).get('agents', []) if a['state'] in LIVE][:9]
        if not live:
            self.say('No agent is running')
        elif len(live) == 1:
            self.tail_log(live[0]['id'])
        else:
            self.log_choice = [a['id'] for a in live]
            self.status_line = ('tail which log? ' + ' · '.join(f'{i + 1} {a["desc"]}' for i, a in enumerate(live))
                                + ' · esc cancel', float('inf'))

    def tail_log(self, aid):
        a = next((a for a in (self.model['run'] or {}).get('agents', []) if a['id'] == aid), None)
        if not a:
            return
        try:
            dsv.run(dsv.tail_argv(a['log'], self.self_block), timeout=10)
            self.say(f'Tailing “{a["desc"]}” below')
        except RuntimeError as err:
            self.say(f'Could not tail “{a["desc"]}”: {err}')

    def on_key(self, key, height):
        # drive-spec-view's picker, run strip and go-to-run have no counterpart: the pane holds one session's run.
        if self.log_choice or key not in ('s', 'g', 'esc', 'left', 'right', 'tab', 'backtab'):
            super().on_key(key, height)


def main():
    ap = argparse.ArgumentParser(description="One Claude session's implement-spec run, for a Rex pane.")
    ap.add_argument('--block', help='the Rex block whose Claude session to follow')
    ap.add_argument('--session', default=os.environ.get('REX_SESSION'), help='the Rex session holding --block')
    ap.add_argument('--transcript', help="a session's transcript (.jsonl) to show, in place of following a block")
    args = ap.parse_args()
    if not args.block and not args.transcript:
        ap.error('pass --block or --transcript')
    App(args.block, args.session, args.transcript and os.path.abspath(args.transcript)).main()


if __name__ == '__main__':
    main()
