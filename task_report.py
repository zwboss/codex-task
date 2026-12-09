"""Compact review with stable references to every command requiring attention."""

from collections import Counter, defaultdict
from os.path import basename, commonprefix

from task_results import brief_text, clip_utf8, read_brief
from task_shell import ROOT_HOSTS
from task_verify import read_receipt


TIERS = ('需关注', '远端未判定', '本地未判定', '预期内写入', '只读')
GIT_CONTROL = set(
    'commit push tag reset checkout switch stash rebase merge cherry-pick branch config pull update-ref am remote worktree'.split()
)
REPORT_BYTES = 8 * 1024


def verification_lines(run, *, full=False):
    receipt = read_receipt(run)
    if receipt is None:
        return ['verify=unrecorded']
    checks = receipt['checks']
    line = f"verify={receipt['status']} passed={receipt['passed']}/{receipt['total']}"
    if not full:
        issues = [f"{c['id']} {c['status']} exit={c.get('exit_code')}" for c in checks if c['status'] != 'passed']
        return [line + ('  ' + ' / '.join(issues) if issues else '')]
    lines = [line]
    for check in checks:
        line = f"  {check['id']} {check['status']} exit={check.get('exit_code')}"
        if check.get('log'):
            line += (f" bytes={check.get('output_bytes')} truncated={check.get('truncated')}"
                     f" elapsed_seconds={check.get('elapsed_seconds')} log={run / 'verify' / (check['id'] + '.log')}")
        if answer := check.get('error') or check.get('reason'):
            line += f' ({answer})'
        lines.append(line)
    return lines


def mcp_line(calls):
    unsure = [c['ref'] for c in calls if c['possible_write']]
    shown = ','.join(unsure[:32])
    if len(unsure) > 32:
        shown += f'，另有 {len(unsure) - 32} 项，见 audit'
    return (f'MCP 调用 {len(calls)} / 只读 {len(calls) - len(unsure)} / 未证实或失败 {len(unsure)}'
            + (f'  {shown}' if shown else ''))


def finding_tier(f, readonly):
    rule, effect, target = f['rule'], f['effect'], f['target']
    remote = target.startswith('remote:')
    if rule == 'root login' or target.startswith('remote:') and target[7:] in ROOT_HOSTS:
        return 0
    if effect == 'read':
        return 4
    if (
        rule.startswith('git ')
        and rule.split()[1] in GIT_CONTROL
        or rule == 'sensitive path'
        or rule == 'recursive rm'
        and target != 'temp'
        or rule in ('kill', 'pkill', 'killall')
        or rule == 'systemctl'
        and effect == 'write'
    ):
        return 0
    if effect == 'unknown':
        return 1 if remote else 2
    return 0 if readonly or target not in ('project', 'temp') else 3


def snapshot_lines(paths, direction, offset, compact):
    """Keep the audit's path order and file numbers even for interleaved directory groups."""
    groups = {}
    if compact:
        # Paths are sorted by audit_data. Every directory subtree is contiguous,
        # so a file's deepest shared ancestor is shared with one of its neighbours.
        directories = [p[:p.rfind('/') + 1] for p in paths]
        shared = ['']
        for left, right in zip(directories, directories[1:]):
            prefix = commonprefix((left, right))
            shared.append(prefix[:prefix.rfind('/') + 1])
        shared.append('')
    for i, path in enumerate(paths):
        directory = None
        if compact:
            directory = max(shared[i:i + 2], key=len) or (None if directories[i] else './')
        groups.setdefault(directory or path, []).append(i)
    for directory, indices in groups.items():
        first = last = offset + indices[0] + 1
        if len(indices) == 1:
            yield f'#S{first} snapshot/fileChange {direction} project exit=n/a  {paths[indices[0]]}', 1
            continue
        ranges = []
        for i in indices[1:]:
            number = offset + i + 1
            if number != last + 1:
                ranges.append(f'#S{first}-#S{last}' if first != last else f'#S{first}')
                first = number
            last = number
        ranges.append(f'#S{first}-#S{last}' if first != last else f'#S{first}')
        yield f"{','.join(ranges)} {direction} project {directory}（{len(indices)} 个文件）", len(indices)


def review_groups(data, readonly, repository=None):
    counts, header, rows = _review_rows(data, readonly, repository)
    return counts, [header, *(line for line, _, _ in rows)]


