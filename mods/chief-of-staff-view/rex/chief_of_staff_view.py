#!/usr/bin/env python3
"""chief-of-staff-view for Rex: the issues a Claude or pi session works, as a tree, in a Rex split.

Follows one Rex block (--block, the pane it was split from), finds the Claude or pi session running there, and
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
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', '..', 'drive-spec-view', 'rex'))
import drive_spec_view as dsv  # noqa: E402
from drive_spec_view import Seg, ago, bar, blank, card, fit, hit_at, paint, parse_time  # noqa: E402

TICK_S = 2
FOLLOW_S = 5
GH_S = 60
GH_MERGED_S = 10 * 60  # an open issue whose PR merged waits on a person's QA: it changes slowly
GH_RETRY_S = 2 * 60
QUIET_S = 5 * 60
STALE_S = 60 * 60  # an agent silent this long has stopped, whatever its meta says
GH_WORKERS = 6
CLAUDE = os.path.expanduser('~/.claude')  # the default config folder; others are CLAUDE_CONFIG_DIRs like ~/.claude-on
PI = os.environ.get('PI_CODING_AGENT_DIR') or os.path.expanduser('~/.pi/agent')  # pi's agent folder

REF = re.compile(r'(?:#|\bPR\s*#?|\bspec\s*#?|\bissue\s*#?)(\d+)\b', re.I)
LINEAR_KEY = re.compile(r'\b([A-Z][A-Z0-9]{1,9}-\d+)\b')  # a Linear issue's key, like FOL-1428
LINEAR_S = 10 * 60  # a key with no synced GitHub issue yet is looked up again after this
CLOSES = re.compile(r'\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)', re.I)
REFS = re.compile(r'\b(?:refs?|references?)\s+#(\d+)', re.I)  # a repo that closes issues by hand: `Refs #4574`
LINKED_BATCH = 50  # issues per GraphQL read of their cross-referencing PRs
ACTIVE = ('running', 'waiting')

# ── data ────────────────────────────────────────────────────────────────────


def config_dirs():
    """Every Claude config folder on this machine: `~/.claude`, `$CLAUDE_CONFIG_DIR`, and each `~/.claude-*` with
    sessions, one per account."""
    dirs = [CLAUDE, os.environ.get('CLAUDE_CONFIG_DIR') or ''] + sorted(glob.glob(CLAUDE + '-*'))
    out = []
    for d in dirs:
        if d and os.path.isdir(os.path.join(d, 'sessions')) and d not in out:
            out.append(d)
    return out


def config_of(transcript, pi=PI):
    """The config folder a transcript sits in: pi's agent folder for a pi session, else the part before
    `/projects/`."""
    if transcript and transcript.startswith(pi.rstrip('/') + '/'):
        return pi
    return transcript.split('/projects/')[0] if transcript and '/projects/' in transcript else CLAUDE


def transcript_of(session_id, cwd, config=CLAUDE):
    """A session's transcript: `<config>/projects/<cwd, / and . as ->/<id>.jsonl`."""
    return os.path.join(config, 'projects', re.sub(r'[/.]', '-', cwd), f'{session_id}.jsonl')


def session_of_pid(pid, configs=None):
    """The Claude session a process runs, as (session id, cwd, config folder), from Claude Code's
    `<config>/sessions/<pid>.json` in whichever config folder, so account, the process uses."""
    for config in configs if configs is not None else config_dirs():
        try:
            with open(os.path.join(config, 'sessions', f'{pid}.json')) as f:
                j = json.load(f)
        except (OSError, ValueError):
            continue
        if j.get('sessionId') and j.get('cwd'):
            return j['sessionId'], j['cwd'], config
    return None


def pi_session_of_pid(pid, pi=PI):
    """The pi session a process runs, as (session id, cwd, session file), from `<pi>/pids/<pid>.json`, which the
    pi extension `../pi/chief-of-staff-view.ts` writes when a session starts."""
    try:
        with open(os.path.join(pi, 'pids', f'{pid}.json')) as f:
            j = json.load(f)
    except (OSError, ValueError):
        return None
    if j.get('sessionId') and j.get('cwd') and j.get('sessionFile'):
        return j['sessionId'], j['cwd'], j['sessionFile']
    return None


def pi_header(transcript):
    """A pi session file's header, `{type: session, id, cwd}`, else None: a Claude transcript has none."""
    try:
        with open(transcript) as f:
            j = json.loads(f.readline())
    except (OSError, ValueError):
        return None
    return j if isinstance(j, dict) and j.get('type') == 'session' and j.get('id') else None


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


def interrupted(lines):
    """Whether an agent's log ends on an interrupt: such an agent stops without its meta saying it finished."""
    for line in reversed(lines[-5:]):
        if '[Request interrupted by user' in line:
            return True
    return False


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
            tail = dsv.tail_lines(log, 60_000)
            action = dsv.last_action(tail)
            started = first_time(log)
        except (OSError, ValueError):
            continue
        out[aid] = {'id': aid, 'desc': m.get('description') or '?', 'parent': m.get('parentAgentId'),
                    'depth': m.get('spawnDepth') or 1,
                    'finished': bool(m.get('finished')) or interrupted(tail) or time.time() - last > STALE_S,
                    'started': started, 'last': last, 'action': action}
    return out


GH_CMD = re.compile(r'\bgh\s+(?:issue|pr)\s+\w+\s+#?(\d+)\b|\brepos/[^/\s]+/[^/\s]+/(?:issues|pulls)/(\d+)\b')


def question_of(text):
    """The question a reply ends on: the last sentence ending in `?` in its last paragraph that has one, or ''."""
    for para in reversed([p for p in re.split(r'\n\s*\n', text or '') if p.strip()][-2:]):
        hits = re.findall(r'[^.?!\n]*\?', ' '.join(para.split()))
        if hits:
            return hits[-1].strip()
    return ''


