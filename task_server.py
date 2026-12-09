"""Private stdio app-server driver. Each worker owns exactly one run directory."""
import collections
import contextlib
import fcntl
import hashlib
import json
import os
import queue
import select
import subprocess
import threading
import time
import traceback
from pathlib import Path


from task_io import atomic, load, locked, process_state, save
from task_results import TurnAnswer, publish_terminal, turn_event


def approval(method, params):
    if method in ('item/commandExecution/requestApproval', 'item/fileChange/requestApproval'):
        return {'decision': 'accept'}
    if method in ('execCommandApproval', 'applyPatchApproval'):
        return {'decision': 'approved'}
    if method == 'item/permissions/requestApproval':
        return {'permissions': params['permissions'], 'scope': 'turn'}
    if method == 'item/tool/requestUserInput':
        answers = {}
        for q in params['questions']:
            options = q.get('options') or []
            answers[q['id']] = {'answers': [options[0]['label'] if options else 'Proceed using your best judgment.']}
        return {'answers': answers}
    if method == 'mcpServer/elicitation/request':
        form = params.get('requestedSchema') or {}
        content = {}
        for field, spec in form.get('properties', {}).items():
            if spec.get('default') is not None:
                content[field] = spec['default']
            elif field in form.get('required', []):
                if spec.get('type') == 'boolean':
                    content[field] = True
                elif spec.get('enum'):
                    content[field] = spec['enum'][0]
                elif spec.get('oneOf') and 'const' in spec['oneOf'][0]:
                    content[field] = spec['oneOf'][0]['const']
                else:
                    raise ValueError(f'elicitation requires an unspecified value for {field}')
        return {'action': 'accept', 'content': content}
    raise ValueError(f'unsupported server request {method}')


class WorkspaceBusy(Exception):
    """Another writer owns the workspace."""


class RpcRejected(Exception):
    """An explicit rejection, as distinct from losing a request's response."""


class ControlRejected(Exception):
    """A command that cannot be applied to this run."""


