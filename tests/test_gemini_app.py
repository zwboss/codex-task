"""Integration tests for the Gemini App driver and independent tests for its macOS confinement."""
import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import gemini_app_bridge
from task_engines import EngineError, choose
from task_gemini_app_tools import Tools, apply_patch, parse_action, readonly_command
from task_io import process_cmdline, process_state

ROOT = Path(__file__).resolve().parents[1]
FAKE = ROOT / 'tests/fake_gemini_app_bridge.py'
BAD_DATE_PLIST = b'''<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>ProgramArguments</key><array>
<date>whatever</date>
</array></dict></plist>
'''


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

    def start(self, name, prompt, *flags, check=True, engine='gemini-app', new=True, cwd=None):
        reply = self.cli('start', '--engine', engine, '--task', name, *(['--new'] if new else []),
                         '--cwd', cwd or self.work, '--prompt-file', self.prompt(prompt), *flags, check=check)
        return Path(json.loads(reply.stdout.splitlines()[0])['run']) if check else reply

    def start_async(self, name, prompt, *flags):
        cmd = [sys.executable, str(FAKE), 'start', '--engine', 'gemini-app', '--task', name, '--new',
               '--cwd', str(self.work), '--prompt-file', str(self.prompt(prompt)), *flags]
        proc = subprocess.Popen(cmd, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

        def cleanup():
            if proc.poll() is None:
                proc.terminate()
            if not proc.stdout.closed or not proc.stderr.closed:
                proc.communicate(timeout=5)

        self.addCleanup(cleanup)
        return proc

    def admitted_run(self, name):
        def match():
            for file in self.runs.glob('.engines/gemini-app/*/meta.json'):
                meta = self.read(file)
                if meta.get('task') == name and meta.get('admitted'):
                    return file.parent
        return self.until(match)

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
        plist = self.base / 'Library/LaunchAgents' / f'{gemini_app_bridge.LABEL}.plist'
        plist.parent.mkdir(parents=True)
        plist.write_bytes(plistlib.dumps(dict(ProgramArguments=['/bin/sh', '-c', ':'])))
        check = self.read_config('check')
        self.assertTrue(check['logged_in'] and check['hidden'] and check['accessibility'])
        self.assertEqual(check['plist_program'], '/bin/sh')
        self.assertIsNone(check['parent_is_sh'])  # Older bridges do not report their parent.
        self.assertEqual(self.read_config('dump')['tree']['role'], 'AXWindow')
        ask = subprocess.run([sys.executable, str(ROOT / 'gemini-app-ask'), 'one question'], env=self.env,
                             text=True, capture_output=True, timeout=10)
        self.assertEqual(ask.returncode, 0, ask.stderr)
        self.assertIn('one question', ask.stdout)
        engines = json.loads(self.cli('engines').stdout)
        self.assertEqual(engines['gemini-app']['binary'], str(self.socket))
        self.assertFalse(engines['gemini-app']['capabilities']['attest'])
        self.close_server()
        unavailable = self.cli('gemini-app', 'check', check=False)
        diagnostics = json.loads(unavailable.stdout)
        self.assertEqual(diagnostics['plist_program'], '/bin/sh')
        self.assertFalse(diagnostics['bridge'])
        self.assertIsNone(diagnostics['accessibility'])
        for reply in (unavailable, self.start('missing', 'hello', check=False)):
            self.assertEqual(reply.returncode, 3)
            self.assertIn('ENGINE_NOT_FOUND', reply.stderr)
            self.assertIn('codex-task gemini-app install', reply.stderr)

    def read_config(self, op):
        return json.loads(self.cli('gemini-app', op).stdout)

    def test_check_keeps_a_connected_bridge_visible_after_timeout(self):
        stalled = self.base / 'stalled.sock'
        request = gemini_app_bridge.request
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(stalled))
            stalled.chmod(0o600)
            listener.listen()
            listener.settimeout(2)
            with patch.dict(os.environ, dict(self.env, CODEX_TASK_GEMINI_APP_SOCKET=str(stalled))), \
                    patch('gemini_app_bridge.request',
                          side_effect=lambda path, op, **_: request(path, op, timeout=.1)), \
                    contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(EngineError) as error:
                gemini_app_bridge.admin(SimpleNamespace(bridge_action='check'), self.runs)
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(2)
                with connection.makefile('rb') as stream:
                    self.assertEqual(json.loads(stream.readline())['op'], 'check')
        self.assertEqual(error.exception.code, 3)
        self.assertIn('TIMEOUT', str(error.exception))
        reply = json.loads(output.getvalue())
        self.assertTrue(reply['bridge'])
        self.assertFalse(reply['ready'])
        self.assertEqual(reply['code'], 'TIMEOUT')

    def test_check_reports_unknown_program_for_a_malformed_plist(self):
        plist = self.base / 'Library/LaunchAgents' / f'{gemini_app_bridge.LABEL}.plist'
        plist.parent.mkdir(parents=True)
        plist.write_bytes(BAD_DATE_PLIST)
        reply = self.read_config('check')
        self.assertTrue(reply['bridge'] and reply['ready'] and reply['accessibility'])
        self.assertIsNone(reply['plist_program'])

    def test_socket_directory_and_peer_identity(self):
        # The live fake is a same-UID peer, including the Darwin getpeereid path.
        with gemini_app_bridge.connect(self.socket) as peer:
            self.assertEqual(gemini_app_bridge.peer_uid(peer), os.getuid())
        mode = self.base.stat().st_mode & 0o777
        for permissions in (0o770, 0o707):
            self.base.chmod(permissions)
            try:
                with self.assertRaisesRegex(gemini_app_bridge.BridgeError, 'socket parent'):
                    gemini_app_bridge.connect(self.socket)
            finally:
                self.base.chmod(mode)
        with patch('gemini_app_bridge.os.getuid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(gemini_app_bridge.BridgeError, 'socket parent'):
                gemini_app_bridge.connect(self.socket)
        with patch('gemini_app_bridge.peer_uid', return_value=os.getuid() + 1):
            with self.assertRaisesRegex(gemini_app_bridge.BridgeError, 'different UID'):
                gemini_app_bridge.request(self.socket, 'check')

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
        commands = [row['params'] for row in self.lines(run / 'events.jsonl') if row['method'] == 'task/command']
        self.assertEqual([row['status'] for row in commands], ['running', 'completed'])
        self.assertEqual(commands[0]['id'], commands[1]['id'])
        self.assertEqual(commands[1]['exit_code'], 0)
        self.assertIn('command', self.cli('progress', run).stdout)
        self.assertIn('Tools completed.', self.cli('report', run).stdout)
        self.assertIn('completed', self.cli('watch', run, '--from-start').stdout)
        self.assertIn(run.name, self.cli('find', '--label', 'tools', '--engine', 'gemini-app').stdout)
        self.assertIn(run.name, self.cli('list', '--engine', 'gemini-app').stdout)

    def test_patch_event_keeps_renamed_paths_after_revert(self):
        run = self.start('patch-history', 'PATCH_RENAME')
        self.finish(run)
        audit = json.loads(self.cli('audit', run).stdout.split('== audit\n', 1)[1])
        self.assertEqual(audit['workspace_changes'], [])
        self.assertEqual(audit['event_workspace_paths'], ['renamed.txt', 'source.txt'])
        patch_event = next(row['params'] for row in self.lines(run / 'events.jsonl')
                           if row['params'].get('name') == 'patch')
        self.assertEqual(patch_event['paths'], [str(self.work / name) for name in ('renamed.txt', 'source.txt')])

    def test_patch_from_subdirectory_uses_relative_paths_and_checks_every_target(self):
        cwd = self.work / 'sub folder'
        cwd.mkdir()
        local = cwd / 'source.txt'
        local.write_text('local\n')
        run = self.start('subdir-patch', 'SUBDIR_PATCH', cwd=cwd)
        self.finish(run)
        invalid, read, valid = [row['result'] for row in self.lines(run / 'raw/tools.jsonl')]
        self.assertNotEqual(invalid['exit_code'], 0)
        self.assertIn('within --cwd', invalid['output'])
        self.assertEqual(read['output'], 'local\n')
        self.assertEqual(valid['paths'], [str(local)])
        self.assertEqual(local.read_text(), 'updated\n')
        self.assertEqual((self.work / 'source.txt').read_text(), 'first\nsecond\n')
        sent = next(row['text'] for row in self.lines(self.socket.with_suffix('.log'))
                    if row.get('text', '').startswith('Local tool result.'))
        self.assertIn('within --cwd', sent)

    def test_live_and_final_git_queries_ignore_workspace_path(self):
        git = self.work / 'git'
        git.write_text('#!/bin/sh\nexit 95\n')
        git.chmod(0o755)
        self.env['PATH'] = str(self.work) + os.pathsep + self.env['PATH']
        run = self.start('trusted-git', 'GATE git audit')
        self.assertTrue(Path(self.read(run / 'meta.json')['audit_git']).is_absolute())
        (self.work / 'source.txt').write_text('changed while running\n')
        progress = json.loads(self.cli('progress', run).stdout)
        self.assertIn('source.txt', progress['workspace_changes'])
        self.assertIn('Live comparison', self.cli('audit', run).stdout)
        self.socket.with_suffix('.release').touch()
        self.finish(run)
        self.assertIn('source.txt |', self.cli('report', run, '--full').stdout)

    def test_repository_discovery_failure_refuses_start(self):
        broken = self.base / 'broken'
        broken.mkdir()
        (broken / '.git').write_text('gitdir: missing\n')
        result = self.start('bad-git', 'fixture', cwd=broken, check=False)
        self.assertEqual(result.returncode, 3, (result.stdout, result.stderr))
        self.assertIn('GIT_ERROR', result.stderr)
        self.assertIn('Git repository detection failed', result.stderr)

    def test_submission_controls_launch_receipt_and_keeps_incremental_transcript(self):
        failed = self.start('pre-submit-failure', 'PRE_SUBMIT_FAIL', check=False)
        receipt = json.loads(failed.stdout)
        self.assertFalse(receipt['started'])
        self.assertIn('AX_ACTION_FAILED', receipt['reason'])
        self.assertFalse((Path(receipt['run']) / 'raw/transcript.jsonl').exists())

        waiting = self.start_async('pre-submit-wait', 'PRE_SUBMIT_GATE')
        run = self.admitted_run('pre-submit-wait')
        wire = self.socket.with_suffix('.log')
        request = self.until(lambda: next((req for req in self.lines(wire)
                                           if req.get('text', '').endswith('PRE_SUBMIT_GATE')), None))
        self.assertGreater(request['deadline_unix'], time.time())
        self.assertIsNone(waiting.poll())
        self.assertFalse(self.read(run / 'meta.json').get('started'))
        self.socket.with_suffix('.release').touch()
        out, err = waiting.communicate(timeout=8)
        self.assertEqual(waiting.returncode, 0, (out, err))
        self.assertTrue(json.loads(out)['started'])
        self.finish(run)
        self.assertEqual(self.lines(run / 'raw/transcript.jsonl')[0]['role'], 'user')

        run = self.start('partial-history', 'GATE before worker death')
        self.until(lambda: 'from Gemini.' in (run / 'events.jsonl').read_text())
        partials = [row['text'] for row in self.lines(run / 'raw/transcript.jsonl')
                    if row['role'] == 'assistant_delta']
        self.assertEqual(partials, ['A partial answer ', 'from Gemini.'])
        os.kill(self.read(run / 'meta.json')['pid'], signal.SIGKILL)
        self.until(lambda: json.loads(self.cli('wait', run, '--timeout', 0).stdout)['done'])
        self.socket.with_suffix('.forget').touch()
        reply = self.cli('send', 'partial-history', 'finish after handoff')
        self.finish(Path(json.loads(reply.stdout)['run']))
        recovered = next(row['text'] for row in self.lines(wire)
                         if row.get('text', '').endswith('finish after handoff'))
        self.assertIn('GATE before worker death', recovered)
        self.assertIn('"role": "assistant_partial", "text": "A partial answer from Gemini."', recovered)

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
        self.assertEqual(self.read(run / 'meta.json')['app_stop']['status'], 'stopped')

        run = self.start('shell', 'LOCAL_SLOW')
        pids = self.work / 'pids'
        self.until(lambda: pids.exists() and pids.read_text().strip())
        self.cli('stop', 'shell')
        self.finish(run, 1)
        self.assertEqual(self.read(run / 'meta.json')['reason'], 'stopped')
        self.assertEqual(self.read(run / 'meta.json')['app_stop']['status'], 'idle')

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

    def test_stop_unconfirmed_is_part_of_final_receipt(self):
        run = self.start('unconfirmed', 'GATE wait for stop')
        self.until(lambda: 'from Gemini.' in (run / 'events.jsonl').read_text())
        self.socket.with_suffix('.stop-unconfirmed').touch()
        self.cli('stop', run)
        self.finish(run, 1)
        final = json.loads(self.cli('wait', run, '--timeout', 0).stdout)
        self.assertEqual(final['app_stop']['status'], 'unconfirmed')
        self.assertIn('STOP_UNCONFIRMED', final['reason'])
        self.assertIn('STOP_UNCONFIRMED', self.cli('report', run).stdout)
        self.assertFalse(any(row['method'] == 'task/notice' and row['params'].get('kind') == 'stop'
                             for row in self.lines(run / 'events.jsonl')))

    def test_stop_immediately_after_submission_reports_unconfirmed_without_end_signal(self):
        run = self.start('submitted-only', 'SUBMITTED_ONLY fixture')
        self.cli('stop', run)
        self.finish(run, 1)
        receipt = json.loads(self.cli('wait', run, '--timeout', 0).stdout)
        self.assertEqual(receipt['app_stop']['status'], 'unconfirmed')
        self.assertIn('STOP_UNCONFIRMED', receipt['reason'])

    def test_waiting_replacement_and_stop(self):
        owner = self.start('owner', 'GATE owns App', '--readonly')
        waiting = self.start_async('waiting', 'discard original', '--readonly')
        cancel = self.start_async('cancel', 'discard canceled run', '--readonly')
        replaced_run = self.admitted_run('waiting')
        canceled_run = self.admitted_run('cancel')
        self.cli('send', replaced_run, '--interrupt', 'first replacement')
        self.cli('send', replaced_run, '--interrupt', 'last replacement')
        self.cli('stop', canceled_run)
        self.finish(canceled_run, 1)
        out, err = cancel.communicate(timeout=8)
        self.assertEqual(cancel.returncode, 2, (out, err))
        self.assertFalse(json.loads(out)['started'])
        self.assertIsNone(waiting.poll())
        self.socket.with_suffix('.release').touch()
        self.finish(owner)
        out, err = waiting.communicate(timeout=8)
        self.assertEqual(waiting.returncode, 0, (out, err))
        self.assertEqual(self.finish(replaced_run), 'Fixture answer: last replacement')
        wire = self.socket.with_suffix('.log').read_text()
        for discarded in ('discard original', 'first replacement', 'discard canceled run'):
            self.assertNotIn(discarded, wire)

    def test_dead_worker_cleanup_precedes_next_writer_and_persists_terminal_state(self):
        cases = ('wait', 'list', 'report', 'writer')
        for observer in cases:
            with self.subTest(observer=observer):
                pids = self.work / 'pids'
                pids.unlink(missing_ok=True)
                run = self.start(f'dead-{observer}', 'LOCAL_SLOW')
                self.until(lambda: pids.exists() and pids.read_text().strip())
                group, child = map(int, pids.read_text().split())
                marker = run / 'local_process.json'
                self.assertEqual(self.read(marker)['pgid'], group)
                self.assertEqual(self.lines(run / 'events.jsonl')[-1]['params']['status'], 'running')
                pid = self.read(run / 'meta.json')['pid']
                os.kill(pid, signal.SIGKILL)

                def gone(pid):
                    try:
                        return process_state(pid)[0] in (b'Z', b'X')
                    except (FileNotFoundError, ProcessLookupError):
                        return True

                self.until(lambda: gone(pid))
                if observer == 'wait':
                    self.cli('wait', run, '--timeout', 0)
                elif observer == 'list':
                    self.cli('list', '--engine', 'gemini-app')
                elif observer == 'report':
                    self.cli('report', run)
                else:
                    successor = self.start('successor', 'instant', engine='codex')
                    self.finish(successor)
                self.assertTrue((run / 'exit_code').exists())
                self.assertIn('worker disappeared', self.finish(run, 1))
                self.assertFalse(marker.exists())
                self.until(lambda: gone(group) and gone(child))
                final = json.loads(self.cli('wait', run, '--timeout', 0).stdout)
                self.assertTrue(final['done'])
                self.assertEqual(final['exit_code'], 1)
                self.assertIn('failed 1', self.cli('list', '--engine', 'gemini-app').stdout)
                commands = [row['params'] for row in self.lines(run / 'events.jsonl') if row['method'] == 'task/command']
                self.assertEqual([row['status'] for row in commands], ['running', 'interrupted'])
                self.assertEqual(commands[-1]['exit_code'], -signal.SIGKILL)
                self.assertIn('"exit_code": -9', self.cli('audit', run).stdout)

    def test_dead_worker_close_sweep_and_engine_isolation(self):
        run = self.start('same-name', 'GATE kill worker')
        self.until(lambda: 'A partial answer' in (run / 'events.jsonl').read_text())
        os.kill(self.read(run / 'meta.json')['pid'], signal.SIGKILL)
        final = json.loads(self.cli('wait', run, '--timeout', 15).stdout)
        self.assertTrue(final['done'])
        self.assertEqual(final['exit_code'], 1)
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

    def test_sweep_preview_leaves_dead_worker_process_and_records_alone(self):
        from task_watch import worker_gone

        run = self.start('sweep-preview', 'LOCAL_SLOW')
        pids = self.work / 'pids'
        self.until(lambda: pids.exists() and pids.read_text().strip())
        group = int(pids.read_text().split()[0])
        meta = self.read(run / 'meta.json')
        os.kill(meta['pid'], signal.SIGKILL)
        self.until(lambda: worker_gone(meta))
        before = {name: (run / name).read_bytes() for name in ('meta.json', 'events.jsonl', 'local_process.json')}
        listing = self.cli('sweep', '--engine', 'gemini-app').stdout
        self.assertIn('would remove', listing)
        self.assertEqual(before, {name: (run / name).read_bytes() for name in before})
        self.assertFalse((run / 'exit_code').exists())
        self.assertFalse((run / 'result.md').exists())
        self.assertNotIn(process_state(group)[0], (b'Z', b'X'))
        self.cli('sweep', '--engine', 'gemini-app', '--apply')
        self.assertIn('worker disappeared', self.finish(run, 1))
        self.assertFalse((run / 'tmp').exists())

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


class LaunchAgentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        self.runs, self.socket = home / 'state/runs', home / 'app.sock'
        self.binary = self.runs.parent / 'gemini-app-bridge'
        environment = patch.dict(os.environ, HOME=str(home), CODEX_TASK_GEMINI_APP_SOCKET=str(self.socket))
        environment.start()
        self.addCleanup(environment.stop)
        self.plist = gemini_app_bridge.launch_agent_plist()
        self.plist.parent.mkdir(parents=True)
        self.domain = f'gui/{os.getuid()}'
        self.target = f'{self.domain}/{gemini_app_bridge.LABEL}'
        self.commands = []
        self.output = io.StringIO()
        self.elapsed = 0

    def install(self, respond):
        def run(argv, **kwargs):
            if argv[0] == '/usr/bin/swiftc':
                Path(argv[-1]).write_text('compiled fixture')
                return subprocess.CompletedProcess(argv, 0)
            self.assertEqual(argv[0], '/bin/launchctl')
            self.assertGreater(kwargs['timeout'], 0)
            self.assertLessEqual(kwargs['timeout'], gemini_app_bridge.LAUNCHCTL_TIMEOUT)
            self.commands.append(tuple(argv[1:]))
            returncode, stdout, stderr = respond(argv[1])
            return subprocess.CompletedProcess(argv, returncode, stdout, stderr)

        def sleep(seconds):
            self.elapsed += seconds

        clock = SimpleNamespace(monotonic=lambda: self.elapsed, sleep=sleep)
        with patch.object(sys, 'platform', 'darwin'), \
                patch('gemini_app_bridge.subprocess.run', side_effect=run), \
                patch('gemini_app_bridge.time', clock), contextlib.redirect_stdout(self.output):
            gemini_app_bridge.install(self.runs, print_only=False)

    def test_install_waits_for_label_and_old_process_then_confirms_registration(self):
        legacy_program = self.runs.parent / 'old-state' / self.binary.name
        self.plist.write_bytes(plistlib.dumps(dict(ProgramArguments=[str(legacy_program), str(self.socket)])))
        statuses = iter([(0, '\tpid = 123\n'), (0, ''), (113, ''), (113, ''), (0, '')])

        def respond(command):
            if command == 'print':
                code, stdout = next(statuses)
                return code, stdout, ''
            if command == 'bootout':
                self.assertEqual(gemini_app_bridge.plist_program(self.plist), str(legacy_program))
            if command == 'bootstrap':
                self.assertEqual(gemini_app_bridge.plist_program(self.plist), '/bin/sh')
                self.assertEqual(self.binary.read_text(), 'compiled fixture')
            return 0, '', ''

        with patch('gemini_app_bridge.process_state', side_effect=[(b'R', 9), (b'R', 9), ProcessLookupError()]):
            self.install(respond)

        job = ('print', self.target)
        self.assertEqual(self.commands, [
            job, ('bootout', self.target), job, job, job, ('bootstrap', self.domain, str(self.plist)), job,
        ])
        self.assertIn('Updated the existing LaunchAgent', self.output.getvalue())

    def test_install_times_out_before_replacing_files_when_label_stays_registered(self):
        self.binary.parent.mkdir()
        self.binary.write_text('old binary')
        old_plist = plistlib.dumps(dict(ProgramArguments=[str(self.binary), str(self.socket)]))
        self.plist.write_bytes(old_plist)
        with self.assertRaises(EngineError) as error:
            self.install(lambda _: (0, '', ''))
        self.assertEqual(error.exception.code, 3)
        self.assertIn('did not exit and release its label within 10 seconds', str(error.exception))
        self.assertAlmostEqual(self.elapsed, 10)
        self.assertIn(('bootout', self.target), self.commands)
        self.assertNotIn('bootstrap', [command[0] for command in self.commands])
        self.assertEqual(self.plist.read_bytes(), old_plist)
        self.assertEqual(self.binary.read_text(), 'old binary')
        self.assertEqual(list(self.binary.parent.iterdir()), [self.binary])

    def test_install_retries_bootstrap_once_and_verifies_success(self):
        responses = iter([(113, '', ''), (5, '', 'busy'), (0, '', ''), (0, '', '')])
        self.install(lambda _: next(responses))
        bootstrap = ('bootstrap', self.domain, str(self.plist))
        self.assertEqual(self.commands, [('print', self.target), bootstrap, bootstrap, ('print', self.target)])

    def test_install_reports_both_bootstrap_failures_and_manual_recovery(self):
        responses = iter([(113, '', ''), (5, '', 'busy'), (5, '', 'fixture bootstrap failure')])
        with self.assertRaises(EngineError) as error:
            self.install(lambda _: next(responses))
        self.assertEqual(error.exception.code, 3)
        message = str(error.exception)
        self.assertIn('INSTALL_FAILED: LaunchAgent bootstrap failed after two attempts', message)
        self.assertIn('fixture bootstrap failure', message)
        self.assertIn(f'/bin/launchctl print {self.target}', message)
        self.assertIn(f'/bin/launchctl bootout {self.target}', message)
        self.assertIn(f'/bin/launchctl bootstrap {self.domain} {shlex.quote(str(self.plist))}', message)
        self.assertEqual([command[0] for command in self.commands], ['print', 'bootstrap', 'bootstrap'])

    def test_install_requires_registration_even_if_bootstrap_succeeds(self):
        with self.assertRaises(EngineError) as error:
            self.install(lambda command: (113 if command == 'print' else 0, '', ''))
        self.assertIn('was still unregistered', str(error.exception))
        self.assertEqual([command[0] for command in self.commands].count('bootstrap'), 2)

    def test_install_replaces_a_malformed_plist(self):
        self.plist.write_bytes(BAD_DATE_PLIST)
        responses = iter([(113, '', ''), (0, '', ''), (0, '', '')])
        self.install(lambda _: next(responses))
        self.assertEqual(gemini_app_bridge.plist_program(self.plist), '/bin/sh')


class DesktopToolTests(unittest.TestCase):
    def test_install_print_leaves_an_independent_home_tree_unchanged(self):
        for preexisting_library in (False, True):
            with self.subTest(preexisting_library=preexisting_library):
                with tempfile.TemporaryDirectory(prefix='gemini-app-install-home-', dir='/tmp') as directory:
                    home = Path(directory).resolve()
                    library = home / 'Library'
                    if preexisting_library:
                        library.mkdir()
                        (library / 'fixture').write_text('already present')
                    state = home / "state ' fixture"
                    socket = state / "app ' fixture.sock"
                    env = dict(os.environ, HOME=str(home), CODEX_TASK_RUNS=str(state / 'runs'),
                               CODEX_TASK_GEMINI_APP_SOCKET=str(socket), PYTHONDONTWRITEBYTECODE='1')
                    env.pop('CODEX_TASK_WORKER', None)

                    def tree():
                        return {p.relative_to(home): (p.lstat().st_mode, p.read_bytes() if p.is_file() else None)
                                for p in home.rglob('*')}

                    before = tree()
                    reply = subprocess.run([sys.executable, str(ROOT / 'codex_task.py'), 'gemini-app', 'install', '--print'],
                                           env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(reply.returncode, 0, reply.stderr)
                    xml = reply.stdout[reply.stdout.index('<?xml'):reply.stdout.index('</plist>') + 8]
                    agent = plistlib.loads(xml.encode())
                    self.assertEqual(agent['LimitLoadToSessionType'], 'Aqua')
                    shell, option, script = agent['ProgramArguments']
                    self.assertEqual((shell, option), ('/bin/sh', '-c'))
                    self.assertTrue(script.endswith('; :'))
                    self.assertIn(f"{shlex.quote(str(state / 'gemini-app-bridge'))} {shlex.quote(str(socket))} &", script)
                    self.assertIn('launchctl bootstrap gui/', reply.stdout)
                    self.assertEqual(tree(), before)

    def test_install_docs_use_the_reported_accessibility_result(self):
        for name, heading in (('README.md', '用 Gemini 后台改代码'), ('docs/engines.md', 'Gemini App 怎么跑')):
            with self.subTest(document=name):
                section = (ROOT / name).read_text().split(f'## {heading}\n', 1)[1].split('\n## ', 1)[0]
                self.assertIn('通过 `/bin/sh` 启动桥接', section)
                self.assertIn('一直是父进程', section)
                self.assertRegex(section, r'`/bin/sh`[^。]*授权|`/bin/sh` 授予辅助功能权限')
                self.assertIn('以 `codex-task gemini-app check` 的 `accessibility` 字段为准', section)
                self.assertNotRegex(section, '一次即可|授予一次|一次性授予|完全磁盘访问|屏幕录制')

    def test_shell_forwards_signals_and_waits_for_the_child(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            base = Path(directory).resolve()
            interpreter = base / 'python'
            interpreter.symlink_to(sys.executable)
            bridge = base / "bridge ' fixture"
            bridge.write_text(f"""#!{interpreter}
import os
import signal
import sys
import time
from pathlib import Path

if sys.argv[1] == 'fail':
    sys.exit(17)
ready = Path(sys.argv[1])

def stop(signum, _):
    time.sleep(.2)
    ready.with_suffix('.stopped').write_text(f'{{os.getppid()}} {{signum}}')
    sys.exit(0)

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGHUP, stop)
started = ready.with_suffix('.starting')
started.write_text(f'{{os.getpid()}} {{os.getppid()}}')
started.replace(ready)
time.sleep(60)
""")
            bridge.chmod(0o700)
            failed = subprocess.run(gemini_app_bridge.bridge_arguments(bridge, 'fail'),
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(failed.returncode, 17, failed.stderr)

            for signum, forwarded, status in ((signal.SIGTERM, signal.SIGTERM, 0),
                                              (signal.SIGINT, signal.SIGTERM, 0),
                                              (signal.SIGHUP, signal.SIGHUP, 129)):
                with self.subTest(signal=signum):
                    socket = base / f"app ' fixture {signum}.sock"
                    args = gemini_app_bridge.bridge_arguments(bridge, socket)
                    with subprocess.Popen(args, start_new_session=True) as shell:
                        try:
                            deadline = time.monotonic() + 5
                            while not socket.exists() and shell.poll() is None and time.monotonic() < deadline:
                                time.sleep(.01)
                            child, parent = map(int, socket.read_text().split())
                            self.assertEqual(parent, shell.pid)
                            self.assertEqual(process_cmdline(shell.pid)[:2], [b'/bin/sh', b'-c'])
                            shell.send_signal(signum)
                            self.assertEqual(shell.wait(timeout=5), status)
                            self.assertEqual(list(map(int, socket.with_suffix('.stopped').read_text().split())),
                                             [shell.pid, int(forwarded)])
                            with self.assertRaises(ProcessLookupError):
                                os.kill(child, 0)
                        finally:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(shell.pid, signal.SIGKILL)

    def test_action_protocol_requires_a_single_marked_terminal_block(self):
        valid = '{"action":"finish","answer":"yes"}'
        marked = '{"protocol":"codex-task","action":"finish","answer":"yes"}'
        self.assertEqual(parse_action(marked), dict(action='finish', answer='yes'))
        self.assertEqual(parse_action('action\n' + marked), dict(action='finish', answer='yes'))
        self.assertEqual(parse_action('Explanation.\naction\n' + marked), dict(action='finish', answer='yes'))
        self.assertEqual(parse_action('Examples\n```python\nprint(1)\n```\n```json\n' + valid
                                      + '\n```\n~~~action\n' + marked + '\n~~~~'), dict(action='finish', answer='yes'))
        self.assertEqual(parse_action('```action\n' + marked.replace('yes', 'earlier') + '\n```\n'
                                      '```action\n' + marked + '\n```'), dict(action='finish', answer='yes'))
        for invalid in (valid, 'json\n' + valid, '```json\n' + valid + '\n```',
                        '```action\n' + valid + '\n```', 'Explanation ' + marked,
                        '```action\n' + marked + '\n```\ntrailing prose',
                        '```action\n' + marked + '\n```\n```action\n' + valid + '\n```',
                        '````python\n```\n```action\n' + marked + '\n```', '    ```action\n' + marked + '\n```',
                        '```action\n{"protocol":"codex-task","action":"write","action":"finish","answer":"yes"}\n```',
                        '{"protocol":"other","protocol":"codex-task","action":"finish","answer":"yes"}'):
            self.assertIsNone(parse_action(invalid), invalid)

    def test_protocol_and_readonly_segments(self):
        self.assertIsNone(parse_action('```action\n{"protocol":"codex-task","action":"read","path":"source","start":true}\n```'))
        self.assertIsNone(parse_action('{"protocol":"codex-task","action":"search","path":".","query":"a","mode":"other"}'))
        self.assertTrue(readonly_command('git status && cat source.txt | head'))
        for line in ('head > file', 'cat $(touch file)', 'ls | touch x', 'rg --pre=touch text',
                     'cat < input', 'git show --ext-diff HEAD'):
            self.assertFalse(readonly_command(line), line)

    def test_structured_writes_and_patches_refuse_git_metadata(self):
        with tempfile.TemporaryDirectory(prefix='gemini-app-git-metadata-', dir='/tmp') as directory:
            root = Path(directory).resolve()
            work, extra, temp = (root / part for part in ('work', 'extra', 'tmp'))
            for path in (work, extra, temp):
                path.mkdir()
            gitdir = extra / 'metadata'
            subprocess.run(['git', 'init', '-q', '--separate-git-dir', gitdir, work], check=True)
            (work / 'alias').symlink_to(gitdir, target_is_directory=True)
            meta = dict(cwd=str(work), writable_roots=[str(extra)], readonly=False, network_access=False, deny_read=[])
            tools = Tools(meta, temp, root / 'runs', root / 'app.sock',
                          output_limit=2048, seconds=5, tick=lambda: None)
            self.assertIn(str(gitdir), tools.git_paths)
            self.assertIn(str(work / '.git'), tools.profile)
            self.assertIn(str(gitdir), tools.profile)
            info = (work / '.git').read_text()
            with patch('task_gemini_app_tools.sandbox_command', side_effect=lambda _, argv: argv):
                for path in ('.git', 'nested/.git/fixture', str(gitdir / 'fixture'), 'alias/fixture'):
                    result = tools.action(dict(action='write', path=path, text='blocked'))
                    self.assertNotEqual(result['exit_code'], 0, result)
                    self.assertIn('Git metadata is protected', result['output'])
                for target in ('.git/fixture', 'nested/.git/fixture', 'alias/fixture'):
                    diff = f'--- /dev/null\n+++ b/{target}\n@@ -0,0 +1 @@\n+fixture\n'
                    result = tools.action(dict(action='patch', patch=diff))
                    self.assertNotEqual(result['exit_code'], 0, result)
                    self.assertIn('Git metadata is protected', result['output'])
            self.assertEqual((work / '.git').read_text(), info)
            self.assertFalse((gitdir / 'fixture').exists())

    def test_patch_reports_skips_and_empty_apply(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as directory:
            root = Path(directory).resolve()
            action = dict(patch='fixture', root=str(root), git=['/usr/bin/git'], git_paths=[],
                          evidence=str(root / 'paths.json'))
            cases = (
                (b'', b'', 'no applicable targets', 1),
                (b'0\t0\tfixture.txt\0', b"Skipped patch 'fixture.txt'.", 'Skipped patch', 3),
                (b'0\t0\tfixture.txt\0', b'', 'did not modify any file', 4),
            )
            for targets, diagnostics, error, count in cases:
                def git(argv, **kwargs):
                    stdout = targets if '--numstat' in argv else b''
                    stderr = diagnostics if '--check' in argv else b''
                    return subprocess.CompletedProcess(argv, 0, stdout, stderr)

                with patch('task_gemini_app_tools.Path.cwd', return_value=root), \
                        patch('task_gemini_app_tools.subprocess.run', side_effect=git) as run:
                    with self.assertRaisesRegex(ValueError, error):
                        apply_patch(action)
                    self.assertEqual(run.call_count, count)

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/swiftc').is_file(), 'requires macOS Swift')
    def test_swift_stop_phase_and_markdown_blocks(self):
        with tempfile.TemporaryDirectory(prefix='gemini-app-swift-test-', dir='/tmp') as directory:
            temp = Path(directory)
            source, binary = temp / 'main.swift', temp / 'test-bridge'
            source.write_text((ROOT / 'gemini_app_bridge.swift').read_text()
                              + '\n' + (ROOT / 'tests/gemini_app_bridge_test.swift').read_text())
            command = ['/usr/bin/swiftc', '-warnings-as-errors', '-D', 'GEMINI_APP_BRIDGE_TEST',
                       '-module-cache-path', str(temp / 'module-cache'), str(source), '-o', str(binary)]
            build = subprocess.run(command, text=True, capture_output=True, timeout=30)
            self.assertEqual(build.returncode, 0, build.stderr)
            result = subprocess.run([binary], text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))

    @unittest.skipUnless(sys.platform == 'darwin' and Path('/usr/bin/sandbox-exec').is_file(), 'requires macOS sandbox-exec')
    def test_real_sandbox_bounds_writes_denies_network_and_private_reads(self):
        with tempfile.TemporaryDirectory(prefix='gemini-app-seatbelt-', dir='/tmp') as directory:
            root = Path(directory).resolve()
            work, extra, state, temp = (root / part for part in ('work', 'extra', 'runs', 'tmp'))
            for path in (work, extra, state, temp):
                path.mkdir()
            gitdir = extra / 'metadata'
            subprocess.run(['git', 'init', '-q', '--separate-git-dir', gitdir, work], check=True)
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
            self.assertNotEqual(tools.run(['/usr/bin/touch', '.git'])['exit_code'], 0)
            self.assertNotEqual(tools.run(['/usr/bin/touch', str(gitdir / 'blocked')])['exit_code'], 0)
            self.assertFalse((gitdir / 'blocked').exists())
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
