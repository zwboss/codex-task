import contextlib
import io
import json
import os
from pathlib import Path
import select
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import conftest  # noqa: F401
import task_watch
from task_server import save

ROOT = Path(__file__).resolve().parents[1]


def event(method, **params):
    return dict(method=method, params=dict(threadId='thread', **params))


def item(kind, **fields):
    return event('item/completed', item=dict(type=kind, **fields))


def record(obj):
    return json.dumps(obj, ensure_ascii=False).encode() + b'\n'



def wait_until_zombie(pid, timeout=5):
    """Let a child exit without reaping it. Linux has os.waitid(WNOWAIT); macOS lacks it, so poll."""
    if hasattr(os, 'waitid'):
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        return
    import time
    from task_io import process_state
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process_state(pid)[0] == b'Z':
            return
        time.sleep(0.02)
    raise AssertionError(f'process {pid} did not become a zombie')

class WatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.run = self.base / 'parent'
        self.run.mkdir()
        self.env = dict(os.environ, CODEX_TASK_RUNS=str(self.base))
        self.meta = dict(status='running', session_id='thread', pid=os.getpid())
        save(self.run / 'meta.json', self.meta)

    def finish(self, run=None, code=0, reason='completed', **meta):
        run = run or self.run
        save(run / 'meta.json', dict(self.meta, status='done' if not code else 'failed',
                                     reason=reason, **meta))
        (run / 'exit_code').write_text(str(code))

    def events(self, *events, run=None):
        with ((run or self.run) / 'events.jsonl').open('ab') as stream:
            for obj in events:
                stream.write(record(obj))

    def cli(self, *args, rc=0):
        result = subprocess.run([sys.executable, ROOT / 'codex_task.py', 'watch', self.run.name, *args],
                                env=self.env, capture_output=True, text=True, timeout=7)
        self.assertEqual(result.returncode, rc, result)
        lines = result.stdout.splitlines()
        for line in lines:
            self.assertRegex(line, r'^\d{2}:\d{2} [a-z]+: .+')
        return [line[6:] for line in lines]

    def test_turn_plan_agent_error_and_receipts(self):
        plan = [dict(step='edit', status='inProgress'), dict(step='test', status='pending')]
        self.events(event('turn/started', turn=dict(id='t')),
                    event('item/agentMessage/delta', delta='noise'),
                    dict(method='item/completed', params=dict(threadId='other')),
                    item('agentMessage', text='Hello\r\n世界'),
                    event('turn/plan/updated', plan=plan), event('turn/plan/updated', plan=plan),
                    event('turn/plan/updated', plan=[plan[0], dict(step='test', status='completed')]),
                    event('error', willRetry=True, error=dict(message='lost connection')),
                    event('turn/completed', turn=dict(id='t', status='interrupted')))
        receipts = [dict(accepted=True, mode='queue', delivery='queued'),
                    dict(accepted=True, mode='send', delivery='steered'),
                    dict(accepted=True, mode='stop'), dict(accepted=True, turn_id='old'),
                    dict(error='run is stopping')]
        for i, receipt in enumerate(receipts):
            save(self.run / f'ack-control-{i}.json', receipt)
        self.finish(code=1, reason='interrupted')
        self.assertEqual(self.cli('--from-start'), [
            'turn: started t', 'agent: Hello 世界', 'plan: inProgress edit | pending test',
            'plan: completed test', 'error: retrying lost connection', 'turn: interrupted t',
            'send: queued', 'send: steered', 'control: accepted', 'error: run is stopping',
            'end: exit_code=1 status=failed reason=interrupted'])
        self.assertEqual(self.cli(), ['end: exit_code=1 status=failed reason=interrupted'])

    def test_receipts_merge_by_time_in_live_poll_and_replay(self):
        def publish(_):
            self.events(dict(event('turn/started', turn=dict(id='t')), _recorded_unix=100),
                        dict(id=1, result={}),  # untimed approval reply
                        dict(item('agentMessage', text='working'), _recorded_unix=300),
                        dict(event('turn/completed', turn=dict(id='t')), _recorded_unix=500))
            # Lexical order is the reverse of receipt time. The old receipt
            # has only its file timestamp, and the new receipt has been copied.
            save(self.run / 'ack-control-a.json', dict(accepted=True, mode='send',
                                                        delivery='steered', received_unix=400))
            old = self.run / 'ack-control-b.json'
            save(old, dict(accepted=True, mode='queue', delivery='queued'))
            os.utime(old, (200, 200))
            self.finish()

        output = io.StringIO()
        with patch('task_watch.time.sleep', publish), contextlib.redirect_stdout(output):
            self.assertEqual(task_watch.watch(self.run), 0)
        expected = ['turn: started t', 'send: queued', 'agent: working', 'send: steered',
                    'turn: completed t', 'end: exit_code=0 status=done reason=completed']
        self.assertEqual([line[6:] for line in output.getvalue().splitlines()], expected)
        self.assertEqual(self.cli('--from-start'), expected)

    def test_stall_repeat_recover_on_quiet_event_and_progress_age(self):
        stamp = time.time() - 90
        self.events(dict(event('turn/started', turn=dict(id='t')), _recorded_unix=stamp))
        save(self.run / 'meta.json', dict(self.meta, started_unix=stamp-10))
        info = json.loads(subprocess.check_output([sys.executable, ROOT / 'codex_task.py', 'progress', self.run],
                                                  env=self.env, text=True))
        self.assertGreaterEqual(info['seconds_since_last_event'], 89)
        self.assertEqual(info['last_event_type'], 'turn/started')
        proc = self.start_watcher('--stall-minutes', '.005')
        for _ in range(2):
            self.assertIn('可能卡住 last_event=turn/started time=', self.read_line(proc))
        self.events(event('thread/tokenUsage/updated'))
        self.assertIn('已恢复', self.read_line(proc))
        self.finish()
        self.assertIn('end: exit_code=0', self.read_line(proc))

    def test_command_filter_and_length(self):
        for code, ms in [(0, 60000), (None, None), (0, 60001), (2, 12), (1, None)]:
            self.events(item('commandExecution', command='test', exitCode=code, durationMs=ms))
        self.events(item('agentMessage', text='字' * 401))
        self.finish()
        output = self.cli('--from-start', '--commands')
        self.assertEqual(output[:-2], [
            'command: exit_code=0 duration=60.001s test',
            'command: exit_code=2 duration=0.012s test',
            'command: exit_code=1 duration=unknown test'])
        self.assertEqual(output[-2], 'agent: ' + '字' * 399 + '…')
        self.assertEqual(self.cli('--from-start', '--max-chars', '3'),
                         ['agent: 字字…', 'end: exit_code=0 status=done reason=…'])

    def test_attach_mid_record_and_finish_during_poll(self):
        self.events(item('agentMessage', text='old'))
        raw = record(dict(item('agentMessage', text='在写'), _recorded_unix=time.time() - 1))
        cut = raw.index('写'.encode()) + 1
        path = self.run / 'events.jsonl'
        with path.open('ab') as stream:
            stream.write(raw[:cut])
        save(self.run / 'ack-control-old.json', dict(accepted=True))
        calls = 0

        def advance(_):
            nonlocal calls
            calls += 1
            with path.open('ab') as stream:
                if calls == 1:
                    stream.write(raw[cut:-1])
                elif calls == 2:
                    stream.write(b'\n')
                    save(self.run / 'ack-control-new.json', dict(accepted=True, mode='queue', delivery='queued'))
                else:
                    self.finish()
            self.assertLessEqual(calls, 3)

        output = io.StringIO()
        with patch('task_watch.time.sleep', advance), contextlib.redirect_stdout(output):
            self.assertEqual(task_watch.watch(self.run), 0)
        self.assertEqual([s[6:] for s in output.getvalue().splitlines()],
                         ['agent: 在写', 'send: queued', 'end: exit_code=0 status=done reason=completed'])

    def test_files_created_after_attach(self):
        (self.run / 'meta.json').unlink()

        def publish(_):
            self.assertFalse((self.run / 'exit_code').exists())
            self.events(item('agentMessage', text='first'))
            self.finish()

        output = io.StringIO()
        with patch('task_watch.time.sleep', publish), contextlib.redirect_stdout(output):
            self.assertEqual(task_watch.watch(self.run), 0)
        self.assertIn('agent: first\n', output.getvalue())
        self.assertTrue(output.getvalue().endswith('end: exit_code=0 status=done reason=completed\n'))

    def test_flush_through_pipe(self):
        proc = self.start_watcher('--from-start')
        self.events(item('agentMessage', text='still running'))
        self.assertIn('agent: still running', self.read_line(proc))
        save(self.run / 'ack-control-live.json', dict(accepted=True, mode='send', delivery='steered'))
        self.assertIn('send: steered', self.read_line(proc))
        self.assertIsNone(proc.poll())
        self.finish(code=1, reason=dict(message='backend\nfailed'))
        self.assertIn('end: exit_code=1 status=failed reason=backend failed', self.read_line(proc))
        self.assertEqual(proc.wait(timeout=5), 0)

    def start_watcher(self, *options):
        proc = subprocess.Popen([sys.executable, ROOT / 'codex_task.py', 'watch', self.run.name, *options],
                                env=self.env, stdout=subprocess.PIPE, bufsize=0)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.kill)
        return proc

    def read_line(self, proc):
        self.assertTrue(select.select([proc.stdout], [], [], 5)[0], 'no flushed milestone')
        line = proc.stdout.readline()
        self.assertTrue(line, 'unexpected EOF')
        return line.decode().strip()

    def test_dead_worker_and_reused_pid(self):
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child.wait(timeout=5)
        for identity in (dict(pid=child.pid), dict(pid=os.getpid(), pid_start_ticks=-1),
                         dict(pid=os.getpid(), run=str(self.run), cmd=['codex', 'app-server']),
                         dict(pid=os.getpid(), run=str(self.run), cmd=['codex', 'exec'])):
            save(self.run / 'meta.json', dict(self.meta, **identity))
            (self.run / 'exit_code').unlink(missing_ok=True)
            self.assertEqual(self.cli(), [
                'end: exit_code=1 status=failed reason=worker disappeared before writing exit_code'])

    def test_zombie_without_exit_code(self):
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        self.addCleanup(child.wait, timeout=5)
        wait_until_zombie(child.pid)
        save(self.run / 'meta.json', dict(self.meta, pid=child.pid))
        self.events(event('item/completed', turnId='turn',
                          item=dict(type='agentMessage', phase='final_answer', text='delivered answer')))
        self.assertIn('worker disappeared', self.cli()[-1])
        self.assertEqual((self.run / 'result.md').read_text(), 'delivered answer')

    def test_malformed_record_and_unfinished_final_line(self):
        path = self.run / 'events.jsonl'
        path.write_bytes(b'invalid\n' + record(item('agentMessage', text='valid')) + b'{"method"')
        self.finish()
        self.assertEqual(self.cli('--from-start'), ['error: invalid event in events.jsonl',
                                                    'agent: valid', 'end: exit_code=0 status=done reason=completed'])

    def test_follow_child_link_published_after_end(self):
        self.finish()
        proc = self.start_watcher('--follow-children')
        self.assertIn('end: exit_code=0', self.read_line(proc))
        for name, parent in [('unrelated', 'other'), ('child', self.run.name)]:
            run = self.base / name
            run.mkdir()
            self.events(item('agentMessage', text=name), run=run)
            self.finish(run, parent_run=parent)
        self.assertIn('follow: parent -> child', self.read_line(proc))
        self.assertIn('agent: child', self.read_line(proc))
        self.assertIn('end: exit_code=0', self.read_line(proc))
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertEqual(proc.stdout.read(), b'')

    def test_cursor_detach_receipts_partial_lines_and_terminal(self):
        self.events(item('agentMessage', text='old history'))
        # Initial attach also preserves a record already partially written.
        raw = record(item('agentMessage', text='partial at attach'))
        with (self.run / 'events.jsonl').open('ab') as f:
            f.write(raw[:10])
        first = self.start_watcher('--cursor', 'monitor')
        path = self.run / '.watch-monitor.json'
        deadline = time.monotonic() + 5
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(path.exists())
        with (self.run / 'events.jsonl').open('ab') as f:
            f.write(raw[10:])
        self.assertIn('partial at attach', self.read_line(first))
        self.assertIn('already attached', self.cli('--cursor', 'monitor', rc=1)[-1])
        first.terminate()
        first.wait(timeout=5)
        save(
            self.run / 'ack-control-detached.json',
            dict(mode='queue', accepted=True, delivery='queued', received_unix=100),
        )
        self.events(
            dict(item('agentMessage', text='while detached'), _recorded_unix=200),
            dict(
                method='codex-task/memory',
                params=dict(message='threshold=80% current_bytes=80 peak_bytes=90'),
                _recorded_unix=201,
            ),
        )
        self.finish()
        self.assertEqual(
            self.cli('--cursor', 'monitor'),
            [
                'send: queued',
                'agent: while detached',
                'memory: threshold=80% current_bytes=80 peak_bytes=90',
                'end: exit_code=0 status=done reason=completed',
            ],
        )
        self.assertEqual(self.cli('--cursor', 'monitor'), [])
        self.assertFalse((self.run.parent / 'escape').exists())

    def test_legacy_log_and_wrapper(self):
        save(self.run / 'meta.json', dict(session_id='legacy'))
        (self.run / 'codex.log').write_text('session id: legacy\nexec\nnoise\nERROR: offline\n')
        (self.run / 'exit_code').write_text('3')
        self.assertEqual(self.cli('--from-start'), ['session: legacy', 'error: offline',
                                                    'end: exit_code=3 status=failed reason=failed'])
        result = subprocess.check_output([sys.executable, ROOT / 'watch_milestones.py', self.run, '120'],
                                         env=self.env, text=True, timeout=5)
        self.assertEqual([line[6:] for line in result.splitlines()], self.cli())

    def test_live_legacy_exec_wrapper(self):
        marker = shlex.quote(str(self.run / 'exit_code'))
        with subprocess.Popen(['bash', '-c', f'read -r line; echo 0 > {marker}'],
                              stdin=subprocess.PIPE) as shell:
            save(self.run / 'meta.json', dict(session_id='legacy', pid=shell.pid,
                                              run=str(self.run), cmd=['codex', 'exec']))
            (self.run / 'codex.log').write_text('session id: legacy\n')
            watcher = self.start_watcher('--from-start')
            self.assertIn('session: legacy', self.read_line(watcher))
            shell.communicate(b'finish\n', timeout=5)
            self.assertIn('end: exit_code=0 status=done reason=done', self.read_line(watcher))
            self.assertEqual(watcher.wait(timeout=5), 0)


if __name__ == '__main__':
    unittest.main()
