import json
import os
import sys
import tempfile
import unittest

import drive_spec_view as v

NOW = 1_800_000_000.0


def iso(t):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def tool_line(name, inp):
    return json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': name, 'input': inp}]}})


PLAN = {'spec': 7, 'title': 'Export', 'slices': [
    {'number': 8, 'title': 'First', 'state': 'closed', 'blockers': [], 'labels': [], 'pr': None},
    {'number': 9, 'title': 'Second', 'state': 'todo', 'blockers': [8], 'labels': ['agent:in-progress'], 'pr': None},
    {'number': 10, 'title': 'Third', 'state': 'todo', 'blockers': [9], 'labels': [], 'pr': None},
    {'number': 11, 'title': 'Fourth', 'state': 'todo', 'blockers': [], 'labels': ['agent:blocked'], 'pr': None},
]}


class LogTest(unittest.TestCase):
    def test_last_action_is_the_last_tool_call(self):
        lines = [tool_line('Read', {'file_path': '/r/.claude/worktrees/issue-9/app/x.rb'}),
                 json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result'}]}}),
                 tool_line('Bash', {'command': 'bin/rails test', 'description': 'Run the tests'}),
                 'not json']
        self.assertEqual(v.last_action(lines), ('tool', 'Bash Run the tests'))
        self.assertEqual(v.last_action(lines[:1]), ('tool', 'Read app/x.rb'))

    def test_last_action_reads_a_result_as_finished(self):
        lines = [tool_line('Edit', {'file_path': 'a'}), json.dumps({'type': 'result', 'is_error': False})]
        self.assertEqual(v.last_action(lines), ('done', 'finished'))

    def test_last_action_falls_back_to_text_and_none(self):
        text = json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Looking\n at it'}]}})
        self.assertEqual(v.last_action([text]), ('text', 'Looking at it'))
        self.assertIsNone(v.last_action([]))


class SliceTest(unittest.TestCase):
    def setUp(self):
        self.notes = tempfile.mkdtemp()
        with open(os.path.join(self.notes, 'landed.jsonl'), 'w') as f:
            f.write(json.dumps({'slice': 8, 'pr': 12, 'at': iso(NOW - 300)}) + '\n')

    def io(self, lines, quiet=0):
        return {'read_lines': lambda _: lines, 'mtime': lambda _: NOW - quiet}

    def test_board_joins_plan_agents_and_landings(self):
        status = {'agents': {'9': {'role': 'implementer', 'log': '/l', 'started_at': iso(NOW - 120)}}}
        rows = v.board_slices(PLAN, status, self.notes, NOW, **self.io([tool_line('Grep', {'pattern': 'x'})]))
        by = {s['number']: s for s in rows}
        self.assertEqual([s['number'] for s in rows], [8, 9, 10, 11])
        self.assertEqual((by[8]['state'], by[8]['landed_at']), ('landed', NOW - 300))
        self.assertEqual(by[9]['state'], 'building')
        self.assertEqual((by[9]['agent']['elapsed'], by[9]['agent']['action']), (120, ('tool', 'Grep x')))
        self.assertEqual((by[10]['state'], by[10]['waiting_on']), ('todo', [9]))
        self.assertEqual(by[11]['state'], 'halted')

    def test_queue_entries_and_mergers(self):
        status = {'agents': {'9': {'role': 'implementer', 'report': 'ok'}, '10': {'role': 'merger'},
                             '11': {'role': 'integrate', 'pr': 3, 'report': None}}}
        by = {s['number']: s['state'] for s in v.board_slices(PLAN, status, None, NOW, **self.io([]))}
        self.assertEqual((by[9], by[10], by[11]), ('queued', 'merging', 'queued'))

    def test_without_a_plan_the_agents_alone_show(self):
        status = {'agents': {'9': {'role': 'implementer'}}}
        rows = v.board_slices(None, status, None, NOW, **self.io([]))
        self.assertEqual([(s['number'], s['state']) for s in rows], [(9, 'building')])


