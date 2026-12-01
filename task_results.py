"""Select final answers and restore them when a worker cannot close its run."""
import shutil
import subprocess
import time

from task_io import atomic, jsonl_records, load, locked, save

CODEX_ANSWER_EVENTS = (b'"item/started"', b'"item/completed"', b'"turn/started"', b'"turn/completed"')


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


def publish_failure(run, meta, reason, *, empty_result=''):
    """Restore the result before publishing terminal metadata. Hold the run lock."""
    result = run / 'result.md'
    try:
        answer = result.read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        answer = ''
    if not answer.strip():
        atomic(result, recorded_answer(run, meta) or empty_result)
    meta.update(status='failed', reason=reason, ended_unix=time.time())
    save(run / 'meta.json', meta)
    atomic(run / 'exit_code', '1\n')
    return meta


def recover_run(run, meta):
    from task_watch import worker_gone

    code = run / 'exit_code'
    if code.exists() or not worker_gone(meta):
        return meta
    if meta.get('engine') == 'gemini-app':
        from task_gemini_app_process import recover
        return recover(run, meta)
    resources = meta.get('resources', {})
    if resources.get('mode') == 'systemd' and resources.get('unit') and shutil.which('systemctl'):
        # Give ExecStopPost time to publish its more specific OOM or signal receipt.
        try:
            state = subprocess.run(['systemctl', '--user', 'is-active', resources['unit']],
                                   capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            return meta
        if state.stdout.strip() in ('active', 'activating', 'deactivating'):
            return meta
    with locked(run):
        current = load(run / 'meta.json')
        if code.exists() or not worker_gone(current):
            return current
        return publish_failure(run, current, 'worker disappeared before writing exit_code')