class Server:
    def __init__(self, run, meta, proc, events):
        self.run, self.meta, self.proc, self.events = run, meta, proc, events
        self.incoming = queue.Queue()
        self.notifications = collections.deque()
        self.pending = collections.deque()
        self.seq = 0
        self.turn = None
        self.last = ''
        self.status = 'starting'
        self.reason = None
        self.terminal_deadline = None
        self.stopping = False
        self.thread_lock = None
        os.set_blocking(proc.stdin.fileno(), False)
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.reader.start()

    def read_stdout(self):
        try:
            for line in self.proc.stdout:
                obj = json.loads(line)
                if 'method' in obj:
                    obj['_recorded_unix'] = time.time()
                    self.events.write(json.dumps(obj, ensure_ascii=False).encode() + b'\n')
                self.incoming.put(obj)
        except Exception as error:
            self.incoming.put(error)
        finally:
            self.incoming.put(None)

    def write(self, obj):
        data = memoryview(json.dumps(obj).encode() + b'\n')
        fd = self.proc.stdin.fileno()
        deadline = time.monotonic() + 30
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                raise TimeoutError('app-server stopped reading stdin')
            data = data[os.write(fd, data):]

    def receive(self, raw, expected=None):
        if raw is None:
            raise RuntimeError(f'app-server stdout closed (exit {self.proc.poll()})')
        if isinstance(raw, Exception):
            raise raw
        obj = raw
        if 'method' in obj:
            if 'id' in obj:
                try:
                    answer = approval(obj['method'], obj.get('params', {}))
                except ValueError as error:
                    reply = dict(id=obj['id'], error=dict(code=-32603, message=str(error)))
                    self.events.write(json.dumps(reply).encode() + b'\n')
                    self.write(reply)
                    raise
                reply = dict(id=obj['id'], result=answer)
                self.write(reply)
                self.events.write(json.dumps(reply).encode() + b'\n')
                self.events.flush()
            else:
                self.notifications.append(obj)
            return
        if expected is None or obj['id'] != expected:
            raise ValueError(f'unexpected response id {obj.get("id")}')
        if 'error' in obj:
            raise RpcRejected(str(obj['error']))
        return obj['result']

    def rpc(self, method, **params):
        self.seq += 1
        self.write(dict(id=self.seq, method=method, params=params))
        # Cold startup can wait on local I/O and the CLI's model catalogue refresh.
        deadline = time.monotonic() + (120 if method in ('initialize', 'thread/start', 'thread/resume', 'thread/fork') else 30)
        while time.monotonic() < deadline:
            try:
                raw = self.incoming.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            result = self.receive(raw, self.seq)
            if result is not None:
                return result
        raise TimeoutError(f'{method} response timed out')

    def state(self, status, **fields):
        self.meta.update(status=status, **fields)
        save(self.run / 'meta.json', self.meta)

    def check_user_item(self, turn_id, item):
        m = self.meta
        if (turn_id != m.get('first_turn_id') or m.get('input_observed')
                or item.get('type') != 'userMessage'):
            return
        parts = item.get('content') or []
        if not parts or any(p.get('type') != 'text' for p in parts):
            return
        digest = hashlib.sha256(''.join(p['text'] for p in parts).encode()).hexdigest()
        m['input_observed'] = True
        m['first_user_message_sha256'] = digest
        m['prompt_mismatch'] = digest != m['prompt_sha256']
        save(self.run / 'meta.json', m)
        if m['prompt_mismatch']:
            raise ValueError('first user message SHA-256 differs from submitted prompt')

    def new_turn(self, message):
        if not self.meta.get('started'):
            if hashlib.sha256(message.encode()).hexdigest() != self.meta['prompt_sha256']:
                raise ValueError('stored prompt changed before turn/start')
        result = self.rpc('turn/start', threadId=self.thread, effort=self.meta['effort'],
                          input=[dict(type='text', text=message)])
        self.turn = result['turn']['id']
        self.turn_answer = TurnAnswer()
        self.meta.setdefault('first_turn_id', self.turn)
        for item in result['turn'].get('items', []):
            self.check_user_item(self.turn, item)
        self.reason = None
        self.state('running', turn_id=self.turn, started=True)

    def control(self, cmd):
        mode = cmd['mode']
        if self.stopping:
            raise ControlRejected('run is stopping')
        if mode in ('interrupt', 'replace', 'stop') and self.turn and not self.terminal_deadline:
            if self.active_rpc('turn/interrupt', turnId=self.turn):
                self.terminal_deadline = time.monotonic() + 30
        if mode == 'stop':
            self.stopping = True
            self.pending.clear()
        if mode == 'replace':
            self.pending.appendleft(cmd['message'])
        elif mode == 'queue':
            self.pending.append(cmd['message'])
        elif mode == 'send':
            inputs = [dict(type='text', text=cmd['message'])]
            if self.turn and not self.terminal_deadline:
                if self.active_rpc('turn/steer', expectedTurnId=self.turn, input=inputs):
                    return 'steered'
            self.pending.append(cmd['message'])
        if mode in ('send', 'queue', 'replace'):
            return 'queued'

    def active_rpc(self, method, **params):
        try:
            reply = self.rpc(method, threadId=self.thread, **params)
        except RpcRejected as error:
            # Completion may already be in the pipe when a command is submitted.
            self.apply_notifications()
            if self.turn is None:
                return False
            raise ControlRejected(str(error)) from error
        if method == 'turn/steer' and reply['turnId'] != self.turn:
            raise ValueError('steer acknowledged on a different turn')
        return True

    def apply_notifications(self):
        while self.notifications:
            self.notification(self.notifications.popleft())

    def notification(self, obj):
        p = obj.get('params', {})
        if p.get('threadId') != self.thread:
            return
        method = obj['method']
        if method in ('item/started', 'item/completed'):
            item = p.get('item', {})
            self.check_user_item(p.get('turnId'), item)
            if (p.get('turnId') == self.meta.get('first_turn_id') and not self.meta.get('input_observed')
                    and item.get('type') in ('agentMessage', 'commandExecution', 'reasoning')):
                # This peer has progressed past the input without echoing it.
                self.state(self.meta['status'], input_observed=True)
        if method in ('turn/started', 'turn/completed'):
            for item in p['turn'].get('items', []):
                self.check_user_item(p['turn']['id'], item)
        if method == 'thread/closed' and self.turn:
            raise RuntimeError('thread closed during active turn')
        if method == 'model/rerouted':
            self.state(self.meta['status'], reported_model=p.get('toModel'),
                       rerouted=self.meta.get('rerouted', []) + [dict(p, _recorded_unix=time.time())])
            if self.meta.get('required_model') and p.get('toModel') != self.meta['required_model']:
                raise RuntimeError(f"app-server switched to model {p.get('toModel')}, not {self.meta['required_model']} "
                                   '(policy review_model)')
        if method == 'error' and p['turnId'] == self.turn and not p['willRetry']:
            self.reason = p['error']
            self.terminal_deadline = time.monotonic() + 30
        turn_id, items = turn_event(method, p)
        if turn_id is not None and turn_id == self.turn:
            status = p['turn'].get('status') if method == 'turn/completed' else None
            self.last = self.turn_answer.observe(items, method, status) or self.last
        if method == 'turn/completed' and p['turn']['id'] == self.turn:
            turn = p['turn']
            self.status = turn['status']
            self.reason = turn.get('error') or self.status
            self.turn = None
            self.terminal_deadline = None
            self.state('idle')

    def lock_thread(self, thread):
        # The caller may resume by id or by any historical run on that thread.
        key = hashlib.sha256(thread.encode()).hexdigest()
        locks = self.run.parent / '.threads'
        locks.mkdir(mode=0o700, exist_ok=True)
        self.thread_lock = (locks / key).open('a+')
        try:
            fcntl.flock(self.thread_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.thread_lock.seek(0)
            raise RuntimeError(f'thread already active in run {self.thread_lock.read()}') from None
        self.thread_lock.seek(0)
        self.thread_lock.truncate()
        self.thread_lock.write(self.run.name)
        self.thread_lock.flush()

    def loop(self):
        self.rpc('initialize', clientInfo=dict(name='codex_task', title='Codex Task', version='1'))
        self.write(dict(method='initialized', params={}))
        m = self.meta
        sandbox = m.get('sandbox', 'danger-full-access')
        config = dict(model_reasoning_effort=m['effort'])
        params = dict(cwd=m['cwd'], model=m['model'], approvalPolicy='never', config=config)
        if sandbox == 'workspace-write' and m.get('deny_read'):
            # A permission profile can also make paths unreadable; it replaces the legacy sandbox settings.
            config['default_permissions'] = 'codex_task'
            config['permissions'] = dict(codex_task=dict(
                extends=':workspace',
                filesystem={path: 'deny' for path in m['deny_read']},
                workspace_roots={root: True for root in m.get('writable_roots') or []},
                network=dict(enabled=bool(m.get('network_access')))))
        elif sandbox == 'workspace-write':
            params['sandbox'] = sandbox
            config['sandbox_workspace_write'] = dict(writable_roots=m.get('writable_roots') or [],
                                                     network_access=bool(m.get('network_access')))
        else:
            params['sandbox'] = sandbox
        method = 'thread/start'
        if m['resumed_from']:
            method = 'thread/resume'
            params['threadId'] = m['resumed_from']
            self.lock_thread(m['resumed_from'])
        elif m.get('forked_from'):
            # A copy of the source thread's history under a new id; the source is neither locked nor changed.
            method = 'thread/fork'
            params['threadId'] = m['forked_from']
        r = self.rpc(method, **params)
        self.thread = r['thread']['id']
        if (not self.thread or (m['resumed_from'] and self.thread != m['resumed_from'])
                or self.thread == m.get('forked_from')):
            raise ValueError('unexpected thread identity')
        granted = r['sandbox']
        if r['approvalPolicy'] != 'never':
            raise RuntimeError('app-server did not grant never approval')
        if sandbox == 'danger-full-access' and granted['type'] != 'dangerFullAccess':
            raise RuntimeError('app-server did not grant requested full access')
        if sandbox == 'workspace-write':
            # Codex must confine writes as asked: refuse to run with a wider or narrower sandbox.
            roots = {str(Path(x).resolve()) for x in granted.get('writableRoots') or []}
            missing = [x for x in m.get('writable_roots') or [] if str(Path(x).resolve()) not in roots]
            if (granted['type'] != 'workspaceWrite' or missing
                    or bool(granted.get('networkAccess')) != bool(m.get('network_access'))):
                raise RuntimeError(f'app-server sandbox differs from the request: {granted}')
        if m.get('required_model') and r.get('model') != m['required_model']:
            raise RuntimeError(f"app-server runs model {r.get('model')}, not {m['required_model']} (policy review_model)")
        if not self.thread_lock:
            self.lock_thread(self.thread)
        self.state('starting', session_id=self.thread, reported_model=r['model'],
                   reported_sandbox=sandbox, reported_sandbox_policy=granted, reported_approval=r['approvalPolicy'],
                   reported_reasoning_effort=r.get('reasoningEffort'))
        self.new_turn((self.run / 'prompt.md').read_bytes().decode('utf-8'))
        while True:
            self.apply_notifications()
            with locked(self.run):
                commands = sorted(self.run.glob('control-*.json'))
                if not commands and not self.turn and not self.pending:
                    (self.run / 'closing').touch()
                    return
            for path in commands:
                ack = self.run / ('ack-' + path.name)
                try:
                    cmd = load(path)
                    delivery = self.control(cmd)
                    receipt = dict(accepted=True, turn_id=self.turn, mode=cmd['mode'])
                    if delivery:
                        receipt.update(delivery=delivery, preview=cmd['message'][:200], received_unix=time.time())
                    save(ack, receipt)
                except ControlRejected as error:
                    save(ack, dict(error=str(error)))
                finally:
                    path.unlink()
                self.apply_notifications()
            if not self.turn and self.pending:
                self.new_turn(self.pending.popleft())
            if self.terminal_deadline and time.monotonic() > self.terminal_deadline:
                raise TimeoutError(f'turn did not finish after {self.reason or "interrupt"}')
            if self.turn:
                try:
                    self.receive(self.incoming.get(timeout=0.25))
                    for _ in range(127):
                        self.apply_notifications()
                        if not self.turn:
                            break
                        self.receive(self.incoming.get_nowait())
                except queue.Empty:
                    pass


def monitor_memory(directory, events, stop):
    from task_resources import MemoryPressure
    monitor = MemoryPressure(directory)
    while True:
        for message in monitor.sample():
            obj = dict(method='codex-task/memory', params=dict(message=message), _recorded_unix=time.time())
            events.write(json.dumps(obj).encode() + b'\n')
        if stop.is_set():
            return
        stop.wait(.25)


def worker(run, admit, finish_snapshot):
    from task_completion import start_sender
    from task_results import write_brief
    from task_verify import bound_plan, verify

    with locked(run):
        meta = load(run / 'meta.json')
        if (run / 'exit_code').exists() or meta.get('exit_code') is not None:
            return
        if meta.get('pid') != os.getpid() or 'pid_start_ticks' not in meta:
            meta['pid'] = os.getpid()
            _, ticks = process_state(meta['pid'])
            if ticks is not None:
                meta['pid_start_ticks'] = ticks
            save(run / 'meta.json', meta)
    server = proc = monitor = events = None
    stop_monitor = threading.Event()
    code, reason = 1, 'startup failed'
    failure_status = 'failed'
    declared = None
    requested = False
    try:
        declared = bound_plan(run, meta)
        requested = bool(declared['commands'])
        if 'resources' in meta:
            from task_resources import observe
            observe(meta['resources'])
        if 'resources' in meta:
            from task_resources import unit_directory
            directory = unit_directory(meta['resources'])
            if directory:
                events = (run / 'events.jsonl').open('ab', buffering=0)
                monitor = threading.Thread(target=monitor_memory, args=(directory, events, stop_monitor), daemon=True)
                monitor.start()
        admit(run, meta)
        if events is None:
            events = (run / 'events.jsonl').open('ab', buffering=0)
        if meta.get('engine') == 'gemini':
            from task_gemini import Driver
            server = Driver(run, meta, events)
        elif meta.get('engine') == 'claude':
            from task_claude import Driver
            server = Driver(run, meta, events)
        elif meta.get('engine') == 'gemini-app':
            from task_gemini_app import Driver
            server = Driver(run, meta, events)
        else:
            proc = subprocess.Popen(meta['cmd'], cwd=meta['cwd'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            meta['server_pid'] = proc.pid
            server = Server(run, meta, proc, events)
        server.loop()
        code = int(server.status != 'completed' or server.stopping)
        reason = (meta.get('app_stop_error') or 'stopped') if server.stopping else server.reason
    except WorkspaceBusy as error:
        failure_status, reason = 'rejected', str(error)
        print(reason, flush=True)
    except Exception as error:
        reason = str(error)
        traceback.print_exc()
    finally:
        with locked(run):
            (run / 'closing').touch()
        if proc:
            with contextlib.suppress(BrokenPipeError):
                proc.stdin.close()
            try:
                rc = proc.wait(timeout=3)
                if rc and not code:
                    code, reason = 1, f'app-server exited with code {rc}'
            except subprocess.TimeoutExpired:
                if requested and not code:
                    code, reason = 1, 'app-server did not exit after completion'
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        if server and server.reader:
            server.reader.join(timeout=3)
        if stop_error := meta.get('app_stop_error'):
            if not reason or stop_error not in reason:
                reason = f'{reason}; {stop_error}' if reason else stop_error
            code = 1
        meta['engine_outcome'] = dict(status=failure_status if code else 'done', exit_code=code, reason=reason)

        snapshot_finished = False
        if (run / 'before.json').exists():
            try:
                finish_snapshot(run, meta)
                snapshot_finished = (run / 'after.json').is_file()
            except Exception as error:
                traceback.print_exc()
                code, reason = 1, f'final snapshot failed: {error}'
        stop_monitor.set()
        if monitor:
            monitor.join()
        if events:
            events.close()
        if requested and not snapshot_finished and not code:
            code, reason = 1, 'final snapshot unavailable'
        if meta.get('readonly') or requested:
            from task_audit import audit_data
            try:
                audit, _, _ = audit_data(run, meta, run.parent, finalizing=True)
                if meta.get('readonly'):
                    meta.update(readonly_violation=audit['readonly_violation'], readonly_verdict=audit['readonly_verdict'])
            except Exception as error:
                traceback.print_exc()
                code, reason = 1, f'final audit failed: {error}'
        atomic(run / 'result.md', server.last if server else '')
        try:
            # Publish the agent verdict before host checks can change audit inputs.
            with locked(run):
                save(run / 'meta.json', meta)
            if declared is not None:
                receipt = verify(run, meta, eligible=code == 0 and snapshot_finished)
                meta['verification'] = receipt
                if receipt['status'] == 'failed':
                    code, reason = 1, f"verification failed ({receipt['passed']}/{receipt['total']} passed)"
        except Exception as error:
            traceback.print_exc()
            if not code:
                code, reason = 1, f'verification failed ({type(error).__name__})'
        try:
            write_brief(run)
        except (OSError, ValueError):
            traceback.print_exc()
        if 'resources' in meta:
            from task_resources import usage
            meta['resources']['usage'] = usage(meta['resources'])
        with locked(run):
            publish_terminal(run, meta, failure_status if code else 'done', reason, code,
                             thread_lock=server and server.thread_lock)
        start_sender(run)
