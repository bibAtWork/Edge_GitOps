#!/usr/bin/env python3
"""Bound CAO terminal transcripts so a runaway session cannot fill its state PVC."""

import os
import stat
import time
from pathlib import Path

LOG_DIR = Path('/home/cao/.aws/cli-agent-orchestrator/logs/terminal')
MAX_BYTES = 16 * 1024 * 1024
KEEP_BYTES = 2 * 1024 * 1024


def prune(log_dir=LOG_DIR, max_bytes=MAX_BYTES, keep_bytes=KEEP_BYTES):
    if not log_dir.is_dir():
        return 0
    trimmed = 0
    for path in log_dir.glob('*.log'):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size <= max_bytes:
                continue
            # O_NOFOLLOW avoids following a path swapped to a symlink.
            fd = os.open(path, os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0))
            try:
                with os.fdopen(fd, 'r+b', closefd=False) as log:
                    size = os.fstat(fd).st_size
                    if size <= max_bytes:
                        continue
                    log.seek(-keep_bytes, os.SEEK_END)
                    tail = log.read(keep_bytes)
                    log.seek(0)
                    log.write(tail)
                    log.truncate()
                    trimmed += 1
            finally:
                os.close(fd)
        except (OSError, ValueError):
            # A session may remove or replace a log while we inspect it.
            continue
    return trimmed


if __name__ == '__main__':
    while True:
        count = prune()
        if count:
            print(f'CAO terminal retention trimmed {count} oversized transcript(s)', flush=True)
        time.sleep(600)
