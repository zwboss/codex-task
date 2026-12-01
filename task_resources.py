"""Launch workers under the user manager and record the kernel's view of their limits."""
import glob
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from task_io import load, locked, process_state, save


def setting(name, default, minimum, maximum):
    value = int(os.environ.get('CODEX_TASK_' + name, default))
    if not minimum <= value <= maximum:
        raise ValueError(f'CODEX_TASK_{name} must be in [{minimum}, {maximum}]')
    return value


# Build the worker environment from capabilities the runner uses. In particular,
# a user manager may have imported credentials from an earlier caller.
WORKER_ENV = frozenset("""
    PATH HOME USER LOGNAME SHELL LANG LANGUAGE TZ TERM TMPDIR TMP TEMP
    LC_ALL LC_ADDRESS LC_COLLATE LC_CTYPE LC_IDENTIFICATION LC_MEASUREMENT LC_MESSAGES
    LC_MONETARY LC_NAME LC_NUMERIC LC_PAPER LC_TELEPHONE LC_TIME
    XDG_RUNTIME_DIR XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME
    WSL_INTEROP WSL_DISTRO_NAME DISPLAY WAYLAND_DISPLAY
    DBUS_SESSION_BUS_ADDRESS SSH_AUTH_SOCK SSL_CERT_FILE SSL_CERT_DIR
    REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS
    CODEX_HOME CODEX_SQLITE_HOME OPENAI_API_KEY OPENAI_BASE_URL
    CODEX_TASK_RUNS CODEX_TASK_BINARY CODEX_TASK_POLICY CODEX_TASK_SLICE CODEX_TASK_CPU_PERCENT
    CODEX_TASK_MEMORY_MIB CODEX_TASK_NICE
    CODEX_TASK_SNAPSHOT_DIR CODEX_TASK_GEMINI_PREAMBLE CODEX_TASK_GEMINI_TIMEOUT
    CODEX_TASK_CLAUDE_TIMEOUT CODEX_TASK_IGNORED_SECONDS
    CODEX_TASK_GEMINI_APP_TIMEOUT CODEX_TASK_GEMINI_APP_RESEARCH_TIMEOUT CODEX_TASK_GEMINI_APP_STEPS
    CODEX_TASK_GEMINI_APP_COMMAND_TIMEOUT CODEX_TASK_GEMINI_APP_OUTPUT_BYTES
""".split())


GIT_GUARD = Path(__file__).resolve().parent / 'git-guard'


def worker_environment(source):
    proxies = {'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'}
    env = {key: value for key, value in source.items()
           if key in WORKER_ENV or key.lower() in proxies}
    # Codex's git goes through git-guard, which refuses commit/push in the protected trading repos.
    env['PATH'] = str(GIT_GUARD) + os.pathsep + env.get('PATH', os.defpath)
    # Marks the Codex worker: codex-task refuses to start or steer runs from inside one.
    env['CODEX_TASK_WORKER'] = '1'
    # The shims in git-guard/ read the policy from these (empty: they pass everything through).
    from task_policy import load as load_policy
    policy = load_policy()
    if env.get('CODEX_TASK_POLICY'):
        env['CODEX_TASK_POLICY'] = str(Path(env['CODEX_TASK_POLICY']).resolve())
    env['CODEX_TASK_PROTECTED_REPOS'] = ':'.join(os.path.expanduser(r) for r in policy['protected_repos'])
    env['CODEX_TASK_BLOCKED_SSH'] = ':'.join(policy['blocked_ssh_hosts'])
    env['CODEX_TASK_BLOCK_CLAUDE'] = '1' if policy['block_claude'] else ''
    if policy['deny_read']:
        # Secrets are hidden from this worker: an inherited agent would hand it the keys anyway.
        env.pop('SSH_AUTH_SOCK', None)
    return env


CGROUP_ROOT = Path('/sys/fs/cgroup')


def read_value(directory, name):
    try:
        return (directory / name).read_text().strip()
    except (FileNotFoundError, PermissionError):
        return None


def counter(directory, name):
    value = read_value(directory, name)
    return int(value) if value and value.isdecimal() else None


