#!/usr/bin/env python3
"""Print the git-guard shim settings a worker would get from the current policy, as shell exports.

  eval "$(python3 tools/shim_env.py)"; git-guard/git commit ...   # behaves as inside a worker
"""
import os
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from task_resources import worker_environment  # noqa: E402

env = worker_environment(os.environ)
for key in ('CODEX_TASK_PROTECTED_REPOS', 'CODEX_TASK_BLOCKED_SSH', 'CODEX_TASK_BLOCK_CLAUDE', 'CODEX_TASK_WORKER'):
    print(f'export {key}={shlex.quote(env[key])}')
