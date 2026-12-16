"""Tests for the BOSS LIVE mirror (real money) - sizing, caps, loss stop, LIVE.STOP, host lock, startup safety. No network."""
import os, sys, math, time, json, tempfile, unittest, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import demo_kalshi as DK


class FakeAPI:
    def __init__(self, yes_ask=0.55, no_ask=0.47, acct=0.0, cash=96.57, fill=True):
        self.yes_ask, self.no_ask, self.acct, self.cash, self.fill = yes_ask, no_ask, acct, cash, fill
        self.posts = []

    def __call__(self, method, path, params=None, body=None, signed=True, timeout=10.0):
        if method == "POST":
            self.posts.append(body)
            n = float(body["count"]) if self.fill else 0
            side = body["side"]
            yes_px = float(body["price"])
            # update the fake account position (YES positive, NO negative)
            sign = 1 if side == "bid" else -1
            self.acct += sign * n
            self._last = (body, n, yes_px)
            return {"order": {"order_id": "oid-%d" % len(self.posts), "fill_count_fp": "%.2f" % n}}
        if path == "/portfolio/fills":
            body, n, yes_px = self._last
            return {"fills": [{"count_fp": "%.2f" % n, "yes_price_dollars": "%.4f" % yes_px, "fee_cost": "0.02"}]}
        if path.startswith("/markets/"):
            return {"market": {"status": "active", "yes_ask_dollars": str(self.yes_ask), "no_ask_dollars": str(self.no_ask),
                               "yes_bid_dollars": str(round(1 - self.no_ask, 4)), "no_bid_dollars": str(round(1 - self.yes_ask, 4))}}
        if path == "/portfolio/positions":
            return {"market_positions": [{"ticker": "KXT", "position_fp": "%.2f" % self.acct}]}
        if path == "/portfolio/balance":
            return {"balance": int(round(self.cash * 100))}
        raise AssertionError("unexpected call %s %s" % (method, path))


def mk(cfg=None, api=None, dry_run=False):
    d = tempfile.mkdtemp()
    db = os.path.join(d, "t.sqlite")
    base = {"live_trading": True}
    base.update(cfg or {})
    logs = []
    m = DK.LiveMirror(base, db, logs.append, dry_run=dry_run)
    m._init_db()
    m.status = "connected"
    m.started = True
    api = api or FakeAPI()
    m.request = api
    m.balance = {"balance": int(round(api.cash * 100))}
    m.balance_t = time.time()
    m._pk = object()
    m._logs = logs
    # fix830: mirror buys require paper to hold that side; the fake DB gets a trades table and paper follows the side being bought
    import sqlite3
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, status TEXT)")
    c.commit(); c.close()
    _orig_buy = m._do_buy
    def _buy(kind, ticker, side, _o=_orig_buy, _m=m):
        c = sqlite3.connect(_m.db_path)
        c.execute("DELETE FROM trades WHERE ticker=?", (ticker,))
        c.execute("INSERT INTO trades(ticker,side,status) VALUES(?,?, 'open')", (ticker, side))
        c.commit(); c.close()
        return _o(kind, ticker, side)
    m._do_buy = _buy
    return m, api


def last_row(m):
    return m.rows("SELECT * FROM demo_orders ORDER BY id DESC LIMIT 1")[0]