def counters(directory, name):
    values = {}
    for line in (read_value(directory, name) or '').splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1].isdecimal():
            values[fields[0]] = int(fields[1])
    return values


def cpu_properties(manager_group, quota, cpus):
    available = (read_value(manager_group, 'cgroup.controllers') or '').split() if manager_group else []
    if 'cpu' in available:
        return 'quota-weight', [f'CPUQuota={quota}%', 'CPUWeight=20']
    return 'affinity', ['CPUAffinity=' + ' '.join(map(str, cpus))]


def unit_directory(resources):
    group = resources.get('cgroup')
    if resources.get('mode') == 'systemd' and group and Path(group).name == resources.get('unit'):
        return CGROUP_ROOT / group.lstrip('/')
    return None


def usage(resources):
    directory = unit_directory(resources)
    if directory is None:
        return {}
    usec = counters(directory, 'cpu.stat').get('usage_usec')
    started = resources.get('start_monotonic')
    elapsed = time.monotonic() - started if started is not None else None
    seconds = usec / 1e6 if usec is not None else None
    return dict(memory_peak_bytes=counter(directory, 'memory.peak'),
                swap_peak_bytes=counter(directory, 'memory.swap.peak'), pids_peak=counter(directory, 'pids.peak'),
                cpu_usage_usec=usec, cpu_seconds=seconds, elapsed_seconds=elapsed,
                average_cores=seconds / elapsed if seconds is not None and elapsed and elapsed > 0 else None)


class MemoryPressure:
    def __init__(self, directory):
        self.directory = directory
        self.crossed = set()
        self.previous = {}

    def sample(self):
        d = self.directory
        current, peak, limit = (counter(d, name) for name in ('memory.current', 'memory.peak', 'memory.max'))
        events = counters(d, 'memory.events')
        observations = []
        for threshold in (80, 90):
            if limit and max(current or 0, peak or 0) * 100 >= threshold * limit and threshold not in self.crossed:
                observations.append(f'threshold={threshold}%')
                self.crossed.add(threshold)
        for name in ('high', 'max'):
            count = events.get(name, 0)
            previous = self.previous.get(name, 0)
            if count > previous:
                observations.append(f'memory.events.{name}={count} (+{count-previous})')
            self.previous[name] = count
        return [f'{reason} current_bytes={current} peak_bytes={peak} limit_bytes={limit}' for reason in observations]


def mask_paths():
    from task_policy import load as load_policy
    policy = load_policy()
    patterns = ['~/.claude/.credentials.json'] + list(policy['masked_paths'])
    # Ask OpenSSH to evaluate Host/Include rules without opening a connection.
    for host in policy['masked_ssh_identities_of'] if (Path.home() / '.ssh/config').exists() else []:
        # 'none' suppresses OpenSSH's implicit default key list, while retaining
        # all explicit IdentityFile directives that apply to this host.
        try:
            reply = subprocess.run(['ssh', '-G', '-o', 'IdentityFile=none', host],
                                   capture_output=True, text=True, timeout=5)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f'{host} identity path lookup timed out') from error
        if reply.returncode:
            raise ValueError(f'cannot resolve {host} SSH identity paths')
        for line in reply.stdout.splitlines():
            key, _, value = line.partition(' ')
            if key == 'identityfile' and value != 'none':
                path = Path(os.path.expandvars(value)).expanduser()
                if not path.is_absolute() or '%' in value or '$' in str(path):
                    raise ValueError(f'unsupported {host} IdentityFile path')
                patterns.append(glob.escape(str(path)))

    def configured(name):
        paths = json.loads(os.environ.get('CODEX_TASK_MASK_' + name, '[]'))
        if not isinstance(paths, list) or not all(isinstance(p, str) and
                os.path.isabs(os.path.expanduser(p)) for p in paths):
            raise ValueError('CODEX_TASK_MASK_' + name + ' requires a JSON array of absolute paths or ~/paths')
        return paths

    def expand(patterns):
        return {str(Path(p).resolve()) for pattern in patterns
                for p in glob.glob(os.path.expanduser(pattern)) if Path(p).exists()}

    return sorted(expand(patterns + configured('ADD')) - expand(configured('REMOVE')))


