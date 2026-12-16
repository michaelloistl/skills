import json
import os
import tempfile
import unittest

import implement_spec_view as v

dsv = v.dsv
NOW = 1_797_417_000.0


def stamp(t):
    return v.time.strftime('%Y-%m-%dT%H:%M:%S.000Z', v.time.gmtime(t))


def user(content, at=NOW):
    return {'type': 'user', 'timestamp': stamp(at), 'message': {'role': 'user', 'content': content}}


def says(*blocks, at=NOW):
    return {'type': 'assistant', 'timestamp': stamp(at), 'message': {'role': 'assistant', 'content': [
        {'type': 'text', 'text': b} if isinstance(b, str) else b for b in blocks]}}


def use(name, uid='t', /, **inp):
    return {'type': 'tool_use', 'id': uid, 'name': name, 'input': inp}


def result(id, value):
    return user([{'type': 'tool_result', 'tool_use_id': id, 'content': [{'type': 'text', 'text': json.dumps(value)}]}])


def command(args):
    return user(f'<command-message>implement-spec</command-message>\n<command-name>/implement-spec</command-name>\n'
                f'<command-args>{args}</command-args>')


def issue(key, title, gh, blocked_by=(), parent='FOL-1', kind='unstarted'):
    return {'id': key, 'title': title, 'parentId': parent, 'statusType': kind, 'url': f'https://linear.app/x/issue/{key}',
            'attachments': [{'url': f'https://github.com/o/r/issues/{gh}'}],
            'relations': {'blocks': [], 'blockedBy': [{'id': b} for b in blocked_by]}}


def run_of(*lines):
    run = v.Run()
    for line in lines:
        run.take(line)
    return run


READS = [
    command('FOL-1'),
    says(use('mcp__linear__get_issue', 'a', id='FOL-1'), use('mcp__linear__list_issues', 'b', parentId='FOL-1')),
    result('a', issue('FOL-1', 'Spec: Export', 10, parent=None)),
    result('b', {'issues': [{'id': 'FOL-4', 'title': 'T3: Guide'}, {'id': 'FOL-3', 'title': 'T2: Team'},
                            {'id': 'FOL-2', 'title': 'T1: Rates'}]}),
    says(use('mcp__linear__get_issue', 'c', id='FOL-2'), use('mcp__linear__get_issue', 'd', id='FOL-3'),
         use('mcp__linear__get_issue', 'e', id='FOL-4')),
    result('c', issue('FOL-2', 'T1: Rates', 12)),
    result('d', issue('FOL-3', 'T2: Team', 13, ['FOL-2'])),
    result('e', issue('FOL-4', 'T3: Guide', 14, ['FOL-3'])),
]


def agent(id, desc, state='running', prompt='', parent=None, started=NOW - 600):
    return {'id': id, 'desc': desc, 'prompt': prompt, 'role': v.role_of({'desc': desc, 'prompt': prompt}), 'parent': parent,
            'state': state, 'started': started, 'last': NOW - 60, 'action': ('tool', 'Edit a.rb'), 'report': 'All green.',
            'log': '/l'}


class SpecRefTest(unittest.TestCase):
    def test_the_command_names_a_linear_key_or_a_github_issue(self):
        self.assertEqual([v.spec_ref(a) for a in ('FOL-2505', '#12', '12', 'https://github.com/o/r/issues/12 with a PR',
                                                  'https://linear.app/x/issue/FOL-3/some-title', 'the export spec', '')],
                         ['FOL-2505', '#12', '#12', '#12', 'FOL-3', '', ''])


