#!/usr/bin/env python3
"""Single-threaded JSONL peer. Tests release a held turn by creating a file."""
import json
import os
import queue
import threading
import time
import sys
from pathlib import Path

thread = f'fake-thread-{os.getpid()}'
home = Path(os.environ['CODEX_HOME']) if os.environ.get('CODEX_HOME') else None
if sys.argv[1:2] == ['archive']:
    # Like `codex archive`: move the rollout file into archived_sessions.
    for rollout in (home / 'sessions').glob(f'**/*{sys.argv[2]}*'):
        (home / 'archived_sessions').mkdir(parents=True, exist_ok=True)
        rollout.rename(home / 'archived_sessions' / rollout.name)
        sys.exit(0)
    print('no such session', file=sys.stderr)
    sys.exit(1)
turn_number = 0
active = None
message = ''


def emit(**obj):
    print(json.dumps(obj), flush=True)


def event(method, **params):
    emit(method=method, params=dict(threadId=thread, **params))


def item(kind, **fields):
    event('item/completed', turnId=active, item=dict(type=kind, **fields))


def finish(status, answer=None):
    global active
    item('agentMessage', id='answer', phase='final_answer', text=message if answer is None else answer)
    event('turn/completed', turn=dict(id=active, status=status))
    if Path('repeat-completion').exists():
        event('turn/completed', turn=dict(id=active, status=status))
    active = None


incoming = queue.Queue()


def read_input():
    for line in sys.stdin:
        incoming.put(line)
    incoming.put(None)


threading.Thread(target=read_input, daemon=True).start()
while True:
    if active and message == 'oom test' and Path('allocate').exists():
        # The parent verifies both cgroup limits before creating this file.
        allocation = bytearray(256 * 1024**2)
        raise AssertionError('expected allocation to exceed the verified cgroup limits')
    if active and Path('release').exists():
        Path('release').unlink()
        finish('completed')
    try:
        raw = incoming.get(timeout=.02)
    except queue.Empty:
        continue
    if not raw:
        if message == 'instant delayed EOF':
            time.sleep(30)
        break
    req = json.loads(raw)
    with open('wire', 'a') as f:
        f.write(raw)
    method = req.get('method')
    p = req.get('params', {})
    if 'id' not in req or not method:
        continue
    result = {}
    if method.startswith('thread/'):
        if Path('fail-start').exists():
            print('fake startup failure', file=sys.stderr, flush=True)
            sys.exit(3)
        profile = p['config'].get('permissions', {}).get(p['config'].get('default_permissions', ''), None)
        assert p['approvalPolicy'] == 'never' and (profile or p['sandbox'] in ('danger-full-access', 'workspace-write'))
        if method == 'thread/resume':
            thread = p['threadId']
        elif home:  # thread/start and thread/fork: this process's own new thread
            (home / 'sessions/2026/01/01').mkdir(parents=True, exist_ok=True)
            (home / f'sessions/2026/01/01/rollout-2026-01-01T00-00-00-{thread}.jsonl').write_text('{}\n')
        if profile:
            granted = dict(type='workspaceWrite', writableRoots=[p['cwd']] + list(profile.get('workspace_roots', {})),
                           networkAccess=bool(profile.get('network', {}).get('enabled')))
            Path('profile.json').write_text(json.dumps(profile))  # tests read back what was requested
        elif p['sandbox'] == 'workspace-write':
            ww = p['config'].get('sandbox_workspace_write', {})
            granted = dict(type='workspaceWrite', writableRoots=[p['cwd']] + list(ww.get('writable_roots', [])),
                           networkAccess=bool(ww.get('network_access')))
            if Path('narrow-sandbox').exists():  # tests: the server grants less than asked
                granted['writableRoots'] = [p['cwd']]
        else:
            granted = dict(type='dangerFullAccess')
        reported = Path('reported-model').read_text().strip() if Path('reported-model').exists() else p['model']
        result = dict(thread=dict(id=thread), model=reported,  # tests: the server may run another model than asked
                      approvalPolicy=p['approvalPolicy'],
                      sandbox=granted, reasoningEffort=p['config']['model_reasoning_effort'])
    if method == 'turn/start':
        assert active is None and p['threadId'] == thread
        turn_number += 1
        active = f'turn-{turn_number}'
        message = p['input'][0]['text']
        result = dict(turn=dict(id=active))
    if method in ('turn/steer', 'turn/interrupt') and Path('reject-control').exists():
        emit(id=req['id'], error={'message': 'control explicitly rejected'})
        continue
    if method == 'turn/steer':
        assert p['expectedTurnId'] == active
        message = p['input'][0]['text']
        result = dict(turnId=active)
    emit(id=req['id'], result=result)
    if method == 'turn/start':
        event('turn/started', turn=dict(id=active))
        if Path('reroute-to').exists():  # tests: the server switches models in the middle of the turn
            event('model/rerouted', turnId=active, fromModel='x', toModel=Path('reroute-to').read_text().strip(),
                  reason='highRiskCyberActivity')
        if message == 'delayed echo':
            time.sleep(2.2)
        if not message.startswith('noecho'):
            text = 'wrong' if message == 'mismatch' else message
            item('userMessage', content=[dict(type='text', text=text)], id='input')
        if message.startswith(('fail without result\n', 'done without result\n')):
            item('agentMessage', id='commentary', phase='commentary', text='working')
            status = 'failed' if message.startswith('fail') else 'completed'
            if status == 'completed':
                item('agentMessage', id='unphased-progress', text='still working')
            fields = dict(error='usage limit reached') if status == 'failed' else {}
            event('turn/completed', turn=dict(id=active, status=status, **fields))
            active = None
            continue
        if message == 'fail with blank result':
            item('agentMessage', id='commentary', phase='commentary', text='working')
            finish('failed', answer=' \n\t')
            continue
        if message.startswith('fail with result\n'):
            finish('failed')
            continue
        if message == 'instant exit after result':
            finish('completed')
            os._exit(7)
        if message.startswith(('legacy omitted\n', 'legacy null\n')):
            item('agentMessage', id='progress', text='working')
            fields = dict(phase=None) if message.startswith('legacy null') else {}
            item('agentMessage', id='answer', text='legacy conclusion', **fields)
            event('turn/completed', turn=dict(id=active, status='completed'))
            active = None
            continue
        item('commandExecution', command='pwd', exitCode=0, id=active)
        item('fileChange', id='edit', changes=[dict(path='created')])
        item('agentMessage', id='commentary', phase='commentary', text='working')
        event('turn/plan/updated', turnId=active, plan=[dict(step='edit', status='inProgress')])
        event('thread/tokenUsage/updated', turnId=active, tokenUsage=dict(
            total=dict(totalTokens=3), last=dict(inputTokens=600 if 'bigcontext' in message else 100),
            modelContextWindow=1000))
        emit(id='approval', method='item/commandExecution/requestApproval', params={})
        Path('created').write_text('ok')
        if message.startswith('hold with final answer\n'):
            item('agentMessage', id='answer', phase='final_answer', text=message.split('\n', 1)[1])
        if message == 'crash':
            os._exit(9)
        if message == 'malformed':
            print('invalid json', flush=True)
        if message.split('# 本轮任务\n\n')[-1].startswith('instant'):  # skip a handoff prefix
            finish('completed')
    if method == 'turn/interrupt':
        assert p['turnId'] == active
        finish('interrupted')