def mask_properties(paths):
    if not paths:
        return []
    def quoted(path):
        if any(ord(c) < 32 for c in path):
            raise ValueError('control character in mask path')
        return '"' + path.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return ['PrivateUsers=yes', 'InaccessiblePaths=' + ' '.join(map(quoted, paths))]


def observe_mask(mask):
    if mask['status'] != 'pending':
        return
    mountinfo = Path('/proc/self/mountinfo')
    if not mountinfo.exists():
        mask['effective'] = []
        mask['status'] = 'degraded'
        mask['detail'] = 'procfs mountinfo unavailable'
        return
    # Verify mount points as well as access. An absent or ordinarily unreadable
    # file alone does not establish that the manager installed the mount.
    def mount_field(path):
        return path.replace('\\', r'\134').replace(' ', r'\040').replace('\t', r'\011').replace('\n', r'\012')
    mounts = {line.split()[4] for line in mountinfo.read_text().splitlines()}
    mask['effective'] = [p for p in mask['requested'] if mount_field(p) in mounts and not os.access(p, os.R_OK)]
    mask['status'] = 'active' if mask['requested'] == mask['effective'] else 'degraded'
    if mask['status'] == 'degraded':
        mask['detail'] = 'worker could not verify every requested mount'


def available_cpus():
    if hasattr(os, 'sched_getaffinity'):
        return sorted(os.sched_getaffinity(0))
    return list(range(os.cpu_count() or 1))


def physical_memory_bytes():
    try:
        pages = os.sysconf('SC_PHYS_PAGES')
        page_size = os.sysconf('SC_PAGE_SIZE')
        if pages > 0 and page_size > 0:
            return pages * page_size
    except (OSError, ValueError):
        pass
    if sys.platform == 'darwin':
        import ctypes
        libc = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        mem = ctypes.c_uint64(0)
        size = ctypes.c_size_t(ctypes.sizeof(mem))
        if libc.sysctlbyname(b'hw.memsize', ctypes.byref(mem), ctypes.byref(size), None, 0) == 0 and mem.value > 0:
            return int(mem.value)
    return 4 * 2**30


