"""Bounded static audit of recorded POSIX shell text. Never execute or source input."""

import os
import re
import sys
from collections import deque
from string import ascii_letters, digits

from task_policy import load as _load_policy

# ssh host aliases that log in as root (policy root_hosts); root@host and User=root are always recognized.
ROOT_HOSTS = frozenset(_load_policy().get('root_hosts') or ())

BARE = re.compile(r"""[^\s;&|()<>'"\\]+""")
DOUBLE = re.compile(r'[^"\\]+')
VAR = re.compile(r'[A-Za-z_][A-Za-z_0-9]*')
SHELLS = {'sh', 'bash', 'dash', 'zsh', 'ksh'}
SEP = {';', '&&', '||', '|', '|&', '&', '\n', '(', ')'}
REDIR = {'>', '>>', '>|', '<>', '&>', '&>>', '>&'}
OPS = ('&>>', '<<<', '<<-', '&&', '||', '|&', '&>', '>>', '<<', '<>', '>&', '<&', '>|')
READ_SYSTEM = set(
    'show status is-active is-enabled is-failed is-system-running show-environment cat list-units list-unit-files list-jobs list-timers list-sockets list-dependencies get-default help'.split()
)
WRITE_SYSTEM = set(
    'start stop restart reload try-restart reload-or-restart reload-or-try-restart enable disable daemon-reload daemon-reexec mask unmask preset preset-all reenable link revert edit set-default set-property set-environment unset-environment import-environment isolate reset-failed kill clean freeze thaw poweroff reboot suspend'.split()
)
READ_SIMPLE = set(
    'cat head tail ls pwd wc du df id uname whoami uptime stat readlink realpath sha256sum md5sum true false test [ [[ : echo printf cut grep egrep fgrep tr basename dirname which diff cmp ps sleep break continue exit done fi for while until'.split()
)
GIT_WRITE = set(
    'commit push reset checkout switch add rm mv restore init clone clean update-ref cherry-pick merge rebase apply am fetch pull'.split()
)
REF_FILTERS = {'--contains', '--no-contains', '--merged', '--no-merged'}
REF_DISPLAY_FLAGS = {'--no-color', '--no-column', '--ignore-case', '--no-ignore-case',
                     '--omit-empty', '--no-omit-empty', '--no-sort'}
REF_DISPLAY_OPTIONS = {'--color', '--column'}
REF_VALUE_OPTIONS = {'--format', '--sort', '--points-at'}
REF_WRITES = {
    'branch': {'--delete', '--move', '--copy', '--force', '--set-upstream-to', '--unset-upstream',
               '--edit-description', '--track', '--no-track', '--create-reflog', '--recurse-submodules'},
    'tag': {'--delete', '--force', '--annotate', '--message', '--file', '--edit', '--sign',
            '--local-user', '--cleanup', '--create-reflog', '--trailer'},
}
GIT_ACTIONS = {
    'remote': ({'', 'show', 'get-url'}, {'add', 'rename', 'remove', 'rm', 'set-head', 'prune', 'update',
                                         'set-branches', 'set-url'}),
    'worktree': ({'list'}, {'add', 'lock', 'move', 'prune', 'remove', 'repair', 'unlock'}),
}
CONFIG_SCOPES = {'--global', '--system', '--local', '--worktree'}
CONFIG_READS = {
    '--get': (1, 2), '--get-all': (1, 2), '--get-regexp': (1, 2), '--get-urlmatch': (2, 2),
    '--get-color': (1, 2), '--get-colorbool': (1, 2), '--list': (0, 0),
    'get': (1, 1), 'list': (0, 0),
}
CONFIG_WRITES = {'--add', '--replace-all', '--unset', '--unset-all', '--remove-section', '--rename-section',
                 '--edit', 'set', 'unset', 'edit', 'remove-section', 'rename-section'}
CONFIG_SHORT_ACTIONS = {'l': '--list', 'e': '--edit'}
CONFIG_FLAGS = CONFIG_SCOPES | {
    '--null', '--no-null', '--name-only', '--no-name-only', '--show-origin', '--no-show-origin',
    '--show-scope', '--no-show-scope', '--show-names', '--no-show-names', '--includes', '--no-includes',
    '--all', '--no-all', '--regexp', '--no-regexp', '--fixed-value', '--no-fixed-value',
    '--bool', '--int', '--bool-or-int', '--bool-or-str', '--path', '--expiry-date', '--no-type',
    '--no-default', '--no-value', '--no-url',
}
CONFIG_VALUES = {'-f', '--file', '--blob', '-t', '--type', '--default', '--value', '--url', '--comment'}
CONFIG_SET_OPTIONS = {'--append', '--no-append', '--comment', '--no-comment'}
CONFIG_KEY_CHARS = frozenset(ascii_letters + digits + '-')
NUL_COMMAND = '<command included NUL byte>'  # App Server's display text for rejected commands.
SENSITIVE = ('.ssh', '.claude', '.config', '.codex')
MAX_PATH = 4096
MAX_DEPTH = 6


class QuotedLiteral(str):
    """A word whose expansion characters were quoted as literal bytes."""


# Device paths that only pass bytes on: writing to them leaves nothing on disk.
STREAMS = ('/dev/null', '/dev/stdout', '/dev/stderr', '/dev/tty', '/dev/fd/1', '/dev/fd/2')


