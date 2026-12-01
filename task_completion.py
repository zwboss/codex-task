"""Dispatch a run's optional terminal notification."""
import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from task_engines import engine_of
from task_io import load, save

NOTIFY_TIMEOUT = 5
SUMMARY_BYTES = 300
NOTIFY_ENV = ('HOME', 'LANG', 'LC_ALL', 'LC_CTYPE', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS')
FIELDS = re.compile(r'\{(run_dir|run_id|task|engine|role|status|reason|summary|origin|origin_env)\}')


def notification_fields(policy, env):
    if command := policy['notify_command']:
        for name in policy['notify_origin_env']:
            if value := env.get(name):
                path = os.pathsep.join(os.path.abspath(entry) for entry in os.get_exec_path(env))
                executable = shutil.which(command[0], path=path)
                notify_env = {key: env[key] for key in NOTIFY_ENV if key in env}
                notify_env['PATH'] = path
                return dict(notify_origin=value, notify_origin_env=name, notify_command=list(command), notify_env=notify_env,
                            notify_executable=os.path.abspath(executable) if executable else None)
    return {}


def invoke(run, meta):
    """Return the outcome and any process still to reap after recording it."""
    command = meta['notify_command']
    executable = meta.get('notify_executable')
    if not executable:
        return dict(status='failed', reason=f'notification executable unavailable at launch: {command[0]}'), None

    child = None
    try:
        with (run / 'result.md').open(encoding='utf-8', errors='replace') as result:
            first_line = result.readline(SUMMARY_BYTES).rstrip('\r\n').replace('\0', '\ufffd')
        summary = first_line.encode('utf-8')[:SUMMARY_BYTES].decode('utf-8', errors='ignore')
        fields = dict(run_dir=str(run), run_id=run.name, task=meta.get('task') or '',
                      engine=engine_of(meta), role=meta.get('role') or '', status=meta['status'],
                      reason=str(meta.get('reason') or ''), summary=summary,
                      origin=meta['notify_origin'], origin_env=meta['notify_origin_env'])
        argv = [executable, *(FIELDS.sub(lambda match: fields[match[1]], arg) for arg in command[1:])]
        child = subprocess.Popen(argv, cwd=run, env=meta.get('notify_env', {'PATH': os.defpath}), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        code = child.wait(timeout=NOTIFY_TIMEOUT)
        return dict(status='failed' if code else 'sent', exit_code=code), None
    except subprocess.TimeoutExpired:
        outcome = dict(status='timeout', timeout_seconds=NOTIFY_TIMEOUT)
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError as error:
            outcome['reason'] = str(error)
        return outcome, child
    except (OSError, ValueError, KeyError, TypeError) as error:
        return dict(status='failed', reason=str(error)), child


def notification_pending(meta):
    return (meta.get('notify_command') and meta.get('notify_origin') and
            (meta.get('notification') or {}).get('status') in (None, 'pending', 'running'))


def start_sender(run, *, service=False):
    """Hand off a terminal notification without waiting for the sender."""
    try:
        if not (run / 'exit_code').exists() or not notification_pending(load(run / 'meta.json')):
            return
        cmd = [sys.executable, str(Path(__file__).resolve()), str(run)]
        log = run / 'codex.log'
        with log.open('ab') as out:
            if service or os.environ.get('CODEX_TASK_SYSTEMD_WORKER') == '1':
                # A new session alone would still be killed with the worker's service cgroup.
                output = 'StandardOutput=append:' + str(log).replace('%', '%%')
                subprocess.run(['systemd-run', '--user', '--quiet', '--collect', '--no-block',
                                '--service-type=exec', '--property=' + output, '--property=StandardError=inherit',
                                '--', *cmd], stdin=subprocess.DEVNULL, stdout=out, stderr=out, check=True, timeout=2)
            else:
                sender = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
                # A long-lived caller can reap the sender. Exiting callers never join this thread.
                threading.Thread(target=sender.wait, daemon=True).start()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'codex-task: could not start notifier for {run.name}: {error}', file=sys.stderr, flush=True)


def send_notification(run):
    """Claim the delivery and own the command's execution and cleanup."""
    child = None
    try:
        if not (run / 'exit_code').exists():
            return
        with (run / 'notify.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            meta = load(run / 'meta.json')
            if not notification_pending(meta):
                return
            receipt = meta.get('notification') or {}
            if receipt.get('status') == 'running':
                receipt.update(status='unknown', reason='notifier stopped before recording its outcome',
                               ended_unix=time.time())
                save(run / 'meta.json', meta)
                return
            receipt = meta['notification'] = dict(status='running', started_unix=time.time())
            save(run / 'meta.json', meta)
            outcome, child = invoke(run, meta)
            receipt.update(outcome, ended_unix=time.time())
            save(run / 'meta.json', meta)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'codex-task: notification for {run.name}: {error}', file=sys.stderr, flush=True)
    finally:
        if child:
            child.wait()


if __name__ == '__main__':
    send_notification(Path(sys.argv[1]))
