"""Client and LaunchAgent management for the Gemini desktop bridge."""
import contextlib
import errno
import fcntl
import json
import os
import plistlib
import re
import shlex
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path
from xml.parsers.expat import ExpatError

from task_engines import EngineError
from task_io import atomic, process_cmdline, process_state
from task_resources import setting

LABEL = 'io.codex-task.gemini-app-bridge'
INSTALL_HINT = 'hint: run `codex-task gemini-app install`, authorize /bin/sh in Accessibility, then run `codex-task gemini-app check`'
MAX_LINE = 16 * 1024 * 1024
LAUNCHCTL_TIMEOUT = 10


class BridgeError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(f'{code}: {message}')
        self.code = code


class BridgeConnectionError(BridgeError):
    pass


def socket_path(runs):
    return Path(os.environ.get('CODEX_TASK_GEMINI_APP_SOCKET') or runs.parent / 'gemini-app.sock').resolve()


def check_socket_parent(path):
    info = path.parent.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError(errno.EACCES, 'socket parent must be owned by this user and writable only by its owner')


def peer_uid(sock):
    if sys.platform == 'darwin':
        import ctypes
        from task_io import _darwin_libc

        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if _darwin_libc().getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        return uid.value
    if hasattr(socket, 'SO_PEERCRED'):
        credentials = struct.Struct('iII')
        return credentials.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))[1]
    raise OSError(errno.ENOTSUP, 'Unix peer credentials unavailable')


def connect(path):
    try:
        check_socket_parent(path)
        info = path.stat()
        if not stat.S_ISSOCK(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
            raise OSError(errno.EACCES, 'expected a user-owned 0600 Unix socket')
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(.2)
            sock.connect(str(path))
            if peer_uid(sock) != os.getuid():
                raise OSError(errno.EACCES, 'bridge socket peer belongs to a different UID')
        except BaseException:
            sock.close()
            raise
        return sock
    except OSError as error:
        raise BridgeConnectionError(
            'ENGINE_NOT_FOUND', f'Gemini App bridge unavailable ({error.strerror or error}); {INSTALL_HINT}'
        ) from error


def available(path):
    # Discovery is side-effect free and does not wait for the UI.
    try:
        with connect(path):
            return True
    except BridgeError:
        return False


def require(runs):
    path = socket_path(runs)
    try:
        with connect(path):
            return str(path)
    except BridgeError as error:
        raise EngineError('ENGINE_NOT_FOUND', str(error).split(': ', 1)[1], 3) from error


@contextlib.contextmanager
def app_lock(path, tick=lambda: None):
    """Hold the UI across open, sends and local tool actions. The OS releases it on worker death."""
    check_socket_parent(path)
    lock_path = path.with_suffix('.client.lock')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'a'):
        while True:
            tick()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(.1)
        yield


def request(path, op, *, timeout=45, tick=lambda: None, event=lambda _: None,
            trace=lambda *_: None, **fields):
    """One request per connection. Disconnecting cancels an active bridge operation."""
    deadline = time.monotonic() + timeout
    message = dict(op=op, deadline_unix=time.time() + timeout, **fields)
    payload = json.dumps(message, ensure_ascii=False).encode() + b'\n'
    if len(payload) > MAX_LINE:
        raise BridgeError('REQUEST_TOO_LARGE', 'bridge request exceeds 16 MiB')
    with connect(path) as sock:
        trace('request', message)
        buffer = bytearray()
        try:
            # sendall with a short socket timeout can partially deliver a request.
            remaining = memoryview(payload)
            while remaining:
                tick()
                if time.monotonic() >= deadline:
                    raise BridgeError('TIMEOUT', f'Gemini App {op} timed out')
                try:
                    size = sock.send(remaining)
                except socket.timeout:
                    continue
                except OSError as error:
                    raise BridgeError('BRIDGE_DISCONNECTED', f'Gemini App bridge disconnected during {op}') from error
                if not size:
                    raise BridgeError('BRIDGE_DISCONNECTED', f'Gemini App bridge disconnected during {op}')
                remaining = remaining[size:]
            while True:
                tick()
                if time.monotonic() >= deadline:
                    raise BridgeError('TIMEOUT', f'Gemini App {op} timed out')
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError as error:
                    raise BridgeError('BRIDGE_DISCONNECTED', f'Gemini App bridge disconnected during {op}') from error
                if not chunk:
                    raise BridgeError('BRIDGE_DISCONNECTED', f'Gemini App bridge disconnected during {op}')
                buffer.extend(chunk)
                while (end := buffer.find(b'\n')) >= 0:
                    if end > MAX_LINE:
                        raise BridgeError('BRIDGE_PROTOCOL', 'response exceeds 16 MiB')
                    data = buffer[:end]
                    del buffer[:end + 1]
                    try:
                        reply = json.loads(data)
                    except ValueError as error:
                        raise BridgeError('BRIDGE_PROTOCOL', 'invalid response JSON') from error
                    if not isinstance(reply, dict):
                        raise BridgeError('BRIDGE_PROTOCOL', 'expected an object from the bridge')
                    trace('response', reply)
                    if 'event' in reply:
                        event(reply)
                    elif reply.get('ok') is True:
                        return reply
                    else:
                        raise BridgeError(reply.get('code', 'BRIDGE_PROTOCOL'), reply.get('message', 'bridge rejected request'))
                if len(buffer) > MAX_LINE:
                    raise BridgeError('BRIDGE_PROTOCOL', 'response exceeds 16 MiB')
        finally:
            # The Swift server checks EOF during long operations and stops its own generation.
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