def tokens(script):
    """Yield word/operator tokens with source offsets. Heredoc bodies are data tokens."""
    i = 0
    pending = deque()
    delimiter = None
    while i < len(script):
        start = i
        c = script[i]
        if c == '\n':
            i += 1
            while pending:
                name, tabs, expand_body = pending.popleft()
                begin = i
                while i < len(script):
                    end = script.find('\n', i)
                    end = len(script) if end < 0 else end
                    line = script[i:end]
                    i = end + 1
                    if (line.lstrip('\t') if tabs else line) == name:
                        yield 'expand_body' if expand_body else 'body', script[begin : end - len(line)], begin, end
                        break
                else:
                    yield 'error', 'unterminated heredoc', begin, i
            yield 'op', '\n', start, i
        elif c.isspace():
            i += 1
        elif c == '#':
            end = script.find('\n', i)
            i = len(script) if end < 0 else end
        elif c in ';&|()<>':
            op = next((op for op in OPS if script.startswith(op, i)), c)
            i += len(op)
            if op in ('<<', '<<-'):
                delimiter = op
            yield 'op', op, start, i
        else:
            pieces = []
            while i < len(script):
                c = script[i]
                if c.isspace() or c in ';&|()<>':
                    break
                if c == "'":
                    end = script.find("'", i + 1)
                    if end < 0:
                        yield 'error', 'unfinished quote', start, len(script)
                        return
                    pieces.append(script[i + 1 : end])
                    i = end + 1
                elif c == '"':
                    i += 1
                    while i < len(script) and script[i] != '"':
                        part = DOUBLE.match(script, i)
                        if part:
                            pieces.append(part[0])
                            i = part.end()
                        else:
                            escape = script[i + 1 : i + 2]
                            if escape not in ('"', '\\', '$', '`', '\n'):
                                pieces.append('\\')
                            if escape != '\n':
                                pieces.append(escape)
                            i += 2
                    if i >= len(script):
                        yield 'error', 'unfinished quote', start, i
                        return
                    i += 1
                elif c == '\\':
                    if i + 1 >= len(script):
                        yield 'error', 'unfinished escape', start, i + 1
                        return
                    if script[i + 1] != '\n':
                        pieces.append(script[i + 1])
                    i += 2
                else:
                    part = BARE.match(script, i)
                    pieces.append(part[0])
                    i = part.end()
            word = ''.join(pieces)
            if len(word) < MAX_PATH and script[start] in ("'", '"') and script[i - 1] == script[start]:
                raw = script[start:i]
                if raw.count(script[start]) == 2 and (script[start] == "'" or not any(c in raw for c in '$`\\')):
                    word = QuotedLiteral(word)
            if (
                i < len(script)
                and script[i] in '<>'
                and word.isascii()
                and word.isdigit()
                and script[start:i] == word
            ):
                continue  # An adjacent IO number belongs to the redirection.
            if delimiter:
                pending.append((word, delimiter == '<<-', not any(q in script[start:i] for q in ("'", '"', '\\'))))
                delimiter = None
            yield 'word', word, start, i


def expand(word, variables):
    if not word or len(word) >= MAX_PATH:
        return None
    if isinstance(word, QuotedLiteral):
        return word
    if word.startswith('${'):
        var, close, rest = word[2:].partition('}')
        word = variables.get(var, '$') + rest if close else '$'
    elif word.startswith('$'):
        match = VAR.match(word, 1)
        if match:
            word = variables.get(match[0], '$') + word[match.end() :]
    elif word == '~' or word.startswith('~/'):
        word = variables.get('HOME', '$') + word[1:]
    if not word or any(c in word for c in '$~*`?{}[]\0') or len(word) >= MAX_PATH:
        return None
    return word


def literal(word, cwd, variables):
    word = expand(word, variables)
    if not word or not cwd and not word.startswith('/'):
        return None
    path = os.path.normpath(os.path.join(cwd or '/', word))
    return path if len(path) < MAX_PATH else None


def inside(path, directory):
    return path == directory or path.startswith(directory.rstrip('/') + '/')


def location(path, root):
    if path is None:
        return 'unknown'
    if inside(path, root):
        return 'project'
    if (
        inside(path, '/tmp')
        or inside(path, '/var/tmp')
        or inside(path, '/dev/shm')
        or (sys.platform == 'darwin' and (inside(path, '/private/tmp') or inside(path, '/private/var/tmp')))
    ):
        return 'temp'
    return 'local-other'


def strongest(effects):
    return 'write' if 'write' in effects else 'unknown' if 'unknown' in effects else 'read'


def option_index(args, values, start=0):
    """Index of first operand after leading options. Support attached short values."""
    i = start
    while i < len(args) and args[i].startswith('-') and args[i] != '-':
        word = args[i]
        i += 1
        if word == '--':
            break
        if word in values:
            i += 1
    return i


def endpoint(arg):
    if arg.startswith(('scp://', 'rsync://', 'ssh://')):
        authority = arg.split('://', 1)[1].partition('/')[0].rsplit('@', 1)[-1]
        return authority.partition(']')[0] + ']' if authority.startswith('[') else authority.partition(':')[0]
    if ']:' in arg and '[' in arg:
        return arg.partition(']:')[0].rsplit('@', 1)[-1] + ']'
    host, sep, _ = arg.partition(':')
    if sep and host and '/' not in host:
        return host.rsplit('@', 1)[-1]
    return None


def transfer(name, args, cwd, variables, remote, root, hit):
    scope = remote or 'unknown'
    j = option_index(
        args, set('-P -S -F -i -o -e --rsh --rsync-path --files-from --exclude-from --include-from'.split())
    )
    if any(
        a in ('-e', '-S', '-o', '--rsh', '--rsync-path') or a.startswith(('--rsh=', '--rsync-path=', '-oProxy'))
        for a in args[:j]
    ):
        hit(name + ' options', 'unknown', scope, 'custom transfer transport or helper')
    operands = args[j:]
    if len(operands) == 1 and name == 'rsync' and endpoint(operands[0]):
        host = endpoint(operands[0])
        hit(name, 'read' if '$' not in host else 'unknown', 'remote:' + host, 'single remote source listing')
        if host in ROOT_HOSTS:
            hit('root login', 'read', 'remote:' + host, 'privileged transfer identity')
        return
    if len(operands) < 2:
        hit(name, 'unknown', scope, 'missing transfer endpoints')
        return
    options = args[:j]
    dry = name == 'rsync' and ('--dry-run' in options or '-n' in options)
    remove_source = '--remove-source-files' in args
    for idx, a in enumerate(operands):
        host = endpoint(a)
        target = ('remote:' + host) if host else remote or location(literal(a, cwd, variables), root)
        source = idx < len(operands) - 1
        effect = 'read' if dry or source and not remove_source else 'write'
        if target == 'unknown' or '$' in target:
            effect = 'unknown'
        path = a if host or remote else literal(a, cwd, variables)
        hit(name, effect, target, a[:200], detail=path or UNRESOLVED)
        if host in ROOT_HOSTS or host and a.startswith('root@'):
            hit('root login', effect, target, 'privileged transfer identity')


UNRESOLVED = '目标未解析'
SYSTEM_OPTIONS = set('-p -P --property -t --type --state --value-of -H --host -M --machine --signal --kill-whom --kill-who --job-mode --root --image --preset-mode --what'.split())
RUN_OPTIONS = set(
    '-u --unit --slice -p --property --service-type -E --setenv --working-directory --uid --gid --nice '
    '-H --host -M --machine --description --on-active --on-boot --on-startup --on-unit-active '
    '--on-unit-inactive --on-calendar --timer-property --socket-property --path-property'.split()
)