class Tail:
    """Reads a transcript as it grows, handing each new whole line's record to `take`; starts over on a new path."""

    def __init__(self):
        self.path, self.offset = None, 0
        self.reset()

    def reset(self):
        pass

    def take(self, j):
        pass

    def feed(self, path):
        if path != self.path:
            self.path, self.offset = path, 0
            self.reset()
        try:
            with open(path, 'rb') as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return False
        end = data.rfind(b'\n') + 1  # whole lines only: the last may still be written
        self.offset += end
        for line in data[:end].splitlines():
            try:
                self.take(json.loads(line))
            except (ValueError, AttributeError, TypeError):
                continue
        return True


def pi_text(content):
    """A pi message's text: its string content, or its text parts joined."""
    if isinstance(content, str):
        return content
    return '\n'.join(c.get('text') or '' for c in content or [] if isinstance(c, dict) and c.get('type') == 'text')


class Turns(Tail):
    """The session's own turns, read from its transcript as it grows: one per prompt you typed, with the issue and
    PR numbers the prompt names and its `gh` commands touch, whether it ended, and, when it ended on a question,
    that question. Work the session does itself, with no subagent, shows through these. Reads a Claude transcript
    or a pi session file."""

    def reset(self):
        self.turns, self.cur = [], None

    def read(self, path):
        if not self.feed(path):
            return {}
        last = self.turns[-1] if self.turns else None
        out = {}
        for t in self.turns:
            if t['refs']:
                out[t['id']] = {**t, 'refs': sorted(t['refs'], key=t['refs'].index),
                                'finished': t['finished'] or time.time() - t['last'] > STALE_S,
                                'question': t['question'] if t is last and t['finished'] else ''}
        return out

    def prompt(self, uid, text, at):
        text = ' '.join(text.split())
        self.cur = {'id': 'turn-' + (uid or str(len(self.turns))), 'desc': 'you: ' + text[:120],
                    'parent': None, 'depth': 1, 'finished': False, 'started': at or 0, 'last': at or 0,
                    'action': None, 'refs': [int(n) for n in REF.findall(text)], 'question': '', 'main': True}
        self.turns.append(self.cur)

    def tool(self, name, cmd):
        t = self.cur
        t['question'] = ''
        for a, b in GH_CMD.findall(cmd):
            n = int(a or b)
            if n not in t['refs']:
                t['refs'].append(n)
        t['action'] = ('tool', f'{name} {" ".join(cmd.split())}'.strip())

    def take_pi(self, j, at):
        m = j.get('message') or {}
        if m.get('role') == 'user':
            self.prompt(j.get('id'), pi_text(m.get('content')), at)
            return
        t = self.cur
        if not t or m.get('role') != 'assistant' or not isinstance(m.get('content'), list):
            return
        t['last'] = at or t['last']
        t['finished'] = m.get('stopReason') in ('stop', 'aborted', 'error', 'length')
        for c in m['content']:
            if not isinstance(c, dict):
                continue
            if c.get('type') == 'toolCall':
                self.tool(c.get('name'), str((c.get('arguments') or {}).get('command') or ''))
            elif c.get('type') == 'text' and c.get('text', '').strip():
                t['question'] = question_of(c['text'])
        if m.get('stopReason') == 'aborted':
            t['question'] = ''

    def take(self, j):
        if j.get('isSidechain'):
            return
        m = j.get('message') or {}
        at = parse_time(j.get('timestamp') or '')
        if j.get('type') == 'message':
            return self.take_pi(j, at)
        if j.get('type') == 'user' and isinstance(m.get('content'), str) and \
                (j.get('origin') or {}).get('kind') == 'human' and not j.get('isMeta'):
            self.prompt(j.get('uuid'), m['content'], at)
            return
        t = self.cur
        if t and j.get('type') == 'user' and '[Request interrupted by user' in json.dumps(m.get('content')):
            t['finished'] = True  # interrupted: the turn ends with no end_turn
            return
        if not t or j.get('type') != 'assistant' or not isinstance(m.get('content'), list):
            return
        t['last'] = at or t['last']
        t['finished'] = m.get('stop_reason') == 'end_turn'
        for c in m['content']:
            if c.get('type') == 'tool_use':
                self.tool(c.get('name'), str((c.get('input') or {}).get('command') or ''))
            elif c.get('type') == 'text' and c.get('text', '').strip():
                t['question'] = question_of(c['text'])


PI_LIVE = ('queued', 'running', 'pending')


def launch_text(args):
    """What a pi `subagent` launch asks for: a direct child's task, each parallel or chained task, a resume's
    message, or a workflow script."""
    parts = [args.get('task'), args.get('message'), args.get('workflowScript')]
    for key in ('tasks', 'chain'):
        parts += [t.get('task') for t in args.get(key) or [] if isinstance(t, dict)]
    return '\n'.join(p for p in parts if isinstance(p, str) and p.strip())


def first_line(text, n=120):
    line = next((x for x in (text or '').splitlines() if x.strip()), '')
    return ' '.join(line.split())[:n]


def launch_desc(args, text):
    """A pi launch's one line: a workflow's mission title or lane keys, else its task's first line."""
    if args.get('workflowScript') or args.get('workflow'):
        mission = args.get('mission') if isinstance(args.get('mission'), dict) else {}
        lanes = [str(x.get('key')) for x in (args.get('preflight') or {}).get('lanes') or [] if isinstance(x, dict)]
        named = mission.get('title') or mission.get('summary') or ', '.join(lanes)
        return f'workflow: {first_line(named)}' if named else 'workflow'
    return first_line(text) or args.get('agent') or ''


def pi_step_action(step):
    """A pi-subagents status step's last action: its current tool, else its latest finished one."""
    if step.get('currentTool'):
        return ('tool', f'{step["currentTool"]} {" ".join(str(step.get("currentToolArgs") or "").split())}'.strip())
    recent = [r for r in step.get('recentTools') or [] if isinstance(r, dict)]
    if recent:
        return ('tool', f'{recent[-1].get("tool")} {" ".join(str(recent[-1].get("args") or "").split())}'.strip())
    out = [x for x in step.get('recentOutput') or [] if isinstance(x, str) and x.strip()]
    return ('text', ' '.join(out[-1].split())) if out else None


def ms(v):
    return v / 1000 if isinstance(v, (int, float)) and v else 0


