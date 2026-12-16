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
    # retry of unfilled / partly filled IOC demo orders (Dec 15, 2026, Zach: "If it tries placing an order and it doesn't go
    # through because price change it needs to try placing it if the signal is still there")
    "demo_retry_enabled": True,
    "demo_retry_sell_fast_tries": 5,        # sells: this many quick retries...
    "demo_retry_sell_fast_interval_s": 2.0,  # ... spaced so they span about 10 s ...
    "demo_retry_sell_slow_interval_s": 4.0,  # ... then keep checking this often until flat or the window closes
    "demo_retry_sell_max_tries": 150,        # hard stop per sell intent
    "demo_retry_sell_min_secs": 3.0,         # stop sell retries this many seconds before the window closes
    "demo_retry_buy_tries": 3,
    "demo_retry_buy_interval_s": 1.5,
    "demo_retry_buy_min_secs": 20.0,
    "demo_retry_buy_max_age_s": 20.0,        # give up on a buy retry this long after the original order
    "demo_retry_max_price_worse": 0.10,      # buys: never chase an ask more than this (dollars) above the original limit
    "demo_retry_max_per_window": 40,         # retry orders per window (retries do not count toward demo_max_orders_per_window)
    "demo_retry_tick_max_age_s": 10.0,       # buys: BOSS's latest P must be fresher than this
    "demo_retry_catchup_buys": True,         # after a sell retry, mirror a paper position the demo missed (skipped buy)
    "edge_buffer_cents": 1.0,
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


def kfee(p, fee=None):
    """Same as engine.kfee: Kalshi taker fee for 1 contract (dollars), rounded up to a centicent."""
    fee = fee or {}
    if not p or p <= 0 or p >= 1:
        return 0.0
    raw = float(fee.get("multiplier") or 1.0) * float(fee.get("coef") or 0.07) * p * (1 - p)
    return math.ceil(round(raw * 10000, 6)) / 10000.0


def required_edge(ask, bid, buffer_cents=1.0, fee=None):
    """Same as engine.required_edge: fee + half the bid/ask spread + buffer, in points."""
    if not ask or ask <= 0 or ask >= 1:
        return None
    if bid is None or bid <= 0:
        return None
    return kfee(ask, fee) * 100 + max(0.0, (ask - bid) * 100 / 2) + buffer_cents


def buy_retry_decision(side, paper_side, secs_left, min_secs, tries_done, max_tries, age_s, max_age_s,
                       p_side, ask, bid, orig_ask, max_worse, buffer_cents=1.0, fee=None, tick_age_s=0.0, tick_max_age_s=10.0):
    """Pure decision for retrying an unfilled/partly filled demo BUY. Returns (ok, reason, edge, required).
    The buy signal is still there only if ALL hold:
      - BOSS's paper account still holds (wants) this side in this window,
      - at least min_secs remain in the window,
      - the retry budget (tries, age) is not used up,
      - BOSS's current P for the side is fresh,
      - EV is still positive at the FRESH ask: P(side) - ask*100 > fee + half spread + edge buffer (engine's entry rule),
      - the fresh ask is not more than max_worse above the original limit (don't chase a runaway price)."""
    if paper_side != side:
        return False, "paper no longer holds %s (paper: %s)" % (side, paper_side or "flat"), None, None
    if secs_left is None or secs_left < min_secs:
        return False, "only %s s left (< %g s)" % (secs_left if secs_left is None else int(secs_left), min_secs), None, None
    if tries_done >= max_tries:
        return False, "buy retry limit reached (%d)" % max_tries, None, None
    if age_s > max_age_s:
        return False, "buy signal too old for retry (%.0fs)" % age_s, None, None
    if p_side is None or tick_age_s is None or tick_age_s > tick_max_age_s:
        return False, "BOSS P not fresh", None, None
    req = required_edge(ask, bid, buffer_cents, fee)
    if not ask or not (0 < ask < 1) or req is None:
        return False, "no fresh ask/bid", None, None
    edge = p_side - ask * 100
    if orig_ask and max_worse is not None and ask > orig_ask + max_worse + 1e-9:
        return False, "fresh ask %.2f is > %.2f above original %.2f" % (ask, max_worse, orig_ask), edge, req
    if edge <= req:
        return False, "EV no longer positive at fresh ask %.2f (edge %+.1f <= required %.1f, P(%s) %.0f%%)" % (ask, edge, req, side, p_side), edge, req
    return True, "signal still there (edge %+.1f > required %.1f at fresh ask %.2f)" % (edge, req, ask), edge, req


def sell_retry_decision(side, paper_side, demo_held_side, demo_held, acct_side_held, secs_left, min_secs, tries_done, max_tries):
    """Pure decision for retrying a demo SELL. Returns (ok, reason, count).
    The exit signal is still there as long as BOSS's paper account is OUT of this side (flat, or holding the other side) while
    the demo still holds it. Stops when demo is flat on the side, when paper holds the side again, or near the window close.
    Never sells more than min(BOSS demo-held, account held on that side)."""
    if secs_left is None or secs_left < min_secs:
        return False, "window closed / closing", 0
    if demo_held <= 0 or demo_held_side != side:
        return False, "demo already flat on %s" % side, 0
    if paper_side == side:
        return False, "paper holds %s again" % side, 0
    if tries_done >= max_tries:
        return False, "sell retry limit reached (%d)" % max_tries, 0
    count = int(math.floor(min(demo_held, max(acct_side_held, 0.0)) + 1e-9))
    if count < 1:
        if demo_held < 1:
            return False, "only a fractional remainder (%.2f) - not sellable" % demo_held, 0
        return False, "account holds %.2f on %s - nothing sellable" % (acct_side_held, side), 0
    return True, "paper is out of %s, demo still holds %.2f" % (side, demo_held), count