def compact_command_line(prefix, exit_code, preview, limit=224):
    """Preserve the command reference, rule, exit status and part of its preview."""
    suffix = f' exit={exit_code}  '
    line = prefix + suffix + preview
    if len(line.encode('utf-8', errors='replace')) <= limit:
        return line
    prefix_limit = min(150, max(0, limit - len(suffix.encode()) - 32))
    if len(prefix.encode('utf-8', errors='replace')) > prefix_limit:
        prefix = clip_utf8(prefix, max(0, prefix_limit - 3)) + '…'
    room = max(0, limit - len((prefix + suffix).encode('utf-8', errors='replace')) - 3)
    return prefix + suffix + clip_utf8(preview, room) + '…'


def compact_snapshot_line(line):
    if len(line.encode('utf-8', errors='replace')) <= 224:
        return line
    return clip_utf8(line, 221) + '…'


def _review_rows(data, readonly, repository, *, summary_only=False):
    counts = [0] * len(TIERS)
    details = [[], []]
    local = defaultdict(list)
    expected = Counter()
    for n, cmd in enumerate(data['commands'], 1):
        grouped = [[] for _ in TIERS]
        for f in cmd['findings']:
            grouped[finding_tier(f, readonly)].append(f)
        tier = next(i for i, fs in enumerate(grouped) if fs)
        for i in range(4):
            counts[i] += bool(grouped[i])
        counts[4] += tier == 4
        if tier <= 1:
            # A mixed command retains every concern and remote uncertainty at its highest tier.
            command = cmd['command']
            excerpt = command[:180]
            for wrapper in ('/bin/bash -lc ', '/bin/sh -c '):
                if excerpt.startswith(wrapper) and excerpt[len(wrapper):len(wrapper)+1] in ("'", '"'):
                    excerpt = excerpt[len(wrapper)+1:]
                    if len(command) <= 180:
                        excerpt = excerpt.removesuffix(command[len(wrapper)])
                    break
            preview = ' '.join(excerpt.split())
            labels = []
            receipts = cmd.get('target_receipts', {})
            commits = [f for f in grouped[0] if f['rule'] == 'git commit']
            branches = receipts.get('branches') or []
            for f in grouped[0] + grouped[1]:
                label = f"{f['rule']} {f['effect']} {f['target']}"
                reason = ' '.join(f['reason'].split())
                if finding_tier(f, readonly) == 0:
                    detail = f.get('detail')
                    host = f['target'].removeprefix('remote:') if f['target'].startswith('remote:') else None
                    if not detail and host and host != '?':
                        detail = '主机 ' + host
                    detail = detail or '目标未解析'
                    if f.get('observed_unit'):
                        detail += f"；读取 {basename(f['unit_log'])} 的命令输出记录单元 {f['observed_unit']}"
                    if f['rule'] == 'git commit':
                        branch = data.get('git', {}).get('branch', {})
                        if len(commits) == 1 and len(branches) == 1:
                            detail += '；分支 ' + branches[0] + '（命令输出）'
                        elif (not branches and repository and repository == f.get('repository') and f['target'] == 'project'
                              and branch.get('before') and branch['before'] == branch.get('after')):
                            detail += '；分支 ' + branch['before'] + '（前后快照）'
                        else:
                            detail += '；分支目标未解析'
                    label += ' (' + ' '.join(detail.split()) + ')'
                elif (
                    reason
                    and reason not in preview
                    and reason != f['rule'].removeprefix('git ')
                    and f['rule'] not in ('ssh', 'root login')
                ):
                    label += f' ({reason})'
                labels.append(label)
            if commits and branches and (len(commits) > 1 or len(branches) > 1):
                labels.append('提交输出中的分支 ' + ', '.join(branches))
            if any(f['rule'] == 'systemd-run' for f in grouped[0]) and receipts.get('units'):
                labels.append('命令输出中的临时单元 ' + ', '.join(receipts['units']))
            if len(command) > 180:
                preview += '…'
            prefix = f"#{n} {' | '.join(labels)}"
            details[tier].append((f"{prefix} exit={cmd['exit_code']}  {preview}", 1,
                                  compact_command_line(prefix, cmd['exit_code'], preview)))
        if grouped[2]:
            labels = {f"{f['rule']} ({f['reason']})" if f['rule'] == 'shell syntax' else f['rule']
                      for f in grouped[2]}
            for label in labels:
                local[label].append('#' + str(n))
        if grouped[3]:
            expected.update(set(f['rule'] for f in grouped[3]))
    serial = 0
    differences = data.get('snapshot_event_difference', {})
    compact = sum(map(len, differences.values())) > 5
    for direction, paths in differences.items():
        details[0].extend((line, count, compact_snapshot_line(line))
                          for line, count in snapshot_lines(paths, direction, serial, compact))
        counts[0] += len(paths)
        serial += len(paths)
    if readonly:
        for key, pair in data.get('git', {}).items():
            if pair['before'] != pair['after']:
                counts[0] += 1
                serial += 1
                target = repository or '目标未解析'
                branch = data.get('git', {}).get('branch', {})
                name = branch.get('after') or branch.get('before')
                prefix = f'#S{serial} readonly git snapshot {key} changed project'
                context = f'(仓库 {target}' + (f'；分支 {name}' if name else '') + ')'
                line = f'{prefix} {context} exit=n/a'
                details[0].append((line, 1, compact_snapshot_line(f'{prefix} exit=n/a  {context}')))
    header = ' / '.join(f'{label} {count}' for label, count in zip(TIERS, counts))
    rows = []
    for label, items in zip(TIERS, details):
        if items:
            rows.extend([(label, 0, None), *items])
    if local and (not summary_only or counts[0] or counts[1]):
        line = TIERS[2] + '  ' + '；'.join(f"{r} {','.join(refs)}" for r, refs in sorted(local.items()))
        rows.append((line, counts[2], None))
    elif local:
        # Keep parsing diagnostics even when local command numbers are hidden.
        rows.extend((label, len(local[label]), None) for label in sorted(local) if label.startswith('shell syntax ('))
    if expected:
        rows.append((TIERS[3] + '  ' + ' '.join(f'{r}={v}' for r, v in sorted(expected.items())), counts[3], None))
    return counts, header, rows


