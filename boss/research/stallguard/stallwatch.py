#!/usr/bin/env python3
"""External BOSS stall catcher (read-only): when no tick for >8s, py-spy dump the engine (all threads + GIL holder)."""
import sqlite3, time, subprocess, os, datetime
B = "/workspace/boss"
OUT = B + "/research/stallwatch/dumps.log"
PS = os.path.expanduser("~/.local/bin/py-spy")
end = time.time() + float(os.environ.get("SW_SECS", "1800"))
last_dump = 0
while time.time() < end:
    try:
        c = sqlite3.connect("file:%s/data/boss.sqlite?mode=ro" % B, uri=True, timeout=2)
        mx = c.execute("select max(ts) from ticks").fetchone()[0] or 0
        c.close()
    except Exception as e:
        mx = None
    now = time.time()
    if mx and now - mx > 8 and now - last_dump > 6:
        pid = open(B + "/data/engine.pid").read().strip()
        with open(OUT, "a") as f:
            f.write("\n===== %s stale=%.1fs pid=%s\n" % (datetime.datetime.now(), now - mx, pid))
            f.flush()
            for args in (["dump", "--pid", pid, "--nonblocking"], ["dump", "--pid", pid, "--native"]):
                try:
                    r = subprocess.run([PS] + args, capture_output=True, text=True, timeout=25)
                    f.write("--- " + " ".join(args) + "\n" + r.stdout + r.stderr)
                except Exception as e:
                    f.write("py-spy err %r\n" % e)
                f.flush()
            try:
                st = open("/proc/%s/stat" % pid).read().split()
                f.write("state=%s\n" % st[2])
                for t in os.listdir("/proc/%s/task" % pid):
                    w = open("/proc/%s/task/%s/wchan" % (pid, t)).read()
                    s = open("/proc/%s/task/%s/stat" % (pid, t)).read().split(") ")[1].split()[0]
                    f.write("  %s %s %s\n" % (t, s, w))
            except Exception as e:
                f.write("proc err %r\n" % e)
        last_dump = time.time()
    time.sleep(1)
