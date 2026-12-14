#!/usr/bin/env bash
# BOSS restart-on-crash wrapper (paper only). Started by start.sh.
cd /workspace/boss || exit 1
exec 9>/workspace/boss/data/run.lock
flock -n 9 || { echo "BOSS run.sh already running"; exit 0; }
echo $$ > /workspace/boss/data/run.pid
while true; do
  echo "$(date '+%F %T %Z') starting engine" >> logs/wrapper.log
  python3 -u engine.py >> logs/engine.log 2>&1
  echo "$(date '+%F %T %Z') engine exited code $? - restarting in 3s" >> logs/wrapper.log
  sleep 3
done
