import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

import conftest  # noqa: F401
from task_server import approval

ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, str(ROOT / 'codex_task.py')]


def with_task(args):
    """Older tests predate --task: give each such start its own new task."""
    args = list(args)
    if args[:1] == ['start'] and '--task' not in args:
        args[1:1] = ['--task', 't' + uuid.uuid4().hex[:12], '--new']
    return args


class Harness(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.work = self.base / 'work'
        self.work.mkdir()
        subprocess.run(['git', 'init', '-q', self.work], check=True)
        (self.work / 'existing').write_text('existing')
        slice_name = 'codextest' + uuid.uuid4().hex + '.slice'
        if shutil.which('systemctl'):
            self.addCleanup(subprocess.run, ['systemctl', '--user', 'stop', slice_name],
                            stderr=subprocess.DEVNULL)
        self.env = dict(os.environ, CODEX_TASK_SLICE=slice_name, CODEX_TASK_RUNS=str(self.base / 'runs'),
                        CODEX_TASK_BINARY=str(ROOT / 'tests/fake_server.py'), CODEX_HOME=str(self.base / 'codex-home'))

    def cli(self, *args, success=True):
        p = subprocess.run([*CLI, *with_task(args)], env=self.env,
                           capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode == 0, success, (p.stdout, p.stderr))
        return p.stdout

    def start(self, prompt='hold', **kwargs):
        file = self.base / 'prompt'
        file.write_text(prompt)
        result = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', file, **kwargs))
        return Path(result['run'])

    def wait(self, run, code=0):
        receipt = json.loads(self.cli('wait', run, '--timeout', '7'))
        self.assertTrue(receipt['done'])
        self.assertEqual(receipt['exit_code'], code)
        return (run / 'result.md').read_text()

    def wire(self):
        return [json.loads(line) for line in (self.work / 'wire').read_text().splitlines()]


class BrowserTests(Harness):
    def start_with_browser(self, *flags):
        file = self.base / 'prompt'
        file.write_text('instant browser test')
        return json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', file, *flags))

    def assert_browser(self, receipt, browser):
        self.assertTrue(receipt['started'])
        self.assertEqual(receipt['browser'], browser)
        run = Path(receipt['run'])
        self.wait(run)
        meta = json.loads((run / 'meta.json').read_text())
        self.assertEqual(meta['browser'], browser)
        overrides = [value for flag, value in zip(meta['cmd'], meta['cmd'][1:]) if flag == '-c']
        for setting in (
            'plugins.unified-computer-use@openai-bundled.enabled=false',
            'plugins.browser@openai-bundled.enabled=false',
            'plugins.chrome@openai-bundled.enabled=false',
            'plugins.computer-use@openai-bundled.enabled=false',
        ):
            self.assertIn(setting, overrides)
        self.assertNotIn('mcp_servers.node_repl.enabled=false', overrides)
        self.assertEqual('mcp_servers.playwright-extension.enabled=true' in overrides, browser == 'chrome')

    def test_start_defaults_to_no_browser(self):
        self.assert_browser(self.start_with_browser(), 'none')

    def test_start_enables_chrome_devtools(self):
        self.assert_browser(self.start_with_browser('--browser', 'chrome'), 'chrome')

    def test_start_disables_node_repl_only_when_configured(self):
        codex_home = Path(self.env['CODEX_HOME'])
        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / 'config.toml').write_text(
            '[mcp_servers.node_repl]\ncommand = "node"\n',
            encoding='utf-8',
        )
        receipt = self.start_with_browser()
        self.assertTrue(receipt['started'])
        run = Path(receipt['run'])
        self.wait(run)
        meta = json.loads((run / 'meta.json').read_text())
        overrides = [value for flag, value in zip(meta['cmd'], meta['cmd'][1:]) if flag == '-c']
        self.assertIn('mcp_servers.node_repl.enabled=false', overrides)

    def test_send_inherits_chrome_from_finished_run(self):
        parent = self.start_with_browser('--browser', 'chrome')
        self.wait(Path(parent['run']))
        child = json.loads(self.cli('send', parent['run'], 'instant resumed'))
        self.assertEqual(child['session_id'], parent['session_id'])
        self.assert_browser(child, 'chrome')

    def test_send_defaults_to_no_browser_for_legacy_run(self):
        for has_task in (True, False):
            with self.subTest(has_task=has_task):
                parent = self.start_with_browser()
                run = Path(parent['run'])
                self.wait(run)
                meta_path = run / 'meta.json'
                meta = json.loads(meta_path.read_text())
                del meta['browser']
                if not has_task:
                    del meta['task']
                meta_path.write_text(json.dumps(meta))
                child = json.loads(self.cli('send', run, 'instant resumed'))
                self.assertEqual(child['session_id'], parent['session_id'])
                self.assert_browser(child, 'none')


