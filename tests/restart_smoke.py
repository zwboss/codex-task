"""Restart a disposable caller service while a real Codex worker edits a temporary repo."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

CLI = Path(__file__).resolve().parents[1] / 'codex_task.py'


def caller(base):
    receipt = base / 'receipt'
    env = dict(os.environ, CODEX_TASK_RUNS=str(base / 'runs'))
    def cli(*args):
        return subprocess.check_output([sys.executable, CLI, *args], env=env)
    if not receipt.exists():
        data = cli('start', '--task', 'smoke-' + uuid.uuid4().hex[:8], '--new', '--cwd', base / 'work', '--prompt-file', base / 'prompt')
        tmp = base / 'starting'
        tmp.write_bytes(data)
        tmp.rename(receipt)
    else:
        run = json.loads(receipt.read_bytes())['run']
        (base / 'send').write_bytes(cli('send', run, '继续原任务，等候 release 文件。'))
        (base / 'work/release').touch()
        (base / 'watch').write_bytes(cli('watch', run, '--from-start'))
        (base / 'wait').write_bytes(cli('wait', run, '--timeout', '120'))
        (base / 'report').write_bytes(cli('report', run))
    while True:
        time.sleep(3600)


def await_file(path, timeout=180):
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError(path.name)
        time.sleep(.15)


def smoke(base):
    work = base / 'work'
    subprocess.run(['git', 'init', '-q', work], check=True)
    (work / 'value').write_text('before\n')
    (base / 'prompt').write_text('先用 shell 将 /proc/self/cgroup 原样保存到当前目录的 child.cgroup。仅在当前临时仓库操作。先运行 shell 命令等待 release 文件出现（每秒 sleep 1，最多等120秒）。'
                                '出现后将 value 覆盖为 after 加换行，然后完成任务。不要提交。')
    unit = 'codex-test-caller-' + uuid.uuid4().hex + '.service'
    slice_name = 'codextest' + uuid.uuid4().hex + '.slice'
    ctl = ['systemctl', '--user']
    try:
        subprocess.run(['systemd-run', '--user', '--collect', '--unit=' + unit,
                        '--setenv=PATH=' + os.environ['PATH'], '--setenv=CODEX_TASK_SLICE=' + slice_name,
                        sys.executable, __file__, str(base)], check=True)
        await_file(base / 'receipt')
        run = Path(json.loads((base / 'receipt').read_bytes())['run'])
        meta = json.loads((run / 'meta.json').read_bytes())
        worker = meta['resources']['unit']
        assert worker
        await_file(work / 'child.cgroup')
        assert worker in (work / 'child.cgroup').read_text()
        subprocess.run([*ctl, 'status', '--no-pager', worker], check=True)
        subprocess.run([*ctl, 'show', worker, '-p', 'MainPID', '-p', 'CPUQuotaPerSecUSec',
                        '-p', 'MemoryMax', '-p', 'Nice', '-p', 'IOSchedulingClass'], check=True)
        print('worker', meta['pid'], meta['resources'], flush=True)
        caller_pid = subprocess.check_output([*ctl, 'show', '-P', 'MainPID', unit])
        subprocess.run([*ctl, 'restart', unit], check=True)
        assert caller_pid != subprocess.check_output([*ctl, 'show', '-P', 'MainPID', unit])
        assert int(subprocess.check_output([*ctl, 'show', '-P', 'MainPID', worker])) == meta['pid']
        await_file(base / 'report')
        assert json.loads((base / 'send').read_bytes())['delivery'] == 'steered'
        assert json.loads((base / 'wait').read_bytes())['exit_code'] == 0
        assert 'exit_code=0' in (base / 'watch').read_text()
        assert '== resources' in (base / 'report').read_text()
        assert (work / 'value').read_text() == 'after\n'
        print('caller restart, same worker, steer, watch, wait, report and edit: OK')
    finally:
        subprocess.run([*ctl, 'stop', unit], check=False)
        for path in base.glob('runs/*/meta.json'):
            name = json.loads(path.read_bytes()).get('resources', {}).get('unit')
            if name and subprocess.run([*ctl, 'is-active', '--quiet', name]).returncode == 0:
                subprocess.run([*ctl, 'stop', name], check=True)
        subprocess.run([*ctl, 'stop', slice_name], stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    if len(sys.argv) == 2:
        caller(Path(sys.argv[1]))
    else:
        with tempfile.TemporaryDirectory() as directory:
            smoke(Path(directory))
