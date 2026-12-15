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
        coid = COID_PREFIX + "skip-" + os.urandom(6).hex()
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
        sr = self.stop_reason()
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
        _, spent = self.window_stats(tk)
        cap = _f(self.c("demo_max_usd_per_window"), 40)
        if spent + count * ask > cap + 1e-9:
            count = int(math.floor((cap - spent) / ask + 1e-9))
            if count < 1:
                self._retry_record_skip(it, n, "stopped: window $ cap (%.2f spent of %.2f)" % (spent, cap))
                return self._drop(key, "window $ cap")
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
            acct = self.account_position(tk)
            if (paper == "YES" and acct < 0) or (paper == "NO" and acct > 0):
                return
            count = int(math.ceil(_f(self.c("demo_min_order_usd"), 10) / ask - 1e-9))
            _, spent = self.window_stats(tk)
            if spent + count * ask > _f(self.c("demo_max_usd_per_window"), 40) + 1e-9:
                self.log("DEMO catch-up buy %s %s not placed: window $ cap" % (tk, paper))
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

