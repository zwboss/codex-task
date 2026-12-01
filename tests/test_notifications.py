import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

from task_completion import notification_fields, send_notification, start_sender
from task_io import save
from task_resources import finished, launch_worker
from task_results import STARTUP_GRACE
from task_watch import worker_gone
from test_runner import Harness


class NotificationTests(Harness):
    def setUp(self):
        super().setUp()
        self.policy = self.base / 'policy.json'
        self.calls = self.base / 'notifications.jsonl'
        self.hook = self.base / 'notify.py'
        self.hook.write_text(
            'import json, sys\n'
            'with open(sys.argv[1], "a") as out:\n'
            '    out.write(json.dumps(sys.argv[2:]) + "\\n")\n'
        )
        self.command = [sys.executable, str(self.hook), str(self.calls), '{run_dir}', '{task}', '{engine}',
                        '{role}', '{status}', '{summary}', '{origin}', '{reason}', '{origin_env}', '{run_id}']
        self.env.update(CODEX_TASK_POLICY=str(self.policy), TEST_ORIGIN='first-recipient',
                        DBUS_SESSION_BUS_ADDRESS=f'unix:path={self.base / "no-bus"}')
        self.configure(notify_command=self.command, notify_origin_env=['PREFERRED_ORIGIN', 'TEST_ORIGIN'])
        self.env.pop('PREFERRED_ORIGIN', None)

    def configure(self, **policy):
        save(self.policy, policy)

    def start_task(self, task, prompt, *flags, success=True):
        file = self.base / 'prompt'
        file.write_text(prompt)
        result = self.cli('start', '--task', task, '--new', '--cwd', self.work, '--prompt-file', file,
                          *flags, success=success)
        return Path(json.loads(result)['run'])

    def meta(self, run):
        return json.loads((run / 'meta.json').read_text())

    def rows(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def until(self, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertLess(time.monotonic(), deadline, 'condition remained false')
            time.sleep(.02)

    def notified(self, run, status='sent'):
        self.until(lambda: self.meta(run).get('notification', {}).get('status') == status)
        return self.meta(run)['notification']

    def test_terminal_results_notify_without_watch(self):
        completed = self.start_task('complete', 'instant done\nsecond line')
        self.notified(completed)
        interrupted = self.start_task('interrupt', 'hold')
        self.cli('interrupt', interrupted)
        self.notified(interrupted)
        stopped = self.start_task('stop', 'hold')
        self.cli('stop', stopped)
        self.notified(stopped)
        owner = self.start_task('owner', 'hold')
        rejected = self.start_task('reject', 'hold', success=False)
        self.notified(rejected)
        self.cli('stop', owner)
        self.notified(owner)
        (self.work / 'fail-start').touch()
        failed = self.start_task('failed', 'hold', success=False)
        self.notified(failed)
        cases = [(completed, 'done', 'completed', 0), (interrupted, 'failed', 'interrupted', 1),
                 (stopped, 'failed', 'stopped', 1), (rejected, 'rejected', 'workspace writer already active', 1),
                 (owner, 'failed', 'stopped', 1), (failed, 'failed', 'app-server stdout closed', 1)]
        self.assertEqual(len(self.rows()), len(cases))
        for row, (run, status, reason, code) in zip(self.rows(), cases):
            with self.subTest(run=run.name):
                self.assertEqual(row[0], str(run))
                self.assertEqual(row[4], status)
                self.assertIn(reason, row[7])
                self.assertEqual(int((run / 'exit_code').read_text()), code)
        self.assertEqual(self.rows()[0], [str(completed), 'complete', 'codex', 'work', 'done', 'instant done',
                                          'first-recipient', 'completed', 'TEST_ORIGIN', completed.name])

    def test_duplicate_terminal_event_and_sweep_deliver_once(self):
        (self.work / 'repeat-completion').touch()
        run = self.start_task('duplicate', 'instant done')
        self.notified(run)
        events = [json.loads(line) for line in (run / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(sum(e.get('method') == 'turn/completed' for e in events), 2)
        self.cli('watch', run, '--from-start')
        self.cli('sweep', '--apply')
        self.cli('sweep', '--apply')
        self.assertEqual(len(self.rows()), 1)

    def test_dead_worker_sweep_recovers_and_notifies_once(self):
        run = self.start_task('abandoned', 'hold')
        meta = self.meta(run)
        self.assertEqual(meta['resources']['mode'], 'fallback')
        os.kill(meta['pid'], signal.SIGKILL)
        self.until(lambda: worker_gone(meta))
        self.env.update(TEST_ORIGIN='sweep-recipient', CODEX_TASK_POLICY=str(self.base / 'missing'))
        self.assertIn('would recover', self.cli('sweep'))
        self.assertFalse((run / 'exit_code').exists())
        self.assertEqual(self.rows(), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.cli('sweep', '--apply'), range(2)))
        self.notified(run)
        self.assertEqual(self.meta(run)['status'], 'failed')
        self.assertEqual((run / 'exit_code').read_text().strip(), '1')
        self.assertEqual((run / 'result.md').read_text(), '')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][5], '')
        self.assertEqual(self.rows()[0][6], 'first-recipient')

    def test_abnormal_finalizers_restore_the_conclusion_before_notifying(self):
        for index, observer in enumerate(('sweep', 'stop-post', 'wait'), 1):
            with self.subTest(observer=observer):
                answer = f'Conclusion from {observer}\nSecond line'
                run = self.start_task(observer, f'hold with final answer\n{answer}', '--role', 'review', '--readonly')
                events = run / 'events.jsonl'
                self.until(lambda: any('"phase": "final_answer"' in line for line in events.read_text().splitlines()))
                meta = self.meta(run)
                os.kill(meta['pid'], signal.SIGKILL)
                self.until(lambda: worker_gone(meta))
                self.assertFalse((run / 'result.md').exists())
                if observer == 'stop-post':
                    with patch.dict(os.environ, CODEX_TASK_POLICY=str(self.base / 'missing'), SERVICE_RESULT='signal'):
                        finished(run)
                        finished(run)
                elif observer == 'wait':
                    self.assertEqual(self.wait(run, 1), answer)
                else:
                    self.cli('sweep', '--apply')
                self.notified(run)
                self.cli('sweep', '--apply')
                self.assertEqual(self.wait(run, 1), answer)
                self.assertEqual(len(self.rows()), index)
                self.assertEqual(self.rows()[-1][3:6], ['review', 'failed', answer.splitlines()[0]])

    def test_stop_post_and_sweep_preserve_a_published_result(self):
        run = self.start_task('published', 'hold')
        meta = self.meta(run)
        os.kill(meta['pid'], signal.SIGKILL)
        self.until(lambda: worker_gone(meta))
        (run / 'result.md').write_text('finished before notifier\n')
        meta.update(status='done', reason='completed', ended_unix=time.time(), exit_code=0)
        save(run / 'meta.json', meta)
        with patch.dict(os.environ, SERVICE_RESULT='signal'):
            finished(run)
            finished(run)
        self.cli('sweep', '--apply')
        self.notified(run)
        self.assertEqual((run / 'exit_code').read_text().strip(), '0')
        self.assertEqual(self.meta(run)['status'], 'done')
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0][4:6], ['done', 'finished before notifier'])

    def test_sweep_recovers_pending_notification_and_preserves_an_uncertain_attempt(self):
        for index, claimed in enumerate((False, True)):
            run = self.start_task(f'pending-{index}', 'hold')
            meta = self.meta(run)
            os.kill(meta['pid'], signal.SIGKILL)
            self.until(lambda: worker_gone(meta))
            meta.update(status='done', reason='completed', ended_unix=time.time(), exit_code=0)
            if claimed:
                meta['notification'] = dict(status='running', started_unix=time.time())
            save(run / 'meta.json', meta)
            (run / 'result.md').write_text('completed report\n')
            (run / 'exit_code').write_text('0\n')
            self.assertIn('would check notification', self.cli('sweep'))
            self.cli('sweep', '--apply')
            self.notified(run, 'unknown' if claimed else 'sent')
            self.assertEqual(self.wait(run), 'completed report\n')
            self.assertEqual(len(self.rows()), 1)

    def test_launch_failure_notifies(self):
        self.env['CODEX_TASK_CPU_PERCENT'] = '0'
        run = self.start_task('launch-failure', 'hold', success=False)
        self.notified(run)
        self.assertEqual(self.rows()[0][4], 'failed')
        self.assertIn('CODEX_TASK_CPU_PERCENT', self.rows()[0][7])
        self.wait(run, 1)

    def test_systemd_startup_error_can_wait_for_stop_post(self):
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        systemctl = bin_dir / 'systemctl'
        systemctl.write_text("#!/bin/sh\nprintf '%s\\n' /test.slice\n")
        systemctl.chmod(0o700)
        systemd_run = bin_dir / 'systemd-run'
        systemd_run.write_text('#!/usr/bin/env python3\n' + dedent('''\
            import os
            from pathlib import Path
            import shlex
            import subprocess
            import sys

            args = sys.argv[1:]
            if '--no-block' in args:
                command = args[args.index('--') + 1:]
                Path(command[-1], 'sender-queued').touch()
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
                sys.exit(0)

            prefix = '--property=ExecStopPost='
            post = next(arg[len(prefix):] for arg in args if arg.startswith(prefix))
            env = dict(os.environ, SERVICE_RESULT='exit-code', EXIT_CODE='exited', EXIT_STATUS='77')
            subprocess.run(shlex.split(post), env=env, check=True, timeout=3)
            sys.exit(1)
            '''))
        systemd_run.chmod(0o700)
        self.env['PATH'] = str(bin_dir) + os.pathsep + self.env['PATH']
        run = self.start_task('systemd-failure', 'hold', success=False)
        self.assertEqual(self.meta(run)['reason'], 'worker service ended: exit-code (exited, 77)')
        self.assertTrue((run / 'sender-queued').exists())
        self.notified(run)
        self.wait(run, 1)
        self.cli('sweep', '--apply')
        self.assertEqual(len(self.rows()), 1)

    def test_systemd_sender_uses_only_saved_notification_environment(self):
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        interpreter = bin_dir / 'notify-interpreter'
        interpreter.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        interpreter.chmod(0o700)
        output = self.base / 'hook-environment.json'
        self.hook.write_text('#!/usr/bin/env notify-interpreter\n' + dedent(f'''\
            import json, os
            from pathlib import Path
            Path({str(output)!r}).write_text(json.dumps({{
                name: os.environ.get(name) for name in ('PATH', 'HOME', 'LANG', 'SENDER_TEST_TOKEN')
            }}))
            '''))
        self.hook.chmod(0o700)
        launch = dict(PATH=f'{bin_dir}{os.pathsep}{os.defpath}', HOME=str(self.base), LANG='C',
                      TEST_ORIGIN='recipient', SENDER_TEST_TOKEN='launch-value')
        policy = dict(notify_command=[str(self.hook)], notify_origin_env=['TEST_ORIGIN'])
        fields = notification_fields(policy, launch)
        run = self.base / 'systemd-environment'
        run.mkdir()
        save(run / 'meta.json', dict(fields, status='done', notification=dict(status='pending')))
        (run / 'result.md').write_text('done')
        (run / 'exit_code').write_text('0\n')
        real_run = subprocess.run
        manager = dict(PATH=os.defpath, HOME=str(self.base / 'manager'), LANG='C.UTF-8', SENDER_TEST_TOKEN='manager-value')

        def start_service(argv, **kwargs):
            self.assertIn('--no-block', argv)
            return real_run(argv[argv.index('--') + 1:], env=manager, **kwargs)

        with patch('task_completion.subprocess.run', side_effect=start_service):
            start_sender(run, service=True)
        self.notified(run)
        self.assertEqual(self.meta(run)['notify_env'], {key: launch[key] for key in ('PATH', 'HOME', 'LANG')})
        self.assertEqual(json.loads(output.read_text()), dict(PATH=launch['PATH'], HOME=launch['HOME'],
                                                              LANG=launch['LANG'], SENDER_TEST_TOKEN=None))

    def test_sweep_finalization_survives_late_worker_launch(self):
        policy = dict(notify_command=self.command, notify_origin_env=['TEST_ORIGIN'])
        real_run = subprocess.run
        for mode in ('fallback', 'systemd'):
            with self.subTest(mode=mode):
                run = Path(self.env['CODEX_TASK_RUNS']) / mode
                run.mkdir(parents=True)
                original = dict(notification_fields(policy, self.env), run=str(run), role='review', status='starting',
                                started_unix=time.time() - STARTUP_GRACE - 60)
                save(run / 'meta.json', original)
                finalized = {}

                def sweep_before_resource_write():
                    self.assertIn('recovered', self.cli('sweep', '--apply'))
                    self.notified(run)
                    finalized.update(self.meta(run))
                    return []

                def run_command(argv, **kwargs):
                    if argv[0] == 'systemctl':
                        return subprocess.CompletedProcess(argv, 0, stdout='/test.slice\n')
                    self.assertNotEqual(argv[0], 'systemd-run', 'the finalized run tried to launch a service')
                    return real_run(argv, **kwargs)

                systemd_binary = 'systemd-run' if mode == 'systemd' else None
                with patch.dict(os.environ, self.env), patch('task_resources.mask_paths', side_effect=sweep_before_resource_write), \
                        patch('task_resources.shutil.which', return_value=systemd_binary), \
                        patch('task_resources.subprocess.run', side_effect=run_command):
                    self.assertIsNone(launch_worker(run, original, self.base / 'unused'))
                self.assertEqual(self.meta(run), finalized)
                self.assertEqual((finalized['status'], finalized['notification']['status']), ('failed', 'sent'))
                self.assertEqual((run / 'exit_code').read_text(), '1\n')
                self.cli('sweep', '--apply')
        self.assertEqual([row[4] for row in self.rows()], ['failed', 'failed'])

    def test_recovery_uses_the_launch_policy_and_executable(self):
        launch_bin, recovery_bin = (self.base / name for name in ('launch-bin', 'recovery-bin'))
        unexpected = self.base / 'unexpected'
        for directory, program in ((launch_bin, self.hook.read_text()),
                                   (recovery_bin, f'from pathlib import Path\nPath({str(unexpected)!r}).touch()\n')):
            directory.mkdir()
            tool = directory / 'notify-tool'
            tool.write_text('#!/usr/bin/env python3\n' + program)
            tool.chmod(0o700)
        template = ['notify-tool', *self.command[2:]]
        self.configure(notify_command=template, notify_origin_env=['TEST_ORIGIN'])
        initial_path = self.env['PATH']
        self.env['PATH'] = str(launch_bin) + os.pathsep + initial_path
        runs = [self.start_task(task, 'hold', '--allow-concurrent') for task in ('waiting', 'watching')]
        for run in runs:
            meta = self.meta(run)
            self.assertEqual(meta['notify_command'], template)
            self.assertEqual(meta['notify_executable'], str(launch_bin / 'notify-tool'))
            os.kill(meta['pid'], signal.SIGKILL)
            self.until(lambda: worker_gone(meta))
        self.env.update(PATH=str(recovery_bin) + os.pathsep + initial_path, TEST_ORIGIN='different-recipient')
        self.configure()
        self.wait(runs[0], 1)
        self.notified(runs[0])
        self.configure(notify_command=[str(recovery_bin / 'notify-tool')], notify_origin_env=['TEST_ORIGIN'])
        self.assertIn('status=failed', self.cli('watch', runs[1]))
        self.notified(runs[1])
        self.cli('sweep', '--apply')
        self.assertFalse(unexpected.exists())
        self.assertEqual([row[6] for row in self.rows()], ['first-recipient', 'first-recipient'])

    def test_copied_run_recovery_does_not_execute_saved_argv(self):
        run = self.start_task('copy', 'hold')
        meta = self.meta(run)
        os.kill(meta['pid'], signal.SIGKILL)
        self.until(lambda: worker_gone(meta))
        copy = run.rename(self.base / 'copy')
        self.wait(copy, 1)
        self.assertEqual(self.meta(copy)['notification']['status'], 'pending')
        self.assertFalse(self.calls.exists())

    def test_unconfigured_or_missing_origin_skips_notifications(self):
        self.env.pop('TEST_ORIGIN')
        missing = self.start_task('missing', 'instant missing')
        self.wait(missing)
        self.env['TEST_ORIGIN'] = 'set'
        self.configure(notify_origin_env=['TEST_ORIGIN'])
        unconfigured = self.start_task('unconfigured', 'instant unconfigured')
        self.wait(unconfigured)
        self.cli('sweep', '--apply')
        for run in (missing, unconfigured):
            self.assertNotIn('notify_origin', self.meta(run))
            self.assertNotIn('notification', self.meta(run))
        self.assertEqual(self.rows(), [])

    def test_notifier_failure_keeps_run_result(self):
        self.hook.write_text('raise SystemExit(9)\n')
        run = self.start_task('failure', 'instant still completed')
        receipt = self.notified(run, 'failed')
        self.assertEqual(receipt['exit_code'], 9)
        self.assertEqual(self.wait(run), 'instant still completed')
        self.assertEqual(self.meta(run)['status'], 'done')

    def test_timeout_does_not_delay_run_receipt(self):
        in_hook = self.base / 'in-hook'
        self.hook.write_text(f'from pathlib import Path\nimport time\nPath({str(in_hook)!r}).touch()\ntime.sleep(30)\n')
        run = self.start_task('timeout', 'instant still completed')
        receipt = self.wait(run)
        self.assertEqual(receipt, 'instant still completed')
        self.until(in_hook.exists, timeout=3)
        self.until(lambda: worker_gone(self.meta(run)), timeout=3)
        self.assertEqual(self.meta(run)['notification']['status'], 'running')
        self.notified(run, 'timeout')
        self.assertEqual(self.meta(run)['status'], 'done')

    def test_recovery_returns_while_the_sender_is_running(self):
        gate = self.base / 'gate'
        program = self.hook.read_text()
        self.hook.write_text(f'import time\nfrom pathlib import Path\nwhile not Path({str(gate)!r}).exists():\n'
                             f'    time.sleep(.02)\n{program}')
        for observer in ('wait', 'sweep'):
            with self.subTest(observer=observer):
                gate.unlink(missing_ok=True)
                run = self.start_task(observer, 'hold')
                meta = self.meta(run)
                os.kill(meta['pid'], signal.SIGKILL)
                self.until(lambda: worker_gone(meta))
                if observer == 'wait':
                    reply = json.loads(self.cli('wait', run, '--timeout', '1'))
                    self.assertEqual((reply['done'], reply['exit_code']), (True, 1))
                else:
                    self.assertIn('recovered', self.cli('sweep', '--apply'))
                self.assertIn(self.meta(run)['notification']['status'], ('pending', 'running'))
                gate.touch()
                self.notified(run)

    def test_sender_records_timeout_before_reaping(self):
        run = self.base / 'result'
        run.mkdir()
        meta = dict(status='done', notify_origin='recipient', notify_origin_env='TEST_ORIGIN',
                    notify_command=self.command, notify_executable=sys.executable, notification=dict(status='pending'))
        save(run / 'meta.json', meta)
        (run / 'result.md').write_text('done')
        (run / 'exit_code').write_text('0\n')

        def wait(timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired(self.command, timeout)
            self.assertEqual(self.meta(run)['notification']['status'], 'timeout')

        with patch('task_completion.subprocess.Popen') as spawn, patch('task_completion.os.killpg') as kill:
            child = spawn.return_value
            child.wait.side_effect = wait
            send_notification(run)
            kill.assert_called_once_with(child.pid, signal.SIGKILL)
            self.assertEqual(child.wait.call_count, 2)

    def test_argv_substitution_is_literal_and_single_pass(self):
        origin = '  receiver; touch ORIGIN  {summary}'
        self.env.update(PREFERRED_ORIGIN=origin)
        summary = "instant `touch BACKTICK` $(touch SUBSTITUTION); touch SEMICOLON; '* {origin}'"
        run = self.start_task('literal', summary + '\nignored')
        self.notified(run)
        self.assertEqual(self.rows()[0][5:7], [summary, origin])
        self.assertEqual(self.rows()[0][8], 'PREFERRED_ORIGIN')
        for filename in ('ORIGIN', 'BACKTICK', 'SUBSTITUTION', 'SEMICOLON'):
            self.assertFalse((run / filename).exists())

    def test_summary_replaces_nul_and_truncates_at_utf8_boundary(self):
        prefix = 'instant \0' + 'a' * 288
        answer = prefix + '界' * 60000 + '\nsecond line'
        run = self.start_task('long-summary', answer)
        self.notified(run)
        self.assertEqual(self.rows()[0][5], prefix.replace('\0', '\ufffd'))
        self.assertEqual((run / 'result.md').read_text(), answer)

    def test_active_send_keeps_origin_and_continuation_captures_its_caller(self):
        run = self.start_task('continuation', 'hold')
        self.env['TEST_ORIGIN'] = 'steering-recipient'
        self.cli('send', run, 'steered')
        (self.work / 'release').touch()
        self.notified(run)
        self.env['TEST_ORIGIN'] = 'continuation-recipient'
        child = Path(json.loads(self.cli('send', run, 'instant continue'))['run'])
        self.notified(child)
        self.assertEqual(self.meta(child)['parent_run'], run.name)
        self.assertEqual([row[6] for row in self.rows()], ['first-recipient', 'continuation-recipient'])
