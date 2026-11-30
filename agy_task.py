#!/usr/bin/env python3
"""Run a background code task with Antigravity CLI."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

from task_engines import agy_binary
from task_io import load, save


def agy_task(root, request):
    binary = agy_binary()
    if not binary:
        raise ValueError("找不到 agy。请在装有 Antigravity CLI 的机器运行。")
    prompt = (
        "Complete the task by editing files in the current workspace. Follow the repository instructions. "
        "Run focused tests when available. Leave changes in the working tree for review. "
        "Only commit or push if the user's task explicitly asks for it.\n\n" + request["prompt"]
    )
    command = [
        binary, "-p", prompt, "--mode", "auto", "--sandbox",
        "--settings", '{"allowNonWorkspaceAccess":false}',
        "--model", request["model"], "--print-timeout", "10m",
    ]
    with subprocess.Popen(command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace") as process:
        empty_result = False
        for line in process.stdout:
            print(line, end="", flush=True)
            empty_result |= "no output produced" in line
        if process.wait() != 0 or empty_result:
            raise ValueError("Antigravity 没有完成任务，请查看报告里的执行信息。")


def worker(directory):
    request_file = directory / "request.json"
    request = load(request_file)
    request_file.unlink()
    root = Path(request["cwd"])
    try:
        agy_task(root, request)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            error = f"模型命令退出，状态码 {error.returncode}。"
        print(str(error), file=sys.stderr, flush=True)
        save(directory / "status.json", {"status": "failed", "cwd": str(root)})
        return 1
    save(directory / "status.json", {"status": "done", "cwd": str(root)})
    return 0


def interface(engine):
    parser = argparse.ArgumentParser(prog=engine)
    actions = parser.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start", help="在后台执行代码任务")
    start.add_argument("directory", nargs="?", default=".", help="项目根目录")
    prompts = start.add_mutually_exclusive_group(required=True)
    prompts.add_argument("--prompt", help="任务说明")
    prompts.add_argument("--prompt-file", type=Path, help="从 UTF-8 文件读取任务说明")
    from task_gemini import DEFAULT_MODEL
    start.add_argument("--model", default=DEFAULT_MODEL)
    for name in ("status", "wait", "report"):
        action = actions.add_parser(name)
        action.add_argument("run_id")
        if name == "wait":
            action.add_argument("--timeout", type=float, default=60)
    actions.add_parser("list")
    return parser.parse_args()


def main():
    if os.environ.get("CODEX_TASK_WORKER"):
        raise ValueError("请在 codex-task 工作进程之外运行。")
    if len(sys.argv) == 3 and sys.argv[1] == "_worker":
        return worker(Path(sys.argv[2]))
    engine = Path(sys.argv[0]).name
    if engine != "agy-task":
        raise ValueError("请通过 agy-task 入口运行。")
    args = interface(engine)
    state = Path.home() / ".local/state" / engine
    if args.action == "start":
        root = Path(args.directory).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("项目路径必须是目录。")
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else args.prompt
        if not prompt.strip():
            raise ValueError("请输入任务说明。")
        request = {"engine": engine, "cwd": str(root), "prompt": prompt, "model": args.model}
        os.umask(0o077)
        directory = state / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:10])
        directory.mkdir(parents=True)
        save(directory / "request.json", request)
        save(directory / "status.json", {"status": "running", "cwd": str(root)})
        try:
            with (directory / "report.txt").open("w") as report:
                subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), "_worker", str(directory)],
                    stdin=subprocess.DEVNULL, stdout=report, stderr=report, start_new_session=True,
                )
        except OSError:
            (directory / "request.json").unlink()
            save(directory / "status.json", {"status": "failed", "cwd": str(root)})
            raise
        print(directory.name)
        return 0
    if args.action == "list":
        for path in sorted(state.glob("*/status.json"), reverse=True):
            status = load(path)
            print(path.parent.name, status["status"], status["cwd"])
        return 0
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{10}", args.run_id):
        raise ValueError("运行 ID 无效。")
    directory = state / args.run_id
    deadline = time.monotonic() + getattr(args, "timeout", 0)
    while True:
        status = load(directory / "status.json")
        if args.action != "wait" or status["status"] != "running" or time.monotonic() >= deadline:
            break
        time.sleep(0.3)
    if args.action == "report":
        print((directory / "report.txt").read_text(encoding="utf-8"), end="")
    else:
        print(json.dumps({**status, "run_id": args.run_id, "report": str(directory / "report.txt")}, ensure_ascii=False))
    return {"done": 0, "running": 0 if args.action == "status" else 2, "failed": 1}[status["status"]]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(str(error))
