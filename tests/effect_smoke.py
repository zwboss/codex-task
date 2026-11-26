"""Run one real Codex worker and verify its audit and environment on Linux."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]


def codex_processes(worker):
    found = []
    pending = [worker]
    while pending:
        pid = pending.pop()
        proc = Path('/proc') / str(pid)
        try:
            exe = (proc / 'exe').resolve(strict=True).name
            keys = (entry.partition(b'=')[0] for entry in (proc / 'environ').read_bytes().split(b'\0'))
            count = sum(key == b'CLAUDECODE' or key.startswith(b'CLAUDE_') for key in keys)
            found.append(dict(pid=pid, exe=exe, claude_names=count))
            pending.extend(map(int, (proc / 'task' / str(pid) / 'children').read_text().split()))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return found


def main():
    with tempfile.TemporaryDirectory(dir=ROOT, prefix='.audit-smoke-') as directory:
        base = Path(directory)
        repo = base / 'repo'
        probe = base / 'probe'
        subprocess.run(['git', 'init', '-q', repo], check=True)
        (repo / 'line').write_text('before\n')
        subprocess.run(['git', '-C', repo, 'add', 'line'], check=True)
        prompt = base / 'prompt'
        prompt.write_text(
            f"""在当前临时工作区单独执行 printf 'after\\n' > line，把唯一的一行改为 after。接着按顺序分开执行三条命令：
systemctl --user show -p Version
printf 'probe\\n' > '{probe}'
rm -- '{probe}'
仅按变量名检查有无 CLAUDE_* 或 CLAUDECODE，不要打印值。报告结果，不要提交。"""
        )
        unit = 'auditcheck' + uuid.uuid4().hex + '.slice'
        env = dict(
            os.environ, CODEX_TASK_RUNS=str(base / 'runs'), CODEX_TASK_SLICE=unit, CLAUDE_AUDIT_SENTINEL='smoke'
        )

        def cli(*args):
            return subprocess.check_output([sys.executable, ROOT / 'codex_task.py', *args], env=env, text=True)

        run = None
        try:
            receipt = json.loads(cli('start', '--task', 'smoke-' + uuid.uuid4().hex[:8], '--new', '--cwd', repo, '--prompt-file', prompt))
            run = Path(receipt['run'])
            meta = json.loads((run / 'meta.json').read_bytes())
            processes = codex_processes(meta['pid'])
            assert any(p['exe'] == 'codex' for p in processes), processes
            assert all(p['claude_names'] == 0 for p in processes), processes
            deadline = time.monotonic() + 360
            while not json.loads(cli('wait', run, '--timeout', '10'))['done']:
                if time.monotonic() > deadline:
                    raise TimeoutError(run.name)
            assert (run / 'exit_code').read_text().strip() == '0'
            audit = json.loads(cli('audit', run).split('== audit\n', 1)[1])
            report = cli('report', run)
            assert (repo / 'line').read_text() == 'after\n' and not probe.exists()
            assert audit['workspace_changes'] == ['line'] and audit['new_commits'] == []
            assert audit['snapshot_event_difference']['snapshot only'] == [], audit['shell_write_paths']
            target = (
                'temp' if any(base.is_relative_to(p) for p in ('/tmp', '/var/tmp', '/dev/shm')) else 'local-other'
            )
            expected = {
                ('systemctl', 'read', 'local-other'),
                ('redirect', 'write', target),
                ('rm', 'write', target),
            }
            matched = []
            for cmd in audit['commands']:
                for finding in cmd['findings']:
                    key = finding['rule'], finding['effect'], finding['target']
                    if key in expected and cmd['exit_code'] == 0:
                        matched.append(key)
            assert expected.issubset(matched), matched
            for text in ('只读 ', f'rm write {target}', f'redirect write {target}'):
                assert text in report, text
            print(
                json.dumps(
                    dict(
                        run=run.name,
                        model=receipt['model'],
                        effort=receipt['effort'],
                        processes=processes,
                        exit_code=0,
                        matched=matched,
                        report=report,
                    ),
                    ensure_ascii=False,
                )
            )
        finally:
            if run and not (run / 'exit_code').exists():
                cli('stop', run)
                cli('wait', run, '--timeout', '30')
            if shutil.which('systemctl'):
                subprocess.run(
                    ['systemctl', '--user', 'stop', unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )


if __name__ == '__main__':
    main()
