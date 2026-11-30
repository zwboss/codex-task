#!/usr/bin/env python3
"""Scripted JSON-lines bridge and CLI adapter for exercising the driver without a desktop.

The adapter runs only the test's local commands without Seatbelt. Real confinement is tested separately.
"""
import json
import os
from pathlib import Path
import socket
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


class FakeBridge:
    def __init__(self, path):
        self.path = path
        self.sessions = {}
        self.active = None

    def log(self, **event):
        with self.path.with_suffix('.log').open('a') as stream:
            stream.write(json.dumps(event) + '\n')

    def gate(self, conn, seconds, timeout=False):
        release = self.path.with_suffix('.release')
        deadline = time.monotonic() + seconds
        conn.settimeout(.05)
        while time.monotonic() < deadline:
            if not timeout and release.exists():
                release.unlink()
                return False
            try:
                if not conn.recv(1, socket.MSG_PEEK):
                    self.log(op='disconnected', session=self.active)
                    return None
            except socket.timeout:
                pass
        return True

    def handle(self, req, conn, emit):
        op = req['op']
        key = req.get('session')
        self.log(**req)
        if req.get('deadline_unix', 0) <= time.time():
            return dict(ok=False, code='TIMEOUT', message='fixture request deadline expired')
        if op == 'check':
            return dict(bridge=True, accessibility=True, installed=True, running=True, hidden=True, logged_in=True, ready=True)
        if op == 'dump':
            return dict(tree=dict(role='AXWindow', identifier='', title='Fixture', description=''))
        if op == 'open':
            forget = self.path.with_suffix('.forget')
            if forget.exists():
                forget.unlink()
                self.sessions.pop(key, None)
            restored = req['resume'] and key in self.sessions
            if not restored:
                self.sessions[key] = dict(conversation_id=f'conversation-{time.monotonic_ns()}', model='Fast', actions=[])
            state = self.sessions[key]
            self.active = key
            return dict(restored=restored, conversation_id=state['conversation_id'], model=state['model'])
        if op == 'stop':
            if self.path.with_suffix('.stop-unconfirmed').exists() or self.sessions.get(key, {}).get('submitted_only'):
                return dict(stop_status='unconfirmed', message='fixture could not verify the AX state')
            stopped = self.sessions.get(key, {}).pop('stopped', False)
            return dict(stop_status='stopped' if stopped else 'idle')
        if key != self.active:
            return dict(ok=False, code='SESSION_LOST', message='fixture conversation is gone')
        state = self.sessions[key]
        if op == 'select_model':
            if req['model'] == 'Unavailable':
                return dict(ok=False, code='UNSUPPORTED', message='model unavailable; hint: use gemini-app dump')
            state['model'] = req['model']
            return dict(model=state['model'])
        if req.get('prepare'):
            if self.path.with_suffix('.unsupported').exists():
                return dict(ok=False, code='UNSUPPORTED', message='Deep Research tool absent; hint: use gemini-app dump')
            return {}
        prompt = req['text']
        brief = prompt.rsplit('User brief:\n', 1)[-1]
        if brief.startswith('PRE_SUBMIT_FAIL'):
            return dict(ok=False, code='AX_ACTION_FAILED', message='fixture did not submit')
        if brief.startswith('PRE_SUBMIT_GATE') and self.gate(conn, req['seconds']) is not False:
            return dict(ok=False, code='TIMEOUT', message='fixture timed out before submission')
        emit(event='submitted')
        if op == 'deep_research':
            emit(event='plan', text='1. Find primary sources.\n2. Compare findings.')
            self.log(op='confirm_plan', session=key)
            return dict(text='Research fixture answer.')
        if 'FAILED_TURN' in brief:
            return dict(ok=False, code='FAILED_TURN', message='chat.failedTurnErrorView')
        if brief.startswith('SUBMITTED_ONLY'):
            state['submitted_only'] = True
            self.gate(conn, req['seconds'], timeout=True)
            return None
        if brief.startswith(('GATE', 'TIMEOUT')):
            emit(event='partial', delta='A partial answer ')
            emit(event='partial', delta='from Gemini.')
            blocked = self.gate(conn, req['seconds'], timeout=brief.startswith('TIMEOUT'))
            if blocked is None:
                state['stopped'] = True
                return None
            if blocked:
                return dict(ok=False, code='TIMEOUT', message='fixture generation timed out')
        if brief.startswith('MULTI_STEP'):
            state['actions'] = [
                dict(action='list', path='.'),
                dict(action='search', path='.', query='first', mode='content'),
                dict(action='search', path='.', query='source.txt', mode='name'),
                dict(action='read', path='source.txt', start=2, end=2),
                dict(action='write', path='written.txt', text='written from Gemini\n'),
                dict(action='patch', patch='--- a/source.txt\n+++ b/source.txt\n@@ -1,2 +1,2 @@\n first\n-second\n+patched\n'),
                dict(action='command', command='printf test-ok > command.txt && cat written.txt command.txt'),
                dict(action='finish', answer='Tools completed.'),
            ]
        elif brief.startswith('READONLY'):
            state['actions'] = [
                dict(action='write', path='blocked.txt', text='blocked'),
                dict(action='command', command='touch blocked-by-command'),
                dict(action='command', command='cat source.txt | head -n 1'),
                dict(action='finish', answer='Read-only complete.'),
            ]
        elif brief.startswith('LOCAL_SLOW'):
            state['actions'] = [
                dict(action='command', command='sleep 30 & child=$!; printf "%s %s\\n" "$$" "$child" > pids; wait'),
                dict(action='finish', answer='Command finished.'),
            ]
        elif brief.startswith('PATCH_RENAME'):
            state['actions'] = [
                dict(action='patch', patch='diff --git a/source.txt b/renamed.txt\nsimilarity index 100%\n'
                                          'rename from source.txt\nrename to renamed.txt\n'),
                dict(action='command', command='mv renamed.txt source.txt'),
                dict(action='finish', answer='Patch was reverted.'),
            ]
        elif brief.startswith('SUBDIR_PATCH'):
            local = '--- a/source.txt\n+++ b/source.txt\n@@ -1 +1 @@\n-local\n+updated\n'
            outside = '--- a/../source.txt\n+++ b/../source.txt\n@@ -1 +1 @@\n-first\n+escaped\n'
            state['actions'] = [
                dict(action='patch', patch=local + outside),
                dict(action='read', path='source.txt'),
                dict(action='patch', patch=local),
                dict(action='finish', answer='Subdirectory patch done.'),
            ]
        elif brief.startswith('OUTPUT_LIMIT'):
            state['actions'] = [dict(action='command', command="yes fixture | head -n 1000"),
                                dict(action='finish', answer='Truncation checked.')]
        elif brief.startswith('INVALID'):
            return dict(text='This unstructured answer is preserved.')
        elif prompt.startswith('Use exactly one'):
            return dict(text='This is the plain final answer.')
        elif not prompt.startswith('Local tool result.'):
            state['actions'] = [dict(action='finish', answer='Fixture answer: ' + brief.strip())]
        action = state['actions'].pop(0)
        block = '```action\n' + json.dumps(dict(action, protocol='codex-task')) + '\n```'
        return dict(text=block, conversation_id=state['conversation_id'], model=state['model'])

    def serve(self):
        os.umask(0o077)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(self.path))
            self.path.chmod(0o600)
            server.listen(16)
            while True:
                conn, _ = server.accept()
                with conn, conn.makefile('rb') as stream:
                    def emit(**message):
                        conn.sendall(json.dumps(message).encode() + b'\n')

                    try:
                        raw = stream.readline()
                        if raw:
                            reply = self.handle(json.loads(raw), conn, emit)
                            if reply is not None:
                                emit(**{'ok': True, **reply})
                    except (BrokenPipeError, ConnectionResetError):
                        pass


if __name__ == '__main__':
    if sys.argv[1] == 'serve':
        FakeBridge(Path(sys.argv[2])).serve()
    else:
        sys.path.insert(0, str(ROOT))
        import codex_task
        import task_gemini_app_tools

        task_gemini_app_tools.sandbox_command = lambda _, argv: argv
        codex_task.__file__ = __file__
        if sys.argv[1] == '_worker':
            from unittest.mock import patch
            from task_server import worker
            with patch('task_resources.os.setpriority'):
                worker(Path(sys.argv[2]), codex_task.admit, codex_task.finish_snapshot)
        else:
            codex_task.main()
