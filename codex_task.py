#!/usr/bin/env python3
"""Run and steer background model tasks with Codex, Gemini (Antigravity CLI),
Claude (Claude Code CLI reviews), or the Gemini desktop app.

start reads a prompt file. send accepts text or --message-file. Runs finish
automatically after their last turn. Sending to a finished run creates a linked
run on the same thread. wait polls for completion. The worker can also notify the caller.
watch streams one flushed line per milestone for monitors.
Codex defaults: gpt-6.2-astra, high effort, never approve interactively, full access.
Engines and what each can do: `codex-task engines`; details in docs/engines.md.
"""
import argparse
import json
import math
import os
import sys
import time
from itertools import islice
from pathlib import Path

from task_engines import runs_directory
from task_io import load, locked, save
from task_results import recover_run

def _default_codex():
    if 'CODEX_TASK_BINARY' in os.environ:
        return os.environ['CODEX_TASK_BINARY']
    local = os.path.expanduser('~/.local/bin/codex')
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    for directory in os.environ.get('PATH', '').split(os.pathsep):
        if directory:
            candidate = os.path.join(directory, 'codex')
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return local


CODEX = _default_codex()
RUNS = runs_directory()
DEFAULT_MODEL = 'gpt-6.2-astra'
DEFAULT_EFFORT = 'high'


def known_runs():
    from task_engines import roots
    for path in (p for root in roots(RUNS, 'all') for p in root.glob('*/meta.json')):
        try:
            yield path.parent, load(path)
        except FileNotFoundError:
            continue


def admit(run, meta):
    import hashlib
    from task_server import WorkspaceBusy
    from task_audit import repo_root, snapshot
    from task_watch import worker_gone

    # The worker serializes check + publication of its own PID for this root.
    # Competing pending workers only become owners after entering this section.
    key = meta['repo_key']
    gate = RUNS / '.repos' / hashlib.sha256(os.fsencode(key)).hexdigest()
    gate.mkdir(parents=True, exist_ok=True, mode=0o700)
    with locked(gate):
        conflicts, stale = [], []
        readonly_verifier = meta.get('readonly') and bool((meta.get('verify_plan') or {}).get('commands'))
        needs_writer = not meta.get('readonly') or readonly_verifier
        protected_conflict = False
        for other, m in known_runs():
            marker = other / 'verify_pgid.json'
            if (other == run or m.get('admitted') is False and not marker.exists()
                    or (other / 'exit_code').exists() and not marker.exists()):
                continue
            other_verifier = m.get('readonly') and bool((m.get('verify_plan') or {}).get('commands'))
            if not m.get('cwd') or (m.get('readonly') and not other_verifier and not marker.exists()):
                continue
            other_key = m.get('repo_key') or repo_root(m['cwd'], m) or os.path.realpath(m['cwd'])
            if other_key != key:
                continue
            if worker_gone(m):
                recover_run(other, m)
                if (other / 'exit_code').exists() and not marker.exists():
                    stale.append(other.name)
                else:
                    conflicts.append(other.name)
                    protected_conflict = protected_conflict or other_verifier or marker.exists()
            else:
                conflicts.append(other.name)
                protected_conflict = protected_conflict or other_verifier
        meta['stale_writers'] = stale
        if conflicts and needs_writer and (readonly_verifier or protected_conflict or not meta['allow_concurrent']):
            raise WorkspaceBusy('workspace writer already active: ' + ', '.join(sorted(conflicts)))
        meta['admitted'] = True
        save(run / 'meta.json', meta)
    before = snapshot(meta, RUNS)
    if 'ignored_snapshot' in before:
        meta['ignored_snapshot'] = {'before': before['ignored_snapshot']}
        save(run / 'meta.json', meta)
    save(run / 'before.json', before)


def finish_snapshot(run, meta):
    from task_audit import new_commits, snapshot

    before = load(run / 'before.json')
    after = snapshot(meta, RUNS)
    if 'ignored_snapshot' in after:
        meta['ignored_snapshot']['after'] = after['ignored_snapshot']
    if meta['git']:
        after['new_commits'] = new_commits(meta['repo_key'], before, after, meta)
    save(run / 'after.json', after)


def run_dir(name):
    from task_engines import roots
    p = Path(name)
    if not p.is_absolute():
        p = next((r / name for r in roots(RUNS, 'all') if (r / name / 'meta.json').is_file()), RUNS / name)
    if not (p / 'meta.json').is_file():
        sys.exit(f'unknown run: {name}')
    return p


def control_run(name, engine):
    from task_engines import engine_of, roots
    from task_lifecycle import check_name, run_active, runs_of

    p = Path(name)
    directories = roots(RUNS, engine)
    if p.is_absolute():
        run = run_dir(name)
        if engine != 'all' and engine_of(load(run / 'meta.json')) != engine:
            sys.exit(f'run does not belong to engine {engine}: {name}')
        return run
    for root in directories:
        if (root / p / 'meta.json').is_file():
            return root / p
    try:
        check_name(name)
    except SystemExit:
        sys.exit(f'unknown run: {name}')
    matches = []
    for root in directories:
        candidates = [(run, meta) for run, meta in runs_of(root, name) if status(run, meta) != 'rejected']
        if candidates:
            matches.append(next((run for run, meta in reversed(candidates) if run_active(run, meta)), candidates[-1][0]))
    if len(matches) > 1:
        sys.exit(f'task {name} exists in multiple engines; pass --engine or use a run ID')
    if not matches:
        sys.exit(f'unknown run or task: {name}')
    return matches[0]


class LaunchFailed(SystemExit):
    def __init__(self, meta):
        super().__init__(2)
        self.reason = meta.get('reason') or 'worker exited during startup'
        self.status = 'rejected' if meta.get('status') == 'rejected' else 'failed'


def request_with_watch(a):
    if a.cursor and not a.watch:
        sys.exit(f'--cursor on {a.cmd} requires --watch')
    if not a.watch:
        return a.request(a)

    from contextlib import ExitStack
    from task_watch import emit, open_stream, watch

    with ExitStack() as stack:
        stream = None

        def prepare(run, *, from_start):
            nonlocal stream
            stream = stack.enter_context(open_stream(run, from_start=from_start, cursor=a.cursor))

        try:
            run = a.request(a, prepare=prepare)
        except BrokenPipeError:
            # The receiver detached while reading the receipt. Delivery may have succeeded.
            sys.exit(1)
        except (SystemExit, OSError, ValueError) as error:
            if isinstance(error, LaunchFailed):
                status, reason = error.status, error.reason  # launch already printed its receipt
            else:
                status, reason = 'failed', str(error)
                receipt = (dict(run=None, started=False, reason=reason) if a.cmd == 'start'
                           else dict(run=a.run, error=reason))
                print(json.dumps(receipt), flush=True)
            emit('end', reason, fields=f'exit_code=2 status={status} reason=', limit=400)
            sys.exit(2)
        rc = watch(run, prepared=stream)
        if rc:
            sys.exit(rc)
        sys.exit(int((run / 'exit_code').read_text()))


