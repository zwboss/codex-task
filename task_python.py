"""Static effects of recorded Python source. No imports or calls from the source run."""

import ast
import os

from task_sources import MAX_SOURCE

MAX_VALUE = 4096
SAFE_MODULES = set(
    """os sys pathlib posixpath json csv re glob hashlib collections itertools datetime time math
    statistics io subprocess shutil socket gzip argparse pprint typing fnmatch stat platform operator
    functools base64""".split()
)
BUILTINS = set(
    """print len str int float bool bytes bytearray repr ascii sorted reversed enumerate range zip list
    dict tuple set frozenset any all min max sum abs round isinstance issubclass ord chr hex bin map
    filter iter next slice type Exception ValueError RuntimeError FileNotFoundError OSError
    StopIteration""".split()
)
READ_METHODS = set(
    """read readlines readline read_text read_bytes stat lstat exists is_dir is_file is_symlink is_absolute
    relative_to is_relative_to resolve absolute as_posix with_name with_suffix joinpath glob rglob
    iterdir expanduser lower upper strip lstrip rstrip split rsplit splitlines partition rpartition
    startswith endswith find index count encode decode format join get items keys values
    append extend add update copy pop setdefault match search findall finditer group groups hexdigest
    digest isoformat astimezone timestamp total_seconds""".split()
)
READ_FUNCTIONS = set(
    """pathlib.Path pathlib.PosixPath pathlib.PurePath pathlib.Path.home pathlib.Path.cwd os.getcwd
    os.getenv os.stat os.statvfs os.lstat os.listdir os.scandir os.walk os.readlink os.getpid os.getuid
    os.cpu_count glob.glob glob.iglob json.load json.loads json.dumps csv.reader csv.DictReader
    re.compile re.match re.search re.findall re.sub re.split hashlib.sha256 hashlib.md5
    collections.Counter collections.defaultdict collections.deque datetime.datetime.now
    datetime.datetime.fromtimestamp time.time time.time_ns time.perf_counter statistics.median
    time.monotonic time.sleep pprint.pprint io.StringIO io.BytesIO""".split()
)
PATH_READS = set(
    """join abspath normpath dirname basename exists isfile isdir islink relpath realpath lexists split
    splitext expanduser getsize""".split()
)
FILE_WRITES = set('write_text write_bytes touch mkdir unlink rmdir chmod lchmod'.split())
OS_WRITES = set('remove unlink rmdir mkdir makedirs chmod lchmod chown truncate utime'.split())
SUBPROCESS = set(
    """subprocess.run subprocess.call subprocess.check_call subprocess.check_output subprocess.Popen""".split()
)


def os_open_effect(flags, resolved_names):
    read = {'O_RDONLY', 'O_CLOEXEC', 'O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK', 'O_PATH', 'O_LARGEFILE'}
    write = {'O_RDWR', 'O_WRONLY', 'O_TRUNC', 'O_CREAT', 'O_APPEND', 'O_TMPFILE', 'O_EXCL'}
    parts = [flags]
    unknown = False
    while parts:
        node = parts.pop()
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            parts.extend((node.left, node.right))
            continue
        name = resolved_names.get(node, '').removeprefix('os.')
        if name in write:
            return 'write'
        if name not in read and not (isinstance(node, ast.Constant) and node.value == 0):
            unknown = True
    return 'unknown' if unknown else 'read'