def timeout(research=False):
    return setting('GEMINI_APP_RESEARCH_TIMEOUT' if research else 'GEMINI_APP_TIMEOUT',
                   5400 if research else 1800, 1, 86400)


def launch_agent_plist():
    return Path.home() / 'Library/LaunchAgents' / f'{LABEL}.plist'


def plist_program(plist):
    try:
        with plist.open('rb') as stream:
            try:
                config = plistlib.load(stream)
            except (AttributeError, ValueError, ExpatError):
                return None
    except OSError:
        return None
    args = config.get('ProgramArguments') if isinstance(config, dict) else None
    if isinstance(args, list) and args and isinstance(args[0], str):
        return args[0]
    return None


def bridge_arguments(binary, path):
    # A trapped signal interrupts the initial wait. Wait again in the trap
    # with signals ignored so the shell stays the parent until the child exits.
    script = f"""child= pending_signal=
stop() {{
    if [ -z "$child" ]; then
        pending_signal=$1
        return
    fi
    trap '' TERM INT HUP
    kill -s "$1" "$child" 2>/dev/null
    wait "$child"
    if [ "$1" = HUP ]; then exit 129; fi
    exit 0
}}
trap 'stop TERM' TERM INT
trap 'stop HUP' HUP
{shlex.quote(str(binary))} {shlex.quote(str(path))} & child=$!
if [ -n "$pending_signal" ]; then stop "$pending_signal"; fi
wait "$child" || exit "$?"; :"""
    return ['/bin/sh', '-c', script]


def parent_is_sh(pid, path):
    if path is None:
        return None
    if path == '/bin/sh':
        return True
    # macOS /bin/sh can exec a system shell in place, retaining /bin/sh as argv[0].
    if path not in ('/bin/bash', '/bin/dash', '/bin/zsh'):
        return False
    if type(pid) is not int or pid <= 0:
        return None
    try:
        argv = process_cmdline(pid)
        return argv[0] == b'/bin/sh' if argv else None
    except OSError:
        return None


def launchctl(*args, timeout=LAUNCHCTL_TIMEOUT):
    return subprocess.run(['/bin/launchctl', *args], capture_output=True, text=True, timeout=timeout)


def running_process_start(pid):
    try:
        state, started = process_state(pid)
    except (FileNotFoundError, ProcessLookupError):
        return None
    return started if state not in (b'Z', b'X') else None


def wait_for_agent(target, *, registered, old_process=None):
    deadline = time.monotonic() + LAUNCHCTL_TIMEOUT
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            status = launchctl('print', target, timeout=remaining)
        except subprocess.TimeoutExpired:
            return False
        if (status.returncode == 0) == registered:
            if old_process is None:
                return True
            pid, started = old_process
            if running_process_start(pid) != started:
                return True
        time.sleep(min(.1, max(0, deadline - time.monotonic())))
    return False


def bootstrap_agent(bootstrap, target):
    for attempt in range(2):
        try:
            launchctl(*bootstrap[1:]).check_returncode()
            if wait_for_agent(target, registered=True):
                return
            failure = f'job {target} was still unregistered after {LAUNCHCTL_TIMEOUT} seconds'
        except (OSError, subprocess.SubprocessError) as error:
            failure = str(error)
            if isinstance(error, subprocess.CalledProcessError) and error.stderr:
                failure = f'{failure}. launchctl reported: {error.stderr.strip()}'
        if attempt == 0:
            time.sleep(.2)
    verify = shlex.join(['/bin/launchctl', 'print', target])
    bootout = shlex.join(['/bin/launchctl', 'bootout', target])
    raise EngineError('INSTALL_FAILED', f'LaunchAgent bootstrap failed after two attempts. {failure}. '
                      f'Manual recovery from a logged-in macOS desktop session: inspect `{verify}`. '
                      f'If the label is still registered, run `{bootout}` and wait for it to clear. '
                      f'Run `{shlex.join(bootstrap)}` and verify with `{verify}`.', 3)