WORKER_REFUSED = {'start', 'send', 'stop', 'interrupt', 'close', 'sweep'}


def a_cmd(argv):
    return next((x for x in argv if not x.startswith('-')), '')


def attest_command(a):
    """Stable, versioned record of one run for the trading repo's commit-msg hook (schema v1)."""
    from task_audit import git_bytes
    from task_engines import EngineError, engine_of
    from task_lifecycle import has_result
    run = run_dir(a.run)
    meta = run_meta(run)
    from task_engines import CAPABILITIES
    if not CAPABILITIES[engine_of(meta)]['attest']:
        raise EngineError('UNSUPPORTED', f'{engine_of(meta)} cannot attest; hint: run a Codex or Claude review')
    if meta.get('role') == 'review' and not has_result(run):
        raise EngineError('NO_REVIEW_RESULT', f'review {run.name} has no result.md conclusion')
    before = load(run / 'before.json') if (run / 'before.json').exists() else None
    after = load(run / 'after.json') if (run / 'after.json').exists() else None
    code = (run / 'exit_code').read_text().strip() if (run / 'exit_code').exists() else None
    common = None
    if meta.get('git'):
        common = os.fsdecode(git_bytes(meta['repo_key'], 'rev-parse', '--path-format=absolute',
                                       '--git-common-dir', check=False, meta=meta, no_optional_locks=False)).strip() or None
    files = {k: v.get('sha256') for k, v in (after or {}).get('files', {}).items()}
    tainted = None
    if before is not None and after is not None:
        old = {k: v.get('sha256') for k, v in before.get('files', {}).items()}
        tainted = old != files or before.get('head') != after.get('head')
    print(json.dumps(dict(
        schema='codex-task-attest-v1', run=run.name, task=meta.get('task'), role=meta.get('role'),
        confirm=bool(meta.get('confirm')), readonly=bool(meta.get('readonly')),
        readonly_violation=meta.get('readonly_violation'), status=meta.get('status'),
        exit_code=int(code) if code not in (None, '') else None, session_id=meta.get('session_id'),
        repo=meta.get('repo_key'), git_common_dir=common, head=(after or {}).get('head'),
        files=files, tainted=tainted, started_unix=meta.get('started_unix'), ended_unix=meta.get('ended_unix'),
        engine=engine_of(meta), model=meta.get('reported_model'), effort=meta.get('reported_reasoning_effort'),
    ), ensure_ascii=False, indent=1))


def start_run(a, *, prepare=None):
    from task_engines import EngineError, choose, require, root as engine_root
    from task_lifecycle import check_name, plan_start, task_lock
    from task_policy import load as load_policy
    from task_verify import plan

    try:
        verify_plan = plan(a.verify_cmd, a.verify_timeout)
    except ValueError as error:
        sys.exit(f'codex-task: --verify-cmd: {error}')
    policy = load_policy()
    bound = a.role == 'review' and policy['review_model']   # the house names the reviewer
    engine, model = choose(
        a.engine,
        a.model or (bound if bound and a.engine in (None, 'codex') else None),
        policy['default_model'] or DEFAULT_MODEL,
    )
    effort = (a.effort or DEFAULT_EFFORT) if engine == 'codex' else a.effort
    if engine == 'codex' and policy['effort'] and effort != policy['effort']:  # checked first, before anything is read or started
        sys.exit(f"codex-task: 推理强度一律用 {policy['effort']}（策略文件），不接受 --effort {effort}")
    if engine in ('gemini', 'claude'):
        for flag, given in (('--fork', a.fork), ('--add-dir', a.add_dir), ('--allow-concurrent', a.allow_concurrent)):
            if given:
                raise EngineError('UNSUPPORTED', f'{engine.capitalize()} runs are read-only and cannot fork: {flag} is '
                                  'refused (see `codex-task engines`)')
    if engine == 'claude' and a.role != 'review':
        raise EngineError('UNSUPPORTED', 'the Claude engine runs read-only reviews only: pass --role review --readonly '
                          '(see `codex-task engines`)')
    if engine == 'gemini-app':
        if a.role == 'review':
            raise EngineError('UNSUPPORTED', 'Gemini App cannot attest to reviews; hint: use --role work for analysis '
                              'or use a Codex or Claude review')
        if a.fork:
            raise EngineError('UNSUPPORTED', 'Gemini App cannot fork; hint: start with --new and include the needed context')
        if a.effort:
            raise EngineError('UNSUPPORTED', 'Gemini App has no --effort setting; hint: choose an App model with --model')
        if (a.readonly or a.deep_research) and a.add_dir:
            raise EngineError('UNSUPPORTED', 'a read-only Gemini App run cannot use --add-dir; hint: drop --add-dir')
    elif a.deep_research:
        raise EngineError('UNSUPPORTED', '--deep-research requires Gemini App; hint: use --engine gemini-app')
    binary = require(engine, CODEX, RUNS)
    if engine == 'codex' and policy['max_concurrent']:
        # The limit is for local build and test load: read-only Gemini runs neither count nor are limited.
        from task_lifecycle import run_active
        active = []
        for path in RUNS.glob('*/meta.json'):
            try:
                if run_active(path.parent, load(path)):
                    active.append(path.parent.name)
            except (OSError, ValueError):
                continue
        if len(active) >= policy['max_concurrent']:
            sys.exit(f"codex-task: 已有 {len(active)} 个任务在运行，达到上限 {policy['max_concurrent']}（策略 max_concurrent）："
                     f"{', '.join(sorted(active))}。等其中一个结束，或用 send 继续已有任务。")
    cwd = str(Path(a.cwd).resolve())
    prompt = Path(a.prompt_file).read_bytes().decode('utf-8')
    if not prompt.strip():
        sys.exit('empty prompt')
    name = check_name(a.task)
    readonly = a.readonly or a.deep_research or engine in ('gemini', 'claude')
    if a.role == 'review' and not readonly:
        sys.exit('codex-task: --role review requires --readonly')
    if bound and (engine, model) != ('codex', bound):
        # The reviewer is fixed by the house: a review by another engine or model is not the review asked for. An
        # independent design is not a review: it runs with --readonly and without --role review.
        sys.exit(f"codex-task: 审查一律用 Codex 的 {bound}（策略 review_model），不接受 {engine} 的 {model or '默认模型'}；"
                 '去掉 --engine 和 --model、保留 --readonly 即可。独立方案不是审查：用 --readonly，不加 --role review')
    if engine == 'codex' and a.role != 'review' and policy['design_model'] and policy['design_model'] in model:
        # An independent design sees only the user's words and background, never the caller's draft.
        found = [w for w in policy['draft_markers'] if w in prompt]
        if found:
            sys.exit(f"codex-task: {policy['design_model']} 的方案任务单只放用户原话和必要背景，不放草稿或倾向；"
                     f'任务单里出现了：{"、".join(found)}')
    writable = []
    for extra in a.add_dir or []:
        # Only the task's own directory under the policy's ops_root: everything else there may be live.
        root = policy['ops_root'] and Path(policy['ops_root']).expanduser().resolve()
        want = Path(extra).expanduser().resolve()
        if engine != 'gemini-app' and policy['sandbox'] != 'workspace-write':
            sys.exit('codex-task: --add-dir 只在策略 sandbox=workspace-write 时有意义（完全访问模式下 Codex 本来就能写任何地方）')
        if (root or engine != 'gemini-app') and (not root or want.parent != root or want.name != a.task):
            sys.exit(f"codex-task: --add-dir 只能是 <ops_root>/{a.task}（ops_root={policy['ops_root']}），"
                     f'不接受 {extra}')
        if not want.is_dir():
            if root:
                want.mkdir(exist_ok=True)
            else:
                sys.exit(f'codex-task: --add-dir must be an existing directory: {extra}')
        writable.append(str(want))
    if a.confirm and a.role != 'review':
        sys.exit('codex-task: --confirm requires --role review')
    if a.role == 'review':
        required = list(policy['review_phrases']) + ([policy['confirm_phrase']] if a.confirm and policy['confirm_phrase'] else [])
        missing = [p for p in required if p not in prompt]
        if missing:
            sys.exit('codex-task: review brief must contain: ' + ' / '.join(missing) +
                     ' (start from `codex-task template --review`)')
    fork = None
    if a.fork:
        from task_lifecycle import fork_source
        if not a.new or a.role != 'work':
            sys.exit('codex-task: --fork 只用于新建工作任务（加 --new；审查每轮都要全新会话，不能分叉）')
        if policy['design_model'] and policy['design_model'] in model:
            sys.exit(f"codex-task: {policy['design_model']} 的独立方案要从全新会话开始，不能分叉已有会话")
        fork = fork_source(RUNS, a.fork)
    runs = engine_root(RUNS, engine)
    gemini = dict(location=lambda sid: 'active', share=lambda run, meta: None) if engine != 'codex' else {}
    with task_lock(runs, name):
        resume, parent, prefix = plan_start(runs, name, a.role, a.new, a.confirm, policy['review_rounds'], **gemini)
        return launch(cwd, prefix + prompt, resume, model, effort, parent, a.label or name, readonly,
                      a.allow_concurrent, prepare=prepare, task=name, role=a.role, confirm=a.confirm,
                      writable=writable, fork=fork, engine=engine, binary=binary, required_model=bound or None,
                      deep_research=a.deep_research, browser=a.browser, verify_plan=verify_plan)


