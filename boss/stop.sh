#!/usr/bin/env bash
# Stop ONLY BOSS's own wrapper + engine (pids recorded in /workspace/boss/data).
cd /workspace/boss || exit 1
for f in data/run.pid data/engine.pid; do
  p=$(cat "$f" 2>/dev/null) || continue
  if [ -n "$p" ] && grep -q "boss\|run.sh\|engine.py" /proc/$p/cmdline 2>/dev/null; then kill "$p" 2>/dev/null && echo "stopped $f ($p)"; fi
done
