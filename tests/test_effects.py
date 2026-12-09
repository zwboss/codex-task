import json
import os
import tempfile
import unittest
from pathlib import Path

import conftest  # noqa: F401
from task_audit import audit_data
from task_resources import worker_environment
from task_report import summary
from task_shell import analyze


class EffectTests(unittest.TestCase):
    def hits(self, cmd):
        findings = analyze(cmd, '/work/sub', '/work')
        for f in findings:
            self.assertEqual(f['possible_write'], f['effect'] != 'read')
        return {(f['rule'], f['effect'], f['target']) for f in findings}

    def test_service_and_process_operations(self):
        for verb in (
            'show',
            'status',
            'is-active',
            'is-system-running',
            'show-environment',
            'list-units',
            'cat',
            'is-enabled',
        ):
            self.assertEqual(
                self.hits(f'systemctl --user --no-pager {verb} x | cat'), {('systemctl', 'read', 'local-other')}
            )
        for verb in ('start', 'stop', 'restart', 'disable', 'enable', 'daemon-reload', 'mask', 'kill'):
            self.assertIn(
                ('systemctl', 'write', 'local-other'), self.hits(f'sudo -u worker systemctl --user {verb}')
            )
        self.assertIn(('systemctl', 'unknown', 'local-other'), self.hits('systemctl --user "$action"'))
        self.assertIn(('systemctl', 'read', 'remote:host'), self.hits('systemctl -H host show test'))
        for cmd in ('kill 35', 'pkill -TERM pat', 'crontab -r', 'crontab entries'):
            self.assertIn((cmd.split()[0], 'write', 'local-other'), self.hits(cmd))
        for cmd in ('kill -0 35', 'crontab -l', 'systemd-run --version'):
            self.assertIn((cmd.split()[0], 'read', 'local-other'), self.hits(cmd))
        self.assertIn(('systemd-run', 'write', 'local-other'), self.hits('systemd-run --user --wait true'))
        self.assertEqual(self.hits("printf '%s' 'pkill crontab systemctl stop'"), set())

    def test_ssh_effects_and_nested_hosts(self):
        for cmd in (
            "ssh -o BatchMode=yes -p 22 user@prod 'cat x; tail -2 y'",
            "ssh prod 'systemctl --user show foo | head'",
        ):
            self.assertIn(('ssh', 'read', 'remote:prod'), self.hits(cmd))
        cmd = "ssh prod \"ssh prod-root 'systemctl --user restart foo'\" > /tmp/test"
        self.assertEqual(
            self.hits(cmd),
            {
                ('root login', 'write', 'remote:prod-root'),
                ('systemctl', 'write', 'remote:prod-root'),
                ('ssh', 'write', 'remote:prod-root'),
                ('ssh', 'write', 'remote:prod'),
                ('redirect', 'write', 'temp'),
            },
        )
        for cmd in (
            'ssh prod',
            "ssh prod 'python3 probe.py'",
            "ssh prod 'find . -delete'",
            "ssh -o ProxyCommand=something prod cat",
            "ssh prod 'sh helper'",
            "ssh prod 'echo x | mystery'",
            "ssh prod 'date -s tomorrow'",
        ):
            self.assertIn(('ssh', 'unknown', 'remote:prod'), self.hits(cmd))
        self.assertIn(('root login', 'read', 'remote:prod-root'), self.hits('ssh prod-root cat'))
        self.assertEqual(self.hits('cat /tmp/bin/ssh; ps -C ssh; command -v ssh'), set())
        self.assertIn(('redirect', 'write', 'remote:h'), self.hits("ssh h 'bash -s' <<'S'\necho hi >/x\nS"))
        self.assertIn(('ssh', 'write', 'remote:h'), self.hits("ssh h 'while rm /x; do break; done'"))

    def test_remote_command_identity_and_shell_flags(self):
        for cmd in ("ssh h './cat x'", "ssh h 'sort -uo/tmp/file x'"):
            self.assertIn(('ssh', 'unknown', 'remote:h'), self.hits(cmd))
        self.assertIn(('rm', 'write', 'local-other'), self.hits("bash -c 'rm /etc/example' -n"))
        self.assertFalse(self.hits("bash -nc 'rm /etc/example'"))

    def test_copy_endpoints(self):
        for tool in ('scp', 'rsync'):
            self.assertEqual(
                self.hits(f'{tool} ./a prod-root:/tmp/'),
                {
                    (tool, 'read', 'project'),
                    (tool, 'write', 'remote:prod-root'),
                    ('root login', 'write', 'remote:prod-root'),
                },
            )
            self.assertEqual(
                self.hits(f'{tool} root@host:a /tmp/b'),
                {(tool, 'read', 'remote:host'), ('root login', 'read', 'remote:host'), (tool, 'write', 'temp')},
            )
        self.assertEqual(
            self.hits('rsync -a --dry-run /tmp/a /etc/'),
            {('rsync', 'read', 'temp'), ('rsync', 'read', 'local-other')},
        )
        self.assertIn(('rsync', 'write', 'remote:host'), self.hits('rsync --remove-source-files host:a /tmp/b'))
        self.assertIn(('scp', 'unknown', 'unknown'), self.hits('scp host:a "$DEST"'))
        self.assertEqual(self.hits("rg 'rsync local prod:x'"), set())

    def test_git_scopes(self):
        for cmd, rule, target in [
            ('git -C /tmp/fixture commit -m x', 'git commit', 'temp'),
            ('cd .. && git -C sub tag version', 'git tag', 'project'),
            ('git -C ../.. -C etc stash pop', 'git stash', 'local-other'),
            ('git --git-dir=/tmp/test.git reset HEAD', 'git reset', 'temp'),
            ('git config --global foo.bar value', 'git config', 'local-other'),
            ('git config --system --unset foo.bar', 'git config', 'local-other'),
        ]:
            self.assertIn((rule, 'write', target), self.hits(cmd))
        for cmd in (
            'git tag --list',
            'git stash list',
            'git config --global --list',
            'git config --global foo.bar',
            'git config get foo.bar',
        ):
            self.assertTrue(all(h[1] == 'read' for h in self.hits(cmd)), cmd)
        self.assertIn(('git commit', 'unknown', 'unknown'), self.hits('git -C "$repo" commit'))
        self.assertFalse(self.hits("echo 'git stash pop'; git -C 'git push' status"))

    def test_git_queries_and_mutations(self):
        reads = {
            'branch': ('', '--contains HEAD', '--no-contains=HEAD', '--contains', '--merged HEAD', '--no-merged',
                       '--list "topic*"', '-l -- "topic*"', '-avv -q --color=always --column=plain',
                       '-r -v --no-color --no-column --no-quiet', '--show-current',
                       '--format "%(refname)" --sort=refname --points-at HEAD', '--points-at=HEAD -- "topic*"'),
            'tag': ('', '-l "v*"', '--list --sort refname "v*"', '--contains HEAD "v*"',
                    '--points-at=HEAD', '-ln2 "v*"'),
            'remote': ('', '-v', '-vv', '-vv show -n origin', '--verbose show -n origin', 'show origin',
                       'get-url --all origin'),
            'stash': ('list', 'show -p stash@{0}'),
            'worktree': ('list --porcelain -z',),
            'config': ('--get remote.origin.url', '--get-all remote.origin.url', '--get-regexp "^remote\\."',
                       '--get-urlmatch http https://example.org/', '--list --show-origin --show-scope --name-only',
                       '-l', '-lz', '--show-origin --local user.name', '--get --type bool core.bare',
                       'get -f config --default Example user.name', 'list --local'),
        }
        for verb, args in reads.items():
            for arg in args:
                cmd = f'git {verb} {arg}'.rstrip()
                with self.subTest(cmd=cmd):
                    for command in (cmd, f"ssh host '{cmd}'"):
                        self.assertFalse(any(effect != 'read' for _, effect, _ in self.hits(command)), command)
        writes = {
            'branch': ('topic', '-- topic', '--format="%(refname)" topic', '--sort refname topic', '-l --no-list topic',
                       '-d topic', '-D topic', '-m topic renamed', '-M topic renamed', '-c topic copy',
                       '-C topic copy', '-f topic', '-qD topic', '--list -d topic',
                       '--set-upstream-to=origin/main topic', '-u origin/main topic', '--unset-upstream topic',
                       '--edit-description topic'),
            'tag': ('v1', '-- v1', '--sort refname v1', '-d v1', '-ld v1', '--list --force v1', '-am release v1'),
            'remote': ('add origin https://example.org/repo', 'set-url origin https://example.org/repo',
                       '-vv update', 'remove origin'),
            'stash': ('', 'pop', 'push -m example', 'show --output=patch.txt', 'list --output log.txt'),
            'worktree': ('add checkout', 'remove checkout', 'prune'),
            'config': ('user.name Example', '--unset user.name', 'set --append user.name Example', 'edit'),
        }
        for verb, args in writes.items():
            for arg in args:
                cmd = f'git {verb} {arg}'.rstrip()
                with self.subTest(cmd=cmd):
                    self.assertIn((f'git {verb}', 'write', 'project'), self.hits(cmd))
        self.assertIn(('git branch', 'unknown', 'project'), self.hits('git branch --unrecognized'))

    def test_git_config_unknown_options_and_incomplete_queries(self):
        for args in ('--unknown user.name', '--unknown --list', 'get --unknown user.name',
                     '--unknown --unset user.name', '--get', '--show-scope', '--list user.name',
                     '--get user.name value extra', '--list --get user.name'):
            with self.subTest(args=args):
                self.assertEqual(self.hits('git config ' + args), {('git config', 'unknown', 'project')})

    def test_git_stash_query_records_each_output_path(self):
        for verb in ('list', 'show'):
            with self.subTest(verb=verb):
                command = f'git stash {verb} --output first -- --output=/tmp/second --output third'
                findings = analyze(command, '/work/sub', '/work')
                self.assertEqual([(f['effect'], f['target'], f['detail']) for f in findings], [
                    ('write', 'project', '/work/sub/first'),
                    ('write', 'temp', '/tmp/second'),
                    ('write', 'project', '/work/sub/third'),
                ])

    def test_destinations_and_sensitive_paths(self):
        for cmd, rule in [
            ('echo x 2>>', 'redirect'),
            ('cat x | tee -a', 'tee'),
            ('cp x', 'cp'),
            ('install -m 600 x', 'install'),
            ('ln -s src', 'ln'),
            ('chmod 600', 'chmod'),
            ("sed -i.bak 's/a/b/'", 'sed'),
            ('rm --', 'rm'),
            ('mkdir -p', 'mkdir'),
            ('curl host -o', 'download output'),
        ]:
            for path, target in [('a', 'project'), ('/tmp/a', 'temp'), ('/etc/a', 'local-other')]:
                self.assertIn((rule, 'write', target), self.hits(cmd + ' ' + path))
            self.assertIn((rule, 'unknown', 'unknown'), self.hits(cmd + ' "$DEST"'))
        for directory in ('.claude', '.ssh', '.config'):
            self.assertIn(
                ('sensitive path', 'write', 'local-other'), self.hits('cat > "$HOME/' + directory + '/probe"')
            )
            self.assertEqual(self.hits('cat ~/secret/' + directory + '/probe'), set())
        self.assertFalse(self.hits("cat ~/.ssh/config; sed -n '2p' /etc/x; cmd >&2 2>/dev/null"))
        self.assertEqual(
            self.hits('cd /tmp; mv -t /work x y'), {('mv', 'write', 'temp'), ('mv', 'write', 'project')}
        )
        self.assertEqual(
            self.hits('p=relative; cd /etc && install -t "$p" x'), {('install', 'write', 'local-other')}
        )
        self.assertIn(('cp', 'unknown', 'unknown'), self.hits('cd "$DEST" && cp a b'))
        self.assertIn(('mkdir', 'write', 'local-other'), self.hits('mkdir /etc/a /tmp/b'))

    def test_sed_expressions_and_rg_arguments(self):
        reads = (
            "sed -n '1,50p' input.txt",
            "sed -n -e '10p' input.txt",
            "rg -n -g '*.py' -t py -e pattern --hidden --no-heading .",
            "rg --files --glob '*.py'",
            "rg --files --glob='*.py'",
            'rg -iSFnwlcq -A 2 -B3 -C4 pattern .',
            "rg --line-number --regexp pattern .",
            "rg -- pattern --pre=literal",
        )
        for cmd in reads:
            with self.subTest(cmd=cmd):
                self.assertFalse(any(effect != 'read' for _, effect, _ in self.hits(cmd)))
        writes = (
            "sed -n 'w /tmp/written' input.txt",
            "sed -n -e '2,8W /tmp/written' input.txt",
            "sed -n 's/a/b/w /tmp/written' input.txt",
        )
        for cmd in writes:
            with self.subTest(cmd=cmd):
                self.assertIn(('sed', 'write', 'temp'), self.hits(cmd))
        self.assertIn(('redirect', 'write', 'project'), self.hits('rg -n pattern > output.txt'))
        for cmd in (
            'sed -f script.sed input.txt',
            "sed -e 'e command' input.txt",
            "sed -e 's/a/b/e' input.txt",
            "sed 's/a/b/' input.txt",
            'rg --pre helper pattern .',
            'rg --pre=helper pattern .',
            "rg --pre-glob '*.gz' pattern .",
            'rg --hostname-bin helper pattern .',
            'rg --unknown-option helper pattern .',
            'rg "$FLAGS" pattern .',
            'ARG=--pre; rg "$ARG" helper pattern .',
            "ARG='-ew /tmp/written'; sed -n 1p \"$ARG\" input.txt",
            'env -S "rg -n pattern ."',
            '/usr/bin/env NAME=value sed -n 1p input.txt',
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(any(effect == 'unknown' for _, effect, _ in self.hits(cmd)))

    def test_redirect_fd_flags_and_quoted_literals(self):
        self.assertEqual(self.hits('cp a /etc/out 2>/dev/null'), {('cp', 'write', 'local-other')})
        self.assertFalse(self.hits('git show HEAD:a > /dev/stdout; ls 2> /dev/stderr'))
        self.assertIn(('redirect', 'write', 'project'), self.hits("echo x > '$HOME/x'"))
        self.assertEqual(self.hits('rm -- -name'), {('rm', 'write', 'project')})
        self.assertIn(('tar', 'unknown', 'unknown'), self.hits('tar cf'))
        self.assertIn(('HTTP write', 'write', 'unknown'), self.hits('curl --request=PATCH url'))

    def test_code_and_data(self):
        cmd = "cat > doc <<'EOF'\nssh prod-root 'rm -rf /tmp/t'\ngit commit\nEOF\nsystemctl show"
        self.assertEqual(self.hits(cmd), {('redirect', 'write', 'project'), ('systemctl', 'read', 'local-other')})
        self.assertIn(('shell substitution', 'unknown', 'unknown'), self.hits('cat <<E\n$(touch /etc/x)\nE'))
        self.assertEqual(self.hits("cd /tmp; bash -c 'git tag v1'"), {('git tag', 'write', 'temp')})
        self.assertIn(('tar extract', 'write', 'temp'), self.hits('tar xzf archive -C /tmp/out'))
        self.assertIn(('tar create', 'write', 'local-other'), self.hits('tar czf /etc/out source'))
        self.assertIn(('mktemp', 'write', 'project'), self.hits('mktemp -d build/run.XXXXXX'))
        self.assertFalse(self.hits('mktemp -u'))
        self.assertIn(('script filesystem', 'unknown', 'unknown'), self.hits("python3 -c 'p.write_text(s)'"))
        self.assertEqual(self.hits("python3 -c 'print(1)'"), {('python', 'read', 'project')})
        self.assertIn(
            ('apply_patch', 'write', 'local-other'),
            self.hits("apply_patch <<'PATCH'\n*** Begin Patch\n*** Move to: /etc/edit\n*** End Patch\nPATCH"),
        )

    def test_patch_move_and_legacy_multiline(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            m = dict(cwd='/work', repo_key='/work', readonly=True, git=False)
            item = dict(
                type='fileChange',
                id='p',
                status='completed',
                changes=[
                    dict(path='old', kind=dict(type='update', move_path='/tmp/out')),
                    dict(path=os.path.expanduser('~/.ssh/probe'), kind=dict(type='add')),
                ],
            )
            (run / 'events.jsonl').write_text(
                json.dumps(dict(method='item/completed', params=dict(item=item))) + '\n'
            )
            data, _, _ = audit_data(run, m, run.parent)
            self.assertEqual(
                {(f['rule'], f['target']) for f in data['commands'][0]['findings']},
                {('apply_patch', 'project'), ('apply_patch', 'temp'), ('apply_patch', 'local-other'), ('sensitive path', 'local-other')},
            )
            item['changes'] = [dict(path='/work/inside', kind='add')]
            (run / 'events.jsonl').write_text(
                json.dumps(dict(method='item/completed', params=dict(item=item))) + '\n'
            )
            self.assertEqual(audit_data(run, m, run.parent)[0]['commands'][0]['target'], 'project')
            (run / 'events.jsonl').unlink()
            (run / 'codex.log').write_text(
                "exec\n/bin/bash -lc 'pwd\ngit commit' in /tmp/repo\n succeeded in 3ms:\nrm /etc/fake-output\n"
            )
            data, _, _ = audit_data(run, m, run.parent)
            self.assertEqual(data['commands'][0]['rules'], ['git commit'])
            self.assertEqual(data['commands'][0]['target'], 'temp')
            self.assertEqual(data['commands'][0]['exit_code'], 0)
            self.assertEqual(len(data['commands']), 1)

    def test_compact_report_preserves_finding_refs_and_final(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            m = dict(cwd='/work', repo_key='/work', readonly=False, git=False)
            commands = ['ssh prod-root cat', 'systemctl --user show']
            commands += ['cp a /etc/f && chmod 600 /etc/f # ' + ('字' * 1500) for _ in range(20)]
            with (run / 'events.jsonl').open('w') as out:
                for cmd in commands:
                    item = dict(type='commandExecution', command=cmd, exitCode=3)
                    print(json.dumps(dict(method='item/completed', params=dict(item=item))), file=out)
            data, b, a = audit_data(run, m, run.parent)
            final = '答' * 2100
            (run / 'result.md').write_text(final)
            text = summary(data, m, b, a, 'done', '0', [], run)
            self.assertEqual(len(data['commands']), len(commands))
            self.assertLessEqual(len(text.encode()), 8192)
            self.assertIn('省略', text)
            self.assertIn('全文见 `result.md`', text)
            self.assertIn('root login read remote:prod-root', text)
            self.assertTrue(text.startswith('需关注 21 / 远端未判定 0 / 本地未判定 0 / 预期内写入 0 / 只读 1'))
            for field in ('status=done', 'exit_code=0', 'elapsed_seconds=', 'tokens(run/thread/last)=',
                          'readonly_violation=False', 'new_commits=unknown', 'head=unknown'):
                self.assertIn(field, text.splitlines()[1])
            for n in range(3, 23):
                self.assertIn(f'#{n} cp write local-other (/etc/f) | chmod write local-other (/etc/f；条件执行) exit=3 ',
                              text)

    def test_worker_allowlist(self):
        keep = (
            'PATH',
            'HOME',
            'CODEX_HOME',
            'HTTPS_PROXY',
            'no_proxy',
            'LANG',
            'LC_TIME',
            'DBUS_SESSION_BUS_ADDRESS',
            'CODEX_TASK_RUNS',
            'OPENAI_API_KEY',
        )
        deny = (
            'CLAUDECODE',
            'CLAUDE_CODE_SESSION_ID',
            'CLAUDE_PID',
            'CLAUDE_CODE_MESSAGING_TOKEN',
            'ANTHROPIC_API_KEY',
            'GITHUB_TOKEN',
            'CODEX_THREAD_ID',
            'LC_SESSION_TOKEN',
            'CALLER_TOKEN',
        )
        from task_resources import GIT_GUARD
        expected = dict.fromkeys(keep, 'value')
        expected['PATH'] = str(GIT_GUARD) + os.pathsep + 'value'  # git-guard comes first
        expected['CODEX_TASK_WORKER'] = '1'  # codex-task refuses to start/steer runs from inside a worker
        # shim settings from tests/house_policy.json
        expected.update(CODEX_TASK_PROTECTED_REPOS='', CODEX_TASK_BLOCKED_SSH='prod*', CODEX_TASK_BLOCK_CLAUDE='1')
        self.assertEqual(worker_environment(dict.fromkeys(keep + deny, 'value')), expected)