def sandbox_settings(policy, writable, engine='codex'):
    if policy['sandbox'] not in ('danger-full-access', 'workspace-write'):
        sys.exit(f"codex-task: 策略 sandbox 只能是 danger-full-access 或 workspace-write，不是 {policy['sandbox']}")
    deny = [str(Path(x).expanduser()) for x in policy['deny_read']
            if engine == 'gemini-app' or policy['sandbox'] == 'workspace-write']
    return dict(sandbox=policy['sandbox'], network_access=bool(policy['network_access']),
                writable_roots=list(writable), deny_read=deny)


def codex_has_mcp_server(name, env=None):
    """Return True only when Codex config.toml actually defines [mcp_servers.<name>].

    codex-cli 0.172+ rejects `-c mcp_servers.<name>.enabled=false` with
    `invalid transport in mcp_servers.<name>` when that table is absent from config.toml.
    """
    env = os.environ if env is None else env
    codex_home = Path(env.get('CODEX_HOME') or (Path.home() / '.codex')).expanduser()
    cfg = codex_home / 'config.toml'
    if not cfg.is_file():
        return False
    try:
        raw = cfg.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return False
    try:
        import tomllib
        data = tomllib.loads(raw)
        servers = data.get('mcp_servers')
        return isinstance(servers, dict) and name in servers
    except Exception:
        import re
        pat = rf'^\s*\[mcp_servers\.(?:{re.escape(name)}|["\']{re.escape(name)}["\'])(?:\.|\s*\])'
        return bool(re.search(pat, raw, re.M))


