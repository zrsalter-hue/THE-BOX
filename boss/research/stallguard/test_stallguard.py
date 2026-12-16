"""Tests for stallguard.py (stall dumper + soft watchdog), Dec 15 2026. Run: python3 research/test_stallguard.py"""
import os, sys, subprocess, tempfile, threading, time, unittest
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE
while ROOT != "/" and not os.path.exists(os.path.join(ROOT, "stallguard.py")):
    ROOT = os.path.dirname(ROOT)
sys.path.insert(0, ROOT)
import stallguard as SGM


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def mk(open_=True, recover=None, soft=12.0):
    d = tempfile.mkdtemp()
    c = Clock()
    logs = []
    g = SGM.StallGuard(os.path.join(d, "dump.log"), log=logs.append, soft_s=soft, recover=recover,
                       market_open=lambda: open_ if not callable(open_) else open_(), clock=c)
    return g, c, logs, d


def wait_threads():
    for t in threading.enumerate():
        if t.name == "stall_recover":
            t.join(2)


class T(unittest.TestCase):
    def test_no_fire_when_ticking(self):
        g, c, logs, _ = mk()
        c.t += 11; self.assertFalse(g.check()); self.assertEqual(g.stalls, 0)

    def test_fires_dumps_and_recovers(self):
        calls = []
        g, c, logs, d = mk(recover=lambda: calls.append(1))
        c.t += 13
        self.assertTrue(g.check()); wait_threads()
        self.assertEqual(calls, [1]); self.assertEqual(g.stalls, 1)
        txt = open(os.path.join(d, "dump.log")).read()
        self.assertIn("no tick for 13.0s", txt); self.assertIn("--- thread", txt)
        self.assertTrue(any("stallguard: no tick" in l for l in logs))

    def test_recovery_throttled_and_single_dump(self):
        calls = []
        g, c, logs, d = mk(recover=lambda: calls.append(1))
        c.t += 13; g.check(); wait_threads()
        c.t += 1; self.assertFalse(g.check()); wait_threads()
        c.t += 5; self.assertTrue(g.check()); wait_threads()
        self.assertEqual(len(calls), 2); self.assertEqual(g.stalls, 1)  # one stall, one dump, two recoveries
        self.assertEqual(open(os.path.join(d, "dump.log")).read().count("====="), 1)

    def test_no_fire_without_live_market(self):
        calls = []
        g, c, logs, _ = mk(open_=False, recover=lambda: calls.append(1))
        c.t += 60; self.assertFalse(g.check()); wait_threads()
        self.assertEqual(calls, []); self.assertEqual(g.stalls, 0)
        self.assertEqual(g.last_tick, c.t)  # reset so the next market gets a fresh soft_s budget

    def test_tick_clears_stall(self):
        g, c, logs, _ = mk()
        c.t += 20; g.check(); self.assertTrue(g.in_stall)
        c.t += 1; g.tick(); self.assertFalse(g.in_stall)
        self.assertTrue(any("ticks resumed" in l for l in logs))
        c.t += 13; g.check(); self.assertEqual(g.stalls, 2)

    def test_recovery_error_is_contained(self):
        def bad(): raise RuntimeError("boom")
        g, c, logs, _ = mk(recover=bad)
        c.t += 13; g.check(); wait_threads()
        self.assertTrue(any("recovery error" in l for l in logs))
        c.t += 6; self.assertTrue(g.check()); wait_threads()  # lock released after the error

    def test_market_open_exception_still_fires(self):
        def boom(): raise ValueError("x")
        g, c, logs, _ = mk(open_=boom)
        c.t += 13; g.check(); self.assertEqual(g.stalls, 1)

    def test_c_level_dump_when_cycle_blocks(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "c.log")
        code = ("import sys,time;sys.path.insert(0,%r);import stallguard as S;"
                "g=S.StallGuard(%r,arm_s=0.3);g.arm();time.sleep(1.2);g.disarm();print('done')") % (ROOT, p)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        self.assertIn("done", r.stdout)
        txt = open(p).read()
        self.assertIn("Timeout", txt); self.assertIn("most recent call first", txt)

    def test_rearm_prevents_dump(self):
        d = tempfile.mkdtemp(); p = os.path.join(d, "c.log")
        code = ("import sys,time;sys.path.insert(0,%r);import stallguard as S;"
                "g=S.StallGuard(%r,arm_s=0.5)\nfor _ in range(10):\n g.arm();time.sleep(0.1)\ng.disarm();print('done')") % (ROOT, p)
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)
        self.assertIn("done", r.stdout)
        self.assertEqual(open(p).read() if os.path.exists(p) else "", "")

    def test_engine_wiring(self):
        src = open(os.path.join(ROOT, "engine.py")).read()
        self.assertIn("SG.arm()", src); self.assertIn("SG.tick(now)", src); self.assertIn("SG.start()", src)
        self.assertIn("model loop stalled >120s", src)  # hard exit still in place
        rec = src.split("def _sg_recover", 1)[1].split("\nSG = ", 1)[0]
        for bad in ("exit_", "close_position", "DEMO.", "LIVE.", "os._exit"):
            self.assertNotIn(bad, rec)  # recovery never touches positions or mirrors


if __name__ == "__main__":
    unittest.main(verbosity=1)