class PlanDueTest(unittest.TestCase):
    def test_a_plan_is_read_first_then_every_minute(self):
        open_ = {'slices': [{'state': 'closed'}, {'state': 'open'}]}
        self.assertTrue(v.plan_due(False, None, False, 0, 1000))
        self.assertFalse(v.plan_due(True, open_, False, 1000, 1000 + v.PLAN_S - 1))
        self.assertTrue(v.plan_due(True, open_, False, 1000, 1000 + v.PLAN_S + 1))

    def test_a_plan_with_every_slice_closed_is_not_read_again(self):
        done = {'slices': [{'state': 'closed'}, {'state': 'closed'}]}
        self.assertFalse(v.plan_due(True, done, False, 0, 10 ** 6))
        self.assertTrue(v.plan_due(False, done, False, 0, 1))  # a refresh reads it again

    def test_a_failed_read_waits_longer(self):
        self.assertFalse(v.plan_due(True, None, True, 1000, 1000 + v.PLAN_S + 1))
        self.assertTrue(v.plan_due(True, None, True, 1000, 1000 + v.PLAN_RETRY_S + 1))


class PickTest(unittest.TestCase):
    RUNS = {5: {'pane': 'block:a', 'mux': 'rex', 'state': 'done'}, 6: {'pane': 'block:b', 'state': 'running'},
            7: {'pane': 'block:c', 'mux': 'herdr', 'state': 'halted'}}

    def test_the_followed_pane_names_the_run(self):
        self.assertEqual(v.pick_run(self.RUNS, 'block:a', []), (5, 'pane'))
        self.assertEqual(v.pick_run(self.RUNS, 'block:c', []), (6, 'only active run'))

    def test_a_pane_that_drove_several_runs_shows_the_live_one_then_the_latest(self):
        runs = {5: {'pane': 'block:a', 'state': 'done', 'updated_at': '2026-12-03T12:00:00Z'},
                9: {'pane': 'block:a', 'state': 'running', 'updated_at': '2026-12-04T18:00:00Z'},
                4: {'pane': 'block:a', 'state': 'done', 'updated_at': '2026-12-04T19:00:00Z'}}
        self.assertEqual(v.pick_run(runs, 'block:a', []), (9, 'pane'))
        del runs[9]
        self.assertEqual(v.pick_run(runs, 'block:a', []), (4, 'pane'))

    def test_a_new_active_run_in_the_followed_pane_takes_over_from_a_hand_pick(self):
        runs = {3041: {'state': 'done'}}
        self.assertFalse(v.new_pane_run(set(), runs, 'block:a', []))  # picked while the pane drove nothing
        runs[4916] = {'pane': 'block:a', 'state': 'running'}
        self.assertTrue(v.new_pane_run(set(), runs, 'block:a', []))
        self.assertFalse(v.new_pane_run({4916}, runs, 'block:a', []))  # picked over a run it already drove
        runs[4916]['state'] = 'done'
        self.assertFalse(v.new_pane_run(set(), runs, 'block:a', []))

    def test_dispatch_match_then_the_only_active_run(self):
        self.assertEqual(v.pick_run(self.RUNS, 'block:z', [{'spec': '7', 'pane': 'block:z'}]), (7, 'pane'))
        self.assertEqual(v.pick_run(self.RUNS, None, []), (6, 'only active run'))
        two = {**self.RUNS, 8: {'state': 'waiting'}}
        self.assertEqual(v.pick_run(two, 'block:z', []), (None, None))

    def test_the_session_name_outranks_finished_runs_but_not_a_live_one(self):
        self.assertEqual(v.pick_run(self.RUNS, 'block:z', [], 9), (9, 'named'))  # not the only active run
        self.assertEqual(v.pick_run(self.RUNS, 'block:a', [], 9), (9, 'named'))
        self.assertEqual(v.pick_run(self.RUNS, 'block:a', [], 5), (5, 'pane'))
        self.assertEqual(v.pick_run(self.RUNS, 'block:b', [], 9), (6, 'pane'))

    def test_the_strip_lists_the_panes_unacked_runs_newest_first(self):
        runs = {497: {'pane': 'block:a', 'state': 'done', 'step': 'qa-pr'},
                567: {'pane': 'block:a', 'state': 'running', 'step': 'build'},
                300: {'pane': 'block:a', 'state': 'done'}, 6: {'pane': 'block:b', 'state': 'running'}}
        rows = [{'spec': '300', 'acked': True}, {'spec': '42', 'pane': 'block:a', 'state': 'waiting', 'step': 'review'}]
        self.assertEqual([{k: r[k] for k in ('spec', 'state', 'step')} for r in v.strip_runs(runs, 'block:a', rows)],
                         [{'spec': 567, 'state': 'running', 'step': 'build'},
                          {'spec': 497, 'state': 'done', 'step': 'qa-pr'},
                          {'spec': 42, 'state': 'waiting', 'step': 'review'}])
        self.assertEqual([r['spec'] for r in v.strip_runs(runs, 'block:a', [])], [567, 497, 300])

    def test_an_acked_run_loses_to_an_unacked_one(self):
        runs = {4: {'pane': 'block:a', 'state': 'done', 'updated_at': '2026-12-04T19:00:00Z'},
                5: {'pane': 'block:a', 'state': 'done', 'updated_at': '2026-12-03T12:00:00Z'}}
        self.assertEqual(v.pick_run(runs, 'block:a', [{'spec': '4', 'acked': True}]), (5, 'pane'))
        self.assertEqual(v.pick_run(runs, 'block:a', [{'spec': '4', 'acked': True}, {'spec': '5', 'acked': True}]),
                         (4, 'pane'))

    def test_picker_leaves_out_acked_and_fileless_rows_and_puts_waiting_first(self):
        rows = [{'spec': '1', 'state': 'running'}, {'spec': '2', 'state': 'done', 'acked': True},
                {'spec': '3', 'state': None}, {'spec': '4', 'state': 'waiting'}]
        self.assertEqual([r['spec'] for r in v.picker_rows(rows, {})], [4, 1])
        self.assertEqual([r['spec'] for r in v.picker_rows([], self.RUNS)], [7, 6, 5])