class RunTest(unittest.TestCase):
    def test_tickets_come_from_the_tracker_reads_blockers_first(self):
        run = run_of(*READS)
        self.assertEqual([(t['id'], t['gh'], t['blockers']) for t in run.tickets()],
                         [('FOL-2', 12, []), ('FOL-3', 13, ['FOL-2']), ('FOL-4', 14, ['FOL-3'])])
        self.assertEqual(run.issues['FOL-1']['title'], 'Spec: Export')

    def test_a_result_saved_to_a_file_is_read_from_it(self):
        with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as f:
            json.dump({'issues': [{'id': 'FOL-2', 'title': 'One'}]}, f)
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(v.issue_records(f'Output too large (90KB). Full output saved to: {f.name}\n\nPreview')[0]['id'], 'FOL-2')
        self.assertEqual(v.issue_records('not json'), [])

    def test_canceled_tickets_are_left_out_and_a_saved_state_counts(self):
        run = run_of(*READS, says(use('mcp__linear__save_issue', id='FOL-4', state='Canceled'),
                                  use('mcp__linear__save_issue', id='FOL-2', state='Done')))
        self.assertEqual([(t['id'], t['closed']) for t in run.tickets()], [('FOL-2', True), ('FOL-3', False)])

    def test_the_steps_follow_what_the_session_does(self):
        run = run_of(*READS)
        steps = []
        for block in (use('Bash', command='B=agent/spec-10\ngit worktree add -b $B .claude/worktrees/s origin/main'),
                      use('Agent', description='Implement T1', prompt=''), use('Skill', skill='code-review'),
                      use('Bash', command='gh pr ready 5'), use('Bash', command='git worktree remove x')):
            run.take(says(block))
            steps.append(max(run.seen, key=v.STEPS.index))
        self.assertEqual(steps, ['branch', 'build', 'review', 'hand over', 'clean up'])
        self.assertEqual(run.branch, 'agent/spec-10')

    def test_a_worktree_removed_before_the_review_is_not_the_clean_up(self):
        run = run_of(*READS, says(use('Bash', command='git worktree remove old')))
        self.assertEqual(run.seen, set())

    def test_the_same_spec_again_resumes_the_run_and_another_starts_over(self):
        run = run_of(*READS, command('FOL-1'))
        self.assertEqual(len(run.tickets()), 3)
        run.take(command('FOL-9'))
        self.assertEqual((run.ref, run.tickets()), ('FOL-9', []))

    def test_nothing_is_read_before_the_command(self):
        run = run_of(says('hello'), user('implement-spec is a skill'))
        self.assertFalse(run.found)

    def test_the_branch_name(self):
        self.assertEqual([v.new_branch(c) for c in (
            'git worktree add --no-track -b a/b .claude/w origin/main', 'git checkout -b x', 'git switch -c "y"',
            'git worktree add -b $(name) w', 'git worktree add --detach w', 'git branch -a')],
            ['a/b', 'x', 'y', '', '', ''])


