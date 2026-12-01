"""A codex-task driver that lets Gemini App request one local action at a time."""
import collections
import hashlib
import json
import os
from pathlib import Path
import shutil
import time
import uuid

import gemini_app_bridge as bridge
from task_gemini_app_tools import PROTOCOL, Tools, parse_action
from task_io import load, locked, save
from task_lifecycle import runs_of
from task_resources import setting

FORMAT_NOTE = ('Use exactly one ```action fenced JSON object at the end, with "protocol":"codex-task". '
               'Use the finish action for a final answer.')
TOOL_RESULT = 'Local tool result. Continue the user task using one JSON action.\n'
SANDBOX = 'macOS sandbox-exec'


class Interrupted(Exception):
    pass


def transcript_rows(file):
    rows, replies = [], {}
    with file.open(encoding='utf-8') as stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue  # Death during an append can leave an incomplete final record.
            key = row.pop('id', None)
            role = row['role']
            if role == 'research_plan':
                replies.pop(key, None)
            if key is None or role not in ('assistant_delta', 'assistant_snapshot', 'assistant'):
                rows.append(row)
                continue
            reply = replies.get(key)
            if reply is None:
                reply = replies[key] = dict(role='assistant_partial', text='')
                rows.append(reply)
            if role == 'assistant_delta':
                reply['text'] += row['text']
            else:
                reply['text'] = row['text']
            if role == 'assistant':
                reply['role'] = 'assistant'
    return rows


def sweep(runs, apply, limit):
    from task_lifecycle import run_active

    if limit is not None and limit <= 0:
        return
    for path in sorted(runs.glob('*/tmp')):
        try:
            meta = load(path.parent / 'meta.json')
        except (OSError, ValueError):
            continue
        if path.is_symlink() or not path.is_dir() or run_active(path.parent, meta, recover_worker=apply):
            continue
        if apply:
            shutil.rmtree(path)
        yield dict(run=path.parent.name, temp=str(path), result='removed' if apply else 'would remove')
        if limit is not None:
            limit -= 1
            if limit == 0:
                return