def install(runs, print_only):
    path = socket_path(runs)
    if len(os.fsencode(path)) >= 104:
        raise EngineError('UNSUPPORTED', 'Unix socket path is too long; hint: set CODEX_TASK_GEMINI_APP_SOCKET to a shorter path')
    state = runs.parent
    binary = state / 'gemini-app-bridge'
    source = Path(__file__).with_name('gemini_app_bridge.swift')
    plist = launch_agent_plist()
    domain = f'gui/{os.getuid()}'
    target = f'{domain}/{LABEL}'
    compile_ = ['/usr/bin/swiftc', '-O', str(source), '-o', str(binary)]
    bootstrap = ['/bin/launchctl', 'bootstrap', domain, str(plist)]
    contents = plistlib.dumps(dict(Label=LABEL, LimitLoadToSessionType='Aqua',
                                   ProgramArguments=bridge_arguments(binary, path), RunAtLoad=True,
                                   KeepAlive={'SuccessfulExit': False}, Umask=0o077,
                                   StandardErrorPath=str(state / 'gemini-app-bridge.log'))).decode()
    if print_only:
        print(shlex.join(compile_))
        print(f'Write {plist}')
        print(contents, end='')
        print(shlex.join(bootstrap))
        return
    if sys.platform != 'darwin':
        raise EngineError('UNSUPPORTED', 'Gemini App runs on macOS; hint: use --engine gemini with the agy CLI')
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with app_lock(path):
        plist.parent.mkdir(parents=True, exist_ok=True)
        previous_program = plist_program(plist)
        staged = binary.with_name(f'.{binary.name}-{uuid.uuid4().hex}')
        try:
            subprocess.run([*compile_[:-1], str(staged)], check=True)
            job = launchctl('print', target)
            if job.returncode == 0:
                old_process = None
                # The label may disappear while the old process is still exiting.
                if match := re.search(r'(?m)^[ \t]*pid = ([1-9][0-9]*)[ \t]*$', job.stdout):
                    pid = int(match[1])
                    if (started := running_process_start(pid)) is not None:
                        old_process = (pid, started)
                launchctl('bootout', target).check_returncode()
                if not wait_for_agent(target, registered=False, old_process=old_process):
                    raise EngineError('INSTALL_FAILED', f'old LaunchAgent {target} did not exit and release its label '
                                      f'within {LAUNCHCTL_TIMEOUT} seconds after bootout. '
                                      'Wait for it to exit, then run `codex-task gemini-app install` again.', 3)
            staged.replace(binary)
            atomic(plist, contents)
            bootstrap_agent(bootstrap, target)
        except (OSError, subprocess.SubprocessError) as error:
            raise EngineError('INSTALL_FAILED', f'{error}; hint: install from a logged-in macOS desktop session', 3) from error
        finally:
            staged.unlink(missing_ok=True)
    if previous_program and Path(previous_program).name == binary.name:
        print('Updated the existing LaunchAgent to start the bridge through /bin/sh.')
    print('Grant Accessibility access to /bin/sh, hide Gemini with Cmd-H, then run `codex-task gemini-app check`.')


def admin(args, runs):
    if args.bridge_action == 'install':
        return install(runs, args.print_only)
    path = socket_path(runs)
    try:
        reply = request(path, args.bridge_action, timeout=12)
    except BridgeError as error:
        message = str(error).split(': ', 1)[1]
        if args.bridge_action != 'check':
            raise EngineError(error.code, message, 3) from error
        reply = dict(bridge=not isinstance(error, BridgeConnectionError), accessibility=None, ready=False,
                     code=error.code, message=message)
    if args.bridge_action == 'check':
        reply.setdefault('parent_path', None)
        reply['parent_is_sh'] = parent_is_sh(reply.pop('parent_pid', None), reply['parent_path'])
        reply['plist_program'] = plist_program(launch_agent_plist())
    print(json.dumps(reply, ensure_ascii=False, indent=2))
    if args.bridge_action == 'check' and not reply.get('ready'):
        raise EngineError(reply.get('code', 'APP_UNAVAILABLE'), reply.get('message', INSTALL_HINT), 3)


def ask(runs, prompt):
    path = Path(require(runs))
    with app_lock(path):
        session = str(uuid.uuid4())
        request(path, 'open', session=session, resume=False)
        seconds = timeout()
        return request(path, 'send', session=session, text=prompt, seconds=seconds, timeout=seconds + 10)['text']
