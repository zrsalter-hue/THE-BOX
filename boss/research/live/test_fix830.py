"""Tests for the Dec 15 2026 8:30-window fixes (fix830). No network."""
import os, sys, time, sqlite3, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import demo_kalshi as DK
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # research/live: test_live.py
from test_live import FakeAPI

TK = "KXT"

def mk(live=False):
    db = os.path.join(tempfile.mkdtemp(), "t.sqlite")
    c = sqlite3.connect(db)
    c.executescript("""CREATE TABLE trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, status TEXT);
    CREATE TABLE windows(ticker TEXT, close_ts REAL);
    CREATE TABLE ticks(ts REAL, ticker TEXT, p_yes REAL);""")
    c.execute("INSERT INTO windows VALUES(?,?)", (TK, time.time() + 400)); c.commit(); c.close()
    logs = []
    if live:
        m = DK.LiveMirror({"live_trading": True}, db, logs.append)
    else:
        m = DK.DemoMirror({"demo_trading": True}, db, logs.append)
    m._init_db(); m.status = "connected"; m.started = True
    api = FakeAPI(yes_ask=0.55, no_ask=0.47)
    m.request = api
    m.balance = {"balance": int(round(api.cash * 100))}; m.balance_t = time.time(); m._pk = object()
    m.logs = logs
    return m, api

def paper(m, side):
    c = sqlite3.connect(m.db_path)
    c.execute("DELETE FROM trades WHERE ticker=?", (TK,))
    if side:
        c.execute("INSERT INTO trades(ticker,side,status) VALUES(?,?,'open')", (TK, side))
    c.commit(); c.close()

def seed(m, action, side, count, px, filled):
    pre = m.COID
    return m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,order_id,status,filled,avg_price,fee,cost,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), TK, "ENTRY" if action == "buy" else "PAPER_EXIT", action, side, count, px, pre + "s-" + os.urandom(5).hex(), "oid", "filled", filled, px, 0.0, filled * px, time.time()))

def last(m):
    return m.rows("SELECT * FROM demo_orders ORDER BY id DESC LIMIT 1")[0]


class Fix1DemoExitsExempt(unittest.TestCase):
    def test_demo_sell_allowed_after_8_orders(self):
        m, api = mk()
        for i in range(8):
            seed(m, "buy" if i % 2 == 0 else "sell", "YES", 1, 0.5, 0)
        seed(m, "buy", "YES", 20, 0.5, 20); api.acct = 20
        m._do_sell(TK, "YES")
        self.assertNotIn("max orders per window", last(m)["note"] or "")
        self.assertTrue(any(p["side"] == "ask" for p in api.posts), m.logs)

    def test_demo_buys_still_capped_at_8(self):
        m, api = mk()
        for i in range(8):
            seed(m, "buy", "YES", 1, 0.5, 0)
        paper(m, "YES")
        m._do_buy("ENTRY", TK, "YES")
        self.assertEqual(api.posts, [])
        self.assertIn("max orders per window", last(m)["note"])


class Fix2LiveWindowCap(unittest.TestCase):
    def test_sold_buys_free_room_again(self):
        m, api = mk(live=True)
        paper(m, "YES")
        # three earlier live buys of $2.20 each, all sold again -> flat
        for _ in range(3):
            seed(m, "buy", "YES", 4, 0.55, 4); seed(m, "sell", "YES", 4, 0.40, 4)
        self.assertAlmostEqual(m.window_cap_used(TK), 0.0)
        m._do_buy("ENTRY", TK, "YES")
        self.assertEqual(len(api.posts), 1, last(m)["note"])

    def test_open_exposure_never_over_8(self):
        m, api = mk(live=True)
        paper(m, "YES")
        for _ in range(6):
            m._do_buy("ADD", TK, "YES")
        _, held, cost = m.boss_position(TK)[:3]
        self.assertLessEqual(cost, 8.0 + 1e-9)
        self.assertEqual(len(api.posts), 3)      # 3 x $2.20 = $6.60, 4th would be $8.80
        self.assertIn("window $ cap", last(m)["note"])

    def test_partial_exit_counts_only_remaining_cost(self):
        m, api = mk(live=True)
        seed(m, "buy", "YES", 12, 0.55, 12)      # $6.60 held
        seed(m, "sell", "YES", 8, 0.50, 8)       # 4 left, cost basis $2.20
        self.assertAlmostEqual(m.window_cap_used(TK), 2.20, places=6)

    def test_demo_cap_unchanged_gross(self):
        m, api = mk()
        seed(m, "buy", "YES", 20, 0.5, 20); seed(m, "sell", "YES", 20, 0.5, 20)
        self.assertAlmostEqual(m.window_cap_used(TK), 10.0)

    def test_live_limits_unchanged(self):
        m, _ = mk(live=True)
        self.assertEqual(m.c("demo_min_order_usd"), 2.0)
        self.assertEqual(m.c("demo_max_usd_per_window"), 8.0)
        self.assertEqual(m.c("demo_max_daily_loss_usd"), 50.0)
        self.assertEqual(DK.LIVE_HARD_MAX["live_max_usd_per_window"], 20.0)


