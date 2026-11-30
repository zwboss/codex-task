"""Read-only milestone stream for codex-task runs on Linux and macOS."""
import heapq
import json
import os
import shlex
import shutil
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from functools import partial
from pathlib import Path

from task_engines import view
from task_io import load, process_cmdline, process_state

POLL_SECONDS = 0.25
CHILD_GRACE = 2.0


class LineTail:
    """Read appended bytes once and retain any unfinished record between polls."""
    def __init__(self, path, from_start):
        self.path = path
        self.offset = 0
        self.inode = None
        self.last_size = -1
        self.partial = bytearray()
        if from_start:
            return
        try:
            with path.open('rb') as stream:
                self.inode = os.fstat(stream.fileno()).st_ino
                end = stream.seek(0, os.SEEK_END)
                # A record already in flight at attach time is still a new event.
                while end:
                    start = max(0, end - 8192)
                    stream.seek(start)
                    newline = stream.read(end - start).rfind(b'\n')
                    if newline >= 0:
                        self.offset = start + newline + 1
                        break
                    end = start
        except FileNotFoundError:
            pass

    def lines(self):
        try:
            stream = self.path.open('rb')
        except FileNotFoundError:
            return
        with stream:
            stat = os.fstat(stream.fileno())
            if self.inode == stat.st_ino and stat.st_size == self.last_size:
                return
            if self.inode != stat.st_ino or stat.st_size < self.offset:
                self.offset = 0
                self.partial.clear()
            self.inode = stat.st_ino
            self.last_size = stat.st_size
            stream.seek(self.offset)
            for line in stream:
                self.offset += len(line)
                if not line.endswith(b'\n'):
                    self.partial.extend(line)
                    break
                if self.partial:
                    self.partial.extend(line)
                    line = bytes(self.partial)
                    self.partial.clear()
                yield line


def last_activity(run, meta):
    """Read only the final complete record when attaching to a large run."""
    path = run / 'events.jsonl'
    legacy = not path.exists() and 'status' not in meta
    if legacy:
        path = run / 'codex.log'
    end = LineTail(path, False).offset
    if not end:
        return None, None
    try:
        with path.open('rb') as f:
            pos = end - 1
            while pos:
                start = max(0, pos - 8192)
                f.seek(start)
                i = f.read(pos - start).rfind(b'\n')
                pos = start
                if i >= 0:
                    pos += i + 1
                    break
            f.seek(pos)
            raw = f.read(end - pos)
            stamp = os.fstat(f.fileno()).st_mtime
        if legacy:
            return 'legacy log', stamp
        obj = json.loads(raw)
        return obj.get('method', 'rpc response'), obj.get('_recorded_unix', stamp)
    except FileNotFoundError:
        return None, None
    except ValueError:
        return 'invalid record', stamp


def detail(value):
    if isinstance(value, dict):
        return value.get('message') or json.dumps(value, ensure_ascii=False)
    return str(value)


def emit(category, text='', *, fields='', limit, stamp=None):
    text = ' '.join(text.split())
    limit = max(1, limit - len(fields))
    if len(text) > limit:
        text = text[:limit - 1] + '…'
    when = datetime.now() if stamp is None else datetime.fromtimestamp(stamp)
    print(f"{when:%H:%M} {category}: {fields}{text}", flush=True)


