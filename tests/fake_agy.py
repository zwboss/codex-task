#!/usr/bin/env python3
"""A stand-in for `agy -p ... --output-format stream-json` (tests point AGY_BIN here).

Each call appends {argv, cwd, files} to $TMPDIR/agy-wire.jsonl. What it does depends on words in the message:
  readfile  answer with the contents of marker.txt in its working directory (and mention that directory)
  command   run `ls -la` (allowed) and try `rm -rf build` (denied), then answer
  deny      a denied command and an empty answer, unless the message is the retry note
  hold      after init, wait for $TMPDIR/agy-gate (at most 10 s) before answering
  auth      print a login error on stderr and exit 1 without output
anything else answers "answer: <message>".
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

argv = sys.argv[1:]


def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None


message = opt('-p') or ''
conv = opt('--conversation') or 'conv-' + uuid.uuid4().hex[:8]
cwd = os.getcwd()
tmp = Path(os.environ.get('TMPDIR', '/tmp'))
files = sorted(str(p.relative_to(cwd)) for p in Path(cwd).rglob('*') if p.is_file())
with (tmp / 'agy-wire.jsonl').open('a') as f:
    f.write(json.dumps(dict(argv=argv, cwd=cwd, files=files, worker=os.environ.get('CODEX_TASK_WORKER'))) + '\n')


def emit(**obj):
    print(json.dumps(obj), flush=True)


def step(i, kind, **fields):
    emit(event='step_update', step_update=dict(conversation_id=conv, step_index=i, step_type=kind, **fields))


if 'auth' in message:
    print('Error: you are not logged in; run agy to log in', file=sys.stderr)
    sys.exit(1)
emit(event='init', conversation_id=conv, init=dict(cwd=cwd, tools=['read_file', 'run_command']))
step(0, 'user_input', state='DONE')
if 'hold' in message:
    gate = tmp / 'agy-gate'
    deadline = time.time() + 10
    while not gate.exists() and time.time() < deadline:
        time.sleep(.05)
denied = []
if 'command' in message or ('deny' in message and '刚才有命令被拒绝了' not in message):
    step(1, 'tool', state='ACTIVE', tool_name='run_command', tool_info=dict(name='run_command', parameters=dict(CommandLine='ls -la')))
    step(1, 'tool', state='DONE', tool_name='run_command', tool_info=dict(name='run_command', parameters=dict(CommandLine='ls -la')))
    bad = dict(name='run_command', parameters=dict(CommandLine='rm -rf build'))
    step(2, 'tool', state='ACTIVE', tool_name='run_command', tool_info=bad)
    step(2, 'tool', state='ERROR', tool_name='run_command', tool_info=dict(bad, error=dict(
        type='TOOL_ERROR', message='permission check failed for command "rm -rf build": user denied permission')))
    denied.append(dict(action='command', display_name='Bash'))
if 'deny' in message and '刚才有命令被拒绝了' not in message:
    answer = ''
elif '刚才有命令被拒绝了' in message:
    answer = 'recovered after the denial'
elif 'readfile' in message:
    marker = (Path(cwd) / 'marker.txt').read_text().strip()
    answer = f'marker says {marker}; read from {cwd}/marker.txt'
else:
    answer = 'answer: ' + message.strip().splitlines()[-1][:80]
step(3, 'tool', state='DONE', tool_name='read_file', tool_info=dict(name='read_file', parameters=dict(Path=cwd + '/marker.txt')))
if answer:
    for part in (answer[:10], answer[10:]):
        step(4, 'agent_response', state='ACTIVE', text_delta=part)
    step(4, 'agent_response', state='DONE', text_delta='')
emit(event='result', result=dict(conversation_id=conv, status='SUCCESS', response=answer, num_turns=1,
                                 denied_actions=denied))
if 'exit after result' in message:
    sys.exit(7)
