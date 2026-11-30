import json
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

    def mock_app(self, diff):
        fixture = self.home / "fixture.json"
        fixture.write_text(json.dumps({"patch": diff}))
        self.env["MODEL_TASK_FIXTURE"] = str(fixture)
        stub = self.bin / "gemini-app-ask"
        stub.write_text('#!/bin/sh\ncat >/dev/null\nprintf "\`\`\`json\\n"\ncat "$MODEL_TASK_FIXTURE"\nprintf "\\n\`\`\`\\n"\n')
        stub.chmod(0o700)

    def test_gemini_applies_an_unrendered_unified_patch(self):
        self.mock_app(
            "--- a/math_demo.py\n+++ b/math_demo.py\n"
            "@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
        )
        run = self.start("gemini-app-task", "--file", self.source.name)
        result = self.cli("gemini-app-task", "wait", run, "--timeout", 8)
        self.assertEqual(result.returncode, 0, self.cli("gemini-app-task", "report", run).stdout)
        self.assertEqual(self.source.read_text(), self.original.replace("a - b", "a + b"))

    def test_gemini_refuses_other_files_and_plain_diff_deletion(self):
        other = self.work / "other.txt"
        other.write_text("original\n")
        for diff in (
            "--- a/other.txt\n+++ b/other.txt\n@@ -1 +1 @@\n-original\n+edited\n",
            "--- a/math_demo.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def add(a, b):\n-    return a - b\n",
        ):
            with self.subTest(diff=diff):
                self.mock_app(diff)
                run = self.start("gemini-app-task", "--file", self.source.name)
                result = self.cli("gemini-app-task", "wait", run, "--timeout", 8)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.source.read_text(), self.original)
                self.assertEqual(other.read_text(), "original\n")

    def test_agy_edits_the_selected_directory(self):
        stub = self.bin / "fake-agy"
        stub.write_text("#!/bin/sh\nprintf 'def add(a, b):\\n    return a + b\\n' > math_demo.py\n")
        stub.chmod(0o700)
        self.env["AGY_BIN"] = str(stub)
        run = self.start("agy-task")
        result = self.cli("agy-task", "wait", run, "--timeout", 8)
        self.assertEqual(result.returncode, 0, self.cli("agy-task", "report", run).stdout)
        self.assertEqual(self.source.read_text(), self.original.replace("a - b", "a + b"))