class Milestones:

    def __init__(self, run, from_start, commands, limit, cursor=None):
        self.run = run
        self.commands = commands
        self.limit = limit
        self.events = LineTail(run / 'events.jsonl', from_start)
        self.log = LineTail(run / 'codex.log', from_start)
        self.seen = set() if from_start else set(run.glob('ack-control-*.json'))
        self.plan = {}
        self.activity = (None, None)
        self.event_count = 0

        self.cursor = cursor
        self.output_queue = []
        self.positions = {
            name: (tail.inode, tail.offset) for name, tail in (('events', self.events), ('log', self.log))
        }
        self.dirty = False
        if cursor:
            cursor.restore(self)

    def output(self, *args, **kwargs):
        if self.cursor:
            self.output_queue.append((args, kwargs))
        else:
            emit(*args, **kwargs)

    def checkpoint(self, *, force=False):
        if not self.cursor:
            return
        if self.output_queue:
            from task_cursor import delivery

            with delivery():
                for args, kwargs in self.output_queue:
                    emit(*args, **kwargs)
                self.cursor.store(self)
            self.output_queue.clear()
            self.dirty = False
        elif force and self.dirty:
            self.cursor.store(self)
            self.dirty = False

    def consumed(self, name):
        if self.cursor:
            tail = getattr(self, name)
            self.positions[name] = (tail.inode, tail.offset - len(tail.partial))
            self.dirty = True
            self.checkpoint()

    def record_activity(self, kind, stamp):
        self.activity = kind, stamp
        self.event_count += 1
        if self.cursor and self.cursor.state.get('stalled'):
            self.cursor.state['recovered_activity'] = True

    def event(self, obj, thread, stamp):
        output = partial(self.output, limit=self.limit, stamp=stamp)
        p = obj.get('params') or {}
        if thread and p.get('threadId') and p['threadId'] != thread:
            return
        method = obj.get('method')
        turn = p.get('turn') or {}
        if method == 'codex-task/memory':
            output('memory', p['message'])
        elif method == 'task/notice':
            output('notice', p.get('message', ''))
        elif method == 'turn/started':
            self.plan.clear()
            output('turn', 'started ' + turn.get('id', ''))
        elif method in ('turn/completed', 'turn/interrupted'):
            state = turn.get('status') or method.split('/')[1]
            error = detail(turn['error']) if turn.get('error') else ''
            output('turn', f"{state} {turn.get('id', '')} {error}")
        elif method == 'turn/plan/updated':
            plan = {s['step']: s['status'] for s in p['plan']}
            changes = [f'{status} {step}' for step, status in plan.items()
                       if self.plan.get(step) != status]
            changes.extend(f'removed {step}' for step in self.plan if step not in plan)
            self.plan = plan
            if changes:
                output('plan', ' | '.join(changes))
        elif method in ('error', 'thread/realtime/error') or obj.get('error'):
            error = detail(p.get('error') or obj.get('error') or p)
            output('error', error, fields='retrying ' if p.get('willRetry') else '')
        elif method == 'item/agentMessage/snapshot':
            text = p.get('text', '').strip()
            if text:
                output('agent', text[-self.limit:], fields='partial ')
        elif method == 'item/completed':
            item = p['item']
            if item['type'] == 'agentMessage' and item.get('text', '').strip():
                output('agent', item['text'])
            elif self.commands and item['type'] == 'commandExecution':
                code, ms = item.get('exitCode'), item.get('durationMs')
                if (code is not None and code != 0) or (ms is not None and ms > 60000):
                    duration = 'unknown' if ms is None else f'{ms / 1000:g}s'
                    fields = f"exit_code={code if code is not None else 'unknown'} duration={duration} "
                    output('command', item['command'], fields=fields)

    def drain(self, meta):
        receipts = []
        queued = set()
        scanned_at = self.collect_receipts(receipts, queued)
        for line in self.events.lines():
            try:
                obj = view(json.loads(line))
                stamp = obj.get('_recorded_unix') or self.events.path.stat().st_mtime
                self.record_activity(obj.get('method', 'rpc response'), stamp)
                # Untimed RPC replies have no milestone. Their file mtime can
                # be much newer than the surrounding events during replay.
                if 'method' not in obj and not obj.get('error'):
                    self.consumed('events')
                    continue
                if stamp > scanned_at:
                    # This event arrived during the poll. Pick up any receipt
                    # published between the original scan and this event.
                    scanned_at = self.collect_receipts(receipts, queued)
                while receipts and receipts[0][0] < stamp:
                    self.emit_receipt(heapq.heappop(receipts))
                self.event(obj, meta.get('session_id'), stamp)
            except (ValueError, KeyError, TypeError, AttributeError):
                self.output('error', 'invalid event in events.jsonl', limit=self.limit)
            self.consumed('events')
        if 'status' not in meta and not self.events.path.exists():
            for line in self.log.lines():
                self.record_activity('legacy log', self.log.path.stat().st_mtime)
                msg = line.decode(errors='replace').strip()
                if msg.startswith('session id: '):
                    self.output('session', msg.removeprefix('session id: '), limit=self.limit)
                elif msg.lower().startswith('error:'):
                    self.output('error', msg[6:], limit=self.limit)
                self.consumed('log')
        while receipts:
            self.emit_receipt(heapq.heappop(receipts))

        self.checkpoint(force=True)

    def collect_receipts(self, receipts, queued):
        scanned_at = time.time()
        for ack in set(self.run.glob('ack-control-*.json')) - self.seen - queued:
            try:
                receipt = load(ack)
                stamp = receipt.get('received_unix') or ack.stat().st_mtime
            except (FileNotFoundError, ValueError):
                continue
            queued.add(ack)
            heapq.heappush(receipts, (stamp, ack, receipt))
        return scanned_at

    def emit_receipt(self, entry):
        stamp, ack, receipt = entry
        self.seen.add(ack)
        self.dirty = True
        if 'error' in receipt:
            self.output('error', detail(receipt['error']), limit=self.limit, stamp=stamp)
        elif receipt.get('accepted') and receipt.get('mode') not in ('interrupt', 'stop'):
            label = 'control' if receipt.get('mode') is None else 'send'
            self.output(label, receipt.get('delivery', 'accepted'), limit=self.limit, stamp=stamp)
        self.checkpoint()