def resource_lines(r):
    mask = r.get('path_mask') or {}
    effective = mask.get('effective') or []
    mask_status = mask.get('status', 'unrecorded')
    used = r.get('usage') or {}
    measured = {key: value for key, value in used.items() if type(value) in (int, float)}
    events = {key: value for key, value in (r.get('memory_events') or {}).items()
              if type(value) in (int, float) and value > 0}
    result = r.get('service_result')
    failed = result not in (None, '', 'success', 'unknown')
    if (r.get('mode') == 'fallback' and not failed and not events and not effective
            and not measured and not r.get('cpu_limit_detail')):
        return [f"resources=fallback nice={r.get('nice', 'unknown')} path_mask={mask_status}"]

    lines = [
        '== resources',
        f"{r.get('mode')} {r.get('unit') or ''} "
        f"cpu={r.get('cpu_percent_requested')}% memory={r.get('memory_mib_requested')}MiB "
        f"nice={r.get('nice')} affinity={r.get('affinity')} {r.get('detail','')}".rstrip(),
        f"cpu_policy={r.get('cpu_policy','unrecorded')}",
    ]
    if r.get('cpu_limit_detail'):
        lines.append(r['cpu_limit_detail'])
    if failed:
        lines.append(f'service_result={result}')
    if events:
        lines.append('memory_events ' + ' '.join(f'{key}={value}' for key, value in events.items()))
    lines.append(f"path_mask={mask_status}" + (f" mechanism={mask['mechanism']}" if mask.get('mechanism') else ''))
    if mask.get('detail'):
        lines.append(mask['detail'])
    values = []
    metrics = ('memory_peak_bytes', 'swap_peak_bytes', 'pids_peak', 'cpu_seconds', 'average_cores')
    for key in dict.fromkeys((*metrics, *measured)):
        value = measured.get(key)
        if isinstance(value, float):
            value = round(value, 4)
        values.append(f"{key}={value if value is not None else 'unknown'}")
    lines.append('usage ' + ' '.join(values))
    lines.extend('  masked ' + p for p in effective)
    lines.extend('  unverified ' + p for p in mask.get('requested', []) if p not in effective)
    return lines


