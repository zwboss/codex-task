"""Task-scoped session reuse and archiving.

A task groups the runs of one piece of work. Work runs of a task share one Codex
session; review runs always get a fresh session. Archiving is never destructive:
a task whose session is archived (or whose context passed the rollover limit)
continues in a new session that starts with a handoff summary.

There is no stored archive flag. Whether a session is archived is read from
Codex's own session directories every time, so a sweep can be repeated safely.
"""
import contextlib
import fcntl
import json
import os
import re
import subprocess
import time
from pathlib import Path

from task_io import load, save
from task_results import STARTUP_GRACE, recover_run

TASK_NAME = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
ROLES = ('work', 'review')
IDLE_HOURS = float(os.environ.get('CODEX_TASK_IDLE_HOURS', '24'))
ROLLOVER = float(os.environ.get('CODEX_TASK_ROLLOVER', '0.5'))
HANDOFF_CHARS = 8000


class TaskError(SystemExit):
    def __init__(self, message):
        super().__init__('codex-task: ' + message)


def codex_home():
    return Path(os.environ.get('CODEX_HOME', Path.home() / '.codex'))


def check_name(name):
    if not TASK_NAME.fullmatch(name or ''):
        raise TaskError(f'invalid task name {name!r}: use 1-64 of a-z 0-9 . _ - starting with a letter or digit')
    return name


def task_dir(runs):
    d = runs / '.tasks'
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


@contextlib.contextmanager
def task_lock(runs, name):
    """Non-blocking: a second caller is refused instead of queued."""
    with (task_dir(runs) / f'{name}.lock').open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TaskError(f'task {name} is being started by another caller; retry later or use send')
        yield


def session_location(sid):
    """'active', 'archived' or 'missing', read from Codex's own files."""
    if not sid:
        return 'missing'
    home = codex_home()
    if any((home / 'archived_sessions').glob(f'*{sid}*')):
        return 'archived'
    if any((home / 'sessions').glob(f'**/*{sid}*')):
        return 'active'
    return 'missing'


def runs_of(runs, name):
    out = []
    for path in runs.glob('*/meta.json'):
        try:
            meta = load(path)
        except (OSError, ValueError):
            continue
        if meta.get('task') == name:
            out.append((path.parent, meta))
    out.sort(key=lambda rm: rm[1].get('started_unix', 0))
    return out


def run_active(run, meta, *, recover_worker=True):
    from task_watch import worker_gone
    if recover_worker:
        meta = recover_run(run, meta)
    if (run / 'exit_code').exists() or meta.get('admitted') is False and meta.get('status') in ('failed', 'rejected'):
        return False
    if not meta.get('pid'):
        # Still launching: treat as active for a short grace period only.
        return time.time() - meta.get('started_unix', 0) < STARTUP_GRACE
    return not worker_gone(meta)


def context_share(run, meta):
    """Fraction of the model context used by the last turn, or None if unknown."""
    events = run / 'events.jsonl'
    if not events.exists():
        return None
    usage = None
    with events.open('rb') as f:
        for line in f:
            if b'tokenUsage/updated' not in line:
                continue
            try:
                usage = json.loads(line)['params']['tokenUsage']
            except (ValueError, KeyError):
                continue
    if not usage or not usage.get('modelContextWindow'):
        return None
    last = usage.get('last') or usage.get('total') or {}
    return last.get('inputTokens', 0) / usage['modelContextWindow']