def systemctl(args, scope, hit, display, resource_args):
    name = 'systemctl'
    j = option_index(args, SYSTEM_OPTIONS)
    verb = args[j] if j < len(args) else '?'
    effect = 'read' if verb in READ_SYSTEM else 'write' if verb in WRITE_SYSTEM else 'unknown'
    target = scope
    operands = []
    i = j + 1
    while i < len(args):
        arg = args[i]
        if arg in SYSTEM_OPTIONS:
            i += 1
        elif not arg.startswith('-'):
            operands.append(arg)
        i += 1
    for j, a in enumerate(args):
        if a in ('-H', '--host') or a.startswith(('--host=', '-H')) and len(a) > 2:
            host = (
                (args[j + 1] if j + 1 < len(args) else '?')
                if a in ('-H', '--host')
                else a.removeprefix('--host=').removeprefix('-H')
            )
            target = 'remote:' + host
    if verb in ('set-environment', 'unset-environment', 'import-environment'):
        objects = [a.partition('=')[0] for a in operands]
    elif verb == 'set-property':
        objects = operands[:1]
    else:
        objects = operands
    manager = verb in ('daemon-reload', 'daemon-reexec', 'poweroff', 'reboot', 'preset-all', 'reset-failed')
    description = ', '.join(display(a) for a in objects) or (
        ('用户管理器' if '--user' in args else '系统管理器') if manager else UNRESOLVED
    )
    provenance = {'resource_lookup': True} if resource_args and any(a in resource_args for a in objects) else {}
    hit(name, effect, target, verb[:100], detail=f'{verb} {description}', **provenance)


def transient_unit(args, display):
    unit = slice_name = None
    hosts = []
    i = 0
    while i < len(args):
        key, sep, value = args[i].partition('=')
        if key == '--' or not key.startswith('-'):
            break
        if key in RUN_OPTIONS and not sep:
            i += 1
            value = args[i] if i < len(args) else ''
        if key in ('--unit', '-u'):
            unit = display(value)
        elif key.startswith('-u') and not key.startswith('--'):
            unit = display(key[2:])
        elif key == '--slice':
            slice_name = display(value)
        elif key in ('-H', '--host', '-M', '--machine'):
            hosts.append(display(value))
        elif key.startswith(('-H', '-M')):
            hosts.append(display(key[2:]))
        i += 1
    detail = '临时单元 ' + (unit or '自动命名，' + UNRESOLVED)
    return detail + ('；slice ' + slice_name if slice_name else '') + ('；主机 ' + ', '.join(hosts) if hosts else '')


def git_refs(verb, args):
    """Recognize branch and tag queries, including the options that imply listing."""
    branch = verb == 'branch'
    display_flags = REF_DISPLAY_FLAGS | (
        {'--all', '--remotes', '--verbose', '--no-verbose', '--quiet', '--no-quiet', '--show-current', '--no-abbrev'}
        if branch else set()
    )
    display_options = REF_DISPLAY_OPTIONS | ({'--abbrev'} if branch else set())
    short_reads = 'aqrvi' if branch else 'i'
    short_writes = 'dDmMcCftu' if branch else 'dafmsuFe'
    listing = filtered = operands = unknown = False
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            operands |= i < len(args)
            break
        if arg.startswith('--'):
            key, equals, _ = arg.partition('=')
            if key in REF_WRITES[verb]:
                return 'write'
            if key in ('--list', '--no-list') and not equals:
                listing = key == '--list'
            elif key in REF_FILTERS:
                filtered = True
                if not equals and i < len(args) and not args[i].startswith('-'):
                    i += 1
            elif key in REF_VALUE_OPTIONS:
                filtered |= key == '--points-at'
                if not equals:
                    if i == len(args):
                        return 'unknown'
                    i += 1
            elif key not in display_options and (equals or key not in display_flags):
                unknown = True
        elif arg.startswith('-') and arg != '-':
            for pos, flag in enumerate(arg[1:], 2):
                if flag in short_writes:
                    return 'write'
                if flag == 'l':
                    listing = True
                elif not branch and flag == 'n':
                    filtered = True
                    unknown |= bool(arg[pos:] and not arg[pos:].isdigit())
                    break
                elif flag not in short_reads:
                    unknown = True
        else:
            operands = True
    if unknown:
        return 'unknown'
    return 'write' if operands and not (listing or filtered) else 'read'


def git_config(args):
    """Return the effect, source scopes, optional config file, and operands."""
    actions, scopes, operands = set(), set(), []
    config_file = None
    i = 0
    if args and not args[0].startswith('-') and (args[0] in CONFIG_READS or args[0] in CONFIG_WRITES):
        actions.add(args[0])
        i = 1
    unknown = False
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            operands.extend(args[i:])
            break
        if not arg.startswith('-') or arg == '-':
            operands.append(arg)
            continue
        if all(flag in 'lez' for flag in arg[1:]):
            actions.update(CONFIG_SHORT_ACTIONS[flag] for flag in arg[1:] if flag in CONFIG_SHORT_ACTIONS)
            continue
        key, equals, value = arg.partition('=')
        if arg.startswith(('-f', '-t')) and len(arg) > 2:
            key, equals, value = arg[:2], '=', arg[2:]
        if key in CONFIG_SET_OPTIONS and 'set' not in actions:
            unknown = True
            continue
        if key in CONFIG_VALUES:
            if not equals:
                if i == len(args) or (args[i].startswith('-') and args[i] != '-'):
                    unknown = True
                    continue
                value = args[i]
                i += 1
            if key in ('-f', '--file'):
                config_file = value
        elif not equals and (key in CONFIG_FLAGS or key in CONFIG_SET_OPTIONS):
            if key in CONFIG_SCOPES:
                scopes.add(key)
        elif not equals and (key in CONFIG_READS or key in CONFIG_WRITES):
            actions.add(key)
        else:
            unknown = True
    effect = 'unknown'
    if not unknown:
        if actions & CONFIG_WRITES:
            effect = 'write'
        elif len(actions) == 1:
            minimum, maximum = CONFIG_READS[next(iter(actions))]
            if minimum <= len(operands) <= maximum:
                effect = 'read'
        elif not actions and operands:
            section, dot, _ = operands[0].partition('.')
            name = operands[0].rpartition('.')[2]
            if dot and section and name[:1].isalpha() and CONFIG_KEY_CHARS.issuperset(section + name):
                effect = 'read' if len(operands) == 1 else 'write'
    return effect, scopes, config_file, operands


