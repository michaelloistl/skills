#!/usr/bin/env python3
"""drive-spec-view for Rex: one drive-spec run as a terminal program in a Rex split.

Follows one Rex block (--block, the pane it was split from) and shows the run that
pane drives: its step, state, question, and each slice with the agent building it.
Read-only. Reads only this machine: the run's status file, notes and agent logs,
`drive-spec plan --json` for the slices, `dispatch status --json` for the picker, and
`gh pr view` for the spec PR's state.
"""

import argparse
import base64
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
import unicodedata
from datetime import datetime

CLAUDE = os.path.expanduser('~/.claude')  # the default config folder; others are CLAUDE_CONFIG_DIRs like ~/.claude-on
STATUS_S = 2
FOLLOW_S = 5
DISPATCH_S = 10
PLAN_S = 60
PLAN_RETRY_S = 10 * 60  # after a failed plan, such as GitHub's rate limit
PLAN_REFUSED = 2  # `plan`'s exit code for a spec it refuses; the plan it prints says why
PLAN_TIMEOUT_S = 5 * 60  # a plan with no issue cache lists every issue in the repo: over a minute in a large one
STALE_AGENT_S = 5 * 60
STALE_RUN_S = 10 * 60
HOME = os.path.expanduser('~')
SKILL_DIRS = [os.path.join(HOME, '.claude-on', 'skills'), os.path.join(HOME, '.claude', 'skills'),
              os.path.join(HOME, '.agents', 'skills'), os.path.join(HOME, '.pi', 'agent', 'skills')]

STEPS = ['resolve', 'guard', 'worktree', 'preview', 'explore', 'build', 'review', 'confirm', 'cleanup',
         'review-pr', 'qa-pr']
ACTIVE = ('running', 'waiting')
UNSTARTED = 'not started'  # a spec the followed session is named for, before its run writes a status file

# ── data ────────────────────────────────────────────────────────────────────


def parse_time(s):
    try:
        return datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()
    except (AttributeError, ValueError):
        return None


def ago(seconds):
    s = max(0, int(seconds))
    if s < 60:
        return f'{s}s'
    m = s // 60
    if m < 60:
        return f'{m}m'
    h = m // 60
    return f'{h}h{m % 60:02d}m' if h < 24 else f'{h // 24}d'


def github_url(repo):
    """https://github.com/<owner>/<name> from a status file's `repo`, an ssh or https remote."""
    m = re.search(r'github\.com[:/]([^/]+)/([^/\s]+?)(?:\.git)?/?$', repo or '')
    return f'https://github.com/{m.group(1)}/{m.group(2)}' if m else None


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def status_files(common_dir):
    """{spec: path} for each status file in a repo's shared git dir."""
    d = os.path.join(common_dir, 'drive-spec', 'status')
    try:
        names = os.listdir(d)
    except OSError:
        return {}
    out = {}
    for name in names:
        m = re.fullmatch(r'spec-(\d+)\.json', name)
        if m:
            out[int(m.group(1))] = os.path.join(d, name)
    return out


def landed_of(notes_dir):
    """{slice: landed-at} from the notes' landed.jsonl."""
    out = {}
    try:
        with open(os.path.join(notes_dir, 'landed.jsonl')) as f:
            for line in f:
                try:
                    e = json.loads(line)
                    out[int(e['slice'])] = parse_time(e.get('at') or '')
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return out


def tail_lines(path, max_bytes=200_000):
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        data = f.read().decode('utf-8', 'replace')
    lines = data.splitlines()
    return lines[1:] if size > max_bytes else lines


def tool_summary(name, inp):
    """One line for a tool call: its name and the input that says most about it."""
    inp = inp if isinstance(inp, dict) else {}
    if name == 'Bash':
        arg = inp.get('description') or ''
        if not arg:
            arg = re.sub(r'^\s*cd\s+\S+\s*(?:;|&&)\s*', '', inp.get('command') or '')
            arg = re.sub(r'\S*/\.claude/worktrees/[^/\s]+/?', '', arg)
    elif name in ('Read', 'Edit', 'Write', 'MultiEdit', 'NotebookEdit'):
        arg = inp.get('file_path') or inp.get('notebook_path') or ''
        arg = re.sub(r'^.*?/\.claude/worktrees/[^/]+/', '', arg)
    elif name in ('Grep', 'Glob'):
        arg = inp.get('pattern') or ''
    elif name in ('Task', 'Agent'):
        arg = inp.get('description') or ''
    else:
        arg = next((v for v in inp.values() if isinstance(v, str)), '')
    arg = ' '.join(str(arg).split())
    return f'{name} {arg}'.strip()


def last_action(lines):
    """What an agent's stream-json log says it did last: ('tool', text), ('text', text), ('done', text) or None."""
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        if e.get('type') == 'result':
            return ('done', 'finished' if not e.get('is_error') else 'finished with an error')
        if e.get('type') != 'assistant':
            continue
        content = (e.get('message') or {}).get('content') or []
        for b in reversed(content if isinstance(content, list) else []):
            if not isinstance(b, dict):
                continue
            if b.get('type') == 'tool_use':
                return ('tool', tool_summary(b.get('name') or '?', b.get('input')))
            if b.get('type') == 'text' and b.get('text', '').strip():
                return ('text', ' '.join(b['text'].split()))
    return None


def agent_view(slice_n, entry, now, read_lines=tail_lines, mtime=os.path.getmtime):
    """An `agents` map entry as the board shows it."""
    entry = entry if isinstance(entry, dict) else {}
    log = entry.get('log')
    action, quiet = None, None
    if log:
        try:
            action = last_action(read_lines(log))
            quiet = now - mtime(log)
        except OSError:
            pass
    started = parse_time(entry.get('started_at') or '')
    role = entry.get('role') or 'implementer'
    queued = bool(entry.get('report')) or role == 'integrate' or entry.get('merged')
    return {
        'slice': slice_n, 'role': role, 'log': log, 'pid': entry.get('pid'),
        'elapsed': now - started if started else None, 'quiet': quiet, 'action': action,
        'queued': queued, 'restarts': entry.get('restarts') or 0, 'resumed': bool(entry.get('resumed')),
    }


def slice_state(s, agent, landed):
    """A slice's state on the board: plan state, refined by the run's agents map and landings."""
    labels = s.get('labels') or []
    if agent:
        if agent['queued']:
            return 'queued'
        return 'merging' if agent['role'] == 'merger' else 'building'
    if s.get('state') == 'closed':
        return 'landed'
    if 'agent:blocked' in labels:
        return 'halted'
    if s.get('state') == 'held':
        return 'held'
    if s.get('state') == 'open-pr':
        return 'open-pr'
    if s.get('state') == 'in-flight':
        return 'in-flight'
    return 'todo'


def plan_due(fetched, plan, failed, last, now):
    """Whether to read the plan again. A plan whose slices are all closed cannot change, so it is read once. A failed
    read waits longer."""
    if not fetched:
        return True
    slices = (plan or {}).get('slices') or []
    if not failed and slices and all(s.get('state') == 'closed' for s in slices):
        return False
    return now - last > (PLAN_RETRY_S if failed else PLAN_S)


def pr_due(entry, now):
    """Whether to read a PR's state again: never once merged or closed, else every minute, or 10 after a failed read."""
    if not entry:
        return True
    pr = entry.get('pr') or {}
    if pr.get('state') in ('MERGED', 'CLOSED'):
        return False
    return now - entry['at'] > (PLAN_RETRY_S if entry.get('failed') else PLAN_S)


def pr_look(pr, now):
    """A PR's state as (word, colour, ago): merged, closed, draft, approved, changes requested, or open."""
    if not pr:
        return None
    state = pr.get('state')
    if state == 'MERGED':
        at = parse_time(pr.get('mergedAt') or '')
        return 'merged', 'merged', ago(now - at) if at else None
    if state == 'CLOSED':
        at = parse_time(pr.get('closedAt') or '')
        return 'closed', 'error', ago(now - at) if at else None
    if pr.get('isDraft'):
        return 'draft', 'inactive', None
    review = pr.get('reviewDecision')
    if review == 'APPROVED':
        return 'approved', 'success', None
    if review == 'CHANGES_REQUESTED':
        return 'changes requested', 'warning', None
    return 'open', 'suggestion', None


