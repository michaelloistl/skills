#!/usr/bin/env python3
"""PROTOTYPE, throwaway: what should a Rex pane showing a chief-of-staff session's issues look like?

Three variants of one terminal pane, switched with ←→, all on real data: the session's subagents
(`<session>/subagents/*.meta.json` + transcripts) grouped by the issue or PR each one's description names,
with each issue's and PR's state from `gh api`.

    python3 mods/chief-of-staff-view/rex/prototype_cos_view.py [--session <jsonl>] [--variant A|B|C]

Default session: the newest transcript of the current folder's Claude project.
"""

import argparse
import glob
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
import tty

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'drive-spec-view', 'rex'))
import drive_spec_view as dsv  # noqa: E402
from drive_spec_view import (Seg, ago, blank, card, chip, cut, cw, fit, last_action, paint, parse_input,  # noqa: E402
                             hit_at, parse_time, tail_lines, wrap)

VARIANTS = [('E', 'Issue tree'), ('D', 'Running + Ledger, ⏎ drive-spec'), ('A', 'Board'), ('B', 'Ledger'), ('C', 'Now')]
REF = re.compile(r'(?:#|\bPR\s*#?|\bspec\s*#?|\bissue\s*#?)(\d{2,6})\b', re.I)
CLOSES = re.compile(r'\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)', re.I)


# ── data ────────────────────────────────────────────────────────────────────

def newest_session(cwd):
    d = os.path.join(os.path.expanduser('~/.claude/projects'), re.sub(r'[/.]', '-', cwd))
    files = glob.glob(os.path.join(d, '*.jsonl'))
    return max(files, key=os.path.getmtime) if files else None


def first_time(path):
    with open(path) as f:
        for _, line in zip(range(20), f):
            try:
                t = parse_time(json.loads(line).get('timestamp') or '')
            except ValueError:
                continue
            if t:
                return t
    return os.path.getmtime(path)


def read_agents(session):
    d = os.path.join(session[:-len('.jsonl')], 'subagents')
    out = {}
    for meta in glob.glob(os.path.join(d, '*.meta.json')):
        log = meta[:-len('.meta.json')] + '.jsonl'
        aid = os.path.basename(log)[len('agent-'):-len('.jsonl')]
        try:
            m = json.load(open(meta))
            last = os.path.getmtime(log)
            action = last_action(tail_lines(log, 60_000))
            started = first_time(log)
        except (OSError, ValueError):
            continue
        out[aid] = {'id': aid, 'desc': m.get('description') or '?', 'parent': m.get('parentAgentId'),
                    'depth': m.get('spawnDepth') or 1, 'finished': bool(m.get('finished')),
                    'started': started, 'last': last, 'action': action}
    return out


def refs_of(agent, agents):
    """The numbers an agent's description names, else its parent's."""
    seen = set()
    while agent and agent['id'] not in seen:
        seen.add(agent['id'])
        nums = [int(n) for n in REF.findall(agent['desc'])]
        if nums:
            return nums
        agent = agents.get(agent['parent'])
    return []


def gh_item(repo, n):
    r = subprocess.run(['gh', 'api', f'repos/{repo}/issues/{n}'], capture_output=True, text=True, timeout=30)
    if r.returncode:
        return None
    j = json.loads(r.stdout)
    pr = j.get('pull_request')
    state = 'merged' if pr and pr.get('merged_at') else j['state']
    if pr and state == 'open' and j.get('draft'):
        state = 'draft'
    subs = []
    if not pr and (j.get('sub_issues_summary') or {}).get('total'):
        r = subprocess.run(['gh', 'api', f'repos/{repo}/issues/{n}/sub_issues'], capture_output=True, text=True,
                           timeout=30)
        subs = [{'n': x['number'], 'state': x['state'], 'title': x['title']} for x in json.loads(r.stdout or '[]')]
    return {'n': n, 'title': j['title'], 'kind': 'pr' if pr else 'issue', 'state': state, 'subs': subs,
            'closes': [int(x) for x in CLOSES.findall(j.get('body') or '')],
            'labels': [l['name'] for l in j.get('labels') or []]}


def read_runs(cwd):
    """drive-spec status files by spec: a spec run keeps working after the subagent that started it returns."""
    r = subprocess.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], cwd=cwd,
                       capture_output=True, text=True)
    out = {}
    for path in glob.glob(os.path.join(r.stdout.strip(), 'drive-spec', 'status', 'spec-*.json')):
        try:
            out[int(re.search(r'spec-(\d+)', path).group(1))] = json.load(open(path))
        except (OSError, ValueError, AttributeError):
            pass
    return out