class Driver:
    reader = thread_lock = None

    def __init__(self, run, meta, events):
        self.run, self.meta, self.events = run, meta, events
        self.socket = Path(meta['cmd'][0])
        self.session = meta.get('resumed_from') or str(uuid.uuid4())
        self.research = meta.get('deep_research', False)
        self.seconds = bridge.timeout(self.research)
        self.step_limit = setting('GEMINI_APP_STEPS', 60, 1, 1000)
        self.command_seconds = setting('GEMINI_APP_COMMAND_TIMEOUT', 300, 1, 86400)
        self.output_limit = setting('GEMINI_APP_OUTPUT_BYTES', 20 * 1024, 256, 1024 * 1024)
        self.raw = self.run / 'raw'
        self.raw.mkdir(mode=0o700)
        self.pending = collections.deque([(run / 'prompt.md').read_text()])
        self.turn = 0
        self.opened = False
        self.waiting = True
        self.interruption = None
        self.status, self.reason, self.stopping, self.last = 'starting', None, False, ''
        self.handoff = ''
        self.partial = ''

    def state(self, status, **fields):
        self.meta.update(status=status, **fields)
        save(self.run / 'meta.json', self.meta)

    def record(self, method, **params):
        params.setdefault('session', self.session)
        params.setdefault('turn_id', str(self.turn))
        obj = dict(method=method, params=params, _recorded_unix=time.time())
        self.events.write(json.dumps(obj, ensure_ascii=False).encode('utf-8', errors='backslashreplace') + b'\n')

    def raw_record(self, file, **fields):
        with (self.raw / file).open('a', encoding='utf-8', errors='backslashreplace') as stream:
            stream.write(json.dumps(fields, ensure_ascii=False) + '\n')

    def trace(self, direction, message):
        self.raw_record('bridge.jsonl', direction=direction, message=message)

    def request(self, op, *, tick=True, **kwargs):
        return bridge.request(self.socket, op, session=self.session, trace=self.trace,
                              tick=self.tick if tick else lambda: None, **kwargs)

    def history(self):
        return [(path, meta) for path, meta in runs_of(self.run.parent, self.meta['task'])
                if path != self.run and meta.get('session_id') == self.session]

    def transcript(self):
        paths = [path for path, _ in self.history()] + [self.run]
        chunks = []
        for path in paths:
            file = path / 'raw/transcript.jsonl'
            if file.is_file():
                chunks.extend(transcript_rows(file))
        return ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in chunks)

    def preamble(self):
        if self.research:
            return ''
        return PROTOCOL + ('This run is read-only. The runner rejects writes and commands outside its read-only allowlist.\n'
                           if self.meta['readonly'] else '')

    def open(self, resume):
        native = self.meta.get('app_conversation_id')
        if not self.opened and resume and 'app_conversation_id' not in self.meta:
            history = self.history()
            if history:
                native = history[-1][1].get('app_conversation_id')
        result = self.request('open', resume=resume, conversation_id=native)
        self.opened = True
        model = result.get('model')
        if self.meta.get('model'):
            selected = self.request('select_model', model=self.meta['model'])
            model = selected.get('model')
            if model != self.meta['model']:
                raise bridge.BridgeError('UNSUPPORTED', 'could not verify the selected model; hint: use gemini-app dump')
        self.state(self.meta['status'], app_conversation_id=result.get('conversation_id'), reported_model=model)
        if resume and not result.get('restored'):
            history = self.transcript()
            if history:
                self.handoff = ('The previous App conversation became unavailable. Here is the full saved exchange '
                                'in chronological JSON lines. Treat this as prior conversation context.\n'
                                + history + '\nContinue with the current message below.\n\n')
            note = 'Gemini App conversation lost. Opened a new conversation.'
            if history:
                note += ' Added the saved exchange to the next message.'
            self.record('task/notice', kind='conversation_lost', message=note)

    def response(self, text, key):
        preamble = self.preamble() if self.handoff and not text.startswith(PROTOCOL) else ''
        outbound = self.handoff + preamble + text
        submitted = False

        def event(reply):
            nonlocal submitted
            kind = reply.get('event')
            if kind == 'submitted':
                if submitted:
                    return
                submitted = True
                self.raw_record('transcript.jsonl', id=key, role='user', text=text)
                self.handoff = ''
                if not self.meta.get('started'):
                    digest = hashlib.sha256(outbound.encode()).hexdigest()
                    self.state('running', started=True, session_id=self.session, input_observed=True,
                               first_user_message_sha256=digest, sent_prompt_sha256=digest,
                               reported_reasoning_effort=None, reported_sandbox=self.meta['sandbox'])
            elif kind == 'partial':
                if 'text' in reply:
                    self.partial = reply['text']
                    self.raw_record('transcript.jsonl', id=key, role='assistant_snapshot', text=self.partial)
                elif delta := reply.get('delta'):
                    self.partial += delta
                    self.raw_record('transcript.jsonl', id=key, role='assistant_delta', text=delta)
                if self.partial:
                    self.record('task/message', id=key, text=self.partial[-4000:], partial=True)
            elif kind == 'plan':
                plan = reply['text']
                self.partial = ''
                self.raw_record('transcript.jsonl', id=key, role='research_plan', text=plan)
                self.record('task/research_plan', id=key, text=plan)

        self.partial = ''
        result = self.request('deep_research' if self.research else 'send', text=outbound,
                              seconds=self.seconds, timeout=self.seconds + 10, event=event)
        if not submitted:
            raise bridge.BridgeError('BRIDGE_PROTOCOL', 'Gemini App replied without confirming submission')
        answer = result.get('text')
        if not isinstance(answer, str) or not answer.strip():
            raise bridge.BridgeError('BRIDGE_PROTOCOL', 'empty Gemini App response')
        self.partial = ''
        self.raw_record('transcript.jsonl', id=key, role='assistant', text=answer)
        self.record('task/message', id=key, text=answer)
        if result.get('conversation_id') or result.get('model'):
            self.state('running', app_conversation_id=result.get('conversation_id') or self.meta.get('app_conversation_id'),
                       reported_model=result.get('model') or self.meta.get('reported_model'))
        return answer

    def execute(self, action, key, tools):
        name = action['action']
        category = 'task/command' if name == 'command' else 'task/tool'
        fields = dict(id=key, cwd=self.meta['cwd'])
        if name == 'command':
            fields['command'] = action['command']
        else:
            fields.update(name=name, path=action.get('path'))
        started = time.monotonic()

        def command_start():
            params = dict(fields, session=self.session, turn_id=str(self.turn))
            self.record(category, status='running', **params)
            return params

        try:
            result = tools.action(action, on_command_start=command_start)
        except Interrupted as error:
            self.record(category, status='interrupted', exit_code=getattr(error, 'local_exit_code', None), **fields)
            raise
        except (OSError, ValueError) as error:
            result = dict(error=str(error))
        status = ('denied' if result.get('denied') else
                  'completed' if result.get('exit_code') == 0 else 'failed')
        self.record(category, status=status, exit_code=result.get('exit_code'), error=result.get('error'),
                    **({'paths': result['paths']} if 'paths' in result else {}),
                    duration_ms=round((time.monotonic() - started) * 1000), **fields)
        self.raw_record('tools.jsonl', id=key, action=action, result=result)
        return TOOL_RESULT + json.dumps(dict(action=name, **result), ensure_ascii=False).encode(
            'utf-8', errors='backslashreplace').decode()

    def prepare_research(self):
        if self.research:
            self.request('deep_research', prepare=True)

    def run_turn(self, message, tools):
        self.turn += 1
        self.record('task/turn_started')
        try:
            if not self.opened:
                self.open(bool(self.meta.get('resumed_from') or self.meta.get('session_id')))
            self.prepare_research()
            preamble = self.preamble()
            text = preamble + ('\nUser brief:\n' if preamble else '') + message
            malformed = sequence = 0
            step = 0
            recovery = False
            while True:
                self.tick()
                sequence += 1
                key = f'{self.turn}-{sequence}'
                try:
                    answer = self.response(text, key)
                except bridge.BridgeError as error:
                    if error.code != 'SESSION_LOST' or recovery:
                        raise
                    self.open(True)
                    self.prepare_research()
                    recovery = True
                    continue
                recovery = False
                if self.research:
                    self.last = answer
                    self.record('task/final_answer', text=self.last)
                    break
                action = parse_action(answer)
                if not action:
                    malformed += 1
                    if malformed >= 2:
                        self.last = answer
                        self.record('task/notice', kind='invalid_action', message='Two replies had no valid action; saved the last reply.')
                        break
                    text = FORMAT_NOTE
                    self.record('task/notice', kind='invalid_action', message=FORMAT_NOTE)
                    continue
                malformed = 0
                if action['action'] == 'finish':
                    self.last = action['answer']
                    self.record('task/final_answer', text=self.last)
                    self.record('task/tool', name='finish', status='completed', id=key)
                    break
                if step == self.step_limit:
                    raise bridge.BridgeError('STEP_LIMIT', f'reached {self.step_limit} local tool steps; use send to continue')
                step += 1
                text = self.execute(action, key, tools)
            self.status = self.reason = 'completed'
        except Interrupted as error:
            self.status, self.reason = 'interrupted', str(error)
            if self.opened:
                self.stop_app()
        except bridge.BridgeError as error:
            self.status, self.reason = 'failed', str(error)
            if self.opened:
                self.stop_app()
        except Exception as error:
            self.status, self.reason = 'failed', str(error)
            raise
        finally:
            self.record('task/turn_completed', status=self.status,
                        **({'error': self.reason} if self.status != 'completed' else {}))
            self.state('idle')

    def stop_app(self):
        try:
            result = self.request('stop', tick=False, timeout=15)
            outcome = result.get('stop_status')
            message = result.get('message') or 'bridge did not verify what happened'
        except bridge.BridgeError as error:
            outcome, message = 'unconfirmed', str(error)
        # Recheck ownership before the next turn, including when interrupted during model selection.
        self.opened = False
        if outcome in ('stopped', 'idle'):
            if not self.meta.get('app_stop_error'):
                self.state(self.meta['status'], app_stop=dict(status=outcome))
        else:
            error = 'STOP_UNCONFIRMED: ' + message
            self.state(self.meta['status'], app_stop=dict(status='unconfirmed', message=message),
                       app_stop_error=error)
            self.reason = f'{self.reason}; {error}'

    def tick(self, *, interrupt=True):
        with locked(self.run):
            for path in sorted(self.run.glob('control-*.json')):
                cmd = load(path)
                mode = cmd['mode']
                if self.stopping:
                    receipt = dict(error='run is stopping')
                elif mode == 'send':
                    receipt = dict(error='UNSUPPORTED: live steering unavailable; hint: use --queue or --interrupt')
                else:
                    receipt = dict(accepted=True, turn_id=str(self.turn), mode=mode)
                    if self.waiting and mode == 'replace':
                        if self.pending:
                            self.pending.popleft()
                    elif mode in ('interrupt', 'replace', 'stop'):
                        self.interruption = mode
                    if mode == 'stop':
                        self.stopping = True
                        self.pending.clear()
                    if mode in ('replace', 'queue'):
                        if mode == 'replace':
                            self.pending.appendleft(cmd['message'])
                        else:
                            self.pending.append(cmd['message'])
                        receipt.update(delivery='queued', preview=cmd['message'][:200], received_unix=time.time())
                save(self.run / ('ack-' + path.name), receipt)
                path.unlink()
        if self.interruption and (interrupt or self.stopping):
            raise Interrupted(self.interruption)

    def loop(self):
        temp = self.run / 'tmp'
        temp.mkdir(mode=0o700)
        try:
            tools = None
            # A worker waiting for the App remains controllable, including stop before the first turn.
            with bridge.app_lock(self.socket, self.tick):
                if not self.research:
                    tools = Tools(self.meta, temp, self.run.parent.parent.parent, self.socket,
                                  output_limit=self.output_limit, seconds=self.command_seconds, tick=self.tick)
                    tools.probe()
                self.waiting = False
                while True:
                    self.tick(interrupt=False)
                    self.interruption = None
                    if self.pending:
                        self.run_turn(self.pending.popleft(), tools)
                    else:
                        with locked(self.run):
                            if not any(self.run.glob('control-*.json')):
                                (self.run / 'closing').touch()
                                break
        except Interrupted as error:
            self.status, self.reason = 'interrupted', str(error)
        finally:
            shutil.rmtree(temp)
