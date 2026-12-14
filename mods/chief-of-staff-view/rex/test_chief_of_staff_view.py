import json
import shutil
import subprocess
import os
import tempfile
import time
import unittest

import chief_of_staff_view as v
from drive_spec_view import cw, hit_at, plain


def link_at(line, col):
    x = 0
    for s in line:
        if x <= col < x + cw(s.text):
            return s.link
        x += cw(s.text)

NOW = 1_800_000_000.0


def iso(t):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))


def agent(aid, desc, parent=None, finished=True, started=NOW - 600, last=NOW - 60, depth=1, action=None):
    return {'id': aid, 'desc': desc, 'parent': parent, 'depth': depth, 'finished': finished,
            'started': started, 'last': last, 'action': action}


def gh(n, kind='issue', state='open', closes=(), subs=(), title=None):
    return {'n': n, 'title': title or f'title {n}', 'kind': kind, 'state': state, 'closes': list(closes),
            'subs': [{'n': s, 'state': st, 'title': f'slice {s}'} for s, st in subs], 'url': f'https://x/{n}'}


class SessionTest(unittest.TestCase):
    def test_a_pids_session_file_names_the_session_and_its_folder(self):
        main, other = tempfile.mkdtemp(), tempfile.mkdtemp()  # two config folders, one per account
        os.makedirs(os.path.join(main, 'sessions'))
        os.makedirs(os.path.join(other, 'sessions'))
        with open(os.path.join(other, 'sessions', '42.json'), 'w') as f:
            json.dump({'pid': 42, 'sessionId': 'abc', 'cwd': '/Users/me/Dev/app.x'}, f)
        self.assertEqual(v.session_of_pid(42, [main, other]), ('abc', '/Users/me/Dev/app.x', other))
        self.assertIsNone(v.session_of_pid(43, [main, other]))
        t = v.transcript_of('abc', '/Users/me/Dev/app.x', other)
        self.assertEqual(t, os.path.join(other, 'projects', '-Users-me-Dev-app-x', 'abc.jsonl'))
        self.assertEqual(v.config_of(t), other)
        with open(os.path.join(other, 'rate-limits.json'), 'w') as f:
            json.dump({'rate_limits': {}, 'at': 1}, f)
        self.assertEqual(v.read_usage(other)['at'], 1)
        self.assertIsNone(v.read_usage(main))

    def test_subagents_come_from_their_meta_and_transcript(self):
        d = tempfile.mkdtemp()
        t = os.path.join(d, 's.jsonl')
        open(t, 'w').close()
        os.makedirs(os.path.join(d, 's', 'subagents'))
        base = os.path.join(d, 's', 'subagents', 'agent-a1')
        with open(base + '.meta.json', 'w') as f:
            json.dump({'description': 'Fix #576', 'parentAgentId': 'a0', 'spawnDepth': 2, 'finished': False}, f)
        with open(base + '.jsonl', 'w') as f:
            f.write(json.dumps({'type': 'user', 'timestamp': iso(NOW - 100)}) + '\n')
            f.write(json.dumps({'type': 'assistant', 'message': {'content': [
                {'type': 'tool_use', 'name': 'Bash', 'input': {'description': 'Run the tests'}}]}}) + '\n')
        self.assertEqual(v.cwd_of(t), None)
        a = v.read_agents(t)['a1']
        self.assertEqual((a['desc'], a['parent'], a['depth'], a['finished'], a['started']),
                         ('Fix #576', 'a0', 2, False, NOW - 100))
        self.assertEqual(a['action'], ('tool', 'Bash Run the tests'))
        with open(base + '.jsonl', 'a') as f:  # interrupted: it stops, though its meta never says it finished
            f.write(json.dumps({'type': 'user', 'message': {'content': [
                {'type': 'text', 'text': '[Request interrupted by user]'}]}}) + '\n')
        self.assertTrue(v.read_agents(t)['a1']['finished'])
        with open(base + '.jsonl', 'w') as f:
            f.write(json.dumps({'type': 'user', 'timestamp': iso(NOW - 100)}) + '\n')
        os.utime(base + '.jsonl', (time.time() - v.STALE_S - 1,) * 2)  # silent an hour: stopped
        self.assertTrue(v.read_agents(t)['a1']['finished'])


