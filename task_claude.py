"""The Claude engine: one headless `claude -p --output-format stream-json` process per run, for read-only review.

Every run is a new conversation: a fresh session id is generated here and passed with --session-id; --resume and
--continue are never used and nothing of the caller's conversation is passed on (its session variables are
removed from the environment). A review round is one run; `send` is refused.

Read-only in two layers, as for Codex reviews:
  1. Confinement at start: only the tools in TOOLS are made available (Bash for read-only commands, builds and
     tests; Read, Grep, Glob), the write tools are disallowed, MCP servers are not loaded, and the permission mode
     denies anything not allowed. The first event of the session is checked: the session id must be the one given,
     the permission mode must be the one asked for, and no write tool or MCP tool may be present. Otherwise the
     process is stopped before it does anything and the run fails with CONFINEMENT_UNAVAILABLE.
  2. The audit: the workspace is snapshotted before and after the run and every command is analysed, with the
     same code as for Codex runs (readonly_violation, tainted in attest). Writes to build and temporary
     directories are judged as for a Codex review.

The run is marked ephemeral for agent-kit (AGENT_KIT_EPHEMERAL), so the user's hooks treat it as a worker, not as
a window waiting to be registered: only the safety rules apply.

events.jsonl holds neutral task/* events (task_engines.view reads them); the raw output is kept under raw/.
"""
import json
import os
import queue
import signal
import subprocess
import threading
import time
import uuid

from task_io import load, locked, save

