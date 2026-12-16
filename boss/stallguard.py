"""BOSS stall guard (Dec 15 2026): cheap permanent safety net for the tick loop.

1. C-level dumper: faulthandler.dump_traceback_later is re-armed on every model cycle. If a cycle does not come back
   within arm_s seconds (GIL held by a long C call, a blocked write, a lock), the C watchdog thread dumps EVERY thread's
   stack to logs/stall_dumps.log even though no Python thread can run.
2. Soft watchdog (Python thread): when a live market is open and no tick row has been written for > soft_s seconds,
   log all thread stacks (sys._current_frames) once per stall and run the recovery callback (re-poll market/price feeds
   on a fresh thread and wake the model loop). It never touches positions; the hard 120s exit in engine.main stays.
"""
import faulthandler, sys, threading, time, traceback


class StallGuard:
    def __init__(self, dump_path, log=print, soft_s=12.0, arm_s=10.0, recover=None, market_open=None, clock=time.time):
        self.dump_path = dump_path
        self.log = log
        self.soft_s = soft_s
        self.arm_s = arm_s
        self.recover = recover
        self.market_open = market_open or (lambda: True)
        self.clock = clock
        self.last_tick = clock()
        self.stalls = 0
        self.recoveries = 0
        self.in_stall = False
        self.last_stall = None
        self._f = None
        self._lock = threading.Lock()
        self.recover_every = 5.0
        self._last_recover = 0.0

    def _file(self):
        if self._f is None:
            self._f = open(self.dump_path, "a", buffering=1)
        return self._f

    def arm(self):
        """Call at the start of every model cycle: (re)arm the C-level dump timer."""
        try:
            faulthandler.dump_traceback_later(self.arm_s, repeat=False, file=self._file(), exit=False)
        except Exception:
            pass

    def disarm(self):
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass

    def tick(self, ts=None):
        self.last_tick = ts if ts is not None else self.clock()
        if self.in_stall:
            self.in_stall = False
            self.log(f"stallguard: ticks resumed after {self.last_tick - (self.last_stall or self.last_tick):.1f}s")

    def dump_stacks(self, why):
        names = {t.ident: t.name for t in threading.enumerate()}
        out = [f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} {why}"]
        for tid, fr in sys._current_frames().items():
            out.append(f"--- thread {names.get(tid, '?')} ({tid})")
            out.extend(l.rstrip() for l in traceback.format_stack(fr))
        txt = "\n".join(out) + "\n"
        try:
            f = self._file()
            f.write(txt)
            f.flush()
        except Exception:
            pass
        return txt

    def check(self):
        """One soft-watchdog step. Returns True when it fired a recovery."""
        now = self.clock()
        age = now - self.last_tick
        if age <= self.soft_s:
            return False
        try:
            if not self.market_open():
                self.last_tick = now  # no live market (rollover / listing gap): nothing to tick, nothing stalled
                return False
        except Exception:
            pass
        if not self.in_stall:
            self.in_stall = True
            self.last_stall = self.last_tick
            self.stalls += 1
            self.log(f"stallguard: no tick for {age:.1f}s with a live market - dumping stacks to {self.dump_path} and recovering feeds")
            self.dump_stacks(f"no tick for {age:.1f}s")
        if self.recover and now - self._last_recover >= self.recover_every and self._lock.acquire(blocking=False):
            self._last_recover = now
            self.recoveries += 1
            def run():
                try:
                    self.recover()
                except Exception as e:
                    self.log(f"stallguard: recovery error {e!r}")
                finally:
                    self._lock.release()
            threading.Thread(target=run, name="stall_recover", daemon=True).start()
            return True
        return False

    def start(self, every=1.0):
        def loop():
            while True:
                time.sleep(every)
                try:
                    self.check()
                except Exception:
                    pass
        threading.Thread(target=loop, name="stallguard", daemon=True).start()
