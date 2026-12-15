"""Simulated tests of BOSS demo retry logic (no network, no credentials, temp sqlite)."""
import os, sys, sqlite3, tempfile, time, unittest
sys.path.insert(0, "/workspace/boss")
import demo_kalshi as DK

FEE = {"multiplier": 1.0, "coef": 0.07}

class Decisions(unittest.TestCase):
    def buy(self, **k):
        a = dict(side="YES", paper_side="YES", secs_left=300, min_secs=20, tries_done=0, max_tries=3, age_s=2, max_age_s=20,
                 p_side=70, ask=0.60, bid=0.58, orig_ask=0.60, max_worse=0.10, buffer_cents=1.0, fee=FEE, tick_age_s=1, tick_max_age_s=10)
        a.update(k)
        return DK.buy_retry_decision(**a)
    def test_fee_matches_engine(self):
        self.assertAlmostEqual(DK.kfee(0.5, FEE), 0.0175)
        self.assertAlmostEqual(DK.required_edge(0.60, 0.58, 1.0, FEE), DK.kfee(0.60, FEE) * 100 + 1.0 + 1.0)
    def test_buy_ok(self):
        ok, why, e, r = self.buy(); self.assertTrue(ok, why)
    def test_buy_paper_exited(self):
        self.assertFalse(self.buy(paper_side=None)[0]); self.assertFalse(self.buy(paper_side="NO")[0])
    def test_buy_time(self):
        self.assertFalse(self.buy(secs_left=15)[0])
    def test_buy_tries_age(self):
        self.assertFalse(self.buy(tries_done=3)[0]); self.assertFalse(self.buy(age_s=25)[0])
    def test_buy_ev_gone_at_fresh_ask(self):
        ok, why, e, r = self.buy(ask=0.69, bid=0.67, p_side=70); self.assertFalse(ok); self.assertIn("EV", why)
    def test_buy_ev_edge_includes_fee_buffer(self):
        # edge 3 pts but required ~ fee 1.7 + half spread 1 + buffer 1 = 3.7 -> not positive EV
        self.assertFalse(self.buy(p_side=63, ask=0.60, bid=0.58)[0])
    def test_buy_chase_limit(self):
        self.assertFalse(self.buy(ask=0.75, bid=0.74, p_side=95, orig_ask=0.60)[0])
    def test_buy_stale_p(self):
        self.assertFalse(self.buy(tick_age_s=30)[0])
    def sell(self, **k):
        a = dict(side="NO", paper_side=None, demo_held_side="NO", demo_held=31, acct_side_held=31, secs_left=200, min_secs=3, tries_done=0, max_tries=150)
        a.update(k); return DK.sell_retry_decision(**a)
    def test_sell_ok_paper_flat(self):
        ok, why, n = self.sell(); self.assertTrue(ok); self.assertEqual(n, 31)
    def test_sell_ok_paper_flipped(self):
        self.assertTrue(self.sell(paper_side="YES")[0])
    def test_sell_paper_holds_again(self):
        self.assertFalse(self.sell(paper_side="NO")[0])
    def test_sell_flat(self):
        self.assertFalse(self.sell(demo_held=0)[0])
    def test_sell_never_more_than_account(self):
        ok, why, n = self.sell(acct_side_held=10); self.assertTrue(ok); self.assertEqual(n, 10)
        self.assertFalse(self.sell(acct_side_held=0)[0])
    def test_sell_fraction_dust(self):
        self.assertFalse(self.sell(demo_held=0.31, acct_side_held=0.31)[0])
    def test_sell_window_closing(self):
        self.assertFalse(self.sell(secs_left=1)[0])

