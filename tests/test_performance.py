import ast
import contextlib
import io
import json
from pathlib import Path
try:
    from re import _parser as regex
except ImportError:  # Python 3.10
    import sre_parse as regex
import signal
import statistics
import tempfile
import time
import unittest

import conftest  # noqa: F401
import codex_task
from types import SimpleNamespace

import task_audit
import task_shell
import task_watch


def check_pattern(pattern):
    """Permit one repeated character class per pattern and prefix-free literal alternatives."""
    repeats = 0

    def visit(nodes):
        nonlocal repeats
        for op, value in nodes:
            if op == regex.MAX_REPEAT:
                repeats += 1
                term = value[-1]
                if repeats > 1 or len(term) != 1 or term[0][0] not in (regex.LITERAL, regex.IN):
                    raise AssertionError(f'complex repetition in {pattern}')
            elif op == regex.BRANCH:
                words = []
                for branch in value[1]:
                    if not branch or any(token != regex.LITERAL for token, _ in branch):
                        raise AssertionError(f'nonliteral or empty branch in {pattern}')
                    words.append(''.join(chr(c) for _, c in branch).casefold())
                if any(b.startswith(a) for i, a in enumerate(words) for j, b in enumerate(words) if i != j):
                    raise AssertionError(f'overlapping alternatives in {pattern}')
            elif op in (regex.SUBPATTERN, regex.ASSERT, regex.ASSERT_NOT):
                visit(value[-1])
            elif op not in (regex.LITERAL, regex.IN, regex.AT, regex.NOT_LITERAL):
                raise AssertionError(f'unsupported operation {op} in {pattern}')
    visit(regex.parse(pattern, 0))