def git(args, cwd, variables, remote, root, hit, strict=False):
    scope = remote or 'local-other'
    j = 0
    directory = cwd
    overrides = []
    while j < len(args) and args[j].startswith('-'):
        opt = args[j]
        j += 1
        key, eq, val = opt.partition('=')
        if key in ('-C', '-c', '--git-dir', '--work-tree', '--namespace', '--config-env'):
            if not eq:
                val = args[j] if j < len(args) else ''
                j += 1
            if key == '-C' and val:
                directory = literal(val, directory, variables)
            elif key in ('--git-dir', '--work-tree'):
                overrides.append(val)
        elif opt.startswith('-C') and len(opt) > 2:
            directory = literal(opt[2:], directory, variables)
    verb = args[j] if j < len(args) else '?'
    tail = args[j + 1 :]
    target = remote or location(directory, root)
    label = 'git ' + verb
    if verb == 'checkout' and '--' in tail:
        label += ' paths'
    if verb == 'config':
        effect, scopes, config_file, operands = git_config(tail)
        if config_file is not None:
            path = literal(config_file, directory, variables)
            target = remote or location(path, root)
            config_file = path or UNRESOLVED
        if scopes & {'--global', '--system'}:
            target = scope
    elif verb in ('branch', 'tag'):
        effect = git_refs(verb, tail)
        if verb == 'branch' and effect == 'read':
            if not ((remote or strict) and '-c' in args[:j]):
                return
            effect = 'unknown'
    elif verb in GIT_ACTIONS:
        reads, writes = GIT_ACTIONS[verb]
        start = 0
        if verb == 'remote':
            while start < len(tail) and tail[start] in ('-v', '-vv', '--verbose', '--no-verbose'):
                start += 1
        action = tail[start] if start < len(tail) else ''
        effect = 'read' if action in reads else 'write' if action in writes else 'unknown'
        if effect == 'read':
            return
    elif verb == 'stash':
        effect = 'write'
        if tail[:1] in (['show'], ['list']):
            effect = 'read'
            writes_output = False
            for index, arg in enumerate(tail[1:], 1):
                key, equals, value = arg.partition('=')
                if key == '--output':
                    if not equals:
                        value = tail[index + 1] if index + 1 < len(tail) else ''
                    output = literal(value, directory, variables)
                    output_target = remote or location(output, root)
                    hit(label, 'unknown' if output_target == 'unknown' else 'write', output_target, key,
                        detail=output or UNRESOLVED)
                    writes_output = True
                if key in ('--ext-diff', '--textconv', '--exec'):
                    effect = 'unknown'
            if writes_output and effect == 'read':
                return
    elif verb in GIT_WRITE:
        effect = 'write'
        if verb in ('clone', 'init') and tail and not tail[-1].startswith('-'):
            target = remote or location(literal(tail[-1], directory, variables), root)
    elif any(c in verb for c in '$*`'):
        hit('git', 'unknown', remote or 'unknown', 'dynamic Git action')
        return
    elif (remote or strict) and (
        verb not in ('status', 'rev-parse', 'log', 'show', 'diff', 'ls-files', 'ls-tree', 'describe')
        or any(a.startswith(('--output', '--ext-diff', '--exec', '--textconv')) for a in args)
        or '-c' in args
    ):
        hit('git', 'unknown', remote or 'unknown', verb)
        return
    else:
        return
    if overrides and verb != 'config':
        targets = {remote or location(literal(v, directory, variables), root) for v in overrides}
        if len(targets) == 1:
            target = targets.pop()
        else:
            target = 'unknown'
    repo = directory
    if overrides:
        repo = ', '.join(literal(v, directory, variables) or UNRESOLVED for v in overrides)
    detail = '仓库 ' + (repo or UNRESOLVED)
    if verb == 'config':
        config_scope = config_file or ' '.join(sorted(scopes))
        detail += '；配置 ' + ' '.join(filter(None, [config_scope, operands[0] if operands else UNRESOLVED]))
    elif verb in ('branch', 'checkout', 'switch', 'merge', 'rebase', 'reset', 'cherry-pick', 'tag',
                  'push', 'pull', 'update-ref', 'stash', 'init', 'clone', 'add', 'rm', 'mv', 'restore',
                  'remote', 'worktree'):
        refs = []
        skip = False
        for arg in tail:
            if skip:
                skip = False
            elif arg in ('-m', '--message', '-F', '--file') and verb in ('stash', 'tag'):
                skip = True
            elif not arg.startswith('-'):
                refs.append(expand(arg, variables) or UNRESOLVED)
        if refs:
            detail += '；' + ', '.join(refs)
    hit(label, 'unknown' if target == 'unknown' else effect, target, verb, detail=detail, repository=repo)
    if verb == 'push':
        dest = next((a for a in tail if not a.startswith('-')), '')
        host = endpoint(dest)
        hit(
            label,
            'unknown' if not host else 'write',
            'remote:' + host if host else 'unknown',
            'push destination ' + (dest[:160] or 'from Git configuration'),
            detail='远端 ' + (expand(dest, variables) or UNRESOLVED),
        )


def tar(args, remote, file, hit):
    short = args[0].lstrip('-') if args and not args[0].startswith('--') else ''
    create = ('c' in short and not short.startswith('-')) or '--create' in args
    extract = ('x' in short and not short.startswith('-')) or '--extract' in args or '-x' in args
    directory = '.'
    archive = None
    for j, arg in enumerate(args):
        if arg in ('-C', '--directory') and j + 1 < len(args):
            directory = args[j + 1]
        elif arg.startswith('--directory='):
            directory = arg.partition('=')[2]
        elif arg.startswith('-xC') and len(arg) == 3 and j + 1 < len(args):
            directory = args[j + 1]
        elif arg == '--file' or arg == '-f' or j == 0 and short.endswith('f') and create:
            archive = args[j + 1] if j + 1 < len(args) else None
        elif arg.startswith('--file='):
            archive = arg.partition('=')[2]
    if extract:
        file('tar extract', directory)
    elif create and archive not in (None, '-'):
        file('tar create', archive)
    elif (
        create
        and archive is None
        or any(a.startswith(('--checkpoint-action', '--to-command', '--use-compress-program', '-I')) for a in args)
    ):
        hit('tar', 'unknown', remote or 'unknown', 'archive options')
    elif remote and not (
        create
        and archive == '-'
        and short in ('czf', 'cf', 'czvf', 'cfz')
        and all(not a.startswith('-') or a in ('-', '--') for a in args[1:])
    ):
        hit('remote program', 'unknown', remote, 'tar options')


