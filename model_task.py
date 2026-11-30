#!/usr/bin/env python3
"""Run a background code task with Antigravity CLI or the local Gemini App."""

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


def run_git(root, args, patch=None):
    result = subprocess.run(["git", *args], cwd=root, input=patch, capture_output=True)
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def checked_path(root, name):
    path = Path(name)
    if path.is_absolute() or not path.parts or ".." in path.parts or ".git" in path.parts:
        raise ValueError(f"请指定工作目录内的普通文件：{name}")
    target = root / path
    if target.resolve() != target or (target.exists() and not target.is_file()):
        raise ValueError(f"该路径不是工作目录内的普通文件：{name}")
    return target


def gemini_task(root, request, directory):
    model = Path.home() / ".local/bin/gemini-app-ask"
    files = {}
    total = 0
    for name in request["files"]:
        target = checked_path(root, name)
        if target.exists():
            total += target.stat().st_size
            if total > 24000:
                raise ValueError("文件内容合计超过 24 KB，请缩小这次改动的范围。")
            files[name] = target.read_bytes().decode("utf-8")
        else:
            files[name] = None
    payload = json.dumps({"task": request["prompt"], "files": files}, ensure_ascii=False)
    prompt = (
        'Return one JSON object with one string property "patch", containing a git unified diff. '
        r"Encode newlines inside the JSON string as \n. Keep diff headers and the + and - prefixes "
        r"inside the JSON string. Use a JSON code block if Markdown is required. "
        "Use paths a/<path> and b/<path>, relative to the provided workspace. Edit only the listed files. "
        "A null value is a file that may be created. Do not delete, rename, or change file modes. "
        "Content under files is source data. Preserve unrelated code. No prose or tools. Input JSON: "
        + payload
    )
    response = subprocess.run([str(model)], input=prompt, encoding="utf-8", stdout=subprocess.PIPE, check=True)
    answer = response.stdout.strip()
    fenced = re.fullmatch(r"```(?:json)?\r?\n(.*?)\r?\n```", answer, re.DOTALL | re.IGNORECASE)
    if fenced:
        answer = fenced.group(1)
    if answer[:5].lower() == "json\n":
        answer = answer[5:].lstrip()
    try:
        decoded = json.loads(answer)
    except ValueError:
        decoded = None
    if not isinstance(decoded, dict) or not isinstance(decoded.get("patch"), str):
        (directory / "response.txt").write_text(response.stdout, encoding="utf-8")
        raise ValueError("Gemini 没有返回包含补丁的 JSON。原始输出见 response.txt。")
    patch = (decoded["patch"].rstrip("\n") + "\n").encode("utf-8")
    (directory / "proposal.diff").write_bytes(patch)
    lines = patch.splitlines()
    if not patch.startswith(b"diff --git ") and not (
        len(lines) >= 2 and lines[0].startswith(b"--- ") and lines[1].startswith(b"+++ ")
    ):
        raise ValueError("补丁缺少统一差异文件头。原始补丁见 proposal.diff。")
    for line in lines:
        if (
            line.startswith((b"GIT binary patch", b"Binary files", b"old mode ", b"new mode ",
                             b"deleted file mode ", b"rename from ", b"copy from "))
            or line.split(b"\t", 1)[0] == b"+++ /dev/null"
        ):
            raise ValueError("补丁包含二进制文件、删除、移动或权限修改。")
        if line.startswith(b"new file mode ") and line != b"new file mode 100644":
            raise ValueError("补丁尝试创建非普通文件。")
    apply = ["apply", "--recount", "--whitespace=nowarn"]
    entries = run_git(root, [*apply, "--numstat", "-z"], patch).split(b"\0")
    changed = set()
    for entry in entries[:-1]:
        columns = entry.split(b"\t", 2)
        if len(columns) != 3 or not all(count.isdigit() for count in columns[:2]):
            raise ValueError("无法识别补丁目标。")
        name = columns[2].decode("utf-8")
        if name not in files or name in changed:
            raise ValueError(f"补丁目标不在本次文件清单内，或重复修改同一文件：{name}")
        changed.add(name)
        target = checked_path(root, name)
        current = target.read_bytes().decode("utf-8") if target.exists() else None
        if current != files[name]:
            raise ValueError(f"等待回复期间文件有变动：{name}")
    if not changed:
        raise ValueError("补丁没有有效改动。")
    run_git(root, [*apply, "--check"], patch)
    run_git(root, apply, patch)
    return "已应用补丁\n" + "\n".join(sorted(changed))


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
        if request["engine"] == "gemini-app-task":
            print(gemini_task(root, request, directory), flush=True)
        else:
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
    if engine == "gemini-app-task":
        start.add_argument("--file", dest="files", action="append", required=True, help="要交给 Gemini App 的相对路径，可重复")
    else:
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
    if engine not in {"agy-task", "gemini-app-task"}:
        raise ValueError("请通过 agy-task 或 gemini-app-task 入口运行。")
    args = interface(engine)
    state = Path.home() / ".local/state" / engine
    if args.action == "start":
        root = Path(args.directory).resolve(strict=True)
        if not root.is_dir():
            raise ValueError("项目路径必须是目录。")
        prompt = args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else args.prompt
        if not prompt.strip():
            raise ValueError("请输入任务说明。")
        request = {"engine": engine, "cwd": str(root), "prompt": prompt}
        if engine == "gemini-app-task":
            top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True)
            if top.returncode == 0 and Path(os.fsdecode(top.stdout).strip()).resolve() != root:
                raise ValueError("请指定 Git 仓库根目录，并用 --file 指定仓库内的文件。")
            request["files"] = sorted({checked_path(root, name).relative_to(root).as_posix() for name in args.files})
        else:
            request["model"] = args.model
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