def launch_worker(run, meta, cli):
    cpus = available_cpus()
    default_cores = max(1, round(len(cpus) / 3))
    quota = setting('CPU_PERCENT', default_cores * 100, 1, 100 * (os.cpu_count() or 1))
    cpus = cpus[:math.ceil(quota / 100)]
    ram = physical_memory_bytes()
    memory = setting('MEMORY_MIB', max(1, round(ram / (2 * 2**30))) * 1024, 1, 2**31)
    nice = setting('NICE', 10, 0, 19)
    unit = f'codex-task-{run.name}.service'
    manager = None
    if shutil.which('systemd-run') and shutil.which('systemctl'):
        reply = subprocess.run(['systemctl','--user','show','--property=ControlGroup','--value'],
                               capture_output=True, text=True)
        if reply.returncode == 0 and reply.stdout.strip().startswith('/'):
            manager = CGROUP_ROOT / reply.stdout.strip().lstrip('/')
    has_affinity = hasattr(os, 'sched_setaffinity')
    if manager or has_affinity:
        cpu_mode, cpu_limits = cpu_properties(manager, quota, cpus)
    else:
        cpu_mode, cpu_limits = 'none', []
    slice_name = os.environ.get('CODEX_TASK_SLICE', 'codex-task.slice')
    resources = dict(mode='systemd' if manager else 'fallback', unit=unit if manager else None,
                     cpu_percent_requested=quota, memory_mib_requested=memory, nice_requested=nice,
                     cpu_policy=cpu_mode, fallback_affinity=cpus if has_affinity else None,
                     start_monotonic=time.monotonic(),
                     affinity_requested=cpus if cpu_mode == 'affinity' else None)
    paths = mask_paths()
    properties_mask = mask_properties(paths) if manager else []
    detail = ''
    if properties_mask:
        # Probe with a readable non-secret file. A manager may accept mount
        # properties yet skip enforcement when user namespaces are unavailable.
        probe = str(Path(__file__).resolve())
        args = ['systemd-run', '--user', '--quiet', '--wait', '--collect', '--slice=' + slice_name]
        args.extend('--property=' + value for value in mask_properties([probe]))
        try:
            rc = subprocess.run([*args, '--', '/usr/bin/test', '!', '-r', probe],
                                capture_output=True, timeout=10).returncode
            if rc:
                detail = f'user-manager path mask probe failed (exit {rc})'
        except subprocess.TimeoutExpired:
            detail = 'user-manager path mask probe timed out'
        if detail:
            properties_mask = []
    elif paths:
        detail = 'user manager unavailable'
    mask = dict(mechanism='PrivateUsers=yes InaccessiblePaths=' if properties_mask else 'none',
                requested=paths, effective=[], detail=detail, status='pending' if properties_mask else
                ('degraded' if paths else 'empty'))
    if not properties_mask and meta.get('deny_read'):
        # No mount namespace here (e.g. macOS): Codex's own permission profile hides the paths instead.
        mask = dict(mechanism='codex permission profile (deny_read)', requested=meta['deny_read'],
                    effective=meta['deny_read'], detail=None, status='profile')
    if meta.get('engine') == 'gemini-app':
        masked = list(dict.fromkeys([*paths, *meta['deny_read']]))
        mask = dict(mechanism='macOS sandbox-exec' if not meta.get('deep_research') else 'no local tools',
                    requested=masked, effective=masked, detail=None, status='profile' if masked else 'empty')
    resources['path_mask'] = mask
    if not manager:
        resources['detail'] = ('user manager unavailable; worker inherits caller cgroup' if has_affinity else
                               'user manager unavailable; nice only (CPU affinity and cgroups unsupported on this OS)')
    env = worker_environment(os.environ)
    cmd = [sys.executable, str(cli), '_worker', str(run)]
    log = run / 'codex.log'
    with log.open('ab') as out:
        with locked(run):
            current = load(run / 'meta.json')
            if (run / 'exit_code').exists() or current.get('exit_code') is not None:
                return None
            current.setdefault('resources', {}).update(resources)
            if current.get('engine') == 'gemini-app':
                current['masked_paths'] = paths
            save(run / 'meta.json', current)
            if not manager:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                        start_new_session=True, env=env)
                # Record the PID before the child takes the lock, even if it dies before entering worker().
                current['pid'] = proc.pid
                try:
                    _, ticks = process_state(proc.pid)
                except ProcessLookupError:
                    ticks = None
                if ticks is not None:
                    current['pid_start_ticks'] = ticks
                save(run / 'meta.json', current)
                return proc
        properties = [*properties_mask, *cpu_limits, f'MemoryMax={memory}M',
                      f'MemorySwapMax={min(memory, 1024)}M', f'Nice={nice}',
                      'IOSchedulingClass=idle',
                      'OOMPolicy=kill', 'StandardOutput=append:' + str(log).replace('%', '%%'), 'StandardError=inherit']
        args = ['systemd-run', '--user', '--quiet', '--collect', '--service-type=exec',
                '--slice=' + slice_name, '--unit=' + unit, '--working-directory=' + os.getcwd()]
        args += ['--property=' + value for value in properties]
        # systemd reads the anonymous file at start and removes its private
        # credential copy on teardown. No environment values are placed on argv.
        with tempfile.TemporaryFile(dir=os.environ.get('XDG_RUNTIME_DIR')) as envfile:
            envfile.write(json.dumps(env).encode())
            envfile.seek(0)
            args.append(f'--property=LoadCredential=caller-env:/proc/{os.getpid()}/fd/{envfile.fileno()}')
            # Quote unit command syntax, including its specifier and env expansion.
            def quote(arg):
                return '"' + str(arg).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%').replace('$', '$$') + '"'
            post = ' '.join(quote(arg) for arg in (sys.executable, __file__, 'finished', run))
            args.append('--property=ExecStopPost=' + post)
            subprocess.run([*args, '--', sys.executable, __file__, *cmd],
                           stdin=subprocess.DEVNULL, stdout=out, stderr=out, check=True)
    return None


