"""Register local process groups and finish abandoned desktop runs when observed."""
import json
import os
import signal
import time

from task_io import load, locked, process_state
from task_results import publish_failure

PROCESS_FILE = 'local_process.json'


def kill_group(pgid):
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    return True


def recover(run, meta):
    if meta.get('engine') != 'gemini-app' or (run / 'exit_code').exists():
        return meta
    from task_watch import worker_gone

    if not worker_gone(meta):
        return meta
    with locked(run):
        current = load(run / 'meta.json')
        if (run / 'exit_code').exists() or not worker_gone(current):
            return current

        marker = run / PROCESS_FILE
        if marker.exists():
            process = load(marker)
            pgid = process['pgid']
            try:
                state, ticks = process_state(pgid)
            except (ProcessLookupError, FileNotFoundError):
                # A group can outlive its leader. The kernel retains the group ID until it empties.
                state = ticks = None
            killed = (ticks is None or ticks == process['start_ticks']) and kill_group(pgid)
            if command := process.get('command'):
                exit_code = -signal.SIGKILL if killed and state not in (None, b'Z', b'X') else None
                event = dict(method='task/command', params=dict(command, status='interrupted', exit_code=exit_code),
                             _recorded_unix=time.time())
                with (run / 'events.jsonl').open('a+b', buffering=0) as events:
                    # A worker can die during its last event write.
                    if events.tell() > 0:
                        events.seek(-1, os.SEEK_END)
                        if events.read(1) != b'\n':
                            events.write(b'\n')
                    events.write(json.dumps(event).encode() + b'\n')
            marker.unlink()

        reason = 'worker disappeared before writing exit_code'
        return publish_failure(run, current, reason, empty_result=reason + '\n')