def build_items(agents, gh, now, runs=None):
    """One item per issue: its PRs, its agents, and a phase. A PR closing an issue joins it."""
    home = {}  # number -> item key
    for n, g in gh.items():
        if g and g['kind'] == 'pr' and g['closes']:
            home[n] = g['closes'][0]
    items = {}

    def item(key):
        if key not in items:
            g = gh.get(key) if isinstance(key, int) else None
            items[key] = {'key': key, 'gh': g, 'prs': [], 'agents': []}
        return items[key]

    for a in agents.values():
        nums = refs_of(a, agents)
        if not nums:
            item('other')['agents'].append(a)
            continue
        key = home.get(nums[0], nums[0])
        it = item(key)
        it['agents'].append(a)
        for n in nums:
            g = gh.get(n)
            if g and g['kind'] == 'pr' and n not in [p['n'] for p in it['prs']]:
                it['prs'].append(g)
    for it in items.values():
        g = it['gh']
        if g and g['kind'] == 'pr' and g not in it['prs']:
            it['prs'].insert(0, g)
        it['agents'].sort(key=lambda a: a['started'])
        running = [a for a in it['agents'] if not a['finished']]
        run = (runs or {}).get(it['key'])
        it['run'] = run if run and it['agents'] and run.get('updated_at', '') >= time.strftime(
            '%Y-%m-%dT%H:%M:%SZ', time.gmtime(min(x['started'] for x in it['agents']) - 3600)) else None
        if it['run'] and it['run'].get('state') in ('running', 'waiting') and not running:
            running = [{'id': 'run', 'desc': f'drive-spec · {it["run"].get("step")} · {it["run"].get("state")}',
                        'finished': False, 'depth': 1, 'started': it['agents'][-1]['started'],
                        'last': parse_time(it['run'].get('updated_at') or '') or now,
                        'action': ('text', it['run'].get('summary') or '')}]
            it['agents'] = it['agents'] + running
        it['running'] = running
        it['has_run'] = bool(it['run'])
        it['agents'].sort(key=lambda a: a['started'])
        it['last'] = max([a['last'] for a in it['agents']] or [0])
        it['first'] = min([a['started'] for a in it['agents']] or [now])
        open_prs = [p for p in it['prs'] if p['state'] in ('open', 'draft')]
        closed = g and g['state'] in ('closed', 'merged')
        if it['run'] and it['run'].get('state') == 'waiting' and it['run'].get('question'):
            it['phase'] = 'yours'
        elif running:
            it['phase'] = 'working'
        elif it['key'] == 'other':
            it['phase'] = 'done'
        elif closed and not open_prs:
            it['phase'] = 'done'
        else:
            it['phase'] = 'yours'
        if it['run'] and it['run'].get('state') == 'waiting' and it['run'].get('question'):
            it['ask'] = 'drive-spec asks: ' + it['run']['question']
        elif open_prs:
            it['ask'] = f'PR #{open_prs[0]["n"]} {open_prs[0]["state"]}: merge or answer review'
        elif g and g['state'] == 'open':
            it['ask'] = 'issue open, no agent working on it'
        else:
            it['ask'] = ''
    return sorted(items.values(), key=lambda i: -i['last'])


# ── look ────────────────────────────────────────────────────────────────────

PHASE = {'working': ('●', 'success', 'WORKING'), 'yours': ('▲', 'warning', 'YOUR MOVE'), 'done': ('✓', 'done', 'DONE')}
GH_COLOR = {'open': 'suggestion', 'draft': 'inactive', 'merged': 'merged', 'closed': 'error'}


def title_of(it):
    if it['key'] == 'other':
        return 'Other work (no issue named)'
    g = it['gh']
    return g['title'] if g else it['agents'][0]['desc']


def label_of(it):
    return 'misc' if it['key'] == 'other' else f'#{it["key"]}'


def pr_segs(it):
    out = []
    for p in it['prs']:
        if p['n'] == it['key']:
            continue
        out += [Seg(f'PR #{p["n"]} ', fg='subtle'), Seg(p['state'], fg=GH_COLOR.get(p['state'], 'inactive')), Seg('  ')]
    return out


