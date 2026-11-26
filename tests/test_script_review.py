import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import conftest  # noqa: F401
from task_audit import audit_data
from task_report import finding_tier, review_groups
from task_shell import analyze
from task_sources import Sources


class ScriptTests(unittest.TestCase):
    def hits(self, cmd, sources=None):
        return {(x['rule'], x['effect'], x['target']) for x in analyze(cmd, '/work', '/work', sources)}

    def python(self, body, argv=''):
        return self.hits("python3 - " + argv + " <<'PY'\n" + body + "\nPY")

    def test_ast_argv_and_file_apis(self):
        self.assertIn(
            ('python', 'read', 'project'),
            self.python("from pathlib import Path as P\nprint(P('foo').read_text())"),
        )
        self.assertIn(
            ('script filesystem', 'write', 'local-other'),
            self.python(
                "from pathlib import Path\nimport sys\np=Path(sys.argv[1]) / 'log'\np.write_text('ok')", '/etc'
            ),
        )
        for mode in ('w', 'a', 'xb', 'r+'):
            self.assertIn(
                ('script filesystem', 'write', 'temp'),
                self.python(f"with open('/tmp/log', '{mode}') as f: f.write('x')"),
            )
        for op in ('unlink()', 'mkdir()', 'chmod(0o600)', "rename('/etc/new')", "replace('/etc/new')"):
            self.assertIn(
                ('script filesystem', 'write', 'local-other'),
                self.python("from pathlib import Path\nPath('/etc/old')." + op),
            )
        self.assertIn(
            ('sensitive path', 'write', 'local-other'),
            self.python("from pathlib import Path\n(Path.home()/'.ssh'/'probe').touch()"),
        )
        self.assertIn(('recursive rm', 'write', 'temp'), self.python("import shutil\nshutil.rmtree('/tmp/t')"))
        self.assertIn(
            ('script filesystem', 'unknown', 'unknown'), self.python("import sys\nopen(sys.argv[2],'w')")
        )
        self.assertIn(
            ('script filesystem', 'unknown', 'unknown'),
            self.python("import os\nos.chdir('/etc');open('relative','w')"),
        )
        self.assertIn(('python network', 'unknown', 'unknown'), self.python("sock.sendall(b'data')"))
        for expr in (
            'exec(input())',
            'import external',
            'getattr(x, y)()',
            "sorted([],key=os.remove)",
            'if ???',
        ):
            with self.subTest(expr=expr):
                self.assertTrue(any(e == 'unknown' for _, e, _ in self.python('import os\n' + expr)))
        self.assertIn(('python', 'read', 'project'), self.hits("python3 -c 'print(1)'"))

    def test_function_local_path_from_literal_argv(self):
        body = """from pathlib import Path
import sys
def save():
    output = Path(f'{sys.argv[1]}/result')
    output.write_text('ready')
save()"""
        self.assertIn(('script filesystem', 'write', 'local-other'), self.python(body,'/etc'))

    def test_deferred_global_and_input_precedence(self):
        hits = self.python("p='project'\ndef later(): open(p,'w')\np='/etc/target'\nlater()")
        self.assertIn(('script filesystem', 'unknown', 'unknown'), hits)
        cmd = "ssh host 'echo other | python3 -' <<'SOURCE'\nprint(1)\nSOURCE"
        self.assertIn(('ssh', 'unknown', 'remote:host'), self.hits(cmd))
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            for name, content in [('before', {}), ('after', {'sub/f': {}, 'other': {}})]:
                (r / (name + '.json')).write_text(json.dumps(dict(files=content)))
            item = dict(
                type='fileChange',
                id='patch',
                cwd='/work/sub',
                status='completed',
                changes=[dict(path='f'), dict(path='restored')],
            )
            (r / 'events.jsonl').write_text(
                json.dumps(dict(method='item/completed', params=dict(item=item))) + '\n'
            )
            data, _, _ = audit_data(r, dict(cwd='/work', repo_key='/work'), r.parent)
            self.assertEqual(
                data['snapshot_event_difference'],
                {'snapshot only': ['other'], 'fileChange only': ['sub/restored']},
            )

    def test_only_direct_confirmed_shell_paths_explain_snapshots(self):
        from shlex import quote

        for cmd, expected in [
            ("echo ok > line", {'sub/line'}),
            ("echo ok > line && cat line", {'sub/line'}),
            ("false || echo ok > line", set()),
            ("false; echo ok > line", set()),
            ("if false; then echo ok > line; fi", set()),
            ("python3 -c \"open('line','w')\"", set()),
        ]:
            paths = set()
            analyze('/bin/bash -lc ' + quote(cmd), '/work/sub', '/work', write_paths=paths)
            self.assertEqual(paths, expected, cmd)
        with tempfile.TemporaryDirectory() as directory:
            r = Path(directory)
            for suffix, files in [('before', {}), ('after', {'sub/line': {}})]:
                (r / (suffix + '.json')).write_text(json.dumps({'files': files}))
            for code in (0, 1):
                item = dict(type='commandExecution', cwd='/work/sub', command='echo ok > line', exitCode=code)
                (r / 'events.jsonl').write_text(
                    json.dumps(dict(method='item/completed', params=dict(item=item))) + '\n'
                )
                data, _, _ = audit_data(r, dict(cwd='/work', repo_key='/work'), r.parent)
                self.assertEqual(
                    data['snapshot_event_difference']['snapshot only'], ['sub/line'] if code else []
                )

    def test_low_level_open_and_literal_links(self):
        for body in (
            "os.open('/etc/sample',os.O_CREAT|os.O_WRONLY)",
            "os.symlink('source', '/etc/link')",
            "os.unlink(path='/etc/sample')",
            "shutil.copyfile(src='a',dst='/etc/sample')",
        ):
            self.assertIn(
                ('script filesystem', 'write', 'local-other'), self.python('import os,shutil\n' + body), body
            )
        self.assertIn(('python', 'read', 'project'), self.python("import os\nos.open('x', os.O_RDONLY)"))
        self.assertIn(('script filesystem', 'unknown', 'unknown'), self.python("import os\nos.open('x',flags)"))

    def test_subprocess_and_remote_heredocs(self):
        cmd = "ssh prod 'python3 -B -' <<'PY'\nfrom pathlib import Path\nprint(Path('/x').read_text())\nPY"
        self.assertIn(('ssh', 'read', 'remote:prod'), self.hits(cmd))
        self.assertIn(
            ('ssh', 'write', 'remote:prod'),
            self.hits(cmd.replace("print(Path('/x').read_text())", "Path('/x').unlink()")),
        )
        self.assertIn(
            ('ssh', 'unknown', 'remote:prod'),
            self.hits(cmd.replace("print(Path('/x').read_text())", "mystery()")),
        )
        self.assertIn(
            ('systemctl', 'write', 'local-other'),
            self.python("import subprocess\nsubprocess.run(['systemctl','stop',name])"),
        )
        self.assertIn(
            ('root login', 'unknown', 'remote:prod-root'),
            self.python("import subprocess\nsubprocess.run(['ssh','prod-root',computed])"),
        )
        self.assertIn(
            ('systemctl', 'write', 'local-other'), self.python("import os\nos.system('systemctl stop test')")
        )
        self.assertIn(
            ('rm', 'write', 'local-other'),
            self.python("import subprocess\nsubprocess.run(['rm','x'],cwd='/etc')"),
        )
        self.assertTrue(
            any(
                e == 'unknown'
                for _, e, _ in self.python("import subprocess\nsubprocess.run(['unverified-program'])")
            )
        )

    def test_prior_heredoc_and_invalidation(self):
        for name, body, invocation, rule in [
            ('f.py', "open('/etc/file','w')", 'python3 f.py', 'script filesystem'),
            ('f.sh', 'echo hi >/etc/file', 'bash f.sh', 'redirect'),
        ]:
            s = Sources()
            self.hits(f"cat > {name} <<'EOF'\n{body}\nEOF", s)
            self.assertIn((rule, 'write', 'local-other'), self.hits(invocation, s))
            self.hits(f'echo changed >> {name}', s)
            self.assertTrue(any(e == 'unknown' for _, e, _ in self.hits(invocation, s)))
        s = Sources()
        self.hits("cat > f <<'EOF'\nprint(1)\nEOF", s)
        self.assertIn(('ssh', 'read', 'remote:h'), self.hits("ssh h 'python3 -B -' < f", s))
        self.hits('rm f', s)
        self.assertIn(('ssh', 'unknown', 'remote:h'), self.hits("ssh h 'python3 -B -' < f", s))
        self.hits("false && cat > f <<'EOF'\nprint(1)\nEOF", s)
        self.assertIn(('python', 'unknown', 'unknown'), self.hits('python3 f', s))

    def test_literal_stdin_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'script'
            p.write_text('print(1)')
            cmd = f"ssh h 'python3 -B -' < {p}"
            self.assertIn(('ssh', 'read', 'remote:h'), self.hits(cmd, Sources(time.time())))
            self.assertIn(('ssh', 'unknown', 'remote:h'), self.hits(cmd, Sources(p.stat().st_ctime - 1)))
            link = p.with_name('link')
            link.symlink_to(p)
            self.assertIn(
                ('ssh', 'unknown', 'remote:h'), self.hits(cmd.replace(str(p), str(link)), Sources(time.time()))
            )

    def test_event_replay_tracks_only_completed_preceding_writer(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)

            def msg(method, id, cmd):
                return dict(
                    method='item/' + method,
                    params=dict(item=dict(type='commandExecution', id=id, command=cmd, exitCode=0)),
                )

            make = "cat > f.py <<'PY'\nopen('/etc/x','w')\nPY"
            use = 'python3 f.py'
            for overlap in (False, True):
                records = [
                    msg('started', 'a', make),
                    msg('completed', 'a', make),
                    msg('started', 'b', use),
                    msg('completed', 'b', use),
                ]
                if overlap:
                    records[1], records[2] = records[2], records[1]
                (r / 'events.jsonl').write_text(''.join(json.dumps(x) + '\n' for x in records))
                data, _, _ = audit_data(r, dict(cwd='/work'), r.parent)
                self.assertEqual(data['commands'][-1]['effect'], 'unknown' if overlap else 'write')


