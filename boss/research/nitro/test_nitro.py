"""Tests for NITRO (Dec 16, 2026): LABEL ONLY flag on paper entries matching BOSS's best setup:
side NO, original ask 65-85c inclusive, <= 10 min left at entry, edge >= 8 pts.
Checks the rule edges, storage, CSV, /api/dash last5 count, log line, and that trading paths
(entries, floor skips, add-ons, exits, demo/live mirror calls) are unchanged vs the pre-NITRO engine.
No network, no credentials. Runs against sandbox COPIES of BOSS in temp dirs (never the live engine/db).
Run: python3 research/test_nitro.py"""
import os, sys, json, time, shutil, sqlite3, tempfile, unittest, subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE
while ROOT != "/" and not os.path.exists(os.path.join(ROOT, "engine.py")):
    ROOT = os.path.dirname(ROOT)


def sandbox(engine_src, tag):
    sb = tempfile.mkdtemp(prefix="nitro_%s_" % tag)
    for f in ("demo_kalshi.py", "stallguard.py", "confirm.py", "crosswarn.py", "config.json"):
        shutil.copy(os.path.join(ROOT, f), sb)
    shutil.copy(engine_src, os.path.join(sb, "engine.py"))
    c = json.load(open(os.path.join(sb, "config.json")))
    c["live_trading"] = False
    c["demo_trading"] = False
    json.dump(c, open(os.path.join(sb, "config.json"), "w"))
    return sb

SB = sandbox(os.path.join(ROOT, "engine.py"), "new")
os.chdir(SB)
sys.path.insert(0, SB)
import engine as E

TK = "KXT"
NOW = 1_800_000_000.0


def mk_market(side, ask, secs_left):
    mk = {"ticker": TK, "close": NOW + secs_left}
    if side == "NO":
        mk.update(no_ask=ask, no_bid=round(ask - 0.01, 4), yes_ask=round(1 - ask + 0.01, 4), yes_bid=round(1 - ask, 4))
    else:
        mk.update(yes_ask=ask, yes_bid=round(ask - 0.01, 4), no_ask=round(1 - ask + 0.01, 4), no_bid=round(1 - ask, 4))
    return mk


def reset_paper():
    E.x("DELETE FROM trades")
    E.x("DELETE FROM events")
    E.x("DELETE FROM windows")
    E.W.clear()
    E.W["ticker"] = TK
    E.S["brti"] = 90000.0
    E.DEMO.started = False
    E.LIVE.started = False


def trades():
    return E.q("SELECT * FROM trades ORDER BY id")


class NitroRule(unittest.TestCase):
    def setUp(self):
        E.CFG["nitro"] = {"side": "no", "min_ask": 0.65, "max_ask": 0.85, "max_secs_left": 600, "min_edge": 8}

    def f(self, side="NO", ask=0.70, secs=300, edge=10):
        return E.nitro_flag(NOW, mk_market(side, ask, secs), side, ask, edge)

    def test_config_params(self):
        c = json.load(open(os.path.join(ROOT, "config.json")))
        self.assertEqual(c.get("nitro"), {"side": "no", "min_ask": 0.65, "max_ask": 0.85, "max_secs_left": 600, "min_edge": 8})
        self.assertEqual(E.NITRO_DEFAULT, {"side": "no", "min_ask": 0.65, "max_ask": 0.85, "max_secs_left": 600, "min_edge": 8})

    def test_match(self):
        self.assertEqual(self.f(), 1)
        self.assertEqual(self.f(side="no"), 1)

    def test_yes_side_never(self):
        self.assertEqual(self.f(side="YES"), 0)

    def test_ask_bounds_inclusive(self):
        self.assertEqual(self.f(ask=0.65), 1)
        self.assertEqual(self.f(ask=0.85), 1)
        self.assertEqual(self.f(ask=0.649), 0)
        self.assertEqual(self.f(ask=0.851), 0)
        self.assertEqual(self.f(ask=0.86), 0)

    def test_time_left_bound_inclusive(self):
        self.assertEqual(self.f(secs=600), 1)
        self.assertEqual(self.f(secs=601), 0)
        self.assertEqual(self.f(secs=30), 1)

    def test_edge_bound_inclusive(self):
        self.assertEqual(self.f(edge=8), 1)
        self.assertEqual(self.f(edge=7.99), 0)

    def test_bad_inputs_do_not_raise(self):
        self.assertEqual(E.nitro_flag(NOW, {"ticker": TK}, "NO", 0.7, 10), 0)
        self.assertEqual(E.nitro_flag(NOW, None, "NO", 0.7, 10), 0)
        self.assertEqual(E.nitro_flag(NOW, mk_market("NO", 0.7, 300), "NO", None, 10), 0)


