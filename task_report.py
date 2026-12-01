"""Compact review with stable references to every command requiring attention."""

from collections import Counter, defaultdict
from os.path import basename, commonprefix

from task_shell import ROOT_HOSTS


TIERS = ('需关注', '远端未判定', '本地未判定', '预期内写入', '只读')
GIT_CONTROL = set(
    'commit push tag reset checkout switch stash rebase merge cherry-pick branch config pull update-ref am remote worktree'.split()
)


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
            yield f'#S{first} snapshot/fileChange {direction} project exit=n/a  {paths[indices[0]]}'
            continue
        ranges = []
        for i in indices[1:]:
            number = offset + i + 1
            if number != last + 1:
                ranges.append(f'#S{first}-#S{last}' if first != last else f'#S{first}')
                first = number
            last = number
        ranges.append(f'#S{first}-#S{last}' if first != last else f'#S{first}')
        yield f"{','.join(ranges)} {direction} project {directory}（{len(indices)} 个文件）"


def review_groups(data, readonly, repository=None):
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
            details[tier].append(f"#{n} {' | '.join(labels)} exit={cmd['exit_code']}  {preview}")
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
        details[0].extend(snapshot_lines(paths, direction, serial, compact))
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
                details[0].append(f'#S{serial} readonly git snapshot {key} changed project '
                                  f'(仓库 {target}' + (f'；分支 {name}' if name else '') + ') exit=n/a')
    lines = [' / '.join(f'{label} {count}' for label, count in zip(TIERS, counts))]
    for label, items in zip(TIERS, details):
        if items:
            lines.extend([label, *items])
    if local:
        lines.append(TIERS[2] + '  ' + '；'.join(f"{r} {','.join(refs)}" for r, refs in sorted(local.items())))
    if expected:
        lines.append(TIERS[3] + '  ' + ' '.join(f'{r}={v}' for r, v in sorted(expected.items())))
    return counts, lines


def summary(data, meta, before, after, run_status, code, children, final):
    changes = data['workspace_changes']
    commits = data.get('new_commits')
    tok = data['tokens']
    _, review = review_groups(data, meta.get('readonly', False), meta.get('repo_key') or meta.get('cwd'))
    heads = data['git'].get('head', {})
    head = heads.get('after') or 'unknown'
    if heads.get('before') and heads['before'] != head:
        head = heads['before'] + '→' + head
    revisions = 'unknown' if commits is None else ','.join(commits) or '0'
    violation = data['readonly_violation']
    lines = [
        review[0],
        f"status={run_status} exit_code={code} elapsed_seconds={data.get('elapsed_seconds')} "
        f"turns={data['turns']} tokens(run/thread/last)={tok['run_total']}/{tok['thread_total']}/{tok['last_turn']} "
        f"readonly_violation={violation if violation is not None else 'unknown'} new_commits={revisions} head={head}"
        + (' readonly=True' if meta.get('readonly') else ''),
        *(['!!! 越界' if violation else data['readonly_verdict']] if meta.get('readonly') else []),
        *review[1:],
    ]
    if meta.get('reason') and meta['reason'] != 'completed':
        lines.append(str(meta['reason']))
    lines.append('workspace_changes=' + ('unknown' if changes is None else str(len(changes))))
    for path in (changes or [])[:5]:
        note = (
            'new'
            if path not in before['files']
            else 'reverted/removed' if path not in after['files'] else 'content changed'
        )
        lines.append(f'  {path}  [{note}]')
    if changes and len(changes) > 5:
        lines.append(f'  +{len(changes)-5} paths (audit)')
    if data['event_file_changes']:
        lines.append(f"event_file_changes={len(data['event_file_changes'])}")
    for key, pair in data['git'].items():
        if key != 'head' and pair['before'] != pair['after']:
            lines.append(f'{key} changed')
    if meta.get('parent_run'):
        lines.append('parent=' + meta['parent_run'])
    lines.extend('continued by: ' + child for child in children)
    if meta.get('resources'):
        r = meta['resources']
        lines.extend(
            [
                '== resources',
                f"{r.get('mode')} {r.get('unit') or ''} "
                f"cpu={r.get('cpu_percent_requested')}% memory={r.get('memory_mib_requested')}MiB "
                f"nice={r.get('nice')} affinity={r.get('affinity')} {r.get('detail','')}".rstrip(),
            ]
        )
        lines.append(f"cpu_policy={r.get('cpu_policy','unrecorded')}")
        mask = r.get('path_mask')
        if mask:
            lines.append(f"path_mask={mask['status']} mechanism={mask['mechanism']}")
            if mask.get('detail'):
                lines.append(mask['detail'])
            lines.extend('  masked ' + p for p in mask['effective'])
            lines.extend('  unverified ' + p for p in mask['requested'] if p not in mask['effective'])
        else:
            lines.append('path_mask=unrecorded')
        used = r.get('usage') or {}
        values = []
        for key in ('memory_peak_bytes', 'swap_peak_bytes', 'pids_peak', 'cpu_seconds', 'average_cores'):
            value = used.get(key)
            if isinstance(value, float):
                value = round(value, 4)
            values.append(f"{key}={value if value is not None else 'unknown'}")
        lines.append('usage ' + ' '.join(values))
    lines.extend(data['limitations'])
    return '\n'.join(lines) + f"\n\n== {meta.get('engine') or 'codex'} final message\n" + final
