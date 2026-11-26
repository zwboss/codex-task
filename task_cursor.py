"""Per-run watch checkpoints. Only a flushed milestone advances its delivery position."""

import contextlib
import fcntl
import signal

from task_io import load, save


def cursor_name(value):
    if not (
        1 <= len(value) <= 64
        and value.isascii()
        and value[0].isalnum()
        and all(c.isalnum() or c in '-_.' for c in value)
    ):
        raise ValueError(
            'cursor name needs 1–64 ASCII letters, digits, dots, underscores or dashes; start with a letter or digit'
        )
    return value


@contextlib.contextmanager
def cursor_lock(run, name):
    path = run / ('.watch-' + cursor_name(name) + '.lock')
    with path.open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(f'watch cursor already attached: {name}') from None
        yield Cursor(run, name)


class Cursor:
    def __init__(self, run, name):
        self.path = run / ('.watch-' + name + '.json')
        self.state = load(self.path) if self.path.exists() else {}
        if self.state and self.state.get('version') != 1:
            raise ValueError('unsupported watch cursor format')

    def store(self, stream):
        self.state.update(
            version=1,
            positions=stream.positions,
            plan=stream.plan,
            receipts=sorted(p.name for p in stream.seen),
            activity=stream.activity,
            commands=stream.commands,
        )
        save(self.path, self.state)

    def restore(self, stream):
        if not self.state:
            self.store(stream)
            return
        if self.state['commands'] != stream.commands:
            raise ValueError('reuse cursor with the same --commands setting')
        stream.positions = self.state['positions'].copy()
        for name, (inode, offset) in stream.positions.items():
            tail = getattr(stream, name)
            tail.inode, tail.offset, tail.last_size = inode, offset, -1
            tail.partial.clear()
        stream.plan = self.state['plan']
        stream.seen = {stream.run / name for name in self.state['receipts']}
        stream.activity = tuple(self.state['activity'])


@contextlib.contextmanager
def delivery():
    # Monitor expiry sends TERM. Finish the stdout flush + atomic rename before
    # allowing that signal to detach this reader.
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)