class AgentTest(unittest.TestCase):
    def test_roles(self):
        for desc, prompt, role in (('Implement T1 groups', '', 'implementer'), ('Merge T1, open draft PR', '', 'merger'),
                                   ('Review PR 5002', '', 'reviewer'), ('Fix review findings', '', 'fixer'),
                                   ('Explore the importer', '', 'explorer'), ('T4', 'You are the merger.', 'merger'),
                                   ('Standards', '', 'agent')):
            self.assertEqual(v.role_of({'desc': desc, 'prompt': prompt}), role, desc)

    def test_the_hand_back_ends_an_agent_until_it_gets_a_new_message(self):
        report = json.dumps(says(use('SubagentHandback', 'h', message='## Done\nAll green.')))
        delivered = json.dumps(result('h', {'success': True}))
        self.assertEqual(v.handback([report, delivered, '{"type": "api-request"}']), '## Done\nAll green.')
        self.assertIsNone(v.handback([report, delivered, json.dumps(user('One more thing'))]))
        self.assertIsNone(v.handback([json.dumps(says(use('Bash', command='ls')))]))
        self.assertEqual(v.first_line('\n- **Branch:** `x`'), 'Branch: x')
        self.assertEqual(v.first_line('#4962 is built'), '#4962 is built')

    def test_states(self):
        def state(finished=False, tail=(), report=None, notice=None, last=NOW - 60):
            return v.agent_state(finished, list(tail), report, notice, last, NOW)
        waiting = {'status': 'completed', 'at': NOW - 59, 'waiting': True}
        self.assertEqual(state(), 'running')
        self.assertEqual(state(report='x'), 'done')
        self.assertEqual(state(finished=True, notice=waiting), 'waiting')
        self.assertEqual(state(notice=waiting, last=NOW - 1), 'running')  # it wrote since
        self.assertEqual(state(notice={**waiting, 'waiting': False}), 'done')
        self.assertEqual(state(notice={'status': 'killed', 'at': NOW - 59, 'waiting': False}), 'stopped')
        self.assertEqual(state(tail=['[Request interrupted by user]']), 'stopped')
        self.assertEqual(state(last=NOW - 7200), 'stopped')

    def test_a_notice_says_when_an_agent_waits_on_its_own_work(self):
        run = run_of(*READS, {'type': 'queue-operation', 'timestamp': stamp(NOW), 'content':
                     '<task-notification>\n<task-id>a1</task-id>\n<tool-use-id>t</tool-use-id>\n<status>completed</status>\n'
                     '<summary>Agent "Merge T1" is waiting on its own background work</summary>'})
        self.assertTrue(run.notices['a1']['waiting'])

    def test_agents_are_read_from_the_sessions_folder(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, 's', 'subagents'))
        base = os.path.join(d, 's', 'subagents', 'agent-')
        for aid, at in (('old', NOW - 500), ('new', NOW + 5)):
            with open(f'{base}{aid}.meta.json', 'w') as f:
                json.dump({'description': 'Implement T1', 'toolUseId': 'u'}, f)
            with open(f'{base}{aid}.jsonl', 'w') as f:
                f.write(json.dumps(user('Go', at)) + '\n' + json.dumps(says(use('Bash', command='ls'), at=at)) + '\n')
        run = run_of(command('FOL-1'), says(use('Agent', 'u', description='Implement T1', prompt='Ticket #12')))
        agents = v.read_agents(os.path.join(d, 's.jsonl'), run, v.time.time())
        self.assertEqual([(a['id'], a['role'], a['prompt']) for a in agents], [('new', 'implementer', 'Ticket #12')])


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.tickets = run_of(*READS).tickets()

    def states(self, *agents, **kw):
        return [(t['state'], t['waiting_on']) for t in v.board(self.tickets, list(agents), **kw)[0]]

    def test_a_ticket_is_built_then_merged_and_frees_the_next(self):
        self.assertEqual(self.states(agent('1', 'Implement T1')), [('building', []), ('todo', ['FOL-2']), ('todo', ['FOL-3'])])
        built = agent('1', 'Implement T1', 'done')
        self.assertEqual(self.states(built)[:2], [('built', []), ('todo', ['FOL-2'])])
        self.assertEqual(self.states(built, agent('2', 'Merge T1'))[0], ('merging', []))
        self.assertEqual(self.states(built, agent('2', 'Merge T1', 'done'))[:2], [('merged', []), ('todo', [])])
        self.assertEqual(self.states(built, merges=['agent/issue-12-rates'])[0], ('merged', []))
        self.assertEqual(self.states(agent('1', 'Implement T1', 'stopped'))[0], ('stopped', []))

    def test_agents_join_the_ticket_their_description_or_prompt_names(self):
        agents = [agent('1', 'Implement FOL-3'), agent('2', 'Implement team', prompt='Your ticket: #13. It follows #12.'),
                  agent('3', 'Find the form', parent='1'), agent('4', 'Review PR 12', prompt='#13'),
                  agent('5', 'Fix review findings', prompt='See #12')]
        self.assertEqual(v.assign(agents, self.tickets), {'1': ['FOL-3'], '2': ['FOL-3'], '3': ['FOL-3'], '4': [], '5': []})
        self.assertEqual([a['id'] for a in v.board(self.tickets, agents)[1]], ['4', '5'])

    def test_a_github_specs_tickets_come_from_the_plan(self):
        tickets = v.plan_tickets({'slices': [{'number': 12, 'title': 'One', 'state': 'closed'},
                                             {'number': 13, 'title': 'Two', 'state': 'todo', 'blockers': [12]}]})
        board, _ = v.board(tickets, [agent('1', 'Implement #13')])
        self.assertEqual([(t['id'], t['state']) for t in board], [('#12', 'done'), ('#13', 'building')])

    def test_the_run_state(self):
        idle, live = {'status': 'idle'}, [agent('1', 'Implement T1')]
        self.assertEqual(v.run_state(None, live, set(), ''), 'ended')
        self.assertEqual(v.run_state(idle, live, set(), ''), 'working')
        self.assertEqual(v.run_state({'status': 'shell'}, [], set(), ''), 'working')
        self.assertEqual(v.run_state(idle, [], {'review'}, ''), 'waiting')
        self.assertEqual(v.run_state(idle, [], {'hand over'}, 'All merged.'), 'done')
        self.assertEqual(v.run_state(idle, [], {'hand over'}, 'Shall I merge it?'), 'waiting')


