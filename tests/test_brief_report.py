import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import conftest  # noqa: F401
from task_io import save
from task_lifecycle import handoff
from task_report import review_groups
from task_results import brief_text, read_brief, write_brief
from test_runner import Harness


class BriefTests(unittest.TestCase):
    def test_structured_headings_ignore_fenced_examples(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            answer = ('## 结论\n可交付\n\n```md\n## 未验证边界\n伪标题\n```\n\n'
                      '## 改动摘要 ##\n实现说明\n\n~~~\n## 前提变动\n另一个伪标题\n~~~\n\n'
                      '## 前提变动\n无\n\n## 未验证边界\n未测外部服务\n')
            result = run / 'result.md'
            result.write_text(answer, encoding='utf-8')
            write_brief(run)
            brief = json.loads((run / 'brief.json').read_text())
            self.assertTrue(brief['structured'])
            self.assertFalse(brief['truncated'])
            self.assertEqual(brief['result_sha256'], hashlib.sha256(answer.encode()).hexdigest())
            self.assertEqual(brief['result_bytes'], len(answer.encode()))
            self.assertTrue(brief['sections']['conclusion'].startswith('可交付'))
            self.assertIn('## 未验证边界\n伪标题', brief['sections']['conclusion'])
            self.assertEqual(brief['sections']['assumption_diff'], '无')
            self.assertEqual(brief['sections']['unverified'], '未测外部服务')
            self.assertEqual(result.read_text(), answer)

    def test_oversized_section_does_not_hide_later_headings(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / 'result.md').write_text('## 结论\n' + '字' * 30000 + '\n## 前提变动\n无')
            brief = read_brief(run)
            self.assertTrue(brief['truncated'])
            self.assertLessEqual(len(brief['sections']['conclusion'].encode()), 1024)
            self.assertEqual(brief['sections']['assumption_diff'], '无')

    def test_small_unstructured_brief_keeps_head_and_tail_within_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / 'result.md').write_text('开头线索\n' + '正文' * 1500 + '\n结尾线索', encoding='utf-8')
            brief = read_brief(run)
            for limit in range(81):
                text = brief_text(brief, limit=limit)
                self.assertLessEqual(len(text.encode()), limit)
                self.assertNotIn('\ufffd', text)
            text = brief_text(brief, limit=80)
            self.assertIn('开头线索', text)
            self.assertIn('结尾线索', text)

    def test_handoff_uses_bounded_brief_and_recovers_from_bad_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            result = run / 'result.md'
            result.write_text('## 结论\n初稿')
            write_brief(run)
            cached = (run / 'brief.json').read_bytes()
            result.write_text('## 结论\n新结论\n## 前提变动\n无\n## 无关段落\n' + '噪' * 20000)
            text = handoff(run, {}, '原任务', '会话归档')
            self.assertIn('新结论', text)
            self.assertIn('## 前提变动\n无', text)
            self.assertNotIn('初稿', text)
            self.assertNotIn('噪', text)
            self.assertEqual((run / 'brief.json').read_bytes(), cached)

    def test_handoff_reports_host_verification_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / 'result.md').write_text('## 结论\n模型自报通过。', encoding='utf-8')
            save(run / 'verify.json', dict(version=1, status='failed', passed=0, total=1,
                                           checks=[dict(id='v1', status='failed', exit_code=4)]))
            text = handoff(run, {}, '原任务', '会话归档')
            self.assertIn('模型自报通过', text)
            self.assertIn('宿主验真：verify=failed passed=0/1', text)