def summary(data, meta, before, after, run_status, code, children, run):
    changes = data['workspace_changes']
    commits = data.get('new_commits')
    tok = data['tokens']
    _, review_header, rows = _review_rows(data, meta.get('readonly', False), meta.get('repo_key') or meta.get('cwd'),
                                          summary_only=True)
    heads = data['git'].get('head', {})
    head = heads.get('after') or 'unknown'
    if heads.get('before') and heads['before'] != head:
        head = heads['before'] + '→' + head
    revisions = 'unknown' if commits is None else clip_utf8(','.join(commits), 240) or '0'
    violation = data['readonly_violation']
    top = [
        review_header,
        f"status={clip_utf8(str(run_status), 80)} exit_code={clip_utf8(str(code), 20)} "
        f"workspace_changes={len(changes) if changes is not None else 'unknown'} elapsed_seconds={data.get('elapsed_seconds')} "
        f"turns={data['turns']} tokens(run/thread/last)={tok['run_total']}/{tok['thread_total']}/{tok['last_turn']} "
        f"readonly_violation={violation if violation is not None else 'unknown'} new_commits={revisions} head={clip_utf8(head, 180)}"
        + (' readonly=True' if meta.get('readonly') else ''),
        *verification_lines(run),
    ]
    for path in (changes or [])[:5]:
        note = (
            'new'
            if path not in before['files']
            else 'reverted/removed' if path not in after['files'] else 'content changed'
        )
        top.append(f'  {clip_utf8(path, 720)}  [{note}]')
    if changes and len(changes) > 5:
        top.append(f'  +{len(changes)-5} paths (audit)')
    if meta.get('readonly'):
        top.append('!!! 越界' if violation else data['readonly_verdict'])
    top.append(mcp_line(data.get('mcp_calls', [])))
    lines = list(data['limitations'])
    if meta.get('reason') and meta['reason'] != 'completed':
        lines.append(str(meta['reason']))
    if data['event_file_changes']:
        lines.append(f"event_file_changes={len(data['event_file_changes'])}")
    for key, pair in data['git'].items():
        if key != 'head' and pair['before'] != pair['after']:
            lines.append(f'{key} changed')
    if meta.get('parent_run'):
        lines.append('parent=' + meta['parent_run'])
    lines.extend('continued by: ' + child for child in children)
    brief = read_brief(run)
    footer = f'详情见 `report --full` 和 `audit`。全文见 `result.md`（{run / "result.md"}）'
    title = f"== {clip_utf8(meta.get('engine') or 'codex', 64)} final message"
    fixed = '\n'.join([*top, '', title, '', footer, ''])
    remaining = max(0, REPORT_BYTES - len(fixed.encode('utf-8', errors='replace')))
    resources = []
    if meta.get('resources'):
        for line in resource_lines(meta['resources']):
            line = clip_utf8(line, 768)
            size = len(line.encode()) + 1
            # Leave room for a compact audit reference, the overflow notice and the brief.
            if size > remaining - 384:
                break
            resources.append(line)
            remaining -= size
    audit_available = remaining
    sized = []
    for line, count, compact in rows:
        line = compact if compact is not None else line
        sized.append((line, count, len(line.encode('utf-8', errors='replace')) + 1))
    if sum(size for _, _, size in sized) > audit_available:
        total = sum(count for _, count, _ in sized)
        audit_available -= len(f'另有 {total} 项，见 `audit`\n'.encode())
    omitted = 0
    detail = []
    for line, count, size in sized:
        if size <= audit_available:
            detail.append(line)
            audit_available -= size
        else:
            omitted += count
    if omitted:
        note = f'另有 {omitted} 项，见 `audit`'
        detail.append(note)
    used = sum(len(line.encode('utf-8', errors='replace')) + 1 for line in detail)
    available = max(0, remaining - used)
    # Once the references are fixed, a long command preview can share its space
    # with the brief's headings or excerpt. Never remove a row to do this.
    if omitted and available < 96:
        for i in reversed(range(len(detail))):
            label, sep, preview = detail[i].partition('  ')
            if not sep or not label.startswith('#') or ' exit=' not in label:
                continue
            size = len(preview.encode('utf-8', errors='replace'))
            limit = max(24, size - (96 - available))
            if size > limit:
                shorter = clip_utf8(preview, limit - 3) + '…'
                detail[i] = label + sep + shorter
                available += size - len(shorter.encode())
            if available >= 96:
                break
    body = brief_text(brief, limit=min(4 * 1024 + 128, available))
    available -= len(body.encode())
    for line in lines:
        line = clip_utf8(line, 768)
        size = len(line.encode()) + 1
        if size <= available:
            detail.append(line)
            available -= size
    return clip_utf8('\n'.join([*top, *detail, *resources, '', title, body, footer, '']), REPORT_BYTES)