def action_text(a):
    act = a['action']
    return act[1] if act else ''


def agent_dots(it):
    return [Seg('●' if not a['finished'] else '✓', fg='success' if not a['finished'] else 'subtle') for a in it['agents']]


# A: kanban board, three columns
def variant_a(items, width, now):
    cols = [('working', []), ('yours', []), ('done', [])]
    for it in items:
        dict(cols)[it['phase']].append(it)
    n = len(cols)
    cwid = max(20, (width - (n - 1)) // n)
    columns = []
    for phase, its in cols:
        glyph, color, name = PHASE[phase]
        lines = [fit([Seg(f' {glyph} {name} ', fg='ink', bg=color, bold=True), Seg(f' {len(its)}', dim=True)], cwid),
                 blank(cwid)]
        for it in its:
            inner = [[Seg(t, bold=True)] for t in wrap(title_of(it), cwid - 6, 2)]
            if pr_segs(it):
                inner.append(pr_segs(it))
            if phase == 'working':
                for a in it['running']:
                    inner.append([Seg('▸ ', fg='success'), Seg(a['desc'], flex=True)])
                    inner.append([Seg('  ' + action_text(a), dim=True, flex=True)])
            elif phase == 'yours' and it['ask']:
                inner.append([Seg(it['ask'], fg='warning', flex=True)])
            inner.append(agent_dots(it) + [Seg(f'  {ago(now - it["last"])} ago', dim=True)])
            lines += card(inner, cwid, color if phase != 'done' else 'subtle', [Seg(label_of(it), bold=True)],
                          pad=False)
        columns.append(lines)
    h = max(len(c) for c in columns)
    out = []
    for i in range(h):
        row = []
        for k, c in enumerate(columns):
            row += c[i] if i < len(c) else blank(cwid)
            if k < n - 1:
                row.append(Seg(' '))
        out.append(fit(row, width))
    return out


def rowhit(i, segs):
    for seg in segs:
        seg.hit = seg.hit or ('row', i)
    return segs


# B: ledger, one row per item, the selected one expanded into its agent timeline
def variant_b(items, width, now, selected):
    out = [fit([Seg('   '), Seg('ISSUE ', fg='subtle', bold=True), Seg('TITLE', fg='subtle', bold=True), Seg('', fill=True),
                Seg('AGENTS        LAST ', fg='subtle', bold=True)], width)]
    for i, it in enumerate(items):
        glyph, color, _ = PHASE[it['phase']]
        sel = i == selected
        dots = agent_dots(it)[-12:]
        right = dots + [Seg(' ' * (14 - len(dots))), Seg(f'{ago(now - it["last"]):>4} ', dim=True)]
        out.append(rowhit(i, fit([Seg(' ▶ ' if sel else '   ', fg='white'), Seg(f'{glyph} ', fg=color),
                        Seg(f'{label_of(it):<6}', fg=color, bold=True),
                        Seg('⚙ ' if it.get('has_run') else '', fg='claude'), Seg(title_of(it), bold=sel, flex=True),
                        Seg('  '), *pr_segs(it)[:3], Seg('', fill=True), *right], width)))
        if sel:
            inner = []
            run = it.get('run')
            if run:
                landed = re.search(r'landed (\d+/\d+)', run.get('summary') or '')
                inner += [[Seg(' ⚙ drive-spec ', fg='ink', bg='claude', bold=True),
                           Seg(f'  {run.get("state")} · {run.get("step")}' + (f' · {landed.group(1)} landed' if landed else ''),
                               bold=True),
                           Seg('', fill=True), Seg(' ⏎ open run ', fg='ink', bg='white', bold=True)],
                          [Seg(run.get('summary') or '', dim=True, flex=True)], []]
            if it['ask'] and it['phase'] == 'yours':
                inner += [[Seg('▲ ', fg='warning'), Seg(it['ask'], fg='warning', flex=True)], []]
            for a in it['agents']:
                when = time.strftime('%H:%M', time.localtime(a['started']))
                mark = Seg('● ', fg='success') if not a['finished'] else Seg('✓ ', fg='subtle')
                inner.append([Seg(when + ' ', dim=True), Seg('  ' * (a['depth'] - 1)), mark,
                              Seg(a['desc'], bold=not a['finished']), Seg('', fill=True),
                              Seg(f' {ago(a["last"] - a["started"])}', dim=True)])
                if not a['finished']:
                    inner.append([Seg('        ' + '  ' * a['depth']), Seg(action_text(a), dim=True, flex=True)])
            out += card(inner, width - 4, 'white', [Seg(label_of(it), bold=True)], pad=False)
            out[-len(inner) - 2:] = [rowhit(i, [Seg('  ')] + l + [Seg('  ')]) for l in out[-len(inner) - 2:]]
    return out


# C: now, a live feed: what runs, what waits on you, what finished
def running_now(items, width, now):
    out = []
    running = [(it, a) for it in items for a in it['running']]
    out.append(fit([Seg(' RUNNING NOW ', fg='ink', bg='success', bold=True), Seg(f'  {len(running)} agents', dim=True)],
                   width))
    out.append(blank(width))
    for it, a in sorted(running, key=lambda x: x[1]['started']):
        quiet = now - a['last']
        out.append(fit([Seg('  ● ', fg='success'), Seg(f'{label_of(it):<6}', fg='success', bold=True),
                        Seg(a['desc'], bold=True, flex=True), Seg('', fill=True),
                        Seg(f'{ago(now - a["started"])} ', dim=True),
                        Seg(f'quiet {ago(quiet)}' if quiet > 300 else '', fg='error')], width))
        out.append(fit([Seg('         ↳ '), Seg(action_text(a) or '…', dim=True, flex=True)], width))
    out.append(blank(width))
    return out


def variant_c(items, width, now):
    out = running_now(items, width, now)
    yours = [it for it in items if it['phase'] == 'yours']
    out.append(fit([Seg(' YOUR MOVE ', fg='ink', bg='warning', bold=True), Seg(f'  {len(yours)}', dim=True)], width))
    out.append(blank(width))
    for it in yours:
        out.append(fit([Seg('  ▲ ', fg='warning'), Seg(f'{label_of(it):<6}', fg='warning', bold=True),
                        Seg(title_of(it), flex=True), Seg('', fill=True), Seg(f' {ago(now - it["last"])} ago', dim=True)],
                       width))
        out.append(fit([Seg('         → '), Seg(it['ask'] or 'check it', fg='warning', flex=True)], width))
    out.append(blank(width))
    done = [it for it in items if it['phase'] == 'done']
    out.append(fit([Seg(' DONE ', fg='ink', bg='done', bold=True), Seg(f'  {len(done)}', dim=True)], width))
    out.append(blank(width))
    row, used = [Seg('  ')], 2
    for it in done:
        t = f'✓ {label_of(it)} {cut(title_of(it), 28)}'
        if used + cw(t) + 3 > width:
            out.append(fit(row, width))
            row, used = [Seg('  ')], 2
        row += [Seg(t, fg='subtle'), Seg('   ')]
        used += cw(t) + 3
    out.append(fit(row, width))
    return out


# D: C's running-now on top of B's ledger; ⏎ opens a spec's drive-spec run in place
def variant_d(items, width, now, selected):
    out = running_now(items, width, now)
    out.append(fit([Seg(' ISSUES ', fg='ink', bg='white', bold=True), Seg(f'  {len(items)}', dim=True),
                    Seg('   ⏎ drive-spec run or issue', dim=True)], width))
    out.append(blank(width))
    return out + variant_b(items, width, now, selected)


# E: an issue tree: issue (or spec, or lone PR) → its PRs → a spec's slices, each with its state
def state_chip(kind, state):
    color = {'open': 'success', 'draft': 'inactive', 'merged': 'merged',
             'closed': 'done' if kind == 'issue' else 'error'}.get(state, 'inactive')
    return Seg(f' {state} ', fg='ink', bg=color, bold=True)


def variant_e(items, width, now, selected):
    out = running_now(items, width, now)
    out.append(fit([Seg(' ISSUES ', fg='ink', bg='white', bold=True), Seg(f'  {len(items)}', dim=True),
                    Seg('   ↑↓ select · ⏎ open drive-spec run or issue', dim=True)], width))
    for i, it in enumerate(items):
        out.append(blank(width))
        sel = i == selected
        glyph, color, _ = PHASE[it['phase']]
        g = it['gh']
        subs = (g or {}).get('subs') or []
        kind = 'MISC' if it['key'] == 'other' else 'PR' if g and g['kind'] == 'pr' else 'SPEC' if subs or it['run'] \
            else 'ISSUE'
        root = [Seg(' ▶ ' if sel else '   ', fg='white'), Seg(f'{glyph} ', fg=color),
                Seg(f'{kind:<5} ', fg='subtle', bold=True),
                Seg(f'#{it["key"]} ' if kind != 'MISC' else '', fg=color, bold=True),
                Seg(title_of(it) if kind != 'MISC' else 'work naming no issue', bold=True, flex=True), Seg('', fill=True)]
        if g:
            root.append(state_chip('pr' if kind == 'PR' else 'issue', g['state']))
        root.append(Seg(f' {ago(now - it["last"]):>5} ', dim=True))
        out.append(rowhit(i, fit(root, width)))
        if it['phase'] == 'yours' and it['ask']:
            out.append(rowhit(i, fit([Seg('        '), Seg('▲ ' + it['ask'], fg='warning', flex=True)], width)))
        children = [('pr', p) for p in it['prs'] if not g or p['n'] != g['n']] + [('slice', x) for x in subs]
        if it['run']:
            children.insert(0, ('run', it['run']))
        for k, (ckind, c) in enumerate(children):
            last = k == len(children) - 1
            branch = '        └ ' if last else '        ├ '
            if ckind == 'run':
                landed = re.search(r'landed (\d+)/(\d+)', c.get('summary') or '')
                done = sum(x['state'] == 'closed' for x in subs)
                total = len(subs) or (int(landed.group(2)) if landed else 0)
                row = [Seg(branch, fg='subtle'), Seg('⚙ drive-spec ', fg='claude', bold=True),
                       Seg(f'{c.get("state")} · {c.get("step")}', bold=True),
                       Seg(f'   {dsv.bar(done, total, 12)} {done}/{total} slices' if total else '', fg='subtle'),
                       Seg('', fill=True), Seg(' ⏎ run ', fg='ink', bg='claude', bold=True) if sel else Seg('')]
            elif ckind == 'pr':
                row = [Seg(branch, fg='subtle'), Seg('PR    ', fg='subtle', bold=True), Seg(f'#{c["n"]} ', bold=True),
                       Seg(c['title'], flex=True), Seg('', fill=True), state_chip('pr', c['state'])]
            else:
                if not sel and k > 1 and k < len(children) - 1:
                    continue  # collapsed: first and last slice only
                row = [Seg(branch, fg='subtle'), Seg('slice ', fg='subtle'),
                       Seg('✓ ' if c['state'] == 'closed' else '○ ', fg='success' if c['state'] == 'closed' else 'subtle'),
                       Seg(f'#{c["n"]} ', bold=True), Seg(c['title'], dim=c['state'] == 'closed', flex=True),
                       Seg('', fill=True), state_chip('issue', c['state'])]
            out.append(rowhit(i, fit(row, width)))
            if ckind == 'slice' and not sel and k == 1 and len(children) > 3:
                hidden = len(children) - 3
                out.append(rowhit(i, fit([Seg('        │ ', fg='subtle'), Seg(f'… {hidden} more slices', dim=True)],
                                         width)))
        if sel:
            inner = []
            for a in it['agents']:
                when = time.strftime('%H:%M', time.localtime(a['started']))
                mark = Seg('● ', fg='success') if not a['finished'] else Seg('✓ ', fg='subtle')
                inner.append([Seg(when + ' ', dim=True), Seg('  ' * (a['depth'] - 1)), mark,
                              Seg(a['desc'], bold=not a['finished'], flex=True), Seg('', fill=True),
                              Seg(f' {ago(a["last"] - a["started"])}', dim=True)])
            box = card(inner, width - 8, 'subtle', [Seg('agents', fg='subtle', bold=True)], pad=False)
            out += [rowhit(i, [Seg('        ')] + l) for l in box]
    return out


# ── app ─────────────────────────────────────────────────────────────────────

class App:
    def __init__(self, session, variant):
        self.session, self.v = session, variant
        self.cwd = None
        with open(session) as f:
            for _, line in zip(range(50), f):
                try:
                    self.cwd = json.loads(line).get('cwd') or self.cwd
                except ValueError:
                    pass
                if self.cwd:
                    break
        self.repo = None
        self.gh, self.agents, self.items, self.runs = {}, {}, [], {}
        self.selected, self.scroll, self.note = 0, 0, ''
        self.detail = None  # a drive_spec_view App showing one spec's run, while open
        self.detail_lines, self.detail_head = [], 0
        self.lock = threading.Lock()
        self.wake_r, self.wake_w = os.pipe()

    def fetch_gh(self):
        try:
            if not self.repo:
                self.repo = subprocess.run(['gh', 'repo', 'view', '--json', 'nameWithOwner', '-q', '.nameWithOwner'],
                                           cwd=self.cwd, capture_output=True, text=True, timeout=30).stdout.strip()
            nums = {n for a in self.agents.values() for n in refs_of(a, self.agents)}
            got = {n: gh_item(self.repo, n) for n in nums}
            for g in list(got.values()):  # a PR's closed issue joins too
                for n in (g or {}).get('closes', []):
                    if n not in got:
                        got[n] = gh_item(self.repo, n)
            with self.lock:
                self.gh = got
            self.note = ''
        except Exception as err:  # prototype: say it and carry on
            self.note = f'gh: {err}'
        os.write(self.wake_w, b'.')

    def tick(self):
        agents = read_agents(self.session)
        runs = read_runs(self.cwd) if self.cwd else {}
        with self.lock:
            self.agents = agents
            self.items = build_items(agents, self.gh, time.time(), runs)

    def open_detail(self):
        if not self.items:
            return
        it = self.items[self.selected]
        if it.get('has_run'):
            d = dsv.App(None, None, [self.cwd])
            d.cwd, d.common = self.cwd, dsv.common_dir_of(self.cwd)
            d.chosen = it['key']
            d.tick()
            self.detail, self.scroll = d, 0
        elif isinstance(it['key'], int) and self.repo:
            subprocess.Popen(['open', f'https://github.com/{self.repo}/issues/{it["key"]}'])

    def draw_detail(self, cols, rows):
        d = self.detail
        with d.lock:
            lines, _, head = dsv.render(d.model, cols)
        self.detail_lines, self.detail_head = lines, head
        height = rows - 1
        body = height - head
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - head - body)))
        view = lines[:head] + lines[head + self.scroll:head + self.scroll + body]
        text, until = d.status_line
        hint = text if text and time.time() < until else 'esc back to issues · ←→ switch run · ⏎ open PR · click a # · q quit'
        bar = fit([Seg(' ◀ issues ', fg='ink', bg='white', bold=True), Seg('  ' + hint, dim=True, flex=True)], cols)
        out = [f'\x1b[{i + 1};1H\x1b[2K' + (paint(view[i]) if i < len(view) else '') for i in range(height)]
        out.append(f'\x1b[{rows};1H\x1b[2K' + paint(bar))
        sys.stdout.write(''.join(out))
        sys.stdout.flush()

    def draw(self):
        cols, rows = shutil.get_terminal_size((100, 30))
        if self.detail:
            return self.draw_detail(cols, rows)
        now = time.time()
        key, name = VARIANTS[self.v]
        self.selected = max(0, min(self.selected, len(self.items) - 1))
        head = [fit([Seg(' ✱ chief of staff', fg='claude', bold=True),
                     Seg(f'  {os.path.basename(self.session)[:8]} · {self.repo or "…"}', dim=True),
                     Seg('', fill=True),
                     Seg(f'{sum(i["phase"] == "working" for i in self.items)} working  ', fg='success'),
                     Seg(f'{sum(i["phase"] == "yours" for i in self.items)} yours  ', fg='warning'),
                     Seg(f'{sum(i["phase"] == "done" for i in self.items)} done ', fg='done')], cols),
                blank(cols)]
        self.body_head = len(head)
        body = (variant_e(self.items, cols, now, self.selected) if key == 'E' else
                variant_d(self.items, cols, now, self.selected) if key == 'D' else
                variant_a(self.items, cols, now) if key == 'A' else
                variant_b(self.items, cols, now, self.selected) if key == 'B' else variant_c(self.items, cols, now))
        height = rows - 1 - len(head)
        self.scroll = max(0, min(self.scroll, max(0, len(body) - height)))
        self.body_lines = body
        view = head + body[self.scroll:self.scroll + height]
        bar = fit([Seg('', fill=True), Seg(' ◀ ', fg='ink', bg='white'),
                   Seg(f' PROTOTYPE {key} · {name} ', fg='white', bg='merged', bold=True), Seg(' ▶ ', fg='ink', bg='white'),
                   Seg(f'   {self.note or "←→ variant · ↑↓ select/scroll · r refresh · q quit"}', dim=True),
                   Seg('', fill=True)], cols)
        out = [f'\x1b[{i + 1};1H\x1b[2K' + (paint(view[i]) if i < len(view) else '') for i in range(rows - 1)]
        out.append(f'\x1b[{rows};1H\x1b[2K' + paint(bar))
        sys.stdout.write(''.join(out))
        sys.stdout.flush()

    def main(self):
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        signal.signal(signal.SIGWINCH, lambda *_: os.write(self.wake_w, b'.'))
        sys.stdout.write('\x1b]0;chief-of-staff\x07\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J')
        tty.setcbreak(fd)
        last_gh = 0.0
        try:
            while True:
                if time.time() - last_gh > 60:
                    last_gh = time.time()
                    threading.Thread(target=self.fetch_gh, daemon=True).start()
                self.tick()
                if self.detail:
                    self.detail.tick()
                self.draw()
                ready, _, _ = select.select([fd, self.wake_r], [], [], 2)
                if self.wake_r in ready:
                    os.read(self.wake_r, 1024)
                if fd in ready:
                    for ev in parse_input(os.read(fd, 1024).decode('utf-8', 'replace')):
                        if ev[0] == 'mouse':
                            if ev[1] in (64, 65):
                                self.scroll += -3 if ev[1] == 64 else 3
                            elif ev[1] == 0 and not self.detail and getattr(self, 'body_lines', None):
                                y = ev[3] - self.body_head + self.scroll
                                if ev[3] >= self.body_head and 0 <= y < len(self.body_lines):
                                    hit = hit_at(self.body_lines[y], ev[2])
                                    if hit and hit[0] == 'row':
                                        if hit[1] == self.selected:
                                            self.open_detail()
                                        else:
                                            self.selected = hit[1]
                            elif ev[1] == 0 and self.detail:
                                y = ev[3] if ev[3] < self.detail_head else ev[3] + self.scroll
                                if 0 <= y < len(self.detail_lines):
                                    hit = hit_at(self.detail_lines[y], ev[2])
                                    if hit:
                                        self.detail.act(hit)
                            continue
                        k = ev[1]
                        if k in ('q', '\x03'):
                            return
                        if self.detail:
                            if k == 'esc':
                                self.detail, self.scroll = None, 0
                            elif k in ('down', 'j', 'up', 'k'):
                                self.scroll += 3 if k in ('down', 'j') else -3
                            elif k in ('right', 'left', 'tab', 'backtab', 'enter', 'o', 'r'):
                                self.detail.on_key(k, 20)
                            continue
                        if k == 'enter' and VARIANTS[self.v][0] in ('D', 'B', 'E'):
                            self.open_detail()
                            continue
                        if k in ('right', 'left'):
                            self.v = (self.v + (1 if k == 'right' else -1)) % len(VARIANTS)
                            self.scroll = 0
                        elif k in ('down', 'j', 'up', 'k'):
                            step = 1 if k in ('down', 'j') else -1
                            if VARIANTS[self.v][0] in ('B', 'D', 'E'):
                                self.selected += step
                            else:
                                self.scroll += step * 3
                        elif k == 'r':
                            last_gh = 0.0
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            sys.stdout.write('\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l')
            sys.stdout.flush()


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--session', help='the session transcript (.jsonl); default the newest for this folder')
    ap.add_argument('--variant', default='E', choices=[k for k, _ in VARIANTS])
    ap.add_argument('--dump', action='store_true', help='print every variant once, plain, and exit')
    args = ap.parse_args()
    session = args.session or newest_session(os.getcwd())
    if not session:
        sys.exit('no Claude session for this folder: pass --session')
    app = App(session, [k for k, _ in VARIANTS].index(args.variant))
    if args.dump:
        from drive_spec_view import plain
        app.tick()
        app.fetch_gh()
        app.tick()
        for k, name in VARIANTS:
            print(f'===== {k} · {name}')
            body = (variant_e(app.items, 110, time.time(), 0) if k == 'E' else
                    variant_d(app.items, 110, time.time(), 0) if k == 'D' else
                    variant_a(app.items, 110, time.time()) if k == 'A' else
                    variant_b(app.items, 110, time.time(), 0) if k == 'B' else variant_c(app.items, 110, time.time()))
            print('\n'.join(plain(l).rstrip() for l in body))
        sys.exit()
    app.main()
