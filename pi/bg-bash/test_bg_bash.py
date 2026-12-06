import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(HERE, 'jobs.ts')

HARNESS = '''
const { startJob, stopJob, exitMessage, startedMessage, duration } = await import(process.argv[1]);
const [mode, dir, command] = process.argv.slice(2);
const events = [];
const alive = setInterval(() => {}, 1000);
const job = startJob({ id: 'bg1', command, description: mode === 'plain' ? '' : 'the job', cwd: dir, dir,
  env: { ...process.env, MARK: 'from-env' },
  onExit: (j) => { events.push(exitMessage(j)); finish(j); } });
events.push(startedMessage(job));
if (mode === 'stop') setTimeout(() => events.push(String(stopJob(job))), 300);
function finish(j) {
  clearInterval(alive);
  console.log(JSON.stringify({ events, code: j.code, signal: j.signal, again: stopJob(j),
    durations: [duration(5000), duration(125000), duration(7380000)] }));
}
'''


@unittest.skipUnless(shutil.which('node'), 'needs node')
class JobsTest(unittest.TestCase):
    def run_job(self, mode, command):
        d = tempfile.mkdtemp()
        out = subprocess.run(['node', '--input-type=module', '-e', HARNESS, JOBS, mode, d, command],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout), d

    def test_a_job_runs_detached_and_its_exit_names_code_output_and_last_lines(self):
        r, d = self.run_job('run', 'echo $MARK; pwd; for i in $(seq 1 30); do echo line $i; done; exit 3')
        started, ended = r['events']
        self.assertIn('Started background command bg1', started)
        self.assertIn(os.path.join(d, 'bg1.log'), started)
        self.assertIn("Don't poll", started)
        self.assertEqual((r['code'], r['signal'], r['again']), (3, None, False))
        self.assertIn('bg1 exited with code 3 after 0s: the job', ended)
        self.assertIn('line 30', ended)
        self.assertNotIn('line 10\n', ended)
        with open(os.path.join(d, 'bg1.log')) as f:
            log = f.read()
        self.assertTrue(log.startswith('from-env\n'))
        self.assertIn(os.path.realpath(d), log)
        self.assertEqual(r['durations'], ['5s', '2m 5s', '2h 3m'])

    def test_a_stopped_job_reports_its_signal(self):
        r, _ = self.run_job('stop', 'sleep 30 & wait')
        self.assertEqual(r['events'][1], 'true')
        self.assertEqual(r['signal'], 'SIGTERM')
        self.assertIn('was killed by SIGTERM', r['events'][2])

    def test_a_silent_job_says_so_and_takes_its_command_as_description(self):
        r, _ = self.run_job('plain', 'true')
        self.assertIn('exited with code 0 after 0s: true', r['events'][1])
        self.assertIn('It printed nothing.', r['events'][1])


if __name__ == '__main__':
    unittest.main()
