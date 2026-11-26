"""Tests never read the machine's own policy: they run under tests/house_policy.json (a full set of
house rules) unless a test points CODEX_TASK_POLICY elsewhere."""
import os
from pathlib import Path

os.environ['CODEX_TASK_POLICY'] = str(Path(__file__).resolve().parent / 'house_policy.json')
