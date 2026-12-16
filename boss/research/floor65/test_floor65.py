"""Tests for floor65 (Dec 16, 2026): 65c minimum BUY price on paper entries, flip buys, add-ons and demo/live mirror buys
(first attempt, retry, catch-up). SELLS/EXITS must be unaffected. No network, no credentials.
Paper tests run against a sandbox COPY of BOSS in a temp dir (never the live engine/db).
Run: python3 research/test_floor65.py"""
import os, sys, json, time, shutil, sqlite3, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = HERE
while ROOT != "/" and not os.path.exists(os.path.join(ROOT, "engine.py")):
    ROOT = os.path.dirname(ROOT)
SB = tempfile.mkdtemp(prefix="floor65_sb_")
for f in ("engine.py", "demo_kalshi.py", "stallguard.py", "confirm.py", "crosswarn.py", "config.json"):
    shutil.copy(os.path.join(ROOT, f), SB)
_c = json.load(open(os.path.join(SB, "config.json")))
_c["live_trading"] = False
_c["demo_trading"] = False
json.dump(_c, open(os.path.join(SB, "config.json"), "w"))
os.chdir(SB)
sys.path.insert(0, SB)
import engine as E
import demo_kalshi as DK
for _p in (HERE, os.path.join(HERE, "live"), os.path.join(ROOT, "research"), os.path.join(ROOT, "research", "live")):
    sys.path.insert(0, _p)
from test_live import FakeAPI

TK = "KXT"  # FakeAPI reports positions for ticker KXT


def set_floor(v):
    if v is None:
        E.CFG.pop("min_entry_price", None)
    else:
        E.CFG["min_entry_price"] = v


def reset_paper():
    E.x("DELETE FROM trades")
    E.x("DELETE FROM events")
    E.W.clear()
    E.W["ticker"] = TK
    E.S["brti"] = 90000.0


def mk_market(yes_ask, no_ask):
    return {"ticker": TK, "yes_ask": yes_ask, "no_ask": no_ask, "yes_bid": round(1 - no_ask, 4), "no_bid": round(1 - yes_ask, 4)}


def trades():
    return E.q("SELECT * FROM trades ORDER BY id")


def skips():
    return E.q("SELECT * FROM events WHERE kind='SKIP' ORDER BY id")


