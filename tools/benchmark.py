"""Time complete foreground CLI invocations. Active watches are measured at attachment."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cli', type=Path, default=Path(__file__).resolve().parents[1] / 'codex_task.py')
    parser.add_argument('--runs', type=Path, default=Path(os.getenv('CODEX_TASK_RUNS', '~/.local/state/codex-task/runs')).expanduser())
    parser.add_argument('--repeat', type=int, default=3)
    parser.add_argument('--completed-only', action='store_true')
    args = parser.parse_args()
    runs = sorted(p.parent for p in args.runs.glob('*/meta.json'))
    env = dict(os.environ, CODEX_TASK_RUNS=str(args.runs.resolve()))
    for command in ('report', 'audit', 'progress', 'watch', 'list', 'find'):
        totals = []
        for repeat in range(args.repeat):
            durations = {}
            for run in runs if command not in ('list', 'find') else [args.runs]:
                active = not (run / 'exit_code').exists()
                if args.completed_only and active and run != args.runs:
                    continue
                params = [command, str(run.resolve())]
                if command == 'watch':
                    params += ['--from-start']
                elif command == 'list':
                    params = ['list']
                elif command == 'find':
                    params = ['find', '--label', 'benchmark']
                argv = [sys.executable, str(args.cli), *params]
                start = time.perf_counter()
                if command == 'watch' and active:
                    # Time to first replay milestone. A silent live run has no such measurement.
                    import select
                    with subprocess.Popen(argv, stdout=subprocess.PIPE, env=env) as proc:
                        try:
                            if not select.select([proc.stdout], [], [], 5)[0] or not proc.stdout.readline():
                                print(f'{run.name}: no live milestone', file=sys.stderr)
                                continue
                        finally:
                            proc.terminate()
                            proc.wait()
                else:
                    subprocess.run(argv, stdout=subprocess.DEVNULL, check=True, env=env)
                durations[run.name] = time.perf_counter() - start
            print(json.dumps(dict(command=command, repeat=repeat + 1, seconds=durations)), flush=True)
            totals.append(sum(durations.values()))
        print(json.dumps(dict(command=command, median_total=statistics.median(totals))), flush=True)


if __name__ == '__main__':
    main()
