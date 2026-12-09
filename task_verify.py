"""Host checks declared by the caller. Only the live worker executes them."""

import contextlib
import json
import os
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import time

from task_io import load, locked, process_state, save

MAX_COMMANDS = 16
MAX_COMMAND_BYTES = 8 * 1024
LOG_BYTES = 128 * 1024
TOTAL_TIMEOUT = 600
DEFAULT_TIMEOUT = 120
GROUP_EXIT_TIMEOUT = 2

# The supervisor does not start the command until the worker has recorded its
# identity. Its stdin also closes automatically if the worker disappears.
SUPERVISOR = '''
import os, select, signal, subprocess, sys

status_fd = int(sys.argv[1])
if os.read(0, 1) != b"G":
    os._exit(125)
try:
    child = subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, close_fds=True)
except (OSError, ValueError) as error:
    os.write(status_fd, b"E" + type(error).__name__.encode("ascii"))
else:
    os.close(1)
    os.close(2)
    while child.poll() is None:
        ready, _, _ = select.select([0], [], [], .1)
        if ready and not os.read(0, 1):
            os.killpg(os.getpgrp(), signal.SIGKILL)
    os.write(status_fd, b"C" + str(child.returncode).encode("ascii"))
os.killpg(os.getpgrp(), signal.SIGKILL)
'''