def board_slices(plan, status, notes_dir, now, **io):
    """The slices in build order, each with its board state and agent; the agents map alone without a plan."""
    agents = (status or {}).get('agents') or {}
    agents = agents if isinstance(agents, dict) else {}
    views = {int(k): agent_view(int(k), v, now, **io) for k, v in agents.items() if str(k).isdigit()}
    landed = landed_of(notes_dir) if notes_dir else {}
    slices = (plan or {}).get('slices') or []
    closed = {s['number'] for s in slices if s.get('state') == 'closed'}
    out = []
    for s in slices:
        n = s['number']
        agent = views.pop(n, None)
        state = slice_state(s, agent, landed)
        waiting_on = [b for b in s.get('blockers') or [] if b not in closed]
        out.append({'number': n, 'title': s.get('title') or '', 'state': state, 'agent': agent,
                    'blockers': s.get('blockers') or [], 'waiting_on': waiting_on if state == 'todo' else [],
                    'pr': s.get('pr'), 'landed_at': landed.get(n)})
    for n, agent in sorted(views.items()):  # agents for slices the plan has not caught up with
        out.append({'number': n, 'title': '', 'state': slice_state({}, agent, landed), 'agent': agent,
                    'blockers': [], 'waiting_on': [], 'pr': None, 'landed_at': None})
    return out


def pane_runs(runs, block, dispatch_rows):
    """The specs the followed block drove, as {spec: run}: its pane in a status file, else dispatch's match to it."""
    out = {}
    if not block:
        return out
    for n, r in runs.items():
        if r.get('pane') == block and r.get('mux', 'rex') == 'rex':
            out[n] = r
    for row in dispatch_rows or []:
        if row.get('pane') == block and str(row.get('spec', '')).isdigit():
            n = int(row['spec'])
            out.setdefault(n, runs.get(n) or {'state': row.get('state'), 'step': row.get('step')})
    return out


def strip_runs(runs, block, dispatch_rows):
    """The chips above the run: the block's runs that dispatch has not acked, newest spec first."""
    acked = {int(r['spec']) for r in dispatch_rows or [] if r.get('acked') and str(r.get('spec', '')).isdigit()}
    mine = pane_runs(runs, block, dispatch_rows)
    return [{'spec': n, 'state': mine[n].get('state') or '?', 'step': mine[n].get('step') or '',
             'pr_url': mine[n].get('pr_url')} for n in sorted(mine, reverse=True) if n not in acked]


def pick_run(runs, block, dispatch_rows, named=None):
    """The spec the followed block drives, and why: its pane in a status file, dispatch's match, the spec its Claude
    session is named for (`named`), or the only active run."""
    mine = pane_runs(runs, block, dispatch_rows)
    if mine:
        live = {n: mine[n] for n in (r['spec'] for r in strip_runs(runs, block, dispatch_rows))} or mine
        # A pane can drive one run after another: the live one, else the latest.
        best = max(live, key=lambda n: (live[n].get('state') in ACTIVE, live[n].get('updated_at') or '', n))
        # A session named for a spec the pane has not driven yet is about to: it outranks the pane's finished runs.
        if named is None or named in mine or live[best].get('state') in ACTIVE:
            return best, 'pane'
    if named is not None:
        return named, 'named'
    active = [n for n, r in runs.items() if r.get('state') in ACTIVE]
    if len(active) == 1:
        return active[0], 'only active run'
    return None, None


def new_pane_run(over, runs, block, dispatch_rows):
    """Whether the followed pane now drives an active run it did not drive when a run was picked by hand (`over`,
    its runs then): that run takes the view back from the pick."""
    spec, why = pick_run(runs, block, dispatch_rows)
    return why == 'pane' and spec not in over and (runs.get(spec) or {}).get('state') in ACTIVE


def picker_rows(dispatch_rows, runs):
    """The runs to choose from: dispatch's rows, else the status files; acked and fileless runs left out."""
    out = []
    if dispatch_rows:
        for r in dispatch_rows:
            if not str(r.get('spec', '')).isdigit() or not r.get('state') or r.get('acked') or r['state'] == 'queued':
                continue
            out.append({'spec': int(r['spec']), 'state': r['state'], 'step': r.get('step') or '',
                        'summary': r.get('summary') or '', 'attention': r.get('attention')})
    else:
        for n, r in sorted(runs.items()):
            out.append({'spec': n, 'state': r.get('state') or '?', 'step': r.get('step') or '',
                        'summary': r.get('summary') or '', 'attention': None})
    rank = {'waiting': 0, 'halted': 1, 'running': 2, 'paused': 3, 'done': 4}
    return sorted(out, key=lambda r: (rank.get(r['state'], 5), -r['spec']))


def find_skill(name):
    for d in SKILL_DIRS:
        f = os.path.join(d, name, name)
        if os.path.isfile(f):
            return f
    return None


def run(argv, cwd=None, timeout=60, ok=(0,)):
    try:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as err:
        raise RuntimeError(f'{os.path.basename(argv[1] if len(argv) > 1 else argv[0])} timed out after {timeout}s') from err
    except OSError as err:
        raise RuntimeError(f'{argv[0]}: {err}') from err
    if r.returncode not in ok:
        lines = (r.stderr or r.stdout).strip().splitlines()
        raise RuntimeError(lines[0] if lines else f'{os.path.basename(argv[0])} exited {r.returncode}')
    return r.stdout


def rex_call(method, args, session=None):
    argv = ['rex', 'api', 'call', *(['-s', session] if session else []), method, json.dumps(args)]
    return json.loads(run(argv, timeout=10))


def block_cwd(process, pwd):
    fg = (process or {}).get('foreground') or {}
    return fg.get('cwd') or re.sub(r'^file://[^/]*', '', (pwd or {}).get('pwd') or '')


def common_dir_of(cwd):
    try:
        return run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'], cwd=cwd, timeout=10).strip()
    except RuntimeError:
        return ''


def repo_root(common_dir):
    return re.sub(r'/\.git/?$', '', common_dir)


def focus_pane(pane, call=None):
    """Shows the Rex tab holding `pane`: focuses the block, then has the app select its session and tab."""
    call = call or (lambda argv: run(argv, timeout=10))
    rex = ['rex', '--autostart=false']
    found = json.loads(call([*rex, 'api', 'call', 'target.resolve', json.dumps({'queries': [pane], 'kinds': ['block']})]))
    target = (found.get('results') or [{}])[0].get('target') or {}
    if not target.get('session_id'):
        raise RuntimeError('its pane is gone')
    call([*rex, 'api', 'call', 'session.focus_block', json.dumps({'session_id': target['session_id'], 'block_id': pane})])
    call([*rex, 'do', 'session.select', f'session_id={target["session_id"]}', f'window_id={target["window_id"]}'])


def config_dirs():
    """Every Claude config folder on this machine: `~/.claude`, `$CLAUDE_CONFIG_DIR`, and each `~/.claude-*` with
    sessions, one per account."""
    dirs = [CLAUDE, os.environ.get('CLAUDE_CONFIG_DIR') or ''] + sorted(glob.glob(CLAUDE + '-*'))
    out = []
    for d in dirs:
        if d and os.path.isdir(os.path.join(d, 'sessions')) and d not in out:
            out.append(d)
    return out


def account_config(pid=None, session_id=None, configs=None):
    """The config folder, so account, of the followed pane's Claude process (`<config>/sessions/<pid>.json`), else
    of the run's session (`<config>/projects/*/<session_id>.jsonl`), else None."""
    configs = config_dirs() if configs is None else configs
    for config in configs if pid else []:
        if os.path.isfile(os.path.join(config, 'sessions', f'{pid}.json')):
            return config
    for config in configs if session_id else []:
        if glob.glob(os.path.join(config, 'projects', '*', f'{glob.escape(session_id)}.jsonl')):
            return config
    return None


def named_spec(pid, configs=None):
    """The spec the followed Claude session is named for (`spec-<n>` or `drive-spec-<n>`), from its
    `<config>/sessions/<pid>.json`, else None: known before the run writes its status file."""
    config = account_config(pid, configs=configs)
    session = read_json(os.path.join(config, 'sessions', f'{pid}.json')) if config else None
    m = re.fullmatch(r'(?:drive-)?spec-(\d+)', str((session or {}).get('name') or '').strip())
    return int(m.group(1)) if m else None


