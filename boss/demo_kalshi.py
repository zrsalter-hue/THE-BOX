"""BOSS -> Kalshi DEMO exchange mirror (fake money). Mirrors paper ENTRY / ADD / PAPER_EXIT as demo IOC limit orders.

Safety:
- Base URL is HARD-CODED to https://demo-api.kalshi.co/trade-api/v2. Every request asserts the host is demo-api.kalshi.co.
- Credentials: key id + private-key PATH are read (read-only) from an env file at startup; the PEM is read in place, never copied,
  never printed or logged. Nothing secret is written anywhere.
- BOSS tracks its own demo position from its OWN order records (client_order_id prefix "boss-").
- Sells are limited to min(BOSS-held, account position on that side). Buys are skipped if the account holds the opposite side.
- Honours /workspace/boss/data/boss_demo.STOP and any .STOP/.DISABLE inside /workspace/boss (read only, never created/edited).
"""
import json, math, os, queue, sqlite3, threading, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

DEMO_BASE = "https://demo-api.kalshi.co/trade-api/v2"
DEMO_HOST = "demo-api.kalshi.co"
PREFIX = "/trade-api/v2"
COID_PREFIX = "boss-"
PHX = ZoneInfo("America/Phoenix")
BOSS_DIR = os.path.dirname(os.path.abspath(__file__))
OWN_STOP = os.path.join(BOSS_DIR, "data", "boss_demo.STOP")