def launch(cwd, prompt, resume, model, effort, parent, label, readonly, allow_concurrent=False, *, prepare=None,
           task=None, role=None, confirm=False, writable=(), fork=None, engine='codex', binary=None, required_model=None,
           deep_research=False, browser='none', verify_plan=None):
    import hashlib
    import subprocess
    import uuid
    from datetime import datetime
    from task_resources import launch_worker, ServiceState
    from task_audit import GitError, repo_root, trusted_git
    from task_completion import notification_fields, start_sender
    from task_engines import EngineError, root as engine_root
    from task_policy import load as load_policy
    from task_results import publish_failure
    from task_verify import bind_plan, plan

    policy = load_policy()
    cwd = str(Path(cwd).resolve())
    git_meta = dict(engine=engine, writable_roots=list(writable))
    try:
        git_meta['audit_git'] = trusted_git(cwd, git_meta)
        root = repo_root(cwd, git_meta)
    except GitError as error:
        raise EngineError('GIT_ERROR', str(error), 3) from error

    run = engine_root(RUNS, engine) / (datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:8])
    run.mkdir(parents=True, mode=0o700)
    (run / 'prompt.md').write_bytes(prompt.encode('utf-8'))
    meta = dict(run=str(run), run_id=run.name, cwd=cwd, audit_git=git_meta['audit_git'], model=model, effort=effort,
                resumed_from=resume, forked_from=fork,
                parent_run=parent, label=label, readonly=readonly, allow_concurrent=allow_concurrent,
                task=task, role=role, confirm=confirm, repo_key=root or cwd, admitted=False, prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                started_at=datetime.now().isoformat(timespec='seconds'),
                started_unix=time.time(), git=bool(root), browser=browser, status='starting',
                verify_plan_file='verify_plan.json', verify_plan=verify_plan if verify_plan is not None else plan())
    meta.update(notification_fields(policy, os.environ))
    if engine == 'codex':
        cmd = [binary or CODEX, 'app-server', '--listen', 'stdio://',
               '-c', 'plugins.unified-computer-use@openai-bundled.enabled=false',
               '-c', 'plugins.browser@openai-bundled.enabled=false',
               '-c', 'plugins.chrome@openai-bundled.enabled=false',
               '-c', 'plugins.computer-use@openai-bundled.enabled=false']
        if codex_has_mcp_server('node_repl'):
            cmd.extend(['-c', 'mcp_servers.node_repl.enabled=false'])
        if browser == 'chrome':
            cmd.extend(['-c', 'mcp_servers.playwright-extension.enabled=true'])
        meta.update(cmd=cmd, **sandbox_settings(policy, writable))
    elif engine == 'claude':
        from task_claude import PERMISSION_MODE, TOOLS
        meta.update(engine=engine, cmd=[binary], sandbox=f"tools={','.join(TOOLS)};permission={PERMISSION_MODE};new-session")
    elif engine == 'gemini-app':
        from task_gemini_app import SANDBOX
        meta.update(sandbox_settings(policy, writable, engine))
        meta.update(engine=engine, cmd=[binary], sandbox='App research' if deep_research else SANDBOX,
                    deep_research=deep_research)
    else:
        meta.update(engine=engine, cmd=[binary], sandbox='plan+sandbox+snapshot')
    if readonly:
        meta.update(readonly_audit_version=2, readonly_verdict='只读未证实', readonly_violation=None)
    if required_model:
        meta['required_model'] = required_model  # the worker refuses a session the server runs on another model
    bind_plan(run, meta)
    save(run / 'meta.json', meta)
    log = run / 'codex.log'
    log.touch()
    service = ServiceState()
    try:
        if prepare:
            prepare(run, from_start=True)
        proc = launch_worker(run, meta, Path(__file__).resolve())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        with locked(run):
            meta = load(run / 'meta.json')
            if not (run / 'exit_code').exists():
                publish_failure(run, meta, str(error))
        start_sender(run)
        proc = None
    echo_deadline = None
    coverage_reported = False
    while True:
        meta = load(run / 'meta.json')
        if readonly and not coverage_reported and 'ignored_snapshot' in meta:
            coverage = meta['ignored_snapshot']['before']
            if coverage['status'] == 'degraded':
                print(f"只读启动预检 {run.name}：忽略文件快照已降级，{coverage['reason']}，"
                      "忽略文件覆盖范围为空。", file=sys.stderr, flush=True)
            coverage_reported = True
        if meta.get('started') and not meta.get('prompt_mismatch'):
            if echo_deadline is None:
                echo_deadline = time.monotonic() + 120
            if (not meta.get('input_observed') and not (run / 'exit_code').exists()
                    and time.monotonic() < echo_deadline):
                time.sleep(.05)
                continue
            mask = meta.get('resources', {}).get('path_mask', {})
            if mask.get('status') == 'degraded':
                print('敏感路径屏蔽已降级，详见 report 的 resources。', file=sys.stderr, flush=True)
            if meta.get('stale_writers'):
                print('ignored dead writers: ' + ', '.join(meta['stale_writers']), file=sys.stderr)
            print(json.dumps(dict(run=str(run), started=True, session_id=meta['session_id'],
                                  model=meta['reported_model'], effort=meta['reported_reasoning_effort'],
                                  sandbox=meta['reported_sandbox'], parent_run=parent, label=label,
                                  readonly=readonly, browser=browser, prompt_sha256=meta['prompt_sha256'],
                                  first_user_message_sha256=meta.get('first_user_message_sha256'))), flush=True)
            return run
        if (run / 'exit_code').exists() or (proc.poll() is not None if proc else service.gone(meta)):
            meta = run_meta(run)
            with log.open('rb') as f:
                f.seek(max(0, log.stat().st_size - 2000))
                print(json.dumps(dict(run=str(run), started=False, reason=meta.get('reason'), browser=browser,
                                      prompt_sha256=meta.get('prompt_sha256'),
                                      first_user_message_sha256=meta.get('first_user_message_sha256'),
                                      stale_writers=meta.get('stale_writers', []), log_tail=f.read().decode(errors='replace'))), flush=True)
            raise LaunchFailed(meta)
        time.sleep(0.08)


def run_meta(run):
    return recover_run(run, load(run / 'meta.json'))


def status(run, meta):
    # Before 'rejected' existed, only this admission failure identified a lock refusal.
    if (meta.get('admitted') is False and meta.get('status') == 'failed'
            and str(meta.get('reason')).startswith('workspace writer already active: ')):
        return 'rejected'
    if 'status' in meta:
        return meta['status']
    if (run / 'exit_code').exists():
        return 'done' if (run / 'exit_code').read_text().strip() == '0' else 'failed'
    return 'running'


def elapsed(meta):
    return round(meta.get('ended_unix', time.time()) - meta['started_unix'], 1)


def inherited_verify_plan(run, meta):
    from task_engines import managed_run
    from task_verify import bound_plan

    if 'verify_plan' in meta and not managed_run(run, meta, RUNS):
        sys.exit('codex-task: cannot inherit a verification plan from an unmanaged run')
    try:
        return bound_plan(run, meta)
    except (OSError, ValueError, RecursionError) as error:
        sys.exit(f'codex-task: invalid parent verification plan: {error}')