def handoff(prev_run, prev_meta, first_prompt, reason):
    from task_results import brief_text, read_brief

    brief = read_brief(prev_run)
    previous = brief_text(brief)
    verification = brief.get('verification') if brief else None
    verification_line = (f"宿主验真：verify={verification['status']} "
                         f"passed={verification['passed']}/{verification['total']}\n"
                         if verification else '')
    diff = ''
    if prev_meta.get('git') and Path(prev_meta['cwd']).is_dir():
        from task_audit import git_bytes
        diff = os.fsdecode(git_bytes(prev_meta['cwd'], 'diff', '--stat', check=False, timeout=60, meta=prev_meta,
                                      no_optional_locks=False))[-3000:]
    original = (first_prompt if len(first_prompt) <= HANDOFF_CHARS
                else first_prompt[:HANDOFF_CHARS] + '\n...(后文省略，完整内容见文件)')
    return (f'# 交接（{reason}，本会话是同一任务的新会话）\n\n'
            f'## 原始任务单（{prev_meta.get("task")} 的第一轮）\n{original}\n\n'
            f'## 上一轮最终报告（run {prev_run.name}）\n{previous}\n{verification_line}\n'
            f'## 当前工作区未提交改动（git diff --stat）\n{diff or "(无或非 git 目录)"}\n\n'
            '以上是背景。需要细节时直接读仓库和文件，不要凭交接摘要推断。\n\n'
            '# 本轮任务\n\n')


def fork_source(runs, source):
    """The session id a `start --fork` copies: the latest work session of a task, or a session id itself."""
    import re
    work = [m['session_id'] for _, m in runs_of(runs, source) if m.get('role', 'work') == 'work' and m.get('session_id')] \
        if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', source) else []
    sid = work[-1] if work else source
    if not work and not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', sid):
        raise TaskError(f'--fork {source}: not a task with a work session and not a session id '
                        f'(tasks: {", ".join(known_tasks(runs)[:12]) or "none"})')
    where = session_location(sid)
    if where != 'active':
        raise TaskError(f'--fork {source}: session {sid} is {"archived" if where == "archived" else "not found"}')
    return sid


def has_result(run):
    try:
        return bool((run / 'result.md').read_text(encoding='utf-8', errors='replace').strip())
    except FileNotFoundError:
        return False


def review_history(history):
    reviews = [(r, m) for r, m in history if m.get('role') == 'review']
    # Older continuations did not copy the confirmation flag to the child run.
    confirmation_ids = {m.get('session_id') or r.name for r, m in reviews if m.get('confirm')}
    rounds, confirms = set(), {}
    for run, meta in reviews:
        meta = recover_run(run, meta)
        sid = meta.get('session_id')
        status = meta.get('status')
        if (not sid and status in ('failed', 'rejected')) or (status == 'failed' and not has_result(run)):
            continue
        review_id = sid or run.name
        if review_id in confirmation_ids:
            confirms.setdefault(review_id, run.name)
        else:
            rounds.add(review_id)
    return rounds, confirms, confirmation_ids


def check_review_limit(name, rounds, confirms, confirm, max_rounds):
    if max_rounds is None:
        return
    if confirm:
        if len(rounds) < max_rounds:
            raise TaskError(f'task {name} has {len(rounds)} review rounds; --confirm is only for the fixes '
                            'made after the second round')
        if confirms:
            raise TaskError(f'task {name} already had its confirmation round ({next(iter(confirms.values()))}); '
                            'the workflow allows one (CLAUDE.md)')
    elif len(rounds) >= max_rounds:
        raise TaskError(f'task {name} already had {len(rounds)} review rounds; the policy allows {max_rounds}. '
                        'If the second round led to fixes, start one confirmation round with --confirm '
                        '(only the fixes); otherwise adjudicate, re-scope or re-rule')