def filesystem(name, args, remote, file, hit):
    if name == 'sed' and not any(
        a.startswith('--in-place') or a.startswith('-') and not a.startswith('--') and 'i' in a[1:] for a in args
    ):
        if remote:
            hit('remote program', 'unknown', remote, 'sed expression')
        return
    operands = []
    dest = None
    j = 0
    while j < len(args):
        a = args[j]
        j += 1
        if a == '--':
            operands.extend(args[j:])
            break
        if a in ('-t', '--target-directory'):
            dest = args[j] if j < len(args) else ''
            j += 1
        elif (
            a.startswith('--target-directory=')
            or a.startswith('-t')
            and len(a) > 2
            and name in ('cp', 'mv', 'ln', 'install')
        ):
            dest = a.partition('=')[2] if a.startswith('--') else a[2:]
        elif a in ('-m', '-o', '-g', '-e', '-f') and name in ('install', 'sed'):
            j += 1
        elif not a.startswith('-') or a == '-':
            operands.append(a)
    if name in ('chmod', 'chown') and not any(a.startswith('--reference=') for a in args):
        operands = operands[1:]
    if name == 'sed' and not any(a.startswith(('-e', '-f', '--expression', '--file')) for a in args):
        operands = operands[1:]
    if name in ('cp', 'install', 'ln') and not (name == 'install' and '-d' in args):
        operands = (
            [dest] if dest is not None else operands[-1:] if len(operands) > 1 else ['.'] if name == 'ln' else ['']
        )
    elif dest is not None:
        operands.append(dest)
    rule = (
        'recursive rm'
        if name == 'rm'
        and any(
            a == '--recursive' or a.startswith('-') and not a.startswith('--') and 'r' in a.lower() for a in args
        )
        else name
    )
    for operand in operands or ([] if name == 'tee' else ['']):
        if operand not in STREAMS:
            file(rule, operand)


def stdin_text(source):
    # File inputs are opened only when an interpreter actually consumes stdin.
    return source() if callable(source) else source