class PaperFloor(unittest.TestCase):
    def setUp(self):
        set_floor(0.65)
        reset_paper()
        E.DEMO.started = False
        E.LIVE.started = False

    def test_config_default_and_local_config(self):
        self.assertEqual(E.DEFAULT_CFG.get("min_entry_price"), 0.65)
        self.assertEqual(json.load(open(os.path.join(ROOT, "config.json"))).get("min_entry_price"), 0.65)

    def test_entry_below_floor_skipped(self):
        E.paper_entry(time.time(), mk_market(0.42, 0.58), "NO", 70, 0.58, 10)
        self.assertEqual(trades(), [])
        sk = skips()
        self.assertEqual(len(sk), 1)
        self.assertIn("SKIP buy NO @ 58c < 65c floor", sk[0]["reason"])

    def test_skip_logged_once_per_window_side(self):
        for _ in range(5):
            E.paper_entry(time.time(), mk_market(0.42, 0.58), "NO", 70, 0.58, 10)
        E.paper_entry(time.time(), mk_market(0.50, 0.50), "YES", 70, 0.50, 10)
        self.assertEqual(len(skips()), 2)  # one for NO, one for YES
        self.assertEqual(trades(), [])

    def test_entry_at_floor_allowed(self):
        E.paper_entry(time.time(), mk_market(0.65, 0.36), "YES", 80, 0.65, 10)
        t = trades()
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["side"], "YES")
        self.assertAlmostEqual(t[0]["entry_price"], 0.65)

    def test_entry_above_floor_allowed(self):
        E.paper_entry(time.time(), mk_market(0.36, 0.80), "NO", 90, 0.80, 8)
        self.assertEqual(len(trades()), 1)

    def test_flip_buy_below_floor_skipped(self):
        E.paper_entry(time.time(), mk_market(0.36, 0.55), "NO", 70, 0.55, 10, flip="YES>NO")
        self.assertEqual(trades(), [])

    def _open_winner(self, side="YES", px=0.80):
        E.paper_entry(time.time(), mk_market(px if side == "YES" else 1 - px, px if side == "NO" else 1 - px), side, 90, px, 8)
        E.x("UPDATE trades SET entry_ts=?", (time.time() - 300,))
        E.W["trade"] = E.open_trade(TK)
        E.W.pop("last_add_ts", None)
        self.assertEqual(E.W["trade"]["status"], "open")

    def _add(self, ask):
        mk = mk_market(ask, round(1 - ask + 0.01, 4))
        M = {"secs_left": 300, "p_cross": 0.05, "reversal": False, "fresh": True, "p_yes": 99}
        E.maybe_add(time.time(), mk, {"side": "YES"}, M, E.W["trade"], None)

    def test_addon_below_floor_skipped(self):
        self._open_winner()
        self._add(0.60)
        t = trades()
        self.assertEqual(t[0]["qty"], 1)
        self.assertTrue(any("SKIP add YES @ 60c < 65c floor" in s["reason"] for s in skips()))

    def test_addon_above_floor_allowed(self):
        self._open_winner()
        self._add(0.85)
        self.assertEqual(trades()[0]["qty"], 2)

    def test_exit_below_floor_unaffected(self):
        self._open_winner()
        E.paper_exit(time.time(), mk_market(0.31, 0.70), "test exit")
        t = trades()[0]
        self.assertEqual(t["status"], "exited")
        self.assertAlmostEqual(t["exit_price"], 0.30)

    def test_exit_of_position_entered_below_floor_unaffected(self):
        # a legacy position bought at 50c before the floor existed must still be sellable at any price
        set_floor(None)
        E.paper_entry(time.time(), mk_market(0.50, 0.51), "YES", 70, 0.50, 10)
        set_floor(0.65)
        E.W["trade"] = E.open_trade(TK)
        E.paper_exit(time.time(), mk_market(0.21, 0.80), "test exit")
        self.assertEqual(trades()[0]["status"], "exited")

    def test_floor_off_when_zero(self):
        set_floor(0)
        E.paper_entry(time.time(), mk_market(0.42, 0.58), "NO", 70, 0.58, 10)
        self.assertEqual(len(trades()), 1)


def mirror(live=False, floor=0.65, yes_ask=0.55, no_ask=0.47):
    db = os.path.join(tempfile.mkdtemp(), "t.sqlite")
    c = sqlite3.connect(db)
    c.executescript("""CREATE TABLE trades(id INTEGER PRIMARY KEY, ticker TEXT, side TEXT, status TEXT);
    CREATE TABLE windows(ticker TEXT, close_ts REAL);
    CREATE TABLE ticks(ts REAL, ticker TEXT, p_yes REAL);""")
    c.execute("INSERT INTO windows VALUES(?,?)", (TK, time.time() + 400))
    c.execute("INSERT INTO ticks VALUES(?,?,?)", (time.time(), TK, 80))
    c.commit(); c.close()
    cfg = {"live_trading": True} if live else {"demo_trading": True}
    if floor is not None:
        cfg["min_entry_price"] = floor
    logs = []
    m = DK.LiveMirror(cfg, db, logs.append) if live else DK.DemoMirror(cfg, db, logs.append)
    m._init_db(); m.status = "connected"; m.started = True
    api = FakeAPI(yes_ask=yes_ask, no_ask=no_ask)
    m.request = api
    m.balance = {"balance": int(round(api.cash * 100))}; m.balance_t = time.time(); m._pk = object()
    m.logs = logs
    c = sqlite3.connect(db)
    c.execute("INSERT INTO trades(ticker,side,status) VALUES(?,?,'open')", (TK, "YES"))
    c.commit(); c.close()
    return m, api


def buys(api):
    return [p for p in api.posts if not p.get("reduce_only")]


