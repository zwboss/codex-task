"""Workspace snapshots and evidence used by both report and audit."""
import hashlib
import os
import re
import shutil
import stat
import subprocess
from datetime import datetime
from functools import partial
from pathlib import Path

from task_io import jsonl_records, load
from task_shell import SENSITIVE, analyze, location, strongest


SYSTEM_GIT = '/usr/bin/git'


def executable(path):
    return os.path.isfile(path) and os.access(path, os.X_OK)


STARTUP_GIT = None
if not executable(SYSTEM_GIT) and (candidate := shutil.which('git')):
    STARTUP_GIT = str(Path(candidate).absolute())


class GitError(ValueError):
    pass


def git_markers(cwd):
    path = Path(cwd).resolve()
    for root in (path, *path.parents):
        try:
            (root / '.git').lstat()
        except FileNotFoundError:
            continue
        yield root


def trusted_git(cwd, meta=None):
    if executable(SYSTEM_GIT):
        return SYSTEM_GIT
    meta = meta or {}
    recorded = meta.get('audit_git')
    candidate = recorded or STARTUP_GIT
    if not candidate or (recorded and not Path(recorded).is_absolute()):
        raise GitError('cannot find a trusted Git executable')
    path = Path(candidate).absolute()
    resolved = path.resolve()
    work_roots = (cwd, meta.get('repo_key') or cwd, *meta.get('writable_roots', ()))
    roots = {root for work in work_roots for root in (Path(work).resolve(), *git_markers(work))}
    if any(p.is_relative_to(root) for p in (path, resolved) for root in roots):
        raise GitError('Git executable is inside a workspace or writable root')
    if not executable(resolved):
        raise GitError('trusted Git executable is unavailable')
    return str(resolved)


def git_command(cwd, *args, meta=None, no_optional_locks=True):
    flags = ['--no-optional-locks'] if no_optional_locks else []
    if meta and meta.get('engine') == 'gemini-app':
        flags += ['-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null']
    return [trusted_git(cwd, meta), *flags, '-C', cwd, *args]


def git_environment(meta=None):
    return dict(os.environ, GIT_CONFIG_NOSYSTEM='1') if meta and meta.get('engine') == 'gemini-app' else None


def git_bytes(cwd, *args, data=None, check=True, timeout=300, meta=None, no_optional_locks=True):
    command = git_command(cwd, *args, meta=meta, no_optional_locks=no_optional_locks)
    return subprocess.run(command, input=data, env=git_environment(meta),
                          capture_output=True, timeout=timeout, check=check).stdout


