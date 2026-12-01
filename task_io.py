"""Shared run files, process identity and control lock."""
import contextlib
import errno
import fcntl
import json
import os
import struct
import sys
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


def jsonl_records(path, skip=(), *, methods=()):
    try:
        stream = path.open('rb')
    except FileNotFoundError:
        return
    with stream:
        for raw in stream:
            if not raw.endswith(b'\n') or raw.startswith(skip) or (methods and not any(m in raw for m in methods)):
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _darwin_libc():
    import ctypes
    return ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)


def _darwin_process_state(pid):
    import ctypes

    class ProcBsdInfo(ctypes.Structure):
        _fields_ = [
            ('pbi_flags', ctypes.c_uint32),
            ('pbi_status', ctypes.c_uint32),
            ('pbi_xstatus', ctypes.c_uint32),
            ('pbi_pid', ctypes.c_uint32),
            ('pbi_ppid', ctypes.c_uint32),
            ('pbi_uid', ctypes.c_uint32),
            ('pbi_gid', ctypes.c_uint32),
            ('pbi_ruid', ctypes.c_uint32),
            ('pbi_rgid', ctypes.c_uint32),
            ('pbi_svuid', ctypes.c_uint32),
            ('pbi_svgid', ctypes.c_uint32),
            ('rfu_1', ctypes.c_uint32),
            ('pbi_comm', ctypes.c_char * 16),
            ('pbi_name', ctypes.c_char * 32),
            ('pbi_nfiles', ctypes.c_uint32),
            ('pbi_pgid', ctypes.c_uint32),
            ('pbi_pjobc', ctypes.c_uint32),
            ('e_tdev', ctypes.c_uint32),
            ('e_tpgid', ctypes.c_uint32),
            ('pbi_nice', ctypes.c_int32),
            ('pbi_start_tvsec', ctypes.c_uint64),
            ('pbi_start_tvusec', ctypes.c_uint64),
        ]

    libc = _darwin_libc()
    info = ProcBsdInfo()
    ctypes.set_errno(0)
    # PROC_PIDTBSDINFO = 3, SZOMB = 5.
    size = libc.proc_pidinfo(int(pid), 3, ctypes.c_uint64(0), ctypes.byref(info), ctypes.sizeof(info))
    if size > 0:
        state = b'Z' if info.pbi_status == 5 else b'R'
        return state, int(info.pbi_start_tvsec) * 1_000_000 + int(info.pbi_start_tvusec)
    err = ctypes.get_errno()
    if err == errno.ESRCH:
        # On macOS, proc_pidinfo returns ESRCH for zombies as well as gone PIDs,
        # whereas kill(pid, 0) still succeeds for an unreaped zombie.
        os.kill(int(pid), 0)
        return b'Z', None
    if err == errno.EPERM:
        return None, None
    os.kill(int(pid), 0)
    return None, None


def _darwin_process_cmdline(pid):
    import ctypes

    libc = _darwin_libc()
    # CTL_KERN = 1, KERN_PROCARGS2 = 49.
    mib = (ctypes.c_int * 3)(1, 49, int(pid))
    length = ctypes.c_size_t(0)
    ctypes.set_errno(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(length), None, 0) != 0 or length.value < 4:
        err = ctypes.get_errno()
        if err == errno.ESRCH:
            raise ProcessLookupError(err, os.strerror(err))
        if err == errno.EPERM:
            raise PermissionError(err, os.strerror(err))
        raise OSError(err, os.strerror(err))
    buf = ctypes.create_string_buffer(length.value)
    ctypes.set_errno(0)
    if libc.sysctl(mib, 3, buf, ctypes.byref(length), None, 0) != 0:
        err = ctypes.get_errno()
        if err == errno.ESRCH:
            raise ProcessLookupError(err, os.strerror(err))
        if err == errno.EPERM:
            raise PermissionError(err, os.strerror(err))
        raise OSError(err, os.strerror(err))
    raw = buf.raw[:length.value]
    argc = struct.unpack_from('=i', raw, 0)[0]
    pos = raw.find(b'\0', 4)
    if pos < 0:
        return []
    while pos < len(raw) and raw[pos] == 0:
        pos += 1
    argv = []
    for _ in range(max(0, argc)):
        end = raw.find(b'\0', pos)
        if end < 0:
            break
        argv.append(raw[pos:end])
        pos = end + 1
    return argv


def process_state(pid):
    # /proc/PID/stat fields 3 and 22 follow the parenthesized command name.
    try:
        raw = Path(f'/proc/{int(pid)}/stat').read_bytes()
    except (FileNotFoundError, PermissionError):
        if sys.platform == 'darwin':
            return _darwin_process_state(pid)
        # On hosts without procfs, signal 0 checks existence without sending a signal.
        os.kill(int(pid), 0)
        return None, None
    stat = raw.rsplit(b')', 1)[1].split()
    return stat[0], int(stat[19])


def process_cmdline(pid):
    try:
        return Path(f'/proc/{int(pid)}/cmdline').read_bytes().rstrip(b'\0').split(b'\0')
    except FileNotFoundError:
        if sys.platform == 'darwin':
            return _darwin_process_cmdline(pid)
        raise


@contextlib.contextmanager
def locked(run):
    with (run / 'control.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