class GroupTest(unittest.TestCase):
    def test_an_agent_names_numbers_or_takes_its_parents(self):
        agents = {'p': agent('p', 'Drive spec #567'), 'c': agent('c', 'Explore the slices', parent='p'),
                  'r': agent('r', 'Review PR 596 and issue 576'), 'x': agent('x', 'Tidy the README')}
        self.assertEqual(v.refs_of(agents['c'], agents), [567])
        self.assertEqual(v.refs_of(agents['r'], agents), [596, 576])
        self.assertEqual(v.refs_of(agents['x'], agents), [])

    def test_gh_reads_kind_state_closes_and_sub_issues(self):
        pr = v.parse_gh({'number': 580, 'title': 't', 'state': 'open', 'draft': True, 'body': 'Closes #567',
                         'pull_request': {'merged_at': None}, 'html_url': 'u'})
        self.assertEqual((pr['kind'], pr['state'], pr['closes']), ('pr', 'draft', [567]))
        merged = v.parse_gh({'number': 577, 'state': 'closed', 'pull_request': {'merged_at': iso(NOW)}})
        self.assertEqual(merged['state'], 'merged')
        issue = v.parse_gh({'number': 567, 'state': 'open', 'body': 'Fixes #1'},
                           [{'number': 569, 'state': 'closed', 'title': 's'}])
        self.assertEqual((issue['kind'], issue['closes'], issue['subs'][0]['n']), ('issue', [], 569))
        self.assertFalse(pr['conflict'])
        self.assertTrue(v.parse_gh({'number': 580, 'state': 'open', 'pull_request': {}},
                                   pull={'mergeable_state': 'dirty'})['conflict'])

    def test_merged_and_closed_are_read_once_open_every_minute(self):
        self.assertTrue(v.gh_due(None, NOW))
        self.assertFalse(v.gh_due({'gh': gh(1, state='closed'), 'at': 0}, NOW))
        self.assertTrue(v.gh_due({'gh': gh(1, state='closed', subs=[(2, 'open')]), 'at': 0}, NOW))
        self.assertTrue(v.gh_due({'gh': gh(1), 'at': NOW - v.GH_S - 1}, NOW))
        self.assertFalse(v.gh_due({'gh': None, 'at': NOW - v.GH_S - 1, 'failed': True}, NOW))
        self.assertFalse(v.gh_due({'gh': gh(1), 'at': NOW - v.GH_S - 1}, NOW, merged=True))
        self.assertTrue(v.gh_due({'gh': gh(1), 'at': NOW - v.GH_MERGED_S - 1}, NOW, merged=True))

    def items(self, agents, ghs=(), runs=None):
        return {i['key']: i for i in v.build_items({a['id']: a for a in agents}, {g['n']: g for g in ghs},
                                                   runs or {}, 'me', NOW)}

    def test_a_pr_closing_an_issue_joins_it_and_unnamed_work_is_other(self):
        items = self.items([agent('a', 'Fix #576'), agent('b', 'Review PR 596'), agent('c', 'Tidy up')],
                           [gh(576), gh(596, 'pr', closes=[576])])
        self.assertEqual(set(items), {576, 'other'})
        self.assertEqual([p['n'] for p in items[576]['prs']], [596])
        self.assertEqual(items['other']['phase'], 'done')

    def test_a_linear_key_counts_as_its_synced_github_issue(self):
        agents = [agent('a', 'Implement FOL-2268 answer panel kinds'), agent('b', 'Look at ADR-0031')]
        self.assertEqual(v.linear_keys({x['id']: x for x in agents}), {'FOL-2268', 'ADR-0031'})
        items = {i['key']: i for i in v.build_items({x['id']: x for x in agents}, {4513: gh(4513)}, {}, 'me', NOW,
                                                    {'FOL-2268': 4513})}
        self.assertEqual(set(items), {4513, 'other'})
        self.assertEqual(items[4513]['linear'], 'FOL-2268')
        text = '\n'.join(plain(l) for l in v.render(v.order(list(items.values())), 100, NOW, None, 'h')[0])
        self.assertIn('ISSUE #4513 FOL-2268  open', text)
        self.assertTrue(v.linear_due(None, NOW))
        self.assertFalse(v.linear_due({'n': 4513, 'at': 0}, NOW))
        self.assertFalse(v.linear_due({'n': None, 'at': NOW - 60}, NOW))
        self.assertTrue(v.linear_due({'n': None, 'at': NOW - v.LINEAR_S - 1}, NOW))

    def test_a_pr_naming_a_linear_key_joins_its_issue_and_a_merge_asks_to_close_it(self):
        pr = v.parse_gh({'number': 4538, 'title': 'Leave out a time row', 'state': 'closed',
                         'body': '## Summary\n\nFOL-2272. A time row, see FOL-2272 and FOL-9',
                         'pull_request': {'merged_at': iso(NOW)}})
        self.assertEqual(pr['linear'], ['FOL-2272', 'FOL-9'])
        agents = {'a': agent('a', 'PR #4538 Q59 wording'), 'b': agent('b', 'Check #4538 beside #4542', 'a')}
        items = {i['key']: i for i in v.build_items(agents, {4538: pr, 4530: gh(4530), 4542: gh(4542, 'pr', 'merged')},
                                                    {}, 'me', NOW,
                                                    {'FOL-2272': 4530})}
        self.assertEqual(set(items), {4530})
        self.assertEqual([p['n'] for p in items[4530]['prs']], [4542, 4538])  # its own PR last: the card's PR
        self.assertEqual((items[4530]['phase'], items[4530]['ask']),
                         ('close', 'PR #4538 merged: check FOL-2272, then close it in Linear'))
        text = '\n'.join(plain(l) for l in v.render(v.order(list(items.values())), 100, NOW, None, 'h')[0])
        self.assertIn(' TO CLOSE  1', text)
        self.assertIn('◆ ISSUE #4530 FOL-2272  open  · PR #4538  merged', text)

    def test_an_issue_left_open_after_its_closing_pr_merged_is_to_close(self):
        items = self.items([agent('a', 'Fix #576'), agent('b', 'Look at #577, see #590')],
                           [gh(576), gh(596, 'pr', 'merged', closes=[576]), gh(577), gh(590, 'pr', 'merged')])
        self.assertEqual((items[576]['phase'], items[576]['ask']),
                         ('close', 'PR #596 merged but #576 is still open: check it, then close it'))
        self.assertEqual(items[577]['phase'], 'yours')  # a merged PR it only mentions doesn't close it

    def test_a_pr_reffing_an_issue_joins_it_and_a_merge_puts_it_to_close(self):
        pr = v.parse_gh({'number': 4588, 'state': 'closed', 'body': 'Refs #4574\n\nSee #12',
                         'pull_request': {'merged_at': iso(NOW)}})
        self.assertEqual((pr['closes'], pr['refs']), ([], [4574]))
        items = self.items([agent('a', 'Fix #4574')], [gh(4574), pr])
        self.assertEqual([p['n'] for p in items[4574]['prs']], [4588])
        self.assertEqual((items[4574]['phase'], items[4574]['ask']),
                         ('close', 'PR #4588 merged but #4574 is still open: check it, then close it'))
        draft = dict(pr, state='draft')
        self.assertEqual(self.items([agent('a', 'Fix #4574')], [gh(4574), draft])[4574]['ask'],
                         'PR #4588 draft: review and merge')

    def test_cross_referencing_prs_that_close_or_ref_an_issue_come_in_one_graphql_read(self):
        def node(n, body, state='OPEN', repo='o/r', **kw):
            return {'source': {'number': n, 'title': f't {n}', 'body': body, 'state': state, 'isDraft': False,
                               'mergeable': 'MERGEABLE', 'url': f'u{n}', 'repository': {'nameWithOwner': repo},
                               **kw}}
        answer = {'data': {'repository': {
            'i4574': {'timelineItems': {'nodes': [
                node(4588, 'Refs #4574', 'MERGED'), node(4590, 'Like #4574, but faster'),
                node(4591, 'Refs #4574', repo='o/other'), {'source': {}}]}},
            'i576': {'timelineItems': {'nodes': [node(596, 'Closes #576', isDraft=True, mergeable='CONFLICTING')]}},
        }}}
        calls = []

        def run(cmd, **_):
            calls.append(cmd)
            return json.dumps(answer)
        old, v.dsv.run = v.dsv.run, run
        try:
            prs = {p['n']: p for p in v.linked_prs('o/r', [4574, 576])}
        finally:
            v.dsv.run = old
        self.assertEqual(len(calls), 1)
        query = next(c for c in calls[0] if c.startswith('query='))
        self.assertIn('i4574: issue(number: 4574)', query)
        self.assertIn('i576: issue(number: 576)', query)
        self.assertEqual(set(prs), {4588, 596})  # 4590 only mentions it; 4591 is another repo's
        self.assertEqual((prs[4588]['state'], prs[4588]['refs']), ('merged', [4574]))
        self.assertEqual((prs[596]['state'], prs[596]['closes'], prs[596]['conflict']), ('draft', [576], True))

    def test_a_linear_keys_issue_is_the_one_its_bot_comment_links_back_from(self):
        calls = []

        def run(cmd, **_):
            calls.append(cmd)
            if 'search/issues' in cmd:
                return json.dumps({'items': [{'number': 9}, {'number': 2724}]})
            n = cmd[-1].split('/')[-2]
            body = '<a href="https://linear.app/x/issue/FOL-1428/t">FOL-1428</a>' if n == '2724' else \
                '<a href="https://linear.app/x/issue/FOL-14280/t">FOL-14280</a>'
            return json.dumps([{'user': {'login': 'linear[bot]'}, 'body': body}])
        old, v.dsv.run = v.dsv.run, run
        try:
            self.assertEqual(v.find_linear('o/r', 'FOL-1428'), 2724)
            self.assertEqual(v.LINEAR_URLS['FOL-1428'], 'https://linear.app/x/issue/FOL-1428/t')
            segs = v.linked('Implement FOL-1428 and ADR-0031 for #5', 'o/r')
            self.assertEqual([(x.text, x.link) for x in segs if x.link],
                             [('FOL-1428', 'https://linear.app/x/issue/FOL-1428/t'),
                              ('#5', 'https://github.com/o/r/issues/5')])
            self.assertEqual(''.join(x.text for x in segs), 'Implement FOL-1428 and ADR-0031 for #5')
            self.assertIn('q=repo:o/r "FOL-1428" is:issue in:comments', calls[0])
            v.dsv.run = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('rate limited'))
            self.assertIs(v.find_linear('o/r', 'FOL-1428'), False)
        finally:
            v.dsv.run = old

    def test_phases(self):
        items = self.items([agent('a', 'Fix #1', finished=False), agent('b', 'Fix #2'), agent('c', 'Fix #3'),
                            agent('d', 'Fix #4'), agent('e', 'PR #5')],
                           [gh(1), gh(2), gh(6, 'pr', closes=[2]), gh(3, state='closed'), gh(4), gh(5, 'pr', 'merged')])
        self.assertEqual(items[1]['phase'], 'working')
        self.assertEqual((items[2]['phase'], items[2]['ask']), ('yours', 'PR #6 open: review and merge'))
        self.assertEqual(items[2]['waits_on']['n'], 6)
        self.assertIsNone(items[4]['waits_on'])
        self.assertEqual(items[3]['phase'], 'done')
        self.assertEqual((items[4]['phase'], items[4]['ask']), ('yours', 'issue open, nothing working on it'))
        self.assertEqual(items[5]['phase'], 'done')

    def test_a_spec_run_keeps_it_working_and_its_question_makes_it_yours(self):
        run = {'state': 'running', 'step': 'build', 'session_id': 'me', 'updated_at': iso(NOW - 5)}
        items = self.items([agent('a', 'Drive spec #7')], [gh(7)], {7: run})
        self.assertEqual((items[7]['phase'], items[7]['run']), ('working', run))
        ask = {**run, 'state': 'waiting', 'question': 'Merge  it?'}
        items = self.items([agent('a', 'Drive spec #7')], [gh(7)], {7: ask})
        self.assertEqual((items[7]['phase'], items[7]['ask']), ('yours', 'drive-spec asks: Merge it?'))

    def test_an_older_run_of_the_spec_from_another_session_is_left_out(self):
        old = {'state': 'done', 'session_id': 'other', 'updated_at': iso(NOW - 3 * 86400)}
        self.assertIsNone(self.items([agent('a', 'Spec #7')], [gh(7)], {7: old})[7]['run'])
        recent = {**old, 'updated_at': iso(NOW - 60)}
        self.assertEqual(self.items([agent('a', 'Spec #7')], [gh(7)], {7: recent})[7]['run'], recent)


