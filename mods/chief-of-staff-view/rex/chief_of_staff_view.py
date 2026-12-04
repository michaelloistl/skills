#!/usr/bin/env python3
"""chief-of-staff-view for Rex: the issues a Claude session works, as a tree, in a Rex split.

Follows one Rex block (--block, the pane it was split from), finds the Claude session running there, and
groups that session's subagents by the issue or PR each one's description names. Each issue shows its PRs
and, for a spec, its drive-spec run and slices, each with its GitHub state. ⏎ on a spec opens its run in
drive-spec-view's run view, in this pane. Read-only. Reads only this machine: the session's transcript
folder, drive-spec status files, and `gh api` for issue and PR state.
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

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', '..', 'drive-spec-view', 'rex'))
import drive_spec_view as dsv  # noqa: E402
from drive_spec_view import Seg, ago, bar, blank, card, fit, hit_at, paint, parse_time  # noqa: E402

TICK_S = 2
FOLLOW_S = 5
GH_S = 60
GH_RETRY_S = 10 * 60
QUIET_S = 5 * 60
PROJECTS = os.path.expanduser('~/.claude/projects')
SESSIONS = os.path.expanduser('~/.claude/sessions')

REF = re.compile(r'(?:#|\bPR\s*#?|\bspec\s*#?|\bissue\s*#?)(\d+)\b', re.I)
CLOSES = re.compile(r'\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)', re.I)
ACTIVE = ('running', 'waiting')

# ── data ────────────────────────────────────────────────────────────────────


def transcript_of(session_id, cwd):
    """A session's transcript: `~/.claude/projects/<cwd, / and . as ->/<id>.jsonl`."""
    return os.path.join(PROJECTS, re.sub(r'[/.]', '-', cwd), f'{session_id}.jsonl')


def session_of_pid(pid, sessions_dir=SESSIONS):
    """The Claude session a process runs, as (session id, cwd), from Claude Code's `sessions/<pid>.json`."""
    try:
        with open(os.path.join(sessions_dir, f'{pid}.json')) as f:
            j = json.load(f)
    except (OSError, ValueError):
        return None
    return (j['sessionId'], j['cwd']) if j.get('sessionId') and j.get('cwd') else None


def cwd_of(transcript):
    """The folder a transcript's session ran in: the first `cwd` it records."""
    try:
        with open(transcript) as f:
            for _, line in zip(range(50), f):
                try:
                    cwd = json.loads(line).get('cwd')
                except (ValueError, AttributeError):
                    continue
                if cwd:
                    return cwd
    except OSError:
        pass
    return None


def first_time(path):
    """When a transcript starts: its first timestamp, else the file's mtime."""
    with open(path) as f:
        for _, line in zip(range(20), f):
            try:
                t = parse_time(json.loads(line).get('timestamp') or '')
            except (ValueError, AttributeError):
                continue
            if t:
                return t
    return os.path.getmtime(path)


def read_agents(transcript):
    """{agent id: agent} for each subagent in the session's `subagents/` folder: its description, parent, depth,
    whether it finished, when it started and last wrote, and its last action."""
    d = os.path.join(transcript[:-len('.jsonl')], 'subagents')
    out = {}
    for meta in glob.glob(os.path.join(d, 'agent-*.meta.json')):
        log = meta[:-len('.meta.json')] + '.jsonl'
        aid = os.path.basename(log)[len('agent-'):-len('.jsonl')]
        try:
            with open(meta) as f:
                m = json.load(f)
            last = os.path.getmtime(log)
            action = dsv.last_action(dsv.tail_lines(log, 60_000))
            started = first_time(log)
        except (OSError, ValueError):
            continue
        out[aid] = {'id': aid, 'desc': m.get('description') or '?', 'parent': m.get('parentAgentId'),
                    'depth': m.get('spawnDepth') or 1, 'finished': bool(m.get('finished')),
                    'started': started, 'last': last, 'action': action}
    return out


def refs_of(agent, agents):
    """The issue and PR numbers an agent's description names, else its nearest parent's."""
    seen = set()
    while agent and agent['id'] not in seen:
        seen.add(agent['id'])
        nums = [int(n) for n in REF.findall(agent['desc'])]
        if nums:
            return nums
        agent = agents.get(agent['parent'])
    return []