def control(a, *, prepare=None):
    import uuid

    from task_engines import CAPABILITIES, EngineError, engine_of, managed_run, root
    from task_watch import worker_gone
    run = control_run(a.run, a.engine)
    meta = run_meta(run)
    engine = engine_of(meta)
    mode = a.cmd
    msg = None
    if a.cmd == 'send' and meta.get('role') == 'review':
        from task_policy import load as load_policy
        bound = load_policy()['review_model']
        if bound and (engine, meta.get('reported_model')) != ('codex', bound):
            sys.exit(f"codex-task: 这次审查用的不是 Codex 的 {bound}（策略 review_model），不能再给它发消息或续接；"
                     '按策略重新开一轮审查')
    if mode == 'send':
        if (a.message is None) == (a.message_file is None):
            sys.exit('provide either MESSAGE or --message-file')
        msg = Path(a.message_file).read_text() if a.message_file else a.message
        if not msg.strip():
            sys.exit('empty message')
        mode = a.mode
    with locked(run):
        meta = load(run / 'meta.json')
        if a.cmd == 'send':
            parent_plan = inherited_verify_plan(run, meta)
        if mode == 'stop' and not managed_run(run, meta, RUNS):
            sys.exit('codex-task: cannot stop an unmanaged run')
        if (mode == 'stop' and (run / 'closing').exists() and not (run / 'exit_code').exists()
                and not worker_gone(meta) and (meta.get('verify_plan') or {}).get('commands')):
            (run / 'verify.stop').touch()
            marker = run / 'verify_pgid.json'
            if marker.exists():
                from task_verify import cleanup_group
                try:
                    identity = load(marker)
                except (OSError, ValueError):
                    identity = None
                cleanup_group(identity)
            print(json.dumps(dict(run=str(run), mode='stop', accepted=True, delivery='verification')), flush=True)
            return run
        if (run / 'exit_code').exists() or (run / 'closing').exists() or worker_gone(meta):
            path = None
        else:
            if 'status' not in meta:
                sys.exit('this active legacy run has no control channel')
            if mode in ('send', 'queue', 'replace') and not CAPABILITIES[engine]['queue']:
                raise EngineError('UNSUPPORTED', f'a {engine} run takes no messages: each review round is a new session '
                                  '(start another round instead)')
            if mode == 'send' and not CAPABILITIES[engine]['steer']:
                raise EngineError('UNSUPPORTED', f'{engine} cannot take a message during a turn; hint: use --queue (after '
                                  'this turn) or --interrupt (end this turn and start one with this message)')
            if prepare:
                # Capture the tail (or prior cursor) before the worker can process this send.
                prepare(run, from_start=False)
            path = run / f'control-{time.monotonic_ns():020}-{uuid.uuid4().hex}.json'
            save(path, dict(mode=mode, message=msg))
    if path is None:
        run_meta(run)
        if a.cmd != 'send':
            if (run / 'verify_pgid.json').exists():
                sys.exit('verification process group is still active')
            sys.exit('run already finished')
        if not CAPABILITIES[engine]['queue']:
            raise EngineError('UNSUPPORTED', f'a {engine} run cannot be continued: each review round is a new session '
                              '(start another round instead)')
        deadline = time.monotonic() + 630 + (parent_plan['total_timeout_s'] if parent_plan.get('commands') else 0)
        while not (run / 'exit_code').exists():
            run_meta(run)
            if (run / 'exit_code').exists():
                break
            if time.monotonic() >= deadline:
                sys.exit(f'run did not finish closing: {run}')
            time.sleep(.1)
        meta = load(run / 'meta.json')
        parent_plan = inherited_verify_plan(run, meta)
        if not meta.get('session_id'):
            sys.exit('run has no session id')
        from task_policy import load as load_policy
        policy = load_policy()
        bound = None
        if meta.get('role') == 'review':
            bound = policy['review_model']
            if bound and (engine, meta.get('reported_model')) != ('codex', bound):
                sys.exit(f"codex-task: 这次审查最后跑的不是 Codex 的 {bound}（策略 review_model），不能续接；按策略重新开一轮审查")
        from task_engines import require
        from task_lifecycle import plan_send, task_lock
        same = dict(prepare=prepare, writable=meta.get('writable_roots', ()), engine=engine,
                    binary=require(engine, CODEX, RUNS), deep_research=meta.get('deep_research', False),
                    browser=meta.get('browser', 'none'),
                    verify_plan=dict(parent_plan, source_run=run.name))
        if engine == 'gemini-app':
            same['allow_concurrent'] = meta.get('allow_concurrent', False)
        if not meta.get('task'):
            return launch(meta['cwd'], msg, meta['session_id'], meta['model'], meta['effort'], run.name,
                          meta.get('label'), meta.get('readonly', False), **same)
        runs = root(RUNS, engine)
        with task_lock(runs, meta['task']):
            if engine == 'gemini-app':
                from task_lifecycle import task_dir
                if (task_dir(runs) / f"{meta['task']}.closed").exists():
                    sys.exit(f"task {meta['task']} is closed; use start --engine gemini-app --task {meta['task']} to reopen")
            confirm = plan_send(runs, meta, location=(lambda sid: 'active') if engine != 'codex' else None,
                                max_rounds=policy['review_rounds'])
            return launch(meta['cwd'], msg, meta['session_id'], meta['model'], meta['effort'], run.name,
                          meta.get('label'), meta.get('readonly', False), task=meta['task'], role=meta.get('role'),
                          confirm=confirm, required_model=bound or None, **same)
    ack = run / ('ack-' + path.name)
    deadline = time.monotonic() + 120
    while not ack.exists():
        if time.monotonic() >= deadline:
            sys.exit(f'control receipt timed out; check {ack} before retrying')
        if (run / 'exit_code').exists() and not ack.exists():
            sys.exit(f"control failed: {load(run / 'meta.json').get('reason')}")
        if worker_gone(meta) and not ack.exists():
            run_meta(run)
            sys.exit('control failed: worker disappeared before acknowledging the request')
        time.sleep(.05)
    result = load(ack)
    if 'error' in result:
        sys.exit(result['error'])
    print(json.dumps(dict(run=str(run), **result)), flush=True)
    return run


def progress(a):
    from task_audit import changed_paths, snapshot, records, PROGRESS_SKIP
    from task_watch import last_activity

    run = run_dir(a.run)
    meta = run_meta(run)
    commands, files = {}, set()
    message, plan, usage = '', [], None
    events = run / 'events.jsonl'
    for obj in records(events, PROGRESS_SKIP):
        p = obj.get('params', {})
        if p.get('threadId') != meta.get('session_id'):
            continue
        method = obj.get('method')
        item = p.get('item', {})
        if method == 'turn/started':
            message, plan = '', []
        if method in ('item/started', 'item/completed'):
            kind = item['type']
            if kind == 'commandExecution':
                commands[item['id']] = dict(command=item['command'], exit_code=item.get('exitCode'))
            elif kind == 'fileChange':
                files.update(c['path'] for c in item['changes'])
            elif kind == 'agentMessage':
                message = item.get('text', '')[-800:]
        elif method == 'item/agentMessage/delta':
            message = (message + p['delta'])[-800:]
        elif method == 'item/agentMessage/snapshot':
            message = p['text'][-800:]
        elif method == 'turn/plan/updated':
            plan = p['plan']
        elif method == 'thread/tokenUsage/updated':
            usage = p['tokenUsage']
    changes = []
    if (run / 'before.json').exists():
        after = load(run / 'after.json') if (run / 'exit_code').exists() and (run / 'after.json').exists() else snapshot(meta, RUNS, timeout=None)
        changes = changed_paths(load(run / 'before.json'), after)
    event_type, event_time = last_activity(run, meta)
    print(json.dumps(dict(status=status(run, meta), elapsed_seconds=elapsed(meta),
                          last_event_type=event_type, last_event_unix=event_time,
                          seconds_since_last_event=round(max(0, time.time() - event_time), 1) if event_time else None,
                          session_id=meta.get('session_id'),
                          commands=list(commands.values())[-a.last:] if a.last > 0 else [],
                          event_files=sorted(files), workspace_changes=changes,
                          agent_message=message, plan=plan, token_usage=usage), ensure_ascii=False, indent=1))


def wait(a):
    run = run_dir(a.run)
    deadline = time.monotonic() + a.timeout
    while time.monotonic() < deadline:
        run_meta(run)
        if (run / 'exit_code').exists():
            break
        time.sleep(min(.25, max(0, deadline - time.monotonic())))
    meta = run_meta(run)
    code_path = run / 'exit_code'
    try:
        code = int(code_path.read_text().strip() or -1)
    except FileNotFoundError:
        code = None
    else:
        # The terminal metadata was committed before exit_code.
        meta = load(run / 'meta.json')
    log = run / 'codex.log'
    print(json.dumps(dict(run=str(run), done=code is not None, exit_code=code,
                          elapsed_minutes=round(elapsed(meta) / 60, 1),
                          progress=f"{status(run, meta)} | {elapsed(meta)}s | {meta.get('session_id', '-')}",
                          log_bytes=log.stat().st_size if log.exists() else 0,
                          **({k: meta.get(k) for k in ('reason', 'app_stop')} if meta.get('engine') == 'gemini-app'
                             else {})), indent=1))