class MirrorFloor(unittest.TestCase):
    def test_demo_buy_below_floor_skipped(self):
        m, api = mirror(yes_ask=0.55)
        m._do_buy("ENTRY", TK, "YES")
        self.assertEqual(api.posts, [])
        self.assertIn("entry floor", m.rows("SELECT note FROM demo_orders ORDER BY id DESC LIMIT 1")[0]["note"])

    def test_live_buy_below_floor_skipped(self):
        m, api = mirror(live=True, yes_ask=0.55)
        m._do_buy("ENTRY", TK, "YES")
        self.assertEqual(api.posts, [])

    def test_live_addon_below_floor_skipped(self):
        m, api = mirror(live=True, no_ask=0.60)
        c = sqlite3.connect(m.db_path); c.execute("UPDATE trades SET side='NO'"); c.commit(); c.close()
        m._do_buy("ADD", TK, "NO")
        self.assertEqual(api.posts, [])

    def test_mirror_buy_at_and_above_floor_allowed(self):
        for live in (False, True):
            for px in (0.65, 0.80):
                m, api = mirror(live=live, yes_ask=px)
                m._do_buy("ENTRY", TK, "YES")
                self.assertEqual(len(buys(api)), 1, (live, px, m.logs))

    def test_no_floor_key_means_off(self):
        m, api = mirror(floor=None, yes_ask=0.55)
        m._do_buy("ENTRY", TK, "YES")
        self.assertEqual(len(buys(api)), 1)

    def test_place_blocks_buy_below_floor_directly(self):
        m, api = mirror(live=True)
        res = m._place(TK, "ENTRY", "buy", "YES", 3, 0.60)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(api.posts, [])

    def test_mirror_sell_below_floor_unaffected(self):
        for live in (False, True):
            m, api = mirror(live=live, yes_ask=0.30, no_ask=0.72)
            pre = m.COID
            m.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,order_id,status,filled,avg_price,fee,cost,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (time.time(), TK, "ENTRY", "buy", "YES", 4, 0.70, pre + "s-x", "oid", "filled", 4, 0.70, 0.0, 2.8, time.time()))
            api.acct = 4
            c = sqlite3.connect(m.db_path); c.execute("DELETE FROM trades"); c.commit(); c.close()  # paper exited
            m._do_sell(TK, "YES")
            self.assertTrue(any(p.get("reduce_only") for p in api.posts), (live, m.logs))
            res = m._place(TK, "PAPER_EXIT", "sell", "YES", 1, 0.20)
            self.assertNotEqual(res["status"], "blocked")

    def _retry(self, live, fresh_ask):
        m, api = mirror(live=live, yes_ask=0.70)
        m._schedule(TK, "ENTRY", "buy", "YES", 1, 1, 0.70, 3, tries=0)
        m.fresh_quotes = lambda tk: {"yes_bid": round(fresh_ask - 0.01, 4), "yes_ask": fresh_ask,
                                     "no_bid": round(1 - fresh_ask - 0.01, 4), "no_ask": round(1 - fresh_ask, 4)}
        for v in m.pending.values():
            v["next"] = 0
        m._retry_step()
        return m, api

    def test_mirror_retry_below_floor_blocked(self):
        for live in (False, True):
            m, api = self._retry(live, 0.62)
            self.assertEqual(buys(api), [], (live, m.logs))
            notes = [r["note"] or "" for r in m.rows("SELECT note FROM %s" % m.T_ORD)]
            self.assertTrue(any("entry floor" in n for n in notes), (live, notes, m.logs))

    def test_mirror_retry_above_floor_allowed(self):
        for live in (False, True):
            m, api = self._retry(live, 0.71)
            self.assertEqual(len(buys(api)), 1, (live, m.logs))

    def test_catchup_buy_below_floor_blocked(self):
        for live in (False, True):
            m, api = mirror(live=live, yes_ask=0.60)
            m.fresh_quotes = lambda tk: {"yes_bid": 0.59, "yes_ask": 0.60, "no_bid": 0.39, "no_ask": 0.41}
            m._catchup_buy(TK, {"orig_id": 1, "t0": time.time()})
            self.assertEqual(buys(api), [], (live, m.logs))
            self.assertTrue(any("entry floor" in l for l in m.logs), (live, m.logs))

    def test_catchup_buy_above_floor_allowed(self):
        m, api = mirror(live=True, yes_ask=0.75)
        m.fresh_quotes = lambda tk: {"yes_bid": 0.74, "yes_ask": 0.75, "no_bid": 0.24, "no_ask": 0.26}
        m._catchup_buy(TK, {"orig_id": 1, "t0": time.time()})
        self.assertEqual(len(buys(api)), 1, m.logs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