def observe(resources, group_file=Path('/proc/self/cgroup')):
    if 'path_mask' in resources:
        observe_mask(resources['path_mask'])
    if resources['mode'] == 'fallback':
        os.setpriority(os.PRIO_PROCESS, 0, max(os.getpriority(os.PRIO_PROCESS, 0), resources['nice_requested']))
        if hasattr(os, 'sched_setaffinity') and resources.get('affinity_requested'):
            os.sched_setaffinity(0, resources['affinity_requested'])
    if resources['mode'] == 'systemd' and shutil.which('ionice'):
        observed = subprocess.run(['ionice', '-p', str(os.getpid())], capture_output=True, text=True)
        resources['io_scheduling'] = observed.stdout.strip() or None
    affinity = sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else None
    resources.update(nice=os.getpriority(os.PRIO_PROCESS, 0), affinity=affinity)
    if not group_file.exists():
        return
    for line in group_file.read_text().splitlines():
        if line.startswith('0::'):
            group = line[3:]
            resources['cgroup'] = group
            directory = CGROUP_ROOT / group.lstrip('/')
            for file, field in [('cpu.max', 'cpu_max'), ('memory.max', 'memory_max'),
                                ('memory.swap.max', 'memory_swap_max'), ('cpu.weight', 'cpu_weight')]:
                path = directory / file
                resources[field] = path.read_text().strip() if path.exists() else None
            if resources.get('cpu_policy') == 'quota-weight' and (
                    not resources['cpu_max'] or resources['cpu_max'].startswith('max ')
                    or resources.get('cpu_weight') != '20'):
                # A nested slice may disable a controller delegated to the manager.
                if hasattr(os, 'sched_setaffinity') and resources.get('fallback_affinity'):
                    os.sched_setaffinity(0, resources['fallback_affinity'])
                    resources.update(
                        cpu_policy='affinity',
                        affinity=sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else None,
                    )
            if resources['cpu_max'] is None:
                resources['cpu_limit_detail'] = 'cpu controller unavailable; inherited CPU affinity applies'
            break


class ServiceState:
    """Before PID publication, the unit is the only authoritative liveness check."""
    def __init__(self):
        self.next_check = 0

    def gone(self, meta):
        from task_watch import worker_gone
        if meta.get('pid') and not worker_gone(meta):
            return False
        unit = meta.get('resources', {}).get('unit')
        if not unit or not shutil.which('systemctl'):
            return True
        if time.monotonic() < self.next_check:
            return False
        self.next_check = time.monotonic() + 1
        result = subprocess.run(['systemctl', '--user', 'is-active', unit],
                                capture_output=True, text=True)
        return result.stdout.strip() in ('inactive', 'failed', 'unknown')


def finished(run):
    from task_completion import start_sender
    from task_results import publish_failure

    result = os.environ.get('SERVICE_RESULT')
    if not run.is_dir():
        return
    with locked(run):
        meta = load(run / 'meta.json')
        if not (run / 'exit_code').exists():
            resources = meta['resources']
            cgroup_file = Path('/proc/self/cgroup')
            group = next((s[3:] for s in cgroup_file.read_text().splitlines()
                          if s.startswith('0::')), None) if cgroup_file.exists() else None
            # Some managers put ExecStopPost in a .control subgroup of the unit.
            directory = unit_directory(resources)
            if directory is None and group:
                for parent in (Path(group), *Path(group).parents):
                    if parent.name == resources.get('unit'):
                        resources['cgroup'] = str(parent)
                        directory = unit_directory(resources)
                        break
            events = counters(directory, 'memory.events') if directory else {}
            resources.update(service_result=result, memory_events=events, usage=usage(resources))
            reason = f'worker service ended: {result} ({os.environ.get("EXIT_CODE")}, {os.environ.get("EXIT_STATUS")})'
            if result == 'oom-kill' and events.get('oom_kill') and events.get('oom') and events.get('max'):
                reason = f'worker killed at memory limit ({resources["memory_mib_requested"]} MiB)'
            publish_failure(run, meta, reason)
    start_sender(run, service=meta.get('resources', {}).get('mode') == 'systemd')


if __name__ == '__main__':
    if sys.argv[1] == 'finished':
        finished(Path(sys.argv[2]))
    else:
        credential = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'caller-env'
        env = json.loads(credential.read_bytes())
        env['CODEX_TASK_SYSTEMD_WORKER'] = '1'
        os.execve(sys.argv[1], sys.argv[1:], env)