def continuations(run):
    for path in sorted(run.parent.glob('*/meta.json')):
        if path.parent == run:
            continue
        try:
            parent = load(path).get('parent_run')
        except (OSError, ValueError):
            continue
        if parent == run.name:
            yield path.parent.name


def report(a):
    from task_audit import audit_data, apply_agent_verdict, changed_paths, git_bytes

    run = run_dir(a.run)
    meta = run_meta(run)
    data, before, after = audit_data(run, meta, RUNS)
    with locked(run):
        meta = load(run / 'meta.json')
        try:
            code = (run / 'exit_code').read_text().strip()
        except FileNotFoundError:
            code = None
        done = code is not None
        run_status = status(run, meta) if 'status' in meta else (
            'running' if not done else 'done' if code == '0' else 'failed')
    apply_agent_verdict(data, meta)
    if meta.get('ended_unix') or not done:
        data['elapsed_seconds'] = elapsed(meta) if 'started_unix' in meta else None
    elif meta.get('started_unix'):
        data['elapsed_seconds'] = round((run / 'exit_code').stat().st_mtime - meta['started_unix'], 1)
    if a.cmd == 'report' and not done and meta.get('resources'):
        from task_resources import usage
        meta['resources']['usage'] = usage(meta['resources'])
    if a.cmd == 'report' and not a.full:
        from task_report import summary
        output = summary(data, meta, before, after, run_status, code, continuations(run), run)
        sys.stdout.buffer.write(output.encode('utf-8'))
        return
    if meta.get('readonly'):
        print('!!! ' + data['readonly_verdict'] if data['readonly_violation'] else data['readonly_verdict'])
        meta.update(readonly_verdict=data['readonly_verdict'], readonly_violation=data['readonly_violation'])
    print('== audit')
    print(json.dumps(data, ensure_ascii=False, indent=1))
    if a.cmd == 'audit':
        return
    details = {k: meta.get(k) for k in (
        'run', 'cwd', 'session_id', 'reported_model', 'reported_reasoning_effort', 'reported_sandbox',
        'resumed_from', 'forked_from', 'parent_run', 'started_at', 'reason', 'label', 'readonly', 'readonly_verdict',
        'readonly_violation', 'prompt_sha256', 'first_user_message_sha256', 'engine_outcome')}
    if meta.get('engine') == 'gemini-app':
        details.update(app_conversation_id=meta.get('app_conversation_id'), deep_research=meta.get('deep_research'),
                       app_stop=meta.get('app_stop'))
    print('== run')
    print(json.dumps(dict(details, status=run_status), ensure_ascii=False, indent=1))
    if 'resources' in meta:
        print('== resources'); print(json.dumps(meta['resources'], ensure_ascii=False, indent=1))
    for child in continuations(run):
        print('continued by:', child)
    print('done:', done, 'exit_code:', code)
    from task_report import verification_lines
    print('\n'.join(verification_lines(run, full=True)))
    from task_engines import engine_of
    print(f'\n== {engine_of(meta)} final message')
    result = run / 'result.md'
    print(result.read_bytes().decode('utf-8', errors='replace') if result.exists() else '(no result.md)')
    if before and after:
        changed = changed_paths(before, after)
        print('\n== working-tree changes since the run started')
        print('HEAD before', before['head'][:12], 'after', after['head'][:12],
              '(moved!)' if before['head'] != after['head'] else '(unchanged)')
        for p in changed:
            b, f = before['files'].get(p), after['files'].get(p)
            note = 'new' if b is None else 'reverted/removed' if f is None else 'content changed'
            print(f'  {(f or b)["status"]} {p}  [{note}]')
        if not changed:
            print('  (none)')
        tracked = [p for p in changed if after['files'].get(p, {}).get('status', '??') != '??']
        if meta.get('git') and tracked and Path(meta['cwd']).is_dir():
            print('\n== current diff stat (tracked files above)')
            options = ('--no-ext-diff', '--no-textconv') if meta.get('engine') == 'gemini-app' else ()
            print(os.fsdecode(git_bytes(meta.get('repo_key') or meta['cwd'], 'diff', *options, '--stat',
                                        '--', *tracked, check=False, timeout=None, meta=meta)))
    print('\nlog:', run / 'codex.log')


def discover_runs(include_rejected=False, engine='codex'):
    from task_engines import roots
    paths = (p for r in roots(RUNS, engine) for p in r.glob('*/meta.json'))
    for path in sorted(paths, key=lambda p: p.parent.name, reverse=True):
        try:
            meta = run_meta(path.parent)
        except (OSError, ValueError):
            continue
        # Admission is still undecided until the worker publishes its result.
        if meta.get('admitted') is False and meta.get('status') == 'starting':
            continue
        run = path.parent
        if include_rejected or status(run, meta) != 'rejected':
            yield run, meta


def list_runs(a):
    from task_engines import engine_of
    for run, meta in reversed(list(islice(discover_runs(a.include_rejected, a.engine), 15))):
        done = (run / 'exit_code').exists()
        print(run.name, meta.get('session_id', '-'), meta.get('reported_model', meta.get('model')),
              status(run, meta), (run / 'exit_code').read_text().strip() if done else '',
              'readonly' if meta.get('readonly') else 'write', 'task=' + (meta.get('task') or '-'),
              'label=' + (meta.get('label') or '-'),
              'parent=' + meta['parent_run'] if meta.get('parent_run') else '',
              *(['engine=' + engine_of(meta)] if a.engine != 'codex' else []))


def find_runs(a):
    if a.running:
        from task_watch import worker_gone

    cwd = str(Path(a.cwd).resolve()) if a.cwd else None
    matches = []
    for run, meta in discover_runs(engine=a.engine):
        if meta.get('label') != a.label or (cwd and meta.get('cwd') != cwd):
            continue
        if a.running and ((run / 'exit_code').exists() or worker_gone(meta) or meta.get('admitted') is False):
            continue
        matches.append((meta.get('started_unix', 0), run.name))
    for _, name in sorted(matches, reverse=True):
        print(name)


def tasks_command(a):
    from task_engines import ENGINES, root
    from task_lifecycle import task_table
    for engine in (ENGINES if a.engine == 'all' else (a.engine,)):
        location = (lambda sid: 'active') if engine != 'codex' else None
        for name, r in task_table(root(RUNS, engine), location=location):
            print(name, r['state'], f"runs={r['runs']}", f"sessions={r['active_sessions']}+{r['archived_sessions']}archived",
                  time.strftime('%m-%d %H:%M', time.localtime(r['last'])),
                  *(['engine=' + engine] if a.engine != 'codex' else []))


