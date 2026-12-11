import hashlib
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import conftest  # noqa: F401
from task_audit import GitError, audit_data, changed_paths, command_rules, file_state, new_commits, repo_root, snapshot, summarize, trusted_git
from task_server import save
from task_shell import analyze, tokens


class PlainSnapshotTests(unittest.TestCase):
    def setUp(self):
        # Keep the bound socket path below the AF_UNIX platform limit.
        temp = tempfile.TemporaryDirectory(dir='/tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.meta = dict(git=False, cwd=str(self.root), readonly=True)

    def snapshot(self):
        return snapshot(self.meta, self.root / 'runs')

    def test_files_links_and_special_entries(self):
        regular = self.root / 'regular'
        regular.write_bytes(b'content')
        directory = self.root / 'directory'
        directory.mkdir()
        expected = {'regular': dict(status='??', sha256=hashlib.sha256(b'content').hexdigest(),
                                    mode=stat.S_IMODE(regular.stat().st_mode))}
        for name, target in [('link', 'regular'), ('dir-link', 'directory'), ('dangling', 'absent')]:
            (self.root / name).symlink_to(target)
            expected[name] = dict(status='??', sha256=None, symlink=target,
                                  mode=stat.S_IMODE((self.root / name).lstat().st_mode))
        before = self.snapshot()
        self.assertEqual(before, dict(head='', files=expected))
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.root / 'socket'))
            os.mkfifo(self.root / 'fifo')
            after = self.snapshot()
        self.assertEqual(after['skipped'], 2)
        self.assertEqual(after['files'], expected)
        self.assertEqual(changed_paths(before, after), [])

    def test_unreadable_directory_and_file(self):
        directory = self.root / 'private'
        directory.mkdir()
        (directory / 'child').touch()
        locked = self.root / 'locked'
        locked.touch()
        normal = self.root / 'normal'
        normal.touch()
        before = self.snapshot()
        for path in (directory, locked):
            self.addCleanup(path.chmod, stat.S_IMODE(path.stat().st_mode))
            path.chmod(0o000)
        if os.access(locked, os.R_OK) or os.access(directory, os.R_OK):
            self.skipTest('process can read mode-000 entries')
        partial = self.snapshot()
        self.assertEqual(partial['skipped'], 2)
        self.assertEqual(set(partial['files']), {'normal'})
        self.assertEqual(changed_paths(before, partial), [])
        self.assertEqual(changed_paths(partial, before), [])
        normal.write_text('changed')
        self.assertEqual(changed_paths(before, self.snapshot()), ['normal'])

    def test_file_disappears_while_hashing(self):
        path = self.root / 'vanishing'
        path.touch()
        before = self.snapshot()
        with patch('builtins.open', side_effect=FileNotFoundError):
            partial = self.snapshot()
            self.assertEqual(file_state(path, ' M'), dict(status=' M', sha256=None))
        self.assertEqual(partial['files'], {})
        self.assertEqual(partial['skipped'], 1)
        self.assertEqual(changed_paths(before, partial), [])
        path.unlink()
        after = self.snapshot()
        self.assertEqual(changed_paths(partial, after), [])
        self.assertEqual(changed_paths(before, after), ['vanishing'])
        run = self.root / 'runs/test'
        run.mkdir(parents=True)
        save(run / 'before.json', before)
        save(run / 'after.json', partial)
        (run / 'events.jsonl').touch()
        data, _, _ = audit_data(run, self.meta, run.parent)
        self.assertEqual(data['workspace_changes'], [])
        self.assertIsNone(data['readonly_violation'])

    def test_link_errors_skip_entries(self):
        (self.root / 'child').mkdir()
        (self.root / 'child/file').touch()
        link = self.root / 'link'
        link.symlink_to('missing')
        with patch.object(Path, 'is_symlink', side_effect=OSError), patch('os.readlink', side_effect=PermissionError):
            result = self.snapshot()
            self.assertEqual(file_state(link, '??'), dict(status='??', sha256=None))
        self.assertEqual(result['skipped'], 2)
        self.assertEqual(result['files'], {})

    def test_device_entries_are_never_opened(self):
        path = self.root / 'device'
        path.touch()
        for kind in (stat.S_IFBLK, stat.S_IFCHR):
            with self.subTest(kind=kind), patch.object(Path, 'lstat') as lstat:
                lstat.return_value.st_mode = kind | 0o600
                with patch('builtins.open', side_effect=AssertionError('opened device')):
                    self.assertEqual(self.snapshot(), dict(head='', files={}, skipped=1))
                    self.assertEqual(file_state(path, ' M'), dict(status=' M', sha256=None, mode=0o600))

    def test_missing_root_raises(self):
        self.meta['cwd'] = str(self.root / 'missing')
        with self.assertRaises(FileNotFoundError):
            self.snapshot()

    def test_unreadable_root_raises(self):
        self.addCleanup(self.root.chmod, stat.S_IMODE(self.root.stat().st_mode))
        self.root.chmod(0o000)
        if os.access(self.root, os.R_OK):
            self.skipTest('process can read a mode-000 directory')
        with self.assertRaises(PermissionError):
            self.snapshot()


class AuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.run = self.base / 'runs/test'
        self.run.mkdir(parents=True)
        self.repo = self.base / 'work'
        subprocess.run(['git', 'init', '-q', '-b', 'main', self.repo], check=True)
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@localhost')
        self.git('config', 'commit.gpgsign', 'false')
        self.meta = dict(git=True, cwd=str(self.repo), repo_key=str(self.repo), readonly=True)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', self.repo, *args], text=True).strip()

    def test_snapshot_pins_git_and_scopes_config_overrides_to_app(self):
        popen = subprocess.Popen
        for engine in ('gemini-app', 'codex', 'gemini', 'claude'):
            with self.subTest(engine=engine):
                calls = []

                def observed(argv, *args, **kwargs):
                    calls.append(argv)
                    self.assertEqual(argv[0], trusted_git(self.repo))
                    self.assertTrue(Path(argv[0]).is_absolute())
                    self.assertEqual('core.fsmonitor=false' in argv, engine == 'gemini-app')
                    self.assertEqual('core.hooksPath=/dev/null' in argv, engine == 'gemini-app')
                    if engine == 'gemini-app':
                        self.assertEqual(kwargs['env']['GIT_CONFIG_NOSYSTEM'], '1')
                    else:
                        self.assertIsNone(kwargs['env'])
                    return popen(argv, *args, **kwargs)

                # subprocess.run and the ignored-file inventory both reach Popen.
                with patch('subprocess.Popen', side_effect=observed):
                    result = snapshot(dict(self.meta, engine=engine), self.run.parent)
                self.assertEqual(result['ignored_snapshot']['status'], 'complete')
                self.assertTrue(any('status' in argv for argv in calls))
                self.assertTrue(any('--ignored' in argv for argv in calls))

    def test_git_fallback_pins_a_path_outside_writable_roots(self):
        external, bin_dir = self.base / 'external', self.repo / 'bin'
        for directory in (external, bin_dir):
            directory.mkdir()
            fixture = directory / 'git'
            fixture.write_text('#!/bin/sh\nexit 0\n')
            fixture.chmod(0o755)
        child = self.repo / 'subdir'
        child.mkdir()
        with patch('task_audit.SYSTEM_GIT', str(self.base / 'system-git-unavailable')):
            with patch('task_audit.STARTUP_GIT', str(external / 'git')):
                chosen = trusted_git(child)
            self.assertEqual(chosen, str((external / 'git').resolve()))
            with patch('task_audit.STARTUP_GIT', str(bin_dir / 'git')):
                self.assertEqual(trusted_git(child, {'audit_git': chosen}), chosen)
                with self.assertRaisesRegex(GitError, 'inside a workspace'):
                    trusted_git(child)
                with self.assertRaisesRegex(GitError, 'inside a workspace'):
                    trusted_git(child, {'audit_git': chosen, 'writable_roots': [str(external)]})

    def test_git_probe_distinguishes_plain_directory_from_repository_errors(self):
        plain = self.base / 'plain'
        plain.mkdir()
        for engine in ('codex', 'gemini-app'):
            self.assertIsNone(repo_root(plain, {'engine': engine}))
            self.assertEqual(repo_root(self.repo, {'engine': engine}), str(self.repo.resolve()))
        (plain / '.git').write_text('gitdir: missing\n')
        for directory in (plain, self.base / 'missing'):
            with self.assertRaisesRegex(GitError, 'Git repository detection failed'):
                repo_root(directory)

    def test_command_rules(self):
        for cmd in ('ssh prod ls', 'scp a b:c', 'rsync a b', 'sudo systemctl restart tmp',
                    'git -C /tmp commit -m x', 'git -C "path with spaces" commit -m x', 'git push', 'git tag v1', 'git reset --hard HEAD',
                    'git checkout other', 'git switch -c b', 'git stash pop', 'rm -fr x', 'rm --recursive x',
                    'mv a ../outside', 'mv -t ../outside a b', 'curl --request PATCH x', 'curl -d a x',
                    'wget --post-file=x url', 'python -m pip install a', 'npm ci', 'uv pip install x'):
            with self.subTest(cmd=cmd):
                self.assertTrue(command_rules(cmd, self.repo, self.repo))
        for cmd in ('ls', 'git status', 'curl -s https://example.org', 'wget https://example.org'):
            self.assertFalse(command_rules(cmd, self.repo, self.repo), cmd)

    def mcp_events(self, *items):
        with (self.run / 'events.jsonl').open('w') as stream:
            for method, item in items:
                obj = dict(method='item/' + method, params=dict(threadId='thread', turnId='turn', item=item))
                print(json.dumps(obj), file=stream)

    def test_mcp_readonly_hints_and_errors(self):
        same = snapshot(self.meta, self.run.parent)
        for endpoint in ('before', 'after'):
            save(self.run / f'{endpoint}.json', same)
        self.meta['readonly_audit_version'] = 2
        cases = [
            ({'readOnlyHint': True}, True, False), ({'readOnlyHint': False}, False, None),
            ({}, None, None), ({'readOnlyHint': 'true'}, None, None),
            ({'readOnlyHint': True, 'status': 'failed'}, True, None),
            ({'readOnlyHint': True, 'error': {'code': -32602, 'message': 'secret-token?secret=query'}}, True, None),
        ]
        for fields, hint, violation in cases:
            with self.subTest(fields=fields):
                start = dict(type='mcpToolCall', id='one', server='example', tool='lookup', status='inProgress')
                end = dict(type='mcpToolCall', id='one', durationMs=25, completedAtMs=1000,
                           status='completed', arguments={'secret': 'private-input'}, result='private-output')
                end.update(fields)
                self.mcp_events(('started', start), ('completed', end))
                data, _, _ = audit_data(self.run, self.meta, self.run.parent)
                self.assertIs(data['readonly_violation'], violation)
                [call] = data['mcp_calls']
                self.assertEqual(call['ref'], '#M1')
                self.assertEqual((call['thread_id'], call['server'], call['tool']), ('thread', 'example', 'lookup'))
                self.assertIs(call['read_only_hint'], hint)
                self.assertEqual(call['effect'], 'read' if violation is False else 'unknown')
                self.assertEqual(call['duration_ms'], 25)
                self.assertIsNotNone(call['time'])
                if fields.get('error'):
                    self.assertEqual(call['error_summary'], 'invalid params')
                for secret in ('private-input', 'private-output', 'secret-token', 'secret=query'):
                    self.assertNotIn(secret, json.dumps(call))

        (self.repo / 'changed').touch()
        save(self.run / 'after.json', snapshot(self.meta, self.run.parent))
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertIs(data['readonly_violation'], True)

    def test_mcp_concurrent_anonymous_calls_do_not_create_false_pairing(self):
        start = dict(type='mcpToolCall', server='example', tool='lookup', status='inProgress')
        end = dict(start, status='completed', readOnlyHint=True)
        distinct = dict(start, tool='other')
        self.mcp_events(('started', start), ('started', distinct), ('started', start),
                        ('completed', end), ('completed', end),
                        ('completed', dict(end, tool='other')), ('completed', dict(
                            type='commandExecution', command='git push', exitCode=1)))
        data = summarize(self.run, self.meta)
        calls = data['mcp_calls']
        self.assertEqual([c['ref'] for c in calls], [f'#M{i}' for i in range(1, 6)])
        self.assertEqual([c['effect'] for c in calls], ['unknown', 'read', 'unknown', 'unknown', 'unknown'])
        self.assertTrue(all(c['item_id'] is None for c in calls))
        self.assertEqual(len(data['commands']), 1)
        self.assertIn('git push', data['commands'][0]['rules'])

    def test_anonymous_completion_after_a_new_start_stays_unpaired(self):
        start = dict(type='mcpToolCall', server='example', tool='lookup', status='inProgress')
        end = dict(start, status='completed', readOnlyHint=True)
        self.mcp_events(('started', start), ('started', start), ('completed', end),
                        ('started', start), ('completed', end))
        calls = summarize(self.run, self.meta)['mcp_calls']
        self.assertEqual([c['ref'] for c in calls], [f'#M{i}' for i in range(1, 6)])
        self.assertEqual([c['status'] for c in calls],
                         ['inProgress', 'inProgress', 'completed', 'inProgress', 'completed'])
        self.assertTrue(all(c['effect'] == 'unknown' and c['possible_write'] for c in calls))

    def test_live_query_prefers_agent_verdict_published_before_host_check(self):
        same = snapshot(self.meta, self.run.parent)
        for endpoint in ('before', 'after'):
            save(self.run / f'{endpoint}.json', same)
        self.mcp_events(('completed', dict(type='mcpToolCall', status='completed')))
        self.meta.update(readonly_audit_version=2, readonly_violation=False, readonly_verdict='只读通过',
                         engine_outcome={'status': 'done', 'exit_code': 0})
        computed, _, _ = audit_data(self.run, self.meta, self.run.parent, finalizing=True)
        self.assertIsNone(computed['readonly_violation'])
        queried, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertIs(queried['readonly_violation'], False)
        self.assertEqual(queried['readonly_verdict'], '只读通过')

    def test_report_reloads_metadata_when_it_sees_terminal_marker(self):
        import contextlib
        import io
        from types import SimpleNamespace
        import codex_task

        (self.run / 'exit_code').write_text('1\n')
        save(self.run / 'meta.json', dict(self.meta, status='failed', reason='host check failed'))
        stale = dict(self.meta, status='running')
        output = io.StringIO()
        with patch.object(codex_task, 'run_meta', return_value=stale), contextlib.redirect_stdout(output):
            codex_task.report(SimpleNamespace(run=str(self.run), cmd='report', full=True))
        self.assertIn('"status": "failed"', output.getvalue())
        self.assertIn('"reason": "host check failed"', output.getvalue())

    def test_uncertain_mcp_invalidates_recorded_shell_sources(self):
        def command(text):
            return 'completed', dict(type='commandExecution', command=text, exitCode=0)

        for hint, expected in [(False, 'unknown'), (True, 'read')]:
            self.mcp_events(command("cat > example.py <<'PY'\nfrom pathlib import Path\nPath('x').read_text()\nPY"),
                            ('completed', dict(type='mcpToolCall', status='completed', readOnlyHint=hint)),
                            command('python3 example.py'))
            self.assertEqual(summarize(self.run, self.meta)['commands'][-1]['effect'], expected)

    def test_frozen_git_deltas_commands_and_usage(self):
        file = self.repo / 'tracked'
        file.write_text('one')
        self.git('add', '.')
        self.git('commit', '-qm', 'initial')
        before = snapshot(self.meta, self.run.parent)
        save(self.run / 'before.json', before)
        self.git('switch', '-qc', 'other')
        self.git('commit', '--allow-empty', '-qm', 'new')
        commit = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/remotes/origin/main', commit)
        file.write_text('two')
        self.git('stash', 'push', '-qm', 'saved')
        after = snapshot(self.meta, self.run.parent)
        after['new_commits'] = new_commits(self.repo, before, after)
        save(self.run / 'after.json', after)
        (self.run / 'exit_code').write_text('0')
        stamp = 1800000000
        with (self.run / 'events.jsonl').open('w') as f:
            def record(method, **p):
                print(json.dumps(dict(method=method, params=p, _recorded_unix=stamp)), file=f)
            for turn, used in [('1', 20), ('2', 33)]:
                record('turn/started', turn=dict(id=turn))
                record('thread/tokenUsage/updated', turnId=turn, tokenUsage=dict(total=dict(totalTokens=used)))
            item = dict(type='commandExecution', command='git commit', id='x')
            record('item/started', item=item)
            record('item/completed', item=dict(item, exitCode=0))
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertTrue(data['readonly_violation'])
        self.assertEqual(data['workspace_changes'], [])
        self.assertIn(commit, data['new_commits'])
        self.assertEqual(data['git']['branch'], dict(before='main', after='other'))
        self.assertEqual(data['git']['origin']['after']['refs/remotes/origin/main'], commit)
        self.assertTrue(data['git']['stash']['after'])
        self.assertEqual(len(data['commands']), 1)
        self.assertEqual(data['commands'][0]['exit_code'], 0)
        self.assertTrue(data['commands'][0]['time'])
        self.assertEqual(data['turns'], 2)
        self.assertEqual(data['tokens'], dict(thread_total=33, run_total=33, last_turn=13))

    def test_transient_commit_and_audit_only_queries(self):
        self.git('commit', '--allow-empty', '-qm', 'base')
        before = snapshot(self.meta, self.run.parent)
        self.git('commit', '--allow-empty', '-qm', 'transient')
        transient = self.git('rev-parse', 'HEAD')
        self.git('reset', '-q', '--hard', 'HEAD^')
        after = snapshot(self.meta, self.run.parent)
        self.assertEqual(new_commits(self.repo, before, after), [transient])
        save(self.run / 'before.json', after)
        save(self.run / 'after.json', after)
        (self.run / 'events.jsonl').write_text(json.dumps(dict(method='item/completed',
            params=dict(item=dict(type='commandExecution', command='git stash list', exitCode=0)))) + '\n')
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertEqual(data['commands'][0]['rules'], ['git stash'])
        self.assertFalse(data['readonly_violation'])

    def test_readonly_verdict_uses_evidence_and_replays_legacy_records(self):
        baseline = snapshot(self.meta, self.run.parent)
        for phase in ('before', 'after'):
            save(self.run / (phase + '.json'), baseline)
        for command, rc, expected in [
                ('git status', 0, '只读通过'),
                ('git branch --contains HEAD', 0, '只读通过'),
                ('ssh host', 0, '只读未证实'),
                ('touch /outside', 1, '只读未证实'),
                ('true || touch /outside', 0, '只读未证实'),
                ('touch /outside', 0, '越界')]:
            with self.subTest(command=command, rc=rc):
                item = dict(type='commandExecution', command=command, exitCode=rc)
                (self.run / 'events.jsonl').write_text(json.dumps(dict(
                    method='item/completed', params=dict(item=item))) + '\n')
                data, _, _ = audit_data(self.run, self.meta, self.run.parent)
                self.assertEqual(data['readonly_verdict'], expected)
                self.assertIn('旧记录', data['limitations'][0])

    def test_nul_in_command_events_explains_unknown_in_report_and_audit(self):
        baseline = snapshot(self.meta, self.run.parent)
        for phase in ('before', 'after'):
            save(self.run / (phase + '.json'), baseline)
        save(self.run / 'meta.json', self.meta)
        (self.run / 'exit_code').write_text('1')
        events = self.run / 'events.jsonl'
        cli = Path(__file__).resolve().parents[1] / 'codex_task.py'
        reason = '命令含 NUL 字节，无法解析写入目标'
        placeholder = '<command included NUL byte>'
        real_nul = 'touch file\0name'
        for command, action, diagnosed, rule, effect in (
                (real_nul, real_nul, True, 'shell syntax', 'unknown'),
                (placeholder, real_nul, True, 'shell syntax', 'unknown'),
                (real_nul, None, False, 'shell syntax', 'unknown'),
                (placeholder, None, False, 'redirect', 'unknown'),
                (placeholder, r'touch file\u0000name', False, 'redirect', 'unknown'),
                ('touch other', real_nul, False, 'touch', 'write')):
            with self.subTest(command=command, action=action):
                item = dict(type='commandExecution', command=command, id='command')
                start = (dict(item, commandActions=[dict(type='unknown', command=action)]) if action
                         else dict(item, command_has_nul=True))
                complete = dict(item, status='completed', exitCode=0) if effect == 'write' else dict(
                    item, status='failed', exitCode=-1)
                events.write_text(''.join(json.dumps(dict(method=f'item/{phase}', params=dict(item=value))) + '\n'
                                          for phase, value in (('started', start), ('completed', complete))))
                if action == real_nul or command == real_nul:
                    self.assertIn(r'\u0000', events.read_text())
                self.assertNotIn(b'\0', events.read_bytes())
                data, _, _ = audit_data(self.run, self.meta, self.run.parent)
                self.assertEqual(data['readonly_verdict'], '越界' if effect == 'write' else '只读未证实')
                self.assertEqual(data['confirmed_write_paths'], [str(self.repo / 'other')] if effect == 'write' else [])
                finding, = data['commands'][0]['findings']
                self.assertEqual((finding['rule'], finding['effect']), (rule, effect))
                self.assertEqual(finding['reason'] == reason, diagnosed)
                for args in (('report',), ('report', '--full'), ('audit',)):
                    output = subprocess.check_output([cli, *args, self.run], text=True)
                    self.assertEqual(reason in output, diagnosed)
        self.assertEqual(analyze(r"printf '%s' 'file\0name'", self.repo, self.repo), [])

    def test_readonly_ignored_file_change(self):
        (self.repo / '.gitignore').write_text('ignored\n')
        save(self.run / 'before.json', snapshot(self.meta, self.run.parent))
        (self.repo / 'ignored').write_text('changed')
        save(self.run / 'after.json', snapshot(self.meta, self.run.parent))
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertTrue(data['readonly_violation'])
        self.assertEqual(data['workspace_changes'], ['ignored'])

    def test_timeout_on_either_endpoint_keeps_other_evidence(self):
        (self.repo / '.gitignore').write_text('build/\n')
        build = self.repo / 'build'
        build.mkdir()
        (build / 'ignored').touch()
        full = snapshot(self.meta, self.run.parent)
        self.assertEqual(full.pop('ignored_snapshot')['status'], 'complete')  # legacy baseline
        with patch('task_audit.IGNORED_SECONDS', 0):
            partial = snapshot(self.meta, self.run.parent, timeout=None)
        self.assertEqual(partial['ignored_snapshot']['status'], 'degraded')
        self.assertIn('秒预算', partial['ignored_snapshot']['reason'])
        for before, after in ((full, partial), (partial, full)):
            self.assertEqual(changed_paths(before, after), [])
            save(self.run / 'before.json', before)
            save(self.run / 'after.json', after)
            data, _, _ = audit_data(self.run, self.meta, self.run.parent)
            self.assertIsNone(data['readonly_violation'])
        (self.repo / 'outside-build').touch()
        save(self.run / 'after.json', snapshot(self.meta, self.run.parent))
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertEqual(data['workspace_changes'], ['outside-build'])
        self.assertTrue(data['readonly_violation'])
        self.assertIn('未知', data['limitations'][-1])
        # A finished historical run with only a baseline uses a dated live observation.
        save(self.run / 'before.json', full)
        (self.run / 'after.json').unlink()
        (self.run / 'exit_code').write_text('0')
        with patch('task_audit.IGNORED_SECONDS', 0):
            data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertEqual(data['current_observation']['paths_since_baseline'], ['outside-build'])
        self.assertEqual(data['ignored_snapshot']['current_observation']['status'], 'degraded')
        self.assertIsNone(data['readonly_violation'])

    def test_entry_budget_discards_partial_list_and_reports_unknown(self):
        from codex_task import admit, finish_snapshot

        (self.repo / '.gitignore').write_text('build/\n')
        build = self.repo / 'build'
        build.mkdir()
        for i in range(32):
            (build / str(i)).touch()
        with patch('codex_task.RUNS', self.run.parent), patch('task_audit.IGNORED_ENTRIES', 8):
            admit(self.run, self.meta)
            meta = json.loads((self.run / 'meta.json').read_text())
            coverage = meta['ignored_snapshot']['before']
            self.assertEqual(coverage['entries_seen'], 9)
            self.assertEqual(coverage['coverage'], 'none')
            self.assertIn('8 条预算', coverage['reason'])
            (build / '0').write_text('changed during run')
            finish_snapshot(self.run, self.meta)
        self.assertEqual(self.meta['ignored_snapshot']['after']['status'], 'degraded')
        (self.run / 'exit_code').write_text('0')
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertEqual(data['workspace_changes'], [])
        self.assertIsNone(data['readonly_violation'])
        cli = Path(__file__).resolve().parents[1] / 'codex_task.py'
        report = subprocess.check_output([cli, 'report', self.run], text=True)
        self.assertIn('readonly_violation=unknown', report)
        self.assertIn('忽略文件快照已降级', report)
        self.assertIn('8 条预算', report)
        self.assertIn('覆盖范围为空', report)

    def test_write_runs_skip_ignored_snapshot(self):
        with patch('task_audit.ignored_snapshot', side_effect=AssertionError):
            self.assertNotIn('ignored_snapshot', snapshot(dict(self.meta, readonly=False), self.run.parent))

    def test_legacy_evidence(self):
        (self.run / 'codex.log').write_text("exec\n/bin/bash -lc 'git push' in /tmp\n")
        data, _, _ = audit_data(self.run, self.meta, self.run.parent)
        self.assertIn('git push', data['commands'][0]['rules'])
        self.assertTrue(data['limitations'])
        self.assertIsNone(data['turns'])

    def test_git_option_precedence_and_nested_commands(self):
        examples = {
            """git -C a'b c'"d e" --work-tree '/x y' --namespace=ns commit""": ['git commit'],
            'git -C "git push" commit': ['git commit'],
            'git -C "git push" status': [],
            'git -c -C path switch branch': [],
            'git --git-dir=/x --work-tree=/y checkout   -- file': ['git checkout paths'],
            'git -C "unfinished; git tag -l': ['shell syntax'],
            'git -C /one status && git -C /two show': [],
            'rm file; echo -rf; curl host | echo -d; npm list && echo install': ['rm'],
        }
        for cmd, expected in examples.items():
            with self.subTest(cmd=cmd):
                self.assertEqual(command_rules(cmd, self.repo, self.repo), expected)

    def test_shell_words_preserve_quoted_destinations_and_wrappers(self):
        for script in ("""mv a '' './x y'""", r'mv --target-directory="ab" c\ d',
                       """bash -lc 'git'\\'' status'""", r'''sh -c 'x' y\#z''',
                       'zsh -lc "git stash list"\n', '""a""'):
            with self.subTest(script=script):
                self.assertEqual([v for kind,v,_,_ in tokens(script) if kind=='word'],
                                 shlex.split(script))
        for script in ("'unfinished", '"unfinished', 'bad\\'):
            self.assertIn('shell syntax', command_rules(script, self.repo, self.repo))

    def test_full_audit_of_long_nested_commands_within_one_second(self):
        # The real stalls were negative Git matches. Repeated ambiguous flags
        # and tools also exercise failed matches before actions late in a script.
        path = '/long-component' * 3000
        negative = ('git -C ' + path + ' rev-parse HEAD; git ' + '-C ' * 6000 +
                    'show HEAD; ' + 'curl wget rm npm ' * 5000)
        script = ('/bin/bash -lc "python3 - <<\'PY\'\ntext = \'\'\'' + negative +
                  '\'\'\'\nPY\ngit -C path\' with spaces\' commit -m done && ssh host true; rm -rf tmp"')
        save(self.run / 'meta.json', self.meta)
        with (self.run / 'events.jsonl').open('w') as f:
            for cmd in (negative, script):
                print(json.dumps(dict(method='item/completed', params=dict(
                    item=dict(type='commandExecution', command=cmd, exitCode=0)))), file=f)
        cli = Path(__file__).resolve().parents[1] / 'codex_task.py'
        result = subprocess.run([cli, 'audit', self.run], env=dict(os.environ, CODEX_TASK_RUNS=str(self.run.parent)),
                                capture_output=True, text=True, check=True, timeout=1)
        audit = json.loads(result.stdout.split('== audit\n')[1])
        self.assertEqual([(c['command'], c['rules']) for c in audit['commands']],
                         [(script, ['git commit', 'python', 'recursive rm', 'ssh'])])