@unittest.skipUnless(shutil.which('jq'), 'needs jq')
class SaveRateLimitsTest(unittest.TestCase):
    SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'statusline', 'save-rate-limits.sh')

    def save(self, payload, home):
        subprocess.run(['bash', self.SCRIPT], input=json.dumps(payload), text=True, check=True,
                       env={**os.environ, 'HOME': home, 'CLAUDE_CONFIG_DIR': ''})

    def test_limits_land_in_the_sessions_own_config_folder(self):
        home = tempfile.mkdtemp()
        other = os.path.join(home, '.claude-on')
        os.makedirs(os.path.join(home, '.claude'))
        os.makedirs(other)
        limits = {'five_hour': {'used_percentage': 3, 'resets_at': 1}}
        self.save({'rate_limits': limits, 'transcript_path': f'{other}/projects/-x/s.jsonl'}, home)
        with open(os.path.join(other, 'rate-limits.json')) as f:
            self.assertEqual(json.load(f)['rate_limits'], limits)
        self.assertFalse(os.path.exists(os.path.join(home, '.claude', 'rate-limits.json')))
        self.save({'rate_limits': limits}, home)  # no transcript: ~/.claude
        self.assertTrue(os.path.exists(os.path.join(home, '.claude', 'rate-limits.json')))
        self.save({'model': {}, 'transcript_path': f'{other}/projects/-x/s.jsonl'}, home)  # no limits: file kept
        with open(os.path.join(other, 'rate-limits.json')) as f:
            self.assertEqual(json.load(f)['rate_limits'], limits)
        self.assertEqual(os.listdir(other), ['rate-limits.json'])

    def test_a_stale_redraw_keeps_the_higher_share_of_the_same_window(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, '.claude'))
        path = os.path.join(home, '.claude', 'rate-limits.json')
        read = lambda: json.load(open(path))['rate_limits']
        self.save({'rate_limits': {'five_hour': {'used_percentage': 48, 'resets_at': 100},
                                   'seven_day': {'used_percentage': 22, 'resets_at': 900}}}, home)
        self.save({'rate_limits': {'five_hour': {'used_percentage': 46, 'resets_at': 100},
                                   'seven_day': {'used_percentage': 23, 'resets_at': 900}}}, home)
        self.assertEqual(read(), {'five_hour': {'used_percentage': 48, 'resets_at': 100},
                                  'seven_day': {'used_percentage': 23, 'resets_at': 900}})
        self.save({'rate_limits': {'five_hour': {'used_percentage': 2, 'resets_at': 200}}}, home)  # a new window
        self.assertEqual(read(), {'five_hour': {'used_percentage': 2, 'resets_at': 200}})
        with open(path, 'w') as f:
            f.write('not json')
        self.save({'rate_limits': {'five_hour': {'used_percentage': 5, 'resets_at': 200}}}, home)
        self.assertEqual(read()['five_hour']['used_percentage'], 5)