class Fix3BuyGate(unittest.TestCase):
    def _both(self):
        return [mk(False), mk(True)]

    def test_first_buy_skipped_if_paper_already_exited(self):
        for m, api in self._both():
            paper(m, None)
            m._do_buy("ENTRY", TK, "NO")
            self.assertEqual(api.posts, [], m.LABEL)
            self.assertIn("paper no longer holds NO", last(m)["note"])

    def test_first_buy_skipped_if_paper_on_other_side(self):
        for m, api in self._both():
            paper(m, "YES")
            m._do_buy("ENTRY", TK, "NO")
            self.assertEqual(api.posts, [], m.LABEL)

    def test_buy_skipped_while_sell_retry_running(self):
        for m, api in self._both():
            paper(m, "YES")
            m.pending[(TK, "sell", "NO")] = {"action": "sell", "next": time.time() + 999}
            m._do_buy("ENTRY", TK, "YES")
            self.assertEqual(api.posts, [], m.LABEL)
            self.assertIn("sell retry still running", last(m)["note"])

    def test_buy_ok_when_paper_holds_side(self):
        for m, api in self._both():
            paper(m, "YES")
            m._do_buy("ENTRY", TK, "YES")
            self.assertEqual(len(api.posts), 1, m.LABEL)

    def test_buy_retry_waits_while_sell_retry_running_then_stops_if_paper_left(self):
        for m, api in self._both():
            paper(m, "YES")
            c = sqlite3.connect(m.db_path); c.execute("INSERT INTO ticks VALUES(?,?,?)", (time.time(), TK, 72)); c.commit(); c.close()
            m.fresh_quotes = lambda tk: {"yes_bid": 0.53, "yes_ask": 0.55, "no_bid": 0.45, "no_ask": 0.47}
            rid = seed(m, "buy", "YES", 4, 0.55, 0)
            m._schedule(TK, "ENTRY", "buy", "YES", rid, rid, 0.55, 4, tries=0)
            key = (TK, "buy", "YES")
            m.pending[(TK, "sell", "NO")] = {"action": "sell", "next": time.time() + 999}
            m.pending[key]["next"] = 0
            m._retry_step()
            self.assertEqual(api.posts, [], m.LABEL)
            self.assertIn(key, m.pending)            # kept, waits for the exit
            m.pending.pop((TK, "sell", "NO"))
            paper(m, None)
            m.pending[key]["next"] = 0
            m._retry_step()
            self.assertEqual(api.posts, [], m.LABEL)
            self.assertNotIn(key, m.pending)         # paper left -> dropped


class Wording(unittest.TestCase):
    def test_live_skip_says_live(self):
        m, api = mk(live=True)
        m._do_sell(TK, "YES")
        self.assertIn("no live contracts", last(m)["note"])
        d, _ = mk()
        d._do_sell(TK, "YES")
        self.assertIn("no demo contracts", last(d)["note"])



class StartupRecovery(unittest.TestCase):
    def test_auth_failed_recovers_after_balance_ok(self):
        import threading
        m, api = mk(live=True)
        c = sqlite3.connect(m.db_path); c.execute("ALTER TABLE windows ADD COLUMN result TEXT"); c.commit(); c.close()
        m.status = "auth failed"
        stop = {"n": 0}
        real_sleep = time.sleep
        def fake_sleep(s):
            stop["n"] += 1
            if stop["n"] > 1:
                raise SystemExit
        DK.time.sleep = fake_sleep
        try:
            m._poller()
        except SystemExit:
            pass
        finally:
            DK.time.sleep = real_sleep
        self.assertEqual(m.status, "connected")

if __name__ == "__main__":
    unittest.main(verbosity=2)