def plan_start(runs, name, role, new, confirm=False, max_rounds=None, location=None, share=None):
    """Decide how a start continues the task. Call while holding task_lock.

    `location` and `share` read a session's state and context use (Codex's by default; an engine without
    archiving or a known context size passes its own). Returns (resume_session_id or None, parent_run_name or
    None, prompt_prefix).
    """
    location, share = location or session_location, share or context_share
    history = runs_of(runs, name)
    closed = task_dir(runs) / f'{name}.closed'
    if not history and not new:
        raise TaskError(f'unknown task {name}; pass --new to create it (existing: {", ".join(known_tasks(runs)[:12]) or "none"})')
    if history and new:
        raise TaskError(f'task {name} already exists; drop --new to continue it, or pick another name')
    busy = [r.name for r, m in history if m.get('role', 'work') == 'work' and run_active(r, m)]
    if role == 'work' and busy:
        raise TaskError(f'task {name} is busy (running: {", ".join(busy)}); use send to steer it')
    if role == 'review' and max_rounds is not None:
        rounds, confirms, _ = review_history(history)
        check_review_limit(name, rounds, confirms, confirm, max_rounds)
    closed.unlink(missing_ok=True)
    if role == 'review':
        return None, None, ''
    work = [(r, m) for r, m in history if m.get('role', 'work') == 'work' and m.get('session_id')]
    if not work:
        return None, None, ''
    prev_run, prev_meta = work[-1]
    first_prompt = (work[0][0] / 'prompt.md').read_text(errors='replace')
    where = location(prev_meta['session_id'])
    used = share(prev_run, prev_meta)
    if where != 'active':
        return None, prev_run.name, handoff(prev_run, prev_meta, first_prompt, f'上一会话已{"归档" if where == "archived" else "找不到"}')
    if used is not None and used > ROLLOVER:
        return None, prev_run.name, handoff(prev_run, prev_meta, first_prompt, f'上一会话上下文已用 {used:.0%}')
    return prev_meta['session_id'], prev_run.name, ''


def known_tasks(runs):
    names = {}
    for path in runs.glob('*/meta.json'):
        try:
            meta = load(path)
        except (OSError, ValueError):
            continue
        if meta.get('task'):
            names[meta['task']] = max(names.get(meta['task'], 0), meta.get('started_unix', 0))
    return [n for n, _ in sorted(names.items(), key=lambda kv: -kv[1])]


def last_activity(run, meta):
    if (run / 'exit_code').exists():
        return meta.get('ended_unix') or (run / 'exit_code').stat().st_mtime
    return time.time()


def sessions(runs, *, recover_worker=False, only_task=None):
    """session_id -> dict(task, roles, runs, active, last)."""
    out = {}
    for path in runs.glob('*/meta.json'):
        try:
            meta = load(path)
        except (OSError, ValueError):
            continue
        run = path.parent
        if recover_worker and (only_task is None or meta.get('task') == only_task):
            meta = recover_run(run, meta)
        sid = meta.get('session_id')
        if not sid:
            continue
        s = out.setdefault(sid, dict(task=meta.get('task'), roles=set(), runs=[], active=False, last=0))
        s['task'] = s['task'] or meta.get('task')
        s['roles'].add(meta.get('role', 'work') if meta.get('task') else 'legacy')
        s['runs'].append(run.name)
        s['active'] |= run_active(run, meta, recover_worker=False)
        s['last'] = max(s['last'], last_activity(run, meta))
    return out


def archive_reason(sid, s, runs, now):
    if s['active']:
        return None
    if s['task'] and (task_dir(runs) / f"{s['task']}.closed").exists():
        return 'task closed'
    if s['roles'] == {'review'}:
        return 'review finished'
    if now - s['last'] > IDLE_HOURS * 3600:
        return f'idle over {IDLE_HOURS:g}h'
    return None


def archive(sid, codex):
    try:
        p = subprocess.run([codex, 'archive', sid], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 'failed: archive timed out after 120 s'
    if session_location(sid) != 'archived':
        return f'failed: {(p.stderr or p.stdout).strip()[-300:] or "exit " + str(p.returncode)}'
    return 'archived'


def codex_index():
    """Codex's thread index (the Codex app's sidebar reads it)."""
    home = os.environ.get('CODEX_SQLITE_HOME')
    for d in ([Path(home)] if home else []) + [codex_home() / 'sqlite', codex_home()]:
        if (d / 'state_5.sqlite').exists():
            return d / 'state_5.sqlite'
    return None


def untracked(runs, now):
    """Threads codex-task never recorded that a person did not start (Codex subagents, scripted or
    pre-codex-task runs), idle over IDLE_HOURS by both the index and the rollout file. Threads the
    user started themselves (thread_source 'user') are never touched."""
    import sqlite3
    db_path = codex_index()
    if not db_path:
        return []
    tracked = set(sessions(runs))
    db = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=5)
    try:
        rows = db.execute('select id, thread_source, updated_at, updated_at_ms, rollout_path from threads '
                          'where archived = 0').fetchall()
    finally:
        db.close()
    out = []
    for sid, source, updated, updated_ms, rollout in rows:
        if sid in tracked or source == 'user':
            continue
        last = updated_ms / 1000 if updated_ms else (updated / 1000 if updated and updated > 1e11 else updated or 0)
        try:
            info = Path(rollout).stat() if rollout else None
        except OSError:
            info = None
        if info is not None and info.st_size == 0:
            continue  # an empty rollout cannot be archived by Codex; retrying every hour is only noise
        last = max(last, info.st_mtime) if info else last
        if now - last > IDLE_HOURS * 3600:
            out.append(dict(session=sid, source=source or 'none', last=last))
    return out