def close_command(a):
    from task_engines import root
    from task_lifecycle import TaskError, check_name, close, run_active, runs_of, task_dir, task_lock
    if a.engine != 'codex':
        # Nothing to archive: the CLI keeps its own conversations. The task just stops being continued.
        runs = root(RUNS, a.engine)
        name = check_name(a.task)
        with task_lock(runs, name):
            history = runs_of(runs, name)
            if not history:
                raise TaskError(f'unknown task {name}')
            busy = [r.name for r, m in history if run_active(r, m)]
            if busy:
                raise TaskError(f'task {name} still has running runs: {", ".join(busy)}; stop or wait first')
            save(task_dir(runs) / f'{name}.closed', dict(closed_unix=time.time()))
    else:
        for line in close(RUNS, CODEX, check_name(a.task)):
            print(json.dumps(line, ensure_ascii=False))
    print(f'closed {a.task}')


def sweep_command(a):
    from task_engines import root
    from task_results import sweep_runs

    runs = root(RUNS, a.engine)
    for line in sweep_runs(runs, a.apply):
        print(json.dumps(line, ensure_ascii=False))
    if a.engine == 'claude':
        return
    if a.engine == 'gemini-app':
        from task_gemini_app import sweep
        lines = list(sweep(runs, a.apply, a.limit))
        for line in lines:
            print(json.dumps(line, ensure_ascii=False))
        print(f"{'applied' if a.apply else 'dry run'}: {len(lines)} leftover temporary directory/directories")
        return
    if a.engine == 'gemini':
        from task_gemini import sweep_snapshots
        lines = sweep_snapshots(a.apply)
        for line in lines:
            print(json.dumps(line, ensure_ascii=False))
        print(f"{'applied' if a.apply else 'dry run'}: {len(lines)} leftover snapshot(s)")
        return
    from task_lifecycle import sweep
    lines = sweep(RUNS, CODEX, a.apply, limit=a.limit)
    for line in lines:
        print(json.dumps(line, ensure_ascii=False))
    print(f"{'applied' if a.apply else 'dry run'}: {len(lines)} session(s)")
    if any(l['result'].startswith('failed') for l in lines):
        sys.exit(1)


def template(a):
    from task_policy import load as load_policy
    custom = load_policy()['task_template']
    if custom and not getattr(a, 'review', False):
        print(Path(custom).expanduser().read_text(), end='')
        return
    name = 'review.md' if getattr(a, 'review', False) else 'task.md'
    print((Path(__file__).resolve().parent / 'templates' / name).read_text(), end='')


def positive_minutes(value):
    minutes = float(value)
    if not math.isfinite(minutes) or minutes <= 0:
        raise argparse.ArgumentTypeError('must be a positive finite number')
    return minutes


def watch_command(args):
    from task_watch import watch

    run = RUNS / Path(args.run).expanduser()
    sys.exit(watch(run, from_start=args.from_start, commands=args.commands, stall_minutes=args.stall_minutes,
                   follow_children=args.follow_children, max_chars=args.max_chars, cursor=args.cursor))


