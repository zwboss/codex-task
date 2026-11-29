"""Which model backend a run uses, what each one can do, and how readers see the neutral events of the engines
that are not Codex (Gemini, Claude).

A run's engine is fixed at start (meta.json `engine`; records without it are Codex). Gemini and Claude runs live
under <runs>/.engines/<engine>/, so a task name has a separate history per engine and an older codex-task that
scans <runs>/*/meta.json never mistakes them for Codex runs.
"""
import os
import shutil
from pathlib import Path

ENGINES = ('codex', 'gemini', 'claude')
CAPABILITIES = {
    'codex': dict(write=True, fork=True, steer=True, queue=True, interrupt=True, rollover=True, archive=True, attest=True,
                  roles=('work', 'review')),
    'gemini': dict(write=False, fork=False, steer=False, queue=True, interrupt=True, rollover=False, archive=False,
                   attest=False, roles=('work', 'review')),
    # one read-only review per run, each in a new session: no messages, no continuation
    'claude': dict(write=False, fork=False, steer=False, queue=False, interrupt=True, rollover=False, archive=False,
                   attest=True, roles=('review',)),
}
IMPLIED = (('gemini-', 'gemini'), ('claude-', 'claude'))   # a model name that names its engine


class EngineError(SystemExit):
    """A refusal with a stable code: UNSUPPORTED and conflicting options exit 2, a missing CLI exits 3."""

    def __init__(self, code, message, status=2):
        super().__init__(status)
        self.text = f'codex-task: {code}: {message}'

    def __str__(self):
        return self.text


def engine_of(meta):
    return meta.get('engine') or 'codex'


def root(runs, engine):
    return runs if engine == 'codex' else runs / '.engines' / engine


def roots(runs, which):
    """Run roots for a --engine filter: an engine, or all."""
    return [root(runs, e) for e in (ENGINES if which == 'all' else (which,))]


def default_model(engine, default_codex_model):
    if engine == 'gemini':
        from task_gemini import DEFAULT_MODEL
        return DEFAULT_MODEL
    if engine == 'claude':
        from task_claude import DEFAULT_MODEL
        return DEFAULT_MODEL
    return default_codex_model


def choose(engine, model, default_codex_model):
    """(engine, model) from --engine and --model. A model named gemini-* implies Gemini, claude-* implies Claude; a
    contradiction is refused."""
    implied = next((e for prefix, e in IMPLIED if model and model.startswith(prefix)), None)
    if engine and implied and engine != implied:
        raise EngineError('UNSUPPORTED', f'--engine {engine} cannot run model {model}')
    engine = engine or implied or 'codex'
    return engine, model or default_model(engine, default_codex_model)


def agy_binary():
    """The Antigravity CLI, or None. AGY_BIN, when set, must be the one."""
    if os.environ.get('AGY_BIN'):
        p = os.environ['AGY_BIN']
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else None
    local = Path.home() / '.local/bin/agy'
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which('agy')


def claude_binary():
    """The Claude Code CLI, or None. CLAUDE_BIN, when set, must be the one."""
    if os.environ.get('CLAUDE_BIN'):
        p = os.environ['CLAUDE_BIN']
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else None
    local = Path.home() / '.local/bin/claude'
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which('claude')


def require(engine, codex_binary):
    """The engine's CLI path; ENGINE_NOT_FOUND (exit 3) without it. Nothing about the other engines is touched."""
    if engine == 'claude':
        path = claude_binary()
        if not path:
            where = f'CLAUDE_BIN={os.environ["CLAUDE_BIN"]} is not an executable' if os.environ.get('CLAUDE_BIN') else \
                'no claude in ~/.local/bin or PATH'
            raise EngineError('ENGINE_NOT_FOUND', f'Claude Code CLI not found ({where}); install it and log in once '
                              'with `claude`. Other engines are not affected.', 3)
        return path
    if engine == 'codex':
        if os.path.isfile(codex_binary) and os.access(codex_binary, os.X_OK):
            return codex_binary
        raise EngineError('ENGINE_NOT_FOUND', f'codex CLI not found ({codex_binary}); install it and run `codex login`, '
                          'or set CODEX_TASK_BINARY', 3)
    path = agy_binary()
    if not path:
        where = f'AGY_BIN={os.environ["AGY_BIN"]} is not an executable' if os.environ.get('AGY_BIN') else \
            'no agy in ~/.local/bin or PATH'
        raise EngineError('ENGINE_NOT_FOUND', f'Antigravity CLI not found ({where}); install it and log in once '
                          'with `agy`. Codex runs are not affected.', 3)
    return path


def describe(codex_binary):
    """What `codex-task engines` prints: capabilities and whether each CLI is installed (no login probe)."""
    found = dict(codex=codex_binary if os.access(codex_binary, os.X_OK) else None, gemini=agy_binary(),
                 claude=claude_binary())
    return {e: dict(capabilities=CAPABILITIES[e], binary=found[e], default_model=default_model(e, None)) for e in ENGINES}


def view(obj):
    """A neutral task/* event as the Codex-shaped notification progress, audit and watch read; others unchanged.
    Denied commands never ran: they become notices, not command records."""
    method = obj.get('method') or ''
    if not method.startswith('task/'):
        return obj
    p = obj.get('params') or {}
    base = {'threadId': p['session']} if p.get('session') else {}
    stamp = {'_recorded_unix': obj['_recorded_unix']} if '_recorded_unix' in obj else {}
    turn = p.get('turn_id')
    if method == 'task/turn_started':
        return dict(method='turn/started', params=dict(base, turn=dict(id=turn)), **stamp)
    if method == 'task/turn_completed':
        done = dict(id=turn, status=p.get('status'))
        if p.get('error'):
            done['error'] = dict(message=p['error'])
        return dict(method='turn/completed', params=dict(base, turn=done), **stamp)
    if method == 'task/message':
        item = dict(type='agentMessage', id=p.get('id'), text=p.get('text', ''))
        return dict(method='item/completed', params=dict(base, turnId=turn, item=item), **stamp)
    if method == 'task/command':
        if p.get('status') == 'denied':
            return dict(method='task/notice', params=dict(base, kind='denied', message='denied: ' + p.get('command', '')),
                        **stamp)
        item = dict(type='commandExecution', id=p.get('id'), command=p.get('command', ''), cwd=p.get('cwd'))
        ok = p.get('status') == 'completed'
        item.update(exitCode=0 if ok else None, status='completed' if ok else 'failed')
        return dict(method='item/completed', params=dict(base, turnId=turn, item=item), **stamp)
    return obj