def unstarted_run(spec, common, repo, plan):
    """What stands in for the status file of a spec with no run yet."""
    refuse = (plan or {}).get('refuse')
    return {'spec': spec, 'state': UNSTARTED, 'step': '', 'common': common, 'repo_dir': repo_root(common), 'repo': repo,
            'summary': f'drive-spec refuses it: {refuse}' if refuse else
            f'No run yet: /drive-spec {spec} starts one.'}


def read_usage(config):
    """An account's plan usage as its Claude Code status line last saw it, from `<config>/rate-limits.json`:
    `{rate_limits: {five_hour, seven_day}, at}`, else None. chief-of-staff-view's `save-rate-limits.sh` writes it."""
    try:
        with open(os.path.join(config, 'rate-limits.json')) as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return None


USAGE_LOGS = 4  # the most recently written agent logs whose limits count
USAGE_LOG_S = 5 * 3600  # older logs than this hold no reading of the current session


def logged_usage(lines):
    """The latest plan limits an agent's stream-json log carries, from its `rate_limit_event`s, in
    rate-limits.json's shape, else None. Headless agents draw no status line, so only their logs see their use."""
    for line in reversed(lines):
        if '"rate_limit_event"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        windows = ((e.get('rate_limit_info') or {}).get('unifiedWindows') or {}) if isinstance(e, dict) else {}
        limits = {k: {'used_percentage': w['utilization'] * 100, 'resets_at': w.get('resetsAt')}
                  for k, w in windows.items()
                  if k in ('five_hour', 'seven_day') and isinstance(w, dict) and isinstance(w.get('utilization'), (int, float))}
        if limits:
            when = event_time(e)
            return {'rate_limits': limits, 'at': when.timestamp() if when else None}
    return None


def merge_usage(*readings):
    """One reading from several: per window, the one of the latest window (the later reset), and within a window the
    highest share, as use only grows until the window resets, so a lower share is an older reading."""
    out, at = {}, None
    for u in readings:
        if not isinstance(u, dict):
            continue
        for k, lim in (u.get('rate_limits') or {}).items():
            if not isinstance(lim, dict):
                continue
            rank = lambda x: (x.get('resets_at') or 0, x.get('used_percentage') or 0)
            if k not in out or rank(lim) > rank(out[k]):
                out[k] = lim
        at = max([x for x in (at, u.get('at')) if x], default=None)
    return {'rate_limits': out, **({'at': at} if at else {})} if out else None


def log_usages(common, now, cache):
    """The limits in a repo's most recently written agent logs, each read again only once it changes: `cache` maps a
    log to ((mtime, size), its reading)."""
    logs = []
    for path in glob.glob(os.path.join(common, 'drive-spec', 'spec-*', 'logs', '*.log')) if common else []:
        try:
            st = os.stat(path)
        except OSError:
            continue
        if now - st.st_mtime < USAGE_LOG_S:
            logs.append((st.st_mtime, st.st_size, path))
    out = []
    for stamp, size, path in sorted(logs, reverse=True)[:USAGE_LOGS]:
        if cache.get(path, (None,))[0] != (stamp, size):
            try:
                cache[path] = ((stamp, size), logged_usage(tail_lines(path)))
            except OSError:
                continue
        out.append(cache[path][1])
    return out


def tail_argv(log, block):
    return ['rex', 'split', *(['-b', block] if block else []), '--split=below', '--ratio', '40', '--focus=false',
            '--', sys.executable, os.path.abspath(__file__), '--timeline', log]


# ── timeline: an agent's stream-json log as timestamped events ──────────────

def event_time(e):
    """The local datetime of a log line: a stream-json line's `written_at`, a transcript line's `timestamp`, or None."""
    stamp = e.get('written_at') or e.get('timestamp') if isinstance(e, dict) else None
    try:
        return datetime.fromisoformat(stamp.replace('Z', '+00:00')).astimezone() if stamp else None
    except ValueError:
        return None


def report_summary(text):
    """The `summary` of the `<report>` an agent's final message carries, or ''."""
    m = re.search(r'<report>(.*?)</report>', text or '', re.S)
    try:
        return json.loads(m.group(1)).get('summary') or '' if m else ''
    except (ValueError, AttributeError):
        return ''