@contextlib.contextmanager
def test_budget(seconds):
    def expired(*_):
        raise AssertionError(f'test input exceeded {seconds}s')
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class PerformanceTests(unittest.TestCase):
    def test_all_audit_patterns(self):
        import task_resources
        import task_cursor
        import task_python
        import task_sources
        modules = (task_audit, task_shell, task_python, task_sources, task_resources, task_cursor)
        source = ast.parse("\n".join(Path(module.__file__).read_text() for module in modules))
        for node in ast.walk(source):
            if isinstance(node, ast.ImportFrom):
                self.assertNotIn(node.module, ('re', 'regex'))
            if isinstance(node, ast.Import):
                for name in node.names:
                    self.assertFalse(name.name == 'regex' or (name.name == 're' and name.asname))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                self.assertNotEqual(node.func.attr, 'fullmatch')
                if isinstance(node.func.value, ast.Name) and node.func.value.id == 're':
                    self.assertIn(node.func.attr, ('search', 'compile', 'finditer'))
                    self.assertIsInstance(node.args[0], ast.Constant)
                    check_pattern(node.args[0].value)
        for bad in (r'(a+)+', r'(a|aa)*', r'(foo|foobar)', r'(\d+|[0-9]*)'):
            with self.assertRaises(AssertionError):
                check_pattern(bad)

    def test_resource_record_growth(self):
        from task_cursor import cursor_name
        from task_resources import counters
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            samples = []
            for size in (4096, 32768, 196608):
                (base / 'cpu.stat').write_text('system_usec 12\n' * (size // 15) + 'usage_usec 99\n')
                invalid_name = 'a' * size
                with test_budget(1):
                    start = time.perf_counter()
                    for _ in range(3):
                        self.assertEqual(counters(base, 'cpu.stat')['usage_usec'], 99)
                        with self.assertRaises(ValueError):
                            cursor_name(invalid_name)
                    samples.append(time.perf_counter() - start)
            self.assertLess(samples[-1], 90 * samples[0] + .015)

    def test_script_analysis_growth(self):
        from task_sources import Sources
        for mode in ('ast', 'remote heredoc', 'referenced script'):
            times = []
            for size in (4096, 32768, 196608):
                body = 'print(1)\n' * (size // 9)
                if mode == 'referenced script':
                    cmd = "cat > f <<'PY'\n" + 'print(1)\n' * 256 + 'PY\n' + 'python3 f;' * (size // 10)
                else:
                    cmd = ("ssh h 'python3 -'" if mode.startswith('remote') else 'python3 -') + " <<'PY'\n" + body + 'PY'
                with test_budget(2):
                    start = time.process_time()
                    results = task_shell.analyze(cmd, '/w', '/w', Sources())
                    times.append(time.process_time()-start)
                    self.assertTrue(results)
            for a,b,ratio in zip(times,times[1:],(8,6)):
                self.assertLess(b, 3*ratio*a+.03, (mode,times))

    def test_target_receipt_growth(self):
        samples = []
        for size in (4096, 32768, 196608):
            lines = ('Running as unit: run-test.scope\n[topic aabbddee] subject\n' * (size // 57))
            with test_budget(1):
                start = time.process_time()
                result = task_audit.target_receipts(lines)
                samples.append(time.process_time() - start)
                self.assertEqual(result['units'], ['run-test.scope'])
                self.assertEqual(result['branches'], ['topic'])
        self.assertLess(samples[-1], 100 * samples[0] + .015)

    def test_rule_scaling(self):
        cases = [
            ('git -C ', '/path', ' rev-parse HEAD', []),
            ('git ', '-C ', 'status', []),
            ('git ', '-C /tmp ', 'checkout -- file', ['git checkout paths']),
            ('curl ', '--request=GET ', '-XPUT', ['HTTP write']),
            ('rm ', '-abc ', '-fr', ['recursive rm']),
            ('pip ', 'npm info ', 'install x', ['package install']),
            ('mv source ../', '"ab"cd', '', ['mv']),
            ('systemctl status ', 'unit.', 'service', ['systemctl']),
            ('systemctl --user stop ', 'u.service ', 'x.slice', ['systemctl']),
            ('systemd-run ', '--property IgnoreSIGPIPE=yes ', '--unit=foo true', ['systemd-run']),
        ]
        cases.extend([
            ("cat > /tmp/x <<'EOF'\n", 'ssh prod; rm /x\n', 'EOF\n', ['redirect']),
            ('ssh prod "', 'cat x;', 'cat y"', ['ssh']),
            ('', 'sudo ', 'systemctl --user show', ['systemctl']),
            ('rsync ', 'src ', '/tmp/dest', ['rsync']),
            ('ssh ', '-oBatchMode=yes ', "h 'cat x'", ['ssh']),
            ('git config --global ', '--show-origin ', '--list', ['git config']),
            ('sed -i s/a/b/ ', '/tmp/dest ', '', ['sed']),
            ('chmod 600 ', '"ab"cd ', '', ['chmod']),
            ('', 'cd /tmp && ', 'tee file', ['tee']),
            ('', 'echo x >>/tmp/log;', 'kill -0 1', ['kill','redirect']),
            ("apply_patch <<'PATCH'\n", '*** Add File: /tmp/out\n', 'PATCH\n', ['apply_patch']),
        ])
        for name in ('ssh', 'scp', 'rsync'):
            cases.append(('', name + '-ignored ', name, []))
            cases.append((name+' ', '-q ', 'host read', [name] if name!='ssh' else ['remote program','ssh']))
        for action in ('commit', 'push', 'checkout', 'switch', 'tag', 'reset', 'stash'):
            cases.append(('git ', '--flag ', action, ['git ' + action]))
        for head, piece, tail, expected in cases:
            samples = []
            for size in (4096, 32768, 196608):
                command = head + piece * (size // len(piece)) + tail
                times = []
                for _ in range(3):
                    with self.subTest(action=expected, size=size), test_budget(1):
                        start = time.process_time()
                        rules = task_audit.command_rules(command, '.', '.')
                        times.append(time.process_time() - start)
                        self.assertEqual(rules, expected)
                samples.append(statistics.median(times))
            for small, large, ratio in zip(samples, samples[1:], (8, 6)):
                self.assertLess(large, 2 * ratio * small + .005, (expected, samples))

    def test_legacy_command_framing_scales(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'codex.log'
            samples = []
            for size in (4096, 32768, 196608):
                log.write_text("exec\n/bin/bash -lc 'cat <<EOF\n" + 'data\n'*size + "EOF\nrm /etc/x' in /tmp\n succeeded in 2ms:\n")
                with test_budget(1):
                    start = time.process_time()
                    [(cmd,cwd,code)] = task_audit.legacy_commands(log)
                    self.assertEqual((cwd,code),('/tmp',0))
                    self.assertIn('rm /etc/x',cmd)
                    samples.append(time.process_time()-start)
            for small,large,ratio in zip(samples,samples[1:],(8,6)):
                self.assertLess(large,2*ratio*small+.005,samples)

    def test_large_logs_complete_and_scale(self):
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp)
            meta = dict(session_id='thread', status='done', started_unix=1)
            (run / 'meta.json').write_text(json.dumps(meta))
            (run / 'exit_code').write_text('0')
            samples = []
            for n in (1000, 4000, 16000):
                with (run / 'events.jsonl').open('w') as f:
                    for i in range(n):
                        event = dict(method='turn/started', params=dict(threadId='thread', turn=dict(id=str(i))))
                        print(json.dumps(event), file=f)
                start = time.process_time()
                with test_budget(4):
                    self.assertEqual(task_audit.summarize(run, meta)['turns'], n)
                    with contextlib.redirect_stdout(io.StringIO()) as output:
                        self.assertEqual(task_watch.watch(run, from_start=True), 0)
                    self.assertEqual(len(output.getvalue().splitlines()), n + 1)
                    with contextlib.redirect_stdout(io.StringIO()) as progress:
                        codex_task.progress(SimpleNamespace(run=str(run), last=5))
                    self.assertEqual(json.loads(progress.getvalue())['last_event_type'], 'turn/started')
                samples.append(time.process_time() - start)
            for small, large in zip(samples, samples[1:]):
                self.assertLess(large, 7 * small + .01, samples)