DEFAULTS = {
    "demo_trading": False,
    "demo_env_file": "/workspace/btc15-strong-momentum/.env",
    "demo_key_path_override": None,
    "demo_min_order_usd": 10.0,
    "demo_max_usd_per_window": 40.0,
    "demo_max_daily_loss_usd": 150.0,
    "demo_max_orders_per_window": 8,
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        raise urllib.error.URLError("redirect refused (demo-only client)")


class DemoError(Exception):
    def __init__(self, status, body):
        super().__init__("HTTP %s: %s" % (status, str(body)[:200]))
        self.status = status
        self.body = body


def _assert_demo(url):
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.hostname != DEMO_HOST:
        raise RuntimeError("refusing non-demo Kalshi host %r" % (u.hostname,))


def _f(v, d=0.0):
    try:
        return float(v) if v not in (None, "") else d
    except Exception:
        return d


class DemoMirror:
    def __init__(self, cfg, db_path, log):
        self.cfg = cfg
        self.log = log
        self.db_path = db_path
        self.q = queue.Queue()
        self.status = "starting"
        self.status_detail = ""
        self.balance = None
        self.balance_t = 0
        self.key_id = None
        self._pk = None
        self._opener = urllib.request.build_opener(_NoRedirect)
        self.started = False
        self.last_err = None
        _assert_demo(DEMO_BASE)

    def c(self, k):
        return self.cfg.get(k, DEFAULTS.get(k))

    def enabled(self):
        return bool(self.c("demo_trading"))

    # ---------------- credentials (never logged)
    def _load_credentials(self):
        from cryptography.hazmat.primitives import serialization
        env = {}
        path = self.c("demo_env_file")
        if path and os.path.exists(path):
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env[k.strip()] = v.strip().strip('"').strip("'")
        kid = env.get("KALSHI_API_KEY_ID")
        kp = self.c("demo_key_path_override") or env.get("KALSHI_PRIVATE_KEY_PATH")
        if not kid or not kp:
            raise RuntimeError("demo key id / key path not found in env file")
        if not os.path.isabs(kp):
            kp = os.path.join(os.path.dirname(path), kp)
        rp = os.path.realpath(kp)
        base = os.path.basename(rp).lower()
        if "kalshi-live" in rp or "prod" in base or "demo" not in base:
            raise RuntimeError("refusing key file that is not a demo key")
        with open(rp, "rb") as fh:
            pk = serialization.load_pem_private_key(fh.read(), None)
        self.key_id, self._pk = kid, pk

    def _headers(self, method, full_path):
        import base64
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        ts = str(int(time.time() * 1000))
        sig = self._pk.sign(("%s%s%s" % (ts, method, full_path)).encode(),
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(), "Content-Type": "application/json", "Accept": "application/json"}

    def request(self, method, path, params=None, body=None, signed=True, timeout=10.0):
        full = PREFIX + path
        url = DEMO_BASE + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        _assert_demo(url)          # checked on EVERY request
        _assert_demo(DEMO_BASE)
        data = json.dumps(body).encode() if body is not None else None
        hdr = self._headers(method, full) if signed else {"Accept": "application/json"}
        req = urllib.request.Request(url, data=data, method=method, headers=hdr)
        try:
            with self._opener.open(req, timeout=timeout) as r:
                raw = r.read()
                _assert_demo(r.geturl())
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")
            try:
                txt = json.loads(txt)
            except Exception:
                pass
            raise DemoError(e.code, txt)

    # ---------------- db (own connection; WAL allows concurrent access with the engine)
    def _db(self):
        c = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self):
        c = self._db()
        c.executescript("""
        CREATE TABLE IF NOT EXISTS demo_orders(id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, kind TEXT, action TEXT, side TEXT,
          req_count INTEGER, limit_price REAL, client_order_id TEXT UNIQUE, order_id TEXT, status TEXT, filled REAL, avg_price REAL,
          fee REAL, cost REAL, note TEXT, updated_ts REAL);
        CREATE INDEX IF NOT EXISTS demo_orders_tk ON demo_orders(ticker);
        CREATE TABLE IF NOT EXISTS demo_settlements(ticker TEXT PRIMARY KEY, result TEXT, side TEXT, count REAL, avg_cost REAL,
          fees REAL, payout REAL, pnl REAL, ts REAL);
        """)
        c.close()

    def rows(self, sql, args=()):
        c = self._db()
        try:
            return [dict(r) for r in c.execute(sql, args)]
        finally:
            c.close()

    def ex(self, sql, args=()):
        c = self._db()
        try:
            return c.execute(sql, args).lastrowid
        finally:
            c.close()

    # ---------------- lifecycle
    def start(self):
        self._init_db()
        if not self.enabled():
            self.status = "disabled"
            return
        try:
            self._load_credentials()
            b = self.request("GET", "/portfolio/balance")
            self.balance = b
            self.balance_t = time.time()
            self.status = "connected"
            bal = _f(b.get("balance_dollars"), _f(b.get("balance")) / 100)
            self.log("DEMO mirror connected (demo-api.kalshi.co), balance $%.2f" % bal)
        except Exception as e:
            self.status = "auth failed"
            self.status_detail = "%s: %s" % (type(e).__name__, str(e)[:120])
            self.log("DEMO mirror auth failed: " + self.status_detail)
        threading.Thread(target=self._worker, name="demo_mirror", daemon=True).start()
        threading.Thread(target=self._poller, name="demo_poll", daemon=True).start()
        self.started = True

    # ---------------- hooks from the engine (never raise, never block)
    def on_buy(self, kind, ticker, side):
        try:
            if self.started and self.enabled():
                self.q.put(("buy", kind, ticker, side))
        except Exception:
            pass

    def on_sell(self, ticker, side):
        try:
            if self.started and self.enabled():
                self.q.put(("sell", "PAPER_EXIT", ticker, side))
        except Exception:
            pass

    def on_settle(self, ticker, result):
        try:
            if self.started:
                self.q.put(("settle", "SETTLE", ticker, result))
        except Exception:
            pass

    # ---------------- BOSS position from BOSS's own order records
    def _walk(self, rs):
        side = None; held = 0.0; cost = 0.0; buyfee = 0.0; bought = 0.0
        for r in rs:
            f = _f(r["filled"])
            if r["action"] == "buy":
                if held <= 1e-9:
                    # multi-trade (Dec 14, 2026): a new position after BOSS went flat starts fresh, so the buy-fee allocation of a later
                    # sell / settlement only counts the buys of the CURRENT position (several entries/exits per window are possible).
                    held = 0.0; cost = 0.0; buyfee = 0.0; bought = 0.0
                side = r["side"]; cost += f * _f(r["avg_price"]); held += f
                buyfee += _f(r["fee"]); bought += f
            else:
                if held > 0:
                    cost -= (cost / held) * min(f, held)
                held -= f
        return side, max(held, 0.0), max(cost, 0.0), buyfee, bought

    def boss_position(self, ticker):
        rs = self.rows("SELECT * FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%' AND filled>0 ORDER BY ts, id", (ticker,))
        return self._walk(rs)

    def window_stats(self, ticker):
        rs = self.rows("SELECT * FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%' AND order_id IS NOT NULL", (ticker,))
        spent = sum(_f(r["cost"]) for r in rs if r["action"] == "buy")
        return len(rs), spent

    # ---------------- guards
    def stop_reason(self):
        if os.path.exists(OWN_STOP):
            return "boss_demo.STOP present"
        for p in (os.path.join(BOSS_DIR, ".STOP"), os.path.join(BOSS_DIR, ".DISABLE"),
                  os.path.join(BOSS_DIR, "data", ".STOP"), os.path.join(BOSS_DIR, "data", ".DISABLE")):
            if os.path.exists(p):
                return os.path.basename(p) + " present in BOSS folder"
        return None

    def account_position(self, ticker):
        p = self.request("GET", "/portfolio/positions", {"ticker": ticker, "limit": 50})
        for m in p.get("market_positions") or []:
            if m.get("ticker") == ticker:
                return _f(m.get("position_fp", m.get("position")))
        return 0.0

    def market(self, ticker):
        return (self.request("GET", "/markets/" + ticker, signed=False) or {}).get("market") or {}

    # ---------------- worker
    def _worker(self):
        while True:
            job = self.q.get()
            try:
                if job[0] == "buy":
                    self._do_buy(job[1], job[2], job[3])
                elif job[0] == "sell":
                    self._do_sell(job[2], job[3])
                elif job[0] == "settle":
                    self._do_settle(job[2], job[3])
            except Exception as e:
                self.last_err = "%s: %s" % (type(e).__name__, str(e)[:150])
                self.log("DEMO mirror job error: " + self.last_err)
                try:
                    self._skip(job[2], "PAPER_EXIT" if job[0] == "sell" else job[1], job[0], None, "error: " + self.last_err, "error")
                except Exception:
                    pass

    def _skip(self, ticker, kind, action, side, note, status="skipped"):
        coid = COID_PREFIX + "skip-" + os.urandom(6).hex()
        self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,client_order_id,status,filled,note,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (time.time(), ticker, kind, action, side, coid, status, 0, note, time.time()))
        self.log("DEMO %s %s %s: %s" % (action, kind, ticker, note))

    def _daily_paused(self):
        pnl = self.pnl_today()
        return pnl <= -abs(_f(self.c("demo_max_daily_loss_usd"), 150)), pnl

    def _do_buy(self, kind, ticker, side):
        if self.status not in ("connected", "error"):
            return self._skip(ticker, kind, "buy", side, "skipped: demo not connected (%s)" % self.status)
        sr = self.stop_reason()
        if sr:
            return self._skip(ticker, kind, "buy", side, "skipped: " + sr, "blocked")
        paused, dpnl = self._daily_paused()
        if paused:
            return self._skip(ticker, kind, "buy", side, "skipped: daily demo loss limit hit (%+.2f)" % dpnl, "blocked")
        n_orders, spent = self.window_stats(ticker)
        if n_orders >= int(self.c("demo_max_orders_per_window")):
            return self._skip(ticker, kind, "buy", side, "skipped: max orders per window reached")
        m = self.market(ticker)
        if (m.get("status") or "").lower() not in ("active", "open"):
            return self._skip(ticker, kind, "buy", side, "skipped: demo market not open (%s)" % m.get("status"))
        ask = _f(m.get("yes_ask_dollars") if side == "YES" else m.get("no_ask_dollars"))
        if not (0 < ask < 1):
            return self._skip(ticker, kind, "buy", side, "skipped: no demo ask")
        held_side, held = self.boss_position(ticker)[:2]
        if held > 0 and held_side and held_side != side:
            return self._skip(ticker, kind, "buy", side, "skipped: BOSS already holds the other side")
        acct = self.account_position(ticker)
        if (side == "YES" and acct < 0) or (side == "NO" and acct > 0):
            return self._skip(ticker, kind, "buy", side, "skipped: opposite side held by another bot")
        count = int(math.ceil(_f(self.c("demo_min_order_usd"), 10) / ask - 1e-9))
        notional = count * ask
        cap = _f(self.c("demo_max_usd_per_window"), 40)
        if spent + notional > cap + 1e-9:
            return self._skip(ticker, kind, "buy", side, "skipped: window $ cap (%.2f spent + %.2f > %.2f)" % (spent, notional, cap))
        self._place(ticker, kind, "buy", side, count, ask)

    def _do_sell(self, ticker, side):
        if self.status not in ("connected", "error"):
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: demo not connected (%s)" % self.status)
        held_side, held = self.boss_position(ticker)[:2]
        if held <= 0:
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: BOSS holds no demo contracts here")
        side = held_side or side
        sr = self.stop_reason()
        if sr:
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: " + sr, "blocked")
        n_orders, _ = self.window_stats(ticker)
        if n_orders >= int(self.c("demo_max_orders_per_window")):
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: max orders per window reached")
        m = self.market(ticker)
        if (m.get("status") or "").lower() not in ("active", "open"):
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: demo market not open (%s)" % m.get("status"))
        bid = _f(m.get("yes_bid_dollars") if side == "YES" else m.get("no_bid_dollars"))
        if not (0 < bid < 1):
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: no demo bid")
        acct = self.account_position(ticker)
        acct_side = acct if side == "YES" else -acct
        count = int(math.floor(min(held, max(acct_side, 0.0)) + 1e-9))
        if count < 1:
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: nothing sellable (BOSS held %g, account %g)" % (held, acct))
        self._place(ticker, "PAPER_EXIT", "sell", side, count, bid)

    def _place(self, ticker, kind, action, side, count, px):
        s = side.lower()
        coid = COID_PREFIX + action[0] + "-" + os.urandom(8).hex()
        rid = self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,status,filled,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), ticker, kind, action, side, count, px, coid, "sending", 0, time.time()))
        yes_px = px if s == "yes" else 1 - px
        if action == "buy":
            body_side, reduce = ("bid" if s == "yes" else "ask"), False
        else:
            body_side, reduce = ("ask" if s == "yes" else "bid"), True
        body = {"ticker": ticker, "client_order_id": coid, "side": body_side, "count": "%d.00" % int(count), "price": "%.4f" % yes_px,
                "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross",
                "post_only": False, "reduce_only": reduce, "cancel_order_on_pause": True}
        try:
            resp = self.request("POST", "/portfolio/events/orders", body=body)
        except DemoError as e:
            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("rejected", "HTTP %s: %s" % (e.status, str(e.body)[:150]), time.time(), rid))
            self.log("DEMO %s %s rejected HTTP %s" % (action, ticker, e.status))
            return
        except Exception as e:
            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("unknown", type(e).__name__, time.time(), rid))
            raise
        order = resp.get("order", resp) if isinstance(resp, dict) else {}
        oid = order.get("order_id") or resp.get("order_id")
        filled_resp = _f(order.get("fill_count_fp") or order.get("fill_count") or resp.get("fill_count_fp") or resp.get("fill_count"))
        fills = []
        for _ in range(4):
            if not oid or filled_resp == 0:
                break
            try:
                fills = (self.request("GET", "/portfolio/fills", {"order_id": oid, "limit": 50}) or {}).get("fills") or []
            except Exception:
                fills = []
            if fills:
                break
            time.sleep(0.8)
        cnt = amt = fee = 0.0
        o = "no" if s == "yes" else "yes"
        for f in fills:
            c = _f(f.get("count_fp") or f.get("count"))
            if f.get(s + "_price_dollars") not in (None, ""):
                p = _f(f[s + "_price_dollars"])
            elif f.get(o + "_price_dollars") not in (None, ""):
                p = 1 - _f(f[o + "_price_dollars"])
            else:
                p = px
            cnt += c; amt += c * p
            fee += _f(f.get("fee_cost") or f.get("fee_cost_dollars"))
        if not fills and filled_resp > 0:
            cnt = filled_resp
            yp = order.get("average_fill_price")
            p = _f(yp, px if s == "yes" else 1 - px)
            p = p if s == "yes" else 1 - p
            amt = cnt * p
            fee = cnt * _f(order.get("average_fee_paid"))
        avg = amt / cnt if cnt else None
        status = "filled" if cnt >= count - 1e-9 else ("partial" if cnt > 0 else "unfilled")
        note = None
        if action == "sell" and cnt > 0:
            before = self.rows("SELECT * FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%' AND filled>0 AND id<? ORDER BY ts, id", (ticker, rid))
            _, held_b, cost_b, buyfee, bought = self._walk(before)
            avg_cost = cost_b / held_b if held_b > 0 else 0
            alloc = (buyfee / bought) * cnt if bought > 0 else 0
            note = "pnl=%.4f" % (cnt * (avg - avg_cost) - fee - alloc)
        self.ex("UPDATE demo_orders SET order_id=?, status=?, filled=?, avg_price=?, fee=?, cost=?, note=?, updated_ts=? WHERE id=?",
                (oid, status, cnt, avg, fee, amt, note, time.time(), rid))
        self.log("DEMO %s %s %s %s req %d @ %.2f -> %s filled %g" % (action.upper(), kind, ticker, side, count, px, status, cnt)
                 + (" avg %.3f fee %.3f" % (avg, fee) if cnt else ""))

    def _do_settle(self, ticker, result):
        side, held, cost, buyfee, bought = self.boss_position(ticker)
        if held <= 0 or result not in ("YES", "NO"):
            return
        if self.rows("SELECT 1 FROM demo_settlements WHERE ticker=?", (ticker,)):
            return
        # fees of buys attributable to the contracts still held (proportional)
        fees = (buyfee / bought) * held if bought > 0 else 0.0
        payout = held * (1.0 if side == result else 0.0)
        pnl = payout - cost - fees
        self.ex("INSERT OR REPLACE INTO demo_settlements(ticker,result,side,count,avg_cost,fees,payout,pnl,ts) VALUES(?,?,?,?,?,?,?,?,?)",
                (ticker, result, side, held, cost / held if held else 0, fees, payout, pnl, time.time()))
        self.log("DEMO settle %s %s: BOSS held %g %s -> pnl %+.2f" % (ticker, result, held, side, pnl))

    # ---------------- pnl
    def _sell_pnls(self):
        out = []
        for r in self.rows("SELECT ts, note FROM demo_orders WHERE action='sell' AND filled>0 AND note LIKE 'pnl=%' AND client_order_id LIKE 'boss-%'"):
            try:
                out.append((r["ts"], float(r["note"][4:])))
            except Exception:
                pass
        return out

    def pnl_today(self):
        today = datetime.now(PHX).date()
        tot = sum(p for ts, p in self._sell_pnls() if datetime.fromtimestamp(ts, PHX).date() == today)
        for r in self.rows("SELECT ts,pnl FROM demo_settlements"):
            if datetime.fromtimestamp(r["ts"], PHX).date() == today:
                tot += _f(r["pnl"])
        return tot

    def pnl_all(self):
        return sum(p for _, p in self._sell_pnls()) + sum(_f(r["pnl"]) for r in self.rows("SELECT pnl FROM demo_settlements"))

    def _poller(self):
        while True:
            try:
                if self._pk is not None:
                    self.balance = self.request("GET", "/portfolio/balance")
                    self.balance_t = time.time()
                    if self.status == "error":
                        self.status = "connected"
                for r in self.rows("SELECT DISTINCT o.ticker, w.result FROM demo_orders o JOIN windows w ON w.ticker=o.ticker "
                                   "WHERE o.client_order_id LIKE 'boss-%' AND o.filled>0 AND w.result IN ('YES','NO') "
                                   "AND o.ticker NOT IN (SELECT ticker FROM demo_settlements)"):
                    self._do_settle(r["ticker"], r["result"])
            except Exception as e:
                self.last_err = "%s: %s" % (type(e).__name__, str(e)[:120])
                if self.status == "connected" and not (isinstance(e, DemoError) and e.status == 429):
                    self.status = "error"   # a 429 (rate limit, shared demo account) is transient: keep "connected"
                    self.status_detail = self.last_err
            time.sleep(30)

    # ---------------- dashboard
    def state(self):
        out = {"enabled": self.enabled(), "status": self.status, "detail": self.status_detail, "host": DEMO_HOST,
               "balance": None, "pnl_today": None, "pnl_all": None, "last_order": None, "positions": [], "filled_events": []}
        try:
            if self.balance:
                b = self.balance
                out["balance"] = _f(b.get("balance_dollars"), _f(b.get("balance")) / 100)
                out["balance_age_s"] = round(time.time() - self.balance_t, 1)
            out["pnl_today"] = round(self.pnl_today(), 2)
            out["pnl_all"] = round(self.pnl_all(), 2)
            out["stop"] = self.stop_reason()
            out["paused"] = bool(self._daily_paused()[0])
            for r in self.rows("SELECT DISTINCT o.ticker FROM demo_orders o LEFT JOIN windows w ON w.ticker=o.ticker WHERE o.client_order_id LIKE 'boss-%' "
                               "AND o.filled>0 AND w.result IS NULL AND o.ticker NOT IN (SELECT ticker FROM demo_settlements)"):
                side, held, cost = self.boss_position(r["ticker"])[:3]
                if held > 0:
                    out["positions"].append({"ticker": r["ticker"], "side": side, "count": held, "avg": round(cost / held, 4), "usd": round(cost, 2)})
            lo = self.rows("SELECT * FROM demo_orders WHERE client_order_id LIKE 'boss-%' ORDER BY id DESC LIMIT 1")
            if lo:
                r = lo[0]
                out["last_order"] = {k: r[k] for k in ("ts", "ticker", "kind", "action", "side", "req_count", "limit_price", "status", "filled", "avg_price", "fee", "note", "order_id")}
            out["filled_events"] = [{"ts": r["ts"], "ticker": r["ticker"], "kind": r["kind"], "filled": r["filled"]}
                                    for r in self.rows("SELECT ts,ticker,kind,filled FROM demo_orders WHERE filled>0 AND client_order_id LIKE 'boss-%' ORDER BY id DESC LIMIT 40")]
            out["orders_sent"] = self.rows("SELECT COUNT(*) n FROM demo_orders WHERE order_id IS NOT NULL")[0]["n"]
        except Exception as e:
            out["detail"] = type(e).__name__
        return out