def span(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f'{seconds}s'
    if seconds < 3600:
        return f'{seconds // 60}m{seconds % 60:02d}s'
    return f'{seconds // 3600}h{seconds % 3600 // 60:02d}m'


class Timeline:
    """Turns stream-json lines into (kind, text) events, keeping what earlier lines said (sessions, background tasks)."""

    def __init__(self):
        self.sessions = 0
        self.background = set()

    def events(self, e):
        if not isinstance(e, dict):
            return []
        kind, sub = e.get('type'), e.get('subtype')
        if kind == 'system' and sub == 'init':
            self.sessions += 1
            label = 'start' if self.sessions == 1 else 'resume'
            return [(label, f"session {str(e.get('session_id') or '')[:8]} · {e.get('model') or ''}".strip(' ·'))]
        if kind == 'system' and sub == 'task_started' and e.get('is_backgrounded'):
            self.background.add(e.get('task_id'))
            return [('bg', ' '.join(str(e.get('description') or '').split()))]
        if kind == 'system' and sub == 'task_notification' and e.get('task_id') in self.background:
            return [('bg ' + str(e.get('status') or 'done'), ' '.join(str(e.get('summary') or '').split()))]
        if kind == 'result':
            bits = [span((e.get('duration_ms') or 0) / 1000)]
            if e.get('total_cost_usd') is not None:
                bits.append(f"${e['total_cost_usd']:.2f}")
            out = ((e.get('usage') or {}).get('output_tokens'))
            if out:
                bits.append(f'{out / 1000:.1f}k out')
            summary = report_summary(e.get('result'))
            return [('failed' if e.get('is_error') else 'done', ' · '.join(bits) + (f' — {summary}' if summary else ''))]
        if kind not in ('assistant', 'user'):
            return []
        content = (e.get('message') or {}).get('content')
        if isinstance(content, str):
            content = [{'type': 'text', 'text': content}]
        out = []
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            t = b.get('type')
            if kind == 'assistant' and t == 'tool_use' and b.get('name') == 'SubagentHandback':
                out.append(('done', str((b.get('input') or {}).get('message') or '')))  # a subagent's final report
            elif kind == 'assistant' and t == 'tool_use':
                out.append(('tool', tool_summary(b.get('name') or '?', b.get('input'))))
            elif kind == 'assistant' and t == 'text' and b.get('text', '').strip():
                out.append(('says', b['text'].strip()))
            elif kind == 'user' and t == 'tool_result' and b.get('is_error'):
                body = b.get('content')
                if isinstance(body, list):
                    body = ' '.join(x.get('text', '') for x in body if isinstance(x, dict))
                out.append(('error', ' '.join(str(body or '').split())))
            elif kind == 'user' and t == 'text' and b.get('text', '').strip():
                text = b['text'].strip()
                m = re.match(r'Base directory for this skill: \S*/([^/\s]+)', text)
                out.append(('skill', m.group(1)) if m else ('prompt', text))
        return out


TIMELINE_COLOURS = {'start': '1;36', 'resume': '1;36', 'tool': '34', 'says': '0', 'error': '31', 'skill': '35',
                    'prompt': '1;33', 'bg': '36', 'done': '1;32', 'failed': '1;31'}
TIMELINE_MAX_LINES = {'says': 6, 'prompt': 4, 'error': 3, 'done': 8}


def timeline_lines(when, kind, text, width, colour=True):
    """One event as terminal lines: `HH:MM:SS  kind    text`, the text wrapped under itself."""
    import textwrap
    stamp = when.strftime('%H:%M:%S') if when else '--:--:--'
    lead = 10 + 9
    body = textwrap.wrap(' '.join(text.split()) if kind != 'says' else text.replace('\n', ' '), max(width - lead, 20)) or ['']
    cap = TIMELINE_MAX_LINES.get(kind, 1)
    if len(body) > cap:
        body = body[:cap]
        body[-1] = body[-1][:max(width - lead - 1, 19)] + '…'
    code = TIMELINE_COLOURS.get(kind.split()[0], '0')
    paint = (lambda c, s: f'\033[{c}m{s}\033[0m') if colour else (lambda c, s: s)
    first = f"{paint('2', stamp)}  {paint(code, kind.ljust(8)[:8])} {body[0]}"
    return [first] + [' ' * lead + line for line in body[1:]]


def follow_timeline(path, poll=1.0):
    """Print the log at `path` as a timeline and keep following it, with a footer saying how long since the last event."""
    tty_out = sys.stdout.isatty()
    timeline, last, finished, pos, buf, inode = Timeline(), None, False, 0, '', None
    print(f'\033[1m{os.path.basename(path)}\033[0m  \033[2m{path}\033[0m' if tty_out else path)
    footer, live = False, False
    try:
        while True:
            try:
                st = os.stat(path)
            except OSError:
                st = None
            if st and (st.st_ino != inode or st.st_size < pos):
                inode, pos, buf, live = st.st_ino, 0, '', False
            chunk = ''
            if st and st.st_size > pos:
                with open(path, encoding='utf-8', errors='replace') as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
            buf += chunk
            *whole, buf = buf.split('\n')
            width = shutil.get_terminal_size((100, 20)).columns
            out = []
            for line in whole:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                # Only some lines carry `written_at`: the backlog takes the last one before, a live line its arrival.
                last = event_time(e) or (datetime.now().astimezone() if live else last)
                for kind, text in timeline.events(e):
                    finished = kind in ('done', 'failed')
                    out += timeline_lines(last, kind, text, width, tty_out)
            if out and footer:
                sys.stdout.write('\r\033[K')
                footer = False
            for line in out:
                sys.stdout.write(line + '\n')
            live = True
            if tty_out:
                now = datetime.now().astimezone()
                if last:
                    state = 'finished' if finished else 'last event'
                    note = f"{state} {last.strftime('%H:%M:%S')} · {span((now - last).total_seconds())} ago"
                else:
                    note = 'waiting for the log' if not st else 'no events yet'
                sys.stdout.write(f'\r\033[K\033[2m── {note} ──\033[0m')
                footer = True
            sys.stdout.flush()
            time.sleep(poll)
    except KeyboardInterrupt:
        sys.stdout.write('\n')


# ── drawing ─────────────────────────────────────────────────────────────────

RGB = {
    'claude': (215, 119, 87), 'success': (78, 186, 101), 'error': (255, 107, 128), 'warning': (255, 193, 7),
    'suggestion': (177, 185, 249), 'inactive': (153, 153, 153), 'subtle': (110, 110, 110),
    'merged': (175, 135, 255), 'text': (230, 230, 230), 'ink': (20, 20, 20), 'white': (255, 255, 255),
    'done': (100, 160, 255), 'select': (55, 55, 70),
}


class Seg:
    __slots__ = ('text', 'fg', 'bg', 'bold', 'dim', 'hit', 'flex', 'fill', 'link')

    def __init__(self, text, fg=None, bg=None, bold=False, dim=False, hit=None, flex=False, fill=False, link=None):
        self.text, self.fg, self.bg, self.bold, self.dim = text, fg, bg, bold, dim
        self.hit, self.flex, self.fill, self.link = hit, flex, fill, link

    def with_text(self, text):
        s = Seg(text)
        for k in self.__slots__[1:]:
            setattr(s, k, getattr(self, k))
        return s


def cw(text):
    return sum(0 if unicodedata.combining(c) else 2 if unicodedata.east_asian_width(c) in 'WF' else 1 for c in text)


def cut(text, cells):
    if cw(text) <= cells:
        return text
    if cells <= 0:
        return ''
    out, used = '', 0
    for c in text:
        w = cw(c)
        if used + w > cells - 1:
            break
        out, used = out + c, used + w
    return out + '…'


def fit(segs, width):
    """One line exactly `width` cells: shrink flex segments, then cut the end; a fill segment takes what is left."""
    segs = list(segs)
    over = sum(cw(s.text) for s in segs if not s.fill) - width
    for i in reversed(range(len(segs))):
        if over <= 0:
            break
        s = segs[i]
        if s.flex:
            w = cw(s.text)
            t = cut(s.text, max(0, w - over))
            over -= w - cw(t)
            segs[i] = s.with_text(t)
    if over > 0:
        out, used = [], 0
        for s in segs:
            if s.fill:
                continue
            t = cut(s.text, width - used)
            if t:
                out.append(s.with_text(t))
                used += cw(t)
            if used >= width:
                break
        segs = out
    used = sum(cw(s.text) for s in segs if not s.fill)
    fills = [i for i, s in enumerate(segs) if s.fill]
    if fills:
        segs[fills[0]] = segs[fills[0]].with_text(' ' * max(0, width - used))
        segs = [s for i, s in enumerate(segs) if not s.fill or i == fills[0]]
    else:
        segs.append(Seg(' ' * max(0, width - used)))
    return segs


def chip(text, color, fg='ink'):
    return Seg(f' {text} ', fg=fg, bg=color, bold=True)


def gap(*parts):
    out = []
    for p in parts:
        if p is None:
            continue
        if out:
            out.append(Seg(' '))
        out.extend(p if isinstance(p, list) else [p])
    return out


BORDERS = {'round': '╭╮╰╯─│', 'double': '╔╗╚╝═║'}


def card(inner, width, color, title=None, right=None, style='round', pad=True):
    """A bordered box: `title` and `right` are segments set into its top border; `pad` adds a blank row above and below."""
    tl, tr, bl, br, h, v = BORDERS[style]
    head = [Seg(tl + h, fg=color)]
    if title:
        head += [Seg(' ')] + title + [Seg(' ')]
    tail = ([Seg(' ')] + right + [Seg(' ')] if right else []) + [Seg(h + tr, fg=color)]
    used = sum(cw(x.text) for x in head + tail)
    lines = [head + [Seg(h * max(0, width - used), fg=color)] + tail]
    body = ([[]] if pad else []) + inner + ([[]] if pad else [])
    for line in body:
        lines.append([Seg(v + '  ', fg=color), *fit(line, width - 6), Seg('  ' + v, fg=color)])
    lines.append([Seg(bl + h * (width - 2) + br, fg=color)])
    return lines


def wrap(text, width, max_lines=None):
    """`text` in lines of at most `width` cells, words kept whole where they fit; the last kept line ends in … when cut."""
    out, row = [], ''
    for w in (text or '').split():
        while cw(w) > width:  # a word longer than a line: break it
            if row:
                out.append(row)
                row = ''
            out.append(w[:width])
            w = w[width:]
        if row and cw(row) + 1 + cw(w) > width:
            out.append(row)
            row = w
        else:
            row = f'{row} {w}' if row else w
    if row:
        out.append(row)
    if max_lines and len(out) > max_lines:
        out = out[:max_lines]
        last = out[-1]
        out[-1] = last + ' …' if cw(last) + 2 <= width else cut(last, width - 1).rstrip('…') + '…'
    return out


def bar(done, total, width=12):
    cells = max(1, width)
    filled = round(done / total * cells) if total > 0 else 0
    return '▰' * filled + '▱' * (cells - filled)


def usage_line(usage, width, now):
    """The plan's limits: the current 5-hour session and this week, each a bar, the share used and when it resets."""
    limits = (usage or {}).get('rate_limits') or {}
    segs = [Seg('   ')]
    for name, key, fmt in (('session', 'five_hour', '%H:%M'), ('week', 'seven_day', '%a %H:%M')):
        lim = limits.get(key)
        if not lim:
            continue
        resets = lim.get('resets_at') or 0
        pct = 0 if resets and resets < now else round(lim.get('used_percentage') or 0)
        color = 'success' if pct < 50 else 'warning' if pct < 80 else 'error'
        segs += [Seg(f'{name} ', fg='subtle', bold=True), Seg(bar(pct, 100, 10), fg=color),
                 Seg(f' {pct}%', fg=color, bold=True),
                 Seg(f' resets {time.strftime(fmt, time.localtime(resets))}' if resets else '', fg='subtle'),
                 Seg('   ')]
    if len(segs) == 1:
        return None
    at = (usage or {}).get('at') or now
    if now - at > 15 * 60:  # the status line hasn't drawn in a while: say how old the numbers are
        segs.append(Seg(f'as of {ago(now - at)} ago', dim=True))
    return fit(segs, width)


def blank(width):
    return fit([], width)


STATE_COLOR = {'running': 'success', 'waiting': 'warning', 'halted': 'error', 'paused': 'inactive', 'done': 'done'}
SLICE_LOOK = {
    'landed': ('✓', 'success'), 'building': ('●', 'suggestion'), 'merging': ('⇄', 'merged'),
    'queued': ('◷', 'warning'), 'halted': ('✗', 'error'), 'held': ('⏸', 'inactive'),
    'open-pr': ('◆', 'suggestion'), 'in-flight': ('◇', 'suggestion'), 'todo': ('○', 'subtle'),
}
STEP_COL = 22
STATE_GLYPH = {'running': '●', 'waiting': '▲', 'halted': '✗', 'paused': '⏸', 'done': '✓'}


def step_rows(step, state, inner_width):
    """The 11 steps as a checklist, in two columns when they fit: done ✓, the current one ▶ in its state's colour."""
    i = STEPS.index(step) if step in STEPS else -1
    color = STATE_COLOR.get(state, 'inactive')

    def cell(j):
        name = f'{j + 1:>2} {STEPS[j]}'
        if j == i and state != 'done':
            return [Seg('▶ ', fg=color, bold=True), Seg(name, fg=color, bold=True)]
        if state == 'done' or j < i:
            return [Seg('✓ ', fg='success'), Seg(name, dim=True)]
        return [Seg('○ ', fg='subtle'), Seg(name, fg='subtle')]

    if inner_width < 2 * STEP_COL:
        return [cell(j) for j in range(len(STEPS))]
    half = (len(STEPS) + 1) // 2
    rows = []
    for r in range(half):
        left = cell(r)
        pad = Seg(' ' * (STEP_COL - sum(cw(x.text) for x in left)))
        rows.append(left + [pad] + (cell(r + half) if r + half < len(STEPS) else []))
    return rows


def slice_card(s, model, url, width):
    glyph, color = SLICE_LOOK.get(s['state'], ('?', 'inactive'))
    link_url = f'{url}/pull/{s["pr"]}' if url and s.get('pr') else (f'{url}/issues/{s["number"]}' if url else None)
    title = [Seg(glyph, fg=color, bold=True), Seg(' '),
             Seg(f'#{s["number"]}', bold=True, hit=('open', link_url) if link_url else None, link=link_url)]
    if s['state'] == 'landed' and s.get('landed_at'):
        right = [Seg(f'landed {ago(model["now"] - s["landed_at"])} ago', dim=True)]
    elif s['waiting_on']:
        right = [Seg('after ' + ', '.join(f'#{b}' for b in s['waiting_on']), fg='subtle')]
    else:
        right = [Seg(s['state'], fg=color, bold=s['state'] != 'todo')]
    inner = [[Seg(t, dim=s['state'] == 'landed')]
             for t in wrap(s['title'] or '(title not read yet)', width - 6, 3)]
    a = s.get('agent')
    if a:
        info = [Seg('⤷ ', fg='subtle'), Seg(a['role'], fg=color, bold=True)]
        if a['elapsed'] is not None:
            info.append(Seg(f'  {ago(a["elapsed"])}', dim=True))
        if a['restarts']:
            info.append(Seg('  restarted', fg='warning'))
        if a['resumed']:
            info.append(Seg('  resumed', fg='warning'))
        if a['quiet'] is not None and a['quiet'] > STALE_AGENT_S and not a['queued']:
            info.append(Seg(f'  ⚠ quiet {ago(a["quiet"])}', fg='warning', bold=True))
        inner += [[], info]
        if a['queued']:
            inner.append([Seg('  waiting to integrate', dim=True)])
        elif a['action']:
            kind, text = a['action']
            for t in wrap('“' + text + '”' if kind == 'text' else text, width - 8, 2):
                inner.append([Seg('  ' + t, dim=True)])
    if a and a.get('log'):
        info += [Seg('', fill=True), Seg('▸ log', fg='suggestion', hit=('log', s['number']))]
    return card(inner, width, color if s['state'] != 'todo' else 'subtle', title, right, pad=False)


def logged_slices(slices):
    """The slices whose agent has a log to tail, in build order."""
    return [s['number'] for s in slices if (s.get('agent') or {}).get('log')]


def strip_lines(strip, spec, width, prs=None, now=0):
    """One chip per run the followed pane drove, wrapped; none for a single run. The shown one is inverted. A run
    whose spec PR is merged or closed says so in place of its step."""
    if len(strip) < 2:
        return []
    out, row, used = [], [Seg('   ')], 3
    for r in strip:
        color = STATE_COLOR.get(r['state'], 'inactive')
        word = r['step'] or r['state']
        look = pr_look((prs or {}).get(r.get('pr_url')), now)
        if look and look[0] in ('merged', 'closed'):
            word, color = f'PR {look[0]}', look[1]
        text = f' {STATE_GLYPH.get(r["state"], "?")} #{r["spec"]} {word} '
        hit = ('show', r['spec'])
        seg = Seg(text, fg='ink', bg=color, bold=True, hit=hit) if r['spec'] == spec else \
            Seg(text, fg=color, hit=hit)
        if used > 3 and used + 1 + cw(text) > width:
            out.append(fit(row, width))
            row, used = [Seg('   ')], 3
        if used > 3:
            row.append(Seg(' '))
            used += 1
        row.append(seg)
        used += cw(text)
    out.append(fit(row, width))
    return [blank(width)] + out


def render_run(model, width):
    st = model['status'] or {}
    url = github_url(st.get('repo'))
    now = model['now']
    state, step = st.get('state') or '?', st.get('step') or '?'
    color = STATE_COLOR.get(state, 'inactive')
    spec = model['spec']
    spec_url = f'{url}/issues/{spec}' if url else None
    title = (model.get('plan') or {}).get('title') or ''
    inner_w = width - 6

    pr = re.search(r'/pull/(\d+)', st.get('pr_url') or '')
    look = pr_look((model.get('prs') or {}).get(st.get('pr_url')), now) if pr else None
    pr_head = [Seg('  '), chip(f'PR #{pr.group(1)} {look[0]}', look[1])] + \
        ([Seg(f' {look[2]} ago', fg=look[1])] if look[2] else []) if look else []
    for seg in pr_head:
        seg.hit, seg.link = ('open', st['pr_url']), st['pr_url']
    lines = [fit([Seg(' ⚙ ', fg='claude', bold=True),
                  Seg(f'spec #{spec}', fg='claude', bold=True, hit=('open', spec_url) if spec_url else None,
                      link=spec_url),
                  *pr_head,
                  Seg('', fill=True), Seg('↻ loading… ' if model['loading'] else '↻ ', dim=True, hit=('refresh',))],
                 width)]
    lines += [x for x in [usage_line(model.get('usage'), width, now)] if x]
    for t in wrap(title, width - 4, 2):
        lines.append(fit([Seg('   ' + t, bold=True)], width))
    lines.append(fit([Seg('   ◎ ' + model['following'], dim=True, flex=True)], width))
    lines += strip_lines(model.get('strip') or [], spec, width, model.get('prs'), now)
    lines.append(blank(width))
    head = len(lines)

    q = st.get('question')
    if q:
        blocking = st.get('question_blocking') is not False and state == 'waiting'
        qc = 'warning' if blocking else 'subtle'
        lines += card([[Seg(t)] for t in wrap(q, inner_w)], width, qc,
                      [Seg('▲ waiting on you' if blocking else 'note for you', fg=qc, bold=True)])
        lines.append(blank(width))

    updated = parse_time(st.get('updated_at') or '')
    age = now - updated if updated else None
    stalled = age is not None and age > STALE_RUN_S and state == 'running'
    if st.get('memory_wait') and state == 'running' and not stalled:
        color = 'warning'
        lines += card([[Seg(t)] for t in wrap(st['memory_wait'], inner_w)], width, color,
                      [Seg('▲ waiting for memory', fg=color, bold=True)])
        lines.append(blank(width))
    where = f'step {STEPS.index(step) + 1} of {len(STEPS)} · {step}' if step in STEPS else \
        '' if state == UNSTARTED else f'step {step}'
    inner = [[chip(state.upper(), color), Seg('  ' + where, bold=True, flex=True)], []]
    updated_seg = [Seg(f'updated {ago(age)} ago', fg='error' if stalled else 'subtle', bold=stalled)] \
        if age is not None else None
    inner += [[Seg(t)] for t in wrap(st.get('summary') or '', inner_w, 4)]
    if st.get('next') and st.get('next') != 'none':
        nx = wrap(st['next'], inner_w - 6, 3)
        inner.append([])
        inner += [[Seg('next  ' if k == 0 else '      ', fg='subtle'), Seg(t, dim=True)] for k, t in enumerate(nx)]
    if model.get('error'):
        inner += [[], [Seg(model['error'], fg='error', flex=True)]]
    lines += card(inner, width, color, [Seg('run', fg=color, bold=True)], updated_seg)
    lines.append(blank(width))

    lines += card(step_rows(step, state, inner_w), width, 'subtle', [Seg('steps', bold=True)])
    lines.append(blank(width))

    slices = model['slices']
    landed = sum(s['state'] == 'landed' for s in slices)
    inner = []
    if slices:
        label = f'  {landed}/{len(slices)} landed'
        inner += [[Seg(bar(landed, len(slices), max(4, inner_w - cw(label))), fg=color), Seg(label, bold=True)], []]
    if pr:
        state_segs = [Seg('  '), chip(look[0].upper(), look[1])] + \
            ([Seg(f'  {look[2]} ago', fg='subtle')] if look[2] else []) if look else []
        inner.append([Seg('PR      ', fg='subtle'),
                      Seg(f'#{pr.group(1)}', fg='suggestion', bold=True, hit=('open', st['pr_url']), link=st['pr_url']),
                      *state_segs])
    if st.get('base'):
        inner.append([Seg('base    ', fg='subtle'), Seg(st['base'])])
    if st.get('branch'):
        inner.append([Seg('branch  ', fg='subtle'), Seg(st['branch'], dim=True, flex=True)])
    if inner:
        lines += card(inner, width, 'subtle', [Seg('progress', bold=True)])
        lines.append(blank(width))

    spans = {}
    if slices:
        lines.append(fit([Seg(' SLICES', fg='subtle', bold=True), Seg(f'  {len(slices)}', dim=True)], width))
        for s in slices:
            top = len(lines)
            lines += slice_card(s, model, url, width)
            spans[s['number']] = (top, len(lines) - 1)
    elif not model['loading']:
        lines.append(fit([Seg('   No slices read yet.' if not model.get('plan') else '   The spec has no slices.',
                              dim=True)], width))
    return lines, spans, head


def render_picker(model, width):
    lines = [fit([Seg(' ⚙ ', fg='claude', bold=True), Seg('drive-spec runs', fg='claude', bold=True),
                  Seg('', fill=True), Seg('↻ ', dim=True, hit=('refresh',))], width),
             *[x for x in [usage_line(model.get('usage'), width, model['now'])] if x],
             fit([Seg('   ◎ ' + model['following'], dim=True, flex=True)], width),
             blank(width)]
    head = len(lines)
    spans = {}
    rows = model['picker']
    if not rows:
        lines.append(fit([Seg('   No drive-spec runs here.' if not model['loading'] else '   Loading…', dim=True)],
                         width))
    for r in rows:
        selected = model.get('selected') == r['spec']
        color = STATE_COLOR.get(r['state'], 'inactive')
        hit = ('choose', r['spec'])
        top = len(lines)
        card_lines = card([[Seg(t, dim=not selected)] for t in wrap(r['summary'] or '', width - 6, 2)], width,
                          'white' if selected else color,
                          [Seg(f'spec #{r["spec"]}', bold=True)], [chip(f'{r["state"]} · {r["step"]}', color)],
                          'double' if selected else 'round', pad=False)
        for line in card_lines:
            for seg in line:
                seg.hit = hit
        lines += card_lines
        spans[r['spec']] = (top, len(lines) - 1)
    return lines, spans, head


def render(model, width):
    width = max(30, width)
    return render_picker(model, width) if model['picking'] else render_run(model, width)


def sgr(s):
    codes = []
    if s.bold:
        codes.append('1')
    if s.dim:
        codes.append('2')
    if s.fg:
        codes.append('38;2;%d;%d;%d' % RGB[s.fg])
    if s.bg:
        codes.append('48;2;%d;%d;%d' % RGB[s.bg])
    return f'\x1b[{";".join(codes)}m' if codes else ''


def paint(line):
    out = []
    for s in line:
        text = s.text
        if s.link:
            text = f'\x1b]8;;{s.link}\x1b\\{text}\x1b]8;;\x1b\\'
        style = sgr(s)
        out.append(f'{style}{text}\x1b[0m' if style else text)
    return ''.join(out)


def plain(line):
    return ''.join(s.text for s in line)


def hit_at(line, col):
    x = 0
    for s in line:
        w = cw(s.text)
        if x <= col < x + w:
            return s.hit
        x += w
    return None


# ── input ───────────────────────────────────────────────────────────────────

MOUSE = re.compile(r'\x1b\[<(\d+);(\d+);(\d+)([Mm])')
SEQUENCES = {'\x1b[5~': 'pgup', '\x1b[6~': 'pgdn', '\x1b[A': 'up', '\x1b[B': 'down', '\x1bOA': 'up', '\x1bOB': 'down',
             '\x1b[C': 'right', '\x1b[D': 'left', '\x1bOC': 'right', '\x1bOD': 'left', '\x1b[Z': 'backtab'}
SINGLE = {'\r': 'enter', '\n': 'enter', ' ': 'space', '\x1b': 'esc', '\t': 'tab'}


def parse_input(data):
    """Keys and mouse presses from raw terminal input: ('key', name) or ('mouse', button, col, row), 0-based."""
    events, i = [], 0
    while i < len(data):
        m = MOUSE.match(data, i)
        if m:
            if m.group(4) == 'M':
                events.append(('mouse', int(m.group(1)), int(m.group(2)) - 1, int(m.group(3)) - 1))
            i = m.end()
            continue
        seq = next((s for s in SEQUENCES if data.startswith(s, i)), None)
        if seq:
            events.append(('key', SEQUENCES[seq]))
            i += len(seq)
        elif data[i] == '\x1b' and i + 1 < len(data) and data[i + 1] in '[O':
            j = i + 2
            while j < len(data) and not (data[j].isalpha() or data[j] == '~'):
                j += 1
            i = j + 1
        else:
            events.append(('key', SINGLE.get(data[i], data[i])))
            i += 1
    return events


# ── the app ─────────────────────────────────────────────────────────────────

RUN_HINTS = '⏎ open PR · ←→ switch run · l log · g go to run · s runs · r refresh · q quit · click a # to open it'
PICK_HINTS = '↑↓ select · ⏎ show · esc follow · r refresh · q quit'


class App:
    TITLE = 'drive-spec'

    def __init__(self, block, session, repos):
        self.block, self.session, self.extra_repos = block, session, repos
        self.self_block = os.environ.get('REX_BLOCK')
        self.lock = threading.Lock()
        self.wake_r, self.wake_w = os.pipe()
        self.cwd, self.common, self.lost = os.getcwd(), '', ''
        self.runs, self.dispatch_rows = {}, []
        self.chosen = None  # a spec picked by hand, overriding the follow
        self.chosen_in_strip = False  # picked among the followed pane's runs: let go once it leaves them
        self.usage_cache = {}  # agent log: ((mtime, size), its latest limits)
        self.chosen_over = set()  # the followed pane's runs when it was picked: a new active one lets go of it
        self.plan_for, self.plans_loading = None, set()
        self.prs, self.prs_loading = {}, set()  # spec PR url: {'pr', 'at', 'failed'}
        self.last_plan, self.last_dispatch = 0.0, 0.0
        self.plan_failed = False
        self.plan_forced = False
        self.pick_open = False  # the picker opened with s
        self.log_choice = []  # slices `l` asks between, while it asks
        self.named, self.remote = None, ''  # the spec the followed session is named for, its repo's origin
        self.pane_pid = None  # the followed pane's foreground process: its Claude account's usage shows
        self.model = {'spec': None, 'status': None, 'plan': None, 'slices': [], 'picker': [], 'picking': False,
                      'selected': None, 'strip': [], 'prs': {}, 'following': 'starting…', 'loading': False, 'error': None, 'now': time.time()}
        self.scroll, self.follow_selection = 0, False  # scroll to the selection only once it is moved
        self.status_line = ('', 0.0)
        self.lines, self.spans, self.head = [], {}, 0

    def wake(self):
        os.write(self.wake_w, b'.')

    def say(self, text):
        self.status_line = (text, time.time() + 6)
        self.wake()

    # ── sources

    def follow(self):
        cwd, lost, pid = self.cwd, '', None
        if self.block:
            try:
                args = {'block_id': self.block, 'method': 'process'}
                process = rex_call('block.method', args, self.session or self.block)
                pwd = None if (process.get('foreground') or {}).get('cwd') else \
                    rex_call('block.method', {**args, 'method': 'pwd'}, self.session or self.block)
                cwd = block_cwd(process, pwd) or cwd
                pid = (process.get('foreground') or {}).get('pid')
            except (RuntimeError, ValueError) as err:
                lost = f'lost the followed pane: {err}'
        common = common_dir_of(cwd)
        changed = common != self.common
        named = named_spec(pid)
        remote = '' if changed else self.remote
        if named is not None and common and not remote:
            try:
                remote = run(['git', 'remote', 'get-url', 'origin'], cwd=cwd, timeout=10).strip()
            except RuntimeError:
                pass
        with self.lock:
            self.cwd, self.common, self.lost, self.pane_pid = cwd, common, lost, pid
            self.named, self.remote = named if common else None, remote
        if changed:
            self.last_dispatch = 0.0

    def log_usages(self, now):
        return log_usages(self.common, now, self.usage_cache)

    def repo_dirs(self):
        dirs = [repo_root(self.common)] if self.common else []
        return dirs + [d for d in self.extra_repos if d not in dirs]

    def read_runs(self):
        runs = {}
        commons = [self.common] if self.common else []
        for d in self.extra_repos:
            c = common_dir_of(d)
            if c and c not in commons:
                commons.append(c)
        for common in commons:
            for n, path in status_files(common).items():
                data = read_json(path)
                if isinstance(data, dict) and n not in runs:
                    runs[n] = {**data, 'common': common, 'repo_dir': repo_root(common)}
        return runs

    def read_dispatch(self):
        script = find_skill('dispatch')
        dirs = self.repo_dirs()
        if not script or not dirs:
            return []
        # --repo replaces the current repo, so name every one once there are several.
        repos = [a for d in dirs for a in ('--repo', d)] if len(dirs) > 1 else []
        return json.loads(run([sys.executable, script, *repos, 'status', '--json'], cwd=dirs[0], timeout=30))

    def fetch_plan(self, spec, common, forced=False):
        """`drive-spec plan`: through `--max-age`, which other views and a running build share, unless forced."""
        script = find_skill('drive-spec')
        if not script or spec in self.plans_loading:
            return
        self.plans_loading.add(spec)
        with self.lock:
            self.model['loading'] = True
        self.wake()

        def work():
            plan, error = None, None
            try:
                shared = [] if forced else ['--max-age', str(PLAN_S)]
                plan = json.loads(run([sys.executable, script, 'plan', str(spec), '--json', *shared],
                                      cwd=repo_root(common), timeout=PLAN_TIMEOUT_S, ok=(0, PLAN_REFUSED)))
            except (RuntimeError, ValueError) as err:
                error = f'plan: {err}'
            with self.lock:
                self.plans_loading.discard(spec)
                self.last_plan, self.plan_failed = time.time(), error is not None
                self.model['loading'] = bool(self.plans_loading)
                if spec == self.model['spec']:
                    if plan:
                        self.model['plan'] = plan
                    self.model['error'] = error
            self.wake()

        threading.Thread(target=work, daemon=True).start()

    def fetch_pr(self, url):
        """Reads a spec PR's state with gh, off the tick thread."""
        if url in self.prs_loading:
            return
        self.prs_loading.add(url)

        def work():
            pr, failed = None, False
            try:
                pr = json.loads(run(['gh', 'pr', 'view', url, '--json', 'state,isDraft,mergedAt,closedAt,reviewDecision'],
                                    timeout=30))
            except (RuntimeError, ValueError):
                failed = True
            with self.lock:
                self.prs_loading.discard(url)
                old = (self.prs.get(url) or {}).get('pr')
                self.prs[url] = {'pr': pr or old, 'at': time.time(), 'failed': failed}
                self.model['prs'] = {u: e['pr'] for u, e in self.prs.items() if e['pr']}
            self.wake()

        threading.Thread(target=work, daemon=True).start()

    def tick(self):
        """One pass: status files every time, dispatch and the plan when due."""
        now = time.time()
        runs = self.read_runs()
        if now - self.last_dispatch > DISPATCH_S:
            self.last_dispatch = now
            try:
                rows = self.read_dispatch()
            except (RuntimeError, ValueError):
                rows = []
            with self.lock:
                self.dispatch_rows = rows
        with self.lock:
            self.runs = runs
            strip = strip_runs(runs, self.block, self.dispatch_rows)
            if self.chosen is not None and (self.chosen not in runs or
                                            self.chosen_in_strip and self.chosen not in [r['spec'] for r in strip] or
                                            new_pane_run(self.chosen_over, runs, self.block, self.dispatch_rows)):
                self.chosen, self.chosen_in_strip = None, False
            spec, why = (self.chosen, 'chosen') if self.chosen is not None else \
                pick_run(runs, self.block, self.dispatch_rows, self.named)
            m = self.model
            m['picker'] = picker_rows(self.dispatch_rows, runs)
            m['strip'] = strip
            where = os.path.basename(repo_root(self.common)) if self.common else os.path.basename(self.cwd)
            m['following'] = self.lost or {'pane': f'{where} · the run in the followed pane',
                                  'named': f'{where} · the spec the followed session is named for',
                                  'only active run': f'{where} · the only active run',
                                  'chosen': f'{where} · chosen by hand (s to change, esc to follow)'}.get(
                why, f'{where} · no run in the followed pane')
            if spec != m['spec']:
                m.update(spec=spec, plan=None, slices=[], selected=None, error=None)
                self.scroll, self.plan_for = 0, None
            r = runs.get(spec) if spec is not None else None
            if r is None and why == 'named':
                r = unstarted_run(spec, self.common, self.remote, m['plan'])
            m['status'] = r
            m['picking'] = self.pick_open or spec is None
            m['now'] = now
            m['usage'] = merge_usage(read_usage(account_config(self.pane_pid, (r or {}).get('session_id'))),
                                     *self.log_usages(now))
            due = r and plan_due(self.plan_for == spec, m['plan'], self.plan_failed, self.last_plan, now)
            common = r['common'] if r else None
            urls = {x.get('pr_url') for x in [r or {}, *strip]} - {None, ''}
            prs_due = [u for u in urls if pr_due(self.prs.get(u), now)]
        for url in prs_due:
            self.fetch_pr(url)
        if due:
            self.plan_for = spec
            forced, self.plan_forced = self.plan_forced, False
            self.fetch_plan(spec, common, forced)
        if r:
            notes = os.path.join(common, 'drive-spec', f'spec-{spec}')
            slices = board_slices(self.model['plan'], r, notes if os.path.isdir(notes) else None, now)
            with self.lock:
                if spec == self.model['spec']:
                    self.model['slices'] = slices
        self.wake()

    def loop(self):
        last_follow = 0.0
        while True:
            try:
                if time.time() - last_follow > FOLLOW_S:
                    last_follow = time.time()
                    self.follow()
                self.tick()
            except Exception as err:  # one failed pass must not stop the view
                with self.lock:
                    self.model['error'] = f'refresh failed: {err}'
                self.wake()
            time.sleep(STATUS_S)

    # ── actions

    def open_url(self, url):
        if not url:
            return
        if sys.platform == 'darwin':
            subprocess.Popen(['open', url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.say(f'Opened {url}')
        else:
            sys.stdout.write(f'\x1b]52;c;{base64.b64encode(url.encode()).decode()}\x07')
            self.say(f'Copied {url}')

    def slice(self, n):
        return next((s for s in self.model['slices'] if s['number'] == n), None)

    def open_spec(self):
        st = self.model['status'] or {}
        url = github_url(st.get('repo'))
        self.open_url(st.get('pr_url') or (f'{url}/issues/{self.model["spec"]}' if url else None))

    def ask_log(self):
        """`l`: tail the one running agent's log, or ask which when several run."""
        logs = logged_slices(self.model['slices'])
        if not logs:
            self.say('No agent is running')
        elif len(logs) == 1:
            self.tail_log(logs[0])
        else:
            self.log_choice = logs
            self.status_line = ('tail which log? ' + ' · '.join(f'{i + 1} #{n}' for i, n in enumerate(logs))
                                + ' · esc cancel', float('inf'))

    def tail_log(self, n):
        s = self.slice(n)
        log = ((s or {}).get('agent') or {}).get('log')
        if not log:
            self.say(f'#{n} has no agent running')
            return
        try:
            run(tail_argv(log, self.self_block), timeout=10)
            self.say(f'Tailing #{n}’s log below')
        except RuntimeError as err:
            self.say(f'Could not tail #{n}: {err}')

    def go_to_run(self):
        st = self.model['status'] or {}
        pane = st.get('pane') if st.get('mux', 'rex') == 'rex' else None
        if not pane:
            self.say('The run names no Rex pane')
            return
        spec = self.model['spec']

        def work():
            try:
                focus_pane(pane)
                self.say(f'Showing spec #{spec}')
            except (RuntimeError, ValueError, IndexError) as err:
                self.say(f'Could not show spec #{spec}: {err}')

        threading.Thread(target=work, daemon=True).start()

    def refresh(self):
        self.last_plan, self.last_dispatch = 0.0, 0.0
        self.plan_for, self.plan_forced = None, True

        def work():
            try:
                self.tick()
            except Exception as err:
                self.say(f'refresh failed: {err}')

        threading.Thread(target=work, daemon=True).start()

    def choose(self, spec, in_strip=False):
        with self.lock:
            self.chosen, self.chosen_in_strip, self.pick_open = spec, in_strip, False
            self.chosen_over = set(pane_runs(self.runs, self.block, self.dispatch_rows))
            self.model['picking'] = False
        self.retick()

    def retick(self):
        """A tick now, off the input thread: the new spec's plan loads as it would on a follow."""
        def work():
            try:
                self.tick()
            except Exception as err:
                self.say(f'refresh failed: {err}')

        threading.Thread(target=work, daemon=True).start()

    def switch(self, step):
        """Shows the next or previous of the followed pane's runs."""
        order = [r['spec'] for r in self.model['strip']]
        if len(order) < 2:
            return
        i = order.index(self.model['spec']) if self.model['spec'] in order else -1
        self.choose(order[(i + step) % len(order)], in_strip=True)

    def act(self, hit):
        kind = hit[0]
        if kind == 'open':
            self.open_url(hit[1])
        elif kind == 'refresh':
            self.refresh()
        elif kind == 'log':
            self.tail_log(hit[1])
        elif kind == 'choose':
            self.choose(hit[1])
        elif kind == 'show':
            self.choose(hit[1], in_strip=True)

    def order(self):
        return [r['spec'] for r in self.model['picker']]

    def move(self, step):
        order = self.order()
        if not self.model['picking']:  # the run view has nothing to select: the arrows scroll
            self.scroll += step * 3
            self.follow_selection = False
        elif order:
            sel = self.model['selected']
            i = order.index(sel) if sel in order else -1
            self.model['selected'] = order[max(0, min(len(order) - 1, i + step))]
            self.follow_selection = True

    def on_key(self, key, height):
        m = self.model
        if self.log_choice:
            choice, self.log_choice = self.log_choice, []
            self.status_line = ('', 0.0)
            if key.isdigit() and 1 <= int(key) <= len(choice):
                self.tail_log(choice[int(key) - 1])
            return
        if key in ('q', '\x03'):
            raise SystemExit
        if key in ('down', 'j'):
            self.move(1)
        elif key in ('up', 'k'):
            self.move(-1)
        elif key in ('pgdn', 'pgup'):
            self.scroll += height // 2 if key == 'pgdn' else -(height // 2)
            self.follow_selection = False
        elif key == 'r':
            self.refresh()
        elif key == 's':
            self.pick_open = not self.pick_open
            m['picking'] = self.pick_open or m['spec'] is None
            m['selected'] = m['spec'] if m['picking'] else None
        elif key == 'esc':
            if self.pick_open:
                self.pick_open = False
                m['picking'] = m['spec'] is None
                m['selected'] = None
            elif self.chosen is not None:
                self.chosen, self.chosen_in_strip = None, False
                self.refresh()
        elif m['picking']:
            if key in ('enter', 'o') and m['selected'] is not None:
                self.choose(m['selected'])
        elif key in ('right', 'tab', 'left', 'backtab'):
            self.switch(1 if key in ('right', 'tab') else -1)
        elif key == 'g':
            self.go_to_run()
        elif key in ('enter', 'o'):
            self.open_spec()
        elif key == 'l':
            self.ask_log()

    def on_mouse(self, button, col, row):
        if button in (64, 65):
            self.scroll += -3 if button == 64 else 3
            self.follow_selection = False
        elif button == 0:
            y = row if row < self.head else row + self.scroll
            if 0 <= y < len(self.lines):
                hit = hit_at(self.lines[y], col)
                if hit:
                    self.act(hit)

    def render(self, model, width):
        return render(model, width)

    def hints(self, picking):
        return PICK_HINTS if picking else RUN_HINTS

    def draw(self):
        try:  # the tty's own size: COLUMNS and LINES may be the size before the split
            cols, rows = os.get_terminal_size(sys.stdout.fileno())
        except OSError:
            cols, rows = shutil.get_terminal_size((80, 24))
        height = max(1, rows - 1)
        with self.lock:
            m = self.model
            order = self.order()
            if m['picking'] and order and m['selected'] not in order:
                m['selected'] = m['spec'] if m['spec'] in order else order[0]
            self.lines, self.spans, self.head = self.render(m, cols)
            picking = m['picking']
        head = min(self.head, height - 1)
        rows_left = height - head
        span = self.spans.get(self.model['selected']) if picking else None
        if self.follow_selection and span:
            top, bottom = span[0] - head, span[1] - head
            if top < self.scroll:
                self.scroll = top
            elif bottom >= self.scroll + rows_left:
                self.scroll = min(top, bottom - rows_left + 1)
        self.scroll = max(0, min(self.scroll, max(0, len(self.lines) - head - rows_left)))
        view = self.lines[:head] + self.lines[head + self.scroll:head + self.scroll + rows_left]
        text, until = self.status_line
        if not text or time.time() > until:
            text = self.hints(picking)
        out = [f'\x1b[{i + 1};1H\x1b[2K' + (paint(view[i]) if i < len(view) else '') for i in range(height)]
        out.append(f'\x1b[{height + 1};1H\x1b[2K' + paint(fit([Seg(text, dim=True, flex=True)], cols)))
        sys.stdout.write(''.join(out))
        sys.stdout.flush()
        return height

    def main(self):
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        signal.signal(signal.SIGWINCH, lambda *_: self.wake())
        sys.stdout.write(f'\x1b]0;{self.TITLE}\x07\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h\x1b[2J')
        tty.setcbreak(fd)
        threading.Thread(target=self.loop, daemon=True).start()
        try:
            while True:
                height = self.draw()
                ready, _, _ = select.select([fd, self.wake_r], [], [], STATUS_S)
                if self.wake_r in ready:
                    os.read(self.wake_r, 1024)
                if fd in ready:
                    for ev in parse_input(os.read(fd, 4096).decode('utf-8', 'replace')):
                        if ev[0] == 'key':
                            self.on_key(ev[1], height)
                        else:
                            self.on_mouse(*ev[1:])
                if self.status_line[0] and time.time() > self.status_line[1]:
                    self.status_line = ('', 0.0)
        except (SystemExit, KeyboardInterrupt):
            pass
        finally:
            sys.stdout.write('\x1b[?1000l\x1b[?1006l\x1b[?25h\x1b[?1049l')
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def main():
    ap = argparse.ArgumentParser(description='One drive-spec run, for a Rex pane.')
    ap.add_argument('--block', help='the Rex block to follow: the run it drives')
    ap.add_argument('--session', default=os.environ.get('REX_SESSION'), help='the Rex session holding --block')
    ap.add_argument('--repos', help='more repo folders whose runs the picker lists, comma-separated')
    ap.add_argument('--timeline', metavar='LOG', help="follow an agent's stream-json log as a timestamped timeline")
    args = ap.parse_args()
    if args.timeline:
        follow_timeline(args.timeline)
        return
    repos = [os.path.abspath(os.path.expanduser(r.strip())) for r in (args.repos or '').split(',') if r.strip()]
    App(args.block, args.session, repos).main()


if __name__ == '__main__':
    main()
