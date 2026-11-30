"""Integration tests for the Gemini App driver and independent tests for its macOS confinement."""
import json
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from task_engines import choose
from task_gemini_app_tools import Tools, parse_action, readonly_command
from task_io import process_state

ROOT = Path(__file__).resolve().parents[1]
FAKE = ROOT / 'tests/fake_gemini_app_bridge.py'


class GeminiAppTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='gemini-app-test-', dir='/tmp')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.work = self.base / 'work'
        self.work.mkdir()
        self.runs = self.base / 'runs'
        self.policy = self.base / 'policy.json'
        self.policy.write_text('{}')
        self.socket = self.base / 'app.sock'
        self.env = dict(os.environ, HOME=str(self.base), CODEX_TASK_RUNS=str(self.runs),
                        CODEX_TASK_GEMINI_APP_SOCKET=str(self.socket), CODEX_TASK_POLICY=str(self.policy),
                        CODEX_TASK_BINARY=str(ROOT / 'tests/fake_server.py'), CODEX_TASK_GEMINI_APP_TIMEOUT='20')
        self.env.pop('CODEX_TASK_WORKER', None)
        self.env.pop('CODEX_TASK_MASK_ADD', None)
        self.env.pop('CODEX_TASK_MASK_REMOVE', None)
        (self.work / 'source.txt').write_text('first\nsecond\n')
        self.git('init', '-q')
        self.git('add', 'source.txt')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'init')
        processes = self.base / 'fake.log'
        with processes.open('w') as log:
            self.server = subprocess.Popen([sys.executable, str(FAKE), 'serve', str(self.socket)],
                                           stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=self.env)
        self.addCleanup(self.cleanup_workers)
        self.addCleanup(self.close_server)
        self.until(self.socket.is_socket, lambda: processes.read_text())

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.work, env=self.env, check=True, capture_output=True)

    def close_server(self):
        if self.server.poll() is None:
            self.server.terminate()
            self.server.wait(timeout=5)

    def cleanup_workers(self):
        for meta_file in self.runs.rglob('meta.json'):
            if (meta_file.parent / 'exit_code').exists():
                continue
            pid = self.read(meta_file).get('pid')
            if pid:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def until(self, predicate, detail=lambda: '', timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(.04)
        self.fail(f'timed out: {detail()}')

    @staticmethod
    def read(path):
        return json.loads(path.read_text())

    def lines(self, path):
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def cli(self, *args, check=True, real=False):
        program = ROOT / 'codex_task.py' if real else FAKE
        reply = subprocess.run([sys.executable, str(program), *map(str, args)], env=self.env,
                               text=True, capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
        if check:
            self.assertEqual(reply.returncode, 0, (reply.args, reply.stdout, reply.stderr))
        return reply

    def prompt(self, text):
        path = self.base / f'prompt-{time.monotonic_ns()}.md'
        path.write_text(text)
        return path

    def start(self, name, prompt, *flags, check=True, engine='gemini-app', new=True):
        reply = self.cli('start', '--engine', engine, '--task', name, *(['--new'] if new else []),
                         '--cwd', self.work, '--prompt-file', self.prompt(prompt), *flags, check=check)
        return Path(json.loads(reply.stdout.splitlines()[0])['run']) if check else reply

    def finish(self, run, code=0):
        file = run / 'exit_code'
        self.until(file.exists, lambda: (run / 'codex.log').read_text())
        self.assertEqual(file.read_text().strip(), str(code), self.read(run / 'meta.json'))
        return (run / 'result.md').read_text()

    def test_selection_refusals_and_missing_bridge(self):
        self.assertEqual(choose(None, 'gemini-neon', 'default')[0], 'gemini')
        self.assertEqual(choose('gemini-app', None, 'default'), ('gemini-app', None))
        self.assertEqual(choose('gemini-app', 'gemini-pro', 'default'), ('gemini-app', 'gemini-pro'))
        for flags in (('--fork', 'another'), ('--role', 'review'), ('--effort', 'high')):
            reply = self.start('bad', 'fixture', *flags, check=False)
            self.assertEqual(reply.returncode, 2, reply.stderr)
            self.assertIn('UNSUPPORTED', reply.stderr)
            self.assertIn('hint:', reply.stderr)
        reply = self.start('bad-deep', 'fixture', '--deep-research', engine='gemini', check=False)
        self.assertIn('UNSUPPORTED', reply.stderr)
        run = self.start('app', 'hello', '--model', 'Pro')
        self.finish(run)
        self.assertEqual(self.read(run / 'meta.json')['reported_model'], 'Pro')
        reply = self.cli('attest', run, check=False)
        self.assertIn('UNSUPPORTED', reply.stderr)
        reply = self.start('app-model', 'hello', '--model', 'Unavailable', check=False)
        receipt = json.loads(reply.stdout)
        self.assertFalse(receipt['started'])
        self.assertIn('UNSUPPORTED', receipt['reason'])
        check = self.read_config('check')
        self.assertTrue(check['logged_in'] and check['hidden'] and check['accessibility'])
        self.assertEqual(self.read_config('dump')['tree']['role'], 'AXWindow')
        ask = subprocess.run([sys.executable, str(ROOT / 'gemini-app-ask'), 'one question'], env=self.env,
                             text=True, capture_output=True, timeout=10)
        self.assertEqual(ask.returncode, 0, ask.stderr)
        self.assertIn('one question', ask.stdout)
        engines = json.loads(self.cli('engines').stdout)
        self.assertEqual(engines['gemini-app']['binary'], str(self.socket))
        self.assertFalse(engines['gemini-app']['capabilities']['attest'])
        self.close_server()
        for reply in (self.cli('gemini-app', 'check', check=False), self.start('missing', 'hello', check=False)):
            self.assertEqual(reply.returncode, 3)
            self.assertIn('ENGINE_NOT_FOUND', reply.stderr)
            self.assertIn('codex-task gemini-app install', reply.stderr)

    def read_config(self, op):
        return json.loads(self.cli('gemini-app', op).stdout)

    def test_install_print_is_side_effect_free(self):
        reply = self.cli('gemini-app', 'install', '--print', real=True)
        xml = reply.stdout[reply.stdout.index('<?xml'):reply.stdout.index('</plist>') + 8]
        agent = plistlib.loads(xml.encode())
        self.assertEqual(agent['LimitLoadToSessionType'], 'Aqua')
        self.assertEqual(agent['ProgramArguments'][1], str(self.socket))
        self.assertIn('launchctl bootstrap gui/', reply.stdout)
        self.assertFalse((self.base / 'Library').exists())
        self.assertFalse((self.base / 'gemini-app-bridge').exists())

    def test_tools_run_audit_and_watch(self):
        run = self.start('tools', 'MULTI_STEP', '--watch', '--cursor', 'claude')
        self.assertEqual(self.finish(run), 'Tools completed.')
        self.assertEqual((self.work / 'written.txt').read_text(), 'written from Gemini\n')
        self.assertEqual((self.work / 'source.txt').read_text(), 'first\npatched\n')
        self.assertEqual(run.parent, self.runs / '.engines/gemini-app')
        audit = self.cli('audit', run).stdout
        self.assertIn('cat written.txt', audit)
        self.assertIn('written.txt', audit)
        self.assertIn('source.txt', audit)
        tools = self.lines(run / 'raw/tools.jsonl')
        self.assertEqual([row['action']['action'] for row in tools], ['list', 'search', 'search', 'read', 'write', 'patch', 'command'])
        self.assertEqual(tools[3]['result']['output'], 'second\n')
        self.assertIn('test-ok', tools[-1]['result']['output'])
        self.assertIn('command', self.cli('progress', run).stdout)
        self.assertIn('Tools completed.', self.cli('report', run).stdout)
        self.assertIn('completed', self.cli('watch', run, '--from-start').stdout)
        self.assertIn(run.name, self.cli('find', '--label', 'tools', '--engine', 'gemini-app').stdout)
        self.assertIn(run.name, self.cli('list', '--engine', 'gemini-app').stdout)

    def test_readonly_rejects_writes_and_detects_workspace_changes(self):
        run = self.start('look', 'READONLY', '--readonly')
        self.finish(run)
        self.assertFalse((self.work / 'blocked.txt').exists())
        self.assertFalse((self.work / 'blocked-by-command').exists())
        self.assertFalse(self.read(run / 'meta.json')['readonly_violation'])
        records = self.lines(run / 'raw/tools.jsonl')
        self.assertEqual([row['result'].get('denied') for row in records], [True, True, None])
        self.assertEqual(records[-1]['result']['output'], 'first\n')

        run = self.start('audit', 'GATE audit', '--readonly')
        (self.work / 'source.txt').write_text('external change\n')
        self.socket.with_suffix('.release').touch()
        self.finish(run)
        self.assertTrue(self.read(run / 'meta.json')['readonly_violation'])
        self.assertIn('越界', self.cli('audit', run).stdout)

    def test_invalid_action_failure_timeout_and_limits(self):
        run = self.start('format', 'INVALID')
        self.assertEqual(self.finish(run), 'This is the plain final answer.')
        rows = self.lines(run / 'events.jsonl')
        self.assertEqual(sum(row['method'] == 'task/notice' for row in rows), 2)
        run = self.start('failure', 'FAILED_TURN')
        self.finish(run, 1)
        self.assertIn('FAILED_TURN', self.read(run / 'meta.json')['reason'])
        self.env['CODEX_TASK_GEMINI_APP_TIMEOUT'] = '1'
        run = self.start('timeout', 'TIMEOUT')
        self.finish(run, 1)
        self.assertIn('TIMEOUT', self.read(run / 'meta.json')['reason'])
        self.env['CODEX_TASK_GEMINI_APP_COMMAND_TIMEOUT'] = '1'
        run = self.start('command-timeout', 'LOCAL_SLOW')
        self.finish(run)
        self.assertEqual(self.lines(run / 'raw/tools.jsonl')[0]['result']['exit_code'], 124)
        self.env.pop('CODEX_TASK_GEMINI_APP_COMMAND_TIMEOUT')
        self.env['CODEX_TASK_GEMINI_APP_OUTPUT_BYTES'] = '256'
        run = self.start('truncation', 'OUTPUT_LIMIT')
        self.finish(run)
        self.assertIn('output truncated: 256', self.lines(run / 'raw/tools.jsonl')[0]['result']['output'])
        self.env['CODEX_TASK_GEMINI_APP_STEPS'] = '1'
        run = self.start('budget', 'MULTI_STEP')
        self.finish(run, 1)
        self.assertIn('STEP_LIMIT', self.read(run / 'meta.json')['reason'])

    def test_continuation_and_lost_conversation_handoff(self):
        first = self.start('thread', 'first exchange')
        self.finish(first)
        second = Path(json.loads(self.cli('send', 'thread', '--prompt-file', self.prompt('second exchange')).stdout)['run'])
        self.finish(second)
        one, two = [self.read(run / 'meta.json') for run in (first, second)]
        self.assertEqual(one['session_id'], two['session_id'])
        self.assertEqual(one['app_conversation_id'], two['app_conversation_id'])
        self.assertEqual(two['parent_run'], first.name)

        self.socket.with_suffix('.forget').touch()
        third = Path(json.loads(self.cli('send', 'thread', 'third exchange').stdout)['run'])
        self.finish(third)
        latest = self.read(third / 'meta.json')
        self.assertEqual(latest['session_id'], two['session_id'])
        self.assertNotEqual(latest['app_conversation_id'], two['app_conversation_id'])
        outbound = next(row['text'] for row in self.lines(self.socket.with_suffix('.log'))
                        if row['op'] == 'send' and row['text'].endswith('third exchange'))
        self.assertIn('full saved exchange', outbound)
        self.assertIn('Fixture answer: first exchange', outbound)
        self.assertIn('Fixture answer: second exchange', outbound)
        self.assertIn('conversation lost', self.cli('watch', third, '--from-start').stdout)

    def test_queue_interrupt_and_stop(self):
        run = self.start('running', 'GATE first generation')
        self.until(lambda: 'A partial answer' in (run / 'events.jsonl').read_text())
        self.assertIn('A partial answer', self.cli('progress', run).stdout)
        self.assertIn('hint:', self.cli('send', 'running', 'steer', check=False).stderr)
        self.assertEqual(json.loads(self.cli('send', 'running', '--queue', 'queued answer').stdout)['delivery'], 'queued')
        self.socket.with_suffix('.release').touch()
        self.assertEqual(self.finish(run), 'Fixture answer: queued answer')
        self.assertIn('partial A partial answer', self.cli('watch', run, '--from-start').stdout)

        run = self.start('replace', 'GATE replace this')
        self.until(lambda: 'A partial answer' in (run / 'events.jsonl').read_text())
        self.cli('send', run, '--interrupt', 'replacement')
        self.assertEqual(self.finish(run), 'Fixture answer: replacement')
        self.assertIn('interrupted', (run / 'events.jsonl').read_text())
        session = self.read(run / 'meta.json')['session_id']
        opened = [row['resume'] for row in self.lines(self.socket.with_suffix('.log'))
                  if row['op'] == 'open' and row['session'] == session]
        self.assertEqual(opened, [False, True])

        run = self.start('shell', 'LOCAL_SLOW')
        pids = self.work / 'pids'
        self.until(lambda: pids.exists() and pids.read_text().strip())
        self.cli('stop', 'shell')
        self.finish(run, 1)
        self.assertEqual(self.read(run / 'meta.json')['reason'], 'stopped')

        def gone(pid):
            try:
                return process_state(pid)[0] in (b'Z', b'X')
            except ProcessLookupError:
                return True

        self.until(lambda: all(gone(int(pid)) for pid in pids.read_text().split()))
        ops = [row['op'] for row in self.lines(self.socket.with_suffix('.log'))]
        self.assertIn('disconnected', ops)
        self.assertIn('stop', ops)
        run = self.start('plain-interrupt', 'GATE interrupt')
        self.until(lambda: 'A partial answer' in (run / 'events.jsonl').read_text())
        self.cli('interrupt', run)
        self.finish(run, 1)
        self.assertEqual(self.read(run / 'meta.json')['reason'], 'interrupt')

    def test_dead_worker_close_sweep_and_engine_isolation(self):
        run = self.start('same-name', 'GATE kill worker')
        self.until(lambda: 'A partial answer' in (run / 'events.jsonl').read_text())
        os.kill(self.read(run / 'meta.json')['pid'], signal.SIGKILL)
        self.assertIn('failed', json.loads(self.cli('wait', run, '--timeout', 15).stdout)['progress'])
        self.assertEqual(json.loads(self.cli('progress', run).stdout)['status'], 'failed')
        self.assertIn('worker disappeared', self.cli('watch', run, '--from-start', check=False).stdout)
        self.assertEqual(self.cli('find', '--label', 'same-name', '--engine', 'gemini-app', '--running').stdout, '')
        self.assertIn('would remove', self.cli('sweep', '--engine', 'gemini-app').stdout)
        self.cli('sweep', '--engine', 'gemini-app', '--apply')
        self.assertFalse((run / 'tmp').exists())
        other = self.start('same-name', 'instant', engine='codex')
        self.finish(other)
        self.assertEqual(other.parent, self.runs)
        self.assertIn('multiple engines', self.cli('send', 'same-name', 'ambiguous', check=False).stderr)
        self.cli('close', 'same-name', '--engine', 'gemini-app')
        self.assertIn('same-name closed', self.cli('tasks', '--engine', 'gemini-app').stdout)
        self.assertIn('closed', self.cli('send', 'same-name', '--engine', 'gemini-app', 'after close', check=False).stderr)
        reopened = self.start('same-name', 'reopened', new=False)
        self.assertIn('reopened', self.finish(reopened))

    def test_conflicts_with_codex_writer_and_policy_configuration(self):
        self.policy.write_text(json.dumps({'max_concurrent': 1, 'deny_read': [str(self.base / 'private')]}))
        codex = self.start('holding', 'slow', engine='codex')
        self.assertFalse((codex / 'exit_code').exists())
        refused = self.start('workspace-conflict', 'hello', check=False)
        self.assertIn('workspace writer already active', refused.stdout)
        run = self.start('allowed', 'hello', '--allow-concurrent')
        self.finish(run)
        self.assertEqual(self.read(run / 'meta.json')['deny_read'], [str(self.base / 'private')])
        self.cli('stop', codex)
        self.finish(codex, 1)
        self.policy.write_text('{}')
        run = self.start('app-writer', 'GATE app owns workspace')
        refused = self.start('codex-conflict', 'instant', engine='codex', check=False)
        self.assertIn('workspace writer already active', refused.stdout)
        self.cli('stop', run)
        self.finish(run, 1)

    def test_deep_research_confirms_plan_and_skips_tools(self):
        run = self.start('research', 'Research a topic', '--deep-research')
        self.assertEqual(self.finish(run), 'Research fixture answer.')
        self.assertFalse((run / 'raw/tools.jsonl').exists())
        plan = next(row for row in self.lines(run / 'events.jsonl') if row['method'] == 'task/research_plan')
        self.assertEqual(plan['params']['text'], '1. Find primary sources.\n2. Compare findings.')
        self.assertIn('confirm_plan', [row['op'] for row in self.lines(self.socket.with_suffix('.log'))])
        self.assertIn('Compare findings', self.cli('progress', run).stdout)
        second = Path(json.loads(self.cli('send', 'research', '--prompt-file', self.prompt('Follow-up research')).stdout)['run'])
        self.assertEqual(self.finish(second), 'Research fixture answer.')
        self.socket.with_suffix('.unsupported').touch()
        reply = self.start('research-unavailable', 'topic', '--deep-research', check=False)
        self.assertIn('UNSUPPORTED', reply.stdout)
        self.assertFalse(json.loads(reply.stdout)['started'])


class DesktopToolTests(unittest.TestCase):
    def test_protocol_and_readonly_segments(self):
        self.assertIsNone(parse_action('```json\n{"action":"read","path":"source","start":true}\n```'))
        self.assertIsNone(parse_action('{"action":"search","path":".","query":"a","mode":"other"}'))
        self.assertIsNone(parse_action('```json\n{"action":"finish","answer":"one"}\n```\n'
                                       '```json\n{"action":"finish","answer":"two"}\n```'))
        self.assertTrue(readonly_command('git status && cat source.txt | head'))
        for line in ('head > file', 'cat $(touch file)', 'ls | touch x', 'rg --pre=touch text',
                     'cat < input', 'git show --ext-diff HEAD'):
            self.assertFalse(readonly_command(line), line)

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/sandbox-exec').is_file(), 'requires macOS sandbox-exec')
    def test_real_sandbox_bounds_writes_denies_network_and_private_reads(self):
        with tempfile.TemporaryDirectory(prefix='gemini-app-seatbelt-', dir='/tmp') as directory:
            root = Path(directory).resolve()
            work, extra, state, temp = (root / part for part in ('work', 'extra', 'runs', 'tmp'))
            for path in (work, extra, state, temp):
                path.mkdir()
            secret = work / 'secret'
            secret.write_text('denied content')
            meta = dict(cwd=str(work), writable_roots=[str(extra)], readonly=False, network_access=False,
                        deny_read=[str(secret)])
            tools = Tools(meta, temp, state, root / 'app.sock', output_limit=2048, seconds=5, tick=lambda: None)
            probe = tools.run(['/usr/bin/true'])
            if 'sandbox_apply: Operation not permitted' in probe['output']:
                self.skipTest('the enclosing sandbox disallows starting a nested Seatbelt profile')
            self.assertEqual(probe['exit_code'], 0, probe)
            self.assertEqual(tools.action(dict(action='write', path='inside', text='ok'))['exit_code'], 0)
            self.assertEqual(tools.action(dict(action='write', path=str(extra / 'allowed'), text='ok'))['exit_code'], 0)
            self.assertNotEqual(tools.action(dict(action='write', path=str(root / 'outside'), text='blocked'))['exit_code'], 0)
            self.assertNotEqual(tools.action(dict(action='read', path='secret'))['exit_code'], 0)
            self.assertNotEqual(tools.run(['/bin/sh', '-c', 'touch ../escaped'])['exit_code'], 0)
            self.assertNotEqual(tools.run([sys.executable, '-c',
                'import socket; socket.socket().bind(("127.0.0.1", 0))'])['exit_code'], 0)
            self.assertFalse((root / 'outside').exists())
            self.assertFalse((root / 'escaped').exists())
            meta['readonly'] = True
            readonly = Tools(meta, temp, state, root / 'app.sock', output_limit=2048, seconds=5, tick=lambda: None)
            self.assertNotEqual(readonly.run(['/bin/sh', '-c', 'touch read-only'])['exit_code'], 0)
            self.assertEqual(readonly.run(['/bin/sh', '-c', 'touch "$TMPDIR/scratch"'])['exit_code'], 0)


if __name__ == '__main__':
    unittest.main()