class DemoMirror:
    # parameterized so LiveMirror (real money, Dec 15 2026) reuses every rule; DemoMirror's values below keep demo unchanged
    LABEL = "DEMO"
    BASE = DEMO_BASE
    HOST = DEMO_HOST
    COID = COID_PREFIX
    T_ORD = "demo_orders"
    T_SET = "demo_settlements"
    SELLS_COUNT_TOWARD_ORDER_CAP = False   # fix830 (Dec 15, 2026): exits are never blocked by the per-window order count (was True; 8:20 PM demo exit skipped)
    NET_WINDOW_CAP = False                 # fix830: live overrides -> $ per window cap on cost currently at risk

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
        self.order_lock = threading.RLock()   # serializes every demo order placement (worker jobs + retries)
        self.pend_lock = threading.Lock()
        self.pending = {}                     # (ticker, action, side) -> retry intent
        self.backoff_until = 0.0              # 429 back-off
        self.backoff_s = 0.0
        self._assert_host(self.BASE)

    def _assert_host(self, url):
        u = urllib.parse.urlparse(url)
        if u.scheme != "https" or u.hostname != self.HOST:
            raise RuntimeError("refusing Kalshi host %r (this client only talks to %s)" % (u.hostname, self.HOST))

    def _sql(self, sql):
        if self.T_ORD != "demo_orders":
            sql = sql.replace("demo_orders", self.T_ORD).replace("demo_settlements", self.T_SET).replace("'boss-%'", "'%s%%'" % self.COID)
        return sql

    def sell_stop_reason(self):
        return self.stop_reason()

    def _cash_short(self, cost):
        """Reason string if the account lacks buying power for an order of this many dollars, else None (demo: never)."""
        return None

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
        url = self.BASE + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        self._assert_host(url)          # checked on EVERY request
        self._assert_host(self.BASE)
        self._pre_request(method, path)
        data = json.dumps(body).encode() if body is not None else None
        hdr = self._headers(method, full) if signed else {"Accept": "application/json"}
        req = urllib.request.Request(url, data=data, method=method, headers=hdr)
        try:
            with self._opener.open(req, timeout=timeout) as r:
                raw = r.read()
                self._assert_host(r.geturl())
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")
            try:
                txt = json.loads(txt)
            except Exception:
                pass
            raise DemoError(e.code, txt)

    # ---------------- db (own connection; WAL allows concurrent access with the engine)
    def _pre_request(self, method, path):
        pass

    def _db(self):
        c = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        return c

    def _init_db(self):
        c = self._db()
        c.executescript(self._sql("""
        CREATE TABLE IF NOT EXISTS demo_orders(id INTEGER PRIMARY KEY, ts REAL, ticker TEXT, kind TEXT, action TEXT, side TEXT,
          req_count INTEGER, limit_price REAL, client_order_id TEXT UNIQUE, order_id TEXT, status TEXT, filled REAL, avg_price REAL,
          fee REAL, cost REAL, note TEXT, updated_ts REAL);
        CREATE INDEX IF NOT EXISTS demo_orders_tk ON demo_orders(ticker);
        CREATE TABLE IF NOT EXISTS demo_settlements(ticker TEXT PRIMARY KEY, result TEXT, side TEXT, count REAL, avg_cost REAL,
          fees REAL, payout REAL, pnl REAL, ts REAL);
        """))
        cols = [r[1] for r in c.execute(self._sql("PRAGMA table_info(demo_orders)"))]
        if "retry_of" not in cols:
            c.execute(self._sql("ALTER TABLE demo_orders ADD COLUMN retry_of INTEGER"))   # original demo_orders.id for retry orders
        if "retry_n" not in cols:
            c.execute(self._sql("ALTER TABLE demo_orders ADD COLUMN retry_n INTEGER"))
        c.close()

    def rows(self, sql, args=()):
        c = self._db()
        try:
            return [dict(r) for r in c.execute(self._sql(sql), args)]
        finally:
            c.close()

    def ex(self, sql, args=()):
        c = self._db()
        try:
            return c.execute(self._sql(sql), args).lastrowid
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
            self.log("DEMO mirror connected (%s), balance $%.2f" % (self.HOST, bal))
        except Exception as e:
            self.status = "auth failed"
            self.status_detail = "%s: %s" % (type(e).__name__, str(e)[:120])
            self.log("DEMO mirror auth failed: " + self.status_detail)
        threading.Thread(target=self._worker, name=self.LABEL.lower() + "_mirror", daemon=True).start()
        threading.Thread(target=self._poller, name=self.LABEL.lower() + "_poll", daemon=True).start()
        if self.c("demo_retry_enabled"):
            threading.Thread(target=self._retry_loop, name=self.LABEL.lower() + "_retry", daemon=True).start()
            self.log("DEMO retry enabled: sells %s quick tries @ %.1fs then every %.1fs until flat/close; buys up to %s tries @ %.1fs while signal holds"
                     % (self.c("demo_retry_sell_fast_tries"), _f(self.c("demo_retry_sell_fast_interval_s")), _f(self.c("demo_retry_sell_slow_interval_s")),
                        self.c("demo_retry_buy_tries"), _f(self.c("demo_retry_buy_interval_s"))))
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
        # retry orders do not count toward demo_max_orders_per_window (they finish an intent that was already counted);
        # their filled cost DOES count toward the $ per window cap (spent sums buy cost of every filled order).
        rs = self.rows("SELECT * FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%' AND order_id IS NOT NULL AND retry_of IS NULL", (ticker,))
        spent = sum(_f(r["cost"]) for r in self.rows("SELECT cost, action FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%'", (ticker,))
                    if r["action"] == "buy")
        return len(rs), spent

    def window_cap_used(self, ticker):
        """Dollars counted against the $ per window cap. Demo: gross buy cost of every filled buy (unchanged).
        Live (NET_WINDOW_CAP): cost basis of the contracts BOSS still holds in this window (cost currently at risk), so money
        already returned by sells no longer blocks later buys, while open exposure can never exceed the cap."""
        if not self.NET_WINDOW_CAP:
            return self.window_stats(ticker)[1]
        _, held, cost = self.boss_position(ticker)[:3]
        return cost if held > 1e-9 else 0.0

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
                with self.order_lock:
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
        coid = self.COID + "skip-" + os.urandom(6).hex()
        self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,client_order_id,status,filled,note,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (time.time(), ticker, kind, action, side, coid, status, 0, note, time.time()))
        self.log("DEMO %s %s %s: %s" % (action, kind, ticker, note))

    def _daily_paused(self):
        pnl = self.pnl_today()
        return pnl <= -abs(_f(self.c("demo_max_daily_loss_usd"), 150)), pnl

    def buy_gate(self, ticker, side):
        """fix830: a mirror buy (first attempt, buy retry, catch-up) is only allowed while paper still holds that side,
        and never while a sell retry of this mirror is still running in this window. Returns a reason to skip, or None."""
        try:
            paper = self.paper_side(ticker)
        except Exception:
            paper = None
        if paper != side:
            return "paper no longer holds %s (paper holds %s)" % (side, paper or "nothing")
        with self.pend_lock:
            if any(k[0] == ticker and k[1] == "sell" for k in self.pending):
                return "sell retry still running in this window"
        return None

    def buy_floor_block(self, px):
        """floor65 (Dec 16, 2026): reason string if a BUY at px (price of the side being bought) is below cfg min_entry_price, else None.
        Applies to first mirror buys, buy retries and catch-up buys (demo and live). Never consulted for sells/exits. 0/absent = off."""
        try:
            f = float(self.cfg.get("min_entry_price") or 0)
        except Exception:
            f = 0.0
        try:
            if f > 0 and px is not None and float(px) < f - 1e-9:
                return "buy @ %.0fc < %.0fc entry floor" % (float(px) * 100, f * 100)
        except Exception:
            pass
        return None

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
        g = self.buy_gate(ticker, side)
        if g:
            return self._skip(ticker, kind, "buy", side, "skipped: " + g)
        ask = _f(m.get("yes_ask_dollars") if side == "YES" else m.get("no_ask_dollars"))
        if not (0 < ask < 1):
            return self._skip(ticker, kind, "buy", side, "skipped: no demo ask")
        fb = self.buy_floor_block(ask)
        if fb:
            return self._skip(ticker, kind, "buy", side, "skipped: " + fb)
        held_side, held = self.boss_position(ticker)[:2]
        if held > 0 and held_side and held_side != side:
            return self._skip(ticker, kind, "buy", side, "skipped: BOSS already holds the other side")
        acct = self.account_position(ticker)
        if (side == "YES" and acct < 0) or (side == "NO" and acct > 0):
            return self._skip(ticker, kind, "buy", side, "skipped: opposite side held by another bot")
        count = int(math.ceil(_f(self.c("demo_min_order_usd"), 10) / ask - 1e-9))
        notional = count * ask
        cap = _f(self.c("demo_max_usd_per_window"), 40)
        spent = self.window_cap_used(ticker)
        if spent + notional > cap + 1e-9:
            return self._skip(ticker, kind, "buy", side, "skipped: window $ cap (%.2f %s + %.2f > %.2f)"
                              % (spent, "at risk" if self.NET_WINDOW_CAP else "spent", notional, cap))
        cs = self._cash_short(notional + count * kfee(ask, self._fee_params()))
        if cs:
            return self._skip(ticker, kind, "buy", side, "skipped: " + cs, "blocked")
        res = self._place(ticker, kind, "buy", side, count, ask)
        self._maybe_schedule_retry(res, ticker, kind, "buy", side, count, ask)

    def _do_sell(self, ticker, side):
        if self.status not in ("connected", "error"):
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: demo not connected (%s)" % self.status)
        held_side, held = self.boss_position(ticker)[:2]
        if held <= 0:
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: BOSS holds no %s contracts here" % self.LABEL.lower())
        side = held_side or side
        sr = self.sell_stop_reason()
        if sr:
            return self._skip(ticker, "PAPER_EXIT", "sell", side, "skipped: " + sr, "blocked")
        n_orders, _ = self.window_stats(ticker)
        if self.SELLS_COUNT_TOWARD_ORDER_CAP and n_orders >= int(self.c("demo_max_orders_per_window")):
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
        res = self._place(ticker, "PAPER_EXIT", "sell", side, count, bid)
        self._maybe_schedule_retry(res, ticker, "PAPER_EXIT", "sell", side, count, bid)

    def _place(self, ticker, kind, action, side, count, px, note0=None, retry_of=None, retry_n=None):
        s = side.lower()
        if action == "buy":  # floor65 last line of defence: no BUY order below the entry floor ever leaves (sells untouched)
            fb = self.buy_floor_block(px)
            if fb:
                self._skip(ticker, kind, "buy", side, "blocked at placement: " + fb, "blocked")
                return {"id": None, "status": "blocked", "filled": 0.0}
        coid = self.COID + action[0] + "-" + os.urandom(8).hex()
        rid = self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,status,filled,note,retry_of,retry_n,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), ticker, kind, action, side, count, px, coid, "sending", 0, note0, retry_of, retry_n, time.time()))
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
            if e.status == 429:
                self._note_429()
            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("rejected", ((note0 + " | ") if note0 else "") + "HTTP %s: %s" % (e.status, str(e.body)[:150]), time.time(), rid))
            self.log("DEMO %s %s rejected HTTP %s" % (action, ticker, e.status))
            return {"id": rid, "status": "rejected", "filled": 0.0, "http": e.status}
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
        elif note0:
            note = note0
        self.ex("UPDATE demo_orders SET order_id=?, status=?, filled=?, avg_price=?, fee=?, cost=?, note=?, updated_ts=? WHERE id=?",
                (oid, status, cnt, avg, fee, amt, note, time.time(), rid))
        self.log("DEMO %s %s %s %s req %d @ %.2f -> %s filled %g" % (action.upper(), kind, ticker, side, count, px, status, cnt)
                 + (" avg %.3f fee %.3f" % (avg, fee) if cnt else "") + (" [%s]" % note0 if note0 else ""))
        return {"id": rid, "status": status, "filled": cnt}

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
                    if self.status in ("error", "auth failed"):
                        # fix830: a startup balance check that hit a 429 left the mirror "auth failed" for good (live buys skipped);
                        # a later successful signed balance read proves the credentials work.
                        if self.status == "auth failed":
                            self.log("%s mirror recovered: balance read OK after startup failure" % self.LABEL)
                        self.status = "connected"; self.status_detail = ""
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

    # ---------------- retry of unfilled / partly filled IOC orders (Dec 15, 2026)
    def _note_429(self):
        self.backoff_s = min(max(self.backoff_s * 2, 2.0), 30.0)
        self.backoff_until = time.time() + self.backoff_s
        self.log("DEMO rate limited (429): backing off %.0fs" % self.backoff_s)

    def _fee_params(self):
        try:
            with open(os.path.join(BOSS_DIR, "data", "fee_schedule.json")) as f:
                return json.load(f)
        except Exception:
            return {}

    def paper_side(self, ticker):
        """Side BOSS's PAPER account currently holds in this window ('YES'/'NO'), or None if flat/settled."""
        rs = self.rows("SELECT side FROM trades WHERE ticker=? AND status='open' ORDER BY id DESC LIMIT 1", (ticker,))
        return rs[0]["side"] if rs else None

    def secs_left(self, ticker):
        rs = self.rows("SELECT close_ts FROM windows WHERE ticker=?", (ticker,))
        if not rs or rs[0]["close_ts"] is None:
            return None
        return float(rs[0]["close_ts"]) - time.time()

    def latest_p(self, ticker):
        rs = self.rows("SELECT ts, p_yes FROM ticks WHERE ticker=? ORDER BY ts DESC LIMIT 1", (ticker,))
        if not rs or rs[0]["p_yes"] is None:
            return None, None
        return float(rs[0]["p_yes"]), time.time() - float(rs[0]["ts"])

    def fresh_quotes(self, ticker):
        """Fresh best bid/ask for both sides from the DEMO orderbook (fallback: demo market). Returns dict or None on 429/error."""
        try:
            ob = (self.request("GET", "/markets/" + ticker + "/orderbook", signed=False) or {}).get("orderbook_fp") or {}
            yb = max([_f(p) for p, s in (ob.get("yes_dollars") or []) if _f(s) > 0] or [0.0])
            nb = max([_f(p) for p, s in (ob.get("no_dollars") or []) if _f(s) > 0] or [0.0])
            return {"yes_bid": yb or None, "no_bid": nb or None,
                    "yes_ask": round(1 - nb, 4) if nb else None, "no_ask": round(1 - yb, 4) if yb else None}
        except DemoError as e:
            if e.status == 429:
                self._note_429()
                return None
        except Exception:
            pass
        try:
            m = self.market(ticker)
            if (m.get("status") or "").lower() not in ("active", "open"):
                return {"closed": True}
            return {k: (_f(m.get(k + "_dollars")) or None) for k in ("yes_bid", "yes_ask", "no_bid", "no_ask")}
        except DemoError as e:
            if e.status == 429:
                self._note_429()
        except Exception:
            pass
        return None

    def _maybe_schedule_retry(self, res, ticker, kind, action, side, count, px):
        try:
            if not res or not self.c("demo_retry_enabled"):
                return
            if res["status"] not in ("unfilled", "partial"):
                return
            remaining = float(count) - _f(res["filled"])
            if remaining < 1:
                return
            self._schedule(ticker, kind, action, side, res["id"], res["id"], px, remaining, tries=0)
        except Exception as e:
            self.log("DEMO retry schedule error: %r" % (e,))

    def _schedule(self, ticker, kind, action, side, orig_id, last_id, orig_px, remaining, tries):
        key = (ticker, action, side)
        iv = _f(self.c("demo_retry_sell_fast_interval_s"), 2.0) if action == "sell" else _f(self.c("demo_retry_buy_interval_s"), 1.5)
        with self.pend_lock:
            old = self.pending.get(key)
            if old and action == "buy":
                return  # one buy intent per side at a time
            self.pending[key] = {"ticker": ticker, "kind": kind, "action": action, "side": side, "orig_id": orig_id,
                                 "orig_px": orig_px, "remaining": remaining, "tries": tries, "t0": time.time(),
                                 "next": time.time() + iv, "n": (old["n"] if old else 0)}
        self.log("DEMO RETRY scheduled: %s %s %s %s remaining %g (original order #%s)" % (action.upper(), kind, ticker, side, remaining, orig_id))

    def _drop(self, key, why):
        with self.pend_lock:
            it = self.pending.pop(key, None)
        if it:
            self.log("DEMO RETRY stop: %s %s %s after %d tries - %s" % (it["action"].upper(), it["ticker"], it["side"], it["tries"], why))

    def _retry_loop(self):
        while True:
            try:
                self._retry_step()
            except Exception as e:
                self.last_err = "retry: %s: %s" % (type(e).__name__, str(e)[:120])
                self.log("DEMO retry loop error: " + self.last_err)
            time.sleep(0.5)

    def _retry_step(self):
        if not self.c("demo_retry_enabled"):
            return
        now = time.time()
        if now < self.backoff_until:
            return
        with self.pend_lock:
            items = [(k, dict(v)) for k, v in self.pending.items() if v["next"] <= now]
        # sells first (exits free the position, and a blocked opposite buy may depend on them)
        items.sort(key=lambda kv: 0 if kv[1]["action"] == "sell" else 1)
        for key, it in items:
            with self.order_lock:
                with self.pend_lock:
                    if self.pending.get(key) is None or self.pending[key]["orig_id"] != it["orig_id"]:
                        continue
                if it["action"] == "sell":
                    self._retry_sell(key, it)
                else:
                    self._retry_buy(key, it)
            if time.time() < self.backoff_until:
                return

    def _window_retry_count(self, ticker):
        return self.rows("SELECT COUNT(*) n FROM demo_orders WHERE ticker=? AND retry_of IS NOT NULL AND order_id IS NOT NULL", (ticker,))[0]["n"]

    def _retry_record_skip(self, it, n, why):
        coid = self.COID + "skip-" + os.urandom(6).hex()
        self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,client_order_id,status,filled,note,retry_of,retry_n,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), it["ticker"], it["kind"], it["action"], it["side"], coid, "skipped", 0,
                 "retry#%d of %d: %s" % (n, it["orig_id"], why), it["orig_id"], n, time.time()))

    def _after_attempt(self, key, it, res, n, action):
        """Update the intent after a retry order. Returns True if the intent is finished (filled)."""
        with self.pend_lock:
            cur = self.pending.get(key)
            if cur is None:
                return True
            cur["tries"] = it["tries"] + 1
            cur["n"] = n
            if res and res.get("status") in ("filled", "partial", "unfilled"):
                cur["remaining"] = max(0.0, cur["remaining"] - _f(res.get("filled")))
            tries = cur["tries"]
            rem = cur["remaining"]
        if res and res.get("status") == "filled" or rem < 1:
            self._drop(key, "filled on retry#%d" % n)
            return True
        if action == "sell":
            fast = int(self.c("demo_retry_sell_fast_tries"))
            iv = _f(self.c("demo_retry_sell_fast_interval_s"), 2.0) if tries < fast else _f(self.c("demo_retry_sell_slow_interval_s"), 4.0)
        else:
            iv = _f(self.c("demo_retry_buy_interval_s"), 1.5)
        with self.pend_lock:
            if key in self.pending:
                self.pending[key]["next"] = time.time() + iv
        return False

    def _retry_sell(self, key, it):
        tk, side = it["ticker"], it["side"]
        n = it["n"] + 1
        sr = self.sell_stop_reason()
        if sr:
            return self._drop(key, sr)
        if self._window_retry_count(tk) >= int(self.c("demo_retry_max_per_window")):
            return self._drop(key, "retry orders per window limit reached")
        held_side, held = self.boss_position(tk)[:2]
        paper = self.paper_side(tk)
        left = self.secs_left(tk)
        try:
            acct = self.account_position(tk)
        except DemoError as e:
            if e.status == 429:
                self._note_429()
            return
        acct_side = acct if side == "YES" else -acct
        ok, why, count = sell_retry_decision(side, paper, held_side, held, acct_side, left, _f(self.c("demo_retry_sell_min_secs"), 3.0),
                                             it["tries"], int(self.c("demo_retry_sell_max_tries")))
        if not ok:
            self._retry_record_skip(it, n, "stopped: " + why)
            self._drop(key, why)
            if held <= 0 or held_side != side:
                self._catchup_buy(tk, it)
            return
        q = self.fresh_quotes(tk)
        if q is None:
            return  # transient / 429: try again next step
        if q.get("closed"):
            return self._drop(key, "demo market not open")
        bid = q.get("yes_bid" if side == "YES" else "no_bid")
        if not bid or not (0 < bid < 1):
            with self.pend_lock:
                if key in self.pending:
                    self.pending[key]["next"] = time.time() + _f(self.c("demo_retry_sell_slow_interval_s"), 4.0)
            return
        res = self._place(tk, it["kind"], "sell", side, count, bid, note0="retry#%d of %d" % (n, it["orig_id"]), retry_of=it["orig_id"], retry_n=n)
        done = self._after_attempt(key, it, res, n, "sell")
        if done:
            hs, h = self.boss_position(tk)[:2]
            if h < 1:
                self._catchup_buy(tk, it)

    def _retry_buy(self, key, it):
        tk, side = it["ticker"], it["side"]
        n = it["n"] + 1
        if self.status not in ("connected", "error"):
            return
        sr = self.stop_reason()
        if sr:
            return self._drop(key, sr)
        paused, dpnl = self._daily_paused()
        if paused:
            return self._drop(key, "daily demo loss limit hit (%+.2f)" % dpnl)
        if self._window_retry_count(tk) >= int(self.c("demo_retry_max_per_window")):
            return self._drop(key, "retry orders per window limit reached")
        paper = self.paper_side(tk)
        left = self.secs_left(tk)
        p_yes, tick_age = self.latest_p(tk)
        p_side = None if p_yes is None else (p_yes if side == "YES" else 100 - p_yes)
        # cheap checks first (no API calls)
        ok, why, _, _ = buy_retry_decision(side, paper, left, _f(self.c("demo_retry_buy_min_secs"), 20.0), it["tries"],
                                           int(self.c("demo_retry_buy_tries")), time.time() - it["t0"], _f(self.c("demo_retry_buy_max_age_s"), 20.0),
                                           p_side, 0.5, 0.5, None, None, tick_age_s=tick_age,
                                           tick_max_age_s=_f(self.c("demo_retry_tick_max_age_s"), 10.0))
        if not ok and "fresh ask" not in why and "EV" not in why:
            self._retry_record_skip(it, n, "stopped: " + why)
            return self._drop(key, why)
        g = self.buy_gate(tk, side)
        if g and "sell retry" in g:
            with self.pend_lock:   # wait for the exit to finish; the normal buy-retry age/tries limits still apply
                if key in self.pending:
                    self.pending[key]["next"] = time.time() + _f(self.c("demo_retry_buy_interval_s"), 1.5)
            return
        if g:
            self._retry_record_skip(it, n, "stopped: " + g)
            return self._drop(key, g)
        held_side, held = self.boss_position(tk)[:2]
        if held > 0 and held_side and held_side != side:
            self._retry_record_skip(it, n, "stopped: demo still holds the other side")
            return self._drop(key, "demo still holds the other side")
        q = self.fresh_quotes(tk)
        if q is None:
            return
        if q.get("closed"):
            return self._drop(key, "demo market not open")
        ask = q.get("yes_ask" if side == "YES" else "no_ask")
        bid = q.get("yes_bid" if side == "YES" else "no_bid")
        ok, why, edge, req = buy_retry_decision(side, paper, left, _f(self.c("demo_retry_buy_min_secs"), 20.0), it["tries"],
                                                int(self.c("demo_retry_buy_tries")), time.time() - it["t0"], _f(self.c("demo_retry_buy_max_age_s"), 20.0),
                                                p_side, ask, bid, it["orig_px"], _f(self.c("demo_retry_max_price_worse"), 0.10),
                                                _f(self.c("edge_buffer_cents"), 1.0), self._fee_params(), tick_age,
                                                _f(self.c("demo_retry_tick_max_age_s"), 10.0))
        fb = self.buy_floor_block(ask)
        if fb:  # floor65: a retry at a fresh ask below the floor is not placed; the retry age/tries limits end the intent
            self._retry_record_skip(it, n, "not placed: " + fb)
            with self.pend_lock:
                if key in self.pending:
                    self.pending[key]["next"] = time.time() + _f(self.c("demo_retry_buy_interval_s"), 1.5)
            return
        if not ok:
            self._retry_record_skip(it, n, "stopped: " + why)
            return self._drop(key, why)
        try:
            acct = self.account_position(tk)
        except DemoError as e:
            if e.status == 429:
                self._note_429()
            return
        if (side == "YES" and acct < 0) or (side == "NO" and acct > 0):
            self._retry_record_skip(it, n, "stopped: opposite side held on the account")
            return self._drop(key, "opposite side held on the account")
        count = int(math.floor(it["remaining"] + 1e-9))
        spent = self.window_cap_used(tk)
        cap = _f(self.c("demo_max_usd_per_window"), 40)
        if spent + count * ask > cap + 1e-9:
            count = int(math.floor((cap - spent) / ask + 1e-9))
            if count < 1:
                self._retry_record_skip(it, n, "stopped: window $ cap (%.2f %s of %.2f)" % (spent, "at risk" if self.NET_WINDOW_CAP else "spent", cap))
                return self._drop(key, "window $ cap")
        cs = self._cash_short(count * ask + count * kfee(ask, self._fee_params()))
        if cs:
            self._retry_record_skip(it, n, "stopped: " + cs)
            return self._drop(key, cs)
        res = self._place(tk, it["kind"], "buy", side, count, ask, note0="retry#%d of %d" % (n, it["orig_id"]), retry_of=it["orig_id"], retry_n=n)
        self._after_attempt(key, it, res, n, "buy")

    def _catchup_buy(self, tk, sell_it):
        """After a sell (retry) leaves the demo flat: if paper now holds a side the demo missed (e.g. the flip buy was skipped
        because the demo still held the old side), mirror it as a buy - only while the buy signal checks pass."""
        try:
            if not self.c("demo_retry_catchup_buys"):
                return
            paper = self.paper_side(tk)
            if not paper:
                return
            hs, h = self.boss_position(tk)[:2]
            if h >= 1:
                return
            if any(k[0] == tk and k[1] == "buy" for k in list(self.pending)):
                return
            paused, _ = self._daily_paused()
            if paused or self.stop_reason():
                return
            q = self.fresh_quotes(tk)
            if not q or q.get("closed"):
                return
            ask = q.get("yes_ask" if paper == "YES" else "no_ask")
            bid = q.get("yes_bid" if paper == "YES" else "no_bid")
            left = self.secs_left(tk)
            p_yes, tick_age = self.latest_p(tk)
            p_side = None if p_yes is None else (p_yes if paper == "YES" else 100 - p_yes)
            ok, why, _, _ = buy_retry_decision(paper, paper, left, _f(self.c("demo_retry_buy_min_secs"), 20.0), 0, 1, 0, 1,
                                               p_side, ask, bid, None, None, _f(self.c("edge_buffer_cents"), 1.0), self._fee_params(),
                                               tick_age, _f(self.c("demo_retry_tick_max_age_s"), 10.0))
            if not ok:
                self.log("DEMO catch-up buy %s %s not placed: %s" % (tk, paper, why))
                return
            g = self.buy_gate(tk, paper)
            if g:
                self.log("%s catch-up buy %s %s not placed: %s" % (self.LABEL, tk, paper, g))
                return
            fb = self.buy_floor_block(ask)
            if fb:
                self.log("%s catch-up buy %s %s not placed: %s" % (self.LABEL, tk, paper, fb))
                return
            acct = self.account_position(tk)
            if (paper == "YES" and acct <= -1) or (paper == "NO" and acct >= 1):
                return   # a fractional remainder (< 1 contract) of the old side does not block the catch-up buy
            count = int(math.ceil(_f(self.c("demo_min_order_usd"), 10) / ask - 1e-9))
            spent = self.window_cap_used(tk)
            if spent + count * ask > _f(self.c("demo_max_usd_per_window"), 40) + 1e-9:
                self.log("DEMO catch-up buy %s %s not placed: window $ cap" % (tk, paper))
                return
            cs = self._cash_short(count * ask + count * kfee(ask, self._fee_params()))
            if cs:
                self.log("DEMO catch-up buy %s %s not placed: %s" % (tk, paper, cs))
                return
            sk = self.rows("SELECT id FROM demo_orders WHERE ticker=? AND action='buy' AND side=? AND status='skipped' AND ts>=? ORDER BY id LIMIT 1",
                           (tk, paper, sell_it.get("t0", 0) - 5))
            ref = sk[0]["id"] if sk else sell_it["orig_id"]
            note = "retry#1 of %d (catch-up buy after sell retry of %d)" % (ref, sell_it["orig_id"])
            res = self._place(tk, "ENTRY", "buy", paper, count, ask, note0=note, retry_of=ref, retry_n=1)
            if res and res["status"] in ("unfilled", "partial") and count - _f(res["filled"]) >= 1:
                self._schedule(tk, "ENTRY", "buy", paper, ref, res["id"], ask, count - _f(res["filled"]), tries=1)
        except Exception as e:
            self.log("DEMO catch-up buy error: %r" % (e,))


    # ---------------- dashboard
    def state(self):
        out = {"enabled": self.enabled(), "status": self.status, "detail": self.status_detail, "host": self.HOST, "label": self.LABEL,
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



# ======================================================================================================================
# LIVE mirror (REAL MONEY). Added Dec 15, 2026 at Zach's request ("Connect to my live Kalshi"), with his limits:
# $2 per buy, stop new buys after a $50 realized loss in a day (MST), $8 of buys per window, 8 orders per window.
# Safety:
# - Base URL HARD-CODED to https://api.elections.kalshi.com/trade-api/v2; every request (and every response URL) is checked
#   against that host and redirects are refused.
# - Credentials are read in place from /workspace/kalshi-live/.env (key id + PEM path inside /workspace/kalshi-live);
#   nothing secret is copied, printed, logged or stored.
# - Only positions BOSS itself opened (client_order_id prefix "boss-live-", table live_orders) are ever sold; pre-existing
#   account positions are ignored and left untouched.
# - Kill switches: config "live_trading": false (no live client at all), or create /workspace/boss/LIVE.STOP (blocks every new
#   live BUY at once; exits and sell retries keep running so BOSS can still get flat).
# - Dry-run mode (self-check): every non-GET call is refused before it leaves the box.
# ======================================================================================================================
LIVE_BASE = "https://api.elections.kalshi.com/trade-api/v2"
LIVE_HOST = "api.elections.kalshi.com"
LIVE_DIR = "/workspace/kalshi-live"
LIVE_STOP = os.path.join(BOSS_DIR, "LIVE.STOP")
LIVE_COID = "boss-live-"
LIVE_DEFAULTS = {
    "live_trading": False,
    "live_env_file": os.path.join(LIVE_DIR, ".env"),
    "live_min_order_usd": 2.0,         # contracts per buy = ceil(2 / ask), at least 1 (entries, add-ons, flip buys, catch-ups)
    "live_max_usd_per_window": 8.0,    # buy dollars per window (retries included)
    "live_max_daily_loss_usd": 50.0,   # realized live P&L today (fees included) <= -50 -> no new live buys until tomorrow (MST)
    "live_max_orders_per_window": 8,   # original orders per window (retries exempt, like demo; exits always allowed)
    "live_retry_max_per_window": 20,
}
# code-level ceilings: a config typo can never make live bigger than this
LIVE_HARD_MAX = {"live_min_order_usd": 5.0, "live_max_usd_per_window": 20.0, "live_max_daily_loss_usd": 100.0,
                 "live_max_orders_per_window": 12, "live_retry_max_per_window": 40}
_MISSING = object()


class LiveMirror(DemoMirror):
    LABEL = "LIVE"
    BASE = LIVE_BASE
    HOST = LIVE_HOST
    COID = LIVE_COID
    T_ORD = "live_orders"
    T_SET = "live_settlements"
    SELLS_COUNT_TOWARD_ORDER_CAP = False   # real money: an exit is never blocked by the per-window order count
    NET_WINDOW_CAP = True                  # fix830: $8 per window on cost currently at risk (open exposure), not gross buys

    def __init__(self, cfg, db_path, log, dry_run=False):
        def _log(m):
            log(("LIVE" + m[4:]) if isinstance(m, str) and m.startswith("DEMO") else m)
        super().__init__(cfg, db_path, _log)
        self.dry_run = bool(dry_run)
        self.blocked_calls = []      # non-GET calls refused in dry-run
        self.preexisting = {}        # ticker -> account position at startup (NOT BOSS's; never traded)
        assert self.BASE == LIVE_BASE and self.HOST == LIVE_HOST and self.COID == LIVE_COID

    def c(self, k):
        if k.startswith("demo_"):
            lk = "live_" + k[5:]
            v = self.cfg[lk] if lk in self.cfg else LIVE_DEFAULTS.get(lk, _MISSING)
            if v is not _MISSING:
                if lk in LIVE_HARD_MAX and v is not None:
                    v = min(_f(v), LIVE_HARD_MAX[lk])
                    if lk in ("live_max_orders_per_window", "live_retry_max_per_window"):
                        v = int(v)
                return v
        return super().c(k)   # everything else (retry timing, 5c chase cap, edge buffer) = the demo rules

    def _pre_request(self, method, path):
        if method != "GET":
            if self.dry_run:
                self.blocked_calls.append((method, path))
                raise RuntimeError("LIVE dry-run: %s %s refused (no orders in dry-run)" % (method, path))
            if not (method == "POST" and path == "/portfolio/events/orders"):
                raise RuntimeError("LIVE client only places orders; refusing %s %s" % (method, path))

    def _load_credentials(self):
        from cryptography.hazmat.primitives import serialization
        path = self.c("demo_env_file") or LIVE_DEFAULTS["live_env_file"]
        live_root = os.path.realpath(LIVE_DIR)
        if not os.path.realpath(path).startswith(live_root + os.sep):
            raise RuntimeError("live env file must be inside the kalshi-live folder")
        env = {}
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
        kid = env.get("KALSHI_PROD_KEY_ID")
        kp = env.get("KALSHI_PROD_KEY_PATH")
        if not kid or not kp:
            raise RuntimeError("live key id / key path not found in live env file")
        if not os.path.isabs(kp):
            kp = os.path.join(os.path.dirname(path), kp)
        rp = os.path.realpath(kp)
        if not rp.startswith(live_root + os.sep):
            raise RuntimeError("refusing live key file outside the kalshi-live folder")
        with open(rp, "rb") as fh:
            pk = serialization.load_pem_private_key(fh.read(), None)
        self.key_id, self._pk = kid, pk

    def stop_reason(self):
        """Blocks new live BUYS: LIVE.STOP, or any .STOP/.DISABLE in the BOSS folder."""
        if os.path.exists(LIVE_STOP):
            return "LIVE.STOP present"
        return self.sell_stop_reason()

    def sell_stop_reason(self):
        """Blocks live SELLS too: only a general .STOP/.DISABLE in the BOSS folder (LIVE.STOP lets exits run)."""
        for p in (os.path.join(BOSS_DIR, ".STOP"), os.path.join(BOSS_DIR, ".DISABLE"),
                  os.path.join(BOSS_DIR, "data", ".STOP"), os.path.join(BOSS_DIR, "data", ".DISABLE")):
            if os.path.exists(p):
                return os.path.basename(p) + " present in BOSS folder"
        return None

    def cash(self):
        if not self.balance:
            return None
        b = self.balance
        return _f(b.get("balance_dollars"), _f(b.get("balance")) / 100)

    def _cash_short(self, cost):
        if self._pk is not None and time.time() - self.balance_t > 45:
            try:
                self.balance = self.request("GET", "/portfolio/balance")
                self.balance_t = time.time()
            except Exception:
                pass
        cash = self.cash()
        if cash is None:
            return "live balance unknown"
        if cash + 1e-9 < cost:
            return "not enough live cash ($%.2f < order cost $%.2f)" % (cash, cost)
        return None

    def snapshot_positions(self):
        """Account positions BOSS did not open (startup). Returned as {ticker: position}; they are never traded."""
        out = {}
        p = self.request("GET", "/portfolio/positions", {"limit": 200})
        for m in p.get("market_positions") or []:
            pos = _f(m.get("position_fp", m.get("position")))
            if abs(pos) > 1e-9:
                out[m.get("ticker")] = pos
        return out

    def start(self):
        super().start()
        if self.enabled() and self._pk is not None:
            try:
                self.preexisting = self.snapshot_positions()
                self.log("LIVE startup: %d pre-existing account position(s) found - ignored, BOSS only trades what it buys itself"
                         % len(self.preexisting))
            except Exception as e:
                self.log("LIVE startup position snapshot failed: %s" % type(e).__name__)
            self.log("LIVE limits: $%.2f per buy, $%.2f per window, %d orders per window, stop new buys at %+.2f realized today%s"
                     % (_f(self.c("demo_min_order_usd")), _f(self.c("demo_max_usd_per_window")), int(self.c("demo_max_orders_per_window")),
                        -abs(_f(self.c("demo_max_daily_loss_usd"))), " (DRY-RUN)" if self.dry_run else ""))

    def state(self):
        out = super().state()
        try:
            paused, pnl = self._daily_paused()
            out.update({"real_money": True, "dry_run": self.dry_run, "live_stop_file": os.path.exists(LIVE_STOP),
                        "limits": {"per_buy_usd": _f(self.c("demo_min_order_usd")), "per_window_usd": _f(self.c("demo_max_usd_per_window")),
                                   "daily_loss_usd": abs(_f(self.c("demo_max_daily_loss_usd"))),
                                   "orders_per_window": int(self.c("demo_max_orders_per_window"))},
                        "loss_stop": {"hit": bool(paused), "pnl_today": round(pnl, 2), "limit": -abs(_f(self.c("demo_max_daily_loss_usd")))},
                        "preexisting_positions": len(self.preexisting)})
        except Exception as e:
            out["detail2"] = type(e).__name__
        return out
