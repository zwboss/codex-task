"""The Claude engine (tests/fake_claude.py stands in for claude): read-only reviews, each round a new session,
the confinement check, the same read-only audit as Codex, attest, and the refusals of what it does not do."""
import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from test_runner import CLI, ROOT, Harness

RULE = ' 假设实现有错，专找反例'


class ClaudeTests(Harness):
    def setUp(self):
        super().setUp()
        self.tmp = self.base / 'tmp'
        self.tmp.mkdir()
        policy = self.base / 'policy.json'
        policy.write_text(json.dumps(dict(review_phrases=[RULE.strip()], review_rounds=2, confirm_phrase='只审修复点')))
        self.env.update(CLAUDE_BIN=str(ROOT / 'tests/fake_claude.py'), TMPDIR=str(self.tmp), CODEX_TASK_POLICY=str(policy),
                        CLAUDECODE='1', CLAUDE_CODE_SESSION_ID='the-callers-session')
        git = ['git', '-C', str(self.work)]
        subprocess.run([*git, 'add', '-A'], check=True)
        subprocess.run([*git, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], check=True)
        (self.work / 'staged.py').write_text('print("change under review")\n')   # what a commit hook asks about
        subprocess.run([*git, 'add', 'staged.py'], check=True)

    def run_cli(self, *args):
        return subprocess.run([*CLI, *map(str, args)], env=self.env, capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)

    def prompt_file(self, text):
        file = self.base / ('prompt-' + str(time.monotonic_ns()))
        file.write_text(text)
        return file

    def review(self, task, prompt, *flags, new=True, started=True, code=0):
        p = self.run_cli('start', '--engine', 'claude', '--task', task, *(('--new',) if new else ()), '--role', 'review',
                         '--readonly', *flags, '--cwd', self.work, '--prompt-file', self.prompt_file(prompt + RULE))
        self.assertEqual(p.returncode == 0, started, (p.stdout, p.stderr))
        run = Path(json.loads(p.stdout.splitlines()[0])['run'])
        self.wait(run, code)
        return run

    def meta(self, run):
        return json.loads((run / 'meta.json').read_text())

    def calls(self):
        path = self.tmp / 'claude-wire.jsonl'
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def attest(self, run):
        p = self.run_cli('attest', run)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_a_review_is_a_new_confined_session_and_is_attested(self):
        run = self.review('pr', 'look at the change')
        self.assertEqual(run.parent, self.base / 'runs' / '.engines' / 'claude')
        call = self.calls()[0]
        argv = call['argv']
        meta = self.meta(run)
        self.assertEqual((meta['engine'], meta['role'], meta['readonly'], meta['status']), ('claude', 'review', True, 'done'))
        self.assertEqual(argv[argv.index('--session-id') + 1], meta['session_id'])      # its own new session
        for flag in ('--resume', '-r', '--continue', '-c', '--fork-session'):
            self.assertNotIn(flag, argv)
        self.assertEqual(argv[argv.index('--tools') + 1], 'Bash,Read,Grep,Glob')
        self.assertIn('Write', argv[argv.index('--disallowedTools') + 1].split(','))
        self.assertEqual(argv[argv.index('--permission-mode') + 1], 'dontAsk')
        self.assertIn('--strict-mcp-config', argv)
        self.assertNotIn('--effort', argv)                                             # only passed when given
        self.assertEqual(call['cwd'], str(self.work))
        self.assertIn('look at the change', call['prompt'])
        self.assertEqual(call['env'], dict(AGENT_KIT_EPHEMERAL='1', CLAUDECODE=None, CLAUDE_CODE_SESSION_ID=None,
                                           CODEX_TASK_WORKER='1'))                      # nothing of the caller's session
        self.assertIn('review: look at the change', (run / 'result.md').read_text())
        self.assertFalse(meta['readonly_violation'])
        record = self.attest(run)
        self.assertEqual({k: record[k] for k in ('schema', 'engine', 'role', 'readonly', 'readonly_violation', 'status',
                                                  'exit_code', 'tainted', 'confirm', 'task', 'session_id')},
                         dict(schema='codex-task-attest-v1', engine='claude', role='review', readonly=True,
                              readonly_violation=False, status='done', exit_code=0, tainted=False, confirm=False,
                              task='pr', session_id=meta['session_id']))
        self.assertEqual(record['files']['staged.py'], hashlib.sha256(b'print("change under review")\n').hexdigest())
        self.assertTrue(record['head'] and record['git_common_dir'])
        self.assertLess(record['started_unix'], record['ended_unix'])
        events = [json.loads(x)['method'] for x in (run / 'events.jsonl').read_text().splitlines()]
        self.assertIn('task/command', events)                                           # the audit saw its Bash command

    def test_each_round_is_a_new_session_and_the_rounds_are_limited(self):
        first = self.review('rounds', 'round one')
        second = self.review('rounds', 'round two', new=False)
        self.assertNotEqual(self.meta(first)['session_id'], self.meta(second)['session_id'])
        self.assertIsNone(self.meta(second)['resumed_from'])
        p = self.run_cli('start', '--engine', 'claude', '--task', 'rounds', '--role', 'review', '--readonly', '--cwd',
                         self.work, '--prompt-file', self.prompt_file('round three' + RULE))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already had 2 review rounds', p.stderr)
        confirm = self.review('rounds', 'the fixes 只审修复点', '--confirm', new=False)
        self.assertTrue(self.attest(confirm)['confirm'])
        sessions = {self.meta(r)['session_id'] for r in (first, second, confirm)}
        self.assertEqual(len(sessions), 3)
        p = self.run_cli('start', '--engine', 'claude', '--task', 'brief', '--new', '--role', 'review', '--readonly',
                         '--cwd', self.work, '--prompt-file', self.prompt_file('no rule sentence'))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('review brief must contain', p.stderr)

    def test_a_session_that_is_not_confined_never_works(self):
        run = self.review('leak', 'leaky', started=False, code=1)
        meta = self.meta(run)
        self.assertEqual(meta['status'], 'failed')
        self.assertIn('CONFINEMENT_UNAVAILABLE', meta['reason'])
        self.assertIn('Write', meta['reason'])
        methods = [json.loads(x)['method'] for x in (run / 'events.jsonl').read_text().splitlines()]
        self.assertNotIn('task/message', methods)
        p = self.run_cli('attest', run)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stdout, '')
        self.assertIn('NO_REVIEW_RESULT', p.stderr)

    def test_failure_after_progress_has_no_final_answer(self):
        run = self.review('progress', 'fail after progress', code=1)
        self.assertEqual((run / 'result.md').read_text(), '')
        self.assertEqual(self.meta(run)['status'], 'failed')
        self.assertIn('claude exit=6', self.meta(run)['reason'])
        self.assertIn('Looking at the workspace.', self.cli('progress', run))
        receipt = self.run_cli('attest', run)
        self.assertNotEqual(receipt.returncode, 0)
        self.assertEqual(receipt.stdout, '')
        self.assertIn('NO_REVIEW_RESULT', receipt.stderr)

    def test_nonzero_exit_after_success_keeps_the_final_answer(self):
        run = self.review('conclusion', 'exit after result', code=1)
        self.assertEqual((run / 'result.md').read_text(), 'review: exit after result' + RULE)
        self.assertIn('claude exit=7 result=success', self.meta(run)['reason'])
        self.assertEqual(self.meta(run)['cli_exit_code'], 7)
        record = self.attest(run)
        self.assertEqual((record['status'], record['exit_code']), ('failed', 1))

    def test_a_write_in_the_workspace_is_a_violation(self):
        run = self.review('writer', 'writes')
        self.assertTrue(self.meta(run)['readonly_violation'])
        record = self.attest(run)
        self.assertEqual((record['readonly_violation'], record['tainted']), (True, True))
        self.assertEqual(record['files']['existing'], hashlib.sha256(b'changed\n').hexdigest())

    def test_what_the_claude_engine_does_not_do_is_refused(self):
        for flags in (['--engine', 'claude', '--role', 'work'], ['--model', 'claude-test'],
                      ['--engine', 'claude', '--role', 'review', '--readonly', '--fork', 'other'],
                      ['--engine', 'claude', '--role', 'review', '--readonly', '--add-dir', '/tmp'],
                      ['--engine', 'codex', '--model', 'claude-test'], ['--engine', 'gemini', '--model', 'claude-test']):
            p = self.run_cli('start', '--task', 'x', '--new', *flags, '--cwd', self.work,
                             '--prompt-file', self.prompt_file('instant' + RULE))
            self.assertEqual(p.returncode, 2, (flags, p.stderr))
            self.assertIn('UNSUPPORTED', p.stderr)
        # a model named claude-* picks the engine by itself
        p = self.run_cli('start', '--task', 'byname', '--new', '--model', 'claude-test', '--role', 'review', '--readonly',
                         '--effort', 'high', '--cwd', self.work, '--prompt-file', self.prompt_file('by name' + RULE))
        self.assertEqual(p.returncode, 0, p.stderr)
        run = Path(json.loads(p.stdout.splitlines()[0])['run'])
        self.wait(run)
        argv = self.calls()[-1]['argv']
        self.assertEqual((argv[argv.index('--model') + 1], argv[argv.index('--effort') + 1]), ('claude-test', 'high'))
        p = self.run_cli('send', run, 'and one more thing')
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn('UNSUPPORTED', p.stderr)
        engines = json.loads(self.run_cli('engines').stdout)
        self.assertEqual(engines['codex']['default_model'], 'gpt-6.2-astra')
        self.assertEqual(engines['claude']['capabilities']['roles'], ['review'])
        self.assertTrue(engines['claude']['capabilities']['attest'])
        self.assertFalse(engines['gemini']['capabilities']['attest'])
        p = self.run_cli('tasks', '--engine', 'claude')
        self.assertIn('byname', p.stdout)

    def test_the_house_review_model_binds_every_review(self):
        self.env['CODEX_TASK_BINARY'] = str(ROOT / 'tests/fake_server.py')
        free = self.review_codex('free', 'instant look')                 # before the policy: another model
        policy = Path(self.env['CODEX_TASK_POLICY'])
        # the house's reviewer differs from the built-in default, and reviews are limited to two rounds
        policy.write_text(json.dumps(dict(review_phrases=[RULE.strip()], review_model='gpt-6.2-house', design_model='astra',
                                          review_rounds=2)))
        for flags in (['--engine', 'claude'], ['--model', 'claude-test'], ['--model', 'gpt-6.2-sol'],
                      ['--model', 'gpt-6.2-astra'], ['--model', 'GPT-6.2-HOUSE']):  # an independent design is not a review
            p = self.run_cli('start', '--task', 'bound', '--new', *flags, '--role', 'review', '--readonly', '--cwd',
                             self.work, '--prompt-file', self.prompt_file('look' + RULE))
            self.assertNotEqual(p.returncode, 0, (flags, p.stdout))
            self.assertIn('review_model', p.stderr)
        run = self.review_codex('bound', 'instant look')                  # no --model: the house's reviewer
        record = self.attest(run)
        self.assertEqual((record['engine'], record['model'], record['effort']), ('codex', 'gpt-6.2-house', 'high'))
        p = self.run_cli('send', free, 'instant and one more')            # the old review cannot be continued
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('review_model', p.stderr)
        p = self.run_cli('start', '--task', 'design', '--new', '--model', 'gpt-6.2-astra', '--readonly', '--cwd',
                         self.work, '--prompt-file', self.prompt_file('instant design'))
        self.assertEqual(p.returncode, 0, p.stderr)                       # an independent design runs as before
        p = self.run_cli('start', '--engine', 'codex', '--task', 'explicit', '--new', '--role', 'review', '--readonly',
                         '--cwd', self.work, '--prompt-file', self.prompt_file('instant look' + RULE))
        self.assertEqual(p.returncode, 0, p.stderr)                       # --engine codex alone gets the reviewer too
        explicit = Path(json.loads(p.stdout.splitlines()[0])['run'])
        self.wait(explicit)
        self.assertEqual(self.attest(explicit)['model'], 'gpt-6.2-house')
        first = self.review_codex('rounds', 'instant one')
        (self.work / 'reported-model').write_text('gpt-6.2-other')          # the server runs something else
        p = self.run_cli('start', '--task', 'rounds', '--role', 'review', '--readonly', '--cwd', self.work,
                         '--prompt-file', self.prompt_file('instant look' + RULE))
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('not gpt-6.2-house', p.stdout + p.stderr)
        p = self.run_cli('send', first, 'instant and one more')           # a continued review is bound as well
        self.assertNotEqual(p.returncode, 0)
        (self.work / 'reported-model').unlink()
        second = self.review_codex('rounds', 'instant two', new=False)    # the refused start was not a round (two allowed)
        self.assertEqual(self.attest(second)['model'], 'gpt-6.2-house')
        (self.work / 'reroute-to').write_text('gpt-6.2-other')             # switched in the middle of the turn
        p = self.run_cli('start', '--task', 'rerouted', '--new', '--role', 'review', '--readonly', '--cwd', self.work,
                         '--prompt-file', self.prompt_file('instant look' + RULE))
        run = Path(json.loads(p.stdout.splitlines()[0])['run'])
        self.wait(run, 1)
        self.assertIn('switched to model gpt-6.2-other', self.meta(run)['reason'])
        (self.work / 'reroute-to').unlink()

    def review_codex(self, task, prompt, new=True):
        p = self.run_cli('start', '--task', task, *(['--new'] if new else []), '--role', 'review', '--readonly', '--cwd', self.work,
                         '--prompt-file', self.prompt_file(prompt + RULE), *(['--model', 'gpt-6.2-other'] if task == 'free' else []))
        self.assertEqual(p.returncode, 0, p.stderr)
        run = Path(json.loads(p.stdout.splitlines()[0])['run'])
        self.wait(run)
        return run

    def test_review_on_design_model_skips_draft_markers_while_non_review_blocks(self):
        self.env['CODEX_TASK_BINARY'] = str(ROOT / 'tests/fake_server.py')
        policy = Path(self.env['CODEX_TASK_POLICY'])
        policy.write_text(json.dumps(dict(
            review_phrases=[RULE.strip()],
            review_model='gpt-6.2-astra',
            design_model='astra',
            draft_markers=['我的方案', '初步方案如下'],
        )))
        draft_prompt = 'instant review of 我的方案 与 初步方案如下' + RULE
        # --role review --model gpt-6.2-astra must NOT be blocked by draft_markers
        p_rev = self.run_cli('start', '--task', 'rev-astra', '--new', '--role', 'review', '--readonly',
                             '--model', 'gpt-6.2-astra', '--cwd', self.work,
                             '--prompt-file', self.prompt_file(draft_prompt))
        self.assertEqual(p_rev.returncode, 0, p_rev.stderr)
        run = Path(json.loads(p_rev.stdout.splitlines()[0])['run'])
        self.wait(run)
        self.assertEqual(self.attest(run)['model'], 'gpt-6.2-astra')
        # Non-review (independent design) on design_model STILL blocks draft_markers
        p_des = self.run_cli('start', '--task', 'des-astra', '--new', '--readonly',
                             '--model', 'gpt-6.2-astra', '--cwd', self.work,
                             '--prompt-file', self.prompt_file('instant design: 我的方案'))
        self.assertNotEqual(p_des.returncode, 0, p_des.stdout)
        self.assertIn('我的方案', p_des.stderr)

    def test_policy_default_model_sets_omitted_codex_model_and_preserves_review_and_explicit(self):
        self.env['CODEX_TASK_BINARY'] = str(ROOT / 'tests/fake_server.py')
        policy = Path(self.env['CODEX_TASK_POLICY'])
        policy.write_text(json.dumps(dict(
            default_model='gpt-6.2-sol',
            review_model='gpt-6.2-astra',
            review_phrases=[RULE.strip()],
        )))
        # Work task omitting --model uses policy.default_model
        p_work = self.run_cli('start', '--task', 'def-work', '--new', '--cwd', self.work,
                              '--prompt-file', self.prompt_file('instant work'))
        self.assertEqual(p_work.returncode, 0, p_work.stderr)
        work_meta = json.loads(p_work.stdout.splitlines()[0])
        self.assertEqual(work_meta['model'], 'gpt-6.2-sol')
        self.wait(Path(work_meta['run']))
        # Readonly non-review task omitting --model also uses policy.default_model
        p_ro = self.run_cli('start', '--task', 'def-ro', '--new', '--readonly', '--cwd', self.work,
                            '--prompt-file', self.prompt_file('instant inspect'))
        self.assertEqual(p_ro.returncode, 0, p_ro.stderr)
        ro_meta = json.loads(p_ro.stdout.splitlines()[0])
        self.assertEqual(ro_meta['model'], 'gpt-6.2-sol')
        self.wait(Path(ro_meta['run']))
        # Explicit --model still overrides policy.default_model
        p_exp = self.run_cli('start', '--task', 'def-exp', '--new', '--model', 'gpt-6.2-custom', '--cwd', self.work,
                             '--prompt-file', self.prompt_file('instant custom'))
        self.assertEqual(p_exp.returncode, 0, p_exp.stderr)
        exp_meta = json.loads(p_exp.stdout.splitlines()[0])
        self.assertEqual(exp_meta['model'], 'gpt-6.2-custom')
        self.wait(Path(exp_meta['run']))
        # Review omitting --model still uses policy.review_model over default_model
        p_rev = self.run_cli('start', '--task', 'def-rev', '--new', '--role', 'review', '--readonly',
                             '--cwd', self.work, '--prompt-file', self.prompt_file('instant look' + RULE))
        self.assertEqual(p_rev.returncode, 0, p_rev.stderr)
        rev_meta = json.loads(p_rev.stdout.splitlines()[0])
        self.assertEqual(rev_meta['model'], 'gpt-6.2-astra')
        self.wait(Path(rev_meta['run']))
        # Invalid default_model (empty string / non-string) is refused
        for bad in ('', '   ', 123):
            policy.write_text(json.dumps(dict(default_model=bad)))
            p_bad = self.run_cli('start', '--task', 'def-bad', '--new', '--cwd', self.work,
                                 '--prompt-file', self.prompt_file('instant bad'))
            self.assertNotEqual(p_bad.returncode, 0)
            self.assertIn('default_model', p_bad.stderr)
        # Null default_model falls back cleanly to built-in DEFAULT_MODEL
        policy.write_text(json.dumps(dict(default_model=None)))
        p_null = self.run_cli('start', '--task', 'def-null', '--new', '--cwd', self.work,
                              '--prompt-file', self.prompt_file('instant fallback'))
        self.assertEqual(p_null.returncode, 0, p_null.stderr)
        null_meta = json.loads(p_null.stdout.splitlines()[0])
        self.assertEqual(null_meta['model'], 'gpt-6.2-astra')
        self.wait(Path(null_meta['run']))

    def test_a_missing_login_says_so(self):
        run = self.review('nolog', 'auth', started=False, code=1)
        self.assertIn('AUTH_REQUIRED', self.meta(run)['reason'])

    def test_without_the_cli_nothing_starts(self):
        self.env['CLAUDE_BIN'] = str(self.base / 'nowhere')
        p = self.run_cli('start', '--engine', 'claude', '--task', 'none', '--new', '--role', 'review', '--readonly',
                         '--cwd', self.work, '--prompt-file', self.prompt_file('x' + RULE))
        self.assertEqual(p.returncode, 3)
        self.assertIn('ENGINE_NOT_FOUND', p.stderr)
        self.assertFalse((self.base / 'runs' / '.engines' / 'claude').exists())