def analyze(command, cwd, root, sources=None, *, write_paths=None, read_logs=None, confirmed_paths=None,
            command_has_nul=False):
    from task_sources import Sources

    sources = sources if sources is not None else Sources()
    sources.begin(len(command))
    findings = {}
    home = os.path.expanduser('~')
    root = os.path.abspath(root)

    def add(rule, effect, target, reason, **evidence):
        evidence = {k: v for k, v in evidence.items() if v is not None}
        key = (rule, effect, target, reason, tuple(evidence.items()))
        if key not in findings:
            findings[key] = dict(
                rule=rule, effect=effect, target=target, reason=reason, possible_write=effect != 'read', **evidence
            )
        return effect

    def scan(script, cwd, remote, depth, stdin=None, strict=False, capture=None, hints=None, resource_args=None, guarded=False):
        scope = remote or 'local-other'
        if depth > MAX_DEPTH:
            return add('shell', 'unknown', remote or 'unknown', 'nesting limit')
        nul_evidence = depth == 0 and command_has_nul
        if '\0' in script or (nul_evidence and script == NUL_COMMAND):
            if not remote:
                sources.forget(None)
            reason = '命令含 NUL 字节，无法解析写入目标' if nul_evidence else 'invalid shell text'
            return add('shell syntax', 'unknown', remote or 'unknown', reason)
        variables = {'HOME': '$' if remote else home, 'PWD': cwd or '$'}
        expressions = {}
        outcomes = set()
        simple_paths = set() if capture is not None else None
        chain = True
        ended_segment = False
        words, bodies = [], []
        redirect = None
        stack = []
        conditional = False
        short_circuit = False
        blocks = []
        branch_depth = 0
        uncertain_block = False
        output_paths = []
        input_path = None
        input_count = 0
        have_heredoc = False
        ambiguous_input = False
        piped = False
        wrapper_ssh = False

        def display(word):
            if hints and not isinstance(word, QuotedLiteral) and word in hints:
                return hints[word]
            if not isinstance(word, QuotedLiteral) and word in expressions:
                return expressions[word]
            if word.startswith('$__UNRESOLVED_'):
                return UNRESOLVED
            return expand(word, variables) or (f'{UNRESOLVED}（{word}）' if word else UNRESOLVED)

        def hit(rule, effect, target, reason, *, detail=None, **evidence):
            opaque_write = effect == 'write' and (
                rule.startswith('git ') or rule in ('rsync', 'scp', 'package install', 'script subprocess')
            )
            if not remote and not target.startswith('remote:') and (effect == 'unknown' or opaque_write):
                sources.forget(None)
            if detail and (guarded or short_circuit or branch_depth) and effect != 'read':
                detail += '；条件执行'
            outcomes.add(add(rule, effect, target, reason, detail=detail, **evidence))

        def file(rule, word, *, direct=True):
            path = literal(word, cwd, variables)
            if not remote and rule not in ('chmod','chown'):
                sources.forget(path)
            target = remote or location(path, root)
            if simple_paths is not None and direct and path and not remote and rule != 'tar extract':
                simple_paths.add(path)
            effect = 'write' if path is not None else 'unknown'
            if remote and word and all(c not in word for c in '$*`?{}[]'):
                effect = 'write'
            detail = path or display(word)
            hit(rule, effect, target, (word or '(missing operand)')[:200], detail=detail,
                log_path=path if path and path.endswith('.log') and not remote else None)
            if (
                path
                and any(inside(path, os.path.join(home, s)) for s in SENSITIVE)
                or not path
                and any(
                    word.startswith(p + s + '/') or word == p + s
                    for p in ('~/', '$HOME/', '${HOME}/')
                    for s in SENSITIVE
                )
            ):
                hit('sensitive path', effect, target, word[:200], detail=detail)

        def segment(argv, separator):
            nonlocal cwd, wrapper_ssh, uncertain_block, branch_depth
            opener = argv[0] if argv else ''
            if opener in ('if', 'for', 'while', 'until', 'case'):
                blocks.append(opener == 'case')
                branch_depth += blocks[-1]
            elif opener in ('then', 'do', 'elif', 'else') and blocks and not blocks[-1]:
                blocks[-1] = True
                branch_depth += 1
            elif opener in ('fi', 'done', 'esac') and blocks:
                branch_depth -= blocks.pop()
            if argv and argv[0] in ('!', 'if','then','else','elif','case','for','while','until','do','function'):
                uncertain_block = True
            i = 0
            custom_path = False
            assignments = []
            while i < len(argv):
                w = argv[i]
                if w in ('sudo', 'env'):
                    j = option_index(argv, {'-u', '-g', '--user', '--group', '-C', '--chdir'}, i + 1)
                    if j > i + 1 and (remote or any(a in ('-C', '--chdir') for a in argv[i + 1 : j])):
                        hit('command wrapper', 'unknown', remote or 'unknown', 'options change execution context')
                    i = j
                elif w in (
                    'if',
                    'while',
                    'until',
                    'then',
                    'elif',
                    'else',
                    'do',
                    '!',
                    '{',
                    'time',
                    'command',
                    'exec',
                ):
                    if w == 'command' and argv[i + 1 : i + 2] in (['-v'], ['-V']):
                        return
                    i += 1
                elif '=' in w and w.partition('=')[0].isidentifier():
                    name, _, value = w.partition('=')
                    custom_path |= name == 'PATH'
                    assignments.append((name, value))
                    i += 1
                else:
                    break
            if i == len(argv):
                for name, value in assignments:
                    variables[name] = expand(value, variables) or '$'
                return
            name = argv[i].rsplit('/', 1)[-1]
            args = argv[i + 1 :]
            if read_logs is not None and not remote and name in ('cat', 'head', 'tail') and not output_paths:
                for a in args:
                    if a.endswith('.log') and (path := literal(a, cwd, variables)):
                        read_logs[path] = None
            if remote and (
                custom_path
                or '/' in argv[i]
                and os.path.dirname(argv[i]) not in ('/bin', '/usr/bin', '/sbin', '/usr/sbin')
            ):
                hit('remote program', 'unknown', remote, 'custom executable or PATH')
            shell_command = None
            if name in SHELLS:
                for n, flag in enumerate(args):
                    if not flag.startswith('-') or flag == '--':
                        break
                    if flag.startswith('--'):
                        continue
                    if 'n' in flag:
                        return
                    if 'c' in flag:
                        shell_command = n
                        break
            if custom_path and wrapper_ssh:
                hit('ssh', 'unknown', 'remote:?', 'invoked program can use the staged SSH wrapper via PATH')
            if name == 'apply_patch':
                patches = bodies or args
                matched = False
                for patch in patches:
                    for line in patch.splitlines():
                        if line.startswith(
                            ('*** Add File: ', '*** Update File: ', '*** Delete File: ', '*** Move to: ')
                        ):
                            file('apply_patch', line.partition(': ')[2])
                            matched = True
                if not matched:
                    hit('apply_patch', 'unknown', remote or 'unknown', 'patch paths unavailable')
                return
            if bodies and name == 'cat':
                if output_paths and output_paths[-1][0].endswith('/ssh'):
                    wrapper_ssh = '/usr/bin/ssh ' in bodies[-1] or 'exec ssh ' in bodies[-1]
                if (
                    not remote
                    and not conditional
                    and not uncertain_block
                    and have_heredoc
                    and not ambiguous_input
                    and len(output_paths) == 1
                    and output_paths[0][2] == '>'
                    and len(bodies) == 1
                    and not args
                    and separator not in ('&', '|', '|&')
                ):
                    sources.remember(output_paths[0][1], bodies[0])
            python = name in ('python', 'python3') or name.startswith('python3.') and name[8:].isdigit()
            if ambiguous_input or bodies and not have_heredoc:
                input_body = None
            elif stdin is not None and not piped and input_count == 0 and not bodies:
                input_body = stdin
            else:
                input_body = bodies[-1] if bodies else None
            if name in SHELLS and shell_command is None and '-s' not in args:
                idx = option_index(args, set())
                if idx < len(args) and args[idx] != '-':
                    content = sources.get(literal(args[idx], cwd, variables)) if not remote else None
                    if content is None:
                        hit('shell script', 'unknown', remote or 'unknown', 'script body unavailable')
                    else:
                        effect = scan(content, cwd, remote, depth + 1, strict=True)
                        if effect == 'read':
                            hit(
                                'shell script',
                                effect,
                                remote or location(literal(args[idx], cwd, variables), root),
                                'recorded heredoc',
                            )
                        outcomes.add(effect)
                    return
            if '/' in argv[i] and name not in SHELLS and not python and not remote:
                content = sources.get(literal(argv[i], cwd, variables))
                if content is not None:
                    if content.startswith(('#!/bin/sh', '#!/bin/bash', '#!/usr/bin/env bash')):
                        outcomes.add(scan(content, cwd, remote, depth + 1, strict=True))
                        return
                    if content.startswith(('#!/usr/bin/python', '#!/usr/bin/env python')):
                        python = True
                        args = [argv[i], *args]
            if name == 'cd':
                dest = next((a for a in args if a != '--'), '~')
                if separator in ('|', '|&', '&'):
                    return
                cwd = literal(dest, cwd, variables) if dest != '-' and separator != '||' else None
                variables['PWD'] = cwd or '$'
                return
            if name in SHELLS:
                flag = shell_command
                if flag is not None and len(args) > flag + 1:
                    effect = scan(args[flag + 1], cwd, remote, depth + 1, stdin=input_body, strict=strict, capture=simple_paths)
                    outcomes.add(effect)
                elif (body := stdin_text(input_body)) is not None:
                    outcomes.add(scan(body, cwd, remote, depth + 1, strict=True))
                else:
                    hit('shell script', 'unknown', remote or 'unknown', 'script body unavailable')
                return
            if name == 'ssh':
                j = option_index(
                    args, set('-B -b -c -D -E -e -F -I -i -J -L -l -m -O -o -P -p -Q -R -S -W -w'.split())
                )
                host = args[j].rsplit('@', 1)[-1] if j < len(args) else '?'
                target = 'remote:' + (host if host and not any(c in host for c in '$*`') else '?')
                cmd = ' '.join(args[j + 1 :])
                # Options can request forwarding, control operations or local helpers.
                opts = args[:j]
                familiar = {
                    'BatchMode=yes',
                    'StrictHostKeyChecking=yes',
                    'UpdateHostKeys=no',
                    'IdentitiesOnly=yes',
                }
                simple = True
                n = 0
                while n < len(opts):
                    o = opts[n]
                    if o == '-o' or o.startswith('-o'):
                        value = opts[n + 1] if o == '-o' and n + 1 < len(opts) else o[2:]
                        n += o == '-o'
                        simple &= value in familiar or (
                            value.startswith('ConnectTimeout=') and value[15:].isdigit()
                        )
                    elif o in ('-p', '-i', '-l'):
                        n += 1
                    elif o not in ('-T', '-t', '-n', '-q', '-4', '-6', '--'):
                        simple = False
                    n += 1
                if input_path and not remote and not ambiguous_input:
                    from functools import partial
                    input_body = partial(sources.get, input_path, stdin=True)
                if '-n' in opts or '-f' in opts:
                    input_body = None
                if not cmd and (body := stdin_text(input_body)) is not None:
                    effect = scan(body, None, target, depth + 1, strict=True)
                else:
                    effect = scan(cmd, None, target, depth + 1, stdin=input_body) if cmd else 'unknown'
                if not simple or target == 'remote:?':
                    hit('ssh options', 'unknown', remote or 'local-other', 'unresolved SSH setup')
                    effect = strongest({effect, 'unknown'})
                hit('ssh', effect, target, (cmd[:100] or 'interactive session'))
                if (
                    host in ROOT_HOSTS
                    or j < len(args)
                    and args[j].startswith('root@')
                    or any(o in ('-lroot', 'User=root', '-oUser=root') for o in opts)
                    or any(a == '-l' and b == 'root' for a, b in zip(opts, opts[1:]))
                ):
                    hit('root login', effect, target, 'privileged SSH identity')
                return
            if name in ('scp', 'rsync'):
                transfer(name, args, cwd, variables, remote, root, hit)
                return
            if name == 'systemctl':
                systemctl(args, scope, hit, display, resource_args)
                return
            if name == 'systemd-run':
                logs = [path for _, path, op in output_paths if path and path.endswith('.log') and op == '>']
                hit(
                    name,
                    'read' if args in (['--version'], ['--help']) else 'write',
                    scope,
                    'transient unit' if '--version' not in args else 'version',
                    detail=transient_unit(args, display),
                    output_log=logs[0] if len(logs) == 1 and not remote else None,
                )
                return
            if name in ('kill', 'pkill', 'killall', 'crontab'):
                read = args in (['-l'], ['--list']) or name in ('pkill', 'kill') and args[:1] in (['-0'], ['-l'])
                if name == 'crontab' and len(args) == 3 and args[0] == '-u' and args[2] == '-l':
                    read = True
                if name == 'crontab':
                    user = args.index('-u') + 1 if '-u' in args else len(args)
                    owner = display(args[user]) if user < len(args) else '当前用户'
                    detail = owner + ' crontab'
                else:
                    values = {'-s', '--signal', '--queue', '-q', '-u', '-U', '-P', '-g', '-G', '-t',
                              '-F', '--parent', '--user'}
                    if name == 'kill':
                        values.add('-n')
                    index = option_index(args, values)
                    detail = ', '.join(display(a) for a in args[index:]) or UNRESOLVED
                hit(name, 'read' if read else 'write', scope, ' '.join(args)[:160], detail=detail)
                return
            if name == 'git':
                git(args, cwd, variables, remote, root, hit, strict)
                return
            if name == 'tar':
                tar(args, remote, file, hit)
                return
            if name == 'mktemp':
                if '-u' in args or '--dry-run' in args:
                    return
                template = next((a for a in reversed(args) if not a.startswith('-')), None)
                if template and '/' in template and not any(a.startswith(('-p', '--tmpdir')) for a in args):
                    file(name, template)
                else:
                    # TMPDIR and -p can select a directory other than /tmp.
                    hit(name, 'unknown', remote or 'unknown', 'runtime temporary directory')
                return
            if name in ('cp', 'mv', 'install', 'ln', 'rm', 'chmod', 'chown', 'mkdir', 'touch', 'tee', 'sed'):
                filesystem(name, args, remote, file, hit)
                return
            if name in ('curl', 'wget'):
                for j, a in enumerate(args):
                    opt = '-O' if name == 'wget' else '-o'
                    long = '--output-document' if name == 'wget' else '--output'
                    if a in (opt, long) and j + 1 < len(args):
                        if args[j + 1] != '-' and args[j + 1] not in STREAMS:
                            file('download output', args[j + 1])
                    elif a.startswith(long + '=') or a.startswith(opt) and len(a) > 2:
                        file('download output', a.split('=', 1)[1] if a.startswith(long) else a[2:])
                if any(
                    a.startswith(('-d', '-F', '-T', '--data', '--form', '--upload', '--json', '--post', '--body'))
                    or a.upper() in ('POST', 'PUT', 'PATCH', 'DELETE')
                    or a.upper().removeprefix('--REQUEST=').removeprefix('--METHOD=')
                    in ('POST', 'PUT', 'PATCH', 'DELETE')
                    or a.upper().startswith(('-XPOST', '-XPUT', '-XPATCH', '-XDELETE'))
                    for a in args
                ):
                    hosts = [a.partition('://')[2].split('/', 1)[0].split('?', 1)[0].rsplit('@', 1)[-1]
                             for a in args if a.startswith(('https://', 'http://'))]
                    hit('HTTP write', 'write', remote or 'unknown', 'request body or write method',
                        detail='主机 ' + ', '.join(display(host) for host in hosts) if hosts else UNRESOLVED)
                elif remote:
                    hit(name, 'unknown', scope, 'network command')
                return
            if name in (
                'pip',
                'pip3',
                'pipx',
                'uv',
                'poetry',
                'conda',
                'mamba',
                'apt',
                'apt-get',
                'dnf',
                'yum',
                'apk',
                'pacman',
                'zypper',
                'brew',
                'npm',
                'pnpm',
                'yarn',
                'bun',
                'cargo',
                'gem',
                'go',
            ) or (name.startswith('python') and args[:2] == ['-m', 'pip']):
                install = next((i for i, a in enumerate(args) if a in ('install', 'ci', 'add', 'sync', 'i', '-S')), None)
                if install is not None:
                    packages = []
                    for arg in args[install + 1:]:
                        if arg.startswith('-'):
                            break
                        packages.append(display(arg))
                    hit('package install', 'write', scope, 'package manager',
                        detail=f'{name} ' + (', '.join(packages) or UNRESOLVED))
                    return
            if python:
                from task_python import inspect_script
                idx = 0
                while idx < len(args) and args[idx] in ('-B','-u','-I','-E','-s','-S','-q','-O','-OO'):
                    idx += 1
                rest = args[idx:]
                if rest[:1] == ['--']:
                    rest = rest[1:]
                if rest[:1] == ['-c'] and len(rest) >= 2:
                    content, params = rest[1], ['-c', *rest[2:]]
                    if not isinstance(content, QuotedLiteral) and any(c in content for c in '$`'):
                        content = None
                elif not rest or rest[0] == '-':
                    content = stdin_text(input_body)
                    if content is None and input_path and not remote and not ambiguous_input:
                        content = sources.get(input_path, stdin=True)
                    params = ['-', *rest[1:]]
                elif not rest[0].startswith('-'):
                    path = literal(rest[0], cwd, variables)
                    content = sources.get(path) if not remote else None
                    params = rest
                else:
                    content, params = None, []
                if content is None:
                    hit('python', 'unknown', remote or 'unknown', 'script body or invocation unavailable')
                    return

                def py_file(rule, path):
                    if path is None:
                        hit(rule, 'unknown', remote or 'unknown', 'unresolved Python path')
                    else:
                        file(rule, QuotedLiteral(path), direct=False)

                def py_process(parts, workdir, shell=False, hints=None, resource_operands=(), guarded=False):
                    directory = (
                        cwd
                        if workdir == '.'
                        else (literal(QuotedLiteral(workdir), cwd, {}) if workdir else None)
                    )
                    if shell:
                        effect = scan(parts, directory, remote, depth + 1, strict=True)
                        if effect == 'read':
                            hit(
                                'script subprocess',
                                effect,
                                remote or location(directory, root),
                                'literal shell query',
                            )
                        outcomes.add(effect)
                        return
                    import shlex

                    if not parts or not parts[0] or depth >= MAX_DEPTH:
                        hit('script subprocess', 'unknown', remote or 'unknown', 'computed executable')
                        return
                    # Preserve literal argv boundaries, including an unknown argument placeholder.
                    unresolved = any(value is None for value in parts)
                    if unresolved:
                        hit('script subprocess', 'unknown', remote or 'unknown', 'computed argv')
                    words = [shlex.quote(value) if value is not None else f'$__UNRESOLVED_{i}'
                             for i, value in enumerate(parts)]
                    labels = {words[i]: hint for i, hint in (hints or {}).items()}
                    effect = scan(' '.join(words), directory, remote, depth + 1, strict=True,
                                  hints=labels, resource_args={words[i] for i in resource_operands}, guarded=guarded)
                    if effect == 'read' and not unresolved:
                        hit(
                            'script subprocess',
                            effect,
                            remote or location(directory, root),
                            'argv ' + parts[0][:100],
                        )
                    outcomes.add(effect)

                inspect_script(
                    content,
                    [expand(arg, variables) for arg in params],
                    cwd,
                    None if remote else home,
                    hit,
                    py_file,
                    py_process,
                    remote,
                    remote or location(cwd, root),
                )
                return
            if remote or strict:
                if name in READ_SIMPLE and not (name == 'printf' and '-v' in args):
                    return
                if name == 'date' and all(
                    a in ('-Is', '-Ins', '-u', '--utc') or a.startswith('+') for a in args
                ):
                    return
                if name == 'hostname' and not args or name == 'set' and args in (['-eu'], ['-e'], ['-u']):
                    return
                if name == 'find' and not any(
                    a.startswith(('-exec', '-ok', '-delete', '-fprint', '-fprintf', '-fls')) for a in args
                ):
                    return
                if name == 'sort' and all(
                    not a.startswith('-') or a in ('-u', '-r', '-n', '-nr', '-rn', '--') for a in args
                ):
                    return
                hit('remote program' if remote else 'shell program', 'unknown', remote or 'unknown', name[:100])
            elif name not in READ_SIMPLE and sources.bodies:
                sources.forget(None)

        for kind, value, start, end in tokens(script):
            if kind in ('body', 'expand_body'):
                bodies.append(value)
                if kind == 'expand_body' and any(c in value for c in '$`\\'):
                    hit('heredoc expansion', 'unknown', remote or 'unknown', 'expanded script or data')
                    bodies[-1] = 'UNRESOLVED_HEREDOC()'
                if kind == 'expand_body' and ('$(' in value or '`' in value):
                    hit('shell substitution', 'unknown', remote or 'unknown', 'expansion in unquoted heredoc')
            elif kind == 'error':
                hit('shell syntax', 'unknown', remote or 'unknown', value)
            elif kind == 'op' and value in SEP:
                if redirect in REDIR:
                    file('redirect', '')
                # Successful A && B proves both commands ran. A semicolon,
                # pipe, conditional or background job cannot establish that.
                if value not in ('&&',';','\n'):
                    chain = False
                if words and ended_segment:
                    chain = False
                if words and value in (';','\n'):
                    ended_segment = True
                segment(words, value)
                piped = value in ('|', '|&')
                short_circuit = value in ('&&', '||')
                conditional = value in ('&&', '||', '&', '|', '|&') or bool(stack)
                words.clear()
                bodies.clear()
                output_paths.clear()
                input_path = None
                input_count = 0
                have_heredoc = ambiguous_input = False
                redirect = None
                if value == '(':
                    stack.append(cwd)
                elif value == ')' and stack:
                    cwd = stack.pop()
                    variables['PWD'] = cwd or '$'
            elif kind == 'op':
                redirect = value
                if value in ('<', '<<', '<<-', '<<<', '<&', '<>'):
                    input_count += 1
                    ambiguous_input |= (
                        input_count > 1
                        or value in ('<<<', '<&', '<>')
                        or (start > 0 and script[start - 1].isdigit())
                    )
                    have_heredoc |= value in ('<<', '<<-')
            elif redirect:
                if (
                    redirect in REDIR
                    and value not in STREAMS
                    and not (redirect == '>&' and (value.isdigit() or value == '-'))
                ):
                    file('redirect', value)
                    output_paths.append((value, literal(value, cwd, variables), redirect))
                elif redirect == '<':
                    input_path = literal(value, cwd, variables)
                redirect = None
            else:
                words.append(value)
                raw = script[start:end]
                if len(words) == 1 and '=' in raw:
                    var, _, prefix = raw.partition('=')
                    if var.isidentifier():
                        key = '$' + var
                        expressions.pop(key, None)
                        # Keep generated names as patterns, never as literal targets.
                        if prefix.endswith('$') and script.startswith('(', end):
                            tail = script[end:end + 256].split('\n', 1)[0]
                            substitution, closed, suffix = tail.partition(')')
                            if (closed and substitution[1:].split() in (
                                    ['cat', '/proc/sys/kernel/random/uuid'],
                                    ['cat', '/proc/sys/kernel/random/uuid', '|', 'tr', '-d', '-'])
                                    and all(c.isalnum() or c in '._-' for c in prefix[:-1] + suffix)):
                                expressions[key] = f'{UNRESOLVED}（{key}，{prefix[:-1]}<UUID>{suffix}）'
                launcher_arg = (
                    len(words) == 3 and words[0].rsplit('/', 1)[-1] in SHELLS and words[1] in ('-lc', '-c')
                )
                if not launcher_arg and ('$(' in raw or '`' in raw) and not raw.startswith("'"):
                    # Quoted substitution can execute arbitrary code even inside a read query.
                    hit('shell substitution', 'unknown', remote or 'unknown', 'command substitution')
        if redirect in REDIR:
            file('redirect', '')
        if words and ended_segment:
            chain = False
        segment(words, '')
        if capture is not None and chain and not uncertain_block and 'unknown' not in outcomes:
            capture.update(simple_paths)
        return strongest(outcomes)

    paths = set() if write_paths is not None or confirmed_paths is not None else None
    scan(command, os.path.abspath(cwd), None, 0, capture=paths)
    if write_paths is not None:
        write_paths.update(os.path.relpath(p, root) for p in paths if location(p, root) == 'project')
    if confirmed_paths is not None:
        confirmed_paths.update(paths)
    return list(findings.values())
