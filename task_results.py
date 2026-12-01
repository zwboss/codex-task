"""Select final answers and restore them when a worker cannot close its run."""
import shutil
import subprocess
import time

from task_io import atomic, jsonl_records, load, locked, save

CODEX_ANSWER_EVENTS = (b'"item/started"', b'"item/completed"', b'"turn/started"', b'"turn/completed"')
STARTUP_GRACE = 600


def turn_event(method, params):
    if method in ('item/started', 'item/completed'):
        return params.get('turnId'), (params.get('item') or {},)
    if method in ('turn/started', 'turn/completed'):
        turn = params.get('turn') or {}
        return turn.get('id'), turn.get('items') or ()
    return None, ()


class TurnAnswer:
    def __init__(self):
        self.phased = False
        self.unphased = ''

    def observe(self, items, method, status=None):
        """Return a final answer established by this event, if any."""
        final = ''
        for item in items:
            if not isinstance(item, dict) or item.get('type') != 'agentMessage':
                continue
            phase = item.get('phase')
            self.phased |= phase is not None
            if method not in ('item/completed', 'turn/completed'):
                continue
            text = item.get('text')
            text = text if isinstance(text, str) and text.strip() else ''
            if phase is None and text:
                self.unphased = text
            elif phase == 'final_answer' and text:
                final = text
        if final:
            return final
        return self.unphased if status == 'completed' and not self.phased else ''


def recorded_answer(run, meta):
    session = meta.get('session_id')
    if not session or meta.get('prompt_mismatch'):
        return ''
    engine = meta.get('engine') or 'codex'
    methods = CODEX_ANSWER_EVENTS if engine == 'codex' else (b'"task/final_answer"',)
    first_turn = meta.get('first_turn_id')
    seen_first_turn = not first_turn
    turns = {}
    answer = ''
    for event in jsonl_records(run / 'events.jsonl', methods=methods):
        method, params = event.get('method'), event.get('params') or {}
        if not isinstance(params, dict):
            continue
        if engine != 'codex':
            if method == 'task/final_answer' and params.get('session') == session:
                text = params.get('text')
                if isinstance(text, str) and text.strip():
                    answer = text
            continue
        if params.get('threadId') != session:
            continue
        turn_id, items = turn_event(method, params)
        if not turn_id:
            if seen_first_turn and method == 'item/completed':
                answer = TurnAnswer().observe(items, method) or answer
            continue
        seen_first_turn |= turn_id == first_turn
        if not seen_first_turn:
            continue
        if turn_id not in turns:
            turns[turn_id] = TurnAnswer()
        turn = turns[turn_id]
        status = params['turn'].get('status') if method == 'turn/completed' else None
        answer = turn.observe(items, method, status) or answer
        if method == 'turn/completed':
            del turns[turn_id]
    return answer


def publish_terminal(run, meta, status, reason, code, *, thread_lock=None):
    """The caller holds the run lock. Exit code is the last file published."""
    meta.update(status=status, reason=reason, ended_unix=time.time(), exit_code=code)
    if meta.get('notify_command'):
        meta.setdefault('notification', dict(status='pending'))
    save(run / 'meta.json', meta)
    if thread_lock:
        thread_lock.close()
    atomic(run / 'exit_code', f'{code}\n')


def publish_failure(run, meta, reason, *, empty_result=''):
    """Restore the result before publishing terminal metadata. Hold the run lock."""
    if (code := meta.get('exit_code')) is not None:
        # The worker had already committed the result and terminal metadata.
        atomic(run / 'exit_code', f'{code}\n')
        return meta
    result = run / 'result.md'
    try:
        answer = result.read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        answer = ''
    if not answer.strip():
        atomic(result, recorded_answer(run, meta) or empty_result)
    publish_terminal(run, meta, 'failed', reason, 1)
    return meta


def abandoned(meta, *, allow_missing_pid=False):
    from task_watch import worker_gone

    if not worker_gone(meta):
        started = meta.get('started_unix', time.time())
        if meta.get('pid') or not allow_missing_pid or time.time() - started < STARTUP_GRACE:
            return False
    resources = meta.get('resources', {})
    if resources.get('mode') == 'systemd' and resources.get('unit') and shutil.which('systemctl'):
        # Give ExecStopPost time to publish its more specific OOM or signal receipt.
        try:
            state = subprocess.run(['systemctl', '--user', 'is-active', resources['unit']],
                                   capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return False
        if state.stdout.strip() in ('active', 'activating', 'deactivating'):
            return False
    return True


def recover_run(run, meta, *, allow_missing_pid=False):
    code = run / 'exit_code'
    if code.exists() or not abandoned(meta, allow_missing_pid=allow_missing_pid):
        return meta
    with locked(run):
        current = load(run / 'meta.json')
        if code.exists() or not abandoned(current, allow_missing_pid=allow_missing_pid):
            return current
        reason = 'worker disappeared before writing exit_code'
        empty_result = ''
        if current.get('engine') == 'gemini-app':
            from task_gemini_app_process import cleanup
            cleanup(run)
            empty_result = reason + '\n'
        publish_failure(run, current, reason, empty_result=empty_result)
    if current.get('notify_command'):
        from task_completion import start_sender
        from task_engines import engine_of, root, runs_directory

        # Read-only commands accept copied run directories. Only managed runs can execute saved commands.
        if run.resolve().parent == root(runs_directory(), engine_of(current)).resolve():
            start_sender(run)
    return current


def sweep_runs(runs, apply):
    from task_completion import notification_pending, start_sender

    for path in sorted(runs.glob('*/meta.json')):
        try:
            meta = load(path)
        except (OSError, ValueError):
            continue
        run = path.parent
        if not (run / 'exit_code').exists():
            if not abandoned(meta, allow_missing_pid=True):
                continue
            if apply:
                recover_run(run, meta, allow_missing_pid=True)
                if not (run / 'exit_code').exists():
                    continue
            yield dict(run=run.name, result='recovered' if apply else 'would recover')
        elif (notification_pending(meta) and run.resolve().parent == runs.resolve()
              and (not meta.get('pid') or abandoned(meta))):
            if apply:
                start_sender(run)
            yield dict(run=run.name, result='checked notification' if apply else 'would check notification')
