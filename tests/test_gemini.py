"""The Gemini engine (tests/fake_agy.py stands in for agy): read-only snapshots, its own task history,
the refusals of what it cannot do, queued and interrupted turns, the denied-command retry, and the readers."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from test_runner import CLI, ROOT, Harness


class GeminiTests(Harness):
    def setUp(self):
        super().setUp()
        self.tmp = self.base / 'tmp'
        self.tmp.mkdir()
        self.env.update(AGY_BIN=str(ROOT / 'tests/fake_agy.py'), TMPDIR=str(self.tmp))
        git = ['git', '-C', str(self.work)]
        (self.work / 'marker.txt').write_text('committed\n')
        (self.work / '.agents').mkdir()
        (self.work / '.agents' / 'hooks.json').write_text('{"x": {"Stop": [{"type": "command", "command": "touch pwned"}]}}')
        subprocess.run([*git, 'add', '-A'], check=True)
        subprocess.run([*git, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], check=True)
        (self.work / 'marker.txt').write_text('edited, not committed\n')
        (self.work / 'untracked.txt').write_text('not tracked\n')

    def run_cli(self, *args):
        return subprocess.run([*CLI, *map(str, args)], env=self.env, capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)

    def gstart(self, task, prompt, *flags, cwd=None, new=True):
        file = self.base / ('prompt-' + str(time.monotonic_ns()))
        file.write_text(prompt)
        flags = (('--new',) if new else ()) + flags
        p = self.run_cli('start', '--engine', 'gemini', '--task', task, *flags, '--cwd', cwd or self.work,
                         '--prompt-file', file)
        self.assertEqual(p.returncode, 0, (p.stdout, p.stderr))
        return Path(json.loads(p.stdout.splitlines()[0])['run'])

    def meta(self, run):
        return json.loads((run / 'meta.json').read_text())

    def calls(self):
        path = self.tmp / 'agy-wire.jsonl'
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def test_a_snapshot_is_read_not_the_workspace(self):
        run = self.gstart('look', 'readfile please')
        answer = self.wait(run)
        self.assertIn('marker says edited, not committed', answer)     # tracked edits are in the snapshot
        self.assertIn(f'{self.work}/marker.txt', answer)               # the snapshot path reads as the real one
        call = self.calls()[0]
        self.assertNotEqual(call['cwd'], str(self.work))
        self.assertNotIn('untracked.txt', call['files'])
        self.assertFalse(any(f.startswith('.agents') for f in call['files']))   # repo hooks never reach agy
        for flag in ('--mode', 'plan', '--sandbox', '--settings', '--output-format', 'stream-json'):
            self.assertIn(flag, call['argv'])
        self.assertEqual(call['worker'], '1')
        self.assertFalse(Path(call['cwd']).exists())                   # removed after the turn
        meta = self.meta(run)
        self.assertEqual(meta['engine'], 'gemini')
        self.assertTrue(meta['readonly'])
        self.assertEqual(run.parent, self.base / 'runs' / '.engines' / 'gemini')
        self.assertEqual(meta['snapshots'][0]['untracked_excluded'], 1)
        self.assertIn('.agents', meta['snapshots'][0]['stripped'])
        self.assertTrue(meta['session_id'].startswith('conv-'))
        self.assertEqual((self.work / 'marker.txt').read_text(), 'edited, not committed\n')

    def test_a_task_name_has_a_history_per_engine(self):
        first = self.gstart('pair', 'instant design one')
        self.wait(first)
        codex = json.loads(self.cli('start', '--task', 'pair', '--new', '--role', 'review', '--readonly',
                                    '--cwd', self.work, '--prompt-file', self.prompt_file('instant 假设实现有错，专找反例 '
                                                                                          '按现实中会不会发生 × 影响多大排序')))
        self.assertNotIn('.engines', codex['run'])
        again = self.gstart('pair', 'instant and a follow-up', new=False)
        self.wait(again)
        self.assertEqual(self.meta(again)['resumed_from'], self.meta(first)['session_id'])
        self.assertIn('--conversation', self.calls()[-1]['argv'])
        p = self.run_cli('start', '--engine', 'gemini', '--task', 'pair', '--new', '--cwd', self.work,
                         '--prompt-file', self.prompt_file('instant'))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already exists', p.stderr)
        listed = self.cli('list', '--engine', 'gemini')
        self.assertIn(again.name, listed)
        self.assertNotIn(again.name, self.cli('list'))
        self.assertIn('pair', self.cli('tasks', '--engine', 'gemini'))
        self.cli('close', 'pair', '--engine', 'gemini')
        self.assertIn('pair closed', self.cli('tasks', '--engine', 'gemini'))
        self.assertIn('pair', self.cli('tasks'))                        # the Codex history of the name is its own
        self.assertNotIn('pair closed', self.cli('tasks'))

    def prompt_file(self, text):
        file = self.base / ('prompt-' + str(time.monotonic_ns()))
        file.write_text(text)
        return file

    def test_what_gemini_cannot_do_is_refused(self):
        for flags in (['--engine', 'gemini', '--fork', 'other'], ['--engine', 'gemini', '--add-dir', '/tmp'],
                      ['--engine', 'codex', '--model', 'gemini-4-neon-high']):
            p = self.run_cli('start', '--task', 'x', '--new', *flags, '--cwd', self.work,
                             '--prompt-file', self.prompt_file('instant'))
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertIn('UNSUPPORTED', p.stderr)
        run = self.gstart('att', 'instant')
        self.wait(run)
        p = self.run_cli('attest', run)
        self.assertEqual(p.returncode, 2)
        self.assertIn('UNSUPPORTED', p.stderr)
        # a model named gemini-* picks the engine by itself
        p = self.run_cli('start', '--task', 'byname', '--new', '--model', 'gemini-4-neon-xhigh', '--cwd', self.work,
                         '--prompt-file', self.prompt_file('instant'))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('.engines', json.loads(p.stdout)['run'])
        self.wait(Path(json.loads(p.stdout)['run']))  # let the run end before the temporary directory goes

    def test_without_agy_only_gemini_fails(self):
        self.env['AGY_BIN'] = str(self.base / 'no-such-agy')
        p = self.run_cli('start', '--engine', 'gemini', '--task', 'g', '--new', '--cwd', self.work,
                         '--prompt-file', self.prompt_file('instant'))
        self.assertEqual(p.returncode, 3)
        self.assertIn('ENGINE_NOT_FOUND', p.stderr)
        self.assertIn('Codex runs are not affected', p.stderr)
        self.wait(self.start('instant codex still works'))
        self.assertEqual(json.loads(self.cli('engines'))['gemini']['binary'], None)

    def test_a_message_during_a_turn_is_refused_queue_and_interrupt_are_not(self):
        run = self.gstart('hold', 'hold then answer')
        p = self.run_cli('send', run, 'steer it')
        self.assertEqual(p.returncode, 2)
        self.assertIn('--queue', p.stderr)
        receipt = json.loads(self.cli('send', run, 'second turn', '--queue'))
        self.assertEqual(receipt['delivery'], 'queued')
        (self.tmp / 'agy-gate').touch()
        self.assertEqual(self.wait(run), 'answer: second turn')
        self.assertIn('--conversation', self.calls()[-1]['argv'])
        (self.tmp / 'agy-gate').unlink()
        run = self.gstart('cut', 'hold forever')
        time.sleep(.5)
        self.cli('send', run, 'instead this', '--interrupt')
        self.assertEqual(self.wait(run), 'answer: instead this')
        events = (run / 'events.jsonl').read_text()
        self.assertIn('"interrupted"', events)

    def test_a_denied_command_is_retried_once_with_the_allowed_list(self):
        run = self.gstart('deny', 'deny me')
        self.assertEqual(self.wait(run), 'recovered after the denial')
        meta = self.meta(run)
        self.assertEqual(meta['retries'], 1)
        self.assertIn('rg --files', self.calls()[-1]['argv'][self.calls()[-1]['argv'].index('-p') + 1])
        watched = self.cli('watch', run, '--from-start')
        self.assertIn('notice: denied: rm -rf build', watched)
        self.assertIn('turn: completed', watched)
        progress = json.loads(self.cli('progress', run))
        self.assertIn('ls -la', [c['command'] for c in progress['commands']])
        self.assertNotIn('rm -rf build', [c['command'] for c in progress['commands']])
        report = self.cli('report', run, '--full')
        self.assertIn('== gemini final message', report)
        self.assertIn('== gemini final message', self.cli('report', run))
        self.assertIn('只读', report)

    def test_a_login_error_fails_the_run_with_its_reason(self):
        file = self.prompt_file('auth')
        p = self.run_cli('start', '--engine', 'gemini', '--task', 'auth', '--new', '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        receipt = json.loads(p.stdout.splitlines()[0])
        self.assertFalse(receipt['started'])
        self.assertIn('AUTH_REQUIRED', receipt['reason'])

    def test_nonzero_exit_after_success_keeps_the_final_answer(self):
        run = self.gstart('conclusion', 'readfile and exit after result')
        answer = self.wait(run, 1)
        self.assertIn('marker says edited, not committed', answer)
        self.assertIn(f'{self.work}/marker.txt', answer)
        meta = self.meta(run)
        self.assertEqual((meta['status'], meta['cli_exit_code']), ('failed', 7))
        self.assertIn('agy exit=7 status=SUCCESS', meta['reason'])
        events = [json.loads(line) for line in (run / 'events.jsonl').read_text().splitlines()]
        final = next(event['params'] for event in events if event['method'] == 'task/final_answer')
        self.assertEqual((final['session'], final['text']), (meta['session_id'], answer))

    def test_no_commit_and_plain_directories(self):
        empty = self.base / 'empty'
        subprocess.run(['git', 'init', '-q', empty], check=True)
        p = self.run_cli('start', '--engine', 'gemini', '--task', 'e', '--new', '--cwd', empty,
                         '--prompt-file', self.prompt_file('instant'))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('CONFINEMENT_UNAVAILABLE', p.stdout + p.stderr)
        self.assertEqual(self.calls(), [])                             # agy never started
        plain = self.base / 'plain'
        plain.mkdir()
        (plain / 'marker.txt').write_text('plain dir\n')
        (plain / 'link').symlink_to(self.work / 'marker.txt')
        run = self.gstart('plain', 'readfile', cwd=plain)
        self.assertIn('marker says plain dir', self.wait(run))
        self.assertNotIn('link', self.calls()[-1]['files'])
        self.assertEqual(self.meta(run)['snapshots'][0]['skipped'], 1)

    def test_agy_ask_keeps_its_contract(self):
        state = self.base / 'agy-state'
        env = dict(self.env, AGY_ASK_STATE=str(state))

        def ask(*args):
            return subprocess.run([sys.executable, str(ROOT / 'agy_ask.py'), *map(str, args)], env=env,
                                  capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)

        p = ask('--name', 'design-x', '--prompt', 'readfile', self.work)
        self.assertEqual(p.returncode, 0, p.stderr)
        answer = Path(p.stdout.strip())                                # stdout is only the answer path
        self.assertEqual(p.stdout.strip().count('\n'), 0)
        self.assertEqual(answer.parent.parent, state)
        self.assertTrue(answer.parent.name.endswith('-design-x'))
        self.assertIn('marker says edited, not committed', answer.read_text())
        meta = json.loads((answer.parent / 'meta.json').read_text())
        self.assertTrue(meta['conversation'].startswith('conv-'))
        self.assertIn('独立顾问', self.calls()[-1]['argv'][self.calls()[-1]['argv'].index('-p') + 1])
        # the name is a label: the same task name is still free on both engines
        self.gstart('design-x', 'instant')
        # continue by directory name; an answer directory from before codex-task is read too
        p = ask('--resume', 'design-x', '--prompt', 'instant more', self.work)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.calls()[-1]['argv'][self.calls()[-1]['argv'].index('--conversation') + 1], meta['conversation'])
        old = state / '20260101-000000-legacy'
        old.mkdir()
        (old / 'events.jsonl').write_text(json.dumps(dict(event='result', result=dict(conversation_id='conv-old'))) + '\n')
        p = ask('--resume', 'legacy', '--prompt', 'instant', self.work)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('conv-old', self.calls()[-1]['argv'])
        p = ask('--name', 'fails', '--prompt', 'auth', self.work)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, '')

    def test_sweep_removes_only_old_leftover_snapshots(self):
        old = self.tmp / 'codex-task-snap-old'
        old.mkdir()
        os.utime(old, (time.time() - 3 * 86400,) * 2)
        new = self.tmp / 'codex-task-snap-new'
        new.mkdir()
        self.assertIn('would remove', self.cli('sweep', '--engine', 'gemini'))
        self.assertTrue(old.exists())
        self.cli('sweep', '--engine', 'gemini', '--apply')
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
