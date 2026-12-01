import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import conftest  # noqa: F401
from task_io import process_cmdline, process_state
from task_resources import MemoryPressure, cpu_properties, finished, mask_paths, observe, usage
from task_results import recover_run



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

class ResourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.unit = self.base / 'example.service'
        self.unit.mkdir()

    def test_oom_finalizer_recovers_only_the_runs_delivered_answer(self):
        run = self.base / 'run'
        run.mkdir()
        meta = dict(status='running', session_id='review-session', first_turn_id='first',
                    resources=dict(mode='systemd', unit=self.unit.name, memory_mib_requested=64))
        (run / 'meta.json').write_text(json.dumps(meta))
        (run / 'result.md').write_text(' \n\t')

        def message(turn, text, *, session='review-session', phase='final_answer'):
            return dict(method='item/completed', params=dict(threadId=session, turnId=turn,
                        item=dict(type='agentMessage', phase=phase, text=text)))

        events = [
            message('previous-run', 'old conclusion'),
            message('first', 'delivered conclusion'),
            message('second', 'only progress', phase='commentary'),
            message('second', 'unfinished progress', phase=None),
            message('second', 'another session', session='other-session'),
        ]
        (run / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in events) + '{"method"')
        with patch('task_watch.worker_gone', return_value=True), patch('task_results.shutil.which', return_value='systemctl'), \
                patch('task_results.subprocess.run', return_value=subprocess.CompletedProcess([], 0, 'deactivating\n')):
            self.assertEqual(recover_run(run, meta), meta)
            self.assertFalse((run / 'exit_code').exists())

        (self.unit / 'memory.events').write_text('oom 1\noom_kill 1\nmax 1\n')
        with patch.dict(os.environ, SERVICE_RESULT='oom-kill'), patch('task_resources.unit_directory', return_value=self.unit):
            finished(run)
        self.assertEqual((run / 'result.md').read_text(), 'delivered conclusion')
        self.assertEqual((run / 'exit_code').read_text().strip(), '1')
        terminal = json.loads((run / 'meta.json').read_text())
        self.assertEqual((terminal['status'], terminal['reason']), ('failed', 'worker killed at memory limit (64 MiB)'))

    def test_configured_mask_uses_effective_ssh_config_and_globs(self):
        ssh = self.base / '.ssh'
        ssh.mkdir()
        (ssh / 'config').touch()
        extra = self.base / 'space key'
        extra.touch()
        local = self.base / '.config/example-app'
        local.mkdir(parents=True)
        private = local / 'a.local.env'
        private.touch()
        added = self.base / 'added % file'
        added.touch()
        reply = subprocess.CompletedProcess([], 0, f'identityfile none\nidentityfile {extra}\n')
        policy = self.base / 'policy.json'
        policy.write_text(json.dumps(dict(masked_paths=['~/.config/example-app/*.local.env'],
                                          masked_ssh_identities_of=['some-root-host'])))
        env = dict(HOME=str(self.base), CODEX_TASK_POLICY=str(policy), CODEX_TASK_MASK_ADD=json.dumps([str(added)]),
                   CODEX_TASK_MASK_REMOVE=json.dumps([str(private)]))
        with patch.dict(os.environ, env), patch('task_resources.subprocess.run', return_value=reply):
            self.assertEqual(mask_paths(), sorted(map(str, (extra, added))))
            os.environ['CODEX_TASK_MASK_REMOVE'] = '[]'
            self.assertIn(str(private), mask_paths())
            os.environ['CODEX_TASK_MASK_ADD'] = '"relative"'
            with self.assertRaises(ValueError):
                mask_paths()

    def test_cpu_delegation_controls_policy(self):
        (self.base / 'cgroup.controllers').write_text('cpu memory pids')
        cpus = [3, 4]
        self.assertEqual(
            cpu_properties(self.base, 650, cpus), ('quota-weight', ['CPUQuota=650%', 'CPUWeight=20'])
        )
        (self.base / 'cgroup.controllers').write_text('memory pids')
        for parent in (self.base, None):
            self.assertEqual(cpu_properties(parent, 650, cpus), ('affinity', ['CPUAffinity=3 4']))

    def test_observed_quota_weight_and_unavailable_child_controller(self):
        membership = self.base / 'membership'
        membership.write_text('0::/example.service')
        meta = dict(mode='systemd', unit=self.unit.name, cpu_policy='quota-weight', fallback_affinity=[2])
        (self.unit / 'cpu.max').write_text('650000 100000')
        (self.unit / 'cpu.weight').write_text('20')
        with patch('task_resources.CGROUP_ROOT', self.base), patch(
            'task_resources.shutil.which', return_value=None
        ), patch('task_resources.os.sched_setaffinity', create=True) as bind, patch(
            'task_resources.os.sched_getaffinity', return_value={2}, create=True
        ):
            observe(meta, membership)
            self.assertEqual(meta['cpu_policy'], 'quota-weight')
            self.assertEqual(meta['cpu_weight'], '20')
            bind.assert_not_called()
            (self.unit / 'cpu.max').unlink()
            observe(meta, membership)
            self.assertEqual(meta['cpu_policy'], 'affinity')
            bind.assert_called_once_with(0, [2])

    def test_observe_fallback_without_cgroup_or_affinity(self):
        missing_cgroup = self.base / 'no-such-cgroup'
        meta = dict(
            mode='fallback',
            nice_requested=0,
            cpu_policy='none',
            affinity_requested=None,
            path_mask=dict(status='degraded', requested=[], effective=[], detail='user manager unavailable'),
        )
        with patch('task_resources.os.setpriority') as setprio, patch(
            'task_resources.os.getpriority', return_value=5
        ):
            observe(meta, missing_cgroup)
        setprio.assert_called_once_with(os.PRIO_PROCESS, 0, 5)
        self.assertEqual(meta['nice'], 5)
        self.assertNotIn('cgroup', meta)

    def test_process_state_and_cmdline_live_zombie_and_dead(self):
        state, ticks = process_state(os.getpid())
        self.assertNotIn(state, (b'Z', b'X'))
        self.assertIsInstance(ticks, int)
        argv = process_cmdline(os.getpid())
        self.assertTrue(argv)
        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        self.addCleanup(child.wait, timeout=5)
        wait_until_zombie(child.pid)
        zstate, _ = process_state(child.pid)
        self.assertEqual(zstate, b'Z')
        child.wait(timeout=5)
        with self.assertRaises((FileNotFoundError, ProcessLookupError)):
            process_state(child.pid)

    def test_darwin_temp_location_and_codex_binary_discovery(self):
        import codex_task
        from task_shell import location

        with patch('task_shell.sys.platform', 'darwin'):
            self.assertEqual(location('/private/tmp/a', '/work'), 'temp')
            self.assertEqual(location('/private/var/tmp/a', '/work'), 'temp')
        with patch('task_shell.sys.platform', 'linux'):
            self.assertEqual(location('/private/tmp/a', '/work'), 'local-other')

        fake_bin = self.base / 'bin'
        fake_bin.mkdir()
        codex_path = fake_bin / 'codex'
        codex_path.write_text('#!/bin/sh\nexit 0\n')
        codex_path.chmod(0o755)
        with patch.dict(os.environ, {'HOME': str(self.base), 'PATH': str(fake_bin)}, clear=True):
            self.assertEqual(codex_task._default_codex(), str(codex_path))
        with patch.dict(os.environ, {'HOME': str(self.base), 'PATH': str(fake_bin), 'CODEX_TASK_BINARY': '/custom/codex'}, clear=True):
            self.assertEqual(codex_task._default_codex(), '/custom/codex')

    def test_per_unit_usage_and_missing_fields(self):
        for name, value in [('memory.peak', '1000'), ('pids.peak', '42'), ('cpu.stat', 'usage_usec 2750000')]:
            (self.unit / name).write_text(value)
        meta = dict(mode='systemd', unit=self.unit.name, cgroup='/example.service', start_monotonic=10)
        with patch('task_resources.CGROUP_ROOT', self.base), patch(
            'task_resources.time.monotonic', return_value=15
        ):
            result = usage(meta)
            self.assertEqual(result['cpu_seconds'], 2.75)
            self.assertEqual(result['average_cores'], 0.55)
            self.assertIsNone(result['swap_peak_bytes'])
            self.assertEqual(result['memory_peak_bytes'], 1000)
            self.assertEqual(result['pids_peak'], 42)
            self.assertEqual(usage(dict(meta, mode='fallback')), {})
            self.assertEqual(usage(dict(meta, cgroup='/shared.slice')), {})

    def test_memory_thresholds_and_counter_deltas(self):
        (self.unit / 'memory.max').write_text('100')
        (self.unit / 'memory.events').write_text('high 0\nmax 0')
        monitor = MemoryPressure(self.unit)

        def sample(current, peak):
            (self.unit / 'memory.current').write_text(str(current))
            (self.unit / 'memory.peak').write_text(str(peak))
            return monitor.sample()

        self.assertEqual(sample(79, 79), [])
        self.assertEqual(sample(77, 80), ['threshold=80% current_bytes=77 peak_bytes=80 limit_bytes=100'])
        self.assertEqual(sample(81, 85), [])
        (self.unit / 'memory.events').write_text('high 1\nmax 2')
        results = sample(90, 99)
        self.assertEqual(
            [x.split(' current')[0] for x in results],
            ['threshold=90%', 'memory.events.high=1 (+1)', 'memory.events.max=2 (+2)'],
        )
        self.assertFalse(sample(89, 99))
        (self.unit / 'memory.events').write_text('high 4\nmax 2')
        self.assertIn('high=4 (+3)', sample(79, 99)[0])