def parse_gh(j, subs=()):
    """An issue or PR from `gh api repos/<repo>/issues/<n>`: kind, state (open, draft, merged, closed), the issues
    a PR's body closes, and an issue's sub-issues."""
    pr = j.get('pull_request')
    state = 'merged' if pr and pr.get('merged_at') else j.get('state') or '?'
    if pr and state == 'open' and j.get('draft'):
        state = 'draft'
    return {'n': j['number'], 'title': j.get('title') or '', 'kind': 'pr' if pr else 'issue', 'state': state,
            'closes': [int(x) for x in CLOSES.findall(j.get('body') or '')] if pr else [],
            'subs': [{'n': x['number'], 'state': x.get('state') or '?', 'title': x.get('title') or ''} for x in subs],
            'url': j.get('html_url')}


def gh_due(entry, now):
    """Whether to read an issue or PR again: never once merged or closed, else every minute, or 10 after a failure."""
    if not entry:
        return True
    g = entry.get('gh')
    if g and g['state'] in ('merged', 'closed') and all(s['state'] == 'closed' for s in g['subs']):
        return False
    return now - entry['at'] > (GH_RETRY_S if entry.get('failed') else GH_S)


def build_items(agents, gh, runs, session_id, now):
    """One item per issue the session's agents name, newest activity first.

    A PR whose body closes an issue joins that issue. Agents naming no number go to one `other` item. An item's
    `phase` is `working` while an agent or its drive-spec run runs, `yours` while it waits on the user (a run's
    question, an open PR, or an open issue nothing works on), else `done`.
    """
    home = {n: g['closes'][0] for n, g in gh.items() if g and g['kind'] == 'pr' and g['closes']}
    items = {}
    for a in agents.values():
        nums = refs_of(a, agents)
        key = home.get(nums[0], nums[0]) if nums else 'other'
        it = items.setdefault(key, {'key': key, 'agents': [], 'refs': set()})
        it['agents'].append(a)
        it['refs'].update(nums)
    out = []
    for key, it in items.items():
        g = gh.get(key) if key != 'other' else None
        prs = [gh[n] for n in sorted(it['refs'] | {n for n, k in home.items() if k == key})
               if gh.get(n) and gh[n]['kind'] == 'pr' and n != key]
        started = min(a['started'] for a in it['agents'])
        run = runs.get(key) if key != 'other' else None
        if run and run.get('session_id') != session_id and \
                (parse_time(run.get('updated_at') or '') or 0) < started - 3600:
            run = None  # an older run of the same spec, from before this session took it up
        agents_sorted = sorted(it['agents'], key=lambda a: a['started'])
        running = [a for a in agents_sorted if not a['finished']]
        run_live = bool(run) and run.get('state') in ACTIVE
        open_prs = [p for p in prs if p['state'] in ('open', 'draft')]
        if run and run.get('state') == 'waiting' and run.get('question'):
            phase, ask = 'yours', 'drive-spec asks: ' + ' '.join(run['question'].split())
        elif running or run_live:
            phase, ask = 'working', ''
        elif key == 'other':
            phase, ask = 'done', ''
        elif open_prs:
            phase, ask = 'yours', f'PR #{open_prs[0]["n"]} {open_prs[0]["state"]}: review and merge'
        elif g and g['state'] in ('open', 'draft'):
            phase, ask = 'yours', f'{"PR" if g["kind"] == "pr" else "issue"} open, nothing working on it'
        elif not g:
            phase, ask = 'working' if running else 'done', ''
        else:
            phase, ask = 'done', ''
        last = max([a['last'] for a in it['agents']] + [parse_time((run or {}).get('updated_at') or '') or 0])
        out.append({'key': key, 'gh': g, 'prs': prs, 'run': run, 'agents': agents_sorted, 'running': running,
                    'phase': phase, 'ask': ask, 'last': last})
    return sorted(out, key=lambda i: -i['last'])


def read_runs(common_dir):
    """drive-spec status files by spec, from `<git common dir>/drive-spec/status/`."""
    out = {}
    for n, path in dsv.status_files(common_dir).items():
        data = dsv.read_json(path)
        if isinstance(data, dict):
            out[n] = data
    return out


# ── look ────────────────────────────────────────────────────────────────────

PHASE = {'working': ('●', 'success'), 'yours': ('▲', 'warning'), 'done': ('✓', 'done')}
STATE_BG = {'open': 'success', 'draft': 'inactive', 'merged': 'merged'}


def state_chip(kind, state):
    """A state as an inverted chip: open green, draft grey, merged purple; closed blue for an issue, red for a PR."""
    color = STATE_BG.get(state) or ('done' if kind == 'issue' and state == 'closed' else 'error')
    return Seg(f' {state} ', fg='ink', bg=color, bold=True)