class RenderTest(unittest.TestCase):
    def model(self, **kw):
        status = {'state': 'running', 'step': 'build', 'summary': 'landed 1/4; building #9', 'next': 'build #9',
                  'updated_at': iso(NOW - 30), 'repo': 'git@github.com:o/r.git', 'base': 'main',
                  'branch': 'agent/local-spec-7-x', 'pr_url': 'https://github.com/o/r/pull/12'}
        status.update(kw.pop('status', {}))
        agent = {'role': 'implementer', 'elapsed': 120, 'quiet': 10, 'action': ('tool', 'Edit app/x.rb'),
                 'queued': False, 'restarts': 0, 'resumed': False, 'log': '/l'}
        slices = [{'number': 8, 'title': 'First', 'state': 'landed', 'agent': None, 'blockers': [], 'waiting_on': [],
                   'pr': None, 'landed_at': NOW - 300},
                  {'number': 9, 'title': 'Second', 'state': 'building', 'agent': agent, 'blockers': [8],
                   'waiting_on': [], 'pr': None, 'landed_at': None},
                  {'number': 10, 'title': 'Third', 'state': 'todo', 'agent': None, 'blockers': [9],
                   'waiting_on': [9], 'pr': None, 'landed_at': None}]
        m = {'spec': 7, 'status': status, 'plan': PLAN, 'slices': slices, 'picker': [], 'picking': False,
             'selected': 9, 'following': 'r · the run in the followed pane', 'loading': False, 'error': None,
             'now': NOW}
        m.update(kw)
        return m

    def text(self, m, width=90):
        lines, spans, head = v.render(m, width)
        for line in lines:
            self.assertEqual(v.cw(v.plain(line)), width, v.plain(line))
        return '\n'.join(v.plain(l) for l in lines), spans

    def test_the_plan_limits_sit_under_the_header_in_the_run_and_the_picker(self):
        usage = {'at': NOW, 'rate_limits': {'five_hour': {'used_percentage': 48.4, 'resets_at': NOW + 3600},
                                            'seven_day': {'used_percentage': 85, 'resets_at': NOW + 86400}}}
        for picking in (False, True):
            out, _ = self.text(self.model(usage=usage, picking=picking))
            row = out.splitlines()[1]
            self.assertIn('session ▰▰▰▰▰▱▱▱▱▱ 48%', row)
            self.assertIn('week ▰▰▰▰▰▰▰▰▱▱ 85%', row)
        stale = {'at': NOW - 3600, 'rate_limits': {'five_hour': {'used_percentage': 90, 'resets_at': NOW - 60}}}
        self.assertIn('0% resets', self.text(self.model(usage=stale))[0].splitlines()[1])
        self.assertIn('as of 1h00m ago', self.text(self.model(usage=stale))[0].splitlines()[1])
        self.assertNotIn('session', self.text(self.model())[0].splitlines()[1])

    def test_run_view_shows_run_steps_progress_and_slice_cards(self):
        out, spans = self.text(self.model(), 90)
        self.assertIn('spec #7', out)
        self.assertIn('   Export', out)
        self.assertIn('─ run ', out)
        self.assertIn(' RUNNING   step 6 of 11 · build', out)
        self.assertIn('updated 30s ago', out)
        self.assertIn('landed 1/4; building #9', out)
        self.assertIn('next  build #9', out)
        self.assertIn('✓  5 explore          ○ 11 qa-pr', out)
        self.assertIn('▶  6 build', out)
        self.assertIn('1/3 landed', out)
        self.assertIn('PR      #12', out)
        self.assertIn('branch  agent/local-spec-7-x', out)
        self.assertIn('╭─ ● #9 ', out)
        self.assertNotIn('╔', out)  # nothing in the run view is selected
        self.assertIn('⤷ implementer  2m', out)
        self.assertIn('▸ log  │', out)
        self.assertIn('    Edit app/x.rb', out)
        self.assertIn('─ ○ #10 ', out)
        self.assertIn(' after #9 ─╮', out)
        self.assertIn('landed 5m ago', out)
        top, bottom = spans[9]
        self.assertEqual(bottom - top, 5)  # border, title, gap, agent, action, border

    def test_a_spec_with_no_run_yet_shows_as_not_started_with_its_slices(self):
        st = v.unstarted_run(7, '/r/.git', 'git@github.com:o/r.git', PLAN)
        out, _ = self.text(self.model() | {'status': st})
        self.assertIn(' NOT STARTED ', out)
        self.assertIn('No run yet: /drive-spec 7 starts one.', out)
        self.assertNotIn('▶', out)
        self.assertNotIn('updated', out)
        self.assertIn('─ ○ #10 ', out)
        self.assertIn('refuses it: no slices', v.unstarted_run(7, '', '', {'refuse': 'no slices'})['summary'])

    def test_narrow_view_lists_the_steps_in_one_column(self):
        out, _ = self.text(self.model(), 40)
        self.assertIn('▶  6 build   ', out)
        self.assertIn('○  7 review   ', out)

    def test_a_blocking_question_is_boxed_and_a_stall_flagged(self):
        m = self.model(status={'state': 'waiting', 'question': 'Ship the EU pack first? Options a or b.',
                               'question_blocking': True, 'updated_at': iso(NOW - 3600)})
        out, _ = self.text(m)
        self.assertIn('▲ waiting on you', out)
        self.assertIn('Ship the EU pack first?', out)
        stalled = self.model(status={'updated_at': iso(NOW - 3600)})
        lines, _, _ = v.render(stalled, 90)
        age = next(s for l in lines for s in l if s.text == 'updated 1h00m ago')
        self.assertEqual(age.fg, 'error')

    def test_a_wait_for_memory_is_boxed_until_the_run_goes_quiet(self):
        wait = {'memory_wait': '#10 not started: memory pressure warning'}
        out, _ = self.text(self.model(status=wait))
        self.assertIn('▲ waiting for memory', out)
        self.assertIn('#10 not started: memory pressure warning', out)
        self.assertNotIn('▲ waiting for memory', self.text(self.model())[0])
        out, _ = self.text(self.model(status={**wait, 'updated_at': iso(NOW - 3600)}))
        self.assertNotIn('▲ waiting for memory', out)

    def test_a_quiet_agent_is_flagged(self):
        m = self.model()
        m['slices'][1]['agent']['quiet'] = 600
        out, _ = self.text(m)
        self.assertIn('⚠ quiet 10m', out)

    def test_long_text_wraps_and_cuts_once(self):
        self.assertEqual(v.wrap('aa bb cc dd', 5), ['aa bb', 'cc dd'])
        self.assertEqual(v.wrap('aa bb cc dd ee ff', 5, 2), ['aa bb', 'cc …'])
        self.assertEqual(v.wrap('aa bb cc dd ee ff', 8, 1), ['aa bb …'])

    def test_clicks_open_the_issue_and_select_the_slice(self):
        lines, spans, _ = v.render(self.model(), 90)
        row = lines[spans[10][0]]
        col = v.plain(row).index('#10')
        self.assertEqual(v.hit_at(row, col), ('open', 'https://github.com/o/r/issues/10'))
        self.assertIsNone(v.hit_at(lines[spans[10][0] + 1], 5))
        agent_row = next(l for l in lines if '▸ log' in v.plain(l))
        self.assertEqual(v.hit_at(agent_row, v.plain(agent_row).index('▸ log')), ('log', 9))

    def test_only_slices_with_an_agent_log_can_be_tailed(self):
        m = self.model()
        self.assertEqual(v.logged_slices(m['slices']), [9])
        m['slices'][1]['agent']['log'] = None
        self.assertEqual(v.logged_slices(m['slices']), [])

    def test_picker_lists_runs_as_cards(self):
        m = self.model(picking=True, picker=[{'spec': 7, 'state': 'running', 'step': 'build', 'summary': 's',
                                              'attention': None}], selected=7)
        out, spans = self.text(m)
        self.assertIn('╔═ spec #7 ', out)
        self.assertIn(' running · build ', out)
        self.assertEqual(v.hit_at(v.render(m, 90)[0][spans[7][0] + 1], 5), ('choose', 7))


