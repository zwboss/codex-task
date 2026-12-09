import json
import os
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import conftest  # noqa: F401
from task_io import locked, process_state, save
from task_verify import LOG_BYTES, _check, bind_plan, cleanup_group, command_argv, plan, validate_plan, verify
from test_runner import CLI, Harness


def python(code):
    return shlex.join([sys.executable, '-c', code])


def launch_meta(run, declared):
    meta = dict(run=str(run.resolve()), run_id=run.name, cwd=str(run.resolve()), verify_plan=declared)
    bind_plan(run, meta)
    save(run / 'meta.json', meta)
    return meta


class VerifyTests(unittest.TestCase):
    def test_host_revalidates_bound_workdir_identity_and_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            original = launch_meta(run, plan(['true']))
            for change in (dict(cwd=str(run.parent)), dict(run_id='different'), dict(verify_plan=plan())):
                with self.subTest(change=change), mock.patch('task_verify._check') as check:
                    with self.assertRaises(ValueError):
                        verify(run, dict(original, **change), eligible=True)
                    check.assert_not_called()

    def test_cleanup_and_stop_use_only_known_engine_roots(self):
        from types import SimpleNamespace
        import codex_task
        from task_engines import ENGINES, managed_run, root
        from task_results import recover_run

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            runs = base / 'runs'
            for engine in ENGINES:
                run = root(runs, engine) / 'example'
                self.assertTrue(managed_run(run, dict(engine=engine), runs))
                self.assertFalse(managed_run(run, dict(engine='unknown'), runs))
            copy = base / 'outside' / 'example'
            copy.mkdir(parents=True)
            (copy / 'closing').touch()
            meta = dict(engine=str(copy.parent), verify_plan=plan(['true']))
            save(copy / 'meta.json', meta)
            save(copy / 'verify_pgid.json', {})
            with mock.patch('task_verify.cleanup_group') as clean, mock.patch.object(codex_task, 'RUNS', runs), \
                    mock.patch.dict(os.environ, CODEX_TASK_RUNS=str(runs)):
                with self.assertRaisesRegex(SystemExit, 'unmanaged'):
                    codex_task.control(SimpleNamespace(cmd='stop', run=str(copy), engine='all'))
                self.assertFalse((copy / 'verify.stop').exists())
                with mock.patch('task_results.abandoned', return_value=True):
                    recover_run(copy, meta)
                clean.assert_not_called()
                self.assertTrue((copy / 'verify_pgid.json').exists())

    def assert_process_exited(self, pid):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                state, _ = process_state(pid)
            except ProcessLookupError:
                return
            if state in (b'Z', b'X'):
                return
            time.sleep(.02)
        self.fail(f'process {pid} is still running')

    def test_supervisor_kills_background_children_after_command_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            code = ('import subprocess, sys\nfrom pathlib import Path\n'
                    'p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], '
                    'stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
                    'Path("background.pid").write_text(str(p.pid))\n')
            declared = plan([python(code)])
            self.assertEqual(verify(run, launch_meta(run, declared), eligible=True)['status'], 'passed')
            self.assert_process_exited(int((run / 'background.pid').read_text()))

    def test_supervisor_imports_are_isolated_from_working_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / 'subprocess.py').write_text('from pathlib import Path\nPath("injected").touch()\n')
            self.assertEqual(verify(run, launch_meta(run, plan(['true'])), eligible=True)['status'], 'passed')
            self.assertFalse((run / 'injected').exists())

    def test_cleanup_refuses_invalid_or_reused_group_identity(self):
        valid = dict(pid=1234, pgid=1234, start_ticks=1)
        with mock.patch('task_verify.group_alive', return_value=True), \
                mock.patch('task_verify.os.killpg') as killpg, \
                mock.patch('task_verify.process_state', return_value=(b'R', 2)):
            for identity in (dict(valid, pgid=True), dict(valid, pid=True), valid):
                with self.subTest(identity=identity):
                    self.assertFalse(cleanup_group(identity, timeout=0))
            killpg.assert_not_called()

    def test_worker_death_before_group_publication_never_starts_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            save(run / 'meta.json', {})
            marker = run / 'must-not-start'
            code = (
                'import os, sys, time\n'
                'from pathlib import Path\n'
                'import task_verify\n'
                'run = Path(sys.argv[1])\n'
                'def abort(path, identity):\n'
                '    (run / "supervisor.pid").write_text(str(identity["pid"]))\n'
                '    os._exit(77)\n'
                'task_verify.save = abort\n'
                'command = {"id": "v1", "argv": [sys.executable, "-c", '
                '"from pathlib import Path; Path(\\"must-not-start\\").touch()"]}\n'
                'task_verify._check(command, str(run), run / "check.log", time.monotonic() + 5, run=run)\n'
            )
            worker = subprocess.run([sys.executable, '-c', code, str(run)], capture_output=True,
                                    timeout=10, stdin=subprocess.DEVNULL)
            self.assertEqual(worker.returncode, 77, worker.stderr)
            self.assertFalse(marker.exists())
            self.assert_process_exited(int((run / 'supervisor.pid').read_text()))

    def test_report_reads_verdict_published_during_audit(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        import codex_task
        import task_audit
        from task_io import save

        scan = task_audit.audit_data
        for terminal in (False, True):
            with self.subTest(terminal=terminal), tempfile.TemporaryDirectory() as tmp:
                run = Path(tmp)
                initial = dict(status='running', readonly=True, readonly_violation=None,
                               readonly_verdict='只读未证实', readonly_audit_version=2)
                save(run / 'meta.json', initial)

                def finish_during_scan(*args):
                    result = scan(*args)
                    self.assertIsNone(result[0]['readonly_violation'])
                    frozen = dict(initial, readonly_violation=False, readonly_verdict='只读通过',
                                  engine_outcome={'status': 'done', 'exit_code': 0})
                    if terminal:
                        frozen.update(status='failed', exit_code=1, reason='host check failed')
                    save(run / 'meta.json', frozen)
                    if terminal:
                        (run / 'exit_code').write_text('1\n')
                    return result

                out = StringIO()
                with mock.patch.object(task_audit, 'audit_data', side_effect=finish_during_scan), redirect_stdout(out):
                    codex_task.report(SimpleNamespace(cmd='report', full=True, run=tmp))
                self.assertTrue(out.getvalue().startswith('只读通过\n'))
                self.assertIn('"readonly_violation": false', out.getvalue())
                self.assertIn('done: True exit_code: 1' if terminal else 'done: False exit_code: None', out.getvalue())
                if terminal:
                    self.assertIn('"reason": "host check failed"', out.getvalue())

    def test_report_reads_meta_and_exit_under_one_lock_after_scan(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        import codex_task
        import task_audit

        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            save(run / 'meta.json', dict(status='running'))
            scan = task_audit.audit_data
            read = Path.read_text
            scanned = held = False
            reads = []

            def scan_audit(*args):
                nonlocal scanned
                result = scan(*args)
                scanned = True
                return result

            @contextmanager
            def run_lock(directory):
                nonlocal held
                self.assertTrue(scanned)
                with locked(directory):
                    save(run / 'meta.json', dict(status='done', exit_code=0))
                    (run / 'exit_code').write_text('0\n')
                    held = True
                    yield
                    held = False

            def read_text(path, *args, **kwargs):
                if scanned and path.parent == run and path.name in ('meta.json', 'exit_code'):
                    reads.append((path.name, held))
                return read(path, *args, **kwargs)

            out = StringIO()
            with mock.patch.object(task_audit, 'audit_data', scan_audit), mock.patch('codex_task.locked', run_lock), \
                    mock.patch.object(Path, 'read_text', read_text), redirect_stdout(out):
                codex_task.report(SimpleNamespace(cmd='report', full=True, run=tmp))
            self.assertEqual(reads, [('meta.json', True), ('exit_code', True)])
            self.assertIn('"status": "done"', out.getvalue())
            self.assertIn('done: True exit_code: 0', out.getvalue())

    def test_cli_command_syntax_and_limits(self):
        for operator in (';', '&&', '||', '|', '&', '>', '>>', '2>', '<', '\n'):
            with self.subTest(operator=operator), self.assertRaises(ValueError):
                command_argv(f'echo a{operator}b')
        for command in ('', '  ', "''", "echo 'unterminated", 'echo \0', 'echo ' + '字' * 3000):
            with self.subTest(command=command[:40]), self.assertRaises(ValueError):
                command_argv(command)
        with self.assertRaises(ValueError):
            plan(['true'] * 17)
        self.assertEqual(command_argv("sh -c 'true | cat'"), ['sh', '-c', 'true | cat'])
        self.assertEqual(command_argv('echo "a>b" \\&'), ['echo', 'a>b', '&'])

    def test_keeps_log_head_and_tail_and_continues_after_start_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            declared = plan([str(run / 'missing'), python(
                "import sys; sys.stdout.buffer.write(b'HEAD' + b'x' * 200000 + b'TAIL')")])
            self.assertEqual(verify(run, launch_meta(run, declared), eligible=True)['status'], 'failed')
            checks = json.loads((run / 'verify.json').read_text())['checks']
            self.assertEqual([c['status'] for c in checks], ['start_error', 'passed'])
            self.assertEqual(checks[1]['output_bytes'], 200008)
            self.assertTrue(checks[1]['truncated'])
            saved = (run / 'verify/v2.log').read_bytes()
            self.assertEqual(len(saved), LOG_BYTES)
            self.assertTrue(saved.startswith(b'HEAD') and saved.endswith(b'TAIL'))

    def test_stored_plan_validation_rejects_invalid_fields(self):
        valid = plan(['echo ok'], timeout=3)
        self.assertEqual(validate_plan(valid), valid)
        invalid = [
            None,
            {},
            dict(valid, version=True),
            dict(valid, version=2),
            dict(valid, source_run=1),
            dict(valid, commands={}),
            dict(valid, commands=[dict(id='v1', argv=['true'])] * 17),
            dict(valid, commands=[dict(id='v2', argv=['true'])]),
            dict(valid, commands=[dict(id='v1', argv=[])]),
            dict(valid, commands=[dict(id='v1', argv=[''])]),
            dict(valid, commands=[dict(id='v1', argv=['true', 1])]),
            dict(valid, commands=[dict(id='v1', argv=['true', '\0'])]),
            dict(valid, commands=[dict(id='v1', argv=['x' * 8193])]),
            dict(valid, per_command_timeout_s=0),
            dict(valid, per_command_timeout_s=True),
            dict(valid, total_timeout_s=601),
            dict(valid, total_timeout_s=0),
        ]
        for declared in invalid:
            with self.subTest(plan=repr(declared)[:100]), self.assertRaises(ValueError):
                validate_plan(declared)

    def test_timeout_kills_child_group_and_total_deadline_skips_remaining(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            child_code = 'import time; time.sleep(30)'
            command = python('import subprocess, sys, time; from pathlib import Path; '
                             f'p = subprocess.Popen([sys.executable, "-c", {child_code!r}]); '
                             'Path("child.pid").write_text(str(p.pid)); time.sleep(30)')
            declared = plan([command, python('raise SystemExit(9)')])
            declared['total_timeout_s'] = 1
            self.assertEqual(verify(run, launch_meta(run, declared), eligible=True)['status'], 'failed')
            checks = json.loads((run / 'verify.json').read_text())['checks']
            self.assertEqual([c['status'] for c in checks], ['timeout', 'skipped'])
            self.assertEqual(checks[1]['reason'], 'total timeout')
            pid = int((run / 'child.pid').read_text())
            deadline = time.monotonic() + 2
            while True:
                try:
                    state, _ = process_state(pid)
                except ProcessLookupError:
                    break
                if state == b'Z':
                    break
                if time.monotonic() >= deadline:
                    self.fail(f'child {pid} survived the process-group timeout')
                time.sleep(.02)

    def test_per_command_timeout_allows_remaining_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            declared = plan([python('import time; time.sleep(20)'), python('print("next")')], timeout=1)
            verify(run, launch_meta(run, declared), eligible=True)
            checks = json.loads((run / 'verify.json').read_text())['checks']
            self.assertEqual([c['status'] for c in checks], ['timeout', 'passed'])

    def test_timeout_drains_buffered_tail_into_truncated_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            prefix_size = LOG_BYTES + 1024
            code = (
                'import os, time\n'
                'from pathlib import Path\n'
                f'os.write(1, b"HEAD" + b"x" * {prefix_size - 4})\n'
                'while not Path("release").exists(): time.sleep(.005)\n'
                'os.write(1, b"TAIL")\n'
                'Path("ready").touch()\n'
                'time.sleep(30)\n'
            )
            original_selector = selectors.DefaultSelector
            original_read = os.read
            active = []

            class TimeoutSelector:
                def __init__(self):
                    self.inner = original_selector()
                    self.fd = None
                    self.consumed = 0
                    active.append(self)

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.inner.close()

                def register(self, fileobj, events):
                    self.fd = fileobj.fileno()
                    return self.inner.register(fileobj, events)

                def get_map(self):
                    return self.inner.get_map()

                def select(self, timeout):
                    if self.consumed < prefix_size:
                        return self.inner.select(timeout)
                    (run / 'release').touch()
                    end = time.monotonic() + 5
                    while not (run / 'ready').exists():
                        if time.monotonic() >= end:
                            raise AssertionError('child did not write the final output')
                        time.sleep(.005)
                    return []

            def tracked_read(fd, size):
                chunk = original_read(fd, size)
                if active and fd == active[0].fd:
                    active[0].consumed += len(chunk)
                return chunk

            command = plan([python(code)])['commands'][0]
            with mock.patch('task_verify.selectors.DefaultSelector', TimeoutSelector), \
                    mock.patch('task_verify.os.read', tracked_read):
                check = _check(command, tmp, run / 'check.log', time.monotonic() + 10)
            saved = (run / 'check.log').read_bytes()
            self.assertEqual(check['status'], 'timeout')
            self.assertEqual(check['output_bytes'], prefix_size + 4)
            self.assertTrue(check['truncated'])
            self.assertEqual(len(saved), LOG_BYTES)
            self.assertTrue(saved.startswith(b'HEAD'))
            self.assertTrue(saved.endswith(b'TAIL'))


class VerifyIntegrationTests(Harness):
    def start_checks(self, prompt, *flags):
        prompt_file = self.base / 'prompt.md'
        prompt_file.write_text(prompt)
        return Path(json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt_file, *flags))['run'])

    def start_paused_orphan(self, *, readonly=True):
        (self.work / 'wire').symlink_to(self.base / 'fixture-wire')
        cmd = python('import os, time\nfrom pathlib import Path\n'
                     'Path("host.pid").write_text(str(os.getpid()))\n'
                     'while True: time.sleep(.1)\n')
        flags = ('--readonly',) if readonly else ()
        run = self.start_checks('legacy omitted\nreadonly', *flags, '--verify-cmd', cmd,
                                '--verify-timeout', '30')
        deadline = time.monotonic() + 10
        while not (self.work / 'host.pid').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((self.work / 'host.pid').exists())
        meta = json.loads((run / 'meta.json').read_text())
        identity = json.loads((run / 'verify_pgid.json').read_text())
        child_pid = int((self.work / 'host.pid').read_text())
        os.kill(identity['pid'], signal.SIGSTOP)
        os.kill(meta['pid'], signal.SIGKILL)
        deadline = time.monotonic() + 5
        from task_watch import worker_gone
        while not worker_gone(meta) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(worker_gone(meta))
        return run, meta, identity, child_pid

    def test_dead_worker_paused_supervisor_is_cleaned_before_writer_admission(self):
        run, meta, identity, child_pid = self.start_paused_orphan()
        try:
            writer = self.start_checks('instant after recovery')
            self.wait(writer)
            self.assertTrue((run / 'exit_code').exists())
            self.assertFalse((run / 'verify_pgid.json').exists())
            for pid in (identity['pid'], child_pid):
                try:
                    state, _ = process_state(pid)
                except ProcessLookupError:
                    continue
                self.assertIn(state, (b'Z', b'X'))
        finally:
            cleanup_group(identity)

    def test_unverified_group_identity_keeps_writer_out_until_group_exits(self):
        run, meta, identity, child_pid = self.start_paused_orphan(readonly=False)
        try:
            with locked(run):
                current = dict(identity, start_ticks=identity['start_ticks'] + 1)
                save(run / 'verify_pgid.json', current)
                (run / 'exit_code').write_text('1\n')
            prompt_file = self.base / 'blocked-prompt'
            prompt_file.write_text('instant blocked')
            denied = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt_file,
                                         '--allow-concurrent', success=False))
            self.assertIn(run.name, denied['reason'])
            self.assertTrue((run / 'verify_pgid.json').exists())
            self.assertNotIn(process_state(child_pid)[0], (b'Z', b'X'))
            with locked(run):
                save(run / 'verify_pgid.json', identity)
            self.cli('report', run)
            self.assertTrue((run / 'exit_code').exists())
            self.assertFalse((run / 'verify_pgid.json').exists())
        finally:
            cleanup_group(identity)

    def test_missing_group_leader_keeps_writer_out_without_signalling_child(self):
        run, meta, identity, child_pid = self.start_paused_orphan()
        try:
            os.kill(identity['pid'], signal.SIGKILL)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    state, _ = process_state(identity['pid'])
                except ProcessLookupError:
                    break
                if state in (b'Z', b'X'):
                    break
                time.sleep(.02)
            self.cli('report', run)
            self.assertFalse((run / 'exit_code').exists())
            self.assertNotIn(process_state(child_pid)[0], (b'Z', b'X'))
            prompt_file = self.base / 'blocked-without-leader'
            prompt_file.write_text('instant blocked')
            denied = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt_file,
                                         '--allow-concurrent', success=False))
            self.assertIn(run.name, denied['reason'])
            self.assertEqual(os.getpgid(child_pid), identity['pgid'])
            os.kill(child_pid, signal.SIGKILL)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    state, _ = process_state(child_pid)
                except ProcessLookupError:
                    break
                if state in (b'Z', b'X'):
                    break
                time.sleep(.02)
            self.cli('report', run)
            self.assertTrue((run / 'exit_code').exists())
            self.assertFalse((run / 'verify_pgid.json').exists())
        finally:
            try:
                if os.getpgid(child_pid) == identity['pgid']:
                    os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def test_external_copy_recovery_does_not_signal_a_live_group(self):
        run, meta, identity, child_pid = self.start_paused_orphan()
        try:
            copied = self.base / 'copy-with-group'
            shutil.copytree(run, copied)
            self.cli('stop', copied, success=False)
            self.assertTrue((copied / 'exit_code').exists())
            self.assertNotIn(process_state(child_pid)[0], (b'Z', b'X'))
            self.assertFalse((run / 'exit_code').exists())
            self.cli('report', run)
            self.assertTrue((run / 'exit_code').exists())
        finally:
            cleanup_group(identity)

    def test_stop_during_verification_kills_group_and_skips_remaining_checks(self):
        (self.work / 'wire').symlink_to(self.base / 'fixture-wire')
        first = python('import time\nfrom pathlib import Path\n'
                       'Path("host-started").touch()\nwhile True: time.sleep(.1)\n')
        second = python('from pathlib import Path; Path("second-check").touch()')
        run = self.start_checks('legacy omitted\nreadonly', '--readonly', '--verify-cmd', first,
                                '--verify-cmd', second, '--verify-timeout', '30')
        deadline = time.monotonic() + 10
        while not (self.work / 'host-started').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((self.work / 'host-started').exists())
        identity = json.loads((run / 'verify_pgid.json').read_text())
        try:
            receipt = json.loads(self.cli('stop', run))
            self.assertTrue(receipt['accepted'])
            self.wait(run, code=1)
            checks = json.loads((run / 'verify.json').read_text())['checks']
            self.assertEqual(checks[0]['status'], 'failed')
            self.assertEqual(checks[1]['status'], 'skipped')
            self.assertFalse((self.work / 'second-check').exists())
        finally:
            cleanup_group(identity)

    def test_timeout_after_supervisor_exit_preserves_group_until_child_exits(self):
        cmd = python('import os, time; from pathlib import Path; '
                     'Path("host.pid").write_text(str(os.getpid())); time.sleep(30)')
        run = self.start_checks('instant', '--verify-cmd', cmd, '--verify-cmd', 'true', '--verify-timeout', '2')
        deadline = time.monotonic() + 5
        while not (self.work / 'host.pid').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        child = int((self.work / 'host.pid').read_text())
        marker = run / 'verify_pgid.json'
        identity = json.loads(marker.read_text())
        try:
            os.kill(identity['pid'], signal.SIGKILL)
            self.wait(run, code=1)
            checks = json.loads((run / 'verify.json').read_text())['checks']
            self.assertEqual([c['status'] for c in checks], ['timeout', 'skipped'])
            self.assertEqual(json.loads(marker.read_text()), identity)
            self.assertEqual(os.getpgid(child), identity['pgid'])
            denied = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', self.base / 'prompt.md',
                                         '--allow-concurrent', success=False))
            self.assertIn(run.name, denied['reason'])
        finally:
            try:
                if os.getpgid(child) == identity['pgid']:
                    os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.wait(self.start_checks('instant after group exit'))
        self.assertFalse(marker.exists())

    def test_live_ordinary_writer_allows_concurrency_during_verification(self):
        cmd = python('import time; from pathlib import Path\nPath("host-started").touch()\n'
                     'while not Path("host-release").exists(): time.sleep(.02)')
        run = self.start_checks('instant', '--verify-cmd', cmd, '--verify-timeout', '20')
        try:
            deadline = time.monotonic() + 5
            while not (self.work / 'host-started').exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((run / 'verify_pgid.json').is_file())
            denied = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', self.base / 'prompt.md',
                                         success=False))
            self.assertIn(run.name, denied['reason'])
            self.wait(self.start_checks('instant concurrent writer', '--allow-concurrent'))
        finally:
            (self.work / 'host-release').touch()
        self.wait(run)

    def test_checks_pass_and_send_inherits_from_closing_parent(self):
        cmd = python('import os, time; from pathlib import Path; assert os.environ["PYTHONDONTWRITEBYTECODE"] == "1"; '
                     'with_file = Path("checks"); with_file.write_text((with_file.read_text() if with_file.exists() else "") + "x"); '
                     'time.sleep(1)')
        parent = self.start_checks('instant parent', '--verify-cmd', cmd, '--verify-timeout', '5')
        deadline = time.monotonic() + 5
        while not (parent / 'closing').exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((parent / 'closing').exists())
        child = Path(json.loads(self.cli('send', parent, 'instant child --verify-cmd false'))['run'])
        self.wait(parent)
        self.wait(child)
        parent_meta = json.loads((parent / 'meta.json').read_text())
        child_meta = json.loads((child / 'meta.json').read_text())
        self.assertEqual(parent_meta['verify_plan'], plan([cmd], timeout=5))
        self.assertEqual(child_meta['verify_plan'], dict(parent_meta['verify_plan'], source_run=parent.name))
        self.assertEqual(child_meta['verification'], dict(status='passed', passed=1, total=1, record='verify.json'))
        self.assertEqual((self.work / 'checks').read_text(), 'xx')
        self.cli('send', child, 'instant', '--verify-cmd', 'false', success=False)

    def test_model_claim_does_not_override_failed_host_check(self):
        answer = 'instant\n## 结论\n模型自报验真全部通过。'
        run = self.start_checks(answer, '--verify-cmd', 'true', '--verify-cmd', python('raise SystemExit(7)'))
        self.assertEqual(self.wait(run, code=1), answer)
        meta = json.loads((run / 'meta.json').read_text())
        self.assertEqual(meta['engine_outcome']['exit_code'], 0)
        self.assertEqual(meta['status'], 'failed')
        self.assertIn('verification failed (1/2 passed)', meta['reason'])
        report = self.cli('report', run)
        self.assertIn('verify=failed passed=1/2', report)
        self.assertIn('v2 failed exit=7', report)
        self.assertIn(str(run / 'verify/v2.log'), self.cli('report', '--full', run))

    def test_host_mutation_does_not_change_readonly_snapshot_or_verdict(self):
        (self.work / 'wire').symlink_to(self.base / 'fixture-wire')
        cmd = python('from pathlib import Path; Path("host-only").touch(); raise SystemExit(5)')
        run = self.start_checks('legacy omitted\nreadonly', '--readonly', '--verify-cmd', cmd)
        self.wait(run, code=1)
        self.assertTrue((self.work / 'host-only').exists())
        self.assertNotIn('host-only', json.loads((run / 'after.json').read_text())['files'])
        meta = json.loads((run / 'meta.json').read_text())
        self.assertIs(meta['readonly_violation'], False)
        self.assertEqual(meta['readonly_verdict'], '只读通过')
        self.assertIn('只读通过', self.cli('report', run))

    def test_readonly_host_checks_hold_the_workspace_writer_lock(self):
        (self.work / 'wire').symlink_to(self.base / 'fixture-wire')
        cmd = python('import time\nfrom pathlib import Path\n'
                     'Path("host-started").touch()\n'
                     'while not Path("host-release").exists(): time.sleep(.02)\n')
        run = self.start_checks('legacy omitted\nreadonly', '--readonly', '--verify-cmd', cmd,
                                '--verify-timeout', '15')
        try:
            deadline = time.monotonic() + 10
            while not (self.work / 'host-started').exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((self.work / 'host-started').exists())
            prompt_file = self.base / 'competing-prompt'
            prompt_file.write_text('instant competitor')
            for flags in ((), ('--allow-concurrent',)):
                denied = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt_file,
                                             *flags, success=False))
                self.assertIn(run.name, denied['reason'])
        finally:
            (self.work / 'host-release').touch()
        self.wait(run)
        meta = json.loads((run / 'meta.json').read_text())
        self.assertIs(meta['readonly_violation'], False)
        self.assertEqual(meta['readonly_verdict'], '只读通过')
        self.assertNotIn('host-started', json.loads((run / 'after.json').read_text())['files'])
        allowed = self.start_checks('instant after host check')
        self.wait(allowed)

    def test_readonly_host_checks_cannot_start_while_writer_is_active(self):
        writer = self.start('hold')
        try:
            prompt_file = self.base / 'readonly-prompt'
            prompt_file.write_text('instant readonly')
            cmd = python('from pathlib import Path; Path("unexpected-host-check").touch()')
            for flags in ((), ('--allow-concurrent',)):
                denied = json.loads(self.cli('start', '--cwd', self.work, '--prompt-file', prompt_file,
                                             '--readonly', '--verify-cmd', cmd, *flags, success=False))
                self.assertIn(writer.name, denied['reason'])
            self.assertFalse((self.work / 'unexpected-host-check').exists())
        finally:
            (self.work / 'release').touch()
            self.wait(writer)

    def test_send_rejects_external_copy_with_nonempty_or_invalid_plan(self):
        parent = self.start_checks('instant', '--verify-cmd', 'true')
        self.wait(parent)
        copied = self.base / 'copy'
        shutil.copytree(parent, copied)
        alias = self.base / 'runs' / 'copy-alias'
        alias.symlink_to(copied, target_is_directory=True)
        path = copied / 'meta.json'
        original = json.loads(path.read_text())
        marker = self.work / 'unexpected-host-check'
        for declared in (plan([python('from pathlib import Path; Path("unexpected-host-check").touch()')]),
                         dict(plan(), version=2), {}, None):
            meta = dict(original, verify_plan=declared)
            path.write_text(json.dumps(meta))
            for target in (copied, alias):
                with self.subTest(plan=declared, target=target.name):
                    before = set((self.base / 'runs').glob('*/meta.json'))
                    result = subprocess.run([*CLI, 'send', str(target), 'instant child'], env=self.env,
                                            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('verification plan', result.stderr)
                    self.assertEqual(set((self.base / 'runs').glob('*/meta.json')), before)
                    self.assertFalse(marker.exists())

    def test_send_revalidates_managed_parent_plan(self):
        parent = self.start_checks('instant', '--verify-cmd', 'true')
        self.wait(parent)
        path = parent / 'meta.json'
        meta = json.loads(path.read_text())
        meta['verify_plan']['per_command_timeout_s'] = 0
        path.write_text(json.dumps(meta))
        result = subprocess.run([*CLI, 'send', str(parent), 'instant child'], env=self.env,
                                capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('invalid parent verification plan', result.stderr)

    def test_send_checks_original_commands_and_requires_launch_record(self):
        parent = self.start_checks('instant', '--verify-cmd', 'true')
        self.wait(parent)
        path = parent / 'meta.json'
        record = parent / 'verify_plan.json'
        original = json.loads(path.read_text())
        self.assertEqual(record.stat().st_mode & 0o777, 0o400)
        self.assertEqual(json.loads(record.read_text()), dict(run_id=parent.name, cwd=str(self.work.resolve()),
                                                             verify_plan=original['verify_plan']))
        with self.assertRaises(FileExistsError):
            bind_plan(parent, dict(original, verify_plan=plan(['false'])))
        replacement = python('from pathlib import Path; Path("unexpected-host-check").touch()')
        for edit in ('cwd', 'run_id', 'run', 'replace argv', 'empty commands', 'missing field', 'missing file',
                     'missing both'):
            with self.subTest(edit=edit):
                meta = original.copy()
                if edit in ('cwd', 'run_id', 'run'):
                    meta[edit] = str(self.base)
                elif edit == 'replace argv':
                    meta['verify_plan'] = plan([replacement])
                elif edit == 'empty commands':
                    meta['verify_plan'] = plan()
                if edit in ('missing file', 'missing both'):
                    record.unlink()
                if edit in ('missing field', 'missing both'):
                    del meta['verify_plan']
                path.write_text(json.dumps(meta))
                before = set(parent.parent.glob('*/meta.json'))
                result = subprocess.run([*CLI, 'send', str(parent), 'instant child'], env=self.env,
                                        capture_output=True, text=True, timeout=15)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('invalid parent verification plan', result.stderr)
                self.assertEqual(set(parent.parent.glob('*/meta.json')), before)
                self.assertFalse((self.work / 'unexpected-host-check').exists())
                if not record.exists():
                    bind_plan(parent, original)

    def test_engine_failure_skips_checks(self):
        cmd = python('from pathlib import Path; Path("must-not-run").touch()')
        run = self.start_checks('fail with result\nengine failure', '--verify-cmd', cmd)
        self.wait(run, code=1)
        self.assertEqual(json.loads((run / 'verify.json').read_text())['status'], 'skipped')
        self.assertFalse((run / 'verify').exists())
        self.assertFalse((self.work / 'must-not-run').exists())

    def test_history_and_copied_runs_do_not_replay_successful_checks(self):
        marker = self.work / 'check-ran'
        run = self.start_checks('instant', '--verify-cmd', python('from pathlib import Path; Path("check-ran").touch()'))
        self.wait(run)
        marker.unlink()
        copied = self.base / 'copy'
        shutil.copytree(run, copied)
        for target in (copied, run):
            (target / 'verify.json').unlink()
            (target / 'brief.json').unlink()
            (target / 'exit_code').unlink()
            for tool in ('report', 'wait', 'audit'):
                self.cli(tool, target)
        self.cli('sweep', '--apply')
        self.assertFalse(marker.exists())
        for target in (copied, run):
            self.assertFalse((target / 'verify.json').exists())
            self.assertFalse((target / 'brief.json').exists())

    def test_send_from_legacy_run_inherits_empty_plan(self):
        parent = self.start_checks('instant')
        self.wait(parent)
        path = parent / 'meta.json'
        meta = json.loads(path.read_text())
        meta.pop('verify_plan')
        meta.pop('verify_plan_file')
        (parent / 'verify_plan.json').unlink()
        path.write_text(json.dumps(meta))
        child = Path(json.loads(self.cli('send', parent, 'instant continue'))['run'])
        self.wait(child)
        meta = json.loads((child / 'meta.json').read_text())
        self.assertEqual(meta['verify_plan'], dict(plan(), source_run=parent.name))
        self.assertEqual(meta['verification']['status'], 'not_requested')

    def test_invalid_args_are_rejected_before_creating_run(self):
        prompt_file = self.base / 'prompt.md'
        prompt_file.write_text('instant')
        for flags in (('--verify-cmd', 'echo a && echo b'), ('--verify-timeout', '0')):
            self.cli('start', '--cwd', self.work, '--prompt-file', prompt_file, *flags, success=False)
        runs = Path(self.env['CODEX_TASK_RUNS'])
        self.assertFalse(list(runs.glob('*/meta.json')))