def kind_of(it):
    g = it['gh']
    if it['key'] == 'other':
        return 'OTHER'
    if g and g['kind'] == 'pr':
        return 'PR'
    return 'SPEC' if (g and g['subs']) or it['run'] else 'ISSUE'


def title_of(it):
    if it['key'] == 'other':
        return 'work naming no issue'
    return it['gh']['title'] if it['gh'] else it['agents'][0]['desc']


def action_text(a):
    return a['action'][1] if a.get('action') else ''


def running_lines(items, width, now):
    """RUNNING NOW: each running agent, or a live drive-spec run nothing in the session drives, with its last action."""
    rows = []
    for it in items:
        for a in it['running']:
            rows.append((it, a['desc'], a['started'], now - a['last'], action_text(a)))
        if not it['running'] and it['run'] and it['run'].get('state') in ACTIVE:
            r = it['run']
            updated = parse_time(r.get('updated_at') or '') or now
            rows.append((it, f'drive-spec · {r.get("step")} · {r.get("state")}', None, now - updated,
                         r.get('summary') or ''))
    out = [fit([Seg(' RUNNING NOW ', fg='ink', bg='success', bold=True), Seg(f'  {len(rows)}', dim=True)], width)]
    for it, desc, started, quiet, action in rows:
        label = f'#{it["key"]}' if it['key'] != 'other' else '·'
        out.append(fit([Seg('  ● ', fg='success'), Seg(f'{label:<7}', fg='success', bold=True),
                        Seg(desc, bold=True, flex=True), Seg('', fill=True),
                        Seg(f' quiet {ago(quiet)}' if quiet > QUIET_S else '', fg='error'),
                        Seg(f' {ago(now - started)}' if started else '', dim=True), Seg(' ')], width))
        out.append(fit([Seg('          ↳ ', fg='subtle'), Seg(action or '…', dim=True, flex=True)], width))
    return out + [blank(width)]


def tag(segs, hit):
    for s in segs:
        s.hit = s.hit or hit
    return segs


def tree_lines(items, width, now, selected):
    """ISSUES: each item, then its run, PRs and a spec's slices as branches. The selected item lists every slice and
    its agents; the others show the first and last slice."""
    out = [fit([Seg(' ISSUES ', fg='ink', bg='white', bold=True), Seg(f'  {len(items)}', dim=True)], width)]
    spans = {}
    for i, it in enumerate(items):
        out.append(blank(width))
        top = len(out)
        hit = ('row', i)
        sel = i == selected
        glyph, color = PHASE[it['phase']]
        kind, g = kind_of(it), it['gh']
        head = [Seg(' ▶ ' if sel else '   ', fg='white', bold=True), Seg(f'{glyph} ', fg=color),
                Seg(f'{kind:<6}', fg='subtle', bold=True)]
        if kind != 'OTHER':
            head.append(Seg(f'#{it["key"]} ', fg=color, bold=True, link=(g or {}).get('url')))
        head += [Seg(title_of(it), bold=True, flex=True), Seg('', fill=True)]
        if g:
            head += [Seg(' '), state_chip('pr' if kind == 'PR' else 'issue', g['state'])]
        head.append(Seg(f' {ago(now - it["last"]):>5} ', dim=True))
        out.append(tag(fit(head, width), hit))
        if it['ask']:
            out.append(tag(fit([Seg('         ▲ ', fg='warning'), Seg(it['ask'], fg='warning', flex=True)], width), hit))
        subs = (g or {}).get('subs') or []
        kids = ([('run', it['run'])] if it['run'] else []) + [('pr', p) for p in it['prs']] + \
            [('slice', s) for s in subs]
        hide = set()
        slice_at = [k for k, (c, _) in enumerate(kids) if c == 'slice']
        if not sel and len(slice_at) > 3:
            hide = set(slice_at[1:-1])
        for k, (ckind, c) in enumerate(kids):
            if k in hide:
                if k == slice_at[1]:
                    out.append(tag(fit([Seg('         │ ', fg='subtle'),
                                        Seg(f'… {len(hide)} more slices', dim=True)], width), hit))
                continue
            branch = Seg('         └ ' if k == len(kids) - 1 else '         ├ ', fg='subtle')
            if ckind == 'run':
                done = sum(s['state'] == 'closed' for s in subs)
                row = [branch, Seg('⚙ drive-spec ', fg='claude', bold=True),
                       Seg(f'{c.get("state")} · {c.get("step")}', bold=True)]
                if subs:
                    row.append(Seg(f'   {bar(done, len(subs), 12)} {done}/{len(subs)} slices', fg='subtle'))
                row += [Seg('', fill=True), Seg(' ⏎ run ', fg='ink', bg='claude', bold=True) if sel else Seg('')]
            elif ckind == 'pr':
                row = [branch, Seg('PR    ', fg='subtle', bold=True), Seg(f'#{c["n"]} ', bold=True, link=c.get('url')),
                       Seg(c['title'], flex=True), Seg('', fill=True), Seg(' '), state_chip('pr', c['state'])]
            else:
                closed = c['state'] == 'closed'
                row = [branch, Seg('slice ', fg='subtle'), Seg('✓ ' if closed else '○ ', fg='success' if closed else 'subtle'),
                       Seg(f'#{c["n"]} ', bold=True), Seg(c['title'], dim=closed, flex=True), Seg('', fill=True),
                       Seg(' '), state_chip('issue', c['state'])]
            out.append(tag(fit(row, width), hit))
        if sel and it['agents']:
            inner = []
            for a in it['agents']:
                when = time.strftime('%H:%M', time.localtime(a['started']))
                mark = Seg('● ', fg='success') if not a['finished'] else Seg('✓ ', fg='subtle')
                inner.append([Seg(when + ' ', dim=True), Seg('  ' * (a['depth'] - 1)), mark,
                              Seg(a['desc'], bold=not a['finished'], flex=True), Seg('', fill=True),
                              Seg(f' {ago(a["last"] - a["started"])}', dim=True)])
            for line in card(inner, width - 9, 'subtle', [Seg('agents', fg='subtle', bold=True)], pad=False):
                out.append(tag([Seg('         ')] + line, hit))
        spans[i] = (top, len(out) - 1)
    return out, spans