class StripTest(unittest.TestCase):
    STRIP = [{'spec': 567, 'state': 'running', 'step': 'build'}, {'spec': 497, 'state': 'done', 'step': 'qa-pr'},
             {'spec': 42, 'state': 'waiting', 'step': 'review'}]

    def test_one_chip_per_run_the_shown_one_inverted_and_none_for_a_single_run(self):
        self.assertEqual(v.strip_lines(self.STRIP[:1], 567, 90), [])
        lines = v.strip_lines(self.STRIP, 497, 90)
        text = v.plain(lines[1])
        for chip in (' ● #567 build ', ' ✓ #497 qa-pr ', ' ▲ #42 review '):
            self.assertIn(chip, text)
        shown = [s for s in lines[1] if s.hit == ('show', 497)]
        self.assertEqual((shown[0].fg, shown[0].bg), ('ink', 'done'))
        self.assertEqual(v.hit_at(lines[1], text.index('#567')), ('show', 567))

    def test_chips_wrap_to_the_next_line(self):
        lines = v.strip_lines(self.STRIP, 567, 34)
        self.assertEqual(len(lines), 3)
        self.assertTrue(all(v.cw(v.plain(l)) == 34 for l in lines))

    def test_arrows_and_tab_are_keys(self):
        self.assertEqual(v.parse_input('\x1b[C\x1b[D\t\x1b[Z'),
                         [('key', 'right'), ('key', 'left'), ('key', 'tab'), ('key', 'backtab')])

    def app(self, runs, rows=()):
        a = v.App('block:a', None, [])
        a.read_runs = lambda: runs
        a.read_dispatch = lambda: list(rows)
        a.fetch_plan = lambda spec, common, forced=False: None
        a.fetch_pr = lambda url: None
        a.retick = a.tick
        return a

    def test_switching_cycles_the_strip_and_holds_until_the_run_leaves_it(self):
        runs = {n: {'pane': 'block:a', 'state': st, 'common': '/nope'} for n, st in
                ((567, 'running'), (497, 'done'), (42, 'waiting'))}
        a = self.app(runs)
        a.tick()
        self.assertEqual(a.model['spec'], 567)
        a.on_key('right', 20)
        self.assertEqual(a.model['spec'], 497)
        a.on_key('backtab', 20)
        a.on_key('left', 20)
        self.assertEqual(a.model['spec'], 42)
        runs[567]['state'] = 'waiting'
        a.tick()
        self.assertEqual(a.model['spec'], 42)  # a run that starts waiting gets ▲ but not the view
        del runs[42]
        a.tick()
        self.assertEqual(a.model['spec'], 567)
        a.on_key('tab', 20)
        a.on_key('esc', 20)
        self.assertEqual(a.model['spec'], 567)

    def test_acking_the_shown_run_lets_go_of_it_but_not_of_a_run_picked_with_s(self):
        runs = {567: {'pane': 'block:a', 'state': 'running', 'common': '/nope'},
                497: {'pane': 'block:a', 'state': 'done', 'common': '/nope'},
                6: {'pane': 'block:b', 'state': 'done', 'common': '/nope'}}
        rows = []
        a = self.app(runs, rows)
        a.read_dispatch = lambda: list(rows)
        a.tick()
        a.on_key('right', 20)
        self.assertEqual(a.model['spec'], 497)
        rows.append({'spec': '497', 'acked': True})
        a.last_dispatch = 0.0
        a.tick()
        self.assertEqual(a.model['spec'], 567)
        a.act(('choose', 6))
        a.tick()
        self.assertEqual(a.model['spec'], 6)