def worker_gone(meta):
    pid = meta.get('pid')
    if not pid:
        return False
    try:
        state, ticks = process_state(pid)
        if state in (b'Z', b'X'):
            return True
        if ticks is None:
            return False
        if 'pid_start_ticks' in meta:
            return meta['pid_start_ticks'] != ticks
        # Pre-upgrade metadata identifies either the Python worker or the exec
        # wrapper shell. A recycled PID may belong to another live process.
        cmd = meta.get('cmd') or []
        if len(cmd) > 1 and meta.get('run'):
            argv = process_cmdline(pid)
            if cmd[1] == 'app-server':
                return argv[-2:] != [b'_worker', os.fsencode(meta['run'])]
            if cmd[1] == 'exec':
                marker = shlex.quote(str(Path(meta['run']) / 'exit_code'))
                return b'-c' not in argv or os.fsencode(marker) not in argv[-1]
    except (FileNotFoundError, ProcessLookupError):
        return True
    return False


def terminal(run, meta):
    code_path = run / 'exit_code'
    if meta.get('engine') == 'gemini-app':
        from task_gemini_app_process import recover
        meta = recover(run, meta)
    # A published result takes precedence over PID inspection, including after PID reuse.
    if not code_path.exists() and not worker_gone(meta):
        return None
    try:
        code = code_path.read_text().strip()
    except FileNotFoundError:
        code = ''
    if code:
        # The worker commits final metadata before publishing exit_code.
        try:
            meta = load(run / 'meta.json')
        except (FileNotFoundError, ValueError):
            pass
        status = meta.get('status') or ('done' if code == '0' else 'failed')
        return code, status, detail(meta.get('reason') or status)
    if worker_gone(meta):
        resources = meta.get('resources', {})
        if resources.get('mode') == 'systemd' and resources.get('unit') and shutil.which('systemctl'):
            # ExecStopPost may still be publishing the OOM/signal receipt.
            import subprocess
            state = subprocess.run(['systemctl', '--user', 'is-active', resources['unit']],
                                   capture_output=True, text=True)
            if state.stdout.strip() in ('active', 'activating', 'deactivating') or code_path.exists():
                return None
        return 'unknown', 'failed', 'worker disappeared before writing exit_code'
    return None


def next_child(run, visited):
    deadline = time.monotonic() + CHILD_GRACE
    inspected = set(visited)
    while True:
        children = []
        for path in run.parent.glob('*/meta.json'):
            if path.parent in inspected:
                continue
            try:
                m = load(path)
            except (FileNotFoundError, ValueError):
                continue
            inspected.add(path.parent)  # parent_run is fixed at launch.
            if m.get('parent_run') == run.name:
                children.append((m.get('started_unix', 0), path.parent))
        if children:
            return max(children)[1]
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_SECONDS)