def git_probe(cwd, *args, meta=None):
    command = git_command(cwd, 'rev-parse', *args, meta=meta)
    env = dict(git_environment(meta) or os.environ, LC_ALL='C')
    try:
        result = subprocess.run(command, env=env, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitError(f'Git repository detection failed in {cwd}: {error}') from error
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.rstrip(b'\n')
    absent = (b'fatal: not a git repository (or any of the parent directories): .git',
              b'fatal: not a git repository (or any parent up to mount point ')
    if (result.returncode == 128 and result.stderr.startswith(absent)
            and 'GIT_DIR' not in env and next(git_markers(cwd), None) is None):
        return None
    reason = os.fsdecode(result.stderr).strip() or f'exit {result.returncode}, empty repository information'
    raise GitError(f'Git repository detection failed in {cwd}: {reason}')


def repo_root(cwd, meta=None):
    root = git_probe(cwd, '--show-toplevel', meta=meta)
    return os.path.realpath(os.fsdecode(root)) if root else None


def _open_regular(path, flags):
    # A file can become a FIFO or a symlink between lstat and open.
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def _read_file_state(path, status, *, include_special=False):
    info = path.lstat()
    state = dict(status=status, sha256=None, mode=stat.S_IMODE(info.st_mode))
    if stat.S_ISLNK(info.st_mode):
        state['symlink'] = os.readlink(path)
    elif stat.S_ISREG(info.st_mode):
        digest = hashlib.sha256()
        with open(path, 'rb', opener=_open_regular) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return None
            for block in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(block)
        state['sha256'] = digest.hexdigest()
    elif not include_special:
        return None
    return state


def file_state(path, status):
    try:
        state = _read_file_state(path, status, include_special=True)
        if state is not None:
            return state
    except OSError:
        pass
    # Git status and index evidence still applies to unreadable and deleted paths.
    return dict(status=status, sha256=None)


def head_log(root, timeout=300, meta=None):
    path = os.fsdecode(git_bytes(root, 'rev-parse', '--git-path', 'logs/HEAD', timeout=timeout, meta=meta)).rstrip('\n')
    return Path(root) / path


# Separate from the timeout for required Git evidence, including for live queries.
IGNORED_SECONDS = float(os.environ.get('CODEX_TASK_IGNORED_SECONDS') or 15)
IGNORED_ENTRIES = 1_000_000


def ignored_snapshot(root, runs, files, meta=None):
    """Publish ignored metadata only if enumeration and all stats complete."""
    import select
    import subprocess
    import time

    started = time.monotonic()
    deadline = started + IGNORED_SECONDS
    count = 0
    states = {}
    reason = None
    cmd = git_command(root, 'ls-files', '--others', '--ignored', '--exclude-standard', '-z', meta=meta)
    try:
        with subprocess.Popen(cmd, env=git_environment(meta), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                tail = b''
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                        raise TimeoutError
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
                        if code or tail:
                            reason = f'Git 枚举不完整（退出码 {code}）'
                        break
                    *names, tail = (tail + chunk).split(b'\0')
                    for raw in names:
                        count += 1
                        if count > IGNORED_ENTRIES:
                            reason = f'超过 {IGNORED_ENTRIES} 条预算'
                            break
                        if time.monotonic() >= deadline:
                            raise TimeoutError
                        name = os.fsdecode(raw)
                        path = root / name
                        if path.is_relative_to(runs):
                            continue
                        info = path.lstat()
                        states[name] = dict(status='!!', size=info.st_size, mode=info.st_mode,
                                            mtime_ns=info.st_mtime_ns, ctime_ns=info.st_ctime_ns)
                    if reason:
                        break
            finally:
                if proc.poll() is None:
                    proc.kill()
    except (TimeoutError, subprocess.TimeoutExpired):
        reason = f'超过 {IGNORED_SECONDS:g} 秒预算'
    except OSError as error:
        reason = f'读取忽略文件失败（{error.strerror}）'
    if reason is None:
        files.update(states)
    return dict(status='degraded' if reason else 'complete', reason=reason,
                coverage='none' if reason else 'file_metadata_except_runs',
                entries_seen=count, elapsed_seconds=round(time.monotonic() - started, 4))


def snapshot(meta, runs, *, timeout=300):
    root = Path(meta.get('repo_key') or meta['cwd'])
    files = {}
    if not meta['git']:
        unreadable = []
        special = 0

        def walk_error(error):
            if error.filename is None or Path(error.filename) == root:
                raise error
            unreadable.append(str(Path(error.filename).relative_to(root)))

        for directory, dirs, names in os.walk(root, onerror=walk_error):
            base = Path(directory)
            descend = []
            for name in dirs:
                path = base / name
                if name == '.git' or path == runs:
                    continue
                try:
                    if path.is_symlink():
                        names.append(name)
                    else:
                        descend.append(name)
                except OSError:
                    unreadable.append(str(path.relative_to(root)))
            dirs[:] = descend
            for name in names:
                path = base / name
                relative = str(path.relative_to(root))
                try:
                    state = _read_file_state(path, '??')
                except OSError:
                    unreadable.append(relative)
                    continue
                if state is None:
                    special += 1
                else:
                    files[relative] = state
        result = dict(files=files, head='')
        if unreadable:
            result['unreadable'] = unreadable
        if unreadable or special:
            result['skipped'] = len(unreadable) + special
        return result
    git = partial(git_bytes, root, timeout=timeout, meta=meta)
    entries = git('status', '--porcelain=v1', '--no-renames', '-z', '-uall')
    for entry in entries.split(b'\0'):
        if entry:
            name = os.fsdecode(entry[3:])
            files[name] = file_state(root / name, entry[:2].decode())
    if files:
        for entry in git('ls-files', '--stage', '-z').split(b'\0'):
            if entry:
                stage, name = entry.split(b'\t', 1)
                if os.fsdecode(name) in files:
                    files[os.fsdecode(name)].setdefault('index', []).append(stage.decode())
    extra = {}
    if meta.get('readonly'):
        extra['ignored_snapshot'] = ignored_snapshot(root, runs, files, meta=meta)
    refs = dict(line.split(' ', 1) for line in os.fsdecode(git(
        'for-each-ref', '--format=%(refname) %(objectname)')).splitlines())
    try:
        log_stat = head_log(root, timeout=timeout, meta=meta).stat()
        cursor = [log_stat.st_ino, log_stat.st_size]
    except FileNotFoundError:
        cursor = None
    return dict(**extra, files=files, head_reflog=cursor, head=git('rev-parse', '--verify', 'HEAD', check=False).decode().strip(),
                branch=os.fsdecode(git('symbolic-ref', '--short', '-q', 'HEAD', check=False)).strip(),
                origin={k: v for k, v in refs.items() if k.startswith('refs/remotes/origin/')},
                ref_tips=sorted(set(refs.values())), stash=os.fsdecode(git(
                    'stash', 'list', '--format=%H %gs')).splitlines())


def changed_paths(before, after):
    old, new = before['files'], after['files']
    if any(s.get('ignored_snapshot', {}).get('status') == 'degraded' for s in (before, after)):
        # Compare the same scope even if the other endpoint was complete (or legacy).
        old = {p: v for p, v in old.items() if v['status'] != '!!'}
        new = {p: v for p, v in new.items() if v['status'] != '!!'}
    changes = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    for endpoint in (before, after):
        unreadable = set(endpoint.get('unreadable', ()))
        if unreadable:
            # An unreadable directory can hide any of its descendants.
            changes = {p for p in changes if p not in unreadable
                       and all(str(parent) not in unreadable for parent in Path(p).parents)}
    return sorted(changes)


def new_commits(root, before, after, meta=None):
    old = set(before.get('ref_tips', [])) | {before.get('head', '')}
    new = set(after.get('ref_tips', [])) | {after.get('head', '')}
    added = new - old - {''}
    commits = []
    if added:
        revisions = sorted(added) + ['^' + tip for tip in sorted(old - {''})]
        commits = git_bytes(root, 'rev-list', '--stdin',
                            data=('\n'.join(revisions) + '\n').encode(), meta=meta).decode().splitlines()
    # Include locally created commits even when a later reset made them unreachable.
    start, end = before.get('head_reflog'), after.get('head_reflog')
    if end and (not start or start[0] == end[0]):
        offset = start[1] if start else 0
        with head_log(root, meta=meta).open('rb') as stream:
            stream.seek(offset)
            for line in stream.read(max(0, end[1] - offset)).splitlines():
                prefix, _, action = line.partition(b'\t')
                if action.startswith((b'commit:', b'commit (', b'cherry-pick:', b'rebase (pick):')):
                    commits.append(prefix.split()[1].decode())
    return list(dict.fromkeys(commits))


def command_rules(command, cwd, root):
    return sorted({f['rule'] for f in analyze(command, cwd, root)})


def legacy_commands(log):
    """The exec renderer appends ' in /absolute/cwd' to the last command line."""
    parts = pending = None
    with log.open(errors='replace') as stream:
        for line in stream:
            line = line.rstrip('\n')
            if pending:
                code = None
                if line.startswith(' succeeded in '):
                    code = 0
                elif line.startswith(' exited '):
                    fields = line.split(None, 3)
                    if (
                        len(fields) >= 3
                        and fields[1].lstrip('-').isdecimal()
                        and len(fields[1]) < 10
                        and fields[2] == 'in'
                    ):
                        code = int(fields[1])
                yield pending[0], pending[1], code
                pending = None
            if parts is None:
                if line == 'exec':
                    parts = []
                continue
            last, sep, directory = line.rpartition(' in /')
            if sep and directory:
                parts.append(last)
                pending = ('\n'.join(parts), '/' + directory)
                parts = None
            elif line == 'exec' or line.startswith((' succeeded in ', ' exited ')):
                if parts:
                    yield '\n'.join(parts), None, None
                parts = [] if line == 'exec' else None
            else:
                parts.append(line)
        if pending:
            yield pending[0], pending[1], None
        if parts:
            yield '\n'.join(parts), None, None


def evidence(cmd, findings, **fields):
    effect = strongest({f['effect'] for f in findings})
    targets = list(dict.fromkeys(f['target'] for f in findings))
    return dict(
        command=cmd,
        rules=sorted({f['rule'] for f in findings}),
        findings=findings,
        effect=effect,
        targets=targets,
        target=targets[0] if len(targets) == 1 else targets,
        possible_write=effect != 'read',
        **fields
    )


def iso(stamp):
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec='seconds') if stamp is not None else None


# Known wire encodings can discard high-volume deltas before JSON decoding.
# Other layouts (including reordered keys) follow the ordinary JSON path.
SKIP_DELTA = tuple(
    b'{"method":' + space + b'"' + method + b'",'
    for space in (b'', b' ')
    for method in (
        b'item/agentMessage/delta',
        b'item/commandExecution/outputDelta',
        b'turn/diff/updated',
        b'account/rateLimits/updated',
    )
)


PROGRESS_SKIP = tuple(p for p in SKIP_DELTA if b'agentMessage' not in p)


def records(path, skip=SKIP_DELTA):
    """Event records; Gemini's neutral task/* events are read in the same shape as Codex's."""
    from task_engines import view
    for obj in jsonl_records(path, skip):
        yield view(obj)


MCP_NAME = re.compile(r'^[A-Za-z0-9_.:-]{1,120}\Z')
MCP_STATUSES = {'completed', 'failed', 'cancelled', 'canceled', 'inProgress', 'in_progress', 'interrupted'}


def mcp_error(error):
    # Error messages can echo arguments, credentials, URLs and tool output.
    code = error.get('code') if isinstance(error, dict) else None
    categories = {-32700: 'parse error', -32600: 'invalid request', -32601: 'method not found',
                  -32602: 'invalid params', -32603: 'internal error'}
    return categories.get(code, 'tool error') if type(code) is int else 'tool error'


class McpCalls:
    def __init__(self):
        self.calls = []
        self.by_id = {}
        self.anonymous = {}

    def observe(self, thread, turn, item, method, seq, stamp):
        item_id = item.get('id')
        item_id = item_id if isinstance(item_id, str) and item_id else None
        server, tool = (item.get(name) for name in ('server', 'tool'))
        server = server if isinstance(server, str) and MCP_NAME.match(server) else None
        tool = tool if isinstance(tool, str) and MCP_NAME.match(tool) else None
        completed = method == 'item/completed'
        scope = (thread, turn)
        key = (*scope, item_id)
        index = self.by_id.get(key) if item_id is not None else None
        signature = server, tool
        ambiguous = False
        if item_id is None and completed:
            candidates = self.anonymous.get(scope, {})
            matches = [(s, t) for s, t in candidates
                       if (s is None or server is None or s == server) and (t is None or tool is None or t == tool)]
            if len(matches) == 1 and candidates[matches[0]] is not None:
                index = candidates.pop(matches[0])
            elif matches:
                # With no call ID, these signatures remain ambiguous for this turn.
                ambiguous = True
                for match in matches:
                    candidates[match] = None
        if index is None:
            index = len(self.calls)
            self.calls.append((seq, float('inf'), dict(ref=f'#M{index + 1}', item_id=item_id, thread_id=thread,
                                                       server=None, tool=None, read_only_hint=None,
                                                       error_summary=None, duration_ms=None)))
            if item_id is not None:
                self.by_id[key] = index
            elif not completed:
                candidates = self.anonymous.setdefault(scope, {})
                candidates[signature] = None if signature in candidates else index
        start, end, call = self.calls[index]
        if completed:
            end = seq
        for name, value in (('server', server), ('tool', tool)):
            if value is not None:
                call[name] = value
        annotations = item.get('annotations')
        if 'readOnlyHint' in item or isinstance(annotations, dict) and 'readOnlyHint' in annotations:
            hint = item['readOnlyHint'] if 'readOnlyHint' in item else annotations['readOnlyHint']
            call['read_only_hint'] = hint if type(hint) is bool else None
        if item.get('error') is not None:
            call['error_summary'] = mcp_error(item['error'])
        elif isinstance(item.get('result'), dict) and item['result'].get('isError') is True:
            call['error_summary'] = 'tool error'
        status = item.get('status')
        status = status if isinstance(status, str) and status in MCP_STATUSES else 'unknown'
        if status == 'completed' and not completed:
            status = 'in_progress'
        ms = item.get('completedAtMs' if completed else 'startedAtMs')
        try:
            call['time'] = iso(ms / 1000 if type(ms) in (int, float) else stamp)
        except (TypeError, ValueError, OverflowError, OSError):
            call['time'] = None
        duration = item.get('durationMs')
        if type(duration) in (int, float) and 0 <= duration < float('inf'):
            call['duration_ms'] = duration
        effect = ('read' if completed and not ambiguous and status == 'completed' and call['error_summary'] is None
                  and call['read_only_hint'] is True else 'unknown')
        call.update(status=status, effect=effect, possible_write=effect != 'read')
        self.calls[index] = start, end, call


def target_receipts(output):
    """Retain compact target evidence emitted by systemd-run and git commit."""
    units, branches = {}, {}
    resource_units = set()
    in_resources = False
    for line in (output or '').splitlines():
        if line == '== resources':
            in_resources = True
        elif in_resources and line == '}':
            in_resources = False
        elif in_resources and line.lstrip().startswith('"unit": "'):
            value = line.strip().partition(': "')[2].removesuffix(',').removesuffix('"')
            if len(value) <= 255 and value.endswith('.service') and all(c.isalnum() or c in '@:._-' for c in value):
                resource_units.add(value)
        elif line.startswith(('Running as unit: ', 'Running scope as unit: ')):
            unit = line.partition(': ')[2].split(' ', 1)[0].rstrip('.')
            if (len(unit) <= 255 and unit.endswith(('.service', '.scope'))
                    and all(c.isalnum() or c in '@:._-\\' for c in unit)):
                units[unit] = None
        elif line.startswith('['):
            header, close, _ = line[:512].partition('] ')
            fields = header[1:].split()
            detached = fields[:2] == ['detached', 'HEAD']
            if (close and len(fields) in (2, 3) and (len(fields) == 2 or fields[1] == '(root-commit)' or detached)
                    and 4 <= len(fields[-1]) <= 64 and all(c in '0123456789abcdef' for c in fields[-1])):
                branches['detached HEAD' if detached else fields[0]] = None
    return {'units': list(units), 'branches': list(branches),
            'resource_unit': next(iter(resource_units)) if len(resource_units) == 1 else None}


def summarize(run, meta):
    commands, turns, totals, changed = {}, [], {}, set()
    root = os.path.abspath(meta.get('repo_key') or meta.get('cwd','.'))
    event_paths = set()
    shell_paths = set()
    confirmed_paths = set()
    from task_sources import Sources
    sources = Sources(meta.get("started_unix"))
    pending = {}
    mcp = McpCalls()
    anonymous = {}
    periods = {}
    seen_turns = set()
    thread_total = None
    first_base = None if meta.get('resumed_from') or meta.get('forked_from') else 0
    for seq, obj in enumerate(records(run / 'events.jsonl')):
        p = obj.get('params', {})
        own_thread = p.get('threadId') in (None, meta.get('session_id')) or not meta.get('session_id')
        method, item = obj.get('method'), p.get('item') or {}
        turn = p.get('turnId') or p.get('turn', {}).get('id')
        if own_thread and method in ('turn/started', 'turn/completed') and turn and turn not in seen_turns:
            seen_turns.add(turn)
            turns.append(turn)
        if own_thread and method == 'thread/tokenUsage/updated':
            thread_total = p['tokenUsage'].get('total', {}).get('totalTokens')
            if first_base is None and not totals and thread_total is not None:
                last = p['tokenUsage'].get('last', {}).get('totalTokens')
                if not turns:
                    first_base = thread_total
                elif last is not None and turn == turns[0]:
                    first_base = thread_total - last
            totals[turn or (turns[-1] if turns else None)] = thread_total
        if method in ('item/started', 'item/completed') and item.get('type') == 'mcpToolCall':
            mcp.observe(p.get('threadId'), turn, item, method, seq, obj.get('_recorded_unix'))
            continue
        if method not in ('item/started', 'item/completed') or item.get('type') not in (
            'commandExecution',
            'fileChange',
        ):
            continue
        item_id = item.get('id')
        if item_id is None:
            signature = (p.get('threadId'), turn, item.get('type'), item.get('command'))
            if method == 'item/started':
                item_id = anonymous[signature] = len(pending)
            else:
                item_id = anonymous.pop(signature, len(pending))
        key = (p.get('threadId'), turn, item_id)
        periods.setdefault(key, [seq, float('inf')])
        if method == 'item/completed':
            periods[key][1] = seq
        command_has_nul = False
        if key in pending and method == 'item/completed':
            first, _ = pending[key]
            command_has_nul = first.get('command_has_nul', False)
            item = {**first, **item}
        if item['type'] == 'commandExecution':
            command_has_nul = command_has_nul or any(
                isinstance(action, dict) and isinstance(action.get('command'), str) and '\0' in action['command']
                for action in item.get('commandActions') or ())
        output = item.get('aggregatedOutput')
        if isinstance(output, str) and output and (
                'as unit: ' in output or '== resources' in output
                or 'git' in item.get('command', '') and ']' in output):
            item['target_receipts'] = target_receipts(output)
        fields = ('type', 'id', 'cwd', 'command', 'startedAtMs', 'completedAtMs', 'exitCode', 'changes', 'status',
                  'target_receipts')
        item = {field: item[field] for field in fields if field in item}
        if command_has_nul:
            item['command_has_nul'] = True
        if item['type'] == 'fileChange':
            item['changes'] = [{k: c[k] for k in ('path', 'kind') if k in c} for c in item.get('changes', [])]
        pending[key] = item, (p.get('threadId'), method, obj.get('_recorded_unix'))
    latest_end = -1
    logged_targets = {}
    # Put uncertain MCP intervals on the same timeline as shell source evidence.
    timeline = [(start, end, key) for key, (start, end) in periods.items()]
    timeline.extend((start, end, None) for start, end, call in mcp.calls if call['possible_write'])
    timeline.sort(key=lambda period: period[0])
    following = iter(timeline)
    next(following, None)
    for start, end, key in timeline:
        next_start = next(following, (float('inf'),))[0]
        overlaps = start < latest_end or next_start < end
        latest_end = max(latest_end, end)
        if overlaps or key is None:
            sources.forget(None)
        if key is None:
            logged_targets.clear()
            continue
        item, (thread, method, stamp) = pending[key]
        cwd = item.get('cwd') or meta.get('cwd', '.')
        receipts = item.get('target_receipts', {})
        read_logs = {} if receipts.get('resource_unit') or receipts.get('units') else None
        ms = item.get('completedAtMs') if method == 'item/completed' else item.get('startedAtMs')
        stamp = ms / 1000 if ms is not None else stamp
        if item['type'] == 'fileChange':
            findings, paths = [], []
            for c in item.get('changes', []):
                kind = c.get('kind') or {}
                move = (kind.get('move_path') or kind.get('movePath')) if isinstance(kind, dict) else None
                for name in filter(None, (c.get('path'), move)):
                    paths.append(name)
                    if method == 'item/completed' and item.get('status') in (None, 'completed'):
                        changed.add(name)
                    # fileChange reports a path, not shell source. '$' and '*' are literal here.
                    path = os.path.normpath(os.path.join(cwd, name))
                    target = location(path, os.path.abspath(root))
                    sources.forget(path)
                    if method == 'item/completed' and item.get('status') in (None, 'completed') and target == 'project':
                        event_paths.add(os.path.relpath(path, root))
                    findings.append(dict(rule='apply_patch', effect='write', target=target, reason=name, detail=path, possible_write=True))
                    if path.endswith('.log'):
                        findings[-1]['log_path'] = path
                    if any(Path(path).is_relative_to(Path.home() / s) for s in SENSITIVE):
                        findings.append(dict(findings[-1], rule='sensitive path'))
            cmd = 'apply_patch ' + ' '.join(paths)
        else:
            cmd = item.get('command', '')
            successful = method == 'item/completed' and item.get('exitCode') == 0
            findings = analyze(cmd, cwd, root, sources, write_paths=shell_paths if successful else None, read_logs=read_logs,
                               confirmed_paths=confirmed_paths if successful else None,
                               command_has_nul=item.get('command_has_nul', False))
            if overlaps or item.get('exitCode') != 0:
                sources.forget(None)
        # Match recorded output by thread, path and execution order. Keep the source
        # visible: a compound command's output is corroboration, not proof of execution.
        if not overlaps and read_logs:
            path = next(iter(read_logs))
            log_key = (thread, path)
            if log_key in logged_targets:
                writer_end, finding, receipt_key = logged_targets[log_key]
                names = receipts.get(receipt_key)
                if (writer_end < start and names and (len(read_logs) == 1 or receipt_key == 'resource_unit')
                        and (isinstance(names, str) or len(names) == 1)):
                    finding['observed_unit'] = names if isinstance(names, str) else names[0]
                    finding['unit_log'] = path
                    del logged_targets[log_key]
        logs = set()
        for f in findings:
            path = f.get('log_path')
            if path and f['possible_write']:
                logged_targets.pop((thread, path), None)
                if f['rule'] == 'redirect':
                    logs.add(path)
        if findings or (meta.get('engine') == 'gemini-app' and item['type'] == 'commandExecution'):
            for f in findings:
                path, receipt_key = f.get('output_log'), 'units'
                if len(logs) == 1 and f.get('resource_lookup'):
                    path, receipt_key = next(iter(logs)), 'resource_unit'
                if path and method == 'item/completed':
                    logged_targets[(thread, path)] = (end, f, receipt_key)
            commands[key] = evidence(
                cmd,
                findings,
                item_id=item.get('id'),
                thread_id=thread,
                exit_code=item.get('exitCode'),
                time=iso(stamp),
                event=method,
                target_receipts=item.get('target_receipts', {}),
            )
    limits = []
    if not (run / 'events.jsonl').exists():
        limits.append(
            'Legacy or unavailable events: command coverage, timestamps, turns and tokens are incomplete.'
        )
        log = run / 'codex.log'
        if log.exists():
            for cmd, cwd, code in legacy_commands(log):
                findings = analyze(cmd, cwd or meta.get('cwd', '.'), root, sources,
                                   confirmed_paths=confirmed_paths if code == 0 else None)
                if code != 0:
                    sources.forget(None)
                if findings:
                    commands[len(commands)] = evidence(
                        cmd, findings, exit_code=code, time=None, event='legacy exec log'
                    )
    before_last = totals.get(turns[-2]) if len(turns) > 1 else first_base
    last_total = totals.get(turns[-1]) if turns else None
    messages = []
    for path in sorted(run.glob('ack-control-*.json')):
        receipt = load(path)
        if receipt.get('accepted') and receipt.get('mode') in ('send', 'queue', 'replace'):
            messages.append(
                dict(
                    time=iso(receipt.get('received_unix', path.stat().st_mtime)),
                    mode=receipt['mode'],
                    delivery=receipt.get('delivery'),
                    text=receipt.get('preview'),
                )
            )
    return dict(
        commands=list(commands.values()),
        mcp_calls=[call for _, _, call in mcp.calls],
        confirmed_write_paths=sorted(confirmed_paths),
        event_file_changes=sorted(changed),
        event_workspace_paths=sorted(event_paths),
        shell_write_paths=sorted(shell_paths),
        messages=messages,
        turns=len(turns) if (run / 'events.jsonl').exists() else None,
        tokens=dict(
            thread_total=thread_total,
            run_total=thread_total - first_base if None not in (thread_total, first_base) else None,
            last_turn=last_total - before_last if None not in (last_total, before_last) else None,
        ),
        limitations=limits,
    )


def apply_agent_verdict(data, meta):
    # Host checks can change the disk evidence that static analysis consults.
    if (meta.get('readonly') and meta.get('engine_outcome')
            and meta.get('readonly_verdict') in ('越界', '只读通过', '只读未证实')):
        data.update(readonly_violation=meta.get('readonly_violation'), readonly_verdict=meta['readonly_verdict'])


def audit_data(run, meta, runs, *, finalizing=False):
    data = summarize(run, meta)
    before_path, after_path = run / 'before.json', run / 'after.json'
    before = load(before_path) if before_path.exists() else None
    after = load(after_path) if after_path.exists() else None
    if before and not after and not finalizing and not (run / 'exit_code').exists() and meta.get('cwd'):
        after = snapshot(meta, runs, timeout=None)
        data['limitations'].append('Live comparison; run has not published a final snapshot.')
    now = None
    if before and not after and (run / 'exit_code').exists() and meta.get('git') and Path(meta.get('cwd', '')).is_dir():
        # v1 only stored a baseline. Preserve its former live comparison, clearly dated.
        now = snapshot(meta, runs, timeout=None)
        common = ('status', 'sha256')
        old_files = {p: {k: v.get(k) for k in common} for p, v in before['files'].items()}
        now_files = {p: {k: v.get(k) for k in common} for p, v in now['files'].items()}
        observed = changed_paths(dict(before, files=old_files), dict(now, files=now_files))
        data['current_observation'] = dict(time=iso(datetime.now().timestamp()), head=now['head'],
                                           paths_since_baseline=observed)
    data['workspace_changes'] = None
    data['git'] = {}
    if before and after:
        data['workspace_changes'] = changed_paths(before, after)
        if meta.get('git'):
            for key in ('head', 'branch', 'origin', 'stash'):
                data['git'][key] = dict(before=before.get(key), after=after.get(key))
            data['new_commits'] = after.get('new_commits')
    else:
        data['limitations'].append('Missing launch or final snapshot; historical workspace delta unavailable.')
    if before and after and (run / 'events.jsonl').exists():
        event_paths = set(data['event_workspace_paths'])
        snapshot_paths = set(data['workspace_changes'])
        data['snapshot_event_difference'] = {
            'snapshot only': sorted(snapshot_paths - event_paths - set(data['shell_write_paths'])),
            'fileChange only': sorted(event_paths - snapshot_paths),
        }
    changes = (data['workspace_changes'] or data['confirmed_write_paths']
               or data['event_file_changes']
               or any(c.get('exit_code') == 0 and rule in c['rules'] and c.get('target_receipts', {}).get(field)
                      for c in data['commands'] if c['effect'] == 'write'
                      for rule, field in (('git commit', 'branches'), ('systemd-run', 'units')))
               or data.get('new_commits') or any(v['before'] != v['after'] for v in data['git'].values()))
    data['readonly_violation'] = bool(meta.get('readonly') and changes)
    if meta.get('readonly'):
        for phase, snap in (('before', before), ('after', after)):
            if snap and snap.get('unreadable'):
                data['limitations'].append(f"{phase} snapshot could not read {len(snap['unreadable'])} entries.")
        if not changes and (data['limitations'] or any(c['possible_write'] for c in data['commands'])
                            or any(c['possible_write'] for c in data['mcp_calls'])):
            data['readonly_violation'] = None
        for phase, snap in (('before', before), ('after', after), ('current_observation', now)):
            coverage = (snap or {}).get('ignored_snapshot') or meta.get('ignored_snapshot', {}).get(phase)
            if not coverage:
                continue
            data.setdefault('ignored_snapshot', {})[phase] = coverage
            if coverage['status'] == 'degraded':
                if not changes:
                    data['readonly_violation'] = None
                data['limitations'].append(
                    f"忽略文件快照已降级（{phase}）：{coverage['reason']}；忽略文件覆盖范围为空，"
                    "该部分越界判定为未知。")
        data['readonly_verdict'] = {True: '越界', False: '只读通过', None: '只读未证实'}[data['readonly_violation']]
        if not finalizing:
            apply_agent_verdict(data, meta)
        if meta.get('readonly_audit_version') != 2:
            data['limitations'].insert(0, '旧记录按新版三档只读规则重算。')
    return data, before, after