def positive_int(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return n


def add_engine_filter(parser, default='codex'):
    from task_engines import ENGINES
    parser.add_argument('--engine', choices=(*ENGINES, 'all'), default=default,
                        help=f'which engine\'s runs (default {default})')


def engines_command(_):
    from task_engines import describe
    print(json.dumps(describe(CODEX, RUNS, DEFAULT_MODEL), indent=1))


def gemini_app_command(a):
    from gemini_app_bridge import admin
    if a.bridge_action == 'install' and not a.print_only and os.environ.get('CODEX_TASK_WORKER'):
        sys.exit('codex-task: run gemini-app install outside a codex-task worker')
    admin(a, RUNS)


def add_watch_options(parser):
    from task_cursor import cursor_name
    parser.add_argument('--watch', action='store_true', help='print the receipt, then stream milestones through completion')
    parser.add_argument('--cursor', type=cursor_name, help='name the resumable --watch stream')


def main(argv=None):
    from task_engines import ENGINES
    argv = sys.argv[1:] if argv is None else argv
    # Monitors redirect stdout. argparse otherwise imports shutil (and its
    # archive codecs) to discover the fallback width on every short query.
    from functools import partial
    width = 78 if not os.environ.get('COLUMNS') and not sys.stdout.isatty() else None
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=partial(
        argparse.RawDescriptionHelpFormatter, width=width))
    parser = partial(argparse.ArgumentParser, formatter_class=partial(argparse.HelpFormatter, width=width))
    sub = ap.add_subparsers(dest='cmd', required=True, parser_class=parser)
    # Only build the selected parser on the hot query path. Global help and
    # unknown commands retain the complete command list.
    commands = ('start', 'find', 'template', 'audit', 'wait', 'watch', 'report', 'list', 'progress', 'send', 'stop',
                'interrupt', 'tasks', 'close', 'sweep', 'engines', 'attest', 'gemini-app')
    selected = argv[0] if argv and argv[0] in commands else None
    if selected is None or selected == 'start':
        from task_verify import DEFAULT_TIMEOUT

        s = sub.add_parser('start', help='start a detached task from a prompt file')
        s.add_argument('--cwd', required=True)
        s.add_argument('--prompt-file', required=True)
        s.add_argument('--task', required=True,
                       help='task name; work runs of a task reuse one session (new session with a handoff when it is archived or over the context limit)')
        s.add_argument('--new', action='store_true', help='create the task; required the first time, refused if it exists')
        s.add_argument('--fork', metavar='TASK_OR_SESSION',
                       help='with --new: start the task on a copy of another task\'s session (or of a session id); '
                            'the source session is left as it is')
        s.add_argument('--role', choices=('work', 'review'), default='work',
                       help='review always gets a fresh session and is archived after it ends (needs --readonly)')
        s.add_argument('--engine', choices=ENGINES,
                       help='model backend (default codex; a --model named gemini-* or claude-* implies that engine); '
                            'gemini runs are read-only, claude runs are read-only reviews (--role review), each its '
                            'own task history')
        s.add_argument('--model', help=f'default: {DEFAULT_MODEL} on codex, the engine default on gemini and claude')
        s.add_argument('--effort', help=f'default: {DEFAULT_EFFORT} on codex; on gemini and claude only passed when given')
        s.add_argument('--browser', choices=('none', 'chrome'), default='none',
                       help='enable Playwright Chrome extension MCP for this background run (default: none)')
        s.add_argument('--label', help='searchable task label, inherited by send continuations')
        s.add_argument('--readonly', action='store_true', help='declare an audited read-only analysis')
        s.add_argument('--verify-cmd', action='append', default=[], metavar='COMMAND',
                       help='host check after successful engine completion (repeatable)')
        s.add_argument('--verify-timeout', type=positive_int, default=DEFAULT_TIMEOUT, metavar='SECONDS',
                       help='per-check timeout, in seconds (default: %(default)s)')
        s.add_argument('--add-dir', action='append', metavar='DIR',
                       help='with policy sandbox=workspace-write: also writable, only <ops_root>/<task name>')
        s.add_argument('--confirm', action='store_true',
                       help='the one extra review round, only for fixes made after the second round')
        s.add_argument('--allow-concurrent', action='store_true', help='explicitly bypass workspace writer exclusion')
        s.add_argument('--deep-research', action='store_true', help='run Gemini App Deep Research')
        add_watch_options(s)
        s.set_defaults(func=request_with_watch, request=start_run)
    if selected is None or selected == 'find':
        f = sub.add_parser('find', help='list matching run names, newest first')
        f.add_argument('--label', required=True)
        f.add_argument('--cwd', help='match this exact working directory')
        f.add_argument('--running', action='store_true', help='only include active runs')
        add_engine_filter(f)
        f.set_defaults(func=find_runs)
    if selected is None or selected == 'template':
        t = sub.add_parser('template', help='print the task or review template')
        t.add_argument('--review', action='store_true', help='print the review brief template')
        t.set_defaults(func=template)
    if selected is None or selected == 'audit':
        audit = sub.add_parser('audit', help='show external actions, Git state and read-only violations')
        audit.add_argument('run')
        audit.set_defaults(func=report)
    if selected is None or selected == 'wait':
        w = sub.add_parser('wait', help='wait for completion or timeout and print JSON'); w.add_argument('run'); w.add_argument('--timeout', type=int, default=540); w.set_defaults(func=wait)
    if selected is None or selected == 'watch':
        p = sub.add_parser('watch', help='stream milestones until the run ends',
                           description='Print one flushed HH:MM milestone per line, starting at the current end.',
                           epilog='The end line reports the run outcome. watch returns 0 for a recorded exit '
                                  'and nonzero when it cannot verify the result.')
        p.add_argument('run', metavar='RUN', help='run name or absolute directory')
        p.add_argument('--max-chars', type=positive_int, default=400, metavar='N',
                       help='limit event content to N characters; retain required fields (default: 400)')
        from task_cursor import cursor_name
        origin = p.add_mutually_exclusive_group()
        origin.add_argument('--cursor', type=cursor_name, help='resume this named watch position; first attachment starts at current end')
        origin.add_argument('--from-start', action='store_true', help='also replay earlier milestones and receipts')
        p.add_argument('--commands', action='store_true', help='include failed commands and commands over 60 seconds')
        p.add_argument('--follow-children', action='store_true',
                       help='at each end, allow 2 seconds to find a linked child; replay the newest child from its start')
        p.add_argument('--stall-minutes', type=positive_minutes, default=10,
                       help='warn after each N minutes without events (default: 10)')
        p.set_defaults(func=watch_command)
    if selected is None or selected == 'report':
        r = sub.add_parser('report', help='show the audit summary and final answer')
        r.add_argument('run')
        r.add_argument('--full', action='store_true', help='include complete audit JSON and run details')
        r.set_defaults(func=report)
    if selected is None or selected == 'list':
        lister = sub.add_parser('list', help='list the last 15 runs')
        lister.add_argument('--include-rejected', action='store_true', help='also show workspace lock refusals')
        add_engine_filter(lister)
        lister.set_defaults(func=list_runs)
    if selected is None or selected == 'progress':
        p = sub.add_parser('progress', help='show recent commands, changes, messages, plan and usage')
        p.add_argument('run')
        p.add_argument('-n', '--last', type=int, default=5, help='number of recent commands')
        p.set_defaults(func=progress)
    if selected is None or selected == 'send':
        p = sub.add_parser('send', help='steer the active turn or resume a completed run')
        p.add_argument('run', metavar='RUN_OR_TASK')
        p.add_argument('message', nargs='?')
        p.add_argument('--message-file', '--prompt-file', help='read the message from a UTF-8 file')
        add_engine_filter(p, default='all')
        g = p.add_mutually_exclusive_group()
        g.add_argument('--queue', dest='mode', action='store_const', const='queue', help='start a turn after the current turn')
        g.add_argument('--interrupt', dest='mode', action='store_const', const='replace', help='interrupt then start a new turn')
        add_watch_options(p)
        p.set_defaults(func=request_with_watch, request=control, mode='send')
    if selected is None or selected in ('stop', 'interrupt'):
        for op, help_text in [('stop', 'interrupt, discard the queue and close'), ('interrupt', 'interrupt the current turn')]:
            p = sub.add_parser(op, help=help_text)
            p.add_argument('run', metavar='RUN_OR_TASK')
            add_engine_filter(p, default='all')
            p.set_defaults(func=control)
    if selected is None or selected == 'attest':
        p = sub.add_parser('attest', help='print the stable review record (JSON) a commit hook checks')
        p.add_argument('run')
        p.set_defaults(func=attest_command)
    if selected is None or selected == 'tasks':
        p = sub.add_parser('tasks', help='list tasks with their sessions and state')
        add_engine_filter(p)
        p.set_defaults(func=tasks_command)
    if selected is None or selected == 'close':
        p = sub.add_parser('close', help='mark a task finished and archive all its sessions')
        p.add_argument('task')
        p.add_argument('--engine', choices=ENGINES, default='codex', help='whose history of the task')
        p.set_defaults(func=close_command)
    if selected is None or selected == 'sweep':
        p = sub.add_parser('sweep', help='recover abandoned runs and archive eligible sessions (dry run unless --apply)')
        p.add_argument('--apply', action='store_true', help='recover and archive; without it only print what would happen')
        p.add_argument('--limit', type=int, help='stop after this many sessions (for a careful first pass)')
        p.add_argument('--engine', choices=ENGINES, default='codex',
                       help='gemini: remove leftover snapshots; gemini-app: remove leftover tool temp directories')
        p.set_defaults(func=sweep_command)
    if selected is None or selected == 'engines':
        sub.add_parser('engines', help='what each engine can do and whether its CLI is installed (JSON)').set_defaults(
            func=engines_command)
    if selected is None or selected == 'gemini-app':
        p = sub.add_parser('gemini-app', help='manage the Aqua bridge for Gemini App')
        app = p.add_subparsers(dest='bridge_action', required=True)
        install = app.add_parser('install', help='compile and bootstrap the LaunchAgent')
        install.add_argument('--print', dest='print_only', action='store_true', help='preview commands and plist')
        app.add_parser('check', help='check the bridge, Accessibility permission, and App readiness')
        app.add_parser('dump', help='dump the hidden App window accessibility tree')
        p.set_defaults(func=gemini_app_command)
    if os.environ.get('CODEX_TASK_WORKER') and a_cmd(argv) in WORKER_REFUSED:
        sys.exit('codex-task: 在 Codex 任务内部不能启动或操控任务（审查和后续轮次由 Claude 安排）。'
                 '把需要的审查或后续工作写进最终报告。')
    if argv[:1] == ['send']:
        a = sub.choices['send'].parse_intermixed_args(argv[1:])
        a.cmd = 'send'
    else:
        a = ap.parse_args(argv)
    from task_engines import EngineError
    try:
        a.func(a)
    except EngineError as error:
        print(error, file=sys.stderr)
        raise



if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '_worker':
        from task_server import worker
        worker(Path(sys.argv[2]), admit, finish_snapshot)
    else:
        main()
