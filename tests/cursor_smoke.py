"""Exercise Monitor detach/resume against a real app-server and transient service."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]


def main():
    with tempfile.TemporaryDirectory(prefix='cursor-smoke-') as directory:
        base = Path(directory)
        repo = base / 'repo'
        subprocess.run(['git', 'init', '-q', repo], check=True)
        prompt = base / 'prompt'
        prompt.write_text(
            '在当前临时仓库创建一行内容为 ok 的 check.txt。先发一条简短的阶段消息，再创建文件，验证后简短回复。'
        )
        unit = 'cursorcheck' + uuid.uuid4().hex + '.slice'
        env = dict(os.environ, CODEX_TASK_RUNS=str(base / 'runs'), CODEX_TASK_SLICE=unit)
        cli = [sys.executable, str(ROOT / 'codex_task.py')]

        def call(*args):
            return subprocess.check_output([*cli, *args], env=env, text=True, timeout=60)

        proc = subprocess.Popen(
            [*cli, 'start', '--task', 'smoke-' + uuid.uuid4().hex[:8], '--new', '--watch', '--cursor', 'monitor', '--cwd', repo, '--prompt-file', prompt],
            stdout=subprocess.PIPE,
            env=env,
        )
        run = None
        try:
            receipt = json.loads(proc.stdout.readline())
            assert receipt['started'], receipt
            run = Path(receipt['run'])
            first = proc.stdout.readline().decode()
            assert 'turn: started' in first, first
            proc.send_signal(signal.SIGTERM)
            # Drain the same buffered reader to preserve any extra lines in its buffer.
            before = (first + proc.stdout.read().decode()).splitlines()
            proc.wait(timeout=10)
            assert proc.returncode == -signal.SIGTERM
            meta = json.loads((run / 'meta.json').read_bytes())
            assert not (run / 'exit_code').exists()
            os.kill(meta['pid'], 0)
            deadline = time.monotonic() + 360
            while not (run / 'exit_code').exists():
                if time.monotonic() > deadline:
                    raise TimeoutError(run)
                time.sleep(0.2)
            after = call('watch', run, '--cursor', 'monitor').splitlines()
            replay = call('watch', run, '--from-start').splitlines()
            messages = lambda lines: [line.split(' ', 1)[1] for line in lines]
            assert after and messages(before + after) == messages(replay), (before, after, replay)
            assert after[-1].split(' ', 1)[1].startswith('end: exit_code=0')
            assert not call('watch', run, '--cursor', 'monitor')
            assert (repo / 'check.txt').read_text().strip() == 'ok'
            report = call('report', run)
            full = call('report', '--full', run)
            resources = json.loads((run / 'meta.json').read_bytes())['resources']
            usage = resources['usage']
            for key in ('memory_peak_bytes', 'pids_peak', 'cpu_usage_usec', 'cpu_seconds', 'average_cores'):
                assert usage[key] > 0 and key in full, key
            assert usage['swap_peak_bytes'] >= 0
            assert 'memory_peak_bytes=' in report and 'average_cores=' in report, report
            print(
                json.dumps(
                    dict(
                        run=run.name,
                        model=receipt['model'],
                        effort=receipt['effort'],
                        policy=resources['cpu_policy'],
                        usage=usage,
                        worker_pid=meta['pid'],
                        first=before,
                        resumed=after,
                        replay=messages(replay),
                        third_attach_lines=0,
                        report=report,
                    ),
                    indent=2,
                    ensure_ascii=False,
                )
            )
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            if run and not (run / 'exit_code').exists():
                call('stop', run)
                call('wait', run, '--timeout', '30')
            if shutil.which('systemctl'):
                subprocess.run(
                    ['systemctl', '--user', 'stop', unit], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )


if __name__ == '__main__':
    main()
