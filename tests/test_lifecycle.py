"""Task rules that must hold in code: one writer per task, no silent new tasks,
session reuse and rollover, and archiving that never touches running or foreign sessions."""
import json
import os
import subprocess
import unittest.mock
import time
from pathlib import Path

from task_lifecycle import plan_start, task_lock
from test_runner import CLI, ROOT, Harness


class LifecycleTests(Harness):
    def run_cli(self, *args):
        return subprocess.run([*CLI, *map(str, args)], env=self.env, capture_output=True,
                              text=True, timeout=15, stdin=subprocess.DEVNULL)

    def task_start(self, task, prompt, *flags):
        file = self.base / ('prompt-' + str(time.monotonic_ns()))
        file.write_text(prompt)
        return Path(json.loads(self.cli('start', '--task', task, *flags, '--cwd', self.work,
                                        '--prompt-file', file))['run'])

    def meta(self, run):
        return json.loads((run / 'meta.json').read_text())

    def location(self, sid):
        home = self.base / 'codex-home'
        if any((home / 'archived_sessions').glob(f'*{sid}*')):
            return 'archived'
        return 'active' if any((home / 'sessions').glob(f'**/*{sid}*')) else 'missing'

    def test_task_flag_is_required_and_names_are_checked(self):
        file = self.base / 'p'
        file.write_text('instant x')
        p = self.run_cli('start', '--cwd', self.work, '--prompt-file', file)
        self.assertEqual(p.returncode, 2)
        self.assertIn('--task', p.stderr)
        p = self.run_cli('start', '--task', 'Bad Name', '--new', '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('invalid task name', p.stderr)
        self.assertFalse(list((self.base / 'runs').glob('*/meta.json')))

    def test_unknown_task_needs_new_and_new_refuses_existing(self):
        file = self.base / 'p'
        file.write_text('instant x')
        p = self.run_cli('start', '--task', 'typo', '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('unknown task typo', p.stderr)
        self.wait(self.task_start('real', 'instant one', '--new'))
        p = self.run_cli('start', '--task', 'reel', '--cwd', self.work, '--prompt-file', file)
        self.assertIn('existing: real', p.stderr)
        p = self.run_cli('start', '--task', 'real', '--new', '--cwd', self.work, '--prompt-file', file)
        self.assertIn('already exists', p.stderr)

    def test_fork_starts_a_new_task_on_a_copy_and_leaves_the_source_alone(self):
        first = self.task_start('base', 'instant first', '--new')
        self.wait(first)
        source = self.meta(first)['session_id']
        self.assertEqual(self.meta(first)['model'], 'gpt-6.2-astra')
        file = self.base / 'p'
        file.write_text('instant x')
        blocked = self.run_cli('start', '--task', 'side', '--new', '--fork', 'base', '--cwd', self.work,
                               '--prompt-file', file)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn('astra 的独立方案要从全新会话开始', blocked.stderr)
        forked = self.task_start('side', 'instant question', '--new', '--fork', 'base', '--model', 'gpt-6.2-sol')
        self.wait(forked)
        meta = self.meta(forked)
        self.assertEqual(meta['forked_from'], source)
        self.assertIsNone(meta['resumed_from'])
        self.assertNotEqual(meta['session_id'], source)
        forks = [r for r in self.wire() if r.get('method') == 'thread/fork']
        self.assertEqual([r['params']['threadId'] for r in forks], [source])
        again = self.task_start('base', 'instant second')
        self.wait(again)
        self.assertEqual(self.meta(again)['resumed_from'], source)  # the source task continues its own session
        more = self.task_start('side', 'instant follow-up')
        self.wait(more)
        self.assertEqual(self.meta(more)['resumed_from'], meta['session_id'])
        p = self.run_cli('start', '--task', 'base', '--fork', 'side', '--cwd', self.work, '--prompt-file', file)
        self.assertIn('--fork', p.stderr)
        p = self.run_cli('start', '--task', 'other', '--new', '--fork', 'nosuch', '--model', 'gpt-6.2-sol',
                         '--cwd', self.work, '--prompt-file', file)
        self.assertIn('not a task with a work session', p.stderr)
        p = self.run_cli('start', '--task', 'rev', '--new', '--fork', 'base', '--role', 'review', '--readonly',
                         '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)

    def test_work_runs_reuse_one_session_and_roll_over_when_context_is_large(self):
        first = self.task_start('fix', 'instant first', '--new')
        self.wait(first)
        second = self.task_start('fix', 'instant second')
        self.wait(second)
        self.assertEqual(self.meta(second)['resumed_from'], self.meta(first)['session_id'])
        self.assertEqual(self.meta(second)['parent_run'], first.name)
        big = self.task_start('fix', 'instant bigcontext')
        self.wait(big)
        fresh = self.task_start('fix', 'instant after rollover')
        self.wait(fresh)
        self.assertIsNone(self.meta(fresh)['resumed_from'])
        prompt = (fresh / 'prompt.md').read_text()
        self.assertIn('上下文已用 60%', prompt)
        self.assertIn('instant first', prompt)  # original brief carried over
        self.assertTrue(prompt.endswith('instant after rollover'))

    def test_concurrent_starts_of_one_task_admit_exactly_one(self):
        self.wait(self.task_start('race', 'instant seed', '--new'))
        file = self.base / 'hold'
        file.write_text('hold')
        procs = [subprocess.Popen([*CLI, 'start', '--task', 'race', '--cwd', self.work,
                                   '--prompt-file', file, '--allow-concurrent'], env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        outs = [p.communicate(timeout=15) + (p.returncode,) for p in procs]
        winners = [o for o in outs if o[2] == 0]
        losers = [o for o in outs if o[2] != 0]
        self.assertEqual((len(winners), len(losers)), (1, 1), outs)
        self.assertRegex(losers[0][1], 'busy|being started')
        run = Path(json.loads(winners[0][0])['run'])
        self.cli('stop', run)
        self.wait(run, 1)

    def test_review_is_fresh_and_sweep_archives_only_finished_codex_task_sessions(self):
        work = self.task_start('feat', 'instant impl', '--new')
        self.wait(work)
        review = self.task_start('feat', 'instant review\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。', '--role', 'review', '--readonly')
        self.wait(review)
        self.assertIsNone(self.meta(review)['resumed_from'])
        running = self.task_start('other', 'hold', '--new', '--allow-concurrent')
        foreign = 'user-desktop-session'
        (self.base / 'codex-home/sessions/2026/01/02').mkdir(parents=True)
        (self.base / f'codex-home/sessions/2026/01/02/rollout-{foreign}.jsonl').write_text('{}\n')
        self.env['CODEX_TASK_IDLE_HOURS'] = '0'
        dry = self.cli('sweep')
        self.assertIn('dry run: 2 session(s)', dry)
        self.assertEqual(self.location(self.meta(review)['session_id']), 'active')
        applied = self.cli('sweep', '--apply')
        self.assertIn('applied: 2 session(s)', applied)
        self.assertEqual(self.location(self.meta(review)['session_id']), 'archived')
        self.assertEqual(self.location(self.meta(work)['session_id']), 'archived')
        self.assertEqual(self.location(self.meta(running)['session_id']), 'active')
        self.assertEqual(self.location(foreign), 'active')
        self.assertIn('applied: 0 session(s)', self.cli('sweep', '--apply'))  # repeatable
        self.cli('stop', running)
        self.wait(running, 1)

    def test_close_archives_and_restart_continues_with_handoff(self):
        run = self.task_start('done', 'instant original brief', '--new')
        self.wait(run)
        p = self.run_cli('close', 'done')
        self.assertEqual(p.returncode, 0, p.stderr)
        sid = self.meta(run)['session_id']
        self.assertEqual(self.location(sid), 'archived')
        self.assertIn('done closed', self.cli('tasks'))
        p = self.run_cli('send', run, 'instant late fix')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('is archived', p.stderr)
        again = self.task_start('done', 'instant follow-up')
        self.wait(again)
        self.assertIsNone(self.meta(again)['resumed_from'])
        self.assertIn('上一会话已归档', (again / 'prompt.md').read_text())
        self.assertIn('done idle', self.cli('tasks'))

    def test_third_review_round_is_refused(self):
        self.wait(self.task_start('rev', 'instant impl', '--new'))
        for n in (1, 2):
            self.wait(self.task_start('rev', f'instant review {n}\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。', '--role', 'review', '--readonly'))
        file = self.base / 'p3'
        file.write_text('instant review 3\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。')
        p = self.run_cli('start', '--task', 'rev', '--role', 'review', '--readonly', '--cwd', self.work,
                         '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already had 2 review rounds', p.stderr)
        self.assertIn('--confirm', p.stderr)

    def test_failed_review_with_blank_or_missing_result_allows_retry(self):
        rule = '\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。'
        flags = ('--role', 'review', '--readonly')
        self.wait(self.task_start('review', 'instant first' + rule, '--new', *flags))
        failed = self.task_start('review', 'fail without result' + rule, *flags)
        self.wait(failed, 1)
        self.assertEqual(self.meta(failed)['status'], 'failed')
        self.assertTrue(self.meta(failed)['session_id'])
        self.assertEqual(json.loads(self.cli('progress', failed))['agent_message'], 'working')
        result = failed / 'result.md'
        self.assertEqual(result.read_text(), '')
        for contents in ('', ' \n\t', None):
            with self.subTest(contents=contents):
                if contents is None:
                    result.unlink()
                else:
                    result.write_text(contents)
                receipt = self.run_cli('attest', failed)
                self.assertNotEqual(receipt.returncode, 0)
                self.assertEqual(receipt.stdout, '')
                self.assertIn('NO_REVIEW_RESULT', receipt.stderr)
                with task_lock(failed.parent, 'review'):
                    self.assertEqual(plan_start(failed.parent, 'review', 'review', False, max_rounds=2),
                                     (None, None, ''))
        retry = self.task_start('review', 'instant retry' + rule, *flags)
        self.wait(retry)
        self.assertNotEqual(self.meta(retry)['session_id'], self.meta(failed)['session_id'])
        resumed = self.run_cli('send', failed, 'instant late conclusion')
        self.assertNotEqual(resumed.returncode, 0)
        self.assertIn('already had 2 review rounds', resumed.stderr)

    def test_completed_review_without_a_final_answer_counts_but_cannot_attest(self):
        rule = '\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。'
        task = 'review'
        flags = ('--role', 'review', '--readonly')
        run = self.task_start(task, 'done without result' + rule, '--new', *flags)
        self.assertEqual(self.wait(run), '')
        self.assertEqual(self.meta(run)['status'], 'done')
        result = run / 'result.md'
        for contents in ('', ' \n\t', None):
            with self.subTest(contents=contents):
                if contents is None:
                    result.unlink()
                else:
                    result.write_text(contents)
                receipt = self.run_cli('attest', run)
                self.assertNotEqual(receipt.returncode, 0)
                self.assertEqual(receipt.stdout, '')
                self.assertIn('NO_REVIEW_RESULT', receipt.stderr)
        self.wait(self.task_start(task, 'instant second' + rule, *flags))
        file = self.base / 'third-review'
        file.write_text('instant third' + rule)
        p = self.run_cli('start', '--task', task, *flags, '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already had 2 review rounds', p.stderr)

    def test_legacy_review_with_unphased_messages_can_attest(self):
        rule = '\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。'
        for mode in ('omitted', 'null'):
            with self.subTest(mode=mode):
                run = self.task_start(f'legacy-{mode}', f'legacy {mode}' + rule, '--new', '--role', 'review', '--readonly')
                self.assertEqual(self.wait(run), 'legacy conclusion')
                receipt = json.loads(self.cli('attest', run))
                self.assertEqual((receipt['status'], receipt['exit_code']), ('done', 0))

    def test_sweep_recovers_dead_review_before_archiving_and_counting_it(self):
        runs = self.base / 'runs'
        run = runs / 'review-run'
        run.mkdir(parents=True)
        sid = 'review-session'
        rollout = self.base / 'codex-home' / 'sessions' / f'rollout-{sid}.jsonl'
        rollout.parent.mkdir(parents=True)
        rollout.write_text('{}\n')
        meta = dict(task='review', role='review', readonly=True, status='running', session_id=sid,
                    pid=os.getpid(), pid_start_ticks=-1, started_unix=time.time())
        (run / 'meta.json').write_text(json.dumps(meta))
        events = [
            dict(method='item/completed', params=dict(threadId=sid, turnId='legacy',
                 item=dict(type='agentMessage', text='legacy conclusion'))),
            dict(method='turn/completed', params=dict(threadId=sid, turn=dict(id='legacy', status='completed'))),
            dict(method='item/completed', params=dict(threadId=sid, turnId='unfinished',
                 item=dict(type='agentMessage', text='unfinished progress'))),
        ]
        (run / 'events.jsonl').write_text(''.join(json.dumps(event) + '\n' for event in events))
        self.assertIn('would archive', self.cli('sweep'))
        self.assertEqual(self.meta(run), meta)
        self.assertFalse((run / 'result.md').exists())
        self.assertFalse((run / 'exit_code').exists())
        self.assertIn('applied: 1 session(s)', self.cli('sweep', '--apply'))
        self.assertEqual(self.wait(run, 1), 'legacy conclusion')
        self.assertEqual(self.location(sid), 'archived')
        receipt = json.loads(self.cli('attest', run))
        self.assertEqual((receipt['status'], receipt['exit_code']), ('failed', 1))
        with task_lock(runs, 'review'):
            with self.assertRaisesRegex(SystemExit, 'already had 1 review rounds'):
                plan_start(runs, 'review', 'review', False, max_rounds=1)

    def test_review_sends_count_once_when_session_has_a_result(self):
        rule = '\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。'
        flags = ('--role', 'review', '--readonly')
        failed = self.task_start('review', 'fail without result' + rule, '--new', *flags)
        self.wait(failed, 1)
        child = Path(json.loads(self.cli('send', failed, 'instant conclusion'))['run'])
        self.wait(child)
        extra = Path(json.loads(self.cli('send', child, 'fail with result\nadditional conclusion'))['run'])
        self.wait(extra, 1)
        sid = self.meta(failed)['session_id']
        self.assertEqual(self.meta(child)['session_id'], sid)
        self.assertEqual(self.meta(extra)['session_id'], sid)
        self.assertEqual(json.loads(self.cli('attest', child))['exit_code'], 0)
        self.assertEqual(json.loads(self.cli('attest', extra))['exit_code'], 1)
        second = self.task_start('review', 'fail with result' + rule, *flags)
        self.wait(second, 1)
        self.assertNotEqual(self.meta(second)['session_id'], sid)
        file = self.base / 'third-review'
        file.write_text('instant third' + rule)
        p = self.run_cli('start', '--task', 'review', *flags, '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already had 2 review rounds', p.stderr)

    def test_one_confirmation_round_after_two_reviews(self):
        rule = '\n假设实现有错，专找反例。按现实中会不会发生 × 影响多大排序。'
        self.wait(self.task_start('cf', 'instant impl', '--new'))
        file = self.base / 'early'
        file.write_text('instant confirm' + rule + '只审第二轮之后的修复点')
        p = self.run_cli('start', '--task', 'cf', '--role', 'review', '--readonly', '--confirm', '--cwd', self.work,
                         '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('only for the fixes', p.stderr)
        for n in (1, 2):
            self.wait(self.task_start('cf', f'instant review {n}' + rule, '--role', 'review', '--readonly'))
        weak = self.base / 'weak-confirm'
        weak.write_text('instant confirm' + rule)
        p = self.run_cli('start', '--task', 'cf', '--role', 'review', '--readonly', '--confirm', '--cwd', self.work,
                         '--prompt-file', weak)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('只审第二轮之后的修复点', p.stderr)
        for _ in range(2):
            failed = self.task_start('cf', 'fail without result' + rule + '只审第二轮之后的修复点',
                                     '--role', 'review', '--readonly', '--confirm')
            self.wait(failed, 1)
        run = Path(json.loads(self.cli('send', failed, 'instant confirm'))['run'])
        self.wait(run)
        self.assertTrue(self.meta(run)['confirm'])
        record = json.loads(self.cli('attest', run.name))
        self.assertEqual((record['schema'], record['role'], record['confirm'], record['readonly'], record['exit_code']),
                         ('codex-task-attest-v1', 'review', True, True, 0))
        import hashlib
        self.assertEqual(record['files']['existing'], hashlib.sha256(b'existing').hexdigest())
        self.assertIsInstance(record['tainted'], bool)  # the fixture's own wire file changes during a run
        # Historical send records omitted the child's confirmation flag.
        legacy = self.meta(run)
        legacy.pop('confirm')
        (run / 'meta.json').write_text(json.dumps(legacy))
        p = self.run_cli('start', '--task', 'cf', '--role', 'review', '--readonly', '--confirm', '--cwd', self.work,
                         '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('already had its confirmation round', p.stderr)

    def test_review_brief_needs_the_two_rules(self):
        self.wait(self.task_start('brief', 'instant impl', '--new'))
        file = self.base / 'weak'
        file.write_text('instant please review')
        p = self.run_cli('start', '--task', 'brief', '--role', 'review', '--readonly', '--cwd', self.work,
                         '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('假设实现有错', p.stderr)
        self.assertIn('假设实现有错，专找反例', self.cli('template', '--review'))

    def test_git_guard_refuses_commit_and_push_in_protected_repo(self):
        import os
        from task_resources import worker_environment
        self.assertTrue(worker_environment(os.environ)['PATH'].startswith(str(ROOT / 'git-guard')))
        other = self.base / 'other'
        subprocess.run(['git', 'init', '-q', other], check=True)
        env = dict(self.env, CODEX_TASK_PROTECTED_REPOS=str(self.work), GIT_AUTHOR_NAME='t',
                   GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        guard = str(ROOT / 'git-guard/git')
        def git(*args, cwd):
            return subprocess.run([guard, *args], cwd=cwd, env=env, capture_output=True, text=True)
        p = git('commit', '--allow-empty', '--no-verify', '-m', 'x', cwd=self.work)
        self.assertEqual(p.returncode, 1)
        self.assertIn('不提交', p.stderr)
        self.assertEqual(git('-C', str(self.work), 'push', cwd=other).returncode, 1)
        self.assertEqual(git('commit', '--allow-empty', '-m', 'x', cwd=other).returncode, 0)
        self.assertEqual(git('status', '--short', cwd=self.work).returncode, 0)

    def test_git_guard_protects_a_repo_whose_git_is_a_gitfile(self):
        # The real engine checkout has `.git` as a file pointing to the git dir elsewhere (--separate-git-dir).
        store, checkout = self.base / 'store.git', self.base / 'checkout'
        subprocess.run(['git', 'init', '-q', '--separate-git-dir', store, checkout], check=True)
        self.assertTrue((checkout / '.git').is_file())
        linked = self.base / 'linked'
        env = dict(self.env, CODEX_TASK_PROTECTED_REPOS=str(checkout), GIT_AUTHOR_NAME='t',
                   GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        guard = str(ROOT / 'git-guard/git')
        def git(*args, cwd):
            return subprocess.run([guard, *args], cwd=cwd, env=env, capture_output=True, text=True)
        self.assertEqual(subprocess.run(['git', 'commit', '-q', '--allow-empty', '-m', 'base'], cwd=checkout,
                                        env=env).returncode, 0)
        self.assertEqual(subprocess.run(['git', 'worktree', 'add', '-q', '--detach', linked], cwd=checkout,
                                        env=env).returncode, 0)
        for where in (checkout, linked):
            p = git('commit', '--allow-empty', '-m', 'x', cwd=where)
            self.assertEqual(p.returncode, 1, where)
            self.assertIn('不提交', p.stderr)

    def test_worker_cannot_start_runs_or_call_claude(self):
        import os
        env = dict(self.env, CODEX_TASK_WORKER='1')
        file = self.base / 'nested'
        file.write_text('instant nested')
        for args in (['start', '--task', 'nested', '--new', '--cwd', self.work, '--prompt-file', file],
                     ['send', 'some-run', 'x'], ['sweep', '--apply'], ['close', 'x']):
            p = subprocess.run([*CLI, *map(str, args)], env=env, capture_output=True, text=True,
                               timeout=15, stdin=subprocess.DEVNULL)
            self.assertNotEqual(p.returncode, 0, args)
            self.assertIn('Codex 任务内部', p.stderr)
        self.assertEqual(subprocess.run([*CLI, 'tasks'], env=env, capture_output=True,
                                        timeout=15).returncode, 0)  # read-only commands still work
        p = subprocess.run([ROOT / 'git-guard/claude', '-p', 'hi'], capture_output=True, text=True,
                           env=dict(os.environ, CODEX_TASK_BLOCK_CLAUDE='1'))
        self.assertEqual(p.returncode, 1)
        self.assertIn('不能调用 Claude Code', p.stderr)

    def test_sweep_archives_idle_untracked_threads_but_never_the_users(self):
        import os, sqlite3
        home = self.base / 'codex-home'
        index = self.base / 'codex-sqlite'
        index.mkdir()
        db = sqlite3.connect(index / 'state_5.sqlite')
        db.execute('create table threads (id text, thread_source text, updated_at int, updated_at_ms int, '
                   'rollout_path text, archived int)')
        old = time.time() - 3 * 86400
        threads = {'sub-old': ('subagent', old), 'none-old': (None, old), 'user-old': ('user', old),
                   'sub-recent': ('subagent', time.time()), 'sub-empty': ('subagent', old)}
        for sid, (source, t) in threads.items():
            rollout = home / 'sessions' / '2026' / '11' / f'rollout-{sid}.jsonl'
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text('' if sid == 'sub-empty' else '{}')
            os.utime(rollout, (t, t))
            db.execute('insert into threads values (?, ?, ?, ?, ?, 0)', (sid, source, int(t), int(t * 1000), str(rollout)))
        db.commit()
        db.close()
        self.env['CODEX_SQLITE_HOME'] = str(index)
        dry = self.cli('sweep')
        self.assertIn('sub-old', dry)
        self.assertIn('none-old', dry)
        self.assertNotIn('user-old', dry)
        self.assertNotIn('sub-recent', dry)
        self.assertEqual(self.location('sub-old'), 'active')  # dry run changes nothing
        self.cli('sweep', '--apply')
        self.assertNotIn('sub-empty', dry)  # an empty rollout cannot be archived: skipped, not retried hourly
        self.assertEqual([self.location(s) for s in threads], ['archived', 'archived', 'active', 'active', 'active'])

    def test_astra_brief_carries_no_claude_draft(self):
        file = self.base / 'design'
        file.write_text('instant 用户原话：……\n我的方案：先做 A 再做 B')
        p = self.run_cli('start', '--task', 'design', '--new', '--model', 'gpt-6.2-astra', '--cwd', self.work,
                         '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('我的方案', p.stderr)
        run = self.task_start('design2', 'instant 用户原话：要把审查做成代码约束。背景：……', '--new', '--model', 'gpt-6.2-astra')
        self.wait(run)

    def test_effort_is_always_high(self):
        file = self.base / 'xh'
        file.write_text('instant x')
        p = self.run_cli('start', '--task', 'xh', '--new', '--effort', 'xhigh', '--cwd', self.work, '--prompt-file', file)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('high', p.stderr)

    def test_worker_ssh_refuses_blocked_hosts(self):
        guard = str(ROOT / 'git-guard/ssh')
        for args in (['prod', 'true'], ['prod-root', 'id'], ['-o', 'ProxyJump=prod', 'x'], ['alice@prod', 'ls']):
            p = subprocess.run([guard, *args], capture_output=True, text=True, timeout=10,
                               env=dict(os.environ, CODEX_TASK_BLOCKED_SSH='prod*'))
            self.assertEqual(p.returncode, 1, args)
            self.assertIn('不允许 Codex 连接', p.stderr)
        p = subprocess.run([guard, '-V'], capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0)  # anything else reaches the real ssh

    def test_without_a_policy_file_nothing_is_enforced(self):
        self.env['CODEX_TASK_POLICY'] = str(self.base / 'no-policy.json')
        self.wait(self.task_start('free', 'instant impl', '--new', '--effort', 'medium'))
        for n in (1, 2, 3):  # no phrases required, no round limit
            self.wait(self.task_start('free', f'instant review {n}', '--role', 'review', '--readonly'))
        self.wait(self.task_start('free-design', 'instant 我的方案：A', '--new', '--model', 'gpt-6.2-astra'))
        self.assertIn('## 目标', self.cli('template'))
        from task_resources import worker_environment
        old = os.environ['CODEX_TASK_POLICY']
        os.environ['CODEX_TASK_POLICY'] = self.env['CODEX_TASK_POLICY']
        try:
            env = worker_environment(os.environ)
        finally:
            os.environ['CODEX_TASK_POLICY'] = old
        self.assertEqual((env['CODEX_TASK_PROTECTED_REPOS'], env['CODEX_TASK_BLOCKED_SSH'], env['CODEX_TASK_BLOCK_CLAUDE']),
                         ('', '', ''))

    def test_workspace_write_sandbox_and_task_directory(self):
        ops = self.base / 'ops'
        ops.mkdir()
        (ops / 'live-release').mkdir()
        policy = self.base / 'ww-policy.json'
        policy.write_text(json.dumps(dict(sandbox='workspace-write', network_access=True, ops_root=str(ops))))
        self.env['CODEX_TASK_POLICY'] = str(policy)
        run = self.task_start('opsjob', 'instant write a script', '--new', '--add-dir', ops / 'opsjob')
        self.wait(run)
        meta = self.meta(run)
        self.assertEqual((meta['sandbox'], meta['network_access'], meta['writable_roots']),
                         ('workspace-write', True, [str((ops / 'opsjob').resolve())]))
        self.assertEqual(meta['reported_sandbox_policy']['type'], 'workspaceWrite')
        self.assertTrue((ops / 'opsjob').is_dir())
        for bad in (ops, ops / 'live-release', ops / 'other-task', self.base / 'elsewhere' / 'opsjob'):
            file = self.base / 'p-bad'
            file.write_text('instant x')
            p = self.run_cli('start', '--task', 'opsjob', '--cwd', self.work, '--prompt-file', file, '--add-dir', bad)
            self.assertNotEqual(p.returncode, 0, bad)
            self.assertIn('--add-dir 只能是', p.stderr)
        # a server that grants less than asked is refused, not silently accepted
        (self.work / 'narrow-sandbox').touch()
        file = self.base / 'p-narrow'
        file.write_text('instant x')
        p = self.run_cli('start', '--task', 'opsjob2', '--new', '--cwd', self.work, '--prompt-file', file,
                         '--add-dir', ops / 'opsjob2')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('sandbox differs', p.stdout)

    def test_deny_read_uses_a_permission_profile(self):
        ops = self.base / 'ops'
        ops.mkdir()
        policy = self.base / 'deny-policy.json'
        policy.write_text(json.dumps(dict(sandbox='workspace-write', network_access=True, ops_root=str(ops),
                                          deny_read=['~/.ssh', '/etc/secret'])))
        self.env['CODEX_TASK_POLICY'] = str(policy)
        run = self.task_start('dr', 'instant x', '--new', '--add-dir', ops / 'dr')
        self.wait(run)
        profile = json.loads((self.work / 'profile.json').read_text())
        self.assertEqual(profile['extends'], ':workspace')
        self.assertEqual(profile['filesystem'], {os.path.expanduser('~/.ssh'): 'deny', '/etc/secret': 'deny'})
        self.assertEqual(profile['workspace_roots'], {str((ops / 'dr').resolve()): True})
        self.assertTrue(profile['network']['enabled'])
        self.assertEqual(self.meta(run)['reported_sandbox_policy']['type'], 'workspaceWrite')
        from task_resources import worker_environment
        with unittest.mock.patch.dict(os.environ, CODEX_TASK_POLICY=str(policy), SSH_AUTH_SOCK='/tmp/agent'):
            self.assertNotIn('SSH_AUTH_SOCK', worker_environment(os.environ))
        mask = self.meta(run)['resources']['path_mask']
        if not mask['mechanism'].startswith('PrivateUsers'):
            self.assertEqual(mask['status'], 'profile')

    def test_max_concurrent_refuses_one_more(self):
        policy = self.base / 'mc-policy.json'
        policy.write_text(json.dumps(dict(max_concurrent=1)))
        self.env['CODEX_TASK_POLICY'] = str(policy)
        run = self.task_start('busy1', 'hold', '--new')
        file = self.base / 'p-mc'
        file.write_text('instant x')
        p = self.run_cli('start', '--task', 'busy2', '--new', '--cwd', self.work, '--prompt-file', file,
                         '--allow-concurrent')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('达到上限 1', p.stderr)
        # Gemini runs are read-only and light: they are not limited and do not count
        self.env['AGY_BIN'] = str(ROOT / 'tests/fake_agy.py')
        self.env['TMPDIR'] = str(self.base)
        plain = self.base / 'plain'                      # the work repo has no commit to snapshot yet
        plain.mkdir()
        p = self.run_cli('start', '--engine', 'gemini', '--task', 'busy3', '--new', '--cwd', plain,
                         '--prompt-file', file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.wait(Path(json.loads(p.stdout)['run']))
        self.cli('stop', run)
        self.wait(run, 1)
        held = self.base / 'p-hold'
        held.write_text('hold')
        p = self.run_cli('start', '--engine', 'gemini', '--task', 'busy4', '--new', '--cwd', plain, '--prompt-file', held)
        gemini = Path(json.loads(p.stdout)['run'])
        self.wait(self.task_start('busy2', 'instant x', '--new'))   # a running Gemini run takes no Codex slot
        (self.base / 'agy-gate').touch()
        self.wait(gemini)

    def test_add_dir_needs_workspace_write(self):
        file = self.base / 'p-full'
        file.write_text('instant x')
        p = self.run_cli('start', '--task', 'full', '--new', '--cwd', self.work, '--prompt-file', file,
                         '--add-dir', self.base / 'full')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('只在策略 sandbox=workspace-write', p.stderr)

    def test_close_refuses_running_task(self):
        run = self.task_start('live', 'hold', '--new')
        p = self.run_cli('close', 'live')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('still has running runs', p.stderr)
        self.assertEqual(self.location(self.meta(run)['session_id']), 'active')
        self.cli('stop', run)
        self.wait(run, 1)