@contextmanager
def open_stream(run, *, from_start, cursor, commands=False, max_chars=400):
    if cursor:
        from task_cursor import cursor_lock
    with cursor_lock(run, cursor) if cursor else nullcontext() as checkpoint:
        yield Milestones(run, from_start, commands, max_chars, checkpoint)


def watch(
    run,
    *,
    from_start=False,
    commands=False,
    follow_children=False,
    max_chars=400,
    stall_minutes=10,
    cursor=None,
    prepared=None,
):
    try:
        run = run.resolve()
        visited = {run}
        if not run.is_dir():
            raise FileNotFoundError(f'unknown run: {run}')
        while True:
            reader = (nullcontext(prepared) if prepared is not None else
                      open_stream(run, from_start=from_start, commands=commands, max_chars=max_chars, cursor=cursor))
            with reader as stream:
                prepared = None
                checkpoint = stream.cursor
                state = checkpoint.state if checkpoint else {}
                stalled = state.get('stalled', False)
                remind_at = state.get('remind_at')
                if remind_at and not stalled and stream.activity[1] is not None:
                    remind_at = max(remind_at, stream.activity[1] + stall_minutes * 60)
                attached = time.time()
                last_verified = time.monotonic()
                while True:
                    try:
                        meta = load(run / 'meta.json')
                    except (FileNotFoundError, ValueError):
                        meta = {}
                    end = terminal(run, meta)
                    if remind_at is None:
                        if stream.activity[1] is None:
                            stream.activity = last_activity(run, meta)
                        last = stream.activity[1] or meta.get('started_unix', attached)
                        remind_at = last + stall_minutes * 60
                    count = stream.event_count
                    if meta or end:
                        stream.drain(meta)
                    if stream.event_count != count or state.get('recovered_activity'):
                        if stalled:
                            stream.output('activity', '已恢复', limit=max_chars)
                        state.pop('recovered_activity', None)
                        stalled = False
                        remind_at = stream.activity[1] + stall_minutes * 60
                    if not end and time.time() >= remind_at:
                        kind, stamp = stream.activity
                        when = (
                            datetime.fromtimestamp(stamp).isoformat(timespec='seconds') if stamp else 'unknown'
                        )
                        stream.output(
                            'stall', f'可能卡住 last_event={kind or "none"} time={when}', limit=max_chars
                        )
                        stalled = True
                        remind_at = time.time() + stall_minutes * 60
                    if checkpoint and (stalled, remind_at) != (state.get('stalled'), state.get('remind_at')):
                        state.update(stalled=stalled, remind_at=remind_at)
                        stream.dirty = True
                        stream.checkpoint(force=True)
                    if end:
                        break
                    # Old workers published their PID only after the startup RPCs.
                    # Allow them to initialize, but report an unverifiable run.
                    if meta.get('pid'):
                        last_verified = time.monotonic()
                    elif time.monotonic() - last_verified >= 120:
                        end = ('unknown', 'unknown', 'missing worker PID and exit_code')
                        break
                    time.sleep(POLL_SECONDS)
                code, status, reason = end
                if not state.get('ended'):
                    state['ended'] = True
                    stream.output(
                        'end', reason, fields=f'exit_code={code} status={status} reason=', limit=max_chars
                    )
                    stream.checkpoint()
                child = (
                    (run.parent / state['child'] if 'child' in state else next_child(run, visited))
                    if follow_children
                    else None
                )
                if child is None:
                    return int(code == 'unknown')
                if state.get('child') != child.name:
                    state['child'] = child.name
                    stream.output('follow', f'{run.name} -> {child.name}', limit=max_chars)
                    stream.checkpoint()
            visited.add(child)
            run, from_start = child, True
    except BrokenPipeError:
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        emit('end', str(error), fields='exit_code=unknown status=watch_failed reason=', limit=max_chars)
        return 1
    except KeyboardInterrupt:
        emit(
            'end',
            'watch interrupted',
            fields='exit_code=unknown status=watch_interrupted reason=',
            limit=max_chars,
        )
        return 130