class NitroStorage(unittest.TestCase):
    def setUp(self):
        E.CFG["nitro"] = {"side": "no", "min_ask": 0.65, "max_ask": 0.85, "max_secs_left": 600, "min_edge": 8}
        E.CFG["min_entry_price"] = 0.65
        reset_paper()
        self.logs = []
        self._log = E.log
        E.log = lambda *a: self.logs.append(" ".join(str(x) for x in a))

    def tearDown(self):
        E.log = self._log

    def test_column_exists(self):
        cols = [r["name"] for r in E.q("PRAGMA table_info(trades)")]
        self.assertIn("nitro", cols)

    def test_nitro_entry_stored_and_logged(self):
        E.paper_entry(NOW, mk_market("NO", 0.72, 400), "NO", 82, 0.72, 10)
        t = trades()
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["nitro"], 1)
        self.assertTrue(any(l.startswith("NITRO NO") for l in self.logs), self.logs)

    def test_non_nitro_entry_stored_zero_not_logged(self):
        E.paper_entry(NOW, mk_market("YES", 0.72, 400), "YES", 82, 0.72, 10)
        self.assertEqual(trades()[0]["nitro"], 0)
        self.assertFalse(any("NITRO" in l for l in self.logs))

    def test_floor_skip_not_labeled(self):
        E.paper_entry(NOW, mk_market("NO", 0.60, 400), "NO", 75, 0.60, 15)
        self.assertEqual(trades(), [])
        self.assertFalse(any("NITRO" in l for l in self.logs))

    def test_addon_does_not_change_label(self):
        E.paper_entry(NOW, mk_market("NO", 0.72, 500), "NO", 78, 0.72, 6)  # edge 6 -> not nitro
        E.x("UPDATE trades SET entry_ts=?", (NOW - 300,))
        E.W["trade"] = E.open_trade(TK)
        E.W.pop("last_add_ts", None)
        M = {"secs_left": 300, "p_cross": 0.05, "reversal": False, "fresh": True, "p_yes": 1}
        E.maybe_add(NOW, mk_market("NO", 0.80, 300), {"side": "NO"}, M, E.W["trade"], None)
        t = trades()[0]
        self.assertEqual(t["qty"], 2)
        self.assertEqual(t["nitro"], 0)

    def test_exit_keeps_label(self):
        E.paper_entry(NOW, mk_market("NO", 0.72, 400), "NO", 82, 0.72, 10)
        E.W["trade"] = E.open_trade(TK)
        E.paper_exit(NOW + 60, mk_market("NO", 0.60, 340), "test exit")
        t = trades()[0]
        self.assertEqual(t["status"], "exited")
        self.assertEqual(t["nitro"], 1)

    def test_csv_has_nitro(self):
        E.paper_entry(NOW, mk_market("NO", 0.72, 400), "NO", 82, 0.72, 10)
        E.write_trades_csv()
        lines = open(os.path.join(SB, "logs", "paper_trades.csv")).read().strip().splitlines()
        hdr = lines[0].split(",")
        self.assertEqual(hdr[-1], "nitro")
        self.assertEqual(lines[1].split(",")[-1], "1")

    def test_dash_last5_nitro_count_and_open(self):
        E.x("INSERT INTO windows(ticker,close_ts,result,settle_price) VALUES(?,?,?,?)", (TK, NOW + 900, "NO", 90000))
        E.paper_entry(NOW, mk_market("NO", 0.72, 400), "NO", 82, 0.72, 10)
        d = E.api_dash()
        self.assertEqual(d["pnl"]["open"][0]["nitro"], 1)
        E.W["trade"] = E.open_trade(TK)
        E.paper_exit(NOW + 60, mk_market("NO", 0.80, 340), "test exit")
        E.api_dash.__globals__  # noqa
        # last5 is cached 15s; call the uncached query path by clearing cache if available
        for name in ("CACHE", "_CACHE", "cache"):
            c = getattr(E, name, None)
            if isinstance(c, dict):
                c.clear()
        d = E.api_dash()
        w = [w for w in d["last5"] if w["ticker"] == TK]
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0]["nitro"], 1)