def group_alive(pgid):
    """Count live group members, treating exited zombies as unable to write."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        listed = subprocess.run(['/bin/ps', '-axo', 'pgid=,stat='], capture_output=True,
                                text=True, timeout=2, check=True)
        members = [line.split() for line in listed.stdout.splitlines()]
        matches = [fields for fields in members if len(fields) >= 2 and fields[0].isdigit()
                   and int(fields[0]) == pgid]
        if matches:
            return any(not fields[1].startswith(('Z', 'X')) for fields in matches)
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    except (OSError, subprocess.SubprocessError):
        return True


def cleanup_group(identity, *, timeout=1):
    """Stop a group only while its recorded leader still has the same identity."""
    if not isinstance(identity, dict):
        return False
    pid, pgid, ticks = identity.get('pid'), identity.get('pgid'), identity.get('start_ticks')
    if (type(pid) is not int or pid <= 1 or type(pgid) is not int or pgid != pid
            or type(ticks) is not int or ticks <= 0):
        return False
    if not group_alive(pgid):
        return True
    try:
        state, actual = process_state(pid)
        if state not in (b'Z', b'X') and actual == ticks and os.getpgid(pid) == pgid and os.getsid(pid) == pid:
            os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    deadline = time.monotonic() + timeout
    while group_alive(pgid) and time.monotonic() < deadline:
        time.sleep(.02)
    return not group_alive(pgid)


def command_argv(command):
    if '\0' in command or len(os.fsencode(command)) > MAX_COMMAND_BYTES:
        raise ValueError('verification commands must be at most 8 KiB and contain no NUL')
    argv = shlex.split(command, posix=True)
    if not argv or not argv[0]:
        raise ValueError('empty verification command')
    quote = None
    escaped = False
    for char in command:
        if escaped:
            escaped = False
        elif char == '\\' and quote != "'":
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char in ';&|<>\n':
            raise ValueError("unquoted shell operator in verification command (use sh -c '...' explicitly)")
    return argv


def plan(commands=(), timeout=DEFAULT_TIMEOUT):
    if len(commands) > MAX_COMMANDS:
        raise ValueError(f'at most {MAX_COMMANDS} verification commands are allowed')
    return dict(version=1, source_run=None, per_command_timeout_s=timeout, total_timeout_s=TOTAL_TIMEOUT,
                commands=[dict(id=f'v{i}', argv=command_argv(cmd)) for i, cmd in enumerate(commands, 1)])


def validate_plan(declared):
    """Validate a stored plan before a continuation can inherit it."""
    if not isinstance(declared, dict) or type(declared.get('version')) is not int or declared['version'] != 1:
        raise ValueError('unsupported plan version')
    if declared.keys() - {'version', 'source_run', 'per_command_timeout_s', 'total_timeout_s', 'commands'}:
        raise ValueError('unknown verification plan field')
    source = declared.get('source_run')
    if source is not None and not isinstance(source, str):
        raise ValueError('invalid plan source')
    timeout = declared.get('per_command_timeout_s')
    total_timeout = declared.get('total_timeout_s')
    if (type(timeout) is not int or timeout < 1 or type(total_timeout) is not int
            or not 1 <= total_timeout <= TOTAL_TIMEOUT):
        raise ValueError('invalid verification timeout')
    commands = declared.get('commands')
    if not isinstance(commands, list) or len(commands) > MAX_COMMANDS:
        raise ValueError('invalid verification commands')
    for i, command in enumerate(commands, 1):
        if not isinstance(command, dict) or command.keys() != {'id', 'argv'} or command.get('id') != f'v{i}':
            raise ValueError('invalid verification command id')
        argv = command.get('argv')
        if (not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv)
                or not argv[0] or any('\0' in arg for arg in argv)):
            raise ValueError('invalid verification command arguments')
        try:
            size = sum(len(os.fsencode(arg)) for arg in argv) + len(argv) - 1
        except UnicodeEncodeError as error:
            raise ValueError('invalid verification command encoding') from error
        if size > MAX_COMMAND_BYTES:
            raise ValueError('verification command exceeds 8 KiB')
    return declared


def bind_plan(run, meta):
    """The launcher owns this record. Publish meta.json only after the record is complete."""
    record = dict(run_id=run.name, cwd=os.path.realpath(meta['cwd']), verify_plan=validate_plan(meta['verify_plan']))
    fd = os.open(run / 'verify_plan.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        os.fchmod(fd, 0o400)
        json.dump(record, stream)


def _bound_launch(run, meta):
    path = run / 'verify_plan.json'
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if 'verify_plan' not in meta and 'verify_plan_file' not in meta:
            return meta.get('cwd'), plan()  # Runs predating host verification have neither record.
        raise ValueError('missing launch verification plan') from None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o400 or info.st_uid != os.getuid():
            raise ValueError('invalid launch verification plan file')
        record = json.load(stream)
    resolved = run.resolve()
    if (not isinstance(record, dict) or record.get('run_id') != resolved.name
            or record['run_id'] != meta.get('run_id') or meta.get('run') != str(resolved)
            or not isinstance(record.get('cwd'), str) or record['cwd'] != meta.get('cwd')
            or os.path.realpath(record['cwd']) != record['cwd']):
        raise ValueError('run or cwd differs from the launch verification plan')
    original = validate_plan(record.get('verify_plan'))
    if validate_plan(meta.get('verify_plan')) != original:
        raise ValueError('metadata differs from the launch verification plan')
    return record['cwd'], original


def bound_plan(run, meta):
    _, declared = _bound_launch(run, meta)
    return declared


def _check(command, cwd, log, deadline, *, run=None):
    start = time.monotonic()
    total = 0
    head, tail = bytearray(), bytearray()
    half = LOG_BYTES // 2
    code = None
    status = 'start_error'
    error = None

    def capture(chunk):
        nonlocal total
        total += len(chunk)
        keep = min(half - len(head), len(chunk))
        head.extend(chunk[:keep])
        tail.extend(chunk[keep:])
        if len(tail) > half:
            del tail[:-half]

    status_read, status_write = os.pipe()
    try:
        try:
            proc = subprocess.Popen([sys.executable, '-I', '-S', '-c', SUPERVISOR, str(status_write), *command['argv']],
                                    cwd=cwd, shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(status_write,),
                                    env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        except (OSError, ValueError) as exc:
            error = type(exc).__name__
        else:
            os.close(status_write)
            status_write = None
            identity = None
            recorded = False
            killed = False
            with proc, selectors.DefaultSelector() as selector:
                try:
                    state, ticks = process_state(proc.pid)
                    if (state in (b'Z', b'X') or type(ticks) is not int or ticks <= 0
                            or os.getpgid(proc.pid) != proc.pid or os.getsid(proc.pid) != proc.pid):
                        raise RuntimeError('cannot establish verification process identity')
                    identity = dict(pid=proc.pid, pgid=proc.pid, start_ticks=ticks)
                    if run is not None and (run / 'meta.json').exists():
                        with locked(run):
                            if (run / 'verify.stop').exists():
                                raise InterruptedError('verification stopped')
                            save(run / 'verify_pgid.json', identity)
                            recorded = True
                    proc.stdin.write(b'G')
                    proc.stdin.flush()
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise subprocess.TimeoutExpired(command['argv'], 0)
                        chunk = os.read(proc.stdout.fileno(), 64 * 1024)
                        if not chunk:
                            break
                        capture(chunk)
                    proc.wait(timeout=max(0, deadline - time.monotonic()))
                    outcome = os.read(status_read, 128)
                    if outcome.startswith(b'C'):
                        code = int(outcome[1:])
                        status = 'passed' if code == 0 else 'failed'
                    elif outcome.startswith(b'E'):
                        error = outcome[1:].decode('ascii', errors='replace')
                    else:
                        status, error = 'failed', 'SupervisorExited'
                except subprocess.TimeoutExpired:
                    status = 'timeout'
                except InterruptedError:
                    status, error = 'failed', 'stopped'
                except (BrokenPipeError, ProcessLookupError):
                    stopped = run is not None and (run / 'verify.stop').exists()
                    status, error = 'failed', 'stopped' if stopped else 'SupervisorExited'
                finally:
                    if proc.poll() is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        killed = True
                    supervisor_code = proc.wait()
                    if status == 'timeout':
                        code = supervisor_code
                    if killed:
                        os.set_blocking(proc.stdout.fileno(), False)
                        drain_deadline = time.monotonic() + .25
                        while time.monotonic() < drain_deadline:
                            try:
                                chunk = os.read(proc.stdout.fileno(), 64 * 1024)
                            except BlockingIOError:
                                break
                            except InterruptedError:
                                continue
                            if not chunk:
                                break
                            capture(chunk)
                    if recorded:
                        group_deadline = time.monotonic() + GROUP_EXIT_TIMEOUT
                        while group_alive(identity['pgid']):
                            if time.monotonic() >= group_deadline:
                                if status != 'timeout':
                                    status, error = 'failed', 'GroupStillAlive'
                                break
                            time.sleep(.05)
                        else:
                            with locked(run):
                                marker = run / 'verify_pgid.json'
                                if marker.exists() and load(marker) == identity:
                                    marker.unlink()
    finally:
        if status_write is not None:
            os.close(status_write)
        os.close(status_read)
    log.write_bytes(head + tail)
    return dict(id=command['id'], status=status, exit_code=code, output_bytes=total,
                truncated=total > LOG_BYTES, log=f'verify/{log.name}', error=error,
                elapsed_seconds=round(time.monotonic() - start, 3))


def verify(run, meta, *, eligible):
    cwd, declared = _bound_launch(run, meta)
    commands = declared.get('commands', [])
    checks = []
    if not commands:
        status = 'not_requested'
    elif not eligible:
        status = 'skipped'
    else:
        status = 'passed'
        directory = run / 'verify'
        directory.mkdir(exist_ok=True)
        deadline = time.monotonic() + declared['total_timeout_s']
    for command in commands:
        now = time.monotonic()
        stopped = (run / 'verify.stop').exists()
        pending_group = (run / 'verify_pgid.json').exists()
        if not eligible or now >= deadline or stopped or pending_group:
            checks.append(dict(id=command['id'], status='skipped', exit_code=None,
                               reason=('engine did not succeed' if not eligible else
                                       'stopped' if stopped else 'previous group still active' if pending_group
                                       else 'total timeout')))
        else:
            timeout = min(deadline - now, declared['per_command_timeout_s'])
            checks.append(_check(command, cwd, directory / f"{command['id']}.log", now + timeout,
                                 run=run))
    passed = sum(check['status'] == 'passed' for check in checks)
    if status == 'passed' and passed < len(commands):
        status = 'failed'
    receipt = dict(status=status, passed=passed, total=len(commands))
    save(run / 'verify.json', dict(version=1, **receipt, checks=checks))
    return dict(**receipt, record='verify.json')


def read_receipt(run):
    """Return a host receipt for display, including for copied and legacy runs."""
    try:
        with (run / 'verify.json').open('rb') as stream:
            raw = stream.read(32 * 1024 + 1)
        if len(raw) > 32 * 1024:
            return None
        record = json.loads(raw)
        if not isinstance(record, dict) or type(record.get('version')) is not int or record['version'] != 1:
            return None
        checks = record.get('checks')
        if not isinstance(checks, list) or len(checks) > MAX_COMMANDS:
            return None
        statuses = {'passed', 'failed', 'timeout', 'start_error', 'skipped'}
        for i, check in enumerate(checks, 1):
            code = check.get('exit_code') if isinstance(check, dict) else None
            if (not isinstance(check, dict) or check.get('id') != f'v{i}'
                    or check.get('status') not in statuses
                    or (code is not None and (type(code) is not int or not -255 <= code <= 255))):
                return None
        passed = sum(c['status'] == 'passed' for c in checks)
        status = record.get('status')
        valid = (not checks and status == 'not_requested' or checks and (
            status == 'passed' and passed == len(checks)
            or status == 'failed' and passed < len(checks)
            or status == 'skipped' and all(c['status'] == 'skipped' for c in checks)))
        if valid and record.get('passed') == passed and record.get('total') == len(checks):
            return record
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return None