class RenderTest(unittest.TestCase):
    def text(self, width=90, says_='T1 is merged.', state='working', agents=(), **kw):
        tickets, others = v.board(run_of(*READS).tickets(), list(agents))
        run = {'ref': 'FOL-1', 'title': 'Spec: Export', 'url': 'https://linear.app/x', 'state': state,
               'seen': {'branch', 'build'}, 'says': says_, 'last': NOW - 30, 'pr_url': 'https://github.com/o/r/pull/5',
               'branch': 'agent/spec-10', 'repo_url': 'https://github.com/o/r', 'tickets': tickets, 'others': others,
               'agents': list(agents)}
        m = {'run': run, 'now': NOW, 'loading': False, 'error': None, 'following': 'r · session x',
             'prs': {run['pr_url']: {'state': 'OPEN', 'isDraft': True}}, **kw}
        lines, _, _ = v.render(m, width)
        for line in lines:
            self.assertEqual(v.cw(dsv.plain(line)), width, dsv.plain(line))
        self.lines = lines
        return '\n'.join(dsv.plain(line) for line in lines)

    def test_the_run_its_steps_tickets_and_agents(self):
        agents = [agent('1', 'Implement T1', 'done'), agent('2', 'Merge T1', 'done'), agent('3', 'Implement T2'),
                  agent('4', 'Review PR 5')]
        out = self.text(agents=agents)
        for part in ('spec FOL-1   PR #5 draft', 'Spec: Export', ' WORKING   build · 2 agents running', 'updated 30s ago',
                     '✓ read   – explore   ✓ branch   ▶ build   ○ review', '1/3 merged', '─ ✓ FOL-2 #12 ', '⤷ merger  9m  ✓ done 1m ago',
                     'All green.', '─ ● FOL-3 #13 ', '⤷ implementer  10m', 'Edit a.rb', ' after FOL-3 ─╮', 'OTHER AGENTS  1',
                     '─ ● Review PR 5 '):
            self.assertIn(part, out)
        hits = {seg.hit for line in self.lines for seg in line if seg.hit}
        self.assertLessEqual({('log', '3'), ('log', '4'), ('open', 'https://linear.app/x/issue/FOL-3'),
                              ('open', 'https://github.com/o/r/issues/13')}, hits)

    def test_every_line_fits_a_narrow_pane(self):
        self.text(width=44, agents=[agent('1', 'Implement T1'), agent('2', 'Check ' + 'x' * 80)])

    def test_a_question_waits_on_you(self):
        self.assertIn('▲ Shall I open the PR?', self.text(says_='Built. Shall I open the PR?', state='waiting'))
        self.assertIn('YOUR MOVE', self.text(state='waiting'))

    def test_a_session_with_no_run_says_how_to_start_one(self):
        self.assertIn('no implement-spec run yet', self.text(run=None))


class SessionTest(unittest.TestCase):
    def test_the_pid_gives_the_session_and_its_transcript_wherever_it_lies(self):
        config = tempfile.mkdtemp()
        os.makedirs(os.path.join(config, 'sessions'))
        os.makedirs(os.path.join(config, 'projects', '-r-worktree'))
        with open(os.path.join(config, 'sessions', '7.json'), 'w') as f:
            json.dump({'sessionId': 'abc', 'status': 'idle'}, f)
        path = os.path.join(config, 'projects', '-r-worktree', 'abc.jsonl')
        open(path, 'w').close()
        self.assertEqual(v.session_record(7, [config]), ({'sessionId': 'abc', 'status': 'idle'}, config))
        self.assertEqual(v.session_record(8, [config]), (None, None))
        self.assertEqual(v.transcript_of('abc', config), path)
        self.assertIsNone(v.transcript_of('nope', config))


if __name__ == '__main__':
    unittest.main()
