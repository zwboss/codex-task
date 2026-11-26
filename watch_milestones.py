#!/usr/bin/env python3
"""Compatibility entry point for Claude Monitor: RUN [MAX_CHARS]."""
import argparse

from codex_task import main


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', metavar='RUN')
    parser.add_argument('max_chars', metavar='MAX_CHARS', nargs='?', default='400')
    args = parser.parse_args()
    main(['watch', args.run, '--max-chars', args.max_chars])
