import base64
import hashlib
import json
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

import conftest  # noqa: F401
from task_policy import load
from task_shell import analyze


def encode(payload):
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')


class WrapperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.script = self.root / 'example wrapper.py'
        self.script.write_text('raise AssertionError("audit must never execute this script")\n')
        self.wrapper = dict(id='example', interpreter=sys.executable, script=str(self.script),
                            script_sha256=hashlib.sha256(self.script.read_bytes()).hexdigest(),
                            argv_prefix=['run', '--payload'], payload_encoding='base64url-json',
                            command_field='command', allowed_payload_keys=['command'])

    def invocation(self, payload, script=None):
        return shlex.join([sys.executable, str(script or self.script), 'run', '--payload', payload])

    def inspect(self, command, wrapper=None, **options):
        return analyze(command, self.root, self.root, trusted_command_wrappers=[wrapper or self.wrapper], **options)

    def assert_unknown(self, command, wrapper=None):
        findings = self.inspect(command, wrapper)
        self.assertTrue(any(f['rule'] == 'python' and f['effect'] == 'unknown' for f in findings), findings)

    def test_unwraps_read_and_write_commands_with_original_path_context(self):
        read = self.inspect('exec ' + self.invocation(encode({'command': 'cat example.txt'})))
        self.assertTrue(read)
        self.assertTrue(all(f['effect'] == 'read' for f in read), read)
        relative, full = set(), set()
        write = self.inspect(self.invocation(encode({'command': 'touch changed.txt'})),
                             write_paths=relative, confirmed_paths=full)
        self.assertTrue(any(f['effect'] == 'write' and f['target'] == 'project' for f in write), write)
        self.assertEqual(relative, {'changed.txt'})
        self.assertEqual(full, {str(self.root / 'changed.txt')})
        self.assertFalse((self.root / 'changed.txt').exists())

    def test_unwraps_one_system_shell_launcher(self):
        for shell, flag, use_exec in (('/bin/zsh', '-lc', True), ('/bin/bash', '-lc', True),
                                      ('/bin/sh', '-c', False), ('/bin/dash', '-c', True),
                                      ('/usr/bin/ksh', '-lc', True)):
            for payload_command in ('cat example.txt', 'touch changed.txt'):
                with self.subTest(shell=shell, flag=flag, payload_command=payload_command):
                    invocation = self.invocation(encode({'command': payload_command}))
                    if use_exec:
                        invocation = 'exec ' + invocation
                    command = shlex.join([shell, flag, invocation])
                    findings = self.inspect(command)
                    if payload_command.startswith('cat'):
                        self.assertTrue(findings)
                        self.assertTrue(all(f['effect'] == 'read' for f in findings), findings)
                    else:
                        self.assertTrue(any(f['effect'] == 'write' and f['target'] == 'project'
                                            for f in findings), findings)
        invocation = 'exec ' + self.invocation(encode({'command': 'ssh host touch /tmp/changed'}))
        findings = self.inspect(shlex.join(['/bin/zsh', '-lc', invocation]))
        self.assertTrue(any(f['effect'] == 'write' and f['target'] == 'remote:host' for f in findings), findings)

    def test_rejects_unsafe_or_nested_shell_launchers(self):
        invocation = 'exec ' + self.invocation(encode({'command': 'cat example.txt'}))
        launcher = shlex.join(['/bin/sh', '-c', invocation])
        commands = (
            launcher + ' >/dev/null',
            launcher + ' 2>/dev/null',
            launcher + ' && pwd',
            launcher + ' | cat',
            launcher + '; pwd',
            'FOO=bar ' + launcher,
            'env ' + launcher,
            launcher + ' extra',
            shlex.join(['/bin/sh', '-c', invocation + ' && pwd']),
            '/bin/sh -c "' + invocation + ' $EXTRA"',
            shlex.join(['/tmp/sh', '-c', invocation]),
            shlex.join(['/bin/sh', '-xc', invocation]),
            shlex.join(['/bin/sh', '-c', shlex.join(['/bin/sh', '-c', invocation])]),
            self.invocation(encode({'command': shlex.join(['/bin/sh', '-c', invocation])})),
        )
        for command in commands:
            with self.subTest(command=command):
                self.assert_unknown(command)

    def test_exec_options_leave_unverified_wrapper_evidence(self):
        invocation = self.invocation(encode({'command': 'cat example.txt'}))
        for options in ('-a custom', '-c', '-l', '--', '-cl', '-acustom'):
            command = f'exec {options} {invocation}'
            with self.subTest(options=options):
                for candidate in (command, shlex.join(['/bin/zsh', '-lc', command])):
                    findings = self.inspect(candidate)
                    self.assertTrue(any(f['rule'] == 'python' and f['effect'] == 'unknown'
                                        and f['reason'] == 'unverified wrapper invocation'
                                        for f in findings), findings)

    def test_env_launchers_remain_unverified(self):
        invocation = self.invocation(encode({'command': 'cat example.txt'}))
        commands = [
            prefix + ' ' + invocation
            for prefix in ('env', '/bin/env', '/usr/bin/env', '/usr/bin/env NAME=value',
                           '/bin/env -i', 'env --unset NAME')
        ]
        commands.extend(shlex.join([env, option, invocation])
                        for env in ('env', '/bin/env', '/usr/bin/env')
                        for option in ('-S', '--split-string'))
        for command in commands:
            for candidate in (command, shlex.join(['/bin/zsh', '-lc', command])):
                with self.subTest(command=candidate):
                    findings = self.inspect(candidate)
                    self.assertTrue(any(f['effect'] == 'unknown' for f in findings), findings)

    def test_sed_and_rg_inside_trusted_wrapper(self):
        reads = (
            "sed -n '1,50p' input.txt",
            "sed -n '10p' input.txt",
            "sed -n -e '1,50p' -e '60p' input.txt",
            "rg -n -i -S -F -w -l -c -q -g '*.py' -t py -A 2 -B1 -C3 -e pattern --hidden --no-heading .",
            "rg --files --glob '*.py' --type py",
            "rg --files --glob='*.py'",
            "rg --line-number --regexp pattern .",
            "rg --regexp=--readonly codex_task.py",
            "rg -e--readonly task_*.py",
            "rg -e --readonly task_*.py",
            "rg -o -m3 --max-columns=80 pattern task_?.py",
            "rg --only-matching --max-count 3 --max-columns 80 pattern task_[ab].py",
            "rg -m 3 pattern task_*.py",
        )
        for payload in reads:
            with self.subTest(payload=payload):
                findings = self.inspect(self.invocation(encode({'command': payload})))
                self.assertTrue(findings)
                self.assertTrue(all(f['effect'] == 'read' for f in findings), findings)
        writes = (
            "sed -n 'w /tmp/written' input.txt",
            "sed -n -e '1,5W /tmp/written' input.txt",
            "sed -n '/match/w /tmp/written' input.txt",
            "sed -n '1p;w /tmp/written' input.txt",
            "sed -n 's/a/b/w /tmp/written' input.txt",
            'rg -n pattern . > /tmp/written',
        )
        for payload in writes:
            with self.subTest(payload=payload):
                findings = self.inspect(self.invocation(encode({'command': payload})))
                self.assertTrue(any(f['effect'] == 'write' and f['target'] == 'temp' for f in findings), findings)
        unknown = (
            'sed -f script.sed input.txt',
            "sed -n 'e command' input.txt",
            "sed -n 's/a/b/e' input.txt",
            "sed -n 's/a/b/' input.txt",
            'sed -n 1p "$INPUT"',
            'PATH=/tmp rg -n pattern .',
            'MODE=custom sed -n 1p input.txt',
            'rg --pre helper pattern .',
            'rg --pre=helper pattern .',
            "rg --pre-glob '*.gz' pattern .",
            'rg --hostname-bin helper pattern .',
            'rg --filter helper pattern .',
            'rg --max-columns text pattern .',
            'rg -m pattern task_*.py',
            'rg -e "$PATTERN" task_*.py',
            'rg pattern task_${NAME}*.py',
            'rg pattern *.py',
            'rg --unknown-option helper pattern .',
            'ARG=--pre; rg "$ARG" helper pattern .',
            "ARG='-ew /tmp/written'; sed -n 1p \"$ARG\" input.txt",
            '/tmp/rg -n pattern .',
            './rg --files',
            '/tmp/sed -n 1p input.txt',
            '../sed -n 1p input.txt',
        )
        for payload in unknown:
            with self.subTest(payload=payload):
                findings = self.inspect(self.invocation(encode({'command': payload})))
                self.assertTrue(any(f['effect'] == 'unknown' for f in findings), findings)

    def test_refuses_wrong_identity_hash_or_invocation(self):
        encoded = encode({'command': 'cat example.txt'})
        good = self.invocation(encoded)
        other = self.root / 'elsewhere' / self.script.name
        other.parent.mkdir()
        other.symlink_to(self.script)  # Same realpath is insufficient without the configured literal path.
        self.assert_unknown(self.invocation(encoded, script=other))
        self.assert_unknown(good, dict(self.wrapper, script_sha256='0' * 64))
        for command in (good + ' && pwd', good + ' >/dev/null', good + ' 2>/dev/null',
                        good + ' extra', 'env FOO=bar ' + good, 'FOO=bar ' + good,
                        '(' + good + ')', good + '\n', good + ' | cat', good + ' &'):
            with self.subTest(command=command):
                self.assert_unknown(command)
        self.script.write_text('changed script\n')
        self.assert_unknown(good)

    def test_strict_payload_and_one_layer_limit(self):
        inside = self.invocation(encode({'command': 'cat example.txt'}))
        invalid = [
            encode({'command': 'cat a', 'extra': True}), encode(['cat a']), encode({'command': '  '}),
            encode({'command': 'cat a\0'}), encode({'command': inside}),
            base64.urlsafe_b64encode(b'{"command":"true","command":"false"}').decode(),
            base64.urlsafe_b64encode(b'{"command":"\xff"}').decode(),
            'a' * (64 * 1024 + 1), 'dHJ1ZQ====', 'a+b/c', encode({'command': '\ud800'}),
        ]
        for payload in invalid:
            with self.subTest(payload=payload[:40]):
                self.assert_unknown(self.invocation(payload))

    def test_policy_validates_schema_and_expands_home(self):
        path = self.root / 'policy.json'
        env = dict(CODEX_TASK_POLICY=str(path), HOME=str(self.root))
        path.write_text(json.dumps({'trusted_command_wrappers': [dict(self.wrapper, script='~/' + self.script.name)]}))
        self.assertEqual(load(env)['trusted_command_wrappers'], [self.wrapper])
        for bad in ({}, [self.wrapper, self.wrapper], *([
            dict(self.wrapper, **fields)] for fields in (
                {'argv_prefix': ['run', None]}, {'script_sha256': None}, {'script': 'relative.py'},
                {'allowed_payload_keys': ['other']}, {'payload_encoding': 'base64'}, {'extra': 1},
            ))):
            with self.subTest(bad=bad):
                path.write_text(json.dumps({'trusted_command_wrappers': bad}))
                with self.assertRaises(SystemExit):
                    load(env)
