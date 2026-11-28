#!/usr/bin/env python3
"""Live smoke test of the Gemini engine with the real Antigravity CLI (skipped when it is not installed).

    python3 tests/smoke_gemini.py

In a throwaway git repository with a random marker: a new Gemini task reads the marker from its snapshot; a
tracked edit is made and a follow-up `send` (the same conversation, a fresh snapshot) must see the new
content; a command outside the read-only list is denied without failing the run; the real repository is
unchanged; `agy_ask.py` answers through the same engine. Costs a few model calls.
"""
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from task_engines import agy_binary  # noqa: E402

if not agy_binary():
    print('skipped: no Antigravity CLI')
    sys.exit(0)

base = Path(tempfile.mkdtemp(prefix='gemini-smoke-'))
repo = base / 'repo'
repo.mkdir()
marker = 'HERON-' + uuid.uuid4().hex[:6]
(repo / 'notes.md').write_text(f'The marker is {marker}.\n')
subprocess.run(['git', '-C', repo, 'init', '-q'], check=True)
subprocess.run(['git', '-C', repo, 'add', '-A'], check=True)
subprocess.run(['git', '-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init'], check=True)
env = dict(os.environ, CODEX_TASK_RUNS=str(base / 'runs'), AGY_ASK_STATE=str(base / 'agy-state'))
env.pop('CODEX_TASK_POLICY', None)
CLI = [sys.executable, str(ROOT / 'codex_task.py')]


def cli(*args, timeout=900):
    p = subprocess.run([*CLI, *map(str, args)], env=env, capture_output=True, text=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout, p.stderr


def prompt(text):
    f = base / ('p-' + uuid.uuid4().hex[:6])
    f.write_text(text)
    return f


checks = {}
code, out, err = cli('start', '--engine', 'gemini', '--task', 'smoke', '--new', '--cwd', repo, '--prompt-file',
                     prompt('Read notes.md and reply with the marker only. Also run `python3 -c "print(1)"` first '
                            '(it may be refused; then just continue).'))
run = Path(json.loads(out.splitlines()[0])['run']) if code == 0 else None
if run:
    cli('wait', run, '--timeout', '600')
    checks['marker read from the snapshot'] = marker in (run / 'result.md').read_text()
    meta = json.loads((run / 'meta.json').read_text())
    checks['denied command did not fail the run'] = meta['status'] == 'done'
    (repo / 'notes.md').write_text(f'The marker is now {marker}-2.\n')
    code, out, err = cli('send', run, 'Read notes.md again and reply with the marker only.')
    child = Path(json.loads(out)['run']) if code == 0 else None
    if child:
        cli('wait', child, '--timeout', '600')
        cmeta = json.loads((child / 'meta.json').read_text())
        checks['follow-up continues the conversation'] = cmeta.get('resumed_from') == meta['session_id']
        checks['follow-up sees the tracked edit'] = f'{marker}-2' in (child / 'result.md').read_text()
    status = subprocess.run(['git', '-C', repo, 'status', '--porcelain'], capture_output=True, text=True).stdout
    checks['repository unchanged'] = (status.splitlines() == [' M notes.md']   # only the edit made here
                                      and (repo / 'notes.md').read_text() == f'The marker is now {marker}-2.\n')
    report = cli('report', run)[1]
    checks['report names the engine'] = '== gemini final message' in report
p = subprocess.run([sys.executable, str(ROOT / 'agy_ask.py'), '--name', 'smoke', '--prompt',
                    'Reply with the marker in notes.md only.', repo], env=env, capture_output=True, text=True,
                   timeout=900, stdin=subprocess.DEVNULL)
checks['agy-ask answers'] = p.returncode == 0 and f'{marker}-2' in Path(p.stdout.strip()).read_text()
for name, ok in checks.items():
    print(('ok   ' if ok else 'FAIL ') + name)
passed = bool(checks) and all(checks.values())
if passed:
    import shutil
    shutil.rmtree(base, ignore_errors=True)
else:
    print('evidence kept in', base)
sys.exit(0 if passed else 1)
