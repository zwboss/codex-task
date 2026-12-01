"""The Gemini engine: one `agy -p --output-format stream-json` process per turn, always read-only.

Read-only in four layers: the agent works in a fresh snapshot of the caller's directory (taken before every
turn, so a continued conversation sees the latest tracked edits); plan mode; agy's sandbox; and the shell
allows only the read-only commands in READ_ONLY_COMMANDS. The real workspace is still snapshotted before and
after the run, as for Codex, so a change there is caught by the audit.

events.jsonl holds neutral task/* events (task_events.py reads them); the raw agy output of each turn is kept
under raw/. A driver here has the attributes the shared worker in task_server.py reads at the end.
"""
import collections
import fcntl
import hashlib
import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from task_io import load, locked, save

DEFAULT_MODEL = 'gemini-4-neon-high'
PRINT_TIMEOUT = os.environ.get('CODEX_TASK_GEMINI_TIMEOUT', '40m')
# Headless agy cannot ask, so a command outside this list is denied. Every segment of a pipe or && chain must be
# one of them. Not here: find (-delete), sort (-o), du (heavy IO); `rg --files` lists files instead.
READ_ONLY_COMMANDS = ('ls', 'grep', 'rg', 'cat', 'head', 'tail', 'wc', 'uniq', 'cut', 'tree', 'file', 'stat', 'diff',
                      'git log', 'git show', 'git diff', 'git grep', 'git ls-files', 'git blame', 'git status')
SETTINGS = json.dumps({'permissions': {'allow': [f'command({c})' for c in READ_ONLY_COMMANDS]}})
MAX_RETRIES = 2
MAX_ARG_BYTES = 120_000   # one argv string; Linux refuses longer ones (MAX_ARG_STRLEN)
COPY_LIMIT_BYTES = 200 * 2**20
COPY_LIMIT_FILES = 20_000
STRIPPED = ('.agents', '.gemini')   # agy's own hooks and settings: never executable from a snapshot
SNAP_PREFIX = 'codex-task-snap-'

ALLOWED = ', '.join(READ_ONLY_COMMANDS)
PREAMBLE = ('（只读：不要修改任何文件，不要运行会改变状态的命令，也不要提出"等批准后执行"的计划，直接用文字回答。'
            f'shell 只能用这些只读命令，管道和 && 的每一段都必须是其中之一，其他命令会被拒绝：{ALLOWED}。'
            '列文件用 `rg --files`。）\n\n')
RESUME_NOTE = '（接着上面的对话。仍然只读，直接用文字回答。）\n\n'
RETRY_NOTE = (f'刚才有命令被拒绝了：shell 只能用这些只读命令（管道和 && 的每一段都必须是）：{ALLOWED}；'
              '列文件用 `rg --files`。请继续，直接用文字给出完整回答。')


class ConfinementUnavailable(Exception):
    """The read-only view could not be built; agy is not started."""

    def __str__(self):
        return 'CONFINEMENT_UNAVAILABLE: ' + super().__str__()


def preamble():
    """The operational preamble, then the user's own one (style, language) when it exists."""
    own = Path(os.environ.get('CODEX_TASK_GEMINI_PREAMBLE') or Path.home() / '.config/codex-task/gemini-preamble.md')
    try:
        extra = own.read_text().strip()
    except OSError:
        extra = ''
    return PREAMBLE + (extra + '\n\n' if extra else '')


# ------------------------------------------------------------------ snapshots

def _git(cwd, *args, meta=None):
    from task_audit import git_command
    return subprocess.run(git_command(cwd, *args, meta=meta), capture_output=True, text=True,
                          stdin=subprocess.DEVNULL)