class PrTest(unittest.TestCase):
    URL = 'https://github.com/o/r/pull/506'
    MERGED = {'state': 'MERGED', 'isDraft': False, 'mergedAt': iso(NOW - 2 * 86400), 'closedAt': iso(NOW - 2 * 86400),
              'reviewDecision': ''}

    def test_the_state_reads_merged_closed_draft_review_or_open(self):
        self.assertEqual(v.pr_look(self.MERGED, NOW), ('merged', 'merged', '2d'))
        self.assertEqual(v.pr_look({'state': 'CLOSED', 'closedAt': None}, NOW), ('closed', 'error', None))
        self.assertEqual(v.pr_look({'state': 'OPEN', 'isDraft': True}, NOW)[0], 'draft')
        self.assertEqual(v.pr_look({'state': 'OPEN', 'reviewDecision': 'APPROVED'}, NOW)[0], 'approved')
        self.assertEqual(v.pr_look({'state': 'OPEN', 'reviewDecision': 'CHANGES_REQUESTED'}, NOW)[0],
                         'changes requested')
        self.assertEqual(v.pr_look({'state': 'OPEN', 'reviewDecision': ''}, NOW)[0], 'open')
        self.assertIsNone(v.pr_look(None, NOW))

    def test_a_merged_or_closed_pr_is_read_once(self):
        self.assertTrue(v.pr_due(None, NOW))
        self.assertFalse(v.pr_due({'pr': self.MERGED, 'at': 0}, NOW))
        self.assertTrue(v.pr_due({'pr': {'state': 'OPEN'}, 'at': NOW - v.PLAN_S - 1}, NOW))
        self.assertFalse(v.pr_due({'pr': None, 'at': NOW - v.PLAN_S - 1, 'failed': True}, NOW))

    def test_the_header_progress_and_strip_show_a_merged_pr(self):
        m = RenderTest.model(RenderTest(), status={'pr_url': self.URL, 'state': 'done'}, prs={self.URL: self.MERGED},
                             strip=[{'spec': 9, 'state': 'running', 'step': 'build', 'pr_url': None},
                                    {'spec': 7, 'state': 'done', 'step': 'qa-pr', 'pr_url': self.URL}])
        lines, _, _ = v.render(m, 90)
        out = [v.plain(l) for l in lines]
        self.assertIn(' PR #506 merged  2d ago', out[0])
        self.assertTrue(any('#506   MERGED   2d ago' in l for l in out), out)
        self.assertTrue(any(' ✓ #7 PR merged ' in l for l in out), out)
        self.assertEqual(v.hit_at(lines[0], out[0].index('PR #506')), ('open', self.URL))

    def test_an_unread_pr_shows_just_its_number(self):
        m = RenderTest.model(RenderTest(), status={'pr_url': self.URL})
        out = '\n'.join(v.plain(l) for l in v.render(m, 90)[0])
        self.assertNotIn('PR #506', out)
        self.assertIn('#506', out)