class RunnerTests(Harness):
    def test_completed_turn_with_slow_eof_cleanup(self):
        prompt = self.base / 'prompt'
        prompt.write_text('instant delayed EOF')
        for flags in ([], ['--verify-cmd', 'true']):
            with self.subTest(flags=flags):
                run = Path(json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt, *flags))['run'])
                self.assertEqual(self.wait(run, code=int(bool(flags))), prompt.read_text())
                verification = json.loads((run / 'verify.json').read_text())
                self.assertEqual(verification['status'], 'skipped' if flags else 'not_requested')
                if flags:
                    self.assertIn('app-server did not exit', json.loads((run / 'meta.json').read_text())['reason'])

    def test_host_check_observes_published_agent_result(self):
        import shlex

        (self.work / 'wire').symlink_to(self.base / 'fixture-wire')
        prompt = self.base / 'prompt'
        prompt.write_text('legacy omitted\nreadonly')
        command = shlex.join([sys.executable, '-c',
                              'import os; from pathlib import Path; '
                              'path = next(Path(os.environ["CODEX_TASK_RUNS"]).glob("*/meta.json")); '
                              'assert not (path.parent / "exit_code").exists(); print(path.read_text())'])
        run = Path(json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt,
                                       '--readonly', '--verify-cmd', command))['run'])
        self.wait(run)
        at_verify = json.loads((run / 'verify/v1.log').read_text())
        self.assertEqual(at_verify['engine_outcome']['exit_code'], 0)
        self.assertEqual(at_verify['readonly_verdict'], '只读通过')
        self.assertIs(at_verify['readonly_violation'], False)

    def test_manager_unavailable_and_invalid_limit(self):
        self.env.update(DBUS_SESSION_BUS_ADDRESS='unix:path=/nonexistent/codex-task-test-bus',
                        CODEX_TASK_CPU_PERCENT='100', CODEX_TASK_NICE='12')
        run = self.start('instant fallback')
        self.wait(run)
        resources = json.loads((run / 'meta.json').read_text())['resources']
        self.assertEqual(resources['mode'], 'fallback')
        self.assertIn(resources['path_mask']['status'], ('degraded', 'empty'))
        self.assertEqual(resources['path_mask']['effective'], [])
        if hasattr(os, 'sched_setaffinity'):
            self.assertEqual(len(resources['affinity']), 1)
        else:
            self.assertIsNone(resources['affinity'])
            self.assertEqual(resources['cpu_policy'], 'none')
        self.assertGreaterEqual(resources['nice'], 12)
        self.assertIn('user manager unavailable', self.cli('report', '--full', run))
        self.env['CODEX_TASK_CPU_PERCENT'] = '0'
        failed = self.start(success=False)
        self.assertIn('CODEX_TASK_CPU_PERCENT', self.cli('report', failed))

    def test_worker_masks_configured_path_in_server_process(self):
        import shlex
        secret = self.base / 'private file %'
        secret.touch(mode=0o600)
        self.assertTrue(os.access(secret, os.R_OK))
        self.env['CODEX_TASK_MASK_ADD'] = json.dumps([str(secret)])
        launcher = self.base / 'server'
        launcher.write_text('#!/bin/sh\ntest -r ' + shlex.quote(str(secret)) +
                            '\necho $? > mask-result\nexec ' + shlex.quote(self.env['CODEX_TASK_BINARY']) + ' "$@"\n')
        launcher.chmod(0o700)
        self.env['CODEX_TASK_BINARY'] = str(launcher)
        run = self.start('instant path mask')
        self.wait(run)
        mask = json.loads((run / 'meta.json').read_text())['resources']['path_mask']
        if mask['status'] == 'degraded':
            self.assertIn('path_mask=degraded', self.cli('report', run))
            self.skipTest(mask['detail'])
        self.assertEqual(mask['status'], 'active')
        self.assertIn(str(secret), mask['effective'])
        self.assertEqual((self.work / 'mask-result').read_text().strip(), '1')
        self.assertIn('masked ' + str(secret), self.cli('report', run))

    def test_oom_receipt(self):
        self.env['CODEX_TASK_MEMORY_MIB'] = '64'
        run = self.start('oom test')
        resources = json.loads((run / 'meta.json').read_text())['resources']
        if (resources['mode'] != 'systemd' or
                any(resources.get(field) != str(64 * 1024**2) for field in ('memory_max', 'memory_swap_max'))):
            self.cli('stop', run)
            self.wait(run, 1)
            self.skipTest('requires delegated memory and swap accounting')
        try:
            (self.work / 'allocate').touch()
            self.wait(run, 1)
            report = self.cli('report', run)
            self.assertIn('worker killed at memory limit (64 MiB)', report)
            meta = json.loads((run / 'meta.json').read_text())
            self.assertEqual(meta['resources']['service_result'], 'oom-kill')
            self.assertGreater(meta['resources']['memory_events']['oom_kill'], 0)
            self.assertGreater(meta['resources']['usage']['memory_peak_bytes'], 0)
            self.assertGreater(meta['resources']['usage']['cpu_usage_usec'], 0)
        finally:
            subprocess.run(['systemctl', '--user', 'stop', resources['unit']], stderr=subprocess.DEVNULL)

    def test_start_watch_receipt_and_failed_end(self):
        file = self.base / 'prompt'
        file.write_text('instant ok')
        args = ('start', '--watch', '--cursor', 'monitor', '--cwd', self.work, '--prompt-file', file)
        lines = self.cli(*args).splitlines()
        receipt = json.loads(lines[0])
        self.assertTrue(receipt['started'])
        self.assertIn('turn: started', lines[1])
        self.assertIn('end: exit_code=0', lines[-1])
        self.assertFalse(self.cli('watch', receipt['run'], '--cursor', 'monitor'))
        file.write_text('')
        failed = self.cli(*args, success=False).splitlines()
        self.assertFalse(json.loads(failed[0])['started'])
        self.assertIn('empty prompt', failed[-1])
        file.write_text('mismatch')
        failed = self.cli(*args, success=False).splitlines()
        self.assertFalse(json.loads(failed[0])['started'])
        self.assertIn('status=failed', failed[-1])
        self.assertIn('sha', failed[-1].lower())
        writer = self.start()
        file.write_text('another writer')
        failed = self.cli(*args, success=False).splitlines()
        self.assertFalse(json.loads(failed[0])['started'])
        self.assertIn('status=rejected', failed[-1])
        (self.work / 'release').touch()
        self.wait(writer)

    def test_steer_progress_and_report(self):
        run = self.start()
        file = self.base / 'message'
        file.write_text('interjection\n你好' + '字' * 200)
        receipt = json.loads(self.cli('send', run, '--message-file', file))
        self.assertEqual(receipt['delivery'], 'steered')
        progress = json.loads(self.cli('progress', run))
        self.assertEqual(progress['commands'], [dict(command='pwd', exit_code=0)])
        self.assertEqual(progress['event_files'], ['created'])
        self.assertIn('created', progress['workspace_changes'])
        self.assertNotIn('existing', progress['workspace_changes'])
        self.assertEqual(progress['agent_message'], 'working')
        self.assertEqual(progress['plan'][0]['status'], 'inProgress')
        self.assertEqual(progress['token_usage']['total']['totalTokens'], 3)
        (self.work / 'release').touch()
        self.assertEqual(self.wait(run), file.read_text())
        replay = self.cli('watch', run, '--from-start')
        self.assertLess(replay.index('send: steered'), replay.index('turn: completed'))
        self.assertIn('interjection', self.cli('report', run))
        audit = json.loads(self.cli('audit', run).split('== audit\n')[1])
        self.assertEqual(audit['messages'][0]['text'], file.read_text()[:200])
        self.assertTrue(audit['messages'][0]['time'])
        self.assertGreaterEqual(audit['elapsed_seconds'], 0)
        self.assertIn(dict(id='approval', result=dict(decision='accept')), self.wire())
        self.assertEqual(sum(r.get('method') == 'turn/start' for r in self.wire()), 1)

    def test_queue_fifo_and_resume(self):
        run = self.start()
        self.cli('send', run, '--queue', 'instant first')
        self.cli('send', run, 'instant second', '--queue')
        (self.work / 'release').touch()
        self.assertEqual(self.wait(run), 'instant second')
        self.assertEqual(self.cli('watch', run, '--from-start').count('send: queued'), 2)
        child = Path(json.loads(self.cli('send', run, 'instant resumed'))['run'])
        self.assertEqual(self.wait(child), 'instant resumed')
        self.assertIn(run.name, self.cli('report', child))
        self.assertIn(child.name, self.cli('report', run))
        self.assertIn('parent=' + run.name, self.cli('list'))
        methods = [r.get('method') for r in self.wire()]
        self.assertEqual(methods.count('thread/resume'), 1)
        self.assertEqual(methods.count('turn/start'), 4)

    def test_queued_failure_keeps_the_earlier_final_answer(self):
        run = self.start('first conclusion')
        self.cli('send', run, '--queue', 'fail with blank result')
        (self.work / 'release').touch()
        self.assertEqual(self.wait(run, 1), 'first conclusion')
        replay = self.cli('watch', run, '--from-start')
        self.assertIn('turn: completed turn-1', replay)
        self.assertIn('turn: failed turn-2', replay)
        self.assertIn('status=failed', replay)

    def test_app_server_nonzero_exit_keeps_the_final_answer(self):
        run = self.start('instant exit after result')
        self.assertEqual(self.wait(run, 1), 'instant exit after result')
        meta = json.loads((run / 'meta.json').read_text())
        self.assertEqual((meta['status'], meta['reason']), ('failed', 'app-server exited with code 7'))

    def test_send_watch_active_captures_early_events(self):
        from task_watch import open_stream
        for cursor in (None, 'new', 'existing'):
            with self.subTest(cursor=cursor):
                run = self.start()
                if cursor == 'existing':
                    with open_stream(run, from_start=False, cursor=cursor):
                        pass
                self.cli('send', run, 'preceding send')
                options = ['--cursor', cursor] if cursor else []
                lines = self.cli('send', '--watch', run, '--interrupt', 'instant replacement', *options).splitlines()
                receipt = json.loads(lines[0])
                self.assertEqual(Path(receipt['run']), run)
                self.assertEqual(receipt['mode'], 'replace')
                events = [line.partition(' ')[2] for line in lines[1:]]
                self.assertNotIn('turn: started turn-1', events)
                self.assertEqual(events.count('send: steered'), int(cursor == 'existing'))
                for event in ('send: queued', 'turn: started turn-2', 'turn: completed turn-2'):
                    self.assertEqual(events.count(event), 1, events)
                self.assertIn('end: exit_code=0', events[-1])
                if options:
                    self.assertEqual(self.cli('watch', run, *options), '')

    def test_send_watch_child_receipt_detach_and_resume(self):
        parent = self.start('instant parent')
        self.wait(parent)
        message = self.base / 'review'
        message.write_text('hold child')
        proc = subprocess.Popen([*CLI, 'send', parent, '--message-file', message,
                                 '--watch', '--cursor', 'review'], env=self.env, stdout=subprocess.PIPE)
        try:
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0], 'waiting for live receipt')
            receipt = json.loads(proc.stdout.readline())
            child = Path(receipt['run'])
            self.assertTrue(receipt['started'])
            self.assertEqual(receipt['parent_run'], parent.name)
            self.assertNotEqual(child, parent)
            self.assertIsNone(proc.poll())
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            prefix = proc.stdout.read().decode().splitlines()
            proc.stdout.close()
        self.assertFalse((parent / '.watch-review.json').exists())
        self.cli('send', child, '--queue', 'instant queued')
        (self.work / 'release').touch()
        self.wait(child)
        resumed = self.cli('watch', child, '--cursor', 'review').splitlines()
        replay = self.cli('watch', child, '--from-start').splitlines()
        def events(lines):
            return [line.partition(' ')[2] for line in lines]
        self.assertEqual(events(prefix + resumed), events(replay))
        self.assertIn('send: queued', events(resumed))
        self.assertIn('end: exit_code=0', resumed[-1])
        self.assertEqual(self.cli('watch', child, '--cursor', 'review'), '')

    def test_send_watch_finished_child_and_errors(self):
        from task_cursor import cursor_lock
        parent = self.start('instant parent')
        self.wait(parent)
        lines = self.cli('send', parent, 'instant revision', '--watch').splitlines()
        child = Path(json.loads(lines[0])['run'])
        self.assertEqual(json.loads(lines[0])['parent_run'], parent.name)
        replay = self.cli('watch', child, '--from-start').splitlines()
        self.assertEqual([s.partition(' ')[2] for s in lines[1:]], [s.partition(' ')[2] for s in replay])
        run = self.start()
        self.cli('send', run, 'invalid', '--cursor', 'review', success=False)
        with cursor_lock(run, 'review'):
            failed = self.cli('send', run, 'occupied', '--watch', '--cursor', 'review', success=False).splitlines()
            self.assertIn('already attached', json.loads(failed[0])['error'])
            self.assertIn('end: exit_code=2', failed[-1])
        self.assertFalse(list(run.glob('*control-*.json')))
        failed = self.cli('send', parent, 'denied', '--watch', '--cursor', 'review', success=False).splitlines()
        self.assertFalse(json.loads(failed[0])['started'])
        self.assertIn('status=rejected', failed[-1])
        (self.work / 'reject-control').touch()
        failed = self.cli('send', run, 'denied', '--watch', success=False).splitlines()
        self.assertIn('rejected', json.loads(failed[0])['error'])
        self.assertIn('status=failed', failed[-1])
        (self.work / 'release').touch()
        self.wait(run)

    def test_rejected_control_preserves_worker_and_queue(self):
        run = self.start()
        self.cli('send', run, '--queue', 'instant queued')
        (self.work / 'reject-control').touch()
        self.cli('send', run, 'unaccepted', success=False)
        self.cli('stop', run, success=False)
        (self.work / 'release').touch()
        self.assertEqual(self.wait(run), 'instant queued')
        self.assertEqual(sum('error' in json.loads(p.read_text()) for p in run.glob('ack-control-*')), 2)

    def test_replace(self):
        run = self.start()
        self.cli('send', run, 'instant replacement', '--interrupt')
        self.assertEqual(self.wait(run), 'instant replacement')
        self.assertIn('turn/interrupt', [r.get('method') for r in self.wire()])

    def test_interrupt_and_stop(self):
        for command in ('interrupt', 'stop'):
            run = self.start()
            if command == 'stop':
                self.cli('send', run, 'instant discarded', '--queue')
            self.cli(command, run)
            self.wait(run, 1)
            reason = 'stopped' if command == 'stop' else 'interrupted'
            self.assertEqual(json.loads((run / 'meta.json').read_text())['reason'], reason)
            self.assertIn(f'end: exit_code=1 status=failed reason={reason}', self.cli('watch', run))

    def test_crash_and_invalid_json(self):
        for prompt in ('crash', 'malformed'):
            run = self.start(prompt)
            self.wait(run, 1)
            self.assertEqual(json.loads(self.cli('progress', run))['status'], 'failed')
            self.assertIn('Traceback', (run / 'codex.log').read_text())

    def test_approval_responses(self):
        self.assertEqual(approval('item/fileChange/requestApproval', {}), {'decision': 'accept'})
        self.assertEqual(approval('execCommandApproval', {}), {'decision': 'approved'})
        permissions = {'network': {'enabled': True}}
        self.assertEqual(approval('item/permissions/requestApproval', dict(permissions=permissions)),
                         dict(permissions=permissions, scope='turn'))
        form = dict(required=['confirm'], properties=dict(confirm=dict(type='boolean')))
        self.assertEqual(approval('mcpServer/elicitation/request', dict(requestedSchema=form)),
                         dict(action='accept', content=dict(confirm=True)))
        questions = [dict(id='q', options=[dict(label='Proceed')])]
        self.assertEqual(approval('item/tool/requestUserInput', dict(questions=questions)),
                         dict(answers=dict(q=dict(answers=['Proceed']))))

    def test_readonly_start_survives_exhausted_ignored_git_budget(self):
        # Exhaust only the optional ignored-file scan's budget. Required evidence uses real Git.
        self.env['CODEX_TASK_IGNORED_SECONDS'] = '0'
        prompt = self.base / 'prompt'
        prompt.write_text('instant readonly')
        proc = subprocess.run([*CLI, *with_task(['start', '--readonly', '--cwd', self.work,
                               '--prompt-file', prompt])], env=self.env, capture_output=True, text=True,
                              check=True, timeout=10)
        receipt = json.loads(proc.stdout)
        self.assertTrue(receipt['started'])
        self.assertIn(Path(receipt['run']).name, proc.stderr)
        self.assertIn('忽略文件快照已降级', proc.stderr)
        run = Path(receipt['run'])
        self.wait(run)
        meta = json.loads((run / 'meta.json').read_text())
        self.assertEqual(meta['readonly_verdict'], '越界')
        self.assertIs(meta['readonly_violation'], True)
        coverage = meta['ignored_snapshot']
        for phase in ('before', 'after'):
            self.assertEqual(coverage[phase]['status'], 'degraded')
            self.assertIn('秒预算', coverage[phase]['reason'])
        # The fake peer also emits a fileChange and writes non-ignored files.
        report = self.cli('report', run)
        self.assertIn('readonly_violation=True', report)
        self.assertIn('该部分越界判定为未知', report)

    def test_startup_failure(self):
        (self.work / 'fail-start').touch()
        run = self.start(success=False)
        self.assertIn('fake startup failure', (run / 'codex.log').read_text())
        self.wait(run, 1)

    def test_dirty_snapshot_hash_and_completed_boundary(self):
        file = self.work / 'tracked'
        file.write_text('base')
        subprocess.run(['git', '-C', self.work, 'add', 'tracked'], check=True)
        file.write_text('user edit')
        run = self.start()
        file.write_text('different content, same status')
        (self.work / 'release').touch()
        self.wait(run)
        (self.work / 'later').touch()
        report = self.cli('report', run)
        self.assertIn('tracked  [content changed]', report)
        self.assertNotIn('existing  [new]', report)
        self.assertNotIn('later  [new]', report)

    def test_competing_resume(self):
        file = self.base / 'prompt'
        file.write_text('hold')
        run = Path(json.loads(self.cli('start', '--task', 'busy', '--new', '--cwd', self.work,
                                       '--prompt-file', file))['run'])
        p = subprocess.run([*CLI, 'start', '--task', 'busy', '--cwd', self.work, '--prompt-file',
                            file, '--allow-concurrent'], env=self.env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('task busy is busy', p.stderr)
        self.cli('send', run, 'still running')
        (self.work / 'release').touch()
        self.assertEqual(self.wait(run), 'still running')

    def test_label_sha_continuation_and_template(self):
        prompt = 'instant 你好\r\n末行\n'.encode()
        file = self.base / 'input'
        file.write_bytes(prompt)
        receipt = json.loads(self.cli('start', '--cwd', self.work, '--label', 'blue',
                                      '--prompt-file', file, '--readonly'))
        run = Path(receipt['run'])
        self.wait(run)
        sha = hashlib.sha256(prompt).hexdigest()
        self.assertEqual(receipt['prompt_sha256'], sha)
        self.assertEqual(receipt['first_user_message_sha256'], sha)
        child = Path(json.loads(self.cli('send', run, 'hold child'))['run'])
        try:
            self.assertEqual(self.cli('find', '--label', 'blue', '--cwd', self.work).splitlines(),
                             [child.name, run.name])
            self.assertEqual(self.cli('find', '--label', 'blue', '--running').strip(), child.name)
            self.assertEqual(self.cli('find', '--label', 'blue', '--cwd', self.base), '')
            self.assertRegex(self.cli('list'), r'readonly task=\S+ label=blue')
            self.assertIn('!!! 越界', self.cli('report', run))  # fake peer wrote files
        finally:
            self.cli('stop', child)
            self.wait(child, 1)
        template = self.cli('template')
        self.assertEqual(template, (ROOT / 'templates/task.md').read_text())
        acceptance, output = template.split('## 验收标准\n')[1].split('## 输出格式\n')
        for phrase in ('--verify-cmd', '可多次传入', '任意语言和项目', '必过反例/边界清单'):
            self.assertIn(phrase, acceptance)
        self.assertIn('只汇报改动文件、验证结论和未解决阻塞', output)
        self.assertIn('前提没有变动时写「无」', output)
        self.assertEqual([line for line in template.splitlines() if line.startswith('## ')], [
            '## 背景', '## 目标', '## 约束', '## 不可变前提', '## 验收标准', '## 输出格式',
            '## 结论', '## 改动摘要', '## 前提变动', '## 未验证边界',
        ])

    def test_prompt_mismatch_and_missing_echo(self):
        run = self.start('mismatch', success=False)
        self.wait(run, 1)
        self.assertTrue(json.loads((run / 'meta.json').read_text())['prompt_mismatch'])
        file = self.base / 'slow'
        file.write_text('delayed echo')
        receipt = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', file))
        self.assertEqual(receipt['first_user_message_sha256'], receipt['prompt_sha256'])
        self.cli('stop', receipt['run'])
        self.wait(Path(receipt['run']), 1)
        run = self.start('noecho')
        self.assertNotIn('first_user_message_sha256', json.loads((run / 'meta.json').read_text()))
        self.cli('stop', run)
        self.wait(run, 1)

    def test_workspace_lock_race_and_resume(self):
        # A subdirectory and a root are the same writer key, including at simultaneous startup.
        subdir = self.work / 'nested'
        subdir.mkdir()
        file = self.base / 'prompt'
        file.write_text('hold')
        procs = [subprocess.Popen([*CLI, *with_task(['start', '--cwd', cwd, '--prompt-file', file,
                                   '--label', 'race'])],
                                  env=self.env, stdout=subprocess.PIPE, text=True) for cwd in (subdir, self.work)]
        results = [json.loads(p.communicate(timeout=10)[0]) for p in procs]
        winner, = [r for r in results if r['started']]
        loser, = [r for r in results if not r['started']]
        run = Path(winner['run'])
        self.assertIn(run.name, loser['reason'])
        rejected = Path(loser['run'])
        self.assertEqual(json.loads((rejected / 'meta.json').read_text())['status'], 'rejected')
        self.assertNotIn(rejected.name, self.cli('list'))
        self.assertIn('rejected', self.cli('list', '--include-rejected'))
        self.assertEqual(self.cli('find', '--label', 'race').splitlines(), [run.name])
        file.write_text('instant other')
        for flag in ('--readonly', '--allow-concurrent'):
            other = Path(json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', file, flag))['run'])
            self.wait(other)
            self.assertTrue(json.loads((other / 'meta.json').read_text())[flag[2:].replace('-', '_')])
        denied = json.loads(self.cli('send', other, 'instant denied', success=False))
        self.assertIn(run.name, denied['reason'])
        self.cli('stop', run)
        self.wait(run, 1)
        allowed = json.loads(self.cli('send', other, 'instant allowed'))
        self.wait(Path(allowed['run']))

    def test_dead_writer_and_non_git(self):
        plain = self.base / 'plain'
        plain.mkdir()
        dead = self.base / 'runs/dead'
        dead.mkdir(parents=True)
        (dead / 'meta.json').write_text(json.dumps(dict(cwd=str(plain), pid=os.getpid(),
                                                        pid_start_ticks=-1, label='dead')))
        file = self.base / 'prompt'
        file.write_text('instant finish')
        p = subprocess.run([*CLI, *with_task(['start', '--readonly', '--cwd', plain,
                            '--prompt-file', file])], env=self.env, capture_output=True, text=True, check=True)
        self.assertIn('ignored dead writers: dead', p.stderr)
        run = Path(json.loads(p.stdout)['run'])
        self.wait(run)
        self.assertIn('!!! 越界', self.cli('audit', run))
        self.assertEqual(self.cli('find', '--label', 'dead', '--running'), '')

    def test_legacy_rejections_do_not_displace_visible_runs(self):
        runs = self.base / 'runs'
        failure = runs / '01-startup-failure'
        failure.mkdir(parents=True)
        meta = dict(status='failed', label='old', admitted=False, reason='permission denied')
        (failure / 'meta.json').write_text(json.dumps(meta))
        (failure / 'exit_code').write_text('1')
        for i in range(16):
            rejected = runs / f'02-denied-{i:02}'
            rejected.mkdir()
            (rejected / 'meta.json').write_text(json.dumps(dict(meta, reason='workspace writer already active: x')))
            (rejected / 'exit_code').write_text('1')
        listed = self.cli('list').splitlines()
        self.assertEqual(len(listed), 1)
        self.assertIn(failure.name, listed[0])
        self.assertEqual(self.cli('find', '--label', 'old').splitlines(), [failure.name])
        self.assertIn('rejected 1', self.cli('list', '--include-rejected'))

    def test_legacy(self):
        run = self.base / 'runs/legacy'
        run.mkdir(parents=True)
        (run / 'meta.json').write_text(json.dumps(dict(session_id='legacy-session', started_unix=time.time())))
        (run / 'exit_code').write_text('0')
        (run / 'result.md').write_text('legacy output')
        self.assertIn('legacy-session', self.cli('list'))
        self.assertIn('legacy output', self.cli('report', run))