def inspect_script(source, argv, cwd, home, hit, file, process, scope, read_target):
    """Visit each node a constant number of times. Bound parser input, nesting and inferred strings."""

    def unknown(reason):
        hit('python', 'unknown', scope or 'unknown', reason)

    if len(source) > MAX_SOURCE:
        unknown('source size limit')
        return
    try:
        tree = ast.parse(source)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        unknown('source unavailable to Python parser')
        return

    # Infer paths only from straight-line bindings. Conditional or shadowed names remain unresolved.
    unstable_cwd = False
    counts = {}
    direct = {}
    for stmt in tree.body:
        targets = (
            stmt.targets
            if isinstance(stmt, ast.Assign)
            else [stmt.target] if isinstance(stmt, ast.AnnAssign) else []
        )
        for t in targets:
            if isinstance(t, ast.Name):
                direct[t.id] = direct.get(t.id, 0) + 1
    functions = {n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not n.decorator_list}

    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in ('chdir', 'fchdir')
            or isinstance(node, ast.alias)
            and node.name in ('chdir', 'fchdir')
        ):
            unstable_cwd = True
        bindings = ()
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings = (node.id,)
        elif isinstance(node, ast.alias):
            bindings = (node.asname or node.name.split('.')[0],)
        elif isinstance(node, ast.arg):
            bindings = (node.arg,)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings = (node.name,)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bindings = (node.name,)
        for name in bindings:
            counts[name] = counts.get(name, 0) + 1
    resolved_names, bound_values, bound_streams = {}, {}, {}
    vectors = {}
    bound_names, literal_values, stream_paths = {}, {}, {}
    loop_targets = {}
    metadata_fields = {}
    has_effect = False

    def bounded(s):
        return s if isinstance(s, str) and len(s) < MAX_VALUE and '\0' not in s else None

    def change(path, rule='script filesystem'):
        nonlocal has_effect
        has_effect = True
        file(rule, None if unstable_cwd and path and not os.path.isabs(path) else path)

    def doubt(reason, rule='python'):
        nonlocal has_effect
        has_effect = True
        hit(rule, 'unknown', scope or 'unknown', reason)

    # Postorder provides already evaluated child expressions; statements bind on exit.
    stack = [(tree, False, 0, False, False)]
    while stack:
        node, visited, depth, deferred, guarded = stack.pop()
        if depth > 96:
            doubt('AST nesting limit')
            break
        if not visited:
            stack.append((node, True, depth, deferred, guarded))
            if (isinstance(node, ast.For) and isinstance(node.target, ast.Name)
                    and counts[node.target.id] == 1 and isinstance(node.iter, (ast.List, ast.Tuple))
                    and 0 < len(node.iter.elts) <= 64
                    and all(isinstance(v, ast.Constant) and bounded(v.value) for v in node.iter.elts)):
                # Display possible operands only within this loop body. Never feed them into effect inference.
                loop_targets[node.target.id] = (node.body[0].lineno, node.body[-1].end_lineno,
                                                ', '.join(v.value for v in node.iter.elts))
            later = deferred or isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.GeneratorExp)
            )
            stack.extend(
                (child, False, depth + 1, later, guarded or isinstance(node, (ast.If, ast.IfExp, ast.While)))
                for child in reversed(list(ast.iter_child_nodes(node)))
            )
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                mod = node.module or '' if isinstance(node, ast.ImportFrom) else item.name
                name = item.asname or item.name.partition('.')[0]
                if mod.partition('.')[0] not in SAFE_MODULES or item.name == '*' or getattr(node, 'level', 0):
                    doubt('unverified import')
                elif counts.get(name) == 1:
                    bound_names[name] = mod + '.' + item.name if isinstance(node, ast.ImportFrom) else item.name
        elif isinstance(node, ast.Name):
            if deferred and counts.get(node.id, 0) > 1:
                continue
            resolved_names[node] = bound_names.get(
                node.id, node.id if node.id in BUILTINS | {'open'} and node.id not in counts else ''
            )
            literal_values[node] = bound_values.get(node.id)
            if node.id in vectors:
                vectors[node] = vectors[node.id]
            if node.id in bound_streams:
                stream_paths[node] = bound_streams[node.id]
        elif isinstance(node, (ast.List, ast.Tuple)) and len(node.elts) <= 64:
            vectors[node] = [literal_values.get(v) for v in node.elts]
        elif isinstance(node, ast.Constant):
            literal_values[node] = bounded(node.value)
        elif isinstance(node, ast.Attribute):
            prefix = resolved_names.get(node.value)
            if prefix and len(prefix) + len(node.attr) < 256:
                resolved_names[node] = prefix + '.' + node.attr
            if node.attr == 'parent' and literal_values.get(node.value):
                literal_values[node] = os.path.dirname(literal_values[node.value]) or '.'
        elif isinstance(node, ast.FormattedValue):
            if node.format_spec is None and node.conversion in (-1, ord('s')):
                literal_values[node] = literal_values.get(node.value)
        elif isinstance(node, ast.JoinedStr):
            parts = [literal_values.get(part) for part in node.values]
            if all(part is not None for part in parts) and sum(map(len, parts)) < MAX_VALUE:
                literal_values[node] = ''.join(parts)
        elif isinstance(node, ast.Subscript) and resolved_names.get(node.value) == 'sys.argv':
            index = node.slice
            if isinstance(index, ast.Constant) and type(index.value) is int and 0 <= index.value < len(argv):
                literal_values[node] = bounded(argv[index.value])
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            a, b = literal_values.get(node.left), literal_values.get(node.right)
            if a is not None and b is not None:
                literal_values[node] = bounded(os.path.join(a, b) if isinstance(node.op, ast.Div) else a + b)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.withitem)):
            value = node.context_expr if isinstance(node, ast.withitem) else node.value
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.optional_vars if isinstance(node, ast.withitem) else node.target]
            )
            for target in targets:
                if isinstance(target, ast.Name) and (
                    depth == 1
                    and direct.get(target.id) == counts.get(target.id)
                    or counts.get(target.id) == 1
                ):
                    bound_names.pop(target.id, None)
                    bound_streams.pop(target.id, None)
                    vectors.pop(target.id, None)
                    if value in vectors and isinstance(value, ast.Tuple):
                        vectors[target.id] = vectors[value]
                    bound_values[target.id] = literal_values.get(value)
                    if counts.get(target.id) == 1 and isinstance(value, ast.Subscript):
                        keys = []
                        field = value
                        while isinstance(field, ast.Subscript) and len(keys) < 8:
                            k = field.slice
                            if (not isinstance(k, ast.Constant) or not isinstance(k.value, str)
                                    or len(k.value) > 128 or not k.value.isidentifier()):
                                break
                            keys.append(k.value)
                            field = field.value
                        if keys and isinstance(field, ast.Call) and resolved_names.get(field.func) == 'json.loads':
                            source_file = 'JSON'
                            arg = field.args[0] if field.args else None
                            if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute) and arg.func.attr == 'read_text':
                                path = arg.func.value
                                if isinstance(path, ast.BinOp) and isinstance(path.op, ast.Div):
                                    path = path.right
                                source_file = literal_values.get(path) or source_file
                            metadata_fields[target.id] = (source_file, '.'.join(reversed(keys)))
                    if resolved_names.get(value):
                        bound_names[target.id] = resolved_names[value]
                    if value in stream_paths:
                        bound_streams[target.id] = stream_paths[value]
                elif isinstance(target, ast.Attribute):
                    doubt('attribute assignment')
        elif isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)) and node.decorator_list:
            doubt('decorated definition')
        elif isinstance(node, ast.Call):
            ref = resolved_names.get(node.func, '')
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else ''
            receiver = node.func.value if attr else None
            args = [literal_values.get(a) for a in node.args]
            kw = {k.arg: k.value for k in node.keywords}
            first = args[0] if args else None
            path = literal_values.get(receiver)
            if any(
                isinstance(v, (ast.Name, ast.Attribute))
                and (
                    resolved_names.get(v, '') in SUBPROCESS
                    or resolved_names.get(v, '').startswith(('os.', 'shutil.', 'socket.'))
                    and not resolved_names.get(v, '').rsplit('.', 1)[-1].isupper()
                    and resolved_names.get(v) not in READ_FUNCTIONS
                    or isinstance(v, ast.Attribute)
                    and v.attr in FILE_WRITES
                )
                for v in (*node.args, *kw.values())
            ):
                doubt('callable argument may have side effects')
            if ref in ('open', 'io.open', 'gzip.open') or attr == 'open' and not ref:
                method = attr == 'open' and ref not in ('io.open', 'gzip.open')
                dest = (
                    path
                    if method
                    else first if args else literal_values.get(kw.get('file', kw.get('filename')))
                )
                i = 0 if method else 1
                mode = literal_values.get(kw['mode']) if 'mode' in kw else args[i] if i < len(args) else 'r'
                stream_paths[node] = dest
                if not mode or any(c not in 'rbt' for c in mode):
                    if mode and any(c in mode for c in 'wax+'):
                        change(dest)
                    else:
                        doubt('unresolved open mode', 'script filesystem')
                if 'opener' in kw or None in kw:
                    doubt('custom open options')
            elif (
                ref in ('pathlib.Path', 'pathlib.PurePath', 'pathlib.PosixPath', 'os.path.join')
                or attr == 'joinpath'
            ):
                parts = ([path] if attr == 'joinpath' else []) + args
                if all(isinstance(s, str) for s in parts) and sum(map(len, parts)) < MAX_VALUE:
                    literal_values[node] = bounded(os.path.join(*parts) if parts else '.')
            elif ref in ('pathlib.Path.home', 'pathlib.Path.cwd', 'os.getcwd'):
                literal_values[node] = home if ref.endswith('.home') else cwd
            elif ref in ('str','os.fspath') and len(args) == 1:
                literal_values[node] = first
            elif ref in SUBPROCESS or ref in ('os.system', 'os.popen'):
                has_effect = True
                arg = node.args[0] if node.args else kw.get('args')
                directory = literal_values.get(kw['cwd']) if 'cwd' in kw else None if unstable_cwd else '.'
                if ref in SUBPROCESS and arg in vectors and vectors[arg]:
                    hints = {}
                    resource_operands = set()
                    if isinstance(arg, (ast.Tuple, ast.List)):
                        for index, operand in enumerate(arg.elts):
                            if vectors[arg][index] is not None or not isinstance(operand, ast.Name):
                                continue
                            name = operand.id
                            loop = loop_targets.get(name)
                            if loop and loop[0] <= node.lineno <= loop[1]:
                                hints[index] = loop[2]
                            else:
                                origin = name
                                if name in metadata_fields:
                                    filename, field = metadata_fields[name]
                                    origin = filename + ' → ' + field
                                    if field == 'resources.unit':
                                        resource_operands.add(index)
                                hints[index] = '目标未解析（' + origin + '）'
                    process(vectors[arg], directory, hints=hints, resource_operands=resource_operands, guarded=guarded)
                elif literal_values.get(arg) is not None and (
                    ref in ('os.system', 'os.popen')
                    or isinstance(kw.get('shell'), ast.Constant)
                    and kw['shell'].value is True
                ):
                    process(literal_values[arg], directory, shell=True)
                else:
                    doubt('computed subprocess or shell', 'script subprocess')
                if kw.keys() - {
                    'args',
                    'cwd',
                    'check',
                    'text',
                    'encoding',
                    'errors',
                    'capture_output',
                    'timeout',
                    'stdout',
                    'stderr',
                    'stdin',
                }:
                    doubt('subprocess options change execution context', 'script subprocess')
            elif ref == 'os.open':
                mode = os_open_effect(node.args[1] if len(args) > 1 else kw.get('flags'), resolved_names)
                if mode == 'write':
                    change(None if 'dir_fd' in kw else first if args else literal_values.get(kw.get('path')))
                elif mode == 'unknown':
                    doubt('unresolved os.open flags', 'script filesystem')
            elif ref in ('os.link', 'os.symlink'):
                change(
                    None
                    if 'dst_dir_fd' in kw
                    else args[1] if len(args) > 1 else literal_values.get(kw.get('dst'))
                )
            elif attr in ('symlink_to', 'hardlink_to'):
                change(path)
            elif ref.startswith('os.') and ref[3:] in OS_WRITES:
                change(None if 'dir_fd' in kw else first if args else literal_values.get(kw.get('path')))
            elif (
                ref in ('os.rename', 'os.replace', 'shutil.move')
                or attr in ('rename', 'replace')
                and not ref
                and (len(args) == 1 or 'target' in kw)
            ):
                change(
                    None
                    if 'src_dir_fd' in kw
                    else (first if args else literal_values.get(kw.get('src'))) if ref else path
                )
                change(
                    None
                    if 'dst_dir_fd' in kw
                    else (
                        (args[1] if len(args) > 1 else literal_values.get(kw.get('dst')))
                        if ref
                        else first if args else literal_values.get(kw.get('target'))
                    )
                )
            elif ref.startswith('shutil.') and ref.partition('.')[2] in (
                'copy',
                'copyfile',
                'copy2',
                'copytree',
                'copymode',
                'copystat',
            ):
                change(args[1] if len(args) > 1 else literal_values.get(kw.get('dst')))
            elif ref == 'shutil.rmtree':
                change(first if 'dir_fd' not in kw else None, 'recursive rm')
            elif attr in FILE_WRITES:
                change(path)
            elif attr in ('write', 'writelines', 'truncate') or ref == 'json.dump':
                if ref == 'json.dump':
                    receiver = node.args[1] if len(node.args) > 1 else kw.get('fp')
                if resolved_names.get(receiver) not in ('sys.stdout', 'sys.stderr'):
                    change(stream_paths.get(receiver))
            elif ref in ('os.kill', 'os.killpg'):
                has_effect = True
                hit('kill', 'write', scope or 'local-other', ref)
            elif attr in ('send', 'sendall', 'sendto', 'connect', 'sendmsg'):
                doubt('network destination or payload', 'python network')
            elif ref == 'print' and 'file' in kw:
                stream = kw['file']
                if resolved_names.get(stream) not in ('sys.stdout', 'sys.stderr'):
                    change(stream_paths.get(stream))
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id in functions
                and counts.get(node.func.id) == 1
                or ref in BUILTINS
                or ref in READ_FUNCTIONS
                or ref.startswith('math.') and ref[5:].isalpha() and not ref[5:].startswith('_')
                or ref.startswith('os.path.')
                and ref[8:] in PATH_READS
                or not ref
                and attr in READ_METHODS
                or attr == 'replace'
                and len(args) in (2, 3)
                and not ref
            ):
                pass
            else:
                doubt('unresolved call ' + (ref or attr or 'callable')[:100])
            if any(isinstance(a, ast.Starred) for a in node.args) or None in kw:
                doubt('expanded call arguments')
    if not has_effect:
        hit('python', 'read', read_target, 'static Python query')