class SimMirror(unittest.TestCase):
    """Drive DemoMirror retry code against a fake demo exchange."""
    def setUp(self):
        self.db = tempfile.mktemp(suffix=".sqlite")
        c = sqlite3.connect(self.db)
        c.executescript("""CREATE TABLE trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, status TEXT);
        CREATE TABLE windows(ticker TEXT, close_ts REAL);
        CREATE TABLE ticks(ts REAL, ticker TEXT, p_yes REAL);""")
        c.commit(); c.close()
        cfg = dict(DK.DEFAULTS); cfg["demo_trading"] = True
        self.logs = []
        self.m = DK.DemoMirror(cfg, self.db, lambda s: self.logs.append(s))
        self.m._init_db(); self.m.status = "connected"
        self.tk = "KXBTC15M-TEST"
        self.x("INSERT INTO windows VALUES(?,?)", (self.tk, time.time() + 400))
        self.x("INSERT INTO ticks VALUES(?,?,?)", (time.time(), self.tk, 72))
        self.quotes = {"yes_bid": 0.58, "yes_ask": 0.60, "no_bid": 0.40, "no_ask": 0.42}
        self.m.fresh_quotes = lambda tk: dict(self.quotes)
        self.acct = 0.0
        self.m.account_position = lambda tk: self.acct
        self.orders = []
        self.fill_plan = []
        def fake_place(ticker, kind, action, side, count, px, note0=None, retry_of=None, retry_n=None):
            frac = self.fill_plan.pop(0) if self.fill_plan else 1.0
            filled = count * frac
            st = "filled" if frac >= 1 else ("partial" if frac > 0 else "unfilled")
            note = note0
            if action == "sell" and filled > 0: note = "pnl=0.0000"
            rid = self.m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,order_id,status,filled,avg_price,cost,note,retry_of,retry_n,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), ticker, kind, action, side, count, px, "boss-t-" + os.urandom(5).hex(), "oid", st, filled, px, filled * px, note, retry_of, retry_n, time.time()))
            sgn = 1 if side == "YES" else -1
            self.acct += sgn * filled * (1 if action == "buy" else -1)
            self.orders.append((action, side, count, px, st, note0))
            return {"id": rid, "status": st, "filled": filled}
        self.m._place = fake_place
    def x(self, sql, a=()):
        c = sqlite3.connect(self.db); c.execute(sql, a); c.commit(); c.close()
    def due(self):
        for v in self.m.pending.values(): v["next"] = 0
        self.m._retry_step()
    def seed(self, action, side, count, px, filled, kind="ENTRY"):
        st = "filled" if filled >= count else ("partial" if filled > 0 else "unfilled")
        return self.m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,order_id,status,filled,avg_price,cost,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), self.tk, kind, action, side, count, px, "boss-s-" + os.urandom(5).hex(), "oid", st, filled, px, filled * px, time.time())), st
    def test_unfilled_buy_retries_and_fills(self):
        self.x("INSERT INTO trades(ticker,side,status) VALUES(?,?,?)", (self.tk, "YES", "open"))
        rid, st = self.seed("buy", "YES", 17, 0.60, 0)
        self.m._maybe_schedule_retry({"id": rid, "status": st, "filled": 0}, self.tk, "ENTRY", "buy", "YES", 17, 0.60)
        self.assertEqual(len(self.m.pending), 1)
        self.quotes["yes_ask"] = 0.62; self.quotes["yes_bid"] = 0.60
        self.due()
        self.assertEqual(self.orders[-1][:4], ("buy", "YES", 17, 0.62))
        self.assertEqual(len(self.m.pending), 0)
        r = self.m.rows("SELECT note, retry_of, retry_n FROM demo_orders WHERE retry_of IS NOT NULL")
        self.assertEqual(r[0]["note"], "retry#1 of %d" % rid)
    def test_unfilled_buy_stops_when_paper_exits(self):
        rid, st = self.seed("buy", "YES", 17, 0.60, 0)
        self.m._maybe_schedule_retry({"id": rid, "status": st, "filled": 0}, self.tk, "ENTRY", "buy", "YES", 17, 0.60)
        self.due()
        self.assertEqual(self.orders, []); self.assertEqual(len(self.m.pending), 0)
    def test_unfilled_buy_gives_up_after_3(self):
        self.x("INSERT INTO trades(ticker,side,status) VALUES(?,?,?)", (self.tk, "YES", "open"))
        rid, st = self.seed("buy", "YES", 17, 0.60, 0)
        self.m._maybe_schedule_retry({"id": rid, "status": st, "filled": 0}, self.tk, "ENTRY", "buy", "YES", 17, 0.60)
        self.fill_plan = [0, 0, 0, 0]
        for _ in range(5): self.due()
        self.assertEqual(len(self.orders), 3); self.assertEqual(len(self.m.pending), 0)
    def test_partial_buy_retries_remaining_respects_cap(self):
        self.x("INSERT INTO trades(ticker,side,status) VALUES(?,?,?)", (self.tk, "YES", "open"))
        rid, st = self.seed("buy", "YES", 20, 0.60, 5)   # spent $3
        self.m._maybe_schedule_retry({"id": rid, "status": st, "filled": 5}, self.tk, "ENTRY", "buy", "YES", 20, 0.60)
        self.m.cfg["demo_max_usd_per_window"] = 9.0       # room for only 10 more at 0.60
        self.due()
        self.assertEqual(self.orders[-1][2], 10)
    def test_unfilled_sell_retries_until_flat_then_catchup(self):
        # demo holds 31 NO, sell unfilled, paper flipped to YES
        self.seed("buy", "NO", 31, 0.50, 31); self.acct = -31
        self.x("INSERT INTO trades(ticker,side,status) VALUES(?,?,?)", (self.tk, "YES", "open"))
        rid, st = self.seed("sell", "NO", 31, 0.45, 0, kind="PAPER_EXIT")
        self.m._maybe_schedule_retry({"id": rid, "status": st, "filled": 0}, self.tk, "PAPER_EXIT", "sell", "NO", 31, 0.45)
        self.fill_plan = [0, 0, 0.5, 1.0, 1.0]
        self.quotes["no_bid"] = 0.44
        for _ in range(4): self.due()
        sells = [o for o in self.orders if o[0] == "sell"]
        self.assertEqual(len(sells), 4)
        self.assertEqual(sells[0][3], 0.44)
        self.assertEqual(sells[3][2], 15)   # 15.5 left after the partial -> 15 whole contracts
        self.assertEqual([o[4] for o in sells], ["unfilled", "unfilled", "partial", "filled"])
        buys = [o for o in self.orders if o[0] == "buy"]
        self.assertEqual(len(buys), 1, self.logs)   # catch-up buy of the paper YES side the demo missed
        self.assertEqual(buys[0][1], "YES")
        notes = [r["note"] for r in self.m.rows("SELECT note FROM demo_orders WHERE retry_of IS NOT NULL AND action='buy'")]
        self.assertIn("catch-up", notes[0])
    def test_sell_stops_when_paper_back_on_side(self):
        self.seed("buy", "NO", 31, 0.50, 31); self.acct = -31
        self.x("INSERT INTO trades(ticker,side,status) VALUES(?,?,?)", (self.tk, "NO", "open"))
        rid, st = self.seed("sell", "NO", 31, 0.45, 0, kind="PAPER_EXIT")
        self.m._maybe_schedule_retry({"id": rid, "status": st, "filled": 0}, self.tk, "PAPER_EXIT", "sell", "NO", 31, 0.45)
        self.due()
        self.assertEqual(self.orders, []); self.assertEqual(len(self.m.pending), 0)
    def test_retries_not_counted_in_order_cap_but_cost_counts(self):
        rid, st = self.seed("buy", "YES", 10, 0.5, 10)
        self.m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,client_order_id,order_id,status,filled,cost,retry_of,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (time.time(), self.tk, "ENTRY", "buy", "YES", 10, "boss-r-1", "oid", "filled", 10, 5.0, rid, time.time()))
        n, spent = self.m.window_stats(self.tk)
        self.assertEqual(n, 1); self.assertAlmostEqual(spent, 10.0)

if __name__ == "__main__":
    unittest.main(verbosity=2)
