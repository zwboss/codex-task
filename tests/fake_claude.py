#!/usr/bin/env python3
"""A stand-in for `claude -p --output-format stream-json` (tests point CLAUDE_BIN here).

Each call appends {argv, cwd, prompt, env} to $TMPDIR/claude-wire.jsonl. The prompt comes on stdin. What it does
depends on words in the prompt:
  leaky    report a Write tool and an MCP server at init (the confinement check must stop it)
  writes   change the tracked file `existing` in its working directory through Bash
  auth     print a login error on stderr and exit 1 without output
anything else runs `git status` through Bash and answers "review: <last line>".
"""
import json
import os
import sys
import uuid
from pathlib import Path

argv = sys.argv[1:]


def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None


prompt = sys.stdin.read()
session = opt('--session-id') or str(uuid.uuid4())
cwd = os.getcwd()
tmp = Path(os.environ.get('TMPDIR', '/tmp'))
keep = ('AGENT_KIT_EPHEMERAL', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CODEX_TASK_WORKER')
with (tmp / 'claude-wire.jsonl').open('a') as f:
    f.write(json.dumps(dict(argv=argv, cwd=cwd, prompt=prompt, env={k: os.environ.get(k) for k in keep})) + '\n')


def emit(**obj):
    print(json.dumps(obj), flush=True)


if 'auth' in prompt:
    print('Invalid API key · Please run /login', file=sys.stderr)
    sys.exit(1)
tools = (opt('--tools') or 'Bash,Read,Edit,Write').split(',') + ['Yield']
mcp = []
if 'leaky' in prompt:
    tools += ['Write', 'mcp__docs__update']
    mcp = [dict(name='docs', status='connected')]
emit(type='system', subtype='init', session_id=session, tools=tools, mcp_servers=mcp, model=opt('--model') or 'claude-test',
     permissionMode=opt('--permission-mode') or 'default', cwd=cwd)
command = 'echo changed > existing' if 'writes' in prompt else 'git status --short'
emit(type='assistant', session_id=session, message=dict(id='m1', content=[
    dict(type='text', text='Looking at the workspace.'),
    dict(type='tool_use', id='t1', name='Bash', input=dict(command=command))]))
if 'writes' in prompt:
    Path(cwd, 'existing').write_text('changed\n')
emit(type='user', session_id=session, message=dict(content=[dict(type='tool_result', tool_use_id='t1', is_error=False,
                                                                 content='')]))
if 'fail after progress' in prompt:
    emit(type='result', subtype='error', is_error=True, result='usage limit reached', session_id=session)
    sys.exit(6)
answer = 'review: ' + prompt.strip().splitlines()[-1][:80]
emit(type='assistant', session_id=session, message=dict(id='m2', content=[dict(type='text', text=answer)]))
emit(type='result', subtype='success', is_error=False, result=answer, session_id=session, num_turns=2,
     total_cost_usd=0.01, usage=dict(input_tokens=10, output_tokens=5))
if 'exit after result' in prompt:
    sys.exit(7)
