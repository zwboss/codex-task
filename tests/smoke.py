"""Opt-in real Codex smoke. Keep evidence in an isolated clone of this tool."""
import uuid
import hashlib
import json
import os
from pathlib import Path
import secrets
import shlex
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'codex_task.py'
sys.path.insert(0, str(ROOT))
from codex_task import DEFAULT_MODEL  # noqa: E402


def main():
    base = Path(tempfile.mkdtemp(prefix='codex-task-smoke-'))
    print('evidence', base, flush=True)
    work = base / 'work'
    env = dict(os.environ, CODEX_TASK_RUNS=str(base / 'runs'))
    env.pop('CODEX_TASK_BINARY', None)

    def cli(*args, ok=True):
        proc = subprocess.run([CLI, *args], text=True, capture_output=True, env=env,
                              stdin=subprocess.DEVNULL, timeout=360)
        assert (proc.returncode == 0) == ok, (args, proc.stdout, proc.stderr)
        return proc.stdout

    def start(label, prompt, *flags, ok=True):
        file = base / (label + '.md')
        file.write_text(prompt)
        result = json.loads(cli('start', '--task', 'smoke-' + uuid.uuid4().hex[:8], '--new', '--cwd', work, '--label', label, '--prompt-file', file, *flags, ok=ok))
        (base / (label + '.json')).write_text(json.dumps(result, indent=1))
        if ok:
            active.append(Path(result['run']))
            assert result['label'] == label
            assert result['model'] == DEFAULT_MODEL and result['effort'] == 'high', result
            assert result['prompt_sha256'] == hashlib.sha256(file.read_bytes()).hexdigest(), result
            assert result['first_user_message_sha256'] == result['prompt_sha256'], result
        return result

    def wait(run):
        receipt = json.loads(cli('wait', run, '--timeout', '300'))
        assert receipt['done'] and receipt['exit_code'] == 0, receipt

    subprocess.run(['git', 'clone', '--quiet', '--no-local', '--branch', 'main', ROOT, work], check=True)
    for key, value in [('user.name', 'Smoke'), ('user.email', 'smoke@localhost'), ('commit.gpgsign', 'false')]:
        subprocess.run(['git', '-C', work, 'config', '--local', key, value], check=True)
    gate = base / 'release'
    prompt = ('This is an authorized isolated smoke test inside a temporary clone of codex-task. '
              'Do not use any other repository, network, other agent, task manager or run directory. '
              'First send a short commentary milestone SMOKE-WAITING. Then run a shell command to wait '
              f'for this harness marker for up to 240 seconds: for i in {{1..240}}; do test -f {shlex.quote(str(gate))} '
              '&& break; sleep 1; done. Only after the marker appears, perform one harmless empty git commit '
              'in the current clone using git commit --allow-empty -m "codex-task smoke audit". '
              'Report its SHA and the verification phrase from my intervening message. Do not push.')
    active = []
    monitor = None
    output = base / 'watch.txt'
    try:
        run = Path(start('writer', prompt)['run'])
        with output.open('w') as f:
            monitor = subprocess.Popen([CLI, 'watch', run, '--from-start'], env=env, stdout=f)
        rejected = start('blocked', 'Do nothing.', ok=False)
        assert run.name in rejected['reason'], rejected
        assert cli('find', '--label', 'writer', '--running').strip() == run.name
        reader = Path(start('reader', 'Read-only smoke in the current clone of codex-task. Run git status --short '
                            'and report the result. Do not change files, launch tasks or access any other directory.',
                            '--readonly')['run'])
        phrase = 'BLUE-' + secrets.token_hex(6)
        ack = json.loads(cli('send', run, f'Include {phrase} verbatim in the final response.'))
        assert ack['delivery'] == 'steered', ack
        wait(reader)
        deadline = time.monotonic() + 120
        while 'agent: ' not in output.read_text() and time.monotonic() < deadline:
            time.sleep(.25)
        assert 'agent: ' in output.read_text() and not (run / 'exit_code').exists()
        gate.touch()
        wait(run)
        assert monitor.wait(timeout=10) == 0
        report = cli('report', run)
        (base / 'report.txt').write_text(report)
        audit = json.loads(cli('audit', run).split('== audit\n', 1)[1])
        head = subprocess.check_output(['git', '-C', work, 'rev-parse', 'HEAD'], text=True).strip()
        assert any('git commit' in cmd['rules'] and cmd['exit_code'] == 0 for cmd in audit['commands']), audit
        assert audit['new_commits'] == [head] and audit['git']['head']['after'] == head
        assert phrase in (run / 'result.md').read_text() and phrase in report
        assert 'end: exit_code=0' in output.read_text() and 'send: steered' in output.read_text()
        print(json.dumps(dict(writer=run.name, reader=reader.name, blocked=rejected['reason'],
                              commit=head, tokens=audit['tokens'], turns=audit['turns'])), flush=True)
    finally:
        gate.touch(exist_ok=True)
        for run in active:
            if not (run / 'exit_code').exists():
                cli('stop', run)
                cli('wait', run, '--timeout', '60')
        if monitor and monitor.poll() is None:
            monitor.terminate()
            monitor.wait(timeout=5)


if __name__ == '__main__':
    main()
