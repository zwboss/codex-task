#!/usr/bin/env python3
"""Ask Gemini for an independent, read-only answer and wait for it (the `agy-ask` command).

  agy-ask [--xhigh | --model M] [--name NAME] [--resume RUN] (--prompt-file FILE | --prompt TEXT) <dir>

A synchronous front for `codex-task start --engine gemini`: the run is a Gemini run like any other (read-only
snapshot, plan mode, sandbox, read-only commands only; see docs/engines.md), but --name is only a label, so it
never takes a task name. Prints only the path of the answer, $AGY_ASK_STATE/<time>-<name>/answer.md (default
~/.local/state/agy-ask), next to a meta.json with the conversation id and the run directory. Exits non-zero
on failure. --resume continues the conversation of an earlier answer directory (its name or a unique part of it).
"""
import sys

if sys.version_info < (3, 10):
    sys.exit('agy-ask needs Python 3.10 or newer')

import argparse
import contextlib
import datetime
import json
import os
import re
import time
from pathlib import Path

STATE = Path(os.environ.get('AGY_ASK_STATE', Path.home() / '.local/state/agy-ask'))
XHIGH_MODEL = 'gemini-4-neon-xhigh'
ADVISOR = """你是一位独立顾问。
要求：
- 全部用中文回答（代码、路径、命令保留原文）。
- 结论先行，然后是方案、风险和反例、不确定的地方。
- 引用代码写 `文件:行号`；没有在代码或数据里核实过的判断，标"推测"。
- 按"现实中会不会发生 × 影响多大"排序，极端构造的场景只列为建议。

# 任务

"""


def earlier_conversation(ref):
    """The conversation id of an earlier answer directory, named by its path or a unique part of its name."""
    found = [Path(ref)] if Path(ref).is_dir() else sorted(d for d in STATE.glob(f'*{ref}*') if d.is_dir())
    if len(found) != 1:
        sys.exit(f'agy-ask: --resume {ref} 对应 {len(found)} 个运行目录（要正好一个）：' + '、'.join(d.name for d in found[:8]))
    try:
        conversation = json.loads((found[0] / 'meta.json').read_text()).get('conversation')
    except (OSError, ValueError):
        conversation = None
    if not conversation and (found[0] / 'events.jsonl').exists():  # written before agy-ask ran through codex-task
        for line in (found[0] / 'events.jsonl').read_text(errors='replace').splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get('event') == 'result':
                conversation = (e.get('result') or {}).get('conversation_id') or conversation
    if not conversation:
        sys.exit(f'agy-ask: {found[0].name} 里没有会话号，无法续接')
    return conversation, found[0].name


def answer_dir(name):
    stamp = f'{datetime.datetime.now():%Y%m%d-%H%M%S}'
    for n in range(100):
        out = STATE / (f'{stamp}-{name}' if n == 0 else f'{stamp}-{n}-{name}')
        try:
            out.mkdir(parents=True)
            return out
        except FileExistsError:
            continue
    sys.exit('agy-ask: 无法创建运行目录')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('dir')
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--prompt-file')
    g.add_argument('--prompt')
    m = ap.add_mutually_exclusive_group()
    m.add_argument('--model')
    m.add_argument('--xhigh', action='store_true', help=f'use {XHIGH_MODEL} (large designs)')
    ap.add_argument('--name', default='ask')
    ap.add_argument('--resume', metavar='RUN', help='continue the conversation of an earlier answer directory')
    a = ap.parse_args(argv)

    task = Path(a.prompt_file).read_text() if a.prompt_file else a.prompt
    if not task.strip():
        sys.exit('agy-ask: 任务为空')
    if not Path(a.dir).is_dir():
        sys.exit(f'agy-ask: 目录不存在：{a.dir}')
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import codex_task
    from task_engines import EngineError, require
    from task_gemini import DEFAULT_MODEL
    from task_io import load

    model = a.model or (XHIGH_MODEL if a.xhigh else DEFAULT_MODEL)
    name = re.sub(r'[^\w.-]+', '-', a.name)[:40] or 'ask'
    conversation, resumed = earlier_conversation(a.resume) if a.resume else (None, None)
    try:
        binary = require('gemini', codex_task.CODEX)
    except EngineError as error:
        sys.exit(str(error))
    out = answer_dir(name)
    prompt = task if resumed else ADVISOR + task
    (out / 'prompt.md').write_text(prompt)
    started = datetime.datetime.now().isoformat(timespec='seconds')
    with contextlib.redirect_stdout(sys.stderr):  # stdout carries only the answer path
        try:
            run = codex_task.launch(os.path.realpath(a.dir), prompt, conversation, model, None, None, name, True,
                                    engine='gemini', binary=binary)
        except codex_task.LaunchFailed as error:
            run = None
            reason = error.reason
    if run:
        while not (run / 'exit_code').exists():
            time.sleep(.25)
        meta = load(run / 'meta.json')
        code = int((run / 'exit_code').read_text().strip() or 1)
        answer = (run / 'result.md').read_text() if (run / 'result.md').exists() else ''
        reason = meta.get('reason')
    else:
        meta, code, answer = {}, 1, ''
    (out / 'answer.md').write_text(answer)
    (out / 'meta.json').write_text(json.dumps(dict(
        dir=os.path.realpath(a.dir), model=model, run=str(run) if run else None, conversation=meta.get('session_id'),
        resumed_from=resumed, retries=meta.get('retries', 0), status=meta.get('status', 'failed'), exit=code,
        reason=reason, started=started, finished=datetime.datetime.now().isoformat(timespec='seconds')),
        ensure_ascii=False, indent=1))
    if code != 0 or not answer.strip():
        print(f'agy-ask: 失败（{reason}），运行目录：{run or out}', file=sys.stderr)
        return 1
    print(out / 'answer.md')
    return 0


if __name__ == '__main__':
    sys.exit(main())
