#!/usr/bin/env bash
# Start BOSS engine + dashboard (http://127.0.0.1:8770/) as a durable background process.
cd /workspace/boss || exit 1
setsid nohup ./run.sh > /dev/null 2>&1 < /dev/null &
sleep 1; echo "BOSS started (wrapper pid $(cat data/run.pid 2>/dev/null))"