def pi_run_agents(call, now, read=dsv.read_json, isdir=os.path.isdir):
    """The agents of one pi `subagent` launch: the run, and with several steps each step under it. A launch with an
    async run reads its `status.json`; one whose run folder is gone, or whose foreground result is in, finished."""
    args, res = call['args'], call.get('result')
    details = (res or {}).get('details') or {}
    aid = details.get('runId') or details.get('asyncId') or call['id']
    text = launch_text(args)
    desc = launch_desc(args, text) or details.get('mode') or 'subagent'
    refs = [int(n) for n in REF.findall(desc)] or [int(n) for n in REF.findall(text)]
    run_dir = details.get('asyncDir')
    status = read(os.path.join(run_dir, 'status.json')) if run_dir else None
    status = status if isinstance(status, dict) else None
    steps = [s for s in (status or {}).get('steps') or [] if isinstance(s, dict)]
    started = ms((status or {}).get('startedAt')) or call['at']
    if status:
        finished = status.get('state') not in PI_LIVE
        last = max(ms(status.get('lastActivityAt')), ms(status.get('lastUpdate')), ms(status.get('endedAt'))) or started
    elif res:
        finished = res.get('error') or not (run_dir and isdir(run_dir))
        last = res['at'] or started
    else:
        finished, last = False, call['at']
    finished = bool(finished) or now - last > STALE_S
    run = {'id': aid, 'desc': desc, 'parent': None, 'depth': 1, 'refs': refs, 'finished': finished,
           'started': started, 'last': last, 'action': pi_step_action(steps[0]) if len(steps) == 1 else None}
    out = {aid: run}
    if len(steps) > 1:
        for i, s in enumerate(steps):
            s_started = ms(s.get('startedAt')) or started
            s_last = max(ms(s.get('lastActivityAt')), ms(s.get('endedAt'))) or s_started
            cid = f'{aid}/{i}'
            out[cid] = {'id': cid, 'desc': s.get('description') or s.get('label') or s.get('workflowKey') or
                        s.get('agent') or f'step {i + 1}', 'parent': aid, 'depth': 2,
                        'finished': finished or s.get('status') not in PI_LIVE, 'started': s_started,
                        'last': s_last, 'action': pi_step_action(s)}
    return out


class PiAgents(Tail):
    """A pi session's subagents, from its `subagent` launches and their results in its session file, and each async
    run's `status.json` in pi-subagents' run folder."""

    def reset(self):
        self.calls = {}

    def take(self, j):
        if j.get('type') != 'message':
            return
        m = j.get('message') or {}
        at = parse_time(j.get('timestamp') or '') or 0
        if m.get('role') == 'assistant':
            for c in m.get('content') or []:
                if isinstance(c, dict) and c.get('type') == 'toolCall' and c.get('name') == 'subagent':
                    args = c.get('arguments') or {}
                    if args.get('action') in (None, 'resume') and (args.get('action') or launch_text(args)
                                                                    or args.get('agent') or args.get('workflow')):
                        self.calls[c.get('id')] = {'id': c.get('id'), 'args': args, 'at': at, 'result': None}
        elif m.get('role') == 'toolResult' and m.get('toolCallId') in self.calls:
            self.calls[m['toolCallId']]['result'] = {'details': m.get('details') or {}, 'at': at,
                                                     'error': bool(m.get('isError'))}

    def read(self, path, now):
        if not self.feed(path):
            return {}
        out = {}
        for call in self.calls.values():
            out.update(pi_run_agents(call, now))
        return out


def refs_of(agent, agents, linear=None):
    """The issue and PR numbers an agent's description names, else its nearest parent's. A turn of the session's
    own, and a pi run, carries its numbers. A Linear key (`FOL-1428`) counts as the GitHub issue it's synced with,
    once `linear` maps it."""
    def named(a):
        nums = list(a['refs']) if 'refs' in a else [int(n) for n in REF.findall(a['desc'])]
        for k in LINEAR_KEY.findall(a.get('desc') or ''):
            n = (linear or {}).get(k)
            if n and n not in nums:
                nums.append(n)
        return nums
    seen = set()
    while agent and agent['id'] not in seen:
        seen.add(agent['id'])
        nums = named(agent)
        if nums or 'refs' in agent:
            return nums
        agent = agents.get(agent['parent'])
    return []


def linear_keys(agents):
    """Every Linear key the agents' descriptions name."""
    return {k for a in agents.values() for k in LINEAR_KEY.findall(a.get('desc') or '')}


def linear_due(entry, now):
    """Whether to look up a Linear key's GitHub issue: once found never again; not found, every 10 minutes."""
    return not entry or (not entry.get('n') and now - entry['at'] > LINEAR_S)


def parse_gh(j, subs=(), pull=None):
    """An issue or PR from `gh api repos/<repo>/issues/<n>`: kind, state (open, draft, merged, closed), the issues
    a PR's body closes, the ones it refs (`Refs #n`), the Linear keys its title and body name, and an issue's sub-issues. `pull`, an open PR's `…/pulls/<n>`, says whether it conflicts
    with its base."""
    pr = j.get('pull_request')
    state = 'merged' if pr and pr.get('merged_at') else j.get('state') or '?'
    if pr and state == 'open' and j.get('draft'):
        state = 'draft'
    return {'n': j['number'], 'title': j.get('title') or '', 'kind': 'pr' if pr else 'issue', 'state': state,
            'closes': [int(x) for x in CLOSES.findall(j.get('body') or '')] if pr else [],
            'refs': [int(x) for x in REFS.findall(j.get('body') or '')] if pr else [],
            'linear': list(dict.fromkeys(LINEAR_KEY.findall(f"{j.get('title') or ''}\n{j.get('body') or ''}")))
            if pr else [],
            'subs': [{'n': x['number'], 'state': x.get('state') or '?', 'title': x.get('title') or ''} for x in subs],
            'url': j.get('html_url'), 'conflict': (pull or {}).get('mergeable_state') == 'dirty'}