DEFAULT_MODEL = None    # the CLI's own default; --model or a claude-* model name picks another
TOOLS = ('Bash', 'Read', 'Grep', 'Glob')
WRITE_TOOLS = ('Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'Agent', 'Task')
PERMISSION_MODE = 'dontAsk'
TIMEOUT_SECONDS = float(os.environ.get('CODEX_TASK_CLAUDE_TIMEOUT') or 3600)
# What the caller's conversation would leave in the environment: never handed to the review session.
CALLER_ENV = ('CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_PARENT_SESSION_ID',
              'CLAUDE_CODE_SSE_PORT', 'CLAUDE_JOB_DIR', 'AGENT_KIT_SEAT')
PREAMBLE = ('（只读审查：不要修改工作区里的任何文件，不要提交、推送或改 git 状态。这轮审查的记录要能当提交证据：只用 Read、Grep、Glob 和只读命令'
            '（git show、git diff、git log、cat、ls、rg、shasum 等），不要运行解释器（python、awk、perl 等）、测试或构建，'
            '不要把输出重定向到文件，否则只读结论无法证实；任务单明确要求运行程序时才运行。直接用文字给出完整结论。）\n\n')


class ConfinementUnavailable(Exception):
    """The read-only confinement could not be established; the session was stopped before it worked."""

    def __str__(self):
        return 'CONFINEMENT_UNAVAILABLE: ' + super().__str__()


class ControlRejected(Exception):
    pass


def argv(binary, session, model, effort):
    out = [binary, '-p', '--output-format', 'stream-json', '--verbose', '--tools', ','.join(TOOLS),
           '--allowedTools', ','.join(TOOLS), '--disallowedTools', ','.join(WRITE_TOOLS),
           '--permission-mode', PERMISSION_MODE, '--strict-mcp-config', '--session-id', session]
    if model:
        out += ['--model', model]
    if effort:
        out += ['--effort', effort]
    return out


def environment():
    env = {k: v for k, v in os.environ.items() if k not in CALLER_ENV}
    env['AGENT_KIT_EPHEMERAL'] = '1'
    return env


def confinement_problems(init, session):
    """Why the session's first event does not show the confinement asked for ([] when it does)."""
    problems = []
    if init.get('session_id') != session:
        problems.append(f"session {init.get('session_id')} is not the new session {session}")
    if init.get('permissionMode') != PERMISSION_MODE:
        problems.append(f"permission mode is {init.get('permissionMode')}, not {PERMISSION_MODE}")
    tools = init.get('tools')
    if not isinstance(tools, list):
        problems.append('the session did not list its tools')
    else:
        bad = [t for t in tools if t in WRITE_TOOLS or str(t).startswith('mcp__')]
        if bad:
            problems.append('write or MCP tools are available: ' + ', '.join(map(str, bad)))
    if init.get('mcp_servers'):
        problems.append('MCP servers were loaded')
    return problems


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(str(x.get('text', '')) for x in content if isinstance(x, dict) and x.get('type') == 'text')
    return ''


class Driver:
    """Runs the one turn of a review; read by task_server.worker like its Codex Server."""

    def __init__(self, run, meta, events):
        self.run, self.meta, self.events = run, meta, events
        self.status, self.reason, self.stopping, self.last = 'starting', None, False, ''
        self.thread_lock = self.reader = self.proc = None
        self.session = str(uuid.uuid4())
        self.result, self.tools, self.killed, self.confined = {}, {}, None, False
        self.deadline = None

    def record(self, method, **params):
        params.setdefault('session', self.session)
        obj = dict(method=method, params=params, _recorded_unix=time.time())
        self.events.write(json.dumps(obj, ensure_ascii=False).encode() + b'\n')

    def state(self, status, **fields):
        self.meta.update(status=status, **fields)
        save(self.run / 'meta.json', self.meta)

    def start(self):
        m = self.meta
        if m.get('resumed_from'):
            raise ConfinementUnavailable('a Claude review is always a new session; it cannot continue one')
        prompt = (self.run / 'prompt.md').read_bytes().decode('utf-8')
        text = PREAMBLE + prompt
        raw = self.run / 'raw'
        raw.mkdir(exist_ok=True)
        self.raw = (raw / 'turn-001.stdout.jsonl').open('ab', buffering=0)
        self.stderr_path = raw / 'turn-001.stderr.log'
        args = argv(m['cmd'][0], self.session, m.get('model'), m.get('effort'))
        self.state('starting', argv=args[1:])
        self.proc = subprocess.Popen(args, cwd=m['cwd'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=self.stderr_path.open('wb'), env=environment(), start_new_session=True)
        self.state('starting', server_pid=self.proc.pid)
        data = text.encode()
        threading.Thread(target=self.feed, args=(data,), daemon=True).start()
        self.lines = queue.Queue()
        out, lines = self.proc.stdout, self.lines
        self.reader = threading.Thread(target=lambda: ([lines.put(x) for x in out], lines.put(None)), daemon=True)
        self.reader.start()
        self.deadline = time.monotonic() + TIMEOUT_SECONDS
        self.record('task/turn_started', turn_id='1', retry=False)
        self.state('running', turn_id='1')

    def feed(self, data):
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.close()
        except (BrokenPipeError, ValueError, OSError):
            pass

    def line(self, raw):
        self.raw.write(raw)
        try:
            e = json.loads(raw)
        except ValueError:
            return
        kind = e.get('type')
        if kind == 'system' and e.get('subtype') == 'init':
            problems = confinement_problems(e, self.session)
            if problems:
                self.kill('confinement')
                raise ConfinementUnavailable('; '.join(problems))
            self.confined = True
            self.state('running', started=True, session_id=self.session, input_observed=True,
                       first_user_message_sha256=None, reported_model=e.get('model'),
                       reported_reasoning_effort=None,  # the CLI does not report it
                       reported_sandbox=f"tools={','.join(e.get('tools') or [])};permission={e.get('permissionMode')}")
        elif not self.confined and kind in ('assistant', 'user', 'result'):
            self.kill('confinement')
            raise ConfinementUnavailable('the session worked before it reported its tools')
        elif kind == 'assistant':
            message = e.get('message') or {}
            for i, block in enumerate(message.get('content') or []):
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'text' and block.get('text', '').strip():
                    self.record('task/message', turn_id='1', id=f"{message.get('id', 'm')}-{i}", text=block['text'].strip())
                elif block.get('type') == 'tool_use':
                    self.tools[block.get('id')] = (block.get('name'), block.get('input') or {})
                    params = block.get('input') or {}
                    if block.get('name') == 'Bash':
                        self.record('task/tool', name='Bash', status='running', turn_id='1', id=block.get('id'),
                                    command=str(params.get('command', '')), cwd=self.meta['cwd'])
        elif kind == 'user':
            for block in (e.get('message') or {}).get('content') or []:
                if not isinstance(block, dict) or block.get('type') != 'tool_result':
                    continue
                name, params = self.tools.pop(block.get('tool_use_id'), (None, {}))
                said = text_of(block.get('content'))
                failed = bool(block.get('is_error'))
                denied = failed and 'permission' in said.lower() and ('denied' in said.lower() or 'not allowed' in said.lower())
                item = dict(turn_id='1', id=block.get('tool_use_id'))
                if name == 'Bash':
                    self.record('task/command', status='denied' if denied else 'failed' if failed else 'completed',
                                error=said[:500] if failed else '', command=str(params.get('command', '')),
                                cwd=self.meta['cwd'], **item)
                else:
                    self.record('task/tool', name=name, status='failed' if failed else 'completed',
                                parameters=json.dumps(params, ensure_ascii=False)[:500], **item)
        elif kind == 'result':
            self.result = e
            answer = e.get('result')
            if e.get('subtype') == 'success' and not e.get('is_error') and isinstance(answer, str) and answer.strip():
                self.last = answer
                self.record('task/final_answer', turn_id='1', text=answer)

    def finish(self):
        code = self.proc.wait()
        self.reader.join(timeout=3)
        self.raw.close()
        self.proc = None
        r = self.result
        answer = r.get('result') if isinstance(r.get('result'), str) else ''
        if self.killed:
            self.status = self.reason = 'interrupted' if self.killed != 'timeout' else 'failed'
            if self.killed == 'timeout':
                self.reason = f'TIMEOUT: no result after {int(TIMEOUT_SECONDS)} s'
            self.record('task/turn_completed', turn_id='1', status='interrupted', error=self.killed)
        elif code == 0 and r.get('subtype') == 'success' and not r.get('is_error') and answer.strip():
            self.status = self.reason = 'completed'
            self.record('task/turn_completed', turn_id='1', status='completed')
        else:
            err = self.stderr_path.read_text(errors='replace')[-1500:] if self.stderr_path.exists() else ''
            said = (err + ' ' + (answer or '')).lower()
            auth = any(w in said for w in ('/login', 'log in', 'not logged in', 'authenticate', 'invalid api key', 'oauth'))
            self.status = 'failed'
            self.reason = (('AUTH_REQUIRED: run `claude` once interactively to log in. ' if auth else '')
                           + f"claude exit={code} result={r.get('subtype', 'NO_RESULT')}"
                           + ('' if answer.strip() else ', empty answer') + (f': {err.strip()[-300:]}' if err.strip() else ''))
            self.record('task/turn_completed', turn_id='1', status='failed', error=self.reason)
        usage = r.get('usage') or {}
        self.state('idle', session_id=self.session, cli_exit_code=code, num_turns=r.get('num_turns'),
                   total_cost_usd=r.get('total_cost_usd'),
                   usage={k: v for k, v in usage.items() if isinstance(v, (int, float))})

    def kill(self, why):
        if not self.proc or self.proc.poll() is not None:
            return
        self.killed = self.killed or why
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

    def control(self, cmd):
        mode = cmd['mode']
        if mode in ('send', 'queue', 'replace'):
            raise ControlRejected('UNSUPPORTED: a Claude review is one turn in a new session; it takes no messages '
                                  '(start another review round instead)')
        if self.stopping:
            raise ControlRejected('run is stopping')
        self.kill(mode)
        if mode == 'stop':
            self.stopping = True

    def loop(self):
        self.start()
        try:
            while True:
                if self.proc:
                    if time.monotonic() > self.deadline:
                        self.kill('timeout')
                    try:
                        raw = self.lines.get(timeout=0.25)
                        while raw is not None:
                            self.line(raw)
                            raw = self.lines.get_nowait()
                        self.finish()
                    except queue.Empty:
                        pass
                with locked(self.run):
                    commands = sorted(self.run.glob('control-*.json'))
                    if not commands and not self.proc:
                        (self.run / 'closing').touch()
                        return
                for path in commands:
                    ack = self.run / ('ack-' + path.name)
                    try:
                        cmd = load(path)
                        self.control(cmd)
                        save(ack, dict(accepted=True, turn_id='1', mode=cmd['mode']))
                    except ControlRejected as error:
                        save(ack, dict(error=str(error)))
                    finally:
                        path.unlink()
        finally:
            self.kill('worker exiting')
