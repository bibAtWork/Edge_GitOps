#!/bin/sh
set -eu
result=0
python3 /config/pr_queue.py || result=$?
if [ "$result" -eq 3 ]; then exit 0; fi
exit "$result"