class ReportTests(Harness):
    def history(self, answer, *, commands=0):
        run = Path(self.env['CODEX_TASK_RUNS']) / 'history'
        run.mkdir(parents=True)
        save(run / 'meta.json', dict(cwd=str(self.work), git=False, readonly=True, readonly_audit_version=2,
                                    status='done', exit_code=0, started_unix=1, ended_unix=2))
        for name in ('before', 'after'):
            save(run / f'{name}.json', dict(files={}, head='no-git'))
        (run / 'exit_code').write_text('0\n')
        (run / 'result.md').write_text(answer, encoding='utf-8')
        with (run / 'events.jsonl').open('w') as events:
            for i in range(commands):
                item = dict(type='commandExecution', id=str(i), exitCode=3,
                            command='cp file /etc/example-' + str(i) + ' #' + '审' * 180)
                print(json.dumps(dict(method='item/completed', params=dict(item=item))), file=events)
        return run

    def test_fallback_resources_and_expanded_exceptions(self):
        run = self.history('完成')
        meta = json.loads((run / 'meta.json').read_text())
        mask = dict(status='degraded', mechanism='none', requested=['/example'], effective=[],
                    detail='user manager unavailable')
        usage = dict(memory_peak_bytes=None, cpu_seconds='unknown')
        fallback = dict(mode='fallback', nice=10, cpu_policy='none', path_mask=mask, usage=usage,
                        service_result='success', memory_events={'oom_kill': 0})
        meta['resources'] = fallback
        save(run / 'meta.json', meta)
        report = self.cli('report', run)
        self.assertEqual([line for line in report.splitlines() if 'resources' in line],
                         ['resources=fallback nice=10 path_mask=degraded'])
        for noise in ('cpu_policy=none', 'user manager unavailable', 'unverified /example', 'usage memory_peak_bytes'):
            self.assertNotIn(noise, report)
        full = self.cli('report', '--full', run)
        self.assertEqual(json.JSONDecoder().raw_decode(full.split('== resources\n')[1])[0], fallback)

        for update, evidence in (
            (dict(mode='systemd'), 'systemd '),
            (dict(service_result='oom-kill'), 'service_result=oom-kill'),
            (dict(service_result='timeout'), 'service_result=timeout'),
            (dict(memory_events={'oom_kill': 1}), 'oom_kill=1'),
            (dict(memory_events={'high': 2}), 'high=2'),
            (dict(cpu_limit_detail='cpu controller unavailable'), 'cpu controller unavailable'),
            (dict(path_mask=dict(mask, effective=['/example'])), '  masked /example'),
            (dict(usage={'memory_peak_bytes': 0}), 'memory_peak_bytes=0'),
            (dict(usage={'cpu_usage_usec': 12}), 'cpu_usage_usec=12'),
        ):
            with self.subTest(update=update):
                meta['resources'] = {**fallback, **update}
                save(run / 'meta.json', meta)
                report = self.cli('report', run)
                for fragment in ('== resources\n', 'cpu_policy=none', 'usage memory_peak_bytes=', evidence):
                    self.assertIn(fragment, report)

    def test_local_refs_are_quiet_until_attention_or_remote_review_is_needed(self):
        run = self.history('完成')
        commands = [f'python script_{i}.py' for i in range(100)]
        for extra, alert in (('', ''), ('cp file /etc/example', '#101 cp write'),
                             ('ssh example.test tool', '#101 remote program unknown')):
            with self.subTest(extra=extra):
                with (run / 'events.jsonl').open('w') as events:
                    for i, cmd in enumerate(commands + ([extra] if extra else [])):
                        item = dict(type='commandExecution', id=str(i), exitCode=0, command=cmd)
                        print(json.dumps(dict(method='item/completed', params=dict(item=item))), file=events)
                report = self.cli('report', run)
                header, body = report.split('\n', 1)
                self.assertIn('本地未判定 100', header)
                refs = '本地未判定  python ' + ','.join(f'#{i}' for i in range(1, 101))
                if extra:
                    self.assertIn(alert, body)
                    self.assertIn(refs, body)
                else:
                    self.assertTrue(header.startswith('需关注 0 / 远端未判定 0 / '))
                    self.assertNotIn('本地未判定', body)
                    for output in (self.cli('audit', run), self.cli('report', '--full', run)):
                        audit = json.JSONDecoder().raw_decode(output.split('== audit\n')[1])[0]
                        self.assertEqual([c['command'] for c in audit['commands']], commands)
                        self.assertIn(refs, review_groups(audit, True)[1])

    def test_workspace_preview_precedes_audit_and_long_brief(self):
        run = self.history('完成' * 10000, commands=150)
        files = {f'change-{i}': {'status': '??'} for i in range(6)}
        save(run / 'after.json', dict(files=files, head='no-git'))
        report = self.cli('report', run)
        lines = report.splitlines()
        for field in ('status=done', 'exit_code=0', 'workspace_changes=6'):
            self.assertIn(field, lines[1])
        self.assertIn('verify=unrecorded', lines[2])
        self.assertEqual(lines[3:8], [f'  change-{i}  [new]' for i in range(5)])
        self.assertIn('+1 paths (audit)', lines[8])
        self.assertIn('#1 cp write', report)
        self.assertLessEqual(len(report.encode()), 8192)

    def test_budget_covers_entire_utf8_stdout_full_keeps_original(self):
        answer = '开头线索\n' + ('中间内容' * 4500) + '\n结尾线索'
        self.assertGreater(len(answer.encode()), 50 * 1024)
        run = self.history(answer, commands=150)
        save(run / 'verify.json', dict(version=1, status='failed', passed=0, total=1,
                                       checks=[dict(id='v1', status='failed', exit_code=9, log='verify/v1.log')]))
        report = self.cli('report', run)
        self.assertLessEqual(len(report.encode('utf-8')), 8192)
        self.assertNotIn('\ufffd', report)
        for fragment in ('status=done', '只读未证实', 'verify=failed', 'v1 failed exit=9', 'MCP 调用 0',
                         '#1 cp write', '项，见 `audit`', '开头线索', '省略', '结尾线索',
                         '`report --full`', str(run / 'result.md')):
            self.assertIn(fragment, report)
        full = self.cli('report', '--full', run)
        self.assertIn(answer, full)
        self.assertIn('/etc/example-149', full)
        self.assertIn(str(run / 'verify/v1.log'), full)
        self.assertFalse((run / 'brief.json').exists())

    def test_corrupt_brief_and_forged_verification_are_ignored(self):
        answer = '  模型自报通过。\n'
        run = self.history(answer)
        (run / 'brief.json').write_text('{broken')
        self.assertEqual(read_brief(run)['excerpt'], answer)
        self.assertIn(answer, self.cli('report', run))
        self.assertEqual((run / 'brief.json').read_text(), '{broken')
        write_brief(run)
        brief = json.loads((run / 'brief.json').read_text())
        brief['verification'] = dict(status='passed', passed=1, total=1)
        save(run / 'brief.json', brief)
        save(run / 'verify.json', dict(version=1, status='failed', passed=0, total=1,
                                       checks=[dict(id='v1', status='failed', exit_code=4)]))
        self.assertEqual(read_brief(run)['verification']['status'], 'failed')
        self.assertIn('verify=failed passed=0/1', self.cli('report', run))

    def test_long_audit_rows_keep_reference_rule_exit_and_preview(self):
        answer = '## 结论\n' + '结' * 1000 + '\n## 改动摘要\n' + '改' * 1000
        run = self.history(answer)
        with (run / 'events.jsonl').open('w') as events:
            for i in range(80):
                item = dict(type='commandExecution', id=str(i), exitCode=3,
                            command='cp file /etc/' + '长' * 800 + str(i))
                print(json.dumps(dict(method='item/completed', params=dict(item=item))), file=events)
        report = self.cli('report', run)
        self.assertLessEqual(len(report.encode('utf-8')), 8192)
        self.assertNotIn('\ufffd', report)
        self.assertIn('#1 cp write local-other', report)
        self.assertIn('exit=3  cp file /etc/', report)
        self.assertIn('另有 ', report)
        self.assertIn('项，见 `audit`', report)
        self.assertIn('## 结论', report)
        self.assertIn('## 改动摘要', report)

    def test_long_snapshot_path_keeps_its_reference(self):
        run = self.history('## 结论\n' + '字' * 1500)
        path = 'somewhere/' + '目录/' * 1200 + 'changed'
        save(run / 'after.json', dict(files={path: {'status': '??'}}, head='no-git'))
        report = self.cli('report', run)
        self.assertIn('#S1 snapshot/fileChange snapshot only project exit=n/a  somewhere/', report)
        self.assertIn('## 结论', report)
        self.assertNotIn('\ufffd', report)
        self.assertLessEqual(len(report.encode()), 8192)

    def test_audit_rows_use_space_before_brief(self):
        run = self.history('开头线索\n' + '正文' * 1500 + '\n结尾线索', commands=33)
        report = self.cli('report', run)
        self.assertLessEqual(len(report.encode()), 8192)
        self.assertNotIn('\ufffd', report)
        for number in range(1, 34):
            self.assertIn(f'#{number} cp write local-other', report)
        self.assertNotIn('项，见 `audit`', report)
        self.assertIn('开头线索', report)
        self.assertIn('结尾线索', report)