def parse_linked_pr(node):
    """A PR from a GraphQL `PullRequest` node, in `parse_gh`'s shape."""
    state = 'merged' if node.get('state') == 'MERGED' else (node.get('state') or '?').lower()
    if state == 'open' and node.get('isDraft'):
        state = 'draft'
    body = node.get('body') or ''
    return {'n': node['number'], 'title': node.get('title') or '', 'kind': 'pr', 'state': state,
            'closes': [int(x) for x in CLOSES.findall(body)], 'refs': [int(x) for x in REFS.findall(body)],
            'linear': list(dict.fromkeys(LINEAR_KEY.findall(f"{node.get('title') or ''}\n{body}"))),
            'subs': [], 'url': node.get('url'), 'conflict': node.get('mergeable') == 'CONFLICTING'}


def parse_linked(data, repo):
    """The PRs in `repo` that each issue's timeline says cross-reference it and whose body closes or refs it, from
    `linked_prs`' GraphQL answer. A PR that only mentions the issue doesn't count."""
    out = []
    for alias, issue in ((((data or {}).get('data') or {}).get('repository')) or {}).items():
        if not issue or not alias.startswith('i'):
            continue
        n = int(alias[1:])
        for node in ((issue.get('timelineItems') or {}).get('nodes')) or []:
            src = (node or {}).get('source') or {}
            if 'number' not in src or ((src.get('repository') or {}).get('nameWithOwner') or '').lower() != \
                    repo.lower():
                continue
            pr = parse_linked_pr(src)
            if n in pr['closes'] or n in pr['refs']:
                out.append(pr)
    return list({p['n']: p for p in out}.values())


def linked_prs(repo, issues):
    """The PRs that close or ref any of `issues`, from their timelines' cross-references: one GraphQL read per
    50 issues. [] when gh fails."""
    owner, name = repo.split('/', 1)
    pr = 'number title body state isDraft mergeable url repository { nameWithOwner }'
    out = []
    for i in range(0, len(issues), LINKED_BATCH):
        fields = ' '.join(f'i{n}: issue(number: {n}) {{ timelineItems(itemTypes: [CROSS_REFERENCED_EVENT], last: 50) '
                          f'{{ nodes {{ ... on CrossReferencedEvent {{ source {{ ... on PullRequest {{ {pr} }} }} }} }} }} }}'
                          for n in issues[i:i + LINKED_BATCH])
        query = f'query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}'
        try:
            data = json.loads(dsv.run(['gh', 'api', 'graphql', '-f', f'query={query}', '-F', f'owner={owner}',
                                       '-F', f'name={name}'], timeout=30))
        except (RuntimeError, ValueError):
            continue
        out += parse_linked(data, repo)
    return out


def find_linear(repo, key):
    """The GitHub issue a Linear issue is synced with: the one whose `linear[bot]` link-back comment names `key`.
    None when there's none, False when gh fails."""
    try:
        found = json.loads(dsv.run(['gh', 'api', '-X', 'GET', 'search/issues', '-f',
                                    f'q=repo:{repo} "{key}" is:issue in:comments'], timeout=30))
        for item in (found.get('items') or [])[:5]:
            comments = json.loads(dsv.run(['gh', 'api', f'repos/{repo}/issues/{item["number"]}/comments'],
                                          timeout=30))
            for c in comments:
                body = c.get('body') or ''
                if (c.get('user') or {}).get('login') == 'linear[bot]' and f'/{key}/' in body:
                    m = re.search(r'href="([^"]*/' + re.escape(key) + r'/[^"]*)"', body)
                    if m:
                        LINEAR_URLS[key] = m.group(1)
                    return item['number']
        return None
    except (RuntimeError, ValueError, KeyError, AttributeError):
        return False


def gh_due(entry, now, merged=False):
    """Whether to read an issue or PR again: never once merged or closed, else every minute, or 10 after a failure.
    `merged`, an open issue whose work has merged and waits on QA (phase `close`), every 10 minutes."""
    if not entry:
        return True
    g = entry.get('gh')
    if g and g['state'] in ('merged', 'closed') and all(s['state'] == 'closed' for s in g['subs']):
        return False
    return now - entry['at'] > (GH_RETRY_S if entry.get('failed') else GH_MERGED_S if merged else GH_S)


def pr_homes(gh, linear=None):
    """Each PR's issue: the first its body closes, else the first it refs (`Refs #n`), else the GitHub issue synced
    with the first Linear key its title or body names (on-vantage's PRs ref the issue or name the key, `FOL-2272.`,
    and leave closing to a person)."""
    out = {}
    for n, g in gh.items():
        if not g or g['kind'] != 'pr':
            continue
        refs = g['closes'] or g.get('refs') or []
        home = refs[0] if refs else \
            next(((linear or {}).get(k) for k in g.get('linear', []) if (linear or {}).get(k)), None)
        if home and home != n:
            out[n] = home
    return out