def sweep(runs, codex, apply, only_task=None, limit=None):
    now = time.time()
    lines = []
    for sid, s in sorted(sessions(runs, recover_worker=apply, only_task=only_task).items(), key=lambda kv: kv[1]['last']):
        if only_task and s['task'] != only_task:
            continue
        if session_location(sid) != 'active':
            continue
        reason = archive_reason(sid, s, runs, now)
        if not reason:
            continue
        outcome = archive(sid, codex) if apply else 'would archive'
        lines.append(dict(session=sid, task=s['task'] or '-', reason=reason, result=outcome, last_run=max(s['runs'])))
    if only_task is None:
        for t in sorted(untracked(runs, now), key=lambda t: t['last']):
            if limit is not None and len(lines) >= limit:
                break
            if session_location(t['session']) != 'active':
                continue
            outcome = archive(t['session'], codex) if apply else 'would archive'
            lines.append(dict(session=t['session'], task='-', reason=f"untracked {t['source']}, idle over {IDLE_HOURS:g}h",
                              result=outcome, last_run='-'))
    return lines


def close(runs, codex, name):
    history = runs_of(runs, name)
    if not history:
        raise TaskError(f'unknown task {name}')
    busy = [r.name for r, m in history if run_active(r, m)]
    if busy:
        raise TaskError(f'task {name} still has running runs: {", ".join(busy)}; stop or wait first')
    save(task_dir(runs) / f'{name}.closed', dict(closed_unix=time.time()))
    return sweep(runs, codex, apply=True, only_task=name)


def task_table(runs, location=None):
    location = location or session_location
    rows = {}
    for sid, s in sessions(runs, recover_worker=True).items():
        if not s['task']:
            continue
        r = rows.setdefault(s['task'], dict(runs=0, active_sessions=0, archived_sessions=0, running=False, last=0))
        r['runs'] += len(s['runs'])
        r['active_sessions' if location(sid) == 'active' else 'archived_sessions'] += 1
        r['running'] |= s['active']
        r['last'] = max(r['last'], s['last'])
    for name, r in rows.items():
        r['state'] = ('running' if r['running'] else 'closed' if (task_dir(runs) / f'{name}.closed').exists()
                      else 'idle')
    return sorted(rows.items(), key=lambda kv: -kv[1]['last'])


def plan_send(runs, meta, location=None, *, max_rounds=None):
    """Check whether a finished session can reopen and return its confirmation flag. Hold task_lock."""
    name, sid = meta['task'], meta['session_id']
    if (location or session_location)(sid) == 'archived':
        raise TaskError(f"session of task {name} is archived; use start --task {name} to continue")
    history = runs_of(runs, name)
    busy = [r.name for r, m in history if m.get('session_id') == sid and run_active(r, m)]
    if busy:
        raise TaskError(f"task {name} is busy (running: {', '.join(busy)}); send to that run instead")
    if meta.get('role') != 'review':
        return False
    rounds, confirms, confirmation_ids = review_history(history)
    confirm = sid in confirmation_ids
    if sid not in rounds and sid not in confirms:
        check_review_limit(name, rounds, confirms, confirm, max_rounds)
    return confirm