class HelpersTest(unittest.TestCase):
    def test_github_url_reads_ssh_and_https_remotes(self):
        self.assertEqual(v.github_url('git@github.com:o/r.git'), 'https://github.com/o/r')
        self.assertEqual(v.github_url('https://github.com/o/r'), 'https://github.com/o/r')
        self.assertIsNone(v.github_url(None))

    def test_status_files_by_spec(self):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, 'drive-spec', 'status'))
        for name in ('spec-3.json', '.spec-3.lock', 'spec-x.json'):
            open(os.path.join(d, 'drive-spec', 'status', name), 'w').close()
        self.assertEqual(list(v.status_files(d)), [3])

    def test_tail_splits_below_this_pane_into_the_timeline(self):
        self.assertEqual(v.tail_argv('/l', 'block:me')[:4], ['rex', 'split', '-b', 'block:me'])
        self.assertEqual(v.tail_argv('/l', None)[-2:], ['--timeline', '/l'])


class AccountTest(unittest.TestCase):
    def test_the_followed_process_names_the_account_else_the_runs_session(self):
        home = tempfile.mkdtemp()
        main, on = os.path.join(home, '.claude'), os.path.join(home, '.claude-on')
        for d in (main, on):
            os.makedirs(os.path.join(d, 'sessions'))
        open(os.path.join(main, 'sessions', '42.json'), 'w').close()
        os.makedirs(os.path.join(on, 'projects', '-r'))
        open(os.path.join(on, 'projects', '-r', 'abc.jsonl'), 'w').close()
        with open(os.path.join(on, 'rate-limits.json'), 'w') as f:
            json.dump({'at': 1}, f)
        self.assertEqual(v.account_config(42, 'abc', [main, on]), main)
        self.assertEqual(v.account_config(7, 'abc', [main, on]), on)
        self.assertIsNone(v.account_config(None, None, [main, on]))
        self.assertEqual(v.read_usage(on), {'at': 1})
        self.assertIsNone(v.read_usage(main))
        self.assertIsNone(v.read_usage(None))