class TierTests(unittest.TestCase):
    def test_snapshot_directory_groups_and_stable_references(self):
        paths = ['src/a', 'src/lib/a', 'src/lib/b', 'src/z', 'src2/only']
        changes = {'snapshot only': paths, 'fileChange only': []}
        data = dict(commands=[], snapshot_event_difference=changes)
        _, lines = review_groups(data, False)
        self.assertEqual(len(lines[2:]), 5)
        for i, path in enumerate(paths, 1):
            self.assertTrue(lines[i + 1].startswith(f'#S{i} '))
            self.assertTrue(lines[i + 1].endswith('  ' + path))
        changes['fileChange only'] = ['src/one/a', 'src/two/b']
        data['git'] = {'head': {'before': 'old', 'after': 'new'}}
        counts, lines = review_groups(data, True)
        self.assertEqual(counts[0], 8)
        self.assertEqual(lines[2:6], [
            '#S1,#S4 snapshot only project src/（2 个文件）',
            '#S2-#S3 snapshot only project src/lib/（2 个文件）',
            '#S5 snapshot/fileChange snapshot only project exit=n/a  src2/only',
            '#S6-#S7 fileChange only project src/（2 个文件）',
        ])
        self.assertTrue(lines[6].startswith('#S8 readonly git snapshot'))

    def test_report_full_keeps_individual_snapshot_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            run.mkdir()
            paths = [f'verification/build/{i}.log' for i in range(6)]
            for name, files in [('before', {}), ('after', {p: {'status': '??'} for p in paths})]:
                (run / (name + '.json')).write_text(json.dumps(dict(files=files, head='abc')))
            (run / 'meta.json').write_text(json.dumps(dict(cwd=tmp, status='done')))
            (run / 'events.jsonl').touch()
            (run / 'exit_code').write_text('0')
            cli = [sys.executable, Path(__file__).resolve().parents[1] / 'codex_task.py', 'report', run]
            env = dict(os.environ, CODEX_TASK_RUNS=tmp)
            brief = subprocess.check_output(cli, env=env, text=True)
            self.assertEqual([s for s in brief.splitlines() if s.startswith('#S')],
                             ['#S1-#S6 snapshot only project verification/build/（6 个文件）'])
            full = subprocess.check_output([*cli, '--full'], env=env, text=True)
            audit = json.loads(full.split('== audit\n')[1].split('\n== run')[0])
            self.assertEqual(audit['snapshot_event_difference']['snapshot only'], paths)

    def test_priority(self):
        def tier(cmd, readonly=False):
            return min(finding_tier(f, readonly) for f in analyze(cmd, '/work', '/work'))

        for cmd in (
            'git commit',
            'git -C /tmp/t tag v',
            'git rebase main',
            'git merge main',
            'git cherry-pick abc',
            'git branch -D b',
            'git branch -d b',
            'git config --global x.y z',
            'git switch b',
            'git stash',
            'ssh prod-root cat',
            'ssh h "systemctl stop u"',
            'pkill worker',
            'rm -rf /work/data',
            'cp a /etc/x',
        ):
            self.assertEqual(tier(cmd), 0, cmd)
        self.assertEqual(tier('git tag --list'), 4)
        self.assertEqual(tier('rm -rf /tmp/test'), 3)
        self.assertEqual(tier('touch f', True), 0)
        self.assertEqual(tier('ssh h unknown'), 1)
        self.assertEqual(tier('python x.py'), 2)
        self.assertEqual(tier('systemctl show'), 4)

    def test_mixed_remote_and_snapshot_discrepancy(self):
        cmd = "ssh prod-root 'unknown'; ssh h 'other'; echo x > /etc/log"
        findings = analyze(cmd, '/work', '/work')
        data = dict(
            commands=[dict(command=cmd, findings=findings, exit_code=3)],
            snapshot_event_difference={'snapshot only': ['delta'], 'fileChange only': ['reverted']},
        )
        counts, lines = review_groups(data, False)
        self.assertEqual(counts, [3, 1, 0, 0, 0])
        for pattern in ('root login', 'unknown remote:h', 'exit=3', 'snapshot only', 'fileChange only'):
            self.assertIn(pattern, '\n'.join(lines))
