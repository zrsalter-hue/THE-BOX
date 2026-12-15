import re
p='/workspace/boss/demo_kalshi.py'
s=open(p).read()
def rep(old,new,cnt=1):
    global s
    assert s.count(old)==cnt, (old[:80], s.count(old))
    s=s.replace(old,new)

rep('''    "demo_max_orders_per_window": 8,
}''','''    "demo_max_orders_per_window": 8,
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
}''')

# fee + pure decision helpers
rep('''class DemoMirror:''','''def kfee(p, fee=None):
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


class DemoMirror:''')

rep('''        self.started = False
        self.last_err = None''','''        self.started = False
        self.last_err = None
        self.order_lock = threading.RLock()   # serializes every demo order placement (worker jobs + retries)
        self.pend_lock = threading.Lock()
        self.pending = {}                     # (ticker, action, side) -> retry intent
        self.backoff_until = 0.0              # 429 back-off
        self.backoff_s = 0.0''')

rep('''        c.executescript("""
        CREATE TABLE IF NOT EXISTS demo_orders''','''        c.executescript("""
        CREATE TABLE IF NOT EXISTS demo_orders''')
rep('''        c.close()

    def rows(self''','''        cols = [r[1] for r in c.execute("PRAGMA table_info(demo_orders)")]
        if "retry_of" not in cols:
            c.execute("ALTER TABLE demo_orders ADD COLUMN retry_of INTEGER")   # original demo_orders.id for retry orders
        if "retry_n" not in cols:
            c.execute("ALTER TABLE demo_orders ADD COLUMN retry_n INTEGER")
        c.close()

    def rows(self''')

rep('''        threading.Thread(target=self._poller, name="demo_poll", daemon=True).start()
        self.started = True''','''        threading.Thread(target=self._poller, name="demo_poll", daemon=True).start()
        if self.c("demo_retry_enabled"):
            threading.Thread(target=self._retry_loop, name="demo_retry", daemon=True).start()
            self.log("DEMO retry enabled: sells %s quick tries @ %.1fs then every %.1fs until flat/close; buys up to %s tries @ %.1fs while signal holds"
                     % (self.c("demo_retry_sell_fast_tries"), _f(self.c("demo_retry_sell_fast_interval_s")), _f(self.c("demo_retry_sell_slow_interval_s")),
                        self.c("demo_retry_buy_tries"), _f(self.c("demo_retry_buy_interval_s"))))
        self.started = True''')

rep('''    def window_stats(self, ticker):
        rs = self.rows("SELECT * FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%' AND order_id IS NOT NULL", (ticker,))''','''    def window_stats(self, ticker):
        # retry orders do not count toward demo_max_orders_per_window (they finish an intent that was already counted);
        # their filled cost DOES count toward the $ per window cap (spent sums buy cost of every filled order).
        rs = self.rows("SELECT * FROM demo_orders WHERE ticker=? AND client_order_id LIKE 'boss-%' AND order_id IS NOT NULL AND retry_of IS NULL", (ticker,))''')

# worker serialised
rep('''                if job[0] == "buy":
                    self._do_buy(job[1], job[2], job[3])
                elif job[0] == "sell":
                    self._do_sell(job[2], job[3])
                elif job[0] == "settle":
                    self._do_settle(job[2], job[3])''','''                with self.order_lock:
                    if job[0] == "buy":
                        self._do_buy(job[1], job[2], job[3])
                    elif job[0] == "sell":
                        self._do_sell(job[2], job[3])
                    elif job[0] == "settle":
                        self._do_settle(job[2], job[3])''')

rep('''        self._place(ticker, kind, "buy", side, count, ask)

    def _do_sell''','''        res = self._place(ticker, kind, "buy", side, count, ask)
        self._maybe_schedule_retry(res, ticker, kind, "buy", side, count, ask)

    def _do_sell''')
rep('''        self._place(ticker, "PAPER_EXIT", "sell", side, count, bid)
''','''        res = self._place(ticker, "PAPER_EXIT", "sell", side, count, bid)
        self._maybe_schedule_retry(res, ticker, "PAPER_EXIT", "sell", side, count, bid)
''')

rep('''    def _place(self, ticker, kind, action, side, count, px):''','''    def _place(self, ticker, kind, action, side, count, px, note0=None, retry_of=None, retry_n=None):''')
rep('''        rid = self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,status,filled,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), ticker, kind, action, side, count, px, coid, "sending", 0, time.time()))''','''        rid = self.ex("INSERT INTO demo_orders(ts,ticker,kind,action,side,req_count,limit_price,client_order_id,status,filled,note,retry_of,retry_n,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), ticker, kind, action, side, count, px, coid, "sending", 0, note0, retry_of, retry_n, time.time()))''')
rep('''            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("rejected", "HTTP %s: %s" % (e.status, str(e.body)[:150]), time.time(), rid))
            self.log("DEMO %s %s rejected HTTP %s" % (action, ticker, e.status))
            return
        except Exception as e:
            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("unknown", type(e).__name__, time.time(), rid))
            raise''','''            if e.status == 429:
                self._note_429()
            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("rejected", ((note0 + " | ") if note0 else "") + "HTTP %s: %s" % (e.status, str(e.body)[:150]), time.time(), rid))
            self.log("DEMO %s %s rejected HTTP %s" % (action, ticker, e.status))
            return {"id": rid, "status": "rejected", "filled": 0.0, "http": e.status}
        except Exception as e:
            self.ex("UPDATE demo_orders SET status=?, note=?, updated_ts=? WHERE id=?", ("unknown", type(e).__name__, time.time(), rid))
            raise''')
rep('''            note = "pnl=%.4f" % (cnt * (avg - avg_cost) - fee - alloc)
''','''            note = "pnl=%.4f" % (cnt * (avg - avg_cost) - fee - alloc)
        elif note0:
            note = note0
''')
rep('''                 + (" avg %.3f fee %.3f" % (avg, fee) if cnt else ""))
''','''                 + (" avg %.3f fee %.3f" % (avg, fee) if cnt else "") + (" [%s]" % note0 if note0 else ""))
        return {"id": rid, "status": status, "filled": cnt}
''')

# retry machinery appended before dashboard section
rep('''    # ---------------- dashboard''', open('/workspace/boss/research/retry/retry_methods.py').read() + '''
    # ---------------- dashboard''')
open(p,'w').write(s)
print("patched")