def build_items(agents, gh, runs, session_id, now, linear=None):
    """One item per issue the session's agents name, newest activity first.

    A PR whose body closes or refs an issue, or names its Linear key, joins that issue. Agents naming no number go to one `other` item. An item's
    `phase` is `working` while an agent or its drive-spec run runs, `yours` while it waits on the user (a run's
    question, an open PR, or an open issue nothing works on), `close` while its issue is open after its own PR merged,
    else `done`.
    """
    home = pr_homes(gh, linear)
    items = {}
    for a in agents.values():
        nums = refs_of(a, agents, linear)
        key = home.get(nums[0], nums[0]) if nums else 'other'
        it = items.setdefault(key, {'key': key, 'agents': [], 'refs': set()})
        it['agents'].append(a)
        it['refs'].update(nums)
    out = []
    for key, it in items.items():
        g = gh.get(key) if key != 'other' else None
        own = {n for n, k in home.items() if k == key}  # the PRs that close or ref it or name its Linear key
        prs = [gh[n] for n in sorted(it['refs'] | own) if gh.get(n) and gh[n]['kind'] == 'pr' and n != key]
        prs.sort(key=lambda p: (p['n'] in own, p['n']))  # its own PRs last, so the card shows the latest of them
        started = min(a['started'] for a in it['agents'])
        run = runs.get(key) if key != 'other' else None
        if run and run.get('session_id') != session_id and \
                (parse_time(run.get('updated_at') or '') or 0) < started - 3600:
            run = None  # an older run of the same spec, from before this session took it up
        agents_sorted = sorted(it['agents'], key=lambda a: a['started'])
        running = [a for a in agents_sorted if not a['finished']]
        run_live = bool(run) and run.get('state') in ACTIVE
        open_prs = sorted((p for p in prs if p['state'] in ('open', 'draft')), key=lambda p: p['n'] not in own)
        waits_on = None
        asks = [a['question'] for a in it['agents'] if a.get('question')]
        if run and run.get('state') == 'waiting' and run.get('question'):
            phase, ask = 'yours', 'drive-spec asks: ' + ' '.join(run['question'].split())
        elif asks:
            phase, ask = 'yours', 'session asks: ' + asks[-1]
        elif running or run_live:
            phase, ask = 'working', ''
        elif key == 'other':
            phase, ask = 'done', ''
        elif open_prs:
            p = open_prs[0]
            phase, ask = 'yours', f'PR #{p["n"]} {p["state"]}: ' + \
                ('resolve its merge conflicts' if p.get('conflict') else 'review and merge')
            waits_on = open_prs[0]
        elif g and g['kind'] == 'issue' and g['state'] == 'open' and \
                any(p['state'] == 'merged' and p['n'] in own for p in prs):
            p = next(p for p in reversed(prs) if p['state'] == 'merged' and p['n'] in own)
            lin = next((k for k, n in sorted((linear or {}).items()) if n == key), None)
            phase, ask = 'close', f'PR #{p["n"]} merged: check {lin}, then close it in Linear' if lin else \
                f'PR #{p["n"]} merged but #{key} is still open: check it, then close it'
        elif g and g['state'] in ('open', 'draft'):
            phase, ask = 'yours', 'PR conflicts with its base: resolve its merge conflicts' if g.get('conflict') else \
                f'{"PR" if g["kind"] == "pr" else "issue"} open, nothing working on it'
        elif not g:
            phase, ask = 'working' if running else 'done', ''
        else:
            phase, ask = 'done', ''
        last = max([a['last'] for a in it['agents']] + [parse_time((run or {}).get('updated_at') or '') or 0])
        out.append({'key': key, 'gh': g, 'prs': prs, 'run': run, 'agents': agents_sorted, 'running': running,
                    'phase': phase, 'ask': ask, 'waits_on': waits_on, 'last': last, 'first': started,
                    'linear': next((k for k, n in sorted((linear or {}).items()) if n == key), None)})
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

# Each phase: its section title, glyph and colour, in the order the sections stand.
PHASES = {'working': ('WORKING', '●', 'success'), 'yours': ('YOUR MOVE', '▲', 'warning'),
          'close': ('TO CLOSE', '◆', 'merged'), 'done': ('DONE', '✓', 'done')}
STATE_BG = {'open': 'success', 'draft': 'inactive', 'merged': 'merged'}
FIRST = object()  # App.selected before the first draw
LABEL_W = 10  # the structure block's label column: `⚙ run`, `PR`, `slices`


def state_color(kind, state):
    """open green, draft grey, merged purple; closed is done (blue) for an issue and failed (red) for a PR."""
    return STATE_BG.get(state) or ('done' if kind == 'issue' and state == 'closed' else 'error')


def state_chip(kind, state):
    return Seg(f' {state} ', fg='ink', bg=state_color(kind, state), bold=True)


def pr_chips(pr):
    """A PR's state chip, then a red `conflict` chip while it conflicts with its base."""
    return [state_chip('pr', pr['state'])] + \
        ([Seg(' '), Seg(' conflict ', fg='ink', bg='error', bold=True)] if pr.get('conflict') else [])


def kind_of(it):
    g = it['gh']
    if it['key'] == 'other':
        return 'OTHER'
    if g and g['kind'] == 'pr':
        return 'PR'
    if not g:
        return ''  # not read yet: kind unknown
    return 'SPEC' if g['subs'] or it['run'] else 'ISSUE'


def title_of(it):
    if it['key'] == 'other':
        return 'Work that names no issue'
    return it['gh']['title'] if it['gh'] else it['agents'][0]['desc']


def action_text(a):
    return a['action'][1] if a.get('action') else ''


def tag(segs, hit):
    for s in segs:
        s.hit = s.hit or hit
    return segs


NUM = re.compile(r'#(\d+)')
LINKABLE = re.compile(r'#(\d+)|\b([A-Z][A-Z0-9]{1,9}-\d+)\b')
LINEAR_URLS = {}  # Linear key: its issue's page, from the link-back comment, filled as keys are found


def issue_url(n, repo, gh=None):
    """An issue's or PR's page: gh's URL once read, else /issues/<n>, which GitHub sends on to a PR."""
    g = (gh or {}).get(n)
    return (g or {}).get('url') or (f'https://github.com/{repo}/issues/{n}' if repo else None)


def linked(text, repo, gh=None, **style):
    """`text` as segments in `style`, each `#n`, and each Linear key with a known issue, in it a terminal hyperlink (OSC 8): the terminal underlines it on
    hover and opens it on cmd+click, and a plain click acts on the row it sits in."""
    out, at = [], 0
    for m in LINKABLE.finditer(text):
        url = issue_url(int(m.group(1)), repo, gh) if m.group(1) else LINEAR_URLS.get(m.group(2))
        if m.group(2) and not url:
            continue  # a key not known as a Linear issue stays text
        if m.start() > at:
            out.append(Seg(text[at:m.start()], **style))
        out.append(Seg(m.group(0), **{**style, 'fg': 'suggestion', 'flex': False}, link=url))
        at = m.end()
    if at < len(text):
        out.append(Seg(text[at:], **style))
    return out


def number(n, repo, gh=None, **style):
    url = issue_url(n, repo, gh)
    return Seg(f'#{n}', **style, link=url)


def label(text, color='subtle'):
    return Seg(f'{text:<{LABEL_W}}', fg=color, bold=True)