def snapshot(src, meta=None):
    """Copy what the agent may read: (temp root, working directory inside it, info). Never falls back to `src`."""
    base = os.environ.get('CODEX_TASK_SNAPSHOT_DIR') or None
    dest = Path(tempfile.mkdtemp(prefix=SNAP_PREFIX, dir=base))
    try:
        from task_audit import git_command, repo_root
        root = repo_root(src, meta)
        if root is not None:
            if _git(root, 'rev-parse', '--verify', '-q', 'HEAD', meta=meta).returncode != 0:
                raise ConfinementUnavailable(f'{root} has no commit yet: commit once, or ask about a copy of it')
            stash = _git(root, 'stash', 'create', meta=meta)
            if stash.returncode != 0:
                raise ConfinementUnavailable(f'git stash create failed in {root}: {stash.stderr.strip()[-300:]}')
            rev = stash.stdout.strip() or 'HEAD'
            archive = subprocess.Popen(git_command(root, 'archive', rev, meta=meta, no_optional_locks=False), stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
            untar = subprocess.run(['tar', '-x', '-C', str(dest)], stdin=archive.stdout, capture_output=True)
            archive.stdout.close()
            err = archive.stderr.read().decode(errors='replace')
            if archive.wait() != 0 or untar.returncode != 0:
                raise ConfinementUnavailable(f'git archive of {root} failed: {(err or untar.stderr.decode())[-300:]}')
            untracked = _git(root, 'ls-files', '--others', '--exclude-standard', '-z', meta=meta).stdout.count('\0')
            info = dict(kind='git-archive', rev=rev, untracked_excluded=untracked)
            rel = os.path.relpath(os.path.realpath(src), os.path.realpath(root))
        else:
            info = dict(kind='copy', **_copy(Path(src), dest))
            rel = '.'
        info['stripped'] = _strip(dest)
        workdir = dest if rel == '.' else dest / rel
        workdir.mkdir(parents=True, exist_ok=True)
        return dest, workdir, info
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _copy(src, dest):
    """Regular files and directories only: links and special files are left out (and counted)."""
    size = files = skipped = 0
    for root, dirs, names in os.walk(src):
        rel = Path(root).relative_to(src)
        (dest / rel).mkdir(exist_ok=True)
        for d in list(dirs):
            if os.path.islink(os.path.join(root, d)):
                dirs.remove(d)
                skipped += 1
        for n in names:
            p = Path(root) / n
            if p.is_symlink() or not p.is_file():
                skipped += 1
                continue
            files += 1
            size += p.stat().st_size
            if files > COPY_LIMIT_FILES or size > COPY_LIMIT_BYTES:
                raise ConfinementUnavailable(f'{src} is too large to copy (over {COPY_LIMIT_FILES} files or '
                                             f'{COPY_LIMIT_BYTES // 2**20} MB): pass a narrower directory or a git repository')
            shutil.copyfile(p, dest / rel / n)
    return dict(files=files, bytes=size, skipped=skipped)


def _strip(dest):
    gone = []
    for root, dirs, _ in os.walk(dest):
        for d in list(dirs):
            if d in STRIPPED:
                shutil.rmtree(os.path.join(root, d), ignore_errors=True)
                gone.append(os.path.relpath(os.path.join(root, d), dest))
                dirs.remove(d)
    return gone


def sweep_snapshots(apply, older_hours=24):
    """Snapshots a killed worker left behind. A turn is bounded by the print timeout, so one older than a day is
    nobody's. Only real directories named codex-task-snap-* directly under the snapshot directory are touched."""
    base = Path(os.environ.get('CODEX_TASK_SNAPSHOT_DIR') or tempfile.gettempdir())
    now, lines = time.time(), []
    for d in sorted(base.glob(SNAP_PREFIX + '*')):
        if d.is_symlink() or not d.is_dir() or d.parent.resolve() != base.resolve():
            continue
        age = now - d.stat().st_mtime
        if age < older_hours * 3600:
            continue
        if apply:
            shutil.rmtree(d, ignore_errors=True)
        lines.append(dict(snapshot=str(d), age_hours=round(age / 3600, 1),
                          result='removed' if apply and not d.exists() else 'would remove' if not apply else 'failed'))
    return lines


def unsnap(text, workdir, cwd):
    """Paths inside the snapshot read as paths in the caller's directory. Longest first (/private/var ⊃ /var)."""
    for w in sorted({str(workdir), os.path.realpath(workdir)}, key=len, reverse=True):
        text = text.replace(f'file://{w}/', f'file://{cwd}/').replace(w, cwd)
    return text


# ------------------------------------------------------------------ the driver

class ControlRejected(Exception):
    pass


class Driver:
    """Runs turns until nothing is pending; read by task_server.worker like its Codex Server."""

    def __init__(self, run, meta, events):
        self.run, self.meta, self.events = run, meta, events
        self.pending = collections.deque()
        self.status, self.reason, self.stopping, self.last = 'starting', None, False, ''
        self.thread_lock = self.reader = self.proc = None
        self.session = meta.get('resumed_from')
        self.turn = 0
        self.retries = 0
        self.lines = None
        self.snap = None

    # -- records
    def record(self, method, **params):
        if self.session:
            params.setdefault('session', self.session)
        obj = dict(method=method, params=params, _recorded_unix=time.time())
        self.events.write(json.dumps(obj, ensure_ascii=False).encode() + b'\n')

    def state(self, status, **fields):
        self.meta.update(status=status, **fields)
        save(self.run / 'meta.json', self.meta)

    def lock_thread(self, sid):
        key = hashlib.sha256(sid.encode()).hexdigest()
        locks = self.run.parent / '.threads'
        locks.mkdir(mode=0o700, exist_ok=True)
        self.thread_lock = (locks / key).open('a+')
        try:
            fcntl.flock(self.thread_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.thread_lock.seek(0)
            raise RuntimeError(f'conversation already active in run {self.thread_lock.read()}') from None
        self.thread_lock.seek(0)
        self.thread_lock.truncate()
        self.thread_lock.write(self.run.name)
        self.thread_lock.flush()

    # -- turns
    def start_turn(self, message, retry=False):
        m = self.meta
        root, workdir, info = snapshot(m['cwd'], m)
        self.snap = (root, workdir)
        self.turn += 1
        n = self.turn
        if n == 1:
            text = preamble() + (RESUME_NOTE if self.session else '') + message
            self.state(m['status'], sent_prompt_sha256=hashlib.sha256(text.encode()).hexdigest())
        else:
            text = message if retry else RESUME_NOTE + message
        snaps = m.setdefault('snapshots', [])
        snaps.append(dict(turn=n, **info))
        save(self.run / 'meta.json', m)
        if len(text.encode()) > MAX_ARG_BYTES:
            raise ConfinementUnavailable(f'the message is {len(text.encode())} bytes; agy takes at most '
                                         f'{MAX_ARG_BYTES} in one argument: shorten it or point to files instead')
        argv = [m['cmd'][0], '-p', text, '--output-format', 'stream-json', '--mode', 'plan', '--sandbox',
                '--settings', SETTINGS, '--model', m['model'], '--print-timeout', PRINT_TIMEOUT]
        if self.session:
            argv += ['--conversation', self.session]
        if m.get('effort'):
            argv += ['--effort', m['effort']]
        raw = self.run / 'raw'
        raw.mkdir(exist_ok=True)
        self.raw = (raw / f'turn-{n:03}.stdout.jsonl').open('ab', buffering=0)
        self.stderr_path = raw / f'turn-{n:03}.stderr.log'
        self.proc = subprocess.Popen(argv, cwd=workdir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=self.stderr_path.open('wb'), start_new_session=True)
        if n == 1:
            self.state('starting', server_pid=self.proc.pid)
        self.lines = queue.Queue()
        out, lines = self.proc.stdout, self.lines
        self.reader = threading.Thread(target=lambda: ([lines.put(x) for x in out], lines.put(None)), daemon=True)
        self.reader.start()
        self.result, self.steps, self.killed = {}, {}, None
        self.record('task/turn_started', turn_id=str(n), retry=retry)
        self.state('running', turn_id=str(n))

    def line(self, raw):
        self.raw.write(raw)
        try:
            e = json.loads(raw)
        except ValueError:
            return
        kind = e.get('event')
        if kind == 'init':
            sid = e.get('conversation_id')
            if self.meta.get('resumed_from') and sid and sid != self.meta['resumed_from']:
                raise RuntimeError(f'agy continued conversation {sid}, not {self.meta["resumed_from"]}')
            if sid and not self.session:
                self.session = sid
                self.lock_thread(sid)
            if not self.meta.get('started'):
                self.state('running', started=True, session_id=self.session, input_observed=True,
                           first_user_message_sha256=None, reported_model=self.meta['model'],
                           reported_reasoning_effort=self.meta.get('effort'),
                           reported_sandbox='plan+sandbox+snapshot')
        elif kind == 'step_update':
            self.step(e.get('step_update') or {})
        elif kind == 'result':
            self.result = e.get('result') or {}
            answer = self.result.get('response')
            if self.result.get('status') == 'SUCCESS' and isinstance(answer, str) and answer.strip():
                self.last = unsnap(answer, self.snap[1], self.meta['cwd'])
                self.record('task/final_answer', turn_id=str(self.turn), text=self.last)

    def step(self, s):
        key = s.get('step_index')
        turn, cwd = str(self.turn), self.meta['cwd']
        workdir = self.snap[1]
        if s.get('step_type') == 'agent_response':
            text = self.steps.get(key, '') + (s.get('text_delta') or '')
            self.steps[key] = text
            if s.get('state') == 'DONE' and text.strip():
                self.record('task/message', turn_id=turn, id=f'{turn}-{key}', text=unsnap(text.strip(), workdir, cwd))
        elif s.get('step_type') == 'tool':
            info = s.get('tool_info') or {}
            params = info.get('parameters') or {}
            state = s.get('state')
            error = (info.get('error') or {}).get('message', '')
            item = dict(turn_id=turn, id=f'{turn}-{key}')
            if s.get('tool_name') == 'run_command' and 'CommandLine' in params:
                item.update(command=unsnap(str(params['CommandLine']), workdir, cwd), cwd=cwd)
                if state == 'ACTIVE':
                    # Whether it runs or is denied is only known at the end: until then it is not a command record.
                    self.record('task/tool', name='run_command', status='running', **item)
                else:
                    denied = 'denied permission' in error or 'permission check failed' in error
                    self.record('task/command', status='denied' if denied else
                                'completed' if state == 'DONE' else 'failed', error=error[:500], **item)
            elif state != 'ACTIVE':
                self.record('task/tool', name=s.get('tool_name'), status='completed' if state == 'DONE' else 'failed',
                            parameters=unsnap(json.dumps(params, ensure_ascii=False)[:500], workdir, cwd), **item)

    def end_turn(self):
        code = self.proc.wait()
        self.reader.join(timeout=3)
        self.raw.close()
        root, _ = self.snap
        shutil.rmtree(root, ignore_errors=True)
        self.proc = None
        r = self.result
        answer = r.get('response')
        has_answer = isinstance(answer, str) and bool(answer.strip())
        self.session = r.get('conversation_id') or self.session
        turn = str(self.turn)
        if self.killed:
            self.status = self.reason = 'interrupted'
            self.record('task/turn_completed', turn_id=turn, status='interrupted', exit_code=code, error=self.killed)
        elif code == 0 and r.get('status') == 'SUCCESS' and has_answer:
            self.status = self.reason = 'completed'
            self.record('task/turn_completed', turn_id=turn, status='completed', exit_code=code)
        elif r.get('denied_actions') and not has_answer and self.session and self.retries < MAX_RETRIES:
            # A denied command ends a headless turn with no text: tell it and let it continue.
            self.retries += 1
            self.record('task/notice', kind='denied_retry', message=f'denied {len(r["denied_actions"])} action(s); '
                        f'asking again ({self.retries}/{MAX_RETRIES})')
            self.record('task/turn_completed', turn_id=turn, status='denied', exit_code=code)
            self.pending.appendleft(('retry', RETRY_NOTE))
        else:
            err = self.stderr_path.read_text(errors='replace')[-1500:] if self.stderr_path.exists() else ''
            auth = any(w in err.lower() for w in ('login', 'log in', 'unauthenticated', 'oauth', 'credential'))
            self.status = 'failed'
            self.reason = (('AUTH_REQUIRED: run `agy` once interactively to log in. ' if auth else '')
                           + f'agy exit={code} status={r.get("status", "NO_RESULT")}'
                           + ('' if has_answer else ', empty answer') + (f': {err.strip()[-300:]}' if err.strip() else ''))
            self.record('task/turn_completed', turn_id=turn, status='failed', exit_code=code, error=self.reason)
        self.state('idle', session_id=self.session, retries=self.retries, cli_exit_code=code,
                   denied_actions=self.meta.get('denied_actions', 0) + len(r.get('denied_actions') or []))

    def kill(self, why):
        if not self.proc or self.proc.poll() is not None:
            return
        self.killed = why
        for sig, wait in ((signal.SIGINT, 3), (signal.SIGTERM, 3), (signal.SIGKILL, 10)):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                self.proc.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                continue

    # -- control
    def control(self, cmd):
        mode = cmd['mode']
        if self.stopping:
            raise ControlRejected('run is stopping')
        if mode == 'send' and self.proc:
            raise ControlRejected('UNSUPPORTED: Gemini cannot take a message during a turn; use --queue (after '
                                  'this turn) or --interrupt (end this turn and start one with this message)')
        if mode in ('interrupt', 'replace', 'stop'):
            self.kill(mode)
        if mode == 'stop':
            self.stopping = True
            self.pending.clear()
        if mode == 'replace':
            self.pending.appendleft(('turn', cmd['message']))
        elif mode in ('queue', 'send'):
            self.pending.append(('turn', cmd['message']))
        if mode in ('send', 'queue', 'replace'):
            return 'queued'

    def loop(self):
        if self.session:
            self.lock_thread(self.session)
        try:
            self.start_turn((self.run / 'prompt.md').read_bytes().decode('utf-8'))
            while True:
                if self.proc:
                    try:
                        raw = self.lines.get(timeout=0.25)
                        while raw is not None:
                            self.line(raw)
                            raw = self.lines.get_nowait()
                        self.end_turn()
                    except queue.Empty:
                        pass
                with locked(self.run):
                    commands = sorted(self.run.glob('control-*.json'))
                    if not commands and not self.proc and not self.pending:
                        (self.run / 'closing').touch()
                        return
                for path in commands:
                    ack = self.run / ('ack-' + path.name)
                    try:
                        cmd = load(path)
                        delivery = self.control(cmd)
                        receipt = dict(accepted=True, turn_id=str(self.turn), mode=cmd['mode'])
                        if delivery:
                            receipt.update(delivery=delivery, preview=cmd['message'][:200], received_unix=time.time())
                        save(ack, receipt)
                    except ControlRejected as error:
                        save(ack, dict(error=str(error)))
                    finally:
                        path.unlink()
                if not self.proc and self.pending and not self.stopping:
                    kind, message = self.pending.popleft()
                    if kind == 'turn':
                        self.retries = 0
                    self.start_turn(message, retry=kind == 'retry')
        finally:
            self.kill('worker exiting')
            if self.snap:
                shutil.rmtree(self.snap[0], ignore_errors=True)
