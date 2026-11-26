"""Bounded per-run evidence for scripts explicitly consumed by a recorded command."""

import os
import stat
import sys

MAX_SOURCE = 128 * 1024


class Sources:
    def __init__(self, started=None):
        self.started = started
        self.bodies = {}
        self.credit = MAX_SOURCE

    def begin(self, size):
        self.credit = min(4 * MAX_SOURCE, self.credit + 8 * size)

    def forget(self, path):
        if not path:
            self.bodies.clear()
        else:
            self.bodies.pop(path, None)
            prefix = path.rstrip('/') + '/'
            for key in tuple(self.bodies):
                if key.startswith(prefix):
                    del self.bodies[key]

    def remember(self, path, body):
        if len(self.bodies) >= 128:
            self.bodies.clear()
        if path and len(body) <= MAX_SOURCE:
            self.bodies[path] = body

    def get(self, path, *, stdin=False):
        if not path:
            return None
        body = self.bodies.get(path)
        if body is None and stdin and self.started:
            # Only longstanding regular local files, unchanged since launch.
            # Never consume a device, FIFO, procfs entry or symlink as audit input.
            real = os.path.realpath(path)
            darwin_system_link = (
                sys.platform == 'darwin'
                and real == '/private' + path
                and path.startswith(('/tmp/', '/var/', '/etc/'))
            )
            if (real != path and not darwin_system_link) or path.split('/', 2)[1] in ('proc', 'sys', 'dev'):
                return None
            try:
                prior = os.stat(path, follow_symlinks=False)
                if (
                    not stat.S_ISREG(prior.st_mode)
                    or prior.st_ctime > self.started
                    or prior.st_size > min(self.credit, MAX_SOURCE)
                ):
                    return None
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    info = os.fstat(fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or (info.st_dev, info.st_ino) != (prior.st_dev, prior.st_ino)
                        or info.st_ctime > self.started
                        or info.st_size > min(self.credit, MAX_SOURCE)
                    ):
                        return None
                    self.credit -= info.st_size
                    raw = stream.read(info.st_size + 1)
                    if len(raw) != info.st_size or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                        return None
                    return raw.decode('utf-8')
            except (OSError, UnicodeError, ValueError):
                return None
        if body is None or len(body) > self.credit:
            return None
        self.credit -= len(body)
        return body