def render(items, width, now, selected, header):
    """The whole list view: header and RUNNING NOW stay put; the ISSUES tree scrolls. Returns (lines, spans, head)."""
    width = max(40, width)
    working = sum(i['phase'] == 'working' for i in items)
    yours = sum(i['phase'] == 'yours' for i in items)
    lines = [fit([Seg(' ✱ chief of staff', fg='claude', bold=True), Seg(f'  {header}', dim=True, flex=True),
                  Seg('', fill=True), Seg(f'{working} working  ', fg='success'), Seg(f'{yours} yours  ', fg='warning'),
                  Seg(f'{len(items) - working - yours} done ', fg='done')], width), blank(width)]
    lines += running_lines(items, width, now)
    head = len(lines)
    tree, spans = tree_lines(items, width, now, selected)
    return lines + tree, {i: (a + head, b + head) for i, (a, b) in spans.items()}, head


# ── the app ─────────────────────────────────────────────────────────────────

LIST_HINTS = '↑↓ select · ⏎ open run or issue · o open on GitHub · r refresh · q quit'
RUN_HINTS = 'esc back · ←→ switch run · ⏎ open PR · click a # to open it · q quit'


class App:
    def __init__(self, block, session, transcript):
        self.block, self.rex_session = block, session
        self.transcript, self.session_id, self.cwd = transcript, None, os.getcwd()
        if transcript:
            self.session_id = os.path.basename(transcript)[:-len('.jsonl')]
            self.cwd = cwd_of(transcript) or self.cwd
        self.common, self.repo = '', None
        self.lock = threading.Lock()
        self.wake_r, self.wake_w = os.pipe()
        self.items, self.gh, self.runs = [], {}, {}
        self.gh_loading = False
        self.selected, self.scroll, self.follow_selection = 0, 0, False
        self.lines, self.spans, self.head = [], {}, 0
        self.status_line, self.lost = ('', 0.0), ''
        self.run_view = None  # a drive_spec_view App while a spec's run is open

    def wake(self):
        os.write(self.wake_w, b'.')

    def say(self, text):
        self.status_line = (text, time.time() + 6)
        self.wake()

    def follow(self):
        """The Claude session in the followed pane, through its foreground process."""
        if not self.block:
            return
        try:
            process = dsv.rex_call('block.method', {'block_id': self.block, 'method': 'process'},
                                   self.rex_session or self.block)
        except (RuntimeError, ValueError) as err:
            self.lost = f'lost the followed pane: {err}'
            return
        fg = process.get('foreground') or {}
        found = session_of_pid(fg.get('pid')) if fg.get('pid') else None
        if not found:
            self.lost = 'no Claude session in the followed pane'
            return
        sid, cwd = found
        self.lost = ''
        if sid != self.session_id:
            with self.lock:
                self.session_id, self.cwd = sid, cwd
                self.transcript = transcript_of(sid, cwd)
                self.common, self.repo, self.selected, self.scroll = '', None, 0, 0

    def fetch_gh(self, nums):
        """Reads each due number's issue or PR, and a PR's closed issue, with gh; off the tick thread."""
        if self.gh_loading or not nums:
            return
        self.gh_loading = True

        def work():
            try:
                if not self.repo:
                    self.repo = dsv.run(['gh', 'repo', 'view', '--json', 'nameWithOwner', '-q', '.nameWithOwner'],
                                        cwd=self.cwd, timeout=30).strip()
                todo = list(nums)
                while todo:
                    n = todo.pop(0)
                    g, failed = None, False
                    try:
                        j = json.loads(dsv.run(['gh', 'api', f'repos/{self.repo}/issues/{n}'], timeout=30))
                        subs = []
                        if not j.get('pull_request') and (j.get('sub_issues_summary') or {}).get('total'):
                            subs = json.loads(dsv.run(['gh', 'api', f'repos/{self.repo}/issues/{n}/sub_issues'],
                                                      timeout=30))
                        g = parse_gh(j, subs)
                    except (RuntimeError, ValueError, KeyError):
                        failed = True
                    with self.lock:
                        old = (self.gh.get(n) or {}).get('gh')
                        self.gh[n] = {'gh': g or old, 'at': time.time(), 'failed': failed}
                    for c in (g or {}).get('closes', []):
                        if c not in self.gh and c not in todo:
                            todo.append(c)
            except RuntimeError as err:
                self.say(f'gh: {err}')
            finally:
                self.gh_loading = False
                self.wake()

        threading.Thread(target=work, daemon=True).start()

    def tick(self):
        now = time.time()
        transcript = self.transcript
        agents = read_agents(transcript) if transcript and os.path.exists(transcript) else {}
        if not self.common:
            self.common = dsv.common_dir_of(self.cwd)
        runs = read_runs(self.common) if self.common else {}
        with self.lock:
            gh = {n: e['gh'] for n, e in self.gh.items() if e['gh']}
            self.items = build_items(agents, gh, runs, self.session_id, now)
            self.runs = runs
            nums = {n for a in agents.values() for n in refs_of(a, agents)}
            due = [n for n in sorted(nums) if gh_due(self.gh.get(n), now)]
        self.fetch_gh(due)
        view = self.run_view
        if view:
            view.tick()
            with view.lock:
                view.model['following'] = f'{os.path.basename(self.cwd)} · opened from chief of staff (esc back)'
        self.wake()

    def refresh(self):
        """r: every issue and PR again, merged and closed ones too."""
        with self.lock:
            nums = sorted(self.gh)
        self.fetch_gh(nums)

    # ── actions

    def current(self):
        return self.items[self.selected] if 0 <= self.selected < len(self.items) else None

    def open_url(self, url):
        if url:
            subprocess.Popen(['open', url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.say(f'Opened {url}')

    def github(self, it):
        if it and it['key'] != 'other' and self.repo:
            self.open_url((it['gh'] or {}).get('url') or f'https://github.com/{self.repo}/issues/{it["key"]}')

    def open_item(self):
        """⏎: a spec's drive-spec run in this pane, else the issue or PR on GitHub."""
        it = self.current()
        if not it:
            return
        if not it['run']:
            return self.github(it)
        view = dsv.App(None, None, [self.cwd])
        view.cwd, view.common, view.chosen = self.cwd, self.common, it['key']
        view.wake = self.wake
        view.tick()
        self.run_view, self.scroll = view, 0

    def move(self, step):
        if self.items:
            self.selected = max(0, min(len(self.items) - 1, self.selected + step))
            self.follow_selection = True

    def on_key(self, key, height):
        if key in ('q', '\x03'):
            raise SystemExit
        if self.run_view:
            if key == 'esc':
                self.run_view, self.scroll = None, 0
            elif key in ('down', 'j', 'up', 'k', 'pgdn', 'pgup'):
                step = height // 2 if key in ('pgdn', 'pgup') else 3
                self.scroll += step if key in ('down', 'j', 'pgdn') else -step
            elif key in ('right', 'left', 'tab', 'backtab', 'enter', 'o', 'r', 'l', 'g'):
                self.run_view.on_key(key, height)
            return
        if key in ('down', 'j'):
            self.move(1)
        elif key in ('up', 'k'):
            self.move(-1)
        elif key in ('pgdn', 'pgup'):
            self.scroll += height // 2 if key == 'pgdn' else -(height // 2)
            self.follow_selection = False
        elif key == 'enter':
            self.open_item()
        elif key == 'o':
            self.github(self.current())
        elif key == 'r':
            self.refresh()

    def on_mouse(self, button, col, row):
        if button in (64, 65):
            self.scroll += -3 if button == 64 else 3
            self.follow_selection = False
            return
        if button != 0:
            return
        y = row if row < self.head else row + self.scroll
        if not 0 <= y < len(self.lines):
            return
        hit = hit_at(self.lines[y], col)
        if self.run_view:
            if hit:
                self.run_view.act(hit)
        elif hit and hit[0] == 'row':
            if hit[1] == self.selected:
                self.open_item()
            else:
                self.selected = hit[1]

    # ── drawing

    def header(self):
        if self.lost:
            return self.lost
        where = os.path.basename(self.cwd)
        return f'{where} · session {self.session_id[:8]}' if self.session_id else f'{where} · no session'

    def draw(self):
        try:
            cols, rows = os.get_terminal_size(sys.stdout.fileno())
        except OSError:
            cols, rows = shutil.get_terminal_size((100, 30))
        height = max(1, rows - 1)
        now = time.time()
        with self.lock:
            if self.run_view:
                with self.run_view.lock:
                    self.lines, _, self.head = dsv.render(self.run_view.model, cols)
                self.spans = {}
                text, until = self.run_view.status_line
                hints = text if text and now < until else RUN_HINTS
            else:
                self.selected = max(0, min(self.selected, len(self.items) - 1))
                self.lines, self.spans, self.head = render(self.items, cols, now, self.selected, self.header())
                hints = LIST_HINTS
        head = min(self.head, height - 1)
        rows_left = height - head
        span = self.spans.get(self.selected)
        if self.follow_selection and span:
            top, bottom = span[0] - head, span[1] - head
            if top < self.scroll:
                self.scroll = top
            elif bottom >= self.scroll + rows_left:
                self.scroll = min(top, bottom - rows_left + 1)
        self.scroll = max(0, min(self.scroll, max(0, len(self.lines) - head - rows_left)))
        view = self.lines[:head] + self.lines[head + self.scroll:head + self.scroll + rows_left]
        text, until = self.status_line
        if text and now < until:
            hints = text
        out = [f'\x1b[{i + 1};1H\x1b[2K' + (paint(view[i]) if i < len(view) else '') for i in range(height)]
        out.append(f'\x1b[{height + 1};1H\x1b[2K' + paint(fit([Seg(hints, dim=True, flex=True)], cols)))
        sys.stdout.write(''.join(out))
        sys.stdout.flush()
        return height

    def loop(self):
        last_follow = 0.0
        while True:
            try:
                if time.time() - last_follow > FOLLOW_S:
                    last_follow = time.time()
                    self.follow()
                self.tick()
            except Exception as err:  # keep the pane up through a bad read
                self.say(f'refresh failed: {err}')
            time.sleep(TICK_S)

    def main(self):
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        signal.signal(signal.SIGWINCH, lambda *_: self.wake())
        sys.stdout.write('\x1b]0;chief-of-staff\x07\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J')
        tty.setcbreak(fd)
        threading.Thread(target=self.loop, daemon=True).start()
        try:
            height = self.draw()
            while True:
                ready, _, _ = select.select([fd, self.wake_r], [], [], 1)
                if self.wake_r in ready:
                    os.read(self.wake_r, 4096)
                if fd in ready:
                    for ev in dsv.parse_input(os.read(fd, 4096).decode('utf-8', 'replace')):
                        if ev[0] == 'key':
                            self.on_key(ev[1], height)
                        else:
                            self.on_mouse(*ev[1:])
                height = self.draw()
        except SystemExit:
            pass
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            sys.stdout.write('\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l')
            sys.stdout.flush()


def main():
    ap = argparse.ArgumentParser(description='The issues a Claude session works, for a Rex pane.')
    ap.add_argument('--block', help='the Rex block whose Claude session to follow')
    ap.add_argument('--session', help="the block's Rex session, when it isn't this one")
    ap.add_argument('--transcript', help="a session's transcript (.jsonl) to show, in place of following a block")
    args = ap.parse_args()
    if not args.block and not args.transcript:
        ap.error('pass --block or --transcript')
    App(args.block, args.session, args.transcript).main()


if __name__ == '__main__':
    main()
