import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ModelTaskTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.bin = self.home / ".local" / "bin"
        self.bin.mkdir(parents=True)
        self.work = self.home / "project"
        self.work.mkdir()
        self.env = {**os.environ, "HOME": str(self.home)}
        self.env.pop("CODEX_TASK_WORKER", None)
        self.source = self.work / "math_demo.py"
        self.original = "def add(a, b):\n    return a - b\n"
        self.source.write_text(self.original)
        subprocess.run(["git", "init", "-q", str(self.work)], check=True)

    def cli(self, name, *args):
        return subprocess.run(
            [sys.executable, str(ROOT / name), *map(str, args)],
            capture_output=True, text=True, env=self.env, timeout=15,
        )

    def start(self, name, *args):
        result = self.cli(name, "start", self.work, "--prompt", "Fix add", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_agy_edits_the_selected_directory(self):
        stub = self.bin / "fake-agy"
        stub.write_text("#!/bin/sh\nprintf 'def add(a, b):\\n    return a + b\\n' > math_demo.py\n")
        stub.chmod(0o700)
        self.env["AGY_BIN"] = str(stub)
        run = self.start("agy-task")
        result = self.cli("agy-task", "wait", run, "--timeout", 8)
        self.assertEqual(result.returncode, 0, self.cli("agy-task", "report", run).stdout)
        self.assertEqual(self.source.read_text(), self.original.replace("a - b", "a + b"))