class T(unittest.TestCase):
    def setUp(self):
        self.stopdir = tempfile.mkdtemp()
        self._orig_stop = DK.LIVE_STOP
        DK.LIVE_STOP = os.path.join(self.stopdir, "LIVE.STOP")

    def tearDown(self):
        DK.LIVE_STOP = self._orig_stop

    # ---- identity / separation
    def test_tables_prefix_host(self):
        m, _ = mk()
        self.assertEqual(m.T_ORD, "live_orders")
        self.assertIn("live_orders", m._sql("SELECT * FROM demo_orders WHERE client_order_id LIKE 'boss-%'"))
        self.assertIn("'boss-live-%'", m._sql("x LIKE 'boss-%'"))
        names = {r["name"] for r in m.rows("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"live_orders", "live_settlements"} <= names)
        self.assertNotIn("demo_orders", names)
        d = DK.DemoMirror({}, os.path.join(tempfile.mkdtemp(), "d.sqlite"), print)
        self.assertEqual(d._sql("SELECT * FROM demo_orders WHERE c LIKE 'boss-%'"), "SELECT * FROM demo_orders WHERE c LIKE 'boss-%'")
        self.assertEqual(d.HOST, "demo-api.kalshi.co")
        self.assertEqual(m.HOST, "api.elections.kalshi.com")

    def test_coid_prefix(self):
        m, api = mk()
        m._do_buy("ENTRY", "KXT", "YES")
        self.assertTrue(api.posts[0]["client_order_id"].startswith("boss-live-"))

    # ---- sizing
    def test_sizing_2_dollars(self):
        for ask, want in ((0.55, 4), (0.97, 3), (0.50, 4), (0.20, 10), (0.99, 3), (0.01, 200)):
            m, api = mk(api=FakeAPI(yes_ask=ask))
            m._do_buy("ENTRY", "KXT", "YES")
            self.assertEqual(float(api.posts[0]["count"]), want, ask)
            self.assertEqual(want, max(1, math.ceil(2 / ask - 1e-9)))

    def test_addon_and_flip_use_same_size(self):
        m, api = mk(api=FakeAPI(yes_ask=0.40, no_ask=0.62))
        m._do_buy("ADD", "KXT", "YES")
        self.assertEqual(float(api.posts[-1]["count"]), 5)
        m._do_sell("KXT", "YES")
        m._do_buy("ENTRY", "KXT", "NO")     # flip buy
        self.assertEqual(float(api.posts[-1]["count"]), 4)

    # ---- caps
    def test_window_cap_8(self):
        m, api = mk(api=FakeAPI(yes_ask=0.55))
        for _ in range(5):
            m._do_buy("ADD", "KXT", "YES")
        buys = [p for p in api.posts if p["side"] == "bid"]
        self.assertEqual(len(buys), 3)        # 3 x $2.20 = $6.60; a 4th ($8.80) is over $8
        self.assertIn("window $ cap", last_row(m)["note"])

    def test_orders_per_window_and_exits_exempt(self):
        m, api = mk({"live_max_usd_per_window": 20.0}, api=FakeAPI(yes_ask=0.10, no_ask=0.92, fill=False))
        for _ in range(9):
            m._do_buy("ENTRY", "KXT", "YES")
        self.assertEqual(len(api.posts), 8)
        self.assertIn("max orders per window", last_row(m)["note"])
        # BOSS now holds (make one fill) -> sells are still allowed past the order cap
        api.fill = True
        m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,order_id,status,filled,avg_price,fee,cost) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (time.time(), "KXT", "ENTRY", "buy", "YES", 3, 0.1, "boss-live-b-x", "o", "filled", 3, 0.1, 0.01, 0.3))
        api.acct = 3
        m._do_sell("KXT", "YES")
        self.assertEqual(api.posts[-1]["side"], "ask")
        self.assertEqual(float(api.posts[-1]["count"]), 3)

    def test_hard_max_clamp(self):
        m, _ = mk({"live_min_order_usd": 50, "live_max_usd_per_window": 500, "live_max_daily_loss_usd": 1000, "live_max_orders_per_window": 99})
        self.assertEqual(m.c("demo_min_order_usd"), 5.0)
        self.assertEqual(m.c("demo_max_usd_per_window"), 20.0)
        self.assertEqual(m.c("demo_max_daily_loss_usd"), 100.0)
        self.assertEqual(m.c("demo_max_orders_per_window"), 12)

    def test_defaults_and_inherited_retry_rules(self):
        m, _ = mk({"demo_retry_max_price_worse": 0.05, "demo_min_order_usd": 10})
        self.assertEqual(m.c("demo_min_order_usd"), 2.0)       # never the demo $10
        self.assertEqual(m.c("demo_max_usd_per_window"), 8.0)
        self.assertEqual(m.c("demo_max_daily_loss_usd"), 50.0)
        self.assertEqual(m.c("demo_max_orders_per_window"), 8)
        self.assertEqual(m.c("demo_retry_max_price_worse"), 0.05)   # same 5c chase cap as demo
        self.assertTrue(m.enabled())
        m2, _ = mk({"live_trading": False})
        self.assertFalse(m2.enabled())

    # ---- loss stop
    def test_daily_loss_stop_blocks_buys_not_sells(self):
        m, api = mk()
        m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,order_id,status,filled,avg_price,fee,cost) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (time.time(), "KXT", "ENTRY", "buy", "YES", 4, 0.5, "boss-live-b-y", "o", "filled", 4, 0.5, 0.07, 2.0))
        api.acct = 4
        m.ex("INSERT INTO live_settlements(ticker,result,side,count,avg_cost,fees,payout,pnl,ts) VALUES(?,?,?,?,?,?,?,?,?)",
             ("KXOLD", "NO", "YES", 100, 0.5, 0.0, 0.0, -50.0, time.time()))  # exactly -50 -> stop
        self.assertTrue(m._daily_paused()[0])
        n = len(api.posts)
        m._do_buy("ENTRY", "KXT", "YES")
        self.assertEqual(len(api.posts), n)
        self.assertIn("daily", last_row(m)["note"])
        self.assertEqual(m.state()["loss_stop"]["hit"], True)
        m._do_sell("KXT", "YES")
        self.assertEqual(api.posts[-1]["side"], "ask")

    def test_loss_just_above_limit_still_buys(self):
        m, api = mk()
        m.ex("INSERT INTO live_settlements(ticker,result,side,count,avg_cost,fees,payout,pnl,ts) VALUES(?,?,?,?,?,?,?,?,?)",
             ("KXOLD", "NO", "YES", 1, 0.5, 0.0, 0.0, -49.99, time.time()))
        m.ex("INSERT INTO live_settlements(ticker,result,side,count,avg_cost,fees,payout,pnl,ts) VALUES(?,?,?,?,?,?,?,?,?)",
             ("KXYDAY", "NO", "YES", 1, 0.5, 0.0, 0.0, -80.0, time.time() - 2 * 86400))   # an older day does not count
        m._do_buy("ENTRY", "KXT", "YES")
        self.assertEqual(len(api.posts), 1)

    # ---- LIVE.STOP
    def test_stop_file_blocks_buys_allows_exits(self):
        m, api = mk()
        m._do_buy("ENTRY", "KXT", "YES")
        self.assertEqual(len(api.posts), 1)
        open(DK.LIVE_STOP, "w").close()
        m._do_buy("ADD", "KXT", "YES")
        self.assertEqual(len(api.posts), 1)
        self.assertIn("LIVE.STOP", last_row(m)["note"])
        m._do_sell("KXT", "YES")
        self.assertEqual(len(api.posts), 2)
        self.assertEqual(api.posts[-1]["side"], "ask")
        self.assertTrue(m.state()["live_stop_file"])
        os.remove(DK.LIVE_STOP)

    # ---- host lock
    def test_host_lock(self):
        m, _ = mk()
        for bad in ("https://demo-api.kalshi.co/trade-api/v2/x", "http://api.elections.kalshi.com/x", "https://evil.com/x",
                    "https://api.elections.kalshi.com.evil.com/x"):
            with self.assertRaises(RuntimeError):
                m._assert_host(bad)
        m._assert_host("https://api.elections.kalshi.com/trade-api/v2/portfolio/balance")
        self.assertEqual(DK.LiveMirror.BASE, "https://api.elections.kalshi.com/trade-api/v2")
        h = DK._NoRedirect()
        with self.assertRaises(urllib.error.URLError):
            h.redirect_request(None, None, 302, "x", {}, "https://evil.com")
        # a tampered BASE is refused before any network call
        m2 = DK.LiveMirror({"live_trading": True}, os.path.join(tempfile.mkdtemp(), "x.sqlite"), print, dry_run=True)
        m2.BASE = "https://evil.com/trade-api/v2"
        m2._pk = None
        with self.assertRaises(RuntimeError):
            m2.request("GET", "/portfolio/balance", signed=False)
        d = DK.DemoMirror({}, os.path.join(tempfile.mkdtemp(), "d.sqlite"), print)
        with self.assertRaises(RuntimeError):
            d._assert_host("https://api.elections.kalshi.com/x")

    def test_dry_run_and_order_only_posts(self):
        m = DK.LiveMirror({"live_trading": True}, os.path.join(tempfile.mkdtemp(), "x.sqlite"), print, dry_run=True)
        with self.assertRaises(RuntimeError):
            m._pre_request("POST", "/portfolio/events/orders")
        self.assertEqual(m.blocked_calls, [("POST", "/portfolio/events/orders")])
        m.dry_run = False
        for meth, path in (("DELETE", "/portfolio/orders/x"), ("POST", "/portfolio/transfer"), ("PUT", "/x")):
            with self.assertRaises(RuntimeError):
                m._pre_request(meth, path)
        m._pre_request("POST", "/portfolio/events/orders")
        m._pre_request("GET", "/portfolio/balance")

    # ---- account safety
    def test_skip_if_opposite_held(self):
        m, api = mk(api=FakeAPI(acct=-2))
        m._do_buy("ENTRY", "KXT", "YES")
        self.assertEqual(api.posts, [])
        self.assertIn("opposite", last_row(m)["note"])

    def test_preexisting_positions_never_sold(self):
        m, api = mk(api=FakeAPI(acct=5))
        m._do_sell("KXT", "YES")                     # BOSS bought nothing -> sells nothing
        self.assertEqual(api.posts, [])
        m._do_buy("ENTRY", "KXT", "YES")             # BOSS buys 4 on top of 5 pre-existing
        m._do_sell("KXT", "YES")
        self.assertEqual(float(api.posts[-1]["count"]), 4)
        self.assertTrue(api.posts[-1]["reduce_only"])
        self.assertAlmostEqual(api.acct, 5)          # the pre-existing 5 are untouched

    def test_sell_never_more_than_account(self):
        m, api = mk()
        m._do_buy("ENTRY", "KXT", "YES")
        api.acct = 2                                  # account somehow holds less than BOSS's records
        m._do_sell("KXT", "YES")
        self.assertEqual(float(api.posts[-1]["count"]), 2)

    def test_cash_check(self):
        m, api = mk(api=FakeAPI(cash=1.50))
        m._do_buy("ENTRY", "KXT", "YES")
        self.assertEqual(api.posts, [])
        self.assertIn("not enough live cash", last_row(m)["note"])

    def test_pnl_includes_fees(self):
        m, api = mk(api=FakeAPI(yes_ask=0.50, no_ask=0.52))
        m._do_buy("ENTRY", "KXT", "YES")   # 4 @ 0.50, fee 0.02
        m._do_sell("KXT", "YES")           # 4 @ 0.48, fee 0.02
        self.assertAlmostEqual(m.pnl_today(), 4 * (0.48 - 0.50) - 0.04, places=6)


if __name__ == "__main__":
    unittest.main(verbosity=1)