class TurnsTest(unittest.TestCase):
    def write(self, path, *records):
        with open(path, 'a') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')

    def prompt(self, text, uid):
        return {'type': 'user', 'uuid': uid, 'timestamp': iso(NOW - 60), 'origin': {'kind': 'human'},
                'message': {'role': 'user', 'content': text}}

    def reply(self, content, stop=None):
        return {'type': 'assistant', 'timestamp': iso(NOW - 30), 'message': {'content': content, 'stop_reason': stop}}

    def test_the_sessions_own_turns_name_issues_and_the_last_one_asks(self):
        path = os.path.join(tempfile.mkdtemp(), 's.jsonl')
        self.write(path, self.prompt('next #575', 'u1'),
                   self.reply([{'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'gh issue view 576 --json x'}}]),
                   {'type': 'user', 'message': {'content': [{'type': 'tool_result'}]}},
                   self.reply([{'type': 'text', 'text': '#575 has two decisions.\n\nShould I go with both? Say so.'}],
                              'end_turn'),
                   {'type': 'user', 'isSidechain': True, 'origin': {'kind': 'human'}, 'message': {'content': '#9'}})
        turns = v.Turns()
        t = turns.read(path)['turn-u1']
        self.assertEqual((t['refs'], t['finished'], t['question']), ([575, 576], True, 'Should I go with both?'))
        self.assertEqual(t['desc'], 'you: next #575')
        self.write(path, self.prompt('commit and push', 'u2'))  # a later turn naming nothing: the question is answered
        self.assertEqual(turns.read(path)['turn-u1']['question'], '')
        self.write(path, self.prompt('look at #7', 'u3'),
                   self.reply([{'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'ls'}}]),
                   {'type': 'user', 'message': {'content': [{'type': 'text', 'text': '[Request interrupted by user]'}]}})
        self.assertTrue(turns.read(path)['turn-u3']['finished'])

    def test_an_item_the_session_asks_about_is_your_move(self):
        t = {**agent('turn-1', 'you: next #575'), 'refs': [575], 'question': 'Should I go with both?', 'main': True}
        items = v.build_items({'turn-1': t}, {575: gh(575)}, {}, 'me', NOW)
        self.assertEqual((items[0]['key'], items[0]['phase'], items[0]['ask']),
                         (575, 'yours', 'session asks: Should I go with both?'))


class RenderTest(unittest.TestCase):
    def setUp(self):
        run = {'state': 'running', 'step': 'build', 'session_id': 'me', 'updated_at': iso(NOW - 5)}
        agents = [agent('a', 'Drive spec #7', started=NOW - 900), agent('b', 'Fix #9', finished=False,
                                                                        action=('tool', 'Edit x.rb')),
                  agent('c', 'Review PR 12', started=NOW - 7200, last=NOW - 3600), agent('d', 'Look at #30')]
        ghs = [gh(7, subs=[(20, 'closed'), (21, 'open')]), gh(8, 'pr', 'draft', closes=[7]), gh(9),
               gh(12, 'pr', 'merged')]
        self.items = v.order(v.build_items({a['id']: a for a in agents}, {g['n']: g for g in ghs}, {7: run}, 'me',
                                           NOW))

    def text(self, selected, width=100, reading=False):
        lines, spans, head = v.render(self.items, width, NOW, selected, 'app · session me', reading)
        for line in lines:
            self.assertEqual(cw(plain(line)), width, plain(line))
        return [plain(l) for l in lines], lines, spans

    def card(self, key, selected=None):
        out, _, spans = self.text(selected)
        top, bottom = spans[key]
        return '\n'.join(out[top:bottom + 1])

    def test_sections_stand_working_then_your_move_then_done(self):
        out, _, _ = self.text(None)
        text = '\n'.join(out)
        self.assertLess(text.index(' WORKING  2'), text.index(' YOUR MOVE  0'))
        self.assertLess(text.index(' YOUR MOVE  0'), text.index(' DONE  2'))
        self.assertIn('● 2  ▲ 0  ✓ 2', out[0])
        self.assertEqual([it['key'] for it in self.items][-1], 12)  # done, oldest last

    def test_a_card_names_kind_number_state_and_age_in_its_border(self):
        c = self.card(12)
        self.assertIn('╭─ ✓ no issue · PR #12  merged  ─', c)
        self.assertIn('─ 1h00m ─╮', c)
        self.assertIn('title 12', c)

    def test_a_running_agent_shows_its_last_action(self):
        c = self.card(9)
        self.assertIn('● Fix #9', c)
        self.assertIn('↳ Edit x.rb', c)

    def test_a_spec_shows_its_run_pr_and_slice_progress_and_its_slices_once_selected(self):
        c = self.card(7)
        self.assertIn('run       step 6/11 · build', c)
        self.assertIn(' running ', c)
        self.assertIn('PR        #8 title 8', c)
        self.assertIn(' draft ', c)
        self.assertIn('1/2 closed', c)
        self.assertNotIn('#21', c)
        c = self.card(7, 7)
        self.assertIn('╔═ ● SPEC #7 ', c)
        self.assertIn('✓ #20 slice 20', c)
        self.assertIn('○ #21 slice 21', c)
        self.assertIn('enter opens it', c)
        self.assertIn('agents', c)

    def test_a_spec_waiting_on_its_pr_names_it_in_its_border(self):
        run = {'state': 'done', 'step': 'qa-pr', 'session_id': 'me', 'updated_at': iso(NOW - 5)}
        items = v.build_items({'a': agent('a', 'Drive spec #7')}, {7: gh(7, subs=[(20, 'closed')]),
                                                                  8: gh(8, 'pr', 'draft', closes=[7])}, {7: run}, 'me', NOW)
        lines, _, _ = v.render(items, 100, NOW, None, 'h')
        self.assertIn('╭─ ▲ SPEC #7  open  · PR #8  draft  ─', '\n'.join(plain(l) for l in lines))

    def test_an_issue_with_a_pr_names_both_in_its_border(self):
        self.assertIn('╭─ ● SPEC #7  open  · PR #8  draft  ─', self.card(7))
        self.assertIn('╭─ ● ISSUE #9  open  ─', self.card(9))

    def test_a_conflicting_pr_says_so_beside_its_state(self):
        run = {'state': 'done', 'step': 'qa-pr', 'session_id': 'me', 'updated_at': iso(NOW - 5)}
        pr = {**gh(8, 'pr', 'draft', closes=[7]), 'conflict': True}
        items = v.build_items({'a': agent('a', 'Drive spec #7')}, {7: gh(7), 8: pr}, {7: run}, 'me', NOW)
        self.assertEqual(items[0]['ask'], 'PR #8 draft: resolve its merge conflicts')
        text = '\n'.join(plain(l) for l in v.render(items, 100, NOW, None, 'h')[0])
        self.assertIn('· PR #8  draft   conflict  ─', text)
        self.assertRegex(text, r'PR        #8 title 8 +draft   conflict   │')

    def test_the_header_shows_the_plans_session_and_week_limits(self):
        usage = {'rate_limits': {'five_hour': {'used_percentage': 3.4, 'resets_at': NOW + 3600},
                                 'seven_day': {'used_percentage': 85, 'resets_at': NOW + 86400}}, 'at': NOW - 5}
        lines, _, head = v.render(self.items, 100, NOW, None, 'h', usage=usage)
        row = plain(lines[1])
        self.assertIn('session ', row)
        self.assertIn(' 3% resets ', row)
        self.assertIn('week ', row)
        self.assertIn(' 85% resets ', row)
        self.assertNotIn('as of', row)
        self.assertEqual(head, 3)
        stale = {**usage, 'at': NOW - 3600}
        stale['rate_limits'] = {**usage['rate_limits'], 'five_hour': {'used_percentage': 90, 'resets_at': NOW - 60}}
        row = plain(v.render(self.items, 100, NOW, None, 'h', usage=stale)[0][1])
        self.assertIn(' 0% resets ', row)  # its window has reset since
        self.assertIn('as of 1h00m ago', row)
        self.assertEqual(v.render(self.items, 100, NOW, None, 'h')[2], 2)  # no usage: no line

    def test_an_unread_item_says_so_in_place_of_its_kind_and_state(self):
        c = self.card(30)
        self.assertIn('╭─ ✓ #30 ', c)
        self.assertIn('not read', c)
        self.assertIn('Look at #30', c)
        out, _, _ = self.text(None, reading=True)
        self.assertIn('reading…', '\n'.join(out))

    def test_every_line_of_a_card_selects_it(self):
        _, lines, spans = self.text(9)
        top, bottom = spans[9]
        for y in range(top, bottom + 1):
            self.assertEqual(hit_at(lines[y], 4), ('row', 9))

    def test_branch_rows_share_one_column_grid(self):
        lines, _, _ = v.render(self.items, 100, NOW, 7, 'h')
        text = [plain(l) for l in lines]
        rows = [t for t in text if t.startswith('║  ') and any(w in t for w in ('run   ', 'PR    ', '#20', '#21'))]
        self.assertEqual(len({t.index('#') if '#' in t else t.index('step') for t in rows}), 1, rows)
        ends = {len(t.rstrip(' ║')) for t in rows}
        self.assertEqual(len(ends), 1, rows)

    def test_every_issue_number_links_its_page_and_a_click_on_it_acts_on_its_card(self):
        lines, _, _ = v.render(self.items, 100, NOW, 7, 'h', repo='o/r', gh={8: {'url': 'https://x/8'}})
        text = [plain(l) for l in lines]
        y = next(k for k, t in enumerate(text) if 'PR        #8' in t)
        self.assertEqual(link_at(lines[y], text[y].index('#8')), 'https://x/8')
        self.assertEqual(hit_at(lines[y], text[y].index('#8')), ('row', 7))
        y = next(k for k, t in enumerate(text) if '● Fix #9' in t)
        self.assertEqual(link_at(lines[y], text[y].index('#9')), 'https://github.com/o/r/issues/9')
        y = next(k for k, t in enumerate(text) if '═ ● SPEC #7' in t)
        self.assertEqual(link_at(lines[y], text[y].index('#7')), 'https://github.com/o/r/issues/7')
        self.assertEqual(hit_at(lines[y], text[y].index('#7')), ('row', 7))
        self.assertEqual(hit_at(lines[y], 2), ('row', 7))

    def test_cards_keep_their_order_as_activity_changes(self):
        before = [it['key'] for it in self.items]
        for it in self.items:
            it['last'] = NOW - (hash(str(it['key'])) % 1000)
        self.assertEqual([it['key'] for it in v.order(self.items)], before)


class AppTest(unittest.TestCase):
    def app(self):
        a = v.App(None, None, None)
        a.items = [{'key': 1, 'run': None, 'gh': None}, {'key': 2, 'run': {'state': 'done'}, 'gh': None}]
        a.selected = 1
        a.opened = []
        a.open_item = lambda: a.opened.append(a.selected)
        return a

    def test_arrows_select_and_enter_opens(self):
        a = self.app()
        a.on_key('down', 20)
        a.on_key('down', 20)
        self.assertEqual(a.selected, 2)
        a.on_key('enter', 20)
        self.assertEqual(a.opened, [2])
        a.items.reverse()  # a reorder keeps the selected item
        self.assertEqual(a.current()['key'], 2)

    def test_a_click_selects_and_a_click_on_the_open_card_collapses_it(self):
        a = self.app()
        a.lines, a.head = [[v.Seg('x', hit=('row', 2))]], 0
        a.on_mouse(0, 0, 0)
        self.assertEqual((a.selected, a.opened), (2, []))
        a.on_mouse(0, 0, 0)
        self.assertEqual((a.selected, a.opened), (None, []))

    def test_the_view_holds_the_card_at_its_top_unless_it_is_at_the_top(self):
        a = self.app()
        a.spans, a.head = {1: (2, 6), 2: (7, 12)}, 2
        self.assertIsNone(a.anchor(20))  # at the top: a card moving to DONE leaves the top in view
        a.scroll = 6
        self.assertEqual(a.anchor(20), (2, 1))

    def test_the_open_card_closes_when_its_item_moves_to_done(self):
        a = self.app()
        a.items[0]['phase'] = 'working'
        a.collapse_done()
        self.assertEqual(a.selected, 1)
        a.items[0]['phase'] = 'done'
        a.collapse_done()
        self.assertIsNone(a.selected)
        a.selected = 1  # opening a done card again keeps it open
        a.collapse_done()
        a.collapse_done()
        self.assertEqual(a.selected, 1)
        a.items[1]['phase'] = 'working'
        a.selected = 2
        a.collapse_done()
        a.selected = 1  # from a working card to a done one: it opens
        a.collapse_done()
        self.assertEqual(a.selected, 1)

    def test_esc_leaves_the_run_view(self):
        a = self.app()
        a.run_view = object()
        a.on_key('esc', 20)
        self.assertIsNone(a.run_view)


def pi_msg(role, at, **message):
    return {'type': 'message', 'id': f'{role}-{at}', 'timestamp': iso(at), 'message': {'role': role, **message}}


def pi_call(cid, at, **args):
    return pi_msg('assistant', at, stopReason='toolUse',
                  content=[{'type': 'toolCall', 'id': cid, 'name': 'subagent', 'arguments': args}])


class PiTest(unittest.TestCase):
    def write(self, path, *records):
        with open(path, 'a') as f:
            for r in records:
                f.write(json.dumps(r) + '\n')

    def test_a_pids_file_names_the_pi_session_and_its_file(self):
        pi = tempfile.mkdtemp()
        os.makedirs(os.path.join(pi, 'pids'))
        session = os.path.join(pi, 'sessions', '--x--', 'a_abc.jsonl')
        with open(os.path.join(pi, 'pids', '42.json'), 'w') as f:
            json.dump({'sessionId': 'abc', 'cwd': '/x', 'sessionFile': session}, f)
        self.assertEqual(v.pi_session_of_pid(42, pi), ('abc', '/x', session))
        self.assertIsNone(v.pi_session_of_pid(43, pi))
        self.assertEqual(v.config_of(session, pi), pi)
        os.makedirs(os.path.dirname(session))
        self.write(session, {'type': 'session', 'id': 'abc', 'cwd': '/x'})
        self.assertEqual(v.pi_header(session)['id'], 'abc')
        self.assertEqual(v.cwd_of(session), '/x')

    def test_a_pi_sessions_own_turns_name_issues_and_the_last_one_asks(self):
        path = os.path.join(tempfile.mkdtemp(), 's.jsonl')
        self.write(path, {'type': 'session', 'id': 'abc', 'cwd': '/x'},
                   pi_msg('user', NOW - 60, content=[{'type': 'text', 'text': 'next #575'}]),
                   pi_msg('assistant', NOW - 50, stopReason='toolUse', content=[
                       {'type': 'toolCall', 'name': 'bash', 'arguments': {'command': 'gh pr view 576'}}]),
                   pi_msg('toolResult', NOW - 40, toolName='bash', content=[]),
                   pi_msg('assistant', NOW - 30, stopReason='stop',
                          content=[{'type': 'text', 'text': 'Two ways.\n\nShould I go with both?'}]))
        turns = v.Turns()
        t = next(iter(turns.read(path).values()))
        self.assertEqual((t['desc'], t['refs'], t['finished'], t['question']),
                         ('you: next #575', [575, 576], True, 'Should I go with both?'))
        self.assertEqual(t['action'], ('tool', 'bash gh pr view 576'))
        self.write(path, pi_msg('user', NOW - 20, content='look at #7'),
                   pi_msg('assistant', NOW - 10, stopReason='aborted', content=[]))
        got = turns.read(path)
        self.assertEqual([t['refs'] for t in got.values()], [[575, 576], [7]])
        self.assertTrue(all(t['finished'] for t in got.values()))

    def test_pi_subagents_come_from_their_launch_result_and_run_status(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, 's.jsonl')
        run_dir = os.path.join(d, 'run1')
        os.makedirs(run_dir)
        self.write(path, {'type': 'session', 'id': 'abc', 'cwd': '/x'},
                   pi_call('c0', NOW - 900, action='status', id='zzz'),
                   pi_call('c1', NOW - 600, agent='worker', task='Build #634 sill step\nRead AGENTS.md'),
                   pi_msg('toolResult', NOW - 599, toolCallId='c1', toolName='subagent',
                          details={'runId': 'run1', 'asyncDir': run_dir}),
                   pi_call('c2', NOW - 500, agent='reviewer', task='Review the change for PR 640', **{'async': False}),
                   pi_msg('toolResult', NOW - 400, toolCallId='c2', toolName='subagent', details={'runId': 'run2'}),
                   pi_call('c3', NOW - 300, agent='scout', task='Look around'))
        with open(os.path.join(run_dir, 'status.json'), 'w') as f:
            json.dump({'state': 'running', 'startedAt': (NOW - 598) * 1000, 'lastActivityAt': (NOW - 5) * 1000,
                       'steps': [{'agent': 'worker', 'status': 'running', 'currentTool': 'bash',
                                  'currentToolArgs': 'bin/verify'}]}, f)
        agents = v.PiAgents().read(path, NOW)
        self.assertEqual(set(agents), {'run1', 'run2', 'c3'})
        a = agents['run1']
        self.assertEqual((a['desc'], a['refs'], a['finished'], a['started'], a['last'], a['action']),
                         ('Build #634 sill step', [634], False, NOW - 598, NOW - 5, ('tool', 'bash bin/verify')))
        self.assertEqual((agents['run2']['refs'], agents['run2']['finished']), ([640], True))
        self.assertEqual((agents['c3']['finished'], agents['c3']['refs']), (False, []))
        shutil.rmtree(run_dir)  # pi-subagents cleaned the run up: it finished
        self.assertTrue(v.PiAgents().read(path, NOW)['run1']['finished'])
        self.assertTrue(v.PiAgents().read(path, NOW + v.STALE_S + 1)['c3']['finished'])

    def test_a_pi_workflows_steps_sit_under_it_and_take_its_numbers(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, 's.jsonl')
        self.write(path, pi_call('c1', NOW - 600, workflowScript="await runs.all([{ key: 'a', task: 'fix #12' }])",
                                 preflight={'lanes': [{'key': 'a'}, {'key': 'b'}]}),
                   pi_msg('toolResult', NOW - 599, toolCallId='c1', toolName='subagent',
                          details={'runId': 'w1', 'asyncDir': d}))
        with open(os.path.join(d, 'status.json'), 'w') as f:
            json.dump({'state': 'running', 'steps': [
                {'agent': 'delegate', 'description': 'Fix the step', 'status': 'complete'},
                {'agent': 'reviewer', 'status': 'running', 'recentTools': [{'tool': 'read', 'args': 'a.rb'}]}]}, f)
        agents = v.PiAgents().read(path, NOW)
        self.assertEqual(agents['w1']['desc'], 'workflow: a, b')
        self.assertEqual([(agents[k]['desc'], agents[k]['finished'], agents[k]['action']) for k in ('w1/0', 'w1/1')],
                         [('Fix the step', True, None), ('reviewer', False, ('tool', 'read a.rb'))])
        self.assertEqual(v.refs_of(agents['w1/1'], agents), [12])


if __name__ == '__main__':
    unittest.main()
