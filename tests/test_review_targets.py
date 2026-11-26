import json
from pathlib import Path
import tempfile
import unittest

import conftest  # noqa: F401
from task_audit import summarize
from task_report import review_groups
from task_shell import analyze


class ReviewTargets(unittest.TestCase):
    def lines(self, cmd, *, cwd='/work', receipts=None):
        findings = analyze(cmd, cwd, '/work')
        record = dict(command=cmd, findings=findings, exit_code=0, target_receipts=receipts or {})
        git = {'branch': {'before': 'main', 'after': 'main'}}
        return '\n'.join(review_groups(dict(commands=[record], git=git), False, '/work')[1])

    def test_service_operands(self):
        text = self.lines('unit=test.service; if true; then systemctl --user stop "$unit" other.slice; fi; '
                          'systemctl -H host restart --no-block net.service; systemctl --user daemon-reload')
        for part in ('stop test.service, other.slice；条件执行', 'remote:host (restart net.service)',
                     'daemon-reload 用户管理器'):
            self.assertIn(part, text)
        self.assertIn('stop 目标未解析', self.lines('systemctl --user stop "$missing"'))
        self.assertIn('临时单元 fixture.service；slice tests.slice', self.lines(
            'systemd-run --slice tests.slice -p CPUWeight=20 -u fixture.service true --unit other'))
        self.assertIn('自动命名，目标未解析', self.lines('systemd-run --scope echo --unit other'))
        self.assertIn('run-123.scope', self.lines('systemd-run --scope true', receipts={'units': ['run-123.scope']}))

    def test_python_conditional_and_unresolved(self):
        cmd = """python3 - <<'PYCODE'
import subprocess
for unit in ('a.slice', 'b.slice'):
 if ok:
  subprocess.run(['systemctl', '--user', 'stop', unit])
subprocess.run(['systemctl', '--user', 'start', unit])
PYCODE"""
        text = self.lines(cmd)
        self.assertIn('(stop a.slice, b.slice；条件执行)', text)
        self.assertIn('(start 目标未解析（unit）)', text)
        self.assertNotIn('start a.slice', text)
        self.assertIn('目标未解析（$u，fixture<UUID>.slice）', self.lines(
            'u=fixture$(cat /proc/sys/kernel/random/uuid | tr -d -).slice\nsystemctl stop "$u"'))

    def test_repo_refs_hosts_paths(self):
        self.assertIn('仓库 /work；分支 main（前后快照）', self.lines('git commit -m x'))
        temp = self.lines('git -C /tmp/fixture commit -m x; git -C /tmp/fixture branch -D topic')
        self.assertIn('仓库 /tmp/fixture；分支目标未解析', temp)
        self.assertIn('仓库 /tmp/fixture；topic', temp)
        self.assertNotIn('分支 main', temp)
        self.assertIn('分支 scratch（命令输出）', self.lines('git -C /tmp/fixture commit -m x',
                                                     receipts={'branches': ['scratch']}))
        mixed = self.lines('git commit -m a; git -C /tmp/b commit -m b', receipts={'branches': ['a', 'b']})
        self.assertIn('分支目标未解析', mixed)
        self.assertIn('提交输出中的分支 a, b', mixed)
        self.assertNotIn('分支 main', mixed)
        self.assertIn('远端 origin', self.lines('git push origin topic'))
        self.assertIn('主机 prod-root', self.lines("ssh prod-root 'cat /x'"))
        self.assertIn('(/etc/log；条件执行)', self.lines('cd /etc && echo hi > log'))
        self.assertIn('(792)', self.lines('kill -TERM 792'))

    def test_recorded_log_evidence(self):
        def replay(producer, reader, out, between=()):
            with tempfile.TemporaryDirectory() as tmp:
                r = Path(tmp)
                items = [(producer, ''), *between, (reader, out)]
                events = [dict(method='item/completed', params=dict(item=dict(type='commandExecution',
                          id=str(i), command=c, cwd='/work', exitCode=0, aggregatedOutput=o)))
                          for i, (c, o) in enumerate(items)]
                (r/'events.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events))
                return summarize(r, {'cwd': '/work'})['commands'][0]['findings']
        producer = 'systemd-run --user true > fixture.log 2>&1'
        marker = 'Running as unit: run-abc.service\n'
        for reader, between, expected in (
            ('cat fixture.log', [], 'run-abc.service'), ('cat another.log', [], None),
            ('cat fixture.log other.log', [], None), ('cat fixture.log', [('echo hi > fixture.log', '')], None),
            ("ssh host 'cat /work/fixture.log'", [], None),
        ):
            with self.subTest(reader=reader, between=between):
                findings = replay(producer, reader, marker, between)
                f = next(f for f in findings if f['rule'] == 'systemd-run')
                self.assertEqual(f.get('observed_unit'), expected)
        producer = """python3 - >fixture.log <<'PYCODE'
import json, subprocess
name=json.loads(blob)['resources']['unit']
subprocess.run(['systemctl','stop',name])
PYCODE"""
        findings = replay(producer, 'cat fixture.log', '== resources\n{\n "unit": "fixture.service",\n}\n')
        control = next(f for f in findings if f['rule'] == 'systemctl')
        self.assertIn('JSON → resources.unit', control['detail'])
        self.assertEqual(control['observed_unit'], 'fixture.service')