def structure(it, inner_w, selected, repo=None, gh=None):
    """The card's branches on one grid: a label column, then a number or step, a title, and a state chip at the
    right edge. The drive-spec run, each PR, then a spec's slices: a progress row, and one row per slice while the
    card is selected."""
    rows = []
    subs = (it['gh'] or {}).get('subs') or []
    done = sum(s['state'] == 'closed' for s in subs)
    run = it['run']
    if run:
        state = run.get('state') or '?'
        step = run.get('step') or '?'
        where = f'step {dsv.STEPS.index(step) + 1}/{len(dsv.STEPS)} · {step}' if step in dsv.STEPS else step
        rows.append([label('run', 'claude'), Seg(where, bold=True, flex=True),
                     Seg('   enter opens it' if selected else '', fg='claude'), Seg('', fill=True), Seg(' '),
                     Seg(f' {state} ', fg='ink', bg=dsv.STATE_COLOR.get(state, 'inactive'), bold=True)])
    for p in it['prs']:
        rows.append([label('PR'), number(p['n'], repo, gh, fg='suggestion', bold=True), Seg(' '),
                     *linked(p['title'], repo, gh, flex=True), Seg('', fill=True), Seg(' '),
                     *pr_chips(p)])
    if subs:
        tail = f'  {done}/{len(subs)} closed'
        rows.append([label('slices'), Seg(bar(done, len(subs), max(4, min(24, inner_w - LABEL_W - len(tail)))),
                                          fg='success' if done == len(subs) else 'suggestion'),
                     Seg(tail, bold=True)])
        if selected:
            for s in subs:
                closed = s['state'] == 'closed'
                rows.append([Seg(' ' * (LABEL_W - 2)), Seg('✓ ' if closed else '○ ', fg='success' if closed else 'subtle'),
                             number(s['n'], repo, gh, fg='suggestion' if not closed else 'subtle', bold=not closed),
                             Seg(' '), *linked(s['title'], repo, gh, dim=closed, flex=True), Seg('', fill=True),
                             Seg(' '), Seg(f' {s["state"]} ', fg=state_color('issue', s['state']), bold=True)])
    return rows


def item_card(it, width, now, selected, reading, repo=None, gh=None):
    """One issue as a card in its phase's colour, white and double-bordered while selected: kind and number in the
    top border, state and age at its right; then the title, what waits on you or what runs, its branches, and while
    selected its agents."""
    _, glyph, color = PHASES[it['phase']]
    kind, g = kind_of(it), it['gh']
    border = 'white' if selected else color if it['phase'] != 'done' else 'subtle'
    inner_w = width - 6
    title = [Seg(glyph, fg=color, bold=True), Seg(' ')]
    pr = it.get('waits_on') or (it['prs'][-1] if it['prs'] else None)
    if kind == 'PR':  # a PR with no issue: the issue slot says so, the PR takes the PR slot
        title.append(Seg('no issue', fg='subtle', bold=True))
        pr = g
    elif it['key'] == 'other':
        title.append(Seg(kind, fg='subtle', bold=True))
    else:
        title += ([Seg(kind, fg='subtle', bold=True), Seg(' ')] if kind else []) + \
            [number(it['key'], repo, gh, fg=color, bold=True), Seg(' ')]
        if it.get('linear'):  # the Linear issue it's synced with
            title += [Seg(it['linear'], fg='subtle', bold=True, link=LINEAR_URLS.get(it['linear'])), Seg(' ')]
        title.append(state_chip('issue', g['state']) if g else Seg('reading…' if reading else 'not read', dim=True))
    if pr:  # the PR the item waits on, else its latest
        title += [Seg(' · ', fg='subtle'), Seg('PR ', fg='subtle', bold=True),
                  number(pr['n'], repo, gh, fg=color, bold=True), Seg(' '), *pr_chips(pr)]
    right = [Seg(ago(now - it['last']), fg='subtle')]
    inner = [linked(t, repo, gh, bold=True, dim=not g and it['key'] != 'other')
             for t in dsv.wrap(title_of(it), inner_w, 2)]
    if it['ask']:
        inner.append([Seg('→ ', fg='warning', bold=True), *linked(it['ask'], repo, gh, fg='warning', flex=True)])
    for a in it['running']:
        quiet = now - a['last']
        inner.append([Seg('● ', fg='success'), *linked(a['desc'], repo, gh, bold=True, flex=True), Seg('', fill=True),
                      Seg(f' quiet {ago(quiet)}' if quiet > QUIET_S else '', fg='error'),
                      Seg(f' {ago(now - a["started"])}', fg='subtle')])
        inner.append([Seg('  ↳ ', fg='subtle'), Seg(action_text(a) or '…', dim=True, flex=True)])
    rows = structure(it, inner_w, selected, repo, gh)
    if rows:
        inner.append([])
        inner += rows
    if selected and it['agents']:
        inner += [[], [label('agents')]]
        for a in it['agents']:
            mark = Seg('● ', fg='success') if not a['finished'] else Seg('✓ ', fg='subtle')
            inner.append([Seg(time.strftime('%H:%M', time.localtime(a['started'])) + '  ', fg='subtle'),
                          Seg('  ' * (a['depth'] - 1)), mark, *linked(a['desc'], repo, gh, dim=a['finished'], flex=True),
                          Seg('', fill=True), Seg(f' {ago(a["last"] - a["started"])}', fg='subtle')])
    return card(inner, width, border, title, right, 'double' if selected else 'round', pad=False)