class NamedSpecTest(unittest.TestCase):
    def test_a_refused_plan_is_read_for_its_reason(self):
        refused = [sys.executable, '-c', 'print(\'{"refuse": "no slices"}\'); raise SystemExit(2)']
        self.assertEqual(json.loads(v.run(refused, ok=(0, v.PLAN_REFUSED))), {'refuse': 'no slices'})
        with self.assertRaises(RuntimeError):
            v.run(refused)

    def test_the_followed_sessions_name_gives_its_spec(self):
        config = tempfile.mkdtemp()
        os.makedirs(os.path.join(config, 'sessions'))
        for pid, name in ((1, 'spec-4934'), (2, 'drive-spec-7'), (3, 'review spec-7'), (4, None)):
            with open(os.path.join(config, 'sessions', f'{pid}.json'), 'w') as f:
                json.dump({'name': name}, f)
        self.assertEqual([v.named_spec(p, [config]) for p in (1, 2, 3, 4, 5, None)], [4934, 7, None, None, None, None])


class LoggedUsageTest(unittest.TestCase):
    def event(self, five, week, at):
        return json.dumps({'type': 'rate_limit_event', 'written_at': at, 'rate_limit_info': {'unifiedWindows': {
            'five_hour': {'utilization': five, 'resetsAt': 100}, 'seven_day': {'utilization': week, 'resetsAt': 900}}}})

    def test_the_last_rate_limit_event_in_an_agents_log(self):
        lines = [self.event(0.58, 0.23, '2026-12-14T18:17:10Z'), tool_line('Read', {}), self.event(0.61, 0.23, '2026-12-14T18:29:50Z')]
        u = v.logged_usage(lines)
        self.assertEqual(u['rate_limits']['five_hour'], {'used_percentage': 61, 'resets_at': 100})
        self.assertEqual(u['at'], v.event_time({'written_at': '2026-12-14T18:29:50Z'}).timestamp())
        self.assertIsNone(v.logged_usage([tool_line('Read', {}), 'not json']))

    def test_a_repos_recent_logs_are_read_and_cached_until_they_change(self):
        common = tempfile.mkdtemp()
        logs = os.path.join(common, 'drive-spec', 'spec-7', 'logs')
        os.makedirs(logs)
        fresh, old = os.path.join(logs, 'agent-8.log'), os.path.join(logs, 'agent-9.log')
        for path, five in ((fresh, 0.61), (old, 0.9)):
            with open(path, 'w') as f:
                f.write(self.event(five, 0.23, '2026-12-14T18:29:50Z') + '\n')
        os.utime(fresh, (NOW, NOW))
        os.utime(old, (NOW - 6 * 3600, NOW - 6 * 3600))
        cache = {}
        got = v.log_usages(common, NOW, cache)
        self.assertEqual([u['rate_limits']['five_hour']['used_percentage'] for u in got], [61])
        cache[fresh] = (cache[fresh][0], {'cached': True})
        self.assertEqual(v.log_usages(common, NOW, cache), [{'cached': True}])
        self.assertEqual(v.log_usages('', NOW, {}), [])

    def test_merging_takes_the_later_window_then_the_higher_share(self):
        status_line = {'at': 50, 'rate_limits': {'five_hour': {'used_percentage': 46, 'resets_at': 100},
                                                 'seven_day': {'used_percentage': 21, 'resets_at': 900}}}
        log = {'at': 40, 'rate_limits': {'five_hour': {'used_percentage': 61, 'resets_at': 100}}}
        fresh = {'at': 30, 'rate_limits': {'seven_day': {'used_percentage': 1, 'resets_at': 1500}}}
        self.assertEqual(v.merge_usage(status_line, None, log, fresh), {'at': 50, 'rate_limits': {
            'five_hour': {'used_percentage': 61, 'resets_at': 100}, 'seven_day': {'used_percentage': 1, 'resets_at': 1500}}})
        self.assertIsNone(v.merge_usage(None, {}))


