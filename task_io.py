"""Shared run files, process identity and control lock."""
import contextlib
import fcntl
import json
import os
from pathlib import Path


def atomic(path, text):
    import uuid
    tmp = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    tmp.write_text(text)
    tmp.replace(path)


def save(path, obj):
    atomic(path, json.dumps(obj, ensure_ascii=False, indent=1))


def load(path):
    return json.loads(path.read_text())


def process_state(pid):
    # /proc/PID/stat fields 3 and 22 follow the parenthesized command name.
    try:
        raw = Path(f'/proc/{int(pid)}/stat').read_bytes()
    except (FileNotFoundError, PermissionError):
        # On hosts without procfs, signal 0 checks existence without sending a signal.
        os.kill(int(pid), 0)
        return None, None
    stat = raw.rsplit(b')', 1)[1].split()
    return stat[0], int(stat[19])


@contextlib.contextmanager
def locked(run):
    with (run / 'control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
