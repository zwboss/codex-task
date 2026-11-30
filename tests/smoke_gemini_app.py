#!/usr/bin/env python3
"""Opt-in live test of a preinstalled Gemini App bridge and a disposable workspace."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from codex_task import RUNS  # noqa: E402
from gemini_app_bridge import available, socket_path, timeout  # noqa: E402


def main():
    socket = socket_path(RUNS)
    if not available(socket):
        print('skipped: no Gemini App bridge; see codex-task gemini-app check')
        return 0

    cli = [sys.executable, str(ROOT / 'codex_task.py')]
    try:
        subprocess.run([*cli, 'gemini-app', 'check'], check=True, timeout=20)
    except subprocess.CalledProcessError:
        print('skipped: Gemini App bridge is not ready')
        return 0

    with tempfile.TemporaryDirectory(prefix='gemini-app-smoke-') as directory:
        base = Path(directory)
        work = base / 'workspace'
        work.mkdir()
        marker = uuid.uuid4().hex
        (work / 'source.txt').write_text(marker + '\n')
        prompt = base / 'brief.md'
        prompt.write_text('Read source.txt and use a local shell command to create result.txt containing the same text. '
                          'Then finish and include the exact contents of source.txt in the final answer.')
        env = dict(os.environ, CODEX_TASK_RUNS=str(base / 'runs'), CODEX_TASK_GEMINI_APP_SOCKET=str(socket))
        env.pop('CODEX_TASK_WORKER', None)
        start = subprocess.run([*cli, 'start', '--engine', 'gemini-app', '--task', 'smoke', '--new',
                                '--cwd', str(work), '--prompt-file', str(prompt), '--watch'],
                               env=env, check=True, text=True, capture_output=True, timeout=timeout() + 120)
        receipt = json.loads(start.stdout.splitlines()[0])
        run = Path(receipt['run'])
        assert (work / 'result.txt').read_text().strip() == marker
        assert marker in (run / 'result.md').read_text()
        print('Gemini App smoke test passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