class Migration(unittest.TestCase):
    def test_migrate_adds_nitro_to_old_db(self):
        sb = sandbox(os.path.join(ROOT, "engine.py"), "mig")
        os.makedirs(os.path.join(sb, "data"), exist_ok=True)
        c = sqlite3.connect(os.path.join(sb, "data", "boss.sqlite"))
        c.execute("CREATE TABLE trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, qty INTEGER, entry_ts REAL, entry_price REAL, entry_fee REAL, p_entry REAL, edge REAL, exit_ts REAL, exit_price REAL, exit_fee REAL, exit_reason TEXT, result TEXT, settle_price REAL, pnl REAL, closed_ts REAL, status TEXT)")
        c.execute("INSERT INTO trades(ticker,side,qty,status) VALUES('K','NO',1,'settled')")
        c.commit(); c.close()
        out = subprocess.run([sys.executable, "-c", "import engine as E; print([r['name'] for r in E.q('PRAGMA table_info(trades)')]); print(E.q('SELECT nitro FROM trades'))"],
                             cwd=sb, capture_output=True, text=True, timeout=60)
        self.assertIn("'nitro'", out.stdout, out.stderr)
        self.assertIn("{'nitro': None}", out.stdout, out.stderr)


SCENARIO = r'''
import sys, json, time
sys.path.insert(0, ".")
import engine as E
TK = "KXT"; NOW = 1_800_000_000.0
E.CFG["min_entry_price"] = 0.65
calls = []
E.DEMO.on_buy = lambda *a: calls.append(("demo_buy",) + a)
E.LIVE.on_buy = lambda *a: calls.append(("live_buy",) + a)
E.DEMO.on_sell = lambda *a: calls.append(("demo_sell",) + a)
E.LIVE.on_sell = lambda *a: calls.append(("live_sell",) + a)
def mk(side, ask, secs):
    m = {"ticker": TK, "close": NOW + secs}
    if side == "NO": m.update(no_ask=ask, no_bid=round(ask-0.01,4), yes_ask=round(1-ask+0.01,4), yes_bid=round(1-ask,4))
    else: m.update(yes_ask=ask, yes_bid=round(ask-0.01,4), no_ask=round(1-ask+0.01,4), no_bid=round(1-ask,4))
    return m
E.S["brti"] = 90000.0
seq = [("NO",0.72,400,10), ("YES",0.72,400,10), ("NO",0.60,300,12), ("NO",0.70,800,9), ("NO",0.86,200,9),
       ("NO",0.65,600,8), ("NO",0.85,100,8), ("YES",0.50,100,8), ("NO",0.66,590,7.9)]
for side, ask, secs, edge in seq:
    E.W.clear(); E.W["ticker"] = TK
    E.x("DELETE FROM trades"); E.x("DELETE FROM events")
    E.DEMO.started = False; E.LIVE.started = False
    E.paper_entry(NOW, mk(side, ask, secs), side, ask*100 + edge, ask, edge)
    if E.q("SELECT 1 FROM trades"):
        E.x("UPDATE trades SET entry_ts=?", (NOW - 300,))
        E.W["trade"] = E.open_trade(TK); E.W.pop("last_add_ts", None)
        M = {"secs_left": 300, "p_cross": 0.05, "reversal": False, "fresh": True, "p_yes": 99 if side == "YES" else 1}
        E.maybe_add(NOW, mk(side, min(ask + 0.05, 0.95), secs - 100), {"side": side}, M, E.W["trade"], None)
        E.W["trade"] = E.open_trade(TK)
        E.paper_exit(NOW + 30, mk(side, max(ask - 0.1, 0.05) + 0.01, secs - 130), "scenario exit")
    rows = E.q("SELECT ticker,side,qty,entry_price,entry_fee,p_entry,edge,exit_price,exit_fee,exit_reason,pnl,status FROM trades ORDER BY id")
    ev = E.q("SELECT kind,side,reason FROM events ORDER BY id")
    print(json.dumps({"rows": rows, "events": ev, "calls": calls}, sort_keys=True, default=str))
    calls.clear()
'''


class TradingUnchanged(unittest.TestCase):
    def _run(self, engine_src, tag):
        sb = sandbox(engine_src, tag)
        p = subprocess.run([sys.executable, "-c", SCENARIO], cwd=sb, capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        return [json.loads(l) for l in p.stdout.strip().splitlines() if l.startswith("{")]

    def test_same_trades_events_and_mirror_calls_as_before_nitro(self):
        old = os.path.join(ROOT, "research", "engine.before_nitro.py")
        if not os.path.exists(old):
            old = os.path.join(HERE, "engine.before_nitro.py")
        if not os.path.exists(old):
            self.skipTest("pre-NITRO engine backup missing")
        a = self._run(old, "old")
        b = self._run(os.path.join(ROOT, "engine.py"), "cmp")
        self.assertEqual(len(a), 9)
        self.assertEqual(a, b)
        self.assertTrue(any(c for s in b for c in s["calls"]))

    def test_demo_kalshi_untouched(self):
        # the mirror module has no NITRO reference at all
        self.assertNotIn("nitro", open(os.path.join(ROOT, "demo_kalshi.py")).read().lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