def read_usage(config=CLAUDE):
    """An account's plan usage as its Claude Code status line last saw it, from `<config>/rate-limits.json`:
    `{rate_limits: {five_hour, seven_day}, at}`, else None."""
    try:
        with open(os.path.join(config, 'rate-limits.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def usage_line(usage, width, now):
    """The plan's limits: the current 5-hour session and this week, each a bar, the share used and when it resets."""
    limits = (usage or {}).get('rate_limits') or {}
    segs = [Seg(' ')]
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


def render(items, width, now, selected, header, reading=False, repo=None, gh=None, usage=None):
    """The list view: a header, then one section per phase (WORKING, YOUR MOVE, DONE), each a stack of item cards.
    `selected` is an item's key. Returns (lines, spans, head): each item's first and last line by key, and how many
    lines stay put above the scroll."""
    width = max(40, width)
    counts = {p: sum(i['phase'] == p for i in items) for p in PHASES}
    lines = [fit([Seg(' ✱ ', fg='claude', bold=True), Seg('chief of staff', fg='claude', bold=True),
                  Seg(f'  {header}', dim=True, flex=True), Seg('', fill=True)] +
                 [Seg(f'{g} {counts[p]}  ', fg=c, bold=True) for p, (_, g, c) in PHASES.items()
                  if counts[p] or p != 'close'], width)]
    limits = usage_line(usage, width, now)
    if limits:
        lines.append(limits)
    lines.append(blank(width))
    head = len(lines)
    spans = {}
    for phase, (name, glyph, color) in PHASES.items():
        group = [(i, it) for i, it in enumerate(items) if it['phase'] == phase]
        if not group and phase in ('close', 'done'):
            continue
        lines.append(fit([Seg(f' {name}', fg=color, bold=True), Seg(f'  {len(group)}', dim=True)], width))
        if not group:
            lines.append(fit([Seg('   none', dim=True)], width))
        for _, it in group:
            top = len(lines)
            k = it['key']
            lines += [tag(line, ('row', k)) for line in item_card(it, width, now, k == selected, reading, repo, gh)]
            spans[k] = (top, len(lines) - 1)
        lines.append(blank(width))
    return lines, spans, head


def order(items):
    """Items in the order their cards stand: by phase section, then newest first by when the session took the item
    up. Activity leaves the order alone, so cards hold still while agents work."""
    rank = {p: k for k, p in enumerate(PHASES)}
    return sorted(items, key=lambda i: (rank[i['phase']], -i['first'], str(i['key'])))


# ── the app ─────────────────────────────────────────────────────────────────

LIST_HINTS = '↑↓ select · ⏎ open run or issue · o open on GitHub · r refresh · q quit'
RUN_HINTS = 'esc back · ←→ switch run · ⏎ open PR · ⌘-click a # to open it · q quit'


class App:
    def __init__(self, block, session, transcript):
        self.block, self.rex_session = block, session
        self.transcript, self.session_id, self.cwd = transcript, None, os.getcwd()
        self.pi = False
        if transcript:
            head = pi_header(transcript)
            self.pi = bool(head)
            self.session_id = head['id'] if head else os.path.basename(transcript)[:-len('.jsonl')]
            self.cwd = cwd_of(transcript) or self.cwd
        self.common, self.repo = '', None
        self.usage_cache = {}  # agent log: ((mtime, size), its latest limits)
        self.lock = threading.Lock()
        self.turns = Turns()  # the session's own turns, read as its transcript grows
        self.pi_agents = PiAgents()  # a pi session's subagents, read as its session file grows
        self.wake_r, self.wake_w = os.pipe()
        self.items, self.gh, self.runs = [], {}, {}
        self.linear = {}  # Linear key: {'n': its synced GitHub issue or None, 'at'}
        self.gh_loading = False
        # selected: an item's key, None while every card is collapsed, FIRST until the first draw picks the top one
        self.selected, self.scroll, self.follow_selection = FIRST, 0, False
        self.selected_phase = None  # the open card's (key, phase) at the last draw
        self.lines, self.spans, self.head = [], {}, 0
        self.status_line, self.lost = ('', 0.0), ''
        self.run_view = None  # a drive_spec_view App while a spec's run is open

    def wake(self):
        os.write(self.wake_w, b'.')

    def say(self, text):
        self.status_line = (text, time.time() + 6)
        self.wake()

    def follow(self):
        """The Claude or pi session in the followed pane, through its foreground process."""
        if not self.block:
            return
        try:
            process = dsv.rex_call('block.method', {'block_id': self.block, 'method': 'process'},
                                   self.rex_session or self.block)
        except (RuntimeError, ValueError) as err:
            self.lost = f'lost the followed pane: {err}'
            return
        pid = (process.get('foreground') or {}).get('pid')
        found, pi = (session_of_pid(pid), False) if pid else (None, False)
        if pid and not found:
            found, pi = pi_session_of_pid(pid), True
        if not found:
            self.lost = 'no Claude or pi session in the followed pane'
            return
        sid, cwd, where = found
        self.lost = ''
        if sid != self.session_id:
            with self.lock:
                self.session_id, self.cwd, self.pi = sid, cwd, pi
                self.transcript = where if pi else transcript_of(sid, cwd, where)
                self.common, self.repo, self.selected, self.scroll = '', None, FIRST, 0

    def fetch_gh(self, nums, keys=()):
        """Reads each due number's issue or PR, and a PR's closed or reffed issue, with gh; off the tick thread.
        First it finds the GitHub issue each due Linear key is synced with. Each round's issues bring the PRs that
        close or ref them, in one GraphQL read."""
        if self.gh_loading or not (nums or keys):
            return
        self.gh_loading = True

        def work():
            try:
                if not self.repo:
                    self.repo = dsv.run(['gh', 'repo', 'view', '--json', 'nameWithOwner', '-q', '.nameWithOwner'],
                                        cwd=self.cwd, timeout=30).strip()
                todo = list(nums)
                if keys:
                    with ThreadPoolExecutor(GH_WORKERS) as pool:
                        found = list(pool.map(lambda k: find_linear(self.repo, k), keys))
                    with self.lock:
                        for k, n in zip(keys, found):
                            if n is not False:  # False: the search failed; look again next tick
                                self.linear[k] = {'n': n, 'at': time.time()}
                        todo += [n for n in found if n and n not in todo and gh_due(self.gh.get(n), time.time())]
                while todo:  # a round of parallel reads, then the issues those PRs close or ref
                    with ThreadPoolExecutor(GH_WORKERS) as pool:
                        got = list(pool.map(self.read_gh, todo))
                    issues = [g['n'] for g in got if g and g['kind'] == 'issue']
                    linked = linked_prs(self.repo, issues) if issues else []
                    with self.lock:
                        for n, g in zip(todo, got):
                            old = (self.gh.get(n) or {}).get('gh')
                            self.gh[n] = {'gh': g or old, 'at': time.time(), 'failed': g is None}
                        for p in linked:
                            if p['n'] not in todo:
                                self.gh[p['n']] = {'gh': p, 'at': time.time(), 'failed': False}
                        todo = sorted({c for g in got if g for c in g['closes'] + g['refs'] if c not in self.gh})
                    self.wake()
            except RuntimeError as err:
                self.say(f'gh: {err}')
            finally:
                self.gh_loading = False
                self.wake()

        threading.Thread(target=work, daemon=True).start()

    def read_gh(self, n):
        """One issue or PR, with an issue's sub-issues; None when gh fails."""
        try:
            j = json.loads(dsv.run(['gh', 'api', f'repos/{self.repo}/issues/{n}'], timeout=30))
            subs = []
            if not j.get('pull_request') and (j.get('sub_issues_summary') or {}).get('total'):
                subs = json.loads(dsv.run(['gh', 'api', f'repos/{self.repo}/issues/{n}/sub_issues'], timeout=30))
            pull = None
            if j.get('pull_request') and j.get('state') == 'open':
                pull = json.loads(dsv.run(['gh', 'api', f'repos/{self.repo}/pulls/{n}'], timeout=30))
            return parse_gh(j, subs, pull)
        except (RuntimeError, ValueError, KeyError):
            return None

    def tick(self):
        now = time.time()
        transcript = self.transcript
        if self.pi:
            agents = self.pi_agents.read(transcript, now) if transcript else {}
        else:
            agents = read_agents(transcript) if transcript and os.path.exists(transcript) else {}
        if transcript:
            agents.update(self.turns.read(transcript))
        if not self.common:
            self.common = dsv.common_dir_of(self.cwd)
        runs = read_runs(self.common) if self.common else {}
        with self.lock:
            gh = {n: e['gh'] for n, e in self.gh.items() if e['gh']}
            linear = {k: e['n'] for k, e in self.linear.items() if e.get('n')}
            self.items = order(build_items(agents, gh, runs, self.session_id, now, linear))
            self.runs = runs
            nums = {n for a in agents.values() for n in refs_of(a, agents, linear)}
            nums |= {h for n, h in pr_homes(gh, linear).items() if n in nums}
            merged = {it['key'] for it in self.items if it['phase'] == 'close'}
            due = [n for n in sorted(nums) if gh_due(self.gh.get(n), now, n in merged)]
            keys = linear_keys(agents) | {k for n, g in gh.items() if n in nums and g['kind'] == 'pr'
                                          for k in g.get('linear', [])}
            keys = [k for k in sorted(keys) if linear_due(self.linear.get(k), now)]
        self.fetch_gh(due, keys)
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
        return next((it for it in self.items if it['key'] == self.selected), None)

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
        keys = [it['key'] for it in self.items]
        if keys:
            i = keys.index(self.selected) + step if self.selected in keys else 0
            self.selected = keys[max(0, min(len(keys) - 1, i))]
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
            if hit and hit[0] != 'open':  # links open on cmd+click, through the terminal
                self.run_view.act(hit)
        elif hit and hit[0] == 'row':  # a click selects, or collapses the selected card; ⏎ opens, ⌘-click a link
            self.selected = None if hit[1] == self.selected else hit[1]

    # ── drawing

    def usage(self, now):
        """The followed session's account's limits: its status line's file, merged with the latest readings in the
        repo's drive-spec agent logs, as headless agents draw no status line."""
        return dsv.merge_usage(read_usage(config_of(self.transcript)), *dsv.log_usages(self.common, now, self.usage_cache))

    def header(self):
        if self.lost:
            return self.lost
        where = os.path.basename(self.cwd)
        kind = 'pi session' if self.pi else 'session'
        return f'{where} · {kind} {self.session_id[:8]}' if self.session_id else f'{where} · no session'

    def collapse_done(self):
        """Close the open card once its item moves to DONE: its work is over."""
        it = self.current()
        was = self.selected_phase
        if it and it['phase'] == 'done' and was and was[0] == it['key'] and was[1] != 'done':
            self.selected = None
        self.selected_phase = (it['key'], it['phase']) if it and self.selected is not None else None

    def anchor(self, height):
        """The card at the top of the scrolled view, and how far into it the view starts: a redraw puts it back there,
        so a card growing or moving above it leaves the view still. At the top the view stays at the top."""
        if not self.spans or self.run_view or self.scroll <= 0:
            return None
        y = min(self.head, height - 1) + self.scroll
        for key, (top, bottom) in self.spans.items():
            if top <= y <= bottom or y < top:
                return key, y - top
        return None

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
                keys = [it['key'] for it in self.items]
                if self.selected is not None and self.selected not in keys:  # its item left: take the top one
                    self.selected = keys[0] if keys else None
                self.collapse_done()
                anchor = self.anchor(height)
                gh = {n: e['gh'] for n, e in self.gh.items() if e['gh']}
                self.lines, self.spans, self.head = render(self.items, cols, now, self.selected, self.header(),
                                                           self.gh_loading, self.repo, gh,
                                                           self.usage(now))
                if anchor and anchor[0] in self.spans:  # hold the card at the top of the view where it was
                    self.scroll = self.spans[anchor[0]][0] - self.head + anchor[1]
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
        self.follow_selection = False  # once, after a key moved the selection: a card moving later leaves the view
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
    ap = argparse.ArgumentParser(description='The issues a Claude or pi session works, for a Rex pane.')
    ap.add_argument('--block', help='the Rex block whose Claude or pi session to follow')
    ap.add_argument('--session', help="the block's Rex session, when it isn't this one")
    ap.add_argument('--transcript', help="a session's transcript (.jsonl) to show, in place of following a block")
    args = ap.parse_args()
    if not args.block and not args.transcript:
        ap.error('pass --block or --transcript')
    App(args.block, args.session, args.transcript).main()


if __name__ == '__main__':
    main()
