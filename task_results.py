"""Select final answers and restore them when a worker cannot close its run."""
import hashlib
import json
import re
import shutil
import subprocess
import time

from task_io import atomic, jsonl_records, load, locked, save

CODEX_ANSWER_EVENTS = (b'"item/started"', b'"item/completed"', b'"turn/started"', b'"turn/completed"')
STARTUP_GRACE = 600
BRIEF_SECTIONS = dict(conclusion='结论', changes='改动摘要', assumption_diff='前提变动', unverified='未验证边界')
SECTION_KEYS = {label: key for key, label in BRIEF_SECTIONS.items()}
BRIEF_BYTES = 1024
FENCE = re.compile(rb'^ {0,3}(`{3,}|~{3,})([^\r\n]*)')
HEADING = re.compile(rb'^ {0,3}##(?:[ \t]+|\r?\n|$)')


def clip_utf8(text, size):
    return text.encode('utf-8', errors='replace')[:size].decode('utf-8', errors='ignore')


def _result_brief(path):
    """Hash and scan the result with bounded reads, including oversized single lines."""
    digest = hashlib.sha256()
    head, tail = bytearray(), bytearray()
    sections = {}
    total = 0
    section, fence = None, None
    new_line = True
    cut = False
    try:
        stream = path.open('rb')
    except FileNotFoundError:
        return None
    with stream:
        while chunk := stream.readline(32 * 1024):
            digest.update(chunk)
            total += len(chunk)
            head.extend(chunk[:BRIEF_BYTES - len(head)])
            tail.extend(chunk)
            del tail[:-(BRIEF_BYTES // 2)]
            heading = None
            if new_line:
                marker = FENCE.match(chunk)
                if marker:
                    marks, rest = marker.groups()
                    if fence is None and (marks.startswith(b'~') or b'`' not in rest):
                        fence = marks
                    elif fence and marks.startswith(fence) and not rest.strip() and chunk.endswith(b'\n'):
                        fence = None
                elif fence is None and (chunk.endswith(b'\n') or len(chunk) < 32 * 1024):
                    match = HEADING.match(chunk)
                    if match:
                        title = chunk[match.end():].rstrip()
                        bare = title.rstrip(b'#')
                        if bare.endswith((b' ', b'\t')):
                            title = bare.rstrip(b' \t')
                        heading = SECTION_KEYS.get(title.decode('utf-8', errors='replace'))
                        section = heading
                        if heading:
                            sections.setdefault(heading, bytearray())
            new_line = chunk.endswith(b'\n')
            if section and not heading:
                body = sections[section]
                room = BRIEF_BYTES - len(body)
                body.extend(chunk[:room])
                cut |= len(chunk) > room
    structured = bool(sections)
    excerpt = ''
    if not structured:
        cut = total > BRIEF_BYTES
        if cut:
            first = head[:448].decode('utf-8', errors='ignore')
            last = tail[-448:].decode('utf-8', errors='ignore')
            omitted = total - len(first.encode()) - len(last.encode())
            excerpt = f'{first}\n… 省略 {omitted} 字节 …\n{last}'
        else:
            excerpt = head.decode('utf-8', errors='replace')
    return dict(version=1, result_sha256=digest.hexdigest(), result_bytes=total, structured=structured,
                sections={key: sections.get(key, b'').decode('utf-8', errors='ignore').strip()
                          for key in BRIEF_SECTIONS}, excerpt=excerpt, truncated=cut)


def read_brief(run, *, cached=True):
    from task_verify import read_receipt

    result = run / 'result.md'
    brief = None
    if cached:
        try:
            with (run / 'brief.json').open('rb') as stream:
                raw = stream.read(32 * 1024 + 1)
            stored = json.loads(raw) if len(raw) <= 32 * 1024 else None
            if _valid_brief(stored):
                with result.open('rb') as stream:
                    digest = hashlib.sha256()
                    size = 0
                    while chunk := stream.read(64 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                if stored['result_sha256'] == digest.hexdigest() and stored['result_bytes'] == size:
                    brief = stored
        except (OSError, ValueError, RecursionError):
            pass
    if brief is None:
        brief = _result_brief(result)
    if brief is None:
        return None
    receipt = read_receipt(run)
    brief['verification'] = ({key: receipt[key] for key in ('status', 'passed', 'total')} if receipt else None)
    return brief


def _valid_brief(stored):
    if not isinstance(stored, dict) or type(stored.get('version')) is not int or stored['version'] != 1:
        return False
    sections = stored.get('sections')
    return (isinstance(sections, dict) and sections.keys() == BRIEF_SECTIONS.keys()
            and all(isinstance(value, str) and len(value.encode('utf-8')) <= BRIEF_BYTES
                    for value in [*sections.values(), stored.get('excerpt')])
            and type(stored.get('structured')) is bool and type(stored.get('truncated')) is bool
            and type(stored.get('result_bytes')) is int and isinstance(stored.get('result_sha256'), str))


def write_brief(run):
    save(run / 'brief.json', read_brief(run, cached=False))


def brief_text(brief, *, limit=4 * BRIEF_BYTES + 128):
    if brief is None:
        return clip_utf8('(no result.md)', limit)
    if not brief['structured']:
        excerpt = brief['excerpt']
        encoded = excerpt.encode('utf-8', errors='replace')
        if len(encoded) <= limit:
            return excerpt
        marker = '\n… 省略 …\n'
        room = limit - len(marker.encode())
        if room < 0:
            return clip_utf8(excerpt, limit)
        first = clip_utf8(excerpt, room // 2)
        tail_size = room - len(first.encode())
        last = encoded[-tail_size:].decode('utf-8', errors='ignore') if tail_size else ''
        return first + marker + last
    sections = [(f'## {label}\n', brief['sections'][key]) for key, label in BRIEF_SECTIONS.items()
                if brief['sections'][key]]
    remaining = limit - sum(len(title.encode()) + 2 for title, _ in sections)
    if remaining < 0:
        return ''
    lines = []
    for i, (title, body) in enumerate(sections):
        body = clip_utf8(body, remaining // (len(sections) - i))
        remaining -= len(body.encode())
        lines.append(title + body)
    return '\n\n'.join(lines)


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
    marker = run / 'verify_pgid.json'
    if code.exists() and not marker.exists() or not abandoned(meta, allow_missing_pid=allow_missing_pid):
        return meta
    with locked(run):
        current = load(run / 'meta.json')
        if code.exists() and not marker.exists() or not abandoned(current, allow_missing_pid=allow_missing_pid):
            return current
        from task_engines import managed_run, runs_directory
        managed = managed_run(run, current, runs_directory())
        if marker.exists() and managed:
            from task_verify import cleanup_group
            try:
                identity = load(marker)
            except (OSError, ValueError):
                return current
            if not cleanup_group(identity):
                return current
            marker.unlink(missing_ok=True)
        if code.exists():
            return current
        reason = 'worker disappeared before writing exit_code'
        empty_result = ''
        if current.get('engine') == 'gemini-app':
            from task_gemini_app_process import cleanup
            if managed:
                cleanup(run)
            empty_result = reason + '\n'
        publish_failure(run, current, reason, empty_result=empty_result)
    if managed and current.get('notify_command'):
        from task_completion import start_sender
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