class TimelineTest(unittest.TestCase):
    def events(self, *lines):
        t = v.Timeline()
        return [ev for e in lines for ev in t.events(e)]

    def test_reads_sessions_tools_words_errors_and_skills_in_order(self):
        init = {'type': 'system', 'subtype': 'init', 'session_id': 'abcdef123456', 'model': 'opus'}
        said = {'type': 'assistant', 'message': {'content': [
            {'type': 'thinking', 'thinking': 'x'}, {'type': 'text', 'text': 'Writing the tests.'},
            {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'cd /r/.claude/worktrees/spec-4; bin/rails test'}}]}}
        failed = {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'is_error': True, 'content': [{'type': 'text', 'text': 'exit 1\nboom'}]},
            {'type': 'tool_result', 'content': 'fine'}]}}
        skill = {'type': 'user', 'message': {'content': [{'type': 'text', 'text': 'Base directory for this skill: /s/tdd\n# TDD'}]}}
        noise = {'type': 'system', 'subtype': 'thinking_tokens'}
        self.assertEqual(self.events(init, said, failed, skill, noise, init), [
            ('start', 'session abcdef12 · opus'), ('says', 'Writing the tests.'), ('tool', 'Bash bin/rails test'),
            ('error', 'exit 1 boom'), ('skill', 'tdd'), ('resume', 'session abcdef12 · opus')])

    def test_only_background_tasks_show(self):
        fg = {'type': 'system', 'subtype': 'task_started', 'task_id': 'a', 'description': 'ls'}
        bg = {'type': 'system', 'subtype': 'task_started', 'task_id': 'b', 'description': 'rails test', 'is_backgrounded': True}
        end = [{'type': 'system', 'subtype': 'task_notification', 'task_id': t, 'status': 'completed', 'summary': 's'}
               for t in 'ab']
        self.assertEqual(self.events(fg, bg, *end), [('bg', 'rails test'), ('bg completed', 's')])

    def test_the_result_gives_time_cost_and_the_report_summary(self):
        result = {'type': 'result', 'duration_ms': 410059, 'total_cost_usd': 2.0683, 'usage': {'output_tokens': 21835},
                  'result': 'Done.\n<report>{"done": true, "summary": "Added the total."}</report>'}
        self.assertEqual(self.events(result), [('done', '6m50s · $2.07 · 21.8k out — Added the total.')])
        self.assertEqual(self.events({'type': 'result', 'is_error': True})[0][0], 'failed')

    def test_a_transcript_line_has_its_time_and_a_subagents_hand_back_ends_it(self):
        e = {'type': 'assistant', 'timestamp': '2026-12-14T18:00:00Z', 'message': {'content': [
            {'type': 'tool_use', 'name': 'SubagentHandback', 'input': {'message': 'All green.'}}]}}
        self.assertEqual(v.event_time(e).timestamp(), v.parse_time('2026-12-14T18:00:00Z'))
        self.assertEqual(v.Timeline().events(e), [('done', 'All green.')])

    def test_lines_carry_the_local_time_and_wrap_under_the_text(self):
        when = v.event_time({'written_at': '2026-12-14T17:15:55.381Z'})
        lines = v.timeline_lines(when, 'says', 'word ' * 40, 50, colour=False)
        self.assertEqual(lines[0][:19], when.strftime('%H:%M:%S') + '  says     ')
        self.assertTrue(all(line.startswith(' ' * 19) for line in lines[1:]))
        self.assertEqual(len(v.timeline_lines(when, 'tool', 'x ' * 100, 50, colour=False)), 1)
        self.assertTrue(v.timeline_lines(None, 'tool', 'x', 50, colour=False)[0].startswith('--:--:--'))


if __name__ == '__main__':
    unittest.main()
